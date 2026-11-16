"""Product policy for subagent model discovery and terminal model rejection.

One entry point is used by the public tool and failure enrichment. Executor
adapters run on the selected device, never on the server as a substitute.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import time
from collections import OrderedDict
from typing import Any, Awaitable, Callable, cast

DISCOVERY_TIMEOUT = 12.0
MAX_MODELS = 128
MAX_ERROR = 65536
DISCOVERY_CAPABILITY = "executor.subagent.models.v1"
QueryExecutor = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
_rejections: OrderedDict[tuple[str, str, str, str], dict[str, float]] = OrderedDict()


def _scope(user_id: str, agent_type: str, device_id: str | None, cwd: str | None) -> tuple[str, str, str, str]:
    return user_id, agent_type, device_id or "", cwd or ""


def remember_rejections(scope: tuple[str, str, str, str], ids: set[str]) -> None:
    rows = _rejections.setdefault(scope, {})
    for mid in sorted(ids)[:128]:
        rows[mid] = time.monotonic() + 300
    while len(rows) > 128:
        del rows[next(iter(rows))]
    _rejections.move_to_end(scope)
    while len(_rejections) > 128:
        _rejections.popitem(last=False)


def _recent_rejections(scope: tuple[str, str, str, str]) -> list[str]:
    rows = _rejections.get(scope, {})
    now = time.monotonic()
    return sorted(mid for mid, until in rows.items() if until > now)


def redact(text: str) -> str:
    text = re.sub(r"(?i)\b(bearer\s+)\S+", r"\1[redacted]", text)
    text = re.sub(r"\b(?:sk-[A-Za-z0-9_-]{12,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)", "[redacted]", text)
    return re.sub(r'''(?i)(["']?(?:api[_-]?key|access[_-]?token|refresh[_-]?token|authorization|password|secret)["']?\s*[:=]\s*)["']?[^\s,}"']+["']?''', r"\1[redacted]", text)


def discovery_failure(agent_type: str, device_id: str | None, error: str) -> dict[str, Any]:
    return {"agent_type": agent_type, "device_id": device_id, "models": [], "status": "error",
            "discovery_error": error, "source": {"kind": "unavailable", "observed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "entitlement_verified": False}}


def _flops_models(user_id: str) -> dict[str, Any]:
    # Reuse the existing current-user/channel/allowlist gate, not the global catalog.
    from agent.llm_system.model_config import _get_enabled_models_for_user  # pyright: ignore[reportPrivateUsage] -- reuse current user/channel gate without changing model_config WIP
    labels, ids = _get_enabled_models_for_user(user_id)
    names = {mid: label for label, mid in labels.items()}
    return {"models": [{"id": mid, "display_name": names.get(mid, mid)} for mid in ids],
            "status": "ok", "source": {"kind": "flops user enabled channels",
            "observed_at": dt.datetime.now(dt.timezone.utc).isoformat(), "freshness": "provider_managed",
            "entitlement_verified": False, "refresh_guaranteed": False}}


async def flops_model_enabled(user_id: str, model: str) -> bool | None:
    """Membership uses the whole existing user catalog, not the bounded tool view."""
    try:
        catalog = await asyncio.wait_for(asyncio.to_thread(_flops_models, user_id), DISCOVERY_TIMEOUT)
        return any(row["id"] == model for row in catalog["models"])
    except Exception:
        return None


async def discover_subagent_models(*, agent_type: str, user_id: str,
                                  device_id: str | None = None, cwd: str | None = None,
                                  refresh: bool = False, query_executor: QueryExecutor | None = None,
                                  capabilities: list[str] | None = None) -> dict[str, Any]:
    """Bounded discovery; IDs are passed through, with no aliases/prefix rewriting."""
    if agent_type == "grok":
        from agent.llm_system import x_research
        config = x_research.get_config(user_id)
        return {"agent_type": "grok", "device_id": None, "status": "ok",
                "models": [{"id": config["model"], "display_name": "Grok 4.7 · X 研究", "is_default": True}] if config["enabled"] else [],
                "source": {"kind": "user X research binding", "entitlement_verified": False},
                "note": "仅限 X 研究，未验证实际推理。" if config["enabled"] else "请打开 " + x_research.SETTINGS_PATH}
    if agent_type not in ("claude", "cursor", "codex", "agy", "flops"):
        return discovery_failure(agent_type, device_id, "unsupported_agent_type")
    if agent_type != "flops" and not device_id:
        return discovery_failure(agent_type, device_id, "executor_not_selected")
    if agent_type != "flops" and capabilities is not None and DISCOVERY_CAPABILITY not in capabilities:
        return discovery_failure(agent_type, device_id, "executor_upgrade_required")
    try:
        if agent_type == "flops":
            raw = await asyncio.wait_for(asyncio.to_thread(_flops_models, user_id), DISCOVERY_TIMEOUT)
            device_id = None
        elif query_executor is None:
            return discovery_failure(agent_type, device_id, "executor_offline")
        else:
            args: dict[str, Any] = {"agent_type": agent_type, "refresh": bool(refresh)}
            if cwd is not None:
                args["cwd"] = cwd
            raw = await asyncio.wait_for(query_executor(args), DISCOVERY_TIMEOUT)
        if not isinstance(raw, dict) or "models" not in raw:  # pyright: ignore[reportUnnecessaryIsInstance] -- RPC boundary
            return discovery_failure(agent_type, device_id, "executor_query_unsupported_or_failed")
        rows = raw.get("models")
        if not isinstance(rows, list):
            return discovery_failure(agent_type, device_id, "invalid_catalog_shape")
        rows = cast(list[Any], rows)
        resolved_cwd = str(raw.get("cwd") or cwd or "") if agent_type != "flops" else ""
        rejected = _recent_rejections(_scope(user_id, agent_type, device_id, resolved_cwd))
        models: list[dict[str, Any]] = []
        seen: set[str] = set()
        for value in rows[:MAX_MODELS]:
            if not isinstance(value, dict):
                return discovery_failure(agent_type, device_id, "invalid_catalog_model")
            row = cast(dict[str, Any], value)
            mid = row.get("id")
            if not isinstance(mid, str) or not mid or mid != mid.strip() or len(mid) > 256:
                return discovery_failure(agent_type, device_id, "invalid_catalog_model_id")
            if mid in seen or mid in rejected:
                continue
            seen.add(mid)
            model: dict[str, Any] = {"id": mid}
            if isinstance(row.get("display_name"), str):
                model["display_name"] = redact(row["display_name"][:256])
            if isinstance(row.get("is_default"), bool):
                model["is_default"] = row["is_default"]
            models.append(model)
        source_raw: dict[str, Any] = raw.get("source") or {}
        source: dict[str, Any] = {k: source_raw[k] for k in ("kind", "observed_at", "freshness", "refresh_guaranteed") if k in source_raw}
        source.setdefault("kind", "executor catalog" if agent_type != "flops" else "flops user enabled channels")
        source.setdefault("observed_at", dt.datetime.now(dt.timezone.utc).isoformat())
        source.update(entitlement_verified=False, refresh_requested=bool(refresh))
        result: dict[str, Any] = {"agent_type": agent_type, "device_id": device_id, "models": models,
            "status": raw.get("status", "ok"), "source": source,
            "truncated": bool(raw.get("truncated") or len(rows) > MAX_MODELS)}
        if raw.get("discovery_error"):
            result["discovery_error"] = redact(str(raw["discovery_error"]))[:1024]
        if resolved_cwd:
            result["cwd"] = resolved_cwd
        if rejected:
            result.update(rejected_models=rejected, rejection_cache_ttl_seconds=300,
                          rejection_scope="user/device/agent_type/cwd; expires after 5 minutes")
        if result["truncated"] and result["status"] == "ok":
            result["status"] = "partial"
        return result
    except asyncio.TimeoutError:
        return discovery_failure(agent_type, device_id, "timeout")
    except Exception:
        return discovery_failure(agent_type, device_id, "query_failed")


def terminal_model_error(result: dict[str, Any]) -> dict[str, Any] | None:
    """Never classify warnings/launch acknowledgements or ordinary assistant text."""
    if not (result.get("agent_ok") is False or result.get("ok") is False or result.get("success") is False
            or result.get("exit_code") not in (None, 0) or result.get("status") == "failed"):
        return None
    error = result.get("terminal_error") or result.get("error")
    if not error:
        # Compatibility with old executors: only terminal JSON events or an
        # explicitly fatal stderr line, never arbitrary stdout/assistant text.
        for key in ("stdout", "stderr", "log_tail"):
            for line in str(result.get(key) or "").splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    if key == "stderr" and re.match(r"(?i)^\s*(?:error|fatal):", line):
                        error = line
                    continue
                if not isinstance(event, dict):
                    continue
                event = cast(dict[str, Any], event)
                if event.get("type") == "turn.failed":
                    error = event.get("error")
                elif event.get("type") == "error":
                    error = event.get("error") or event
                elif event.get("type") == "item.completed" and isinstance(event.get("item"), dict):
                    item: dict[str, Any] = event["item"]
                    if item.get("type") == "error":
                        error = item
                elif event.get("type") == "result" and event.get("is_error") is True:
                    error = event.get("result") or "\n".join(event.get("errors") or [])
    if not error:
        return None  # Old clients' truncated log tails are not sufficient evidence.
    original_truncated = False
    metadata: dict[str, Any] = {}
    if isinstance(error, dict):
        error = cast(dict[str, Any], error)
        original_truncated = bool(error.get("truncated"))
        metadata = {key: error[key] for key in ("type", "status_code", "param") if isinstance(error.get(key), (str, int))}
        code = str(error.get("code") or "")
        message = str(error.get("message") or "")
        if error.get("status_code") in (401, 408, 429, 500, 502, 503, 504):
            return None
    else:
        code, message = "", str(error)
    # Auth/account/billing/network errors must not trigger model discovery.
    if re.search(r"(?i)account.{0,16}(?:on hold|disabled|deactivated|suspended|frozen|blocked)|not logged in|unauthorized|authentication|invalid.api.key|insufficient.quota|rate.limit|too many requests|payment.required|insufficient.(?:balance|credits)|connection.error|network.error|timed? out", message):
        return None
    model_error = code.lower() in ("model_not_found", "unsupported_model", "invalid_model", "invalid_model_id")
    if not model_error and re.search(r"(?i)model metadata|resum.{0,100}(?:different model|mismatch)|warning|\bwarn\b", message):
        return None
    model_error = model_error or bool(re.search(
        r"(?i)\bmodel_not_found\b|\bunsupported model\b|\binvalid model(?: id)?\b|\bmodel\b.{0,160}\b(?:is not supported|does not exist|not found|not available for (?:this|your) account)\b", message))
    if not model_error:
        return None
    message = redact(message)
    out: dict[str, Any] = {**metadata, "code": code or "invalid_model", "message": message[:MAX_ERROR]}
    if len(message) > MAX_ERROR or original_truncated:
        out.update(truncated=True, original_length=len(message))
    return out


async def enrich_model_failure(result: dict[str, Any], *, requested_model: str | None = None,
                               discover: Callable[[], Awaitable[dict[str, Any]]],
                               rejection_scope: tuple[str, str, str, str] | None = None) -> dict[str, Any]:
    error = terminal_model_error(result)
    if error is None:
        return result
    result = dict(result)
    result["terminal_error"] = error
    if isinstance(result.get("error"), str):
        result["error"] = redact(result["error"])
    try:
        catalog = await asyncio.wait_for(discover(), DISCOVERY_TIMEOUT + 0.5)
    except asyncio.TimeoutError:
        catalog = discovery_failure(str(result.get("agent_type") or ""), result.get("device_id"), "timeout")
    except Exception:
        catalog = discovery_failure(str(result.get("agent_type") or ""), result.get("device_id"), "query_failed")
    rejected: set[str] = set()
    if requested_model:
        rejected.add(requested_model)
    for match in re.finditer(r"(?i)\b(?:the )?['\"]([^'\"\n]+)['\"] model\b", error["message"]):
        rejected.add(match[1])
    for match in re.finditer(r"(?i)\bmodel(?: id)?\s+['\"]([^'\"\n]+)['\"]", error["message"]):
        rejected.add(match[1])
    catalog = dict(catalog)
    if rejection_scope is not None:
        remember_rejections(rejection_scope, rejected)
    catalog["models"] = [row for row in catalog.get("models", []) if row.get("id") not in rejected]
    catalog["rejected_models"] = sorted(rejected)
    result["model_discovery"] = catalog
    return result


def failure_fields(result: dict[str, Any]) -> dict[str, Any]:
    """Separate from short UI summaries; shared by events and queryable results."""
    return {key: result[key] for key in ("terminal_error", "model_discovery") if key in result}


def model_error_from_exception(exc: BaseException | None) -> dict[str, Any] | None:
    """Keep provider codes before the run error becomes user-facing prose.

    Only the error envelope is inspected; request bodies, headers and responses
    are never forwarded. Account/transport exclusions remain centralized above.
    """
    if exc is None:
        return None
    body: Any = getattr(exc, "body", None)
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            body = None
    if isinstance(body, dict):
        body = cast(dict[str, Any], body)
        body = body.get("error", body)
    fields: dict[str, Any] = cast(dict[str, Any], body) if isinstance(body, dict) else {}
    error = {key: fields[key] for key in ("code", "message", "type", "param") if key in fields}
    error.setdefault("code", getattr(exc, "code", "") or "")
    error.setdefault("message", str(exc))
    error["status_code"] = getattr(exc, "status_code", None)
    return terminal_model_error({"ok": False, "terminal_error": error})


def run_failure_from_chunks(chunks: list[str]) -> dict[str, Any] | None:
    """Read only a run's terminal error field; do not return content/thinking frames."""
    for chunk in reversed(chunks):
        for line in reversed(chunk.splitlines()):
            line = line.removeprefix("data: ").strip()
            if not line or line == "[DONE]":
                continue
            try:
                frame = json.loads(line)
            except ValueError:
                continue
            if not isinstance(frame, dict):
                continue
            frame = cast(dict[str, Any], frame)
            if frame.get("error") and (frame.get("done") or frame.get("type") == "error"):
                value = frame.get("terminal_error") or frame["error"]
                result: dict[str, Any]
                if isinstance(value, dict):
                    value = cast(dict[str, Any], value)
                    message = redact(str(value.get("message") or ""))
                    result = {key: value[key] for key in ("code", "status_code", "type", "param", "truncated", "original_length") if key in value}
                else:
                    message, result = redact(str(value)), {"code": ""}
                result["message"] = message[:MAX_ERROR]
                if len(message) > MAX_ERROR:
                    result.update(truncated=True, original_length=len(message))
                return result
    return None
