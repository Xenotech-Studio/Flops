"""一个能跑的最小产品 —— flops_agent 的用法示范。

直接运行它：``python backend/flops_agent/docs/sample_product.py``
（不需要 API key、不需要 Redis —— LLM 与工具都是本文件里的假实现。）

它存在的理由
------------

白皮书讲的是**为什么**这样分层，这个文件回答**具体怎么写**：一个产品到底要提供
哪几样东西、Runner 该覆写哪几处、不覆写会怎样。同时它也是内核契约的第一个真实
使用者 —— 内核里任何一处「设计上说得通但用起来别扭」的地方，都会先在这里硌到。

三层责任
--------

    你的 HTTP 层         把请求翻译成 Query，把 Delivery 翻译成 SSE
         ↓
    你的 Runner          产品特有的决策：装什么工具、怎么落库、危险动作要不要问
         ↓
    flops_agent 内核      循环、订阅、取消、恢复 —— 这些每个产品都一样，不该重写

**能不覆写就不覆写。** 基类的实现不是空占位，是能用的默认行为；下面每个覆写都写了
「不写会怎样」，凡是答案为「没什么不好」的都不该出现在你的产品里。
"""
from __future__ import annotations

import asyncio
import os
import sys
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from flops_agent import (  # noqa: E402
    Agent,
    Contributor,
    InMemoryDatabase,
    Query,
    Runner,
    Runtime,
    Verdict,
    fallback_decision,
    scan,
)


def _call_name_args(call: Any):
    """工具调用的形态由你的 LLM 客户端决定 —— 内核不规定，所以产品自己解包。"""
    fn = getattr(call, "function", None) or {}
    name = getattr(fn, "name", None) or (fn.get("name") if isinstance(fn, dict) else None)
    args = getattr(fn, "arguments", None)
    if args is None and isinstance(fn, dict):
        args = fn.get("arguments")
    if isinstance(call, dict):
        name = name or call.get("name")
        args = args if args is not None else call.get("arguments")
    if isinstance(args, str):
        import json
        try:
            args = json.loads(args)
        except Exception:
            args = {}
    return str(name or ""), (args if isinstance(args, dict) else {})


# ══════════════════════════════════════════════════════════════════════════
# 1. 你的工具
# ══════════════════════════════════════════════════════════════════════════

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "在用户机器上执行一条命令。",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
]


DANGER_RULES = [
    {"id": "rm", "pattern": r"\brm\b", "label": "删除文件", "risk": "high"},
    {"id": "chmod", "pattern": r"\bchmod\b", "label": "修改权限", "risk": "medium"},
]
"""**哪些命令算危险是产品的判断**，内核只提供扫描与流程（见 flops_agent.safety）。

一个做代码助手的产品和一个做运维助手的产品，对 ``rm`` 的态度完全不同 ——
内核不替谁做这个决定。
"""


# ══════════════════════════════════════════════════════════════════════════
# 2. 你的 Runner
# ══════════════════════════════════════════════════════════════════════════

class SampleRunner(Runner):
    """一个产品级 Runner 的样子。

    下面覆写了 5 处，每处都注明「不覆写会怎样」。除此之外的二十多个扩展点全部
    用基类实现 —— 那才是常态。
    """

    # ── 产品的安全尺度 ────────────────────────────────────────────────────
    # 不覆写：所有工具调用直接执行。对「只读工具」的产品完全够用；
    # 一旦工具能改用户的东西，这里就得写。
    #
    # 契约：返回 (是否放行, 不放行时的替代结果)。替代结果会当成工具输出交回给模型，
    # 所以它要写成模型看得懂、能据此改做法的样子 —— 不是一句 denied。
    async def before_tool(self, call: Any) -> tuple:
        name, arguments = _call_name_args(call)
        if name != "run_command":
            return True, None

        command = str(arguments.get("command") or "")
        matched = scan(command, DANGER_RULES)
        if not matched:
            return True, None                                   # 不在规则表里，放行

        review = self.inspect(command, matched)
        if review.verdict is Verdict.ALLOW:
            return True, None
        return False, {
            "ok": False,
            "error": review.reason,
            "advice": review.advice,          # 给模型的下一步建议
            "matched": [m["label"] for m in matched],
        }

    def inspect(self, command: str, matched: List[Dict[str, Any]]):
        """把命令交给审核员。

        **审核员不可用时一律要求确认，绝不放行** —— 这条方向由内核的
        fallback_decision 固化，不由产品选择（见 flops_agent.safety 模块头）。
        真实产品这里是一次 LLM 调用；示例里直接走不可用分支，好让第三个场景演示
        这个兜底方向。
        """
        return fallback_decision(command, matched, "示例里没有接真的审核员")

    # ── 落库 ──────────────────────────────────────────────────────────────
    # 不覆写：基类会往 runtime.database 写，够用。
    # 需要写自己的存储（加密、分表、异构后端）时才覆写。
    async def persist(self) -> None:
        await super().persist()
        print(f"    [persist] 已存 {len(self.session.messages)} 条消息")

    # ── 观察点 ────────────────────────────────────────────────────────────
    # 不覆写：什么也不打印。日志/埋点/计费都挂在这类钩子上。
    async def on_step_end(self) -> None:
        print("    [step] 一步结束")

    async def on_tool_result(self, call: Any, result: Any, index: int) -> None:
        name, _ = _call_name_args(call)
        print(f"    [tool] {name} → {str(result)[:70]}")


# ══════════════════════════════════════════════════════════════════════════
# 3. 假的 LLM 与执行器（换成真的就是一个产品）
# ══════════════════════════════════════════════════════════════════════════

class ScriptedLLM:
    """按剧本回复。真实产品这里换成 litellm / openai 客户端。"""

    def __init__(self, script: List[Dict[str, Any]]):
        self.script = list(script)

    async def acompletion(self, **request) -> Any:
        """内核只认这一个方法（见 flops_agent.llm_client）：返回一个异步可迭代的流。

        真实实现还要负责 wire sanitize 与首字节前的退避重试 —— 那些是 provider
        的脾气，内核不该知道。
        """
        turn = self.script.pop(0) if self.script else {"content": "（没词了）"}
        return _ScriptedStream(turn)


class _ScriptedStream:
    """把剧本一条条吐成 OpenAI 风格的 chunk。"""

    def __init__(self, turn: Dict[str, Any]):
        self._chunks = list(turn.get("chunks") or ([turn["content"]] if turn.get("content") else []))
        self._calls = list(turn.get("tool_calls") or [])

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._chunks:
            return _chunk(content=self._chunks.pop(0))
        if self._calls:
            return _chunk(tool_call=self._calls.pop(0))
        raise StopAsyncIteration


def _chunk(*, content: str = None, tool_call: Dict[str, Any] = None):
    import json
    from types import SimpleNamespace

    delta = SimpleNamespace(content=content, tool_calls=None, reasoning_content=None)
    if tool_call is not None:
        delta.tool_calls = [SimpleNamespace(
            index=0, id=tool_call["id"], type="function",
            function=SimpleNamespace(
                name=tool_call["name"],
                arguments=json.dumps(tool_call.get("arguments") or {}, ensure_ascii=False),
            ),
        )]
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=None)])


class LocalExecutor:
    """假装在用户机器上跑命令。

    契约是 ``execute(call, ctx)`` —— 参数解包由执行器自己做（见 flops_agent.executor）。
    真实产品这里是「把调用发给用户机器上的执行端并等结果」。
    """

    async def execute(self, call: Any, ctx: Any = None) -> Any:
        name, arguments = _call_name_args(call)
        if name == "run_command":
            return {"ok": True, "stdout": f"(假装执行了 {arguments.get('command')!r})"}
        return {"ok": False, "error": f"未知工具 {name}"}


# ══════════════════════════════════════════════════════════════════════════
# 4. 你的 HTTP 层做的事
# ══════════════════════════════════════════════════════════════════════════

class NotebookMemory:
    """一份最简记忆：记住用户说过的话。

    **存哪、怎么蒸馏、多久过期全是产品的事** —— 内核只规定「拼请求时读、回合后写」。
    真实产品这里是 Redis + 一轮 LLM 整理。
    """

    def __init__(self):
        self.notes: List[str] = []

    async def recall(self, session: Any, *, query: Any = None) -> str:
        return ("【你记得】\n" + "\n".join(self.notes)) if self.notes else ""

    async def remember(self, session: Any) -> None:
        for m in getattr(session, "messages", []):
            if m.get("role") == "user" and m.get("content"):
                self.notes.append(str(m["content"])[:40])
        print(f"    [memory] 回合后更新，现有 {len(self.notes)} 条")


def build_runtime(script: List[Dict[str, Any]], agent: Optional[Agent] = None) -> Runtime:
    """产品启动时装配一次。之后每个请求都用它。"""
    return Runtime(
        agent=agent,
        llm=ScriptedLLM(script),
        tools=TOOLS,
        database=InMemoryDatabase(),      # 真实产品换成你的 Redis / Postgres 适配
        executor=LocalExecutor(),
        runner=SampleRunner,              # ← 产品把自己的 Runner 装进来
        model="sample-model",
    )


async def handle_chat_request(runtime: Runtime, session_id: str, text: str):
    """一个聊天端点长什么样。

    注意这里**没有循环**：起一个 run 就返回，然后订阅它。执行在后台继续，
    订阅者断线不影响 —— 这是内核「执行与订阅分离」的直接结果。
    """
    session = runtime.load_session_sync(session_id)
    query = Query(content=text, by=Contributor.USER)
    # start() 是**同步**的：它起一个 run 就返回，执行在后台跑。
    # 订阅者断线、超时、换设备接管都不影响那个 run —— 这是「执行与订阅分离」。
    run = runtime.start(session, query)

    async for delivery in run.subscribe():
        yield delivery                     # 你的 HTTP 层在这里翻译成 SSE


# ══════════════════════════════════════════════════════════════════════════
# 5. 跑一遍
# ══════════════════════════════════════════════════════════════════════════

async def demo(title: str, script: List[Dict[str, Any]], text: str,
               agent: Optional[Agent] = None) -> None:
    print(f"\n{'=' * 66}\n{title}\n{'=' * 66}")
    runtime = build_runtime(script, agent=agent)
    try:
        async for delivery in handle_chat_request(runtime, "demo-session", text):
            event = getattr(delivery, "event", delivery)
            print(f"  → {type(event).__name__}: {str(event)[:70]}")
    except Exception as e:
        print(f"  !! {type(e).__name__}: {e}")


async def main() -> None:
    await demo(
        "场景一：纯文字回复（不碰工具）",
        [{"chunks": ["你好，", "我是示例 agent。"]}],
        "你好",
    )
    await demo(
        "场景二：调用安全的工具",
        [
            {"tool_calls": [{"id": "c1", "name": "run_command",
                             "arguments": {"command": "ls -la"}}]},
            {"content": "目录列好了。"},
        ],
        "看看目录",
    )
    await demo(
        "场景三：危险命令 —— 审核员不可用，于是要求用户确认（而不是放行）",
        [
            {"tool_calls": [{"id": "c2", "name": "run_command",
                             "arguments": {"command": "rm -rf /tmp/x"}}]},
        ],
        "把 /tmp/x 删了",
    )
    memory = NotebookMemory()
    assistant = Agent(
        id="a1", name="小助手",
        instructions="你是一个话很少的助手。",
        memory=memory,
        tools=[],                    # 空列表 = 明确不给工具（不同于 None「用全集」）
    )
    await demo(
        "场景四：带人设与记忆的 agent",
        [{"chunks": ["好的。"]}],
        "我叫小明",
        agent=assistant,
    )
    await asyncio.sleep(0.05)        # 记忆在后台更新，不挡订阅者 —— 这里等它一下好演示
    print(f"    记忆内容：{memory.notes}")

    print(f"\n{'=' * 66}")
    print("看点：四个场景里产品代码只写了工具表、危险规则、一个 Runner、一份记忆。")
    print("循环、订阅、取消、挂起续起全在内核里，一行都没写。")


if __name__ == "__main__":
    asyncio.run(main())
