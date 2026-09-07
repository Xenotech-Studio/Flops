"""在请求生命周期内透传 K_conv（per-conversation key）。

设计：
- chat_v2 进来时：从 body 拿到 k_conv_wire（RSA-OAEP(K_conv, transport.pub)），
  用 transport.priv 解出 K_conv 字节，set 进本模块的 contextvar
- store.py 读 / 写消息时：get_active_kconv() 拿到当前 K_conv，做 AES-GCM 解/加密
- 请求结束（包括异常 / streaming 终止）：clear_active_kconv() 把它从内存赶走

contextvar 在同一个 asyncio task / 同步调用栈内可见，跨 task 不会泄漏 ——
agent 跑 LLM / 子任务时如果用 asyncio.create_task / run_in_executor 启另一个上下文，
K_conv 不会自动跟过去；需要的话调用方显式 copy_context 包一下。

为什么不用 (user, conv) -> K_conv 全局 dict：
- 多请求同对话的时候要小心并发；contextvar 自动作用域
- evict 时机困难；contextvar 跟着请求生命走
- 简单 = 安全
"""

from __future__ import annotations

import contextvars
from typing import Optional

_active_kconv: contextvars.ContextVar[Optional[bytes]] = contextvars.ContextVar(
    "flops_active_kconv",
    default=None,
)

# K_agent：per-agent 长期 key。chat_v2 进来时若 bound agent 是 encrypted，
# 客户端要同时上送 k_agent_wire；本 contextvar 在请求生命周期内透传，
# agent record / memory steward 读写时拿来加解。
# 跟 K_conv 完全平行的形态。
_active_kagent: contextvars.ContextVar[Optional[bytes]] = contextvars.ContextVar(
    "flops_active_kagent",
    default=None,
)


def set_active_kconv(kconv_bytes: bytes) -> "contextvars.Token[Optional[bytes]]":
    """把 K_conv 放进当前 context。返回 token，结束时用 clear_active_kconv(token) 还原。"""
    if not isinstance(kconv_bytes, (bytes, bytearray)) or len(kconv_bytes) != 32:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        raise ValueError("K_conv must be 32 bytes")
    return _active_kconv.set(bytes(kconv_bytes))


def get_active_kconv() -> Optional[bytes]:
    """读当前 context 里的 K_conv；没设 = None。"""
    return _active_kconv.get()


def clear_active_kconv(token: Optional["contextvars.Token[Optional[bytes]]"] = None) -> None:
    """请求结束 / 异常出口调用。给了 token 就 reset 到之前状态，
    不给 token 就强制 set None（兜底，避免 contextvar 残留）。"""
    if token is not None:
        try:
            _active_kconv.reset(token)
            return
        except ValueError:
            # 同一 context 里 token 已 reset 过了，回到 None 即可
            pass
    _active_kconv.set(None)


def set_active_kagent(kagent_bytes: bytes) -> "contextvars.Token[Optional[bytes]]":
    if not isinstance(kagent_bytes, (bytes, bytearray)) or len(kagent_bytes) != 32:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        raise ValueError("K_agent must be 32 bytes")
    return _active_kagent.set(bytes(kagent_bytes))


def get_active_kagent() -> Optional[bytes]:
    return _active_kagent.get()


def clear_active_kagent(token: Optional["contextvars.Token[Optional[bytes]]"] = None) -> None:
    if token is not None:
        try:
            _active_kagent.reset(token)
            return
        except ValueError:
            pass
    _active_kagent.set(None)


__all__ = [
    "set_active_kconv",
    "get_active_kconv",
    "clear_active_kconv",
    "set_active_kagent",
    "get_active_kagent",
    "clear_active_kagent",
]
