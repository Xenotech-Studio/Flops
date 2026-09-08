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
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote

logger = logging.getLogger(__name__)

VISUAL_FENCE_TAG = "flowdoc-visual"

# 需要 URL 编码的字段：可能含空格，而 info string 是空格分隔的（同 markdown.js 的 _VISUAL_ENCODED_KEYS）
_ENCODED_KEYS = ("title", "caption")

# 匹配一整个 ```flowdoc-visual 围栏块。DOTALL 让 body 能跨行，非贪婪确保停在**最近**的收尾围栏。
_FENCE_RE = re.compile(
    r"^(?P<indent>[ \t]*)```(?P<info>" + re.escape(VISUAL_FENCE_TAG) + r"[^\n]*)\n"
    r"(?P<body>.*?)"
    r"^(?P=indent)```[ \t]*$",
    re.MULTILINE | re.DOTALL,
)


def _parse_info(info: str) -> Dict[str, Any]:
    """解析 info string → dict。与 markdown.js 的 parseVisualInfo 同语义。"""
    out: Dict[str, Any] = {"mode": "", "id": "", "rev": "", "png": "", "w": 0, "title": "", "caption": ""}
    tokens = str(info or "").strip().split()
    for tok in tokens[1:]:  # 跳过 flowdoc-visual 本身
        if tok in ("svg", "html"):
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
    lines = [f"{indent}```{' '.join(parts)}"]
    lines.extend(f"{indent}{ln}" if indent else ln for ln in body.split("\n"))
    lines.append(f"{indent}```")
    return "\n".join(lines)


def find_shorthand_ids(markdown: str) -> List[str]:
    """列出 markdown 里所有**待物化**的 visual_id（有 id、无 body），去重保序。"""
    if not isinstance(markdown, str) or VISUAL_FENCE_TAG not in markdown:  # pyright: ignore[reportUnnecessaryIsInstance] —— markdown 标的是 str，但源头终归是 agent 工具调用参数，运行期未必受类型注解约束
        return []
    seen: List[str] = []
    for m in _FENCE_RE.finditer(markdown):
        if m.group("body").strip():
            continue  # 已是完整形态（自带源码），不碰
        vid = _parse_info(m.group("info")).get("id") or ""
        if vid and vid not in seen:
            seen.append(vid)
    return seen


def materialize(
    markdown: str,
    resolver: Callable[[str], Dict[str, Any]],
) -> Tuple[str, List[Dict[str, str]]]:
    """把 markdown 里的简写引用展开成完整形态。

    :param resolver: ``visual_id -> {mode, code, png, rev, title}``；取不到应抛异常，
                     异常消息会原样进 errors 交给 agent。
    :returns: (新 markdown, errors)。errors 非空时**调用方应放弃本次写入**——
              半物化的文档会在正文里留下空的 visual 块，比不写更糟。

    已是完整形态的块（body 非空）一律不碰：文档一旦写入，其中的源码就是权威，
    不该被 store 的当前版本悄悄覆盖（那会让"文档钉住某一版"的语义失效）。

    作者在简写里显式写的 **w / title / caption 优先于 store 值** ——
    它们是这一处的排版意图（这张图在这篇文档里显示多宽），不是 visual 的身份属性。
    """
    if not isinstance(markdown, str) or VISUAL_FENCE_TAG not in markdown:  # pyright: ignore[reportUnnecessaryIsInstance] —— markdown 标的是 str，但源头终归是 agent 工具调用参数，运行期未必受类型注解约束
        return markdown, []

    errors: List[Dict[str, str]] = []
    resolved: Dict[str, Dict[str, Any]] = {}

    def _replace(m: re.Match[str]) -> str:
        whole = m.group(0)
        if m.group("body").strip():
            return whole  # 完整形态，原样保留
        info = _parse_info(m.group("info"))
        vid = info.get("id") or ""
        if not vid:
            # 既没 body 又没 id：空的可视化块，用户可能就是想插个占位，放行
            return whole
        if vid not in resolved:
            try:
                rec = resolver(vid)
            except Exception as e:  # noqa: BLE001 — 解析失败要能逐个报给 agent
                errors.append({"visual_id": vid, "error": str(e)})
                resolved[vid] = {}
                return whole
            resolved[vid] = rec or {}
        rec = resolved[vid]
        if not rec:
            return whole  # 前面已记过错
        return _build_full_fence(
            mode=str(rec.get("mode") or "html"),
            code=str(rec.get("code") or ""),
            visual_id=vid,
            rev=str(rec.get("rev") or ""),
            png=str(rec.get("png") or ""),
            # 作者显式给的排版字段优先；没给才用 store 的
            width=info.get("w") or 0,
            title=info.get("title") or str(rec.get("title") or ""),
            caption=info.get("caption") or "",
            indent=m.group("indent") or "",
        )

    out = _FENCE_RE.sub(_replace, markdown)
    return out, errors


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
    items = "；".join(f"{e.get('visual_id', '?')}（{e.get('error', '未知错误')}）" for e in errors)
    return (
        f"以下 visual 引用无法解析，文档未做任何修改：{items}。"
        "请确认 visual_id 是否正确、是否属于你；或改用完整形态（```flowdoc-visual <mode> + 源码）写入。"
    )
