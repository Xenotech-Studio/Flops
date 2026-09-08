"""执行端掉线对账单测 —— 判死这件事只许错向「慢」，不许错向「抹掉」。

两种错法代价不对称：漏剔只是 ⏳ 多挂 90 秒（sweeper 必然兜住），误剔则把用户正在
跑的任务从面板上抹掉、且没有任何机制会恢复它。测试重点全在这个不对称上。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.tool_system.executor_reconcile import (  # noqa: E402
    EXECUTOR_PENDING_DEATH_GRACE_SECONDS as GRACE,
    dead_tasks_from_snapshot as dead,
    parse_snapshot_task_ids as parse,
    pending_death_deadline as deadline,
    should_reconcile_disconnected as should_reconcile,
)

INDEXED = [("c1", "t1"), ("c1", "t2"), ("c2", "t3")]


# ── 空快照 vs 读不懂的快照：必须是两件事 ─────────────────────────────────────

def test_explicitly_empty_snapshot_reaps_everything():
    """断电重启后执行端内存注册表清空 —— 快照为空列表，全部僵尸必须一次剔清。

    这是对账最典型的场景；把它和「读不懂」混为一谈，功能就废了一半。
    """
    assert parse({"running_task_ids": []}) == set()
    assert dead(INDEXED, set()) == INDEXED
    print("test_explicitly_empty_snapshot_reaps_everything OK")


def test_unreadable_snapshot_reaps_nothing():
    """字段缺失 / 类型不对 —— 我们不知道它在跑什么，不许判死。

    当成空集会把该设备名下所有活任务一次抹光，而这个错误不可恢复。
    """
    for bad in [{}, {"running_task_ids": None}, {"running_task_ids": "t1"},
                {"running_task_ids": {"t1": 1}}, None, "not-a-dict"]:
        assert parse(bad) is None, bad
        assert dead(INDEXED, parse(bad)) == [], bad
    print("test_unreadable_snapshot_reaps_nothing OK")


# ── 差集 ─────────────────────────────────────────────────────────────────────

def test_only_tasks_absent_from_snapshot_are_dead():
    assert dead(INDEXED, {"t1", "t3"}) == [("c1", "t2")]
    assert dead(INDEXED, {"t1", "t2", "t3"}) == []
    print("test_only_tasks_absent_from_snapshot_are_dead OK")


def test_snapshot_may_report_tasks_we_never_indexed():
    """快照里有而索引里没有的任务不是错误 —— 只是我们没记上，不该反过来做什么。"""
    assert dead(INDEXED, {"t1", "t2", "t3", "t_unknown"}) == []
    print("test_snapshot_may_report_tasks_we_never_indexed OK")


def test_snapshot_ids_are_trimmed_and_blanks_dropped():
    """执行端上报的 id 带空白时不能误判成「不在快照里」—— 那就是一次误剔。"""
    assert parse({"running_task_ids": [" t1 ", "t2", "", "   ", None]}) == {"t1", "t2"}
    assert dead(INDEXED, parse({"running_task_ids": [" t1 ", "t2", "t3"]})) == []
    print("test_snapshot_ids_are_trimmed_and_blanks_dropped OK")


def test_empty_index_is_a_noop():
    assert dead([], set()) == [] and dead([], {"t1"}) == []
    print("test_empty_index_is_a_noop OK")


# ── 宽限逾期路径 ─────────────────────────────────────────────────────────────

def test_reconnected_device_is_not_reconciled():
    """到期只说明「登记的那次掉线过了 90 秒」，不说明现在是断的。

    中途重连过的设备此刻在连接表里 —— 对它对账等于把它正在跑的任务全判死。
    """
    assert should_reconcile(still_connected=False) is True
    assert should_reconcile(still_connected=True) is False
    print("test_reconnected_device_is_not_reconciled OK")


def test_deadline_is_in_the_future_by_the_grace_window():
    assert deadline(1000.0) == 1000.0 + GRACE
    assert deadline(1000.0, grace_seconds=5) == 1005.0
    assert GRACE > 0                     # 零宽限 = 每次网抖都误剔
    print("test_deadline_is_in_the_future_by_the_grace_window OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} EXECUTOR-RECONCILE TESTS PASSED")
