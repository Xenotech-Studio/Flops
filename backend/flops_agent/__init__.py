"""FLOPS agent framework —— 可独立安装的服务型 agent 运行时内核。

本文件即**对外契约**：这里导出的名字构成公开 API，其余一律视为内部实现，
可以随时重构（内部目前仍有大块未拆的历史代码，但不影响这层契约）。

最小用法
--------
    from flops_agent import AgentRuntime

    runtime = AgentRuntime(llm=my_llm, tools=[get_weather])     # 构造一次
    async for event in runtime.run(messages=[{"role": "user", "content": "hi"}]):
        print(event)                                            # 每个请求

对外实体一览
------------
门面
    AgentRuntime        长生命周期运行时（类比 FastAPI 的 app / redis 的客户端）
    Session             一场对话；按消息 id 操作历史，截断自带防误伤
    Run                 一轮执行的把手：订阅 / 游标重连 / 打断；执行与订阅分离
    RunPool             在途 Run 登记表（按会话找到它去打断或接流）
    Delivery            一次投递：事件 + 游标（重连凭据）
    RunStatus           终态：done / stopped / failed / suspended
    Coalescer           实时事件 → 日志段（策略由宿主定；默认恒等）
    Verdict / Review    命令安全审查的结论与结果（提供本地执行就必须自带安全层）
    Rule / Inspector    危险规则与审核员协议 —— 尺度由宿主定，流程在内核
    StepPlan            本步怎么开始：调 LLM / 直接派发已有调用 / 就此结束
    Interaction         工具跑完后：继续 / 原地等人拍板 / 挂起本轮
    Query               这一轮往对话里贡献了什么（只有「贡献」才是 Query）
    Contributor         贡献者：用户说话 / 用户回答 / 系统事件
    AgentContext        单次运行的上下文（类比 FastAPI 的 Request）

输出（事件流）
    AgentEvent          事件基类
    TextDelta / ReasoningDelta                  正文与思考增量
    ToolCallStarted / ToolCallArgsDelta         工具调用的流式装配
    ToolCallReady / ToolExecuting               工具就绪与开始执行
    ToolResultDelta / ToolResult                工具输出增量与最终结果
    StepCompleted / LoopFinished                步与运行的终止
    Suspended / Cancelled / Error               挂起 / 取消 / 错误
    ProductEvent        宿主自定义帧的直通通道（内核不解释其内容）
                        （注：SSE 序列化目前仍在宿主侧 —— 内核尚未提供默认实现，
                          待补一个 to_sse 默认序列化后并入本契约）

扩展点（宿主实现，注入 AgentRuntime）
    LLMStreamClient     LLM 后端
    Database            会话持久化协议（细粒度：元数据 / 按范围取消息 / 追加 /
                        截断 / 就地改写 / 局部更新元数据）。冷热分层、加密、
                        键布局皆为其内部事。InMemoryDatabase 为零配置参考实现
    ConversationStore   旧的胖协议（load/save），待 Database 取代
    ToolExecutor / ToolContext                  工具分发
    AgentHooks / NoOpHooks                      产品中间件

中间件控制信号（钩子返回值；一律是数据而非异常，循环因此保持直线可读）
    StepPlan / StepAction                       本步：正常 / 跳过 LLM / 停止
    ToolGate / ToolAction                       工具执行前：放行 / 改写 / 拒绝 / 挂起
    InteractionPlan / InteractionAction         执行后交互：继续 / 阻塞等待 / 挂起
    TurnDecision / TurnAction                   回合结束：继续同一次运行 / 结束

子包
    flops_agent.crypto      用户数据加解密（AES-GCM、传输密钥、keystash）
    flops_agent.auth        登录凭据 seam（SRP / access token）
    flops_agent.tools       工具注册表与分发协议
    flops_agent.run         运行态存储（SSE 缓冲、订阅、跨进程续跑）
"""

from .context import AgentContext
from .conversation_store import ConversationStore
from .events import (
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
from .executor import ToolExecutor
# 注意：hooks.StepPlan 是过渡期的旧形态（.proceed/.skip_llm/.stop），与
# interaction.StepPlan（.call_llm/.dispatch/.finish）同名而不同 API。**契约里只暴露
# 后者** —— 两个都 import 进来的话后 import 的静默覆盖前者，而且旧那个的
# __slots__ 让 hasattr("skip_llm") 返回 True，调用时才 TypeError。
# 需要旧形态的（server.py 的过渡期 hooks 类）直接 from flops_agent.hooks import。
from .hooks import (
    AgentHooks,
    InteractionAction,
    InteractionPlan,
    NoOpHooks,
    StepAction,
    ToolAction,
    ToolGate,
    TurnAction,
    TurnDecision,
)
from .llm_client import LLMStreamClient
from .agent import Agent, Memory
from .database import Database, InMemoryDatabase, sync_session
from .safety import Inspector, Review, Rule, Verdict, fallback_decision, scan
from .interaction import Interaction, InteractionKind, StepPlan, UNSET
from .execution import (
    Coalescer,
    Delivery,
    PassthroughCoalescer,
    Run,
    RunPool,
    RunStatus,
)
from .query import Contributor, Query
from .runner import Runner
from .runtime import AgentRuntime, Runtime
from .session import MessageNotFound, Session, TruncationNeedsConsent
from .tools.registry import ToolContext

# 子包：出现在 __all__ 里就必须真的可取属性，否则 `from flops_agent import *`
# 与 hasattr 检查都会失败（lazy import 在这里不成立）。
from . import auth, crypto, run, tools  # noqa: E402,F401

__all__ = [
    "Agent",
    "Memory",
    # 门面
    "Runtime",
    "AgentRuntime",
    "Runner",
    "Session",
    "Run",
    "RunPool",
    "RunStatus",
    "Delivery",
    "Coalescer",
    "PassthroughCoalescer",
    "Database",
    "InMemoryDatabase",
    "sync_session",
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
    "AgentContext",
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
    # 扩展点
    "LLMStreamClient",
    "ConversationStore",
    "ToolExecutor",
    "ToolContext",
    "AgentHooks",
    "NoOpHooks",
    # 控制信号
    "StepAction",
    "ToolGate",
    "ToolAction",
    "InteractionPlan",
    "InteractionAction",
    "TurnDecision",
    "TurnAction",
    # 子包
    "crypto",
    "auth",
    "tools",
    "run",
]

__version__ = "0.2.0"
