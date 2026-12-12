"""火山引擎豆包流式语音识别会话客户端。

用法(中转端点 / 测试脚本共用):

    session = VolcASRSession(VolcASRSettings.from_config(), uid="steven")
    await session.connect()
    await session.send_audio(pcm_chunk)          # 16kHz/16bit/mono pcm_s16le,建议 200ms 一片
    await session.finish()                       # 发空负包标记结束
    async for ev in session.events():            # ASREvent,直到 is_last
        ...
    await session.close()

发送与接收是独立的,可以(也应该)并发跑:边 send_audio 边消费 events()。
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional, Union, cast

from subsystems.asr_system import volc_protocol as proto

logger = logging.getLogger(__name__)

def _empty_str_list() -> List[str]:
    return []


def _empty_utterance_list() -> List["ASRUtterance"]:
    return []


DEFAULT_WS_URL = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
DEFAULT_RESOURCE_ID = "volc.seedasr.sauc.duration"  # 豆包流式语音识别 2.0 小时版

# 16kHz * 16bit * mono,200ms ≈ 6400 字节(官方建议双向流式 200ms 分包性能最优)
RECOMMENDED_CHUNK_BYTES = 6400


def _cfg(name: str, default: Optional[str] = None) -> Optional[str]:
    """config.py 优先,环境变量回退(与仓库其它模块取配置的惯例一致)。"""
    try:
        import config

        v = getattr(config, name, None)
        if v not in (None, ""):
            return cast(str, v)
    except ImportError:
        pass
    return os.getenv(name, default)


@dataclass
class VolcASRSettings:
    api_key: str = ""
    app_key: str = ""
    access_key: str = ""
    resource_id: str = DEFAULT_RESOURCE_ID
    ws_url: str = DEFAULT_WS_URL
    hotwords: List[str] = field(default_factory=_empty_str_list)
    # 二遍识别(仅 bigmodel_async 链路):definite 分句经 nostream 模型重识别,准确率更高
    enable_nonstream: bool = True
    # 强制判停静音窗口 ms(默认 800,最小 200);越小判停越快、二遍结果出得越早
    end_window_size: int = 800

    @classmethod
    def from_config(cls) -> "VolcASRSettings":
        hotwords_raw: Union[str, List[str]] = _cfg("VOLC_ASR_HOTWORDS") or []
        hotwords: List[str] = (
            [w.strip() for w in hotwords_raw.split(",") if w.strip()]
            if isinstance(hotwords_raw, str)
            else hotwords_raw
        )
        return cls(
            api_key=str(_cfg("VOLC_ASR_API_KEY", "") or "").strip(),
            app_key=str(_cfg("VOLC_ASR_APP_KEY", "") or "").strip(),
            access_key=str(_cfg("VOLC_ASR_ACCESS_KEY", "") or "").strip(),
            resource_id=str(_cfg("VOLC_ASR_RESOURCE_ID", DEFAULT_RESOURCE_ID) or DEFAULT_RESOURCE_ID),
            ws_url=str(_cfg("VOLC_ASR_WS_URL", DEFAULT_WS_URL) or DEFAULT_WS_URL),
            hotwords=list(hotwords),
        )

    @property
    def auth_mode(self) -> str:
        """当前生效的鉴权方式：api_key（新版单 Key，日常默认）| legacy（旧双凭据，紧急回滚）| none。"""
        if self.api_key:
            return "api_key"
        if self.app_key and self.access_key:
            return "legacy"
        return "none"

    @property
    def configured(self) -> bool:
        return self.auth_mode != "none"


@dataclass
class ASRUtterance:
    text: str
    definite: bool
    start_time: int
    end_time: int


@dataclass
class ASREvent:
    """一次服务端回包归一化后的事件。"""

    kind: str  # "result" | "error"
    text: str = ""  # result_type=full 时为当前全量文本
    utterances: List[ASRUtterance] = field(default_factory=_empty_utterance_list)
    is_last: bool = False
    error_code: Optional[int] = None
    error_message: str = ""


class VolcASRError(Exception):
    def __init__(self, code: Optional[int], message: str):
        super().__init__(f"volc asr error {code}: {message}")
        self.code = code
        self.message = message


async def _ws_connect(url: str, headers: Dict[str, str]):
    """websockets 新旧 API 兼容:>=14 用 additional_headers,旧版用 extra_headers。"""
    import websockets

    try:
        return await websockets.connect(url, additional_headers=headers, max_size=10 * 1024 * 1024)
    except TypeError:
        return await websockets.connect(url, extra_headers=headers, max_size=10 * 1024 * 1024)


class VolcASRSession:
    def __init__(self, settings: VolcASRSettings, *, uid: str = "", connect_timeout: float = 10.0):
        self.settings = settings
        self.uid = uid
        self.connect_timeout = connect_timeout
        self.connect_id = str(uuid.uuid4())
        self.request_id = str(uuid.uuid4())
        self.logid: str = ""
        self._ws = None
        self._seq = 1
        self._finished = False

    def _build_config(self) -> Dict[str, Any]:
        request: Dict[str, Any] = {
            "model_name": "bigmodel",
            "enable_punc": True,
            "enable_itn": True,
            "show_utterances": True,
            "result_type": "full",
            "end_window_size": int(self.settings.end_window_size),
        }
        if self.settings.enable_nonstream and "bigmodel_async" in self.settings.ws_url:
            request["enable_nonstream"] = True
        if self.settings.hotwords:
            import json as _json

            request["corpus"] = {
                "context": _json.dumps(
                    {"hotwords": [{"word": w} for w in self.settings.hotwords]},
                    ensure_ascii=False,
                )
            }
        cfg: Dict[str, Any] = {
            "audio": {"format": "pcm", "codec": "raw", "rate": 16000, "bits": 16, "channel": 1},
            "request": request,
        }
        if self.uid:
            cfg["user"] = {"uid": self.uid}
        return cfg

    def _build_headers(self) -> Dict[str, str]:
        """构造握手鉴权头：配置了 api_key 时只发 X-Api-Key，绝不混发旧版双头。"""
        headers: Dict[str, str] = {
            "X-Api-Resource-Id": self.settings.resource_id,
            "X-Api-Connect-Id": self.connect_id,
            "X-Api-Request-Id": self.request_id,
        }
        if self.settings.api_key:
            headers["X-Api-Key"] = self.settings.api_key
        else:
            headers["X-Api-App-Key"] = self.settings.app_key
            headers["X-Api-Access-Key"] = self.settings.access_key
        return headers

    async def connect(self) -> None:
        if not self.settings.configured:
            raise VolcASRError(
                None,
                "VOLC_ASR_API_KEY（或回滚用 VOLC_ASR_APP_KEY / VOLC_ASR_ACCESS_KEY）未配置",
            )
        headers = self._build_headers()
        self._ws = await asyncio.wait_for(
            _ws_connect(self.settings.ws_url, headers), timeout=self.connect_timeout
        )
        try:
            resp_headers = getattr(self._ws, "response_headers", None) or getattr(
                getattr(self._ws, "response", None), "headers", None
            )
            if resp_headers:
                self.logid = resp_headers.get("X-Tt-Logid", "") or ""
        except Exception:
            pass
        await self._ws.send(proto.build_full_client_request(self._build_config(), sequence=self._seq))
        logger.info(
            "volc asr connected, auth=%s logid=%s connect_id=%s",
            self.settings.auth_mode,
            self.logid,
            self.connect_id,
        )

    async def send_audio(self, pcm: bytes) -> None:
        if self._ws is None or self._finished:
            return
        self._seq += 1
        await self._ws.send(proto.build_audio_frame(pcm, sequence=self._seq, is_last=False))

    async def finish(self) -> None:
        """发最后一包(空音频、负 sequence),通知服务端音频结束。"""
        if self._ws is None or self._finished:
            return
        self._finished = True
        self._seq += 1
        await self._ws.send(proto.build_audio_frame(b"", sequence=self._seq, is_last=True))

    async def events(self) -> AsyncIterator[ASREvent]:
        """消费服务端回包直到最终包/连接关闭。错误帧抛 VolcASRError。"""
        if self._ws is None:
            return
        while True:
            try:
                raw = await self._ws.recv()
            except Exception:
                return  # 连接关闭(正常结束后服务端会关)
            if not isinstance(raw, (bytes, bytearray)):
                continue
            frame = proto.parse_server_frame(bytes(raw))
            if frame.kind == "error":
                raise VolcASRError(frame.error_code, frame.error_message)
            if frame.kind != "result":
                continue
            result = frame.result
            utterances = [
                ASRUtterance(
                    text=str(u.get("text", "")),
                    definite=bool(u.get("definite", False)),
                    start_time=int(u.get("start_time", 0) or 0),
                    end_time=int(u.get("end_time", 0) or 0),
                )
                for u in cast(List[Dict[str, Any]], result.get("utterances") or [])
                if isinstance(u, dict)  # pyright: ignore[reportUnnecessaryIsInstance] —— cast 只是断言，防服务端下发非法元素
            ]
            yield ASREvent(
                kind="result",
                text=str(result.get("text", "")),
                utterances=utterances,
                is_last=frame.is_last,
            )
            if frame.is_last:
                return

    async def close(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
