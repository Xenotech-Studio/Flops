"""Run-bound thinking choice. Persist only model/choice/translated thinking fields.

The accepted input freezes the choice before queueing. RunStore checkpoints it
for reload; the existing suspension marker carries it beyond the run's TTL.
Neither request bodies nor provider/transport credentials belong here.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Mapping, Sequence, cast

from agent.llm_system.thinking_config import thinking_kwargs_smart
from agent.llm_system.vision_caps import get_model_vision_capabilities

FIELD = "thinking_selection"
_STRENGTHS = {"minimal", "low", "medium", "high", "xhigh", "max", "ultra",
              "none", "disabled", "enabled", "adaptive"}
_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
_STRING_FIELDS: dict[tuple[str, ...], set[str]] = {
    ("reasoning_effort",): _EFFORTS,
    ("reasoning_summary",): {"auto", "concise", "detailed"},
    ("thinking", "type"): {"enabled", "disabled", "adaptive"},
    ("output_config", "effort"): _EFFORTS,
    ("extra_body", "thinking", "type"): {"enabled", "disabled", "adaptive"},
    ("extra_body", "reasoning", "effort"): _EFFORTS,
}
_BOOL_FIELDS = {("drop_params",), ("extra_body", "enable_thinking"),
                ("extra_body", "reasoning", "enabled")}
_INT_FIELDS = {("extra_body", "thinkingConfig", "thinkingBudget"),
               ("extra_body", "thinking_budget"), ("extra_body", "reasoning", "max_tokens")}


def _checked_thinking(raw: Any, path: tuple[str, ...] = ()) -> dict[str, Any]:
    """Reject unknown fields, including nested credentials; never copy an LLM request."""
    if not isinstance(raw, dict):
        raise ValueError("invalid thinking parameters")
    result: dict[str, Any] = {}
    for key, value in cast(dict[str, Any], raw).items():
        field = (*path, key)
        if field in _STRING_FIELDS and isinstance(value, str) and value in _STRING_FIELDS[field]:
            result[key] = value
        elif field in _BOOL_FIELDS and type(value) is bool:
            result[key] = value
        elif field in _INT_FIELDS and type(value) is int and value >= -1:
            result[key] = value
        elif any(p[:len(field)] == field and len(p) > len(field)
                 for p in (*_STRING_FIELDS, *_BOOL_FIELDS, *_INT_FIELDS)):
            result[key] = _checked_thinking(value, field)
        else:
            raise ValueError("unknown thinking parameter")
    return result


@dataclass(frozen=True)
class ThinkingSelection:
    model: str
    supplied: bool
    requested: str | None
    thinking: dict[str, Any]
    input_id: str = ""

    def dump(self) -> dict[str, Any]:
        return {"version": 1, "model": self.model, "supplied": self.supplied,
                "requested": self.requested, "thinking": _checked_thinking(self.thinking),
                "input_id": self.input_id}

    @classmethod
    def load(cls, raw: Any) -> ThinkingSelection | None:
        if not isinstance(raw, dict):
            return None
        data = cast(dict[str, Any], raw)
        model, requested, input_id = data.get("model"), data.get("requested"), data.get("input_id", "")
        if (data.get("version") != 1 or not isinstance(model, str) or not model
                or len(model) > 256 or any(c.isspace() for c in model)
                or type(data.get("supplied")) is not bool
                or (requested is not None and (not isinstance(requested, str) or requested not in _STRENGTHS))
                or not isinstance(input_id, str) or len(input_id) > 128):
            return None
        try:
            return cls(model, data["supplied"], requested, _checked_thinking(data.get("thinking")), input_id)
        except ValueError:
            return None

    def kwargs(self) -> dict[str, Any]:
        return deepcopy(self.thinking)

    def bound(self, user_id: str, conversation_id: str, run_id: str) -> dict[str, Any]:
        return {"user_id": user_id, "conversation_id": conversation_id, "run_id": run_id,
                FIELD: self.dump()}


def capture(model: str, fields: Mapping[str, Any], *, input_id: str = "") -> ThinkingSelection:
    raw = fields.get("thinking_strength")
    strength = str(raw).strip().lower() if raw is not None else ""
    requested = strength if strength in _STRENGTHS else None
    thinking = thinking_kwargs_smart(model, user_strength=requested,
                                     measured=get_model_vision_capabilities(model))
    return ThinkingSelection(model, "thinking_strength" in fields, requested,
                             _checked_thinking(thinking), input_id)


def from_bound(raw: Any, user_id: str, conversation_id: str, run_id: str) -> ThinkingSelection | None:
    if not isinstance(raw, dict):
        return None
    data = cast(dict[str, Any], raw)
    if (data.get("user_id"), data.get("conversation_id"), data.get("run_id")) != (user_id, conversation_id, run_id):
        return None
    return ThinkingSelection.load(data.get(FIELD))


def restore(*, store: Any, user_id: str, conversation_id: str, run_id: str,
            messages: Sequence[dict[str, Any]], marker: Mapping[str, Any] | None = None,
            ) -> tuple[ThinkingSelection | None, str]:
    """Restore only evidence bound to this owner/conversation/run, never the last user.

    Delivery and its receipt commit atomically. Check it before the Redis snapshot:
    a crash can occur after a new queued input committed but before checkpointing.
    Legacy explicit input beats a later degraded LLM value; otherwise retain the
    first verifiable LLM parameters in that input's segment of the same run.
    """
    from agent.conversation_system.data import inbound

    item = inbound.delivered_for_run(user_id, conversation_id, run_id)
    saved = None
    loader = getattr(store, "get_thinking_selection", None)
    if loader is not None:
        saved = ThinkingSelection.load(loader(run_id, user_id, conversation_id))
    if saved is None and marker is not None:
        saved = from_bound(marker.get(FIELD), user_id, conversation_id, run_id)
    if saved is not None and (item is None or saved.input_id == item["client_msg_id"]):
        return saved, "run_snapshot"

    segment = messages
    fields: dict[str, Any] = {}
    input_id = ""
    if item is not None:
        input_id = item["client_msg_id"]
        fields = item["payload"].get("metadata") or {}
        frozen = ThinkingSelection.load(fields.get(FIELD))
        if frozen is not None and frozen.input_id == input_id:
            return frozen, "accepted_input"
        # The receipt is joined to a canonical message; only use LLM records
        # after that exact input (not an earlier selection in the same run).
        anchor = next(
            (i for i in range(len(messages) - 1, -1, -1) if messages[i].get("_msg_id") == item["message_id"]),
            None,
        )
        segment: Sequence[dict[str, Any]] = messages[anchor + 1:] if anchor is not None else []

    for msg in segment:
        if msg.get("run_id") != run_id or msg.get("role") != "assistant":
            continue
        metadata: dict[str, Any] = msg.get("metadata") or {}
        llm: dict[str, Any] = metadata.get("llm") or {}
        model = llm.get("model")
        if not isinstance(model, str) or not model or "thinking" not in llm:
            continue
        # Older input snapshots did not record the effective model, but a
        # same-run LLM record verifies it without consulting today's UI choice.
        if "thinking_strength" in fields and fields["thinking_strength"] is not None:
            return capture(model, fields, input_id=input_id), "legacy_accepted_choice"
        legacy = ThinkingSelection.load({"version": 1, "model": model,
            "supplied": "thinking_strength" in fields, "requested": None,
            "thinking": llm["thinking"], "input_id": input_id})
        if legacy is not None:
            return legacy, "legacy_run_llm"
    return None, "unverifiable_original_choice"
