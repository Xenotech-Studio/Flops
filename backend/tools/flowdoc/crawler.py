"""
通过 Playwright 爬取 FlowDoc 前端的 tools_for_backend 页面，复用前端的 Y.Doc↔Markdown 转换逻辑。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)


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
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "未安装 playwright，请 pip install playwright && playwright install chromium"}

    url = f"{base_url.rstrip('/')}/tools_for_backend/export_doc?doc_id={doc_id}"
    if access_token:
        url += f"&access_token={access_token}"

    try:
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch(headless=headless, channel="chrome")
            except Exception:
                browser = await p.chromium.launch(headless=headless)
            try:
                page = await browser.new_page()
                await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                # 须等 ok|error；[data-status] 会在 loading 阶段就匹配，导致立刻读到 loading 而误判
                await page.wait_for_selector(
                    '#tools-export-status[data-status="ok"], #tools-export-status[data-status="error"]',
                    timeout=timeout_ms,
                )
                status = await page.get_attribute("#tools-export-status", "data-status")
                if status == "ok":
                    markdown = await page.get_attribute("#tools-export-result", "data-markdown") or ""
                    return {"success": True, "markdown": markdown}
                if status == "error":
                    err_el = await page.query_selector("#tools-export-status")
                    err_text = await err_el.inner_text() if err_el else "未知错误"
                    return {"success": False, "error": err_text.replace("错误: ", "").strip()}
                return {"success": False, "error": f"导出超时或状态异常: {status}"}
            finally:
                await browser.close()
    except Exception as e:
        logger.exception("crawl_export_doc failed")
        return {"success": False, "error": str(e)}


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
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "未安装 playwright，请 pip install playwright && playwright install chromium"}

    url = f"{base_url.rstrip('/')}/tools_for_backend/import_to_doc?doc_id={doc_id}"
    if access_token:
        url += f"&access_token={access_token}"

    try:
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch(headless=True, channel="chrome")
            except Exception:
                browser = await p.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                await page.wait_for_selector("#tools-import-status", timeout=timeout_ms)
                use_edit = (
                    edit_old_string is not None
                    and edit_new_string is not None
                    and str(edit_old_string) != ""
                )
                if use_edit:
                    edit_obj: dict[str, Any] = {
                        "old_string": edit_old_string,
                        "new_string": edit_new_string,
                    }
                    edit_json = json.dumps(edit_obj, ensure_ascii=False)
                    await page.evaluate(
                        f"""
                        window.__IMPORT_EDIT__ = {edit_json};
                        window.__IMPORT_MARKDOWN__ = undefined;
                        window.dispatchEvent(new Event('import-markdown-ready'));
                        """
                    )
                else:
                    escaped = json.dumps(markdown)
                    await page.evaluate(
                        f"""
                        window.__IMPORT_EDIT__ = undefined;
                        window.__IMPORT_MARKDOWN__ = {escaped};
                        window.dispatchEvent(new Event('import-markdown-ready'));
                        """
                    )
                await page.wait_for_selector(
                    '#tools-import-status[data-status="ok"], #tools-import-status[data-status="error"]',
                    timeout=timeout_ms,
                )
                status = await page.get_attribute("#tools-import-status", "data-status")
                if status == "ok":
                    affected: list = []
                    raw_ids = await page.get_attribute("#tools-import-status", "data-affected-block-ids")
                    if raw_ids:
                        try:
                            parsed = json.loads(raw_ids)
                            if isinstance(parsed, list):
                                affected = parsed
                        except json.JSONDecodeError:
                            pass
                    affected_blocks: list = []
                    raw_blocks = await page.get_attribute("#tools-import-status", "data-affected-blocks")
                    if raw_blocks:
                        try:
                            pb = json.loads(raw_blocks)
                            if isinstance(pb, list):
                                affected_blocks = pb
                        except json.JSONDecodeError:
                            pass
                    return {
                        "success": True,
                        "affected_block_ids": affected,
                        "affected_blocks": affected_blocks,
                    }
                err_el = await page.query_selector("#tools-import-status")
                err_text = await err_el.inner_text() if err_el else "未知错误"
                return {"success": False, "error": err_text.replace("错误: ", "").strip()}
            finally:
                await browser.close()
    except Exception as e:
        logger.exception("crawl_import_to_doc failed")
        return {"success": False, "error": str(e)}
