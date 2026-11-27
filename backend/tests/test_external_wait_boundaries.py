"""Go-live boundaries for external waits: lease recovery clock, outbox dedup under
concurrency/restart, registration never wakes, encrypted retention. Isolated DBs only."""
import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

from test_external_wait import (  # noqa: F401  (pytest fixture import)
    UID, authorize, bearer, claimed, client, env, make_conv, receipts, run, settle,
)


def queued_ids(env, cid):
    return [json.loads(x).get("notification_id") for x in env.r.lrange(f"pending_task_events:{UID}:{cid}", 0, -1)]


def spawn_counter(env, monkeypatch):
    calls = []
    real = env.server._maybe_spawn_background_run_for_task

    async def counted(uid, cid, *a, **k):
        if cid in env.created:
            calls.append(cid)
        return await real(uid, cid, *a, **k)
    monkeypatch.setattr(env.server, "_maybe_spawn_background_run_for_task", counted)
    return calls


def set_busy(env, monkeypatch, cid, busy):
    meta = json.loads(env.r.get(f"conversation:{UID}:{cid}"))
    if busy:
        meta["active_chat_v2_run_id"] = "run-live"
    else:
        meta.pop("active_chat_v2_run_id", None)
    env.r.set(f"conversation:{UID}:{cid}", json.dumps(meta))

    class Live:
        async def is_active(self):
            return True

    async def get_run(uid, c, rid):
        return Live() if rid == "run-live" else None
    monkeypatch.setattr(env.server, "_chat_v2_get_run", get_run)
    monkeypatch.setattr(env.server, "_bg_reap_zombie_active_run", AsyncMock(return_value=False))


def lease_of(wait_id):
    from infra.sqlite import get_conn
    row = get_conn().execute("SELECT lease_expires_at, max_deadline, state FROM external_wait WHERE id=?",
                             (wait_id,)).fetchone()
    return float(row["lease_expires_at"]), float(row["max_deadline"]), row["state"]


# ── lease recovery ──────────────────────────────────────────────────────────

def test_recovery_credits_only_real_downtime_once_and_never_past_deadline(env):
    cid = make_conv(env)
    x = env.xdata

    async def main():
        async with client(env) as c:
            _, live = await claimed(env, c, cid, request_id="live", lease_seconds=30, max_duration_seconds=120)
            _, dead = await claimed(env, c, cid, request_id="dead", lease_seconds=30)
            _, capped = await claimed(env, c, cid, request_id="cap", lease_seconds=60, max_duration_seconds=60)
        from infra.sqlite import get_conn
        t0 = x.now_ts()
        # First boot ever: nothing recorded → no credit.
        assert x.recover_after_restart(t0)["credited"] == 0
        get_conn().execute("UPDATE external_wait SET lease_expires_at=? WHERE id=?", (t0 - 5, dead["wait_id"]))
        base_live = lease_of(live["wait_id"])[0]
        # Server down for 20 s after its last tick at t0.
        info = x.recover_after_restart(t0 + 20)
        assert info["downtime_seconds"] == 20
        assert abs(lease_of(live["wait_id"])[0] - (base_live + 20)) < 1e-6
        assert lease_of(dead["wait_id"])[0] == t0 - 5          # already lapsed while up: not revived
        cap_lease, cap_deadline, _ = lease_of(capped["wait_id"])
        assert cap_lease <= cap_deadline                      # never past max_deadline
        # Restart storm: each restart credits only its own gap, repeated calls credit nothing.
        assert x.recover_after_restart(t0 + 20)["downtime_seconds"] == 0
        x.recover_after_restart(t0 + 21)
        assert abs(lease_of(live["wait_id"])[0] - (base_live + 21)) < 1e-6
        for _ in range(5):
            x.recover_after_restart(t0 + 21)
        assert abs(lease_of(live["wait_id"])[0] - (base_live + 21)) < 1e-6
        # Clock moved backwards: no credit, clock is not rewound.
        assert x.recover_after_restart(t0 - 100)["downtime_seconds"] == 0
        assert abs(lease_of(live["wait_id"])[0] - (base_live + 21)) < 1e-6
        # Live ticks advance the clock, so a later restart credits only time after the last tick.
        x.touch_clock(t0 + 50)
        x.recover_after_restart(t0 + 52)
        assert abs(lease_of(live["wait_id"])[0] - (base_live + 23)) < 1e-6
    run(main())


def test_startup_recovery_precedes_request_settlement(env):
    """A request right after restart must not expire a wait before downtime is credited."""
    cid = make_conv(env)
    x = env.xdata

    async def main():
        async with client(env) as c:
            _, w = await claimed(env, c, cid, lease_seconds=30)
            from infra.sqlite import get_conn
            # Pretend the outage made the stored lease look overdue "now".
            get_conn().execute("UPDATE external_wait SET lease_expires_at=? WHERE id=?",
                               (x.now_ts() - 1, w["wait_id"]))
            x.touch_clock(x.now_ts() - 11)
            await env.server._external_wait_recover_on_startup()
            st = await c.get(f"/api/external-waits/{w['wait_id']}", headers=bearer(w["wait_token"]))
            assert st.json()["state"] == "active"
    run(main())


# ── outbox dedup under concurrency / restart ────────────────────────────────

def test_concurrent_and_replayed_delivery_one_copy_one_wake(env, monkeypatch):
    cid = make_conv(env)
    from subsystems.external_wait_system import api as xapi

    async def main():
        async with client(env) as c:
            _, w = await claimed(env, c, cid)
            monkeypatch.setattr(xapi, "_dispatch", AsyncMock())   # 2xx committed, delivery lost
            await c.post(f"/api/external-waits/{w['wait_id']}/complete", headers=bearer(w["wait_token"]),
                         json={"completion_id": "c", "outcome": "succeeded"})
        eid = f"xwait:{w['wait_id']}:terminal"
        # Many deliverers at once (as if several workers/reconcilers), bypassing the in-process guard.
        await asyncio.gather(*[env.server._external_wait_deliver_locked(eid) for _ in range(8)])
        await env.server._external_wait_reconcile_once()
        await env.server._external_wait_reconcile_once()
        assert len(env.wakes) == 1
        assert receipts(env, cid).count(f"task-event-{eid}") == 1
        assert env.xdata.outbox_get(eid)["state"] == "delivered"
    run(main())


def test_atomic_push_once_across_threads(env):
    from agent.conversation_system.store import push_pending_task_event_once
    cid = make_conv(env)
    results = []
    payload = {"kind": "external_wait", "notification_id": "xwait:t:terminal", "wake": True}
    threads = [threading.Thread(target=lambda: results.append(push_pending_task_event_once(env.r, UID, cid, payload)))
               for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1 and queued_ids(env, cid) == ["xwait:t:terminal"]


def test_busy_run_that_ends_without_consuming_is_woken_once_later(env, monkeypatch):
    cid = make_conv(env)
    spawns = spawn_counter(env, monkeypatch)

    async def main():
        async with client(env) as c:
            _, w = await claimed(env, c, cid)
            set_busy(env, monkeypatch, cid, True)
            await c.post(f"/api/external-waits/{w['wait_id']}/complete", headers=bearer(w["wait_token"]),
                         json={"completion_id": "b", "outcome": "succeeded"})
            await settle(env)
            for _ in range(3):
                await env.server._external_wait_reconcile_once()
            assert env.wakes == [] and spawns == []              # busy: never woken
            set_busy(env, monkeypatch, cid, False)               # run ended, no further tool step
            await env.server._external_wait_reconcile_once()
            assert len(env.wakes) == 1
            for _ in range(3):
                await env.server._external_wait_reconcile_once()
            assert len(env.wakes) == 1
            assert env.xdata.outbox_get(f"xwait:{w['wait_id']}:terminal")["state"] == "delivered"
    run(main())


# ── registration never opens a run ──────────────────────────────────────────

def test_registration_receipt_never_opens_or_extends_a_run(env, monkeypatch):
    cid = make_conv(env)
    spawns = spawn_counter(env, monkeypatch)

    async def main():
        async with client(env) as c:
            set_busy(env, monkeypatch, cid, True)
            _, w = await claimed(env, c, cid)
            eid = f"xwait:{w['wait_id']}:registered"
            assert queued_ids(env, cid) == [eid] and receipts(env, cid) == []
            # The framework Inbox only hands task events to a run at a tool-step boundary, never at
            # turn end: the receipt cannot make a finishing run take another model step.
            from agent.conversation_system.inbox import FlopsInbox
            session = SimpleNamespace(owner_id=UID, session_id=cid)
            assert await FlopsInbox().poll(session, "turn") == []
            assert [m["_msg_id"] for m in await FlopsInbox().poll(session, "step")] == ["task-event-" + eid]
            set_busy(env, monkeypatch, cid, False)
            for t in (0, 40, 80):
                await env.server._external_wait_reconcile_once(env.xdata.now_ts() + t)
            assert spawns == [] and env.wakes == []
            assert receipts(env, cid) == ["task-event-" + eid]   # published quietly once idle
            # Every other wake trigger sees no wakeable event either.
            await env.server._maybe_spawn_background_run_for_task(UID, cid)
            assert env.wakes == []
    run(main())


def test_encrypted_registration_with_another_keyed_trigger_does_not_wake(env, monkeypatch):
    cid = make_conv(env, encrypted=True)

    async def main():
        async with client(env) as c:
            await claimed(env, c, cid)
            # Even a trigger that brings a key does not start a run for a registration alone.
            await env.server._maybe_spawn_background_run_for_task(UID, cid, "k-conv-wire", None)
            assert env.wakes == []
    run(main())


# ── encrypted / keyless retention ───────────────────────────────────────────

def test_encrypted_keyless_retains_no_site_text_and_attempts_once(env, monkeypatch):
    monkeypatch.setenv("FLOPS_EXTERNAL_WAIT_HEARTBEAT_MIN_INTERVAL_SECONDS", "1")
    cid = make_conv(env, encrypted=True)
    spawns = spawn_counter(env, monkeypatch)
    site_text = ["机密任务名", "机密说明", "进度标签机密", "机密摘要", "secret-data", "https://site.test/secret"]

    async def main():
        async with client(env) as c:
            _, w = await claimed(env, c, cid, title=site_text[0], description=site_text[1])
            await asyncio.sleep(1.05)
            hb = await c.post(f"/api/external-waits/{w['wait_id']}/heartbeat", headers=bearer(w["wait_token"]),
                              json={"progress": {"percent": 50, "label": site_text[2]}})
            assert hb.status_code == 200
            done = await c.post(f"/api/external-waits/{w['wait_id']}/complete", headers=bearer(w["wait_token"]),
                                json={"completion_id": "e", "outcome": "succeeded", "summary": site_text[3],
                                      "result": {"data": {"k": site_text[4]}, "url": site_text[5], "ref": "res-1"}})
            assert done.json()["result_body"] == "not_retained"
            await settle(env)
            for t in (0, 40, 80, 120):
                await env.server._external_wait_reconcile_once(env.xdata.now_ts() + t)
        assert len(spawns) == 1 and env.wakes == []      # one attempt (SKIP, no key), no spin, no run
        from infra.sqlite import get_conn
        stored = json.dumps([dict(r) for r in get_conn().execute("SELECT * FROM external_wait")], ensure_ascii=False)
        stored += json.dumps([dict(r) for r in get_conn().execute("SELECT * FROM external_wait_outbox")], ensure_ascii=False)
        stored += json.dumps(env.r.lrange(f"pending_task_events:{UID}:{cid}", 0, -1), ensure_ascii=False)
        for text in site_text:
            assert text not in stored, text
        assert "res-1" in stored and "https://shop.example.test" in stored  # opaque ref + origin only
        assert queued_ids(env, cid) == [f"xwait:{w['wait_id']}:registered", f"xwait:{w['wait_id']}:terminal"]
        assert not env.r.smembers(f"running_bg_tasks:{UID}:{cid}")
    run(main())
