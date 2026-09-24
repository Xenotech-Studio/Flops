"""pill 实时查询顺手对账（消 task_finished 迟到窗口内 tab/pill 分歧）单测。

场景：后台任务在执行端已完成、执行端注册表已删（pill live 查询=无），但 task_finished 迟到
（outbox 压着等重连）→ 服务端 running_bg_tasks SET / 设备索引仍有（tab ⏳ 不灭）。修复=pill 端点
（/api/local_executor/{id}/bg_tasks，running_only=True）拿回执行端 live running 全量后，与设备索引
做差集，索引里有而 live 里没有的 = 已死 → 立即 reap（SREM + task_status 熄灯）。

安全护栏（误剔不可恢复）：只在 running_only 且 tasks 可读（isinstance list）时对账；读不懂 / RPC 失败 /
running_only=False 一律不判死。reap 只剔运行集/索引 + 发 SSE，绝不写完成卡 / SPAWN（那是 task_finished
handler 凭 dedup 键的职责，本对账不碰 dedup）。

monkeypatch 端点协作者，断言 reap 被调用的 dead 集与各护栏分支。
"""
import asyncio
import os
import sys
from typing import Any, Dict, List, Tuple

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT = os.path.dirname(_BACKEND)
sys.path.insert(0, _BACKEND)
sys.path.insert(0, _ROOT)

import server
from redis import Redis
from infra import redis_clients

r = Redis(db=7, decode_responses=True)
redis_clients.redis_client_user = r
server.redis_client_user = r

UID = "steven"
DEV = "dev_testpill"


class _Patched:
    def __init__(self, **attrs: Any):
        self.attrs = attrs
        self.orig: Dict[str, Any] = {}

    def __enter__(self):
        for k, v in self.attrs.items():
            self.orig[k] = getattr(server, k)
            setattr(server, k, v)
        return self

    def __exit__(self, *a: Any):
        for k, v in self.orig.items():
            setattr(server, k, v)


def _call_pill(
    *,
    live_tasks: Any,
    indexed: List[Tuple[str, str]],
    running_only: bool = True,
    rpc_ok: bool = True,
    online: bool = True,
):
    """跑一次 pill 端点，捕获 reap 调用。live_tasks=执行端回包的 tasks 字段（可为非 list 模拟读不懂）。"""
    reaped: List[Tuple[str, List[Tuple[str, str]], str]] = []

    def _fake_reap(user_id: str, device_id: str, dead: List[Tuple[str, str]], *, reason: str):
        reaped.append((device_id, list(dead), reason))

        async def _noop():
            return None

        return _noop()

    async def _fake_rpc(**kwargs: Any) -> Dict[str, Any]:
        if not rpc_ok:
            return {"ok": False, "error": "executor reported failure"}
        res: Dict[str, Any] = {"ok": True}
        res["tasks"] = live_tasks  # 可能不是 list（模拟读不懂）
        if isinstance(live_tasks, list):
            res["count"] = len(cast_list(live_tasks))
        return res

    def cast_list(x: Any) -> List[Any]:
        return x

    patch = _Patched(
        load_owned_device=lambda *a, **k: {"device_id": DEV, "user_id": UID},
        _executor_online_state=lambda payload: {"online": online, "last_heartbeat_at": "t"},
        device_display_name=lambda *a, **k: "TestDev",
        _send_run_tool_and_wait_stream=_fake_rpc,
        get_running_bg_tasks_for_device=lambda *a, **k: list(indexed),
        _reap_dead_bg_tasks_for_device=_fake_reap,
    )

    async def _run():
        out = await server.list_local_executor_bg_tasks(
            device_id=DEV, running_only=running_only, user_id=UID
        )
        await asyncio.sleep(0)  # 让 create_task 有机会跑（虽然 reap 在创建协程时已同步记录）
        return out

    with patch:
        out = asyncio.run(_run())
    return out, reaped


def _tasks(*ids: str) -> List[Dict[str, Any]]:
    return [{"task_id": i, "status": "running"} for i in ids]


def test_reaps_stale_task_absent_from_live_set():
    C = "conv1"
    out, reaped = _call_pill(
        live_tasks=_tasks("t_live"),
        indexed=[(C, "t_live"), (C, "t_dead")],
    )
    assert out["ok"] is True
    assert len(reaped) == 1, "应触发一次 reap"
    dev, dead, reason = reaped[0]
    assert dev == DEV
    assert dead == [(C, "t_dead")], "只剔 live 集里没有的那条"
    assert reason == "pill_live_query_diff"


def test_no_reap_when_all_indexed_are_live():
    C = "conv1"
    out, reaped = _call_pill(
        live_tasks=_tasks("t1", "t2"),
        indexed=[(C, "t1"), (C, "t2")],
    )
    assert out["ok"] is True
    assert reaped == [], "索引全在 live 集 → 不判死"


def test_empty_live_reaps_all_indexed():
    """执行端无 running（注册表清空/全完成）→ 该设备名下索引全部为僵尸，一次剔清。"""
    C = "conv1"
    out, reaped = _call_pill(
        live_tasks=[],  # 明确空集：可读、无 running
        indexed=[(C, "t1"), (C, "t2")],
    )
    assert out["ok"] is True
    assert len(reaped) == 1
    _, dead, _ = reaped[0]
    assert sorted(dead) == sorted([(C, "t1"), (C, "t2")])


def test_unreadable_tasks_no_reap():
    """tasks 不是 list（协议变/字段缺）→ 读不懂不判死（误剔不可恢复）。"""
    C = "conv1"
    out, reaped = _call_pill(
        live_tasks=None,  # 非 list
        indexed=[(C, "t1")],
    )
    assert reaped == [], "读不懂的 live 集绝不判死"


def test_running_only_false_no_reap():
    """running_only=False 拿回的可能含已完成任务 → 不是纯 running 全量，不对账（避免漏剔误判）。"""
    C = "conv1"
    out, reaped = _call_pill(
        live_tasks=_tasks("t1"),
        indexed=[(C, "t1"), (C, "t_dead")],
        running_only=False,
    )
    assert reaped == [], "running_only=False 不对账"


def test_rpc_failure_no_reap():
    """执行端 RPC 报错 → out.ok=False，不对账。"""
    C = "conv1"
    out, reaped = _call_pill(
        live_tasks=_tasks(),
        indexed=[(C, "t_dead")],
        rpc_ok=False,
    )
    assert out["ok"] is False
    assert reaped == [], "RPC 失败不判死"


def test_offline_device_no_rpc_no_reap():
    """离线设备直接返回 tasks=[]，不发 RPC、不对账。"""
    C = "conv1"
    out, reaped = _call_pill(
        live_tasks=_tasks(),
        indexed=[(C, "t_dead")],
        online=False,
    )
    assert out["online"] is False
    assert reaped == [], "离线不对账"


if __name__ == "__main__":
    for fn in [
        test_reaps_stale_task_absent_from_live_set,
        test_no_reap_when_all_indexed_are_live,
        test_empty_live_reaps_all_indexed,
        test_unreadable_tasks_no_reap,
        test_running_only_false_no_reap,
        test_rpc_failure_no_reap,
        test_offline_device_no_rpc_no_reap,
    ]:
        fn()
        print("PASS", fn.__name__)
    print("ALL PASS")
