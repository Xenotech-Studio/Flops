"""cancel_bridge 单测（Run 统一第 5 步）。

盯四条：标志翻起 → run.stop() 被调；run 自然结束 → 桥退出且从没 stop 过；
探测抛异常 → **不算取消**（失败方向：误杀不可恢复，漏判只延迟一个 tick）；
桥不空转（借 run.wait() 等待）。
"""
import asyncio
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.conversation_system.cancel_bridge import start_cancel_bridge  # noqa: E402
from flops_agent.engine.execution import Run, RunStatus  # noqa: E402


TICK = 0.02  # 测试用短轮询


def test_flag_flip_triggers_stop():
    async def _t():
        run = Run("r1")
        flag = {"on": False}
        bridge = start_cancel_bridge(run, lambda: flag["on"], interval_seconds=TICK)
        await asyncio.sleep(TICK * 3)
        assert not run.stop_requested, "标志没翻就 stop 了"
        flag["on"] = True
        await asyncio.wait_for(bridge, timeout=1.0)
        assert run.stop_requested, "标志翻起后桥没调 run.stop()"
        assert not run.done, "桥只置打断意愿，收尾是执行方在检查点做的事"
        await run.finish(RunStatus.STOPPED)
    asyncio.run(_t())
    print("test_flag_flip_triggers_stop OK")


def test_run_finish_retires_bridge_without_stop():
    async def _t():
        run = Run("r2")
        probes = {"n": 0}

        def _probe():
            probes["n"] += 1
            return False

        bridge = start_cancel_bridge(run, _probe, interval_seconds=TICK)
        await asyncio.sleep(TICK * 2)
        await run.finish(RunStatus.DONE)
        await asyncio.wait_for(bridge, timeout=1.0)   # run 终态 → 桥自动收摊
        assert not run.stop_requested
        n_at_finish = probes["n"]
        await asyncio.sleep(TICK * 3)
        assert probes["n"] == n_at_finish, "run 结束后桥还在轮询"
    asyncio.run(_t())
    print("test_run_finish_retires_bridge_without_stop OK")


def test_probe_error_is_not_cancellation():
    async def _t():
        run = Run("r3")
        state = {"raise": True, "on": False}

        def _probe():
            if state["raise"]:
                raise RuntimeError("redis down")
            return state["on"]

        bridge = start_cancel_bridge(run, _probe, interval_seconds=TICK)
        await asyncio.sleep(TICK * 4)
        assert not run.stop_requested, "探测抛异常被误判成了取消 —— 失败方向反了"
        # Redis 恢复后标志仍能生效（桥没死）
        state["raise"] = False
        state["on"] = True
        await asyncio.wait_for(bridge, timeout=1.0)
        assert run.stop_requested
        await run.finish(RunStatus.STOPPED)
    asyncio.run(_t())
    print("test_probe_error_is_not_cancellation OK")


def test_bridge_exits_promptly_on_finish_without_polling_wait():
    async def _t():
        run = Run("r4")
        bridge = start_cancel_bridge(run, lambda: False, interval_seconds=60.0)
        await asyncio.sleep(0.01)     # 桥进入 wait_for(run.wait(), 60s)
        await run.finish(RunStatus.DONE)
        # 若桥在傻睡 60s 而不是等 run.wait()，这里会超时
        await asyncio.wait_for(bridge, timeout=1.0)
    asyncio.run(_t())
    print("test_bridge_exits_promptly_on_finish_without_polling_wait OK")


if __name__ == "__main__":
    test_flag_flip_triggers_stop()
    test_run_finish_retires_bridge_without_stop()
    test_probe_error_is_not_cancellation()
    test_bridge_exits_promptly_on_finish_without_polling_wait()
    print("ALL OK")
