"""工具包入口 — ``init_tool_registry()`` 从 server.py 迁出。

Late-bound: ``redis_client_user`` 由 server.py 在 import 后设置。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re

logger = logging.getLogger(__name__)

# 导入工具系统
from tool_system.registry import (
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
from tool_system.navigation import (
    set_redis_client,
    open_tool_packages_handler,
    close_tool_packages_handler,
    select_default_executor_for_current_session_handler,
)
from tool_system.tool_defs import LOCAL_EXECUTOR_TOOLS_BY_DOMAIN, LOCAL_EXECUTOR_TOOLS, TITLE_AGENT_TOOLS

from tools.general.tools import get_current_time_handler, get_moon_phase_handler, get_weather_handler, get_lunar_calendar_handler
from tools.memory_recall import memory_recall_handler
from tools.flowtask.client import (
    create_project_in_flowtask,
    get_project_from_flowtask,
    get_projects_from_flowtask,
)
from tools.flowtask.tools import (
    TASK_TREE_EXTRA_FIELD_KEYS,
    create_task_handler,
    delete_task_handler,
    get_tasks_handler,
    list_flowtask_projects_handler,
    move_task_to_project_handler,
    show_task_tree_in_project_handler,
    update_task_handler,
)
from tools.search_engine import (
    read_page_raw_handler,
    read_page_subagent_handler,
    multi_web_search_handler,
)
from llm_system.auxiliary_model import (
    auxiliary_task_litellm_bundle,
    get_auxiliary_model_id as _get_auxiliary_model_id,
    get_litellm_api_key as _get_litellm_api_key,
    get_litellm_model_and_kwargs as _get_litellm_model_and_kwargs,
    get_provider_from_model as _get_provider_from_model,
)
from resource_node_system.api import (
    ROUTE_RESOURCE_NODE_ID_HEADER,
    RESOURCE_NODE_LLM_ACCESS_LOGGER,
    router as resource_node_api_router,
    _normalize_ollama_chat_body,
    _sanitize_body_for_ollama_proxy,
)
from resource_node_system.manager import iter_chat_completion_sse_via_resource_node, resource_node_hub
from llm_system.dashscope_cache import maybe_apply_dashscope_context_cache as _maybe_apply_dashscope_context_cache
from llm_system import official_subscription as _official_subscription
from llm_system.model_identity import market_id_of
from llm_system.reasoning_wire import extract_canonical_reasoning_text, wire_assistant_messages_for_model
from llm_system.thinking_config import (
    thinking_kwargs_for_model,
    thinking_kwargs_force,
    thinking_kwargs_smart,
    supported_strengths_for_model,
    default_thinking_strength_for_model,
)
from usage_system.metering import (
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
from usage_system.aggregation import accumulate_user_usage_for_request, fetch_user_usage_summary
from conversation_system.compress import (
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
from conversation_system.history_export import (
    build_admin_llm_export_how,
    build_llm_messages_with_read_pages_stripped,
    tool_calls_name_first_in_messages,
)
from database import hybrid_store  # noqa: E402  (Redis-cache + SQLite source-of-truth for conv/msg/comp)
from conversation_system.store import (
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
from llm_system.cowriter_layout import apply_cowriter_layout_after_flowdoc_tool, apply_coplanner_layout_after_flowtask_tool, bucketize_cowriter_layout
from tools.flowdoc.client import get_item as flowdoc_client_get_item
from tools.flowdoc.paper_tools import (
    TOOL_DOC_PAPER_BAKE_HTML,
    TOOL_DOC_PAPER_CREATE_EXP_SUBDOC,
    TOOL_DOC_PAPER_CREATE_NOTE_SUBDOC,
    TOOL_DOC_PAPER_GET_SECTIONS,
    TOOL_DOC_PAPER_IMPORT_FROM_ARXIV,
    TOOL_DOC_PAPER_IMPORT_FROM_PDF_URL,
    TOOL_DOC_PAPER_READ,
    doc_paper_bake_html_handler,
    doc_paper_create_exp_subdoc_handler,
    doc_paper_create_note_subdoc_handler,
    doc_paper_get_sections_handler,
    doc_paper_import_from_arxiv_handler,
    doc_paper_import_from_pdf_url_handler,
    doc_paper_read_handler,
)
from tools.flowdoc.transcription_tools import (
    doc_transcription_read_handler,
    register_transcription_tools,
)
from tools.flowdoc.tools import (
    TOOL_DOC_CREATE_FROM_MD,
    TOOL_DOC_CREATE_FOLDER,
    TOOL_DOC_DELETE,
    TOOL_DOC_ATTACH_FILE_FROM_URL,
    TOOL_DOC_CREATE_SUBDOC,
    TOOL_DOC_MANAGE_SUBDOC,
    TOOL_DOC_EDIT_AS_MD,
    TOOL_DOC_GET_TREE,
    TOOL_DOC_MOVE,
    TOOL_DOC_PATCH_AS_MD,
    TOOL_DOC_READ,
    TOOL_DOC_UPDATE_META,
    TOOL_DOC_WRITE_AS_MD,
    _parse_edit_spec_from_payload,
    _parse_replace_all_flag,
    doc_create_from_md_handler,
    doc_create_folder_handler,
    doc_delete_handler,
    doc_attach_file_from_url_handler,
    doc_create_subdoc_handler,
    doc_manage_subdoc_handler,
    doc_edit_as_md_handler,
    doc_get_tree_handler,
    doc_move_handler,
    doc_patch_as_md_handler,
    doc_read_handler,
    doc_update_meta_handler,
    doc_write_as_md_handler,
)
from tools.flowbase.tools import (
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
    flowbase_base_create_handler,
    flowbase_content_list_handler,
    flowbase_table_create_handler,
    flowbase_table_delete_handler,
    flowbase_table_alter_schema_handler,
    flowbase_table_rows_insert_handler,
    flowbase_table_rows_update_handler,
    flowbase_table_rows_delete_handler,
    flowbase_table_rows_query_handler,
    flowbase_dashboard_create_handler,
    flowbase_dashboard_read_handler,
    flowbase_dashboard_edit_handler,
    flowbase_dashboard_delete_handler,
    flowbase_app_create_handler,
    flowbase_app_read_handler,
    flowbase_app_edit_handler,
    flowbase_app_delete_handler,
    execute_flowbase_tool,
)
from tools.flowdoc.tools import (
    TOOL_FEISHU_SYNC_LIST_TARGETS,
    TOOL_FEISHU_SYNC_PUSH,
    TOOL_FEISHU_SYNC_OVERVIEW,
    sync_list_targets_handler,
    sync_push_handler,
    sync_overview_handler,
    execute_sync_tool,
)
from tools.stream_test import typer_test_handler, progress_test_handler, generate_article_test_handler
from llm_system.prompts import (
    build_chat_system_prompt_content,
    build_platform_system_body_for_memory_dedupe,
    build_runtime_context_dict,
    normalize_client_context_payload,
)
from agentf_system.storage import (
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
from agentf_system.field_templates import build_agent_field_templates_payload
from memory_system.steward import (
    append_memstew_log,
    resolve_memory_steward_requested_phases_sync,
    run_memory_steward_after_turn_sync,
)
from conversation_system.run_hooks import RunLifecycleHooks
from conversation_system.interrupt_helpers import apply_resume_user_interaction
try:
    from common.proxy_config import (
        get_proxy_url as get_llm_proxy_url,
        llm_proxy_env_for_model,
    )
except Exception:
    get_llm_proxy_url = lambda: None  # 无 proxy_config 时主对话不走代理

    class llm_proxy_env_for_model:  # type: ignore[no-redef]
        """proxy_config 不可用时的 no-op 兜底。"""
        def __init__(self, _model_id: str): ...
        def __enter__(self): return self
        def __exit__(self, *_a): return None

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
        _gp_h = logging.FileHandler(os.path.join("logs", "gettime_probe.log"), encoding="utf-8")
        _gp_h.setFormatter(logging.Formatter("%(asctime)s pid=%(process)d %(message)s", datefmt="%H:%M:%S"))
        _gettime_probe_logger.addHandler(_gp_h)
        _gettime_probe_logger.setLevel(logging.INFO)
        _gettime_probe_logger.propagate = False
except Exception:
    pass


def _make_bg_trigger_logger() -> "logging.Logger":
    """自主触发(executor 后台任务→空闲起 run)专用文件日志。
    这条路跑在 executor WS 任务里，没有 session log 上下文，普通 logger 只到 stdout/终端、
    排查不便；单独落 logs/bg_trigger.log，决策每步都记。"""
    lg = logging.getLogger("flops.bg_trigger")
    lg.setLevel(logging.INFO)
    lg.propagate = False
    if not lg.handlers:
        try:
            os.makedirs("logs", exist_ok=True)
            h = logging.FileHandler(os.path.join("logs", "bg_trigger.log"), encoding="utf-8")
            h.setFormatter(logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
            lg.addHandler(h)
        except Exception:
            pass
    return lg


_bg_trigger_log = _make_bg_trigger_logger()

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

    _STALL_DUMP_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "stall_traceback.log")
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
ask_user_question_handler = None
generate_article_test_handler = None
get_lunar_calendar_handler = None
memory_recall_handler = None

def init_tool_registry():
    """初始化工具注册表，注册所有工具"""
    
    # 设置 Redis 客户端（用于导航工具）
    # 注意：这里先设置 None，在 redis_client_user 初始化后再设置
    # 实际设置在 redis_client_user 初始化后调用 set_redis_client(redis_client_user)
    
    # 注册导航工具（/tools 路径）：打开/关闭工具包；包列表已在 system 的「全部可用工具包」中提供，不再提供 list_tool_packages
    # 新系统：打开/关闭工具包（可并列、累加）
    register_tool(
        "/tools",
        "open_tool_packages",
        {
            "type": "function",
            "function": {
                "name": "open_tool_packages",
                "description": "打开一个或多个工具包（累加）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "package_paths": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "要打开的工具包路径列表，例如 ['/tools/general','/tools/planning']（Planning 工具包）",
                        }
                    },
                    "required": ["package_paths"],
                },
            },
        },
        open_tool_packages_handler,
    )

    register_tool(
        "/tools",
        "close_tool_packages",
        {
            "type": "function",
            "function": {
                "name": "close_tool_packages",
                "description": "关闭一个或多个工具包。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "package_paths": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "要关闭的工具包路径列表",
                        }
                    },
                    "required": ["package_paths"],
                },
            },
        },
        close_tool_packages_handler,
    )

    register_tool(
        "/tools",
        "select_default_executor_for_current_session",
        {
            "type": "function",
            "function": {
                "name": "select_default_executor_for_current_session",
                "description": "设置「当前对话的默认执行端」（device_id）。新对话初始未选择；执行 local_*、install_skill_on_executor、invoke_skill_on_executor、list_workspace_skills_on_executor 需要目标端时，多机在线且未传 device_id 前应先调用本工具或显式传 device_id。search_skills_on_registry / list_hot_skills_on_registry / get_skill_detail_from_registry 为纯服务端查 registry，不依赖执行端。参数须为运行时简报中在线执行端的 device_id。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "device_id": {
                            "type": "string",
                            "description": "目标执行端 device_id（与简报中「在线执行端」列表一致）。",
                        }
                    },
                    "required": ["device_id"],
                },
            },
        },
        select_default_executor_for_current_session_handler,
    )

    register_tool(
        "/tools",
        "memory_recall",
        {
            "type": "function",
            "function": {
                "name": "memory_recall",
                "description": "从当前逻辑 agent 的可检索记忆中查找与问句相关的内容（简易版：用小模型从问句抽取若干「检索词」与可选「按日」指令，再在各记忆块中做子串匹配/grep）。检索词覆盖长期 MEMORY、近期 MEMORY_RECENT、近若干日按日概括、以及本会话的对话级印象摘要。若拆解结果中含严格格式 @DATE:YYYY-MM-DD（公历 ISO），则额外直接返回该日的按日概括，并汇总该用户各会话中该日的对话级印象段落。也可用 url 与 query 二选一：传入 url 时不传 query，用于按「逻辑路径」直接打开某一记忆全文（与检索结果中的 source 字段一致，可带 flops-memory:// 前缀）。"
                "【重要】仅使用 query 时，返回内容多为节选（grep 片段、按日概括、对话印象摘要等），非完整记忆正文。若要通读某一记忆文件全文，须另行调用本工具且仅传 url，值为前次检索结果中的 source（可带 flops-memory:// 前缀）；仅传 url 时返回该路径下完整正文。未来可升级为向量检索；若结果为空可换关键词或稍后再试。属根级工具，无需先打开其它工具包。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "与 url 二选一。用自然语言描述想回忆的内容或问题（一句即可）。返回多为节选；若要某文件全文请改用仅传 url。",
                        },
                        "url": {
                            "type": "string",
                            "description": "与 query 二选一。要通读的某一记忆文件的逻辑路径（与 memory_recall 命中里的 source 一致），例如 flops-memory://{agent_id}/MEMORY.md、…/MEMORY_RECENT.md、…/memory/2026-04-20.md，或 conversation:{conversation_id}/memory_impressions。传本参数时返回该路径完整正文；与仅 query 时的节选不同。",
                        },
                    },
                    "required": [],
                },
            },
        },
        memory_recall_handler,
    )

    # read_image：仅当主模型不支持视觉时才会出现在工具列表（见 build_available_tools_for_chat 反向过滤）。
    # 让非视觉模型也能通过视觉模型「代看」图片。url 从消息中图片占位文案里原样复制。
    register_tool(
        "/tools",
        "read_image",
        {
            "type": "function",
            "function": {
                "name": "read_image",
                "description": "让我（通过一个具备视觉能力的模型）查看某张图片并回答你的提问。"
                "当前对话模型看不到图片本身——消息里的图片会显示为占位文案，其中带有该图的直链（url）。"
                "把那个 url 原样传进来，并用 question 说清你想了解什么（如「图里有什么？」「这张表格第三列的数据是什么？」）。"
                "本工具单轮调用即返回文字答案；一次只看一张图，多张图分多次调用。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "url": {
                            "type": "string",
                            "description": "要查看的图片直链，从消息中该图的占位文案里原样复制（形如 https://xxx.myqcloud.com/...）。",
                        },
                        "question": {
                            "type": "string",
                            "description": "针对这张图片的自然语言提问（想了解/提取的内容）。",
                        },
                    },
                    "required": ["url", "question"],
                },
            },
        },
        read_image_handler,
    )

    register_tool(
        "/tools",
        "ask_user_question",
        {
            "type": "function",
            "function": {
                "name": "ask_user_question",
                "description": "向用户提一个或多个**带明确选项**的问题，让用户单选/多选做决定（前端会渲染成可点击的选项按钮）。当你确实需要用户在若干清楚的备选项里拍板、且自己不宜替他决定时使用（如方案 A/B/C、是否继续某破坏性操作的几种处理、在多个候选会话/文件里选一个）。**这是一个会阻塞、返回用户答案的普通工具**：调用后本轮会暂停等用户点选（不结束本轮），用户选完后其选择作为本工具的返回值 answers 回到你这里，你随即在**同一轮**据此继续——无需也不要新开轮次或重复提问。能合理自行假设推进的就别问；问就一次性把该问的都问清。属根级工具，无需先打开工具包。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "questions": {
                            "type": "array",
                            "description": "1~4 个问题。每个问题含 question(问题文本)、header(≤12 字短标签)、multiSelect(是否多选)、options(2~4 个备选，每个 {label, description})。",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "question": {"type": "string", "description": "问题文本。"},
                                    "header": {"type": "string", "description": "很短的标签（≤12 字），如「部署方案」。"},
                                    "multiSelect": {"type": "boolean", "description": "是否允许多选。默认单选。"},
                                    "options": {
                                        "type": "array",
                                        "description": "2~4 个备选项。",
                                        "items": {
                                            "type": "object",
                                            "properties": {
                                                "label": {"type": "string", "description": "选项简短文字（用户会看到并点选）。"},
                                                "description": {"type": "string", "description": "该选项的简要说明/含义/取舍。"},
                                            },
                                            "required": ["label"],
                                        },
                                    },
                                },
                                "required": ["question", "options"],
                            },
                        }
                    },
                    "required": ["questions"],
                },
            },
        },
        ask_user_question_handler,
    )

    # 注册通用工具（/tools/general 路径）
    register_tool(
        "/tools/general",
        "get_current_time",
        {
            "type": "function",
            "function": {
                "name": "get_current_time",
                "description": "获取当前时间，返回ISO格式的时间字符串（例如：2025-11-30T03:13:54.123456）。如果需要日期信息，可以从时间字符串中提取：年份是前4位数字（2025），月份是第6-7位数字（11），日期是第9-10位数字（30）。",
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": []
                }
            }
        },
        get_current_time_handler
    )
    
    register_tool(
        "/tools/astro",
        "get_moon_phase",
        {
            "type": "function",
            "function": {
                "name": "get_moon_phase",
                "description": "根据日期获取月相信息。需要提供年、月、日三个参数。如果需要获取今天的月相，应该先调用get_current_time工具获取当前时间，然后从时间字符串中提取年、月、日三个数字（例如：2025-11-30T03:17:25 中提取 year=2025, month=11, day=30）。返回月相名称（新月、上弦月、满月、下弦月等）和月相百分比（0-100，0表示新月，50表示满月）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "year": {
                            "type": "integer",
                            "description": "年份，例如：2025"
                        },
                        "month": {
                            "type": "integer",
                            "description": "月份，范围1-12，例如：11"
                        },
                        "day": {
                            "type": "integer",
                            "description": "日期，范围1-31，例如：30"
                        }
                    },
                    "required": ["year", "month", "day"]
                }
            }
        },
        get_moon_phase_handler
    )
    
    # 新系统：不再注册 exit_tool_package / enter_tool_package
    
    # 注册 Planning 工具包（路径 /tools/planning）
    register_tool(
        "/tools/planning",
        "get_tasks",
        {
            "type": "function",
            "function": {
                "name": "get_tasks",
                "description": "获取当前用户的任务列表。默认返回当前用户的所有任务（包括所有项目中的任务）。支持按日期和完成状态过滤。返回的每条任务中 id 为完整 UUID；若在 show_task_tree_in_project 树文本中只看到 8 位十六进制，那是同一 id 的缩写（无连字符十六进制前 8 位），FlowTask 服务端对多数「指向已有任务」的接口也接受这种前缀形式（全库唯一时）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "year": {
                            "type": "integer",
                            "description": "年份（可选），用于按日期过滤任务。如果指定了 year，可以进一步指定 month 和 day。"
                        },
                        "month": {
                            "type": "integer",
                            "description": "月份 1-12（可选），必须与 year 一起使用。如果指定了 month，可以进一步指定 day。"
                        },
                        "day": {
                            "type": "integer",
                            "description": "日期 1-31（可选），必须与 month 和 year 一起使用。"
                        },
                        "done": {
                            "type": "boolean",
                            "description": "完成状态（可选）。True 表示只返回已完成的任务，False 表示只返回未完成的任务，不指定则返回所有任务。"
                        },
                        "date_field": {
                            "type": "string",
                            "description": "用于过滤的日期字段（可选，默认 'createddatetime'）。FlowTask 中 startdatetime=时段开始，enddatetime=截止/DDL（二者不可混用；查 DDL 必须用 enddatetime，勿用 startdatetime 代替）。创建时间用 createddatetime；最后编辑用 lastediteddatetime。可选值：createddatetime、startdatetime、enddatetime、lastediteddatetime。",
                            "enum": ["createddatetime", "startdatetime", "enddatetime", "lastediteddatetime"]
                        }
                    },
                    "required": []
                }
            }
        },
        get_tasks_handler
    )

    register_tool(
        "/tools/planning",
        "list_flowtask_projects",
        {
            "type": "function",
            "function": {
                "name": "list_flowtask_projects",
                "description": "列出当前用户在 FlowTask 中的全部项目（id、名称、是否已归档）。列表中始终含默认个人项目：project_id 为「登录用户 id + _personal」（例 steven → steven_personal）；无需创建、不可删除，适合个人规划与杂务。查看任务树时先取 project_id 再调用 show_task_tree_in_project。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "include_archived": {
                            "type": "boolean",
                            "description": "是否包含已归档项目，默认 false。",
                        }
                    },
                    "required": [],
                },
            },
        },
        list_flowtask_projects_handler,
    )

    register_tool(
        "/tools/planning",
        "show_task_tree_in_project",
        {
            "type": "function",
            "function": {
                "name": "show_task_tree_in_project",
                "description": "展示指定 FlowTask 项目内的任务层次结构，文本格式类似 Linux tree（├── / └── / │）。层级与画布主父（primaryParentId / childrenId）一致。FlowTask 中子相对父的语义是「前置」：子任务应先推进，再收束到父所代表的阶段/目标；读树时可理解为从具体事项逐步走向最终要达成的结果（详见 Planning 包系统说明）。可折叠且已折叠的里程碑类节点（milestone、chore_area、periodic 等）不展开子树，仅一行提示「共 N 条子内容已折叠」；其 childrenId 子图内的节点也不会在树中其它位置重复列出。默认括号里的任务 id **不是完整 id**：仅为完整 UUID 去掉连字符后的**前 8 位十六进制**（省上下文）；完整 id 为 36 字符 UUID。多数 FlowTask「指向已有任务」的接口支持用**任意长度的十六进制前缀**代替完整 id（全库唯一即可）；若前缀冲突服务端会报歧义，此时设 full_task_ids=true 查看完整 UUID 或加长前缀。详见已打开的 Planning 工具包系统说明。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "project_id": {
                            "type": "string",
                            "description": "项目 ID。可先调用 list_flowtask_projects 获取。",
                        },
                        "full_task_ids": {
                            "type": "boolean",
                            "description": "为 true 时在树中显示完整任务 UUID（前缀冲突或必须复制整 id 时用）；默认 false 为 8 位缩写（非完整 id，含义见工具说明与 Planning 包系统提示）。",
                        },
                        "include_task_fields": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "enum": sorted(TASK_TREE_EXTRA_FIELD_KEYS),
                            },
                            "description": "可选。每项任务行末尾追加展示的字段（多选，顺序即输出顺序）。startdatetime 仅=时段/区间开始（非 DDL）；enddatetime=截止/DDL（与 start 不可混用，见 Planning 包系统说明）。还可选：lastediteddatetime、createddatetime、completed_time、priority、note、type、doing（仅进行中显示）、acceptance_status、creator、users。done_quality 已弃用，映射为 acceptance_status。",
                        },
                    },
                    "required": ["project_id"],
                },
            },
        },
        show_task_tree_in_project_handler,
    )

    # FlowTask 写工具 — 创建任务
    register_tool(
        "/tools/planning",
        "create_task",
        {
            "type": "function",
            "function": {
                "name": "create_task",
                "description": "在指定 FlowTask 项目下新建一个任务。新任务必须有归属，绝不裸建根节点——优先挂到对应目标/里程碑下；杂物挂到「杂项」「其他琐事」等兜底节点；归属不明时列出候选父节点请用户拍板。支持在父子之间中插（existing_child_id）。颗粒度铁律：单任务 1–4 小时可做完，更大的拆成子任务，更小的琐碎步骤写进 note。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "project_id": {
                            "type": "string",
                            "description": "目标项目 ID（必填）。可先调用 list_flowtask_projects 获取。",
                        },
                        "title": {
                            "type": "string",
                            "description": "任务标题（必填）。简洁、可执行——一眼就知道该干什么。",
                        },
                        "parent_task_id": {
                            "type": "string",
                            "description": "此任务所支撑的父任务 ID（必填——任务应有归属）。查 show_task_tree_in_project 找合适的里程碑或下游任务作为父节点。若确实没有合适的父任务，才可省略并接受 warning。",
                        },
                        "existing_child_id": {
                            "type": "string",
                            "description": "已有的子任务 ID（可选）。若传了新任务将插在 parent_task_id 和 existing_child_id 之间（父→新→原子），实现父子间中插。须与 parent_task_id 同项目。",
                        },
                        "note": {
                            "type": "string",
                            "description": "任务描述/备注（可选）。适合记录小步骤、参考信息、注意事项等，避免为琐碎细节单独建任务节点。",
                        },
                        "priority": {
                            "type": "string",
                            "description": "优先级（可选）。high / medium / low。",
                            "enum": ["high", "medium", "low"],
                        },
                        "type": {
                            "type": "string",
                            "description": "任务类型（可选）。默认 task；milestone 为周~月级阶段目标。",
                            "enum": ["task", "milestone"],
                        },
                        "end_datetime": {
                            "type": "string",
                            "description": "截止/DDL（可选）。ISO 格式如 2026-07-01T18:00:00Z。对应 FlowTask 的 enddatetime（勿与 startdatetime 混淆）。",
                        },
                        "files": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "url": {"type": "string", "description": "文件 URL（支持对话附件 COS 直链）"},
                                    "name": {"type": "string", "description": "文件名"},
                                },
                                "required": ["url", "name"],
                            },
                            "description": "附件列表（可选）。handler 会将 URL 转存为持久链接再写入。",
                        },
                        "unorganized": {
                            "type": "boolean",
                            "description": "是否放入未整理区（可选）。仅当画布内确实无合适父节点且用户确认后才设 true。",
                        },
                    },
                    "required": ["project_id", "title"],
                },
            },
        },
        create_task_handler,
    )

    register_tool(
        "/tools/planning",
        "update_task",
        {
            "type": "function",
            "function": {
                "name": "update_task",
                "description": "更新一条已有任务的多字段。只改传入的，未传不变。done=true 时自动补 completed_time，done=false 清空；也可用 completed_time 指定/补记具体完成时间（可单独传，不必同时传 done）。不可改 project_id/users（跨项目用 move_task_to_project）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "task_id": {
                            "type": "string",
                            "description": "要更新的任务 ID（必填）。完整 UUID 或前 8 位十六进制前缀均可（全库唯一时）。",
                        },
                        "title": {
                            "type": "string",
                            "description": "新标题（可选）。",
                        },
                        "note": {
                            "type": "string",
                            "description": "新备注（可选）。",
                        },
                        "done": {
                            "type": "boolean",
                            "description": "完成状态（可选）。true 标记完成并自动记完成时间，false 重开（清空完成时间）。",
                        },
                        "completed_time": {
                            "type": "string",
                            "description": "完成时间（可选）。ISO 格式。用于补记/修正实际完成日期；可单独传（不必同时传 done），与 done=true 同传时以此为准（覆盖当前时间）。",
                        },
                        "acceptance_status": {
                            "type": "string",
                            "description": "验收状态（可选）。仅对已完成任务有意义：reviewing=待验收、done=完全完成、wasted=浪费/白干。标记任务完成时若已确认成果，可一并传 acceptance_status=done，否则默认停留在待验收。",
                            "enum": ["reviewing", "done", "wasted"],
                        },
                        "priority": {
                            "type": "string",
                            "description": "优先级（可选）。high / medium / low。",
                            "enum": ["high", "medium", "low"],
                        },
                        "end_datetime": {
                            "type": "string",
                            "description": "截止/DDL（可选）。ISO 格式。",
                        },
                        "files": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "url": {"type": "string"},
                                    "name": {"type": "string"},
                                },
                                "required": ["url", "name"],
                            },
                            "description": "附件列表（可选）。传 files 整体替换附件列表。",
                        },
                    },
                    "required": ["task_id"],
                },
            },
        },
        update_task_handler,
    )

    register_tool(
        "/tools/planning",
        "move_task_to_project",
        {
            "type": "function",
            "function": {
                "name": "move_task_to_project",
                "description": "把任务（含子树）整体移到另一个项目下。源和目标都需是当前用户有权操作的项目。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "task_id": {
                            "type": "string",
                            "description": "要移动的任务 ID（必填）。",
                        },
                        "target_project_id": {
                            "type": "string",
                            "description": "目标项目 ID（必填）。",
                        },
                    },
                    "required": ["task_id", "target_project_id"],
                },
            },
        },
        move_task_to_project_handler,
    )

    register_tool(
        "/tools/planning",
        "delete_task",
        {
            "type": "function",
            "function": {
                "name": "delete_task",
                "description": "删除一条任务，**级联删除整棵子树**——破坏性操作，务必先确认影响范围。默认软删（可恢复至 Last-deleted area）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "task_id": {
                            "type": "string",
                            "description": "要删除的任务 ID（必填）。",
                        },
                    },
                    "required": ["task_id"],
                },
            },
        },
        delete_task_handler,
    )

    # 天气查询：覆盖 Open-Meteo 能力（当前、历史、预报；按日/按小时；可指定变量）
    register_tool(
        "/tools/general",
        "get_weather",
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "查询天气（Open-Meteo 全能力）。位置：可指定 city 或 latitude/longitude，都不指定则按当前请求公网 IP 定位。时间：不填 start_date/end_date 时仅返回当前天气；填写 start_date 与 end_date（YYYY-MM-DD）时返回该区间的历史或预报（纯过去用历史 API，含今天/未来用预报 API）。可同时要日聚合(daily)、逐小时(hourly)，变量可用 daily_variables/hourly_variables 指定或使用默认（温度、降水、天气现象等）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "city": {
                            "type": "string",
                            "description": "城市名（可选），如「北京」「Shanghai」。与经纬度二选一；都不提供则按 IP 定位。",
                        },
                        "latitude": {
                            "type": "number",
                            "description": "纬度（可选），与 longitude 一起使用。",
                        },
                        "longitude": {
                            "type": "number",
                            "description": "经度（可选），与 latitude 一起使用。",
                        },
                        "start_date": {
                            "type": "string",
                            "description": "区间开始日期，YYYY-MM-DD。与 end_date 同时提供时返回该区间天气（历史或预报），否则仅返回当前天气。",
                        },
                        "end_date": {
                            "type": "string",
                            "description": "区间结束日期，YYYY-MM-DD。与 start_date 同时使用。",
                        },
                        "include_current": {
                            "type": "boolean",
                            "description": "在请求了 start_date/end_date 时，是否同时包含当前时刻天气。默认 false。",
                        },
                        "daily": {
                            "type": "boolean",
                            "description": "区间数据是否包含日聚合（日最高/最低/平均温、降水等）。有区间时默认 true。",
                        },
                        "hourly": {
                            "type": "boolean",
                            "description": "区间数据是否包含逐小时数据。有区间时默认 false（数据量较大）。",
                        },
                        "daily_variables": {
                            "type": "string",
                            "description": "日变量列表，逗号分隔，如 temperature_2m_max,temperature_2m_min,precipitation_sum。不填则用默认（温度、降水、天气码）。",
                        },
                        "hourly_variables": {
                            "type": "string",
                            "description": "小时变量列表，逗号分隔，如 temperature_2m,precipitation,weather_code。不填则用默认。",
                        },
                    },
                    "required": [],
                },
            },
        },
        get_weather_handler,
    )

    # 农历（阴历）日历：公历与农历互转、某年春节/端午/中秋等公历日期（需 pip install zhdate）
    register_tool(
        "/tools/general",
        "get_lunar_calendar",
        {
            "type": "function",
            "function": {
                "name": "get_lunar_calendar",
                "description": "查询农历（阴历）日历：公历与农历互转、某年春节/端午/中秋等节日的公历日期。支持约1900–2100年。三种用法任选其一：① solar_date（公历 YYYY-MM-DD）→ 得到农历日期及是否节日；② lunar_year + lunar_month + lunar_day（农历年月日，闰月可设 leap_month=true）→ 得到公历日期；③ festival + festival_year（如春节、端午、中秋、元宵、七夕、重阳 + 年份）→ 得到该年该节日的公历日期。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "solar_date": {
                            "type": "string",
                            "description": "公历日期 YYYY-MM-DD。传入则返回该日对应的农历日期及是否为常见节日。",
                        },
                        "lunar_year": {
                            "type": "integer",
                            "description": "农历年。与 lunar_month、lunar_day 一起使用，得到对应公历日期。",
                        },
                        "lunar_month": {
                            "type": "integer",
                            "description": "农历月（1–12）。与 lunar_year、lunar_day 一起使用。",
                        },
                        "lunar_day": {
                            "type": "integer",
                            "description": "农历日。与 lunar_year、lunar_month 一起使用。",
                        },
                        "leap_month": {
                            "type": "boolean",
                            "description": "是否为闰月。仅在与农历年月日一起使用时有效。",
                        },
                        "festival": {
                            "type": "string",
                            "description": "农历节日名：春节、元宵/元宵节、端午/端午节、七夕/七夕节、中秋/中秋节、重阳/重阳节。与 festival_year 一起使用，得到该年该节日的公历日期。",
                        },
                        "festival_year": {
                            "type": "integer",
                            "description": "农历年份。与 festival 一起使用，如查询「2026年春节是几号」则 festival=春节、festival_year=2026。",
                        },
                    },
                    "required": [],
                },
            },
        },
        get_lunar_calendar_handler,
    )

    # 搜索引擎：可传一条或多条搜索句，并行搜索后合并去重；数量由「每条 query 要的结果数」控制，默认 10
    register_tool(
        "/tools/web_search",
        "search_engine",
        {
            "type": "function",
            "function": {
                "name": "search_engine",
                "description": "使用搜索引擎获取与查询相关的一系列链接。支持并行多查询：queries 为数组，可传多条搜索句（如 [\"A\", \"B\", \"C\"]），一次调用并行执行后合并去重。top_n 和 search_goal 均为可选、默认不传；**默认不做 AI 精选、直接返回全部去重结果（推荐）**，由你自己在后续读页时挑选链接。仅当去重结果过多、且确需 AI 按目标压缩为少数几条时，才传 top_n（正整数）并附带 search_goal。仅产出链接列表，不获取页面正文；须再调用读页工具：read_page_subagent（有目标概括、产出摘要要点）与 read_page_raw（瘦身后原文）为不同工具，按任务选择或混用；结果中的 title、desc 不能作为事实依据。选择搜索引擎时：参数名必须为 search_mode（不要用 search_engine）；选 Google 时值必须为 google_serp_api（不要写 google）。不传 search_mode 时默认 tencent-api。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "queries": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "参数名必须为 queries（复数）。搜索句数组：单条传 [\"搜索词\"]，多条传 [\"词1\", \"词2\", ...] 会并行执行，每条取 results_per_query 条后合并去重。多角度查证时优先传多条。",
                        },
                        "results_per_query": {"type": "integer", "description": "每条 query 要的结果数（1～50），默认 10。腾讯 API / SerpAPI 每条请求取前 N 条后合并。"},
                        "top_n": {"type": "integer", "description": "可选高级参数，一般不要传。默认（不传或 0）不做 AI 精选、返回全部去重结果，由你在后续读页时自行挑选。仅当去重结果过多、且确需 AI 按 search_goal 压缩为少数几条时，才传正整数，并同时传 search_goal。"},
                        "search_goal": {"type": "string", "description": "可选，仅配合 top_n 使用时的筛选目标/意图（例如：对比 A 与 B、综述某主题、为写报告收集材料）；不传 top_n 时无需提供。"},
                        "search_mode": {
                            "type": "string",
                            "enum": ["tencent-api", "google_serp_api", "bing_serp_api", "ddg_serp_api"],
                            "description": "搜索引擎。参数名必须为 search_mode，取值必须为下列之一（不能写 google/bing 等简称）：tencent-api（默认，腾讯云）；google_serp_api（Google，质量最佳，需 SERPAPI_API_KEY）；bing_serp_api、ddg_serp_api（Bing/DuckDuckGo）。按话题选择：开发/技术/学术/关键实时用 google_serp_api，日常琐事用 tencent-api；tencent 结果不足时可改用 google_serp_api 再搜。不传时默认 tencent-api。",
                        },
                    },
                    "required": ["queries"],
                },
            },
        },
        multi_web_search_handler,
    )

    # 有目标概括读页：对指定 URL 抓取后经概括模型消化（非返回全文），与 search_engine 同包；goal 可选
    register_tool(
        "/tools/web_search",
        "read_page_subagent",
        {
            "type": "function",
            "function": {
                "name": "read_page_subagent",
                "description": "有目标阅读（概括 / 侧路子 Agent）：对每个 URL 抓取后由**概括模型**生成结构化摘要、与 goal 相关的要点等；**不是**返回页面全文原文。需要瘦身后**原文**、长段引用或措辞核对请用 **read_page_raw**。**输出参数 JSON 时请按字段顺序：先 goal（阅读目标），再 items（URL 列表）**，便于流式展示。与 search_engine 区别：本工具会抓取并**消化**正文后产出二手摘要。goal 说明要重点查找什么；不传则概括该页要点。返回 readings 为对象：键为 URL（同一批重复 URL 时为 url::__下标），值为该页结果；无 URL 的项键为 __no_url__:下标。每页含 .links（与目标相关的 [{title, url, desc}]），可继续作为 items 调用 read_page_subagent。若某条含 error 或无法得到有效正文，常见原因为反爬、验证墙、超时等工具侧限制，**不代表该 URL 虚假**；搜索引擎已返回的链接通常仍表示页面存在，勿将抓取失败当作「假新闻」依据。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "goal": {
                            "type": "string",
                            "description": "阅读目标：需要阅读工具重点查找什么（如用户问题的要点）；建议放在 JSON 第一位。不传则概括该页主要内容。",
                        },
                        "items": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "url": {"type": "string", "description": "网页 URL"},
                                    "title": {"type": "string", "description": "可选，标题"},
                                },
                            },
                            "description": "待读 URL 列表（建议放在 goal 之后）。每项含 url（必填）、可选 title；单页时 items: [{\"url\": \"https://...\"}]。延伸阅读：从上一轮 readings[某URL].links 取项作为本轮 items。",
                        },
                    },
                    "required": ["items"],
                },
            },
        },
        read_page_subagent_handler,
    )

    register_tool(
        "/tools/web_search",
        "read_page_raw",
        {
            "type": "function",
            "function": {
                "name": "read_page_raw",
                "description": "批量并行抓取网页「原文」纯文本：与 read_page_subagent 使用相同的无头浏览器/HTTP 抓取与阅读向瘦身（slim），但不调用概括模型；瘦身后再用纯代码去掉残留 HTML 标签。返回 pages：每页含 original_char_count（瘦身后正文字符数）、text_plain（按 oversize_policy 处理后的可见正文）、truncated、policy_applied 等。超长策略 oversize_policy 默认 flowdoc：超长时上下文内仅首尾摘要，完整原文写入 FlowDoc（返回 flowdoc_doc_id，可用 doc_read 慢慢读；用后请 doc_delete 或整理）；head_tail=仅保留开头+结尾、不写 FlowDoc；full=不截断直至单次硬上限。若只需快速了解大意请用 read_page_subagent。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "items": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "url": {"type": "string", "description": "网页 URL"},
                                    "title": {"type": "string", "description": "可选，标题"},
                                },
                            },
                            "description": "待抓取 URL 列表（多 URL 同一调用内并行）；每项含 url（必填）、可选 title。",
                        },
                        "oversize_policy": {
                            "type": "string",
                            "enum": ["head_tail", "flowdoc", "full"],
                            "default": "flowdoc",
                            "description": "瘦身后正文超过 max_text_chars 阈值时的处理方式；默认 flowdoc（上下文内首尾摘要 + 全文写入 FlowDoc 供 doc_read 慢读）。head_tail：仅保留开头 head_keep_chars + 结尾 tail_keep_chars（中间省略），不写 FlowDoc；flowdoc：同上展示首尾，全文写入 FlowDoc（需已配置文档服务；返回 doc_id）；full：尽量不截断，直至 max_full_chars 硬上限。未超阈值时一般直接返回全文于 text_plain。",
                        },
                        "max_text_chars": {
                            "type": "integer",
                            "description": "判定「超长」的阈值（字符数）：超过才对 head_tail/flowdoc 做首尾折叠或对 flowdoc 写入全文。默认约 32000，上限 500000。",
                        },
                        "head_keep_chars": {
                            "type": "integer",
                            "description": "oversize_policy 为 head_tail 或 flowdoc 且超长时，保留开头的字符数（默认约 3000，避免预览占用过多上下文）。",
                        },
                        "tail_keep_chars": {
                            "type": "integer",
                            "description": "同上，保留结尾的字符数（默认约 3000）。",
                        },
                        "max_full_chars": {
                            "type": "integer",
                            "description": "oversize_policy=full 时单次返回的硬上限（默认约 200 万，上限同）。",
                        },
                        "flowdoc_parent_id": {
                            "type": "string",
                            "description": "oversize_policy=flowdoc 且需新建文档时，文档父节点 id（空字符串表示根下，与 doc_create_from_md 一致）。",
                        },
                    },
                    "required": ["items"],
                },
            },
        },
        read_page_raw_handler,
    )

    # FlowDoc 文档工具包
    register_tool("/tools/flowdoc", "doc_get_tree", TOOL_DOC_GET_TREE, doc_get_tree_handler)
    register_tool("/tools/flowdoc", "doc_create_from_md", TOOL_DOC_CREATE_FROM_MD, doc_create_from_md_handler)
    register_tool("/tools/flowdoc", "doc_create_folder", TOOL_DOC_CREATE_FOLDER, doc_create_folder_handler)
    register_tool("/tools/flowdoc", "doc_delete", TOOL_DOC_DELETE, doc_delete_handler)
    register_tool("/tools/flowdoc", "doc_move", TOOL_DOC_MOVE, doc_move_handler)
    register_tool("/tools/flowdoc", "doc_update_meta", TOOL_DOC_UPDATE_META, doc_update_meta_handler)
    register_tool("/tools/flowdoc", "doc_read", TOOL_DOC_READ, doc_read_handler)
    register_tool("/tools/flowdoc", "doc_write_as_md", TOOL_DOC_WRITE_AS_MD, doc_write_as_md_handler)
    register_tool("/tools/flowdoc", "doc_edit_as_md", TOOL_DOC_EDIT_AS_MD, doc_edit_as_md_handler)
    # doc_patch_as_md 暂时下线给 agent 用：批量替换走的 full-markdown import 路径曾出现「server
    # 返回 success + affected_block_ids: [] 但 yjs 状态未持久化」的静默失败，
    # 已修前端 snapshot 同步落库；待回归稳定后再恢复注册。
    # register_tool("/tools/flowdoc", "doc_patch_as_md", TOOL_DOC_PATCH_AS_MD, doc_patch_as_md_handler)
    _ = TOOL_DOC_PATCH_AS_MD, doc_patch_as_md_handler  # 保留导入以便快速回插
    register_tool("/tools/flowdoc", "doc_attach_file_from_url", TOOL_DOC_ATTACH_FILE_FROM_URL, doc_attach_file_from_url_handler)
    register_tool(
        "/tools/flowdoc/paper",
        "doc_paper_get_sections",
        TOOL_DOC_PAPER_GET_SECTIONS,
        doc_paper_get_sections_handler,
    )
    register_tool("/tools/flowdoc/paper", "doc_paper_read", TOOL_DOC_PAPER_READ, doc_paper_read_handler)
    register_tool(
        "/tools/flowdoc/paper",
        "doc_paper_bake_html",
        TOOL_DOC_PAPER_BAKE_HTML,
        doc_paper_bake_html_handler,
    )
    register_tool(
        "/tools/flowdoc/paper",
        "doc_paper_import_from_pdf_url",
        TOOL_DOC_PAPER_IMPORT_FROM_PDF_URL,
        doc_paper_import_from_pdf_url_handler,
    )
    register_tool(
        "/tools/flowdoc/paper",
        "doc_paper_import_from_arxiv",
        TOOL_DOC_PAPER_IMPORT_FROM_ARXIV,
        doc_paper_import_from_arxiv_handler,
    )
    register_tool(
        "/tools/flowdoc",
        "doc_create_subdoc",
        TOOL_DOC_CREATE_SUBDOC,
        doc_create_subdoc_handler,
    )
    register_tool(
        "/tools/flowdoc",
        "doc_manage_subdoc",
        TOOL_DOC_MANAGE_SUBDOC,
        doc_manage_subdoc_handler,
    )
    register_tool(
        "/tools/flowdoc/paper",
        "doc_paper_create_note_subdoc",
        TOOL_DOC_PAPER_CREATE_NOTE_SUBDOC,
        doc_paper_create_note_subdoc_handler,
    )
    register_tool(
        "/tools/flowdoc/paper",
        "doc_paper_create_exp_subdoc",
        TOOL_DOC_PAPER_CREATE_EXP_SUBDOC,
        doc_paper_create_exp_subdoc_handler,
    )
    # 会议记录 / 转写（后端在 flowdoc-server，经 HTTP /api/transcription/agent/read 访问）
    register_transcription_tools(register_tool)

    # FlowBase 结构化数据工具包（后端在 flowdoc-server，经 HTTP /api/base/* 访问，
    # 见 tools/flowbase/client.py）。命名 flowbase_<entity>_<verb>：base / table / table_rows / dashboard
    # + 两个发现工具（动词刻意不同）：search=跨库按属性找 / content_list=单库列所有
    register_tool("/tools/flowdoc/base", "flowbase_base_create", TOOL_FB_BASE_CREATE, flowbase_base_create_handler)
    register_tool("/tools/flowdoc/base", "flowbase_content_list", TOOL_FB_CONTENT_LIST, flowbase_content_list_handler)
    register_tool("/tools/flowdoc/base", "flowbase_table_create", TOOL_FB_TABLE_CREATE, flowbase_table_create_handler)
    register_tool("/tools/flowdoc/base", "flowbase_table_delete", TOOL_FB_TABLE_DELETE, flowbase_table_delete_handler)
    register_tool("/tools/flowdoc/base", "flowbase_table_alter_schema", TOOL_FB_TABLE_ALTER_SCHEMA, flowbase_table_alter_schema_handler)
    register_tool("/tools/flowdoc/base", "flowbase_table_rows_insert", TOOL_FB_ROWS_INSERT, flowbase_table_rows_insert_handler)
    register_tool("/tools/flowdoc/base", "flowbase_table_rows_update", TOOL_FB_ROWS_UPDATE, flowbase_table_rows_update_handler)
    register_tool("/tools/flowdoc/base", "flowbase_table_rows_delete", TOOL_FB_ROWS_DELETE, flowbase_table_rows_delete_handler)
    register_tool("/tools/flowdoc/base", "flowbase_table_rows_query", TOOL_FB_ROWS_QUERY, flowbase_table_rows_query_handler)
    register_tool("/tools/flowdoc/base", "flowbase_dashboard_create", TOOL_FB_DASH_CREATE, flowbase_dashboard_create_handler)
    register_tool("/tools/flowdoc/base", "flowbase_dashboard_read", TOOL_FB_DASH_READ, flowbase_dashboard_read_handler)
    register_tool("/tools/flowdoc/base", "flowbase_dashboard_edit", TOOL_FB_DASH_EDIT, flowbase_dashboard_edit_handler)
    register_tool("/tools/flowdoc/base", "flowbase_dashboard_delete", TOOL_FB_DASH_DELETE, flowbase_dashboard_delete_handler)
    register_tool("/tools/flowdoc/base", "flowbase_app_create", TOOL_FB_APP_CREATE, flowbase_app_create_handler)
    register_tool("/tools/flowdoc/base", "flowbase_app_read", TOOL_FB_APP_READ, flowbase_app_read_handler)
    register_tool("/tools/flowdoc/base", "flowbase_app_edit", TOOL_FB_APP_EDIT, flowbase_app_edit_handler)
    register_tool("/tools/flowdoc/base", "flowbase_app_delete", TOOL_FB_APP_DELETE, flowbase_app_delete_handler)

    # 飞书同步工具包
    register_tool("/tools/flowdoc/sync", "sync_list_targets", TOOL_FEISHU_SYNC_LIST_TARGETS, sync_list_targets_handler)
    register_tool("/tools/flowdoc/sync", "sync_push", TOOL_FEISHU_SYNC_PUSH, sync_push_handler)
    register_tool("/tools/flowdoc/sync", "sync_overview", TOOL_FEISHU_SYNC_OVERVIEW, sync_overview_handler)

    # 临时流式测试工具（需打开「开发/测试工具包」/tools/dev）
    register_tool(
        "/tools/dev",
        "typer_test",
        {
            "type": "function",
            "function": {
                "name": "typer_test",
                "description": "【测试】在服务端模拟打字机效果：逐字输出 message，用于验证工具结果流式输出。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "message": {"type": "string", "description": "要逐字输出的内容", "default": ""},
                        "delay_per_char": {"type": "number", "description": "每字间隔秒数", "default": 0.05},
                    },
                },
            },
        },
        typer_test_handler,
    )
    register_tool(
        "/tools/dev",
        "progress_test",
        {
            "type": "function",
            "function": {
                "name": "progress_test",
                "description": "【测试】在服务端模拟进度条：步进 total 步，每步 delay 秒，用于验证工具结果流式更新（set 字段）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "total": {"type": "integer", "description": "总步数", "default": 10},
                        "delay": {"type": "number", "description": "每步间隔秒数", "default": 0.3},
                    },
                },
            },
        },
        progress_test_handler,
    )
    register_tool(
        "/tools/dev",
        "generate_article_test",
        {
            "type": "function",
            "function": {
                "name": "generate_article_test",
                "description": "【测试】用迷你小模型根据主题流式生成一篇短文（200～400 字），结果通过流式输出推给前端。可与 typer_test 配合：先调本工具生成文章，再调 typer_test 用打字机效果逐字输出。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "topic": {"type": "string", "description": "文章主题或简短要求，例如「春天的公园」「介绍 Python」；不传则随机写一篇。"},
                    },
                },
            },
        },
        generate_article_test_handler,
    )

    # 执行端工具包：本地工具按包注册，agent 打开包且执行端在线时才会加入 available_tools
    for _domain_path, _tool_names in LOCAL_EXECUTOR_TOOLS_BY_DOMAIN.items():
        for _tname in _tool_names:
            _tdef = next((t for t in LOCAL_EXECUTOR_TOOLS if (t.get("function") or {}).get("name") == _tname), None)
            if _tdef:
                register_tool(_domain_path, _tname, _tdef, None)

    for _tname in (
        "install_skill_on_executor",
        "invoke_skill_on_executor",
        "list_workspace_skills_on_executor",
        "search_skills_on_registry",
        "list_hot_skills_on_registry",
        "get_skill_detail_from_registry",
        # 云端全局技能工具（纯服务端）：历史上在 execute_tool preamble 里硬编码分发，
        # 现正式注册进注册表（走统一 _uhandler 分发）。schema 同样取自 LOCAL_EXECUTOR_TOOLS。
        "invoke_skill",
        "list_global_skills",
        "install_global_skill",
    ):
        _tdef = next((t for t in LOCAL_EXECUTOR_TOOLS if (t.get("function") or {}).get("name") == _tname), None)
        if _tdef:
            register_tool("/tools/skills", _tname, _tdef, None)

    # 新系统：不再注册 exit_tool_package / enter_tool_package


