"""```flowdoc-visual 简写引用的物化：id → 完整节点。

## 这一步为什么存在

FlowDoc 的 visual 块在 markdown 里有两种形态（协议见 flowdoc-editor-core/markdown.js 顶部）：

    完整形态（导出**永远**吐这个，自包含）
    ```flowdoc-visual svg id=vis_9f2a4c1e8b7d4f36 rev=c9d0e1f2 png=https://…/c9d0e1f2.png
    <svg viewBox="0 0 680 400">…</svg>
    ```

    简写形态（**只接受、从不输出**）——agent 插入一张画过的图时省掉整份源码
    ```flowdoc-visual id=vis_9f2a4c1e8b7d4f36
    ```

简写是整个 visual_id 机制对 agent 的核心价值：show_visual 的源码在发模型的投影里被剥掉了
（见 common/visual_widget_wire.py），agent 想把画过的图放进文档时，复述几十 KB 源码既贵又
容易出错。有了简写，一次引用只要 ~15 个 token。

**但简写只是插入时的语法糖，不是长期链接。** 本模块在写入文档**之前**把它展开成完整形态，
落进文档的节点自包含（code/png 都在里面）。于是 visual 被删、换 owner、store 不可达，
都影响不到已经写进文档的内容——这是刻意的输入输出不对称。

## 与 markdown.js 的对称性
本模块产出的完整形态必须能被 markdown.js 的 parseVisualInfo 原样解回，字段顺序与
title/caption 的 URL 编码都跟 visualToMarkdown 保持一致。改一边记得改另一边。
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import quote, unquote

from agent.flowdoc_protocol import PROTOCOL, reference_markdown

logger = logging.getLogger(__name__)

VISUAL_FENCE_TAG = "flowdoc-visual"

# 需要 URL 编码的字段：可能含空格，而 info string 是空格分隔的（同 markdown.js 的 _VISUAL_ENCODED_KEYS）
_ENCODED_KEYS = ("title", "caption")

# Wire grammar mirrors markdownFences.js / visualWire.js. Shared protocol
# fixtures exercise both implementations. Ordinary code bodies are opaque.
_OPEN = re.compile(r"^([ \t]*)(`{3,}|~{3,})(.*)$")
_CLOSE = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*$")
_QUOTE = re.compile(r"^(?:[ \t]*>[ \t]?)+")


def _context(line: str) -> Tuple[int, str, str]:
    quote = _QUOTE.match(line)
    prefix = quote.group(0) if quote else ""
    return prefix.count(">"), line[len(prefix):], prefix


def _classify_visual(info: str, body: str) -> Tuple[str, str]:
    tokens = info.strip().split()
    if not tokens or tokens[0] != VISUAL_FENCE_TAG:
        return "ordinary", ""
    seen: Set[str] = set()
    mode = ""
    vid = ""
    for token in tokens[1:]:
        if "=" not in token:
            if token not in tuple(PROTOCOL["modes"]) or mode:
                return "invalid", "visual mode 必须是 svg 或 html，且只能指定一次"
            mode = token
            continue
        key, value = token.split("=", 1)
        if key not in tuple(PROTOCOL["fields"]) or not value or key in seen:
            return "invalid", "visual 字段未知、为空或重复"
        seen.add(key)
        if key == "id":
            vid = value
        if key == "w" and not re.fullmatch(r"[1-9][0-9]*", value):
            return "invalid", "visual 宽度必须为正整数"
    if vid and not re.fullmatch(r"vis_[A-Za-z0-9_-]+", vid):
        return "invalid", "visual id 格式错误"
    fields = body.split()
    if fields and all(any(token.startswith(key + "=") for key in PROTOCOL["fields"]) for token in fields) and any(token.startswith("id=") for token in fields):
        body_id = next(token[3:] for token in fields if token.startswith("id="))
        return "misplaced", vid or body_id
    if body.strip():
        return "complete", vid
    return ("shorthand" if vid else "placeholder"), vid


def _scan_fences(markdown: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    blocks: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    active: Optional[Dict[str, Any]] = None
    offset = 0
    # Split only Markdown line endings, not Python's other Unicode separators.
    lines = re.findall(r"[^\r\n]*(?:\r\n|\r|\n|$)", markdown)
    for number, raw in enumerate(lines, 1):
        if not raw:
            continue
        line = raw.rstrip("\r\n")
        depth, text, prefix = _context(line)
        end = offset + len(raw)
        if active is not None:
            close = _CLOSE.match(text)
            if depth == active["depth"] and close and close[1][0] == active["marker"] and len(close[1]) >= active["length"]:
                active["end"] = end
                active["ending"] = raw[len(line):]
                active["body"] = "\n".join(active["body_lines"])
                kind, detail = _classify_visual(active["info"], active["body"])
                active["kind"] = kind
                active["id"] = detail
                if kind == "misplaced":
                    suggestion = reference_markdown(detail)
                    errors.append({"code": PROTOCOL["misplaced_code"], "line": str(active["line"]), "error": PROTOCOL["misplaced_reason"], "suggested_markdown": suggestion})
                if kind == "invalid":
                    errors.append({"code": "invalid-visual", "line": str(active["line"]), "error": detail})
                blocks.append(active)
                active = None
            else:
                active["body_lines"].append(text)
        else:
            opening = _OPEN.match(text)
            if opening:
                if opening[2][0] == "`" and "`" in opening[3]:
                    errors.append({"code": "invalid-fence-info", "line": str(number), "error": "围栏首行含反引号；图引用须换行并以独立围栏行闭合"})
                else:
                    active = {"start": offset, "depth": depth, "prefix": prefix + opening[1], "marker": opening[2][0], "length": len(opening[2]), "info": opening[3].strip(), "line": number, "body_lines": []}
        offset = end
    if active is not None:
        errors.append({"code": "unclosed-fence", "line": str(active["line"]), "error": "代码围栏没有独立的闭合行"})
    return blocks, errors


def _parse_info(info: str) -> Dict[str, Any]:
    """解析 info string → dict。与 markdown.js 的 parseVisualInfo 同语义。"""
    out: Dict[str, Any] = {"mode": "", "id": "", "rev": "", "png": "", "w": 0, "title": "", "caption": ""}
    tokens = str(info or "").strip().split()
    for tok in tokens[1:]:  # 跳过 flowdoc-visual 本身
        if tok in tuple(PROTOCOL["modes"]):
            out["mode"] = tok
            continue
        eq = tok.find("=")
        if eq <= 0:
            continue
        key, raw = tok[:eq], tok[eq + 1 :]
        if not raw:
            continue
        val = raw
        if key in _ENCODED_KEYS:
            try:
                val = unquote(raw)
            except Exception:  # noqa: BLE001 — 坏编码不该让整块解析失败
                val = raw
        if key == "w":
            try:
                n = int(val)
                out["w"] = n if n > 0 else 0
            except (TypeError, ValueError):
                pass
        elif key in out:
            out[key] = val
    return out


def _build_full_fence(
    *,
    mode: str,
    code: str,
    visual_id: str,
    rev: str = "",
    png: str = "",
    width: int = 0,
    title: str = "",
    caption: str = "",
    indent: str = "",
) -> str:
    """拼完整形态。字段顺序与 markdown.js 的 visualToMarkdown 严格一致。"""
    parts = [VISUAL_FENCE_TAG, "svg" if mode == "svg" else "html"]
    if visual_id:
        parts.append(f"id={visual_id}")
    if rev:
        parts.append(f"rev={rev}")
    if png:
        parts.append(f"png={png}")
    if width and width > 0:
        parts.append(f"w={int(width)}")
    if title:
        parts.append(f"title={quote(title, safe='')}")
    if caption:
        parts.append(f"caption={quote(caption, safe='')}")
    body = code if isinstance(code, str) else ""  # pyright: ignore[reportUnnecessaryIsInstance] —— code 标的是 str，但源头终归是 agent 工具调用参数，运行期未必受类型注解约束
    runs = re.findall(r"`+", body)
    fence = "`" * max([3] + [len(run) + 1 for run in runs])
    lines = [f"{indent}{fence}{' '.join(parts)}"]
    lines.extend(f"{indent}{ln}" if indent else ln for ln in body.split("\n"))
    lines.append(f"{indent}{fence}")
    return "\n".join(lines)


def find_shorthand_ids(markdown: str) -> List[str]:
    """References outside opaque code bodies; validation happens in materialize."""
    blocks, _ = _scan_fences(markdown)
    return list(dict.fromkeys(str(block["id"]) for block in blocks if block["kind"] == "shorthand"))


def materialize(
    markdown: str,
    resolver: Callable[[str], Dict[str, Any]],
) -> Tuple[str, List[Dict[str, str]]]:
    """Validate before resolving; errors reject the entire input.

    Complete source is self-contained, including a historical/deleted id. Empty
    blocks without an id are explicit placeholders. Neither requires store IO.
    """
    blocks, errors = _scan_fences(markdown)
    if errors:
        return markdown, errors
    resolved: Dict[str, Dict[str, Any]] = {}
    replacements: List[Tuple[int, int, str]] = []
    for block in blocks:
        if block["kind"] != "shorthand":
            continue
        vid = str(block["id"])
        if vid not in resolved:
            try:
                rec = resolver(vid)
                if not rec or not str(rec.get("code") or "").strip() or rec.get("mode", "html") not in tuple(PROTOCOL["modes"]):
                    raise ValueError("visual 记录没有有效的源码或 mode")
                resolved[vid] = rec
            except Exception as exc:
                errors.append({"code": "unresolved-visual", "line": str(block["line"]), "visual_id": vid, "error": "引用无法解析（可能不存在、不可访问或源码无效），请确认 visual ID；无需改写围栏。" + str(exc)})
                resolved[vid] = {}
        rec = resolved[vid]
        if not rec:
            continue
        info = _parse_info(block["info"])
        full = _build_full_fence(
            mode=str(rec.get("mode") or "html"), code=str(rec.get("code") or ""),
            visual_id=vid, rev=str(rec.get("rev") or ""), png=str(rec.get("png") or ""),
            width=info.get("w") or 0, title=info.get("title") or str(rec.get("title") or ""),
            caption=info.get("caption") or "", indent=str(block["prefix"]),
        ) + block["ending"]
        replacements.append((block["start"], block["end"], full))
    if errors:
        return markdown, errors
    out = markdown
    for start, end, replacement in reversed(replacements):
        out = out[:start] + replacement + out[end:]
    return out, []


def materialize_all(
    texts: Dict[str, Optional[str]],
    resolver: Callable[[str], Dict[str, Any]],
) -> Tuple[Dict[str, Optional[str]], List[Dict[str, str]]]:
    """对多段文本一起物化（写入链路里 markdown 与 edit_new_string 可能同时存在）。

    ⚠️ **edit_old_string 绝不能进来** —— 它是用来匹配文档现有内容的检索串，
    物化会让它匹配不上任何东西，edit 直接失效。调用方须只传要写进文档的那些。
    """
    out: Dict[str, Optional[str]] = {}
    errors: List[Dict[str, str]] = []
    for key, text in texts.items():
        if not isinstance(text, str) or not text:
            out[key] = text
            continue
        new_text, errs = materialize(text, resolver)
        out[key] = new_text
        errors.extend(errs)
    return out, errors


def format_errors(errors: List[Dict[str, str]]) -> str:
    """把物化失败拼成给 agent 看的一句话。"""
    if not errors:
        return ""
    items = "；".join(
        f"第 {e.get('line', '?')} 行 [{e.get('code', 'unresolved-visual')}] "
        f"{e.get('visual_id', '')} {e.get('error', '未知错误')}"
        + ("\n正确写法：\n" + e["suggested_markdown"] if e.get("suggested_markdown") else "") for e in errors
    )
    return f"Markdown 正文写入被拒绝：{items}。"
