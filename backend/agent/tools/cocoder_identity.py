"""Cocoder device/value codec; wire-compatible with cocoder-ui-core/cocoderIdentity.js.

Only device components are escaped. Paths and Windows drive letters are opaque.
Legacy shared keys use <raw>@shared:<owner>:<value>; legacy owner IDs have no colon.
"""
from __future__ import annotations

import re
from typing import Any, Dict, cast
from urllib.parse import quote, unquote

_PREFIX = "~cc1~"


def encode_identity(device_id: str, value: str) -> str:
    device_id = device_id.strip()
    safe = bool(re.fullmatch(r"[A-Za-z0-9_.@-]+", device_id)) and not device_id.endswith("@shared") and device_id not in ("git", "lens", "lensp", "term", "pref", "performance")
    encoded = device_id if safe else _PREFIX + quote(device_id, safe="~()*!.'-")
    return f"{encoded}:{value}"


def decode_identity(value: str) -> tuple[str, str]:
    i = value.find(":")
    if i < 0:
        return "", value
    if value.startswith(_PREFIX):
        encoded = value[len(_PREFIX):i]
        if re.search(r"%(?![0-9a-fA-F]{2})", encoded):
            return "", ""
        try:
            return unquote(encoded, errors="strict"), value[i + 1:]
        except UnicodeDecodeError:
            return "", ""
    if value[:i].endswith("@shared"):
        i = value.find(":", i + 1)
        if i < 0:
            return "", ""
    return value[:i], value[i + 1:]


def normalize_key(value: str) -> str:
    if ":" not in value or value.startswith("pref:"):
        return value
    prefix = next((p for p in ("git:", "lens:", "lensp:", "term:", "performance:") if value.startswith(p)), "")
    device, path = decode_identity(value[len(prefix):])
    return prefix + encode_identity(device, path) if device else value


def normalize_slot(slot: Dict[str, Any]) -> Dict[str, Any]:
    result = dict(slot)
    for field in ("project_ids", "open_files"):
        raw = slot.get(field)
        if isinstance(raw, list):
            result[field] = list(dict.fromkeys(normalize_key(str(v)) for v in cast(list[Any], raw)))
    for field in ("active_project_id", "active_file", "preview_file", "active_term"):
        raw = slot.get(field)
        if isinstance(raw, str):
            result[field] = normalize_key(raw)
    expanded = slot.get("expanded_keys")
    if isinstance(expanded, list):
        keys: list[str] = []
        for raw in cast(list[Any], expanded):
            key = str(raw)
            device, sep, path = key.partition("\0")
            if sep and device.endswith("@shared"):
                repaired, value = decode_identity(device + ":" + path)
                if repaired:
                    key = repaired + "\0" + value
            if key not in keys:
                keys.append(key)
        result["expanded_keys"] = keys
    return result
