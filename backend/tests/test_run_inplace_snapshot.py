"""滚动快照的原地覆写（``LogWrite.replaces_open_slot``）—— 治 replay buffer 的 O(n²)。

背景：长跑工具期间合并器每 2 秒往 replay buffer 落一份**全量累计快照**供中途重连者补
历史（``2f9f3ca``）。快照是 ``set`` 整键覆盖语义、后一份完全包含前一份，逐份追加就是
O(n²)：线上实测 9 分钟的 subagent run 已有 57 份 / 1.92MB 而终态仅 0.063MB（30 倍冗余），
40 分钟的装环境命令外推到 GB 级 —— 刷新对话时还要把上千帧逐帧重放给客户端。

本测试钉住治法与它的全部边界：

1. 一个窗口内 N 份快照 → buffer **只 +1**，且内容是最新那份；
2. 每个 cursor 回放仍精确（覆写不移动元素，``replay_from`` 语义不变）；
3. 槽位开着时实时游标指向**槽位本身** —— 否则重连者跳过槽位，断线那段增量永久丢失；
4. 续跑（复用 run_id）时 ``_log`` 从 store 预热 —— 既是覆写的下标前提，也修「reload
   续跑后新订阅者看不到 reload 之前内容」这个既有 bug；
5. 全部降级路径（store 不支持 / 拒绝覆写 / 灰度开关关掉）都不丢快照。
"""
import asyncio
import base64
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent.engine.execution import LogWrite, Run, RunStatus  # noqa: E402
from flops_agent.seams.run_store import InMemoryRunStore  # noqa: E402
import agent.llm_system.stream_coalescer_impl as sc  # noqa: E402
from agent.llm_system.stream_coalescer_impl import ChatV2StreamCoalescer  # noqa: E402


def sse(d):
    return f"data: {json.dumps(d, ensure_ascii=False)}\n\n"


def parse(chunk):
    return json.loads(chunk.strip()[len("data:"):])


def trc(index, stdout_append):
    return sse({"type": "tool_result_chunk", "index": index, "stdout_append": stdout_append})


class _FakeClock:
    """把合并器的 2 秒快照节律变成可控的 —— 真实时钟会让测试要么慢要么飘。"""

    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, sec):
        self.t += sec


def _with_clock(fn):
    """在假时钟下跑 fn（合并器只用 time.time 判快照节律）。"""
    clock = _FakeClock()
    real = sc.time.time
    sc.time.time = clock
    try:
        return fn(clock)
    finally:
        sc.time.time = real


async def _drive(run, events):
    for e in events:
        await run.emit(e)


def _new_run(store=None, run_id="r1", coalescer=None):
    return Run(
        run_id,
        session_id="s1",
        owner_id="u1",
        coalescer=coalescer if coalescer is not None else ChatV2StreamCoalescer(),
        store=store,
    )


def test_protected_buffer_encrypts_snapshots_and_terminal_flush():
    from agent.conversation_system.agent_run_crypto import AgentRunCrypto
    from agent.conversation_system.protected_reply import RunAuthorization
    from flops_agent.crypto.aes import aes_gcm_decrypt

    authorization = RunAuthorization("u1", "s1", ("agent", "binding", "revision"))
    scope = AgentRunCrypto(authorization, "r1", bytes(range(32)))
    key = scope.stream_key
    assert key != scope.key
    assert key != AgentRunCrypto(authorization, "other", scope.agent_key).stream_key
    store = InMemoryRunStore()
    coalescer = ChatV2StreamCoalescer(
        protect_frame=scope.protect_frame,
    )
    run = _new_run(store, coalescer=coalescer)

    async def drive(clock):
        await run.emit(trc(0, "synthetic private "))
        clock.advance(3)
        await run.emit(trc(0, "tool output"))
        clock.advance(3)
        await run.emit(trc(0, " and update"))
        await run.finish()
        replay = [delivery async for delivery in run.subscribe()]
        assert [delivery.event for delivery in replay] == store.buffer_range("r1", 0)

    _with_clock(lambda clock: asyncio.run(drive(clock)))
    chunks = store.buffer_range("r1", 0)
    assert len(chunks) == 1
    assert "synthetic private" not in chunks[0]
    frame = parse(chunks[0])
    assert frame["type"] == "encrypted_chunk"
    assert frame["protected_agent_run"] == scope.marker
    decoded = json.loads(aes_gcm_decrypt(base64.b64decode(frame["ciphertext"]), key))
    assert decoded["set"]["stdout"] == "synthetic private tool output and update"


def test_protected_buffer_rejects_unframed_content():
    import pytest

    from agent.crypto_system.sse_crypto import encrypt_sse_frame

    key = bytes(range(32))
    store = InMemoryRunStore()
    run = _new_run(store, coalescer=ChatV2StreamCoalescer(
        protect_frame=lambda frame: encrypt_sse_frame(frame, key, strict=True),
    ))

    with pytest.raises(ValueError, match="Expected a JSON SSE frame"):
        asyncio.run(run.emit("data: synthetic malformed private content\n\n"))
    assert store.buffer_range("r1", 0) == []


# ── 1. 一个窗口 N 份快照 → buffer 只 +1 ──────────────────────────────────────

def test_many_snapshots_collapse_to_one_slot():
    def body(clock):
        store = InMemoryRunStore()
        run = _new_run(store)

        async def go():
            # 开窗（首条 trc 只设 pending，不落 buffer）
            await run.emit(trc(0, "line0\n"))
            # 20 轮：每轮把时钟推过 2 秒阈值 → 合并器吐一份新快照
            for i in range(1, 21):
                clock.advance(2.5)
                await run.emit(trc(0, f"line{i}\n"))
            await run.emit(sse({"type": "tool_result", "index": 0, "result": "ok"}))
            await run.finish(RunStatus.DONE)

        asyncio.run(go())

        log = run._log
        buf = store.buffer_range("r1", 0)
        assert log == buf, "内存 log 与 store buffer 必须逐条一致"
        # 一个工具窗口 = 1 条快照 + 1 条 tool_result。追加实现下这里会是 21 条快照。
        assert len(log) == 2, f"期望 2 条（快照+tool_result），实得 {len(log)}: {log}"

        snap = parse(log[0])
        assert snap["type"] == "tool_result_chunk" and snap["index"] == 0
        # 槽位里必须是**最新**累计态（含最后一行），不是某个中间版本
        assert snap["set"]["stdout"].endswith("line20\n"), snap["set"]["stdout"][-40:]
        assert "line0\n" in snap["set"]["stdout"], "累计态不该丢开头"
        assert parse(log[1])["type"] == "tool_result"
        print("test_many_snapshots_collapse_to_one_slot OK")

    _with_clock(body)


def test_identical_snapshot_is_skipped():
    """空转工具（内容没变）不该每 2 秒白写一次 Redis。"""

    def body(clock):
        store = InMemoryRunStore()
        run = _new_run(store)

        async def go():
            await run.emit(trc(0, "same"))
            for _ in range(5):
                clock.advance(2.5)
                # stdout_append 为空串 → 合并结果逐字节不变
                await run.emit(sse({"type": "tool_result_chunk", "index": 0, "set": {}}))
            await run.finish(RunStatus.DONE)

        asyncio.run(go())
        # 期间零次覆写；收尾 flush 那份照常吐（它是窗口终态）
        assert len(run._log) == 1, run._log
        print("test_identical_snapshot_is_skipped OK")

    _with_clock(body)


# ── 2. 游标语义 ──────────────────────────────────────────────────────────────

def test_replay_exact_at_every_cursor():
    """覆写不移动元素 → 从任意 cursor 回放仍是 log 的精确后缀。"""

    def body(clock):
        store = InMemoryRunStore()
        run = _new_run(store)

        async def go():
            await run.emit(sse({"content": "hi"}))
            await run.emit(trc(0, "a"))
            for i in range(4):
                clock.advance(2.5)
                await run.emit(trc(0, f"b{i}"))
            await run.emit(sse({"type": "tool_result", "index": 0, "result": "ok"}))
            await run.emit(sse({"content": "bye"}))
            await run.finish(RunStatus.DONE)

        asyncio.run(go())
        log = list(run._log)

        async def replay(k):
            got = []
            async for d in run.subscribe(from_cursor=k):
                got.append(d.event)
            return got

        for k in range(len(log) + 1):
            assert asyncio.run(replay(k)) == log[k:], f"from_cursor={k} 回放错位"
        print("test_replay_exact_at_every_cursor OK")

    _with_clock(body)


def test_live_cursor_points_at_open_slot():
    """槽位开着时实时游标 = 槽位下标。

    报 len(_log) 的话，重连者会从槽位**之后**开始补历史 → 跳过那份累计态，断线期间的
    增量永久丢失（工具输出中间缺一块）。槽里是 set 整键覆盖语义，从它开始回放才能一帧
    补齐 —— 多收一帧冗余换自愈。
    """

    def body(clock):
        store = InMemoryRunStore()
        run = _new_run(store)
        cursors = []

        async def go():
            await run.emit(sse({"content": "hi"}))          # log[0]
            cursors.append(run._live_cursor())
            await run.emit(trc(0, "a"))                      # 攒 pending，未落 buffer
            clock.advance(2.5)
            await run.emit(trc(0, "b"))                      # 开槽 → log[1]
            cursors.append(run._live_cursor())
            clock.advance(2.5)
            await run.emit(trc(0, "c"))                      # 覆写 log[1]
            cursors.append(run._live_cursor())
            await run.emit(sse({"type": "tool_result", "index": 0, "result": "ok"}))  # 关槽 → log[2]
            cursors.append(run._live_cursor())

        asyncio.run(go())
        # content 帧本身也会被合并器攒成 pending，此刻 log 还是空的 → 无槽，报 len(_log)=0
        assert cursors[0] == 0, cursors
        assert cursors[1] == 1, cursors           # 槽在 log[1] → 报 1（不是 len(_log)=2）
        assert cursors[2] == 1, cursors           # 覆写后仍指向槽位
        assert cursors[3] == 3, cursors           # 槽已关：len(_log)

        # 关键性质：从槽位游标重连，**第一帧**就是最新累计态。
        # run 还没 finish（正是重连要模拟的场景）→ 订阅补完历史会挂着等实时，只取首帧即断。
        async def first_replayed_frame():
            agen = run.subscribe(from_cursor=1)
            try:
                d = await agen.__anext__()
                return d.event
            finally:
                await agen.aclose()

        first = parse(asyncio.run(first_replayed_frame()))
        assert first["type"] == "tool_result_chunk"
        assert first["set"]["stdout"] == "abc", first["set"]["stdout"]
        print("test_live_cursor_points_at_open_slot OK")

    _with_clock(body)


# ── 3. 续跑：_log 从 store 预热 ───────────────────────────────────────────────

def test_resume_seeds_log_from_store():
    """复用 run_id 续跑时，新 Run 必须带着 store 里已有的日志段起跑。

    修的是既有 bug：``_log`` 恒从空开始 → 续跑后新订阅者按 _log 回放，只看得到 reload
    之后的部分，reload 之前那半轮内容凭空消失。顺带这也是覆写下标对齐的前提。
    """

    def body(clock):
        store = InMemoryRunStore()
        run1 = _new_run(store, run_id="rid-resume")

        async def first_life():
            await run1.emit(sse({"content": "reload 之前"}))
            await run1.emit(sse({"type": "tool_call", "name": "t"}))
            await run1.finish(RunStatus.DONE)

        asyncio.run(first_life())
        before = list(store.buffer_range("rid-resume", 0))
        assert len(before) == 2

        # 同一个 run_id 再起一个 Run（= reload 后 resume 走的路径）
        run2 = _new_run(store, run_id="rid-resume")
        assert run2._log == before, "续跑的 Run 必须预热 store 里已有的日志段"

        async def second_life():
            await run2.emit(sse({"content": "reload 之后"}))
            await run2.finish(RunStatus.DONE)

        asyncio.run(second_life())
        assert run2._log == store.buffer_range("rid-resume", 0), "预热后两边仍须逐条一致"
        # 新订阅者（replay_from=0）应当拿到完整两段，而不是只有 reload 之后
        joined = "".join(run2._log)
        assert "reload 之前" in joined and "reload 之后" in joined
        print("test_resume_seeds_log_from_store OK")

    _with_clock(body)


def test_resume_then_inplace_writes_hit_right_index():
    """预热之后再开槽，覆写必须落在正确的绝对下标上（不是从 0 重新数）。"""

    def body(clock):
        store = InMemoryRunStore()
        for part in [sse({"content": "旧一"}), sse({"content": "旧二"}), sse({"content": "旧三"})]:
            store.append_chunks("rid2", [part])
        store.create_run("rid2", "u1", "s1")

        run = _new_run(store, run_id="rid2")
        assert len(run._log) == 3

        async def go():
            await run.emit(trc(0, "x"))
            clock.advance(2.5)
            await run.emit(trc(0, "y"))      # 开槽 → 绝对下标 3
            clock.advance(2.5)
            await run.emit(trc(0, "z"))      # 覆写下标 3
            await run.finish(RunStatus.DONE)

        asyncio.run(go())
        buf = store.buffer_range("rid2", 0)
        assert run._log == buf
        assert len(buf) == 4, buf
        assert parse(buf[0])["content"] == "旧一", "预热段被写坏了"
        assert parse(buf[2])["content"] == "旧三", "预热段被写坏了"
        assert parse(buf[3])["set"]["stdout"] == "xyz", parse(buf[3])
        print("test_resume_then_inplace_writes_hit_right_index OK")

    _with_clock(body)


# ── 4. 降级路径：一份快照都不能丢 ────────────────────────────────────────────

class _RejectingStore(InMemoryRunStore):
    """replace_chunk 一律拒绝（模拟越界 / 连接抖动）。"""

    def replace_chunk(self, run_id, index, part):
        return False


class _RaisingStore(InMemoryRunStore):
    """replace_chunk 直接抛（模拟 Redis 断连）。"""

    def replace_chunk(self, run_id, index, part):
        raise RuntimeError("redis gone")


def _run_snapshot_sequence(store):
    def body(clock):
        run = _new_run(store, run_id="rdeg")

        async def go():
            await run.emit(trc(0, "a"))
            for i in range(3):
                clock.advance(2.5)
                await run.emit(trc(0, f"{i}"))
            await run.finish(RunStatus.DONE)

        asyncio.run(go())
        return run

    return _with_clock(body)


def _assert_degraded_but_sound(run, store, label):
    """降级后的三条底线：长度不分叉、终态在、原地覆写已关。

    **长度绝不能分叉** —— 长度就是游标，分叉即错位。所以覆写失败时只关能力、不补追加
    （补了 store 会比 log 多一条）。store 那格可能暂时留着上一版快照，但窗口终态会以
    追加形式落在它后面，``set`` 整键覆盖语义使回放自愈。
    """
    buf = store.buffer_range("rdeg", 0)
    assert len(buf) == len(run._log), (
        f"{label}: log 与 store 长度分叉 log={len(run._log)} store={len(buf)}"
    )
    assert parse(buf[-1])["set"]["stdout"] == "a012", f"{label}: 终态丢了 {parse(buf[-1])}"
    assert run._inplace_ok is False, f"{label}: 失败后必须对该 run 永久关闭原地覆写"


def test_degrades_to_append_when_store_rejects():
    store = _RejectingStore()
    run = _run_snapshot_sequence(store)
    _assert_degraded_but_sound(run, store, "reject")
    print("test_degrades_to_append_when_store_rejects OK")


def test_degrades_to_append_when_store_raises():
    store = _RaisingStore()
    run = _run_snapshot_sequence(store)
    _assert_degraded_but_sound(run, store, "raise")
    print("test_degrades_to_append_when_store_raises OK")


def test_degrades_to_append_when_store_lacks_replace():
    """老 store（没实现 replace_chunk）：能力探测在动 log 之前，全程只走追加。"""
    store = InMemoryRunStore()
    store.replace_chunk = None  # 实例属性遮住类方法 = 老实现的等价物
    run = _run_snapshot_sequence(store)
    _assert_degraded_but_sound(run, store, "no-replace")
    # 探测发生在构造期 → 一次覆写都没试过，条数与「逐份追加」的历史行为完全一致
    assert len(run._log) == 4, run._log
    print("test_degrades_to_append_when_store_lacks_replace OK")


def test_gray_switch_off_restores_append_behavior():
    """FLOPS_CHATV2_INPLACE_SNAPSHOT=0 → 回到逐份追加的历史行为（一秒回退）。"""
    prev = os.environ.get(sc._INPLACE_SNAPSHOT_ENV)
    os.environ[sc._INPLACE_SNAPSHOT_ENV] = "0"
    try:
        store = InMemoryRunStore()
        run = _run_snapshot_sequence(store)
        buf = store.buffer_range("rdeg", 0)
        # 3 份周期快照 + 1 份收尾 = 4 条，全部追加
        assert len(buf) == 4, buf
        assert run._open_slot is None
        assert parse(buf[-1])["set"]["stdout"] == "a012"
    finally:
        if prev is None:
            os.environ.pop(sc._INPLACE_SNAPSHOT_ENV, None)
        else:
            os.environ[sc._INPLACE_SNAPSHOT_ENV] = prev
    print("test_gray_switch_off_restores_append_behavior OK")


# ── 5. 快照 stdout 封顶 ──────────────────────────────────────────────────────

def test_snapshot_stdout_is_tail_capped():
    """快照只喂 UI 回放，不封顶的话每 2 秒 LSET 一份几十 MB —— 存储治好了写放大还在。"""
    cap = sc._TRC_SNAPSHOT_STDOUT_TAIL_CAP
    merged = {}
    merged = sc.merge_tool_result_chunk(merged, {"stdout_append": "A" * (cap + 5000)})
    assert len(merged["stdout"]) == cap, len(merged["stdout"])
    merged = sc.merge_tool_result_chunk(merged, {"stdout_append": "TAIL"})
    assert len(merged["stdout"]) == cap
    assert merged["stdout"].endswith("TAIL"), "封顶必须保留**末尾**（终端看的是最新输出）"
    print("test_snapshot_stdout_is_tail_capped OK")


# ── 6. 不认识 LogWrite 的合并器照常工作 ──────────────────────────────────────

def test_plain_string_parts_still_append():
    """PassthroughCoalescer / 第三方实现只吐裸事件 —— 必须一如既往地追加。"""
    store = InMemoryRunStore()
    run = Run("rplain", session_id="s1", owner_id="u1", store=store)

    async def go():
        for i in range(3):
            await run.emit(f"e{i}")
        await run.finish(RunStatus.DONE)

    asyncio.run(go())
    assert run._log == ["e0", "e1", "e2"]
    assert store.buffer_range("rplain", 0) == ["e0", "e1", "e2"]
    assert run._open_slot is None
    print("test_plain_string_parts_still_append OK")


def test_logwrite_roundtrip_unwraps_into_log():
    """log / store 里存的必须是裸事件 —— LogWrite 不能泄漏到 SSE 层。"""

    class _SlotCoalescer:
        def __init__(self):
            self.n = 0

        def feed(self, event):
            self.n += 1
            return [LogWrite(f"snap{self.n}", replaces_open_slot=True)]

        def flush(self):
            return []

    store = InMemoryRunStore()
    run = Run("rlw", session_id="s1", owner_id="u1", coalescer=_SlotCoalescer(), store=store)

    async def go():
        for _ in range(4):
            await run.emit("x")
        await run.finish(RunStatus.DONE)

    asyncio.run(go())
    assert run._log == ["snap4"], run._log
    assert store.buffer_range("rlw", 0) == ["snap4"]
    assert all(isinstance(p, str) for p in run._log)
    print("test_logwrite_roundtrip_unwraps_into_log OK")


# ── 7. Redis 实现：LSET 语义 + 孤儿 TTL 护栏 ─────────────────────────────────

class _FakeRedis:
    """够用的 LIST/HASH 假件：只实现本测试用到的命令。"""

    def __init__(self):
        self.lists = {}
        self.hashes = {}
        self.ttls = {}

    def rpush(self, key, *vals):
        self.lists.setdefault(key, []).extend(vals)
        return len(self.lists[key])

    def llen(self, key):
        return len(self.lists.get(key, []))

    def lrange(self, key, start, end):
        buf = self.lists.get(key, [])
        return buf[start:] if end == -1 else buf[start:end + 1]

    def lset(self, key, index, val):
        buf = self.lists.get(key)
        if buf is None or index >= len(buf):
            raise Exception("ERR index out of range")
        buf[index] = val
        return True

    def ttl(self, key):
        if key not in self.lists and key not in self.hashes:
            return -2
        return self.ttls.get(key, -1)

    def expire(self, key, sec):
        self.ttls[key] = sec
        return True

    def exists(self, key):
        return 1 if (key in self.lists or key in self.hashes) else 0

    def hset(self, key, *a, **kw):
        self.hashes.setdefault(key, {})
        return 1


def test_redis_store_replace_chunk_lset_and_bounds():
    from agent.conversation_system.chatv2_state_impl import ChatV2RunStore, _buffer_key, _meta_key

    r = _FakeRedis()
    store = ChatV2RunStore(r)
    r.hashes[_meta_key("rr")] = {"status": "running"}  # 有 meta = 运行中，不该被补 TTL
    store.append_chunks("rr", ["a", "b", "c"])

    assert store.replace_chunk("rr", 1, "B") is True
    assert r.lists[_buffer_key("rr")] == ["a", "B", "c"]
    assert store.buffer_len("rr") == 3, "LSET 绝不能改变 LIST 长度"

    # 越界 / 负数一律拒绝，绝不静默扩展或写坏别的位置
    assert store.replace_chunk("rr", 3, "X") is False
    assert store.replace_chunk("rr", -1, "X") is False
    assert store.replace_chunk("nope", 0, "X") is False
    assert r.lists[_buffer_key("rr")] == ["a", "B", "c"]
    print("test_redis_store_replace_chunk_lset_and_bounds OK")


def test_redis_store_append_reattaches_ttl_for_orphan():
    """迟到的 RPUSH 会把已过期的 buffer key 重建成**无 TTL** —— 那正是线上 8 个孤儿的来源。
    meta 已不在时补一个回放窗口 TTL，让它自然消失。"""
    from agent.conversation_system.chatv2_state_impl import (
        ChatV2RunStore, _DONE_TTL_SECONDS, _buffer_key, _meta_key,
    )

    r = _FakeRedis()
    store = ChatV2RunStore(r)

    # meta 已过期（不存在）+ 迟到的 push → 补 TTL
    store.append_chunks("orphan", ["late"])
    assert r.ttls.get(_buffer_key("orphan")) == _DONE_TTL_SECONDS

    # 正常运行中的 run（meta 在）不该被补 TTL —— 它本来就该无限期存活
    r.hashes[_meta_key("live")] = {"status": "running"}
    store.append_chunks("live", ["x"])
    assert _buffer_key("live") not in r.ttls
    print("test_redis_store_append_reattaches_ttl_for_orphan OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} IN-PLACE SNAPSHOT TESTS PASSED")
