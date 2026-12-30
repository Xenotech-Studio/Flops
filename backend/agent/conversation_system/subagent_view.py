"""Arguments and bounded projections for ordinary Flops subagent reads."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, cast

from .message_normalize import _extract_text_from_message_content  # pyright: ignore[reportPrivateUsage]  # Shared message text projection.


class ViewArgumentError(ValueError):
    def __init__(self, fields: list[str], hint: str, *, ref: bool = False) -> None:
        super().__init__(hint)
        self.fields = fields
        self.hint = hint
        self.status = "invalid_ref" if ref else "invalid_arguments"


def parse_anchor(arguments: dict[str, Any]) -> tuple[str, str] | None:
    present = [field for field in ("msg_id", "run_id") if field in arguments]
    anchors: list[tuple[str, str]] = []
    for field in present:
        value = arguments[field]
        if isinstance(value, str) and not value.strip():
            continue
        if (not isinstance(value, str) or value == "/" or len(value) > 256
                or any(char.isspace() for char in value)):
            raise ViewArgumentError(
                [field], f"{field} 须为真实 ID。请从原引用或完成通知复制，省略另一锚，勿用 / 或其他占位值。",
                ref=True,
            )
        anchors.append((field, value))
    if len(anchors) > 1:
        raise ViewArgumentError(
            present, "只保留原读取意图对应的锚：用户消息用 msg_id，已完成工作用 run_id。",
            ref=True,
        )
    if present and not anchors:
        # Strict/schema-filling callers populate both unused string anchor fields with "".
        # Single-anchor empty values or whitespace placeholders remain invalid_ref so exact
        # reads never silently expand to whole-conversation scope.
        if present == ["msg_id", "run_id"] and arguments["msg_id"] == "" and arguments["run_id"] == "":
            return None
        raise ViewArgumentError(
            present,
            "请从原引用复制一个真实 ID；若是普通整对话读取，请省略 msg_id 与 run_id。"
            "精确读取缺少锚时无法继续，勿改读整段对话。",
            ref=True,
        )
    return anchors[0] if anchors else None


@dataclass(frozen=True)
class ConversationView:
    mode: str
    offset: int = 0
    limit: int = 30
    tail: int = 0
    keyword: str = ""
    context: int = 0

    def render(
        self, messages: list[dict[str, Any]], decrypt: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        rounds: list[list[dict[str, Any]]] = []
        for message in messages:
            if message.get("isMeta") or message.get("is_meta"):
                continue
            if not rounds or message.get("role") == "user":
                rounds.append([])
            rounds[-1].append(message)

        total = len(rounds)
        matches: dict[int, str] = {}
        indices = list(range(total))
        effective_decrypt = decrypt
        if self.mode == "grep":
            decrypted_cache: dict[int, dict[str, Any]] = {}

            def _memo_decrypt(msg: dict[str, Any]) -> dict[str, Any]:
                key = id(msg)
                cached = decrypted_cache.get(key)
                if cached is not None:
                    return cached
                plain = decrypt(msg)
                decrypted_cache[key] = plain
                return plain

            effective_decrypt = _memo_decrypt
            keyword = self.keyword.casefold()
            for index, group in enumerate(rounds):
                for message in group:
                    match = _match_preview(effective_decrypt(message), keyword)
                    if match is not None:
                        matches[index] = match
                        break
            indices = sorted({neighbor for index in matches
                              for neighbor in range(max(0, index - self.context),
                                                    min(total, index + self.context + 1))})

        if self.tail:
            start = max(0, total - self.tail)
            page = indices[start:]
        else:
            start = min(self.offset, len(indices))
            page = indices[start:start + self.limit]
        end = start + len(page)
        blocks = [_format_round(index, rounds[index], effective_decrypt, outline=self.mode == "outline") for index in page]
        if self.mode == "grep":
            for index, block in zip(page, blocks):
                block["matched"] = index in matches
                if index in matches:
                    block["match_preview"] = matches[index]
        has_more = end < len(indices)
        has_older = start > 0
        result: dict[str, Any] = {
            "mode": self.mode, "total_blocks": total, "message_count": sum(map(len, rounds)),
            "offset": start, "end_offset": end, "returned": len(page), "has_more": has_more, "has_older": has_older,
            "next_offset": end if has_more else None,
            "truncated": has_older or has_more or any(block.get("truncated") for block in blocks),
            "outline" if self.mode == "outline" else "blocks": blocks,
        }
        if self.mode == "grep":
            result.update(matched=len(matches), total_selected=len(indices))
        return result


def parse_view(arguments: dict[str, Any]) -> ConversationView | None:
    mode = arguments.get("mode")
    if "mode" not in arguments or mode == "":
        # Some older callers fill unused fields with zero/empty placeholders.
        _reject_unused(arguments, ("offset", "tail", "keyword", "context"), "省略 mode 时只支持 limit，读取对话尾部消息。")
        return None
    if mode not in ("outline", "range", "grep", "full"):
        raise ViewArgumentError(["mode"], "请选择 outline、range、grep 或 full；省略 mode 可读取旧式尾部消息。")

    if mode == "full":
        _reject_unused(arguments, ("offset", "limit", "tail", "keyword", "context"), "full 无分页参数；需要分段请用 range。")
        return ConversationView("full")
    if mode != "grep":
        _reject_unused(arguments, ("keyword", "context"), "keyword/context 仅用于 grep。")
    if mode != "range":
        _reject_unused(arguments, ("tail",), "tail 仅用于 range。")

    limit = _integer(arguments, "limit", 30, 1, 100 if mode == "outline" else 30)
    offset = _integer(arguments, "offset", 0, 0)
    tail = _integer(arguments, "tail", 0, 0, 30) if mode == "range" else 0
    conflicting = [field for field in ("offset", "limit") if field in arguments]
    if tail and conflicting:
        raise ViewArgumentError(["tail", *conflicting], "range 请只传 tail，或只传 offset/limit。")
    if mode == "grep":
        keyword = arguments.get("keyword")
        if not isinstance(keyword, str) or not keyword.strip() or len(keyword) > 256:
            raise ViewArgumentError(["keyword"], "grep 需要 1–256 字符的搜索词。")
        context = _integer(arguments, "context", 0, 0, 10)
        return ConversationView("grep", offset, limit, keyword=keyword.strip(), context=context)
    return ConversationView(mode, offset, limit, tail)


def _reject_unused(arguments: dict[str, Any], fields: tuple[str, ...], hint: str) -> None:
    used: list[str] = []
    for field in fields:
        if field not in arguments:
            continue
        value = arguments[field]
        if (field == "keyword" and value == "") or (field != "keyword" and type(value) is int and value == 0):
            continue
        used.append(field)
    if used:
        raise ViewArgumentError(used, hint)


def _integer(arguments: dict[str, Any], field: str, default: int, minimum: int, maximum: int | None = None) -> int:
    value = arguments.get(field, default)
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        bounds = f"{minimum}–{maximum}" if maximum is not None else f"至少 {minimum} 的"
        raise ViewArgumentError([field], f"{field} 须为{bounds}整数。")
    return value


def _tool_calls(message: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    raw = message.get("tool_calls")
    calls: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for call in cast(list[Any], raw) if isinstance(raw, list) else []:
        if isinstance(call, dict) and isinstance(function := cast(dict[str, Any], call).get("function"), dict):
            calls.append((cast(dict[str, Any], call), cast(dict[str, Any], function)))
    return calls


def _match_preview(message: dict[str, Any], keyword: str) -> str | None:
    parts = [_extract_text_from_message_content(message.get("content"))]
    for _, function in _tool_calls(message):
        parts.append(str(function.get("name") or ""))
        args = function.get("arguments")
        if args is not None:
            parts.append(args if isinstance(args, str) else json.dumps(args, ensure_ascii=False))
    for part in parts:
        folded = part.casefold()
        matched_at = folded.find(keyword)
        if matched_at >= 0:
            # Locate the original casing even when casefold expands a character.
            if len(folded) != len(part):
                consumed = 0
                for index, char in enumerate(part):
                    consumed += len(char.casefold())
                    if consumed > matched_at:
                        matched_at = index
                        break
            start = max(0, matched_at - 48)
            return " ".join(part[start:matched_at + len(keyword) + 48].split())
    return None


_ROUND_CHAR_BUDGET = 4000
_FINAL_REPLY_PRIORITY_BUDGET = 1500
_USER_PROMPT_FLOOR_BUDGET = 400
_MAX_ROUND_MESSAGES = 40
_TRUNCATED_PLACEHOLDER = "[已截断]"


def _allocate_waterfill(demands: list[int], budget: int) -> list[int]:
    """Max-min fair integer allocation of ``budget`` across ``demands``."""
    alloc = [0] * len(demands)
    if budget <= 0 or not demands:
        return alloc
    active = [i for i, d in enumerate(demands) if d > 0]
    rem = budget
    while active and rem > 0:
        share = rem // len(active)
        if share == 0:
            for i in active:
                if rem <= 0:
                    break
                alloc[i] += 1
                rem -= 1
            break
        next_active: list[int] = []
        progressed = False
        for i in active:
            need = demands[i] - alloc[i]
            give = min(need, share)
            alloc[i] += give
            rem -= give
            progressed = progressed or give > 0
            if alloc[i] < demands[i]:
                next_active.append(i)
        if not progressed:
            break
        active = next_active
    return alloc


def _format_round(
    index: int, messages: list[dict[str, Any]], decrypt: Callable[[dict[str, Any]], dict[str, Any]], *, outline: bool,
) -> dict[str, Any]:
    record: dict[str, Any] = {"index": index, "message_count": len(messages)}
    if outline:
        first = decrypt(messages[0])
        preview = " ".join(_extract_text_from_message_content(first.get("content")).split())
        record["preview"] = preview[:160]
        if len(preview) > 160:
            record["preview_truncated"] = True
        record["first_role"] = first.get("role")
        run_ids = dict.fromkeys(run_id for message in messages if message.get("role") == "assistant"
                                and isinstance(run_id := message.get("run_id"), str) and 0 < len(run_id) <= 256)
        record["run_ids"] = list(run_ids)[:8]
        if len(run_ids) > 8:
            record["run_ids_truncated"] = True
        record["assistant_messages"] = sum(message.get("role") == "assistant" for message in messages)
        record["tool_results"] = sum(message.get("role") == "tool" for message in messages)
        return record

    truncated = len(messages) > _MAX_ROUND_MESSAGES
    omitted_messages = max(0, len(messages) - _MAX_ROUND_MESSAGES)
    if len(messages) > _MAX_ROUND_MESSAGES:
        # Preserve the tail assistant reply even when a round exceeds 40 messages.
        tail_assistant_idx: int | None = None
        for idx in range(len(messages) - 1, _MAX_ROUND_MESSAGES - 1, -1):
            if messages[idx].get("role") == "assistant":
                tail_assistant_idx = idx
                break
        if tail_assistant_idx is not None:
            selected_raw = [*messages[:_MAX_ROUND_MESSAGES - 1], messages[tail_assistant_idx]]
        else:
            selected_raw = list(messages[:_MAX_ROUND_MESSAGES])
    else:
        selected_raw = list(messages)

    decrypted: list[dict[str, Any]] = [decrypt(raw) for raw in selected_raw]
    contents: list[str] = [_extract_text_from_message_content(m.get("content")) for m in decrypted]
    extracted_calls: list[list[tuple[str, str, str]]] = []
    calls_truncated_flags: list[bool] = []
    for m in decrypted:
        raw_tcs = _tool_calls(m)
        calls_truncated_flags.append(len(raw_tcs) > 20)
        truncated |= len(raw_tcs) > 20
        parsed_tcs: list[tuple[str, str, str]] = []
        for call, function in raw_tcs[:20]:
            args = function.get("arguments")
            args_str = args if isinstance(args, str) else ("" if args is None else json.dumps(args, ensure_ascii=False))
            parsed_tcs.append((
                str(call.get("id") or "")[:256],
                str(function.get("name") or "")[:256],
                args_str,
            ))
        extracted_calls.append(parsed_tcs)

    # Identify priority slots: final non-empty assistant reply and leading user message.
    final_reply_idx: int | None = None
    for idx in range(len(decrypted) - 1, -1, -1):
        if decrypted[idx].get("role") == "assistant" and contents[idx]:
            final_reply_idx = idx
            break
    first_user_idx: int | None = 0 if (decrypted and decrypted[0].get("role") == "user" and contents[0]) else None

    # Build flat list of text slots: ("content", msg_idx) or ("arg", msg_idx, call_idx).
    # Structural identifiers (tool_calls[].id, tool_calls[].name) are NEVER budgeted/clipped.
    slot_keys: list[tuple[str, int, int]] = []
    slot_lengths: list[int] = []
    for msg_idx, text in enumerate(contents):
        slot_keys.append(("content", msg_idx, -1))
        slot_lengths.append(len(text))
        for call_idx, (_, _, args_str) in enumerate(extracted_calls[msg_idx]):
            slot_keys.append(("arg", msg_idx, call_idx))
            slot_lengths.append(len(args_str))

    slot_index = {key: i for i, key in enumerate(slot_keys)}
    budgets = [0] * len(slot_keys)
    remaining = _ROUND_CHAR_BUDGET

    # 1) Guarantee priority budget for the final assistant reply.
    if final_reply_idx is not None:
        fi = slot_index[("content", final_reply_idx, -1)]
        give = min(slot_lengths[fi], _FINAL_REPLY_PRIORITY_BUDGET, remaining)
        budgets[fi] = give
        remaining -= give

    # 2) Guarantee floor for the opening user message.
    if first_user_idx is not None and first_user_idx != final_reply_idx:
        ui = slot_index[("content", first_user_idx, -1)]
        give = min(slot_lengths[ui], _USER_PROMPT_FLOOR_BUDGET, remaining)
        budgets[ui] = give
        remaining -= give

    # 3) Max-min fair allocation across all remaining unsatisfied text slots.
    #    Short tool arguments and tool results stay intact while oversized tool outputs
    #    absorb truncation without starving subsequent messages or the final reply.
    unmet = [max(0, length - budgets[i]) for i, length in enumerate(slot_lengths)]
    extra = _allocate_waterfill(unmet, remaining)
    for i, inc in enumerate(extra):
        budgets[i] += inc

    def _clip_with_budget(text: str, limit: int) -> tuple[str, bool]:
        nonlocal truncated
        if not text:
            return "", False
        if len(text) <= limit:
            return text, False
        truncated = True
        if limit <= 0:
            return _TRUNCATED_PLACEHOLDER, True
        return text[:limit], True

    visible: list[dict[str, Any]] = []
    for msg_idx, message in enumerate(decrypted):
        item: dict[str, Any] = {
            field: message[field]
            for field in ("role", "_msg_id", "run_id", "tool_call_id")
            if message.get(field) is not None
        }
        ci = slot_index[("content", msg_idx, -1)]
        clipped_content, was_content_cut = _clip_with_budget(contents[msg_idx], budgets[ci])
        item["content"] = clipped_content
        if was_content_cut:
            item["content_truncated"] = True
            item["content_chars"] = len(contents[msg_idx])
        parsed_tcs = extracted_calls[msg_idx]
        if parsed_tcs:
            calls: list[dict[str, Any]] = []
            for call_idx, (cid, cname, args_str) in enumerate(parsed_tcs):
                ai = slot_index[("arg", msg_idx, call_idx)]
                clipped_args, was_args_cut = _clip_with_budget(args_str, budgets[ai])
                call_item: dict[str, Any] = {
                    "id": cid,
                    "name": cname,
                    "arguments": clipped_args,
                }
                if was_args_cut:
                    call_item["arguments_truncated"] = True
                    call_item["arguments_chars"] = len(args_str)
                calls.append(call_item)
            item["tool_calls"] = calls
            if calls_truncated_flags[msg_idx]:
                item["tool_calls_truncated"] = True
        visible.append(item)

    result: dict[str, Any] = {**record, "messages": visible, "truncated": truncated}
    if omitted_messages > 0:
        result["omitted_messages"] = omitted_messages
    return result
