"""内核 Inbox —— 回合外输入的两种投递时机，以及「投递绝不补造轮次」。

背景（真实事故，2026-07-23 修复）：产品自铸的续跑逻辑在**工具步末**消费了
「等收束再发」的队列，还为此补了一条空 assistant 轮 —— content='' 且无
tool_calls，落库成永久的「损坏消息」。机制收进内核后，这里钉死三件事：

1. ``deliver="step"``：本步工具跑完、下次调模型之前投递（最近的循环间隔点）；
2. ``deliver="turn"``：等这轮工作收束（模型不再要工具）后作为新用户回合续跑；
   工具步末**绝不**投递 turn 级消息；
3. 两种投递都只是原样 append —— 历史里永远不出现「既无 content 又无 tool_calls」
   的 assistant 轮（zombie 回归守卫）。

Run: ``python3 backend/tests/test_kernel_inbox.py`` (or via pytest).
"""
import asyncio
import os
import sys
from types import SimpleNamespace

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent import AgentRuntime, MemoryInbox, Session  # noqa: E402


def _chunk(content=None, tool_call=None, finish=None):
    delta = SimpleNamespace(content=content, reasoning_content=None, tool_calls=None)
    if tool_call is not None:
        idx, name, args = tool_call
        delta.tool_calls = [SimpleNamespace(
            index=idx, id=f"call_{name}_{idx}",
            function=SimpleNamespace(name=name, arguments=args),
        )]
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish)],
                           usage=None)


class ScriptedLLM:
    """每次 acompletion 按脚本吐一步：("tool", name, args) 或 ("text", 正文)。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0
        self.seen_messages = []          # 每步收到的 messages 快照（浅拷贝）

    async def acompletion(self, **kw):
        self.seen_messages.append([dict(m) for m in kw.get("messages", [])])
        step = self.script.pop(0)
        self.calls += 1

        async def _stream():
            if step[0] == "tool":
                yield _chunk(tool_call=(0, step[1], step[2]))
                yield _chunk(finish="tool_calls")
            else:
                yield _chunk(content=step[1])
                yield _chunk(finish="stop")

        return _stream()


def _drive(runtime, session, inject_after_start=None):
    """跑一轮到终态。inject_after_start(runtime) 在 run 起来后立刻执行（模拟
    「agent 在跑时用户又发了一条」—— 首步 LLM 前入队即可命中首个边界）。"""
    async def _go():
        run = runtime.start(session)
        if inject_after_start is not None:
            inject_after_start(runtime)
        async for _ in run:
            pass
        return run.status
    return asyncio.run(_go())


def _no_zombie(session):
    for m in session.messages:
        if m.get("role") != "assistant":
            continue
        has_content = isinstance(m.get("content"), str) and m["content"].strip() != ""
        has_tc = bool(m.get("tool_calls"))
        assert has_content or has_tc, f"zombie assistant 轮混进了历史: {m!r}"


def test_step_delivery_lands_at_tool_boundary():
    """deliver="step"：插话落在工具结果之后、下一步 LLM 请求之前 —— 模型下一步即见。"""
    llm = ScriptedLLM([
        ("tool", "probe", "{}"),
        ("text", "收到插话，一并处理完了"),
    ])
    runtime = AgentRuntime(llm=llm, tools=[{
        "schema": {"type": "function", "function": {"name": "probe", "parameters": {}}},
        "fn": lambda **kw: {"ok": True},
    }])
    session = Session("s_step", messages=[{"role": "user", "content": "干活"}])
    status = _drive(
        runtime, session,
        inject_after_start=lambda rt: rt.deliver(
            "s_step", {"role": "user", "content": "补充：顺便看下这个"}, when="step"),
    )
    assert str(status.value if hasattr(status, "value") else status).lower().endswith("done")
    roles = [(m["role"], bool(m.get("tool_calls"))) for m in session.messages]
    # user → assistant(tool) → tool → user(插话) → assistant(text)
    assert roles == [("user", False), ("assistant", True), ("tool", False),
                     ("user", False), ("assistant", False)], roles
    # 第二步 LLM 请求里已能看到插话
    assert any(m.get("content") == "补充：顺便看下这个" for m in llm.seen_messages[1])
    _no_zombie(session)
    print("test_step_delivery_lands_at_tool_boundary OK")


def test_turn_delivery_waits_for_turn_end():
    """deliver="turn"：工具步末不投递；等模型收尾（不再要工具）后作为新回合续跑同一 run。"""
    llm = ScriptedLLM([
        ("tool", "probe", "{}"),
        ("text", "第一件事做完了"),
        ("text", "第二件事也回复了"),
    ])
    runtime = AgentRuntime(llm=llm, tools=[{
        "schema": {"type": "function", "function": {"name": "probe", "parameters": {}}},
        "fn": lambda **kw: {"ok": True},
    }])
    session = Session("s_turn", messages=[{"role": "user", "content": "先做第一件事"}])
    _drive(
        runtime, session,
        inject_after_start=lambda rt: rt.deliver(
            "s_turn", {"role": "user", "content": "做完再看第二件事"}, when="turn"),
    )
    assert llm.calls == 3                      # 收束点续跑，同一 run 多跑了一步
    # 工具步末（第二步请求）还看不到 turn 级消息；收束后（第三步请求）才看到
    assert not any(m.get("content") == "做完再看第二件事" for m in llm.seen_messages[1])
    assert any(m.get("content") == "做完再看第二件事" for m in llm.seen_messages[2])
    # 投递点：排在收尾正文轮之后（历史完整，无需也不许补轮次）
    idx_reply = next(i for i, m in enumerate(session.messages)
                     if m["role"] == "assistant" and m.get("content") == "第一件事做完了")
    idx_inject = next(i for i, m in enumerate(session.messages)
                      if m.get("content") == "做完再看第二件事")
    assert idx_inject == idx_reply + 1
    _no_zombie(session)
    print("test_turn_delivery_waits_for_turn_end OK")


def test_step_message_not_stranded_when_no_more_tool_steps():
    """「找最近的间隔点」的兜底：模型直接收尾、再没有工具步时，step 消息在收束点
    投递（收束点也是间隔点），绝不滞留到 run 结束之后。"""
    llm = ScriptedLLM([
        ("text", "直接答完"),
        ("text", "补上插话的回应"),
    ])
    runtime = AgentRuntime(llm=llm, tools=[])
    session = Session("s_fallback", messages=[{"role": "user", "content": "问个事"}])
    _drive(
        runtime, session,
        inject_after_start=lambda rt: rt.deliver(
            "s_fallback", {"role": "user", "content": "还有一条"}, when="step"),
    )
    assert llm.calls == 2
    assert any(m.get("content") == "还有一条" for m in session.messages)
    _no_zombie(session)
    print("test_step_message_not_stranded_when_no_more_tool_steps OK")


def test_memory_inbox_fifo_and_isolation():
    """MemoryInbox：会话隔离 + 同队列 FIFO + poll 即取走。"""
    inbox = MemoryInbox()
    inbox.push("a", {"role": "user", "content": "1"})
    inbox.push("a", {"role": "user", "content": "2"})
    inbox.push("b", {"role": "user", "content": "x"}, deliver="step")
    s_a = SimpleNamespace(session_id="a")
    s_b = SimpleNamespace(session_id="b")
    assert asyncio.run(inbox.poll(s_a, "step")) == []          # turn 级不在间隔点投
    got = asyncio.run(inbox.poll(s_a, "turn"))
    assert [m["content"] for m in got] == ["1", "2"]
    assert asyncio.run(inbox.poll(s_a, "turn")) == []          # 取走即空
    assert [m["content"] for m in asyncio.run(inbox.poll(s_b, "step"))] == ["x"]
    try:
        inbox.push("a", {"role": "user", "content": "?"}, deliver="later")
        raise AssertionError("非法 deliver 应当报错")
    except ValueError:
        pass
    print("test_memory_inbox_fifo_and_isolation OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} TESTS PASSED")
