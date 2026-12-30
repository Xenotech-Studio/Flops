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


AGY_MAX_RESULT_CHARS = 4000
_AGY_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]")
_AGY_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _parse_agy_ndjson_line(line: str) -> dict[str, Any] | None:
    if "{" not in line:
        return None
    cleaned = _AGY_CTRL_RE.sub("", _AGY_ANSI_RE.sub("", line)).strip()
    if not (cleaned.startswith("{") and cleaned.endswith("}")):
        return None
    try:
        parsed = json.loads(cleaned)
    except (ValueError, TypeError):
        return None
    return cast(dict[str, Any], parsed) if isinstance(parsed, dict) else None


def format_agy_bounded_response(response: Any, max_chars: int = AGY_MAX_RESULT_CHARS) -> dict[str, Any]:
    """Bound AGY's final result.response with an explicit truncation marker when oversized."""
    cleaned = response.strip() if isinstance(response, str) else ""
    total = len(cleaned)
    if not cleaned:
        return {"text": "", "truncated": False, "total_chars": 0, "omitted_chars": 0}
    if total <= max_chars:
        return {"text": cleaned, "truncated": False, "total_chars": total, "omitted_chars": 0}
    omitted = total - max_chars
    head_len = 0
    tail_len = 0
    budget = 0
    marker = ""
    for _ in range(2):
        marker = f"\n\n[…已截断：原始最终答复共 {total} 字符，省略中间 {omitted} 字符…]\n\n"
        budget = max(0, max_chars - len(marker))
        head_len = budget // 2
        tail_len = budget - head_len
        omitted = total - (head_len + tail_len)
    marker = f"\n\n[…已截断：原始最终答复共 {total} 字符，省略中间 {omitted} 字符…]\n\n"
    bounded = (cleaned[:head_len] + marker + cleaned[total - tail_len:]) if budget > 0 else marker[:max_chars]
    return {"text": bounded, "truncated": True, "total_chars": total, "omitted_chars": omitted}


def _positive_turn_sequence(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


_AGY_UNKNOWN_ERROR_CODES: frozenset[str] = frozenset({
    "agy_delivery_unknown",
    "agy_controller_restarted",
    "agy_connection_closed",
})


def is_agy_unknown_outcome(data: dict[str, Any], *, kind: str = "") -> bool:
    """Return True when an AGY terminal event has an unconfirmed/unknown outcome rather than a proven failure."""
    subagent_kind = (kind or str(data.get("subagent_kind") or data.get("agent_type") or "")).strip().lower()
    if subagent_kind != "agy":
        return False
    if data.get("partial") is True or data.get("superseded") is True:
        return False
    exec_status = str(data.get("execution_status") or "").strip().lower()
    if exec_status == "superseded":
        return False
    if exec_status == "unknown":
        return True
    if str(data.get("result_state") or "").strip().lower() == "receipt_unknown":
        return True
    te = data.get("terminal_error")
    te_code = str(cast(dict[str, Any], te).get("code") or "").strip().lower() if isinstance(te, dict) else ""
    if te_code in _AGY_UNKNOWN_ERROR_CODES:
        return True
    return False


def _has_agy_positive_completion(data: dict[str, Any]) -> bool:
    """Return True when an AGY task_finished carries a positive, non-superseded completion."""
    exec_status = str(data.get("execution_status") or "").strip().lower()
    if data.get("superseded") is True or exec_status in ("superseded", "unknown", "interrupted", "failed"):
        return False
    if data.get("agent_ok") is False or data.get("exit_code") not in (None, 0):
        return False
    te = data.get("terminal_error")
    if isinstance(te, dict) and te:
        return False
    if exec_status == "completed":
        return True
    if str(data.get("result_text") or "").strip() or str(data.get("response") or "").strip():
        return True
    return False


def _is_agy_ambiguous_finish(data: dict[str, Any]) -> bool:
    """Return True only when an AGY finish lacks a confirmed completion/partial/failure outcome.

    Explicitly confirmed outcomes (positive completion, explicit partial, or a confirmed
    non-unknown failure/interruption such as ``model_not_found`` / ``user_interrupted`` /
    ``permission_denied_partial``) must NEVER be silently reclassified as ``superseded``
    when the executor did not set ``superseded=True``.
    """
    exec_status = str(data.get("execution_status") or "").strip().lower()
    if data.get("superseded") is True or exec_status == "superseded":
        return True
    if is_agy_unknown_outcome(data, kind="agy"):
        return True
    if _has_agy_positive_completion(data):
        return False
    if data.get("partial") is True or exec_status == "partial":
        return False
    if exec_status in ("failed", "interrupted", "cancelled", "canceled", "error"):
        return False
    te = data.get("terminal_error")
    if isinstance(te, dict) and te:
        return False
    return True


def is_agy_superseded_task_finish(
    task_id: str,
    session_rec: dict[str, Any] | None,
    data: dict[str, Any],
    *,
    kind: str = "",
) -> bool:
    """Return True when an AGY task_finished belongs to an older/superseded submission.

    An older AGY prompt superseded by a consecutive append must never overwrite
    the session's newer active/completed state, reap the newer running task, or
    wake the spawner with a false ``agy_delivery_unknown`` failure.

    If an older turn reached a confirmed outcome *before* a newer turn started
    (no ``superseded`` flag: positive completion, explicit partial, or confirmed
    non-unknown failure such as ``model_not_found`` / ``user_interrupted``),
    return False so the original spawner still receives its real outcome while
    ``upsert_subagent_session(..., terminal_task_id=task_id)`` protects the newer
    session state from being overwritten.
    """
    subagent_kind = (kind or str(data.get("subagent_kind") or "")).strip().lower()
    if subagent_kind != "agy":
        return False
    exec_status = str(data.get("execution_status") or "").strip().lower()
    if data.get("superseded") is True or exec_status == "superseded":
        return True
    if not isinstance(session_rec, dict):
        return False
    rec_tid = str(session_rec.get("task_id") or "").strip()
    tid = str(task_id or "").strip()
    if not rec_tid or not tid or rec_tid == tid:
        return False
    rec_seq = _positive_turn_sequence(session_rec.get("turn_sequence"))
    data_seq = _positive_turn_sequence(data.get("turn_sequence"))
    if rec_seq is not None and data_seq is not None:
        if data_seq < rec_seq:
            return _is_agy_ambiguous_finish(data)
        if data_seq > rec_seq:
            return False
    rec_status = str(session_rec.get("status") or "").strip().lower()
    # A sequenced ACP turn arriving on a pre-sequence (legacy/pre-upgrade) completed
    # session is a newer turn whose fast terminal event beat the launch reply.
    if rec_seq is None and data_seq is not None and (
        rec_status in ("done", "partial", "failed", "unknown") or not session_rec.get("agy_control")
    ):
        return False
    if rec_status in ("running", "done", "partial"):
        return _is_agy_ambiguous_finish(data)
    return False


def agy_handoff_superseded_at_seq(
    old_spawner_conversation_id: str,
    session_rec: dict[str, Any] | None,
    data: dict[str, Any],
    *,
    superseding_assoc: dict[str, Any] | None = None,
) -> int | None:
    """Return the turn sequence at which ``old_spawner`` lost ownership, if known.

    Used alongside per-spawner ``owner_epoch`` to scope cross-conversation handoff
    deduplication to the original spawner's ownership cycle rather than the superseding
    task ID, so ``A:T1 -> A:T2 -> B:T3 -> B:T4`` notifies ``A`` once while a later
    ``A:T5 -> C:T6`` notifies ``A`` again.
    """
    sup_seq = _positive_turn_sequence(data.get("superseded_by_sequence"))
    if sup_seq is not None:
        return sup_seq
    old_conv = str(old_spawner_conversation_id or "").strip()
    if isinstance(superseding_assoc, dict):
        sup_conv = str(superseding_assoc.get("spawner_conversation_id") or "").strip()
        if sup_conv and sup_conv != old_conv:
            assoc_seq = _positive_turn_sequence(superseding_assoc.get("turn_sequence"))
            if assoc_seq is not None:
                return assoc_seq
    if isinstance(session_rec, dict):
        rec_conv = str(session_rec.get("spawner_conversation_id") or "").strip()
        if rec_conv and rec_conv != old_conv:
            return _positive_turn_sequence(session_rec.get("turn_sequence"))
    return None


def is_cross_conversation_agy_supersede(
    task_id: str,
    old_spawner_conversation_id: str,
    session_rec: dict[str, Any] | None,
    data: dict[str, Any],
    *,
    superseding_assoc: dict[str, Any] | None = None,
    pending_handoff: dict[str, Any] | None = None,
) -> bool:
    """Return True when a superseded AGY task was taken over by a *different* conversation.

    Same-conversation consecutive appends return False so they stay silent.
    Cross-conversation takeovers return True so the original spawner receives a
    one-time handover notice (without exposing any private details of the other
    conversation). If the original spawner has already reclaimed a newer turn on
    the same session, suppress the stale handover notice.
    """
    old_conv = str(old_spawner_conversation_id or "").strip()
    if not old_conv:
        return False
    tid = str(task_id or "").strip()
    rec = session_rec if isinstance(session_rec, dict) else None
    rec_tid = str(rec.get("task_id") or "").strip() if rec else ""
    rec_conv = str(rec.get("spawner_conversation_id") or "").strip() if rec else ""
    rec_seq = _positive_turn_sequence(rec.get("turn_sequence")) if rec else None
    sup_seq = _positive_turn_sequence(data.get("superseded_by_sequence"))

    # If the original conversation already owns a strictly newer turn than the
    # superseding turn, do not emit a stale handover warning back to it.
    if rec and rec_conv == old_conv and rec_tid and rec_tid != tid:
        if sup_seq is not None and rec_seq is not None and rec_seq > sup_seq:
            return False

    new_conv = ""
    if isinstance(superseding_assoc, dict):
        new_conv = str(superseding_assoc.get("spawner_conversation_id") or "").strip()
    if not new_conv and isinstance(pending_handoff, dict):
        new_conv = str(pending_handoff.get("new_spawner") or "").strip()
    if not new_conv and rec and rec_tid and rec_tid != tid:
        new_conv = rec_conv
    return bool(new_conv and new_conv != old_conv)


def is_agy_stale_launch_result(
    task_id: str,
    session_rec: dict[str, Any] | None,
    result: dict[str, Any],
    saved_task: dict[str, Any] | None = None,
    *,
    kind: str = "",
) -> bool:
    """Return True when a returning AGY start/continue tool result is already superseded.

    Prevents a delayed outbox replay or a superseded sync turn from overwriting a
    newer AGY task's session state or reaping the newer running task.
    """
    subagent_kind = (kind or str(result.get("agent_type") or "")).strip().lower()
    if subagent_kind != "agy":
        return False
    exec_status = str(result.get("execution_status") or "").strip().lower()
    if result.get("superseded") is True or exec_status == "superseded":
        return True
    if isinstance(saved_task, dict):
        saved_status = str(saved_task.get("completion_status") or "").strip().lower()
        if saved_task.get("superseded") is True or saved_status == "superseded":
            return True
    if not isinstance(session_rec, dict):
        return False
    rec_tid = str(session_rec.get("task_id") or "").strip()
    tid = str(task_id or "").strip()
    if not rec_tid or not tid or rec_tid == tid:
        return False
    rec_seq = _positive_turn_sequence(session_rec.get("turn_sequence"))
    res_seq = _positive_turn_sequence(result.get("turn_sequence"))
    if rec_seq is not None and res_seq is not None and res_seq < rec_seq:
        return True
    return False


def normalize_agy_task_finished(data: dict[str, Any], *, kind: str = "") -> dict[str, Any]:
    """Ensure AGY completion notifications use only structured result.response and preserve partial/failed truth."""
    subagent_kind = (kind or str(data.get("subagent_kind") or "")).strip().lower()
    if subagent_kind != "agy":
        return data
    out: dict[str, Any] = dict(data)
    te = out.get("terminal_error")
    if isinstance(te, dict):
        te_dict = cast(dict[str, Any], te)
        te_denied = te_dict.get("denied_actions")
        if isinstance(te_denied, list) and not out.get("denied_actions"):
            out["denied_actions"] = [
                dict(cast(dict[str, Any], item))
                for item in cast(list[Any], te_denied)
                if isinstance(item, dict)
            ]
        if te_dict.get("code") == "permission_denied_partial":
            out["partial"] = True
            out["agent_ok"] = False
    raw_tail = str(out.get("log_tail") or "")
    parsed_result: dict[str, Any] | None = None
    if raw_tail:
        for line in raw_tail.splitlines():
            obj = _parse_agy_ndjson_line(line)
            if obj is not None and obj.get("event") == "result" and isinstance(obj.get("result"), dict):
                parsed_result = cast(dict[str, Any], obj["result"])
    if parsed_result is not None:
        status_str = str(parsed_result.get("status") or "").upper()
        denied_raw = parsed_result.get("denied_actions")
        denied: list[dict[str, Any]] = (
            [dict(cast(dict[str, Any], item)) for item in cast(list[Any], denied_raw) if isinstance(item, dict)]
            if isinstance(denied_raw, list)
            else []
        )
        raw_resp = parsed_result.get("response")
        resp = raw_resp.strip() if isinstance(raw_resp, str) else ""
        if not str(out.get("result_text") or "").strip() and resp:
            bounded = format_agy_bounded_response(resp)
            out["result_text"] = bounded["text"]
            if bounded["truncated"]:
                out["result_text_truncated"] = True
                out["result_text_total_chars"] = bounded["total_chars"]
            out["result_state"] = "truncated" if bounded["truncated"] else "ok"
        if status_str != "SUCCESS":
            out["agent_ok"] = False
            if denied and not out.get("denied_actions"):
                out["denied_actions"] = denied
            if not out.get("terminal_error"):
                err_obj: dict[str, Any] = {
                    "code": status_str.lower() or "agy_result_missing",
                    "message": str(parsed_result.get("error") or "Antigravity headless run did not report SUCCESS"),
                    "source": "agy.result",
                }
                if denied:
                    err_obj["denied_actions"] = denied
                out["terminal_error"] = err_obj
        else:
            if denied:
                out["partial"] = True
                out["agent_ok"] = False
                if not out.get("denied_actions"):
                    out["denied_actions"] = denied
                if not out.get("terminal_error"):
                    out["terminal_error"] = {
                        "code": "permission_denied_partial",
                        "message": str(parsed_result.get("error") or "Antigravity completed with denied action(s)"),
                        "source": "agy.result",
                        "denied_actions": denied,
                    }
        if not out.get("result_state"):
            out["result_state"] = (
                "truncated"
                if out.get("result_text_truncated")
                else ("ok" if str(out.get("result_text") or "").strip() else "empty_response")
            )
    existing_rt = out.get("result_text")
    if isinstance(existing_rt, str) and existing_rt.strip():
        if not out.get("result_text_truncated") and len(existing_rt.strip()) > AGY_MAX_RESULT_CHARS:
            bounded_rt = format_agy_bounded_response(existing_rt)
            out["result_text"] = bounded_rt["text"]
            out["result_text_truncated"] = True
            out["result_text_total_chars"] = bounded_rt["total_chars"]
        else:
            out["result_text"] = existing_rt.strip()
        out.setdefault("result_state", "truncated" if out.get("result_text_truncated") else "ok")
    else:
        out["result_text"] = ""
        if not out.get("result_state"):
            exec_status = str(out.get("execution_status") or "").strip().lower()
            looks_ndjson = bool(raw_tail.strip()) and (
                raw_tail.lstrip().startswith("{") or '"event"' in raw_tail or '"step_update"' in raw_tail
            )
            out["result_state"] = (
                "unparsed_log_tail"
                if looks_ndjson
                else ("receipt_unknown" if exec_status == "unknown" else "empty_response")
            )
    # Never allow raw AGY NDJSON stream lines to become completion summaries.
    out["log_tail"] = ""
    out["log_tail_truncated"] = False
    return out


def failure_fields(result: dict[str, Any]) -> dict[str, Any]:
    """Separate from short UI summaries; shared by events and queryable results."""
    out = {key: result[key] for key in ("terminal_error", "model_discovery") if key in result}
    if isinstance(result.get("denied_actions"), list) and result["denied_actions"]:
        out["denied_actions"] = result["denied_actions"]
    return out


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
