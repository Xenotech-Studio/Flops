"""Business logic, validation, safe proxy address parsing, and share-token handling.

Invariants enforced here:
  - ``owner_user_id`` is ALWAYS derived from auth and cannot be changed.
  - Runtime mode (``auto`` / ``direct`` / ``proxy``) is NEVER stored in a scheme.
  - Proxy credentials (username/password) and account tokens are NEVER stored in a scheme.
  - Proxy addresses are strictly validated syntactically within existing safe parsing
    capabilities (``http`` / ``socks5``, valid host/IP, port 1..65535); the server NEVER
    dials, DNS-resolves, or probes proxy addresses.
  - Sources are referenced by stable ``id``; renaming a source never breaks rules/default.
  - New scheme templates default to a source named ``proxy`` at ``http://127.0.0.1:7890``
    and ``default_route`` pointing to that source's ID.
  - Share tokens are high-entropy, hashed with SHA-256 before DB persistence, and returned
    in plaintext ONLY once upon creation.
"""
from __future__ import annotations

import hashlib
import ipaddress
import re
import secrets
import uuid
from typing import Any, Dict, List, Optional, Tuple, cast
from urllib.parse import urlsplit

from . import data

MAX_PREFERENCES_PER_USER = 50
MAX_SOURCES_PER_PREFERENCE = 32
MAX_RULES_PER_PREFERENCE = 500
MAX_ACTIVE_TOKENS_PER_PREFERENCE = 32
MAX_NAME_LEN = 80
MAX_SOURCE_NAME_LEN = 64
MAX_LABEL_LEN = 80
MAX_PATTERN_LEN = 512

ALLOWED_PROTOCOLS = frozenset({"http", "socks5"})
ALLOWED_RULE_TYPES = frozenset({"host", "url", "regex", "hostRegex", "keyword"})
FORBIDDEN_SCHEME_KEYS = frozenset({"mode", "runtime_mode", "runtimeMode"})
FORBIDDEN_SOURCE_KEYS = frozenset({"auth", "username", "password", "user", "pass", "credentials", "token", "access_token"})

_SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_HOSTNAME_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")

SHARED_LIVE_NOTICE = "共享方案为实时只读方案：不能修改原方案或再次转授；方案所有者后续更新会影响已激活用户。"


class ProxyPreferenceError(ValueError):
    """Domain error with an HTTP status code."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def hash_share_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_share_token() -> str:
    return f"fpxt_{secrets.token_urlsafe(32)}"


def _reject_control_chars(value: str, field: str) -> None:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ProxyPreferenceError(422, f"{field} contains invalid control characters")


def _validate_host(raw_host: str) -> Tuple[str, bool]:
    """Validate hostname / IPv4 / IPv6 without DNS lookup. Returns (canonical_host, is_ipv6)."""
    host = raw_host.strip()
    if not host or len(host) > 200:
        raise ProxyPreferenceError(422, "Proxy host is required and must be <= 200 characters")
    _reject_control_chars(host, "host")
    if any(ch in host for ch in " \t\r\n;,'\"\\/@?#*"):
        raise ProxyPreferenceError(422, "Proxy host contains disallowed characters")

    # Strip optional brackets for IPv6 literals.
    unbracketed = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        ip = ipaddress.ip_address(unbracketed)
        return str(ip), ip.version == 6
    except ValueError:
        pass

    if host.startswith("[") or host.endswith("]") or ":" in host:
        raise ProxyPreferenceError(422, "Invalid IPv6 proxy host")

    lowered = host.lower()
    if lowered.startswith(".") or lowered.endswith(".") or ".." in lowered:
        raise ProxyPreferenceError(422, "Invalid proxy hostname")
    labels = lowered.split(".")
    if not all(_HOSTNAME_LABEL_RE.match(label) for label in labels):
        raise ProxyPreferenceError(422, "Invalid proxy hostname")
    return lowered, False


def _validate_port(raw_port: Any) -> int:
    if isinstance(raw_port, bool):
        raise ProxyPreferenceError(422, "Proxy port must be an integer between 1 and 65535")
    try:
        port = int(raw_port)
    except (TypeError, ValueError) as exc:
        raise ProxyPreferenceError(422, "Proxy port must be an integer between 1 and 65535") from exc
    if port < 1 or port > 65535:
        raise ProxyPreferenceError(422, "Proxy port must be between 1 and 65535")
    return port


def parse_safe_proxy_address(raw_address: str) -> Tuple[str, str, int, str]:
    """Parse ``http://host:port`` or ``socks5://host:port`` strictly without credentials or probing."""
    addr = str(raw_address or "").strip()
    if not addr or len(addr) > 256:
        raise ProxyPreferenceError(422, "Proxy address is required and must be <= 256 characters")
    _reject_control_chars(addr, "address")
    if any(ch.isspace() for ch in addr):
        raise ProxyPreferenceError(422, "Proxy address must not contain whitespace")
    try:
        parsed = urlsplit(addr)
    except ValueError as exc:
        raise ProxyPreferenceError(422, "Malformed proxy address") from exc
    protocol = (parsed.scheme or "").lower()
    if protocol not in ALLOWED_PROTOCOLS:
        raise ProxyPreferenceError(422, "Only http:// and socks5:// proxy addresses are supported")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ProxyPreferenceError(422, "Proxy credentials cannot be stored in online schemes")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ProxyPreferenceError(422, "Proxy address must not contain path, query, or fragment")
    if not parsed.hostname:
        raise ProxyPreferenceError(422, "Proxy address is missing host")
    try:
        raw_port = parsed.port
    except ValueError as exc:
        raise ProxyPreferenceError(422, "Invalid proxy port") from exc
    if raw_port is None:
        raise ProxyPreferenceError(422, "Proxy address must specify an explicit port")
    host, is_ipv6 = _validate_host(parsed.hostname)
    port = _validate_port(raw_port)
    canonical = f"{protocol}://[{host}]:{port}" if is_ipv6 else f"{protocol}://{host}:{port}"
    return protocol, host, port, canonical


def normalize_source(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise ProxyPreferenceError(422, "Each proxy source must be an object")
    src = cast(Dict[str, Any], raw)
    for forbidden in FORBIDDEN_SOURCE_KEYS:
        if forbidden in src and src[forbidden] not in (None, "", {}):
            raise ProxyPreferenceError(422, "Proxy credentials cannot be stored in online schemes")

    raw_id = str(src.get("id") or "").strip()
    if not raw_id:
        source_id = f"src_{uuid.uuid4().hex[:12]}"
    else:
        if raw_id.lower() == "direct" or not _SOURCE_ID_RE.match(raw_id):
            raise ProxyPreferenceError(422, "Invalid proxy source id")
        source_id = raw_id

    name = str(src.get("name") or "").strip()
    if not name or len(name) > MAX_SOURCE_NAME_LEN:
        raise ProxyPreferenceError(422, f"Proxy source name must be 1..{MAX_SOURCE_NAME_LEN} characters")
    _reject_control_chars(name, "source name")

    address_raw = src.get("address")
    if address_raw is not None and str(address_raw).strip():
        protocol, host, port, canonical = parse_safe_proxy_address(str(address_raw))
    else:
        protocol = str(src.get("protocol") or "").strip().lower()
        if protocol not in ALLOWED_PROTOCOLS:
            raise ProxyPreferenceError(422, "Only http and socks5 proxy protocols are supported")
        host, is_ipv6 = _validate_host(str(src.get("host") or ""))
        port = _validate_port(src.get("port"))
        canonical = f"{protocol}://[{host}]:{port}" if is_ipv6 else f"{protocol}://{host}:{port}"

    return {
        "id": source_id,
        "name": name,
        "protocol": protocol,
        "host": host,
        "port": port,
        "address": canonical,
    }


def _guess_rule_type(pattern: str) -> str:
    p = pattern.strip()
    if len(p) > 1 and p.startswith("/") and p.endswith("/"):
        return "regex"
    if p.lower().startswith("host:/") and p.endswith("/"):
        return "hostRegex"
    if p.lower().startswith("kw:"):
        return "keyword"
    if "://" in p or "/" in p:
        return "url"
    return "host"


def normalize_rule(raw: Any, valid_source_ids: set[str]) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise ProxyPreferenceError(422, "Each rule must be an object")
    rec = cast(Dict[str, Any], raw)
    pattern = str(rec.get("pattern") or "").strip()
    if not pattern or len(pattern) > MAX_PATTERN_LEN:
        raise ProxyPreferenceError(422, f"Rule pattern must be 1..{MAX_PATTERN_LEN} characters")
    _reject_control_chars(pattern, "rule pattern")

    raw_type = str(rec.get("type") or "").strip()
    rule_type = raw_type if raw_type in ALLOWED_RULE_TYPES else _guess_rule_type(pattern)
    if rule_type == "regex" and not (len(pattern) > 1 and pattern.startswith("/") and pattern.endswith("/")):
        raise ProxyPreferenceError(422, "URL regex rule pattern must be wrapped in /.../")
    if rule_type == "hostRegex" and not (pattern.lower().startswith("host:/") and pattern.endswith("/")):
        raise ProxyPreferenceError(422, "Host regex rule pattern must be wrapped in host:/.../")
    if rule_type == "keyword" and not pattern.lower().startswith("kw:"):
        raise ProxyPreferenceError(422, "Keyword rule pattern must start with kw:")

    target = str(rec.get("target") or "").strip()
    if not target:
        raise ProxyPreferenceError(422, "Rule target is required")
    if target != "direct" and target not in valid_source_ids:
        raise ProxyPreferenceError(422, f"Rule target '{target}' does not reference a valid source in this scheme")

    return {"type": rule_type, "pattern": pattern, "target": target}


def build_default_template() -> Tuple[List[Dict[str, Any]], str, List[Dict[str, Any]]]:
    """New scheme template: default source named 'proxy' at http://127.0.0.1:7890, default_route -> that source."""
    source_id = f"src_{uuid.uuid4().hex[:12]}"
    sources = [
        {
            "id": source_id,
            "name": "proxy",
            "protocol": "http",
            "host": "127.0.0.1",
            "port": 7890,
            "address": "http://127.0.0.1:7890",
        }
    ]
    return sources, source_id, []


def _check_scheme_body_invariants(body: Dict[str, Any], user_id: str) -> None:
    for key in FORBIDDEN_SCHEME_KEYS:
        if key in body and body[key] is not None:
            raise ProxyPreferenceError(422, "Runtime mode (auto/direct/proxy) cannot be stored in an online scheme")
    if "owner_user_id" in body and body["owner_user_id"] is not None:
        supplied_owner = str(body["owner_user_id"]).strip()
        if supplied_owner != user_id:
            raise ProxyPreferenceError(403, "owner_user_id is controlled by authentication and cannot be modified")
        raise ProxyPreferenceError(422, "owner_user_id cannot be supplied or modified directly")


def _normalize_scheme_payload(
    body: Dict[str, Any],
    *,
    user_id: str,
    allow_template_default: bool,
) -> Tuple[str, List[Dict[str, Any]], str, List[Dict[str, Any]]]:
    _check_scheme_body_invariants(body, user_id)

    name = str(body.get("name") or "").strip()
    if not name:
        if allow_template_default:
            name = "默认分流方案"
        else:
            raise ProxyPreferenceError(422, "Scheme name is required")
    if len(name) > MAX_NAME_LEN:
        raise ProxyPreferenceError(422, f"Scheme name must be <= {MAX_NAME_LEN} characters")
    _reject_control_chars(name, "name")

    raw_sources = body.get("sources")
    if raw_sources is None and allow_template_default:
        sources, default_route, rules = build_default_template()
        if body.get("default_route") is not None:
            dr = str(body.get("default_route") or "").strip()
            if dr == "direct":
                default_route = "direct"
            elif dr != sources[0]["id"]:
                raise ProxyPreferenceError(422, "default_route must be 'direct' or a source id in this scheme")
        if body.get("rules") is not None:
            if not isinstance(body["rules"], list):
                raise ProxyPreferenceError(422, "rules must be a list")
            valid_ids = {s["id"] for s in sources}
            raw_rules = cast(List[Any], body["rules"])
            if len(raw_rules) > MAX_RULES_PER_PREFERENCE:
                raise ProxyPreferenceError(422, f"At most {MAX_RULES_PER_PREFERENCE} rules are allowed")
            rules = [normalize_rule(r, valid_ids) for r in raw_rules]
        return name, sources, default_route, rules

    if not isinstance(raw_sources, list):
        raise ProxyPreferenceError(422, "sources must be a list")
    raw_sources_list = cast(List[Any], raw_sources)
    if len(raw_sources_list) > MAX_SOURCES_PER_PREFERENCE:
        raise ProxyPreferenceError(422, f"At most {MAX_SOURCES_PER_PREFERENCE} proxy sources are allowed")

    sources: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_names: set[str] = set()
    for item in raw_sources_list:
        s = normalize_source(item)
        if s["id"] in seen_ids:
            raise ProxyPreferenceError(422, f"Duplicate proxy source id: {s['id']}")
        lower_name = s["name"].lower()
        if lower_name in seen_names:
            raise ProxyPreferenceError(422, f"Duplicate proxy source name: {s['name']}")
        seen_ids.add(s["id"])
        seen_names.add(lower_name)
        sources.append(s)

    raw_default = body.get("default_route")
    default_route: str
    if raw_default is None or str(raw_default).strip() == "":
        default_route = str(sources[0]["id"]) if sources else "direct"
    else:
        default_route = str(raw_default).strip()
        if default_route != "direct" and default_route not in seen_ids:
            raise ProxyPreferenceError(422, f"default_route '{default_route}' does not reference a valid source")

    raw_rules = body.get("rules")
    rules: List[Dict[str, Any]]
    if raw_rules is None:
        rules = []
    else:
        if not isinstance(raw_rules, list):
            raise ProxyPreferenceError(422, "rules must be a list")
        raw_rules_list = cast(List[Any], raw_rules)
        if len(raw_rules_list) > MAX_RULES_PER_PREFERENCE:
            raise ProxyPreferenceError(422, f"At most {MAX_RULES_PER_PREFERENCE} rules are allowed")
        rules = [normalize_rule(r, seen_ids) for r in raw_rules_list]

    return name, sources, default_route, rules


def _format_preference(pref: Dict[str, Any], *, viewer_user_id: str) -> Dict[str, Any]:
    is_owner = pref["owner_user_id"] == viewer_user_id
    out: Dict[str, Any] = {
        "id": pref["id"],
        "name": pref["name"],
        "default_route": pref["default_route"],
        "sources": pref["sources"],
        "rules": pref["rules"],
        "revision": pref["revision"],
        "is_owner": is_owner,
        "readonly": not is_owner,
        "created_at": pref["created_at"],
        "updated_at": pref["updated_at"],
        "updated_by_device": pref["updated_by_device"],
    }
    if is_owner:
        out["owner_user_id"] = pref["owner_user_id"]
        out["active_token_count"] = int(pref.get("active_token_count") or 0)
    return out


def _scheme_addresses(pref: Dict[str, Any]) -> List[str]:
    return sorted({str(s.get("address") or "") for s in pref.get("sources", []) if s.get("address")})


def resolve_user_active(user_id: str) -> Dict[str, Any]:
    """Resolve the user's single active online scheme binding with strict live auth & consent checks."""
    act = data.get_activation(user_id)
    if act is None or not str(act.get("preference_id") or ""):
        return {
            "status": "none",
            "has_selection": act is not None,
            "preference_id": None,
            "is_owner": False,
            "readonly": False,
            "share_token_id": None,
            "approved_addresses": [],
            "unapproved_addresses": [],
            "reason": None,
            "activated_at": None,
            "updated_at": act["updated_at"] if act is not None else None,
            "updated_by_device": act["updated_by_device"] if act is not None else "",
            "preference": None,
        }

    pref = data.get_preference(act["preference_id"])
    if pref is None:
        return {
            "status": "deleted",
            "has_selection": True,
            "preference_id": act["preference_id"],
            "is_owner": False,
            "readonly": True,
            "share_token_id": act["share_token_id"],
            "approved_addresses": act.get("approved_addresses") or [],
            "unapproved_addresses": [],
            "reason": "preference_deleted",
            "activated_at": act["activated_at"],
            "updated_at": act["updated_at"],
            "updated_by_device": act["updated_by_device"],
            "preference": None,
        }

    if pref["owner_user_id"] == user_id:
        return {
            "status": "active",
            "has_selection": True,
            "preference_id": pref["id"],
            "is_owner": True,
            "readonly": False,
            "share_token_id": None,
            "approved_addresses": _scheme_addresses(pref),
            "unapproved_addresses": [],
            "reason": None,
            "activated_at": act["activated_at"],
            "updated_at": act["updated_at"],
            "updated_by_device": act["updated_by_device"],
            "preference": _format_preference(pref, viewer_user_id=user_id),
        }

    token_id = act["share_token_id"]
    token = data.get_token_by_id(token_id) if token_id else None
    if token is None or token["preference_id"] != pref["id"] or not token["active"]:
        return {
            "status": "revoked",
            "has_selection": True,
            "preference_id": pref["id"],
            "is_owner": False,
            "readonly": True,
            "share_token_id": token_id,
            "approved_addresses": [],
            "unapproved_addresses": [],
            "reason": "token_revoked",
            "activated_at": act["activated_at"],
            "updated_at": act["updated_at"],
            "updated_by_device": act["updated_by_device"],
            "preference": None,
        }

    current_addresses = _scheme_addresses(pref)
    approved_addresses = list(act.get("approved_addresses") or [])
    approved_set = set(approved_addresses)
    unapproved = [addr for addr in current_addresses if addr not in approved_set]
    if unapproved:
        return {
            "status": "approval_required",
            "has_selection": True,
            "preference_id": pref["id"],
            "is_owner": False,
            "readonly": True,
            "share_token_id": token_id,
            "approved_addresses": approved_addresses,
            "unapproved_addresses": unapproved,
            "reason": "proxy_address_changed",
            "activated_at": act["activated_at"],
            "updated_at": act["updated_at"],
            "updated_by_device": act["updated_by_device"],
            "preference": _format_preference(pref, viewer_user_id=user_id),
        }

    return {
        "status": "active",
        "has_selection": True,
        "preference_id": pref["id"],
        "is_owner": False,
        "readonly": True,
        "share_token_id": token_id,
        "approved_addresses": approved_addresses,
        "unapproved_addresses": [],
        "reason": None,
        "activated_at": act["activated_at"],
        "updated_at": act["updated_at"],
        "updated_by_device": act["updated_by_device"],
        "preference": _format_preference(pref, viewer_user_id=user_id),
    }


def get_user_state(user_id: str) -> Dict[str, Any]:
    owned = [_format_preference(p, viewer_user_id=user_id) for p in data.list_owned_preferences(user_id)]
    active = resolve_user_active(user_id)
    return {"ok": True, "user_id": user_id, "owned": owned, "active": active}


def create_user_preference(user_id: str, body: Dict[str, Any], *, device_id: str = "") -> Dict[str, Any]:
    if data.count_owned_preferences(user_id) >= MAX_PREFERENCES_PER_USER:
        raise ProxyPreferenceError(422, f"At most {MAX_PREFERENCES_PER_USER} schemes per user are allowed")
    name, sources, default_route, rules = _normalize_scheme_payload(
        body, user_id=user_id, allow_template_default=True
    )
    pref_id = f"pxp_{uuid.uuid4().hex}"
    created = data.create_preference(
        preference_id=pref_id,
        owner_user_id=user_id,
        name=name,
        default_route=default_route,
        sources=sources,
        rules=rules,
        device_id=device_id,
    )
    return _format_preference(created, viewer_user_id=user_id)


def _require_owned_preference(preference_id: str, user_id: str) -> Dict[str, Any]:
    pref = data.get_preference(preference_id)
    if pref is None:
        raise ProxyPreferenceError(404, "Proxy preference scheme not found")
    if pref["owner_user_id"] != user_id:
        raise ProxyPreferenceError(403, "Only the owner can modify or manage this scheme")
    return pref


def get_owned_preference(user_id: str, preference_id: str) -> Dict[str, Any]:
    pref = _require_owned_preference(preference_id, user_id)
    return _format_preference(pref, viewer_user_id=user_id)


def update_user_preference(
    user_id: str, preference_id: str, body: Dict[str, Any], *, device_id: str = ""
) -> Tuple[Dict[str, Any], List[str]]:
    _require_owned_preference(preference_id, user_id)
    name, sources, default_route, rules = _normalize_scheme_payload(
        body, user_id=user_id, allow_template_default=False
    )
    updated = data.update_preference(
        preference_id=preference_id,
        owner_user_id=user_id,
        name=name,
        default_route=default_route,
        sources=sources,
        rules=rules,
        device_id=device_id,
    )
    if updated is None:
        raise ProxyPreferenceError(404, "Proxy preference scheme not found")
    recipients = sorted({user_id, *data.list_authorized_active_user_ids(preference_id)})
    return _format_preference(updated, viewer_user_id=user_id), recipients


def delete_user_preference(user_id: str, preference_id: str) -> List[str]:
    _require_owned_preference(preference_id, user_id)
    deleted, affected_others = data.delete_preference(preference_id=preference_id, owner_user_id=user_id)
    if not deleted:
        raise ProxyPreferenceError(404, "Proxy preference scheme not found")
    return sorted({user_id, *affected_others})


def list_share_tokens(user_id: str, preference_id: str) -> List[Dict[str, Any]]:
    _require_owned_preference(preference_id, user_id)
    return [
        {
            "id": t["id"],
            "preference_id": t["preference_id"],
            "label": t["label"],
            "created_at": t["created_at"],
            "revoked_at": t["revoked_at"],
            "active": t["active"],
        }
        for t in data.list_tokens(preference_id, user_id)
    ]


def issue_share_token(user_id: str, preference_id: str, *, label: str = "") -> Tuple[Dict[str, Any], str]:
    _require_owned_preference(preference_id, user_id)
    if data.count_active_tokens(preference_id) >= MAX_ACTIVE_TOKENS_PER_PREFERENCE:
        raise ProxyPreferenceError(422, f"At most {MAX_ACTIVE_TOKENS_PER_PREFERENCE} active share tokens are allowed")
    clean_label = str(label or "").strip()[:MAX_LABEL_LEN]
    _reject_control_chars(clean_label, "label")
    raw_token = generate_share_token()
    token_hash = hash_share_token(raw_token)
    token_id = f"pxt_{uuid.uuid4().hex}"
    meta = data.create_token(
        token_id=token_id,
        preference_id=preference_id,
        owner_user_id=user_id,
        label=clean_label,
        token_hash=token_hash,
    )
    public_meta = {
        "id": meta["id"],
        "preference_id": meta["preference_id"],
        "label": meta["label"],
        "created_at": meta["created_at"],
        "revoked_at": meta["revoked_at"],
        "active": meta["active"],
    }
    return public_meta, raw_token


def revoke_share_token(
    user_id: str, preference_id: str, token_id: str
) -> Tuple[Dict[str, Any], List[str]]:
    _require_owned_preference(preference_id, user_id)
    meta, affected_users = data.revoke_token(
        preference_id=preference_id,
        token_id=token_id,
        owner_user_id=user_id,
    )
    if meta is None:
        raise ProxyPreferenceError(404, "Share token not found")
    public_meta = {
        "id": meta["id"],
        "preference_id": meta["preference_id"],
        "label": meta["label"],
        "created_at": meta["created_at"],
        "revoked_at": meta["revoked_at"],
        "active": meta["active"],
    }
    notify_users = sorted({user_id, *affected_users})
    return public_meta, notify_users


def _verify_access_for_share_or_owner(
    user_id: str, preference_id: str, share_token: str
) -> Tuple[Dict[str, Any], Optional[str]]:
    pref_id = str(preference_id or "").strip()
    if not pref_id:
        raise ProxyPreferenceError(422, "preference_id is required")
    pref = data.get_preference(pref_id)
    if pref is None:
        raise ProxyPreferenceError(403, "Invalid preference id or share token")
    if pref["owner_user_id"] == user_id:
        return pref, None
    raw_token = str(share_token or "").strip()
    if not raw_token:
        raise ProxyPreferenceError(403, "Invalid preference id or share token")
    matched = data.match_active_token(pref_id, hash_share_token(raw_token))
    if matched is None:
        raise ProxyPreferenceError(403, "Invalid preference id or share token")
    return pref, str(matched["id"])


def preview_shared_preference(user_id: str, *, preference_id: str, share_token: str = "") -> Dict[str, Any]:
    pref, token_id = _verify_access_for_share_or_owner(user_id, preference_id, share_token)
    formatted = _format_preference(pref, viewer_user_id=user_id)
    return {
        "ok": True,
        "preference": formatted,
        "share_token_id": token_id,
        "approved_addresses": _scheme_addresses(pref),
        "notice": "" if formatted["is_owner"] else SHARED_LIVE_NOTICE,
    }


def activate_preference(
    user_id: str,
    *,
    preference_id: str,
    share_token: str = "",
    approved_addresses: Optional[List[str]] = None,
    device_id: str = "",
) -> Dict[str, Any]:
    pref, token_id = _verify_access_for_share_or_owner(user_id, preference_id, share_token)
    stored_approved: Optional[List[str]] = None
    if token_id is not None:
        current_addrs = _scheme_addresses(pref)
        if approved_addresses is not None:
            supplied = {str(a).strip() for a in approved_addresses if str(a).strip()}
            if any(addr not in supplied for addr in current_addrs):
                raise ProxyPreferenceError(
                    409,
                    "共享方案的实际代理地址已变化，请重新预览并确认后再激活",
                )
        stored_approved = current_addrs
    data.set_activation(
        user_id=user_id,
        preference_id=pref["id"],
        share_token_id=token_id,
        approved_addresses=stored_approved,
        device_id=device_id,
    )
    return resolve_user_active(user_id)


def approve_active_addresses(
    user_id: str,
    *,
    approved_addresses: List[str],
    device_id: str = "",
) -> Dict[str, Any]:
    """Explicitly approve updated proxy addresses for the user's currently active shared scheme."""
    act = data.get_activation(user_id)
    if act is None or not str(act.get("preference_id") or ""):
        raise ProxyPreferenceError(404, "No active proxy preference scheme")
    pref = data.get_preference(act["preference_id"])
    if pref is None:
        raise ProxyPreferenceError(404, "Active proxy preference scheme was deleted")
    if pref["owner_user_id"] == user_id:
        return resolve_user_active(user_id)
    token_id = act["share_token_id"]
    token = data.get_token_by_id(token_id) if token_id else None
    if token is None or token["preference_id"] != pref["id"] or not token["active"]:
        raise ProxyPreferenceError(403, "Share token has been revoked")
    current_addrs = _scheme_addresses(pref)
    supplied = {str(a).strip() for a in approved_addresses if str(a).strip()}
    if any(addr not in supplied for addr in current_addrs):
        raise ProxyPreferenceError(
            409,
            "共享方案的实际代理地址再次发生变化，请刷新确认最新地址列表",
        )
    data.update_activation_approved_addresses(
        user_id=user_id,
        preference_id=pref["id"],
        approved_addresses=current_addrs,
        device_id=device_id,
    )
    return resolve_user_active(user_id)


def deactivate_preference(user_id: str, *, device_id: str = "") -> Dict[str, Any]:
    data.clear_activation(user_id, device_id=device_id)
    return resolve_user_active(user_id)


def auto_initialize_preference(
    user_id: str,
    *,
    device_id: str = "",
) -> Tuple[Dict[str, Any], Optional[str], bool]:
    """Idempotently initialize an account's first-ever Auto scheme selection.

    - If the account already has any selection history (active, explicitly deactivated,
      revoked, deleted, or approval_required), performs no write.
    - Otherwise picks the first owned scheme, or creates & activates an empty scheme
      (no sources, no rules, default_route='direct').
    """
    activated_id, created_new = data.ensure_first_auto_activation(
        user_id=user_id,
        new_preference_id=f"pxp_{uuid.uuid4().hex}",
        default_name="默认方案",
        device_id=device_id,
    )
    return get_user_state(user_id), activated_id, created_new
