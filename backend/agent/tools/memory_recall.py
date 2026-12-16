"""
memory_recall：简易「回忆」检索——小模型从问句抽取关键词，对当前 agent 可检索记忆块做子串匹配（grep 语义）。
另支持特殊日期 token `@DATE:YYYY-MM-DD`：直接返回该日的按日概括，并汇总该用户各会话中「该日」的对话级印象。
可与 query 互斥地传入 url，按逻辑路径（与命中 source 一致）直接读取某一记忆全文。
后续可替换为向量检索而不改工具名与入参。
"""
from __future__ import annotations

import asyncio
import json
import os
from flops_agent.crypto import aes_gcm_decrypt
import re
from datetime import date
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple, cast

import litellm

if TYPE_CHECKING:
    from litellm import Choices, ModelResponse

from agent.identity_system.storage import (
    get_agent_memory_recall_corpus_blocks,
    is_valid_bound_agent_id,
    read_agent_memory_text_by_recall_source,
    resolve_conversation_bound_agent_id,
)
from agent.llm_system.auxiliary_model import (
    auxiliary_completion,
    auxiliary_task_litellm_bundle,
)
from agent.llm_system import openai_responses
from agent.conversation_system.store import parse_conversation_key
from agent.conversation_system.data import hybrid_store as _hybrid


def load_merged_conversation(redis_client: Any, conv_key: str) -> Optional[Dict[str, Any]]:
    """读合并态对话 —— 已从 legacy Redis message:* 切到 SQLite（hybrid_store，SoT）。
    保留 (redis_client, conv_key) 签名让 5 处调用零改动。"""
    parsed = parse_conversation_key(conv_key)
    if not parsed:
        return None
    uid, cid = parsed
    return _hybrid.load_merged_conversation(redis_client, uid, cid)
from agent.tools.output_truncate import truncate_tool_output

_MAX_KEYWORDS = 12
_MIN_KW_LEN = 2
_MAX_TOTAL_HITS = 55
_MAX_SNIPPET_LINE_CHARS = 420
_CONTEXT_LINES = 2
_MAX_CONV_ROOTS_SCAN_FOR_DAY = 800

_DATE_TOKEN_RE = re.compile(r"^@DATE:(\d{4}-\d{2}-\d{2})$", re.IGNORECASE)
_FALLBACK_DATE_IN_QUERY_RE = re.compile(r"@DATE:(\d{4}-\d{2}-\d{2})", re.IGNORECASE)

_CONV_IMP_SOURCE_RE = re.compile(
    r"^conversation:([^/]+)/memory_impressions$",
    re.IGNORECASE,
)
_AGENT_MEMORY_FILE_RE = re.compile(
    r"^([a-zA-Z0-9][a-zA-Z0-9_-]{0,63})/(MEMORY\.md|MEMORY_RECENT\.md|memory/\d{4}-\d{2}-\d{2}\.md)$",
    re.IGNORECASE,
)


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
    "请只输出一个 JSON 数组字符串，元素共 3～12 个，可为两类："
    "（1）可能出现在记忆正文中的检索词或短语（专有名词、技术词、缩写、人名、路径片段等），"
    "优先拆成能在文本里直接子串匹配到的词；"
    "（2）若用户明确指向某一天、想查看「那一天的日记忆和各会话印象」，则输出严格形如 @DATE:YYYY-MM-DD 的项"
    "（公历 ISO 日期，必须含四位年、两位月、两位日，例如 @DATE:2026-04-20），"
    "可与检索词混在同一数组中。"
    "不要 markdown、不要解释，只输出 JSON 数组。"
)


def _env_recall_disabled() -> bool:
    v = (os.getenv("FLOPS_MEMORY_RECALL_DISABLE") or "").strip().lower()
    return v in ("1", "true", "yes", "on")


def _conversation_message_and_text_chars(conv: Dict[str, Any]) -> Tuple[int, int]:
    """对话消息条数、各条 content 文本总字符数（用于展示对话规模）。"""
    msgs_raw = conv.get("messages")
    n = 0
    ch = 0
    if isinstance(msgs_raw, list):
        msgs = cast(List[Any], msgs_raw)
        n = sum(1 for m in msgs if isinstance(m, dict))
        for m in msgs:
            if not isinstance(m, dict):
                continue
            m_d = cast(Dict[str, Any], m)
            c = m_d.get("content")
            if isinstance(c, str):
                ch += len(c)
            elif isinstance(c, list):
                c_list = cast(List[Any], c)
                for part_any in c_list:
                    if isinstance(part_any, dict):
                        part = cast(Dict[str, Any], part_any)
                        text_val = part.get("text")
                        if isinstance(text_val, str):
                            ch += len(text_val)
    else:
        mc = conv.get("message_count")
        if isinstance(mc, int) and mc >= 0:
            n = mc
    return n, ch


def _segment_plain_summary(seg: Dict[str, Any]) -> str:
    """
    返回 segment 的明文 summary。
    - 有 plain `summary` 直接返回（含未加密老段 / 当轮新写的段）
    - 仅有 `summary_ciphertext` → 用 contextvar K_agent 解；K_agent 不在 / 解失败 → 空串
    """
    sm = seg.get("summary")
    if isinstance(sm, str):
        return sm
    ct = seg.get("summary_ciphertext")
    if not isinstance(ct, str) or not ct.strip():
        return ""
    try:
        from agent.crypto_system.crypto_context import get_active_kagent
        import base64 as _b64
    except Exception:
        return ""
    k_agent = get_active_kagent()
    if k_agent is None:
        return ""
    try:
        blob = _b64.b64decode(ct)
        pt = aes_gcm_decrypt(blob, k_agent)
        val = json.loads(pt.decode("utf-8"))
        return val if isinstance(val, str) else ""
    except Exception:
        return ""


def _format_conversation_impressions_block(conv: Dict[str, Any], *, conversation_id: str) -> Optional[Dict[str, Any]]:
    raw = conv.get("memory_impressions")
    if not isinstance(raw, list) or not raw:
        return None
    raw_list = cast(List[Any], raw)
    lines: List[str] = []
    for seg_any in raw_list:
        if not isinstance(seg_any, dict):
            continue
        seg = cast(Dict[str, Any], seg_any)
        cd = seg.get("calendar_day")
        sm = _segment_plain_summary(seg)
        if not sm.strip():
            continue
        cdl = (cd if isinstance(cd, str) else "").strip() or "?"
        lines.append(f"[{cdl}] {sm.strip()}")
    if not lines:
        return None
    body = "\n".join(lines)
    cid = (conversation_id or "").strip() or "current"
    mc, tch = _conversation_message_and_text_chars(conv)
    return {
        "source": f"conversation:{cid}/memory_impressions",
        "text": body,
        "conversation_message_count": mc,
        "conversation_text_chars": tch,
    }


def _normalize_memory_url(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    low = s.lower()
    for prefix in ("flops-memory://", "memory://", "flops-memory:"):
        if low.startswith(prefix):
            s = s[len(prefix) :].lstrip("/")
            break
    return s.replace("\\", "/")


def _resolve_direct_memory_by_source(
    redis_client: Any,
    user_id: str,
    bound_agent_id: str,
    normalized_path: str,
) -> Tuple[Optional[str], str, str]:
    """
    按与 grep 命中相同的 source 逻辑路径读取整段记忆正文。
    返回 (canonical_source, text, error_message)；error_message 非空表示失败。
    """
    uid = (user_id or "").strip()
    path = (normalized_path or "").strip().replace("\\", "/")
    if not path:
        return None, "", "url 为空"
    aid0 = (bound_agent_id or "").strip()

    m = _CONV_IMP_SOURCE_RE.match(path)
    if m:
        cid = (m.group(1) or "").strip()
        if not cid:
            return None, "", "无法从 url 解析会话 id"
        ck = f"conversation:{uid}:{cid}"
        if not redis_client.exists(ck):
            return None, "", "会话不存在或无权访问该对话"
        merged = _hybrid.load_conversation_meta(redis_client, uid, cid, include_summaries=False)
        if not isinstance(merged, dict):
            return None, "", "无法读取会话数据"
        blk = _format_conversation_impressions_block(merged, conversation_id=cid)
        src = f"conversation:{cid}/memory_impressions"
        if not blk:
            return src, "", ""
        return src, (blk.get("text") or "").strip(), ""

    m2 = _AGENT_MEMORY_FILE_RE.match(path)
    if not m2:
        return (
            None,
            "",
            "不支持的 url：请使用与检索结果 source 一致的路径，"
            "例如 flops-memory://{agent_id}/MEMORY.md、…/MEMORY_RECENT.md、…/memory/YYYY-MM-DD.md，"
            "或 conversation:{conversation_id}/memory_impressions",
        )
    aid = (m2.group(1) or "").strip()
    if not is_valid_bound_agent_id(aid):
        return None, "", "非法的 agent id"
    if aid != aid0:
        return (
            None,
            "",
            f"url 中的 agent（{aid}）与当前会话绑定的 agent（{aid0}）不一致",
        )

    want = path
    body = read_agent_memory_text_by_recall_source(redis_client, uid, aid, want)
    if body is None:
        return None, "", f"未找到 agent 记忆记录或无法解析路径: {want}"
    return want, body, ""


def _normalize_date_iso(raw: str) -> Optional[str]:
    s = (raw or "").strip()[:10]
    if len(s) != 10:
        return None
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        return None


def _fallback_keywords(query: str) -> List[str]:
    q = (query or "").strip()
    if not q:
        return []
    out: List[str] = []
    seen: set[str] = set()

    for m in _FALLBACK_DATE_IN_QUERY_RE.finditer(q):
        nd = _normalize_date_iso(m.group(1))
        if not nd:
            continue
        token = f"@DATE:{nd}"
        if token.casefold() not in seen:
            seen.add(token.casefold())
            out.append(token)
        if len(out) >= _MAX_KEYWORDS:
            return out

    parts = re.split(r"[\s，,。、；;：:!?？！\n\r\t]+", q)
    for p in parts:
        t = p.strip()
        if not t:
            continue
        dm = _DATE_TOKEN_RE.match(t)
        if dm:
            nd = _normalize_date_iso(dm.group(1))
            if nd:
                token = f"@DATE:{nd}"
                if token.casefold() not in seen:
                    seen.add(token.casefold())
                    out.append(token)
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
    data_list = cast(List[Any], data)
    out: List[str] = []
    seen: set[str] = set()
    for x in data_list:
        if isinstance(x, (int, float)):
            t = str(x).strip()
        elif isinstance(x, str):
            t = x.strip()
        else:
            continue
        dm = _DATE_TOKEN_RE.match(t)
        if dm:
            nd = _normalize_date_iso(dm.group(1))
            if not nd:
                continue
            token = f"@DATE:{nd}"
            key = token.casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append(token)
            if len(out) >= _MAX_KEYWORDS:
                break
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


def _partition_recall_tokens(tokens: List[str]) -> Tuple[List[str], List[str]]:
    """拆成 grep 关键词与 ISO 日期列表（去重保序）。"""
    grep_kws: List[str] = []
    dates: List[str] = []
    seen_d: set[str] = set()
    for raw in tokens:
        t = (raw or "").strip()
        if not t:
            continue
        m = _DATE_TOKEN_RE.match(t)
        if m:
            nd = _normalize_date_iso(m.group(1))
            if nd and nd not in seen_d:
                seen_d.add(nd)
                dates.append(nd)
        else:
            grep_kws.append(t)
    return grep_kws, dates


def _decode_redis_val(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _iter_user_conversation_root_keys(
    r: Any, user_id: str, max_keys: int
) -> Tuple[List[str], bool]:
    """列出用户对话根键（优先 SQLite 索引 + Redis conversations:{uid} 集合，不做全库 Redis SCAN）。"""
    uid = (user_id or "").strip()
    if not uid or not r:
        return [], False
    cids: List[str] = []
    try:
        from agent.conversation_system.data import conversation as _conv_data
        pairs = _conv_data.list_conversation_id_updated_pairs(uid)
        cids = [cid for cid, _ts, _rev in pairs if cid]
    except Exception:
        cids = []
    if not cids:
        try:
            raw_ids = r.smembers(f"conversations:{uid}") or ()
            cids = [s for s in (_decode_redis_val(x) for x in raw_ids) if s]
        except Exception:
            cids = []
    truncated = len(cids) > max_keys
    out = [f"conversation:{uid}:{cid}" for cid in cids[:max_keys]]
    return out, truncated


def _segments_matching_calendar_day(segs: Any, day_iso: str) -> List[Dict[str, Any]]:
    d10 = (day_iso or "").strip()[:10]
    if len(d10) != 10:
        return []
    if not isinstance(segs, list):
        return []
    segs_list = cast(List[Any], segs)
    matched: List[Dict[str, Any]] = []
    for seg_any in segs_list:
        if not isinstance(seg_any, dict):
            continue
        seg = cast(Dict[str, Any], seg_any)
        cd = seg.get("calendar_day")
        cds = (cd if isinstance(cd, str) else "").strip()[:10]
        if cds != d10:
            continue
        sm = _segment_plain_summary(seg)
        if not sm.strip():
            continue
        matched.append(seg)
    return matched


def _collect_impressions_for_calendar_day(
    r: Any,
    user_id: str,
    day_iso: str,
    *,
    max_conversations: int,
) -> Tuple[List[Dict[str, Any]], bool]:
    """
    汇总该用户各会话 memory_impressions 中 calendar_day 为指定日的段落（跨会话）。
    """
    keys, truncated = _iter_user_conversation_root_keys(r, user_id, max_conversations)
    d10 = (day_iso or "").strip()[:10]
    rows: List[Dict[str, Any]] = []
    for ck in keys:
        parsed = parse_conversation_key(ck)
        if not parsed:
            continue
        _u, cid = parsed
        # 只要 memory_impressions → 先读 meta（不扫 messages 表）；命中该日才加载全量算统计。
        # 曾对 800 个会话逐个全量 load，在 SQLite + 内存紧张时单次调用跑数分钟。
        meta = _hybrid.load_conversation_meta(r, _u, cid, include_summaries=False)
        if not isinstance(meta, dict):
            continue
        segs = _segments_matching_calendar_day(meta.get("memory_impressions"), d10)
        if not segs:
            continue
        merged = load_merged_conversation(r, ck)
        if not isinstance(merged, dict):
            continue
        lines: List[str] = []
        for seg in segs:
            sm = _segment_plain_summary(seg).strip()
            if not sm:
                continue
            cdl = seg.get("calendar_day")
            cdl_s = (cdl if isinstance(cdl, str) else "").strip()[:10] or d10
            lines.append(f"[{cdl_s}] {sm}")
        if not lines:
            continue
        body = "\n".join(lines)
        mc, tch = _conversation_message_and_text_chars(merged)
        rows.append(
            {
                "conversation_id": cid,
                "source": f"conversation:{cid}/memory_impressions",
                "text": body,
                "segment_count": len(segs),
                "message_count": mc,
                "conversation_text_chars": tch,
            }
        )
    rows.sort(key=lambda x: str(x.get("conversation_id") or ""))
    return rows, truncated


def _daily_memory_for_date(
    blocks: List[Dict[str, str]], agent_id: str, day_iso: str
) -> Tuple[str, str]:
    want = f"{agent_id}/memory/{day_iso}.md"
    for b in blocks:
        if str(b.get("source") or "") == want:
            return want, (b.get("text") or "").strip()
    return want, ""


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


def _enrich_hits_with_conversation_stats(
    hits: List[Dict[str, Any]], blocks: List[Dict[str, Any]]
) -> None:
    """把 corpus 块上的会话规模附到对应 source 的 grep 命中上。"""
    by_src: Dict[str, Dict[str, int]] = {}
    for blk in blocks:
        src = str(blk.get("source") or "")
        if blk.get("conversation_message_count") is None and blk.get("conversation_text_chars") is None:
            continue
        by_src[src] = {
            "conversation_message_count": int(blk.get("conversation_message_count") or 0),
            "conversation_text_chars": int(blk.get("conversation_text_chars") or 0),
        }
    for h in hits:
        st = by_src.get(str(h.get("source") or ""))
        if st:
            h.update(st)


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
        if openai_responses.is_openai_market_id(bundle.logical_model_id):
            resp = cast(
                "ModelResponse",
                auxiliary_completion(
                    bundle.logical_model_id,
                    messages=kwargs["messages"],
                    temperature=0.2,
                    max_tokens=512,
                ),
            )
        else:
            resp = cast("ModelResponse", litellm.completion(**kwargs))  # pyright: ignore[reportUnknownMemberType]
        ch0 = cast("Choices", resp.choices[0])
        msg = getattr(ch0, "message", None)
        return str(getattr(msg, "content", None) or "").strip()

    content = await asyncio.to_thread(_call)
    return _parse_keyword_list_from_llm_text(content)


def _page_direct_body(
    body: str, offset: int, build: Callable[[str, int, Optional[int]], Dict[str, Any]],
) -> Dict[str, Any]:
    """url 模式分段：从 offset 起取尽量长、整体仍不触发通用工具输出截断的一段。

    通用截断（MAX_TOOL_OUTPUT_LENGTH）只留 JSON 开头预览且无法续读——长期记忆满 32000 字符时
    url 模式就拿不到全文。这里改为按字符分段：结果里给 total_chars / offset / next_offset，
    next_offset 为 None 表示已读到末尾。整段放得下时与旧行为一致（一次返回全文）。
    切点落在字素簇边界（不劈开 emoji / 组合字符）。build(chunk, offset, next_offset) 生成完整结果。
    """
    from agent.llm_system.prompts import safe_cut_index
    from agent.tools.output_truncate import MAX_TOOL_OUTPUT_LENGTH

    total = len(body)
    start = max(0, min(total, int(offset)))

    def fits(end: int) -> bool:
        res = build(body[start:end], start, end if end < total else None)
        return len(json.dumps(res, ensure_ascii=False)) <= MAX_TOOL_OUTPUT_LENGTH

    if fits(total):
        return build(body[start:], start, None)
    lo, hi = start, total  # fits(lo) 恒真（空段）；找最大可放下的 end
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(mid):
            lo = mid
        else:
            hi = mid - 1
    end = safe_cut_index(body, lo, toward_start=True)
    if end <= start:  # 极端：单个字素簇都放不下，至少前进一个码点，保证能读完
        end = min(total, start + max(1, lo - start))
    return build(body[start:end], start, end)


def _recall_direct_url_sync(
    *,
    u: str,
    user_id: str,
    conversation_id: str,
    redis_client: Any,
    override_aid: str,
    offset: int = 0,
) -> Dict[str, Any]:
    """url 模式的同步主体（Redis/SQLite 读），由 handler 经 asyncio.to_thread 调用。"""
    if not redis_client:
        return truncate_tool_output({"success": False, "error": "Redis 不可用，无法读取记忆"})
    conv_key = f"conversation:{(user_id or '').strip()}:{(conversation_id or '').strip()}"
    conv_data: Dict[str, Any] = {}
    if redis_client.exists(conv_key):
        merged = _hybrid.load_conversation_meta(
            redis_client, (user_id or "").strip(), (conversation_id or "").strip(), include_summaries=False
        )
        conv_data = merged if isinstance(merged, dict) else {}
    if override_aid and is_valid_bound_agent_id(override_aid):
        agent_id = override_aid
    else:
        agent_id, _changed = resolve_conversation_bound_agent_id(
            redis_client, user_id, conversation_id, conv_data, redis_key=conv_key
        )
    norm = _normalize_memory_url(u)
    src, body, err = _resolve_direct_memory_by_source(
        redis_client, user_id, agent_id, norm
    )
    if err:
        return truncate_tool_output({"success": False, "error": err})
    if offset < 0 or offset > len(body):
        return truncate_tool_output(
            {"success": False, "error": f"offset 超出范围：正文共 {len(body)} 字符，offset 须在 0..{len(body)}"}
        )
    extra_stats: Dict[str, Any] = {}
    cm = _CONV_IMP_SOURCE_RE.match(norm)
    if cm:
        oc = (cm.group(1) or "").strip()
        if oc:
            ck_stats = f"conversation:{(user_id or '').strip()}:{oc}"
            mg = load_merged_conversation(redis_client, ck_stats)
            if isinstance(mg, dict):
                mc, tch = _conversation_message_and_text_chars(mg)
                extra_stats["message_count"] = mc
                extra_stats["conversation_text_chars"] = tch

    def build(chunk: str, start: int, next_offset: Optional[int]) -> Dict[str, Any]:
        mem_direct: Dict[str, Any] = {"source": src or norm, "text": chunk, **extra_stats,
                                      "total_chars": len(body), "offset": start,
                                      "returned_chars": len(chunk), "next_offset": next_offset}
        partial = next_offset is not None or start > 0
        message = f"直接打开记忆：{src or norm}（agent={agent_id}）"
        if partial:
            end = start + len(chunk)
            message += f"；本次返回第 {start}–{end} 字符（共 {len(body)}）"
            message += f"，续读请传 offset={next_offset}" if next_offset is not None else "，已到末尾"
        return {
            "success": True,
            "result": {
                "mode": "direct_url",
                "agent_id": agent_id,
                "memory_direct": mem_direct,
                "keywords": [],
                "grep_keywords": [],
                "date_targets": [],
                "keyword_source": "direct_url",
                "per_keyword": [],
                "hits": [],
                "truncated": next_offset is not None,
                "date_hits": [],
                "conversation_scan_truncated": False,
            },
            "message": message,
        }

    return truncate_tool_output(_page_direct_body(body, offset, build))


def _recall_search_sync(
    *,
    kws: List[str],
    kw_source: str,
    user_id: str,
    conversation_id: str,
    redis_client: Any,
    override_aid: str,
) -> Dict[str, Any]:
    """query 模式拿到检索词之后的同步主体（Redis scan + 逐会话 SQLite 读），
    由 handler 经 asyncio.to_thread 调用。"""
    if not redis_client:
        return truncate_tool_output({"success": False, "error": "Redis 不可用，无法读取记忆"})

    conv_key = f"conversation:{(user_id or '').strip()}:{(conversation_id or '').strip()}"
    conv_data: Dict[str, Any] = {}
    if redis_client.exists(conv_key):
        merged = _hybrid.load_conversation_meta(
            redis_client, (user_id or "").strip(), (conversation_id or "").strip(), include_summaries=False
        )
        conv_data = merged if isinstance(merged, dict) else {}

    if override_aid and is_valid_bound_agent_id(override_aid):
        agent_id = override_aid
    else:
        agent_id, _changed = resolve_conversation_bound_agent_id(
            redis_client, user_id, conversation_id, conv_data, redis_key=conv_key
        )

    blocks = get_agent_memory_recall_corpus_blocks(redis_client, user_id, agent_id)
    imp = _format_conversation_impressions_block(conv_data, conversation_id=conversation_id)
    if imp:
        blocks = [*blocks, imp]

    grep_kws, date_list = _partition_recall_tokens(kws)
    if not grep_kws and not date_list:
        return truncate_tool_output(
            {
                "success": True,
                "result": {
                    "keywords": kws,
                    "keyword_source": kw_source,
                    "hits": [],
                    "date_hits": [],
                    "per_keyword": [],
                    "agent_id": agent_id,
                },
                "message": "未能拆解出可用的检索词或 @DATE:YYYY-MM-DD，请换种说法或稍后再试。",
            }
        )

    date_hits: List[Dict[str, Any]] = []
    any_conv_scan_trunc = False
    for d in date_list:
        src_dm, text_dm = _daily_memory_for_date(blocks, agent_id, d)
        conv_rows, trunc = _collect_impressions_for_calendar_day(
            redis_client,
            user_id,
            d,
            max_conversations=_MAX_CONV_ROOTS_SCAN_FOR_DAY,
        )
        if trunc:
            any_conv_scan_trunc = True
        date_hits.append(
            {
                "iso_date": d,
                "daily_memory": {"source": src_dm, "text": text_dm},
                "conversations": conv_rows,
                "conversation_scan_truncated": trunc,
            }
        )

    hits_out, per_kw = _aggregate_hits_by_line(grep_kws, blocks)
    _enrich_hits_with_conversation_stats(hits_out, blocks)

    msg_parts = [f"拆解（{kw_source}）: " + "、".join(kws)]
    if date_list:
        msg_parts.append("按日拉回: " + "、".join(date_list))
    msg_parts.append(f"grep {len(hits_out)} 处（agent={agent_id}）")
    if len(hits_out) >= _MAX_TOTAL_HITS:
        msg_parts.append("（grep 已达不同命中位上限，可能仍有更多匹配）")
    if any_conv_scan_trunc:
        msg_parts.append("（跨会话印象扫描已达上限，可能不完整）")

    return truncate_tool_output(
        {
            "success": True,
            "result": {
                "agent_id": agent_id,
                "keywords": kws,
                "grep_keywords": grep_kws,
                "date_targets": date_list,
                "keyword_source": kw_source,
                "per_keyword": per_kw,
                "hits": hits_out,
                "truncated": len(hits_out) >= _MAX_TOTAL_HITS,
                "date_hits": date_hits,
                "conversation_scan_truncated": any_conv_scan_trunc,
            },
            "message": "；".join(msg_parts),
        }
    )


async def memory_recall_handler(
    *,
    query: str = "",
    url: str = "",
    user_id: str,
    conversation_id: str,
    main_model_id: str,
    redis_client: Any,
    bound_agent_id_override: str = "",
    offset: int = 0,
) -> Dict[str, Any]:
    """offset：仅 url 模式，从该字符偏移续读（正文过长时分段返回，见 _page_direct_body）。

    bound_agent_id_override：测试页用的虚拟 conv（如 "tool-test"）走这条路绕开
    resolve_conversation_bound_agent_id 的"找不到 bound 就把 chosen 写回 conv"
    副作用——否则会在 Redis 留一个 conversation:{uid}:tool-test 假根。
    生产 chat 路径 caller 不传此参数，保持原行为。"""
    q = (query or "").strip()
    u = (url or "").strip()
    if q and u:
        return truncate_tool_output({"success": False, "error": "query 与 url 互斥，请勿同时传入"})
    if not q and not u:
        return truncate_tool_output({"success": False, "error": "请提供 query 或 url 其一"})

    override_aid = (bound_agent_id_override or "").strip()

    # 下面两段同步主体会逐会话读 SQLite/Redis（按日扫描最多 800 个会话），
    # 必须进线程：工具 handler 跑在事件循环上，同步阻塞会卡死整个服务。
    if u:
        return await asyncio.to_thread(
            _recall_direct_url_sync,
            u=u,
            user_id=user_id,
            conversation_id=conversation_id,
            redis_client=redis_client,
            override_aid=override_aid,
            offset=offset,
        )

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
                    "date_hits": [],
                },
                "message": "未能从问句得到可用关键词或日期 token，请换种说法或稍后再试。",
            }
        )

    return await asyncio.to_thread(
        _recall_search_sync,
        kws=kws,
        kw_source=kw_source,
        user_id=user_id,
        conversation_id=conversation_id,
        redis_client=redis_client,
        override_aid=override_aid,
    )


__all__ = ["memory_recall_handler"]

# ── 工具 schema 常量（本模块 handler 的 function schema；从 tools/__init__.py 迁入）──
TOOL_MEMORY_RECALL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "memory_recall",
        "description": "从当前逻辑 agent 的可检索记忆中查找与问句相关的内容（简易版：用小模型从问句抽取若干「检索词」与可选「按日」指令，再在各记忆块中做子串匹配/grep）。检索词覆盖长期 MEMORY、近期 MEMORY_RECENT、近若干日按日概括、以及本会话的对话级印象摘要。若拆解结果中含严格格式 @DATE:YYYY-MM-DD（公历 ISO），则额外直接返回该日的按日概括，并汇总该用户各会话中该日的对话级印象段落。也可用 url 与 query 二选一：传入 url 时不传 query，用于按「逻辑路径」直接打开某一记忆全文（与检索结果中的 source 字段一致，可带 flops-memory:// 前缀）。"
        "【重要】仅使用 query 时，返回内容多为节选（grep 片段、按日概括、对话印象摘要等），非完整记忆正文。若要通读某一记忆文件全文，须另行调用本工具且仅传 url，值为前次检索结果中的 source（可带 flops-memory:// 前缀）；仅传 url 时返回该路径下完整正文；正文过长时分段返回（结果含 total_chars 与 next_offset），把 next_offset 作为 offset 再调用即可续读，直到 next_offset 为 null。未来可升级为向量检索；若结果为空可换关键词或稍后再试。属根级工具，无需先打开其它工具包。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "与 url 二选一。用自然语言描述想回忆的内容或问题（一句即可）。返回多为节选；若要某文件全文请改用仅传 url。",
                },
                "url": {
                    "type": "string",
                    "description": "与 query 二选一。要通读的某一记忆文件的逻辑路径（与 memory_recall 命中里的 source 一致），例如 flops-memory://{agent_id}/MEMORY.md、…/MEMORY_RECENT.md、…/memory/2026-04-20.md，或 conversation:{conversation_id}/memory_impressions。传本参数时返回该路径完整正文（过长时分段，见 offset）；与仅 query 时的节选不同。",
                },
                "offset": {
                    "type": "integer",
                    "description": "仅与 url 搭配。从正文第几个字符开始读，默认 0；正文过长时单次只返回一段，用上次结果 memory_direct.next_offset 续读。",
                },
            },
            "required": [],
        },
    },
}
