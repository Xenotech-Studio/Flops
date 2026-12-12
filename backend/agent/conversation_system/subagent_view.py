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

    visible: list[dict[str, Any]] = []
    remaining = 4000
    truncated = len(messages) > 40

    def clip(value: str) -> str:
        nonlocal remaining, truncated
        clipped = value[:remaining]
        remaining -= len(clipped)
        truncated |= len(clipped) < len(value)
        return clipped

    for raw in messages[:40]:
        message = decrypt(raw)
        item = {field: message[field] for field in ("role", "_msg_id", "run_id", "tool_call_id")
                if message.get(field) is not None}
        item["content"] = clip(_extract_text_from_message_content(message.get("content")))
        tool_calls = _tool_calls(message)
        if tool_calls:
            calls: list[dict[str, str]] = []
            for call, function in tool_calls[:20]:
                args = function.get("arguments")
                calls.append({"id": str(call.get("id") or "")[:256], "name": clip(str(function.get("name") or "")),
                              "arguments": clip(args if isinstance(args, str) else json.dumps(args, ensure_ascii=False))})
            item["tool_calls"] = calls
            truncated |= len(tool_calls) > len(calls)
        visible.append(item)
    return {**record, "messages": visible, "truncated": truncated}
