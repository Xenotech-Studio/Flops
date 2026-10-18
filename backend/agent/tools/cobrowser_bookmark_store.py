"""User-scoped cobrowser bookmarks stored as one Redis JSON document.

Bookmarks deliberately live outside conversation/window metadata.  The server is
the source of truth; desktop clients may keep a replaceable local cache.
"""
from __future__ import annotations

import json
import time
import uuid
from urllib.parse import urlsplit
from typing import Any, Dict, List, Optional, cast

MAX_BOOKMARKS = 1000
MAX_URL = 4096
MAX_TITLE = 512
MAX_FOLDER = 256


def _icon_url(value: Any) -> str:
    if not isinstance(value, str) or len(value) > MAX_URL or any(ord(c) < 32 for c in value):
        return ""
    try:
        parsed = urlsplit(value)
        if parsed.scheme in ("http", "https") and parsed.hostname and not parsed.username and not parsed.password:
            return value
    except ValueError:
        pass
    return ""


def _key(user_id: str) -> str:
    return f"cobrowser:bookmarks:{user_id}"


def _text(value: Any, limit: int) -> str:
    if isinstance(value, (bytes, bytearray)):
        try:
            value = value.decode("utf-8")
        except Exception:  # noqa: BLE001
            return ""
    return str(value or "").strip()[:limit]


def _load(raw: Any) -> List[Dict[str, Any]]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(value, list):
        return []
    out: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_urls: set[str] = set()
    for item in cast(List[Any], value):
        if not isinstance(item, dict):
            continue
        record = cast(Dict[str, Any], item)
        bid = _text(record.get("id"), 80)
        url = _text(record.get("url"), MAX_URL)
        if not bid or not url or bid in seen_ids or url in seen_urls:
            continue
        seen_ids.add(bid)
        seen_urls.add(url)
        out.append({
            "id": bid,
            "url": url,
            "title": _text(record.get("title"), MAX_TITLE) or url,
            "createdAt": int(cast(Any, record.get("createdAt")) or 0),
            "updatedAt": int(cast(Any, record.get("updatedAt")) or 0),
            "folder": _text(record.get("folder"), MAX_FOLDER) or None,
            "iconUrl": _icon_url(record.get("iconUrl")),
        })
    return sorted(out, key=lambda x: (-int(x["updatedAt"]), x["id"]))[:MAX_BOOKMARKS]


def list_bookmarks(redis_client: Any, user_id: str) -> List[Dict[str, Any]]:
    return _load(redis_client.get(_key(user_id)))


def upsert_bookmark(
    redis_client: Any,
    user_id: str,
    *,
    url: str,
    title: str = "",
    folder: Optional[str] = None,
    icon_url: Optional[str] = None,
    bookmark_id: str = "",
) -> Dict[str, Any]:
    """Create/update a bookmark; URL uniqueness wins over a supplied id."""
    clean_url = _text(url, MAX_URL)
    if not clean_url:
        raise ValueError("url is required")
    now = int(time.time() * 1000)
    key = _key(user_id)
    # Retry optimistic transactions. A client without WATCH (unit fakes) still
    # exercises the same mutation path.
    for _attempt in range(5):
        pipe = redis_client.pipeline()
        try:
            if hasattr(pipe, "watch"):
                pipe.watch(key)
            items = _load(pipe.get(key))
            existing = next((x for x in items if x["url"] == clean_url), None)
            if existing is None and bookmark_id:
                existing = next((x for x in items if x["id"] == bookmark_id), None)
            if existing is None:
                if len(items) >= MAX_BOOKMARKS:
                    raise ValueError(f"bookmark limit reached ({MAX_BOOKMARKS})")
                existing = {
                    "id": f"bm-{uuid.uuid4().hex}",
                    "url": clean_url,
                    "title": _text(title, MAX_TITLE) or clean_url,
                    "createdAt": now,
                    "updatedAt": now,
                    "folder": _text(folder, MAX_FOLDER) or None,
                    "iconUrl": _icon_url(icon_url),
                }
                items.append(existing)
            else:
                if existing["url"] != clean_url:
                    existing["iconUrl"] = ""
                existing["url"] = clean_url
                existing["title"] = _text(title, MAX_TITLE) or clean_url
                if folder is not None:
                    existing["folder"] = _text(folder, MAX_FOLDER) or None
                if icon_url is not None:
                    existing["iconUrl"] = _icon_url(icon_url)
                existing["updatedAt"] = now
            items = sorted(items, key=lambda x: (-int(x["updatedAt"]), x["id"]))
            if hasattr(pipe, "multi"):
                pipe.multi()
            pipe.set(key, json.dumps(items, ensure_ascii=False, separators=(",", ":")))
            pipe.execute()
            return dict(existing)
        except ValueError:
            raise
        except Exception as exc:  # Redis WatchError is intentionally optional here.
            if exc.__class__.__name__ != "WatchError" or _attempt == 4:
                raise
        finally:
            if hasattr(pipe, "reset"):
                pipe.reset()
    raise RuntimeError("bookmark update conflict")


def delete_bookmark(redis_client: Any, user_id: str, bookmark_id: str) -> bool:
    bid = _text(bookmark_id, 80)
    if not bid:
        return False
    key = _key(user_id)
    for _attempt in range(5):
        pipe = redis_client.pipeline()
        try:
            if hasattr(pipe, "watch"):
                pipe.watch(key)
            items = _load(pipe.get(key))
            kept = [x for x in items if x["id"] != bid]
            if len(kept) == len(items):
                return False
            if hasattr(pipe, "multi"):
                pipe.multi()
            pipe.set(key, json.dumps(kept, ensure_ascii=False, separators=(",", ":")))
            pipe.execute()
            return True
        except Exception as exc:
            if exc.__class__.__name__ != "WatchError" or _attempt == 4:
                raise
        finally:
            if hasattr(pipe, "reset"):
                pipe.reset()
    raise RuntimeError("bookmark delete conflict")
