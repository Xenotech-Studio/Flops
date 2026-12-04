"""
通过进程外浏览器服务爬取 FlowDoc 前端的 tools_for_backend 页面，复用前端的 Y.Doc↔Markdown 转换逻辑。

不再在本（多线程）API 进程内启动 Playwright——改为把"交互序列"（goto → wait_for_selector →
evaluate → 读状态）作为一串原语步骤发给独立浏览器 worker 子进程执行（client.session），
避免 fork 多线程进程导致的死锁（见 backend/tools/browser_service）。
"""
from __future__ import annotations

import json
import difflib
import logging
from urllib.parse import quote
from infra.device_attribution import current_origin_device_id
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple, cast

if TYPE_CHECKING:
    from agent.tools.browser_service.client import BrowserServiceClient

logger = logging.getLogger(__name__)

# 进程外浏览器服务客户端
_get_browser_client: Optional[Callable[[], "BrowserServiceClient"]]
try:
    from agent.tools.browser_service.client import get_client as _get_browser_client
except Exception:
    _get_browser_client = None


def _materialize_visuals(
    texts: Dict[str, Optional[str]], *, owner_id: str
) -> Tuple[Dict[str, Optional[str]], List[Dict[str, str]]]:
    """把待写入文本里的 ```flowdoc-visual id=… 简写展开成完整形态。

    resolver 查的是 Flops 的 visual store（database/visual_data.py）；查到即 touch_visual，
    刷新 last_used_at —— **"正要进一篇文档"是最强的"这张图在用"信号**，GC 靠它避免回收
    刚被引用的 visual（见 scripts/gc_visuals.py）。

    store 不可用（模块缺失等）时不阻断写入：没有简写要物化的文档本来就不受影响，
    真有简写的话会在下面走 resolver 异常 → errors → 整篇不写。
    """
    from agent.tools.flowdoc.visual_materialize import materialize_all

    # Always validate syntax, even when no well-formed shorthand was found.
    # Store imports stay lazy: ordinary code and complete visuals need no IO.
    def resolver(visual_id: str) -> Dict[str, Any]:
        from agent.tools.general import data as visual_data

        rec = visual_data.get_visual(visual_id, str(owner_id or "") or None)
        visual_data.touch_visual(visual_id)
        return rec

    return materialize_all(texts, resolver)


def _edit_payload(base: str, target: str, allowed_ranges: Optional[List[Tuple[int, int]]] = None) -> Dict[str, Any]:
    offsets = [0]
    for char in base:
        offsets.append(offsets[-1] + (2 if ord(char) > 0xFFFF else 1))
    # Diff lines first: character-level SequenceMatcher(autojunk=False) is
    # quadratic on long, repetitive reports. Trim equal edges inside each hunk
    # so unchanged separator newlines do not enlarge the authorized edit scope.
    before_lines = base.splitlines(keepends=True)
    after_lines = target.splitlines(keepends=True)
    line_offsets = [0]
    for line in before_lines:
        line_offsets.append(line_offsets[-1] + len(line))
    replacements: List[Dict[str, Any]] = []
    for tag, a, b, c, d in difflib.SequenceMatcher(None, before_lines, after_lines, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        old = "".join(before_lines[a:b])
        new = "".join(after_lines[c:d])
        left = 0
        while left < min(len(old), len(new)) and old[left] == new[left]:
            left += 1
        right = 0
        while right < min(len(old), len(new)) - left and old[len(old) - right - 1] == new[len(new) - right - 1]:
            right += 1
        start = line_offsets[a] + left
        end = line_offsets[b] - right
        replacements.append({"start": offsets[start], "end": offsets[end], "new_string": new[left:len(new) - right]})
    payload: Dict[str, Any] = {"base_markdown": base, "replacements": replacements}
    if allowed_ranges is not None:
        payload["allowed_ranges"] = [{"start": offsets[a], "end": offsets[b]} for a, b in allowed_ranges]
    return payload


def _first_error(results: List[Dict[str, Any]], fallback: str) -> str:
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
) -> Dict[str, Any]:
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

    steps: List[Dict[str, Any]] = [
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
        # 强制直连 FlowDoc：不受父进程/共享浏览器继承的 HTTP(S)_PROXY / ALL_PROXY 影响，失败不回退代理
        res = await client.session(
            steps,
            opts={"headless": headless, "timeout_ms": timeout_ms, "direct": True, "proxy": None},
            timeout=timeout_ms / 1000 + 30,
        )
    except Exception as e:
        logger.exception("crawl_export_doc failed")
        return {"success": False, "error": str(e)}

    rs: List[Dict[str, Any]] = res.get("results") or []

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
    owner_id: str = "",
    edit_base_markdown: Optional[str] = None,
    edit_ranges: Optional[List[Tuple[int, int]]] = None,
    edit_focus: Optional[Tuple[str, str]] = None,
) -> Dict[str, Any]:
    """
    爬取 /tools_for_backend/import_to_doc 页面，将 Markdown 写入文档。
    注入 __IMPORT_MARKDOWN__（全量）或 __IMPORT_EDIT__（old/new，与协作态 md 单次替换）后触发 import-markdown-ready。
    返回 {"success": True, "affected_block_ids": [...]} 或 {"success": False, "error": "..."}

    ``owner_id``：当前用户，用于把 ```flowdoc-visual id=vis_x 简写引用物化成完整节点
    （查 visual store 拿 code/mode/png/rev）。物化放在这一层是因为它是**所有** md 写入路径
    的唯一收口——write / edit / patch / create_from_md 全经过这里，挂在这儿就不可能被绕过。
    """
    client = _get_browser_client() if _get_browser_client else None
    if client is None:
        return {"success": False, "error": "browser service 不可用"}

    # ── visual 简写物化 ──────────────────────────────────────────────────
    # 只物化**要写进文档**的文本。edit_old_string 是用来匹配文档现有内容的检索串，
    # 物化它会让它匹配不上任何东西、edit 直接失效，故绝不能进去。
    materialized, mat_errors = _materialize_visuals(
        {"markdown": markdown, "edit_new_string": edit_new_string},
        owner_id=owner_id,
    )
    if mat_errors:
        # 有引用解析不了就整篇不写：半物化的文档会在正文里留下空的 visual 块，
        # agent 未必察觉，比"什么都没写 + 一条清楚的错误"糟糕得多。
        # 文档保持原样 ⇒ agent 手里的简写形态也就自然还在，改对 id 重发即可。
        from agent.tools.flowdoc.visual_materialize import format_errors

        return {"success": False, "error": format_errors(mat_errors), "validation_errors": mat_errors, "body_unchanged": True}
    markdown = materialized.get("markdown") or ""
    edit_new_string = materialized.get("edit_new_string")

    url = f"{base_url.rstrip('/')}/tools_for_backend/import_to_doc?doc_id={doc_id}"
    url += f"&origin_device_id={quote(current_origin_device_id(), safe='')}"
    if access_token:
        url += f"&access_token={access_token}"

    use_edit = (
        edit_old_string is not None
        and edit_new_string is not None
        and str(edit_old_string) != ""
    )
    if edit_base_markdown is not None:
        # Keep disjoint edits disjoint, including replacements that use the full
        # import fallback. JS offsets count UTF-16 units, Python counts codepoints.
        base = edit_base_markdown.replace("\r\n", "\n")
        target = markdown.replace("\r\n", "\n")
        payload = _edit_payload(base, target, edit_ranges)
        if edit_focus is not None:
            # UI anchors only; never materialize an isolated source fragment.
            payload["focus"] = {"old_string": edit_focus[0], "new_string": edit_focus[1]}
        edit_json = json.dumps(payload, ensure_ascii=False)
        inject_js = f"""
            window.__IMPORT_EDIT__ = {edit_json};
            window.__IMPORT_MARKDOWN__ = undefined;
            window.dispatchEvent(new Event('import-markdown-ready'));
        """
    elif use_edit:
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

    steps: List[Dict[str, Any]] = [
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
        # 强制直连 FlowDoc：不受父进程/共享浏览器继承的 HTTP(S)_PROXY / ALL_PROXY 影响，失败不回退代理
        res = await client.session(
            steps,
            opts={"headless": True, "timeout_ms": timeout_ms, "direct": True, "proxy": None},
            timeout=timeout_ms / 1000 + 30,
        )
    except Exception as e:
        logger.exception("crawl_import_to_doc failed")
        return {"success": False, "error": str(e)}

    rs: List[Dict[str, Any]] = res.get("results") or []

    def ok(i: int) -> bool:
        return i < len(rs) and bool(rs[i].get("ok"))

    def val(i: int) -> Any:
        return rs[i].get("value") if ok(i) else None

    if not ok(3):  # goto / wait / evaluate / 终态 wait 任一失败
        return {"success": False, "error": _first_error(rs, "导入超时或状态异常")}
    status = val(4)
    if status == "ok":
        def _parse_list(raw: Any) -> List[Any]:
            if not raw:
                return []
            try:
                parsed: Any = json.loads(raw)
                return cast(List[Any], parsed) if isinstance(parsed, list) else []
            except json.JSONDecodeError:
                return []
        sid = val(7)
        out: Dict[str, Any] = {
            "success": True,
            "affected_block_ids": _parse_list(val(5)),
            "affected_blocks": _parse_list(val(6)),
        }
        if isinstance(sid, str) and sid:
            out["snapshot_id"] = sid
        return out
    return {"success": False, "error": (val(8) or "未知错误").replace("错误: ", "").strip()}
