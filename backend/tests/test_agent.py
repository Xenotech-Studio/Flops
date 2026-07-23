"""Agent 实体单测 —— 「这个助手是谁」怎么进 prompt、记忆什么时候更新。

两条主线：
1. **身份组装的时机与顺序**（人设在前、记忆在后、system 只有一条）；
2. **记忆的失败方向**（读不到就少记得一点，绝不把一次正常回复变成报错）。
"""
import asyncio
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent import Agent  # noqa: E402


class FakeMemory:
    def __init__(self, text="记得用户叫小明", explode_recall=False, explode_remember=False):
        self.text = text
        self.explode_recall = explode_recall
        self.explode_remember = explode_remember
        self.remembered = []
        self.recalled_queries = []

    async def recall(self, session, *, query=None):
        if self.explode_recall:
            raise RuntimeError("记忆后端挂了")
        self.recalled_queries.append(query)
        return self.text

    async def remember(self, session):
        if self.explode_remember:
            raise RuntimeError("蒸馏失败")
        self.remembered.append(session)


def compose(agent, request=None, **kw):
    return asyncio.run(agent.compose_request(request or {"messages": []}, **kw))


def system_of(request):
    msgs = request["messages"]
    return msgs[0]["content"] if msgs and msgs[0]["role"] == "system" else None


# ── 身份进 prompt ────────────────────────────────────────────────────────────

def test_instructions_become_the_system_message():
    r = compose(Agent(instructions="你是一个严谨的助手"))
    assert system_of(r) == "你是一个严谨的助手"
    print("test_instructions_become_the_system_message OK")


def test_persona_comes_before_memory():
    """人设是稳定的自我描述，记忆是随时间变的事实。

    倒过来的话，后写的人设会显得像在纠正刚读到的记忆。
    """
    r = compose(Agent(instructions="你是助手", memory=FakeMemory("用户叫小明")))
    assert system_of(r).index("你是助手") < system_of(r).index("用户叫小明")
    print("test_persona_comes_before_memory OK")


def test_existing_system_message_is_merged_not_duplicated():
    """多条 system 在各家 provider 上处理不一致（合并/只认第一条/报错）——
    不该让人设是否生效取决于换了哪个模型。"""
    r = compose(Agent(instructions="你是助手"),
                {"messages": [{"role": "system", "content": "原有指令"},
                              {"role": "user", "content": "hi"}]})
    roles = [m["role"] for m in r["messages"]]
    assert roles.count("system") == 1
    assert "你是助手" in system_of(r) and "原有指令" in system_of(r)
    print("test_existing_system_message_is_merged_not_duplicated OK")


def test_no_system_message_added_when_there_is_nothing_to_say():
    """没人设也没记忆时不该插一条空 system —— 那是一条平白的噪声。"""
    r = compose(Agent(), {"messages": [{"role": "user", "content": "hi"}]})
    assert [m["role"] for m in r["messages"]] == ["user"]
    print("test_no_system_message_added_when_there_is_nothing_to_say OK")


def test_history_order_is_preserved():
    r = compose(Agent(instructions="P"),
                {"messages": [{"role": "user", "content": "1"},
                              {"role": "assistant", "content": "2"}]})
    assert [m["role"] for m in r["messages"]] == ["system", "user", "assistant"]
    print("test_history_order_is_preserved OK")


# ── 工具集：None 与空列表是两件事 ───────────────────────────────────────────

def test_none_tools_keeps_the_runtime_default():
    r = compose(Agent(), {"messages": [], "tools": ["runtime-tool"]})
    assert r["tools"] == ["runtime-tool"], "没配置 = 用全集"
    print("test_none_tools_keeps_the_runtime_default OK")


def test_empty_tool_list_means_no_tools_at_all():
    """一个只聊天的人设要能明确表达「我不用工具」，而不是被当成「没配置，那就全给上」。"""
    r = compose(Agent(tools=[]), {"messages": [], "tools": ["runtime-tool"]})
    assert r["tools"] == []
    print("test_empty_tool_list_means_no_tools_at_all OK")


def test_agent_tools_narrow_the_visible_set():
    r = compose(Agent(tools=["only-this"]), {"messages": [], "tools": ["a", "b"]})
    assert r["tools"] == ["only-this"]
    print("test_agent_tools_narrow_the_visible_set OK")


def test_agent_model_overrides_runtime_model():
    assert compose(Agent(model="m-2"), {"messages": [], "model": "m-1"})["model"] == "m-2"
    assert compose(Agent(), {"messages": [], "model": "m-1"})["model"] == "m-1"
    print("test_agent_model_overrides_runtime_model OK")


# ── 记忆读取 ─────────────────────────────────────────────────────────────────

def test_recall_sees_the_current_query():
    """看得到本轮 query，产品才能只取相关的部分而不是每次塞进全部记忆。"""
    mem = FakeMemory()
    compose(Agent(memory=mem), query="今天天气")
    assert mem.recalled_queries == ["今天天气"]
    print("test_recall_sees_the_current_query OK")


def test_recall_failure_degrades_instead_of_breaking_the_turn():
    """读不到记忆的回复是「今天有点健忘」，读不到就报错的回复是「这个功能坏了」。

    前者用户还能用，后者不能 —— 何况记忆后端往往是可选组件。
    """
    r = compose(Agent(instructions="你是助手", memory=FakeMemory(explode_recall=True)))
    assert system_of(r) == "你是助手", "人设照常，只是没有记忆"
    print("test_recall_failure_degrades_instead_of_breaking_the_turn OK")


def test_empty_memory_adds_nothing():
    r = compose(Agent(instructions="P", memory=FakeMemory("   ")))
    assert system_of(r) == "P"
    print("test_empty_memory_adds_nothing OK")


# ── 记忆更新 ─────────────────────────────────────────────────────────────────

def test_remember_runs_in_the_background():
    """不能 await —— remember 往往是几次 LLM 调用，等它意味着订阅者的流多等几秒，
    用户已经读完回复了界面还在转。"""
    mem = FakeMemory()

    async def _go():
        agent = Agent(memory=mem)
        task = agent.schedule_remember({"sid": "s1"})
        assert mem.remembered == [], "调用时不该已经跑完 —— 那说明是同步等的"
        await task
        return mem.remembered

    assert asyncio.run(_go()) == [{"sid": "s1"}]
    print("test_remember_runs_in_the_background OK")


def test_remember_failure_is_swallowed():
    """记忆没更新 = 下次少记得一点；让它把一次正常回复变成报错则是本末倒置。"""
    async def _go():
        agent = Agent(memory=FakeMemory(explode_remember=True))
        await agent.schedule_remember({})      # 不该抛

    asyncio.run(_go())
    print("test_remember_failure_is_swallowed OK")


def test_no_memory_means_nothing_scheduled():
    async def _go():
        return Agent().schedule_remember({})

    assert asyncio.run(_go()) is None
    print("test_no_memory_means_nothing_scheduled OK")


def test_scheduling_outside_an_event_loop_is_a_noop():
    """产品可能在同步上下文里收尾 —— 不该因此炸掉。"""
    assert Agent(memory=FakeMemory()).schedule_remember({}) is None
    print("test_scheduling_outside_an_event_loop_is_a_noop OK")


# ── 与循环的接缝 ─────────────────────────────────────────────────────────────

def test_runner_only_remembers_completed_turns():
    """被打断/失败的一轮内容不完整，拿它去蒸馏会把半截事实写进长期记忆。"""
    import inspect

    from flops_agent.engine.runner import Runner

    src = inspect.getsource(Runner.finalize)
    assert "schedule_remember" in src and "RunStatus.DONE" in src
    print("test_runner_only_remembers_completed_turns OK")


def test_session_agent_wins_over_runtime_agent():
    """一个进程可以有多个人设 —— 会话级要能盖过 runtime 级。"""
    from flops_agent.engine.runner import Runner

    runner = Runner.__new__(Runner)
    runner.session = type("S", (), {"agent": "session-agent"})()
    runner.runtime = type("R", (), {"agent": "runtime-agent"})()
    assert runner.agent == "session-agent"

    runner.session = type("S", (), {"agent": None})()
    assert runner.agent == "runtime-agent"
    print("test_session_agent_wins_over_runtime_agent OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} AGENT TESTS PASSED")
