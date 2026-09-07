"""Database —— 会话持久化协议。

内核只认这组操作；具体后端（内存 / 单 SQLite / Redis+SQLite 双写 / 加密落库 /
冷热分层）是宿主的事，内核不关心，**也不该从协议形状上妨碍它**。

粒度为什么这么细
----------------

上一版协议只有胖 ``load()`` / ``save()``：整个会话读进来、整个写回去。后果有二：

* **冷数据没法惰性加载** —— 一上来就全热了，两千条消息的会话每次都全量解密
* **产品的性能优化会漏进协议** —— 想只改尾巴，只能反过来教内核「我这次只动了
  后面」（历史上真出现过 ``save(..., unchanged_prefix_len=K)`` 这种参数：
  一个加密实现的快路径提示，出现在号称中立的内核协议里）

拆细之后，「追加」与「截断」本就是两个独立操作，不需要产品告诉内核它动了哪段。
**``unchanged_prefix_len`` 从协议里消失，即是粒度正确的检验标准。**

关于密钥
--------

零知识加密下服务端不持钥，密钥随每次请求由客户端带上来，因此每个方法都接受
``keys``。内核只负责透传，不解释其形态、不缓存、不落盘。

同步还是异步
------------

方法均为同步 —— 现有后端是快 Redis/SQLite 调用。若实现会阻塞（网络数据库），
应在内部丢线程池，或由宿主包一层异步适配。**绝不要在事件循环里做同步网络 IO**，
我们为此全站卡死过。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Protocol, runtime_checkable

from flops_agent.entities.session import Session


@runtime_checkable
class Database(Protocol):
    """会话持久化。所有方法以 ``session_id`` 寻址。"""

    # ── 读 ───────────────────────────────────────────────────────────────────

    def load_meta(
        self, session_id: str, *, owner_id: str = "", keys: Optional[Mapping[str, Any]] = None
    ) -> Optional[Dict[str, Any]]:
        """会话元数据（标题、创建时间、产品自定义字段…）。不存在返 ``None``。

        与消息分开读：只要看看标题、判断存在性时，不必把整段历史拖出来。
        """
        ...

    def load_messages(
        self,
        session_id: str,
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
        start: int = 0,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """按范围取消息（``start`` 为 0-based 下标，``limit`` 为 ``None`` 即到末尾）。

        分范围是冷热分层的前提：实现可以只把尾部留在热存储，更早的按需从冷存储捞。
        """
        ...

    def count_messages(self, session_id: str, *, owner_id: str = "") -> int:
        """消息条数。用于分页与「只取尾部 N 条」而不必先全读。"""
        ...

    # ── 写 ───────────────────────────────────────────────────────────────────

    def append_messages(
        self,
        session_id: str,
        messages: List[Dict[str, Any]],
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """追加若干条。**最常见的写**，天然只碰尾部，无需任何「只动了哪段」的提示。"""
        ...

    def truncate_messages(
        self, session_id: str, *, keep: int, owner_id: str = ""
    ) -> None:
        """只保留前 ``keep`` 条，其余丢弃（重新生成用）。"""
        ...

    def replace_message(
        self,
        session_id: str,
        index: int,
        message: Dict[str, Any],
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """就地改写第 ``index`` 条（续写落位、编辑后重新生成用）。"""
        ...

    def patch_meta(
        self,
        session_id: str,
        fields: Dict[str, Any],
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """元数据局部更新。不触碰消息 —— 改个标题不该重写整段历史。

        约定：字段值为 ``None`` 表示**删除该字段**（内核用它撤下自己维护的
        运行态标记，如 ``Session.active_run_field``）。实现应把 None 翻译成
        移除而不是存一个 null。
        """
        ...

    def create_session(
        self, session_id: str, *, owner_id: str = "", meta: Optional[Dict[str, Any]] = None
    ) -> None:
        """建一个空会话。"""
        ...


class InMemoryDatabase:
    """零配置的参考实现 —— 让「最小路径」不必先搭数据库。

    进程内字典，进程一停就没了。语义完整（可作为实现新后端时的对照），
    但**不要用于生产**。
    """

    def __init__(self) -> None:
        self._meta: Dict[str, Dict[str, Any]] = {}
        self._messages: Dict[str, List[Dict[str, Any]]] = {}

    def load_meta(
        self, session_id: str, *, owner_id: str = "", keys: Optional[Mapping[str, Any]] = None
    ) -> Optional[Dict[str, Any]]:
        meta = self._meta.get(session_id)
        return dict(meta) if meta is not None else None

    def load_messages(
        self,
        session_id: str,
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
        start: int = 0,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        msgs = self._messages.get(session_id, [])
        end = len(msgs) if limit is None else start + limit
        return [dict(m) for m in msgs[start:end]]

    def count_messages(self, session_id: str, *, owner_id: str = "") -> int:
        return len(self._messages.get(session_id, []))

    def append_messages(
        self,
        session_id: str,
        messages: List[Dict[str, Any]],
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self._messages.setdefault(session_id, []).extend(dict(m) for m in messages)

    def truncate_messages(self, session_id: str, *, keep: int, owner_id: str = "") -> None:
        msgs = self._messages.get(session_id)
        if msgs is not None:
            del msgs[keep:]

    def replace_message(
        self,
        session_id: str,
        index: int,
        message: Dict[str, Any],
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
    ) -> None:
        msgs = self._messages.get(session_id)
        if msgs is not None and 0 <= index < len(msgs):
            msgs[index] = dict(message)

    def patch_meta(
        self,
        session_id: str,
        fields: Dict[str, Any],
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
    ) -> None:
        meta = self._meta.setdefault(session_id, {})
        for k, v in fields.items():
            if v is None:                # 协议约定：None = 删除该字段
                meta.pop(k, None)
            else:
                meta[k] = v

    def create_session(
        self, session_id: str, *, owner_id: str = "", meta: Optional[Dict[str, Any]] = None
    ) -> None:
        self._meta.setdefault(session_id, dict(meta or {}))
        self._messages.setdefault(session_id, [])


def sync_session(database: Database, session: Session, *, keys: Optional[Mapping[str, Any]] = None) -> int:
    """把内存中的会话同步到 database，**只写差异**。

    对照已存条数决定动作：多了就追加、少了就截断（重新生成的形态）、等长则视为
    **末条可能被改**（收尾换尾 / 续写就地改 / 重答换答案都是这个形态）——只重写
    末条。这正是细粒度协议的意义：常态只写那几条，不必整段重写、不必让调用方
    告诉后端「我只动了后面」。真实教训（2026-07-24）：宿主胖 save 的纯追加自动
    探测覆盖不了等长换尾，8k 条会话每轮收尾全量重写 ~8s 并钉住事件循环。

    等长时不做逐字节 diff（读回解密对比比重写还贵）：末条无条件重写一次，幂等且
    O(1)；中段的就地改动不属于本函数的契约 —— 改动者应当场用 ``replace_message``
    落库。返回本次追加的条数（截断返回负数；等长换尾返回 0）。
    """
    session_id, owner = session.session_id, session.owner_id
    stored = database.count_messages(session_id, owner_id=owner)
    current = len(session.messages)
    if current > stored:
        database.append_messages(
            session_id, session.messages[stored:], owner_id=owner, keys=keys
        )
        return current - stored
    if current < stored:
        database.truncate_messages(session_id, keep=current, owner_id=owner)
        return current - stored
    if current > 0:
        replace = getattr(database, "replace_message", None)
        if replace is not None:
            replace(
                session_id, current - 1, session.messages[-1],
                owner_id=owner, keys=keys,
            )
    return 0


__all__ = ["Database", "InMemoryDatabase", "sync_session"]
