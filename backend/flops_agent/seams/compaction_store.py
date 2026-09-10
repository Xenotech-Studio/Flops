"""CompactionStore —— 压缩记录（某段到某段消息 = 某条摘要）的持久化协议。

与 :mod:`flops_agent.seams.database` 并列、而不是塞进它里：压缩记录是**另一种**实体
（稀疏、带归档/激活/替换生命周期），不是"会话的第三种字段"。塞进 Database 协议会污染
它已经刻意收紧的粒度（见该模块文档的"为什么这么细"）。

粒度与 Database 同款约定：方法以 ``session_id`` 寻址、均为同步（阻塞实现自己丢线程池）、
``owner_id``/``keys`` 透传不解释。

压缩记录本身的生成/触发逻辑（何时该总结、切到哪、摘要质量是否合格）在
:mod:`flops_agent.engine.compaction`；本模块只管"归档列表 + 哪条是 active"这件存储事。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Protocol, runtime_checkable


@dataclass
class CompactionRecord:
    """一条压缩记录：``messages[0:covers_exclusive_end)`` 已被概括为 ``summary_text``。

    Attributes:
        id: 记录 id（产品可用任意唯一字符串；框架不解析其形态）。
        covers_exclusive_end: 覆盖范围的右开端点（与 Python slice 同语义）。
        summary_text: 摘要正文。
        created_at: 创建时间（产品决定是 ISO 字符串还是 unix 时间戳，框架不解释）。
        supersedes: 被取代的上一条记录 id（链式替换，供审计追溯；框架不据此做任何事）。
    """

    id: str
    covers_exclusive_end: int
    summary_text: str
    created_at: Any = None
    supersedes: Optional[str] = None


@runtime_checkable
class CompactionStore(Protocol):
    """压缩记录的读写协议。所有方法以 ``session_id`` 寻址。"""

    def list_compactions(
        self, session_id: str, *, owner_id: str = ""
    ) -> List[CompactionRecord]:
        """全部归档记录（含已被取代的），顺序不做保证。"""
        ...

    def get_active(
        self, session_id: str, *, owner_id: str = ""
    ) -> Optional[CompactionRecord]:
        """当前生效的一条；没有则 ``None``。"""
        ...

    def append_and_activate(
        self,
        session_id: str,
        record: CompactionRecord,
        *,
        prune_above_exclusive_end: Optional[int] = None,
        owner_id: str = "",
    ) -> bool:
        """落一条新记录并立即置为 active——压缩动作落库的唯一写入点。

        ``prune_above_exclusive_end``：顺带删除归档中 ``covers_exclusive_end`` 更大
        （更"激进"、即将失去意义）的旧记录，避免无限堆积。``None`` 表示不剪。

        返回是否真的写入（实现可能因会话已不存在等原因跳过，返回 ``False``）。
        """
        ...

    def set_active(
        self, session_id: str, record_id: Optional[str], *, owner_id: str = ""
    ) -> None:
        """切换 active 指针到归档里的另一条（repair / rehome 用）；``None`` 表示清空。"""
        ...

    def prune_above(
        self, session_id: str, cap_exclusive_end: int, *, owner_id: str = ""
    ) -> bool:
        """删除 ``covers_exclusive_end > cap_exclusive_end`` 的归档记录。返回是否有改动。"""
        ...


class InMemoryCompactionStore:
    """零配置参考实现——进程内字典，进程一停就没了。不要用于生产。"""

    def __init__(self) -> None:
        self._archive: Dict[str, Dict[str, CompactionRecord]] = {}
        self._active: Dict[str, Optional[str]] = {}

    def list_compactions(
        self, session_id: str, *, owner_id: str = ""
    ) -> List[CompactionRecord]:
        return list(self._archive.get(session_id, {}).values())

    def get_active(
        self, session_id: str, *, owner_id: str = ""
    ) -> Optional[CompactionRecord]:
        rid = self._active.get(session_id)
        if rid is None:
            return None
        return self._archive.get(session_id, {}).get(rid)

    def append_and_activate(
        self,
        session_id: str,
        record: CompactionRecord,
        *,
        prune_above_exclusive_end: Optional[int] = None,
        owner_id: str = "",
    ) -> bool:
        bucket = self._archive.setdefault(session_id, {})
        bucket[record.id] = record
        self._active[session_id] = record.id
        if prune_above_exclusive_end is not None:
            self.prune_above(session_id, prune_above_exclusive_end, owner_id=owner_id)
        return True

    def set_active(
        self, session_id: str, record_id: Optional[str], *, owner_id: str = ""
    ) -> None:
        self._active[session_id] = record_id

    def prune_above(
        self, session_id: str, cap_exclusive_end: int, *, owner_id: str = ""
    ) -> bool:
        bucket = self._archive.get(session_id)
        if not bucket:
            return False
        drop = [rid for rid, r in bucket.items() if r.covers_exclusive_end > cap_exclusive_end]
        for rid in drop:
            bucket.pop(rid, None)
        return bool(drop)


__all__ = ["CompactionRecord", "CompactionStore", "InMemoryCompactionStore"]
