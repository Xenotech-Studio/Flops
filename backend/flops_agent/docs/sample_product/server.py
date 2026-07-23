"""宿主进程（server 层）—— 装配 Runtime、聊天/取消端点、启动恢复。

这一层的职责是**接线**：把内核的机制（执行、投递、持久化、打断、恢复）接上具体
部署事实（用哪个库、密钥从哪来、HTTP 长什么样）。理想情况下产品在这里只写「事实」，
不写「机制」。凡是这里出现了本该是机制的东西，都标了 ``GAP:``。

对照 Flops：真实的 server.py 就是这个形状，只是 InMemory* 换成 Redis/SQLite、
ScriptedLLM 换成 litellm 包装、进程内执行器换成 WS 转发到 local_executor。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any, AsyncIterator, Dict, List, Optional

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from flops_agent import (  # noqa: E402
    Agent,
    Contributor,
    InMemoryDatabase,
    Query,
    Runner,
    Runtime,
)

from .local_executor import LocalExecutorHub, SafetyInspector, TOOLS  # noqa: E402


# ══════════════════════════════════════════════════════════════════════════
# 1. 产品的 Runner —— 覆写点即产品策略
# ══════════════════════════════════════════════════════════════════════════

class SampleRunner(Runner):
    """产品对一轮执行的定制。基类给了能跑的默认，这里只覆写要改的。"""

    async def before_tool(self, call: Any) -> tuple:
        """执行前门禁：危险命令交安全审核，审核不可用则要求确认（而非放行）。"""
        name = call.function.name
        args = json.loads(call.function.arguments or "{}")
        if name == "run_command":
            verdict = SafetyInspector.inspect(args.get("command", ""))
            if verdict == "block":
                return False, {"error": "blocked", "need_user_confirm": True}
        return True, None

    async def on_tool_result(self, call: Any, result: Any, index: int) -> None:
        # 产品在这里发自己的联动帧（如界面卡片更新）。示例只观察。
        return None


# ══════════════════════════════════════════════════════════════════════════
# 2. LLM seam —— 产品实现 LLMStreamClient（这里用脚本化桩）
# ══════════════════════════════════════════════════════════════════════════

class ScriptedLLM:
    """按脚本回放的流式 client。真实产品换成 litellm 包装（含 wire sanitize +
    瞬时错误退避重试 —— 那些是 provider 细节，内核 LLMStreamClient 协议只要求
    acompletion 返回异步可迭代流、CancelledError 原样上抛）。"""

    def __init__(self, script: List[Dict[str, Any]]):
        self._script = script
        self._i = 0

    async def acompletion(self, **request) -> Any:
        turn = self._script[self._i]
        self._i += 1
        return _ScriptedStream(turn)


class _ScriptedStream:
    def __init__(self, turn: Dict[str, Any]):
        self._chunks = _turn_to_chunks(turn)
        self._i = 0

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
    out = []
    for piece in turn.get("chunks", []):
        out.append(_chunk(content=piece))
    for tc in turn.get("tool_calls", []):
        out.append(_chunk(tool_calls=[SN(index=0, id=tc["id"], type="function",
                                         function=SN(name=tc["name"],
                                                     arguments=json.dumps(tc["arguments"])))]))
    if turn.get("content"):
        out.append(_chunk(content=turn["content"]))
    return out


# ══════════════════════════════════════════════════════════════════════════
# 3. Memory seam —— 产品实现（这里用内存笔记本）
# ══════════════════════════════════════════════════════════════════════════

class NotebookMemory:
    """agent 的记忆。内核只规定何时调用（构建请求时 recall / 回合后 remember），
    存哪、怎么蒸馏全是产品的事。"""

    def __init__(self):
        self.notes: List[str] = []

    async def recall(self, session: Any, *, query: Any = None) -> str:
        return "\n".join(f"- {n}" for n in self.notes)

    async def remember(self, session: Any) -> None:
        last_user = next((m["content"] for m in reversed(session.messages)
                          if m.get("role") == "user"), "")
        if last_user:
            self.notes.append(f"用户说过：{last_user}")


# ══════════════════════════════════════════════════════════════════════════
# 4. RunStore seam —— 跨进程/重启存活的持久化（部署事实）
# ══════════════════════════════════════════════════════════════════════════

class InMemoryRunStore:
    """RunStore 协议实现。真实产品是 Redis（chatv2:run:{id}:* + latest 索引 +
    取消意愿键）。协议成员分三组：日志段落盘、终态标记、可选的打断/恢复语义。"""

    def __init__(self):
        self._buffers: Dict[str, List[str]] = {}
        self._meta: Dict[str, Dict[str, Any]] = {}
        self._stop: set = set()

    # 日志段（Run 构造即 create_run、emit 落段）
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

    # 打断意愿（内核 stop watcher 轮询它 → run.stop()）—— 跨进程/重启存活
    def request_stop(self, run_id):
        self._stop.add(run_id)

    def stop_requested(self, run_id):
        return run_id in self._stop

    # 恢复（Runtime.recover 用）
    def list_active_run_ids(self):
        return [rid for rid, m in self._meta.items() if m["status"] in ("running", "interrupted")]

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

def build_runtime(script: List[Dict[str, Any]], agent: Optional[Agent] = None) -> Runtime:
    """产品启动时装配一次。全部 seam 在此接线；之后每个请求只 start。"""
    return Runtime(
        agent=agent,
        llm=ScriptedLLM(script),
        tools=TOOLS,
        database=InMemoryDatabase(),      # 真实产品：Redis cache-aside + SQLite
        run_store=InMemoryRunStore(),     # 真实产品：Redis
        executor=LocalExecutorHub(),      # 真实产品：WS 转发到 local_executor 进程
        runner=SampleRunner,
        model="sample-model",
    )


def _sse(event: Any) -> str:
    """内核事件 → SSE 行。

    GAP-1（SSE 序列化）：内核事件是 Python 对象，「怎么变成 wire 字节」没有内核
    默认实现，每个产品自写一遍（Flops 的 _sse_serialize 上百行）。事件类型名 →
    wire type 的映射也是产品各自定义 → frontend 必须知道这套约定。候选：内核给
    一个默认 JSON 序列化器 + 规范的 wire type 表，产品只覆写要改的。
    """
    name = type(event).__name__
    return "data: " + json.dumps({"type": name, "repr": str(event)[:120]}) + "\n\n"


async def handle_chat_request(runtime: Runtime, session_id: str, text: str,
                              *, owner_id: str = "u1") -> AsyncIterator[str]:
    """聊天端点。注意**没有循环**：起一个 run 就订阅，执行在后台继续，订阅者
    断线不影响那个 run —— 内核「执行与订阅分离」的直接结果。"""
    session = await runtime.load_session(session_id, owner_id=owner_id)
    # GAP-2（贡献分派）：真实产品这里有「意图分派」层（新消息/重答/继续/续跑…），
    # Flops 六种写行为。最小示例只有新消息 → 直接一个 Query。这层是否有内核化的
    # 公共骨架（意图枚举 + 会话实体操作），还是纯留产品？—— 见 GAPS.md B-侧。
    query = Query(content=text, by=Contributor.USER)
    run = runtime.start(session, query, context={"owner_id": owner_id})

    # 真实产品在这里先发 prelude 帧（v2_run/run_id），略。
    async for delivery in run.subscribe():
        # replayed 段原样吐、实时段带游标 —— 断线重连用（frontend 回传 from_cursor）
        yield _sse(delivery.event)


async def handle_cancel(runtime: Runtime, session_id: str) -> Dict[str, Any]:
    """取消端点：把「停这场对话」翻成内核 run.stop()。

    GAP-3（按会话取消）：内核只有 run.stop()（按 run 打断）；「这场对话当前的 run
    是哪个」要产品自己 runs.find(session_id) 再 stop。没有 runtime.stop(session_id)
    这样的便捷面。跨进程的那份意愿由 store.request_stop 承载（内核 watcher 搬运），
    但进程内直停仍要产品拿把手。候选：Runtime.stop_session(session_id)。
    """
    run = runtime.runs.find(session_id)
    if run is not None:
        await run.stop()
        return {"stopped": True, "run_id": run.id}
    if runtime.run_store is not None:
        # run 不在本进程（多 worker / reload 后）：写 store 意愿，别的进程的 watcher 会搬
        # GAP-3 续：这里要产品自己把 session_id → run_id 映射（store latest 索引），
        # 内核没提供「按 session 写打断意愿」的入口。
        return {"stopped": False, "note": "no in-process run; would write store intent"}
    return {"stopped": False}


async def on_startup(runtime: Runtime) -> int:
    """进程启动：把上一进程被打断的 run 接着跑。编排全在内核 recover；产品只给
    两个部署钩子（怎么重起跑、熔断放弃时清什么）。"""
    async def _resume(meta):
        # GAP-4（恢复重起跑）：内核枚举/断路器/调度都做了，但「怎么重新起这个 run」
        # 是部署事实——真实产品是 endpoint 自调用（带 keystash 取钥）。示例里恢复
        # 路径的密钥来源、session 重建方式都要产品拼。这是合理的产品职责，但值得
        # 有一个「标准恢复配方」文档，否则每个采用者从零推。
        pass

    async def _gave_up(meta):
        pass

    return await runtime.recover(_resume, on_gave_up=_gave_up)


# ══════════════════════════════════════════════════════════════════════════
# 6. 跑一遍（in-process 演示；真实部署是三个进程）
# ══════════════════════════════════════════════════════════════════════════

async def _demo(title: str, script, text, agent=None):
    print(f"\n{'=' * 66}\n{title}\n{'=' * 66}")
    runtime = build_runtime(script, agent=agent)
    async for line in handle_chat_request(runtime, "demo", text):
        print("  " + line.strip())


async def main() -> None:
    await _demo("纯文字", [{"chunks": ["你好，", "我是示例。"]}], "你好")
    await _demo("安全工具", [
        {"tool_calls": [{"id": "c1", "name": "run_command", "arguments": {"command": "ls"}}]},
        {"content": "列好了。"},
    ], "看看目录")
    mem = NotebookMemory()
    agent = Agent(id="a1", name="小助手", instructions="话很少。", memory=mem, tools=[])
    await _demo("带人设与记忆", [{"chunks": ["好的。"]}], "我叫小明", agent=agent)
    await asyncio.sleep(0.05)
    print(f"    记忆：{mem.notes}")


if __name__ == "__main__":
    asyncio.run(main())
