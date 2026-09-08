"""假 ⏳ 僵尸清理：按 session 兜底 SREM 历史 task_id。

覆盖两条：
  1. continue 顶替：session 起了新 task → reap(keep=new) → 旧 task 从运行集/设备索引/assoc 清掉，新 task 保留。
  2. finish 丢失：某 task 无 task_finished，session 到终态 → reap(keep=None) → 全清（兜住残留假 ⏳）。
另验：track 登记进 session→tasks 集合；assoc 缺失时用会话记录的 conv/device 兜底。

真实 Redis db=7 + 一次性 uuid 键，跑完即清。
"""
import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from redis import Redis

from agent.conversation_system.store import (
    upsert_subagent_session, set_subagent_task_assoc, get_subagent_task_assoc,
    add_running_bg_task, has_running_bg_tasks,
    add_running_bg_task_device_index, get_running_bg_tasks_for_device,
    running_bg_tasks_key, running_bg_tasks_by_device_key, subagent_session_tasks_key,
    track_subagent_session_task, reap_subagent_session_running_tasks,
    subagent_session_key,
)


def _r():
    return Redis(db=7, decode_responses=True)


def _register_task(r, uid, sid, conv, dev, tid, track="notify"):
    """模拟 subagent_start/continue 起一个异步 task 的登记（server.py:1893 那套）。"""
    upsert_subagent_session(r, uid, sid, {
        "kind": "claude", "track": track, "spawner_conversation_id": conv,
        "device_id": dev, "status": "running", "task_id": tid,
    })
    set_subagent_task_assoc(r, uid, tid, {
        "session_id": sid, "kind": "claude", "track": track,
        "spawner_conversation_id": conv, "device_id": dev,
    })
    add_running_bg_task(r, uid, conv, tid)
    add_running_bg_task_device_index(r, uid, dev, conv, tid)
    track_subagent_session_task(r, uid, sid, tid)


def _cleanup(r, uid, sid, conv, dev):
    r.delete(running_bg_tasks_key(uid, conv), running_bg_tasks_by_device_key(uid, dev),
             subagent_session_tasks_key(uid, sid), subagent_session_key(uid, sid))


def test_continue_supersede_reaps_prior_task():
    r = _r(); uid = "steven"
    sid = "S" + uuid.uuid4().hex; conv = "c" + uuid.uuid4().hex; dev = "dev_" + uuid.uuid4().hex
    tA = "a" + uuid.uuid4().hex; tB = "b" + uuid.uuid4().hex
    try:
        _register_task(r, uid, sid, conv, dev, tA)         # subagent_start → taskA
        assert has_running_bg_tasks(r, uid, conv)
        _register_task(r, uid, sid, conv, dev, tB)         # subagent_continue → taskB
        # 顶替清理：keep=tB
        reaped = reap_subagent_session_running_tasks(r, uid, sid, keep_task_id=tB)
        assert tA in reaped and tB not in reaped, f"应只清 taskA, got {reaped}"
        members = set(r.smembers(running_bg_tasks_key(uid, conv)))
        assert members == {tB}, f"运行集应只剩 taskB, got {members}"
        devpairs = get_running_bg_tasks_for_device(r, uid, dev)
        assert (conv, tA) not in devpairs and (conv, tB) in devpairs, f"设备索引: {devpairs}"
        assert get_subagent_task_assoc(r, uid, tA) is None, "taskA assoc 应删"
        assert get_subagent_task_assoc(r, uid, tB) is not None, "taskB assoc 应留"
        assert set(r.smembers(subagent_session_tasks_key(uid, sid))) == {tB}
        print("  after continue-reap: set=", members, "dev=", devpairs)
    finally:
        _cleanup(r, uid, sid, conv, dev)


def test_finish_lost_reap_all_on_terminal():
    r = _r(); uid = "steven"
    sid = "S" + uuid.uuid4().hex; conv = "c" + uuid.uuid4().hex; dev = "dev_" + uuid.uuid4().hex
    tA = "a" + uuid.uuid4().hex
    try:
        _register_task(r, uid, sid, conv, dev, tA)   # taskA SADD, 但 task_finished 永不来
        assert has_running_bg_tasks(r, uid, conv)
        # session 到终态 → reap(keep=None) 全清（模拟 _subagent_cli_task_finished_push 里那步）
        upsert_subagent_session(r, uid, sid, {"status": "done"})
        reaped = reap_subagent_session_running_tasks(r, uid, sid)
        assert tA in reaped
        assert not has_running_bg_tasks(r, uid, conv), "运行集应空（假 ⏳ 清除）"
        assert get_running_bg_tasks_for_device(r, uid, dev) == [], "设备索引应空"
        assert get_subagent_task_assoc(r, uid, tA) is None
    finally:
        _cleanup(r, uid, sid, conv, dev)


def test_reap_uses_session_conv_dev_when_assoc_missing():
    r = _r(); uid = "steven"
    sid = "S" + uuid.uuid4().hex; conv = "c" + uuid.uuid4().hex; dev = "dev_" + uuid.uuid4().hex
    tA = "a" + uuid.uuid4().hex
    try:
        _register_task(r, uid, sid, conv, dev, tA)
        # 模拟 assoc 已 TTL 过期（删掉），但运行集 + session 记录还在
        r.delete(f"subagent_task:{uid}:{tA}")
        reaped = reap_subagent_session_running_tasks(r, uid, sid)
        assert tA in reaped, "assoc 缺失也应靠会话记录 conv/dev 清掉"
        assert not has_running_bg_tasks(r, uid, conv)
        assert get_running_bg_tasks_for_device(r, uid, dev) == []
    finally:
        _cleanup(r, uid, sid, conv, dev)


def test_reap_noop_when_no_session():
    r = _r(); uid = "steven"; sid = "S" + uuid.uuid4().hex
    assert reap_subagent_session_running_tasks(r, uid, sid) == []  # 无会话记录 → 空，不报错


if __name__ == "__main__":
    for fn in [
        test_continue_supersede_reaps_prior_task,
        test_finish_lost_reap_all_on_terminal,
        test_reap_uses_session_conv_dev_when_assoc_missing,
        test_reap_noop_when_no_session,
    ]:
        fn(); print("PASS", fn.__name__)
    print("ALL PASS")
