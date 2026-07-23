"""宿主进程（server 层）—— 装配 Runtime、聊天/取消端点、启动恢复。

这是三个**独立进程**之一。只依赖 pip 装的 ``flops_agent`` 包，不 import 另外两层
（local_executor / frontend）—— 三层之间靠 HTTP/WS 通信，不靠 Python import。
跑：``python server.py``。

这一层的职责是**接线**：把内核的机制（执行、投递、持久化、打断、恢复）接上具体
部署事实（用哪个库、密钥从哪来、HTTP 长什么样）。凡是这里出现了本该是机制的
东西，都标了 ``GAP:``（汇总见 GAPS.md）。

对照 Flops：真实 server.py 就是这个形状，只是 InMemory* 换 Redis/SQLite、
ScriptedLLM 换 litellm 包装、进程内执行器换成 WS 转发到 local_executor 进程。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any, AsyncIterator, Dict, List, Optional

# pip 装了 flops_agent 的话这行不需要；仓库内直接跑时把 backend/ 加进 path。
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from flops_agent import (  # noqa: E402
    Agent,
    Contributor,
    InMemoryDatabase,
    Query,
    Runner,
    Runtime,
    SampleDeepseekClient,
    ToolContext,
)


# ══════════════════════════════════════════════════════════════════════════
# 1. 工具目录 —— server 声明 schema（它才是拼 LLM 请求的那方）
# ══════════════════════════════════════════════════════════════════════════
#
# 工具的「长什么样」（schema）在 server，「怎么执行」在 executor 进程。两端各自
# 认识同一个工具名 `run_command` —— 这份重复是对的：真实部署里 server 与
# executor 是两个 repo，只约定工具名与参数形状，不共享代码。

TOOLS: List[dict] = [
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "在执行端机器上跑一条 shell 命令",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
]


class SafetyInspector:
    """危险命令识别（before_tool 用）。真实产品是规则库 + LLM 审核。"""

    @staticmethod
    def inspect(command: str) -> str:
        return "block" if "rm -rf" in command else "allow"


# ══════════════════════════════════════════════════════════════════════════
# 2. 工具执行 seam —— server 侧适配器
# ══════════════════════════════════════════════════════════════════════════

class ExecutorAdapter:
    """内核 ToolExecutor 实现（server 进程）。

    **真实部署**：把工具调用经 WS 下发到 local_executor 进程，执行端每段 stdout
    经 ``ctx.stream_sink`` 回喂内核（→ ToolResultDelta），run.stop 生效时经
    ``Run.on_stop`` 通知本适配器 → WS 下发 cancel_tool。

    **本示例**：为让 server.py 单文件可跑，把执行内联在此（模拟输出 + 尊重
    stream_sink）。换真 WS 适配器时，本类是唯一要改的地方。
    """

    async def execute(self, call: Any, ctx: ToolContext) -> Any:
        args = json.loads(call.function.arguments or "{}")
        command = args.get("command", "")
        stdout = ""
        for seg in (f"$ {command}\n", "line-1\n", "(done)\n"):
            stdout += seg
            if ctx.stream_sink is not None:
                ctx.stream_sink({"op": "append", "path": "stdout", "value": seg})
            await asyncio.sleep(0)
        return {"ok": True, "stdout": stdout}


# ══════════════════════════════════════════════════════════════════════════
# 3. 产品的 Runner —— 覆写点即产品策略
# ══════════════════════════════════════════════════════════════════════════

class SampleRunner(Runner):
    async def before_tool(self, call: Any) -> tuple:
        """执行前门禁：危险命令审核不通过则拒绝（当作工具结果交回模型改做法）。"""
        args = json.loads(call.function.arguments or "{}")
        if call.function.name == "run_command":
            if SafetyInspector.inspect(args.get("command", "")) == "block":
                return False, {"error": "blocked", "need_user_confirm": True}
        return True, None


# ══════════════════════════════════════════════════════════════════════════
# 4. LLM / Memory / RunStore seam —— 产品实现
# ══════════════════════════════════════════════════════════════════════════

class ScriptedLLM:
    """脚本化流式 client —— **测试替身**：按剧本回放固定 chunk，离线确定性。
    真实运行用内核自带的 SampleDeepseekClient（见 main），或自实现 LLMStreamClient。"""

    def __init__(self, script: List[Dict[str, Any]]):
        self._script, self._i = script, 0

    async def acompletion(self, **request) -> Any:
        turn = self._script[self._i]
        self._i += 1
        return _ScriptedStream(turn)


class _ScriptedStream:
    def __init__(self, turn: Dict[str, Any]):
        self._chunks, self._i = _turn_to_chunks(turn), 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._i >= len(self._chunks):
            raise StopAsyncIteration
        c = self._chunks[self._i]
        self._i += 1
        return c


def _turn_to_chunks(turn: Dict[str, Any]) -> list:
    from types import SimpleNamespace as SN

    def _chunk(**delta):
        return SN(choices=[SN(delta=SN(**{"content": None, "reasoning_content": None,
                                          "tool_calls": None, **delta}),
                              finish_reason=None, index=0)], usage=None)
    out = [_chunk(content=p) for p in turn.get("chunks", [])]
    for tc in turn.get("tool_calls", []):
        out.append(_chunk(tool_calls=[SN(index=0, id=tc["id"], type="function",
                                         function=SN(name=tc["name"],
                                                     arguments=json.dumps(tc["arguments"])))]))
    if turn.get("content"):
        out.append(_chunk(content=turn["content"]))
    return out


class NotebookMemory:
    """agent 记忆。内核规定何时调用（recall 构建请求时 / remember 回合后），
    存哪、怎么蒸馏由产品定。"""

    def __init__(self):
        self.notes: List[str] = []

    async def recall(self, session: Any, *, query: Any = None) -> str:
        return "\n".join(f"- {n}" for n in self.notes)

    async def remember(self, session: Any) -> None:
        last = next((m["content"] for m in reversed(session.messages)
                     if m.get("role") == "user"), "")
        if last:
            self.notes.append(f"用户说过：{last}")


class InMemoryRunStore:
    """RunStore 协议实现。真实产品是 Redis。三组成员：日志段落盘 / 终态标记 /
    可选的打断与恢复语义。"""

    def __init__(self):
        self._buffers: Dict[str, List[str]] = {}
        self._meta: Dict[str, Dict[str, Any]] = {}
        self._stop: set = set()

    def create_run(self, run_id, owner_id, session_id):
        self._meta[run_id] = {"owner_id": owner_id, "session_id": session_id, "status": "running"}
        self._buffers.setdefault(run_id, [])

    def append_chunks(self, run_id, parts):
        self._buffers.setdefault(run_id, []).extend(parts)

    def buffer_range(self, run_id, start):
        return self._buffers.get(run_id, [])[start:]

    def get_meta(self, run_id):
        m = self._meta.get(run_id)
        return type("M", (), m)() if m else None

    def mark_finished(self, run_id, status="done"):
        if run_id in self._meta:
            self._meta[run_id]["status"] = status

    def mark_interrupted(self, run_id):
        if run_id in self._meta:
            self._meta[run_id]["status"] = "interrupted"

    def request_stop(self, run_id):
        self._stop.add(run_id)

    def stop_requested(self, run_id):
        return run_id in self._stop

    def list_active_run_ids(self):
        return [r for r, m in self._meta.items() if m["status"] in ("running", "interrupted")]

    def mark_resuming(self, run_id):
        if run_id in self._meta:
            self._meta[run_id]["status"] = "running"
        return 1

    def delete_run(self, run_id):
        self._meta.pop(run_id, None)
        self._buffers.pop(run_id, None)


# ══════════════════════════════════════════════════════════════════════════
# 5. 端点 —— 聊天 / 取消 / 启动恢复
# ══════════════════════════════════════════════════════════════════════════

def build_runtime(llm: Any, agent: Optional[Agent] = None) -> Runtime:
    """产品启动时装配一次。全部 seam 在此接线；之后每个请求只 start。
    ``llm`` 是任意 LLMStreamClient —— 真实运行传 SampleDeepseekClient，测试传 ScriptedLLM。"""
    return Runtime(
        agent=agent,
        llm=llm,
        tools=TOOLS,
        database=InMemoryDatabase(),      # 真实产品：Redis cache-aside + SQLite
        run_store=InMemoryRunStore(),     # 真实产品：Redis
        executor=ExecutorAdapter(),       # 真实产品：WS 转发到 local_executor 进程
        runner=SampleRunner,
        model="sample-model",
    )


def _sse(event: Any) -> str:
    """内核事件 → SSE 行。

    GAP-1（SSE 序列化）：内核事件是 Python 对象，「怎么变成 wire 字节」没有内核
    默认实现，每个产品自写一遍（Flops 的 _sse_serialize 上百行）。事件类型名 →
    wire type 的映射也各自定义 → frontend 必须知道这套约定（GAP-5 同一枚硬币）。
    候选：内核给默认 JSON 序列化器 + 规范 wire type 表，产品只覆写要改的。
    """
    return "data: " + json.dumps({"type": type(event).__name__, "repr": str(event)[:120]}) + "\n\n"


async def handle_chat_request(runtime: Runtime, session_id: str, text: str,
                              *, owner_id: str = "u1") -> AsyncIterator[str]:
    """聊天端点。**没有循环**：起一个 run 就订阅，执行在后台继续，订阅者断线不
    影响那个 run —— 内核「执行与订阅分离」的直接结果。"""
    session = await runtime.load_session(session_id, owner_id=owner_id)
    # GAP-2（贡献分派）：真实产品这里有意图分派层（新消息/重答/继续/续跑…）。
    # 最小示例只有新消息 → 一个 Query。会话实体操作已是内核词汇，但「HTTP 请求
    # 翻成哪种意图」是产品协议，不该内核化 —— 见 GAPS.md。
    query = Query(content=text, by=Contributor.USER)
    run = runtime.start(session, query, context={"owner_id": owner_id})
    # 真实产品在这里先发 prelude 帧（v2_run/run_id），略。
    async for delivery in run.subscribe():
        yield _sse(delivery.event)


async def handle_cancel(runtime: Runtime, session_id: str) -> Dict[str, Any]:
    """取消端点：把「停这场对话」翻成内核 run.stop()。

    GAP-3（按会话取消）：内核只有 run.stop()（按 run 打断）；「这场对话当前的 run
    是哪个」要产品自己 runs.find(session_id) 再 stop，跨进程时还要自己 session→run
    映射后写 store.request_stop。候选：Runtime.stop_session(session_id) 收掉这两步。
    """
    run = runtime.runs.find(session_id)
    if run is not None:
        await run.stop()
        return {"stopped": True, "run_id": run.id}
    return {"stopped": False, "note": "no in-process run; would write store intent"}


async def on_startup(runtime: Runtime) -> int:
    """进程启动：把上一进程被打断的 run 接着跑。编排全在内核 recover，产品只给
    两个部署钩子（怎么重起跑、熔断放弃时清什么）。"""
    async def _resume(meta):
        pass   # GAP-4：怎么重起跑（密钥来源/session 重建）是部署事实，见 GAPS.md

    return await runtime.recover(_resume, on_gave_up=lambda meta: None)


# ══════════════════════════════════════════════════════════════════════════
# 6. 跑一遍（in-process 演示；真实部署是三进程 —— local_executor.py / frontend.html）
# ══════════════════════════════════════════════════════════════════════════

async def _demo(title: str, llm, text, agent=None):
    print(f"\n{'=' * 66}\n{title}\n{'=' * 66}")
    runtime = build_runtime(llm, agent=agent)
    async for line in handle_chat_request(runtime, "demo", text):
        print("  " + line.strip())


async def main() -> None:
    # 真实 LLM：给了 DEEPSEEK_API_KEY 就用内核自带的 SampleDeepseekClient 真连 DeepSeek
    key = os.environ.get("DEEPSEEK_API_KEY")
    if key:
        await _demo("真连 DeepSeek", SampleDeepseekClient(key), "用一句话说你是谁")
    else:
        print("（设 DEEPSEEK_API_KEY 可看真连 DeepSeek；以下用脚本替身演示机制）")

    # 机制展示用脚本替身（工具调用/安全门禁/记忆需要确定性，真模型不会按剧本调工具）
    await _demo("安全工具（脚本）", ScriptedLLM([
        {"tool_calls": [{"id": "c1", "name": "run_command", "arguments": {"command": "ls"}}]},
        {"content": "列好了。"},
    ]), "看看目录")
    mem = NotebookMemory()
    agent = Agent(id="a1", name="小助手", instructions="话很少。", memory=mem, tools=[])
    await _demo("带人设与记忆（脚本）", ScriptedLLM([{"chunks": ["好的。"]}]), "我叫小明", agent=agent)
    await asyncio.sleep(0.05)
    print(f"    记忆：{mem.notes}")
    print("\n真实部署：本进程起 HTTP/WS server，另跑 python local_executor.py 连上来，"
          "浏览器开 frontend.html。三者只靠 wire 通信，无 Python 相互 import。")


if __name__ == "__main__":
    asyncio.run(main())
