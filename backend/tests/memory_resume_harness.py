"""记忆定格 × 真实续起入口的回归 harness（只在服务器上跑，TestSandbox 隔离）。

驱动真实 ``/api/conversations/{cid}/chat_v2`` → ask_user_question 挂起 → 真实
``/ask/answer`` → 服务端自起 resume run 的整条链路；LLM 是脚本化替身（记录每次请求的
system），零真实模型、零外部副作用。断言：

  valid_snapshot    同进程续起：沿用挂起前定格的记忆（挂起后后台改了记忆也不变）
  missing_snapshot  进程内暂存被清空（模拟热重载 / 换 worker）：不停 run，按当前权限现读
                    最新记忆贯通到下一次模型请求，run 正常 done
  duplicate_answer  同一挂起重复提交回应：不再起 run、不再调模型、工具结果只落一次
  unauthorized      别的用户提交回应：被拒，不调模型，挂起标记原样保留

用法：python3 backend/tests/memory_resume_harness.py
"""
import asyncio
import json
import os
import sys

os.environ["FLOPS_MEMORY_STEWARD"] = "0"
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, os.path.join(_HERE, "..", ".."))
sys.path.insert(0, os.path.join(_HERE, "..", "flops_agent", "src"))

from server_golden_harness import DEVICE_ID, _ScriptedLLM, _chunk, _tc  # noqa: E402

TEST_USER = "memory_resume_harness_test"
OTHER_USER = "memory_resume_harness_other"

_ASK = [_chunk(tool_calls=[_tc(
    0, "call_1", "ask_user_question",
    '{"questions": [{"question": "继续吗？", "options": ["是", "否"]}]}',
)])]
_DONE = [_chunk(content="Got it, continuing.")]
_ANSWER = [{"header": "确认", "question": "继续吗？", "answer": "是"}]


class _RecordingLLM(_ScriptedLLM):
    def __init__(self, scripts):
        super().__init__(scripts)
        self.systems: list = []

    async def acompletion(self, **kw):
        from agent.conversation_system.reply_recommendations import RECOMMENDATION_MODEL_KWARG

        if RECOMMENDATION_MODEL_KWARG in kw:
            async def _empty():
                if False:
                    yield None
            return _empty()
        msgs = kw.get("messages") or []
        self.systems.append(str(msgs[0].get("content") or "") if msgs else "")
        return await super().acompletion(**kw)


async def _amain() -> int:
    import httpx
    import redis as _redis
    import server
    from agent.conversation_system import run_memory_snapshot
    from agent.identity_system import storage
    from agent.llm_system import user_provider_keys as _upk
    from agent.tools import chat_dispatch
    from subsystems.user_system import user_apis as _uapis

    server.app.state.redis_user = _redis.Redis(
        host=os.getenv("FLOWSYS_REDIS_HOST", _uapis.REDIS_HOST),
        port=int(os.getenv("FLOWSYS_REDIS_PORT", _uapis.REDIS_PORT)),
        db=int(os.getenv("FLOWSYS_REDIS_DB", _uapis.REDIS_USER_DB)),
        decode_responses=False,
    )
    server._video_preview_recover_pending_on_boot = lambda r: None
    server.startup_event()
    _upk.set_user_provider_key(TEST_USER, "deepseek", "sk-memory-harness-fake")
    server._suggest_conversation_title_sync = lambda *a, **k: (False, "", None)
    who = {"uid": TEST_USER}
    server.app.dependency_overrides[server.get_current_user_id] = lambda: who["uid"]
    r = server.redis_client_user
    failures: list = []

    def check(name, cond, detail=""):
        print(f"  [{'OK' if cond else 'FAIL'}] {name}{(' - ' + detail) if detail and not cond else ''}")
        if not cond:
            failures.append(name)

    def put_memory(text):
        storage.set_agentf_text(r, TEST_USER, "default/MEMORY.md", text)

    def run_meta(cid):
        rid = server._chatv2_store.get_latest_run_id(TEST_USER, cid)
        m = server._chatv2_store.get_meta(rid) if rid else None
        return rid, (m.status if m is not None else "")

    def pending(cid):
        return server._get_pending_user_interaction(TEST_USER, cid)

    def tool_results(cid):
        conv = server.hybrid_store.load_merged_conversation(r, TEST_USER, cid) or {}
        return [m for m in conv.get("messages", []) if m.get("role") == "tool" and m.get("tool_call_id") == "call_1"]

    async def settle(seconds=2.0):
        await asyncio.sleep(seconds)
        for _ in range(100):
            rid = server._chatv2_store.get_latest_run_id(TEST_USER, cur["cid"])
            m = server._chatv2_store.get_meta(rid) if rid else None
            if m is None or m.status not in ("running", "resuming"):
                return
            await asyncio.sleep(0.2)

    cur = {"cid": ""}
    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://harness", timeout=60.0) as client:
        H = {"X-Flops-Device-Id": DEVICE_ID}

        async def suspended_conversation(llm, memory):
            put_memory(memory)
            chat_dispatch.set_llm_stream_client(llm)
            resp = await client.post("/api/conversations", json={}, headers=H)
            resp.raise_for_status()
            cid = resp.json()["id"]
            cur["cid"] = cid
            llm.run_ctx = {"server": server, "user_id": TEST_USER, "conversation_id": cid}
            async with client.stream("POST", f"/api/conversations/{cid}/chat_v2",
                                     json={"message": "memory harness", "device_id": DEVICE_ID}, headers=H) as s:
                s.raise_for_status()
                async for _ in s.aiter_bytes():
                    pass
            await settle()
            return cid

        async def answer(cid):
            return await client.post(f"/api/conversations/{cid}/ask/answer",
                                     json={"answers": _ANSWER, "device_id": DEVICE_ID}, headers=H)

        # ── valid_snapshot ────────────────────────────────────────────────
        print("valid_snapshot")
        llm = _RecordingLLM([_ASK, _DONE])
        cid = await suspended_conversation(llm, "定格前记忆-ALPHA")
        check("first request carries memory", "定格前记忆-ALPHA" in (llm.systems or [""])[0])
        check("suspended", bool(pending(cid)))
        put_memory("挂起后记忆-BETA")
        rr = await answer(cid)
        await settle(3.0)
        check("answer accepted", rr.status_code < 300, str(rr.status_code))
        check("resume reached next model request", len(llm.systems) == 2, str(len(llm.systems)))
        check("resume reuses frozen memory",
              len(llm.systems) == 2 and "定格前记忆-ALPHA" in llm.systems[1] and "挂起后记忆-BETA" not in llm.systems[1])
        check("resume run done", run_meta(cid)[1] == "done", run_meta(cid)[1])

        # ── missing_snapshot (+ duplicate_answer on the same conversation) ──
        print("missing_snapshot")
        llm = _RecordingLLM([_ASK, _DONE])
        cid = await suspended_conversation(llm, "挂起前记忆-GAMMA")
        put_memory("最新记忆-DELTA")
        run_memory_snapshot._parked.clear()          # 模拟热重载 / 换 worker：进程内暂存丢失
        rr = await answer(cid)
        await settle(3.0)
        check("answer accepted", rr.status_code < 300, str(rr.status_code))
        check("resume reached next model request", len(llm.systems) == 2, str(len(llm.systems)))
        check("resume reads latest live memory",
              len(llm.systems) == 2 and "最新记忆-DELTA" in llm.systems[1] and "挂起前记忆-GAMMA" not in llm.systems[1])
        check("resume run done (no failure)", run_meta(cid)[1] == "done", run_meta(cid)[1])
        check("tool result recorded once", len(tool_results(cid)) == 1, str(len(tool_results(cid))))
        check("suspension cleared", not pending(cid))

        print("duplicate_answer")
        rid_before = run_meta(cid)[0]
        rr2 = await answer(cid)
        await settle(2.0)
        check("no extra model call", len(llm.systems) == 2, str(len(llm.systems)))
        check("no new run", run_meta(cid)[0] == rid_before)
        check("tool result still once", len(tool_results(cid)) == 1, str(len(tool_results(cid))))
        print(f"    (duplicate answer HTTP {rr2.status_code})")

        # ── unauthorized ──────────────────────────────────────────────────
        print("unauthorized")
        llm = _RecordingLLM([_ASK, _DONE])
        cid = await suspended_conversation(llm, "授权记忆-EPS")
        rid_before, status_before = run_meta(cid)
        who["uid"] = OTHER_USER
        try:
            rr = await answer(cid)
        finally:
            who["uid"] = TEST_USER
        await settle(2.0)
        check("other user's answer rejected", rr.status_code >= 400, str(rr.status_code))
        check("no model call", len(llm.systems) == 1, str(len(llm.systems)))
        check("suspension intact", bool(pending(cid)))
        check("suspended run terminal state unchanged",
              run_meta(cid) == (rid_before, status_before) and status_before == "suspended", str(run_meta(cid)))

    print("PASSED" if not failures else f"FAILED: {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    from scripts.test_sandbox import TestSandbox
    with TestSandbox():
        sys.exit(asyncio.new_event_loop().run_until_complete(_amain()))
