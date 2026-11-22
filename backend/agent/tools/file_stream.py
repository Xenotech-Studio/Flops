"""Cocoder raw file bridge. Per-transfer credits keep the shared WS receiver nonblocking."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import time
import uuid
from typing import Any, Awaitable, Callable

from anyio import CancelScope
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from starlette.types import Scope, Receive, Send
from typing_extensions import override

CAPABILITY = "executor.files.read_stream.v1"
CHUNK = 256 * 1024
LIMIT = 64 * 1024 * 1024


class FileResponse(StreamingResponse):
    def __init__(self, content: Any, cleanup: Callable[[], Awaitable[None]], **kwargs: Any) -> None:
        super().__init__(content, **kwargs)
        self.cleanup = cleanup

    @override
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # A generator suspended at yield may not be closed by StreamingResponse
            # when ASGI send is cancelled. Clean up at the response boundary as well.
            await self.cleanup()


class Transfer:
    def __init__(self, peer: Any, user: str, rid: str) -> None:
        self.peer, self.user, self.rid = peer, user, rid
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=6)
        self.failed = False

    async def send(self, kind: str, **values: Any) -> None:
        await asyncio.wait_for(self.peer.send_json({"type": kind, "request_id": self.rid, **values}), 5)

    async def next(self) -> dict[str, Any]:
        if self.failed:
            raise HTTPException(502, "File protocol overflow or disconnected")
        try:
            frame = await asyncio.wait_for(self.queue.get(), 30)
        except asyncio.TimeoutError as exc:
            raise HTTPException(504, "File transfer timeout") from exc
        if frame.get("type") == "file_error":
            status = int(frame.get("status", 502))
            headers = {"Content-Range": f"bytes */{frame['size_bytes']}"} if status == 416 and "size_bytes" in frame else None
            raise HTTPException(status, str(frame.get("error", "File transfer failed")), headers=headers)
        return frame


class FileBridge:
    def __init__(self) -> None:
        self.active: dict[str, Transfer] = {}
        self.completed: dict[str, tuple[str, float, dict[str, Any]]] = {}

    def receive(self, peer: Any, frame: dict[str, Any]) -> None:
        transfer = self.active.get(str(frame.get("request_id", "")))
        if not transfer or transfer.peer is not peer:
            return
        if len(str(frame.get("data", ""))) > CHUNK * 4 // 3 + 8:
            transfer.failed = True
            return
        try:
            transfer.queue.put_nowait(frame)
        except asyncio.QueueFull:
            transfer.failed = True

    def disconnect(self, peer: Any) -> None:
        for transfer in self.active.values():
            if transfer.peer is peer:
                transfer.failed = True
                try:
                    transfer.queue.put_nowait({"type": "file_error", "status": 502, "error": "Executor disconnected"})
                except asyncio.QueueFull:
                    pass

    def abort_user(self, peer: Any, user: str) -> int:
        """Fail every in-flight transfer ``user`` runs through ``peer`` (shared-executor revoke)."""
        n = 0
        for transfer in list(self.active.values()):
            if transfer.peer is peer and transfer.user == user:
                transfer.failed = True
                n += 1
                try:
                    transfer.queue.put_nowait({"type": "file_error", "status": 403, "error": "Executor access revoked"})
                except asyncio.QueueFull:
                    pass
        return n

    async def close(self, transfer: Transfer) -> None:
        self.active.pop(transfer.rid, None)
        with CancelScope(shield=True):
            try:
                await asyncio.wait_for(transfer.send("file_cancel"), .5)
            except Exception:
                pass

    def remember(self, transfer: Transfer, frame: dict[str, Any]) -> None:
        now = time.monotonic()
        self.completed = {k: v for k, v in self.completed.items() if v[1] > now}
        while len(self.completed) >= 1024:
            self.completed.pop(next(iter(self.completed)))
        self.completed[transfer.rid] = (transfer.user, now + 60, frame)

    def router(self, authenticate: Callable[..., Any], get_peer: Callable[[str, str, bool], Awaitable[Any]]) -> APIRouter:
        router = APIRouter()

        @router.get("/api/cocoder/file_stream/result/{rid}")
        async def result(rid: str, user: str = Depends(authenticate)) -> dict[str, Any]:
            item = self.completed.get(rid)
            if not item or item[0] != user or item[1] < time.monotonic():
                raise HTTPException(404, "No completed file transfer")
            return item[2]

        @router.api_route("/api/cocoder/file_stream", methods=["GET", "HEAD", "PUT"])
        async def file(request: Request, device_id: str, path: str, user: str = Depends(authenticate)) -> Response:
            peer = await get_peer(user, device_id, request.method == "PUT")
            if sum(t.user == user for t in self.active.values()) >= 4:
                raise HTTPException(429, "Too many file transfers")
            rid = uuid.uuid4().hex
            transfer = Transfer(peer, user, rid)
            self.active[rid] = transfer
            op = "stat" if request.method == "HEAD" else "write" if request.method == "PUT" else "read"
            # Weak metadata validators cannot satisfy strong If-Match.
            if request.headers.get("if-match") or request.headers.get("if-range"):
                await self.close(transfer)
                raise HTTPException(400, "Use X-File-Version; metadata ETag is weak")
            try:
                await transfer.send("file_open", op=op, path=path, range=request.headers.get("range"),
                                    version=request.headers.get("x-file-version"), sha256=request.headers.get("x-file-sha256"))
                # Detect cancellation even before metadata is available.
                async def metadata() -> dict[str, Any]:
                    task = asyncio.create_task(transfer.next())
                    try:
                        while not task.done():
                            if op != "write" and await request.is_disconnected():
                                raise HTTPException(499, "Client disconnected")
                            await asyncio.wait({task}, timeout=.05)
                        return task.result()
                    finally:
                        if not task.done():
                            task.cancel()
                meta = await metadata()
                if meta.get("type") != "file_meta":
                    raise HTTPException(502, "Missing file metadata")
                if op == "write":
                    seq, total = 0, 0
                    async for incoming in request.stream():
                        for start in range(0, len(incoming), CHUNK):
                            chunk = incoming[start:start + CHUNK]
                            total += len(chunk)
                            if total > min(LIMIT, int(meta.get("max_edit_bytes", 16 * 1024 * 1024))):
                                raise HTTPException(413, "Executor full editing limit exceeded")
                            await transfer.send("file_write_chunk", sequence=seq, data=base64.b64encode(chunk).decode("ascii"))
                            ack = await transfer.next()
                            if ack.get("type") != "file_ack" or ack.get("sequence") != seq:
                                raise HTTPException(502, "Invalid upload acknowledgement")
                            seq += 1
                    await transfer.send("file_write_end", bytes_sent=total)
                    end = await transfer.next()
                    if end.get("type") != "file_end" or end.get("complete") is not True:
                        raise HTTPException(502, "Incomplete save")
                    from fastapi.responses import JSONResponse
                    await self.close(transfer)
                    return JSONResponse(end)
                headers = {"Accept-Ranges": "bytes", "ETag": f'W/"{meta["version"]}"',
                           "X-File-Version": str(meta["version"]), "X-File-Request-Id": rid,
                           "X-File-Size": str(meta["size_bytes"]), "Cache-Control": "no-store, no-transform",
                           "X-File-Id": str(meta["file_id"]),
                           "X-File-Session": str(meta["executor_session_id"]),
                           "X-File-Max-Edit-Bytes": str(meta.get("max_edit_bytes", 16 * 1024 * 1024)),
                           "X-Accel-Buffering": "no",
                           "Access-Control-Expose-Headers": "ETag,Content-Range,Content-Length,X-File-Version,X-File-Size,X-File-Request-Id,X-File-Id,X-File-Session,X-File-Max-Edit-Bytes"}
                if op == "stat":
                    end = await transfer.next()
                    if end.get("complete") is not True:
                        raise HTTPException(502, "Incomplete stat")
                    headers["Content-Length"] = str(meta["size_bytes"])
                    await self.close(transfer)
                    return Response(headers=headers)
                start, end_pos = int(meta["start"]), int(meta["end_exclusive"])
                headers["Content-Length"] = str(end_pos - start)
                if meta["status"] == 206:
                    headers["Content-Range"] = f'bytes {start}-{end_pos - 1}/{meta["size_bytes"]}'

                async def body():
                    pos, sequence = start, 0
                    digest = hashlib.sha256()
                    final_chunk = b""
                    try:
                        while True:
                            frame = await transfer.next()
                            if frame.get("type") == "file_end":
                                if (frame.get("complete") is not True or pos != end_pos or frame.get("bytes_sent") != end_pos-start
                                        or frame.get("version") != meta["version"] or frame.get("sha256") != digest.hexdigest()):
                                    raise RuntimeError("Incomplete or inconsistent file stream")
                                self.remember(transfer, {**meta, **frame})
                                if final_chunk:
                                    yield final_chunk
                                break
                            if frame.get("type") != "file_chunk" or frame.get("sequence") != sequence or frame.get("absolute_offset") != pos:
                                raise RuntimeError("Non-contiguous file stream")
                            data = base64.b64decode(frame.get("data", ""), validate=True)
                            if not data or len(data) > CHUNK or pos + len(data) > end_pos:
                                raise RuntimeError("Invalid file chunk")
                            digest.update(data)
                            pos += len(data)
                            if pos == end_pos:
                                final_chunk = data  # Do not complete HTTP before the terminal integrity check.
                            else:
                                yield data
                            await transfer.send("file_credit", sequence=sequence)
                            sequence += 1
                    finally:
                        await self.close(transfer)
                return FileResponse(body(), lambda: self.close(transfer), status_code=int(meta["status"]), headers=headers, media_type="application/octet-stream")
            except BaseException:
                await self.close(transfer)
                raise
        _ = result, file  # Registered FastAPI handlers.
        return router


bridge = FileBridge()
