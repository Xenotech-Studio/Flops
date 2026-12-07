"""The owner can signal the website, and only the website reports completion."""

import secrets

import pytest

from subsystems.external_wait_system import data, service


def test_site_signal_is_scoped_and_idempotent():
    now = data.now_ts()
    owner = "site-control-owner-test"
    cid = "site-control-conversation-test"
    origin = "https://site-control.example.test"
    authorization, _ = service.authorize(owner, {
        "mode": "backend", "conversation_id": cid, "origin": origin,
        "title": "Site control test", "lease_seconds": 60, "max_duration_seconds": 180,
    }, now=now, encrypted=False)
    secret = secrets.token_urlsafe(32)
    registered, events = service.register(authorization["claim_code"], secret, now=now, client_finish=True)
    wait_id = registered["wait_id"]
    assert registered["finish_requested"] is False
    assert events == [data.event_id_for(wait_id, "registered")]
    token_hash = service.parse_bearer("Bearer " + registered["wait_token"])
    scope = {"user_id": owner, "conversation_id": cid, "origin": origin, "now": now + 1}
    for mismatch in ({"user_id": "other-account-test"}, {"conversation_id": "other-conversation-test"},
                     {"origin": "https://other.example.test"}):
        assert data.site_control(**{**scope, **mismatch}) == ([], [])
        with pytest.raises(data.WaitError) as error:
            data.site_control(**{**scope, **mismatch}, wait_id=wait_id)
        assert error.value.status == 404

    with pytest.raises(data.WaitError) as error:
        service.register(authorization["claim_code"], secret, now=now + 1)
    assert error.value.status == 409

    for _ in range(2):
        rows, events = data.site_control(**scope, wait_id=wait_id)
        assert not events
        assert rows[0]["state"] == "active"
        assert rows[0]["finish_requested"] is True

    status, _ = data.status(wait_id=wait_id, token_hash=token_hash, now=now + 2)
    assert status["finish_requested"] is True
    completed, events = service.complete(wait_id, token_hash, {
        "completion_id": "completed-by-site", "outcome": "succeeded",
    }, now=now + 3)
    assert completed["state"] == "succeeded"
    assert events == [data.event_id_for(wait_id, "terminal")]
    rows, events = data.site_control(**{**scope, "now": now + 4}, wait_id=wait_id)
    assert rows[0]["state"] == "succeeded"
    assert not events
