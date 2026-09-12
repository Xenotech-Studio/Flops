"""Runtime —— flops_agent 对外的门面对象。

类比 FastAPI 的 ``app``、redis-py 的 ``Redis`` 客户端：**构造一次，服务所有请求**。

    # 进程启动时
    runtime = Runtime(llm=my_llm, tools=[get_weather, search], database=my_db)

    # 每个请求
    session = await runtime.load_session(conv_id, owner_id=uid, keys=req_keys)
    run = runtime.start(session, Query.text("帮我看下这个文件"))
    async for delivery in run:
        yield to_sse(delivery.event)

**判据：注入 Runtime 的一切必须是无状态的** —— 不记住任何单次请求。一切随请求
变化的信息走 ``Session`` / ``Query`` / ``Run``。违反这条，Runtime 就会退化成
「每请求 new 一个」，门面也就不成其为门面。

同理 ``runner`` 存的是**类**而不是实例：一轮执行的中间状态需要一个容器，
每轮 new 一个实例才有 ``self`` 可用；存实例就只能靠共享字典传值。
"""
from __future__ import annotations

from typing_extensions import override
import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, AsyncIterator, Callable, Dict, List, Mapping, Optional, Tuple, Type, Union, cast

from .execution import Coalescer, Run, RunPool
from flops_agent.entities.query import Query
from .runner import Runner
from flops_agent.seams.database import Database, sync_session
from flops_agent.tools.registry import DEFAULT_REGISTRY, ToolRegistry
from flops_agent.tools.schema import normalize_tools
from flops_agent.seams.executor import DefaultToolExecutor, ToolExecutor
from flops_agent.seams.inbox import Inbox
from flops_agent.seams.llm_client import LLMStreamClient
from flops_agent.seams.run_store import RunStore
from flops_agent.entities.session import Session
from flops_agent.entities.agent import Agent
from flops_agent.wire import WireCodec


logger = logging.getLogger(__name__)


#: 内置保守分类器按名识别的瞬时异常（与具体 provider SDK 解耦 —— 按异常类名匹配；
#: 产品层要完全接管时经 :attr:`LLMStreamRetryPolicy.is_retriable` 注入自己的分类器）。
_RETRYABLE_STREAM_EXC_NAMES = frozenset({
    "MidStreamFallbackError",   # litellm：流开始后断开的可重试错误（status 503 类）
    "APIConnectionError",
    "APIConnectionTimeoutError",
    "ReadTimeout",
    "ConnectTimeout",
    "RemoteProtocolError",
})


@dataclass
class LLMStreamRetryPolicy:
    """LLM 流式步的中途失败重试策略。

    只管「流已开始产出之后」的失败 —— 首字节前的瞬时错误由产品层 LLM seam 自己
    退避重试（那是 seam 的契约），两层各有上限、互不替代。

    语义是**整步丢弃重发**，不是断点续写：半截 tool_call JSON 不可续，续写
    不可靠。重发前 framework 会 emit ``LLMStreamRetrying`` 并调 ``Runner.
    on_llm_stream_retry``，产品层与客户端据此复位半截下游状态。

    ``is_retriable(exc)`` 判定异常是否值得重发；None 用内置保守版：
    ``status_code >= 500`` 或 408/425/429，或异常名命中瞬时名单。
    """

    max_attempts: int = 3          # 含首次；即最多重试 max_attempts - 1 次
    backoffs: Tuple[float, ...] = (0.8, 2.0)   # 第 i 次重试前睡 backoffs[min(i-1, len-1)] 秒
    is_retriable: Optional[Callable[[BaseException], bool]] = None

    def retriable(self, exc: BaseException) -> bool:
        if isinstance(exc, asyncio.CancelledError):
            return False
        if self.is_retriable is not None:
            return bool(self.is_retriable(exc))
        status = getattr(exc, "status_code", None)
        if isinstance(status, int) and (status >= 500 or status in (408, 425, 429)):
            return True
        return type(exc).__name__ in _RETRYABLE_STREAM_EXC_NAMES


class Runtime:
    """长生命周期的 agent 运行时。

    Args:
        llm: ``acompletion(**kwargs)`` 返回 chunk 异步迭代器的对象。
        tools: 工具列表。普通 Python 可调用对象（签名自动转 schema）或 OpenAI
            工具 schema dict（可写成 ``{"schema": ..., "fn": ...}``）。
        database: 会话持久化后端。冷热分层、键布局、加解密皆为其内部实现。
        executor: 自定义工具分发；默认直接调 ``tools`` 里的可调用对象。
        runner: ``Runner`` 的子类（**类，不是实例**），产品在此挂自己的中间件。
        coalescer: ``Coalescer`` 的类或工厂，每个 Run 一个；默认不合并。
        session_class: ``Session`` 的子类，``load_session`` 用它实例化。
        inbox: 回合外输入的投递队列（:class:`~flops_agent.seams.inbox.Inbox`）。
            agent 在跑时到达的消息经它在两种边界投递（``deliver="turn"`` 等收束 /
            ``"step"`` 最近间隔点）。默认进程内 :class:`MemoryInbox`；多进程部署
            注入共享存储实现。
        wire: wire 序列化器（:class:`~flops_agent.wire.WireCodec`）。默认即官方
            标准版 —— 与 database 等"最简可跑参考"不同，标准版直接用于生产；
            注入是为了"改一类帧 / 换整套协议"有正名的位置。``sse_stream()`` 经它
            序列化。
        model: 模型 id，合并进每次请求。
        llm_stream_retry: LLM 流式步中途失败的重试策略（:class:`LLMStreamRetryPolicy`）。
            None = 关（失败即上抛）。
        **completion_kwargs: 透传给每次 ``acompletion`` 的额外参数。
    """

    def __init__(
        self,
        *,
        llm: Optional[LLMStreamClient] = None,
        tools: Optional[List[Any]] = None,
        database: Optional[Database] = None,
        executor: Optional[ToolExecutor] = None,
        agent: Optional[Agent] = None,
        runner: Optional[Type[Runner]] = None,
        coalescer: Optional[Union[Coalescer, Callable[[], Coalescer]]] = None,
        session_class: Optional[Type[Session]] = None,
        run_class: Optional[Type[Run]] = None,
        run_store: Optional[RunStore] = None,
        inbox: Optional[Inbox] = None,
        wire: Optional[WireCodec] = None,
        model: Optional[str] = None,
        rescue_silent_reply: bool = True,
        reply_rescue_plan: Optional[Dict[str, Any]] = None,
        silent_reply_max_rescues: int = 1,
        llm_stream_retry: Optional[LLMStreamRetryPolicy] = None,
        registry: Optional[ToolRegistry] = None,
        **completion_kwargs: Any,
    ):
        self.llm = llm
        self.tools = tools
        # 扁平 ``tools=[fn | schema | {"schema", "fn"}]`` 是注册表的语法糖：登记进根包 ``/tools``
        # （根包永远可见、无需打开）。没给 registry 时用一份**私有**注册表，别污染模块默认表。
        schemas, fn_map = normalize_tools(tools or [])
        if registry is None and schemas:
            registry = ToolRegistry()
        #: 工具注册表（包 + 工具）。None = 模块默认实例；同进程多个 Runtime 可各持一份。
        self.registry: ToolRegistry = registry if registry is not None else DEFAULT_REGISTRY
        for schema in schemas:
            name = str(cast(Dict[str, Any], schema.get("function") or {}).get("name") or "")
            if name:
                self.registry.register_tool("/tools", name, schema, fn_map.get(name))
        self.database = database
        #: 工具执行 seam。默认走注册表分发（DefaultToolExecutor）；产品换成自己的（如经 WS 下发到执行端）。
        self.executor: ToolExecutor = executor if executor is not None else DefaultToolExecutor()
        self.agent = agent
        self.runner: Type[Runner] = runner or Runner
        self.coalescer = coalescer
        self.session_class: Type[Session] = session_class or Session
        self.run_class: Type[Run] = run_class or Run
        self.run_store = run_store
        if inbox is None:
            from flops_agent.seams.inbox import MemoryInbox
            inbox = MemoryInbox()
        self.inbox = inbox
        if wire is None:
            from flops_agent.wire import WireCodec
            wire = WireCodec()
        #: wire 序列化注入槽。默认是**官方标准版** WireCodec（非"最简参考"——直接
        #: 用于生产）；子类覆写单方法换某类帧形态，或注入整套自有 codec。
        #: 框架调用点：sse_stream()。
        self.wire = wire
        self.model = model
        #: 静默救回（只思考不说话的收束步带引导重发一次；见 Runner.arm_reply_rescue）。
        #: rescue_silent_reply=False 整体关断；reply_rescue_plan 为静态 prefill 能力
        #: 声明（None = 尾部 system 提示兜底；按模型动态选择的覆写
        #: Runner.reply_rescue_plan）；silent_reply_max_rescues 为每轮上限。
        self.rescue_silent_reply = rescue_silent_reply
        self.reply_rescue_plan = reply_rescue_plan
        self.silent_reply_max_rescues = silent_reply_max_rescues
        #: LLM 流式步中途失败重试策略（None = 关，失败即上抛；见 Runner.stream_llm）。
        self.llm_stream_retry = llm_stream_retry
        self.completion_kwargs = completion_kwargs
        self.runs = RunPool()
        #: 会话活跃标记变更的产品层钩子（可选，startup 接线；同 database/run_store 风格）。
        #: marked(session, run_id)：标记真正写入后（同 run 重入不触发）。
        #: cleared(session, run_id, reason)：标记真正撤下后。reason："finished"=run 终态、
        #: "stale"=陈旧指针清理、其余产品层自定义。产品层在此挂自己的语义（未读点、广播）；
        #: 钩子是同步调用，异步动作自行 create_task。
        self.on_session_run_marked: Any = None
        self.on_session_run_cleared: Any = None

    # ── 按会话的运行态便捷面 ─────────────────────────────────────────────────

    def active_run(self, session_id: str, *, owner_id: str = "") -> Optional[str]:
        """「这场会话现在有没有 run 在跑」→ 活跃 run_id，没有则 None。

        进程内池优先（权威）；跨进程退 ``RunStore.get_latest_run_id`` + status
        判活（终态词汇 done/stopped/failed 之外算活）。查不到元数据不冒认 ——
        返回 None（与守卫清除的保守方向相反：查询宁可漏报，清除宁可不清）。"""
        run = self.runs.find(session_id)
        if run is not None and not getattr(run, "done", False):
            return run.id
        store = self.run_store
        if store is None:
            return None
        getter = getattr(store, "get_latest_run_id", None)
        if getter is None:
            return None
        try:
            rid = str(getter(owner_id, session_id) or "").strip()
            if not rid:
                return None
            meta = store.get_meta(rid)
        except Exception:
            return None
        if meta is None:
            return None
        # suspended 对「查询有没有 run 在跑」算已结束（进程侧已收尾，等另一次请求
        # 续起）；对守卫清除（_run_seems_live）它算活 —— 两个方向刻意不同。
        alive = str(getattr(meta, "status", "") or "") not in (
            "done", "stopped", "failed", "suspended"
        )
        return rid if alive else None

    async def stop_session(self, session_id: str, *, owner_id: str = "") -> Optional[str]:
        """按会话打断：进程内 find→``run.stop()``；跨进程经 latest 索引写 store
        打断意愿（对方进程的 stop watcher 会把意愿搬成内存标志）。返回被打断的
        run_id，没有活跃 run 则 None。"""
        run = self.runs.find(session_id)
        if run is not None and not getattr(run, "done", False):
            await run.stop()
            return run.id
        rid = self.active_run(session_id, owner_id=owner_id)
        if not rid or self.run_store is None:
            return None
        try:
            self.run_store.request_stop(rid)
        except Exception:
            logger.exception("stop_session request_stop failed run=%s", rid)
            return None
        return rid

    async def sse_stream(self, run: Any, *, from_cursor: int = 0):
        """标准端点体：订阅一个 run，产出 SSE 字节行（序列化经 ``self.wire`` 槽）。

            return StreamingResponse(runtime.sse_stream(run))

        重连：客户端回传最后收到的 ``cursor`` 作 ``from_cursor``。产品层要在帧间做
        别的事（关停信号、心跳）时自己写循环，本方法只是最常见形态的一行版。"""
        async for delivery in run.subscribe(from_cursor=from_cursor):
            yield self.wire.delivery_to_sse(delivery)

    # ── 会话活跃 run 标记（框架单一 owner；动机=查询速度，见 Session 字段注释）──

    def _patch_session_meta(self, session: Session, fields: Dict[str, Any]) -> None:
        """best-effort 手术落盘（``patch_meta``；值 None=删字段）。绝不全量 save ——
        全量 SET 会用陈旧快照覆盖并发写，擦掉别的 run 刚写上的活指针。"""
        database = self.database
        if database is None:
            return
        patch = getattr(database, "patch_meta", None)
        if patch is None:
            return
        try:
            patch(session.session_id, dict(fields), owner_id=session.owner_id)
        except Exception:
            logger.exception(
                "patch session meta failed session=%s fields=%s",
                session.session_id, list(fields),
            )

    def _mark_session_active_run(self, session: Session, run_id: str) -> None:
        """run 起跑：标记写上会话 meta + 落盘。

        同 run_id 重入（进程重启后 recovery 续跑复用旧 run_id）不重写 —— 保留原
        started_at，前端计时不被恢复动作刷新。"""
        try:
            f, sf = session.active_run_field, session.active_run_started_field
            if session.meta is None:  # pyright: ignore[reportUnnecessaryComparison] —— 防子类未经 __init__ 赋值
                session.meta = {}
            if str(session.meta.get(f) or "").strip() == str(run_id):
                return
            now_iso = datetime.now().isoformat()
            session.meta[f] = run_id
            session.meta[sf] = now_iso
            self._patch_session_meta(session, {f: run_id, sf: now_iso})
            if self.on_session_run_marked is not None:
                try:
                    self.on_session_run_marked(session, run_id)
                except Exception:
                    logger.exception("on_session_run_marked failed session=%s", session.session_id)
        except Exception:
            logger.exception("mark active run failed session=%s", session.session_id)

    def _run_seems_live(self, run_id: str) -> bool:
        """守卫清除用的保守判活：证明不了已死就当活。

        进程内池命中且未 done → 活；RunStore meta 可读且 status 是终态词汇
        （done/stopped/failed）→ 死；其余（meta 缺失、未知状态、无 store）→ 活。
        保守方向宁可留下陈旧指针（产品层的深度清理可再兜），绝不误删并发新 run 的。"""
        rid = str(run_id or "").strip()
        if not rid:
            return False
        pooled = self.runs.get(rid)
        if pooled is not None:
            return not getattr(pooled, "done", False)
        store = self.run_store
        if store is None:
            return True
        try:
            meta = store.get_meta(rid)
        except Exception:
            return True
        if meta is None:
            return True
        return str(getattr(meta, "status", "") or "") not in ("done", "stopped", "failed")

    def _clear_session_active_run(
        self, session: Session, run_id: str, *, reason: str = "finished"
    ) -> None:
        """run 终态：守卫撤标。以 database 现值（不是本轮内存快照）为准 ——
        并发新 run 可能已把标记改成自己的：

        * 现值 == 本 run → 清；
        * 现值指向别的 run：还活着 → 不动；已死 → 一并清（陈旧遗留防粘死）；
        * 现值已空 → 无事。"""
        try:
            f, sf = session.active_run_field, session.active_run_started_field
            stored = ""
            if self.database is not None:
                try:
                    meta_now = self.database.load_meta(
                        session.session_id, owner_id=session.owner_id
                    ) or {}
                    stored = str(meta_now.get(f) or "").strip()
                except Exception:
                    stored = str(session.meta.get(f) or "").strip()
            else:
                stored = str(session.meta.get(f) or "").strip()
            if not stored:
                return
            if stored != str(run_id) and self._run_seems_live(stored):
                return
            if session.meta is not None:  # pyright: ignore[reportUnnecessaryComparison] —— 防子类未经 __init__ 赋值
                session.meta.pop(f, None)
                session.meta.pop(sf, None)
            self._patch_session_meta(session, {f: None, sf: None})
            if self.on_session_run_cleared is not None:
                try:
                    self.on_session_run_cleared(session, stored, reason)
                except Exception:
                    logger.exception("on_session_run_cleared failed session=%s", session.session_id)
        except Exception:
            logger.exception("clear active run failed session=%s", session.session_id)

    def clear_session_active_run(
        self,
        session_id: str,
        *,
        owner_id: str = "",
        run_id: str = "",
        reason: str = "cleared",
    ) -> None:
        """产品层显式撤标入口 —— run 生命周期之外的清理走这里（陈旧指针 sanitize、
        恢复放弃、强制中止），守卫与终态清除同款。``run_id`` 可空：空 = 「现值
        指向的 run 已死就清」（纯陈旧清理）。"""
        session = self.session_class(session_id, owner_id=owner_id)
        self._clear_session_active_run(session, run_id, reason=reason)

    # ── 会话挂起标记（与活跃标记同族；见 Session.suspended_field 注释）─────────

    # ── 工具包：会话级开关（写权在框架，落盘走 patch_meta）────────────────────

    def open_packages(self, session: Session, package_paths: Any) -> Dict[str, Any]:
        """打开一个或多个工具包（累加，不关闭已有）。路径须在本 Runtime 的注册表里且有工具；
        ``/tools`` 是根导航域，不算包。精确添加请求的包、不级联子包（子包要单独打开）。
        返回给模型看的结果 dict。"""
        paths, err = self._normalize_package_paths(package_paths, must_exist=True)
        if err is not None:
            return err
        if not paths:
            return {"success": False, "error": "未提供可打开的有效工具包路径"}
        opened = set(session.opened_packages)
        opened.update(paths)
        result = sorted(opened)
        self._set_opened_packages(session, result)
        return {
            "success": True,
            session.opened_packages_field: result,
            "message": f"已打开 {len(paths)} 个工具包（当前共打开 {len(result)} 个）",
        }

    def close_packages(self, session: Session, package_paths: Any) -> Dict[str, Any]:
        """关闭一个或多个工具包（从已开集合移除）。精确移除、不级联子包。"""
        paths, err = self._normalize_package_paths(package_paths, must_exist=False)
        if err is not None:
            return err
        opened = set(session.opened_packages)
        for p in paths:
            opened.discard(p)
        result = sorted(opened)
        self._set_opened_packages(session, result)
        return {
            "success": True,
            session.opened_packages_field: result,
            "message": f"已关闭 {len(paths)} 个工具包（当前共打开 {len(result)} 个）",
        }

    def _normalize_package_paths(
        self, package_paths: Any, *, must_exist: bool,
    ) -> Tuple[List[str], Optional[Dict[str, Any]]]:
        if isinstance(package_paths, str):
            package_paths = [package_paths]
        if not isinstance(package_paths, list) or not all(isinstance(p, str) for p in cast(List[Any], package_paths)):
            return [], {"success": False, "error": "package_paths 必须是字符串列表"}
        out: List[str] = []
        for raw in cast(List[str], package_paths):
            p = (raw or "").strip()
            if not p or p == "/tools":
                continue
            if must_exist:
                if not p.startswith("/tools/"):
                    return [], {"success": False, "error": f"无效的工具包路径: {p}（必须以 /tools/ 开头）"}
                if not self.registry.has_package(p):
                    return [], {"success": False, "error": f"工具包不存在或为空: {p}"}
            out.append(p)
        return out, None

    def _set_opened_packages(self, session: Session, paths: List[str]) -> None:
        session.set_opened_packages(paths)
        self._patch_session_meta(session, {session.opened_packages_field: list(paths)})

    def mark_session_suspended(self, session: Session, marker: Dict[str, Any]) -> None:
        """把「这场会话挂起等用户拍板」写上会话 meta + 手术落盘。

        产品层在挂起决策点调用（payload 自定，如等哪个 tool_call、问题内容）；
        没调的话 ``Runner.drive`` 终态会用 ``suspend_marker`` 自动补写。"""
        try:
            f = session.suspended_field
            if session.meta is None:  # pyright: ignore[reportUnnecessaryComparison] —— 防子类未经 __init__ 赋值
                session.meta = {}
            payload = dict(marker or {})
            session.meta[f] = payload
            self._patch_session_meta(session, {f: payload})
        except Exception:
            logger.exception("mark session suspended failed session=%s", session.session_id)

    def _clear_session_suspended(
        self, session: Session, run_id: str = "", *, reason: str = "resolved"
    ) -> None:
        """守卫撤挂起标（以 database 现值为准）：

        * 标记属于本 run（或已无从归属）→ 清；
        * 标记属于别的 run 且那轮还「活着」（running / suspended 都算）→ 不动。

        任何 run 正常收束都会走到这里 —— 僵尸标记（指向已死 run 却没清，挡死
        后台触发）由此自愈，不再需要产品层自己写清扫器。"""
        try:
            f = session.suspended_field
            stored: Any = None
            if self.database is not None:
                try:
                    meta_now = self.database.load_meta(
                        session.session_id, owner_id=session.owner_id
                    ) or {}
                    stored = meta_now.get(f)
                except Exception:
                    stored = session.meta.get(f)
            else:
                stored = session.meta.get(f)
            if not stored:
                return
            marker_rid = str(cast(Dict[str, Any], stored).get("run_id") or "").strip() if isinstance(stored, dict) else ""
            if (
                run_id
                and marker_rid
                and marker_rid != str(run_id)
                and self._run_seems_live(marker_rid)
            ):
                return
            if session.meta is not None:  # pyright: ignore[reportUnnecessaryComparison] —— 防子类未经 __init__ 赋值
                session.meta.pop(f, None)
            self._patch_session_meta(session, {f: None})
        except Exception:
            logger.exception("clear session suspended failed session=%s", session.session_id)

    def settle_session_markers(
        self, session: Session, run_id: str, suspend_marker: Optional[Dict[str, Any]],
    ) -> None:
        """一轮收束时结算会话上的两个标记（``Runner.drive`` 在 ``run.finish`` 之后调）。

        * 活跃 run 标记：守卫清除（绝不误删并发新 run 的标记）。
        * 挂起标记：这轮挂起了（``suspend_marker`` 非 None）→ 产品层没在决策点自己 mark 的话补写；
          已 mark 则不覆盖（产品层的 payload 更丰）。正常收束 → 守卫清除，指向已死 run 的僵尸标记由此自愈。
        """
        self._clear_session_active_run(session, run_id)
        try:
            if suspend_marker is not None:
                if suspend_marker and not (session.meta or {}).get(session.suspended_field):
                    payload = dict(suspend_marker)
                    payload.setdefault("run_id", run_id)
                    self.mark_session_suspended(session, payload)
            else:
                self._clear_session_suspended(session, run_id)
        except Exception:
            logger.exception("suspend marker lifecycle failed run=%s", run_id)

    def clear_session_suspended(
        self,
        session_id: str,
        *,
        owner_id: str = "",
        run_id: str = "",
        reason: str = "resolved",
    ) -> None:
        """产品层显式撤挂起标入口（续起重入、读时自愈）。``run_id`` 空 = 无条件清
        （调用方已确认该标记该走 —— 挂起 run 本身在 store 里是「活」态，带 run_id
        的守卫路径会对它缩手，显式清就是为了越过这一点）。"""
        session = self.session_class(session_id, owner_id=owner_id)
        self._clear_session_suspended(session, run_id, reason=reason)

    # ── 回合外输入投递 ───────────────────────────────────────────────────────

    def deliver(self, session_id: str, message: Dict[str, Any], *, when: str = "turn") -> None:
        """给（可能正在跑的）会话投一条消息。

        ``when="turn"`` 等这轮工作收束后作为新用户回合续跑；``when="step"`` 在
        最近的循环间隔点插进当前工作。会话没有活跃 run 时消息留在 inbox，下一轮
        开跑的第一个边界投递 —— 投递语义见 :mod:`flops_agent.seams.inbox`。

        便捷面：等价于 ``runtime.inbox.push(session_id, message, deliver=when)``；
        自实现的 Inbox 若没有 ``push``，请直接用它自己的入队接口。
        """
        push = getattr(self.inbox, "push", None)
        if push is None:
            raise TypeError(
                f"{type(self.inbox).__name__} has no push(); enqueue via its own API"
            )
        push(session_id, message, deliver=when)

    # ── 会话装载 ─────────────────────────────────────────────────────────────

    def load_session_sync(
        self,
        session_id: str,
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
        create_if_missing: bool = True,
    ) -> Optional[Session]:
        """从 ``database`` 恢复一场对话。

        Args:
            keys: **解密密钥**。零知识加密下服务端不持钥，密钥随每次请求由客户端
                带上来，因此必须在装载这一步传入 —— 后端拿不到就只能读出密文。
                形态由后端定义。
            create_if_missing: 会话不存在时给一个空的（而非 ``None``）。

        本方法**总是**从 database 读，不查 ``runs`` 池：池只用于找到「正在跑」
        的那一轮去打断或接流；对话态的唯一真相在 database。

        **同步变体**（脚本 / 测试 / 本就在工作线程里的场景用）。async 服务里
        用 :meth:`load_session` —— 装载可能是全量解密级别的重活，卡不卡事件循环
        不该靠每个产品层记得包 to_thread。
        """
        meta: Optional[Mapping[str, Any]] = None
        messages: List[Dict[str, Any]] = []
        exists = False
        if self.database is not None:
            # 由协议的**细粒度**原语组装，而不是要求后端再实现一个 load_session。
            # 细粒度是有意的：后端只需实现几个小操作（读一段消息、追加、按下标替换），
            # 「装配成一场对话」这件每个产品都一样的事由框架做一次。
            meta = self.database.load_meta(session_id, owner_id=owner_id, keys=keys)
            # 「存在」不能只看 meta：一场对话完全可以有消息而 meta 为空（还没设过标题、
            # 没绑过设备）。只认 meta 的话那些会话在重新装载时会凭空变成空的。
            count = self.database.count_messages(session_id, owner_id=owner_id)
            exists = meta is not None or count > 0
            if exists:
                messages = list(
                    self.database.load_messages(session_id, owner_id=owner_id, keys=keys) or []
                )
        if not exists:
            if not create_if_missing:
                return None
        meta = meta or {}
        return self.session_class(
            session_id,
            owner_id=owner_id,
            messages=messages,
            meta=dict(meta),
        )

    async def load_session(
        self,
        session_id: str,
        *,
        owner_id: str = "",
        keys: Optional[Mapping[str, Any]] = None,
        create_if_missing: bool = True,
    ) -> Optional[Session]:
        """异步装载（:meth:`load_session_sync` 的线程池包装）。

        「别让阻塞卡事件循环」是服务式框架的分内事：装载可能是 SQLite 扫描 +
        全量解密级别的重活，框架负责丢线程池，产品层直接 ``await``。
        contextvars（如零知识解密的密钥环境）由 to_thread 自动随行。
        """
        return await asyncio.to_thread(
            self.load_session_sync,
            session_id,
            owner_id=owner_id,
            keys=keys,
            create_if_missing=create_if_missing,
        )

    def save_session_sync(self, session: Session, *, keys: Optional[Mapping[str, Any]] = None) -> None:
        """把对话态写回 ``database``（``keys`` 同 :meth:`load_session`）。同步变体。"""
        if self.database is None:
            return
        # 先确保会话存在 —— 协议要求 create_session 幂等，重复调用无副作用。
        # 不建的话，后端可能只存下消息而没有会话记录，取决于它怎么实现 append。
        self.database.create_session(
            session.session_id, owner_id=session.owner_id, meta=dict(session.meta or {})
        )
        # 同样走细粒度原语：sync_session 只追加新增的部分，不整场重写 ——
        # 全量重写在加密后端上是实打实的开销（几千条消息一次几秒）。
        sync_session(self.database, session, keys=keys)
        if session.meta:
            self.database.patch_meta(
                session.session_id, dict(session.meta),
                owner_id=session.owner_id, keys=keys,
            )

    async def save_session(self, session: Session, *, keys: Optional[Mapping[str, Any]] = None) -> None:
        """异步写回（:meth:`save_session_sync` 的线程池包装，同 load 的理由）。"""
        await asyncio.to_thread(self.save_session_sync, session, keys=keys)

    # ── 跑一轮 ───────────────────────────────────────────────────────────────

    def start(
        self,
        session: Session,
        query: Optional[Query] = None,
        *,
        run_id: Optional[str] = None,
        keys: Optional[Mapping[str, Any]] = None,
        context: Any = None,
    ) -> Run:
        """起一轮执行，**立刻返回把手**（不等它跑完）。

        执行在后台任务里自行推进：没人订阅也照跑，客户端断开也不中止。
        调用方拿到 :class:`Run` 后自行订阅、打断、或按游标重连。

        ``query`` 省略 = 从会话现状接着跑（「重新生成」与「续写」都走这条 ——
        二者的差别由会话状态决定，不需要声明）。

        ``keys``：本轮解密密钥，透传 ``runner.keys``（persist 已在用的槽位）。
        ``context``：产品层的本轮上下文（如原始请求对象），透传 ``runner.context``，
        框架**不解释** —— 与 Database 协议同款中立。
        """
        # run_class 与 session_class 同款注入点：产品层的 Run 子类可携带自己的
        # 产品字段；持久化（RunStore）与生命周期由基类机制承担。
        run = self.run_class(
            run_id or uuid.uuid4().hex,
            session_id=session.session_id,
            owner_id=session.owner_id,
            coalescer=self._new_coalescer(),
            store=self.run_store,
        )
        runner = self.runner(runtime=self, session=session, query=query, run=run)
        if keys is not None:
            runner.keys = keys
        runner.context = context
        self.runs.add(run)
        # 会话活跃标记（框架单一 owner）：写上 session.meta 并经 patch_meta 手术落盘，
        # 让跨进程读者（hydrate / 侧栏快照）读会话即知「在跑」。终态由 Runner.drive
        # 守卫清除。产品层不要自己写这两个字段 —— 多写者必然互相覆盖。
        self._mark_session_active_run(session, run.id)

        async def _drive() -> None:
            try:
                await runner.drive()
            finally:
                self.runs.discard(run)

        run.task = asyncio.create_task(_drive())
        self._spawn_stop_watcher(run)
        return run

    #: stop watcher 轮询间隔（秒）——外部「停止」到 run 开始收尾的最大附加延迟。
    stop_poll_interval: float = 0.5

    def _spawn_stop_watcher(self, run: Run) -> None:
        """把 store 里的打断意愿搬成 ``run.stop()``（运行监护的一部分）。

        跨进程/跨重启的打断需要共享存储承载意愿，而检查点只读内存标志 ——
        这个 watcher 就是两者之间的搬运工。
        store 未实现 stop 语义则不起；probe 异常**不视为已打断**（误判会把跑到
        一半的工作杀掉且不可恢复，漏判只是延迟到下个 tick）。"""
        probe = getattr(self.run_store, "stop_requested", None)
        if probe is None:
            return

        async def _watch() -> None:
            while not run.done:
                try:
                    if probe(run.id):
                        await run.stop()
                        return
                except Exception as e:
                    logger.warning("stop watcher probe failed (treated as not-stopped): %s", e)
                try:
                    await asyncio.wait_for(run.wait(), timeout=self.stop_poll_interval)
                    return
                except asyncio.TimeoutError:
                    pass

        asyncio.create_task(_watch(), name=f"stop-watch:{run.id}")

    # ── 重启续跑（运行监护的一部分）──────────────────────────────────────────

    async def recover(self, resume: Any, *, on_gave_up: Any = None) -> int:
        """把上一进程被打断的 run 重新拉起。

        框架负责编排：枚举 store 待恢复 run → 元数据缺失的孤儿清理 →
        ``mark_resuming`` 断路器（毒丸 run 熔断由 store 计数承担）→ 逐个把
        meta 交给产品层的 ``resume`` 钩子后台调度。**怎么重建会话、密钥从哪来、
        以什么方式重新起跑**是部署事实，全在 resume 里；熔断放弃时调
        ``on_gave_up(meta)`` 让产品层清掉外部指针。

        store 未实现恢复语义（list_active_run_ids / mark_resuming）则 no-op。
        返回已调度续跑的 run 数。
        """
        store = self.run_store
        if store is None:
            return 0
        lister = getattr(store, "list_active_run_ids", None)
        resumer = getattr(store, "mark_resuming", None)
        if lister is None or resumer is None:
            return 0
        try:
            run_ids = lister()
        except Exception:
            logger.warning("recover: list_active_run_ids failed", exc_info=True)
            return 0
        if not run_ids:
            return 0
        logger.info("recover: found %d run(s) to resume from previous process", len(run_ids))
        scheduled = 0
        for rid in run_ids:
            try:
                meta = store.get_meta(rid)
                if not meta:
                    deleter = getattr(store, "delete_run", None)
                    if deleter is not None:
                        deleter(rid)
                    continue
                if resumer(rid) == 0:
                    logger.warning("recover: gave up run=%s (resume budget exceeded)", rid)
                    if on_gave_up is not None:
                        try:
                            _res = on_gave_up(meta)
                            if asyncio.iscoroutine(_res) or asyncio.isfuture(_res):
                                await _res
                        except Exception:
                            logger.exception("recover: on_gave_up failed run=%s", rid)
                    continue
                logger.info("recover: scheduling resume run=%s", rid)
                asyncio.create_task(self._resume_one(resume, meta, rid))
                scheduled += 1
            except Exception:
                logger.exception("recover: scheduling failed run=%s", rid)
        return scheduled

    async def _resume_one(self, resume: Any, meta: Any, rid: str) -> None:
        try:
            await resume(meta)
        except Exception:
            logger.exception("recover: resume hook failed run=%s", rid)

    async def ask(
        self,
        text: str,
        *,
        session: Optional[Session] = None,
    ) -> AsyncIterator[Any]:
        """一次性问答的便捷入口 —— 最小路径用它，不必先建 Session。

            async for event in runtime.ask("今天天气怎样"):
                print(event)

        产出的是**事件本身**而非 :class:`Delivery`：一次性问答不涉及重连，
        游标是多余的负担。需要游标就用 :meth:`start`。
        """
        session = session or self.session_class(uuid.uuid4().hex)
        run = self.start(session, Query.text(text))
        async for delivery in run:
            yield delivery.event

    def _new_coalescer(self) -> Optional[Coalescer]:
        """每个 Run 一个合并器 —— 它有状态（攒着未成段的 pending），不能共享。"""
        factory = self.coalescer
        if factory is None:
            return None
        return factory() if callable(factory) else factory

    # ── 打断 ─────────────────────────────────────────────────────────────────

    async def stop(self, session_id: str) -> bool:
        """打断这场对话正在跑的那一轮。返回是否找到了在途的 Run。"""
        run = self.runs.find(session_id)
        if run is None:
            return False
        await run.stop()
        return True

    async def shutdown(self) -> int:
        """优雅关停清扫：所有在途 run 标 interrupted（store 落标）+ 唤醒订阅者。

        **不取消驱动任务、不置终态** —— 任务由产品层的进程生命周期（SIGTERM /
        事件循环关闭）收走；store 里的 interrupted 标记是重启后恢复流程找回
        这些 run 的凭据。产品层在自己的关停钩子里调本方法（连同它自己的部署事实：
        密钥暂存 flush 等）。返回清扫的 run 数。
        """
        swept = 0
        for run in self.runs.active():
            if run.done:
                continue
            await run.interrupt_for_shutdown()
            swept += 1
        return swept

    def with_overrides(self, **kwargs: Any) -> "Runtime":
        """派生一个改了少数配置的新 runtime（换模型、改步数上限等）。原实例不变。"""
        base: Dict[str, Any] = {
            "llm": self.llm, "tools": self.tools, "database": self.database,
            "executor": self.executor, "runner": self.runner,
            "coalescer": self.coalescer, "session_class": self.session_class,
            "run_class": self.run_class, "run_store": self.run_store,
            "model": self.model, "registry": self.registry,
            **self.completion_kwargs,
        }
        base.update(kwargs)
        derived = Runtime(**base)
        # 派生 runtime **共享父级的 RunPool**：派生的语义是"同一运行时、改几项配置"，
        # 运行监护（shutdown 清扫、runs.find 接流）必须看到全部在途 run —— 各派生体
        # 各自一个池的话，基座 shutdown() 只能清到零。
        derived.runs = self.runs
        return derived

    @override
    def __repr__(self) -> str:
        return (f"<Runtime runner={self.runner.__name__} "
                f"tools={len(self.tools or [])} active_runs={len(self.runs)}>")


__all__ = ["Runtime", "LLMStreamRetryPolicy"]
