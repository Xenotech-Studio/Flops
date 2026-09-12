"""示例产品的回归测试 —— 它必须一直能跑。

示例文件的价值全在「照着写就能用」。一旦框架改了签名而示例没跟上，它就从教程变成
了陷阱：读者照抄，然后在自己的代码里撞上同一个 TypeError，并且会以为是自己写错了。

所以这里不测输出好不好看，只测**它对着当前框架仍然成立**。
"""
import asyncio
import importlib.util
import os

_HERE = os.path.dirname(os.path.abspath(__file__))
_FLOPS_AGENT_ROOT = os.path.join(_HERE, "..", "flops_agent")

def load_sample():
    # 示例（docs/sample_product/）在 flops_agent 的 src/ 布局之外（git subtree 引入
    # 的独立仓库，docs/ 与 src/ 是平级），按文件路径加载，不依赖包边界。
    path = os.path.join(_FLOPS_AGENT_ROOT, "docs", "sample_product", "server.py")
    spec = importlib.util.spec_from_file_location("sample_product_server", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sample = load_sample()


def _sse_type(line: str) -> str:
    """从 handle_chat_request 吐出的 SSE 行里取事件 type（示例 server 的 wire 约定）。"""
    import json
    return json.loads(line[len("data: "):]).get("type", "?")


def collect(script, text):
    """跑一轮，收回所有事件类型名（解析 server 层的 SSE wire —— 端点吐的是字节，
    不是 Delivery 对象，这正是真实产品的形状）。"""
    async def _run():
        runtime = sample.build_runtime(sample.ScriptedLLM(script))
        return [_sse_type(line) async for line in sample.handle_chat_request(runtime, "t", text)]
    return asyncio.run(_run())


def test_sample_imports_against_the_current_kernel():
    """示例只 import 契约里有的名字 —— 框架删名字时这里先红。"""
    assert callable(sample.build_runtime) and callable(sample.handle_chat_request)
    print("test_sample_imports_against_the_current_kernel OK")


def test_plain_text_turn_streams_and_ends():
    events = collect([{"chunks": ["你好，", "世界"]}], "hi")
    assert events.count("text_delta") == 2
    assert events[-1] == "loop_finished"
    assert "error" not in events
    print("test_plain_text_turn_streams_and_ends OK")


def test_safe_tool_call_actually_executes():
    events = collect(
        [{"tool_calls": [{"id": "c1", "name": "run_command",
                          "arguments": {"command": "ls -la"}}]},
         {"content": "好了"}],
        "看看目录",
    )
    assert "tool_executing" in events, "不在危险规则表里的命令应当照常执行"
    assert "tool_result" in events and "error" not in events
    print("test_safe_tool_call_actually_executes OK")


def test_dangerous_command_is_blocked_before_execution():
    """核心示范：闸门在**执行前**拦下，不是执行完再说。

    ToolExecuting 出现就意味着命令已经在用户机器上跑了 —— 那时再拒绝毫无意义。
    """
    events = collect(
        [{"tool_calls": [{"id": "c2", "name": "run_command",
                          "arguments": {"command": "rm -rf /tmp/x"}}]}],
        "删掉",
    )
    assert "tool_executing" not in events, "危险命令不该走到执行"
    assert "tool_result" in events, "但要把拒绝当作工具结果交回模型，让它能改做法"
    print("test_dangerous_command_is_blocked_before_execution OK")


def test_run_failure_reaches_subscribers_as_an_error_event():
    """本轮补的框架行为：run 炸了要让订阅者看见。

    此前 finish() 只把错误记在 Run 对象上，订阅者收到的是普通结束哨兵 —— 无从区分
    「跑完了」和「炸了」，用户看到一段没有下文的回复且没有任何提示。
    """
    class Exploding:
        async def acompletion(self, **kw):
            raise RuntimeError("provider 挂了")

    async def _run():
        runtime = sample.build_runtime(sample.ScriptedLLM([]))
        runtime.llm = Exploding()
        session = runtime.load_session_sync("t")
        run = runtime.start(session, sample.Query(content="hi", by=sample.Contributor.USER))
        return [type(getattr(d, "event", d)).__name__ async for d in run.subscribe()]

    events = asyncio.run(_run())
    assert "Error" in events, "失败必须以 Error 事件送达订阅者"
    print("test_run_failure_reaches_subscribers_as_an_error_event OK")


def test_error_event_carries_the_reason():
    class Exploding:
        async def acompletion(self, **kw):
            raise RuntimeError("provider 挂了")

    async def _run():
        runtime = sample.build_runtime(sample.ScriptedLLM([]))
        runtime.llm = Exploding()
        session = runtime.load_session_sync("t")
        run = runtime.start(session, sample.Query(content="hi", by=sample.Contributor.USER))
        return [getattr(d, "event", d) async for d in run.subscribe()]

    errors = [e for e in asyncio.run(_run()) if type(e).__name__ == "Error"]
    assert errors and "provider 挂了" in errors[0].message
    print("test_error_event_carries_the_reason OK")


def test_session_round_trips_through_the_fine_grained_database():
    """本轮补的另一处：Runtime 用协议里真有的原语装配会话。

    此前它调 database.load_session / save_session —— Database 协议根本没声明这两个，
    框架自带的 InMemoryDatabase 也没有，照着协议实现后端的人一跑就 AttributeError。
    """
    async def _run():
        runtime = sample.build_runtime(sample.ScriptedLLM([{"chunks": ["记住了"]}]))
        session = runtime.load_session_sync("persist-me")
        run = runtime.start(session, sample.Query(content="你好", by=sample.Contributor.USER))
        async for _ in run.subscribe():
            pass
        return runtime.load_session_sync("persist-me")

    reloaded = asyncio.run(_run())
    assert reloaded.messages, "写进去的对话要能重新读出来"
    print("test_session_round_trips_through_the_fine_grained_database OK")


def test_agent_identity_reaches_the_llm_request():
    """接缝是活的：人设与记忆真的进了请求，而不只是实体本身自洽。"""
    seen = {}

    class Recording:
        async def acompletion(self, **request):
            seen.update(request)
            return sample._ScriptedStream({"chunks": ["好"]})

    async def _go():
        mem = sample.NotebookMemory()
        mem.notes.append("用户叫小明")
        agent = sample.Agent(instructions="你话很少", memory=mem)
        runtime = sample.build_runtime(sample.ScriptedLLM([]), agent=agent)
        runtime.llm = Recording()
        session = runtime.load_session_sync("t")
        run = runtime.start(session, sample.Query(content="hi", by=sample.Contributor.USER))
        async for _ in run.subscribe():
            pass

    asyncio.run(_go())
    system = [m for m in seen["messages"] if m.get("role") == "system"]
    assert len(system) == 1, "只该有一条 system"
    assert "你话很少" in system[0]["content"] and "用户叫小明" in system[0]["content"]
    # 工具不归 Agent：可见集合来自 runtime 注册表（根包永远可见）+ 会话已开包。
    assert [t["function"]["name"] for t in seen["tools"]] == ["run_command"]
    print("test_agent_identity_reaches_the_llm_request OK")


def test_memory_update_does_not_block_the_subscriber():
    """订阅者收完流时记忆还没写完 —— 这正是不 await 的意义。"""
    class SlowMemory(sample.NotebookMemory):
        async def remember(self, session):
            await asyncio.sleep(0.2)
            await super().remember(session)

    async def _go():
        mem = SlowMemory()
        agent = sample.Agent(instructions="p", memory=mem)
        runtime = sample.build_runtime(sample.ScriptedLLM([{"chunks": ["好"]}]), agent=agent)
        session = runtime.load_session_sync("t")
        run = runtime.start(session, sample.Query(content="hi", by=sample.Contributor.USER))
        async for _ in run.subscribe():
            pass
        return mem.notes                      # 流结束的这一刻

    assert asyncio.run(_go()) == [], "记忆若已写完，说明订阅者被记忆更新拖住了"
    print("test_memory_update_does_not_block_the_subscriber OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} SAMPLE-PRODUCT TESTS PASSED")
