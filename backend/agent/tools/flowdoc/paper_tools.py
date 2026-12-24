"""
FlowDoc Paper（arxiv HTML）Agent 工具：经 flowdoc-server /api/paper/agent/* 访问。
另含从 URL 导入 PDF 为 paper 节点（下载后重传 COS，与聊天附件 URL 隔离）。
"""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional, cast
from urllib.parse import unquote, urlparse

import httpx
from infra.device_attribution import origin_headers

from agent.tools.flowdoc.client import create_tree_item, get_item, update_tree_item
from agent.tools.output_truncate import truncate_tool_output
from agent.llm_system.proxy_config import get_proxy_url
from infra.flow_upload import bytes_to_cos_url

logger = logging.getLogger(__name__)

# 与 Flops /api/file_to_url 默认单文件上限一致量级
_DEFAULT_PAPER_IMPORT_MAX_BYTES = 52_428_800

TOOL_DOC_PAPER_GET_SECTIONS = {
    "type": "function",
    "function": {
        "name": "doc_paper_get_sections",
        "description": (
            "读取 FlowDoc 中 **paper** 类型节点的论文章节结构（一至三级标题），"
            "仅使用**已缓存**的 arXiv 实验性 HTML（与前端「不强制重爬」一致）。"
            "须先用 get_doc_tree 找到 paper 的节点 id。若返回 error_code=html_not_cached，"
            "先调用 doc_paper_bake_html 抓取后再试；若 no_html_available 则该论文可能没有 HTML 版。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {
                    "type": "string",
                    "description": "paper 节点的 item id（与 read_doc 所用 id 同源，来自 get_doc_tree）。",
                },
            },
            "required": ["doc_id"],
        },
    },
}

TOOL_DOC_PAPER_READ = {
    "type": "function",
    "function": {
        "name": "doc_paper_read",
        "description": (
            "读取 paper 的正文：默认返回**全文纯文本摘录**（有 max_chars 截断）；"
            "指定 section_id（get_sections 返回）、outline_index（同上列表下标）或 "
            "section_path（如 [\"3\",\"2\"] 表示 3.2 节）则返回该**章节**子树内容。"
            "output=text 为纯文本，output=html 为 HTML 片段。仅读已缓存 HTML；"
            "未缓存时须先 doc_paper_bake_html。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {"type": "string", "description": "paper 节点 id。"},
                "section_id": {
                    "type": "string",
                    "description": "可选。doc_paper_get_sections 返回的 section_id。",
                },
                "outline_index": {
                    "type": "integer",
                    "description": "可选。章节在 get_sections 列表中的 outline_index。",
                },
                "section_path": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": '可选。章节编号路径，如 ["3","2"] 对应 3.2 节。',
                },
                "max_chars": {
                    "type": "integer",
                    "description": "输出最大字符数（默认 24000，上限 200000）。",
                    "default": 24000,
                },
                "output": {
                    "type": "string",
                    "description": 'text（默认）或 html。',
                    "enum": ["text", "html"],
                    "default": "text",
                },
            },
            "required": ["doc_id"],
        },
    },
}

TOOL_DOC_PAPER_IMPORT_FROM_PDF_URL = {
    "type": "function",
    "function": {
        "name": "doc_paper_import_from_pdf_url",
        "description": (
            "从 **PDF 的 HTTPS（或 HTTP）链接**下载文件（例如用户聊天附件的 COS URL），在服务端 **重新上传到 COS 得到新的 pdf_url**，"
            "再创建 FlowDoc 中 **paper** 类型节点并写入 meta（**不会**把原始附件 URL 当作论文的最终 pdf_url，二者隔离）。"
            "行为对齐独立站中向空 paper 拖入 PDF：新 COS 链接 + 清除旧 arXiv 缓存字段。"
            "可选 `try_bake_html=true`（默认）在成功后调用与 `doc_paper_bake_html` 相同的抓取以尝试获得 arXiv HTML；"
            "若失败或论文非 arXiv，可再手动调用 `doc_paper_bake_html`，或使用 `fetch_url_rendered` 等工具阅读相关网页作为备选。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "source_pdf_url": {
                    "type": "string",
                    "description": "指向 PDF 资源的完整 URL（https://…；聊天附件 COS 链接亦可）。",
                },
                "parent_id": {
                    "type": "string",
                    "description": "可选。父文件夹节点 id；不传或空字符串 \"\" 则创建在用户正式根目录下。用户要求导入的论文属正式交付物，应放入正式目录（遵从指定目录或结合上下文与 doc_get_tree 合理落位；真不清楚时用 ask_user_question 给出真实目录选项）；仅临时/过程性资料或用户明确要求放「Flops草稿区」时才传 \"@drafts\"。",
                },
                "title": {
                    "type": "string",
                    "description": "可选。paper 在树中的显示名称；默认根据文件名或「导入的 PDF」。",
                },
                "try_bake_html": {
                    "type": "boolean",
                    "description": "是否在导入成功后尝试 doc_paper_bake_html（默认 true）。",
                    "default": True,
                },
            },
            "required": ["source_pdf_url"],
        },
    },
}


TOOL_DOC_PAPER_IMPORT_FROM_ARXIV = {
    "type": "function",
    "function": {
        "name": "doc_paper_import_from_arxiv",
        "description": (
            "通过 **arXiv ID**（多种写法均可）导入论文：自动组装 PDF 链接与 HTML 链接，"
            "下载 PDF 并重传 COS，创建 FlowDoc **paper** 节点并写入 meta（含 `arxiv_id`）。"
            "支持的输入格式：\n"
            "- 纯 ID：`2301.12345`、`2301.12345v2`、`cs/0301001`\n"
            "- 带前缀：`arxiv:2301.12345`\n"
            "- abs 页面 URL：`https://arxiv.org/abs/2301.12345`\n"
            "- PDF URL：`https://arxiv.org/pdf/2301.12345.pdf`\n"
            "成功后自动尝试 `doc_paper_bake_html` 抓取实验性 HTML（可关闭）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "arxiv_id": {
                    "type": "string",
                    "description": "arXiv 论文标识，支持上述多种格式。",
                },
                "parent_id": {
                    "type": "string",
                    "description": "可选。父文件夹节点 id；不传或空字符串 \"\" 则创建在用户正式根目录下。用户要求导入的论文属正式交付物，应放入正式目录（遵从指定目录或结合上下文与 doc_get_tree 合理落位；真不清楚时用 ask_user_question 给出真实目录选项）；仅临时/过程性资料或用户明确要求放「Flops草稿区」时才传 \"@drafts\"。",
                },
                "title": {
                    "type": "string",
                    "description": "可选。paper 在树中的显示名称；默认用 arXiv ID。",
                },
                "try_bake_html": {
                    "type": "boolean",
                    "description": "是否在导入成功后尝试抓取 arXiv HTML（默认 true）。",
                    "default": True,
                },
            },
            "required": ["arxiv_id"],
        },
    },
}


# ── arXiv ID 正规化 ─────────────────────────────────────────────

# 新式：YYMM.NNNNN[vN]
_ARXIV_NEW_RE = re.compile(
    r"(?:arxiv[:\s])?(?:https?://arxiv\.org/(?:abs|pdf|html)/)?([0-9]{4}\.[0-9]{4,5}(?:v\d+)?)",
    re.IGNORECASE,
)
# 老式：category/YYMMNNN[vN]
_ARXIV_OLD_RE = re.compile(
    r"(?:arxiv[:\s])?(?:https?://arxiv\.org/(?:abs|pdf|html)/)?([a-zA-Z.-]+/[0-9]{7}(?:v\d+)?)",
    re.IGNORECASE,
)


def _normalize_arxiv_id(raw: str) -> Optional[str]:
    """从用户任意写法中提取规范化的 arXiv ID（含可选 vN）。"""
    s = (raw or "").strip().rstrip("/").rstrip(".pdf").rstrip(".PDF")
    for pat in (_ARXIV_NEW_RE, _ARXIV_OLD_RE):
        m = pat.search(s)
        if m:
            return m.group(1)
    return None


async def doc_paper_import_from_arxiv_handler(
    arxiv_id: str,
    *,
    base_url: str,
    auth_header: str,
    parent_id: Optional[str] = None,
    title: Optional[str] = None,
    try_bake_html: bool = True,
) -> Dict[str, Any]:
    """
    解析 arXiv ID → 组装 PDF URL → 下载 → 重传 COS → 创建 paper → 写 meta（含 arxiv_id）。
    """
    normalized = _normalize_arxiv_id(arxiv_id or "")
    if not normalized:
        return {
            "success": False,
            "error": f"无法识别的 arXiv ID 格式：{arxiv_id!r}",
            "hint": "请传入如 2301.12345、arxiv:2301.12345v2 或 https://arxiv.org/abs/2301.12345 格式。",
        }

    # 去掉版本号后的 base ID（供 HTML URL 使用）
    base_id = re.sub(r"v\d+$", "", normalized, flags=re.IGNORECASE)

    pdf_url = f"https://arxiv.org/pdf/{normalized}.pdf"
    html_url = f"https://arxiv.org/html/{base_id}"

    # 下载 PDF
    try:
        raw = await _download_pdf_bytes_bounded(pdf_url, _DEFAULT_PAPER_IMPORT_MAX_BYTES)
    except Exception as e:
        logger.exception("doc_paper_import_from_arxiv: download failed")
        return {"success": False, "error": f"下载 arXiv PDF 失败（{pdf_url}）: {e}"}

    if len(raw) < 8 or not raw.startswith(b"%PDF"):
        return {"success": False, "error": "下载内容不是有效的 PDF（缺少 %PDF 头）"}

    # 上传 COS
    safe_id = re.sub(r"[^\w.\-]", "_", normalized)
    object_name = f"{safe_id}.pdf"
    try:
        new_pdf_url = await asyncio.to_thread(
            bytes_to_cos_url,
            raw,
            folder_name="paper-imports/",
            object_name=object_name,
            content_type="application/pdf",
        )
    except Exception as e:
        logger.exception("doc_paper_import_from_arxiv: re-upload failed")
        return {"success": False, "error": f"重新上传到 COS 失败: {e}"}

    display_name = (title or "").strip() or normalized
    pid = str(parent_id).strip() if parent_id else None
    if pid == "":
        pid = None

    # 创建 paper 节点
    try:
        item = await create_tree_item(
            base_url,
            auth_header,
            display_name,
            "paper",
            parent_id=pid,
        )
    except Exception as e:
        logger.exception("doc_paper_import_from_arxiv: create paper failed")
        return {"success": False, "error": f"创建 paper 节点失败: {e}", "pdf_reuploaded_url": new_pdf_url}

    doc_id = str(item.get("id") or "").strip()
    if not doc_id:
        return {"success": False, "error": "创建 paper 后未返回 id", "pdf_reuploaded_url": new_pdf_url}

    # 写入 meta（含 arxiv_id 和 html_url）
    try:
        prev = await get_item(base_url, auth_header, doc_id)
    except Exception:
        prev = item

    prev_meta_raw = prev.get("meta")
    prev_meta = cast(Dict[str, Any], prev_meta_raw) if isinstance(prev_meta_raw, dict) else {}
    next_meta: Dict[str, Any] = dict(prev_meta)
    next_meta["pdf_url"] = new_pdf_url
    next_meta["pdf_original_name"] = object_name
    next_meta["arxiv_id"] = normalized
    next_meta["arxiv_html_url"] = html_url

    try:
        updated = await update_tree_item(
            base_url,
            auth_header,
            doc_id,
            meta=next_meta,
        )
    except Exception as e:
        logger.exception("doc_paper_import_from_arxiv: update meta failed")
        return {
            "success": False,
            "error": f"写入 paper meta 失败: {e}",
            "doc_id": doc_id,
            "pdf_reuploaded_url": new_pdf_url,
        }

    out: Dict[str, Any] = {
        "success": True,
        "doc_id": doc_id,
        "item_id": doc_id,
        "arxiv_id": normalized,
        "paper_name": updated.get("name") or display_name,
        "pdf_url": new_pdf_url,
        "arxiv_pdf_url": pdf_url,
        "arxiv_html_url": html_url,
    }

    if try_bake_html:
        bake = await doc_paper_bake_html_handler(
            doc_id,
            base_url=base_url,
            auth_header=auth_header,
            force_refresh=False,
        )
        out["bake_html"] = bake
        if not bake.get("success"):
            out["hint"] = (
                "HTML 抓取未成功时可再调用 doc_paper_bake_html，或通过 fetch_url_rendered 直接阅读 "
                f"{html_url} 作为备选。"
            )

    return truncate_tool_output(out)


TOOL_DOC_PAPER_BAKE_HTML = {
    "type": "function",
    "function": {
        "name": "doc_paper_bake_html",
        "description": (
            "对 paper 触发 **arXiv HTML 抓取并写入缓存**（Playwright，与前端拉取 HTML 一致）。"
            "在 doc_paper_get_sections / doc_paper_read 报 html_not_cached 时调用。"
            "html_locked 时会失败。无实验性 HTML 时返回 no_html_available。"
            "抓取耗时可能较长；成功后用 get_sections 再读结构。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {"type": "string", "description": "paper 节点 id。"},
                "force_refresh": {
                    "type": "boolean",
                    "description": "是否强制重新爬取覆盖缓存（默认 false）。",
                    "default": False,
                },
            },
            "required": ["doc_id"],
        },
    },
}


async def _paper_agent_post(
    base_url: str,
    auth_header: str,
    path_suffix: str,
    json_body: Dict[str, Any],
    *,
    timeout: float = 120.0,
) -> Any:
    url = f"{base_url.rstrip('/')}/api/paper/agent/{path_suffix}"
    headers = {"Authorization": auth_header.strip(), "Content-Type": "application/json"}
    # FlowDoc 内部兄弟调用：强制直连，不读进程 proxy env（否则重演 502）
    async with httpx.AsyncClient(timeout=timeout, trust_env=False, headers=origin_headers()) as client:
        r = await client.post(url, headers=headers, json=json_body)
    try:
        return r.json()
    except Exception:
        return {"ok": False, "error": (r.text or "")[:2000] or f"HTTP {r.status_code}"}


def _map_paper_agent_result(data: Any) -> Dict[str, Any]:
    if not isinstance(data, dict):
        return {"success": False, "error": "FlowDoc Paper API 返回非 JSON"}
    data = cast(Dict[str, Any], data)
    if data.get("ok") is True:
        out: Dict[str, Any] = {**data, "success": True}
        out.pop("ok", None)
        return truncate_tool_output(out)
    msg = data.get("error") or data.get("message") or "paper agent 请求失败"
    err_code = data.get("error_code")
    slim: Dict[str, Any] = {
        "success": False,
        "error": msg,
    }
    if err_code:
        slim["error_code"] = err_code
    for k in ("extract_arxiv", "item_id", "arxiv_html_url", "detail", "hint"):
        if k in data and data[k] is not None:
            slim[k] = data[k]
    return slim


async def doc_paper_get_sections_handler(
    doc_id: str,
    *,
    base_url: str,
    auth_header: str,
) -> Dict[str, Any]:
    data = await _paper_agent_post(
        base_url,
        auth_header,
        "get-sections",
        {"item_id": (doc_id or "").strip()},
        timeout=90.0,
    )
    return _map_paper_agent_result(data)


async def doc_paper_read_handler(
    doc_id: str,
    *,
    base_url: str,
    auth_header: str,
    section_id: Optional[str] = None,
    outline_index: Optional[int] = None,
    section_path: Optional[List[str]] = None,
    max_chars: int = 24000,
    output: str = "text",
) -> Dict[str, Any]:
    body: Dict[str, Any] = {"item_id": (doc_id or "").strip(), "max_chars": int(max_chars), "output": output}
    if section_id:
        body["section_id"] = str(section_id).strip()
    if outline_index is not None:
        body["outline_index"] = int(outline_index)
    if section_path:
        body["section_path"] = [str(x) for x in section_path if str(x).strip()]
    data = await _paper_agent_post(base_url, auth_header, "read", body, timeout=90.0)
    return _map_paper_agent_result(data)


async def doc_paper_bake_html_handler(
    doc_id: str,
    *,
    base_url: str,
    auth_header: str,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    data = await _paper_agent_post(
        base_url,
        auth_header,
        "bake-html",
        {"item_id": (doc_id or "").strip(), "force_refresh": bool(force_refresh)},
        timeout=300.0,
    )
    return _map_paper_agent_result(data)


def _safe_pdf_object_name(url: str, fallback_stem: str) -> str:
    path = urlparse(url).path or ""
    base = path.rsplit("/", 1)[-1] or ""
    base = unquote(base).strip()
    if not base.lower().endswith(".pdf"):
        base = f"{base}.pdf" if base else f"{fallback_stem}.pdf"
    base = re.sub(r"[^\w.\-]", "_", base).strip("._") or f"{fallback_stem}.pdf"
    return base[:160]


class _PdfUrlBlockedError(Exception):
    def __init__(self, err_dict: Dict[str, Any]) -> None:
        super().__init__(str(err_dict.get("error") or "blocked"))
        self.err_dict = err_dict


_PDF_MAX_REDIRECTS = 10


async def _download_pdf_bytes_bounded(
    url: str,
    max_bytes: int,
    *,
    url_guard: Optional[Callable[[str], Awaitable[Optional[Dict[str, Any]]]]] = None,
) -> bytes:
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        raise ValueError("source_pdf_url 须为 http(s) 链接")
    if url_guard is not None:
        blk = await url_guard(u)
        if blk is not None:
            raise _PdfUrlBlockedError(blk)
    # 外部 PDF（arXiv 等）：显式逐跳检查重定向 Location，防止 301/302 跳转到受保护 DOC_ATTACHMENTS
    async with httpx.AsyncClient(
        follow_redirects=False, timeout=httpx.Timeout(180.0), proxy=get_proxy_url(), trust_env=False
    ) as client:
        cur_url = u
        for _ in range(_PDF_MAX_REDIRECTS + 1):
            async with client.stream("GET", cur_url) as r:
                if r.status_code in (301, 302, 303, 307, 308):
                    loc = (r.headers.get("location") or "").strip()
                    if not loc:
                        r.raise_for_status()
                    next_url = str(httpx.URL(cur_url).join(loc))
                    if not next_url.startswith(("http://", "https://")):
                        raise ValueError("重定向目标须为 http(s) 链接")
                    if url_guard is not None:
                        blk = await url_guard(next_url)
                        if blk is not None:
                            raise _PdfUrlBlockedError(blk)
                    cur_url = next_url
                    continue
                r.raise_for_status()
                chunks: List[bytes] = []
                total = 0
                async for chunk in r.aiter_bytes(1024 * 1024):
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"PDF 超过大小上限（{max_bytes} 字节）")
                    chunks.append(chunk)
                return b"".join(chunks)
        raise ValueError(f"PDF 重定向次数超过上限（{_PDF_MAX_REDIRECTS}）")


async def doc_paper_import_from_pdf_url_handler(
    source_pdf_url: str,
    *,
    base_url: str,
    auth_header: str,
    parent_id: Optional[str] = None,
    title: Optional[str] = None,
    try_bake_html: bool = True,
    url_guard: Optional[Callable[[str], Awaitable[Optional[Dict[str, Any]]]]] = None,
) -> Dict[str, Any]:
    """
    下载 PDF → 重传 COS → 创建 paper → 写入 meta（与独立站拖 PDF 一致）。
    flowdoc-server 在 PUT 变更 pdf_url 后会自动按「重新解析」同等逻辑解析 arXiv 并写回 item.meta；
    再可选 try_bake_html 抓取 HTML 快照。
    """
    src = (source_pdf_url or "").strip()
    if not src:
        return {"success": False, "error": "source_pdf_url 不能为空"}

    try:
        raw = await _download_pdf_bytes_bounded(src, _DEFAULT_PAPER_IMPORT_MAX_BYTES, url_guard=url_guard)
    except _PdfUrlBlockedError as blk_exc:
        return blk_exc.err_dict
    except Exception as e:
        logger.exception("doc_paper_import_from_pdf_url: download failed")
        return {"success": False, "error": f"下载 PDF 失败: {e}"}

    if len(raw) < 8 or not raw.startswith(b"%PDF"):
        return {"success": False, "error": "下载内容不是有效的 PDF（缺少 %PDF 头）"}

    stem = uuid.uuid4().hex[:10]
    object_name = _safe_pdf_object_name(src, stem)
    try:
        new_pdf_url = await asyncio.to_thread(
            bytes_to_cos_url,
            raw,
            folder_name="paper-imports/",
            object_name=object_name,
            content_type="application/pdf",
        )
    except Exception as e:
        logger.exception("doc_paper_import_from_pdf_url: re-upload failed")
        return {"success": False, "error": f"重新上传到 COS 失败: {e}"}

    display_name = (title or "").strip() or None
    if not display_name:
        display_name = object_name.rsplit(".", 1)[0] if "." in object_name else object_name
        if not display_name.strip():
            display_name = "导入的 PDF"

    pid = str(parent_id).strip() if parent_id else None
    if pid == "":
        pid = None

    try:
        item = await create_tree_item(
            base_url,
            auth_header,
            display_name,
            "paper",
            parent_id=pid,
        )
    except Exception as e:
        logger.exception("doc_paper_import_from_pdf_url: create paper failed")
        return {"success": False, "error": f"创建 paper 节点失败: {e}", "pdf_reuploaded_url": new_pdf_url}

    doc_id = str(item.get("id") or "").strip()
    if not doc_id:
        return {
            "success": False,
            "error": "创建 paper 后未返回 id",
            "pdf_reuploaded_url": new_pdf_url,
        }

    try:
        prev = await get_item(base_url, auth_header, doc_id)
    except Exception:
        prev = item

    prev_meta_raw = prev.get("meta")
    prev_meta = cast(Dict[str, Any], prev_meta_raw) if isinstance(prev_meta_raw, dict) else {}
    next_meta: Dict[str, Any] = dict(prev_meta)
    next_meta["pdf_url"] = new_pdf_url
    next_meta["pdf_original_name"] = object_name
    for k in ("arxiv_html_url", "arxiv_html_for_pdf_url", "arxiv_id"):
        next_meta.pop(k, None)

    try:
        updated = await update_tree_item(
            base_url,
            auth_header,
            doc_id,
            meta=next_meta,
        )
    except Exception as e:
        logger.exception("doc_paper_import_from_pdf_url: update meta failed")
        return {
            "success": False,
            "error": f"写入 paper 的 pdf_url 失败: {e}",
            "doc_id": doc_id,
            "pdf_reuploaded_url": new_pdf_url,
        }

    out: Dict[str, Any] = {
        "success": True,
        "doc_id": doc_id,
        "item_id": doc_id,
        "paper_name": updated.get("name") or display_name,
        "pdf_url": new_pdf_url,
        "note": "pdf_url 为重新上传后的 COS 地址，与 source_pdf_url 隔离；请勿将聊天附件 URL 当作论文正式链接使用。",
    }

    if try_bake_html:
        bake = await doc_paper_bake_html_handler(
            doc_id,
            base_url=base_url,
            auth_header=auth_header,
            force_refresh=False,
        )
        out["bake_html"] = bake
        if not bake.get("success"):
            out["hint"] = (
                "HTML 抓取未成功时可再调用 doc_paper_bake_html，或使用 fetch_url_rendered 等工具尝试阅读相关页面。"
            )

    return truncate_tool_output(out)


TOOL_DOC_PAPER_CREATE_NOTE_SUBDOC = {
    "type": "function",
    "function": {
        "name": "doc_paper_create_note_subdoc",
        "description": (
            "在 **paper（论文）** 锚点下创建或复用一条 **NOTE** 富文本内嵌文档（FlowDoc document subdoc，与客户端首条富文本子稿同名）。"
            "若已存在显示名为 NOTE 的 document subdoc，则返回其 id（幂等）。"
            "勿用 doc_create_subdoc 在 paper 下建 document。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "paper_doc_id": {
                    "type": "string",
                    "description": "paper 节点 id（get_doc_tree）。",
                },
            },
            "required": ["paper_doc_id"],
        },
    },
}

TOOL_DOC_PAPER_CREATE_EXP_SUBDOC = {
    "type": "function",
    "function": {
        "name": "doc_paper_create_exp_subdoc",
        "description": (
            "在 **paper（论文）** 锚点下创建或复用一条 **EXP** 富文本内嵌文档（与客户端第二条富文本子稿同名）。"
            "若已存在显示名为 EXP 的 document subdoc，则返回其 id（幂等）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "paper_doc_id": {
                    "type": "string",
                    "description": "paper 节点 id（get_doc_tree）。",
                },
            },
            "required": ["paper_doc_id"],
        },
    },
}


def _paper_item_is_subdoc(item: Dict[str, Any]) -> bool:
    m_raw = item.get("meta")
    m = cast(Dict[str, Any], m_raw) if isinstance(m_raw, dict) else {}
    return bool(m.get("subdocOf"))


async def _paper_richtext_subdoc_id_by_exact_name(
    base_url: str,
    auth_header: str,
    paper_item: Dict[str, Any],
    exact_name: str,
) -> Optional[str]:
    want = (exact_name or "").strip()
    if not want:
        return None
    meta_raw = paper_item.get("meta")
    meta = cast(Dict[str, Any], meta_raw) if isinstance(meta_raw, dict) else {}
    subs = meta.get("subdocs")
    if not isinstance(subs, list):
        return None
    subs = cast(List[Any], subs)
    for ref in subs:
        if not isinstance(ref, dict):
            continue
        ref = cast(Dict[str, Any], ref)
        if ref.get("type") != "document":
            continue
        sid = str(ref.get("id") or "").strip()
        if not sid:
            continue
        try:
            child = await get_item(base_url, auth_header, sid)
        except Exception:
            continue
        if (child.get("name") or "").strip() == want:
            return sid
    return None


async def _ensure_paper_richtext_subdoc(
    base_url: str,
    auth_header: str,
    paper_doc_id: str,
    fixed_title: str,
) -> Dict[str, Any]:
    pid = (paper_doc_id or "").strip()
    if not pid:
        return {"success": False, "error": "paper_doc_id 不能为空"}
    try:
        parent = await get_item(base_url, auth_header, pid)
    except Exception as e:
        return {"success": False, "error": f"无法读取 paper 节点: {e}"}
    if str(parent.get("type") or "") != "paper":
        return {"success": False, "error": "paper_doc_id 须指向 paper 类型节点"}
    if _paper_item_is_subdoc(parent):
        return {"success": False, "error": "不能在另一篇 subdoc 上再建内嵌文档"}

    title = (fixed_title or "").strip()
    existing = await _paper_richtext_subdoc_id_by_exact_name(base_url, auth_header, parent, title)
    if existing:
        return truncate_tool_output(
            {
                "success": True,
                "subdoc_id": existing,
                "doc_id": existing,
                "already_existed": True,
                "title": title,
                "parent_paper_id": pid,
                "message": f"已存在名为「{title}」的富文本内嵌文档，返回 subdoc_id={existing}。",
            }
        )

    try:
        item = await create_tree_item(
            base_url,
            auth_header,
            title,
            "document",
            parent_id=pid,
            skip_tree_attach=True,
        )
    except Exception as e:
        return {"success": False, "error": str(e)}
    sid = str(item.get("id") or "").strip()
    if not sid:
        return {"success": False, "error": "创建 subdoc 后未返回 id"}
    return truncate_tool_output(
        {
            "success": True,
            "subdoc_id": sid,
            "doc_id": sid,
            "already_existed": False,
            "title": title,
            "parent_paper_id": pid,
            "message": f"已创建富文本内嵌文档「{title}」subdoc_id={sid}。",
        }
    )


async def doc_paper_create_note_subdoc_handler(
    paper_doc_id: str,
    *,
    base_url: str,
    auth_header: str,
) -> Dict[str, Any]:
    return await _ensure_paper_richtext_subdoc(base_url, auth_header, paper_doc_id, "NOTE")


async def doc_paper_create_exp_subdoc_handler(
    paper_doc_id: str,
    *,
    base_url: str,
    auth_header: str,
) -> Dict[str, Any]:
    return await _ensure_paper_richtext_subdoc(base_url, auth_header, paper_doc_id, "EXP")
