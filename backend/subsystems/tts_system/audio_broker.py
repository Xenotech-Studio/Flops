"""服务端驱动的 TTS 音频调度与扇出（进程内 in-memory pub/sub）。

翻转原「客户端切句 + 驱动合成」架构：后端在 chat_v2 run 产出 token 的同时自己切句、
调火山合成 PCM，扇出给该对话的所有 /api/ws/audio 订阅者。客户端退化为纯订阅者。

三个协作组件（均运行在 uvicorn 单事件循环上，dict/set 操作之间无 await → 无需加锁）：

- AudioHub：按 (user_id, conversation_id) 维护订阅者队列；publish 把帧 put_nowait 给每个订阅者。
  队列有界：慢客户端丢最旧一帧再塞（音频宁可跳一下也不无限堆内存）。
- UserSpeechScheduler：每用户一把 asyncio.Lock（FIFO 公平）。抢到才「说话」，实现同一用户
  多对话同一时刻只推一路，其余排队。
- RunTtsSynthesizer：绑一个 run。懒启动：首句到达才检查是否有订阅者在线——无则直接停用，
  不连火山、不计费。占用粒度是「agent 循环」而非整个 run：一段连续文本产出（burst）一抢说话档，
  只在「建连 → 合成完毕 → 按已发 PCM 时长延时」期间持有（客户端把 PCM 预排到未来时间线，release
  太早会与下一路叠音；延时 = bytes/(sample_rate*2) 秒）；文本静默超过 grace（进入工具执行等）即
  收火山、放档让别的对话插入，run 内后续 burst 重新抢档——工具执行期不持锁。同一对话新起 run 会
  抢占旧 run（regen 立刻改口）。

隔离原则（试点约束的延续）：TTS 任何异常/超时都不得触碰 LLM 生成——独立 asyncio.Task、
全程 try/except、建连超时降级为静默停用。feed()/finish()/abort() 均为同步非阻塞（只入队 /
只置标志），绝不拖慢 token 循环。
"""
from __future__ import annotations

import asyncio
import enum
import logging
from collections import deque
from dataclasses import dataclass, replace
from typing import Any, Deque, Dict, FrozenSet, List, Optional, Set, Tuple, Union

from subsystems.tts_system.text_alignment import (
    AlignmentUnit,
    SessionAlignmentTracker,
    SpeakableSegment,
    build_alignment_manifest,
    extract_speakable_segments,
    merge_precisions,
)
from subsystems.tts_system.voices import resolve_user_tts_settings
from subsystems.tts_system.volc_client import VolcTTSSession, VolcTTSSettings

logger = logging.getLogger(__name__)

# 切句标点：中英句末 + 逗号/分号 + 换行。命中即把「到此为止」的整句送去合成，尾巴留 buffer 等后续
# token（逗号也切是为压低首帧延迟，火山服务端仍会自行整句韵律合成）。与前端旧 voiceAutoPlay 对齐。
_BOUNDARY_CHARS = frozenset("。！？!?，,；;…\n")

_CONNECT_TIMEOUT = 12.0
_QUEUE_MAXSIZE = 512        # 每订阅者音频帧上限（约几秒 PCM）；满则丢最旧帧
_SENTINEL = object()       # 文本流结束哨兵
# 说话档占用粒度 = 一个 agent 循环（一段连续文本产出），不是整个 run。文本静默超过此值即判定当前
# 循环产出结束（进入工具执行等），收火山、播完、放档让别的对话插入。取值需大于正常句间空隙（连续
# 长回复不断档），小于典型工具执行时长（工具期能及时让位）。这是产品手感参数，可调。
_BURST_IDLE_GRACE = 1.0    # 秒

ConvKey = Tuple[str, str]  # (user_id, conversation_id)
QueueItem = Tuple[str, "AudioFrame"]  # (conversation_id, frame)


@dataclass
class AudioFrame:
    """扇给订阅者的一帧。kind: "speak_start" | "audio" | "speak_end" | "audio_saved" | "channel_status"。

    "audio_saved" 是控制帧（非 PCM）：本 run 某段音频已 mp3+落库，meta 携带 audio 元数据
    （segments/format/sample_rate/encrypted），供前端即时给对应消息注入播放按钮，无需刷新。

    "channel_status" 是控制帧（非 PCM、无 conversation 归属）：告诉本渠道它此刻是否为获胜渠道类型。
    meta = {"active": bool, "suppressed_by": <label>?}——被压制时携带压制方的渠道标签（如
    "mobile_broadcast" / "mobile_single"），前端据此把开关按钮标成"被手机压制"。"""

    kind: str
    run_id: str = ""
    audio: bytes = b""
    sample_rate: int = 24000
    meta: Optional[Dict[str, Any]] = None


# ────────────────────────────── 渠道类型 + 优先级 ──────────────────────────────
class ChannelType(enum.IntEnum):
    """一条音频 WS 连接的类型；数值即优先级（越小越高）。见 docs/tts-global-ws-design.md §1。"""
    MOBILE_BROADCAST = 1   # /api/ws/audio/global，播报模式，interest=ALL
    MOBILE_SINGLE = 2      # /api/ws/audio?conversation_id=X&client=mobile
    DESKTOP = 3            # /api/ws/audio/global，interest=openTabIds
    WEB = 4                # /api/ws/audio?conversation_id=X（无 client 或 client=web）


# 渠道类型 → 前端可读标签（channel_status.suppressed_by 用）。
_CTYPE_LABEL: Dict[ChannelType, str] = {
    ChannelType.MOBILE_BROADCAST: "mobile_broadcast",
    ChannelType.MOBILE_SINGLE: "mobile_single",
    ChannelType.DESKTOP: "desktop",
    ChannelType.WEB: "web",
}

# interest 取 _ALL（该 user 全部对话）或一个 conversation_id 集合。
_ALL = object()
Interest = Union[object, FrozenSet[str], Set[str]]


@dataclass(eq=False)
class Channel:
    """一条已连接的音频 WS。eq=False → 按对象身份入 set / 作 key，interest 可原地替换。"""
    queue: "asyncio.Queue[QueueItem]"
    ctype: ChannelType
    interest: Interest  # _ALL 或 set/frozenset[conversation_id]
    device_id: str = ""  # 可选设备身份（用于日志/诊断与同端重连区分）
    seq: int = 0         # 注册单调序号（同优先级 tie-break）
    last_active_seq: int = 0  # 最近激活/聚焦单调序号（同优先级优先最近活跃设备）
    start_after_seq: Optional[int] = None  # 普通手机只接收本连接注册后开始产出文本的合成段
    active: Optional[bool] = None  # 最近一次已通知本渠道的"是否获胜"状态（None=尚未通知）
    suppressed_by: Optional[str] = None  # 最近一次已通知的压制方标签（active=True 时为 None）

    def wants(self, conversation_id: str) -> bool:
        return self.interest is _ALL or conversation_id in self.interest  # type: ignore[operator]


# ────────────────────────────── AudioHub ──────────────────────────────
class AudioHub:
    """按 user 维护所有音频 WS 渠道，publish 时按**优先级裁决**只投给唯一获胜渠道。

    裁决是每 user 全局的：先按既有渠道优先级（MOBILE_BROADCAST > MOBILE_SINGLE > DESKTOP > WEB），
    同优先级存在多台已启用朗读设备/多连接时，按最近活跃序号选出**唯一**播放渠道，避免多端同时播报。
    is_delivered 同时驱动合成闸门（不合成不会被投递的对话）与投递，避免"合成了没人收"。

    队列项统一为 (conversation_id, frame)：per-conv pump 忽略 conv（它自知），global pump 用它给
    控制帧带上 conversation_id、并让客户端把随后的裸 PCM 归属到该对话。"""

    def __init__(self) -> None:
        self._channels: Dict[str, Set[Channel]] = {}
        self._seq: int = 0
        self._active_bursts: Dict[str, Tuple[str, int]] = {}

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def mark_text(self) -> int:
        """文本到达切句器与 WS 注册共用事件循环内顺序，无需跨设备时钟。"""
        return self._next_seq()

    def begin_burst(self, user_id: str, conversation_id: str, first_text_seq: int) -> None:
        self._active_bursts[user_id] = (conversation_id, first_text_seq)
        self._sync_status(user_id)

    def end_burst(self, user_id: str) -> None:
        self._active_bursts.pop(user_id, None)
        self._sync_status(user_id)

    def register(
        self,
        user_id: str,
        ctype: ChannelType,
        interest: Interest,
        *,
        device_id: str = "",
        fresh_only: bool = False,
    ) -> Channel:
        q: "asyncio.Queue[QueueItem]" = asyncio.Queue(maxsize=_QUEUE_MAXSIZE)
        seq = self._next_seq()
        ch = Channel(
            queue=q,
            ctype=ctype,
            interest=interest,
            device_id=device_id.strip()[:128],
            seq=seq,
            last_active_seq=seq,
            start_after_seq=seq if fresh_only and ctype == ChannelType.MOBILE_SINGLE else None,
        )
        self._channels.setdefault(user_id, set()).add(ch)
        # 新渠道加入可能改变本 user 的获胜渠道；同步各渠道的 channel_status。新渠道 active=None，
        # 必得一帧初始状态（即便获胜方未变——如 Mobile 在场时新连的 Desktop 立刻收到 suppressed）。
        self._sync_status(user_id)
        return ch

    def unregister(self, user_id: str, ch: Channel) -> None:
        s = self._channels.get(user_id)
        if s is not None:
            s.discard(ch)
            if not s:
                self._channels.pop(user_id, None)
            else:
                # 有渠道退出可能让获胜方回落（如 Mobile 断开 → Desktop 变 winner）；通知留存渠道。
                self._sync_status(user_id)

    def update_interest(self, user_id: str, ch: Channel, interest: Interest) -> None:
        ch.interest = interest
        self._sync_status(user_id)

    def activate(self, user_id: str, ch: Channel) -> None:
        """客户端窗口聚焦/可见时上报活跃：仅在同优先级渠道间打破平局，绝不越级覆盖高优先级渠道。"""
        s = self._channels.get(user_id)
        if not s or ch not in s:
            return
        ch.last_active_seq = self._next_seq()
        self._sync_status(user_id)

    def _winning_channel(
        self, user_id: str, *, text_seq: Optional[int] = None
    ) -> Optional[Channel]:
        """在可接收该段的渠道里按原有优先级和最近活跃顺序裁决。"""
        return min(
            (
                ch for ch in self._channels.get(user_id, ())
                if text_seq is None or ch.start_after_seq is None or text_seq > ch.start_after_seq
            ),
            key=lambda ch: (ch.ctype, -ch.last_active_seq, -ch.seq),
            default=None,
        )

    def _recipient(self, user_id: str, conversation_id: str, text_seq: Optional[int]) -> Optional[Channel]:
        winner = self._winning_channel(user_id, text_seq=text_seq)
        if winner is not None and winner.wants(conversation_id):
            return winner
        return None

    def _playback_channel(self, user_id: str) -> Optional[Channel]:
        burst = self._active_bursts.get(user_id)
        return self._recipient(user_id, *burst) if burst is not None else self._winning_channel(user_id)

    def is_winner(self, user_id: str, ch: Channel) -> bool:
        return self._playback_channel(user_id) is ch

    def stop_target(
        self, user_id: str, ch: Channel, conversation_id: Optional[str],
    ) -> Tuple[bool, Optional[str]]:
        """播放期间只允许实际接收端停止当前段，空闲时沿用获胜端的停止权限。"""
        burst = self._active_bursts.get(user_id)
        if burst is not None:
            active_conversation, _ = burst
            return self.is_winner(user_id, ch) and conversation_id in (None, active_conversation), active_conversation
        # 新协议手机空闲时还没有获得任何段，不能停止其他设备等待接力的旧段。
        allowed = ch.start_after_seq is None and self.is_winner(user_id, ch)
        return allowed, conversation_id

    def _sync_status(self, user_id: str) -> None:
        winner = self._playback_channel(user_id)
        suppressor = _CTYPE_LABEL.get(winner.ctype) if winner is not None else None
        for ch in self._channels.get(user_id, ()):  # type: ignore[union-attr]
            active = ch is winner
            expected_sup = None if active else suppressor
            if ch.active is active and ch.suppressed_by == expected_sup:
                continue
            ch.active = active
            ch.suppressed_by = expected_sup
            meta: Dict[str, Any] = {"active": active}
            if not active and suppressor:
                meta["suppressed_by"] = suppressor
            self._enqueue(ch, ("", AudioFrame(kind="channel_status", meta=meta)))

    @staticmethod
    def _enqueue(ch: Channel, item: QueueItem) -> None:
        """入队一项到某渠道；满则丢最旧一项再塞（与 publish 的背压策略一致）。"""
        try:
            ch.queue.put_nowait(item)
        except asyncio.QueueFull:
            try:
                ch.queue.get_nowait()
                ch.queue.put_nowait(item)
            except Exception:
                pass

    def _winning_ctype(self, user_id: str) -> Optional[ChannelType]:
        winner = self._winning_channel(user_id)
        return winner.ctype if winner is not None else None

    def is_delivered(self, user_id: str, conversation_id: str, *, text_seq: Optional[int] = None) -> bool:
        """按该段首文本序号判断合成结果是否有接收端。"""
        return self._recipient(user_id, conversation_id, text_seq) is not None

    def publish(self, user_id: str, conversation_id: str, frame: AudioFrame) -> None:
        # 回放元数据沿用原投递路径。
        if frame.kind == "audio_saved":
            winner = self._recipient(user_id, conversation_id, None)
        else:
            burst = self._active_bursts.get(user_id)
            if burst is not None and burst[0] != conversation_id:
                return
            # 缺少段边界的实时音频对新协议手机默认静默。
            winner = self._recipient(user_id, conversation_id, burst[1] if burst is not None else 0)
        if winner is None:
            return
        # 慢客户端：_enqueue 丢最旧一帧腾位再塞（丢音频而非丢连接/堆内存）
        self._enqueue(winner, (conversation_id, frame))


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

    def abort_conv(self, user_id: str, conversation_id: str) -> bool:
        """强制停某用户某对话的当前合成器（用户点「停止朗读」）。返回是否命中。"""
        synth = self._by_conv.get((user_id, conversation_id))
        if synth is None:
            return False
        synth.abort()  # abort 内会 pop_if 自己出表
        return True

    def abort_user(self, user_id: str) -> int:
        """强制停某用户所有对话的当前合成器（stop_playback 未带 conversation_id 时的兜底）。
        遍历快照，abort 期间 pop_if 改表安全。返回命中数。"""
        hit = 0
        for (uid, _cid), synth in list(self._by_conv.items()):
            if uid == user_id:
                synth.abort()
                hit += 1
        return hit


def _resolve_tts_settings_for_conv(user_id: str, conversation_id: Optional[str]) -> VolcTTSSettings:
    try:
        return resolve_user_tts_settings(user_id, conversation_id=conversation_id)
    except TypeError:
        return resolve_user_tts_settings(user_id)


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
        k_conv: Optional[bytes] = None,
    ) -> None:
        self._user_id = user_id
        self._conversation_id = conversation_id
        self._run_id = run_id
        self._hub = hub
        self._scheduler = scheduler
        self._registry = registry
        self._key: ConvKey = (user_id, conversation_id)
        self._k_conv = k_conv                # 加密对话本 run 的 32B K_conv（非加密=None），落库加密 mp3 用

        self._buf = ""                       # 未成句的尾巴（切句用）
        self._buf_text_seq = 0               # 未成句文本中首个 token 的序号
        self._buf_raw_start_u16 = 0          # 当前 _buf 在当前 block 中的 UTF-16 起点
        self._block_idx = 0                  # 当前正文块序号（工具调用后递进，匹配 UI coalesced text blocks）
        self._block_raw_u16 = 0              # 当前 block 已累计原始文本 UTF-16 长度
        self._raw_blocks: List[str] = [""]   # 每个 text block 的原始 Markdown 文本（用于对齐哈希与偏移）
        self._in_fence: Optional[Tuple[str, int]] = None  # 跨行流式围栏代码块状态
        self._line_buf = ""                  # 行缓冲，用于精准检测流式代码块开关
        self._text_q: "asyncio.Queue[Any]" = asyncio.Queue()  # (spoken_text, 首 token 序号) 或 _SENTINEL
        self._seg_meta_q: "Deque[SpeakableSegment]" = deque() # 与 _text_q 一一对应的 SpeakableSegment 元信息
        self._started = False                # drain task 已起
        self._disabled = False               # 无订阅者 / 未配置 / 出错 → 停用
        self._finished_feeding = False       # 文本流已收尾
        self._aborted = False                # 被同对话新 run 抢占
        self._task: "Optional[asyncio.Task[None]]" = None

        # 音频落库与对齐累积（跨 burst 合并）：每 burst 合成完 → mp3 + alignment → COS → 挂到 assistant 消息。
        self._persist_audio: Optional[bool] = None   # None=未判定；_run 里查一次（非加密/加密均支持）
        self._audio_urls: List[str] = []             # 本 run 已上传的各 burst 音频 URL（累积）
        self._burst_durations_ms: List[int] = []     # 每个已上传 burst 的时长（ms）
        self._all_units: List[AlignmentUnit] = []    # 跨 burst 累积的音文对齐单元
        self._burst_precisions: List[str] = []       # 每个 burst 的对齐精度
        self._burst_counter = 0                      # 已启动的 burst/segment 编号（0, 1, 2...）
        self._active_tracker: Optional[SessionAlignmentTracker] = None
        self._persist_lock = asyncio.Lock()          # 串行化各 burst 的编码/上传/落库，保证 segment 有序
        self._persist_tasks: "Set[asyncio.Task[None]]" = set()  # 持有 fire-and-forget 落库任务引用，防 GC

    @staticmethod
    def _utf16_len(s: str) -> int:
        return len(s.encode("utf-16-le")) // 2

    def next_block(self) -> None:
        """工具调用后切到下一个正文块，保证多段 text block 与前端气泡 block_idx 一一对应。"""
        if self._disabled or self._aborted or self._finished_feeding:
            return
        if self._buf.strip():
            self._flush_buffer(self._buf_text_seq)
        else:
            self._buf = ""
        if self._raw_blocks[self._block_idx]:
            self._block_idx += 1
            self._raw_blocks.append("")
            self._block_raw_u16 = 0
            self._buf_raw_start_u16 = 0
            self._in_fence = None
            self._line_buf = ""

    # -------- 供 server.py / flops_runner.py 调用（同步非阻塞，token 循环里安全）--------
    def feed(self, token: str) -> None:
        """喂一个 LLM 文本 token（可为半句/多句）。清洗 Markdown 后按句入队，同时保留原文 UTF-16 偏移。"""
        if self._disabled or self._aborted or self._finished_feeding or not token:
            return
        text_seq = self._hub.mark_text()
        self._raw_blocks[self._block_idx] += token
        if not self._buf:
            self._buf_raw_start_u16 = self._block_raw_u16
            self._buf_text_seq = text_seq
        elif not self._buf.strip():
            self._buf_text_seq = text_seq
        self._buf += token
        self._block_raw_u16 += self._utf16_len(token)

        # 流式围栏代码块保护：处于 ``` / ~~~ 内时不喂给火山，等闭合后再切句
        if "```" in self._buf or "~~~" in self._buf or self._in_fence is not None:
            if "\n" not in self._buf:
                return
            lines = self._buf.splitlines(keepends=True)
            # 保留最后一行（可能未换行完成）
            if not self._buf.endswith("\n"):
                tail = lines.pop()
            else:
                tail = ""
            consumed_len = 0
            for ln in lines:
                ln_u16 = self._utf16_len(ln)
                st = ln.strip()
                m = None
                if st.startswith("```") or st.startswith("~~~"):
                    marker = st[:3]
                    cnt = 0
                    while cnt < len(st) and st[cnt] == marker[0]:
                        cnt += 1
                    rest = st[cnt:].strip()
                    m = (marker[0], cnt, rest)
                if self._in_fence is not None:
                    if m and m[0] == self._in_fence[0] and m[1] >= self._in_fence[1] and not m[2]:
                        self._in_fence = None
                elif m is not None:
                    self._in_fence = (m[0], m[1])
                else:
                    self._enqueue_raw_chunk(ln, self._buf_raw_start_u16 + consumed_len, self._buf_text_seq)
                consumed_len += ln_u16
            self._buf = tail
            self._buf_raw_start_u16 += consumed_len
            self._buf_text_seq = text_seq
            return

        idx = self._last_boundary_index(self._buf)
        if idx >= 0:
            complete = self._buf[: idx + 1]
            rem = self._buf[idx + 1 :]
            complete_u16 = self._utf16_len(complete)
            self._enqueue_raw_chunk(complete, self._buf_raw_start_u16, self._buf_text_seq)
            self._buf = rem
            self._buf_raw_start_u16 += complete_u16
            self._buf_text_seq = text_seq

    def _flush_buffer(self, text_seq: int) -> None:
        tail = self._buf
        start_u16 = self._buf_raw_start_u16
        self._buf = ""
        if self._in_fence is None and tail.strip():
            self._enqueue_raw_chunk(tail, start_u16, text_seq)

    def finish(self) -> None:
        """文本流结束：把残余半句也入队，再放哨兵通知合成侧收尾。"""
        if self._disabled or self._aborted or self._finished_feeding:
            return
        self._finished_feeding = True
        self._flush_buffer(self._buf_text_seq)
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
    def _enqueue_raw_chunk(self, raw_chunk: str, base_u16: int, text_seq: int) -> None:
        segs = extract_speakable_segments(raw_chunk, block_idx=self._block_idx)
        for seg in segs:
            adjusted = SpeakableSegment(
                block_idx=self._block_idx,
                para_idx=seg.para_idx,
                raw_start=base_u16 + seg.raw_start,
                raw_end=base_u16 + seg.raw_end,
                spoken_text=seg.spoken_text,
                char_map=[base_u16 + o for o in seg.char_map],
            )
            self._enqueue_segment(adjusted, text_seq)

    def _enqueue_segment(self, seg: SpeakableSegment, text_seq: int) -> None:
        t = seg.spoken_text.strip()
        if not t:
            return
        try:
            self._seg_meta_q.append(seg)
            self._text_q.put_nowait((t, text_seq))
        except Exception:
            if self._seg_meta_q:
                self._seg_meta_q.pop()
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
        """独立 drain task：以「agent 循环」为占用粒度，逐个 burst 抢档合成、播完放档。

        一个 run 可能含多个 agent 循环（每次工具调用前后各一段文本产出）。一段连续文本产出 = 一个
        burst：首句到达才抢说话档 + 建连火山，边收句边合成扇出；文本静默超过 grace（进入工具执行等）
        即收尾火山、按播放时长压锁后释放，让别的对话插入；本 run 后续 burst 重新抢档。收到 _SENTINEL
        表示整 run 收尾。抢档推迟到每个 burst 首句，工具执行期不持锁。全程与 LLM 隔离。
        """
        lock = self._scheduler.slot(self._user_id)
        try:
            first = await self._text_q.get()
            if first is _SENTINEL or self._aborted:
                return
            _, first_text_seq = first
            # 只有旧段被截止线挡住时，仍保留同一 run 后续段的机会。
            if not (
                self._hub.is_delivered(self._user_id, self._conversation_id, text_seq=first_text_seq)
                or self._hub.is_delivered(self._user_id, self._conversation_id)
            ):
                self._disabled = True
                return
            settings = await asyncio.to_thread(
                _resolve_tts_settings_for_conv, self._user_id, self._conversation_id,
            )
            if not settings.configured:
                self._disabled = True
                return
            sr = int(settings.sample_rate)

            # 本对话是否落库音频（功能开 + 会话存在；加密对话须有 K_conv 才落，落库时加密 mp3）。
            # 整 run 判一次，放线程里查（读 conv）。
            if self._persist_audio is None:
                try:
                    from subsystems.tts_system import audio_persist
                    self._persist_audio = await asyncio.to_thread(
                        audio_persist.should_persist, self._conversation_id, self._k_conv is not None,
                    )
                except Exception:
                    self._persist_audio = False

            while not self._aborted and not self._disabled:
                first_text, first_text_seq = first
                first_seg = (
                    self._seg_meta_q.popleft()
                    if self._seg_meta_q
                    else SpeakableSegment(
                        block_idx=self._block_idx,
                        para_idx=0,
                        raw_start=0,
                        raw_end=len(str(first_text)),
                        spoken_text=str(first_text),
                    )
                )
                run_done = await self._synthesize_burst(lock, settings, sr, first_seg, first_text_seq)
                if run_done or self._disabled or self._aborted:
                    break
                # 结束标记可能已被发送侧读走，随后接收侧才报错。
                if self._finished_feeding and self._text_q.empty():
                    break
                # 工具执行期间不持锁，等下一段首句或整个 run 的结束标记。
                first = await self._text_q.get()
                if first is _SENTINEL:
                    break
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(
                "run tts loop error user=%s conv=%s run=%s: %s",
                self._user_id, self._conversation_id, self._run_id, e,
            )
        finally:
            self._registry.pop_if(self._key, self)

    def _spawn_audio_persist(
        self,
        pcm: bytes,
        sr: int,
        *,
        burst_units: List[AlignmentUnit],
        burst_precision: str,
        speaker: str,
        speech_rate: int,
    ) -> None:
        """后台落库一段 burst 音频与累积音文映射（fire-and-forget）。_persist_lock 串行化，保证多 burst 的
        segment 与对齐单元顺序累积；异常全吞，绝不影响 TTS/LLM。"""
        raw_blocks_snapshot = list(self._raw_blocks)
        burst_dur_ms = int(round(len(pcm) / (max(1, sr) * 2) * 1000.0))

        async def _job() -> None:
            try:
                from subsystems.tts_system import audio_persist
                async with self._persist_lock:
                    seg_idx = len(self._audio_urls)
                    unit_offset = len(self._all_units)
                    reindexed_units = [
                        AlignmentUnit(
                            unit_idx=unit_offset + i,
                            seg_idx=seg_idx,
                            block_idx=u.block_idx,
                            para_idx=u.para_idx,
                            raw_start=u.raw_start,
                            raw_end=u.raw_end,
                            start_ms=u.start_ms,
                            end_ms=u.end_ms,
                            precision=u.precision,
                        )
                        for i, u in enumerate(burst_units)
                    ]
                    candidate_units = list(self._all_units) + reindexed_units
                    candidate_durs = list(self._burst_durations_ms) + [burst_dur_ms]
                    candidate_precs = list(self._burst_precisions) + [burst_precision]
                    manifest = (
                        build_alignment_manifest(
                            blocks=raw_blocks_snapshot,
                            speaker=speaker,
                            speech_rate=speech_rate,
                            segment_durations_ms=candidate_durs,
                            units=candidate_units,
                            precision=merge_precisions(candidate_precs),
                        )
                        if candidate_units
                        else None
                    )
                    audio_meta = await audio_persist.persist_burst_audio(
                        self._user_id,
                        self._conversation_id,
                        self._run_id,
                        pcm,
                        sr,
                        self._audio_urls,
                        self._k_conv,
                        alignment_manifest=manifest,
                        durations_ms=candidate_durs,
                        speaker=speaker,
                        speech_rate=speech_rate,
                    )
                    if audio_meta:
                        self._audio_urls = list(audio_meta.get("segments") or [])
                        self._burst_durations_ms = candidate_durs
                        self._all_units = candidate_units
                        self._burst_precisions = candidate_precs
                        # 落库完成 → 推 audio_saved 控制帧给本对话订阅者，前端即时点亮播放按钮（不用刷新）
                        try:
                            self._hub.publish(
                                self._user_id, self._conversation_id,
                                AudioFrame(kind="audio_saved", run_id=self._run_id, meta=audio_meta),
                            )
                        except Exception:
                            pass
            except Exception as e:
                logger.warning(
                    "tts audio persist task error conv=%s run=%s: %s",
                    self._conversation_id, self._run_id, e,
                )
        t = asyncio.create_task(_job())
        self._persist_tasks.add(t)
        t.add_done_callback(self._persist_tasks.discard)

    async def _feed_burst(
        self,
        first_seg: SpeakableSegment,
        session: Optional[VolcTTSSession],
    ) -> bool:
        """按静默窗口收尾；没有接收端时也用相同边界丢弃旧段。"""
        tracker = self._active_tracker
        if session is not None:
            if tracker is not None:
                tracker.record_fed(first_seg)
            await session.send_text(first_seg.spoken_text)
        saw_sentinel = False
        while True:
            try:
                item = await asyncio.wait_for(self._text_q.get(), timeout=_BURST_IDLE_GRACE)
            except asyncio.TimeoutError:
                break
            if item is _SENTINEL:
                saw_sentinel = True
                break
            seg = self._seg_meta_q.popleft() if self._seg_meta_q else None
            if session is not None:
                text, _ = item
                if tracker is not None:
                    tracker.record_fed(
                        seg
                        if seg is not None
                        else SpeakableSegment(
                            block_idx=self._block_idx,
                            para_idx=0,
                            raw_start=0,
                            raw_end=len(str(text)),
                            spoken_text=str(text),
                        )
                    )
                await session.send_text(str(text))
        if session is not None:
            await session.finish()
        return saw_sentinel

    async def _synthesize_burst(
        self, lock: asyncio.Lock, settings: VolcTTSSettings, sr: int, first_seg: SpeakableSegment, first_text_seq: int
    ) -> bool:
        """跑一个 agent 循环的合成：抢档 → 建连 → 发文本（含 first_seg）→ 静默 grace 收尾 → 播放
        延时 → 放档。返回 True 表示本 burst 末尾收到 _SENTINEL（整 run 结束）。"""
        session: Optional[VolcTTSSession] = None
        slot_held = False
        burst_started = False
        speak_started = False
        cancelled = False        # 被 abort（regen 抢占）→ 收尾跳过播放延时，让新 run 立刻接手
        total_bytes = 0          # 本 burst 已扇出的 PCM 总字节数，用于按播放时长延时放档
        burst_pcm: List[bytes] = []  # 本 burst 扇出的 PCM（仅落库开启时累积），burst 结束后编码上传
        burst_seg_idx = self._burst_counter
        tracker = SessionAlignmentTracker(seg_idx=burst_seg_idx, sample_rate=sr)
        try:
            # 抢说话档：一个 burst 一抢。首句已在队列、马上建连合成。
            await lock.acquire()
            slot_held = True
            # 抢到档可能已排队很久：再确认订阅者仍在、未被抢占
            if self._aborted:
                return False
            if not self._hub.is_delivered(self._user_id, self._conversation_id, text_seq=first_text_seq):
                if not self._hub.is_delivered(self._user_id, self._conversation_id):
                    self._disabled = True
                    return False
                # 只有恢复连接的手机想听，整段跳过。让其他对话先用说话档。
                lock.release()
                slot_held = False
                return await self._feed_burst(first_seg, None)
            # 每个 burst 抢档前刷新一次对话/账号级 TTS 设置（对话中途切语速后，下一个 burst 即用新语速合成）
            try:
                fresh_settings = await asyncio.to_thread(
                    _resolve_tts_settings_for_conv, self._user_id, self._conversation_id,
                )
                if fresh_settings.configured:
                    settings = fresh_settings
                    sr = int(settings.sample_rate)
                    tracker = SessionAlignmentTracker(seg_idx=burst_seg_idx, sample_rate=sr)
            except Exception:
                pass
            self._burst_counter += 1
            self._hub.begin_burst(self._user_id, self._conversation_id, first_text_seq)
            burst_started = True
            rid = str(getattr(settings, "resource_id", "") or "")
            use_subtitle = "2.0" in rid.lower()
            burst_settings: VolcTTSSettings = (
                replace(settings, enable_subtitle=use_subtitle)
                if type(settings) is VolcTTSSettings
                else settings
            )
            session = VolcTTSSession(burst_settings, uid=self._user_id)
            await asyncio.wait_for(session.connect(), timeout=_CONNECT_TIMEOUT)

            self._hub.publish(
                self._user_id, self._conversation_id,
                AudioFrame(
                    kind="speak_start",
                    run_id=self._run_id,
                    sample_rate=sr,
                    meta={
                        "seg": burst_seg_idx,
                        "speech_rate": int(getattr(settings, "speech_rate", 0) or 0),
                    },
                ),
            )
            speak_started = True

            async def _receiver() -> None:
                nonlocal total_bytes
                seen_subtitle_in_burst = False
                seen_sentence_event = False
                async for ev in session.events():
                    if ev.kind == "audio" and ev.audio:
                        total_bytes += len(ev.audio)
                        tracker.on_audio_bytes(len(ev.audio))
                        self._hub.publish(
                            self._user_id, self._conversation_id,
                            AudioFrame(kind="audio", run_id=self._run_id, audio=ev.audio, sample_rate=sr),
                        )
                        if self._persist_audio:
                            burst_pcm.append(ev.audio)  # 落库用：攒本 burst 全部 PCM
                    elif ev.kind == "sentence_start":
                        seen_sentence_event = True
                        tracker.on_sentence_start()
                    elif ev.kind == "sentence_end":
                        seen_sentence_event = True
                        tracker.on_sentence_end(ev.text)
                    elif ev.kind == "subtitle":
                        seen_subtitle_in_burst = True
                        live_units = tracker.on_subtitle(ev.text, ev.payload)
                        if live_units:
                            self._hub.publish(
                                self._user_id,
                                self._conversation_id,
                                AudioFrame(
                                    kind="speak_sync",
                                    run_id=self._run_id,
                                    meta={"seg": burst_seg_idx, "units": [u.to_dict() for u in live_units]},
                                ),
                            )
                # 若服务端下发了句边界(350/351)但无 subtitle(364)（如语言不支持），仍用 PCM 句界补发同步提示
                if not seen_subtitle_in_burst and seen_sentence_event and total_bytes > 0:
                    fb_units, _ = tracker.finalize()
                    if fb_units:
                        self._hub.publish(
                            self._user_id,
                            self._conversation_id,
                            AudioFrame(
                                kind="speak_sync",
                                run_id=self._run_id,
                                meta={"seg": burst_seg_idx, "units": [u.to_dict() for u in fb_units]},
                            ),
                        )

            self._active_tracker = tracker
            sender = asyncio.create_task(self._feed_burst(first_seg, session))
            receiver = asyncio.create_task(_receiver())
            try:
                saw_sentinel, _ = await asyncio.gather(sender, receiver)
            finally:
                self._active_tracker = None
                # gather 遇异常会先返回，释放说话档前必须等同段另一侧停下。
                for task in (sender, receiver):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(sender, receiver, return_exceptions=True)
            # 本 burst 合成完：后台编码 mp3 + 音文映射 + 上传 COS + 挂到 assistant 消息（不占说话档）。
            if self._persist_audio and burst_pcm:
                final_units, final_precision = tracker.finalize()
                self._spawn_audio_persist(
                    b"".join(burst_pcm),
                    sr,
                    burst_units=final_units,
                    burst_precision=final_precision,
                    speaker=str(getattr(settings, "speaker", "") or ""),
                    speech_rate=int(getattr(settings, "speech_rate", 0) or 0),
                )
            return saw_sentinel
        except asyncio.CancelledError:
            cancelled = True
            if self._persist_audio and burst_pcm:
                final_units, final_precision = tracker.finalize()
                self._spawn_audio_persist(
                    b"".join(burst_pcm),
                    sr,
                    burst_units=final_units,
                    burst_precision=final_precision,
                    speaker=str(getattr(settings, "speaker", "") or ""),
                    speech_rate=int(getattr(settings, "speech_rate", 0) or 0),
                )
            raise
        except Exception as e:
            logger.warning(
                "run tts synth error user=%s conv=%s run=%s: %s",
                self._user_id, self._conversation_id, self._run_id, e,
            )
            return False
        finally:
            if speak_started:
                try:
                    self._hub.publish(
                        self._user_id, self._conversation_id,
                        AudioFrame(kind="speak_end", run_id=self._run_id),
                    )
                except Exception:
                    pass
            try:
                if session is not None:
                    try:
                        await session.close()
                    except Exception:
                        pass
                # 服务端可能比客户端更早收完音频，按 PCM 时长延迟放档。
                if total_bytes > 0 and not cancelled:
                    await asyncio.sleep(total_bytes / (sr * 2))
            finally:
                if slot_held:
                    try:
                        if burst_started:
                            self._hub.end_burst(self._user_id)
                    finally:
                        lock.release()


# ─────────────────────────── 模块级单例 + 工厂 ───────────────────────────
audio_hub = AudioHub()
speech_scheduler = UserSpeechScheduler()
_synth_registry = SynthRegistry()


def make_run_synthesizer(
    user_id: str, conversation_id: str, run_id: str, k_conv: Optional[bytes] = None,
) -> RunTtsSynthesizer:
    """建一个绑本 run 的合成器并登记（抢占同对话旧 run）。懒启动，无资源占用直到首句。

    k_conv：加密对话本 run 的 32B K_conv（非加密对话为 None）；落库时用它加密 mp3。"""
    synth = RunTtsSynthesizer(
        user_id, conversation_id, run_id, audio_hub, speech_scheduler, _synth_registry,
        k_conv=k_conv,
    )
    _synth_registry.register((user_id, conversation_id), synth)
    return synth


def abort_playback(user_id: str, conversation_id: Optional[str] = None) -> int:
    """用户主动「停止朗读」（前端 stop_playback 控制帧）：abort 指定对话（或该用户全部）的当前
    合成器 → 令其 drain task 收到 CancelledError：跳过播放延时、立即释放说话档，排队里下一个对话
    立刻开说；burst 的 finally 补发 speak_end，前端据此落播放态。返回被 abort 的合成器数。"""
    if conversation_id:
        return 1 if _synth_registry.abort_conv(user_id, str(conversation_id)) else 0
    return _synth_registry.abort_user(user_id)
