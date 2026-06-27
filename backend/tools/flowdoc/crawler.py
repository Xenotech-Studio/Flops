"""
通过进程外浏览器服务爬取 FlowDoc 前端的 tools_for_backend 页面，复用前端的 Y.Doc↔Markdown 转换逻辑。

不再在本（多线程）API 进程内启动 Playwright——改为把"交互序列"（goto → wait_for_selector →
evaluate → 读状态）作为一串原语步骤发给独立浏览器 worker 子进程执行（client.session），
避免 fork 多线程进程导致的死锁（见 backend/tools/browser_service）。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

# 进程外浏览器服务客户端
try:
    from tools.browser_service.client import get_client as _get_browser_client
except Exception:
    _get_browser_client = None


def _first_error(results: list[dict], fallback: str) -> str:
    """步骤因 stop_on_error 中断时，最后一条即失败步骤；取其 error。"""
    for r in reversed(results):
        if not r.get("ok"):
            return str(r.get("error") or fallback)
    return fallback


async def crawl_export_doc(
    base_url: str,
    doc_id: str,
    access_token: str,
    timeout_ms: int = 30000,
    headless: bool = True,
) -> dict:
    """
    爬取 /tools_for_backend/export_doc 页面，获取文档的 Markdown 内容。
    返回 {"success": True, "markdown": "..."} 或 {"success": False, "error": "..."}
    """
    client = _get_browser_client() if _get_browser_client else None
    if client is None:
        return {"success": False, "error": "browser service 不可用"}

    url = f"{base_url.rstrip('/')}/tools_for_backend/export_doc?doc_id={doc_id}"
    if access_token:
        url += f"&access_token={access_token}"

    steps = [
        {"action": "goto", "url": url, "timeout_ms": timeout_ms},
        # 须等 ok|error；[data-status] 会在 loading 阶段就匹配，导致立刻读到 loading 而误判
        {"action": "wait_for_selector",
         "selector": '#tools-export-status[data-status="ok"], #tools-export-status[data-status="error"]',
         "timeout_ms": timeout_ms},
        {"action": "get_attribute", "selector": "#tools-export-status", "name": "data-status", "stop_on_error": False},
        {"action": "get_attribute", "selector": "#tools-export-result", "name": "data-markdown", "stop_on_error": False},
        {"action": "inner_text", "selector": "#tools-export-status", "stop_on_error": False},
    ]
    try:
        res = await client.session(steps, opts={"headless": headless, "timeout_ms": timeout_ms},
                                   timeout=timeout_ms / 1000 + 30)
    except Exception as e:
        logger.exception("crawl_export_doc failed")
        return {"success": False, "error": str(e)}

    rs = res.get("results") or []

    def ok(i: int) -> bool:
        return i < len(rs) and bool(rs[i].get("ok"))

    def val(i: int) -> Any:
        return rs[i].get("value") if ok(i) else None

    if not ok(1):  # goto 或 wait_for_selector 失败
        return {"success": False, "error": _first_error(rs, "导出超时或状态异常")}
    status = val(2)
    if status == "ok":
        return {"success": True, "markdown": val(3) or ""}
    if status == "error":
        return {"success": False, "error": (val(4) or "未知错误").replace("错误: ", "").strip()}
    return {"success": False, "error": f"导出超时或状态异常: {status}"}


async def crawl_import_to_doc(
    base_url: str,
    doc_id: str,
    markdown: str,
    access_token: str,
    timeout_ms: int = 45000,
    *,
    edit_old_string: Optional[str] = None,
    edit_new_string: Optional[str] = None,
) -> dict:
    """
    爬取 /tools_for_backend/import_to_doc 页面，将 Markdown 写入文档。
    注入 __IMPORT_MARKDOWN__（全量）或 __IMPORT_EDIT__（old/new，与协作态 md 单次替换）后触发 import-markdown-ready。
    返回 {"success": True, "affected_block_ids": [...]} 或 {"success": False, "error": "..."}
    """
    client = _get_browser_client() if _get_browser_client else None
    if client is None:
        return {"success": False, "error": "browser service 不可用"}

    url = f"{base_url.rstrip('/')}/tools_for_backend/import_to_doc?doc_id={doc_id}"
    if access_token:
        url += f"&access_token={access_token}"

    use_edit = (
        edit_old_string is not None
        and edit_new_string is not None
        and str(edit_old_string) != ""
    )
    if use_edit:
        edit_json = json.dumps({"old_string": edit_old_string, "new_string": edit_new_string}, ensure_ascii=False)
        inject_js = f"""
            window.__IMPORT_EDIT__ = {edit_json};
            window.__IMPORT_MARKDOWN__ = undefined;
            window.dispatchEvent(new Event('import-markdown-ready'));
        """
    else:
        escaped = json.dumps(markdown)
        inject_js = f"""
            window.__IMPORT_EDIT__ = undefined;
            window.__IMPORT_MARKDOWN__ = {escaped};
            window.dispatchEvent(new Event('import-markdown-ready'));
        """

    steps = [
        {"action": "goto", "url": url, "timeout_ms": timeout_ms},
        {"action": "wait_for_selector", "selector": "#tools-import-status", "timeout_ms": timeout_ms},
        {"action": "evaluate", "js": inject_js},
        {"action": "wait_for_selector",
         "selector": '#tools-import-status[data-status="ok"], #tools-import-status[data-status="error"]',
         "timeout_ms": timeout_ms},
        {"action": "get_attribute", "selector": "#tools-import-status", "name": "data-status", "stop_on_error": False},
        {"action": "get_attribute", "selector": "#tools-import-status", "name": "data-affected-block-ids", "stop_on_error": False},
        {"action": "get_attribute", "selector": "#tools-import-status", "name": "data-affected-blocks", "stop_on_error": False},
        {"action": "get_attribute", "selector": "#tools-import-status", "name": "data-snapshot-id", "stop_on_error": False},
        {"action": "inner_text", "selector": "#tools-import-status", "stop_on_error": False},
    ]
    try:
        res = await client.session(steps, opts={"headless": True, "timeout_ms": timeout_ms},
                                   timeout=timeout_ms / 1000 + 30)
    except Exception as e:
        logger.exception("crawl_import_to_doc failed")
        return {"success": False, "error": str(e)}

    rs = res.get("results") or []

    def ok(i: int) -> bool:
        return i < len(rs) and bool(rs[i].get("ok"))

    def val(i: int) -> Any:
        return rs[i].get("value") if ok(i) else None

    if not ok(3):  # goto / wait / evaluate / 终态 wait 任一失败
        return {"success": False, "error": _first_error(rs, "导入超时或状态异常")}
    status = val(4)
    if status == "ok":
        def _parse_list(raw: Any) -> list:
            if not raw:
                return []
            try:
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, list) else []
            except json.JSONDecodeError:
                return []
        sid = val(7)
        out = {
            "success": True,
            "affected_block_ids": _parse_list(val(5)),
            "affected_blocks": _parse_list(val(6)),
        }
        if isinstance(sid, str) and sid:
            out["snapshot_id"] = sid
        return out
    return {"success": False, "error": (val(8) or "未知错误").replace("错误: ", "").strip()}
