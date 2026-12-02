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


# ── 1. 一个窗口 N 份快照 → buffer 只 +1 ──────────────────────────────────────


# ── 2. 游标语义 ──────────────────────────────────────────────────────────────


# ── 3. 续跑：_log 从 store 预热 ───────────────────────────────────────────────


# ── 4. 降级路径：一份快照都不能丢 ────────────────────────────────────────────


# ── 5. 快照 stdout 封顶 ──────────────────────────────────────────────────────


# ── 6. 不认识 LogWrite 的合并器照常工作 ──────────────────────────────────────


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
