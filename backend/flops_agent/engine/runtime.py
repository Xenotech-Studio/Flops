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

import asyncio
import logging
import uuid
from typing import Any, AsyncIterator, List, Mapping, Optional, Type

from .execution import Coalescer, Run, RunPool, RunStatus
from flops_agent.entities.query import Query
from .runner import Runner
from flops_agent.seams.database import sync_session
from flops_agent.entities.session import Session


logger = logging.getLogger(__name__)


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
        model: 模型 id，合并进每次请求。
        max_steps: 步数上限，-1 = 不限。
        **completion_kwargs: 透传给每次 ``acompletion`` 的额外参数。
    """

    def __init__(
        self,
        *,
        llm: Any = None,
        tools: Optional[list] = None,
        database: Any = None,
        executor: Any = None,
        agent: Any = None,
        runner: Optional[Type[Runner]] = None,
        coalescer: Optional[Any] = None,
        session_class: Optional[Type[Session]] = None,
        run_class: Optional[Type[Run]] = None,
        run_store: Any = None,
        model: Optional[str] = None,
        max_steps: int = -1,
        **completion_kwargs: Any,
    ):
        self.llm = llm
        self.tools = tools
        self.database = database
        self.executor = executor
        self.agent = agent
        self.runner: Type[Runner] = runner or Runner
        self.coalescer = coalescer
        self.session_class: Type[Session] = session_class or Session
        self.run_class: Type[Run] = run_class or Run
        self.run_store = run_store
        self.model = model
        self.max_steps = max_steps
        self.completion_kwargs = completion_kwargs
        self.runs = RunPool()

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
        不该靠每个宿主记得包 to_thread。
        """
        meta: Optional[Mapping[str, Any]] = None
        messages: list = []
        exists = False
        if self.database is not None:
            # 由协议的**细粒度**原语组装，而不是要求后端再实现一个 load_session。
            # 细粒度是有意的：后端只需实现几个小操作（读一段消息、追加、按下标替换），
            # 「装配成一场对话」这件每个产品都一样的事由内核做一次。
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

        「别让阻塞卡事件循环」是服务式内核的分内事：装载可能是 SQLite 扫描 +
        全量解密级别的重活，内核负责丢线程池，宿主直接 ``await``。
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
        ``context``：宿主的本轮上下文（如原始请求对象），透传 ``runner.context``，
        内核**不解释** —— 与 Database 协议同款中立。
        """
        # run_class 与 session_class 同款注入点：宿主的 Run 子类可携带自己的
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

        async def _drive() -> None:
            try:
                await runner.drive()
            finally:
                self.runs.discard(run)

        run.task = asyncio.create_task(_drive())    # type: ignore[attr-defined]
        self._spawn_stop_watcher(run)
        return run

    #: stop watcher 轮询间隔（秒）——外部「停止」到 run 开始收尾的最大附加延迟。
    stop_poll_interval: float = 0.5

    def _spawn_stop_watcher(self, run: Run) -> None:
        """把 store 里的打断意愿搬成 ``run.stop()``（运行监护的一部分）。

        跨进程/跨重启的打断需要共享存储承载意愿，而检查点只读内存标志 ——
        这个 watcher 就是两者之间的搬运工（原宿主侧 cancel_bridge 的上收）。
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

        内核负责编排：枚举 store 待恢复 run → 元数据缺失的孤儿清理 →
        ``mark_resuming`` 断路器（毒丸 run 熔断由 store 计数承担）→ 逐个把
        meta 交给宿主的 ``resume`` 钩子后台调度。**怎么重建会话、密钥从哪来、
        以什么方式重新起跑**是部署事实，全在 resume 里；熔断放弃时调
        ``on_gave_up(meta)`` 让宿主清掉外部指针。

        store 未实现恢复语义（list_active_run_ids / mark_resuming）则 no-op。
        返回已调度续跑的 run 数。
        """
        lister = getattr(self.run_store, "list_active_run_ids", None)
        resumer = getattr(self.run_store, "mark_resuming", None)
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
                meta = self.run_store.get_meta(rid)
                if not meta:
                    deleter = getattr(self.run_store, "delete_run", None)
                    if deleter is not None:
                        deleter(rid)
                    continue
                if resumer(rid) == 0:
                    logger.warning("recover: gave up run=%s (resume budget exceeded)", rid)
                    if on_gave_up is not None:
                        try:
                            await on_gave_up(meta)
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

        **不取消驱动任务、不置终态** —— 任务由宿主的进程生命周期（SIGTERM /
        事件循环关闭）收走；store 里的 interrupted 标记是重启后恢复流程找回
        这些 run 的凭据。宿主在自己的关停钩子里调本方法（连同它自己的部署事实：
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
        base = {
            "llm": self.llm, "tools": self.tools, "database": self.database,
            "executor": self.executor, "runner": self.runner,
            "coalescer": self.coalescer, "session_class": self.session_class,
            "run_class": self.run_class, "run_store": self.run_store,
            "model": self.model, "max_steps": self.max_steps,
            **self.completion_kwargs,
        }
        base.update(kwargs)
        derived = Runtime(**base)
        # 派生 runtime **共享父级的 RunPool**：派生的语义是"同一运行时、改几项配置"，
        # 运行监护（shutdown 清扫、runs.find 接流）必须看到全部在途 run —— 各派生体
        # 各自一个池的话，基座 shutdown() 只能清到零。
        derived.runs = self.runs
        return derived

    def __repr__(self) -> str:
        return (f"<Runtime runner={self.runner.__name__} "
                f"tools={len(self.tools or [])} active_runs={len(self.runs)}>")


#: 兼容旧名。``Agent`` 是另一个名词，运行时不该叫 AgentRuntime。
AgentRuntime = Runtime

__all__ = ["Runtime", "AgentRuntime"]
