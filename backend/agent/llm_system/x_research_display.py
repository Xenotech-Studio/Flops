"""Allowlisted X hosted-tool display data; never a native-history serializer."""
from __future__ import annotations

import json
import math
import re
from typing import Any, cast
from urllib.parse import parse_qsl, urlsplit

HOSTED_NAMES = frozenset({"x_keyword_search", "x_semantic_search", "x_user_search", "x_thread_fetch", "view_image", "view_x_video"})
_TEXT_ARGS = ("query", "search_query", "mode", "username", "handle", "from_date", "to_date", "post_id", "thread_id")
_LIST_ARGS = ("usernames", "exclude_usernames", "allowed_x_handles", "excluded_x_handles")
_URL_ARGS = ("url", "thread_url", "image_url", "video_url")
_COUNTS = ("result_count", "post_count", "user_count", "x_posts_fetched", "x_users_fetched")
_SECRET = re.compile(r"(?:\bBearer\s+\S+|\b(?:xai-|sk-)[A-Za-z0-9_-]{16,}|-----BEGIN [^-]*PRIVATE KEY-----)", re.I)
_TERMINAL = frozenset({"completed", "done", "failed", "incomplete", "cancelled"})


def mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and not _SECRET.search(value) else None


def safe_url(value: Any) -> str | None:
    text = _text(value)
    if not text:
        return None
    try:
        url = urlsplit(text)
        if (url.scheme not in ("http", "https") or not url.netloc or url.username or url.password
                or any(re.search(r"token|secret|password|api[_-]?key|authorization|signature", k, re.I) for k, _ in parse_qsl(url.query))):
            return None
        return text
    except ValueError:
        return None


def safe_arguments(value: Any) -> dict[str, Any]:
    raw = mapping(value)
    result: dict[str, Any] = {}
    for key in _TEXT_ARGS:
        v = raw.get(key)
        if key in ("post_id", "thread_id") and isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            v = str(v)  # Preserve provider IDs beyond JavaScript's integer precision.
        if _text(v) is not None:
            result[key] = v
    for key in _LIST_ARGS:
        values = raw.get(key)
        if isinstance(values, list):
            result[key] = [v for v in cast(list[Any], values) if _text(v) is not None]
    for key in _URL_ARGS:
        url = safe_url(raw.get(key))
        if url:
            result[key] = url
    for key in ("limit", "count", "min_score_threshold"):
        v = raw.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0:
            result[key] = v
    for key in ("enable_image_understanding", "enable_video_understanding"):
        if isinstance(raw.get(key), bool):
            result[key] = raw[key]
    return result


def safe_result(value: Any) -> dict[str, Any]:
    raw = mapping(value)
    result: dict[str, Any] = {}
    for key in _COUNTS:
        v = raw.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            result[key] = v
    for key in ("status", "summary"):
        v = _text(raw.get(key))
        if v is not None:
            result[key] = v
    return result


def safe_sources(value: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for raw in cast(list[Any], value) if isinstance(value, list) else []:
        row = mapping(raw)
        url = safe_url(row.get("url"))
        if url:
            source: dict[str, Any] = {"url": url, "title": _text(row.get("title")) or url}
            for key in ("start_index", "end_index"):
                if key in row and (row[key] is None or isinstance(row[key], int) and not isinstance(row[key], bool)):
                    source[key] = row[key]
            result.append(source)
    return result


def tool_details(item: dict[str, Any]) -> dict[str, Any]:
    """Native input/arguments are JSON objects; malformed/opaque input stays hidden."""
    action = mapping(item.get("action"))
    args = {**safe_arguments(action), **safe_arguments(item.get("arguments")), **safe_arguments(item.get("input"))}
    result: dict[str, Any] = {}
    if args:
        result["arguments"] = args
        if isinstance(args.get("query"), str):
            result["query"] = args["query"]  # Existing clients' compact display.
    # These are per-item facts only. Never use the response's aggregate usage/citations.
    output = {**safe_result(action), **safe_result(item.get("result")), **safe_result(item.get("output"))}
    if output:
        result["result"] = output
    return result


def safe_event(raw: dict[str, Any]) -> dict[str, Any]:
    event = raw.get("event")
    if event not in ("hosted_tool", "citations"):
        return {}
    result: dict[str, Any] = {"event": event}
    for key in ("id", "item_id", "call_id", "name", "status", "provider", "query"):
        v = _text(raw.get(key))
        if v is not None:
            result[key] = v
    kind = raw.get("provider_type") or raw.get("type")
    if _text(kind) is not None and kind != "provider_activity":
        result["type"] = kind
    index = raw.get("output_index")
    if isinstance(index, int) and not isinstance(index, bool) and index >= 0:
        result["output_index"] = index
    for key, sanitize in (("arguments", safe_arguments), ("result", safe_result)):
        projected = sanitize(raw.get(key))
        if projected:
            result[key] = projected
    for key in ("sources", "citations"):
        sources = safe_sources(raw.get(key))
        if sources:
            result[key] = sources
    return result


def merge_display(values: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per supplied tool identity; indices also bridge legacy status IDs."""
    records: list[dict[str, Any]] = []
    identities: dict[str, int] = {}
    for raw in values:
        row = safe_event(raw)
        if not row:
            continue
        prefix = str(row["event"]) + ":"
        aliases = [prefix + "id:" + str(row[k]) for k in ("id", "item_id", "call_id") if row.get(k)]
        if "output_index" in row:
            aliases += [prefix + "index:" + str(row["output_index"]), prefix + "id:" + str(row["output_index"])]
        matches = sorted({identities[k] for k in aliases if k in identities})
        index = matches[0] if matches else len(records)
        for alias in aliases:
            identities[alias] = index
        if index == len(records):
            records.append(row)
            continue
        merged: dict[str, Any] = {}
        for addition in [*(records[n] for n in matches), row]:
            previous = merged
            merged = {**previous, **addition}
            for key in ("arguments", "result"):
                if key in previous or key in addition:
                    merged[key] = {**mapping(previous.get(key)), **mapping(addition.get(key))}
            if previous.get("status") in _TERMINAL and addition.get("status") not in _TERMINAL:
                merged["status"] = previous["status"]
        # A later item can establish that an earlier item_id and call_id are aliases.
        for alias, target in list(identities.items()):
            if target in matches:
                identities[alias] = index
        for other in matches[1:]:
            records[other] = {}
        records[index] = merged
    return [row for row in records if row]
