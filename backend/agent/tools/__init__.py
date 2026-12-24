"""工具包入口 — ``init_tool_registry()`` 从 server.py 迁出。

Late-bound: ``redis_client_user`` 由 server.py 在 import 后设置。

Pyright strict（backend/tools 目录 #16）：本文件下方大段 import 里，绝大多数名字在本文件内
不会被直接引用——它们要么是 ``init_tool_registry()`` 里 ``register_tool(...)`` 调用要用到的
schema/handler，要么是历史留存的再导出面；已用文末 ``__all__`` 统一声明，避免逐个再导出
名字都要单独抑制 reportUnusedImport。凡因兄弟模块（tools.flowdoc / flowbase / flowtask /
navigation / tool_defs / general / memory_recall / cocoder_workspace /
search_engine 等）尚未补 strict 注解、级联出 reportUnknownVariableType /
reportUnknownArgumentType 的，一律逐行 ``# pyright: ignore[...]`` 兜底——不改兄弟模块（它们
在其他并发 worktree 里单独收敛），不改变任何运行时行为。
"""

from __future__ import annotations

import asyncio  # pyright: ignore[reportUnusedImport]
import json  # pyright: ignore[reportUnusedImport]
import logging
import os
from infra.paths import logs_dir
from infra.time_policy import get_user_time_zone
import re  # pyright: ignore[reportUnusedImport]
from typing import Any, Dict, cast

logger = logging.getLogger(__name__)

# 导入工具系统
from flops_agent.tools import ROUTE_EXECUTOR
from agent.tools.tool_routing import ROUTE_RESOURCE_NODE
from agent.tools.registry import (
    register_tool,
    get_tools_for_domain,
    get_tool_handler,
    get_available_domains,
    get_tool_catalog_json,
    get_opened_package_prompts,
    TOOL_REGISTRY,
    DOMAIN_INFO,
    ToolContext,
    ToolRouter,
    dispatch_tool,
    register_unified_handler,
    get_unified_handler,
    kwargs_adapter,
)
from agent.tools.navigation import (
    set_redis_client,
    select_default_executor_for_current_session_handler,
)
from agent.tools.tool_defs import (
    RESOURCE_NODE_TOOL_CAPABILITY_REQUIREMENTS,
    LOCAL_TOOL_CAPABILITY_REQUIREMENTS,
    LOCAL_EXECUTOR_TOOLS_BY_DOMAIN,
    LOCAL_EXECUTOR_TOOLS,  # pyright: ignore[reportUnknownVariableType]
    TITLE_AGENT_TOOLS,
    RESOURCE_NODE_TOOLS,  # pyright: ignore[reportUnknownVariableType]
    RESOURCE_NODE_TOOLS_BY_DOMAIN,
    TOOL_LIST_CONVERSATIONS,  # pyright: ignore[reportUnknownVariableType]
    TOOL_REQUEST_CONVERSATION_ACCESS,
    TOOL_CONVERSATION_SUBSCRIPTION,
)

from agent.tools.general.tools import get_current_time_handler, get_moon_phase_handler, get_weather_handler, get_lunar_calendar_handler
from agent.tools.general.visualize import get_visual_handler, show_visual_handler  # pyright: ignore[reportUnknownVariableType]
from agent.tools.memory_recall import memory_recall_handler
from agent.tools.flowtask.client import (
    create_project_in_flowtask,
    get_project_from_flowtask,
    get_projects_from_flowtask,
)
from agent.tools.flowtask.layout import with_layout_impact, get_canvas_layout_handler, TOOL_GET_CANVAS_LAYOUT, preview_canvas_changes_handler, TOOL_PREVIEW_CANVAS_CHANGES, get_canvas_screenshot_handler, TOOL_GET_CANVAS_SCREENSHOT
from agent.tools.flowtask.tools import (
    TASK_TREE_EXTRA_FIELD_KEYS,
    create_task_handler,  # pyright: ignore[reportUnknownVariableType]
    delete_task_handler,
    get_task_detail_handler,
    get_tasks_handler,
    list_flowtask_projects_handler,
    move_task_handler,
    move_task_to_project_handler,
    show_task_tree_in_project_handler,
    update_task_handler,
)
from agent.tools.github.tools import (
    TOOL_GITHUB_API,
    TOOL_GITHUB_ISSUE,
    TOOL_GITHUB_PR,
    TOOL_GITHUB_RELEASE,
    TOOL_GITHUB_REPO,
    TOOL_GITHUB_SSH_KEY,
    github_api_handler,
    github_issue_handler,
    github_pr_handler,
    github_release_handler,
    github_repo_handler,
    github_ssh_key_handler,
)
from agent.tools.search_engine import (
    fetch_url_handler,
    fetch_url_rendered_handler,  # pyright: ignore[reportUnknownVariableType]
    multi_web_search_handler,
)
from agent.llm_system.auxiliary_model import (
    auxiliary_task_litellm_bundle,
    get_auxiliary_model_id as _get_auxiliary_model_id,
    get_litellm_api_key as _get_litellm_api_key,
    get_litellm_model_and_kwargs as _get_litellm_model_and_kwargs,
    get_provider_from_model as _get_provider_from_model,
)
from subsystems.resource_node_system.api import (
    ROUTE_RESOURCE_NODE_ID_HEADER,
    RESOURCE_NODE_LLM_ACCESS_LOGGER,
    router as resource_node_api_router,
    _normalize_ollama_chat_body,  # pyright: ignore[reportPrivateUsage]
    _sanitize_body_for_ollama_proxy,  # pyright: ignore[reportPrivateUsage]
)
from subsystems.resource_node_system.manager import iter_chat_completion_sse_via_resource_node, resource_node_hub
from agent.llm_system.dashscope_cache import maybe_apply_dashscope_context_cache as _maybe_apply_dashscope_context_cache
from agent.llm_system import official_subscription as _official_subscription
from agent.llm_system.model_identity import market_id_of
from agent.llm_system.reasoning_wire import extract_canonical_reasoning_text, wire_assistant_messages_for_model
from agent.llm_system.thinking_config import (
    thinking_kwargs_for_model,
    thinking_kwargs_force,
    thinking_kwargs_smart,
    supported_strengths_for_model,
    default_thinking_strength_for_model,
)
from agent.usage_system.metering import (
    ConversationUsageTracker,
    build_llm_call_meta,
    context_cache_effect_label,
    extract_context_cache_stats_from_usage,
    merge_usage_stats,
    parse_usage_from_chunk_or_response,
    reset_conversation_usage_tracker,
    set_conversation_usage_tracker,
    stream_extra_kwargs_for_usage,
)
from agent.usage_system.aggregation import accumulate_user_usage_for_request, fetch_user_usage_summary
from agent.conversation_system.compress import (
    await_context_compaction_if_past_hard_limit,
    build_context_projection_l1_for_api,
    build_llm_messages_with_context_projection,
    context_compress_enabled,
    estimate_tokens,
    expand_canonical_to_llm_messages,
    maybe_compress_and_update_conversation,
    repair_stale_context_summary,
    schedule_async_compaction_if_idle,
)
from agent.conversation_system.history_export import (
    build_admin_llm_export_how,
    build_llm_messages_with_read_pages_stripped,
    tool_calls_name_first_in_messages,
)
from agent.conversation_system.data import hybrid_store  # noqa: E402  (Redis-cache + SQLite source-of-truth for conv/msg/comp)
from agent.conversation_system.store import (
    add_conversation_to_flowtask_folder,
    add_conversation_to_flowtask_project,
    count_conversations_in_flowtask_folder,
    count_conversations_in_flowtask_project,
    create_empty_conversation,
    delete_flowtask_folder,
    list_conversation_ids_in_flowtask_folder,
    list_flowtask_folder_ids_for_project,
    list_flowtask_folders_for_project,
    load_flowtask_folder,
    parse_conversation_key,
    pop_root_meta_skill_user_injection,
    push_pending_task_event,
    pending_task_events_key,
    drain_pending_task_events,
    add_running_bg_task,
    remove_running_bg_task,
    has_running_bg_tasks,
    running_bg_task_ids_by_conversation,
    add_running_bg_task_device_index,
    remove_running_bg_task_device_index,
    get_running_bg_tasks_for_device,
    mark_executor_pending_death,
    clear_executor_pending_death,
    due_executor_pending_deaths,
    pending_send_queue_key,
    push_send_queue_item,
    list_send_queue_items,
    remove_send_queue_item,
    pop_send_queue_head,
    push_user_injection,
    drain_user_injections,
    read_message_count_only,
    remove_conversation_from_flowtask_folder,
    remove_conversation_from_flowtask_project,
    patch_conversation_root_meta,
    save_flowtask_folder,
    save_merged_conversation,
    update_root_meta_active_summary_id,
)
from agent.llm_system.cowriter_layout import apply_cowriter_layout_after_flowdoc_tool, apply_coplanner_layout_after_flowtask_tool, bucketize_cowriter_layout
from agent.tools.flowdoc.client import get_item as flowdoc_client_get_item
from agent.tools.flowdoc.paper_tools import (
    TOOL_DOC_PAPER_BAKE_HTML,
    TOOL_DOC_PAPER_CREATE_EXP_SUBDOC,
    TOOL_DOC_PAPER_CREATE_NOTE_SUBDOC,
    TOOL_DOC_PAPER_GET_SECTIONS,
    TOOL_DOC_PAPER_IMPORT_FROM_ARXIV,
    TOOL_DOC_PAPER_IMPORT_FROM_PDF_URL,
    TOOL_DOC_PAPER_READ,
    doc_paper_bake_html_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_paper_create_exp_subdoc_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_paper_create_note_subdoc_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_paper_get_sections_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_paper_import_from_arxiv_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_paper_import_from_pdf_url_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_paper_read_handler,  # pyright: ignore[reportUnknownVariableType]
)
from agent.tools.flowdoc.transcription_tools import (
    doc_transcription_create_handler,
    doc_transcription_read_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_transcription_write_handler,
    register_transcription_tools,  # pyright: ignore[reportUnknownVariableType]
)
from agent.tools.flowdoc.draft_area import (
    TOOL_DOC_GET_DRAFT_AREA,
    doc_get_draft_area_handler,
)
from agent.tools.flowdoc.tools import (
    TOOL_DOC_CREATE_FROM_MD,
    TOOL_DOC_CREATE_FOLDER,
    TOOL_DOC_DELETE,
    TOOL_DOC_ATTACH_FILE_FROM_URL,
    TOOL_DOC_CREATE_SUBDOC,
    TOOL_DOC_MANAGE_SUBDOC,
    TOOL_DOC_EDIT_AS_MD,
    TOOL_DOC_GET_TREE,  # pyright: ignore[reportUnknownVariableType]
    TOOL_DOC_MOVE,
    TOOL_DOC_PATCH_AS_MD,
    TOOL_DOC_READ,
    TOOL_DOC_SEARCH,
    TOOL_DOC_UPDATE_META,
    TOOL_DOC_WRITE_AS_MD,
    _parse_edit_spec_from_payload,  # pyright: ignore[reportPrivateUsage, reportUnknownVariableType]
    _parse_replace_all_flag,  # pyright: ignore[reportPrivateUsage]
    doc_create_from_md_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_create_folder_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_delete_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_attach_file_from_url_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_create_subdoc_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_manage_subdoc_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_edit_as_md_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_get_tree_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_move_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_patch_as_md_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_read_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_search_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_update_meta_handler,  # pyright: ignore[reportUnknownVariableType]
    doc_write_as_md_handler,  # pyright: ignore[reportUnknownVariableType]
)
from agent.tools.flowbase.tools import (
    TOOL_FB_BASE_CREATE,
    TOOL_FB_CONTENT_LIST,
    TOOL_FB_TABLE_CREATE,
    TOOL_FB_TABLE_DELETE,
    TOOL_FB_TABLE_ALTER_SCHEMA,
    TOOL_FB_ROWS_INSERT,
    TOOL_FB_ROWS_UPDATE,
    TOOL_FB_ROWS_DELETE,
    TOOL_FB_ROWS_QUERY,
    TOOL_FB_DASH_CREATE,
    TOOL_FB_DASH_READ,
    TOOL_FB_DASH_EDIT,
    TOOL_FB_DASH_DELETE,
    TOOL_FB_APP_CREATE,
    TOOL_FB_APP_READ,
    TOOL_FB_APP_EDIT,
    TOOL_FB_APP_DELETE,
    flowbase_base_create_handler,  # pyright: ignore[reportUnknownVariableType]
    flowbase_content_list_handler,  # pyright: ignore[reportUnknownVariableType]
    flowbase_table_create_handler,  # pyright: ignore[reportUnknownVariableType]
    flowbase_table_delete_handler,  # pyright: ignore[reportUnknownVariableType]
    flowbase_table_alter_schema_handler,  # pyright: ignore[reportUnknownVariableType]
    flowbase_table_rows_insert_handler,  # pyright: ignore[reportUnknownVariableType]
    flowbase_table_rows_update_handler,  # pyright: ignore[reportUnknownVariableType]
    flowbase_table_rows_delete_handler,  # pyright: ignore[reportUnknownVariableType]
    flowbase_table_rows_query_handler,  # pyright: ignore[reportUnknownVariableType]
    flowbase_dashboard_create_handler,  # pyright: ignore[reportUnknownVariableType]
    flowbase_dashboard_read_handler,  # pyright: ignore[reportUnknownVariableType]
    flowbase_dashboard_edit_handler,  # pyright: ignore[reportUnknownVariableType]
    flowbase_dashboard_delete_handler,  # pyright: ignore[reportUnknownVariableType]
    flowbase_app_create_handler,  # pyright: ignore[reportUnknownVariableType]
    flowbase_app_read_handler,  # pyright: ignore[reportUnknownVariableType]
    flowbase_app_edit_handler,  # pyright: ignore[reportUnknownVariableType]
    flowbase_app_delete_handler,  # pyright: ignore[reportUnknownVariableType]
    execute_flowbase_tool,  # pyright: ignore[reportUnknownVariableType]
)
from agent.tools.flowdoc.draft_area import (
    TOOL_DOC_GET_DRAFT_AREA,
    doc_get_draft_area_handler,
)
from agent.tools.flowdoc.tools import (
    TOOL_FEISHU_SYNC_LIST_TARGETS,
    TOOL_FEISHU_SYNC_PUSH,
    TOOL_FEISHU_SYNC_OVERVIEW,  # pyright: ignore[reportUnknownVariableType]
    sync_list_targets_handler,  # pyright: ignore[reportUnknownVariableType]
    sync_push_handler,  # pyright: ignore[reportUnknownVariableType]
    sync_overview_handler,  # pyright: ignore[reportUnknownVariableType]
    execute_sync_tool,  # pyright: ignore[reportUnknownVariableType]
)

from agent.llm_system.prompts import (
    build_chat_system_prompt_content,
    build_platform_system_body_for_memory_dedupe,
    build_runtime_context_dict,
    normalize_client_context_payload,
)
from agent.identity_system.storage import (
    get_agentf_text,
    set_agentf_text,
    get_soul_text_for_agent,
    get_agent_profile,
    set_agent_profile,
    ensure_agent_soul_file_exists,
    ensure_user_has_at_least_one_agentf_soul,
    is_valid_bound_agent_id,
    list_agentf_soul_agent_ids,
    set_user_agentf_id_order,
    normalize_agentf_file_param,
    max_chars_for_path,
    resolve_conversation_bound_agent_id,
    get_agent_memory_system_section_text,
)
from agent.identity_system.field_templates import build_agent_field_templates_payload
from agent.memory_system.steward import (
    append_memstew_log,
    resolve_memory_steward_requested_phases_sync,
    run_memory_steward_after_turn_sync,
)
try:
    from agent.llm_system.proxy_config import (
        get_proxy_url as get_llm_proxy_url,
        llm_proxy_env_for_model,  # pyright: ignore[reportAssignmentType] —— try/except 双分支同名兜底类，两者结构等价但类型上不同源，无 proxy_config 时走下方 no-op 兜底（同款见 conversation_system/flops_runner.py）
    )
except Exception:
    get_llm_proxy_url = lambda: None  # 无 proxy_config 时主对话不走代理

    class llm_proxy_env_for_model:  # type: ignore[no-redef]
        """proxy_config 不可用时的 no-op 兜底。"""
        def __init__(self, _model_id: str): ...
        def __enter__(self): return self
        def __exit__(self, *_a: Any) -> None: return None

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)

# ── 临时硬计时探针专用文件日志（GET /conversations 拆解；用完即删，勿 commit）──
_gettime_probe_logger = logging.getLogger("flops.gettime_probe")
try:
    if not _gettime_probe_logger.handlers:
        _gp_h = logging.FileHandler(str(logs_dir() / "gettime_probe.log"), encoding="utf-8")
        _gp_h.setFormatter(logging.Formatter("%(asctime)s pid=%(process)d %(message)s", datefmt="%H:%M:%S"))
        _gettime_probe_logger.addHandler(_gp_h)
        _gettime_probe_logger.setLevel(logging.INFO)
        _gettime_probe_logger.propagate = False
except Exception:
    pass


# ---------------------------------------------------------------------------
# 卡死诊断探针：收到 SIGUSR1 时把"所有线程"的 Python 栈 dump 到日志。
# 用途：事件循环被同步 CPU 任务/死循环钉满 100% CPU 时（症状=nginx connect()
# failed 111 + worker 进程 R 状态满核），执行 `kill -USR1 <worker_pid>` 即可
# 抓到当时究竟卡在哪个函数。零运行开销（仅注册一个信号处理器，平时不采样）。
# dump 同时写持久文件 logs/stall_traceback.log（追加，避免 screen 回滚缓冲丢栈）。
# worker_pid 用监听 9994 的那个 python（uvicorn --reload 下是子进程），
# 可 `ss -ltnp | grep 9994` 或 `pgrep -af 'port 9994'` 找。
try:
    import faulthandler as _faulthandler
    import signal as _signal_for_dump

    _STALL_DUMP_PATH = str(logs_dir() / "stall_traceback.log")
    try:
        os.makedirs(os.path.dirname(_STALL_DUMP_PATH), exist_ok=True)
        # 进程生命周期内常开的追加句柄；faulthandler 每次收到信号往这里写一份全线程栈
        _stall_dump_fp = open(_STALL_DUMP_PATH, "a", buffering=1)
        _faulthandler.register(_signal_for_dump.SIGUSR1, file=_stall_dump_fp, all_threads=True)
    except Exception:
        # 文件不可写时退化为只往 stderr（screen）dump，至少不让注册失败
        _faulthandler.register(_signal_for_dump.SIGUSR1, all_threads=True)
    logger.info("faulthandler SIGUSR1 栈转储已注册（卡死时 kill -USR1 <worker_pid> 抓栈 → %s）", _STALL_DUMP_PATH)
except Exception as _fh_err:  # 任何环境不支持都不影响主流程
    logger.warning("faulthandler SIGUSR1 注册失败（不影响服务）: %s", _fh_err)


# ── Late-bound (set by server.py) ──
redis_client_user = None
read_image_handler = None
get_lunar_calendar_handler = None
memory_recall_handler = None


def _tool_time_zone(ctx: ToolContext) -> str:
    """Resolve the caller's persisted preference without process-global state."""
    return get_user_time_zone(redis_client_user, ctx.user_id)


async def _u_get_current_time(_arguments: Dict[str, Any], ctx: ToolContext) -> Any:
    return await get_current_time_handler(time_zone=_tool_time_zone(ctx))


async def _u_get_moon_phase(arguments: Dict[str, Any], ctx: ToolContext) -> Any:
    safe_arguments = dict(arguments)
    safe_arguments.pop("time_zone", None)
    return await get_moon_phase_handler(
        **safe_arguments, time_zone=_tool_time_zone(ctx)
    )


async def _u_get_weather(arguments: Dict[str, Any], ctx: ToolContext) -> Any:
    safe_arguments = dict(arguments)
    safe_arguments.pop("time_zone", None)
    return await get_weather_handler(
        **safe_arguments, time_zone=_tool_time_zone(ctx)
    )


# ── 工具 schema 常量：随各自 handler 模块，这里仅 import + register ──
from agent.tools.navigation import (
    TOOL_OPEN_TOOL_PACKAGES,
    TOOL_CLOSE_TOOL_PACKAGES,
    TOOL_SELECT_DEFAULT_EXECUTOR_FOR_CURRENT_SESSION,
    TOOL_READ_IMAGE,
    TOOL_ASK_USER_QUESTION,
)
from flops_agent import register_ask_user_question
from agent.tools.memory_recall import TOOL_MEMORY_RECALL  # pyright: ignore[reportUnknownVariableType]
from agent.tools.cocoder_workspace import register_cocoder_workspace_tools  # pyright: ignore[reportUnknownVariableType]
from agent.tools.general.visualize import GET_VISUAL_TOOL, SHOW_VISUAL_TOOL
from agent.tools.general.tools import (
    TOOL_GET_CURRENT_TIME,  # pyright: ignore[reportUnknownVariableType]
    TOOL_GET_MOON_PHASE,
    TOOL_GET_WEATHER,  # pyright: ignore[reportUnknownVariableType]
    TOOL_GET_LUNAR_CALENDAR,  # pyright: ignore[reportUnknownVariableType]
)
from agent.tools.flowtask.tools import (
    TOOL_GET_TASKS,  # pyright: ignore[reportUnknownVariableType]
    TOOL_GET_TASK_DETAIL,  # pyright: ignore[reportUnknownVariableType]
    TOOL_LIST_FLOWTASK_PROJECTS,  # pyright: ignore[reportUnknownVariableType]
    TOOL_SHOW_TASK_TREE_IN_PROJECT,
    TOOL_CREATE_TASK,
    TOOL_UPDATE_TASK,
    TOOL_MOVE_TASK,
    TOOL_MOVE_TASK_TO_PROJECT,
    TOOL_DELETE_TASK,
)
from agent.tools.search_engine import (
    TOOL_SEARCH_ENGINE,
    TOOL_FETCH_URL,
    TOOL_FETCH_URL_RENDERED,
)



# 再导出面：以上大段 import 里，只有少量名字会在本文件内被直接用到（见 init_tool_registry()
# 里的 register_tool(...) 调用）；其余是历史留存的再导出面，供 `from tools import X` 的调用方
# 使用。用 __all__ 显式声明，而不是逐个名字加 reportUnusedImport 抑制注释。
__all__ = [
    "get_tools_for_domain",
    "get_tool_handler",
    "get_available_domains",
    "get_tool_catalog_json",
    "get_opened_package_prompts",
    "TOOL_REGISTRY",
    "DOMAIN_INFO",
    "ToolContext",
    "ToolRouter",
    "dispatch_tool",
    "get_unified_handler",
    "kwargs_adapter",
    "set_redis_client",
    "TITLE_AGENT_TOOLS",
    "create_project_in_flowtask",
    "get_project_from_flowtask",
    "get_projects_from_flowtask",
    "TASK_TREE_EXTRA_FIELD_KEYS",
    "auxiliary_task_litellm_bundle",
    "_get_auxiliary_model_id",
    "_get_litellm_api_key",
    "_get_litellm_model_and_kwargs",
    "_get_provider_from_model",
    "ROUTE_RESOURCE_NODE_ID_HEADER",
    "RESOURCE_NODE_LLM_ACCESS_LOGGER",
    "resource_node_api_router",
    "_normalize_ollama_chat_body",
    "_sanitize_body_for_ollama_proxy",
    "iter_chat_completion_sse_via_resource_node",
    "resource_node_hub",
    "_maybe_apply_dashscope_context_cache",
    "_official_subscription",
    "market_id_of",
    "extract_canonical_reasoning_text",
    "wire_assistant_messages_for_model",
    "thinking_kwargs_for_model",
    "thinking_kwargs_force",
    "thinking_kwargs_smart",
    "supported_strengths_for_model",
    "default_thinking_strength_for_model",
    "ConversationUsageTracker",
    "build_llm_call_meta",
    "context_cache_effect_label",
    "extract_context_cache_stats_from_usage",
    "merge_usage_stats",
    "parse_usage_from_chunk_or_response",
    "reset_conversation_usage_tracker",
    "set_conversation_usage_tracker",
    "stream_extra_kwargs_for_usage",
    "accumulate_user_usage_for_request",
    "fetch_user_usage_summary",
    "await_context_compaction_if_past_hard_limit",
    "build_context_projection_l1_for_api",
    "build_llm_messages_with_context_projection",
    "context_compress_enabled",
    "estimate_tokens",
    "expand_canonical_to_llm_messages",
    "maybe_compress_and_update_conversation",
    "repair_stale_context_summary",
    "schedule_async_compaction_if_idle",
    "build_admin_llm_export_how",
    "build_llm_messages_with_read_pages_stripped",
    "tool_calls_name_first_in_messages",
    "hybrid_store",
    "add_conversation_to_flowtask_folder",
    "add_conversation_to_flowtask_project",
    "count_conversations_in_flowtask_folder",
    "count_conversations_in_flowtask_project",
    "create_empty_conversation",
    "delete_flowtask_folder",
    "list_conversation_ids_in_flowtask_folder",
    "list_flowtask_folder_ids_for_project",
    "list_flowtask_folders_for_project",
    "load_flowtask_folder",
    "parse_conversation_key",
    "pop_root_meta_skill_user_injection",
    "push_pending_task_event",
    "pending_task_events_key",
    "drain_pending_task_events",
    "add_running_bg_task",
    "remove_running_bg_task",
    "has_running_bg_tasks",
    "running_bg_task_ids_by_conversation",
    "add_running_bg_task_device_index",
    "remove_running_bg_task_device_index",
    "get_running_bg_tasks_for_device",
    "mark_executor_pending_death",
    "clear_executor_pending_death",
    "due_executor_pending_deaths",
    "pending_send_queue_key",
    "push_send_queue_item",
    "list_send_queue_items",
    "remove_send_queue_item",
    "pop_send_queue_head",
    "push_user_injection",
    "drain_user_injections",
    "read_message_count_only",
    "remove_conversation_from_flowtask_folder",
    "remove_conversation_from_flowtask_project",
    "patch_conversation_root_meta",
    "save_flowtask_folder",
    "save_merged_conversation",
    "update_root_meta_active_summary_id",
    "apply_cowriter_layout_after_flowdoc_tool",
    "apply_coplanner_layout_after_flowtask_tool",
    "bucketize_cowriter_layout",
    "flowdoc_client_get_item",
    "doc_transcription_read_handler",
    "doc_transcription_create_handler",
    "doc_transcription_write_handler",
    "_parse_edit_spec_from_payload",
    "_parse_replace_all_flag",
    "execute_flowbase_tool",
    "execute_sync_tool",
    "build_chat_system_prompt_content",
    "build_platform_system_body_for_memory_dedupe",
    "build_runtime_context_dict",
    "normalize_client_context_payload",
    "get_agentf_text",
    "set_agentf_text",
    "get_soul_text_for_agent",
    "get_agent_profile",
    "set_agent_profile",
    "ensure_agent_soul_file_exists",
    "ensure_user_has_at_least_one_agentf_soul",
    "is_valid_bound_agent_id",
    "list_agentf_soul_agent_ids",
    "set_user_agentf_id_order",
    "normalize_agentf_file_param",
    "max_chars_for_path",
    "resolve_conversation_bound_agent_id",
    "get_agent_memory_system_section_text",
    "build_agent_field_templates_payload",
    "append_memstew_log",
    "resolve_memory_steward_requested_phases_sync",
    "run_memory_steward_after_turn_sync",
    "get_llm_proxy_url",
    "llm_proxy_env_for_model",
    "init_tool_registry",
]


def init_tool_registry():
    """初始化工具注册表，注册所有工具"""

    # 工具包元数据（DOMAIN_INFO / PACKAGE_SYSTEM_PROMPTS）不再集中：从各工具包自持的
    # PACKAGES 发现汇总后注入 kernel 注册表（详见 tools.packages）。
    from agent.tools.packages import load_domain_info
    from flops_agent.tools import DEFAULT_REGISTRY, DOMAIN_INFO, PACKAGE_SYSTEM_PROMPTS
    _domain_info, _system_prompts = load_domain_info()
    DOMAIN_INFO.update(_domain_info)
    PACKAGE_SYSTEM_PROMPTS.update(_system_prompts)

    # 执行端基础工具包（/tools/on_executor + basic 的九个基础工具）由框架登记路由与能力标签；
    # 包文案已在上面按产品 meta 登记，Flops 专属的工具 schema 文案经 tool_definitions 注入，
    # 产品自己的执行端工具在下面按同一路径追加。
    from agent.tools.on_executor.basic_tools import FLOPS_ON_EXECUTOR_BASIC_TOOL_DEFINITIONS
    from flops_agent.tools import register_on_executor_package
    register_on_executor_package(
        DEFAULT_REGISTRY,
        tool_definitions=FLOPS_ON_EXECUTOR_BASIC_TOOL_DEFINITIONS,
    )

    # 设置 Redis 客户端（用于导航工具）
    # 注意：这里先设置 None，在 redis_client_user 初始化后再设置
    # 实际设置在 redis_client_user 初始化后调用 set_redis_client(redis_client_user)

    # 注册导航工具（/tools 路径）：打开/关闭工具包；包列表已在 system 的「全部可用工具包」中提供，不再提供 list_tool_packages
    # 新系统：打开/关闭工具包（可并列、累加）
    # 开关包是框架自带的导航工具（会话状态 + 落盘都在框架）；这里只传产品文案。
    from flops_agent import register_package_navigation
    register_package_navigation(
        open_definition=TOOL_OPEN_TOOL_PACKAGES,
        close_definition=TOOL_CLOSE_TOOL_PACKAGES,
    )
    register_tool("/tools", "select_default_executor_for_current_session", TOOL_SELECT_DEFAULT_EXECUTOR_FOR_CURRENT_SESSION, select_default_executor_for_current_session_handler)
    register_tool("/tools", "memory_recall", TOOL_MEMORY_RECALL, memory_recall_handler)  # pyright: ignore[reportUnknownArgumentType]

    # cocoder_workspace_state：纯服务端只读——读会话根 meta 的 cowriter_layout.cocoder 桶，
    # 告诉 agent 用户此刻在 Cocoder 里开着哪些根目录/文件/终端/Git tab。根级常驻（同 memory_recall）：
    # 它回答的是「当前对话此刻的状态」，不该先要求 open_tool_packages。
    # 无参数 → 走自带的 _uhandler（从 ctx 取 user_id/conversation_id），不经 kwargs_adapter。
    register_cocoder_workspace_tools(register_tool, register_unified_handler)

    # read_image：仅当主模型不支持视觉时才会出现在工具列表（见 build_available_tools_for_chat 反向过滤）。
    # 让非视觉模型也能通过视觉模型「代看」图片。url 从消息中图片占位文案里原样复制。
    register_tool("/tools", "read_image", TOOL_READ_IMAGE, read_image_handler)
    # ask_user_question 是框架自带的「问用户」工具（返回 InteractionRequest → 框架挂起本轮）；
    # 产品只换文案（更详尽的调用指引）。
    register_ask_user_question(tool_def=TOOL_ASK_USER_QUESTION)

    # show_visual：根级常驻的纯展示工具——把 SVG/HTML 渲染成对话里的可视化卡片（不执行外部任务、
    # 不改状态、不进敏感确认）。交互回注由前端卡片 + 宿主监听完成，后端只做参数校验与透传。
    register_tool("/tools", "show_visual", SHOW_VISUAL_TOOL, show_visual_handler)  # pyright: ignore[reportUnknownArgumentType]

    # get_visual：show_visual 的配套读取工具，同样根级常驻。
    # 必须常驻而不是放进某个包——图卡的源码在发模型的投影里被剥掉了（visual_widget_wire），
    # 若还要求先 open_tool_packages 才能读回源码，"改一张画过的图"这条路就断了。
    register_tool("/tools", "get_visual", GET_VISUAL_TOOL, get_visual_handler)  # pyright: ignore[reportUnknownArgumentType]

    # 注册通用工具（/tools/general 路径）
    register_tool("/tools/general", "get_current_time", TOOL_GET_CURRENT_TIME, get_current_time_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_unified_handler("/tools/general", "get_current_time", _u_get_current_time)
    register_tool("/tools/astro", "get_moon_phase", TOOL_GET_MOON_PHASE, get_moon_phase_handler)
    register_unified_handler("/tools/astro", "get_moon_phase", _u_get_moon_phase)
    
    # 新系统：不再注册 exit_tool_package / enter_tool_package
    
    # 注册 Planning 工具包（路径 /tools/planning）
    register_tool("/tools/planning", "get_tasks", TOOL_GET_TASKS, get_tasks_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/planning", "get_task_detail", TOOL_GET_TASK_DETAIL, get_task_detail_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/planning", "list_flowtask_projects", TOOL_LIST_FLOWTASK_PROJECTS, list_flowtask_projects_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/planning", "show_task_tree_in_project", TOOL_SHOW_TASK_TREE_IN_PROJECT, show_task_tree_in_project_handler)

    register_tool("/tools/planning", "get_canvas_layout", TOOL_GET_CANVAS_LAYOUT, get_canvas_layout_handler)

    register_tool("/tools/planning", "preview_canvas_changes", TOOL_PREVIEW_CANVAS_CHANGES, preview_canvas_changes_handler)

    register_tool("/tools/planning", "get_canvas_screenshot", TOOL_GET_CANVAS_SCREENSHOT, get_canvas_screenshot_handler)

    # FlowTask 写工具 — 创建任务
    register_tool("/tools/planning", "create_task", TOOL_CREATE_TASK, with_layout_impact(create_task_handler))  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/planning", "update_task", TOOL_UPDATE_TASK, with_layout_impact(update_task_handler))
    register_tool("/tools/planning", "move_task", TOOL_MOVE_TASK, with_layout_impact(move_task_handler))
    register_tool("/tools/planning", "move_task_to_project", TOOL_MOVE_TASK_TO_PROJECT, with_layout_impact(move_task_to_project_handler))
    register_tool("/tools/planning", "delete_task", TOOL_DELETE_TASK, with_layout_impact(delete_task_handler))

    # 天气查询：覆盖 Open-Meteo 能力（当前、历史、预报；按日/按小时；可指定变量）
    register_tool("/tools/general", "get_weather", TOOL_GET_WEATHER, get_weather_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_unified_handler("/tools/general", "get_weather", _u_get_weather)

    # 农历（阴历）日历：公历与农历互转、某年春节/端午/中秋等公历日期（需 pip install zhdate）
    register_tool("/tools/general", "get_lunar_calendar", TOOL_GET_LUNAR_CALENDAR, get_lunar_calendar_handler)  # pyright: ignore[reportUnknownArgumentType]

    # 搜索引擎：可传一条或多条搜索句，并行搜索后合并去重；数量由「每条 query 要的结果数」控制，默认 10
    register_tool("/tools/web_search", "search_engine", TOOL_SEARCH_ENGINE, multi_web_search_handler)

    # 渲染读页：永远经无头浏览器取正文；summarize=false 出原文、true 出概括模型的摘要要点
    register_tool("/tools/web_search", "fetch_url_rendered", TOOL_FETCH_URL_RENDERED, fetch_url_rendered_handler)  # pyright: ignore[reportUnknownArgumentType]
    # 裸 HTTP 原语：原始文本 / JSON / 状态码；image/* 降采样转存后直接进视觉通道
    register_tool("/tools/web_search", "fetch_url", TOOL_FETCH_URL, fetch_url_handler)

    # FlowDoc 文档工具包
    register_tool("/tools/flowdoc", "doc_get_tree", TOOL_DOC_GET_TREE, doc_get_tree_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc", "doc_get_draft_area", TOOL_DOC_GET_DRAFT_AREA, doc_get_draft_area_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc", "doc_create_from_md", TOOL_DOC_CREATE_FROM_MD, doc_create_from_md_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc", "doc_create_folder", TOOL_DOC_CREATE_FOLDER, doc_create_folder_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc", "doc_delete", TOOL_DOC_DELETE, doc_delete_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc", "doc_move", TOOL_DOC_MOVE, doc_move_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc", "doc_update_meta", TOOL_DOC_UPDATE_META, doc_update_meta_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc", "doc_read", TOOL_DOC_READ, doc_read_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc", "doc_search", TOOL_DOC_SEARCH, doc_search_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc", "doc_write_as_md", TOOL_DOC_WRITE_AS_MD, doc_write_as_md_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc", "doc_edit_as_md", TOOL_DOC_EDIT_AS_MD, doc_edit_as_md_handler)  # pyright: ignore[reportUnknownArgumentType]
    # doc_patch_as_md 暂时下线给 agent 用：批量替换走的 full-markdown import 路径曾出现「server
    # 返回 success + affected_block_ids: [] 但 yjs 状态未持久化」的静默失败，
    # 已修前端 snapshot 同步落库；待回归稳定后再恢复注册。
    # register_tool("/tools/flowdoc", "doc_patch_as_md", TOOL_DOC_PATCH_AS_MD, doc_patch_as_md_handler)
    _ = TOOL_DOC_PATCH_AS_MD, doc_patch_as_md_handler  # 保留导入以便快速回插  # pyright: ignore[reportUnknownVariableType]
    register_tool("/tools/flowdoc", "doc_attach_file_from_url", TOOL_DOC_ATTACH_FILE_FROM_URL, doc_attach_file_from_url_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/paper", "doc_paper_get_sections", TOOL_DOC_PAPER_GET_SECTIONS, doc_paper_get_sections_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/paper", "doc_paper_read", TOOL_DOC_PAPER_READ, doc_paper_read_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/paper", "doc_paper_bake_html", TOOL_DOC_PAPER_BAKE_HTML, doc_paper_bake_html_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/paper", "doc_paper_import_from_pdf_url", TOOL_DOC_PAPER_IMPORT_FROM_PDF_URL, doc_paper_import_from_pdf_url_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/paper", "doc_paper_import_from_arxiv", TOOL_DOC_PAPER_IMPORT_FROM_ARXIV, doc_paper_import_from_arxiv_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc", "doc_create_subdoc", TOOL_DOC_CREATE_SUBDOC, doc_create_subdoc_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc", "doc_manage_subdoc", TOOL_DOC_MANAGE_SUBDOC, doc_manage_subdoc_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/paper", "doc_paper_create_note_subdoc", TOOL_DOC_PAPER_CREATE_NOTE_SUBDOC, doc_paper_create_note_subdoc_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/paper", "doc_paper_create_exp_subdoc", TOOL_DOC_PAPER_CREATE_EXP_SUBDOC, doc_paper_create_exp_subdoc_handler)  # pyright: ignore[reportUnknownArgumentType]
    # 会议记录 / 转写（后端在 flowdoc-server，经 HTTP /api/transcription/agent/read 访问）
    register_transcription_tools(register_tool)

    # FlowBase 结构化数据工具包（后端在 flowdoc-server，经 HTTP /api/base/* 访问，
    # 见 tools/flowbase/client.py）。命名 flowbase_<entity>_<verb>：base / table / table_rows / dashboard
    # + 两个发现工具（动词刻意不同）：search=跨库按属性找 / content_list=单库列所有
    register_tool("/tools/flowdoc/base", "flowbase_base_create", TOOL_FB_BASE_CREATE, flowbase_base_create_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/base", "flowbase_content_list", TOOL_FB_CONTENT_LIST, flowbase_content_list_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/base", "flowbase_table_create", TOOL_FB_TABLE_CREATE, flowbase_table_create_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/base", "flowbase_table_delete", TOOL_FB_TABLE_DELETE, flowbase_table_delete_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/base", "flowbase_table_alter_schema", TOOL_FB_TABLE_ALTER_SCHEMA, flowbase_table_alter_schema_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/base", "flowbase_table_rows_insert", TOOL_FB_ROWS_INSERT, flowbase_table_rows_insert_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/base", "flowbase_table_rows_update", TOOL_FB_ROWS_UPDATE, flowbase_table_rows_update_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/base", "flowbase_table_rows_delete", TOOL_FB_ROWS_DELETE, flowbase_table_rows_delete_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/base", "flowbase_table_rows_query", TOOL_FB_ROWS_QUERY, flowbase_table_rows_query_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/base", "flowbase_dashboard_create", TOOL_FB_DASH_CREATE, flowbase_dashboard_create_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/base", "flowbase_dashboard_read", TOOL_FB_DASH_READ, flowbase_dashboard_read_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/base", "flowbase_dashboard_edit", TOOL_FB_DASH_EDIT, flowbase_dashboard_edit_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/base", "flowbase_dashboard_delete", TOOL_FB_DASH_DELETE, flowbase_dashboard_delete_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/base", "flowbase_app_create", TOOL_FB_APP_CREATE, flowbase_app_create_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/base", "flowbase_app_read", TOOL_FB_APP_READ, flowbase_app_read_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/base", "flowbase_app_edit", TOOL_FB_APP_EDIT, flowbase_app_edit_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/base", "flowbase_app_delete", TOOL_FB_APP_DELETE, flowbase_app_delete_handler)  # pyright: ignore[reportUnknownArgumentType]

    # 飞书同步工具包
    register_tool("/tools/flowdoc/sync", "sync_list_targets", TOOL_FEISHU_SYNC_LIST_TARGETS, sync_list_targets_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/sync", "sync_push", TOOL_FEISHU_SYNC_PUSH, sync_push_handler)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/flowdoc/sync", "sync_overview", TOOL_FEISHU_SYNC_OVERVIEW, sync_overview_handler)  # pyright: ignore[reportUnknownArgumentType]

    # GitHub 直连工具包（/tools/github）。schema + 原始 handler 在此注册；
    # 注入 per-user token 的统一 _u_github_* 适配器在根 server.py（register_unified_handler）。
    register_tool("/tools/github", "github_repo", TOOL_GITHUB_REPO, github_repo_handler)
    register_tool("/tools/github", "github_issue", TOOL_GITHUB_ISSUE, github_issue_handler)
    register_tool("/tools/github", "github_pr", TOOL_GITHUB_PR, github_pr_handler)
    register_tool("/tools/github", "github_ssh_key", TOOL_GITHUB_SSH_KEY, github_ssh_key_handler)
    register_tool("/tools/github", "github_release", TOOL_GITHUB_RELEASE, github_release_handler)
    register_tool("/tools/github", "github_api", TOOL_GITHUB_API, github_api_handler)

    # 执行端工具包：本地工具按包注册（route=executor：分流归框架，dispatch 按标注投递执行端），
    # agent 打开包且执行端在线时才会加入 available_tools
    for _domain_path, _tool_names in LOCAL_EXECUTOR_TOOLS_BY_DOMAIN.items():
        for _tname in _tool_names:
            _tdef = next((t for t in LOCAL_EXECUTOR_TOOLS if cast(Dict[str, Any], t.get("function") or {}).get("name") == _tname), None)
            if _tdef:
                register_tool(_domain_path, _tname, _tdef, None, route=ROUTE_EXECUTOR)

    # 跨对话访问工具（挂 /tools/subagent 域，纯服务端 → 走统一 _uhandler，非 executor 路由）。
    # handler 在 server.py 的 _u_list_conversations / _u_request_conversation_access（register_unified_handler）。
    register_tool("/tools/subagent", "list_conversations", TOOL_LIST_CONVERSATIONS, None)  # pyright: ignore[reportUnknownArgumentType]
    register_tool("/tools/subagent", "request_conversation_access", TOOL_REQUEST_CONVERSATION_ACCESS, None)
    register_tool("/tools/subagent", "conversation_subscription", TOOL_CONVERSATION_SUBSCRIPTION, None)

    # 资源节点工具包（Phase 1：微信）：虚拟包，工具由资源节点经 INVOKE 执行，服务端无 handler。
    # 打开包 + 用户有在线且具备 resource.wechat 能力的节点时才加入 available_tools（见 chat_toolset）。
    for _domain_path, _tool_names in RESOURCE_NODE_TOOLS_BY_DOMAIN.items():
        for _tname in _tool_names:
            _tdef = next((t for t in RESOURCE_NODE_TOOLS if cast(Dict[str, Any], t.get("function") or {}).get("name") == _tname), None)
            if _tdef:
                register_tool(_domain_path, _tname, _tdef, None, route=ROUTE_RESOURCE_NODE)

    # 技能包：三个在执行端上跑的标 route=executor（安装 / 调用本地技能、把本地技能转全局要读执行端文件），
    # 其余纯服务端。transfer_skill_to_global 此前只在包简介里提到、从未登记（只有工具测试页按名字硬路由
    # 能碰到），随分流归框架一并登记。
    for _tname, _route in (
        ("install_skill_on_executor", ROUTE_EXECUTOR),
        ("invoke_skill_on_executor", ROUTE_EXECUTOR),
        ("transfer_skill_to_global", ROUTE_EXECUTOR),
        ("list_workspace_skills_on_executor", None),
        ("search_skills_on_registry", None),
        ("list_hot_skills_on_registry", None),
        ("get_skill_detail_from_registry", None),
        # 云端全局技能工具（纯服务端）：历史上在 execute_tool preamble 里硬编码分发，
        # 现正式注册进注册表（走统一 _uhandler 分发）。schema 同样取自 LOCAL_EXECUTOR_TOOLS。
        ("invoke_skill", None),
        ("list_global_skills", None),
        ("install_global_skill", None),
    ):
        _tdef = next((t for t in LOCAL_EXECUTOR_TOOLS if cast(Dict[str, Any], t.get("function") or {}).get("name") == _tname), None)
        if _tdef:
            register_tool("/tools/skills", _tname, _tdef, None, route=_route)

    # 新系统：不再注册 exit_tool_package / enter_tool_package

    # ── 能力标签：给框架的可见推导（Runner.visible_tools）用。包级按路径前缀，工具级按能力表。──
    # 标签语义由产品定（见 FlopsRunner.available_capabilities）：
    #   executor:online / executor:known（在线或曾注册过设备）/ resource_node:online / model:vision
    #   + 执行端与资源节点的能力位原样并入（executor.files.read …、resource.wechat …）。
    from flops_agent.tools import DEFAULT_REGISTRY as _reg
    for _path in list(_reg.packages):
        if _path.startswith("/tools/on_executor"):
            _reg.package_requires[_path] = ["executor:online"]
        elif _path.startswith("/tools/on_resource_node"):
            _reg.package_requires[_path] = ["resource_node:online"]
        elif _path == "/tools/skills":
            _reg.package_requires[_path] = ["executor:known"]
    for _path, _defs in _reg.tools.items():
        for _name in list(_defs):
            if _path.startswith("/tools/on_executor") or _path == "/tools/skills":
                _req = LOCAL_TOOL_CAPABILITY_REQUIREMENTS.get(_name) or []
                if _req:
                    _reg.annotate_tool(_path, _name, requires=list(_req))
            elif _path.startswith("/tools/on_resource_node"):
                _req = RESOURCE_NODE_TOOL_CAPABILITY_REQUIREMENTS.get(_name) or []
                if _req:
                    _reg.annotate_tool(_path, _name, requires=list(_req))
    # read_image 是根级常驻工具，但视觉模型自己能看图 —— 对它多余。
    if "read_image" in _reg.tools.get("/tools", {}):
        _reg.annotate_tool("/tools", "read_image", hidden_when=["model:vision"])
