"""FLOPS agent framework —— 可独立安装的服务型 agent 运行时框架。

本文件即**对外契约**：这里导出的名字构成公开 API，其余一律视为内部实现，
可以随时重构（内部目前仍有大块未拆的历史代码，但不影响这层契约）。

最小用法
--------

    async for event in runtime.run(messages=[{"role": "user", "content": "hi"}]):
        print(event)                                            # 每个请求

对外实体一览
------------
门面
    Session             一场对话；按消息 id 操作历史，截断自带防误伤
    Run                 一轮执行的把手：订阅 / 游标重连 / 打断；执行与订阅分离
    RunPool             在途 Run 登记表（按会话找到它去打断或接流）
    Delivery            一次投递：事件 + 游标（重连凭据）
    RunStatus           终态：done / stopped / failed / suspended
    Coalescer           实时事件 → 日志段（策略由产品层定；默认恒等）
    Verdict / Review    命令安全审查的结论与结果（提供本地执行就必须自带安全层）
    Rule / Inspector    危险规则与审核员协议 —— 尺度由产品层定，流程在框架
    StepPlan            本步怎么开始：调 LLM / 直接派发已有调用 / 就此结束
    Interaction         工具跑完后：继续 / 原地等人拍板 / 挂起本轮
    Query               这一轮往对话里贡献了什么（只有「贡献」才是 Query）
    Contributor         贡献者：用户说话 / 用户回答 / 系统事件

输出（事件流）
    AgentEvent          事件基类
    TextDelta / ReasoningDelta                  正文与思考增量
    ToolCallStarted / ToolCallArgsDelta         工具调用的流式装配
    ToolCallReady / ToolExecuting               工具就绪与开始执行
    ToolResultDelta / ToolResult                工具输出增量与最终结果
    StepCompleted / LoopFinished                步与运行的终止
    Suspended / Cancelled / Error               挂起 / 取消 / 错误
    ProductEvent        产品层自定义帧的直通通道（框架不解释其内容）

wire（默认序列化，前后端共用词汇表）
    WIRE_TYPES          框架事件 → wire type 的规范表（前端 switch 的分支名）
    to_sse / event_to_wire / delivery_to_sse
                        默认 JSON/SSE 序列化 + 重连游标注入；字符串直通，
                        产品序列化器可与之共存（Flops 即混用）

    LLMStreamClient     LLM 后端
    Database            会话持久化协议（细粒度：元数据 / 按范围取消息 / 追加 /
                        截断 / 就地改写 / 局部更新元数据）。冷热分层、加密、
                        键布局皆为其内部事。InMemoryDatabase 为零配置参考实现
    ConversationStore   旧的胖协议（load/save），待 Database 取代
    ToolExecutor / ToolContext                  工具分发
    Inbox               回合外输入的投递队列：agent 在跑时到达的消息按两种时机
                        投递（deliver="turn" 等收束 / "step" 最近的循环间隔点）。
                        存哪、跨进程怎么可见是产品层事实；何时轮询、怎么落历史、
                        怎么续跑是框架机制。MemoryInbox 为零配置参考实现
                        （runtime.deliver(session_id, msg, when=…) 开箱即用）
    AgentHooks / NoOpHooks                      产品中间件

中间件控制信号（钩子返回值；一律是数据而非异常，循环因此保持直线可读）
    StepPlan / StepAction                       本步：正常 / 跳过 LLM / 停止
    ToolGate / ToolAction                       工具执行前：放行 / 改写 / 拒绝 / 挂起
    InteractionPlan / InteractionAction         执行后交互：继续 / 阻塞等待 / 挂起
    TurnDecision / TurnAction                   回合结束：继续同一次运行 / 结束

内部子包（公共 API 已在上方全部 re-export，一般无需直接 import 这些）
    flops_agent.engine      运行引擎（Runtime 之下的循环机器）
    flops_agent.entities    领域实体（Session / Query / Agent / Event）
    flops_agent.seams       seam 协议 + 零配置参考实现
    flops_agent.providers   自带电池（SampleDeepseekClient 等）
    flops_agent.crypto      用户数据加解密（AES-GCM、传输密钥、keystash）
    flops_agent.tools       工具注册表与分发协议
"""

from .providers.deepseek import SampleDeepseekClient
from .seams.conversation_store import ConversationStore
from .entities.events import (
    HistoryChanged,
    AgentEvent,
    Cancelled,
    Error,
    LoopFinished,
    ProductEvent,
    ReasoningDelta,
    StepCompleted,
    Suspended,
    TextDelta,
    ToolCallArgsDelta,
    ToolCallReady,
    ToolCallStarted,
    ToolExecuting,
    ToolResult,
    ToolResultDelta,
)
from .seams.executor import ToolExecutor
# （ToolGate/TurnDecision
#   并入 interaction，StepPlan/Interaction 只剩实体形态一套。）
from .engine.interaction import (
    ToolAction,
    ToolGate,
    TurnAction,
    TurnDecision,
)
from .seams.llm_client import LLMStreamClient
from .entities.agent import Agent, Memory
from .seams.database import Database, InMemoryDatabase, sync_session
from .seams.inbox import Inbox, MemoryInbox
from .seams.run_store import RunStore, InMemoryRunStore
from .safety import Inspector, Review, Rule, Verdict, fallback_decision, scan
from .engine.interaction import Interaction, InteractionKind, StepPlan, UNSET
from .engine.execution import (
    Coalescer,
    Delivery,
    LogWrite,
    PassthroughCoalescer,
    Run,
    RunPool,
    RunStatus,
)
from .entities.query import Contributor, Query
from .engine.runtime import Runtime, LLMStreamRetryPolicy
from .engine.runner import Runner
from .engine.stream import StreamAccumulator
from .entities.session import MessageNotFound, Session, TruncationNeedsConsent
from .tools.registry import DEFAULT_REGISTRY, ROUTE_EXECUTOR, ToolContext, ToolRegistry
from .tools.on_executor import register_on_executor_package
from .tools.navigation import register_navigation_tools
from .tools.ask_user import register_ask_user_question
from .executor import DispatchLedger, ExecutorLink, InMemoryDispatchLedger
from .engine.interaction import InteractionRequest
from .entities.events import InteractionRequested, InteractionResolved
from .wire import WIRE_TYPES, WireCodec, DEFAULT_CODEC, event_to_wire, to_sse, delivery_to_sse

# 子包：出现在 __all__ 里就必须真的可取属性，否则 `from flops_agent import *`
# 与 hasattr 检查都会失败（lazy import 在这里不成立）。
from . import crypto, executor, tools  # noqa: E402,F401

__all__ = [
    "SampleDeepseekClient",
    "Agent",
    "Memory",
    # 门面
    "Runtime",
    "Runner",
    "Session",
    "Run",
    "RunPool",
    "RunStatus",
    "Delivery",
    "Coalescer",
    "PassthroughCoalescer",
    "LogWrite",
    "LLMStreamRetryPolicy",
    "StreamAccumulator",
    "Database",
    "RunStore",
    "InMemoryRunStore",
    "InMemoryDatabase",
    "sync_session",
    "Inbox",
    "MemoryInbox",
    "HistoryChanged",
    "Verdict",
    "Rule",
    "Review",
    "Inspector",
    "scan",
    "fallback_decision",
    "Interaction",
    "InteractionKind",
    "StepPlan",
    "UNSET",
    "Query",
    "Contributor",
    "MessageNotFound",
    "TruncationNeedsConsent",
    # 事件
    "AgentEvent",
    "TextDelta",
    "ReasoningDelta",
    "ToolCallStarted",
    "ToolCallArgsDelta",
    "ToolCallReady",
    "ToolExecuting",
    "ToolResultDelta",
    "ToolResult",
    "StepCompleted",
    "LoopFinished",
    "Suspended",
    "Cancelled",
    "Error",
    "ProductEvent",
    # wire（默认 SSE 序列化：前后端共用 WIRE_TYPES 词汇表，产品只覆写增量）
    "WIRE_TYPES",
    "WireCodec",
    "DEFAULT_CODEC",
    "event_to_wire",
    "to_sse",
    "delivery_to_sse",
    # 扩展点
    "LLMStreamClient",
    "ConversationStore",
    "ToolExecutor",
    "ToolContext",
    "ToolRegistry",
    "DEFAULT_REGISTRY",
    "register_navigation_tools",
    "register_ask_user_question",
    "register_on_executor_package",
    "ROUTE_EXECUTOR",
    "ExecutorLink",
    "DispatchLedger",
    "InMemoryDispatchLedger",
    "InteractionResolved",
    "InteractionRequested",
    "InteractionRequest",
    # 控制信号
    "ToolGate",
    "ToolAction",
    "TurnDecision",
    "TurnAction",
    # 子包
    "crypto",
    "executor",
    "tools",
]

__version__ = "0.2.0"
