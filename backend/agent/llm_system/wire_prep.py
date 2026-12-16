"""发往 LLM 前的 wire 预处理（纯函数）：非视觉模型剥图占位、tool_calls 响应
补齐/归位。原 server.py wire 修复簇，Run 统一第 8 步随 build_request 迁移搬家。
"""
from __future__ import annotations

from bisect import bisect_left
import hashlib
import json
import logging
from typing import Any, Dict, List, Optional, Set, Tuple, cast

logger = logging.getLogger(__name__)

from agent.llm_system.terminal_normalize import normalize_tool_result_terminal_fields
from agent.llm_system.visual_widget_wire import strip_show_visual_widget_code
from agent.llm_system.model_identity import market_id_of
from agent.llm_system.reasoning_wire import extract_canonical_reasoning_text
from agent.llm_system.responses_metadata import NativeHistory, fingerprint
from agent.llm_system.vision_caps import get_model_vision_capabilities
from agent.llm_system.image_prep import image_url_to_base64_data_uri

# 「只吃 base64 data URI、拒绝远程 HTTPS 直链」的视觉供应商前缀（按 market_id 匹配）：
# - kimicode/：Kimi K3 视觉 API 实测拒 HTTPS 直链（unsupported image url）；
# - flops/ | flopslocal/：Flops 资源节点即本地 Ollama，其 OpenAI 兼容层
#   (/v1/chat/completions) 只解析 image_url.url 里的 ``data:...;base64,`` 段，
#   远程 URL 直接 "invalid image input"（ollama/ollama#6753）。
# 门控恒以 market_id_of 剥 owner 后判定：运行时传进来的多是 owner 命名空间全 id
# （flops_official:flops/qwen2.5-vl、steven:kimicode/k3），裸 startswith 会漏判。
# 前缀级"只吃 base64 视觉"的供应商：前缀下所有视觉模型均只接受 data URI（拒绝远程 HTTPS 直链）。
_BASE64_ONLY_IMAGE_MARKET_PREFIXES = ("kimicode/", "flops/", "flopslocal/", "gemini/", "anthropic/")
# 精确 market_id 级例外：DeepSeek V4.1-Flash 仅吃 base64；保留退役 vision-exp
# 兼容 id，确保旧会话 / 旧 allowlist 的图片请求仍可回退。
# 优云智算 Coding Plan 转发的同名 DeepSeek 视觉模型实测（2026-09-15，真实 key）同样只吃
# base64 data URI——远程 HTTPS 直链一律 400 invalid_request_error（不含具体格式报错），
# 换成合法 base64 后才通过并正确识图，两个 id 均确认支持视觉。
_BASE64_ONLY_IMAGE_MARKET_IDS = (
    "deepseek/deepseek-flash",
    "deepseek/deepseek-v4-flash-vision-exp",
    "compshare-coding/deepseek-v4.1-flash",
    "compshare-coding/deepseek-v4-flash-vision-exp",
    # 优云智算 ModelVerse kimi-k2.7-code：实测（2026-09-23，真实 key）远程 HTTPS 直链 400
    # "unsupported image url"，换成合法 base64 后正常识图。同族的 kimi-k3 / kimi-k2.7-code-
    # highspeed 均实测正常吃远程 URL，不受影响——这是 kimi-k2.7-code 独有的限制，不能按
    # 家族前缀泛化（该模型系列没有统一的图片输入行为）。
    "compshare/kimi-k2.7-code",
)


def _model_requires_base64_image(model_id: Any) -> bool:
    market = market_id_of((model_id or "").strip())
    return market.startswith(_BASE64_ONLY_IMAGE_MARKET_PREFIXES) or market in _BASE64_ONLY_IMAGE_MARKET_IDS

_NONVISION_IMAGE_PLACEHOLDER_TEXT = (
    "[图片已隐藏 — 当前模型不支持视觉。可用 read_image(url=\"<该图直链>\", question=...) "
    "让我通过视觉模型查看这张图;或切回支持视觉的模型后可直接看到原图]"
)


def _nonvision_image_placeholder_text_for_url(url: str) -> str:
    """非视觉模型的图片占位文案：把该图的 COS 直链拼进去，让模型能用它调 read_image。
    url 为空时退回通用文案（不暴露 url，模型仍知道可切视觉模型）。"""
    u = (url or "").strip()
    if not u:
        return _NONVISION_IMAGE_PLACEHOLDER_TEXT
    return (
        f"[图片已隐藏 — 当前模型不支持视觉。用 read_image(url=\"{u}\", question=...) "
        f"让我通过视觉模型查看这张图;或切回支持视觉的模型后可直接看到原图]"
    )


def strip_image_url_parts_for_nonvision_model(
    messages: List[Any], model_id: str
) -> List[Any]:
    """非视觉模型时把所有 message.content 里的 image_url part 替换成文字占位。

    视觉判定走 _get_model_vision_capabilities;任一分支 supports=True 即视觉,
    本函数 no-op 原样返回输入 list(零拷贝)。无 image_url 的消息亦原样返回。
    """
    caps = get_model_vision_capabilities(model_id)
    if caps.get("image_understanding", {}).get("supports") or caps.get("text_reading", {}).get("supports"):
        return messages

    def _is_image_part(p: Any) -> bool:
        return isinstance(p, dict) and cast(Dict[str, Any], p).get("type") == "image_url"

    # quick scan 先决定要不要拷
    has_any = False
    for m in messages:
        if not isinstance(m, dict):
            continue
        m = cast(Dict[str, Any], m)
        c = m.get("content")
        if isinstance(c, list) and any(_is_image_part(p) for p in cast(List[Any], c)):
            has_any = True
            break
    if not has_any:
        return messages

    out: List[Any] = []
    for m in messages:
        if not isinstance(m, dict):
            out.append(m)
            continue
        m = cast(Dict[str, Any], m)
        c = m.get("content")
        if not isinstance(c, list) or not any(_is_image_part(p) for p in cast(List[Any], c)):
            out.append(m)
            continue
        c = cast(List[Any], c)
        new_parts: List[Any] = []
        for p in c:
            if _is_image_part(p):
                p = cast(Dict[str, Any], p)
                _iu = p.get("image_url")
                _url = ""
                if isinstance(_iu, dict):
                    _iu = cast(Dict[str, Any], _iu)
                    _url = str(_iu.get("url") or "").strip()
                elif isinstance(_iu, str):
                    _url = _iu.strip()
                new_parts.append({"type": "text", "text": _nonvision_image_placeholder_text_for_url(_url)})
            else:
                new_parts.append(p)
        new_msg = dict(m)
        new_msg["content"] = new_parts
        out.append(new_msg)
    return out


# 发往 LLM 前的兜底：OpenAI/DeepSeek 强校验「assistant.tool_calls 必须紧跟每个 tool_call_id 的 tool 响应」。
# 历史里可能因打断竞态或挂起未答留下悬空 tool_calls（assistant 已落、tool 响应未落，如 LLM 刚生成完
# tool_calls 即被 task.cancel，或 ask_user_question 尚在等待用户作答）。这里就地为缺失的 tool_call_id
# 补一条合成 tool 行，避免 400 invalid_request_error。
# 文案必须中性：**不得**用 "cancelled"/「已取消」/「历史打断残留」等形态——那会被模型读成「用户取消/问询
# 作废」而误判收敛（conv df1d151f / 2ab78437 事故：占位被当成 ask_user_question 的「已取消」结果）。
# 占位只表达「结果尚未就绪」，并显式要求模型别据此假设取消。只作用于发往模型的副本，不改 canonical 存储。
DANGLING_TOOL_CALL_FILLER = json.dumps(
    {
        "status": "pending",
        "note": "[占位：此工具调用的结果尚未就绪（可能仍在等待用户作答，或本步尚未并入结果）。"
                "请继续等待或重新发起，也可直接询问用户；在拿到真实结果前，不要据此收敛或替用户下结论。]",
    },
    ensure_ascii=False,
)

# Kept for existing callers importing the original wire fixture.
_DANGLING_TOOL_CALL_FILLER = DANGLING_TOOL_CALL_FILLER

_MAX_WIRE_CALL_ID_LEN = 64


def remap_duplicate_call_id(
    orig_id: str,
    used_ids: Set[str],
    seq_hints: Optional[Dict[str, int]] = None,
) -> str:
    """为冲突的重复 ``call_id`` 生成确定性且不碰撞的 wire 临时 ID（<=64 字符）。

    仅作用于内存中的 wire 发送副本，不持久化。调用方负责把新 ID 同步写入配对的
    ``assistant.tool_calls[*].id`` 与 ``tool.tool_call_id``，并将返回值加入 ``used_ids``。
    传入 ``seq_hints`` 时同 ID 连续碰撞为均摊 O(1)（避免 O(K^2) 线性试探）。
    """
    base = orig_id.strip() or "call"
    seq = seq_hints.get(base, 2) if seq_hints is not None else 2
    while True:
        cand = f"{base}__dup{seq}"
        if len(cand) > _MAX_WIRE_CALL_ID_LEN:
            digest = hashlib.sha256(f"{base}#dup{seq}".encode("utf-8")).hexdigest()[:24]
            cand = f"c_{digest}"
        if cand not in used_ids:
            used_ids.add(cand)
            if seq_hints is not None:
                seq_hints[base] = seq + 1
            return cand
        seq += 1


def match_history_outputs(
    positions: List[int], start: int, local_end: int, end: int, slots: int,
) -> List[int]:
    """Match a complete ordered batch, within the next same-ID owner boundary."""
    first = bisect_left(positions, start)
    local_stop = bisect_left(positions, local_end, first)
    stop = local_stop if local_stop > first else bisect_left(positions, end, first)
    return positions[first:stop] if stop - first == slots else []


def _remap_native_history(
    history: NativeHistory, ids: List[Tuple[str, str]], new_fingerprint: str,
) -> Optional[NativeHistory]:
    """Rename slots in compatible native history, preserving other native items."""
    expected_old = [old for old, _ in ids]
    # 1) OpenAI Responses (`type == "function_call"`, key `"call_id"`)
    responses_ids = [
        str(item.get("call_id") or "").strip()
        for item in history.items if item.get("type") == "function_call"
    ]
    if responses_ids == expected_old:
        replacements = iter(new for _, new in ids)
        items = [
            {**item, "call_id": next(replacements)}
            if item.get("type") == "function_call" else item
            for item in history.items
        ]
        return NativeHistory(items, new_fingerprint)
    # 2) Anthropic Messages (`type == "tool_use"`, key `"id"`)
    anthropic_ids = [
        str(item.get("id") or "").strip()
        for item in history.items if item.get("type") == "tool_use"
    ]
    if anthropic_ids == expected_old:
        replacements = iter(new for _, new in ids)
        items = [
            {**item, "id": next(replacements)}
            if item.get("type") == "tool_use" else item
            for item in history.items
        ]
        return NativeHistory(items, new_fingerprint)
    # 3) Google Gemini (`"functionCall"` dict with key `"id"`)
    gemini_ids = [
        str(cast(Dict[str, Any], item["functionCall"]).get("id") or "").strip()
        for item in history.items if isinstance(item.get("functionCall"), dict)
    ]
    if gemini_ids == expected_old:
        replacements = iter(new for _, new in ids)
        items = [
            {**item, "functionCall": {**cast(Dict[str, Any], item["functionCall"]), "id": next(replacements)}}
            if isinstance(item.get("functionCall"), dict) else item
            for item in history.items
        ]
        return NativeHistory(items, new_fingerprint)
    return None


def attach_wire_native_history(
    message: Dict[str, Any], history_by_key: Dict[str, NativeHistory],
) -> None:
    """Attach authorized history after observation and after any further wire edits."""
    key = str(message.pop("_responses_history_key", "") or "")
    message.pop("_responses_history_extra_tokens", None)
    remap = message.pop("_responses_history_remap", None)
    native = history_by_key.get(key)
    if native is None:
        return
    final_fingerprint = fingerprint(message)
    if final_fingerprint == native.message_fingerprint:
        message["_responses_history"] = native
    elif remap is not None:
        original, rewritten, ids = cast(Tuple[str, str, List[Tuple[str, str]]], remap)
        if original == native.message_fingerprint and rewritten == final_fingerprint:
            remapped = _remap_native_history(native, ids, final_fingerprint)
            if remapped is not None:
                message["_responses_history"] = remapped


def _preserve_unpaired_duplicate_tool_msg(msg: Dict[str, Any], tid: str) -> Dict[str, Any]:
    """Keep an ambiguous historical result without assigning it to a tool slot."""
    raw_content = msg.get("content")
    if isinstance(raw_content, str):
        body = raw_content
    else:
        try:
            body = json.dumps(raw_content, ensure_ascii=False)
        except (TypeError, ValueError):
            body = str(raw_content)
    return {
        "role": "user",
        "content": f"[历史工具输出保留（归属不明确），原 call_id={tid}]\n{body}",
    }


def _resolve_duplicate_call_ids_for_wire(messages: List[Any]) -> List[Any]:
    """Remap collisions on the wire and keep every call, turn and result body."""
    assistants: Dict[int, List[Dict[str, Any]]] = {}
    owners: Dict[str, Dict[int, List[int]]] = {}
    responses: Dict[str, List[int]] = {}
    section_ends: Dict[int, int] = {}
    previous_assistant: Optional[int] = None
    for index, raw in enumerate(messages):
        if not isinstance(raw, dict):
            continue
        msg = cast(Dict[str, Any], raw)
        if msg.get("role") == "tool":
            tid = str(msg.get("tool_call_id") or "").strip()
            if tid:
                responses.setdefault(tid, []).append(index)
        elif msg.get("role") == "assistant":
            if previous_assistant is not None:
                section_ends[previous_assistant] = index
            previous_assistant = index
            raw_calls = msg.get("tool_calls")
            if not isinstance(raw_calls, list) or not raw_calls:
                continue
            calls = [cast(Dict[str, Any], call) for call in cast(List[Any], raw_calls)
                     if isinstance(call, dict)]
            assistants[index] = calls
            for slot, call in enumerate(calls):
                tid = str(call.get("id") or "").strip()
                if tid:
                    owners.setdefault(tid, {}).setdefault(index, []).append(slot)

    length = len(messages)
    matched: Dict[Tuple[int, int], int] = {}
    consumed: Set[int] = set()
    for tid, batches in owners.items():
        positions = responses.get(tid, [])
        boundaries = [*batches, length]
        for index, next_owner in zip(boundaries, boundaries[1:]):
            slots = batches[index]
            result_positions = match_history_outputs(
                positions, index + 1, min(section_ends.get(index, length), next_owner),
                next_owner, len(slots),
            )
            matched.update(((index, slot), pos) for slot, pos in zip(slots, result_positions))
            consumed.update(result_positions)

    used_ids = set(owners) | set(responses)
    emitted_ids: Set[str] = set()
    seq_hints: Dict[str, int] = {}
    out: List[Any] = []
    for index, raw in enumerate(messages):
        if index in consumed:
            continue
        if not isinstance(raw, dict):
            out.append(raw)
            continue
        msg = cast(Dict[str, Any], raw)
        if msg.get("role") == "tool" and msg.get("tool_call_id"):
            out.append(_preserve_unpaired_duplicate_tool_msg(msg, str(msg["tool_call_id"])))
            continue
        calls = assistants.get(index)
        if calls is None:
            out.append(msg)
            continue

        wire_calls: List[Dict[str, Any]] = []
        wire_results: List[Dict[str, Any]] = []
        ids: List[Tuple[str, str]] = []
        changed = False
        for slot, call in enumerate(calls):
            tid = str(call.get("id") or "").strip()
            if not tid:
                wire_calls.append(call)
                continue
            wire_id = tid
            if tid in emitted_ids:
                wire_id = remap_duplicate_call_id(tid, used_ids, seq_hints)
            emitted_ids.add(wire_id)
            ids.append((tid, wire_id))
            if wire_id != call.get("id"):
                changed = True
                call = {**call, "id": wire_id}
            wire_calls.append(call)
            pos = matched.get((index, slot))
            if pos is None:
                wire_results.append({"role": "tool", "tool_call_id": wire_id,
                                     "content": DANGLING_TOOL_CALL_FILLER})
            else:
                result = cast(Dict[str, Any], messages[pos])
                wire_results.append(result if result.get("tool_call_id") == wire_id
                                    else {**result, "tool_call_id": wire_id})

        if changed:
            original = msg
            msg = {**original, "tool_calls": wire_calls}
            native = msg.pop("_responses_history", None)
            if isinstance(native, NativeHistory):
                remapped = _remap_native_history(native, ids, fingerprint(msg))
                if remapped is not None:
                    msg["_responses_history"] = remapped
            if msg.get("_responses_history_key"):
                msg["_responses_history_remap"] = (fingerprint(original), fingerprint(msg), ids)
        out.append(msg)
        out.extend(wire_results)
    logger.warning("WIRE_DUPLICATE_CALL_ID_RESOLVED")
    return out


def balance_tool_calls_for_wire(messages: Any) -> Any:
    """为每个 assistant.tool_calls 补齐/归位后继 tool 响应，并在存在重复 call_id 时做无损兼容。

    四类历史损伤都在这里就地修复（只改发往模型的副本，不改 canonical 存储）：
    1. 悬空 tool_calls：**全表**都找不到真实 tool 响应的 id 才补合成 tool 行；
    2. tool 响应被非 tool 消息切断（如旧版 skill 注入在并行 tool_calls 循环内插了
       isMeta user）：把本段（到下一条 assistant 为止）内 id 匹配的 tool 消息提前到
       紧跟 assistant 之后，被夹的其他消息按原相对顺序后移；
    3. tool 响应被**中间的 assistant 消息**切到段外（如挂起提问的 answered 结果落在
       一条无 tool_calls 的 assistant 回复之后）：把段外那条真实响应提前归位到 assistant
       之后，并在原位跳过——避免既补「已取消」占位又留真实响应，两者并存（conv df1d151f
       14:47 现象）。真实 answered 永远优先于合成占位；
    4. 重复 call_id（如历史打断快照误重复写入，或供应商不同调用短 ID 碰撞）：在现有预扫中
       以 O(1) 集合检查分流——正常无重复请求走零额外解析的快路径；仅当检测到重复 ID 时进入
       慢路径，保留每一轮调用与结果正文，结果归属不明确时保留为独立历史。
    """
    if not isinstance(messages, list) or not messages:
        return cast(Any, messages)
    messages = cast(List[Any], messages)
    n = len(messages)

    # 全表预扫：每个 tool_call_id 的首个真实 tool 响应下标（跨段），同步 O(1) 检测是否存在重复 call_id。
    first_resp_idx: Dict[str, int] = {}
    seen_call_ids: Set[str] = set()
    has_duplicate_id = False
    for idx in range(n):
        mj = messages[idx]
        if isinstance(mj, dict):
            mj = cast(Dict[str, Any], mj)
            role = mj.get("role")
            if role == "tool":
                _tid = str(mj.get("tool_call_id") or "").strip()
                if _tid:
                    if _tid in first_resp_idx:
                        has_duplicate_id = True
                    else:
                        first_resp_idx[_tid] = idx
            elif role == "assistant":
                tcs = mj.get("tool_calls")
                if isinstance(tcs, list):
                    for tc in cast(List[Any], tcs):
                        if isinstance(tc, dict):
                            _cid = str(cast(Dict[str, Any], tc).get("id") or "").strip()
                            if _cid:
                                if _cid in seen_call_ids or _cid in first_resp_idx:
                                    has_duplicate_id = True
                                else:
                                    seen_call_ids.add(_cid)

    if has_duplicate_id:
        return _resolve_duplicate_call_ids_for_wire(messages)

    out: List[Any] = []
    relocated: Set[int] = set()  # 已被提前归位的段外响应下标，遍历到原位时跳过
    i = 0
    while i < n:
        # 该下标的响应已被前面的 assistant 提前归位，原位跳过避免重复。
        if i in relocated:
            i += 1
            continue
        m = messages[i]
        out.append(m)
        m_dict = cast(Dict[str, Any], m) if isinstance(m, dict) else None
        if (
            m_dict is not None
            and m_dict.get("role") == "assistant"
            and isinstance(m_dict.get("tool_calls"), list)
            and m_dict.get("tool_calls")
        ):
            want_ids: List[str] = []
            for tc in cast(List[Any], m_dict["tool_calls"]):
                if isinstance(tc, dict):
                    tc = cast(Dict[str, Any], tc)
                    _tid = str(tc.get("id") or "").strip()
                    if _tid:
                        want_ids.append(_tid)
            # 段边界：到下一条 assistant（或末尾）为止
            seg_end = i + 1
            while seg_end < n and not (
                isinstance(messages[seg_end], dict) and messages[seg_end].get("role") == "assistant"
            ):
                seg_end += 1
            matched: List[Any] = []
            rest: List[Any] = []
            responded: Set[str] = set()
            # (a) 段内匹配：id 匹配的 tool 响应提前到 assistant 之后
            for j in range(i + 1, seg_end):
                if j in relocated:
                    continue
                mj = messages[j]
                mj_dict = cast(Dict[str, Any], mj) if isinstance(mj, dict) else None
                _tid = (
                    str(mj_dict.get("tool_call_id") or "").strip()
                    if mj_dict is not None and mj_dict.get("role") == "tool"
                    else ""
                )
                if _tid and _tid in want_ids and _tid not in responded:
                    matched.append(mj)
                    responded.add(_tid)
                else:
                    rest.append(mj)
            out.extend(matched)
            # (b) 段外真实响应归位：段内没匹配上、但全表别处有真实响应的 id，
            #     把那条真实响应提前到这里，并标记原位跳过（真实优先于占位）。
            for _tid in want_ids:
                if _tid in responded:
                    continue
                gi = first_resp_idx.get(_tid)
                if gi is not None and gi >= seg_end and gi not in relocated:
                    out.append(messages[gi])
                    relocated.add(gi)
                    responded.add(_tid)
            # (c) 全表都没有真实响应的 id 才补合成占位（真正的悬空）
            for _tid in want_ids:
                if _tid not in responded:
                    out.append(
                        {"role": "tool", "tool_call_id": _tid, "content": DANGLING_TOOL_CALL_FILLER}
                    )
            # 段内被夹的其他消息按原相对顺序后移
            out.extend(rest)
            i = seg_end
            continue
        i += 1
    return out


def _https_image_url_of_part(part: Any) -> Optional[str]:
    """part 是 image_url 类型且其 url 为 https:// 直链时返回该 url，否则 None。"""
    if not isinstance(part, dict):
        return None
    part = cast(Dict[str, Any], part)
    if part.get("type") != "image_url":
        return None
    iu = part.get("image_url")
    if not isinstance(iu, dict):
        return None
    iu = cast(Dict[str, Any], iu)
    url = iu.get("url")
    if isinstance(url, str) and url.startswith("https://"):
        return url
    return None


def materialize_image_urls_as_base64_for_model(messages: Any, model_id: Any) -> Any:
    """Kimi / Ollama 资源节点等仅接受 base64 data URI 的视觉模型：把 HTTPS image_url 下载转为 data URI。

    门控：market_id（剥 owner 后）落在 _BASE64_ONLY_IMAGE_MARKET_PREFIXES 才转，否则零拷贝返回原
    messages。此函数排在 strip_image_url_parts_for_nonvision_model 之后：非视觉模型的 image_url 早已
    被替换成文字占位，能走到这里的 image_url part 必属视觉模型，无需再判视觉能力。
    与 strip_image_url_parts_for_nonvision_model 风格一致：快扫→决定拷→只改有图的 message。
    """
    if not _model_requires_base64_image(model_id):
        return messages
    if not isinstance(messages, list):
        return messages
    messages = cast(List[Any], messages)
    # 快扫：看有没有需要转的
    need = False
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = cast(Dict[str, Any], msg).get("content")
        if not isinstance(content, list):
            continue
        for part in cast(List[Any], content):
            if _https_image_url_of_part(part) is not None:
                need = True
                break
        if need:
            break
    if not need:
        return messages
    # 拷贝并替换
    out: List[Any] = []
    for msg in messages:
        if not isinstance(msg, dict):
            out.append(msg)
            continue
        msg = cast(Dict[str, Any], msg)
        content = msg.get("content")
        if not isinstance(content, list):
            out.append(msg)
            continue
        content = cast(List[Any], content)
        has_img = any(_https_image_url_of_part(p) is not None for p in content)
        if not has_img:
            out.append(msg)
            continue
        # 深拷贝这条 message
        import copy
        new_msg = copy.deepcopy(msg)
        new_parts: List[Any] = []
        for part in cast(List[Any], new_msg["content"]):
            url = _https_image_url_of_part(part)
            if url is not None:
                try:
                    part["image_url"]["url"] = image_url_to_base64_data_uri(url)
                except Exception:
                    pass  # 转换失败保留原 URL
            new_parts.append(part)
        new_msg["content"] = new_parts
        out.append(new_msg)
    return out


def _system_content_to_user_text(content: Any) -> str:
    """system.content → 纯文本（str 原样；list 取 text block 拼接；其余 str()）。转 user 消息用。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for b in cast(List[Any], content):
            if isinstance(b, dict):
                b = cast(Dict[str, Any], b)
                if b.get("type") == "text" and isinstance(b.get("text"), str):
                    parts.append(b["text"])
        return "\n".join(parts)
    return str(content)


# 2026-10-28：本地 Ollama 严格模板沿用口级保护。
# 云端同口不一致：国区 Qwen3.8 拒绝，MiniMax/MinerU 接受；优云按量
# glm-5.3-flash、DeepSeek V4.1 Flash（含 1017）、Qwen3.7 Max 接受。
# compshare/z-ai/glm-5.3-flash 是无效 ID（400 not support for model），不是模板证据。
_NONFIRST_SYSTEM_INTOLERANT_PREFIXES = ("flops/", "flopslocal/")
_NONFIRST_SYSTEM_INTOLERANT_MODEL_IDS = frozenset({"suanli-guochan/qwen/qwen3.8-27b"})


def convert_nonfirst_system_to_user_for_local_models(messages: Any, model_id: Any) -> Any:
    """严格模板的 wire-only 适配：保留开头 system，其余转 user；不向供应商添加 UI 标记。

    历史函数名保留以兼容调用方。除 flops/、flopslocal/ 外，按实测精确 ID
    扩展：2026-10-28 共绩国区 Qwen3.8-27B 拒绝非首 system。
    同次测试共绩/优云按量 Qwen3.7 Max、DashScope Qwen Plus 均接受，
    故不对 Qwen 全家或所有云模型统一降级 system 语义。
    必须在 rescue 等所有消息注入之后调用，避免重新插入非首 system。
    无需转换时返回原 list；有转换时仅复制被转换的消息，canonical 不变。
    """
    market = market_id_of((model_id or "").strip())
    strict = market.startswith(_NONFIRST_SYSTEM_INTOLERANT_PREFIXES) or market in _NONFIRST_SYSTEM_INTOLERANT_MODEL_IDS
    if not strict or not isinstance(messages, list) or not messages:
        return cast(Any, messages)
    messages = cast(List[Any], messages)

    def _is_system(x: Any) -> bool:
        return isinstance(x, dict) and cast(Dict[str, Any], x).get("role") == "system"

    keep_idx = 0 if _is_system(messages[0]) else -1
    need = any(i != keep_idx and _is_system(m) for i, m in enumerate(messages))
    if not need:
        return messages
    out: List[Any] = []
    for i, m in enumerate(messages):
        if i != keep_idx and _is_system(m):
            m = cast(Dict[str, Any], m)
            nm = dict(m)
            nm["role"] = "user"
            nm["content"] = _system_content_to_user_text(m.get("content"))
            # wire-only：canonical/UI 不经过这里；LiteLLM 会透传未知消息字段。
            nm.pop("isMeta", None)
            out.append(nm)
        else:
            out.append(m)
    return out


__all__ = [
    "balance_tool_calls_for_wire",
    "remap_duplicate_call_id",
    "strip_image_url_parts_for_nonvision_model",
    "materialize_image_urls_as_base64_for_model",
    "convert_nonfirst_system_to_user_for_local_models",
]


# read_page_subagent 的 page_preview_data_url（data:image/... base64）仅用于前端缩略图，
# 不应进入发送给 LLM 的上下文，避免上下文膨胀。
def strip_read_pages_display_only_for_llm(input_obj: Any) -> Any:
    if input_obj is None:
        return None
    if isinstance(input_obj, list):
        return [strip_read_pages_display_only_for_llm(x) for x in cast(List[Any], input_obj)]
    if isinstance(input_obj, dict):
        input_obj = cast(Dict[str, Any], input_obj)
        out: Dict[str, Any] = {}
        for k, v in input_obj.items():
            if k == "page_preview_data_url":
                continue
            out[k] = strip_read_pages_display_only_for_llm(v)
        return out
    return input_obj

def _strip_to_llm_wire_message(m: Dict[str, Any]) -> Dict[str, Any]:
    """仅保留 OpenAI/LiteLLM 线路可识别的字段；去掉 isMeta 等仅 UI / 存储用键。"""
    out: Dict[str, Any] = {}
    for _k in ("role", "content", "tool_calls", "tool_call_id", "name", "_responses_history_key", "_responses_history_extra_tokens"):
        if _k in m:
            out[_k] = m[_k]
    if m.get("role") == "assistant":
        r = extract_canonical_reasoning_text(m)
        if r:
            out["reasoning_content"] = r
    return out

def build_llm_messages_with_read_pages_display_stripped(messages: Any) -> List[Any]:
    """
    仅用于发给 LLM 的 messages 版本：
    - 前端展示仍保留原始 tool result（含 page_preview_data_url、results_by_query、widget_code）
    - LLM 上下文里移除：fetch_url_rendered / read_page_subagent / read_pages（旧名） 的 page_preview_data_url；search_engine 的 results_by_query（各 query 直接结果仅前端展示，对 Agent 隐藏）；show_visual 的 widget_code（图卡代码只给前端渲染）
    """
    # tool_call_id -> tool_name
    id_to_tool_name: Dict[str, str] = {}
    for m in cast(List[Any], messages) or []:
        if not isinstance(m, dict):
            continue
        m = cast(Dict[str, Any], m)
        if m.get("role") != "assistant":
            continue
        tcs = m.get("tool_calls")
        if not isinstance(tcs, list):
            continue
        for tc in cast(List[Any], tcs):
            if not isinstance(tc, dict):
                continue
            tc = cast(Dict[str, Any], tc)
            tc_id = tc.get("id") or tc.get("tool_call_id")
            fn = tc.get("function")
            fn_name = cast(Dict[str, Any], fn).get("name") if isinstance(fn, dict) else None
            if tc_id and fn_name:
                id_to_tool_name[str(tc_id)] = str(fn_name)

    out: List[Any] = []
    for m in cast(List[Any], messages) or []:
        if not isinstance(m, dict):
            out.append(m)
            continue
        m = cast(Dict[str, Any], m)
        if m.get("role") != "tool":
            out.append(_strip_to_llm_wire_message(m))
            continue

        tool_call_id = m.get("tool_call_id")
        tool_name = id_to_tool_name.get(str(tool_call_id)) if tool_call_id is not None else None
        raw_content = m.get("content")
        if not isinstance(raw_content, str) or not raw_content.strip():
            out.append(_strip_to_llm_wire_message(m))
            continue

        if tool_name in ("fetch_url_rendered", "read_page_subagent", "read_pages"):
            try:
                parsed = json.loads(raw_content)
                sanitized = strip_read_pages_display_only_for_llm(parsed)
                mm = _strip_to_llm_wire_message(dict(m))
                mm["content"] = json.dumps(sanitized, ensure_ascii=False)
                out.append(mm)
            except Exception:
                out.append(_strip_to_llm_wire_message(m))
            continue
        if tool_name == "search_engine":
            try:
                parsed = json.loads(raw_content)
                if isinstance(parsed, dict) and "results_by_query" in parsed:
                    parsed = {k: v for k, v in cast(Dict[str, Any], parsed).items() if k != "results_by_query"}
                mm = _strip_to_llm_wire_message(dict(m))
                mm["content"] = json.dumps(parsed, ensure_ascii=False)
                out.append(mm)
            except Exception:
                out.append(_strip_to_llm_wire_message(m))
            continue
        # show_visual：widget_code 只供前端 iframe 渲染，回喂模型毫无价值又极占上下文
        # （几十~200KB，且此后每轮都带）。换成 code_omitted 一行；widget_title 必须留——
        # 图卡回注的用户消息带【图卡·title】前缀，模型靠它对上是自己画的哪张卡。
        # 注：历史投影里的同类结果在 compress 读时软裁剪前就已剥过（那里 JSON 还完整），
        # 本分支覆盖的是**本 run 内新追加**、尚未经投影的那条原始结果。
        if tool_name == "show_visual":
            try:
                parsed = json.loads(raw_content)
                sanitized = strip_show_visual_widget_code(parsed)
                mm = _strip_to_llm_wire_message(dict(m))
                mm["content"] = json.dumps(sanitized, ensure_ascii=False)
                out.append(mm)
            except Exception:
                out.append(_strip_to_llm_wire_message(m))
            continue
        if tool_name in ("local_exec_command", "local_cursor_agent", "local_claude_agent", "local_codex_agent", "subagent_start", "subagent_continue"):
            try:
                parsed = json.loads(raw_content)
                if isinstance(parsed, dict):
                    sanitized = normalize_tool_result_terminal_fields(parsed, keep_sgr=True)
                    # 结构化 agent_blocks 体量大、仅供前端卡渲染与 subagent_get_session 回看；
                    # 主 agent 上下文只需 stdout 摘要——从 LLM-wire 剥掉（存储/前端仍保留全量）。
                    if isinstance(sanitized, dict):
                        sanitized = cast(Dict[str, Any], sanitized)
                        if isinstance(sanitized.get("agent_blocks"), list):
                            _n_ab = len(sanitized["agent_blocks"])
                            sanitized = {k: v for k, v in sanitized.items() if k != "agent_blocks"}
                            sanitized["agent_blocks_omitted"] = _n_ab
                    mm = _strip_to_llm_wire_message(dict(m))
                    mm["content"] = json.dumps(sanitized, ensure_ascii=False)
                    out.append(mm)
                else:
                    out.append(_strip_to_llm_wire_message(m))
            except Exception:
                out.append(_strip_to_llm_wire_message(m))
            continue
        out.append(_strip_to_llm_wire_message(m))
    return out
