import json
from unittest.mock import Mock

from agent.conversation_system import cloud_background


def test_background_projection_exposes_the_live_run_start_without_replacing_wait_start(monkeypatch):
    wait_start = "2026-12-04T00:00:00+00:00"
    run_start = "2026-12-04T00:10:00+00:00"
    records = [{"kind": "flops", "session_id": "child", "notification_waits": {"parent": {"started_at": wait_start}}}]
    monkeypatch.setattr(cloud_background, "list_subagent_sessions", lambda *_args, **_kwargs: records)
    meta = {
        "subagent_spawner_conversation_id": "parent",
        "subagent_track": "notify",
        "active_chat_v2_run_id": "run-1",
        "active_chat_v2_run_started_at": run_start,
    }
    redis_stub = Mock()
    redis_stub.get.side_effect = lambda _key: json.dumps(meta)
    redis_stub.exists.return_value = True

    def project(status):
        return cloud_background.waiting_projection(
            redis_stub, "fixture", work_state=lambda _cid, _meta: {"status": status}
        )["parent"]["flops:child"]

    assert project("running")["runStartedAt"] == run_start
    assert project("running")["startedAt"] == wait_start
    assert "runStartedAt" not in project("queued")
    assert "runStartedAt" not in project("waiting_key")
    next_start = "2026-12-04T00:12:00+00:00"
    meta.update(active_chat_v2_run_id="run-2", active_chat_v2_run_started_at=next_start)
    assert project("running")["runStartedAt"] == next_start
    del meta["active_chat_v2_run_started_at"]
    assert "runStartedAt" not in project("running")
