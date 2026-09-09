"""server ↔ 执行端的投递协议：消息词汇与构造器。

「工具跑在用户自己的机器上」时，server 与执行端之间只靠一条双向消息通道说话
（Flops 用 WebSocket；用什么传输是部署事实，本模块只定**说什么**）。词汇一共
四组，全部是带 ``type`` 的 JSON 字典 —— 两端是两个仓库，只约定形状不共享代码：

握手（执行端 → server → 执行端）
    ``auth``：执行端报到，带 ``device_id`` / ``device_name`` / ``capabilities``（能力标签，
    与 :meth:`Runner.available_capabilities` 的标签同一词汇）；server 回 ``auth_ok`` 或
    ``auth_fail``。鉴权凭据与其它字段由产品层追加（``extra``）。

派发（server → 执行端）
    ``run_tool``：``task_id`` + ``tool_name`` + ``arguments``。``task_id`` 由 server 生成、
    **每次派发唯一**，是这次投递在两端的共同身份（与 LLM 生成、跨重启稳定的
    ``tool_call_id`` 不是一回事 —— 见 ``engine.runner.Runner.resume_dispatch_plan``）。
    ``cancel_tool``：打断在途任务（``Run.on_stop`` 传播到执行端的那一跳）。

回传（执行端 → server）
    ``stream_chunk``（``chunk``：stdout 增量）/ ``stream_meta``（``set``：字段快照）在执行期间
    任意多次；``result``（``result``）或 ``failed``（``error``）恰好一次收尾。

确认（server → 执行端）
    ``tool_result_ack``：server 已收下这个 ``task_id`` 的终态。**执行端收到 ack 之前必须
    保留终态并在重连后重发**（outbox 语义）：server 进程随时可能重启，重启期间发出的
    终态没人收；server 侧按 ``task_id`` 去重、无人等待时暂存（:class:`link.ExecutorLink`），
    所以重发是安全的，丢失才不安全。

执行端一侧的最小实现见 ``docs/sample_product/local_executor.py``。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable

AUTH = "auth"
AUTH_OK = "auth_ok"
AUTH_FAIL = "auth_fail"
RUN_TOOL = "run_tool"
CANCEL_TOOL = "cancel_tool"
STREAM_CHUNK = "stream_chunk"
STREAM_META = "stream_meta"
RESULT = "result"
FAILED = "failed"
RESULT_ACK = "tool_result_ack"

#: 执行端回传的四种消息 —— :meth:`link.ExecutorLink.receive` 认领的范围。
INBOUND_TYPES = frozenset({STREAM_CHUNK, STREAM_META, RESULT, FAILED})
#: 收尾的两种。
TERMINAL_TYPES = frozenset({RESULT, FAILED})


# ── server → 执行端 ────────────────────────────────────────────────────────

def run_tool(task_id: str, tool_name: str, arguments: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    """派发一次工具调用。``extra`` 是产品层随派发附带的部署事实（会话 id、密钥 blob…）。"""
    msg: Dict[str, Any] = {"type": RUN_TOOL, "task_id": task_id, "tool_name": tool_name, "arguments": arguments}
    msg.update(extra)
    return msg


def cancel_tool(task_id: str) -> Dict[str, Any]:
    """打断一次在途任务。"""
    return {"type": CANCEL_TOOL, "task_id": task_id}


def result_ack(task_id: str) -> Dict[str, Any]:
    """终态已收下 —— 执行端据此删掉 outbox 里的那一条。"""
    return {"type": RESULT_ACK, "task_id": task_id}


def auth_ok(device_id: str, **extra: Any) -> Dict[str, Any]:
    msg: Dict[str, Any] = {"type": AUTH_OK, "device_id": device_id}
    msg.update(extra)
    return msg


def auth_fail(error: str) -> Dict[str, Any]:
    return {"type": AUTH_FAIL, "error": error}


# ── 执行端 → server ────────────────────────────────────────────────────────

def auth(device_id: str, device_name: str, capabilities: Iterable[str], **extra: Any) -> Dict[str, Any]:
    """报到。``capabilities`` 是能力标签列表；鉴权凭据等经 ``extra`` 追加。"""
    msg: Dict[str, Any] = {
        "type": AUTH,
        "device_id": device_id,
        "device_name": device_name,
        "capabilities": list(capabilities),
    }
    msg.update(extra)
    return msg


def stream_chunk(task_id: str, chunk: str) -> Dict[str, Any]:
    return {"type": STREAM_CHUNK, "task_id": task_id, "chunk": chunk}


def stream_meta(task_id: str, fields: Dict[str, Any]) -> Dict[str, Any]:
    return {"type": STREAM_META, "task_id": task_id, "set": dict(fields)}


def result(task_id: str, value: Any) -> Dict[str, Any]:
    return {"type": RESULT, "task_id": task_id, "result": value}


def failed(task_id: str, error: str) -> Dict[str, Any]:
    return {"type": FAILED, "task_id": task_id, "error": error}


def task_id_of(message: Dict[str, Any]) -> str:
    """消息里的 ``task_id``（规整为去空白的字符串；缺失为空串）。"""
    raw = message.get("task_id")
    return str(raw).strip() if raw is not None else ""


def outcome_of(message: Dict[str, Any]) -> Dict[str, Any]:
    """终态消息 → 可暂存 / 回放的最小形态（只留 type / result / error / task_id）。"""
    return {
        "type": str(message.get("type") or ""),
        "task_id": task_id_of(message),
        "result": message.get("result"),
        "error": message.get("error"),
    }


def outcome_to_tool_result(outcome: Dict[str, Any]) -> Any:
    """终态 → 交回模型的工具结果；不是终态返回 None。

    ``result`` 原样（空则 ``{"success": True}``）；``failed`` 折成
    ``{"success": False, "error": …}`` —— 与工具自己报错的形态一致，模型不必分辨
    「工具失败」与「投递失败」。
    """
    mtype = outcome.get("type")
    if mtype == RESULT:
        value: Any = outcome.get("result")
        return value if value else {"success": True}
    if mtype == FAILED:
        return {"success": False, "error": outcome.get("error") or "Task failed"}
    return None


__all__ = [
    "AUTH", "AUTH_OK", "AUTH_FAIL", "RUN_TOOL", "CANCEL_TOOL",
    "STREAM_CHUNK", "STREAM_META", "RESULT", "FAILED", "RESULT_ACK",
    "INBOUND_TYPES", "TERMINAL_TYPES",
    "run_tool", "cancel_tool", "result_ack", "auth_ok", "auth_fail",
    "auth", "stream_chunk", "stream_meta", "result", "failed",
    "task_id_of", "outcome_of", "outcome_to_tool_result",
]
