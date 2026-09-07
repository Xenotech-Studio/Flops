"""Session —— 一场对话。

即产品里有时叫 conversation、有时叫 chat 的那个东西。

**它是数据 + 对自身历史的操作，不是执行者**：不持有 runtime 反向引用，不会自己跑。
跑一轮是 ``runtime.run(session, query)``。这样 Session 可独立构造、序列化、单测。

生命周期与部署形态匹配（多 worker + 热加载 + 跨进程续跑）：每次请求从 database
恢复，跑完即释放，下次用 session_id 再恢复。内存里不长期挂 —— 状态的唯一真相在
database。

历史操作按**消息 id** 或**用户回合序号**寻址。裸下标是错误之源（元消息计不计、
前端 state 过期，错位即静默错删）；「第 N 条用户发言」则是跨端稳定的口径，可以
作为一等寻址方式 —— 但与 id 寻址同样受两道保护：找不到**明确报错**（没有中间
地带），会连带丢掉用户产出的截断须显式 ``consent``（见
:class:`TruncationNeedsConsent`）。
"""
from __future__ import annotations

import json

from typing_extensions import override
from typing import Any, Dict, List, Optional, cast


class MessageNotFound(LookupError):
    """按 id 找不到消息 —— 通常意味着调用方持有的是过期状态。"""


class TruncationNeedsConsent(Exception):
    """这次截断会丢掉用户自己写的消息，需要调用方明确同意。

    截断是不可逆的。丢掉助手的回答正是「重新生成」的本意，不必拦；**丢掉其它 user
    消息则是在销毁用户的产出**，必须先问过。触发这条通常意味着调用方拿着过期状态
    （以为在重答最后一轮，实际目标在很靠前的位置）。

    异常带齐了「问用户」所需的信息，宿主可直接据此组织确认提示。
    """

    def __init__(
        self,
        *,
        message_id: str,
        dropped: int,
        dropped_user_messages: int,
        total: int,
    ):
        self.message_id = message_id
        self.dropped = dropped
        self.dropped_user_messages = dropped_user_messages
        self.total = total
        super().__init__(
            f"截断 {message_id!r} 会丢弃 {dropped} 条消息（其中 {dropped_user_messages} 条是用户消息，"
            f"共 {total} 条）；确认后请以 consent=True 重试"
        )


class Session:
    """一场对话。宿主可继承覆写。

    Attributes:
        session_id: 对话 id。
        owner_id: 归属用户 id。
        messages: 消息列表（就地增删；落库由 database 负责）。
        meta: 会话级元数据（标题、已打开工具包、绑定 agent、用量统计…）。
            内核不解释具体字段。
    """

    #: 消息 id 所在的键。宿主消息形态不同可覆写。
    id_field = "_msg_id"

    #: 标题所在的 meta 键。宿主字段名不同可覆写。
    title_field = "title"

    #: 「当前活跃 run」标记（+ 起跑时间伴生键）所在的 meta 键。
    #:
    #: 这一对字段由**内核**当单一 owner 在 run 生命周期点维护：``Runtime.start``
    #: 写入、``Runner`` 终态守卫清除，落盘走 ``Database.patch_meta`` 手术写。
    #: 存在动机是查询速度 —— 宿主 hydrate / 侧栏快照读到会话即知「在跑吗、是哪个
    #: run」，零额外查询；进程内的权威判定仍是 ``runtime.runs``。宿主字段名不同
    #: （遗留 wire 契约）可覆写。宿主代码应把它当只读 —— 多写者维护此字段出过
    #: 真事故（陈旧快照全量落库擦掉活指针 → run「隐身」）。
    active_run_field = "active_run_id"
    active_run_started_field = "active_run_started_at"

    #: 「挂起等用户拍板」标记所在的 meta 键（与活跃标记同族的会话级运行态）。
    #:
    #: 挂起的**事件语义**在 Interaction.SUSPEND / RunStatus.SUSPENDED；这里是它的
    #: **会话级持久化**：宿主 hydrate 读会话即知「在等谁回应什么」。payload 由
    #: 宿主定义（内核只补 run_id / suspended_at 兜底）。写权在内核：宿主在挂起
    #: 决策点调 ``Runtime.mark_session_suspended``（或交给 drive 终态自动补写）；
    #: 任何 run 正常收束时内核守卫清除（僵尸标记自愈 —— 标记挡死后台触发的
    #: 事故出过两次）。宿主字段名不同可覆写。
    suspended_field = "pending_interaction"
    #: 「这场会话打开了哪些工具包」所在的 meta 键（会话级状态，与工具注册表配对）。
    #:
    #: 工具按路径分包（``ToolRegistry``）；一场对话里模型经导航工具开关包，本步可见的
    #: 工具 = 根导航 + 已开各包。写权在内核：``Runtime.open_packages`` / ``close_packages``
    #: 改这里并手术落盘；截断历史后用 :meth:`opened_packages_from_history` 重放。
    opened_packages_field = "opened_tool_packages"
    #: 「由别的机制临时叠加打开的包」所在的 meta 键（如宿主的技能激活）。与用户开的包合并为
    #: 本步有效已开包（:attr:`effective_packages`）；开关包工具不碰它，由叠加它的机制自己收。
    overlay_packages_field = "overlay_tool_packages"

    def __init__(
        self,
        session_id: str,
        *,
        owner_id: str = "",
        messages: Optional[List[Dict[str, Any]]] = None,
        meta: Optional[Dict[str, Any]] = None,
        guard_user_message_loss: bool = False,
    ):
        """
        Args:
            guard_user_message_loss: 截断防误伤开关，**默认关**。开启后，任何会丢掉
                用户自己写的消息的截断都需显式 ``consent=True``，否则抛
                :class:`TruncationNeedsConsent`。

                为什么默认关：这个保护**需要产品层与前端配合**（接住异常、弹确认框、
                带 consent 重试）。若默认开，没做适配又不知道有这特性的开发者，只会
                收到一个莫名其妙的报错而无从下手 —— 需要配合才能用对的保护，默认开
                就是在给没配合的人挖坑。显式打开的人，打开那一刻就知道要处理异常。
        """
        self.session_id = session_id
        self.owner_id = owner_id
        self.messages: List[Dict[str, Any]] = messages if messages is not None else []
        self.meta: Dict[str, Any] = meta or {}
        self.guard_user_message_loss = guard_user_message_loss
        self._renamed = False

    # ── 查询 ─────────────────────────────────────────────────────────────────

    def message_id(self, message: Dict[str, Any]) -> Optional[str]:
        """取一条消息的 id。"""
        value = message.get(self.id_field)
        return str(value) if value else None

    def index_of(self, message_id: str) -> int:
        """消息在列表中的下标；找不到抛 :class:`MessageNotFound`。"""
        for i, m in enumerate(self.messages):
            if self.message_id(m) == message_id:
                return i
        raise MessageNotFound(f"message {message_id!r} not in session {self.session_id!r}")

    @property
    def last(self) -> Optional[Dict[str, Any]]:
        return self.messages[-1] if self.messages else None

    @property
    def ends_with_open_reply(self) -> bool:
        """尾条是不是一段「未完的助手回复」。

        这是「续写」与「重新生成」的**唯一判据** —— 二者都无新输入，行为差别完全由
        此推出：为真则接着尾条写，为假则追加新的一轮。让状态说话，而不是让调用方
        声明标志，可杜绝「标志与状态不一致」这类 bug。

        带 tool_calls 的助手轮不算「未完的回复」—— 那是等待工具结果的中间态，
        它的下一步是执行工具，不是续写正文。尾部的**伴随元消息**
        （:meth:`is_companion`）不参与判定 —— 它们附着于更早的发言。
        """
        i = len(self.messages) - 1
        while i >= 0 and self.is_companion(self.messages[i]):
            i -= 1
        m = self.messages[i] if i >= 0 else None
        return bool(
            isinstance(m, dict)
            and m.get("role") == "assistant"
            and not m.get("tool_calls")
        )

    # ── 历史操作（按 id 寻址）───────────────────────────────────────────────

    def is_companion(self, message: Dict[str, Any]) -> bool:
        """是不是「附着在前一条真实发言上的伴随元消息」（附件/引用说明等）。

        截断保留某条消息时，紧随其后的伴随消息与它同生死。宿主消息形态不同可覆写。
        """
        return message.get("role") == "user" and bool(message.get("isMeta"))

    def user_turns(self) -> List[int]:
        """全部「用户回合」（用户自己写的独立发言）的消息下标，按序。"""
        return [i for i, m in enumerate(self.messages) if self.is_user_turn(m)]

    def is_user_turn(self, message: Dict[str, Any]) -> bool:
        """是不是「用户自己写的一条」。

        元消息（系统注入的任务事件、skill 正文、图片注入…）虽然 role 也是 user，
        但不是用户的产出，丢掉它们无需征得同意。宿主消息形态不同可覆写。
        """
        return message.get("role") == "user" and not message.get("isMeta")

    def _truncate(self, idx: int, message_id: str, consent: bool) -> int:
        """公共截断实现：先算代价，越线则要求同意。"""
        doomed = self.messages[idx:]
        user_loss = sum(1 for m in doomed if self.is_user_turn(m))
        if user_loss and not consent and self.guard_user_message_loss:
            raise TruncationNeedsConsent(
                message_id=message_id,
                dropped=len(doomed),
                dropped_user_messages=user_loss,
                total=len(self.messages),
            )
        del self.messages[idx:]
        return len(doomed)

    def truncate_after(self, message_id: str, *, consent: bool = False) -> int:
        """丢弃这条消息**之后**的全部历史（这条保留）。

        「原样重新生成」用：截到目标 user 消息为止，再无输入地跑一轮。

        丢掉的若全是助手回答（重新生成的常态），直接执行；若会连带丢掉别的用户
        消息，抛 :class:`TruncationNeedsConsent`，除非显式 ``consent=True``。
        紧随其后的**伴随元消息**（:meth:`is_companion`）与这条同生死，一并保留。
        返回丢弃的条数。
        """
        idx = self.index_of(message_id)
        while idx + 1 < len(self.messages) and self.is_companion(self.messages[idx + 1]):
            idx += 1
        return self._truncate(idx + 1, message_id, consent)

    def truncate_before(self, message_id: str, *, consent: bool = False) -> int:
        """丢弃这条消息**及其之后**的全部历史（这条也丢）。

        「编辑后重新生成」的一种做法：连同被改写的那条一起丢，新内容作新贡献跑一轮。
        **另一种同样合法的做法**（Flops 生产采用，2026-07-24 裁定为有意设计）：
        ``truncate_after`` + 就地替换正文、**保留原消息 id** —— 前端引用不断链、
        加密存储少写一条。两者都是内核词汇；宿主按"id 稳定性要不要保"选择。

        注意目标消息本身若是用户消息，它当然会被计入损失 —— 但改写它正是本意，
        所以调用方在这条路径上通常会直接给 ``consent=True``。
        返回丢弃的条数。
        """
        return self._truncate(self.index_of(message_id), message_id, consent)

    # ── 标题 ─────────────────────────────────────────────────────────────────
    #
    # 「这场对话叫什么」是会话自己的事，不是宿主端点的：第一条用户发言命名会话
    # （内核默认规则），改写唯一用户发言时宿主可经 setter 重命名。宿主要做的只有
    # 两件：覆写 derive_title 给出产品文案（多模态 fallback 等），以及在合适的时机
    # 用 take_renamed() 把「改名了」翻译成自己的界面通知。

    @property
    def title(self) -> str:
        return str((self.meta or {}).get(self.title_field) or "")

    @title.setter
    def title(self, value: str) -> None:
        if self.meta is None:  # pyright: ignore[reportUnnecessaryComparison] —— 防子类未经 __init__ 赋值
            self.meta = {}
        self.meta[self.title_field] = value
        self._renamed = True

    @property
    def pending_interaction(self) -> Optional[Dict[str, Any]]:
        """会话上记着的待答交互（挂起标记）；没有则 None。"""
        raw: Any = (self.meta or {}).get(self.suspended_field)
        if isinstance(raw, dict) and raw:
            return cast(Dict[str, Any], raw)
        return None

    def clear_pending_interaction(self) -> None:
        if self.meta:
            self.meta.pop(self.suspended_field, None)

    def truncate_tool_calls_after(self, tool_call_id: str) -> Optional[int]:
        """挂起时把挂起调用**之后**的同批 tool_calls 裁掉：它们没执行也不会执行，留着会在续起时
        成为悬空调用。返回被改动的那条 assistant 消息的下标（没改动则 None），调用方据此只重写
        这一条。宿主消息形态另有密文副本等伴生字段的，覆写时一并清。"""
        for i in range(len(self.messages) - 1, -1, -1):
            msg = self.messages[i]
            if msg.get("role") != "assistant" or not isinstance(msg.get("tool_calls"), list):
                continue
            calls = cast(List[Any], msg["tool_calls"])
            for k, tc in enumerate(calls):
                if isinstance(tc, dict) and str(cast(Dict[str, Any], tc).get("id") or "") == tool_call_id:
                    if k + 1 < len(calls):
                        msg["tool_calls"] = calls[: k + 1]
                        return i
                    return None
        return None

    def has_tool_call(self, tool_call_id: str) -> bool:
        for msg in self.messages:
            if msg.get("role") == "assistant" and isinstance(msg.get("tool_calls"), list):
                for tc in cast(List[Any], msg["tool_calls"]):
                    if isinstance(tc, dict) and str(cast(Dict[str, Any], tc).get("id") or "") == tool_call_id:
                        return True
        return False

    def has_tool_result(self, tool_call_id: str) -> bool:
        return any(
            msg.get("role") == "tool" and str(msg.get("tool_call_id") or "") == tool_call_id
            for msg in self.messages
        )

    @property
    def opened_packages(self) -> List[str]:
        """已打开的工具包路径（只含合法的 ``/tools/...`` 子路径，保持存储顺序）。"""
        raw: Any = (self.meta or {}).get(self.opened_packages_field)
        if not isinstance(raw, list):
            return []
        out: List[str] = []
        for p in cast(List[Any], raw):
            ps = str(p or "").strip() if isinstance(p, str) else ""
            if ps and ps.startswith("/tools/") and ps != "/tools":
                out.append(ps)
        return out

    @property
    def overlay_packages(self) -> List[str]:
        """由别的机制临时叠加的包路径（同样只含合法 ``/tools/...`` 子路径）。"""
        raw: Any = (self.meta or {}).get(self.overlay_packages_field)
        if not isinstance(raw, list):
            return []
        out: List[str] = []
        for p in cast(List[Any], raw):
            ps = str(p or "").strip() if isinstance(p, str) else ""
            if ps and ps.startswith("/tools/") and ps != "/tools":
                out.append(ps)
        return out

    @property
    def effective_packages(self) -> List[str]:
        """本步有效已开包 = 用户开的 + 叠加的，去重保序。"""
        out: List[str] = []
        for p in self.opened_packages + self.overlay_packages:
            if p not in out:
                out.append(p)
        return out

    def set_opened_packages(self, paths: List[str]) -> None:
        if self.meta is None:  # pyright: ignore[reportUnnecessaryComparison] —— 防子类未经 __init__ 赋值
            self.meta = {}
        self.meta[self.opened_packages_field] = list(paths)

    @staticmethod
    def opened_packages_from_history(messages: List[Dict[str, Any]]) -> List[str]:
        """按历史里的 ``open_tool_packages`` / ``close_tool_packages`` 调用重放出"截到这里
        应该开着哪些包"。截断 / 编辑历史后用它把会话状态对回去。"""
        opened: set[str] = set()
        for msg in messages:
            if msg.get("role") != "assistant":
                continue
            for tc_raw in cast(List[Any], msg.get("tool_calls") or []):
                if not isinstance(tc_raw, dict):
                    continue
                tc = cast(Dict[str, Any], tc_raw)
                func = cast(Dict[str, Any], tc.get("function") or {})
                name = str(func.get("name") or "")
                if name not in ("open_tool_packages", "close_tool_packages"):
                    continue
                args_raw: Any = func.get("arguments")
                args: Dict[str, Any]
                if isinstance(args_raw, dict):
                    args = cast(Dict[str, Any], args_raw)
                else:
                    try:
                        parsed: Any = json.loads(args_raw) if args_raw else {}
                    except Exception:
                        parsed = {}
                    args = cast(Dict[str, Any], parsed) if isinstance(parsed, dict) else {}
                paths_raw: Any = args.get("package_paths")
                if isinstance(paths_raw, str):
                    paths_raw = [paths_raw]
                if not isinstance(paths_raw, list):
                    continue
                for p in cast(List[Any], paths_raw):
                    ps = p.strip() if isinstance(p, str) else ""
                    if not ps or ps == "/tools":
                        continue
                    if name == "open_tool_packages":
                        if ps.startswith("/tools/"):
                            opened.add(ps)
                    else:
                        opened.discard(ps)
        return sorted(opened)

    @property
    def renamed(self) -> bool:
        """本轮是否改过名（非消费读；take_renamed 消费）。"""
        return self._renamed

    def take_renamed(self) -> Optional[str]:
        """本轮改过名则返回新标题并复位 —— 宿主据此发一次「会话改名」通知。"""
        if not self._renamed:
            return None
        self._renamed = False
        return self.title

    def derive_title(self, message: Dict[str, Any]) -> str:
        """从一条用户消息推导标题。默认取字符串正文前 50 字；多模态由宿主覆写。
        返回空串 = 不命名。"""
        content = message.get("content")
        return content[:50] if isinstance(content, str) else ""

    def rewind_to_user_turn(self, index: int, *, consent: bool = False) -> int:
        """回卷到第 ``index`` 条用户回合（0 起；该回合及其伴随元消息保留，
        之后全部丢弃）。「重新回答第 N 轮」的实体操作。

        负数按 Python 惯例从末尾数（``-1`` = 最新一轮）。
        序号越界抛 :class:`MessageNotFound`（明确报错，绝不静默近似）；截断会
        连带丢掉其它用户回合时按 ``consent`` 走 :class:`TruncationNeedsConsent`
        守卫。返回丢弃的条数。"""
        turns = self.user_turns()
        if not turns or not (-len(turns) <= index < len(turns)):
            raise MessageNotFound(f"user turn #{index} not found (have {len(turns)})")
        keep = turns[index]
        while keep + 1 < len(self.messages) and self.is_companion(self.messages[keep + 1]):
            keep += 1
        anchor_id = self.message_id(self.messages[turns[index]]) or f"user_turn[{index}]"
        return self._truncate(keep + 1, anchor_id, consent)

    def append(self, message: Dict[str, Any]) -> Dict[str, Any]:
        """追加一条消息。**第一条用户发言命名会话**（内核默认；推导可覆写）。"""
        self.messages.append(message)
        if self.is_user_turn(message) and sum(
            1 for m in self.messages if self.is_user_turn(m)
        ) == 1:
            derived = self.derive_title(message)
            if derived:
                self.title = derived
        return message

    def __len__(self) -> int:
        return len(self.messages)

    @override
    def __repr__(self) -> str:
        tail = " open_reply" if self.ends_with_open_reply else ""
        return (f"<Session {self.session_id} owner={self.owner_id!r} "
                f"messages={len(self.messages)}{tail}>")


__all__ = ["Session", "MessageNotFound", "TruncationNeedsConsent"]
