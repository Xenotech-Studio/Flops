"""执行端（local_executor 层）—— 工具跑在用户自己的机器上。

这是三个**独立进程**之一，跑在用户的笔记本/服务器上。它**不 import flops_agent，
也不 import server** —— 执行端只认一件事：从 WS 收到 ``{run_tool, task_id, name,
args}`` 就在本地跑，把输出流式回传，收到 ``{cancel_tool, task_id}`` 就 terminate。
工具的 schema 在 server（它拼 LLM 请求），执行端只按 ``name`` 分发。跑：
``python local_executor.py``（自带 self-demo，无需 server 在场）。

消息词汇见框架 ``flops_agent.executor.protocol``（本文件刻意不 import 它 —— 执行端是
另一个仓库，只约定形状）。真实执行端还要做协议的另一半 **outbox**：终态（result /
failed）先落本地再发，收到 server 的 ``tool_result_ack`` 才删，重连后先按时间序回放
未 ack 的终态再接新 dispatch。server 侧按 task_id 去重、无人等待时暂存
（``ExecutorLink``），所以重发安全、丢失不安全。

框架在这一层要求的很薄（说明 ToolExecutor seam 抽象够用）：server 侧的
``ExecutorAdapter`` 实现 ``ToolExecutor.execute`` 把调用转发到这里；本进程的输出
经 WS 回去后由那个适配器喂进 ``ctx.stream_sink``。WS 传输、任务注册、断线重连
全是**部署事实**，本文件示意其形状（用一个进程内 driver 代替真 WS）。
"""
from __future__ import annotations

import asyncio
import subprocess
from typing import Any, Callable, Dict, List, Optional


# ── 执行端：收到一个 dispatch 就跑，可被 cancel_tool 打断 ────────────────────

class LocalExecutor:
    """跑在用户机器上的那一半。真实实现：subprocess + WS 回传 + 信号 terminate。"""

    def __init__(self):
        self._inflight: Dict[str, subprocess.Popen] = {}

    async def run_tool(self, msg: Dict[str, Any], *,
                       send: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
        """处理一条 WS dispatch。``send`` 是回传通道（真实是 WS.send_json）。"""
        task_id = msg["task_id"]
        name = msg["name"]
        args = msg.get("args", {})
        if name != "run_command":
            return {"task_id": task_id, "error": f"unknown tool {name}"}

        command = args.get("command", "")
        proc = subprocess.Popen(
            command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self._inflight[task_id] = proc
        stdout = ""
        try:
            # 逐行读子进程输出，每行经回传通道流式送回（→ server 的 stream_sink）
            assert proc.stdout is not None
            loop = asyncio.get_event_loop()
            while True:
                line = await loop.run_in_executor(None, proc.stdout.readline)
                if not line:
                    break
                stdout += line
                send({"tool_delta": task_id, "op": "append", "path": "stdout", "value": line})
            await loop.run_in_executor(None, proc.wait)
            return {"task_id": task_id, "ok": True, "stdout": stdout}
        finally:
            self._inflight.pop(task_id, None)

    def cancel_tool(self, task_id: str) -> None:
        """收到 {cancel_tool, task_id}：terminate 对应子进程（run.stop 传播到这里）。"""
        proc = self._inflight.get(task_id)
        if proc is not None and proc.poll() is None:
            proc.terminate()


# ── self-demo：无需 server，直接演示「跑命令 + 流式回传 + 打断」──────────────

async def _demo() -> None:
    ex = LocalExecutor()
    print("== 执行一条命令，流式回传每行 ==")
    out = await ex.run_tool(
        {"task_id": "t1", "name": "run_command", "args": {"command": "printf 'a\\nb\\nc\\n'"}},
        send=lambda m: print("  → WS 回传:", m),
    )
    print("  终态:", out)

    print("\n== 打断一条长命令 ==")
    task = asyncio.create_task(ex.run_tool(
        {"task_id": "t2", "name": "run_command", "args": {"command": "sleep 5; echo done"}},
        send=lambda m: print("  → WS 回传:", m),
    ))
    await asyncio.sleep(0.2)
    ex.cancel_tool("t2")            # 相当于收到 {cancel_tool: t2}
    print("  终态:", await task)

    print("\n真实部署：本进程用 WS 连回 server，收 {run_tool}/{cancel_tool}、回传 "
          "{tool_delta}。server 侧 ExecutorAdapter 把这些接进框架 ToolExecutor seam。")


if __name__ == "__main__":
    asyncio.run(_demo())
