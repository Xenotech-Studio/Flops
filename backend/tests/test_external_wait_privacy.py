"""Release gate: synthetic data only, temporary SQLite and Redis."""
import json

import pytest

from test_external_wait import UID, authorize, bearer, claimed, client, env, make_conv, run


@pytest.mark.parametrize("mode", ["backend", "frontend"])
@pytest.mark.parametrize("change", ["encrypt_conversation", "bind_encrypted_agent"])
def test_wait_protection_drift(env, monkeypatch, mode, change):
    from agent.conversation_system.store import patch_conversation_root_meta
    from agent.identity_system.storage import _agent_record_key
    from subsystems.external_wait_system import api
    from infra.sqlite import get_conn

    cid = make_conv(env)

    async def main():
        async with client(env) as c:
            if mode == "backend":
                _, receipt = await claimed(env, c, cid)
                path = "/api/external-waits"
                headers = bearer(receipt["wait_token"])
            else:
                receipt = (await authorize(c, cid, mode=mode)).json()
                path = "/api/cobrowser/waits"
                headers = bearer("fixture")

            if change == "encrypt_conversation":
                patch = {"encrypted": True, "k_conv_blob": "synthetic-wrapped-conversation-key"}
            else:
                agent_id = "fixture-protected"
                env.r.set(_agent_record_key(UID, agent_id), json.dumps({
                    "encrypted": True, "k_agent_blob": "synthetic-wrapped-agent-key"
                }))
                patch = {"bound_agent_id": agent_id}

            assert patch_conversation_root_meta(env.r, f"conversation:{UID}:{cid}", patch)
            assert env.server._external_wait_conversation_probe(UID, cid) is True

            async def hold_dispatch(events):
                pass

            monkeypatch.setattr(api, "_dispatch", hold_dispatch)
            wait_id = receipt["wait_id"]
            marker = "synthetic-private-result-body"
            response = await c.post(f"{path}/{wait_id}/complete", headers=headers, json={
                "completion_id": "release-gate", "outcome": "succeeded",
                "summary": marker, "result": {"ref": "fixture-result"}
            })
            assert response.status_code == 200
            row = get_conn().execute("SELECT payload FROM external_wait_outbox WHERE event_id=?",
                                     (f"xwait:{wait_id}:terminal",)).fetchone()
            retained = marker in row["payload"]
            assert (response.json()["result_body"], retained) == ("not_retained", False)

    run(main())
