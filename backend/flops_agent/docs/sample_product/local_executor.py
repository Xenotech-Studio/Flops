"""执行端（local_executor 层）—— 工具跑在用户自己的机器上。

真实拓扑：这是一个独立进程，跑在用户的笔记本/服务器上，用 WebSocket 连回 server。
server 侧有一个 ToolExecutor 适配器把工具调用**转发**到这个进程；本进程收到后在
本地跑命令，把输出**流式**回传，并能被**当场打断**（server 的 run.stop 传播过来）。

内核在这一层要求的很薄（这说明 ToolExecutor seam 抽象是够的）：
- server 侧实现 ``ToolExecutor.execute(call, ctx)`` —— ctx.stream_sink 是流式出口；
- run.stop() 生效时经 ``Run.on_stop`` 通知 server 侧适配器，适配器对本进程下发
  「杀在途任务」，本进程 terminate 对应子进程。

WS 传输、任务注册、断线重连全是**部署事实**，本文件示意其形状。
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Dict, List, Optional


# ── 工具目录（server 侧声明 schema；执行在本进程）──────────────────────────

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
    """危险命令识别（server 侧 before_tool 用）。真实产品是规则库 + LLM 审核，
    这里只认一个模式。"""

    @staticmethod
    def inspect(command: str) -> str:
        return "block" if "rm -rf" in command else "allow"


# ── server 侧：ToolExecutor 适配器（转发到执行端进程）───────────────────────

class LocalExecutorHub:
    """内核 ToolExecutor 实现（跑在 server 进程）：把工具调用转发到执行端 WS，
    流式增量经 ``ctx.stream_sink`` 回喂内核，收尾返回终态。

    这里用进程内 ``_LocalWorker`` 模拟 WS 对端。真实产品：
    - execute → 经 WS 下发 {run_tool, task_id, name, args}；
    - 执行端每段 stdout → WS 回 {tool_delta, task_id, ...} → ctx.stream_sink；
    - run.stop → server 的 on_stop 监听 → 本 Hub.abort(task_id) → WS 下发
      {cancel_tool, task_id} → 执行端 terminate 子进程。
    """

    def __init__(self):
        self._worker = _LocalWorker()
        self._inflight: Dict[str, asyncio.Event] = {}

    async def execute(self, call: Any, ctx: ToolContextLike) -> Any:
        name = call.function.name
        args = json.loads(call.function.arguments or "{}")
        task_id = getattr(call, "id", None) or "t0"
        abort = asyncio.Event()
        self._inflight[task_id] = abort
        try:
            return await self._worker.run(
                name, args,
                sink=ctx.stream_sink,     # 流式出口：每段增量回喂内核（→ ToolResultDelta）
                abort=abort,
            )
        finally:
            self._inflight.pop(task_id, None)

    def abort(self, task_id: str) -> None:
        """server 的 on_stop 监听触发：喊停在途任务（→ WS cancel_tool）。"""
        ev = self._inflight.get(task_id)
        if ev is not None:
            ev.set()

    def abort_all(self) -> None:
        for ev in self._inflight.values():
            ev.set()


class ToolContextLike:
    """占位：真实内核 ToolContext 的形状（本文件不 import 内核，保持执行端视角）。"""
    user_id: str = ""
    conversation_id: str = ""
    stream_sink: Optional[Callable[[dict], None]] = None


# ── 执行端进程：实际跑命令（模拟）───────────────────────────────────────────

class _LocalWorker:
    """跑在用户机器上的那一半。真实实现：subprocess + WS 回传 + 信号 terminate。"""

    async def run(self, name: str, args: dict, *,
                  sink: Optional[Callable[[dict], None]], abort: asyncio.Event) -> dict:
        if name != "run_command":
            return {"error": f"unknown tool {name}"}
        command = args.get("command", "")
        # 模拟分段流式输出，每段之间检查打断
        stdout = ""
        for seg in _fake_output(command):
            if abort.is_set():
                return {"cancelled": True, "stdout": stdout, "note": "aborted by cancel_tool"}
            stdout += seg
            if sink is not None:
                sink({"op": "append", "path": "stdout", "value": seg})
            await asyncio.sleep(0)
        return {"ok": True, "stdout": stdout}


def _fake_output(command: str) -> List[str]:
    return [f"$ {command}\n", "line-1\n", "line-2\n", "(done)\n"]


__all__ = ["TOOLS", "SafetyInspector", "LocalExecutorHub"]
