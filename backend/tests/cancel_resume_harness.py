"""打断 × 热重载续跑的回归 harness（只在服务器上跑，TestSandbox 隔离）。

驱动真实 ``chat_v2`` 起 run → 模型流挂住时模拟热重载（框架 shutdown 打 interrupted
标记 + 取消驱动任务 + 进程内句柄消失）→ 真实启动恢复 ``runtime.recover`` 调度续跑。
LLM 是脚本化替身，零真实模型、零外部副作用。

  control           没人打断：续跑照常调到模型，run 正常 done
  cancel_at_gate    续跑还在准入处排队（进程内还没有句柄）时用户点停：续跑不得再调模型，
                    run 落 stopped、退出待恢复集合（再重载一次也不会被捞起来）
  cancel_pre_handle 续跑已过准入、句柄登记前用户点停：同上，不得复活

用法：python3 backend/tests/cancel_resume_harness.py
"""
import asyncio
import os
import sys
from contextlib import AsyncExitStack

os.environ["FLOPS_MEMORY_STEWARD"] = "0"
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, os.path.join(_HERE, "..", ".."))
sys.path.insert(0, os.path.join(_HERE, "..", "flops_agent", "src"))

from server_golden_harness import DEVICE_ID, _ScriptedLLM, _chunk  # noqa: E402

TEST_USER = "cancel_resume_harness_test"
_BLOCK = "__block__"
_DONE = [_chunk(content="Resumed and finished.")]


class _CountingLLM(_ScriptedLLM):
    """``_BLOCK`` 步一直挂住（模拟重载瞬间模型还在流）；其余照脚本回放。"""

    def __init__(self, scripts):
        super().__init__(scripts)
        self.calls = 0
        self.entered = asyncio.Event()

    async def acompletion(self, **kw):
        from agent.conversation_system.reply_recommendations import RECOMMENDATION_MODEL_KWARG

        if RECOMMENDATION_MODEL_KWARG in kw:
            async def _empty():
                if False:
                    yield None
            return _empty()
        self.calls += 1
        if self._i < len(self._scripts) and self._scripts[self._i] == _BLOCK:
            self._i += 1
            self.entered.set()
            await asyncio.Event().wait()
        return await super().acompletion(**kw)


async def _amain() -> int:
    import httpx
    import redis as _redis
    import server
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
    _upk.set_user_provider_key(TEST_USER, "deepseek", "sk-cancel-harness-fake")
    server._suggest_conversation_title_sync = lambda *a, **k: (False, "", None)
    server.app.dependency_overrides[server.get_current_user_id] = lambda: TEST_USER
    store = server._chatv2_store
    r = server.redis_client_user
    failures: list = []

    def check(name, cond, detail=""):
        print(f"  [{'OK' if cond else 'FAIL'}] {name}{(' - ' + str(detail)) if detail and not cond else ''}")
        if not cond:
            failures.append(name)

    def status(rid):
        m = store.get_meta(rid)
        return m.status if m is not None else ""

    def active_pointer(cid):
        import json
        raw = r.get(f"conversation:{TEST_USER}:{cid}")
        return (json.loads(raw) if raw else {}).get("active_chat_v2_run_id")

    async def settle(rid, seconds=1.0):
        await asyncio.sleep(seconds)
        for _ in range(100):
            if status(rid) not in ("running", "resuming", "interrupted_by_reload"):
                return
            await asyncio.sleep(0.1)

    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://harness", timeout=60.0) as client:
        H = {"X-Flops-Device-Id": DEVICE_ID}

        async def interrupted_run(llm):
            """起一个 run，模型流挂住时模拟热重载；返回 (cid, run_id)。"""
            chat_dispatch.set_llm_stream_client(llm)
            resp = await client.post("/api/conversations", json={}, headers=H)
            resp.raise_for_status()
            cid = resp.json()["id"]
            llm.run_ctx = {"server": server, "user_id": TEST_USER, "conversation_id": cid}

            async def consume():
                async with client.stream("POST", f"/api/conversations/{cid}/chat_v2",
                                         json={"message": "cancel harness", "device_id": DEVICE_ID},
                                         headers=H) as s:
                    async for _ in s.aiter_bytes():
                        pass

            stream = asyncio.create_task(consume())
            await asyncio.wait_for(llm.entered.wait(), 30)
            run = server.runtime.runs.find(cid)
            assert run is not None
            rid = run.run_id
            # 热重载：SIGTERM 钩子打 interrupted 标记 → 事件循环收割驱动任务 → 新进程没有任何句柄。
            await server.runtime.shutdown()
            worker = run.worker_task
            worker.cancel()
            await asyncio.wait({worker}, timeout=10)
            stream.cancel()
            await asyncio.wait({stream}, timeout=10)
            server.runtime.runs.discard(run)
            assert server.runtime.runs.find(cid) is None
            return cid, rid

        def hold_gate(stack, cid):
            return stack.enter_async_context(
                server._admission_gate.admit(cid, timeout=None, slot_key=f"{TEST_USER}:{cid}"))

        async def cancel(cid):
            return await client.post(f"/api/conversations/{cid}/cancel", json={"device_id": DEVICE_ID}, headers=H)

        # ── control ───────────────────────────────────────────────────────
        print("control")
        llm = _CountingLLM([_BLOCK, _DONE])
        cid, rid = await interrupted_run(llm)
        check("interrupted marker recorded", status(rid) == "interrupted_by_reload", status(rid))
        check("pending recovery", rid in store.list_active_run_ids())
        await server.runtime.recover(server._chatv2_self_call_resume)
        await settle(rid, 2.0)
        check("resume reached the model", llm.calls == 2, llm.calls)
        check("resumed run done", status(rid) == "done", status(rid))

        print("cancel_intent_before_restart")
        llm = _CountingLLM([_BLOCK, _DONE])
        cid, rid = await interrupted_run(llm)
        # The old worker can exit after setting the shared stop key and before
        # the cancellation snapshot reaches a terminal run status.
        store.request_stop(rid)
        await server.runtime.recover(server._chatv2_self_call_resume)
        await settle(rid, 2.0)
        check("persisted stop intent prevents LLM replay", llm.calls == 1, llm.calls)
        check("stop intent made terminal", status(rid) == "stopped", status(rid))
        check("stop intent removed from recovery", rid not in store.list_active_run_ids())

        # ── cancel_at_gate ────────────────────────────────────────────────
        print("cancel_at_gate")
        llm = _CountingLLM([_BLOCK, _DONE])
        cid, rid = await interrupted_run(llm)
        async with AsyncExitStack() as stack:
            await hold_gate(stack, cid)
            await server.runtime.recover(server._chatv2_self_call_resume)
            await asyncio.sleep(0.5)          # 续跑已在准入处排队
            check("no handle while queued", server.runtime.runs.find(cid) is None)
            rc = await cancel(cid)
            check("cancel accepted", rc.status_code == 200, rc.status_code)
            check("cancel is durable (left recovery set)", rid not in store.list_active_run_ids(),
                  store.list_active_run_ids())
        await settle(rid, 2.0)
        check("resume did not reach the model", llm.calls == 1, llm.calls)
        check("run stopped", status(rid) == "stopped", status(rid))
        check("conversation pointer cleared", not active_pointer(cid), active_pointer(cid))

        # ── cancel_pre_handle ─────────────────────────────────────────────
        # 续跑过了准入、run 句柄登记之前点停：在恢复前奏里一个必经的 await 点插入 /cancel。
        print("cancel_pre_handle")
        llm = _CountingLLM([_BLOCK, _DONE])
        cid, rid = await interrupted_run(llm)
        original = server._conversation_refs.prepare_refs
        fired = {"n": 0}

        def prepare_refs_then_cancel(*a, **k):
            if not fired["n"] and a[2] == cid:
                fired["n"] += 1
                fut = asyncio.run_coroutine_threadsafe(cancel(cid), loop)
                fut.result(30)
            return original(*a, **k)

        loop = asyncio.get_running_loop()
        server._conversation_refs.prepare_refs = prepare_refs_then_cancel
        try:
            await server.runtime.recover(server._chatv2_self_call_resume)
            await settle(rid, 2.0)
        finally:
            server._conversation_refs.prepare_refs = original
        check("cancel fired inside the resume preamble", fired["n"] == 1, fired["n"])
        check("resume did not reach the model", llm.calls == 1, llm.calls)
        check("run stopped", status(rid) == "stopped", status(rid))
        check("left recovery set", rid not in store.list_active_run_ids())

    print("PASSED" if not failures else f"FAILED: {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    from scripts.test_sandbox import TestSandbox
    with TestSandbox():
        sys.exit(asyncio.new_event_loop().run_until_complete(_amain()))
