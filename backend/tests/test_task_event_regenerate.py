"""Exact event anchors and real endpoint consent replay (temporary DB/Redis only)."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from flops_agent.entities.session import MessageNotFound, TruncationNeedsConsent

from agent.conversation_system.flops_session import FlopsSession, AmbiguousTaskEvent
from agent.conversation_system.request_intent import parse_chat_request


def message(mid, role="assistant", **extra):
    return {"_msg_id": mid, "role": role, "content": mid, **extra}


def event(mid, task="same"):
    return message(mid, "user", isMeta=True, kind="task_event", task_event={"task_id": task})


def history():
    return [message("u0", "user"), event("older"), message("a0"), event("selected"),
            message("meta", "user", isMeta=True), message("injected", "user", arrival="injection"),
            message("u1", "user"), message("a1")]


def test_exact_anchor_consent_counts_actual_tail_and_retry_is_stable():
    session = FlopsSession("c", messages=history())
    before = deepcopy(session.messages)
    with pytest.raises(TruncationNeedsConsent) as exc:
        session.rewind_to_task_event(message_id="selected")
    assert exc.value.dropped_user_messages == 1
    assert exc.value.dropped == 4
    assert session.messages == before
    session.rewind_to_task_event(message_id="selected", consent=True)
    assert session.messages == before[:4]


def test_legacy_task_requires_unique_match_even_with_consent():
    session = FlopsSession("c", messages=history())
    with pytest.raises(AmbiguousTaskEvent, match="多条后台提醒"):
        session.rewind_to_task_event(task_id="same", consent=True)
    assert session.messages == history()


def test_legacy_unique_task_uses_exact_boundary_including_adjacent_meta():
    session = FlopsSession("c", messages=[event("e"), message("meta", "user", isMeta=True), message("a")])
    session.rewind_to_task_event(task_id="same")
    assert session.messages == [event("e")]


@pytest.mark.parametrize("anchor", ["missing", "foreign-conversation-id", "u0", "meta"])
def test_invalid_or_non_event_id_never_falls_back(anchor):
    session = FlopsSession("c", messages=history())
    with pytest.raises(MessageNotFound):
        session.rewind_to_task_event(message_id=anchor, consent=True)
    assert session.messages == history()


def test_event_already_last_needs_no_truncation_or_consent(monkeypatch):
    session = FlopsSession("c", messages=[message("u", "user"), event("e")])
    def forbidden(*args, **kwargs):
        pytest.fail("last event must not truncate")
    monkeypatch.setattr(session, "truncate_before", forbidden)
    assert session.rewind_to_task_event(message_id="e") == 0


@pytest.mark.parametrize("extra", [
    {"after_user_index": 0}, {"regenerate_after_task_id": "same"}, {"regenerate": False},
])
def test_request_rejects_mixed_or_non_regenerate_event_anchors(extra):
    request = parse_chat_request({"regenerate": True, "regenerate_after_message_id": "selected", **extra}, device_header=None)
    with pytest.raises(HTTPException) as exc:
        request.validate()
    assert exc.value.status_code == 400


@pytest.mark.parametrize("flag", ["confirm_non_latest_regenerate", "force_truncate"])
def test_request_parses_exact_anchor_and_confirmation_aliases(flag):
    request = parse_chat_request({"regenerate": True, "regenerate_after_message_id": " selected ",
                                  "after_user_index": None, flag: True}, device_header=None)
    request.validate()
    assert request.regenerate_after_message_id == "selected"
    assert request.confirm_truncate


@pytest.fixture
def endpoint(monkeypatch):
    """Use real routing logic; stub transport, execution and persistence, never start a run."""
    import server
    session = FlopsSession("test-event-conv", owner_id="test-event-user", messages=history(),
                           meta={"id": "test-event-conv", "user_id": "test-event-user", "encrypted": False})
    redis = SimpleNamespace(get=lambda *args: '{"encrypted":false}', llen=lambda *args: 0,
                            delete=lambda *args: 0, exists=lambda *args: True)
    monkeypatch.setattr(server, "redis_client_user", redis)
    monkeypatch.setattr(server, "unwrap_request_keys", lambda **kw: (None, None, None, None))
    monkeypatch.setattr(server, "_chat_v2_get_run", AsyncMock(return_value=None))
    monkeypatch.setattr(server, "apply_flowdoc_auth_meta", lambda *args, **kw: None)
    monkeypatch.setattr(server, "apply_client_context_meta", lambda *args, **kw: None)
    monkeypatch.setattr(server._conversation_refs, "prepare_refs", lambda *args: ([], {}))
    persisted, started = [], []
    monkeypatch.setattr(server, "persist_rewound_history", lambda s, *args, **kw: persisted.append(deepcopy(s.messages)))
    def start(s, query, **kw):
        started.append(deepcopy(s.messages))
        return SimpleNamespace()
    monkeypatch.setattr(server, "runtime", SimpleNamespace(load_session=AsyncMock(return_value=session), start=start))
    monkeypatch.setattr(server, "_sse_response", lambda stream, **kw: "started")
    monkeypatch.setattr(server, "_chat_v2_subscribe_stream", lambda *args, **kw: None)
    def send(body):
        return asyncio.run(server.chat_stream("test-event-conv", deepcopy(body), None, "test-event-user", "test-device"))
    return SimpleNamespace(send=send, session=session, persisted=persisted, started=started)


def test_endpoint_409_confirm_replays_exact_message_id(endpoint):
    body = {"regenerate": True, "regenerate_after_message_id": "selected"}
    with pytest.raises(HTTPException) as exc:
        endpoint.send(body)
    assert exc.value.status_code == 409
    assert exc.value.detail["regenerate_after_message_id"] == "selected"
    assert exc.value.detail["messages_to_drop"] == 4
    assert exc.value.detail["user_messages_to_drop"] == 1
    assert not endpoint.persisted and not endpoint.started
    assert endpoint.session.messages == history()
    assert endpoint.send({**body, "confirm_non_latest_regenerate": True}) == "started"
    assert endpoint.persisted == [history()[:4]]
    assert endpoint.started == [history()[:4]]


@pytest.mark.parametrize("anchor", ["missing", "foreign-conversation-id", "u0"])
def test_endpoint_invalid_id_is_404_without_mutation(endpoint, anchor):
    with pytest.raises(HTTPException) as exc:
        endpoint.send({"regenerate": True, "regenerate_after_message_id": anchor})
    assert exc.value.status_code == 404
    assert not endpoint.persisted and not endpoint.started
    assert endpoint.session.messages == history()


def test_endpoint_ambiguous_legacy_task_returns_readable_error(endpoint):
    with pytest.raises(HTTPException) as exc:
        endpoint.send({"regenerate": True, "regenerate_after_task_id": "same", "confirm_non_latest_regenerate": True})
    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == "ambiguous_task_event"
    assert "多条后台提醒" in exc.value.detail["message"]
    assert not endpoint.persisted and not endpoint.started
