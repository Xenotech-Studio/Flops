"""端口转发中继本体：同账号设备之间搬运字节，不解析、不拨号、不知道目标地址。

中继只认 export_id / grant_id / stream_id 这些不透明标识：导出方 Core 本机维护
「export_id → 回环端口」，导入方 Core 本机决定监听哪个回环端口。中继永远不发出任何
地址或端口号让对端去连——端口号只作为展示标签存着、在 list 里回显。

所有状态都在本进程内存的事件循环里单线程修改（没有锁，除了每会话的发送锁）；
中继重启 = 所有导出 / 授权 / 流全部失效，Core 不自动恢复。

生命周期与清理
--------------
- 导出属于导出方会话：会话断开 → 导出撤销 → 其上所有授权撤销 → 所有流关闭。
- 授权属于导入方会话，短时（GRANT_TTL_S），导入方定期 renew 续期；不续即过期撤销。
- 会话周期复核设备认证（token / 目录 / 绑定），失败即断开会话，连带上面全部清理。
- 每条流两个方向各按 STREAM_WINDOW 记账，超窗 = 违约关流；发送慢的会话超时断开。
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, Optional, Protocol, Set, Tuple, cast

from .data import AuthError, DeviceIdentity
from .protocol import (
    GRANT_TTL_S,
    IDLE_TIMEOUT_S,
    MAX_CONTROL_BYTES,
    MAX_EXPORTS_PER_DEVICE,
    MAX_GRANTS_PER_DEVICE,
    MAX_OPENS_PER_SECOND,
    MAX_SESSIONS_PER_USER,
    MAX_SESSIONS_TOTAL,
    MAX_STREAM_ID,
    MAX_STREAMS_PER_GRANT,
    MAX_STREAMS_PER_SESSION,
    OPEN_TIMEOUT_S,
    PROTOCOL_VERSION,
    REVALIDATE_INTERVAL_S,
    SEND_TIMEOUT_S,
    STREAM_WINDOW,
    decode_data,
    encode_data,
)

logger = logging.getLogger("flops.port_relay")


class Transport(Protocol):
    async def send_text(self, data: str) -> None: ...

    async def send_bytes(self, data: bytes) -> None: ...

    async def close(self, code: int, reason: str) -> None: ...


class Authority(Protocol):
    def authenticate(self, token: Any, claimed_device_id: Any) -> DeviceIdentity: ...

    def still_valid(self, ident: DeviceIdentity) -> bool: ...


@dataclass
class Limits:
    window: int = STREAM_WINDOW
    max_sessions_total: int = MAX_SESSIONS_TOTAL
    max_sessions_per_user: int = MAX_SESSIONS_PER_USER
    max_exports_per_device: int = MAX_EXPORTS_PER_DEVICE
    max_grants_per_device: int = MAX_GRANTS_PER_DEVICE
    max_streams_per_grant: int = MAX_STREAMS_PER_GRANT
    max_streams_per_session: int = MAX_STREAMS_PER_SESSION
    max_opens_per_second: int = MAX_OPENS_PER_SECOND
    grant_ttl_s: float = GRANT_TTL_S
    idle_timeout_s: float = IDLE_TIMEOUT_S
    revalidate_interval_s: float = REVALIDATE_INTERVAL_S
    send_timeout_s: float = SEND_TIMEOUT_S
    open_timeout_s: float = OPEN_TIMEOUT_S

    def public(self) -> Dict[str, Any]:
        return {
            "window": self.window,
            "max_exports": self.max_exports_per_device,
            "max_grants": self.max_grants_per_device,
            "max_streams_per_grant": self.max_streams_per_grant,
            "max_streams": self.max_streams_per_session,
            "grant_ttl": self.grant_ttl_s,
            "idle_timeout": self.idle_timeout_s,
        }


@dataclass(eq=False)
class Session:
    id: str
    ident: DeviceIdentity
    transport: Transport
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closed: bool = False
    last_rx: float = field(default_factory=time.monotonic)
    exports: Dict[str, "Export"] = field(default_factory=lambda: {})
    grants: Dict[str, "Grant"] = field(default_factory=lambda: {})
    streams: Dict[int, "Stream"] = field(default_factory=lambda: {})
    # 中继为导出侧分配的流号恒为偶数；导入方自选的流号必须是奇数——同一会话既可导出又可导入，两套号段不相交。
    next_sid: int = 2
    opens: Deque[float] = field(default_factory=lambda: deque())

    @property
    def key(self) -> Tuple[str, str]:
        return (self.ident.user_id, self.ident.device_id)


@dataclass(eq=False)
class Export:
    id: str
    session: Session
    port: int
    name: str
    grants: Set["Grant"] = field(default_factory=lambda: set())


@dataclass(eq=False)
class Grant:
    id: str
    export: Export
    importer: Session
    expires_at: float
    streams: Set["Stream"] = field(default_factory=lambda: set())


@dataclass(eq=False)
class Stream:
    grant: Grant
    importer: Session
    importer_sid: int
    exporter: Session
    exporter_sid: int
    opened_at: float
    open: bool = False
    # 已发往该侧、该侧尚未回 credit 的字节数
    inflight_to_importer: int = 0
    inflight_to_exporter: int = 0

    def side(self, sess: Session) -> Tuple[int, Session, int]:
        """(本侧流号, 对端会话, 对端流号)。"""
        if sess is self.importer:
            return self.importer_sid, self.exporter, self.exporter_sid
        return self.exporter_sid, self.importer, self.importer_sid


def _int(value: Any, lo: int, hi: int) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        return None
    return value


def _label(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(ch for ch in value if ch.isprintable())[:64]


def _id(value: Any) -> str:
    return value if isinstance(value, str) and 0 < len(value) <= 64 else ""


class RelayHub:
    def __init__(self, authority: Authority, limits: Optional[Limits] = None) -> None:
        self.authority = authority
        self.limits = limits or Limits()
        self.sessions: Dict[Tuple[str, str], Session] = {}
        self.exports: Dict[str, Export] = {}
        self.grants: Dict[str, Grant] = {}
        self._auth_failures: Dict[str, Deque[float]] = {}
        self._maintenance: Optional["asyncio.Task[None]"] = None

    # ------------------------------------------------------------------ 会话

    def auth_rate_limited(self, peer: str) -> bool:
        now = time.monotonic()
        q = self._auth_failures.get(peer)
        if q is None:
            return False
        while q and now - q[0] > 60:
            q.popleft()
        if not q:
            self._auth_failures.pop(peer, None)
        return len(q) >= 20

    def note_auth_failure(self, peer: str) -> None:
        if len(self._auth_failures) > 10000:
            self._auth_failures.clear()
        self._auth_failures.setdefault(peer, deque()).append(time.monotonic())

    async def authenticate(self, hello: Dict[str, Any]) -> DeviceIdentity:
        if hello.get("type") != "hello" or hello.get("v") != PROTOCOL_VERSION:
            raise AuthError("bad_hello")
        return await asyncio.to_thread(
            self.authority.authenticate, hello.get("access_token"), hello.get("device_id")
        )

    async def register(self, transport: Transport, ident: DeviceIdentity) -> Session:
        old = self.sessions.get((ident.user_id, ident.device_id))
        if old is not None:
            await self.close_session(old, "replaced", code=4001)
        if len(self.sessions) >= self.limits.max_sessions_total:
            raise AuthError("relay_full")
        if sum(1 for s in self.sessions.values() if s.ident.user_id == ident.user_id) >= self.limits.max_sessions_per_user:
            raise AuthError("too_many_sessions")
        sess = Session(id=secrets.token_hex(8), ident=ident, transport=transport)
        self.sessions[sess.key] = sess
        self._ensure_maintenance()
        logger.info("portfwd session open user=%s device=%s session=%s", ident.user_id, ident.device_id, sess.id)
        await self._send(sess, {"type": "hello_ok", "v": PROTOCOL_VERSION, "session": sess.id,
                                "device_id": ident.device_id, "limits": self.limits.public()})
        return sess

    async def close_session(self, sess: Session, reason: str, *, code: int = 1000) -> None:
        if sess.closed:
            return
        sess.closed = True
        if self.sessions.get(sess.key) is sess:
            del self.sessions[sess.key]
        for exp in list(sess.exports.values()):
            self._revoke_export(exp, "exporter_offline", notify_owner=False)
        for grant in list(sess.grants.values()):
            self._revoke_grant(grant, reason, notify_importer=False)
        logger.info("portfwd session closed user=%s device=%s session=%s reason=%s",
                    sess.ident.user_id, sess.ident.device_id, sess.id, reason)
        try:
            await asyncio.wait_for(sess.transport.close(code, reason[:120]), timeout=2.0)
        except Exception:
            pass

    # ------------------------------------------------------------------ 收

    async def on_text(self, sess: Session, raw: str) -> None:
        sess.last_rx = time.monotonic()
        if len(raw) > MAX_CONTROL_BYTES:
            await self.close_session(sess, "control_too_large", code=1009)
            return
        try:
            msg: Any = json.loads(raw)
        except ValueError:
            await self.close_session(sess, "bad_json", code=1007)
            return
        if not isinstance(msg, dict):
            await self.close_session(sess, "bad_json", code=1007)
            return
        m: Dict[str, Any] = {str(k): v for k, v in cast(Dict[Any, Any], msg).items()}
        kind = m.get("type")
        handler = {
            "ping": self._on_ping, "export": self._on_export, "unexport": self._on_unexport,
            "list": self._on_list, "import": self._on_import, "renew": self._on_renew,
            "unimport": self._on_unimport, "open": self._on_open, "open_ok": self._on_open_ok,
            "open_fail": self._on_open_fail, "credit": self._on_credit, "fin": self._on_fin,
            "close": self._on_close, "revoke_device": self._on_revoke_device,
        }.get(kind if isinstance(kind, str) else "")
        if handler is None:
            await self._reply_error(sess, m, "unknown_type")
            return
        await handler(sess, m)

    async def on_bytes(self, sess: Session, frame: bytes) -> None:
        sess.last_rx = time.monotonic()
        decoded = decode_data(frame)
        if decoded is None:
            await self.close_session(sess, "bad_frame", code=1003)
            return
        sid, payload = decoded
        stream = sess.streams.get(sid)
        if stream is None:
            return  # 刚关掉的流上还在途的数据：丢弃
        if not stream.open:
            self._close_stream(stream, "data_before_open")
            return
        _, peer, peer_sid = stream.side(sess)
        if sess is stream.importer:
            stream.inflight_to_exporter += len(payload)
            over = stream.inflight_to_exporter > self.limits.window
        else:
            stream.inflight_to_importer += len(payload)
            over = stream.inflight_to_importer > self.limits.window
        if over:
            self._close_stream(stream, "flow_control_violation")
            return
        await self._send_raw(peer, encode_data(peer_sid, payload))

    # ------------------------------------------------------------------ 控制消息

    async def _on_ping(self, sess: Session, m: Dict[str, Any]) -> None:
        await self._send(sess, {"type": "pong"})

    async def _on_export(self, sess: Session, m: Dict[str, Any]) -> None:
        port = _int(m.get("port"), 1, 65535)
        if port is None:
            await self._reply_error(sess, m, "bad_port")
            return
        if any(e.port == port for e in sess.exports.values()):
            await self._reply_error(sess, m, "already_exported")
            return
        if len(sess.exports) >= self.limits.max_exports_per_device:
            await self._reply_error(sess, m, "too_many_exports")
            return
        exp = Export(id="ex_" + secrets.token_urlsafe(9), session=sess, port=port, name=_label(m.get("name")))
        sess.exports[exp.id] = exp
        self.exports[exp.id] = exp
        logger.info("portfwd export user=%s device=%s export=%s port=%s",
                    sess.ident.user_id, sess.ident.device_id, exp.id, port)
        await self._reply(sess, m, {"type": "export_ok", "export": exp.id, "port": port})

    async def _on_unexport(self, sess: Session, m: Dict[str, Any]) -> None:
        exp = sess.exports.get(_id(m.get("export")))
        if exp is None:
            await self._reply_error(sess, m, "not_found")
            return
        self._revoke_export(exp, "export_revoked", notify_owner=False)
        await self._reply(sess, m, {"type": "unexport_ok", "export": exp.id})

    async def _on_list(self, sess: Session, m: Dict[str, Any]) -> None:
        items = [
            {"export": e.id, "device_id": e.session.ident.device_id, "port": e.port, "name": e.name,
             "own": e.session is sess}
            for e in self.exports.values() if e.session.ident.user_id == sess.ident.user_id
        ]
        await self._reply(sess, m, {"type": "list_ok", "exports": items})

    async def _on_import(self, sess: Session, m: Dict[str, Any]) -> None:
        exp = self.exports.get(_id(m.get("export")))
        # 别的账号的 export_id 与不存在的一样回 not_found，不泄露存在性。
        if exp is None or exp.session.ident.user_id != sess.ident.user_id or exp.session.closed:
            await self._reply_error(sess, m, "not_found")
            return
        if exp.session is sess:
            await self._reply_error(sess, m, "self_import")
            return
        if len(sess.grants) >= self.limits.max_grants_per_device:
            await self._reply_error(sess, m, "too_many_imports")
            return
        grant = Grant(id="gr_" + secrets.token_urlsafe(18), export=exp, importer=sess,
                      expires_at=time.monotonic() + self.limits.grant_ttl_s)
        exp.grants.add(grant)
        sess.grants[grant.id] = grant
        self.grants[grant.id] = grant
        logger.info("portfwd grant user=%s exporter=%s importer=%s export=%s",
                    sess.ident.user_id, exp.session.ident.device_id, sess.ident.device_id, exp.id)
        await self._reply(sess, m, {"type": "import_ok", "grant": grant.id, "export": exp.id,
                                    "port": exp.port, "name": exp.name,
                                    "device_id": exp.session.ident.device_id,
                                    "ttl": self.limits.grant_ttl_s})

    async def _on_renew(self, sess: Session, m: Dict[str, Any]) -> None:
        grant = sess.grants.get(_id(m.get("grant")))
        if grant is None or grant.export.session.closed:
            await self._reply_error(sess, m, "not_found")
            return
        grant.expires_at = time.monotonic() + self.limits.grant_ttl_s
        await self._reply(sess, m, {"type": "renew_ok", "grant": grant.id, "ttl": self.limits.grant_ttl_s})

    async def _on_unimport(self, sess: Session, m: Dict[str, Any]) -> None:
        grant = sess.grants.get(_id(m.get("grant")))
        if grant is None:
            await self._reply_error(sess, m, "not_found")
            return
        self._revoke_grant(grant, "import_revoked", notify_importer=False)
        await self._reply(sess, m, {"type": "unimport_ok", "grant": grant.id})

    async def _on_open(self, sess: Session, m: Dict[str, Any]) -> None:
        isid = _int(m.get("stream"), 1, MAX_STREAM_ID)
        if isid is None or isid % 2 == 0 or isid in sess.streams:
            await self._reply_error(sess, m, "bad_stream")
            return

        async def fail(reason: str) -> None:
            logger.info("portfwd open refused user=%s device=%s reason=%s",
                        sess.ident.user_id, sess.ident.device_id, reason)
            await self._send(sess, {"type": "open_fail", "stream": isid, "reason": reason})

        grant = sess.grants.get(_id(m.get("grant")))
        now = time.monotonic()
        if grant is None or grant.expires_at <= now:
            await fail("grant_invalid")
            return
        exporter = grant.export.session
        if exporter.closed:
            await fail("exporter_offline")
            return
        while sess.opens and now - sess.opens[0] > 1.0:
            sess.opens.popleft()
        if len(sess.opens) >= self.limits.max_opens_per_second:
            await fail("rate_limited")
            return
        if (len(grant.streams) >= self.limits.max_streams_per_grant
                or len(sess.streams) >= self.limits.max_streams_per_session
                or len(exporter.streams) >= self.limits.max_streams_per_session):
            await fail("too_many_streams")
            return
        sess.opens.append(now)
        xsid = exporter.next_sid
        while xsid in exporter.streams:
            xsid = xsid + 2 if xsid + 2 < MAX_STREAM_ID else 2
        exporter.next_sid = xsid + 2 if xsid + 2 < MAX_STREAM_ID else 2
        stream = Stream(grant=grant, importer=sess, importer_sid=isid, exporter=exporter,
                        exporter_sid=xsid, opened_at=now)
        grant.streams.add(stream)
        sess.streams[isid] = stream
        exporter.streams[xsid] = stream
        await self._send(exporter, {"type": "open", "stream": xsid, "export": grant.export.id})

    async def _on_open_ok(self, sess: Session, m: Dict[str, Any]) -> None:
        stream = self._exporter_stream(sess, m)
        if stream is None or stream.open:
            return
        stream.open = True
        await self._send(stream.importer, {"type": "open_ok", "stream": stream.importer_sid})

    async def _on_open_fail(self, sess: Session, m: Dict[str, Any]) -> None:
        stream = self._exporter_stream(sess, m)
        if stream is None or stream.open:
            return
        self._drop_stream(stream)
        logger.info("portfwd open failed at exporter device=%s reason=%s",
                    sess.ident.device_id, _label(m.get("reason")) or "refused")
        await self._send(stream.importer, {"type": "open_fail", "stream": stream.importer_sid,
                                           "reason": _label(m.get("reason")) or "refused"})

    async def _on_credit(self, sess: Session, m: Dict[str, Any]) -> None:
        stream = sess.streams.get(_int(m.get("stream"), 1, MAX_STREAM_ID) or 0)
        n = _int(m.get("n"), 1, self.limits.window)
        if stream is None or n is None:
            return
        if sess is stream.importer:
            stream.inflight_to_importer = max(0, stream.inflight_to_importer - n)
        else:
            stream.inflight_to_exporter = max(0, stream.inflight_to_exporter - n)
        _, peer, peer_sid = stream.side(sess)
        await self._send(peer, {"type": "credit", "stream": peer_sid, "n": n})

    async def _on_fin(self, sess: Session, m: Dict[str, Any]) -> None:
        stream = sess.streams.get(_int(m.get("stream"), 1, MAX_STREAM_ID) or 0)
        if stream is None or not stream.open:
            return
        _, peer, peer_sid = stream.side(sess)
        await self._send(peer, {"type": "fin", "stream": peer_sid})

    async def _on_close(self, sess: Session, m: Dict[str, Any]) -> None:
        stream = sess.streams.get(_int(m.get("stream"), 1, MAX_STREAM_ID) or 0)
        if stream is None:
            return
        self._drop_stream(stream)
        _, peer, peer_sid = stream.side(sess)
        # 正常收尾（双方都已 fin）原样转 done，对端据此把队列写完再关；其余一律 peer_closed（立即中止）。
        reason = "done" if m.get("reason") == "done" else "peer_closed"
        await self._send(peer, {"type": "close", "stream": peer_sid, "reason": reason})

    async def _on_revoke_device(self, sess: Session, m: Dict[str, Any]) -> None:
        """Self-revocation only; the already proven device key is the authority."""
        revoke = getattr(self.authority, "revoke", None)
        if revoke is None:
            await self._reply_error(sess, m, "revocation_unavailable")
            return
        if await asyncio.to_thread(revoke, sess.ident) is not True:
            await self._reply_error(sess, m, "device_credential_revoked")
            return
        await self._reply(sess, m, {"type": "revoke_device_ok", "device_id": sess.ident.device_id})
        # Let the acknowledgement leave under the send lock, then tear down all
        # grants/streams belonging to this credential immediately.
        await self.close_session(sess, "device_revoked", code=4003)

    def _exporter_stream(self, sess: Session, m: Dict[str, Any]) -> Optional[Stream]:
        stream = sess.streams.get(_int(m.get("stream"), 1, MAX_STREAM_ID) or 0)
        return stream if stream is not None and stream.exporter is sess else None

    # ------------------------------------------------------------------ 撤销 / 清理

    def _drop_stream(self, stream: Stream) -> None:
        stream.grant.streams.discard(stream)
        if stream.importer.streams.get(stream.importer_sid) is stream:
            del stream.importer.streams[stream.importer_sid]
        if stream.exporter.streams.get(stream.exporter_sid) is stream:
            del stream.exporter.streams[stream.exporter_sid]

    def _close_stream(self, stream: Stream, reason: str) -> None:
        """中继主动关流：两侧都通知（后台发送，不阻塞当前处理）。"""
        self._drop_stream(stream)
        self._notify(stream.importer, {"type": "close", "stream": stream.importer_sid, "reason": reason})
        self._notify(stream.exporter, {"type": "close", "stream": stream.exporter_sid, "reason": reason})

    def _revoke_grant(self, grant: Grant, reason: str, *, notify_importer: bool) -> None:
        if self.grants.pop(grant.id, None) is None:
            return
        for stream in list(grant.streams):
            self._close_stream(stream, reason)
        grant.export.grants.discard(grant)
        grant.importer.grants.pop(grant.id, None)
        if notify_importer:
            self._notify(grant.importer, {"type": "revoked", "grant": grant.id, "reason": reason})
        logger.info("portfwd grant revoked grant_export=%s importer=%s reason=%s",
                    grant.export.id, grant.importer.ident.device_id, reason)

    def _revoke_export(self, exp: Export, reason: str, *, notify_owner: bool) -> None:
        if self.exports.pop(exp.id, None) is None:
            return
        for grant in list(exp.grants):
            self._revoke_grant(grant, reason, notify_importer=True)
        exp.session.exports.pop(exp.id, None)
        if notify_owner:
            self._notify(exp.session, {"type": "revoked", "export": exp.id, "reason": reason})
        logger.info("portfwd export revoked export=%s reason=%s", exp.id, reason)

    def _ensure_maintenance(self) -> None:
        if self._maintenance is None or self._maintenance.done():
            self._maintenance = asyncio.get_running_loop().create_task(self._maintain())

    async def _maintain(self) -> None:
        last_revalidate = time.monotonic()
        while self.sessions:
            await asyncio.sleep(min(1.0, self.limits.revalidate_interval_s))
            now = time.monotonic()
            for grant in list(self.grants.values()):
                if grant.expires_at <= now:
                    self._revoke_grant(grant, "expired", notify_importer=True)
            for sess in list(self.sessions.values()):
                for stream in list(sess.streams.values()):
                    if not stream.open and now - stream.opened_at > self.limits.open_timeout_s:
                        self._close_stream(stream, "open_timeout")
                if now - sess.last_rx > self.limits.idle_timeout_s:
                    await self.close_session(sess, "idle_timeout", code=4002)
            if now - last_revalidate >= self.limits.revalidate_interval_s:
                last_revalidate = now
                await self.revalidate_all()

    async def revalidate_all(self) -> None:
        sessions = list(self.sessions.values())
        results = await asyncio.gather(
            *(asyncio.to_thread(self.authority.still_valid, s.ident) for s in sessions),
            return_exceptions=True,
        )
        for sess, ok in zip(sessions, results):
            if ok is not True:
                await self.close_session(sess, "revoked", code=4003)

    # ------------------------------------------------------------------ 发

    async def _reply(self, sess: Session, req: Dict[str, Any], payload: Dict[str, Any]) -> None:
        rid = req.get("req")
        if isinstance(rid, (int, str)) and not isinstance(rid, bool):
            payload["req"] = rid
        await self._send(sess, payload)

    async def _reply_error(self, sess: Session, req: Dict[str, Any], code: str) -> None:
        await self._reply(sess, req, {"type": "error", "code": code})

    def _notify(self, sess: Session, payload: Dict[str, Any]) -> None:
        if not sess.closed:
            asyncio.get_running_loop().create_task(self._send(sess, payload))

    async def _send(self, sess: Session, payload: Dict[str, Any]) -> None:
        await self._deliver(sess, json.dumps(payload, separators=(",", ":")), None)

    async def _send_raw(self, sess: Session, frame: bytes) -> None:
        await self._deliver(sess, None, frame)

    async def _deliver(self, sess: Session, text: Optional[str], frame: Optional[bytes]) -> None:
        if sess.closed:
            return

        async def locked_send() -> None:
            async with sess.send_lock:
                if sess.closed:
                    return
                if frame is not None:
                    await sess.transport.send_bytes(frame)
                elif text is not None:
                    await sess.transport.send_text(text)

        try:
            # 对端不读（或网络卡死）时不让发送方无限挂住：超时即断开这条慢会话。
            await asyncio.wait_for(locked_send(), timeout=self.limits.send_timeout_s)
        except Exception as exc:
            if not sess.closed:
                logger.info("portfwd send failed session=%s: %s", sess.id, type(exc).__name__)
                asyncio.get_running_loop().create_task(self.close_session(sess, "send_failed", code=1011))


__all__ = ["RelayHub", "Limits", "Session", "Transport", "Authority"]
