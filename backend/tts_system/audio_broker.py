"""服务端驱动的 TTS 音频调度与扇出（进程内 in-memory pub/sub）。

翻转原「客户端切句 + 驱动合成」架构：后端在 chat_v2 run 产出 token 的同时自己切句、
调火山合成 PCM，扇出给该对话的所有 /api/ws/audio 订阅者。客户端退化为纯订阅者。

三个协作组件（均运行在 uvicorn 单事件循环上，dict/set 操作之间无 await → 无需加锁）：

- AudioHub：按 (user_id, conversation_id) 维护订阅者队列；publish 把帧 put_nowait 给每个订阅者。
  队列有界：慢客户端丢最旧一帧再塞（音频宁可跳一下也不无限堆内存）。
- UserSpeechScheduler：每用户一把 asyncio.Lock（FIFO 公平）。抢到才「说话」，实现同一用户
  多对话同一时刻只推一路，其余排队。
- RunTtsSynthesizer：绑一个 run。懒启动：首句到达才检查是否有订阅者在线——无则直接停用，
  不连火山、不计费。抢到用户说话档 + 火山建连后，边收句边合成、PCM 扇出。同一对话新起 run
  会抢占旧 run（regen 立刻改口）。

隔离原则（试点约束的延续）：TTS 任何异常/超时都不得触碰 LLM 生成——独立 asyncio.Task、
全程 try/except、建连超时降级为静默停用。feed()/finish()/abort() 均为同步非阻塞（只入队 /
只置标志），绝不拖慢 token 循环。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Dict, Optional, Set, Tuple

from tts_system.volc_client import VolcTTSSession, VolcTTSSettings

logger = logging.getLogger(__name__)

# 切句标点：中英句末 + 逗号/分号 + 换行。命中即把「到此为止」的整句送去合成，尾巴留 buffer 等后续
# token（逗号也切是为压低首帧延迟，火山服务端仍会自行整句韵律合成）。与前端旧 voiceAutoPlay 对齐。
_BOUNDARY_CHARS = frozenset("。！？!?，,；;…\n")

_CONNECT_TIMEOUT = 12.0
_QUEUE_MAXSIZE = 512        # 每订阅者音频帧上限（约几秒 PCM）；满则丢最旧帧
_SENTINEL = object()       # 文本流结束哨兵

ConvKey = Tuple[str, str]  # (user_id, conversation_id)


@dataclass
class AudioFrame:
    """扇给订阅者的一帧。kind: "speak_start" | "audio" | "speak_end"。"""

    kind: str
    run_id: str = ""
    audio: bytes = b""
    sample_rate: int = 24000


# ────────────────────────────── AudioHub ──────────────────────────────
class AudioHub:
    """按 (user_id, conversation_id) 的音频扇出。订阅者 = /api/ws/audio 上的一个客户端。"""

    def __init__(self) -> None:
        self._subs: Dict[ConvKey, Set[asyncio.Queue]] = {}

    def subscribe(self, user_id: str, conversation_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=_QUEUE_MAXSIZE)
        self._subs.setdefault((user_id, conversation_id), set()).add(q)
        return q

    def unsubscribe(self, user_id: str, conversation_id: str, q: asyncio.Queue) -> None:
        key = (user_id, conversation_id)
        s = self._subs.get(key)
        if s is not None:
            s.discard(q)
            if not s:
                self._subs.pop(key, None)

    def has_subscribers(self, user_id: str, conversation_id: str) -> bool:
        return bool(self._subs.get((user_id, conversation_id)))

    def publish(self, user_id: str, conversation_id: str, frame: AudioFrame) -> None:
        for q in list(self._subs.get((user_id, conversation_id), ())):
            try:
                q.put_nowait(frame)
            except asyncio.QueueFull:
                # 慢客户端：丢最旧一帧腾位再塞（丢音频而非丢连接/堆内存）
                try:
                    q.get_nowait()
                    q.put_nowait(frame)
                except Exception:
                    pass


# ─────────────────────────── UserSpeechScheduler ───────────────────────────
class UserSpeechScheduler:
    """每用户一把说话档锁。asyncio.Lock 的 waiter 按到达顺序唤醒 → 天然 FIFO 排队。"""

    def __init__(self) -> None:
        self._locks: Dict[str, asyncio.Lock] = {}

    def slot(self, user_id: str) -> asyncio.Lock:
        lk = self._locks.get(user_id)
        if lk is None:
            lk = asyncio.Lock()
            self._locks[user_id] = lk
        return lk


# ─────────────────────────── SynthRegistry ───────────────────────────
class SynthRegistry:
    """每对话当前合成器。新 run 注册时抢占同对话旧 run（regen / 重发立刻改口）。"""

    def __init__(self) -> None:
        self._by_conv: Dict[ConvKey, "RunTtsSynthesizer"] = {}

    def register(self, key: ConvKey, synth: "RunTtsSynthesizer") -> None:
        old = self._by_conv.get(key)
        if old is not None and old is not synth:
            old.abort()
        self._by_conv[key] = synth

    def pop_if(self, key: ConvKey, synth: "RunTtsSynthesizer") -> None:
        if self._by_conv.get(key) is synth:
            self._by_conv.pop(key, None)


# ─────────────────────────── RunTtsSynthesizer ───────────────────────────
class RunTtsSynthesizer:
    """绑一个 chat_v2 run 的服务端合成器。见模块 docstring 的懒启动 / 隔离约束。"""

    def __init__(
        self,
        user_id: str,
        conversation_id: str,
        run_id: str,
        hub: AudioHub,
        scheduler: UserSpeechScheduler,
        registry: SynthRegistry,
    ) -> None:
        self._user_id = user_id
        self._conversation_id = conversation_id
        self._run_id = run_id
        self._hub = hub
        self._scheduler = scheduler
        self._registry = registry
        self._key: ConvKey = (user_id, conversation_id)

        self._buf = ""                       # 未成句的尾巴（切句用）
        self._text_q: asyncio.Queue = asyncio.Queue()  # 已成句文本，喂给火山
        self._started = False                # drain task 已起
        self._disabled = False               # 无订阅者 / 未配置 / 出错 → 停用
        self._finished_feeding = False       # 文本流已收尾
        self._aborted = False                # 被同对话新 run 抢占
        self._task: Optional[asyncio.Task] = None

    # -------- 供 server.py 调用（同步非阻塞，token 循环里安全）--------
    def feed(self, token: str) -> None:
        """喂一个 LLM 文本 token（可为半句/多句）。凑满整句即入队。"""
        if self._disabled or self._aborted or self._finished_feeding or not token:
            return
        self._buf += token
        idx = self._last_boundary_index(self._buf)
        if idx >= 0:
            complete = self._buf[: idx + 1]
            self._buf = self._buf[idx + 1 :]
            self._enqueue_sentence(complete)

    def finish(self) -> None:
        """文本流结束：把残余半句也入队，再放哨兵通知合成侧收尾。"""
        if self._disabled or self._aborted or self._finished_feeding:
            return
        self._finished_feeding = True
        tail = self._buf
        self._buf = ""
        if tail.strip():
            self._enqueue_sentence(tail)
        try:
            self._text_q.put_nowait(_SENTINEL)
        except Exception:
            pass
        # 只放了哨兵没起 drain（整段无一句成型且从未 feed 过内容）→ 无需合成
        if not self._started:
            self._registry.pop_if(self._key, self)

    def abort(self) -> None:
        """被同对话新 run 抢占 / 强制停：取消 drain task，speak_end 由 _run 收尾。"""
        if self._aborted:
            return
        self._aborted = True
        t = self._task
        if t is not None and not t.done():
            t.cancel()
        self._registry.pop_if(self._key, self)

    # -------- 内部 --------
    def _enqueue_sentence(self, text: str) -> None:
        t = text.strip()
        if not t:
            return
        try:
            self._text_q.put_nowait(t)
        except Exception:
            return
        if not self._started:
            self._started = True
            self._task = asyncio.create_task(self._run())

    @staticmethod
    def _last_boundary_index(s: str) -> int:
        for i in range(len(s) - 1, -1, -1):
            if s[i] in _BOUNDARY_CHARS:
                return i
        return -1

    async def _run(self) -> None:
        """独立 drain task：抢档 → 建连 → 边收句边合成 → PCM 扇出。全程与 LLM 隔离。"""
        session: Optional[VolcTTSSession] = None
        slot_held = False
        lock = self._scheduler.slot(self._user_id)
        speak_started = False
        try:
            # 无订阅者：直接停用，绝不连火山（按量计费闸门）
            if not self._hub.has_subscribers(self._user_id, self._conversation_id):
                self._disabled = True
                return
            await lock.acquire()
            slot_held = True
            # 抢到档可能已排队很久：再确认订阅者仍在、未被抢占
            if self._aborted or not self._hub.has_subscribers(self._user_id, self._conversation_id):
                self._disabled = True
                return
            settings = VolcTTSSettings.from_config()
            if not settings.configured:
                self._disabled = True
                return
            session = VolcTTSSession(settings, uid=self._user_id)
            await asyncio.wait_for(session.connect(), timeout=_CONNECT_TIMEOUT)

            sr = int(settings.sample_rate)
            self._hub.publish(
                self._user_id, self._conversation_id,
                AudioFrame(kind="speak_start", run_id=self._run_id, sample_rate=sr),
            )
            speak_started = True

            async def _sender() -> None:
                while True:
                    item = await self._text_q.get()
                    if item is _SENTINEL:
                        break
                    await session.send_text(item)
                await session.finish()

            async def _receiver() -> None:
                async for ev in session.events():
                    if ev.kind == "audio" and ev.audio:
                        self._hub.publish(
                            self._user_id, self._conversation_id,
                            AudioFrame(kind="audio", run_id=self._run_id, audio=ev.audio, sample_rate=sr),
                        )

            await asyncio.gather(_sender(), _receiver())
        except asyncio.CancelledError:
            # abort 抢占：不再往下合成；speak_end 在 finally 补发让客户端收段
            raise
        except Exception as e:
            logger.warning(
                "run tts synth error user=%s conv=%s run=%s: %s",
                self._user_id, self._conversation_id, self._run_id, e,
            )
        finally:
            if speak_started:
                try:
                    self._hub.publish(
                        self._user_id, self._conversation_id,
                        AudioFrame(kind="speak_end", run_id=self._run_id),
                    )
                except Exception:
                    pass
            if session is not None:
                try:
                    await session.close()
                except Exception:
                    pass
            if slot_held:
                try:
                    lock.release()
                except Exception:
                    pass
            self._registry.pop_if(self._key, self)


# ─────────────────────────── 模块级单例 + 工厂 ───────────────────────────
audio_hub = AudioHub()
speech_scheduler = UserSpeechScheduler()
_synth_registry = SynthRegistry()


def make_run_synthesizer(user_id: str, conversation_id: str, run_id: str) -> RunTtsSynthesizer:
    """建一个绑本 run 的合成器并登记（抢占同对话旧 run）。懒启动，无资源占用直到首句。"""
    synth = RunTtsSynthesizer(
        user_id, conversation_id, run_id, audio_hub, speech_scheduler, _synth_registry,
    )
    _synth_registry.register((user_id, conversation_id), synth)
    return synth
