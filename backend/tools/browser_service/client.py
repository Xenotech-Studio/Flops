"""API 进程侧的浏览器服务客户端。

负责：在 API 启动期拉起浏览器 worker 子进程、维护本地 unix socket 连接、把"渲染这些 URL"
的请求发过去并按 req_id 关联回最终结果与流式中间事件（早期预览截图）。worker 崩溃时安全重启。

进程模型：用 multiprocessing 的 **forkserver** context（不可用则回退 spawn）。forkserver 的
子进程都从一个早期建立的、单线程的 forkserver 进程 fork——因此即便运行期重启 worker，也不会
再发生"fork 多线程的 API 进程 → 子进程继承死锁"的那类卡死（2026-06-23 事故根因）。
"""
from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import uuid
from typing import Any, Callable, Dict

from . import protocol as P
from . import worker as _worker

logger = logging.getLogger(__name__)

PageEventCb = Callable[[dict[str, Any]], None]

_READY_TIMEOUT = 60.0      # 等 worker 启动 + Playwright 就绪
_DEFAULT_RENDER_TIMEOUT = 90.0


class BrowserServiceClient:
    def __init__(self) -> None:
        self._proc: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncio.AbstractServer | None = None
        self._sock_path: str | None = None
        self._sock_dir: str | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._ready = asyncio.Event()
        self._connected = asyncio.Event()
        self._start_lock = asyncio.Lock()
        self._reader_task: asyncio.Task[Any] | None = None
        # req_id -> Future[result dict]
        self._pending: dict[str, "asyncio.Future[Dict[str, Any]]"] = {}
        # req_id -> 流式事件回调
        self._event_cbs: dict[str, PageEventCb] = {}
        self._closed = False

    # ---------- 生命周期 ----------

    async def start(self) -> None:
        """幂等启动。已就绪则直接返回。"""
        if self._ready.is_set() and self._proc is not None and self._proc.is_alive():
            return
        async with self._start_lock:
            if self._ready.is_set() and self._proc is not None and self._proc.is_alive():
                return
            self._loop = asyncio.get_running_loop()
            await self._spawn_locked()

    async def _spawn_locked(self) -> None:
        await self._teardown_locked(restart=True)
        self._ready.clear()
        self._connected.clear()

        self._sock_dir = tempfile.mkdtemp(prefix="flops-browser-")
        self._sock_path = os.path.join(self._sock_dir, "bw.sock")

        # 先 listen，worker 起来后连进来
        self._server = await asyncio.start_unix_server(self._on_connect, path=self._sock_path)

        import multiprocessing as mp
        try:
            ctx = mp.get_context("forkserver")
        except ValueError:
            ctx = mp.get_context("spawn")
        self._proc = ctx.Process(
            target=_worker.serve, args=(self._sock_path,), name="flops-browser-worker", daemon=True,
        )
        self._proc.start()
        logger.info("browser worker 已拉起 pid=%s via %s", self._proc.pid, ctx.get_start_method())

        try:
            await asyncio.wait_for(self._ready.wait(), timeout=_READY_TIMEOUT)
        except asyncio.TimeoutError:
            await self._teardown_locked(restart=True)
            raise RuntimeError("browser worker 启动超时（Playwright 未就绪）")

    async def _on_connect(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # 只接受一个 worker 连接
        self._reader = reader
        self._writer = writer
        self._connected.set()
        if self._reader_task is None or self._reader_task.done():
            self._reader_task = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                msg = await P.read_frame(self._reader)
                if msg is None:
                    break
                self._dispatch(msg)
        except Exception as e:
            logger.warning("browser client read loop 结束: %s", e)
        finally:
            self._on_disconnect()

    def _dispatch(self, msg: dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == P.RESP_READY:
            self._ready.set()
            return
        req_id = msg.get("req_id", "")
        if mtype == P.EVT_PAGE:
            cb = self._event_cbs.get(req_id)
            if cb:
                try:
                    cb(msg)
                except Exception:
                    logger.debug("page event 回调异常", exc_info=True)
            return
        if mtype in (P.RESP_RESULT, P.RESP_ERROR, P.RESP_PONG):
            fut = self._pending.get(req_id)
            if fut and not fut.done():
                fut.set_result(msg)

    def _on_disconnect(self) -> None:
        self._connected.clear()
        self._ready.clear()
        # 让在途请求失败，调用方可重试或降级
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(RuntimeError("browser worker 连接断开"))
        self._pending.clear()
        self._event_cbs.clear()

    async def _teardown_locked(self, restart: bool) -> None:
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
        self._reader_task = None
        if self._writer is not None:
            try:
                self._writer.close()
            except Exception:
                pass
        self._reader = self._writer = None
        if self._server is not None:
            try:
                self._server.close()
                await self._server.wait_closed()
            except Exception:
                pass
            self._server = None
        if self._proc is not None:
            try:
                if self._proc.is_alive():
                    self._proc.terminate()
                    self._proc.join(timeout=5)
                    if self._proc.is_alive():
                        self._proc.kill()
            except Exception:
                pass
            self._proc = None
        # 清理 socket 文件
        for pth in (self._sock_path,):
            if pth and os.path.exists(pth):
                try:
                    os.unlink(pth)
                except OSError:
                    pass
        if self._sock_dir and os.path.isdir(self._sock_dir):
            try:
                os.rmdir(self._sock_dir)
            except OSError:
                pass
        self._sock_path = self._sock_dir = None

    async def stop(self) -> None:
        self._closed = True
        async with self._start_lock:
            await self._teardown_locked(restart=False)

    # ---------- 请求 ----------

    async def _ensure_ready(self) -> None:
        if self._closed:
            raise RuntimeError("browser service 已关闭")
        if not (self._ready.is_set() and self._proc is not None and self._proc.is_alive()):
            await self.start()

    async def render(
        self,
        specs: list[dict[str, Any]],
        opts: dict[str, Any] | None = None,
        on_event: PageEventCb | None = None,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        """渲染一批 URL，返回每页 {slot,url,html,error,preview}。

        on_event: 收到早期预览截图等流式事件时回调（{type,slot,kind,data_url}）。
        失败抛异常，调用方应自行降级到 HTTP 抓取。
        """
        await self._ensure_ready()
        assert self._writer is not None
        req_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: "asyncio.Future[Dict[str, Any]]" = loop.create_future()
        self._pending[req_id] = fut
        if on_event:
            self._event_cbs[req_id] = on_event
        try:
            await P.write_frame(self._writer, {
                "type": P.REQ_RENDER, "req_id": req_id,
                "specs": specs, "opts": opts or {},
            })
            msg = await asyncio.wait_for(fut, timeout=timeout or _DEFAULT_RENDER_TIMEOUT)
        finally:
            self._pending.pop(req_id, None)
            self._event_cbs.pop(req_id, None)
        if msg.get("type") == P.RESP_ERROR:
            raise RuntimeError(f"browser worker 渲染失败: {msg.get('error')}")
        return msg.get("pages") or []

    async def scrape(
        self,
        url: str,
        opts: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """打开单页滚动抽取（如 clawhub 列表），返回 {rows, final_url}。失败抛异常。

        在 API 主事件循环上 await（调用方 scrape_clawhub_skills_directory 是 async、跑在主循环）。
        """
        await self._ensure_ready()
        assert self._writer is not None
        o = opts or {}
        # 抓取含 render_wait + 多轮滚动，给足超时
        to = timeout or max(120.0, int(o.get("render_wait_ms") or 55000) / 1000 + 60)
        req_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: "asyncio.Future[Dict[str, Any]]" = loop.create_future()
        self._pending[req_id] = fut
        try:
            await P.write_frame(self._writer, {"type": P.REQ_SCRAPE, "req_id": req_id, "url": url, "opts": o})
            msg = await asyncio.wait_for(fut, timeout=to)
        finally:
            self._pending.pop(req_id, None)
        if msg.get("type") == P.RESP_ERROR:
            raise RuntimeError(f"browser worker 抓取失败: {msg.get('error')}")
        return {"rows": msg.get("rows") or [], "final_url": msg.get("final_url") or url}

    async def session(
        self,
        steps: list[dict[str, Any]],
        opts: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """在一个页面上按序执行原语步骤，返回 {results: [{ok, value|error}, ...], final_url}。失败抛异常。

        在 API 主事件循环上 await（flowdoc crawl_* 是 async、跑在主循环）。
        """
        await self._ensure_ready()
        assert self._writer is not None
        req_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: "asyncio.Future[Dict[str, Any]]" = loop.create_future()
        self._pending[req_id] = fut
        try:
            await P.write_frame(self._writer, {
                "type": P.REQ_SESSION, "req_id": req_id, "steps": steps, "opts": opts or {},
            })
            msg = await asyncio.wait_for(fut, timeout=timeout or _DEFAULT_RENDER_TIMEOUT)
        finally:
            self._pending.pop(req_id, None)
        if msg.get("type") == P.RESP_ERROR:
            raise RuntimeError(f"browser worker 会话失败: {msg.get('error')}")
        return {"results": msg.get("results") or [], "final_url": msg.get("final_url") or ""}

    def render_sync(
        self,
        specs: list[dict[str, Any]],
        opts: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        """供同步代码（运行在非事件循环线程，如 asyncio.to_thread 内）调用。

        把 render 协程调度到 API 主事件循环执行并阻塞等待结果。严禁在主循环线程内调用
        （会死锁）。失败抛异常，调用方自行降级。
        """
        loop = self._loop
        if loop is None or not loop.is_running():
            raise RuntimeError("browser service 主循环未就绪")
        to = timeout or _DEFAULT_RENDER_TIMEOUT
        fut = asyncio.run_coroutine_threadsafe(self.render(specs, opts, timeout=to), loop)
        return fut.result(timeout=to + 10)

    async def ping(self, timeout: float = 10.0) -> bool:
        try:
            await self._ensure_ready()
            assert self._writer is not None
            req_id = uuid.uuid4().hex
            loop = asyncio.get_running_loop()
            fut: "asyncio.Future[Dict[str, Any]]" = loop.create_future()
            self._pending[req_id] = fut
            await P.write_frame(self._writer, {"type": P.REQ_PING, "req_id": req_id})
            try:
                await asyncio.wait_for(fut, timeout=timeout)
                return True
            finally:
                self._pending.pop(req_id, None)
        except Exception:
            return False


# 进程内单例
_client: BrowserServiceClient | None = None


def get_client() -> BrowserServiceClient:
    global _client
    if _client is None:
        _client = BrowserServiceClient()
    return _client
