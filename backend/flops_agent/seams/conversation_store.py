"""flops_agent.conversation_store —— 会话持久化 seam（framework 协议）。

chat_v2 agent loop 需要读/写会话（合并态：messages + compactions + 根 meta）。
framework 只认这个 ``ConversationStore`` 协议；具体后端（Redis cache-aside + SQLite
source-of-truth 的 dual-write）由产品层产品实现并注入。协议以 ``(user_id,
conversation_id)`` 寻址，屏蔽产品层的 conv_key 拼接与 redis client。

依赖仅标准库（typing）。无任何产品耦合。
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Protocol, runtime_checkable


@runtime_checkable
class ConversationStore(Protocol):
    """会话读写 seam。方法均同步（当前后端是快 redis/sqlite 调用）。"""

    def load(self, user_id: str, conversation_id: str) -> Optional[Dict[str, Any]]:
        """读取合并态会话 dict（含 messages / context_summaries / 根 meta），无则 None。"""
        ...

    def save(
        self,
        user_id: str,
        conversation_id: str,
        conversation: Dict[str, Any],
        *,
        unchanged_prefix_len: Optional[int] = None,
    ) -> None:
        """写回合并态会话（根 meta + 分条 message + compaction）。

        ``unchanged_prefix_len``：可选断言「messages[0:K] 与已存内容一致、本轮只动了 [K:]/
        截了尾」，让实现走前缀截断快路径（跳过不变前缀的 re-encrypt/ratchet/upsert）。
        None = 不声明，沿用追加自动探测 + 非追加全量重写（历史行为）。
        """
        ...

    def merge_meta(self, conversation: Dict[str, Any], user_id: str, conversation_id: str) -> None:
        """把 Redis 根 key 上的会话级 meta 字段并入 conversation（供保存前与工具并行写 meta 对齐）。"""
        ...


__all__ = ["ConversationStore"]
