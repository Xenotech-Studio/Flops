"""浏览器 worker 子进程：独占 Playwright，渲染 URL 返回 HTML/截图。

由 client.py 用 multiprocessing 的 **spawn** context 在 API 启动期拉起（全新解释器，不继承
父进程的多线程锁状态）。本模块只依赖 playwright + 标准库，spawn 重导入时不会拖入 server.py。

生命周期：
  1) 连到 client 预先 listen 好的 unix socket
  2) async_playwright().start() —— 整个进程生命周期只 start 一次
  3) 懒启动一个共享 chromium（channel=chrome，失败回退无 channel），后续所有请求复用
  4) 每个 render 请求开一个独立 context（承载该请求的 proxy/UA/viewport），多 tab 并发
  5) 早期预览截图通过 EVT_PAGE 流式回传；最终 html+截图随 RESP_RESULT 返回
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import os
import sys
import traceback
from typing import Any, Awaitable, Callable, Dict, List, cast

from . import protocol as P

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# 共享浏览器由 API 进程懒启动，可能继承 llm_proxy_env_for_model 注入的 HTTP(S)_PROXY
# 或外部部署的 ALL_PROXY。浏览器子进程本身必须剥离环境代理并默认 --no-proxy-server，
# 需要走代理的调用方统一通过 opts["proxy"] 显式指定（per-context 覆盖）。
_PROXY_ENV_KEYS = frozenset({
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "auto_proxy",
    "ftp_proxy",
})

# 强制直连的 per-context 兜底：Chromium 将 bypass="*" 解析为 MatchAllRule（直接返回
# DIRECT，不将 server 放入 ProxyList），覆盖 HTTP/HTTPS/WS/WSS 且失败绝不回退代理。
_DIRECT_CONTEXT_PROXY: dict[str, str] = {"server": "http://127.0.0.1:1", "bypass": "*"}


def _clean_browser_env() -> dict[str, str]:
    """返回去除全部代理环境变量的 env 副本，供 Playwright 启动浏览器进程使用。"""
    return {k: v for k, v in os.environ.items() if k.lower() not in _PROXY_ENV_KEYS}


def _strip_proxy_env_in_place() -> None:
    """仅在独立浏览器 worker 子进程内清除继承来的代理环境变量（不影响父 API 进程）。"""
    for k in list(os.environ.keys()):
        if k.lower() in _PROXY_ENV_KEYS:
            os.environ.pop(k, None)


def _resolve_context_proxy(opts: dict[str, Any]) -> dict[str, Any] | None:
    """解析单次 context 的代理配置。

    - opts["direct"] 为真：强制直连（忽略任何 opts["proxy"]，返回 bypass="*" 显式直连配置，
      保证即便底层浏览器未带 --no-proxy-server 也不会命中环境代理或失败后回退代理）。
    - 否则若 opts["proxy"] 为非空字典：原样透传显式代理（供 web_reading / search_engine / clawhub）。
    - 否则：返回 None，沿用共享浏览器默认的 --no-proxy-server 直连。
    """
    if bool(opts.get("direct", False)):
        return dict(_DIRECT_CONTEXT_PROXY)
    proxy = opts.get("proxy")
    if isinstance(proxy, dict) and proxy:
        return cast(Dict[str, Any], proxy)
    return None

# 发送一帧到 client 的协程（已串行化），由 _serve_async 注入给 render。
SendFn = Callable[[dict[str, Any]], Awaitable[None]]


class _BrowserHub:
    """持有 playwright 与共享 browser，串行化启动、并发服务渲染请求。"""

    def __init__(self) -> None:
        self._pw: Any = None
        self._browser: Any = None
        self._channel_ok: bool | None = None  # None=未试, True=chrome 可用, False=回退 chromium
        self._launch_lock = asyncio.Lock()

    async def start(self) -> None:
        from playwright.async_api import async_playwright
        self._pw = await async_playwright().start()

    async def stop(self) -> None:
        try:
            if self._browser is not None:
                await self._browser.close()
        except Exception:
            pass
        try:
            if self._pw is not None:
                await self._pw.stop()
        except Exception:
            pass

    async def _ensure_browser(self, headless: bool, channel_pref: str | None):
        async with self._launch_lock:
            if self._browser is not None and self._browser.is_connected():
                return self._browser
            self._browser = None
            launch_kwargs: dict[str, Any] = {
                "headless": headless,
                "args": ["--no-proxy-server"],
                "env": _clean_browser_env(),
            }
            # 首次：优先 channel=chrome，失败回退到自带 chromium，并记住结果
            if channel_pref and self._channel_ok is not False:
                try:
                    self._browser = await self._pw.chromium.launch(
                        channel=channel_pref, **launch_kwargs
                    )
                    self._channel_ok = True
                    return self._browser
                except Exception:
                    self._channel_ok = False
            self._browser = await self._pw.chromium.launch(**launch_kwargs)
            return self._browser

    async def render(
        self,
        send: SendFn,
        req_id: str,
        specs: list[dict[str, Any]],
        opts: dict[str, Any],
    ) -> dict[str, Any]:
        """渲染一批 URL；用 send 流式发 EVT_PAGE（早期预览），返回最终 result 字典。"""
        headless = bool(opts.get("headless", True))
        channel_pref = opts.get("channel", "chrome")
        direct = bool(opts.get("direct", False))
        proxy = _resolve_context_proxy(opts)  # None、显式代理或强制直连 bypass="*"
        user_agent = opts.get("user_agent") or _DEFAULT_UA
        viewport = opts.get("viewport") or {"width": 1280, "height": 720}
        locale = opts.get("locale") or "zh-CN"
        wait_until = opts.get("wait_until") or "domcontentloaded"
        timeout_ms = int(opts.get("timeout_ms") or 20000)
        want_preview = bool(opts.get("want_preview", False))
        preview_quality = int(opts.get("preview_quality") or 50)
        persistent_profile = opts.get("persistent_profile")  # 仅 Google 等需 cookie 复用时

        context = None
        try:
            if persistent_profile:
                # 持久化 context（launch_persistent_context 即 browser+context 合一）
                ctx_kwargs: dict[str, Any] = dict(
                    headless=headless,
                    user_agent=user_agent,
                    viewport=viewport,
                    locale=locale,
                    env=_clean_browser_env(),
                )
                if not direct and proxy:
                    ctx_kwargs["proxy"] = proxy
                else:
                    ctx_kwargs["args"] = ["--no-proxy-server"]
                if channel_pref and self._channel_ok is not False:
                    try:
                        context = await self._pw.chromium.launch_persistent_context(
                            persistent_profile, channel=channel_pref, **ctx_kwargs
                        )
                        self._channel_ok = True
                    except Exception:
                        self._channel_ok = False
                if context is None:
                    context = await self._pw.chromium.launch_persistent_context(
                        persistent_profile, **ctx_kwargs
                    )
            else:
                browser = await self._ensure_browser(headless, channel_pref)
                ctx_kwargs = dict(user_agent=user_agent, viewport=viewport, locale=locale)
                if proxy:
                    ctx_kwargs["proxy"] = proxy
                context = await browser.new_context(**ctx_kwargs)

            async def one_tab(slot: int, url: str) -> dict[str, Any]:
                page = await context.new_page()
                out: dict[str, Any] = {"slot": slot, "url": url, "html": "",
                                       "final_url": url, "error": "", "preview": None}
                try:
                    await page.goto(url, wait_until=wait_until, timeout=timeout_ms)
                    if want_preview:
                        early = await _preview_jpeg(page, preview_quality)
                        if early:
                            out["preview"] = early
                            await send({"type": P.EVT_PAGE, "req_id": req_id,
                                        "slot": slot, "kind": "preview", "data_url": early})
                    try:
                        await page.wait_for_load_state("load", timeout=timeout_ms)
                    except Exception:
                        pass
                    out["html"] = await page.content()
                    try:
                        out["final_url"] = page.url or url
                    except Exception:
                        pass
                    if want_preview:
                        final = await _preview_jpeg(page, preview_quality)
                        if final and final != out.get("preview"):
                            out["preview"] = final
                            await send({"type": P.EVT_PAGE, "req_id": req_id,
                                        "slot": slot, "kind": "preview", "data_url": final})
                except Exception as e:
                    out["error"] = str(e)
                finally:
                    try:
                        await page.close()
                    except Exception:
                        pass
                return out

            results = await asyncio.gather(
                *[one_tab(i, s.get("url", "")) for i, s in enumerate(specs)],
                return_exceptions=True,
            )
            pages: list[dict[str, Any]] = []
            for i, r in enumerate(results):
                if isinstance(r, BaseException):
                    pages.append({"slot": i, "url": specs[i].get("url", ""),
                                  "html": "", "error": str(r), "preview": None})
                else:
                    pages.append(r)
            return {"type": P.RESP_RESULT, "req_id": req_id, "pages": pages}
        finally:
            try:
                if context is not None:
                    await context.close()  # persistent_context 的 close 等同关其浏览器
            except Exception:
                pass


    async def scrape(self, req_id: str, url: str, opts: dict[str, Any]) -> dict[str, Any]:
        """打开单页 SPA，等待渲染，滚动循环 + 反复 evaluate(extract_js) 增量抽取行。

        复刻 clawhub scrape 的逻辑（goto → wait_for_function → 滚动 N 轮、每轮 evaluate 抽取、
        按 dedupe_keys 去重、凑够 limit 或连续 stall 轮无新增则停）。返回 {rows, final_url}。
        """
        headless = bool(opts.get("headless", True))
        channel_pref = opts.get("channel", "chrome")
        proxy = _resolve_context_proxy(opts)
        user_agent = opts.get("user_agent") or _DEFAULT_UA
        viewport = opts.get("viewport") or {"width": 1280, "height": 720}
        locale = opts.get("locale") or "en-US"
        goto_timeout_ms = int(opts.get("goto_timeout_ms") or 60000)
        render_wait_ms = int(opts.get("render_wait_ms") or 55000)
        wait_js = opts.get("wait_js")
        extract_js = opts.get("extract_js")
        scroll_rounds = max(1, min(int(opts.get("scroll_rounds") or 24), 80))
        scroll_by = int(opts.get("scroll_by") or 1600)
        scroll_pause = float(opts.get("scroll_pause_ms") or 550) / 1000.0
        limit = int(opts.get("limit") or 25)
        dedupe_keys = opts.get("dedupe_keys") or ["href", "slug"]
        stall_max = int(opts.get("stall_max") or 4)

        rows: list[dict[str, Any]] = []
        seen: set[str] = set()

        def _merge(items: Any) -> None:
            if not isinstance(items, list):
                return
            items = cast(List[Any], items)
            for r in items:
                if not isinstance(r, dict):
                    continue
                r = cast(Dict[str, Any], r)
                key = ""
                for k in dedupe_keys:
                    v = str(r.get(k) or "").strip()
                    if v:
                        key = v
                        break
                if not key or key in seen:
                    continue
                seen.add(key)
                rows.append(r)

        browser = await self._ensure_browser(headless, channel_pref)
        ctx_kwargs: dict[str, Any] = dict(user_agent=user_agent, viewport=viewport, locale=locale)
        if proxy:
            ctx_kwargs["proxy"] = proxy
        context = await browser.new_context(**ctx_kwargs)
        final_url = url
        try:
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=goto_timeout_ms)
            for st, to in (("load", min(30000, goto_timeout_ms)), ("networkidle", 15000)):
                try:
                    await page.wait_for_load_state(st, timeout=to)
                except Exception:
                    pass
            if wait_js:
                try:
                    await page.wait_for_function(wait_js, timeout=render_wait_ms)
                except Exception:
                    pass
            stall = 0
            for _i in range(scroll_rounds):
                if extract_js:
                    _merge(await page.evaluate(extract_js))
                if len(rows) >= limit:
                    break
                prev = len(rows)
                await page.evaluate(f"window.scrollBy(0, {scroll_by})")
                await asyncio.sleep(scroll_pause)
                if extract_js:
                    _merge(await page.evaluate(extract_js))
                if len(rows) >= limit:
                    break
                if len(rows) == prev:
                    stall += 1
                    if stall >= stall_max:
                        break
                else:
                    stall = 0
            try:
                final_url = page.url or url
            except Exception:
                pass
            return {"type": P.RESP_RESULT, "req_id": req_id, "rows": rows[:limit], "final_url": final_url}
        finally:
            try:
                await context.close()
            except Exception:
                pass


    async def session(self, req_id: str, steps: list[dict[str, Any]], opts: dict[str, Any]) -> dict[str, Any]:
        """在单个页面上按序执行一串原语步骤，返回每步结果 [{ok, value|error}, ...]。

        支持的 action：goto / wait_for_selector / evaluate / get_attribute / inner_text /
        content / screenshot / sleep。步骤默认 stop_on_error=True（失败即停，其后步骤不返回）；读类步骤可
        显式置 false 以保证都执行。供 flowdoc 导入/导出等"交互序列"使用，worker 不含业务逻辑。
        """
        headless = bool(opts.get("headless", True))
        channel_pref = opts.get("channel", "chrome")
        proxy = _resolve_context_proxy(opts)
        user_agent = opts.get("user_agent")
        viewport = opts.get("viewport") or {"width": 1280, "height": 720}
        locale = opts.get("locale")
        default_timeout = int(opts.get("timeout_ms") or 30000)

        browser = await self._ensure_browser(headless, channel_pref)
        ctx_kwargs: dict[str, Any] = {"viewport": viewport}
        if user_agent:
            ctx_kwargs["user_agent"] = user_agent
        if locale:
            ctx_kwargs["locale"] = locale
        if proxy:
            ctx_kwargs["proxy"] = proxy
        context = await browser.new_context(**ctx_kwargs)
        if opts.get("offline"):
            await context.set_offline(True)
        results: list[dict[str, Any]] = []
        final_url = ""
        try:
            page = await context.new_page()
            for step in steps:
                action = step.get("action")
                to = int(step.get("timeout_ms") or default_timeout)
                try:
                    if action == "goto":
                        await page.goto(step["url"], wait_until=step.get("wait_until", "domcontentloaded"), timeout=to)
                        value: Any = None
                    elif action == "wait_for_selector":
                        await page.wait_for_selector(step["selector"], timeout=to)
                        value = True
                    elif action == "evaluate":
                        value = await page.evaluate(step["js"])
                    elif action == "get_attribute":
                        value = await page.get_attribute(step["selector"], step["name"])
                    elif action == "inner_text":
                        el = await page.query_selector(step["selector"])
                        value = (await el.inner_text()) if el else None
                    elif action == "content":
                        value = await page.content()
                    elif action == "screenshot":
                        value = await _preview_jpeg(page, max(1, min(int(step.get("quality") or 85), 100)))
                        if not value:
                            raise RuntimeError("Screenshot capture failed")
                    elif action == "sleep":
                        await asyncio.sleep(float(step.get("seconds") or 0))
                        value = None
                    else:
                        raise ValueError(f"unknown step action: {action!r}")
                    results.append({"ok": True, "value": value})
                except Exception as e:
                    results.append({"ok": False, "error": str(e)})
                    if step.get("stop_on_error", True):
                        break
            try:
                final_url = page.url
            except Exception:
                pass
            return {"type": P.RESP_RESULT, "req_id": req_id, "results": results, "final_url": final_url}
        finally:
            try:
                await context.close()
            except Exception:
                pass


async def _preview_jpeg(page: Any, quality: int) -> str | None:
    try:
        vp = cast(Dict[str, Any], page.viewport_size or {})
        w = max(320, min(int(vp.get("width") or 1280), 2560))
        h = max(200, min(int(vp.get("height") or 720), 1600))
        raw = await page.screenshot(type="jpeg", quality=quality,
                                    clip={"x": 0, "y": 0, "width": w, "height": h})
        if not raw:
            return None
        return "data:image/jpeg;base64," + base64.standard_b64encode(raw).decode("ascii")
    except Exception:
        return None


async def _serve_async(socket_path: str) -> None:
    _strip_proxy_env_in_place()
    reader, writer = await asyncio.open_unix_connection(socket_path)
    hub = _BrowserHub()
    await hub.start()

    # 写入需串行，避免并发请求/流式事件的帧交错
    write_lock = asyncio.Lock()

    async def send(obj: dict[str, Any]) -> None:
        async with write_lock:
            await P.write_frame(writer, obj)

    await send({"type": P.RESP_READY})

    async def handle(msg: dict[str, Any]) -> None:
        req_id = msg.get("req_id", "")
        try:
            mtype = msg.get("type")
            if mtype == P.REQ_RENDER:
                result = await hub.render(send, req_id, msg.get("specs") or [], msg.get("opts") or {})
                await send(result)
            elif mtype == P.REQ_SCRAPE:
                result = await hub.scrape(req_id, msg.get("url") or "", msg.get("opts") or {})
                await send(result)
            elif mtype == P.REQ_SESSION:
                result = await hub.session(req_id, msg.get("steps") or [], msg.get("opts") or {})
                await send(result)
            elif mtype == P.REQ_PING:
                await send({"type": P.RESP_PONG, "req_id": req_id})
        except Exception as e:
            await send({"type": P.RESP_ERROR, "req_id": req_id,
                        "error": f"{e}", "trace": traceback.format_exc()})

    tasks: set[asyncio.Task[Any]] = set()
    try:
        while True:
            msg = await P.read_frame(reader)
            if msg is None:
                break
            t = asyncio.create_task(handle(msg))
            tasks.add(t)
            t.add_done_callback(tasks.discard)
    finally:
        for t in tasks:
            t.cancel()
        await hub.stop()


def serve(socket_path: str) -> None:
    """multiprocessing spawn 的目标入口（顶层函数，可被子进程重导入后调用）。"""
    _strip_proxy_env_in_place()
    try:
        asyncio.run(_serve_async(socket_path))
    except (KeyboardInterrupt, SystemExit):
        pass
    except Exception:
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", required=True)
    args = ap.parse_args()
    serve(args.socket)
