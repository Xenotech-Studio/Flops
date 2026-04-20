"""
memory_recall：简易「回忆」检索——小模型从问句抽取关键词，对当前 agent 可检索记忆块做子串匹配（grep 语义）。
后续可替换为向量检索而不改工具名与入参。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple

import litellm

from agentf_storage import get_agent_memory_recall_corpus_blocks, resolve_conversation_bound_agent_id
from tools.auxiliary_litellm import auxiliary_task_litellm_bundle
from tools.conversation_redis_store import load_merged_conversation
from tools.utils import truncate_tool_output

_MAX_KEYWORDS = 12
_MIN_KW_LEN = 2
_MAX_TOTAL_HITS = 55
_MAX_SNIPPET_LINE_CHARS = 420
_CONTEXT_LINES = 2


def _trim_snippet_around_match(
    lines: List[str],
    match_i: int,
    lo: int,
    hi: int,
    needle: str,
    max_chars: int,
) -> str:
    """
    生成片段文本。若多行拼接超长，禁止仅从头部截断（会丢掉含关键词的命中行）。
    优先完整保留命中行，再向上下扩上下文；单行仍超长则在 needle 附近截取。
    """
    chunk_lines = lines[lo:hi]
    chunk = "\n".join(chunk_lines)
    if len(chunk) <= max_chars:
        return chunk

    core = lines[match_i]
    if len(core) >= max_chars:
        n = (needle or "").strip()
        pos = -1
        if n:
            try:
                pos = core.casefold().find(n.casefold())
            except Exception:
                pos = -1
        if pos >= 0:
            # 中间窗口，两侧可加 …，总长度不超过 max_chars
            inner = max_chars - 2
            inner = max(8, min(inner, len(core)))
            start = max(0, min(pos - inner // 4, len(core) - inner))
            end = min(len(core), start + inner)
            seg = core[start:end]
            out = ("…" if start > 0 else "") + seg + ("…" if end < len(core) else "")
            if len(out) > max_chars:
                out = seg[: max_chars - 1] + "…"
            return out
        return core[: max_chars - 1] + "…"

    selected: List[str] = [core]

    def joined_len(parts: List[str]) -> int:
        if not parts:
            return 0
        return sum(len(p) for p in parts) + len(parts) - 1

    for j in range(match_i + 1, hi):
        nxt = lines[j]
        if joined_len(selected) + 1 + len(nxt) > max_chars:
            break
        selected.append(nxt)
    for j in range(match_i - 1, lo - 1, -1):
        prev = lines[j]
        if joined_len(selected) + 1 + len(prev) > max_chars:
            break
        selected.insert(0, prev)
    return "\n".join(selected)


_RECALL_SYSTEM = (
    "你是检索关键词提取器。用户给出一句想从个人记忆中查找的话。"
    "请只输出一个 JSON 数组字符串，元素为 3～12 个可能出现在记忆正文中的检索词或短语"
    "（可含专有名词、技术词、缩写、人名、路径片段）。"
    "优先拆成能在文本里直接匹配到的词，不要同义改写成长句。"
    "不要 markdown、不要解释，只输出 JSON 数组。"
)


def _env_recall_disabled() -> bool:
    v = (os.getenv("FLOPS_MEMORY_RECALL_DISABLE") or "").strip().lower()
    return v in ("1", "true", "yes", "on")


def _format_conversation_impressions_block(conv: Dict[str, Any], *, conversation_id: str) -> Optional[Dict[str, str]]:
    raw = conv.get("memory_impressions")
    if not isinstance(raw, list) or not raw:
        return None
    lines: List[str] = []
    for seg in raw:
        if not isinstance(seg, dict):
            continue
        cd = seg.get("calendar_day")
        sm = seg.get("summary")
        if not isinstance(sm, str) or not sm.strip():
            continue
        cdl = (cd if isinstance(cd, str) else "").strip() or "?"
        lines.append(f"[{cdl}] {sm.strip()}")
    if not lines:
        return None
    body = "\n".join(lines)
    cid = (conversation_id or "").strip() or "current"
    return {"source": f"conversation:{cid}/memory_impressions", "text": body}


def _fallback_keywords(query: str) -> List[str]:
    q = (query or "").strip()
    if not q:
        return []
    parts = re.split(r"[\s，,。、；;：:!?？！\n\r\t]+", q)
    out: List[str] = []
    seen: set[str] = set()
    for p in parts:
        t = p.strip()
        if len(t) < _MIN_KW_LEN:
            continue
        key = t.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
        if len(out) >= _MAX_KEYWORDS:
            break
    return out


def _parse_keyword_list_from_llm_text(content: str) -> List[str]:
    s = (content or "").strip()
    if not s:
        return []
    if "```" in s:
        m = re.search(r"```(?:json)?\s*([\s\S]*?)```", s)
        if m:
            s = m.group(1).strip()
    try:
        data = json.loads(s)
    except json.JSONDecodeError:
        arr = re.search(r"\[[\s\S]*\]", s)
        if not arr:
            return []
        try:
            data = json.loads(arr.group(0))
        except json.JSONDecodeError:
            return []
    if not isinstance(data, list):
        return []
    out: List[str] = []
    seen: set[str] = set()
    for x in data:
        if isinstance(x, (int, float)):
            t = str(x).strip()
        elif isinstance(x, str):
            t = x.strip()
        else:
            continue
        if len(t) < _MIN_KW_LEN:
            continue
        key = t.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
        if len(out) >= _MAX_KEYWORDS:
            break
    return out


def _grep_block(
    keyword: str,
    text: str,
) -> List[Dict[str, Any]]:
    if not keyword or not text:
        return []
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    try:
        needle = keyword.casefold()
    except Exception:
        needle = keyword.lower()
    hits: List[Dict[str, Any]] = []
    for i, line in enumerate(lines):
        try:
            if needle not in line.casefold():
                continue
        except Exception:
            if needle not in line.lower():
                continue
        lo = max(0, i - _CONTEXT_LINES)
        hi = min(len(lines), i + _CONTEXT_LINES + 1)
        chunk = _trim_snippet_around_match(lines, i, lo, hi, keyword, _MAX_SNIPPET_LINE_CHARS)
        hits.append(
            {
                "line_1based": i + 1,
                "context_start_line_1based": lo + 1,
                "snippet": chunk,
            }
        )
    return hits


def _aggregate_hits_by_line(
    kws: List[str],
    blocks: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    同一 source、同一命中行（line_1based）只保留一条，合并各关键词到 matched_keywords。
    达到 _MAX_TOTAL_HITS 个**不同**命中位后不再接受新行，但仍可向已有行合并新关键词。
    返回 (hits, per_keyword)。
    """
    merged_map: Dict[Tuple[str, int], Dict[str, Any]] = {}
    merged_order: List[Tuple[str, int]] = []

    def _touch(src: str, gh: Dict[str, Any], kw: str) -> None:
        line_raw = gh.get("line_1based")
        try:
            line_n = int(line_raw) if line_raw is not None else 0
        except (TypeError, ValueError):
            line_n = 0
        if line_n <= 0:
            return
        key = (src, line_n)
        kw_t = (kw or "").strip()
        if key in merged_map:
            agg = merged_map[key]
            mks = agg.setdefault("matched_keywords", [])
            if kw_t and kw_t not in mks:
                mks.append(kw_t)
            sn = gh.get("snippet") or ""
            if len(str(sn)) > len(str(agg.get("snippet") or "")):
                agg["snippet"] = sn
                agg["context_start_line_1based"] = gh.get("context_start_line_1based")
            return
        if len(merged_order) >= _MAX_TOTAL_HITS:
            return
        merged_map[key] = {
            "source": src,
            "line_1based": line_n,
            "context_start_line_1based": gh.get("context_start_line_1based"),
            "snippet": gh.get("snippet") or "",
            "matched_keywords": [kw_t] if kw_t else [],
        }
        merged_order.append(key)

    for kw in kws:
        for blk in blocks:
            src = str(blk.get("source") or "?")
            txt = blk.get("text") or ""
            if not isinstance(txt, str) or not txt.strip():
                continue
            for gh in _grep_block(kw, txt):
                _touch(src, gh, kw)

    hits_out: List[Dict[str, Any]] = []
    for key in merged_order:
        agg = dict(merged_map[key])
        mks = sorted(set(agg.get("matched_keywords") or []), key=lambda x: (-len(x), x))
        agg["matched_keywords"] = mks
        agg["keyword"] = " · ".join(mks)
        hits_out.append(agg)

    per_kw: List[Dict[str, Any]] = []
    for kw in kws:
        n = sum(1 for h in hits_out if kw in (h.get("matched_keywords") or []))
        per_kw.append({"keyword": kw, "match_count": n})

    return hits_out, per_kw


async def _extract_keywords_llm(query: str, main_model_id: str) -> List[str]:
    bundle = auxiliary_task_litellm_bundle(main_model_id, "recall")
    user_msg = f"用户问句：\n{query.strip()}\n\n只输出 JSON 数组。"
    kwargs: Dict[str, Any] = {
        "model": bundle.litellm_model,
        "messages": [
            {"role": "system", "content": _RECALL_SYSTEM},
            {"role": "user", "content": user_msg},
        ],
        "temperature": 0.2,
        "max_tokens": 512,
        "api_key": bundle.api_key or None,
    }
    if bundle.api_base:
        kwargs["api_base"] = bundle.api_base

    def _call() -> str:
        resp = litellm.completion(**kwargs)
        msg = resp.choices[0].message
        return (getattr(msg, "content", None) or "").strip()

    content = await asyncio.to_thread(_call)
    return _parse_keyword_list_from_llm_text(content)


async def memory_recall_handler(
    *,
    query: str,
    user_id: str,
    conversation_id: str,
    main_model_id: str,
    redis_client: Any,
) -> Dict[str, Any]:
    q = (query or "").strip()
    if not q:
        return truncate_tool_output({"success": False, "error": "query 不能为空"})

    if _env_recall_disabled():
        kws = _fallback_keywords(q)
        kw_source = "fallback_split"
    else:
        try:
            kws = await _extract_keywords_llm(q, main_model_id)
            kw_source = "mini_llm"
        except Exception:
            kws = _fallback_keywords(q)
            kw_source = "fallback_split_after_llm_error"
        if not kws:
            kws = _fallback_keywords(q)
            if kw_source == "mini_llm":
                kw_source = "fallback_split"

    if not kws:
        return truncate_tool_output(
            {
                "success": True,
                "result": {
                    "keywords": [],
                    "keyword_source": kw_source,
                    "hits": [],
                    "message": "未能从问句得到可用关键词，请换种说法或稍后再试。",
                },
            }
        )

    if not redis_client:
        return truncate_tool_output({"success": False, "error": "Redis 不可用，无法读取记忆"})

    conv_key = f"conversation:{(user_id or '').strip()}:{(conversation_id or '').strip()}"
    conv_data: Dict[str, Any] = {}
    if redis_client.exists(conv_key):
        merged = load_merged_conversation(redis_client, conv_key)
        conv_data = merged if isinstance(merged, dict) else {}

    agent_id, _changed = resolve_conversation_bound_agent_id(
        redis_client, user_id, conversation_id, conv_data, redis_key=conv_key
    )

    blocks = get_agent_memory_recall_corpus_blocks(redis_client, user_id, agent_id)
    imp = _format_conversation_impressions_block(conv_data, conversation_id=conversation_id)
    if imp:
        blocks = [*blocks, imp]

    hits_out, per_kw = _aggregate_hits_by_line(kws, blocks)

    msg_parts = [f"关键词（{kw_source}）: " + "、".join(kws)]
    msg_parts.append(f"共 {len(hits_out)} 处匹配（agent={agent_id}）")
    if len(hits_out) >= _MAX_TOTAL_HITS:
        msg_parts.append("（已达不同命中位上限，可能仍有更多匹配）")

    return truncate_tool_output(
        {
            "success": True,
            "result": {
                "agent_id": agent_id,
                "keywords": kws,
                "keyword_source": kw_source,
                "per_keyword": per_kw,
                "hits": hits_out,
                "truncated": len(hits_out) >= _MAX_TOTAL_HITS,
            },
            "message": "；".join(msg_parts),
        }
    )


__all__ = ["memory_recall_handler"]
