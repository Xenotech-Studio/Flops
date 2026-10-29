"""Stable assistant identities resolve complete rounds independently of windows."""

from copy import deepcopy

import pytest
from fastapi import HTTPException
from flops_agent.entities.session import MessageNotFound, TruncationNeedsConsent

from agent.conversation_system.flops_session import FlopsSession
from agent.conversation_system.request_intent import parse_chat_request


def msg(mid, role="assistant", **extra):
    return {"_msg_id": mid, "role": role, "content": mid, **extra}


def test_reply_rewinds_whole_turn_across_resumed_runs_and_ignores_injections():
    history = [
        msg("older", "user"),
        msg("old-reply", run_id="old"),
        msg("trigger", "user", arrival="trigger"),
        msg("a1", run_id="first"),
        msg("injected", "user", arrival="injection"),
        msg(
            "event-injected",
            "user",
            isMeta=True,
            kind="task_event",
            task_event={"task_id": "t"},
            arrival="injection",
        ),
        msg("a2", run_id="resumed"),
    ]
    session = FlopsSession("test-reply", messages=deepcopy(history))
    session.rewind_to_reply("a2")
    assert session.messages == history[:3]
    assert session.user_turns() == [0, 2]


def test_reply_to_task_event_uses_event_boundary_not_earlier_user():
    event = msg(
        "event", "user", isMeta=True, kind="task_event", task_event={"task_id": "same"}
    )
    session = FlopsSession(
        "test-reply", messages=[msg("u", "user"), msg("old"), event, msg("a")]
    )
    session.rewind_to_reply("a")
    assert session.messages[-1] == event


def test_older_reply_requires_consent_for_actual_deleted_user_turns():
    history = [
        msg("u", "user"),
        msg("a"),
        msg("injected", "user", arrival="injection"),
        msg("trigger", "user", arrival="trigger"),
        msg("last"),
    ]
    session = FlopsSession("test-reply", messages=deepcopy(history))
    with pytest.raises(TruncationNeedsConsent) as exc:
        session.rewind_to_reply("a")
    assert exc.value.dropped_user_messages == 1
    assert session.messages == history
    session.rewind_to_reply("a", consent=True)
    assert session.messages == history[:1]


@pytest.mark.parametrize("anchor", ["missing", "foreign-reply", "user", "tool"])
def test_wrong_or_non_assistant_id_never_falls_back_to_last_turn(anchor):
    history = [msg("user", "user"), msg("a"), msg("tool", "tool")]
    session = FlopsSession("test-reply", messages=deepcopy(history))
    with pytest.raises(MessageNotFound):
        session.rewind_to_reply(anchor, consent=True)
    assert session.messages == history


def test_reply_without_any_replayable_input_fails_without_truncating():
    session = FlopsSession("test-reply", messages=[msg("a")])
    with pytest.raises(MessageNotFound, match="没有可重答"):
        session.rewind_to_reply("a")
    assert len(session.messages) == 1


@pytest.mark.parametrize(
    "extra",
    [
        {"after_user_index": 0},
        {"regenerate_after_message_id": "event"},
        {"regenerate_after_task_id": "task"},
        {"message": "edit"},
        {"regenerate": False},
    ],
)
def test_reply_anchor_rejects_mixed_intents(extra):
    req = parse_chat_request(
        {"regenerate": True, "regenerate_reply_message_id": "reply", **extra},
        device_header=None,
    )
    with pytest.raises(HTTPException) as exc:
        req.validate()
    assert exc.value.status_code == 400


def test_reply_anchor_parses_and_preserves_consent():
    req = parse_chat_request(
        {
            "regenerate": True,
            "regenerate_reply_message_id": " reply ",
            "confirm_non_latest_regenerate": True,
        },
        device_header=None,
    )
    req.validate()
    assert req.regenerate_reply_message_id == "reply"
    assert req.confirm_truncate


@pytest.mark.parametrize("extra", [{"arrival": "injection"}, {"isMeta": True}])
def test_user_id_rejects_non_independent_input(extra):
    session = FlopsSession("test-user-id", messages=[msg("u", "user", **extra)])
    with pytest.raises(MessageNotFound):
        session.rewind_to_user_message("u")


def test_user_id_empty_reply_and_historical_consent():
    history = [msg("u", "user"), msg("a"), msg("new", "user", arrival="trigger")]
    session = FlopsSession("test-user-id", messages=deepcopy(history))
    session.rewind_to_user_message("new")
    assert session.messages == history
    with pytest.raises(TruncationNeedsConsent):
        session.rewind_to_user_message("u")
    session.rewind_to_user_message("u", consent=True)
    assert session.messages == history[:1]
    with pytest.raises(MessageNotFound):
        session.rewind_to_user_message("foreign")


@pytest.mark.parametrize("other", ["regenerate_reply_message_id", "regenerate_after_message_id", "regenerate_after_task_id", "after_user_index"])
def test_user_id_is_mutually_exclusive(other):
    req = parse_chat_request({"regenerate": True, "regenerate_user_message_id": "u", other: 0 if other == "after_user_index" else "x"}, device_header=None)
    with pytest.raises(HTTPException):
        req.validate()


def test_user_id_parses_edit_and_consent():
    req = parse_chat_request({"regenerate": True, "regenerate_user_message_id": " u ", "message": "edited", "confirm_non_latest_regenerate": True}, device_header=None)
    req.validate()
    assert req.regenerate_user_message_id == "u"
    assert req.message == "edited"
    assert req.confirm_truncate
