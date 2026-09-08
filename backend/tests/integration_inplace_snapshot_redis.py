"""集成验证：真 KernelChatV2Run + 真 ChatV2RunStore + 真 Redis + 真合并器。

不是单测 —— 单测在 test_run_inplace_snapshot.py（InMemoryRunStore）。这里把生产用的那几
个对象原样拼起来打到本机 Redis（**db 15，独立于业务库**），回答三个只能在真存储上回答
的问题：

1. 一条 40 分钟级别的进度条命令，replay buffer 到底占几条、多少字节；
2. 中途断开 → 等一会儿 → 重连，stdout 有没有空洞；
3. reload 续跑（复用 run_id 新建 Run）之后，新订阅者能不能拿到 reload 之前的内容。

回放/实时的分流按 server.py `_chat_v2_subscribe_stream` 的契约复刻：
回放段（Delivery.replayed）原样吐、不注入游标；实时段注入 `_replay_from`。

用法：python3 tests/integration_inplace_snapshot_redis.py [--redis-url ...]
"""
import argparse
import asyncio
import json
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

import redis  # noqa: E402

from agent.conversation_system import chatv2_run  # noqa: E402
from agent.conversation_system.chatv2_state_impl import ChatV2RunStore  # noqa: E402
from agent.conversation_system.kernel_chatv2 import KernelChatV2Run  # noqa: E402
from flops_agent.engine.execution import RunStatus  # noqa: E402
from agent.llm_system.stream_coalescer_impl import (  # noqa: E402
    ChatV2StreamCoalescer,
    sse_inject_replay_cursor,
)
import agent.llm_system.stream_coalescer_impl as sc  # noqa: E402


def sse(d):
    return f"data: {json.dumps(d, ensure_ascii=False)}\n\n"


def parse(chunk):
    return json.loads(chunk.strip()[len("data:"):])


class _FakeClock:
    def __init__(self, start=1000.0):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, sec):
        self.t += sec


def _new_run(store, run_id):
    run = KernelChatV2Run(
        run_id, session_id="conv-int", owner_id="user-int",
        coalescer=ChatV2StreamCoalescer(), store=store,
    )
    run.user_id, run.conversation_id = "user-int", "conv-int"
    return run


async def _subscribe_like_server(run, replay_from):
    """复刻 server.py `_chat_v2_subscribe_stream` 的分流，返回 (回放帧, 实时帧)。

    只取当前可得的回放段就断开 —— run 还在跑时订阅会挂着等实时，这里要的正是
    「刷新页面那一刻拿到了什么」。
    """
    replayed, live = [], []
    agen = run.subscribe(from_cursor=replay_from)
    try:
        while True:
            try:
                d = await asyncio.wait_for(agen.__anext__(), timeout=0.2)
            except (asyncio.TimeoutError, StopAsyncIteration):
                break
            if d.replayed:
                replayed.append(d.event)
            else:
                live.append(sse_inject_replay_cursor(d.event, d.cursor))
    finally:
        await agen.aclose()
    return replayed, live


# ── 场景 1：40 分钟进度条命令，中途刷新 ──────────────────────────────────────

async def scenario_progress_bar(store, r, minutes=40):
    """模拟 local_exec_command 的进度条：每 20ms 一批（执行端 batch_interval_sec），
    用 \\r 原地覆盖。按合并器的 2 秒节律推进假时钟。"""
    rid = "int-progress"
    r.delete(f"chatv2:run:{rid}:buffer", f"chatv2:run:{rid}:meta")
    clock = _FakeClock()
    real_time = sc.time.time
    sc.time.time = clock
    try:
        run = _new_run(store, rid)
        await run.emit(sse({"type": "tool_call_ready", "index": 0, "tool_name": "local_exec_command"}))
        await run.emit(sse({"type": "tool_start", "index": 0}))

        ticks = int(minutes * 60 / 2)          # 每 2 秒一个快照窗口
        per_tick = 100                          # 每 2 秒 100 批输出（20ms 一批）
        total_streamed = 0
        for t in range(ticks):
            for i in range(per_tick):
                pct = (t * per_tick + i) % 101
                payload = f"\rDownloading [{'#' * (pct // 5):<20}] {pct}%  {t * per_tick + i} chunks"
                total_streamed += len(payload)
                await run.emit(sse({"type": "tool_result_chunk", "index": 0, "stdout_append": payload}))
            clock.advance(2.0)
        await run.emit(sse({"type": "tool_result", "index": 0, "result": {"exit_code": 0, "stdout": "done"}}))
        await run.finish(RunStatus.DONE)
    finally:
        sc.time.time = real_time

    buf = store.buffer_range(rid, 0)
    nbytes = sum(len(c.encode("utf-8")) for c in buf)
    snaps = [c for c in buf if parse(c).get("type") == "tool_result_chunk"]

    print(f"  模拟：{minutes} 分钟、{ticks} 个 2 秒窗口、{ticks * per_tick} 条 stdout 增量、"
          f"上游共 {total_streamed / 1e6:.1f} MB 输出")
    print(f"  buffer 总条数        : {len(buf)}")
    print(f"  其中 trc 快照条数    : {len(snaps)}   ← 追加实现下这里会是 ~{ticks}")
    print(f"  buffer 精确字节      : {nbytes / 1e6:.3f} MB")
    print(f"  刷新页面重放帧数     : {len(buf)}")
    assert len(snaps) == 1, f"一个工具窗口必须只占 1 条快照，实得 {len(snaps)}"
    # 追加实现的理论体积：n/2 × 终态大小（等差数列求和）
    snap_bytes = len(snaps[0].encode("utf-8"))
    old_est = snap_bytes * ticks / 2
    print(f"  追加实现的理论体积   : ~{old_est / 1e6:.0f} MB（省下 ~{old_est / nbytes:.0f}x）")
    assert nbytes < 1.5e6, f"buffer 不该超过 ~1.5MB（256KB 封顶 + JSON 转义），实得 {nbytes}"
    return True


# ── 场景 2：断开 → 等 → 重连，stdout 无空洞 ─────────────────────────────────

async def scenario_reconnect_no_hole(store, r):
    rid = "int-reconnect"
    r.delete(f"chatv2:run:{rid}:buffer", f"chatv2:run:{rid}:meta")
    clock = _FakeClock()
    real_time = sc.time.time
    sc.time.time = clock
    try:
        run = _new_run(store, rid)
        await run.emit(sse({"type": "tool_call_ready", "index": 0, "tool_name": "local_exec_command"}))

        # 客户端在线，收了前 3 段
        client_stdout = ""
        last_cursor = 0
        for i in range(3):
            await run.emit(sse({"type": "tool_result_chunk", "index": 0, "stdout_append": f"seg{i}|"}))
            clock.advance(2.0)
        # 在线期间客户端把实时增量都拼上了，并记下最后一次实时投递的游标
        _, live = await _subscribe_like_server(run, 0)
        for _ in range(2):
            await run.emit(sse({"type": "tool_result_chunk", "index": 0, "stdout_append": "live|"}))
            clock.advance(2.0)
        # 拿一次真实的实时游标（订阅在线时服务端注入的那个）
        holder = {}

        async def watch():
            agen = run.subscribe(from_cursor=0)
            try:
                while True:
                    try:
                        d = await asyncio.wait_for(agen.__anext__(), timeout=0.3)
                    except (asyncio.TimeoutError, StopAsyncIteration):
                        break
                    if not d.replayed:
                        holder["cursor"] = d.cursor
                        holder.setdefault("stdout", "")
                        ev = parse(d.event)
                        if ev.get("type") == "tool_result_chunk" and "stdout_append" in ev:
                            holder["stdout"] += ev["stdout_append"]
            finally:
                await agen.aclose()

        watcher = asyncio.create_task(watch())
        await asyncio.sleep(0)
        for i in range(3):
            await run.emit(sse({"type": "tool_result_chunk", "index": 0, "stdout_append": f"on{i}|"}))
            clock.advance(2.0)
        await watcher
        last_cursor = holder.get("cursor", 0)
        client_stdout = holder.get("stdout", "")
        print(f"  在线期间客户端游标   : {last_cursor}（槽位开着 → 应指向槽位本身）")

        # ── 断开。断开期间服务端继续产出 ──
        for i in range(6):
            await run.emit(sse({"type": "tool_result_chunk", "index": 0, "stdout_append": f"gap{i}|"}))
            clock.advance(2.0)

        # ── 重连：带着断开前的游标 ──
        replayed, _ = await _subscribe_like_server(run, last_cursor)
        print(f"  重连补历史帧数       : {len(replayed)}")
        for chunk in replayed:
            ev = parse(chunk)
            if ev.get("type") == "tool_result_chunk" and isinstance(ev.get("set"), dict):
                # set 是整键覆盖语义 —— 客户端 mergeToolResultChunk 会整份替换 stdout
                client_stdout = ev["set"].get("stdout", client_stdout)
        await run.finish(RunStatus.DONE)
    finally:
        sc.time.time = real_time

    expect = "".join([f"seg{i}|" for i in range(3)] + ["live|"] * 2
                     + [f"on{i}|" for i in range(3)] + [f"gap{i}|" for i in range(6)])
    print(f"  重连后客户端 stdout  : {client_stdout}")
    assert client_stdout == expect, f"stdout 有空洞\n 期望 {expect}\n 实得 {client_stdout}"
    print("  ✓ 断线期间的 6 段增量全部补齐，无空洞")
    return True


# ── 场景 3：reload 续跑后刷新，拿得到 reload 之前的内容 ──────────────────────

async def scenario_reload_resume(store, r):
    rid = "int-resume"
    r.delete(f"chatv2:run:{rid}:buffer", f"chatv2:run:{rid}:meta")

    run1 = _new_run(store, rid)
    await run1.emit(sse({"content": "reload 之前的正文"}))
    await run1.emit(sse({"type": "tool_call_ready", "index": 0, "tool_name": "local_exec_command"}))
    run1.interrupted = True
    await run1.finish(RunStatus.SUSPENDED)          # 模拟 SIGTERM：mark_interrupted
    before_len = store.buffer_len(rid)
    print(f"  reload 前 buffer 条数: {before_len}")

    store.mark_resuming(rid)
    run2 = _new_run(store, rid)                      # 复用 run_id = 续跑
    print(f"  续跑 Run 预热 _log   : {len(run2._log)} 条")
    assert len(run2._log) == before_len, "续跑 Run 必须带着 store 里已有的日志段起跑"

    await run2.emit(sse({"content": "reload 之后的正文"}))
    await run2.finish(RunStatus.DONE)

    replayed, _ = await _subscribe_like_server(run2, 0)
    joined = "".join(replayed)
    print(f"  续跑后刷新拿到帧数   : {len(replayed)}")
    assert "reload 之前的正文" in joined, "续跑后刷新丢了 reload 之前的内容（这正是要修的 bug）"
    assert "reload 之后的正文" in joined
    assert list(run2._log) == store.buffer_range(rid, 0), "_log 与 store 必须逐条一致"
    print("  ✓ reload 之前 + 之后的内容都在")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--redis-url", default="redis://localhost:6379/15",
                    help="独立测试库，默认 db15（不要指业务库）")
    ap.add_argument("--minutes", type=int, default=40)
    args = ap.parse_args()

    r = redis.from_url(args.redis_url)
    r.ping()
    store = ChatV2RunStore(r)
    chatv2_run.set_run_store(store)

    print(f"# redis={args.redis_url}")
    print()
    print("── 场景 1：40 分钟进度条命令，中途刷新 ──")
    asyncio.run(scenario_progress_bar(store, r, args.minutes))
    print()
    print("── 场景 2：断开 → 等 → 重连，stdout 无空洞 ──")
    asyncio.run(scenario_reconnect_no_hole(store, r))
    print()
    print("── 场景 3：reload 续跑 + 刷新 ──")
    asyncio.run(scenario_reload_resume(store, r))
    print()
    # 清扫测试库
    for rid in ("int-progress", "int-reconnect", "int-resume"):
        r.delete(f"chatv2:run:{rid}:buffer", f"chatv2:run:{rid}:meta")
    r.delete("chatv2:active_runs")
    print("ALL 3 INTEGRATION SCENARIOS PASSED")


if __name__ == "__main__":
    main()
