"""内核会话活跃 run 标记 —— 单一 owner 生命周期（start 写入 / 终态守卫清除）。

背景（2026-07-23 事故）：「会话正有 run 在跑」的落盘标记曾是产品多写者维护 ——
陈旧快照全量落库把活指针擦掉，自主 run 对前端「隐身」、点继续 409。机制收进
内核后钉死四件事：

1. ``Runtime.start`` 把标记写上 ``session.meta``（宿主可改字段名）并经
   ``Database.patch_meta`` 手术落盘 —— 绝不全量 save；
2. 同 run_id 重入（进程重启 recovery 续跑）不刷新 started_at；
3. 终态守卫清除：现值是自己 → 清；指向别的活 run → 不动；指向已死 run → 一并清；
4. ``patch_meta`` 值 None = 删除字段（协议约定）。

Run: ``python3 backend/tests/test_kernel_active_run.py`` (or via pytest).
"""
import asyncio
import os
import sys
from types import SimpleNamespace

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent import AgentRuntime, InMemoryDatabase, Session  # noqa: E402


def _chunk(content=None, finish=None):
    delta = SimpleNamespace(content=content, reasoning_content=None, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish)],
                           usage=None)


class OneShotLLM:
    async def acompletion(self, **kw):
        async def _stream():
            yield _chunk(content="好了")
            yield _chunk(finish="stop")
        return _stream()


def test_patch_meta_none_removes_field():
    db = InMemoryDatabase()
    db.patch_meta("s", {"a": 1, "b": 2})
    db.patch_meta("s", {"a": None})
    assert db.load_meta("s") == {"b": 2}
    print("test_patch_meta_none_removes_field OK")


def test_start_marks_and_terminal_clears():
    db = InMemoryDatabase()
    runtime = AgentRuntime(llm=OneShotLLM(), tools=[], database=db)
    session = Session("s1", owner_id="u1",
                      messages=[{"role": "user", "content": "hi"}])

    async def _go():
        run = runtime.start(session)
        # start 同步段已写标记：内存 meta + database 手术落盘
        meta = db.load_meta("s1") or {}
        assert meta.get("active_run_id") == run.id, meta
        assert meta.get("active_run_started_at")
        assert session.meta.get("active_run_id") == run.id
        async for _ in run:
            pass
        await run.task            # drive() 收尾（含撤标）在 finish 之后
        return run

    asyncio.run(_go())
    meta = db.load_meta("s1") or {}
    assert "active_run_id" not in meta, meta
    assert "active_run_started_at" not in meta, meta
    assert "active_run_id" not in (session.meta or {})
    print("test_start_marks_and_terminal_clears OK")


def test_resume_same_run_id_preserves_started_at():
    db = InMemoryDatabase()
    runtime = AgentRuntime(llm=OneShotLLM(), tools=[], database=db)
    session = Session("s2", owner_id="u1",
                      messages=[{"role": "user", "content": "hi"}],
                      meta={"active_run_id": "run_x",
                            "active_run_started_at": "2026-01-01T00:00:00"})
    db.patch_meta("s2", dict(session.meta))
    runtime._mark_session_active_run(session, "run_x")     # 同 run 重入
    assert session.meta["active_run_started_at"] == "2026-01-01T00:00:00"
    assert (db.load_meta("s2") or {}).get("active_run_started_at") == "2026-01-01T00:00:00"
    runtime._mark_session_active_run(session, "run_y")     # 换新 run → 刷新
    assert session.meta["active_run_id"] == "run_y"
    assert session.meta["active_run_started_at"] != "2026-01-01T00:00:00"
    print("test_resume_same_run_id_preserves_started_at OK")


def test_guarded_clear_respects_concurrent_live_run():
    """迟到的旧 run 收尾，绝不误删并发新 run 的标记；陈旧死指针则一并清。"""
    db = InMemoryDatabase()
    runtime = AgentRuntime(llm=OneShotLLM(), tools=[], database=db)
    session = Session("s3", owner_id="u1")

    # 场景 A：标记属于池中仍活着的新 run → 旧 run 的清除必须缩手
    live = SimpleNamespace(id="run_new", done=False,
                           session_id="s3", owner_id="u1")
    runtime.runs.add(live)
    db.patch_meta("s3", {"active_run_id": "run_new",
                         "active_run_started_at": "t"})
    runtime._clear_session_active_run(session, "run_old")
    assert (db.load_meta("s3") or {}).get("active_run_id") == "run_new"

    # 场景 B：标记指向的 run 已死（池外 + store 判终态）→ 陈旧遗留，清
    runtime.runs.discard(live)
    store = SimpleNamespace(
        get_meta=lambda rid: SimpleNamespace(status="done"),
    )
    runtime.run_store = store
    runtime._clear_session_active_run(session, "run_old")
    meta = db.load_meta("s3") or {}
    assert "active_run_id" not in meta, meta

    # 场景 C：标记就是自己 → 清（不问 store）
    db.patch_meta("s3", {"active_run_id": "run_me", "active_run_started_at": "t"})
    runtime._clear_session_active_run(session, "run_me")
    assert "active_run_id" not in (db.load_meta("s3") or {})
    print("test_guarded_clear_respects_concurrent_live_run OK")


def test_host_field_name_override():
    """宿主用遗留字段名（如 Flops 的 active_chat_v2_run_id）零协议变化接入。"""
    class LegacySession(Session):
        active_run_field = "active_chat_v2_run_id"
        active_run_started_field = "active_chat_v2_run_started_at"

    db = InMemoryDatabase()
    runtime = AgentRuntime(llm=OneShotLLM(), tools=[], database=db)
    session = LegacySession("s4", owner_id="u1")
    runtime._mark_session_active_run(session, "r1")
    assert (db.load_meta("s4") or {}).get("active_chat_v2_run_id") == "r1"
    runtime._clear_session_active_run(session, "r1")
    assert "active_chat_v2_run_id" not in (db.load_meta("s4") or {})
    print("test_host_field_name_override OK")


def test_suspended_marker_lifecycle():
    """挂起标记（与活跃标记同族）：mark 落盘；正常收束守卫清；他人活 run 的标记不误删。"""
    db = InMemoryDatabase()
    runtime = AgentRuntime(llm=OneShotLLM(), tools=[], database=db)
    session = Session("s5", owner_id="u1")

    runtime.mark_session_suspended(session, {"kind": "ask", "run_id": "r_susp"})
    assert (db.load_meta("s5") or {}).get("pending_interaction", {}).get("kind") == "ask"

    # 标记属别的 run 且其仍"活"（store status=suspended 非终态）→ 收束守卫缩手
    runtime.run_store = SimpleNamespace(get_meta=lambda rid: SimpleNamespace(status="suspended"))
    runtime._clear_session_suspended(session, "r_other")
    assert "pending_interaction" in (db.load_meta("s5") or {})

    # 显式清（续起重入，run_id 空 = 无条件）→ 清
    runtime.clear_session_suspended("s5", owner_id="u1", reason="resumed")
    assert "pending_interaction" not in (db.load_meta("s5") or {})

    # 僵尸自愈：标记指向已死 run，任一 run 收束守卫清
    runtime.mark_session_suspended(session, {"kind": "ask", "run_id": "r_dead"})
    runtime.run_store = SimpleNamespace(get_meta=lambda rid: SimpleNamespace(status="done"))
    runtime._clear_session_suspended(session, "r_current")
    assert "pending_interaction" not in (db.load_meta("s5") or {})
    print("test_suspended_marker_lifecycle OK")


def test_suspend_run_auto_marks_at_drive_end():
    """宿主没在决策点自己 mark 时的电池：挂起收束自动补写（含 run_id 兜底）。"""
    class SuspendingLLM:
        async def acompletion(self, **kw):
            async def _stream():
                yield _chunk(content="需要你拍板")
                yield _chunk(finish="stop")
            return _stream()

    from flops_agent import Runner as _Runner
    from flops_agent.engine.interaction import Interaction

    class SuspendRunner(_Runner):
        async def build_reply(self):
            reply = await super().build_reply()
            self.suspend_marker = {"kind": "demo"}     # 模拟挂起决策
            return reply

    db = InMemoryDatabase()
    runtime = AgentRuntime(llm=SuspendingLLM(), tools=[], database=db, runner=SuspendRunner)
    session = Session("s6", owner_id="u1", messages=[{"role": "user", "content": "hi"}])

    async def _go():
        run = runtime.start(session)
        async for _ in run:
            pass
        await run.task
        return run

    run = asyncio.run(_go())
    stored = (db.load_meta("s6") or {}).get("pending_interaction")
    assert stored and stored.get("kind") == "demo" and stored.get("run_id") == run.id, stored
    print("test_suspend_run_auto_marks_at_drive_end OK")


def test_sync_session_equal_count_replaces_tail():
    """sync_session 三形态补全：等长 = 末条可能被改（收尾换尾/续写/重答），只重写末条。
    真实教训：宿主胖 save 的纯追加探测覆盖不了等长换尾，8k 条会话每轮收尾全量重写 ~8s。"""
    from flops_agent import InMemoryDatabase, Session
    from flops_agent.seams.database import sync_session

    db = InMemoryDatabase()
    db.create_session("s9", owner_id="u1")
    db.append_messages("s9", [
        {"role": "user", "content": "q", "_msg_id": "m1"},
        {"role": "assistant", "content": "旧答案", "_msg_id": "m2"},
    ], owner_id="u1")

    session = Session("s9", owner_id="u1", messages=[
        {"role": "user", "content": "q", "_msg_id": "m1"},
        {"role": "assistant", "content": "新答案（收尾换尾）", "_msg_id": "m3"},
    ])
    delta = sync_session(db, session)
    assert delta == 0
    stored = db.load_messages("s9", owner_id="u1")
    assert len(stored) == 2 and stored[-1]["content"] == "新答案（收尾换尾）", stored
    # 追加与截断两形态回归不受影响
    session.messages.append({"role": "user", "content": "next", "_msg_id": "m4"})
    assert sync_session(db, session) == 1
    del session.messages[1:]
    assert sync_session(db, session) == -2
    assert len(db.load_messages("s9", owner_id="u1")) == 1
    print("test_sync_session_equal_count_replaces_tail OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} TESTS PASSED")
