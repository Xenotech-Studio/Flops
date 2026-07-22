"""聊天工具分发管线：execute_tool（域解析 + 注册表 dispatch + 执行端路由）与三个
内核 seam 实现（工具执行器 / LLM 流客户端 / 执行适配器）。原 server.py 执行管线簇。"""
from __future__ import annotations

import logging

import json
import time
from typing import Any, Callable, Dict, Optional

import app_state
from tools.navigation import set_redis_client
from tools.registry import ToolContext, dispatch_tool
from tools.chat_toolset import _required_package_path_for_tool_name, _try_persist_auto_open_tool_package


logger = logging.getLogger(__name__)


# 执行端路由与 litellm 流客户端：server 构造后经 setter 注入（部署事实不进模块）。
_executor_tool_router: Any = None
_llm_stream_client: Any = None


def set_executor_router(router: Any) -> None:
    global _executor_tool_router
    _executor_tool_router = router


def set_llm_stream_client(client: Any) -> None:
    global _llm_stream_client
    _llm_stream_client = client


_EXEC_STREAM_RAW_ACCUM_CAP = 262144

def _merge_tool_result_chunk_delta(acc: Dict[str, Any], delta: dict) -> Dict[str, Any]:
    """把一条流式 delta 合并进累计结果 acc（镜像前端 mergeToolResultChunk，原地修改并返回 acc）。
    用于打断时把进行中工具的已流式产出（stdout / executor_elapsed_seconds 等）落库，供卡片回看
    输出与已运行时长。仅做根浅合并：stdout_append 追加、set 浅覆盖、readings/pages 逐键合并；
    patches 等复杂增量忽略（打断回看价值低）。"""
    if not isinstance(acc, dict):
        acc = {}
    if not isinstance(delta, dict):
        return acc
    sa = delta.get("stdout_append")
    if isinstance(sa, str) and sa:
        _new = (acc.get("stdout") or "") + sa
        # 滚动封顶：只留末尾，避免长命令把整段 stdout 堆进服务器内存 / 把超大串喂给折叠器。
        # 256KB 远大于任何终端屏宽，折叠后的「最终态」不受影响。
        if len(_new) > _EXEC_STREAM_RAW_ACCUM_CAP:
            _new = _new[-_EXEC_STREAM_RAW_ACCUM_CAP:]
        acc["stdout"] = _new
    s = delta.get("set")
    if isinstance(s, dict):
        for k, v in s.items():
            acc[k] = v
    for _key, _field in (("readings_by_url", "readings"), ("pages_by_url", "pages")):
        d = delta.get(_key)
        if isinstance(d, dict) and d:
            base = acc.get(_field)
            base = dict(base) if isinstance(base, dict) else {}
            base.update(d)
            acc[_field] = base
    return acc

def _auto_resolve_tool_domains_for_execute(
    function_name: str,
    tool_domains: list,
    *,
    user_id: str,
    conversation_id: str,
) -> list:
    """
    模型未先 open_tool_packages 即调用子包内工具时，将对应包路径并入会话并扩展本轮 tool_domains。
    """
    td = [d for d in (tool_domains or []) if isinstance(d, str) and d.strip()]
    need = _required_package_path_for_tool_name(function_name)
    if need and need not in td:
        if _try_persist_auto_open_tool_package(user_id, conversation_id, need):
            td = [*td, need]
    return td

async def execute_tool(
    tool_call,
    *,
    tool_domains: list,
    user_id: str,
    conversation_id: str,
    client_ip: Optional[str] = None,
    stream_sink: Optional[Callable[[dict], None]] = None,
    flops_authorization: Optional[str] = None,
):
    """
    执行工具。流式「写什么、何时写」由可选的 stream_sink 决定（见本文件「工具流式：封装边界」注释块）。
    delta 字段：stdout_append、set（根浅合并）、patches（路径 append/set）。
    无 stream_sink 形参的 handler：正常 return；聊天侧仍会先推空 chunk 再推最终 tool_result。
    """
    function_name = tool_call.function.name
    arguments = json.loads(tool_call.function.arguments) if isinstance(tool_call.function.arguments, str) else tool_call.function.arguments

    # 向后兼容旧工具名（历史会话 / 旧 prompt）
    if function_name == "read_pages":
        function_name = "read_page_subagent"
    elif function_name == "fetch_pages_plain_text":
        function_name = "read_page_raw"

    logger.info(f"执行工具: {function_name}, 参数: {arguments}, tool_domains: {tool_domains}")

    # 确保 tools/navigation.py 使用的是当前进程的 Redis 连接。
    # 在多进程/热重载/启动时序下，模块级全局变量可能未被正确注入。
    try:
        if app_state.redis_client_user:
            set_redis_client(app_state.redis_client_user)
    except Exception as _e:
        pass

    tool_domains = _auto_resolve_tool_domains_for_execute(
        function_name,
        tool_domains,
        user_id=user_id,
        conversation_id=conversation_id,
    )

    # skills 相关工具（list_workspace_skills_on_executor / *_on_registry / invoke_skill /
    # list_global_skills / install_global_skill）已正式注册进注册表，走下方统一 dispatch，
    # 不再在此 preamble 硬编码分发；包门禁由注册表「未打开包」分支产出（文案一致）。

    # 协议级 ctx（executor 路由与注册表 dispatch 共用同一个）
    ctx = ToolContext(
        user_id=user_id,
        conversation_id=conversation_id,
        function_name=function_name,
        tool_domains=tool_domains,
        client_ip=client_ip,
        stream_sink=stream_sink,
        flops_authorization=flops_authorization,
        request_id=str(getattr(tool_call, "id", "") or "") or None,
    )

    # 内核薄壳分发：package gate → route(server-side|executor) → invoke。
    # 执行端路由经注入的 _executor_tool_router（ToolRouter），其余走注册表统一分发。
    return await dispatch_tool(tool_call, arguments, ctx, router=_executor_tool_router)

class _FlopsToolExecutor:
    """Product ToolExecutor (flops_agent.executor.ToolExecutor): runs a tool call
    through ``execute_tool`` — the product wrapper that adds tool-name compat,
    tool_domains resolution, redis injection, ctx construction, executor routing,
    sensitive-command scanning and streaming relay before the kernel dispatch.

    Step 2 seam: the agent loop dispatches via ``executor.execute(call, ctx)``
    instead of calling ``execute_tool`` directly.  This wraps the existing
    behavior 1:1 — no logic moved, same kwargs in, same result out.
    """

    async def execute(self, call, ctx: "ToolContext"):
        return await execute_tool(
            call,
            tool_domains=ctx.tool_domains,
            user_id=ctx.user_id,
            conversation_id=ctx.conversation_id,
            client_ip=ctx.client_ip,
            stream_sink=ctx.stream_sink,
            flops_authorization=ctx.flops_authorization,
        )

class _FlopsLLMClient:
    """内核 LLMStreamClient 实现：**无状态、进程级唯一**。

    只做两件事：记一个"请求已发出"的时刻（供 TTFT 计算），然后把 litellm 的
    chunk 原样吐出去。计时打点 / usage 记账 / 正文累积 / TTS 喂流全部搬到了
    _FlopsRunHooks.on_chunk —— 那里有 ctx，能拿到本次请求的状态。

    这正是长生命周期组件的判据：不记住任何单次请求的事。它是 AgentRuntime
    能被"构造一次、服务所有请求"的前提。
    """

    async def acompletion(self, **kw):
        return await _llm_stream_client.acompletion(**kw)

class _FlopsExecAdapter:
    """内核 ToolExecutor 实现：**无状态、进程级唯一**。

    补齐内核不知道的产品维度（当前已打开的工具包 → tool_domains），并把工具的
    流式增量同时喂给"打断快照累积器"。运行期状态经 ``tctx.agent_ctx`` 取，
    不闭包捕获任何请求变量 —— 与 _FlopsLLMClient 同一判据。
    """

    async def execute(self, call, tctx):
        actx = tctx.agent_ctx
        s = actx.scratch if actx is not None else {}
        s["_tool_started_at"] = time.time()
        acc: Dict[str, Any] = {}
        s["acc_partial"] = acc
        _downstream = tctx.stream_sink

        def _sink(delta: dict) -> None:
            # 累积完整原始输出：打断时落库回看 + 完成时作为折叠的原始来源
            _merge_tool_result_chunk_delta(acc, delta)
            if _downstream is not None:
                _downstream(delta)

        return await _flops_tool_executor.execute(
            call,
            ToolContext(
                user_id=tctx.user_id,
                conversation_id=tctx.conversation_id,
                function_name=call.function.name,
                tool_domains=s.get("tool_domains_current") or ["/tools"],
                client_ip=tctx.client_ip,
                stream_sink=_sink,
            ),
        )


_flops_tool_executor = _FlopsToolExecutor()
_flops_llm_client = _FlopsLLMClient()
_flops_exec_adapter = _FlopsExecAdapter()
