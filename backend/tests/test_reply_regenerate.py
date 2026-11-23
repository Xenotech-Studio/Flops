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


def test_anchorless_latest_turn_keeps_background_trigger_event():
    event = msg(
        "event", "user", isMeta=True, kind="task_event", arrival="trigger",
        task_event={"task_id": "t1"},
    )
    session = FlopsSession("test-latest", messages=[msg("u0", "user"), msg("a0"), event, msg("a1")])
    session.rewind_to_latest_turn()
    assert [m["_msg_id"] for m in session.messages] == ["u0", "a0", "event"]

    injected = msg(
        "event-inj", "user", isMeta=True, kind="task_event", arrival="injection",
        task_event={"task_id": "t2"},
    )
    s_inj = FlopsSession("test-latest-inj", messages=[msg("u0", "user"), msg("a0"), injected, msg("a1")])
    s_inj.rewind_to_latest_turn()
    assert [m["_msg_id"] for m in s_inj.messages] == ["u0"]

    with pytest.raises(MessageNotFound):
        FlopsSession("test-latest-empty", messages=[msg("a0")]).rewind_to_latest_turn()


def test_cloud_completion_waking_idle_parent_persists_trigger_and_rewinds_locally(request):
    import json
    import uuid
    from types import SimpleNamespace
    import redis
    from agent.conversation_system import flops_runner
    from agent.conversation_system.data import completions, conversation, message
    from agent.conversation_system.flops_database import FlopsDatabase

    r = redis.Redis(unix_socket_path=request.config._flops_test_redis_socket, decode_responses=True)
    uid = "test-cloud-trigger-" + uuid.uuid4().hex
    parent, child = "parent-" + uuid.uuid4().hex, "child-" + uuid.uuid4().hex
    conversation.save_conversation({"id": parent, "user_id": uid, "title": "p", "encrypted": False})
    conversation.save_conversation({"id": child, "user_id": uid, "title": "c", "encrypted": False})
    r.set(f"conversation:{uid}:{parent}", json.dumps({"id": parent, "user_id": uid, "encrypted": False}))
    r.set(f"conversation:{uid}:{child}", json.dumps({"id": child, "user_id": uid, "encrypted": False}))
    message.save_message({"_msg_id": "u0", "_msg_index": 0, "conversation_id": parent, "user_id": uid,
                          "role": "user", "content": "delegate", "arrival": "trigger"})
    message.save_message({"_msg_id": "a0", "_msg_index": 1, "conversation_id": parent, "user_id": uid,
                          "role": "assistant", "content": "delegated", "run_id": "r0"})
    message.save_message({"_msg_id": "ca0", "_msg_index": 0, "conversation_id": child, "user_id": uid,
                          "role": "assistant", "content": "child result", "run_id": "cr0"})
    completions.capture(uid, child, "cr0", "done", recipients=[parent])

    db = FlopsDatabase(r)
    session = FlopsSession(parent, owner_id=uid, messages=db.load_messages(parent, owner_id=uid),
                           meta=db.load_meta(parent, owner_id=uid))
    runner = SimpleNamespace(user_id=uid, conversation_id=parent, chat_run_id="r1", session=session, keys={})
    runner._deliver_durable_input = flops_runner.FlopsRunner._deliver_durable_input.__get__(runner)
    prev_redis = flops_runner.redis_clients.redis_client_user
    flops_runner.redis_clients.redis_client_user = r
    try:
        delivered = flops_runner.FlopsRunner._pop_send_queue_head_as_trigger(runner)
    finally:
        flops_runner.redis_clients.redis_client_user = prev_redis

    assert len(delivered) == 1
    assert delivered[0]["arrival"] == "trigger"
    reloaded = db.load_messages(parent, owner_id=uid)
    assert reloaded[-1]["arrival"] == "trigger"
    reloaded.append({"_msg_id": "a1", "role": "assistant", "content": "summary", "run_id": "r1"})
    after_session = FlopsSession(parent, owner_id=uid, messages=reloaded)
    after_session.rewind_to_reply("a1")
    assert [m["_msg_id"] for m in after_session.messages] == ["u0", "a0", delivered[0]["_msg_id"]]

