import sys as _sys
import os as _os
import base64
# 后端代码全在 backend/（分层见 docs/devdoc/BACKEND-LAYOUT.md），加进 sys.path 后按包路径 import。
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "backend"))
# flops_agent 框架副本是 git subtree 引入的独立仓库（src/ layout）；真实包在 src/ 下，
# 单独补一条 sys.path 条目，其余包（agent.* / subsystems.* / infra.*）仍走 backend/ 那条。
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "backend", "flops_agent", "src"))
from infra.account_startup import load_local_account_runtime

_ordinary_account_redis = load_local_account_runtime("flops")

from infra.transport_key import TRANSPORT_KEY

from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Path, Header, Depends, Request, WebSocket, WebSocketDisconnect, Query, Body
from fastapi.responses import StreamingResponse, JSONResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from redis import Redis
import json

# 会话列表热点用的快解析器：全量 GET /api/conversations 要解该用户全部对话的 Redis 根 blob
# （实测 12.7MB），stdlib json 191ms、orjson 93ms（2.1×）。orjson 非硬依赖，缺了退回 stdlib。
# 现网全量 3498 条根 blob 两个解析器逐条同解、orjson 零失败，但 orjson 比 stdlib 严格
# （拒收 stdlib json.dumps 会写出的裸 NaN/Infinity），故解析失败时再退回 stdlib 兜一次：
# 只快、不改变任何一条能被 stdlib 解开的数据的行为。
try:  # pragma: no cover - 取决于部署环境是否装了 orjson
    import orjson as _orjson

    def _json_loads(raw: "str | bytes | bytearray") -> "Any":
        try:
            return _orjson.loads(raw)
        except ValueError:
            return json.loads(raw)

    def _json_dumps_bytes(obj: "Any") -> bytes:
        return _orjson.dumps(obj)

except ImportError:  # pragma: no cover
    def _json_loads(raw: "str | bytes | bytearray") -> "Any":
        return json.loads(raw)

    def _json_dumps_bytes(obj: "Any") -> bytes:
        # separators 与 FastAPI JSONResponse 对齐；orjson 的输出本就是这个形状的 UTF-8，
        # 两条分支字节等价（ensure_ascii=False == orjson 一贯的非 ASCII 直出）。
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
from datetime import datetime, timedelta, timezone
import uuid
import time
import secrets
import os
import asyncio
from weakref import WeakValueDictionary
import subprocess
import contextvars
import logging
from logging.handlers import RotatingFileHandler
from queue import Full, Queue
from threading import Thread
import re
from infra import redis_clients
from infra.time_policy import get_user_time_zone, parse_instant
from subsystems.inbox_system import emitters
from flops_agent.entities import events as _ev
from subsystems.auth_system.data.user_mutation import init_schema as init_user_mutation_schema
from subsystems.auth_system.session_store import RedisSessionStore, SQLiteSessionStore
from subsystems.auth_system.user_mirror import run_user_mirror_worker
from subsystems.auth_system.peer_accounts import account_peer_router, run_peer_cleanup_worker
from subsystems.auth_system.peer_config import configured_account_peers
from infra.paths import logs_dir
from infra import sqlite_trace as _sqlite_trace
from infra.loop_stall import watch_loop_stalls
from agent.crypto_system import keystash as _keystash
from flops_agent.crypto.aes import aes_gcm_decrypt, aes_gcm_encrypt
from flops_agent.crypto.transport import decrypt_with_transport_priv, encrypt_with_transport_pub
from agent.conversation_system.flops_runner import (
    FlopsRunner,
    CHAT_INTERRUPT_MARK,
    set_conversation_store as _set_flops_runner_conversation_store,
)
from agent.tools.executor_link import (
    link as _executor_link,
    mark_ephemeral as _executor_link_mark_ephemeral,
)
from flops_agent.executor import protocol as _executor_protocol
from urllib.parse import urlparse

from agent.llm_system.terminal_normalize import (
    finalize_exec_terminal_result,
)
from agent.conversation_system.chatv2_state_impl import ChatV2RunMeta, ChatV2RunStore
from agent.conversation_system.inbox import FlopsInbox
from agent.llm_system.stream_coalescer import ChatV2StreamCoalescer, sse_inject_replay_cursor
# Run 统一第 6 步起：chat_v2 的执行/投递由框架 Run 承载，_ChatV2Run 绑定到框架子类
#（外围 registry / abort / sanitize / shutdown 清扫的属性面保持兼容）。
# 落盘走框架 RunStore 机制（runtime.run_store = ChatV2RunStore，startup 接线）。
from agent.conversation_system.kernel_chatv2 import KernelChatV2Run as _ChatV2Run
from flops_agent.engine.runtime import LLMStreamRetryPolicy as _LLMStreamRetryPolicy
from flops_agent.engine.runtime import Runtime as _KernelRuntime
from agent.conversation_system.request_intent import Intent
from agent.conversation_system.data import inbound as _inbound
from agent.conversation_system import durable_input as _durable_input
from agent.conversation_system.store import send_queue_count
from agent.conversation_system.flops_session import FlopsSession, AmbiguousTaskEvent
from agent.conversation_system.flops_memory import FlopsAgent as _FlopsAgent, FlopsMemory as _FlopsMemory
from flops_agent.entities.session import TruncationNeedsConsent, MessageNotFound
from flops_agent.entities.query import Contributor as _Contributor, Query as _KernelQuery
from flops_agent.entities.contracts import StreamChunk
from agent.conversation_system.session_ops import (
    append_user_message,
    apply_regenerate_edit,
    maybe_convert_continue_to_regenerate,
    persist_rewound_history,
    prepare_background_trigger,
    prepare_continue,
    prepare_internal_resume,
    prepare_resume_interaction,
)
from agent.conversation_system.flops_database import FlopsDatabase
from flops_agent.seams.session_store import SessionStore
from flops_agent.seams.llm_client import LLMStreamClient

import httpx
from collections import deque
from typing import Any, AsyncGenerator, AsyncIterator, Callable, Dict, List, Optional, Set, Tuple, cast, TYPE_CHECKING
from typing_extensions import override
if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike
    from subsystems.resource_node_system.manager import ResourceNodeConnection
    from infra.flow_upload.http import ObjectKeyContext
    from flops_agent.engine.execution import Delivery
from types import FrameType, SimpleNamespace
from pathlib import Path
from subsystems.user_system import (
    register_user_apis,
    init_user_redis,
    create_get_current_user_id_dependency,
    check_access_token,
    get_user_id_from_token,
    issue_or_reuse_access_token,
    srp_helper,
    envelope,
)
# 文件上传 / COS / 流式 multipart / 进度 SSE 已抽离到独立 submodule flow_upload
# （github.com/Xenotech-Studio/FlowUploadModule）。user_system 内仍保留 cos_upload.py
# 作为兼容回退，但本仓库统一从 flow_upload 取上传 primitives。
from infra.flow_upload import (
    file_to_url,  # pyright: ignore[reportUnknownVariableType] —— flow_upload 子模块未标注类型
    bytes_to_cos_url,
)
from infra.flow_upload.http import register_upload_routes  # pyright: ignore[reportUnknownVariableType] —— flow_upload 子模块未标注类型
from subsystems.video_preview_system import (
    enqueue_preview_job as _enqueue_video_preview_job,
    read_url_preview_sidecar as _read_url_video_preview,
    patch_url_preview_sidecar as _patch_url_video_preview,
    recover_pending_on_boot as _video_preview_recover_pending_on_boot,
)
from subsystems.video_preview_system.worker import set_redis_client as _video_preview_set_redis_client, _parse_supported_cos_url as _video_preview_parse_url  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
try:
    # config.py 被 gitignore，真实管理员列表应只放这里
    from config import ADMIN_USER_IDS as _ADMIN_USER_IDS
except Exception:
    # 未配置时只允许 steven，避免在没有本地 config.py 的环境里直接报错
    _ADMIN_USER_IDS = ("steven",)  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化

_CONFIG_CLAWHUB_TOKEN: Optional[str]
try:
    from config import CLAWHUB_TOKEN as _CONFIG_CLAWHUB_TOKEN  # type: ignore
except Exception:
    _CONFIG_CLAWHUB_TOKEN = None  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化

# 本机（跑后端这台）的 Flops 执行端 device_id，只从 config.py 读、没有就空（见 config_sample.py 注释）。
# 管理后台「能力测试」页的「查看源码」按钮据此让客户端在正确的执行端上打开模型配置文件。
def _read_server_executor_device_id() -> str:
    try:
        import config as _cfg  # type: ignore

        raw: object = getattr(_cfg, "SERVER_EXECUTOR_DEVICE_ID", "")
    except Exception:
        return ""
    return raw.strip() if isinstance(raw, str) else ""


_CONFIG_SERVER_EXECUTOR_DEVICE_ID = _read_server_executor_device_id()

import agent.skill_system.clawhub.client
import agent.skill_system.registry
import agent.skill_system.user_global
import agent.skill_system.native
import agent.skill_system.purity_eval
import agent.skill_system.flopshub

ADMIN_USER_IDS = tuple(_ADMIN_USER_IDS)

# ── Extracted helpers & routers ──────────────────────────────────────────────
from agent.llm_system.model_config import (  # noqa: E402
    build_all_models_catalog_map,
    filter_ui_hidden_models,
    get_user_selected_model,
    get_conversation_model,
)
from subsystems.auth_system.access_token import get_user_access_token  # noqa: E402
from agent.tools.flowdoc.gate import (  # noqa: E402
    _get_flowdoc_config,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _flowdoc_mark_read_ok,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _flowdoc_last_read_hash,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _flowdoc_require_recent_read,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
)
from agent.tools.internal_args import strip_internal_tool_args  # noqa: E402
from agent.tools.flowtask.helpers import (  # noqa: E402
    _fetch_user_flowtask_project_id_set,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _normalize_optional_flowtask_project_id_for_assignment,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
)
# ─────────────────────────────────────────────────────────────────────────────
import litellm

# 导入工具系统
from agent.tools.registry import (
    get_tool_handler,
    get_available_domains,
    get_tool_catalog_json,
    get_opened_package_prompts,
    TOOL_REGISTRY,
    DOMAIN_INFO,
    ToolContext,
    ToolRouter,
    register_unified_handler,
)
from agent.tools.navigation import (
    set_redis_client,
    select_default_executor_for_current_session_handler,
)
from agent.tools.general.tools import get_current_time_handler, get_moon_phase_handler, get_weather_handler, get_lunar_calendar_handler
from agent.tools.memory_recall import memory_recall_handler
from agent.tools.flowtask.tools import (
    create_task_handler,
    delete_task_handler,
    get_task_detail_handler,
    get_tasks_handler,
    list_flowtask_projects_handler,
    move_task_handler,
    move_task_to_project_handler,
    show_task_tree_in_project_handler,
    update_task_handler,
)
from agent.tools.github.client import ensure_valid_token as _github_ensure_valid_token
from agent.tools.github.tools import (
    github_api_handler,
    github_issue_handler,
    github_pr_handler,
    github_release_handler,
    github_repo_handler,
    github_ssh_key_handler,
)
from agent.llm_system.auxiliary_model import (
    auxiliary_task_model_id,
    get_auxiliary_model_id as _get_auxiliary_model_id,
    get_litellm_model_and_kwargs as _get_litellm_model_and_kwargs,
)
from subsystems.resource_node_system.api import (
    ROUTE_RESOURCE_NODE_ID_HEADER,
    RESOURCE_NODE_LLM_ACCESS_LOGGER,
    router as resource_node_api_router,
    _normalize_ollama_chat_body,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _sanitize_body_for_ollama_proxy,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
)
from subsystems.resource_node_system.manager import iter_chat_completion_sse_via_resource_node, resource_node_hub
from agent.llm_system.dashscope_cache import maybe_apply_dashscope_context_cache as _maybe_apply_dashscope_context_cache
from agent.llm_system.reasoning_wire import wire_assistant_messages_for_model
from agent.llm_system.thinking_config import (
    thinking_kwargs_for_model,
    thinking_kwargs_force,
    supported_strengths_for_model,
)
from agent.usage_system.metering import (
    context_cache_effect_label,
    extract_context_cache_stats_from_usage,
    parse_usage_from_chunk_or_response,
    stream_extra_kwargs_for_usage,
)
from agent.conversation_system.compress import (
    build_llm_messages_with_context_projection,
    expand_canonical_to_llm_messages,
    is_compaction_running,
    manual_compaction_status,
    model_max_input_tokens_for,
    verbatim_hard_max_tokens,
    verbatim_max_tokens_limit,
    verbatim_min_tail_tokens,
)
from agent.conversation_system.history_export import (
    build_admin_llm_export_how,
    build_llm_messages_with_read_pages_stripped,
    tool_calls_name_first_in_messages,
)
from agent.conversation_system.data import hybrid_store  # noqa: E402  (Redis-cache + SQLite source-of-truth for conv/msg/comp)
from agent.tools.executor_reconcile import ExecutorReconciliationHold
from agent.conversation_system.store import (
    add_conversation_to_flowtask_folder,
    add_conversation_to_flowtask_project,
    create_empty_conversation,
    load_flowtask_folder,
    parse_conversation_key,
    push_pending_task_event,
    pending_task_events_key,
    has_wakeable_pending_task_events,
    pending_task_event_queued,
    push_pending_task_event_once,
    add_running_bg_task,
    remove_running_bg_task,
    running_bg_tasks_state,
    running_bg_task_ids_by_conversation,
    running_bg_task_ids_by_conversation_checked,
    add_running_bg_task_device_index,
    remove_running_bg_task_device_index,
    get_running_bg_tasks_for_device,
    mark_executor_pending_death,
    clear_executor_pending_death,
    due_executor_pending_deaths,
    push_send_queue_item,
    list_send_queue_items,
    sweep_user_injections_into_send_queue,
    read_message_count_only,
    remove_conversation_from_flowtask_folder,
    remove_conversation_from_flowtask_project,
    patch_conversation_root_meta,
    encrypted_meta_sentinel,
    apply_client_context_meta,
    apply_flowdoc_auth_meta,
    save_merged_conversation,
    upsert_subagent_session,
    get_subagent_session,
    list_subagent_sessions,
    set_subagent_task_assoc,
    get_subagent_task_assoc,
    background_task_aliases,
    remember_subagent_background,
    logical_executor_task_rows,
    add_encrypted_child_of_parent,
    remove_encrypted_child_of_parent,
    list_unupgraded_encrypted_children,
    subagent_children_index_key,
    add_conversation_subscription,
    remove_conversation_subscription,
    get_conversation_subscribers,
    get_conversation_subscriptions,
    is_conversation_subscribed,
    purge_conversation_subscriptions,
)
from subsystems.user_prefs_system import patch_pins, read_pins
from agent.llm_system.cowriter_layout import (
    BUCKETLESS_MODES,
    LAYOUT_MODES,
    bucketize_cowriter_layout,
)
from agent.tools.flowdoc.paper_tools import (
    doc_paper_bake_html_handler,
    doc_paper_create_exp_subdoc_handler,
    doc_paper_create_note_subdoc_handler,
    doc_paper_get_sections_handler,
    doc_paper_import_from_arxiv_handler,
    doc_paper_import_from_pdf_url_handler,
    doc_paper_read_handler,
)
from agent.tools.flowdoc.transcription_tools import (
    doc_transcription_create_handler,
    doc_transcription_read_handler,
    doc_transcription_write_handler,
)
from agent.tools.flowdoc.tools import (
    _reject_nested_flowdoc_arguments,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _parse_edit_spec_from_payload,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _parse_replace_all_flag,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    doc_create_from_md_handler,
    doc_create_folder_handler,
    doc_delete_handler,
    doc_attach_file_from_url_handler,
    doc_create_subdoc_handler,
    doc_manage_subdoc_handler,
    doc_edit_as_md_handler,
    doc_get_tree_handler,
    doc_move_handler,
    doc_read_handler,
    doc_search_handler,
    doc_update_meta_handler,
    doc_write_as_md_handler,
)
from agent.tools.flowbase.tools import (
    execute_flowbase_tool,
)
from agent.tools.flowdoc.tools import (
    execute_sync_tool,
)

from agent.llm_system.prompts import (
    build_chat_system_prompt_content,
    build_platform_system_body_for_memory_dedupe,
    build_runtime_context_dict,
)
from agent.identity_system.storage import (
    get_soul_text_for_agent,
    get_agent_profile,
    ensure_agent_soul_file_exists,
    ensure_user_has_at_least_one_agentf_soul,
    is_valid_bound_agent_id,
    list_agentf_soul_agent_ids,
    get_agent_memory_system_section_text,
)
from agent.tools import cobrowser_store  # 内建浏览器窗口状态的服务端持久化（对话↔窗口双向索引）
from agent.tools import cobrowser_bookmark_store
try:
    from agent.llm_system.proxy_config import (
        get_proxy_url as get_llm_proxy_url,
        llm_proxy_env_for_model,  # pyright: ignore[reportAssignmentType] —— 模块加载期 proxy_config 缺失时下方 no-op 类兜底
    )
except Exception:
    get_llm_proxy_url = lambda: None  # 无 proxy_config 时主对话不走代理

    class llm_proxy_env_for_model:  # type: ignore[no-redef]
        """proxy_config 不可用时的 no-op 兜底。"""
        def __init__(self, _model_id: str): ...
        def __enter__(self) -> "llm_proxy_env_for_model": return self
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


# bg_trigger 专用文件日志：单一来源在 common.bg_trigger_log（原先此处与 tools/__init__.py 各存一份逐字副本）。
from infra.bg_trigger_log import bg_trigger_log as _bg_trigger_log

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

# 会话日志：聊天请求期间将 log 写入 logs/llm_logs/<user_id>/<conversation_id>.log，不打到 stdout；
# 记忆 steward 另写 logs/llm_logs/<user_id>/<conversation_id>_memstew.log（FLOPS_MEMORY_STEWARD_LOG=0 可关）
_session_log_file: contextvars.ContextVar[Optional[Any]] = contextvars.ContextVar("session_log_file", default=None)


def _sqlite_lock_trace_context() -> Optional[str]:
    """SQLite 锁追踪的关联 id：当前会话日志文件名（即对话 id），不带用户目录。"""
    name = getattr(_session_log_file.get(None), "name", None)
    if not isinstance(name, str) or not name.endswith(".log"):
        return None
    return os.path.basename(name)[:-4]


_sqlite_trace.set_context_provider(_sqlite_lock_trace_context)


def _sanitize_log_path(s: str) -> str:
    """用于文件名/目录名：只保留安全字符，避免路径注入或非法文件名。"""
    if not s or not isinstance(s, str):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
        return "unknown"
    s = re.sub(r"[^\w\-.]", "_", s.strip())
    return s[:200] if s else "unknown"


class _NoEmitWhenSessionFilter(logging.Filter):
    """当存在会话日志上下文时，不再向 StreamHandler 输出（避免聊天日志刷到 stdout）。"""

    @override
    def filter(self, record: logging.LogRecord) -> bool:
        return _session_log_file.get(None) is None


class _SessionFileHandler(logging.Handler):
    """当存在会话日志上下文时，将 log 写入该会话对应的文件。"""

    @override
    def emit(self, record: logging.LogRecord) -> None:
        f = _session_log_file.get(None)
        if f is None:
            return
        try:
            msg = self.format(record)
            f.write(msg + "\n")
            f.flush()
        except Exception:
            pass


def _setup_session_logging() -> None:
    """在应用启动后调用一次：为会话日志挂上 Filter 与 Handler。"""
    root = logging.getLogger()
    for h in root.handlers:
        if isinstance(h, logging.StreamHandler):
            h.addFilter(_NoEmitWhenSessionFilter())
    session_handler = _SessionFileHandler()
    session_handler.setFormatter(logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    root.addHandler(session_handler)


class _SuppressNoisyUvicornAccessLog(logging.Filter):
    """过滤嘈杂路径的 Uvicorn 访问日志，避免刷屏（仍可通过专用文件 logger 查看）。"""

    @override
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            if "/api/local_executor/" in msg or "/api/ws/executor" in msg:
                return False
            # Resource Node OpenAI 兼容网关：LiteLLM 会高频打 /api/llm/v1/*，详见 logs/resource_node.log
            if "/api/llm/v1/" in msg:
                return False
        except Exception:
            pass
        return True


class _SuppressExecutorWebSocketUvicornErrorLog(logging.Filter):
    """压掉 /api/ws/executor 在 uvicorn.error 里的刷屏。

    - 含路径的行：WebSocket ... [accepted]、403 等（由 uvicorn 打出）。
    - websockets 库还会打无路径的 ``connection open`` / ``connection closed``（logger 同为 uvicorn.error），
      此处一并屏蔽；无法按 URL 区分，故其它 WebSocket（如 ``/api/flowdoc/ws``）的这两条 INFO 也会被屏蔽。
      需要调试时可暂时去掉本 Filter 或把 uvicorn.error 调到 WARNING。
    """

    @override
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            if "/api/ws/executor" in msg:
                return False
            s = msg.strip()
            if s == "connection open" or s == "connection closed":
                return False
        except Exception:
            pass
        return True


def _setup_resource_node_llm_access_file_logging() -> None:
    """仅写 logs/resource_node.log，不向上传播到控制台。"""
    log = logging.getLogger(RESOURCE_NODE_LLM_ACCESS_LOGGER)
    if log.handlers:
        return
    log.setLevel(logging.INFO)
    log.propagate = False
    base = Path(__file__).resolve().parent / "logs"
    base.mkdir(parents=True, exist_ok=True)
    fh = logging.FileHandler(base / "resource_node.log", encoding="utf-8")
    fh.setFormatter(
        logging.Formatter("%(asctime)s - %(levelname)s - %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    )
    log.addHandler(fh)

def get_time_offset(start_time: float) -> str:
    """获取相对于开始时间的偏移量（秒），格式化为字符串"""
    offset = time.time() - start_time
    return f"+{offset:.3f}s"


# -------------------- Tool System --------------------

# ── 已搬入 llm_system 的三簇（Run 统一第 8 步 build_request 前置）；保留旧名引用 ──
from agent.llm_system.request_log import write_llm_request_log as _write_llm_request_log
from agent.llm_system.stream_diagnostics import observe_llm_stream
from agent.llm_system.stream_chunks import (
    RecommendationSseObserver,
    adapt_litellm_stream,
    adapt_recommendation_litellm_stream,
)
from agent.llm_system.siwc_stream import open_siwc_stream as _siwc_open_stream
from agent.llm_system.responses_backend import (
    FLOPS_BACKEND_KWARG as _RESPONSES_BACKEND_KWARG,
    backend_for_completion_kwargs as _responses_backend_for_kwargs,
    open_responses_stream as _responses_open_stream,
)
from agent.llm_system import xai_responses as _xai_responses
from agent.llm_system import x_research as _x_research
from agent.conversation_system import x_research_service as _x_research_service
from agent.llm_system.vision_caps import (
    VISION_CAP_RESPONSE_KEY as _VISION_CAP_RESPONSE_KEY,
    get_model_vision_capabilities as _get_model_vision_capabilities,
    persist_vision_capability as _persist_vision_capability,
)


# read_image：非视觉主模型看不到图时，把某张图 + 提问旁路发给视觉模型「代看」，回文字答案。
# 返回答案的字符上限（防止视觉模型长篇输出撑爆主模型上下文）。
_READ_IMAGE_ANSWER_MAX_CHARS = 4000
# SSRF 白名单：只允许本仓库 COS 域（聊天图片直链均为 *.myqcloud.com 永久公链）。
_READ_IMAGE_ALLOWED_URL_HOST_SUFFIX = ".myqcloud.com"


def _read_image_url_is_allowed(url: str) -> bool:
    """只放行 https 的 *.myqcloud.com 直链，挡掉被诱导访问任意内网/外网地址（SSRF）。"""
    from urllib.parse import urlparse

    s = (url or "").strip()
    if not s:
        return False
    try:
        u = urlparse(s)
    except Exception:
        return False
    if u.scheme != "https":
        return False
    host = (u.hostname or "").lower()
    if not host:
        return False
    return host == _READ_IMAGE_ALLOWED_URL_HOST_SUFFIX.lstrip(".") or host.endswith(
        _READ_IMAGE_ALLOWED_URL_HOST_SUFFIX
    )


async def read_image_handler(
    *,
    url: str,
    question: str,
    user_id: str,
    conversation_id: str,
    main_model_id: str,
) -> Dict[str, Any]:
    """把 url 指向的图片 + question 发给视觉模型，返回其文字回答。单轮、无工具、不进任何循环。"""
    _url = (url or "").strip()
    _q = (question or "").strip()
    if not _url:
        return {"success": False, "error": "read_image 需要 url（图片直链）参数。"}
    if not _q:
        return {"success": False, "error": "read_image 需要 question（想了解图片什么）参数。"}
    if not _read_image_url_is_allowed(_url):
        return {
            "success": False,
            "error": "url 不被允许：read_image 只接受本平台图片直链（https 的 *.myqcloud.com）。"
            "请从消息里图片占位文案给出的 url 原样复制。",
        }

    # 视觉旁路模型：恒定走 DashScope qwen-vl（后台 key），与主模型 / BYOK 无关。
    vision_model = _get_auxiliary_model_id(main_model_id or "", "vision")
    _lm_model, _lm_kw = _get_litellm_model_and_kwargs(vision_model)
    if not (_lm_kw.get("api_key") or "").strip():
        return {
            "success": False,
            "error": "视觉模型未配置 API Key（需后台 DASHSCOPE_API_KEY），read_image 暂不可用。",
        }

    _vision_messages = [
        {
            "role": "system",
            "content": "你是视觉助手。只依据给定图片如实、简洁地回答用户的问题，"
            "不要编造图片中不存在的内容；无法从图中判断的直接说不确定。",
        },
        {
            "role": "user",
            "content": [
                {"type": "text", "text": _q},
                {"type": "image_url", "image_url": {"url": _url}},
            ],
        },
    ]

    try:
        # await acompletion：单轮非流式，异步不阻塞事件循环。给自身超时，避免卡死主回合。
        # 用 llm_proxy_env_for_model 包住：本工具在主对话 tool 执行阶段被调用，若主模型走代理
        # （OpenRouter 等），外层已把 HTTP(S)_PROXY 注入进程环境；视觉模型恒走 DashScope 直连，
        # 需借该上下文剥掉外层代理，否则被 Clash 劫持 SSL eof。直连模型下此处对环境无副作用。
        with llm_proxy_env_for_model(vision_model):
            _resp = await asyncio.wait_for(
                litellm.acompletion(  # pyright: ignore[reportUnknownMemberType]
                    model=_lm_model,
                    messages=_vision_messages,
                    stream=False,
                    temperature=0,
                    **_lm_kw,
                ),
                timeout=120,
            )
    except asyncio.TimeoutError:
        return {"success": False, "error": "视觉模型响应超时（>120s），请稍后重试。"}
    except Exception as e:
        logger.warning(f"read_image 视觉调用失败: {e}")
        return {"success": False, "error": f"视觉模型调用失败: {e}"}

    answer = _litellm_nonstream_message_content(_resp)
    if not answer:
        return {"success": False, "error": "视觉模型未返回可用回答。"}
    _truncated = False
    if len(answer) > _READ_IMAGE_ANSWER_MAX_CHARS:
        answer = answer[:_READ_IMAGE_ANSWER_MAX_CHARS] + "…[已截断]"
        _truncated = True

    return {
        "success": True,
        "answer": answer,
        "vision_model": vision_model,
        "truncated": _truncated,
    }


# 初始化工具注册表（已迁至 tools/__init__.py）
# 管理端「视觉能力测试」：固定图 URL、用户任务与裁判模型（均可环境变量覆盖）
FLOPS_ADMIN_VISION_TEST_IMAGE_URL = (
    (os.getenv("FLOPS_ADMIN_VISION_TEST_IMAGE_URL") or "").strip()
    or "https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/IMG_3957.jpeg"
)
# 默认百炼 Qwen Plus 直连，避免评委走 OpenRouter 时部分模型地域403（如 gemini）。
# 需要 OpenRouter 时设环境变量 FLOPS_VISION_TEST_JUDGE_MODEL=openrouter/qwen/qwen-plus
FLOPS_VISION_TEST_JUDGE_MODEL = (os.getenv("FLOPS_VISION_TEST_JUDGE_MODEL") or "").strip() or "dashscope/qwen-plus"
FLOPS_VISION_TEST_USER_PROMPT = (os.getenv("FLOPS_VISION_TEST_USER_PROMPT") or "").strip() or (
    "请看这张图片，用中文客观描述你看到的场景和主要物体。"
    "分条或分段写均可，不要猜测画面外不存在的内容；总长度约 80～200 字。"
)
FLOPS_VISION_TEST_RUBRIC = (os.getenv("FLOPS_VISION_TEST_RUBRIC") or "").strip() or (
    "以下为基准图供评委对照（勿复述给用户模型）：前景有带奶油与水果装饰的甜点（纸杯蛋糕类）；"
    "浅色桌面；浅色机械键盘；深色无线鼠标；背景有显示器下沿与桌面程序坞等电脑环境。"
    "用户任务是开放式描述，未提示具体物体。"
    "若被测回复能体现真实读图：至少包含上述类别中两类或以上合理具体细节（如食物/甜点、外设、显示器/桌面环境），且非空泛套话（如仅说「一张图」），判合格。"
    "若完全未涉及可核对的具体视觉信息，或与基准明显不符、明显胡编，判不合格。"
)

# 管理端「文字阅读」测试图（账单/列表 OCR类）；可环境变量覆盖
FLOPS_ADMIN_VISION_TEST_TEXT_READING_IMAGE_URL = (
    (os.getenv("FLOPS_ADMIN_VISION_TEST_TEXT_READING_IMAGE_URL") or "").strip()
    or "https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/IMG_3478.png"
)
FLOPS_VISION_TEST_TEXT_READING_USER_PROMPT = (
    (os.getenv("FLOPS_VISION_TEST_TEXT_READING_USER_PROMPT") or "").strip()
    or (
        "请根据截图逐条列出图中账单/交易明细的可见内容。"
        "每一条单独一行，尽量按图中从上到下顺序；每行须包含该行可见的日期与时间，以及金额（保留千位分隔符与负号，如 -¥1,401.61）。"
        "若某行日期时间在图中被截断或未完全显示，该行可用「时间未完全显示」代替时间部分，但金额须与图中一致。"
        "不要遗漏任何一条可见记录，不要编造图中没有的数字。"
    )
)
FLOPS_VISION_TEST_TEXT_READING_RUBRIC = (os.getenv("FLOPS_VISION_TEST_TEXT_READING_RUBRIC") or "").strip() or (
    "基准图为账单列表截图。本测试只看『读得对不对』—— 即数字与时间是否与基准一致；不看格式。\n"
    "判定时请只比较数值与时间，完全忽略以下纯格式问题，存在以下任意情况都不算扣分：\n"
    "- 货币符号 ¥ 有或无、写成 RMB / CNY / 元 / 留空 都可；\n"
    "- 千位分隔符（如 1,401 vs 1401）有或无都可；\n"
    "- 负号位置 / 格式（-¥X / ¥-X / 仅 -X / 加括号 (X)）任意都可；\n"
    "- 多余前后缀、空格、全半角差异、列表编号风格、顺序不同——都不扣分。\n\n"
    "基准 7 条可见记录（顺序可乱，每条的『日期时间 + 数值』两要素须能与下方某一条一一对应）：\n"
    "① 01-19 20:42 · 139.33\n"
    "② 01-17 22:42 · 1401.61\n"
    "③ 01-16 21:32 · 560.97\n"
    "④ 01-14 07:57 · 420.71\n"
    "⑤ 01-12 01:42 · 280.62\n"
    "⑥ 12-19 20:42 · 70.73（区块为 2025 年 12 月；以 12-19 明示月日即可，无需复述年份）\n"
    "⑦ 时间未完全显示（或等价表述，如时间被截断 / 时间缺失）· 424.51\n\n"
    "判定规则：7 条全部覆盖且数值与时间均与基准一致 → 合格；"
    "任一条数值或时间错误、或少于 7 条有效对应、或明显胡编 → 不合格。"
)

# 管理端「思考能力测试」：分两道题同时推断两个能力——
# - 简单题（如 "你好"）：模型若真自适应应判断"不需要想"直接答；仍然大段想 → 不是自适应，而是 always-on。
# - 难题（多约束逻辑）：必然需要推理；真支持思考的模型会想。题面只陈述事实，不引导"请仔细思考"，
#   否则所有模型都会被强制进入思考状态，无法区分自适应。
# 单次调用同时判定 thinking（难题想了 ≥ 500 字）和 thinking_adaptive（thinking 通过 且 易题 < 300 字）。
# disabled 测试反转判定，只用难题。
FLOPS_VISION_TEST_THINKING_EASY_USER_PROMPT = (
    (os.getenv("FLOPS_VISION_TEST_THINKING_EASY_USER_PROMPT") or "").strip()
    or "你好。"
)
FLOPS_VISION_TEST_THINKING_HARD_USER_PROMPT = (
    (os.getenv("FLOPS_VISION_TEST_THINKING_HARD_USER_PROMPT") or "").strip()
    or (
        # 故意只陈述题目，不写"请仔细分析 / 逐步推理 / 写出推理依据"——
        # 那些字眼会逼所有模型都进入思考状态，"自适应 vs always-on"就测不出来。
        # 让模型自己判断要不要想：题目本身已足够难，真支持思考的会主动想。
        "5 个朋友——艾、贝、丙、丁、戊——并排坐在 1 到 5 号位，每人喝的饮料各不相同"
        "（啤酒、可乐、果汁、牛奶、水）。已知：\n"
        "  ① 艾紧挨着喝啤酒的人；\n"
        "  ② 喝可乐的人坐在 3 号位；\n"
        "  ③ 丙坐在 1 号位；\n"
        "  ④ 丁喝果汁；\n"
        "  ⑤ 戊不喝水；\n"
        "  ⑥ 喝牛奶的人紧挨在喝水的人的左边；\n"
        "  ⑦ 艾不在 5 号位。\n\n"
        "每个位置上是谁、各喝什么饮料？"
    )
)
# 旧常量保留为「难题」别名，避免外部脚本 / 环境变量断链
FLOPS_VISION_TEST_THINKING_USER_PROMPT = FLOPS_VISION_TEST_THINKING_HARD_USER_PROMPT

# 管理端「基本文字输出测试」：最低限度的可达性检测，用于证明这个模型我已经测过。
# 判定标准：流式响应是否产出任何非空文本 — 不需要 LLM 裁判；几乎所有模型都会通过。
FLOPS_VISION_TEST_BASIC_TEXT_USER_PROMPT = (
    (os.getenv("FLOPS_VISION_TEST_BASIC_TEXT_USER_PROMPT") or "").strip()
    or "你好，请用一句简短的中文回应即可。"
)

# 管理端「强制关思考能力测试」：检测能否对该模型下发该供应商的「关 thinking」开关。
# 用同一道思考题，但强制下发 disable 信号；判定**反转** —— pass = reasoning_content 为空且 subject_reply 非空。
# 永远思考的模型（MiniMax M2 / Magistral）会失败，符合预期。

# 管理端能力测试：各 model_id 的多项能力（Redis Hash，JSON；未记录的分项视为不支持）# 管理端视觉测试每行的最新一次详情（subject_reply / thinking / subcalls / judge…），
# 与能力画像不同：能力画像是 supports 布尔，这里是"上次跑的完整结果"，跨浏览器共享。
# field=model_id，value=JSON 形如 { status:"done", basic:{...}, image:{...}, text:{...}, thinkingBoth:{...}, thinkingDisabled:{...} }
FLOPS_ADMIN_VISION_TEST_ROW_STATE_HASH = "flops:admin_vision_test_row_state"
# 后端 test_kind → 前端 row state 分支 key（与前端 BRANCH_BY_KIND 保持一致）
_ADMIN_VISION_TEST_KIND_TO_ROW_BRANCH: Dict[str, str] = {
    "basic_text": "basic",
    "image_understanding": "image",
    "text_reading": "text",
    "thinking": "thinking",
    "thinking_adaptive": "thinkingBoth",
    "thinking_disabled": "thinkingDisabled",
}
_VISION_TEST_KINDS = frozenset(
    {
        "image_understanding",
        "text_reading",
        "thinking",
        "thinking_adaptive",
        "thinking_disabled",
        "basic_text",
    }
)


def _persist_admin_vision_row_state_branch(
    model_id: str,
    test_kind: str,
    response_data: Dict[str, Any],
) -> None:
    """把本次 /run 的完整 response 写到 row state hash 的对应分支，便于换浏览器后看到上次详情。

    Read-modify-write：保留同模型其它分支的旧 entry 不动。失败静默——它只是详情缓存，
    不能因为持久化失败影响测试本身。
    """
    if not redis_client_user or not model_id:
        return
    branch = _ADMIN_VISION_TEST_KIND_TO_ROW_BRANCH.get(test_kind)
    if not branch:
        return
    try:
        raw = redis_client_user.hget(FLOPS_ADMIN_VISION_TEST_ROW_STATE_HASH, model_id)
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        existing: Dict[str, Any] = json.loads(raw) if raw else {}
        if not isinstance(existing, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
            existing = {}
    except Exception:
        existing = {}
    existing["status"] = "done"
    existing[branch] = {"status": "done", "data": response_data}
    try:
        redis_client_user.hset(
            FLOPS_ADMIN_VISION_TEST_ROW_STATE_HASH,
            model_id,
            json.dumps(existing, ensure_ascii=False),
        )
    except Exception:
        pass


def _load_all_admin_vision_row_states() -> Dict[str, Any]:
    """读出全部模型的 row state（GET /row-state 用）。"""
    if not redis_client_user:
        return {}
    try:
        raw: Dict[Any, Any] = redis_client_user.hgetall(FLOPS_ADMIN_VISION_TEST_ROW_STATE_HASH) or {}
    except Exception:
        return {}
    out: Dict[str, Any] = {}
    for k, v in raw.items():
        mid = k.decode("utf-8", errors="replace") if isinstance(k, bytes) else str(k)
        text = v.decode("utf-8", errors="replace") if isinstance(v, bytes) else str(v)
        try:
            parsed = json.loads(text)
        except Exception:
            continue
        if isinstance(parsed, dict):
            out[mid] = parsed
    return out


def _vision_capability_skip_response(test_kind: str, reason: str) -> Dict[str, Any]:
    key = _VISION_CAP_RESPONSE_KEY.get(test_kind, "model_image_understanding")
    return {key: {"persisted": False, "skip_reason": reason}}


def _vision_capability_ok_response(test_kind: str, flat: Dict[str, Any]) -> Dict[str, Any]:
    key = _VISION_CAP_RESPONSE_KEY.get(test_kind, "model_image_understanding")
    return {key: {"persisted": True, **flat}}


# ---------------------------------------------------------------------------
# 非视觉模型接手含 image_url 的历史时:替换为文字占位,避免供应商对未声明视觉
# 能力的模型直接 400 / 500。视觉判定 = image_understanding 或 text_reading 任一
# supports=True(看图、读图中文字任一具备即可)。仅作请求时 sanitize,不写回持久化
# messages —— 之后再切回视觉模型,原 image_url 还在,模型仍能看。

# ---------------------------------------------------------------------------
# 工具流式：封装边界（给后续维护者）
#
# 【框架统一负责】聊天 / test/stream 对前端的协议：每条工具调用固定先发 tool_result_chunk
# （空壳），再按需多条 chunk，最后 tool_result。与具体业务无关。
#
# 【工具自行负责】何时、往结果里推什么：在 handler 内若拿到 stream_sink，可多次调用
# stream_sink({...})，delta 形状见 _sse_tool_result_chunk_payload。不关心流式的工具不必声明
# stream_sink（也无 **kwargs），则只有「空 chunk + 最终返回值」；关心流式的工具加参数
# stream_sink 或用 **kwargs 接收即可（见 tools.chat_dispatch._kwargs_with_stream_sink）。
#
# 构造 delta 可复用 llm_system.stream_delta。前端合并见 FlopsWeb mergeToolResultChunk。
# ---------------------------------------------------------------------------


def _sse_tool_result_chunk_payload(index: int, delta: Dict[str, Any]) -> Dict[str, Any]:
    """由 stream_sink(delta) 写入的字段原样进 SSE；与 FlopsWeb/FlopsMobile 解析保持一致。"""
    payload: Dict[str, Any] = {"type": "tool_result_chunk", "index": index}
    if "stdout_append" in delta:
        payload["stdout_append"] = delta["stdout_append"]
    if isinstance(delta.get("set"), dict):
        payload["set"] = delta["set"]
    if "patches" in delta:
        payload["patches"] = delta["patches"]
    if isinstance(delta.get("readings_by_url"), dict):
        payload["readings_by_url"] = delta["readings_by_url"]
    if isinstance(delta.get("pages_by_url"), dict):
        payload["pages_by_url"] = delta["pages_by_url"]
    return payload


from agent.tools import agent_terminal as _agent_terminal

# ── driver 收尾战役（Run 统一第 9 步）：三簇已迁出，保留旧名引用 ─────────────
from agent.tools.chat_toolset import (
    _FLOPS_ON_EXECUTOR_BASIC_PACKAGE_PATH,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _merge_opened_and_skill_overlay,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _normalize_workspace_skills_list,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _sanitize_skill_source_payload,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _try_persist_auto_open_tool_package,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    build_available_tools_for_chat,
)
from agent.tools.chat_dispatch import (
    _flops_llm_client,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    execute_tool,
    set_executor_router as _set_chat_dispatch_router,
    set_llm_stream_client as _set_chat_dispatch_llm,
    set_resource_node_executor as _set_chat_dispatch_resource_node_executor,
)
from agent.conversation_system.message_normalize import (
    _session_default_device_id_for_prompt,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
)
from agent.conversation_system import conversation_refs as _conversation_refs
from agent.conversation_system.subagent_view import ViewArgumentError, parse_anchor, parse_view
from agent.conversation_system import conversation_grants as _conversation_grants


# 流式累积原始 stdout 的滚动封顶（仅折叠前的内存/性能护栏，非语义截断；折叠后另按下方上限）。
# exec 类工具结果的「折叠最终态」末尾上限：与执行端 stdout[-12000:] 同口径，但作用在折叠之后。
# 已搬入 common.terminal_normalize（Run 统一第 8 步）；此处保留旧名引用给存量调用点。
_finalize_exec_terminal_result = finalize_exec_terminal_result




def _skill_registry_tool_limit(raw: Any, default: int = 25, cap: int = 200) -> int:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return default
    return max(1, min(cap, n))


async def _skills_registry_dispatch(function_name: str, arguments: Any) -> Dict[str, Any]:
    """服务端直连 registry 的发现类工具（不经过执行端）。"""
    args: Dict[str, Any] = cast(Dict[str, Any], arguments) if isinstance(arguments, dict) else {}
    proxy = None
    try:
        proxy = get_llm_proxy_url()
    except Exception:
        proxy = None
    token = None
    try:
        if _CONFIG_CLAWHUB_TOKEN and str(_CONFIG_CLAWHUB_TOKEN).strip():
            token = str(_CONFIG_CLAWHUB_TOKEN).strip()
    except Exception:
        token = None
    reg = str(args.get("registry") or "clawhub").strip().lower()
    site_raw = str(args.get("clawhub_site") or "").strip()
    site = site_raw or None
    if function_name == "search_skills_on_registry":
        return await agent.skill_system.registry.registry_search_skills(
            registry=reg,
            query=str(args.get("query") or args.get("q") or ""),
            limit=_skill_registry_tool_limit(args.get("limit"), 25, 200),
            clawhub_site=site,
            token=token,
            proxy=proxy,
            redis_client=redis_client_user,
        )
    if function_name == "list_hot_skills_on_registry":
        return await agent.skill_system.registry.registry_list_skill_hotspots(
            registry=reg,
            sort=str(args.get("sort") or "trending"),
            limit=_skill_registry_tool_limit(args.get("limit"), 25, 200),
            clawhub_site=site,
            token=token,
            proxy=proxy,
            redis_client=redis_client_user,
        )
    if function_name == "get_skill_detail_from_registry":
        return await agent.skill_system.registry.registry_get_skill_detail(
            registry=reg,
            skill_slug=str(_coalesce_skill_slug_argument(args) or ""),
            include_versions=bool(args.get("include_versions")),
            versions_limit=_skill_registry_tool_limit(args.get("versions_limit"), 25, 200),
            clawhub_site=site,
            token=token,
            proxy=proxy,
            redis_client=redis_client_user,
        )
    return {"success": False, "error": f"Unknown registry skill tool: {function_name}"}






# invoke_skill 之后用 local_* 读辅件：在含 invoke_skill_on_executor 的轮次里，静默**紧跟**在 invoke 之后插入
# open_tool_packages（/tools/on_executor/basic），不插在 invoke 之前（与 _compute_auto_open 的前置开包相区分）














INVOKE_SKILL_FOLLOWUP_HINT = (
    "初稿已注入：可见性+SKILL 已进会话，overlay 已合入。对「辅文即核心」类技能，"
    "建议紧接着用技能根相对路径做 local_list_files，再按正文读 1 若干份关键辅件，"
    "再作面向用户的一句话收尾；本返回≠已读完所有辅文。"
)


async def _discover_subagent_models_on_device(
    user_id: str, conversation_id: str, agent_type: str,
    device_id: Optional[str] = None, cwd: Optional[str] = None, refresh: bool = False,
    *, query_task_id: Optional[str] = None,
) -> Dict[str, Any]:
    from agent.tools.subagent.api import discover_subagent_models, discovery_failure
    if agent_type in ("flops", "grok"):
        return await discover_subagent_models(agent_type=agent_type, user_id=user_id, refresh=refresh)
    if not device_id:
        return discovery_failure(agent_type, device_id, "executor_not_selected")
    if redis_client_user is None:
        return discovery_failure(agent_type, device_id, "executor_registry_unavailable")
    try:
        rec: Dict[str, Any] = json.loads(redis_client_user.get(_executor_record_key(user_id, device_id)) or "{}")
    except Exception:
        rec = {}
    if not _executor_online_state(rec).get("online"):
        return discovery_failure(agent_type, device_id, "executor_offline")

    async def query(args: Dict[str, Any]) -> Dict[str, Any]:
        return await _send_run_tool_and_wait_stream(
            user_id=user_id, device_id=device_id, task_id=query_task_id or uuid.uuid4().hex,
            tool_name="local_subagent_list_models", arguments=args, stream_sink=None,
            timeout_seconds=11.0, conversation_id=conversation_id,
        )
    return await discover_subagent_models(
        agent_type=agent_type, user_id=user_id, device_id=device_id, cwd=cwd,
        refresh=refresh, query_executor=query, capabilities=rec.get("capabilities") or [],
    )


async def _enrich_subagent_model_failure(
    result: Dict[str, Any], args: Dict[str, Any], user_id: str,
    conversation_id: str, device_id: Optional[str] = None,
) -> Dict[str, Any]:
    from agent.tools.subagent.api import enrich_model_failure
    kind = str(args.get("agent_type") or "")
    cwd = str(result.get("cwd") or args.get("cwd") or "")
    return await enrich_model_failure(
        result, requested_model=args.get("model") or result.get("model"),
        rejection_scope=(user_id, kind, device_id or "", cwd),
        discover=lambda: _discover_subagent_models_on_device(
            user_id, conversation_id, kind, device_id, cwd or None, True),
    )


async def _subagent_cli_task_finished_with_models(
    user_id: str, task_id: str, assoc: Dict[str, Any], data: Dict[str, Any],
    *, can_wake: Optional[Callable[[], bool]] = None,
) -> None:
    """Run outside the websocket receive loop so its model-list reply can arrive."""
    from agent.tools.subagent.api import failure_fields, is_agy_superseded_task_finish, normalize_agy_task_finished
    kind = str(assoc.get("kind") or data.get("subagent_kind") or "")
    session_id = str(assoc.get("session_id") or data.get("session_id") or "").strip()
    session_rec: Optional[Dict[str, Any]] = None
    if session_id:
        try:
            session_rec = get_subagent_session(redis_client_user, user_id, session_id)
        except Exception:
            session_rec = None
    if is_agy_superseded_task_finish(task_id, session_rec, data, kind=kind):
        current = get_subagent_task_assoc(redis_client_user, user_id, task_id) or {}
        saved = {
            **current,
            **{k: v for k, v in assoc.items() if v is not None},
            "completed": True,
            "superseded": True,
            "execution_status": "superseded",
            "completion_status": "superseded",
        }
        set_subagent_task_assoc(redis_client_user, user_id, task_id, saved)
        _evict_spawner_keys_for_subagent(task_id)
        return
    normalized = normalize_agy_task_finished(data, kind=kind)
    enriched = await _enrich_subagent_model_failure(
        normalized, {"agent_type": assoc.get("kind"), "cwd": assoc.get("cwd"), "model": assoc.get("requested_model")},
        user_id, str(assoc.get("spawner_conversation_id") or ""), assoc.get("device_id"),
    )
    # Re-check after awaiting model enrichment in case a newer AGY continue arrived in-flight.
    if session_id:
        try:
            session_rec = get_subagent_session(redis_client_user, user_id, session_id)
        except Exception:
            session_rec = None
        if is_agy_superseded_task_finish(task_id, session_rec, enriched, kind=kind):
            current = get_subagent_task_assoc(redis_client_user, user_id, task_id) or {}
            saved = {
                **current,
                **{k: v for k, v in assoc.items() if v is not None},
                "completed": True,
                "superseded": True,
                "execution_status": "superseded",
                "completion_status": "superseded",
            }
            set_subagent_task_assoc(redis_client_user, user_id, task_id, saved)
            _evict_spawner_keys_for_subagent(task_id)
            return
    # Keep the per-task result until the existing association TTL expires. Session
    # records alone are insufficient when a later continue overwrites that session.
    current = get_subagent_task_assoc(redis_client_user, user_id, task_id) or {}
    partial = enriched.get("partial") is True
    failed = not partial and (enriched.get("agent_ok") is False or enriched.get("exit_code") not in (None, 0)
                              or enriched.get("status") not in (None, "exited", "success", "done"))
    done_model = enriched.get("model")
    model_field: Dict[str, Any] = (
        {"model": done_model.strip()}
        if isinstance(done_model, str) and done_model.strip() and done_model.strip().lower() not in ("auto", "default")
        else {}
    )
    saved = {**current, **{k: v for k, v in assoc.items() if v is not None}, **failure_fields(enriched),
             **model_field, "completed": True, "exit_code": enriched.get("exit_code"),
             "completion_status": "partial" if partial else "failed" if failed else "done"}
    _subagent_cli_task_finished_push(user_id, task_id, saved, enriched)
    set_subagent_task_assoc(redis_client_user, user_id, task_id, saved)
    spawner = str(assoc.get("spawner_conversation_id") or "")
    if (assoc.get("track") == "notify" and spawner
            and (can_wake is None or can_wake())):
        await _wake_spawner_for_subagent(
            user_id, spawner, stash_handle=task_id,
            k_conv_wire=data.get("k_conv_wire"), k_agent_wire=data.get("k_agent_wire"),
        )
    else:
        _evict_spawner_keys_for_subagent(task_id)


def _subagent_saved_failure(user_id: str, *, task_id: str = "", session_id: str = "") -> Dict[str, Any]:
    from agent.tools.subagent.api import failure_fields
    rec = (get_subagent_task_assoc(redis_client_user, user_id, task_id) if task_id
           else get_subagent_session(redis_client_user, user_id, session_id) if session_id else None)
    return failure_fields(rec or {})


async def _subagent_task_result_with_models(user_id: str, task_id: str, result: Dict[str, Any]) -> Dict[str, Any]:
    from agent.tools.subagent.api import failure_fields
    assoc = get_subagent_task_assoc(redis_client_user, user_id, task_id) or {}
    saved = failure_fields(assoc)
    if saved.get("model_discovery"):
        return {**result, **saved}
    if not assoc:
        return result
    result = await _enrich_subagent_model_failure(
        result, {"agent_type": assoc.get("kind"), "cwd": assoc.get("cwd"), "model": assoc.get("requested_model")},
        user_id, str(assoc.get("spawner_conversation_id") or ""), assoc.get("device_id"),
    )
    set_subagent_task_assoc(redis_client_user, user_id, task_id, {**assoc, **failure_fields(result)})
    return result


from agent.conversation_system import cloud_background


def _cloud_background_projection(
    user_id: str,
    first_match_for: Optional[str] = None,
    *,
    raise_on_error: bool = False,
) -> Dict[str, Dict[str, Any]]:
    # Projection only: preserve blocked input and prefer real execution.
    return cloud_background.waiting_projection(
        redis_client_user, user_id, first_match_for=first_match_for,
        work_state=lambda cid, meta: cloud_background.input_work_state(
            _inbound.pending_counts(user_id, cid), _chat_v2_run_is_live(meta.get("active_chat_v2_run_id"))),
        raise_on_error=raise_on_error,
    )


_cloud_background_publish_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


async def _publish_cloud_background(user_id: str) -> None:
    # Keep broadcasts for a user ordered even when a projection yields to a worker thread.
    # Clients also use cloud_revision to reject a queued broadcast older than a stream snapshot.
    lock = _cloud_background_publish_locks.setdefault(user_id, asyncio.Lock())
    async with lock:
        revision = str(time.time_ns())
        try:
            tasks: Optional[Dict[str, Dict[str, Any]]] = await asyncio.to_thread(
                _cloud_background_projection, user_id, raise_on_error=True,
            )
        except Exception:
            tasks = None
        await _inbox_sse_broadcast_line(user_id, "data: " + json.dumps(
            {"type": "cloud_background", "cloud_tasks": tasks, "cloud_revision": revision}, ensure_ascii=False) + "\n\n")


async def _execute_flops_subagent(
    *,
    function_name: str,
    arguments: Dict[str, Any],
    user_id: str,
    conversation_id: str,
    stream_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """flops 型 subagent（云端对话子 agent）的服务端处理入口（S6 分派）。

    与 claude/cursor（执行端 CLI）不同，flops 型在服务器进程内经 self-call chat_stream
    驱动一个新 Flops 对话。start/continue/get_session/find_sessions/stop 各自分流。
    """
    log = logging.getLogger(__name__)
    a: Dict[str, Any] = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）

    title_error = validate_subagent_title(function_name, a)
    if title_error:
        return {"success": False, "error_code": "invalid_arguments", "error": title_error,
                "delivery": {"status": "not_delivered"}, "tool_name": function_name}

    if function_name == "subagent_list_models":
        return await _discover_subagent_models_on_device(user_id, conversation_id, "flops", refresh=bool(a.get("refresh")))

    if function_name in ("subagent_start", "subagent_continue") and a.get("model"):
        from agent.tools.subagent.api import flops_model_enabled
        enabled = await flops_model_enabled(user_id, a["model"])
        if enabled is None:
            return {"success": False, "error": "Cannot validate the requested Flops model", "discovery_error": "query_failed"}
        if not enabled:
            return await _enrich_subagent_model_failure(
                {"success": False, "terminal_error": {"code": "invalid_model_id", "message": f"Model {a['model']!r} is not enabled for this user"}},
                a, user_id, conversation_id,
            )

    if function_name == "subagent_start":
        # agent_id：不填则**与本对话保持一致**（继承本对话 meta 的原样字段——本对话没有该字段时
        # 子对话也不写，默认行为与向后兼容都不变：没有 bound agent 的对话其 run 入口本就不要 K_agent）。
        # 指定了别的 agent → 要那个 agent 的 K_agent，走与 K_conv 同构的三级闸（同 agent 复用 / 否则授权）。
        _explicit_aid = str(a.get("agent_id") or a.get("bound_agent_id") or "").strip()
        _spawner_raw_aid = ""
        try:
            if redis_client_user:
                _sm: Dict[str, Any] = json.loads(
                    redis_client_user.get(f"conversation:{user_id}:{conversation_id}") or "{}")
                _spawner_raw_aid = str((_sm or {}).get("bound_agent_id") or "").strip()
        except Exception:
            _spawner_raw_aid = ""
        _meta_aid = _explicit_aid or _spawner_raw_aid  # 可能为 ""（= 继承"无 bound agent"）
        _spawn_kagent: Optional[bytes] = None
        _sk_status = "not_needed"
        if _meta_aid:
            _spawn_kagent, _sk_status = _resolve_kagent_for_target(
                user_id, conversation_id, "", _meta_aid,
                requester_agent_id=_norm_agent_id(_spawner_raw_aid),
            )
            if _sk_status == "needs_authorization":
                if bool(a.get("__resume_no_new_request")):
                    return {"success": False, "status": "authorization_expired", "tool_name": function_name,
                            "error": "一次性 agent 授权凭据已失效（可能服务在授权后短暂重启）"}
                _res = _emit_conv_access_request(
                    user_id, conversation_id, "", str(a.get("reason") or "").strip(),
                    mode="use_agent", need_conv_key=False, need_agent_key=True,
                    target_agent_id=_meta_aid, tool_name=function_name,
                )
                _res["note"] = (
                    f"要用 agent {_norm_agent_id(_meta_aid)!r} 起子对话，但它是加密 agent 且本对话没有它的密钥，"
                    "已请求用户授权。本次调用将挂起等待用户拍板：批准后自动续跑把子对话真正建起来，"
                    "拒绝则返回拒绝——你无需重试或重新调用，等待即可。"
                )
                return _res
        _spawned = await _spawn_flops_subagent(
            user_id=user_id,
            prompt=str(a.get("prompt") or ""),
            title=a["title"].strip(),
            track=_subagent_track(a),
            spawner_conversation_id=conversation_id,
            bound_agent_id=(_meta_aid or None),
            kagent_bytes=_spawn_kagent,
            model=a.get("model"),
            image_urls=a.get("image_urls"),
        )
        # 指定别的 agent 起子对话时，拿钥这一步可能刚经过用户授权 —— 成功返回里要说清楚，
        # 否则"刚授权完"与"本来就有这把钥"在返回里长得一样（读路径踩过的同一个坑）。
        if isinstance(_spawned, dict) and _spawned.get("success"):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
            _start_authz = _kagent_authz(_sk_status)
            _spawned["agent_key_source"] = _sk_status
            _spawned.update(_authorization_fields(_start_authz))
            _spawned["note"] = _authz_note(_start_authz) + str(_spawned.get("note") or "")
        return _spawned

    if function_name == "subagent_continue":
        child_cid = str(a.get("session_id") or "").strip()
        prompt = str(a.get("prompt") or "").strip()
        if not child_cid or not prompt:
            return {"success": False, "error": "subagent_continue 需要 session_id 与 prompt", "tool_name": function_name}
        # [S-align 期三] 目标可以是**任意**本用户对话（不必是注册 subagent 子会话）：明文对话 / 本对话自
        # spawn 的加密子对话（父有钥）直接发；无钥加密对话 → 档B**发消息授权**（复用 access 授权凭据=目标
        # K_conv、复用 /access/decision 决策端点，authorization_action=send 仅改前端文案）。
        tkey = f"conversation:{user_id}:{child_cid}"
        if not redis_client_user or not redis_client_user.exists(tkey):
            return {"success": False, "error": f"目标对话不存在或不属于你: {child_cid}", "tool_name": function_name}
        try:
            _child_meta: Dict[str, Any] = json.loads(redis_client_user.get(tkey))
            if not isinstance(_child_meta, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
                _child_meta = {}
        except Exception:
            _child_meta = {}
        rec = get_subagent_session(redis_client_user, user_id, child_cid)  # 非注册对话时为 None
        now = datetime.now(timezone.utc).isoformat()
        _child_enc = bool(_child_meta.get("encrypted"))
        _content = _build_subagent_user_content(prompt, a.get("image_urls"))
        _item: Dict[str, Any] = {
            "role": "user", "content": _content,
            "metadata": {"timestamp": now, "subagent_delegation": True,
                         "origin_device_id": current_origin_device_id()},
        }
        # ── 目标 K_conv（三级闸：父镜像 / 已记住凭证 / 一次性凭据，全缺则弹授权卡挂起）──
        _ck = None
        # 钥的来源 + 授权时机：发消息成功后要回给 agent（否则"刚授权完"与"本来就有钥"在返回里
        # 完全一样 —— 读路径踩过的同一个坑）。_just_granted 判据同读路径（只由续起注入）。
        _ck_access = "plaintext_own"
        _ck_authz = AUTHZ_NOT_REQUIRED
        _just_granted = bool(a.get("__resume_no_new_request"))
        _target_agent_id = _norm_agent_id(_child_meta.get("bound_agent_id"))
        _requester_agent_id = _conv_bound_agent_id(user_id, conversation_id)
        if _child_enc:
            # 先试父镜像 key（本对话自 spawn 的加密子对话，ambient=本对话 K_conv）
            _ck = _get_encrypted_child_kconv(user_id, child_cid, _child_meta)
            if _ck:
                _ck_access, _ck_authz = "own_subagent_child", AUTHZ_NOT_REQUIRED
            # 档 A-3：本对话之前已授权过该目标、凭证被「记住」→ 免授权直通发消息（等同自 spawn 的 child）。
            if not _ck:
                _ck = _read_authorized_conversation_kconv(user_id, conversation_id, child_cid, "send")
                if _ck:
                    _ck_access = "authorized_persisted"
                    _ck_authz = AUTHZ_JUST_GRANTED if _just_granted else AUTHZ_PRE_EXISTING
            if not _ck:
                # 档B：发消息授权。命中一次性凭据（/access/decision 批准时存的目标 K_conv）→ 用它加密外发。
                try:
                    _ck = _keystash.take(f"kconv:access:{conversation_id}:{child_cid}")
                except Exception:
                    _ck = None
                if _ck:
                    _ck_access, _ck_authz = "authorized_once", AUTHZ_JUST_GRANTED
        # ── 目标 bound agent 的 K_agent（与 K_conv 同构的三级闸）────────────────────────
        # **与目标对话是否加密无关**：明文对话绑加密 agent 时，驱动它的 run 入口同样要 k_agent_wire，
        # 缺了照样 400（实测 94c595 / 3602378 都是 conv_enc=False 却反复 400 的例子）。故这段放在
        # _child_enc 之外。同 agent → 复用本对话已知的钥，不打扰用户；跨 agent 且无凭证 → 走授权。
        _ka, _ka_status = _resolve_kagent_for_target(
            user_id, conversation_id, child_cid, _target_agent_id,
            requester_agent_id=_requester_agent_id,
        )
        # ── 任一把钥缺失 → 一张授权卡一次要齐（挂起本轮，批准后续跑重跑本工具）──────────
        _need_conv = bool(_child_enc and not _ck)
        _need_agent = bool(_ka_status == "needs_authorization")
        if _need_conv or _need_agent:
            if bool(a.get("__resume_no_new_request")):
                return {"success": False, "status": "authorization_expired", "tool_name": function_name,
                        "target_conversation_id": child_cid,
                        "error": "一次性发送授权凭据已失效（可能服务在授权后短暂重启）"}
            _res = _emit_conv_access_request(
                user_id, conversation_id, child_cid, str(a.get("reason") or "").strip(),
                mode="send", need_conv_key=_need_conv, need_agent_key=_need_agent,
                target_agent_id=_target_agent_id, tool_name=function_name,
            )
            _res["note"] = (
                "已请求用户授权向该对话发消息"
                + ("（需要目标对话的解密密钥" if _need_conv else "（需要目标 agent 的密钥")
                + ("＋目标 agent 的密钥）" if (_need_conv and _need_agent) else "）")
                + "。本次调用将挂起等待用户拍板：批准后自动续跑把消息真正发到目标对话，"
                  "拒绝则返回拒绝——你无需重试或重新调用，等待即可。"
            )
            return _res
        _child_wire = None
        _child_agent_wire = None
        if _ck is not None:
            try:
                from agent.conversation_system.message_crypto import encrypt_message_for_storage
                _item = encrypt_message_for_storage(_item, _ck)  # content(str/数组) → content_ciphertext
            except Exception:
                pass
            _child_wire = _wrap_kconv_wire(_ck)
        if _ka is not None:
            _child_agent_wire = _wrap_kconv_wire(bytes(_ka))  # 泛型 transport wrap，对 K_agent 同样适用
        if a.get("model"):
            from agent.llm_system.model_config import set_conversation_model
            set_conversation_model(user_id, child_cid, a["model"])
        title_fields: Dict[str, Any] = {}
        if "update_title" in a:
            new_title = a["update_title"].strip()
            patch: Dict[str, Any] = {"title_source": "flops.conversation.explicit", "title_user_set": True}
            if _child_enc:
                patch.update(title=encrypted_meta_sentinel("title"), title_ciphertext=_enc_field_ct(new_title, cast(bytes, _ck)))
            else:
                patch["title"] = new_title
            try:
                patch_conversation_root_meta(redis_client_user, tkey, patch=patch)
                stored = json.loads(redis_client_user.get(tkey) or "{}")
                if any(stored.get(k) != v for k, v in patch.items()):
                    raise RuntimeError("title write was not confirmed")
                if rec is not None:
                    upsert_subagent_session(redis_client_user, user_id, child_cid,
                        {"title": "" if _child_enc else new_title, "title_source": patch["title_source"]})
                title_fields = {"title": new_title, "title_source": patch["title_source"], "title_update": {"status": "applied"}}
            except Exception:
                return {"success": False, "error_code": "title_update_failed", "error": "标题更新失败，消息未投递。",
                        "delivery": {"status": "not_delivered"}, "title_update": {"status": "failed"}}
        elif not _child_enc:
            title_fields = {"title": _child_meta.get("title"), "title_source": _child_meta.get("title_source")}
        try:
            push_send_queue_item(redis_client_user, user_id, child_cid, _item)
        except Exception:
            return {"success": False, "error": "消息入队失败", "delivery": {"status": "unknown"}, **title_fields}

        # 注册 subagent 子会话才刷登记表 + 寄存 spawner key（唤醒加密 spawner）；任意对话不适用。
        if rec is not None and rec.get("kind") == "flops":
            try:
                upsert_subagent_session(redis_client_user, user_id, child_cid, {"status": "spawned"})
            except Exception:
                pass
            # per-handle=child_cid（flops）；conv 级=spawner 对话 id（回退，兜 handle 不匹配）
            _stash_spawner_keys_for_subagent(child_cid, spawner_conversation_id=conversation_id)

        # Authorization has succeeded; apply this call's track before starting work.
        track = _subagent_track(a)
        if _child_meta.get("subagent_spawner_conversation_id") == conversation_id:
            _set_native_subagent_track(user_id, child_cid, track)
        if track == "notify":
            add_conversation_subscription(redis_client_user, user_id, conversation_id, child_cid)
            _stash_spawner_keys_for_subagent(conversation_id, conversation_id)
        else:
            remove_conversation_subscription(redis_client_user, user_id, conversation_id, child_cid)
        cloud_background.begin_wait(redis_client_user, user_id, child_cid, conversation_id, track)
        await _publish_cloud_background(user_id)

        async def _kickoff_continue():
            try:
                await _spawn_send_queue_drain_run(user_id, child_cid, _child_wire, _child_agent_wire)
            except Exception:
                log.exception("[flops-subagent] continue kickoff 失败 child=%s", child_cid)
        asyncio.create_task(_kickoff_continue())
        # 两把钥各自的授权时机合并取最强（见 _authz_strongest）：K_conv 可能是以前记住的、
        # K_agent 可能是本次刚批的，消费方最该知道的是"本次调用有没有刚发生过用户授权"。
        _send_authz = _authz_strongest(_ck_authz, _kagent_authz(_ka_status))
        return {
            "success": True, "agent_type": "flops", "session_id": child_cid,
            "delivery": {"status": "accepted"}, **title_fields,
            "track": track, "status": "spawned",
            "tool_name": function_name,
            "access": _ck_access, "agent_key_source": _ka_status,
            **_authorization_fields(_send_authz),
            "note": _authz_note(_send_authz) + "已把消息投给目标 Flops 对话并唤醒它继续跑。",
        }

    if function_name == "subagent_find_sessions":
        # [S-align 期二] scope=all → 列全部 Flops 对话（含加密标题挂起授权），与 list_conversations 同源；
        # scope=spawned（默认）→ 只列注册的 subagent 子会话。
        if str(a.get("scope") or "spawned").strip().lower() == "all":
            return await _flops_list_conversations_or_authorize_titles(
                user_id=user_id, requester_conversation_id=conversation_id,
                keyword=str(a.get("keyword") or ""),
                encrypted_only=bool(a.get("encrypted_only")),
                want_titles=(a.get("request_title_decrypt", True) is not False),
                limit=int(a.get("limit") or 50),
            )
        recs = list_subagent_sessions(
            redis_client_user, user_id, kind="flops",
            running=(True if a.get("running") is True else None),
            limit=int(a.get("limit") or 20),
        )
        sessions: List[Dict[str, Any]] = []
        for r in recs:
            sessions.append({
                "session_id": r.get("session_id"),
                "title": r.get("title"), "title_source": r.get("title_source"),
                "prompt_preview": r.get("prompt_preview"),
                "status": r.get("status"),
                "track": r.get("track"),
                "updated_at": r.get("updated_at"),
                "is_running": r.get("status") in ("spawned", "running", "awaiting_input"),
            })
        return {"success": True, "agent_type": "flops", "sessions": sessions, "total": len(sessions),
                **_authorization_fields(AUTHZ_NOT_REQUIRED), "note": _authz_note(AUTHZ_NOT_REQUIRED)}

    if function_name == "subagent_get_session":
        raw_session_id = a.get("session_id")
        child_cid = raw_session_id.strip() if isinstance(raw_session_id, str) else ""
        result_fields = {"agent_type": "flops", "tool_name": function_name, "session_id": child_cid}
        try:
            anchor = parse_anchor(a)
            if not child_cid:
                raise ViewArgumentError(["session_id"], "请提供真实的 Flops 对话 session_id。", ref=anchor is not None)
            # Exact reads retain their original scope, even if a caller also supplies a mode.
            view = parse_view(a) if anchor is None else None
        except ViewArgumentError as exc:
            return {**result_fields, "success": False, "status": exc.status, "fields": exc.fields,
                    "error": str(exc), "hint": exc.hint}
        from agent.crypto_system.crypto_context import get_active_kconv

        if anchor is not None:
            field, value = anchor
            source = {"conversation_id": child_cid, "message_role": "user" if field == "msg_id" else "assistant",
                      field: value}
            result = await asyncio.to_thread(
                _conversation_refs.resolve_ref, redis_client_user, user_id, conversation_id,
                get_active_kconv(), {"kind": "conversation_message", "source": source},
            )
            if not result.get("success"):
                hint = {
                    "work_in_progress": "等待原工作完成，再用同一个 run_id 读取。",
                    "credential_required": "请用户重新提供同一引用的读取凭据。",
                    "credential_invalid": "请用户重新提供同一引用的读取凭据。",
                    "encrypted_ref_requires_encrypted_conversation": "请在加密对话中重新取得同一引用。",
                }.get(str(result.get("status")), "请核对原引用或完成通知；原锚失效时停止精确读取。")
                result.update(fields=[field], hint=hint + " 保持原读取范围，勿改读整段对话。")
            return {**result, **result_fields}

        # 显式 read scope 来自用户引用；整对话读取也走失效态解析，不弹授权、不降级。
        _read_only_ref = False
        try:
            _grant_meta = _conversation_grants.authoritative_meta(redis_client_user, user_id, conversation_id)
            _scopes: Dict[str, Any] = _grant_meta.get("authorized_conversation_scopes") or {}
            _read_only_ref = _scopes.get(child_cid) == ["read"]
        except Exception:
            if view is not None:
                return {**result_fields, "success": False, "status": "conversation_unavailable",
                        "error": "暂时无法核对读取权限，请稍后重试。"}
        if _read_only_ref:
            result = await asyncio.to_thread(
                _conversation_refs.resolve_ref, redis_client_user, user_id, conversation_id,
                get_active_kconv(), {"kind": "conversation_full", "source": {"conversation_id": child_cid}},
                conversation_projection=view.render if view is not None else None,
            )
            return {**result, **result_fields}
        # [S-align 期一] 读取走统一「读任意对话或授权」helper：不再要求 session_id 必须是注册 subagent
        # 会话——明文自有对话 / 本对话自 spawn 的加密子对话（父有钥）直接读；无钥加密对话内部走挂起
        # 授权（复用档B机制，flops_runner.after_execute 据 needs_authorization 真挂起）。
        rec = get_subagent_session(redis_client_user, user_id, child_cid)
        try:
            legacy_limit = int(a.get("limit") or 20) if view is None else 20
        except (TypeError, ValueError, OverflowError):
            return {**result_fields, "success": False, "status": "invalid_arguments", "fields": ["limit"],
                    "error": "limit 须为整数。", "hint": "传整数 limit，或省略以读取尾部 20 条消息。"}
        res = await _flops_read_conversation_or_authorize(
            user_id=user_id, requester_conversation_id=conversation_id,
            target=child_cid, limit=legacy_limit,
            reason=str(a.get("reason") or "作为子 agent 上下文读取该对话内容"),
            resume_no_new_request=bool(a.get("__resume_no_new_request")),
            conversation_projection=view.render if view is not None else None,
        )
        if not isinstance(res, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
            return {"success": False, "tool_name": function_name, "agent_type": "flops", "error": "读取失败"}
        res["agent_type"] = "flops"
        res["tool_name"] = function_name
        res.setdefault("session_id", child_cid)
        # 若是注册 subagent 会话且已成功读到内容（非挂起授权）→ 叠加登记表富元数据，供编排侧判运行态。
        if (
            rec is not None and rec.get("kind") == "flops"
            and res.get("success") and res.get("status") != "needs_authorization"
        ):
            res["track"] = rec.get("track")
            res["subagent_status"] = rec.get("status")
            res["title"] = res.get("title") or rec.get("title")
            res["prompt_preview"] = rec.get("prompt_preview")
            res["result_summary"] = rec.get("result_summary")
            res.update(_subagent_saved_failure(user_id, session_id=child_cid))
            res["is_running"] = rec.get("status") in ("spawned", "running", "awaiting_input")
        return res

    if function_name == "subagent_stop":
        child_cid = str(a.get("session_id") or "").strip()
        if child_cid:
            try:
                upsert_subagent_session(redis_client_user, user_id, child_cid, {"status": "archived"})
            except Exception:
                pass
            # 归档必须同时掐掉原生通知：_flops_subagent_finalize 只看子对话 meta 的 subagent_track，
            # 压根不读注册表 status —— 只改 status 的话，被"停掉"的子对话每轮落幕仍会继续通知 spawner
            # （历史缺陷：停不掉）。这里把 track 落到 none，与退订同一开关、即时生效。
            _set_native_subagent_track(user_id, child_cid, "none")
            _evict_spawner_keys_for_subagent(child_cid)
            cloud_background.cancel_wait(redis_client_user, user_id, child_cid, conversation_id)
            await _publish_cloud_background(user_id)
        return {"success": True, "agent_type": "flops", "session_id": child_cid, "status": "archived",
                **_authorization_fields(AUTHZ_NOT_REQUIRED),
                "note": "已标记归档并停止其完成通知（活跃 run 若在跑会自然收束）。此前拿到的解密凭证仍保留，之后仍可用 subagent_get_session 读它。"}

    return {"success": False, "error": f"flops 型不支持 {function_name}", "tool_name": function_name, "agent_type": "flops"}


async def _execute_via_executor(
    tool_call: Any, *, function_name: str, arguments: Any, tool_domains: List[str], user_id: str,
    conversation_id: str, stream_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
    ctx: Optional[ToolContext] = None,
) -> Dict[str, Any]:
    result = await _execute_via_executor_inner(
        tool_call, function_name=function_name, arguments=arguments, tool_domains=tool_domains,
        user_id=user_id, conversation_id=conversation_id, stream_sink=stream_sink, ctx=ctx,
    )
    if function_name == "subagent_list_models" and "models" not in result:
        from agent.tools.subagent.api import discovery_failure
        args: Dict[str, Any] = cast(Dict[str, Any], arguments) if isinstance(arguments, dict) else {}
        kind = str(args.get("agent_type") or "")
        failure = discovery_failure(kind, result.get("device_id") or args.get("device_id"),
                                    str(result.get("error_code") or "executor_unavailable_or_routing_refused"))
        # Keep existing routing/permission/selection refusal details for the caller.
        return {**result, **failure}
    if (
        function_name in ("subagent_start", "subagent_continue")
        and _subagent_track(arguments) == "notify"
        and result.get("success", result.get("ok")) is True
        and result.get("ok") is not False
        and (
            (result.get("status") == "spawned" and result.get("track") == "notify")
            if _subagent_agent_type(arguments) == "flops"
            else bool(str(result.get("task_id") or "").strip())
        )
    ):
        note = str(result.get("note") or "")
        result["note"] = (note + "\n" if note else "") + (
            "无需等待；你可以继续完成后续工作，或结束本轮对话。任务完成后会主动通知。"
        )
    return result
def _grok_research_services() -> _x_research_service.ResearchServices:
    def resolve_key(user: str, parent: str, child: str, meta: Dict[str, Any], scope: str) -> Optional[bytes]:
        if parent == child:
            from agent.crypto_system.crypto_context import get_active_kconv
            return get_active_kconv()
        return (_get_encrypted_child_kconv(user, child, meta)
                or _read_authorized_conversation_kconv(user, parent, child, scope))

    async def child_spawned(user: str, parent: str, child: str) -> None:
        await _inbox_sse_broadcast_line(user, "data: " + json.dumps({
            "type": "subagent_child_spawned", "child_conversation_id": child,
            "parent_conversation_id": parent}, ensure_ascii=False) + "\n\n")

    return _x_research_service.ResearchServices(
        runtime=runtime, redis=redis_client_user, serialize=to_sse, resolve_key=resolve_key,
        store_child_key=_store_child_kconv_in_spawner,
        stash_parent=lambda child, parent: _stash_spawner_keys_for_subagent(child, spawner_conversation_id=parent),
        publish=_publish_cloud_background, child_spawned=child_spawned,
        read_conversation=_flops_read_conversation_or_authorize,
    )


async def _execute_via_executor_inner(
    tool_call: Any,
    *,
    function_name: str,
    arguments: Any,
    tool_domains: List[str],
    user_id: str,
    conversation_id: str,
    stream_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
    ctx: Optional[ToolContext] = None,
) -> Dict[str, Any]:
    """执行端路由工具（local_* / install_skill_on_executor / invoke_skill_on_executor 等）的统一入口。

    本函数为 execute_tool 中「执行器路由」块的整体抽取（行为不变）：resume bypass、
    device 选择/在线/能力校验、skill 与 subagent 特殊 prep、run_tool 下发与流式结果中继。
    必然 return（执行端路由工具不会落入注册表路径）。
    """
    # === subagent 统一入口：track 校验 + flops 型分流（在任何执行端逻辑之前）===
    # flops 型是云端对话子 agent，不需要执行端/设备在线，必须在 resume bypass、设备选择、
    # online/capability 校验之前就分流掉；track 是 subagent_start / subagent_continue 的必填参数，
    # 就近校验。continue 不再隐式继承会话原 track（隐式继承有状态、易断链——实测"按后台跑却无后台
    # 标识/按钮"就是继承读到空 track 退回同步所致）：改为显式必填，缺省直接报错、由 agent 显式给出。
    if function_name in SUBAGENT_TOOL_NAMES:
        if _subagent_agent_type(arguments) in ("flops", "grok") and isinstance(arguments, dict):
            # Cloud tools never select an executor, even when stale clients/model
            # arguments contain malformed or offline device/cwd values.
            arguments = {k: v for k, v in cast(Dict[str, Any], arguments).items()
                         if k not in ("executor", "device_id", "cwd")}
        _track_err = validate_subagent_title(function_name, arguments) or validate_subagent_track(function_name, arguments)
        if _track_err is not None:
            return {"success": False, "error_code": "invalid_arguments", "error": _track_err, "delivery": {"status": "not_delivered"}, "tool_name": function_name}
        if _subagent_agent_type(arguments) == "grok":
            return await _x_research_service.execute(
                function_name, cast(Dict[str, Any], arguments) if isinstance(arguments, dict) else {},
                user_id=user_id, parent_id=conversation_id, services=_grok_research_services(),
                message_id=str(ctx.tool_call_id if ctx is not None else (cast(Dict[str, Any], tool_call).get("id") if isinstance(tool_call, dict) else getattr(tool_call, "id", "")) or ""),
            )
        if _subagent_agent_type(arguments) == "flops":
            return await _execute_flops_subagent(
                function_name=function_name,
                arguments=cast(Dict[str, Any], arguments) if isinstance(arguments, dict) else {},
                user_id=user_id,
                conversation_id=conversation_id,
                stream_sink=stream_sink,
            )

    # === 重启续派 ===
    # 框架判定本步是续派（ctx.resume_of = 上一进程登记的派发记录）时，跳过 required_domain /
    # 执行端选择 / 在线 / 能力检查（reload 后执行端还在重连，在线表是空的），拿记录里的旧
    # task_id + 旧 device_id 只等结果、不重发 run_tool：执行端经 outbox 回放把上次的结果
    # 送回（或工具还在跑、跑完直接送）。
    _resume_of = ctx.resume_of if ctx is not None else None
    if _resume_of:
        old_task_id = str(_resume_of.get("task_id") or "").strip()
        old_device_id = str(_resume_of.get("device_id") or "").strip()
        if old_task_id and old_device_id:
            logger.info(
                f"reload resume: function_name={function_name} tool_call_id={ctx.tool_call_id if ctx else ''} "
                f"reusing task_id={old_task_id} device_id={old_device_id}"
            )
            _resume_args: Dict[str, Any] = cast(Dict[str, Any], arguments) if isinstance(arguments, dict) else {}
            _resume_args = _apply_llm_default_timeouts_for_local_tools(function_name, _resume_args)
            _resume_timeout = _tool_wait_timeout_seconds(function_name, _resume_args)
            return await _send_run_tool_and_wait_stream(
                user_id=user_id,
                device_id=old_device_id,
                task_id=old_task_id,
                tool_name=function_name,
                arguments=_resume_args,
                stream_sink=stream_sink,
                timeout_seconds=_resume_timeout,
                conversation_id=conversation_id,
                resume=True,
            )
        # 记录里没有 task_id（边界：reload 命中「消息已落库、执行器还没登记 task_id」的窗口）：
        # 退化到正常派发 —— 重新生成 task_id 发 run_tool。旧 run_tool 若其实已发出，执行端
        # 无客户端去重，可能重复执行；目前接受此小窗口。
        logger.warning(
            f"reload resume: tool_call_id={ctx.tool_call_id if ctx else ''} has no task_id in its dispatch record, "
            "fallback to normal dispatch"
        )

    required_domain = _required_domain_for_local_executor_tool(function_name)
    if required_domain and required_domain not in (tool_domains or []):
        pkg_info = DOMAIN_INFO.get(required_domain, {})
        pkg_name = pkg_info.get("name") or required_domain
        return {
            "success": False,
            "error": f"使用工具 {function_name} 前，请先调用 open_tool_packages 打开对应工具包。",
            "required_package_path": required_domain,
            "required_package_name": pkg_name,
            "hint": f"先调用 open_tool_packages(package_paths=[\"{required_domain}\"]) 打开「{pkg_name}」后再重试。",
        }

    conv_key = f"conversation:{user_id}:{conversation_id}"
    if not redis_client_user.exists(conv_key):  # pyright: ignore[reportOptionalMemberAccess] —— 请求处理期 redis_client_user 必已注入（startup 接线）
        return {"success": False, "error": "Conversation not found while executing local tool"}

    conv_data: Dict[str, Any] = json.loads(redis_client_user.get(conv_key))  # pyright: ignore[reportOptionalMemberAccess] —— 请求处理期 redis_client_user 必已注入（startup 接线）
    if not isinstance(conv_data, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
        conv_data = {}
    requested_executor_id = ""
    if isinstance(arguments, dict):
        requested_executor_id = str(cast(Dict[str, Any], arguments).get("device_id") or "").strip()

    online_executors = _list_online_local_executors(user_id)
    online_ids = _online_executor_device_ids(online_executors)
    required_caps = _subagent_required_caps(function_name, arguments)

    # subagent 续接类工具：session_id 已唯一确定机器，不该再要求调用方指定 device_id。
    if not requested_executor_id:
        _owner, _refusal = session_owner_routing(
            function_name=function_name,
            arguments=arguments,
            online_ids=online_ids,
            session_device=lambda sid: _subagent_session_device(user_id, sid),
        )
        if _refusal is not None:
            return _refusal
        if _owner:
            requested_executor_id = _owner
            arguments["device_id"] = _owner   # 写回，保证后续 translate/执行端拿到一致 device_id
            logger.info(
                f"[subagent] {function_name} 按 session 反查到执行端 {_owner}，自动路由"
            )

    if len(online_executors) > 1 and not _has_local_tool_default_target(
        conv_data=conv_data,
        online_executors=online_executors,
        requested_executor_id=requested_executor_id,
    ):
        return ambiguous_target_refusal(
            function_name=function_name,
            online_executors=online_executors,
            required_caps=required_caps,
            normalize_skills=_normalize_workspace_skills_list,
        )

    resolved = None
    if requested_executor_id:
        resolved = _resolve_executor_id(user_id, requested_executor_id)
        if not resolved.get("ok"):
            return unresolved_selector_refusal(requested_executor_id, resolved)

    # 浏览器工具：**不吃会话默认执行端**，必须显式 device_id。
    #
    # 浏览器窗口是物理上长在某台机器上的资源，"在哪台开/操作"必须是本次调用的明确选择。
    # 会话默认值（select_default_executor_for_current_session 写的 session_default_device_id）
    # 对用户完全不可见、也无法清除，却能让 agent 在一个月后、在用户意想不到的机器上开窗口——
    # 实际发生过：一次旧绑定让本机操作全部落到了另一台机器上。
    # 「默认用哪台」只留在前端视图层（本机优先 + 用户手选），不下沉到工具协议。
    if function_name in BROWSER_TOOL_NAMES and not requested_executor_id:
        logger.info("[executor] 浏览器工具 %s 缺少显式 device_id，拒绝（不回落会话默认）", function_name)
        return browser_device_required_refusal(
            function_name=function_name,
            online_executors=online_executors,
        )

    bound_id = _bound_executor_id_from_conversation(conv_data)
    # 绑定的机器离线 → 拒绝，不改投。绑定是用户的显式动作，而 device_id 的 schema 说明
    # 承诺的就是「当前会话绑定的设备」——那台不在时换一台属于代码比文档多做一步。
    if not requested_executor_id and bound_device_is_offline(
        bound_id=bound_id, online_ids=online_ids
    ):
        _bound_rec = await asyncio.to_thread(
            _load_accessible_device, redis_client_user, user_id, bound_id
        )
        logger.info(
            "[executor] 会话绑定的 %s 不在线，拒绝本次调用（tool=%s）", bound_id, function_name
        )
        return bound_device_offline_refusal(
            bound_id=bound_id,
            bound_name=device_display_name(_bound_rec or {}, bound_id),
            online_executors=online_executors,
            function_name=function_name,
        )

    active_device_id = pick_active_device(
        resolved=resolved, bound_id=bound_id, online_ids=online_ids
    )
    if not active_device_id:
        return no_target_refusal()
    _shared_br = _shared_browser_refusal(user_id, active_device_id, function_name)
    if _shared_br:
        return {
            "success": False,
            "error": _shared_br,
            "error_code": "shared_executor_browser_disabled",
            "device_id": active_device_id,
        }

    executor_key = _executor_record_key(user_id, active_device_id)
    if not redis_client_user.exists(executor_key):  # pyright: ignore[reportOptionalMemberAccess] —— 请求处理期 redis_client_user 必已注入（startup 接线）
        return {
            "success": False,
            "error": f"Local executor is offline for device {_executor_offline_display(user_id, active_device_id)}",
            "error_code": "executor_offline",
            "device_id": active_device_id,
        }

    # 能力校验：执行端必须声明具备该工具所需的 capabilities
    try:
        executor_data: Dict[str, Any] = json.loads(redis_client_user.get(executor_key))  # pyright: ignore[reportOptionalMemberAccess] —— 请求处理期 redis_client_user 必已注入（startup 接线）
    except Exception:
        executor_data = {}
    if not isinstance(executor_data, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
        executor_data = {}
    executor_state = _executor_online_state(executor_data)
    if not executor_state.get("online"):
        return {
            "success": False,
            "error": f"Local executor is offline for device {_executor_offline_display(user_id, active_device_id)}",
            "executor_state": executor_state,
        }
    executor_caps: List[Any] = cast(List[Any], executor_data.get("capabilities")) if isinstance(executor_data, dict) else []  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
    if not isinstance(executor_caps, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 list
        executor_caps = []

    missing = [cap for cap in required_caps if cap not in executor_caps]
    if missing:
        return {
            "success": False,
            "error": f"Local executor {active_device_id} missing capabilities: {missing}",
            "device_id": active_device_id,
            "required_capabilities": required_caps,
            "executor_capabilities": executor_caps,
        }

    task_id = uuid.uuid4().hex
    # 派发事实登记回 run 的派发记录：reload 后续派时框架经 ctx.resume_of 把 task_id /
    # device_id 交回来，本函数上方的续派分支据此复用旧 task_id 不重发。
    if ctx is not None:
        ctx.record_dispatch(task_id=task_id, tool_name=function_name, device_id=active_device_id)
    args: Dict[str, Any] = cast(Dict[str, Any], arguments) if isinstance(arguments, dict) else {}
    args = _apply_llm_default_timeouts_for_local_tools(function_name, args)

    async def dispatch(inner_tool: str, inner_arguments: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
        """把内层工具下发到已选定的执行端 —— 五个分支唯一的出口。

        此前各分支重复这 8 个关键字参数，除工具名/参数/超时外完全一致：新增一个下发
        参数就要记得改五处，漏一处便是一条静默走老路的分支。``extra`` 留给确实只有
        某条分支需要的东西（后台命令的密钥 blob），其余一律共享。
        """
        return await _send_run_tool_and_wait_stream(
            user_id=user_id,
            device_id=active_device_id,
            task_id=task_id,
            tool_name=inner_tool,
            arguments=inner_arguments,
            stream_sink=stream_sink,
            timeout_seconds=_tool_wait_timeout_seconds(inner_tool, inner_arguments),
            conversation_id=conversation_id,
            **extra,
        )

    if function_name == "install_skill_on_executor":
        prep = await _flops_prepare_local_install_skill(user_id=user_id, arguments=args)
        if not prep.get("success"):
            return {
                "success": False,
                "error": _skill_install_prep_error_detail(prep.get("error") or "Skill install preparation failed"),
            }
        inner_args = cast(Optional[Dict[str, Any]], prep.get("inner_arguments"))
        if not isinstance(inner_args, dict):
            return {"success": False, "error": "Internal error: missing inner_arguments for skill install"}
        result = await dispatch("_flops_install_skill_extract", inner_args)
        if isinstance(result, dict) and result.get("ok") is True and conversation_id:  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御
            try:
                slug_i = _normalize_clawhub_skill_slug(_coalesce_skill_slug_argument(args))
                if not slug_i:
                    slug_i = _normalize_clawhub_skill_slug(inner_args.get("slug"))
                rel_i = str(result.get("extract_to_relative") or "").strip()
                if slug_i and active_device_id:
                    if not rel_i:
                        rel_i = _flops_default_skill_install_relative(slug_i)
                    _conversation_skill_catalog_upsert_after_install(
                        user_id,
                        conversation_id,
                        device_id=active_device_id,
                        skill_slug=slug_i,
                        extract_to_relative=rel_i,
                    )
                    try:
                        _src_rec = inner_args.get("skill_source_record")
                        _executor_redis_merge_workspace_skill(
                            user_id,
                            active_device_id,
                            skill_slug=slug_i,
                            skill_md_relative=rel_i,
                            skill_source=cast(Dict[str, Any], _src_rec) if isinstance(_src_rec, dict) else None,
                            replace_skill_source=True,
                        )
                    except Exception as _e2:
                        logger.warning("workspace_skills redis merge after install failed: %s", _e2)
            except Exception as _e:
                logger.warning("skill catalog upsert after install failed: %s", _e)
    elif function_name == "invoke_skill_on_executor":
        slug_inv = _normalize_clawhub_skill_slug(_coalesce_skill_slug_argument(args))
        if not slug_inv:
            return missing_slug_refusal()
        inner_inv = invoke_skill_inner_args(args, slug_inv)
        result = await dispatch("_flops_invoke_skill_prepare", inner_inv)
        if not isinstance(result, dict) or result.get("ok") is not True:  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御
            return result if isinstance(result, dict) else {"success": False, "error": "invoke_skill_on_executor failed"}  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御
        pkgs_v = filter_overlay_packages(
            result.get("open_tool_packages"), _valid_skill_overlay_package_path
        )
        body_v = str(result.get("body") or "")
        args_opt = args.get("args")
        args_str_v = str(args_opt).strip() if args_opt is not None else ""
        if conversation_id:
            try:
                _conversation_apply_invoke_skill(
                    user_id,
                    conversation_id,
                    device_id=active_device_id,
                    skill_slug=slug_inv,
                    skill_md_relative=str(result.get("skill_md_relative") or ""),
                    open_tool_packages=pkgs_v,
                    body=body_v,
                    args_optional=args_str_v,
                )
            except Exception as _e:
                logger.warning("apply invoke_skill conversation update failed: %s", _e)
        try:
            _record_executor_memory_success(
                user_id=user_id,
                device_id=active_device_id,
                tool_name=function_name,
                required_capabilities=required_caps,
            )
        except Exception:
            pass
        return invoke_skill_success_payload(
            slug=slug_inv,
            packages=pkgs_v,
            prepare_result=result,
            hint=INVOKE_SKILL_FOLLOWUP_HINT,
        )
    elif function_name == "transfer_skill_to_global":
        # 闸门顺序按代价排：本地免费的在前，网络往返其次，付费 LLM 评估最后。
        slug_tr = _normalize_clawhub_skill_slug(_coalesce_skill_slug_argument(args))
        if not slug_tr:
            return missing_slug_refusal()
        if agent.skill_system.native.is_native_slug(slug_tr):
            return reserved_name_refusal(slug_tr)
        if not redis_client_user:
            return storage_unavailable_refusal()

        # 1. 从执行端读回 SKILL.md 正文（复用 _flops_invoke_skill_prepare）
        read_result = await dispatch(
            "_flops_invoke_skill_prepare", invoke_skill_inner_args(args, slug_tr)
        )
        if not read_succeeded(read_result):
            return unreadable_source_refusal(read_result)
        skill_body_tr = source_body(read_result)
        if not skill_body_tr:
            return empty_source_refusal()

        # 2. LLM 评估是否为纯提示词技能（本流程唯一的付费调用）
        if stream_sink:
            try:
                stream_sink({"set": {"status_text": f"正在评估技能「{slug_tr}」是否为纯提示词技能..."}})
            except Exception:
                pass
        purity = await agent.skill_system.purity_eval.evaluate_skill_purity(skill_body_tr)
        if not purity.get("is_pure_prompt"):
            return impure_skill_refusal(purity)

        # 3. 落用户云端存储
        write_result = agent.skill_system.user_global.write_global_skill(
            redis_client_user, user_id, slug_tr,
            **global_skill_record(
                body=skill_body_tr, purity=purity, device_id=active_device_id
            ),
        )
        if not write_result.get("success"):
            return write_failed_refusal(write_result)
        return transfer_success_payload(
            slug=slug_tr, purity=purity, write_result=write_result
        )
    elif function_name in SUBAGENT_TOOL_NAMES:
        if function_name == "subagent_list_models":
            return await _discover_subagent_models_on_device(
                user_id, conversation_id, _subagent_agent_type(args), active_device_id,
                args.get("cwd"), bool(args.get("refresh")), query_task_id=task_id,
            )
        # 统一 subagent → 翻译成执行端真实工具(run_*_agent / *_list_sessions)，复用全部
        # 流式/安全门/agent_blocks/结果处理机制。get/stop 或未知类型在 Phase 1a 未落地。
        exec_tool, exec_args = _subagent_translate_to_executor(function_name, args)
        if not exec_tool:
            return subagent_untranslatable_refusal(
                function_name=function_name,
                agent_type=_subagent_agent_type(args),
                supported_types=list(SUBAGENT_TYPES.keys()),
            )
        if (function_name == "subagent_start" or (function_name == "subagent_continue" and "update_title" in args)) and "executor.subagent.title.v1" not in executor_caps:
            return {"ok": False, "success": False, "error_code": "executor_upgrade_required",
                    "required_capability": "executor.subagent.title.v1", "delivery": {"status": "not_delivered"},
                    "title_update": {"status": "unsupported"}, "error": "执行端不支持显式标题持久化，请升级 Core。"}
        exec_args = _apply_llm_default_timeouts_for_local_tools(exec_tool, exec_args)
        from agent.tools.subagent.steering import (CAPABILITY as _CODEX_STEER_CAP, AGY_CAPABILITY as _AGY_STEER_CAP,
                                                    CLAUDE_CAPABILITY as _CLAUDE_STEER_CAP, prepare_claude_dispatch,
                                                    prepare_codex_dispatch, prepare_agy_dispatch, old_executor_busy, old_agy_busy)
        _codex_dispatch = (_subagent_agent_type(args) == "codex" and
                           function_name in ("subagent_start", "subagent_continue") and
                           _CODEX_STEER_CAP in executor_caps)
        _codex_legacy_busy = False
        _agy_dispatch = (_subagent_agent_type(args) == "agy" and function_name in ("subagent_start", "subagent_continue") and _AGY_STEER_CAP in executor_caps)
        _agy_legacy_busy = False
        # Claude：执行端有常驻 stream-json 写入者时，忙也照常派发——消息写进它的 stdin，
        # 由 Claude 在下一个工具边界读取；送达以 Claude 回显为准（执行端回 queued→accepted）。
        _claude_dispatch = (_subagent_agent_type(args) == "claude" and
                            function_name in ("subagent_start", "subagent_continue") and
                            _CLAUDE_STEER_CAP in executor_caps)
        _claude_legacy_busy = False
        # 同一 CLI 会话的并发续接门禁：上一轮异步 task 仍在跑（注册表 running + task 仍在 spawner
        # 运行集）就拒绝，不再开第二个进程。只拦「新派发」——热重载续派在上方 resume 分支已 return，
        # 不会走到这里被自己上一轮的 running 挡住。force=true 由模型在确认会话已停后显式顶替。
        if function_name == "subagent_continue" and (not bool(args.get("force")) or _subagent_agent_type(args) == "codex"
                                                     or _subagent_agent_type(args) == "claude"):
            _busy_sid = str(args.get("session_id") or "").strip()
            _busy_rec = get_subagent_session(redis_client_user, user_id, _busy_sid) if _busy_sid else None
            if _busy_rec:
                _busy_tid = str(_busy_rec.get("task_id") or "").strip()
                _busy_assoc = get_subagent_task_assoc(redis_client_user, user_id, _busy_tid) if _busy_tid else None
                _busy_conv = (
                    str((_busy_assoc or {}).get("spawner_conversation_id") or "").strip()
                    or str(_busy_rec.get("spawner_conversation_id") or "").strip()
                )
                _busy_running = running_bg_task_ids_by_conversation(
                    redis_client_user, user_id, [_busy_conv] if _busy_conv else [], logical=False
                ).get(_busy_conv, []) if _busy_conv else []
                _live_tid = subagent_session_live_task(
                    session_rec=_busy_rec, running_task_ids=_busy_running
                )
                if _live_tid:
                    logger.info(
                        "[subagent] continue 检查：会话 %s 的 task %s 仍在运行（spawner=%s）",
                        _busy_sid, _live_tid, _busy_conv,
                    )
                    if _subagent_agent_type(args) == "codex":
                        if not _codex_dispatch:
                            return old_executor_busy(_busy_sid, _live_tid)
                        _codex_legacy_busy = not bool(_busy_rec.get("codex_control"))
                    elif _subagent_agent_type(args) == "agy":
                        if not _agy_dispatch:
                            return old_agy_busy(_busy_sid, _live_tid)
                        _agy_legacy_busy = not bool(_busy_rec.get("agy_control"))
                    elif _claude_dispatch:
                        # 旧式一次性进程仍在写 → 执行端会拒收（不起第二个写入者）。
                        _claude_legacy_busy = not bool(_busy_rec.get("claude_control"))
                    else:
                        return subagent_session_busy_refusal(
                            session_id=_busy_sid,
                            agent_type=_subagent_agent_type(args),
                            task_id=_live_tid,
                            spawner_conversation_id=_busy_conv,
                        )
        if _codex_dispatch:
            exec_args = prepare_codex_dispatch(exec_args, args,
                message_id=(ctx.tool_call_id if ctx and ctx.tool_call_id else task_id),
                legacy_busy=_codex_legacy_busy)
        if _agy_dispatch:
            exec_args = prepare_agy_dispatch(exec_args, args,
                message_id=(ctx.tool_call_id if ctx and ctx.tool_call_id else task_id), legacy_busy=_agy_legacy_busy)
        if _claude_dispatch:
            exec_args = prepare_claude_dispatch(exec_args, args,
                message_id=(ctx.tool_call_id if ctx and ctx.tool_call_id else task_id), legacy_busy=_claude_legacy_busy)
        shared_subagent = _xshare.is_shared_id(active_device_id)
        subagent_escrow = (
            _shared_conv_key_escrow(conversation_id, executor_caps)
            if shared_subagent and function_name in ("subagent_start", "subagent_continue")
            and _subagent_track(args) == "notify"
            and _xshare.SUBAGENT_KEY_ESCROW_CAPABILITY in executor_caps else None
        )
        result = await dispatch(exec_tool, exec_args, **(
            {"k_conv_escrow": subagent_escrow} if subagent_escrow else {}
        ))
        if function_name in ("subagent_start", "subagent_continue"):
            result = await _enrich_subagent_model_failure(result, args, user_id, conversation_id, active_device_id)
        elif function_name == "subagent_get_session":
            result.update(_subagent_saved_failure(user_id, session_id=str(args.get("session_id") or "")))
        if isinstance(result, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御
            result.setdefault("agent_type", _subagent_agent_type(args))
            if _subagent_agent_type(args) == "codex" and function_name in ("subagent_start", "subagent_continue"):
                from agent.tools.subagent.quota import (
                    QUOTA_CAPABILITY as _CODEX_QUOTA_CAP,
                    sanitize_codex_subscription_quota,
                    unsupported_codex_subscription_quota,
                )
                if "subscription_quota" in result:
                    _sanitized_quota = sanitize_codex_subscription_quota(result.get("subscription_quota"))
                    if _sanitized_quota is not None:
                        result["subscription_quota"] = _sanitized_quota
                    else:
                        result.pop("subscription_quota", None)
                else:
                    _exec_status = str(result.get("execution_status") or "").strip().lower()
                    _delivery_raw = result.get("delivery")
                    _delivery_status = (
                        str(cast(Dict[str, Any], _delivery_raw).get("status") or "").strip().lower()
                        if isinstance(_delivery_raw, dict)
                        else ""
                    )
                    _is_terminal_codex = _exec_status in ("completed", "failed", "interrupted") or (
                        not result.get("background")
                        and _delivery_status != "not_delivered"
                        and (result.get("exit_code") is not None or bool(result.get("session_id")) or result.get("ok") is True)
                    )
                    if _is_terminal_codex and (_CODEX_QUOTA_CAP not in executor_caps or not _codex_dispatch):
                        _old_exec = _CODEX_QUOTA_CAP not in executor_caps
                        result["subscription_quota"] = unsupported_codex_subscription_quota(
                            "old_executor" if _old_exec else "legacy_exec",
                            "executor_upgrade_required" if _old_exec else "legacy_exec_unsupported",
                            "Executor does not support Codex subscription quota reporting; upgrade Core"
                            if _old_exec
                            else "Legacy codex exec mode does not support app-server account/rateLimits/read",
                        )
        if not is_failed_result(result):
            try:
                _record_executor_memory_success(
                    user_id=user_id,
                    device_id=active_device_id,
                    tool_name=function_name,
                    required_capabilities=required_caps,
                )
            except Exception:
                pass
        _augment_local_result_with_executor(result, function_name, user_id, active_device_id)
        if _codex_dispatch or _claude_dispatch:
            # Do not run the legacy one-task-per-process reaper/association path.
            # Each accepted message keeps its own subscription to the native turn.
            # Claude reports "queued" (on the writer's stdin, not yet echoed) —
            # tracked as running; the echo/outcome arrives as task events.
            _receipt_status = result.get("delivery", {}).get("status")
            if ((result.get("codex_control") and _receipt_status == "accepted") or
                    (result.get("claude_control") and _receipt_status in ("queued", "accepted"))):
                from agent.tools.subagent.data import record_codex_receipt
                try:
                    record_codex_receipt(redis_client_user, user_id, active_device_id, conversation_id,
                        {**result, "track": _subagent_track(args), "prompt_preview": str(args.get("prompt") or "")[:120]})
                except Exception:
                    # Preserve actual delivery evidence even if bookkeeping is
                    # temporarily unavailable. Async task events retry via outbox.
                    result["tracking_error"] = "Session receipt storage failed; delivery evidence is preserved"
                if result.get("background") and not shared_subagent:
                    _stash_spawner_keys_for_subagent(str(result.get("task_id") or task_id),
                                                    spawner_conversation_id=conversation_id)
            elif "delivery" not in result:
                # A dispatch timeout or disconnect leaves native delivery unconfirmed.
                result.update(message_id=exec_args["message_id"], delivery={"status": "unknown"})
                if _claude_dispatch:
                    result.setdefault("task_id", task_id)
            return result
        # S2 旁写统一会话注册表（CLI 型）：start/continue 成功且拿到 session_id 时登记，
        # 供 subagent_find_sessions/get_session 与后续异步完成信号定向复用。旧 subagent_session_device
        # 仍由 _augment_local_result_with_executor 写，读侧优先新表回退旧表。
        if (
            function_name in ("subagent_start", "subagent_continue")
            and isinstance(result, dict)  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御
            and not is_failed_result(result)
        ):
            _sa_sid = str(result.get("session_id") or "").strip()
            _sa_kind = _subagent_agent_type(args)
            _sa_track = _subagent_track(args)
            # 执行端异步 spawn 会回一个 task_id（bg_task_registry 托管中）；同步档 / 旧执行端不异步 →
            # 无 task_id → 到这里已跑完（视作 done）。据此判定实际是否异步（不盲信 track）。
            _sa_tid = str(result.get("task_id") or "").strip()
            _sa_async = bool(_sa_tid) and _sa_track in ("notify", "none")
            _sa_finished = (get_subagent_task_assoc(redis_client_user, user_id, _sa_tid) or {}) if _sa_async else {}
            _sa_stale_launch = False
            if _sa_kind == "agy":
                from agent.tools.subagent.api import is_agy_stale_launch_result
                _sa_existing_sess = get_subagent_session(redis_client_user, user_id, _sa_sid) if _sa_sid else None
                _sa_stale_launch = is_agy_stale_launch_result(
                    _sa_tid, _sa_existing_sess, result, _sa_finished, kind=_sa_kind,
                )
            if _sa_stale_launch:
                if _sa_tid and not _sa_finished.get("completed"):
                    try:
                        set_subagent_task_assoc(
                            redis_client_user, user_id, _sa_tid,
                            {
                                **_sa_finished,
                                "session_id": _sa_sid,
                                "kind": _sa_kind,
                                "track": _sa_track,
                                "spawner_conversation_id": conversation_id,
                                "device_id": active_device_id,
                                "completed": True,
                                "superseded": True,
                                "execution_status": "superseded",
                                "completion_status": "superseded",
                            },
                        )
                    except Exception:
                        pass
                return result
            if _sa_sid:
                try:
                    upsert_subagent_session(
                        redis_client_user, user_id, _sa_sid,
                        {
                            "kind": _sa_kind,
                            # 空 track 不回写（None 被 upsert 过滤）：避免同步续接把 start 存的 notify 清成 ""，
                            # 否则后续续接的 track 继承会读到空、退回同步——历史躺尸对话正是这样被连锁清空的。
                            "track": (_sa_track or None),
                            "spawner_conversation_id": conversation_id,
                            "device_id": active_device_id,
                            # 异步在飞=running；否则（同步/旧执行端同步返回）到这里已结束=done
                            "terminal_error": {}, "model_discovery": {},
                            **_subagent_saved_failure(user_id, task_id=_sa_tid),
                            "status": _sa_finished.get("completion_status") or ("running" if _sa_async else "done"),
                            "prompt_preview": str(args.get("prompt") or "")[:120],
                            **({"background_tools_pending": bool(result.get("background_tools_pending"))}
                               if _sa_kind == "agy" and not _sa_finished.get("completed")
                               else {}),
                            **{k: result[k] for k in ("title", "title_source", "model", "agy_control", "turn_sequence") if k in result},
                            **({"subscription_quota": result["subscription_quota"]}
                               if _sa_kind == "codex" and isinstance(result.get("subscription_quota"), dict)
                               else {}),
                            "task_id": _sa_tid or None,
                        },
                    )
                except Exception:
                    pass
            # S3B：异步 CLI subagent —— 记 task_id → 关联（供 task_finished 按 track 回收），
            # 并寄存 spawner K_conv（加密 spawner 唤醒；此刻仍在 spawner 活跃 run 上下文里）。
            if _sa_async and not _sa_finished.get("completed"):
                try:
                    set_subagent_task_assoc(
                        redis_client_user, user_id, _sa_tid,
                        {
                            "session_id": _sa_sid,
                            "kind": _subagent_agent_type(args),
                            "track": _sa_track,
                            "spawner_conversation_id": conversation_id,
                            "device_id": active_device_id,
                            "requested_model": args.get("model"),
                            "cwd": result.get("cwd") or args.get("cwd"),
                            **{k: result[k] for k in ("agy_control", "turn_sequence") if k in result},
                            **_subagent_saved_failure(user_id, task_id=_sa_tid),
                            "origin_device_id": current_origin_device_id(),
                            "run_id": ctx.run_id if ctx else None,
                        },
                    )
                except Exception:
                    pass
                try:
                    identity = remember_subagent_background(
                        redis_client_user, user_id, _sa_tid, active_device_id, conversation_id, _sa_kind, _sa_sid,
                    )
                    if identity:
                        await _inbox_sse_notify_executor_task(user_id, conversation_id, _sa_tid, "running",
                                                               active_device_id, result.get("title") or "", None,
                                                               clear_legacy_id=True)
                except Exception:
                    logger.warning("Unable to publish subagent background identity task=%s", _sa_tid, exc_info=True)
                # per-handle=task_id（CLI 无 child 对话）；conv 级=spawner 对话 id（回退——根治 finish
                # 上报 task_id 与注册 handle 不匹配导致 per-handle peek MISS、完成卡搁浅）
                if not shared_subagent and _stash_spawner_keys_for_subagent(_sa_tid, spawner_conversation_id=conversation_id):
                    logger.info("[subagent-cli] spawner 加密，已寄存 K_conv/K_agent（conv级，免 handle 不匹配/免键配额累积）供完成唤醒 conv=%s", conversation_id)
        return result
    else:
        if function_name == "local_exec_command":
            # env profile（conda_env / conda_prefix / venv）：先做**统一的输入校验**，两条路径都过一遍；
            # 再按执行端能力分叉：
            #   - 有 capability `executor.command.env_profile`（新版执行端）：透传，让执行端按 sys.platform 自行包装
            #     （命名权威、venv 跨平台更可靠）；敏感命令扫描作用在原始 command 上。
            #   - 无该 capability（旧版执行端）：服务端就地包装并剥离字段，保持旧 payload 兼容；敏感命令扫描作用在
            #     包装后的 command 上（避免 agent 用 conda run 前缀绕过审查）。
            _env_profile_err = _validate_local_exec_env_profile_args(args)
            if _env_profile_err:
                return {
                    "success": False,
                    "error": _env_profile_err,
                    "tool_name": function_name,
                }
            # 本机没 conda（cap 缺失）→ 即便旧会话里留存了 conda_env/conda_prefix 也要丢弃，防止下发失败命令。
            # 与 FlopsDesktop 端 `_apply_local_exec_env_profile_wrap` 的兜底语义一致：按「当前默认环境」跑。
            # 新会话里 schema 本就不含这两个字段，所以此 drop 一般不会生效，只是防御 regen / history 等边界场景。
            if _LOCAL_EXEC_CONDA_CAPABILITY not in (executor_caps or []):
                if args.get("conda_env") or args.get("conda_prefix"):
                    args = dict(args)
                    args.pop("conda_env", None)
                    args.pop("conda_prefix", None)
            # 同样防御：执行端没声明 wsl cap 就丢弃 use_wsl=true（旧 executor 不识别会忽略，
            # 但 schema 漂移 / 历史 args 重放等场景仍可能带进来；执行端侧也会按 sys.platform 兜底）。
            if _LOCAL_EXEC_WSL_CAPABILITY not in (executor_caps or []):
                if args.get("use_wsl") or args.get("wsl"):
                    args = dict(args)
                    args.pop("use_wsl", None)
                    args.pop("wsl", None)
            if not _executor_supports_env_profile(executor_caps):
                args, _env_profile_err = _wrap_local_exec_command_with_env_profile(args, executor_data)
                if _env_profile_err:
                    return {
                        "success": False,
                        "error": _env_profile_err,
                        "tool_name": function_name,
                    }
        if function_name == "local_exec_command" and not bool(args.get("__double_check_approved")):
            _cmd_line = str(args.get("command") or "").strip()
            if _server_local_exec_invokes_cmd_exe(_cmd_line):
                return {
                    "ok": False,
                    "success": False,
                    "error": (
                        "Windows 执行端禁止通过 cmd.exe（如 cmd /c、cmd /k）执行命令："
                        "本机实际由 PowerShell 脚本承载，cmd 式引号/转义与 PowerShell 规则冲突，曾导致路径解析错误等严重事故。"
                        "请改写为纯 PowerShell 语句（勿再包一层 cmd）；删除文件或目录请优先使用 local_delete 工具。"
                    ),
                    "blocked_reason": "windows_cmd_invocation_not_allowed",
                    "policy_hint": (
                        "示例：用 `Remove-Item -LiteralPath 'D:\\path\\dir' -Recurse -Force` 代替 `cmd /c rmdir /s /q ...`；"
                        "路径用单引号 LiteralPath，避免在双引号里使用 `\\\"`。"
                    ),
                    "command": _cmd_line,
                    "cwd": str(args.get("cwd") or "").strip(),
                }
            # 自我后台化拦截：Windows PowerShell 的 `&` 是调用运算符，仅 Unix 语义
            # （非 Windows 执行端，或 Windows 上走 WSL/bash）时检查。
            _unix_shell_semantics = (
                _detect_executor_os_kind(executor_data) != "windows"
                or bool(args.get("use_wsl") or args.get("wsl"))
            )
            if _unix_shell_semantics and _server_local_exec_self_daemonizes(
                _cmd_line, bool(args.get("background"))
            ):
                return {
                    "ok": False,
                    "success": False,
                    "error": (
                        "命令把真实工作进程甩到了后台自我脱管（`nohup ... &` / `setsid` / 末尾 `&`）："
                        "被跟踪的外层 shell 会立刻退出（任务卡 0 秒显示完成），真正的工作进程脱离任务注册表——"
                        "后台任务面板看不到、local_task_stop 停不掉、结束时也不会有【后台任务完成】通知。请改写后重试。"
                    ),
                    "blocked_reason": "self_daemonizing_command_untracked",
                    "policy_hint": (
                        "长时命令请用 background=true 并**去掉** nohup/`&`/setsid——执行端会自动脱离对话托管进程、"
                        "单独落日志、结束时回【后台任务完成】消息。需要自定义日志路径直接 `> /path/to/xx.log 2>&1` "
                        "重定向即可（不加 `&`）。若是想并行多个子命令后统一收口，保留 `wait` 收尾即不会被拦。"
                    ),
                    "command": _cmd_line,
                    "cwd": str(args.get("cwd") or "").strip(),
                }
            _cwd_line = str(args.get("cwd") or "").strip()
            _wr_for_sandbox = str(executor_data.get("workspace_root") or "").strip()
            # 工作区 tmp/temp 下或 command 内仅含 WR/tmp|WR/temp 绝对路径时预先放行；对 agent 的文案只提 tmp/
            _srv_matched = (
                []
                if _should_skip_local_exec_sensitive_scan(_cwd_line, _cmd_line, _wr_for_sandbox or None)
                else _scan_sensitive_local_exec_command(_cmd_line)
            )
            if _srv_matched:
                _srv_high = any(str(x.get("risk")) == "high" for x in _srv_matched)
                _srv_decision = "need_confirm_after_warning"
                _srv_advice = (
                    "High-risk command detected. Verify target scope before approving execution."
                    if _srv_high
                    else "Potentially destructive command detected. Confirm intent before execution."
                )
                return {
                    "ok": False,
                    "requires_double_check": True,
                    "decision": _srv_decision,
                    "reason": "Server policy requires safety review before running this command.",
                    "advice": _srv_advice,
                    "command": _cmd_line,
                    "cwd": str(args.get("cwd") or "").strip(),
                    "matched_rules": _srv_matched,
                }
        if function_name == "local_terminal_send":
            # keys（具名控制键）在服务端就地拼进 data —— 执行端只认一个字符串，零改动。
            # 这条通道存在的理由见 tools.agent_terminal 模块头：JSON 没有 \x 转义，让模型
            # 在 data 里写 \x03 是个假指引，keys 让它根本不必转义。
            _term_id = str(args.get("term_id") or "").strip()
            _unknown_keys = _agent_terminal.unknown_terminal_keys(args.get("keys"))
            if _unknown_keys:
                return {
                    "ok": False,
                    "success": False,
                    "term_id": _term_id,
                    "error": f"未知的按键名：{_unknown_keys}",
                    "blocked_reason": "unknown_terminal_key",
                    "supported_keys": sorted(_agent_terminal.TERMINAL_KEYS),
                }
            _term_data = _agent_terminal.combine_terminal_send_args(args.get("data"), args.get("keys"))
            if not _term_data:
                return {
                    "ok": False,
                    "success": False,
                    "term_id": _term_id,
                    "error": "data 与 keys 至少要给一个（要按 Ctrl+C 用 keys=[\"ctrl_c\"]）",
                    "blocked_reason": "empty_terminal_input",
                }
            # 字面量护栏：整条输入全是 \x03 / \u0003 这类转义样式的字面文本 → 拒写并指路 keys。
            # 不受 __double_check_approved 影响：这是编码错误，不是「危不危险」的问题。
            if _agent_terminal.is_escape_literal_only(_term_data) and (
                "\\x" in _term_data or "\\u" in _term_data
            ):
                return _agent_terminal.escape_literal_refusal(_term_data)
            # agent 自建终端的写入审核：local_terminal_send 对**用户自己开的**终端一贯不审
            #（他在场、屏幕上实时可见），但 local_terminal_open 让 agent 能自己造通道、且无头环境
            # 里没人在看 —— 那一类必须补回一次敏感扫描，否则等于多一条绕过 local_exec_command
            # 审核的任意命令执行路径。判据只看「这个 term 是不是 agent 开的」（Redis 标记）。
            # 扫的是**拼接后**的串：keys 拼进来的控制字符不是单词字符，不影响规则里的 \b 边界。
            if not bool(args.get("__double_check_approved")):
                if _agent_terminal.is_agent_terminal(
                    redis_client_user, user_id, active_device_id, _term_id
                ):
                    _term_matched = _agent_terminal.scan_terminal_input(_term_data)
                    if _term_matched:
                        return _agent_terminal.build_terminal_send_review(_term_data, _term_matched)
            # 下发给执行端的永远是拼好的字符串；keys 不透传（执行端不认这个字段）。
            args = {k: v for k, v in args.items() if k != "keys"}
            args["data"] = _term_data
        if stream_sink and function_name == "local_exec_command":
            try:
                stream_sink(
                    {
                        "set": {
                            "executor_timeout_seconds": _executor_effective_timeout_seconds_local_exec(args),
                        }
                    }
                )
            except Exception:
                pass
        # 后台命令：随 run_tool 下发本会话/agent 的 K_user-包裹密钥 blob，供 executor 在
        # 任务完成时算 k_conv_wire/k_agent_wire，让服务端能为加密对话自主起 run。
        _bg_kcb: Optional[str] = None
        _bg_kab: Optional[str] = None
        # 另一处 blob 下发在资源节点监听注册里（_handle_wechat_watch_tool 直接调
        # _bg_task_key_blobs）——那条不走 run_tool，故不在本判断内，但语义与这里完全一致。
        _needs_key_blobs = conversation_id and (
            (function_name == "local_exec_command" and bool(args.get("background")))
            # 内建浏览器：任何一次交互都可能**异步**触发下载（下载型链接 target=_blank +
            # Content-Disposition），而下载完成事件是脱离这次 run_tool 单独回报的，同样要
            # 在加密对话空闲时唤起 run —— 所以和后台命令一样需要这份 blob。执行端会把它
            # 按对话缓存起来，供随后到达的下载事件算 wire（见 report_browser_download_event）。
            or function_name.startswith("local_browser_")
        )
        _bg_escrow: Optional[bytes] = None
        if _needs_key_blobs and _xshare.is_shared_id(active_device_id):
            # 共享执行端：主人机器解不开发起方的 K_user 包裹 blob，也不该拿到。改为（新 Core）
            # 把这一个对话的 K_conv 交执行端本地暂存，完成时回传 wire 唤醒（见 executor_sharing）。
            if function_name == "local_exec_command":
                _bg_escrow = _shared_conv_key_escrow(conversation_id, executor_caps)
        elif _needs_key_blobs:
            _bg_kcb, _bg_kab = _bg_task_key_blobs(user_id, conversation_id)
        result = await dispatch(
            function_name, args, k_conv_blob=_bg_kcb, k_agent_blob=_bg_kab,
            **({"k_conv_escrow": _bg_escrow} if _bg_escrow else {}),
        )
    if function_name == "local_task_list" and isinstance(result, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御
        _raw_tl = result.get("tasks")
        if isinstance(_raw_tl, list):
            _sanitized_tl: List[Any] = [
                _strip_bg_task_heavy_fields(t) for t in cast(List[Any], _raw_tl)
            ]
            if _xshare.is_shared_id(active_device_id):
                # 共享执行端的任务表是整机的：只把发起方自己对话的任务给它的 agent 看。
                _tl_ref = _xref(user_id, active_device_id)
                _mine = set(await asyncio.to_thread(
                    _xshare.actor_conversation_ids, redis_client_user, _tl_ref.owner, _tl_ref.device_id, user_id,
                ))
                _sanitized_tl = [
                    t for t in _sanitized_tl
                    if isinstance(t, dict) and str(cast(Dict[str, Any], t).get("conversation_id") or "") in _mine
                ]
            _filtered: Dict[str, Any] = dict(result)
            _filtered["tasks"] = _sanitized_tl
            _filtered["count"] = len(_sanitized_tl)
            result = _filtered
    if function_name in ("local_task_detail", "local_task_wait"):
        result = await _subagent_task_result_with_models(user_id, str(args.get("task_id") or ""), result)
    if function_name == "install_skill_on_executor":
        ex_err = _skill_install_executor_raw_error(result)
        if ex_err:
            _, detail = _skill_install_executor_user_message(ex_err)
            return {"success": False, "error": detail}
    if result.get("success") is False and result.get("error"):
        _augment_local_result_with_executor(result, function_name, user_id, active_device_id)
        return result
    try:
        _record_executor_memory_success(
            user_id=user_id,
            device_id=active_device_id,
            tool_name=function_name,
            required_capabilities=required_caps,
        )
    except Exception:
        pass
    _augment_local_result_with_executor(result, function_name, user_id, active_device_id)
    # agent 自建终端的登记/注销。三个下游都靠它：写入审核（上面 local_terminal_send 分支）、
    # Cocoder 投影（llm_system.cocoder_layout）、以及打开工作区时的补同步
    # （/api/cocoder/terminals —— 它要回答「本对话现在有哪些 agent 终端还活着」，
    # 而执行端的 session 表并不知道自己属于哪个对话，所以归属只能记在这里）。
    # local_terminal_send 防呆：read_after 末行若停在续行提示符（>> ），说明命令没提交
    #（多半是 Windows 下用了裸 \n，回车应是 \r）——附一句可操作的 hint，让模型改用 keys=["enter"]。
    # 纯附加、失败安全：检测不到就不加。core>=0.2.27 的执行端已在写入前把 \n 归一为回车，从根上消除。
    if function_name == "local_terminal_send" and isinstance(result, dict) and result.get("ok") is True:  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御
        _cont_hint = _agent_terminal.terminal_continuation_hint(result.get("read_after"))
        if _cont_hint and not result.get("hint"):
            result["hint"] = _cont_hint
    if function_name in ("local_terminal_open", "local_terminal_close") and isinstance(result, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御
        _t_id = str(result.get("term_id") or args.get("term_id") or "").strip()
        if _t_id and result.get("ok") is True:
            if function_name == "local_terminal_open":
                _agent_terminal.mark_agent_terminal(
                    redis_client_user, user_id, active_device_id, _t_id, conversation_id=conversation_id
                )
            else:
                # 不传 conversation_id：关终端未必发生在开它的那个对话里，让它按标记里记的归属去摘索引。
                _agent_terminal.forget_agent_terminal(redis_client_user, user_id, active_device_id, _t_id)
    return result

class _ExecutorToolRouter:
    """产品层 ``ToolRouter`` 实现：执行端路由判定 + 整体委托给 ``_execute_via_executor``。

    kernel dispatcher 只认 ``is_executor_routed`` / ``dispatch_to_executor`` 两个方法；
    执行端路由的 ~40 个 helper（WS 协议、设备发现/能力校验、skill/subagent prep、
    敏感命令扫描、run_tool 下发与流式中继、resume 兜底等）全部藏在
    ``_execute_via_executor`` 内，不进 kernel。
    """

    def is_executor_routed(self, function_name: str) -> bool:
        return _is_local_executor_routed_tool(function_name)

    async def dispatch_to_executor(self, tool_call: Any, arguments: Any, ctx: ToolContext) -> Any:
        return await _execute_via_executor(
            tool_call,
            function_name=ctx.function_name,
            arguments=arguments,
            tool_domains=ctx.tool_domains,
            user_id=ctx.user_id,
            conversation_id=ctx.conversation_id,
            stream_sink=ctx.stream_sink,
            ctx=ctx,
        )


_executor_tool_router: ToolRouter = _ExecutorToolRouter()
_set_chat_dispatch_router(_executor_tool_router)


# ---- 资源节点工具执行器（Phase 1：微信；Phase 2.0 资源对象化 + 2.1 发送门禁）----
# 工具名 → (capability, action)。契约见 FlopsResourceNode/docs/ws-auth-protocol.md §8，
# 资源模型见 FlopsResourceNode/docs/wechat-resource-design.md。
_RESOURCE_NODE_TOOL_ACTION = {
    "resource_node_wechat_list_accounts": ("resource.wechat", "list_accounts"),
    "resource_node_wechat_list_sessions": ("resource.wechat", "list_sessions"),
    "resource_node_wechat_read": ("resource.wechat", "read_last_message"),
    "resource_node_wechat_send": ("resource.wechat", "send_message"),
    "resource_node_wechat_resolve_link": ("resource.wechat", "resolve_link"),
    # 图片消息：节点右键 Copy 取原图 → 自己 POST /api/file_to_url 上传 → 回公网 URL（事件通道不过图片字节）
    "resource_node_wechat_resolve_image": ("resource.wechat", "resolve_image"),
    # Phase 2.3 监听：watch/unwatch 要在服务端登记委托（watch_id ↔ 对话绑定），
    # list_watches 直接读服务端登记表（服务端才是权威副本），都在下面单独处理。
    "resource_node_wechat_watch": ("resource.wechat", "watch"),
    "resource_node_wechat_unwatch": ("resource.wechat", "unwatch"),
    "resource_node_wechat_list_watches": ("resource.wechat", "list_watches"),
}

# 微信账号资源 id：wechat:{node_id}:{account_key}（node_id 里不含冒号，account_key 形如 wx-xxxx / win-123）
_WECHAT_RESOURCE_PREFIX = "wechat"
# 节点上报这个能力 = 节点侧的发送确认门禁是关着的（**默认就是关的**；要确认卡就在节点侧打开：
# frn config set wechat_send_confirm true）。没有这个能力时 send 必须先经用户确认。
_WECHAT_SEND_UNCONFIRMED_CAP = "resource.wechat.send_unconfirmed"
# 只在服务端内部流转、不该转发给节点的参数
_RESOURCE_NODE_INTERNAL_ARGS = ("node_id", "resource_id", "__double_check_approved")


def _parse_wechat_resource_id(resource_id: str) -> Tuple[Optional[str], Optional[str]]:
    """wechat:{node_id}:{account_key} → (node_id, account_key)。非法返回 (None, None)。"""
    parts = str(resource_id or "").split(":", 2)
    if len(parts) != 3 or parts[0] != _WECHAT_RESOURCE_PREFIX:
        return None, None
    node_id = parts[1].strip()
    account_key = parts[2].strip()
    if not node_id or not account_key:
        return None, None
    return node_id, account_key


def _wechat_resource_id(node_id: str, account_key: str) -> str:
    return f"{_WECHAT_RESOURCE_PREFIX}:{(node_id or '').strip()}:{(account_key or '').strip()}"


def _build_wechat_send_review(target_name: str, text: str, node_id: str, account_key: str) -> Dict[str, Any]:
    """发微信的确认卡结果（与 local_exec_command / agent_terminal 同形）。

    runner 的安全链路认 ``requires_double_check`` + ``matched_rules``，确认卡展示 ``command`` / ``cwd``
    （见 tools.sensitive_decision.extract_command_and_cwd）。这里额外带 ``policy_force_confirm``：
    发消息是策略性强制确认（不可撤回、影响第三方），不该被工作区 tmp 预放行吞掉，也不必再问安全检察员
    ——见 tools/sensitive_review.py 的 policy 短路与 flops_runner._safety_prepare 的 force 分支。
    """
    where = f"{node_id}" + (f" / {account_key}" if account_key else "")
    return {
        "ok": False,
        "requires_double_check": True,
        "policy_force_confirm": True,
        "decision": "need_confirm_after_warning",
        "reason": "发送微信消息是不可撤回的对外动作，需要你确认后才执行。",
        "advice": "确认收件人与内容无误再放行；不对就拒绝并告诉 agent 该发什么。",
        # 确认卡正文：第一行是动作与目标，空行后是消息全文（用户要看的就是这个）
        "command": ("微信发送 → " + target_name + "（" + where + "）"
                    + chr(10) * 2 + text),
        "cwd": "",
        "matched_rules": [
            {
                "rule": "resource_node_wechat_send",
                "risk": "policy",
                "description": "向微信会话发送消息（对外、不可撤回）",
            }
        ],
    }


def _list_wechat_watches_for_tool(args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    """列监听委托。默认只列**本对话**挂的。

    委托的归属单位是对话，不是用户：A 对话挂的监听不该出现在 B 对话里，更不该被 B 撤掉
    （2026-08 实测事故：从 A 分叉出的 B 撤掉了 A 的三个监听，A 从此收不到微信消息）。

    **ctx 没有 conversation_id 时不降级成「列全部」**：老写法 `ctx.conversation_id or None`
    会把 None 传下去，而 list_watches 对 None 是「不过滤」，于是悄悄列出该用户的全部委托，
    却仍然标称 scope=this_conversation。宁可返回空并说明，也不要给出名不副实的结果。
    """
    from subsystems.resource_node_system.events import list_watches as _list_watches

    all_convs = bool(args.get("all_conversations"))
    conv_id = (ctx.conversation_id or "").strip()
    if not all_convs and not conv_id:
        return {
            "success": True,
            "data": {
                "watches": [],
                "scope": "this_conversation",
                "note": (
                    "当前上下文没有 conversation_id，无法判断哪些监听属于本对话，故返回空。"
                    "要查看该账号下所有对话挂的监听，传 all_conversations=true。"
                ),
            },
        }
    rows = _list_watches(
        redis_clients.redis_client_user,
        ctx.user_id,
        conversation_id=None if all_convs else conv_id,
    )
    out: List[Dict[str, Any]] = [
        {
            "watch_id": r.get("watch_id"),
            "target_name": r.get("target_name"),
            "resource_id": r.get("resource_id"),
            "node_id": r.get("node_id"),
            "read_body": bool(r.get("read_body", True)),
            "wake": bool(r.get("wake", True)),
            "created_at": r.get("created_at"),
            # 归属对话（旧记录可能没存 conversation_id，标成 orphan 供 agent 识别）
            "this_conversation": bool(
                str(r.get("conversation_id") or "") and str(r.get("conversation_id")) == conv_id
            ),
            "orphan": not str(r.get("conversation_id") or ""),
        }
        for r in rows
    ]
    return {"success": True, "data": {"watches": out, "scope": "all" if all_convs else "this_conversation"}}


async def _handle_wechat_watch_tool(
    function_name: str,
    args: Dict[str, Any],
    ctx: ToolContext,
    conn: Any,
    conn_node_id: str,
    account_key: Optional[str],
    capability: str,
) -> Dict[str, Any]:
    """watch / unwatch：节点侧注册的同时，在服务端登记 watch_id ↔ 对话的绑定。

    绑定必须在服务端：事件上行时只带 watch_id，服务端据此才知道该把 isMeta 注入哪个对话。
    """
    from subsystems.resource_node_system.events import (
        new_watch_id,
        register_watch,
        unregister_watch,
        get_watch,
    )
    from subsystems.resource_node_system.manager import invoke_via_resource_node

    redis_user = redis_clients.redis_client_user

    if function_name == "resource_node_wechat_unwatch":
        watch_id = str(args.get("watch_id") or "").strip()
        if not watch_id:
            return {"success": False, "error": "watch_id 必填", "error_code": "invalid_args"}
        rec = get_watch(redis_user, ctx.user_id, watch_id)
        if rec is None:
            return {
                "success": False,
                "error": f"没有这个监听：{watch_id}（可能已经撤掉了）",
                "error_code": "unknown_watch",
            }
        # **只有创建它的那个对话能撤**。委托归对话，不归用户——否则从 A 分叉出来的 B
        # （同一个用户、不同 conversation_id）能把 A 的监听全撤掉，A 就此静默失聪。
        # 2026-08 实测踩过：B 撤掉了 A 的三个监听，A 再也收不到微信消息。
        owner_conv = str(rec.get("conversation_id") or "").strip()
        cur_conv = (ctx.conversation_id or "").strip()
        if owner_conv and owner_conv != cur_conv:
            return {
                "success": False,
                "error": (
                    f"这个监听（{watch_id}，会话「{rec.get('target_name')}」）是**另一个对话**挂的，"
                    "不能在这里撤。要撤请回到创建它的那个对话，或让用户自己去撤。"
                ),
                "error_code": "forbidden_other_conversation",
                "target_name": rec.get("target_name"),
            }
        payload = await invoke_via_resource_node(
            conn, capability=capability, action="unwatch", args={"watch_id": watch_id}, timeout_sec=30.0
        )
        # 节点没摘掉也要删服务端记录：节点侧注册表是缓存、重启即清空，
        # 且服务端记录一删，重连对账就不会再把它加回去。
        _removed = unregister_watch(redis_user, ctx.user_id, watch_id)
        # keystash 兜底键 evict：仅当该对话**再无任何 watch** 时才清（一个对话可挂多个 watch，
        # 共享同一个 kconv:watch:{conv} 键；提前清会让共存 watch 唤醒不了）。
        try:
            _uc = str((_removed or {}).get("conversation_id") or "").strip()
            if _uc and int(redis_user.scard(f"active_watches:{ctx.user_id}:{_uc}") or 0) <= 0:  # pyright: ignore[reportOptionalMemberAccess] —— 请求处理期 redis_client_user 必已注入（startup 接线）
                _keystash.evict(_watch_conv_keystash_name(_uc))
        except Exception:
            pass
        node_ok = bool(isinstance(payload, dict) and payload.get("ok"))  # pyright: ignore[reportUnnecessaryIsInstance] —— 资源节点回包为外部边界，运行时防御
        return {
            "success": True,
            "data": {
                "watch_id": watch_id,
                "target_name": rec.get("target_name"),
                "removed_on_node": node_ok,
                "note": (
                    ("" if node_ok else "节点侧未确认（可能已离线），服务端登记已删除，不会再通知你。")
                    # 早于「委托归对话」之前建的旧记录没存 conversation_id，属于无主委托：
                    # 允许任意对话撤除，否则它永远撤不掉、变成谁也管不了的僵尸。
                    + ("这是一条没有归属对话的旧监听（早期版本创建），已直接撤除。" if not owner_conv else "")
                ),
            },
        }

    # ---- watch ----
    target_name = str(args.get("target_name") or "").strip()
    if not target_name:
        return {"success": False, "error": "target_name 必填", "error_code": "invalid_args"}
    if not ctx.conversation_id:
        return {
            "success": False,
            "error": "当前上下文没有 conversation_id，无法把监听结果送回对话",
            "error_code": "no_conversation",
        }
    read_body = bool(args.get("read_body", True))
    wake = bool(args.get("wake", True))
    watch_id = new_watch_id()
    node_args: Dict[str, Any] = {
        "watch_id": watch_id,
        "target_name": target_name,
        "read_body": read_body,
    }
    if account_key:
        node_args["account_key"] = account_key
    # 加密对话：把 K_user-包裹的密钥随注册下发给节点，事件上行时它现场算 k_conv_wire，
    # 服务端才能为这个加密对话自主起 run（自己零持有）。与 executor 后台任务用的是**同一个**
    # _bg_task_key_blobs——executor 侧的下发点见 _needs_key_blobs（那条是 run_tool 路径）。
    _kcb, _kab = _bg_task_key_blobs(ctx.user_id, ctx.conversation_id)
    if _kcb:
        node_args["k_conv_blob"] = _kcb
    if _kab:
        node_args["k_agent_blob"] = _kab
    # pre-mint 加密子对话：meta 无 k_conv_blob（K_conv 镜像在父 map、服务端无 K_user 包不出 blob），
    # 节点算不出 wire。此刻本工具在**子对话自身 run 内**被调 → ambient=child_K_conv，直接寄存进 keystash，
    # 事件唤醒时 _maybe_spawn_background_run_for_task 走 keystash 兜底自持路径起 run。
    _watch_encrypted = False
    _watch_keystash_ready = False
    try:
        _wm_raw = redis_client_user.get(f"conversation:{ctx.user_id}:{ctx.conversation_id}")  # pyright: ignore[reportOptionalMemberAccess] —— 请求处理期 redis_client_user 必已注入（startup 接线）
        _watch_encrypted = bool(json.loads(_wm_raw).get("encrypted")) if _wm_raw else False
    except Exception:
        _watch_encrypted = False
    if _watch_encrypted and not _kcb:
        try:
            from agent.crypto_system.crypto_context import get_active_kconv as _gk
            _amb = _gk()
            if _amb:
                _watch_keystash_ready = bool(
                    _keystash.put(_watch_conv_keystash_name(ctx.conversation_id), _amb, _WATCH_CONV_KEYSTASH_TTL)
                )
                if _watch_keystash_ready:
                    logger.info(
                        "[wechat-watch] pre-mint 加密子对话已寄存自持 K_conv 供事件唤醒 conv=%s",
                        ctx.conversation_id,
                    )
        except Exception:
            logger.warning("[wechat-watch] 寄存子对话 K_conv 失败 conv=%s", ctx.conversation_id)
    payload = await invoke_via_resource_node(
        conn, capability=capability, action="watch", args=node_args, timeout_sec=30.0
    )
    if not isinstance(payload, dict) or not payload.get("ok"):  # pyright: ignore[reportUnnecessaryIsInstance] —— 资源节点回包为外部边界，运行时防御
        error: Dict[str, Any] = cast(Dict[str, Any], payload.get("error")) if isinstance(payload, dict) and isinstance(payload.get("error"), dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— 资源节点回包为外部边界，运行时防御
        out: Dict[str, Any] = {
            "success": False,
            "error": error.get("message") or "节点侧注册监听失败",
            "error_code": error.get("code"),
        }
        if error.get("available_sessions") is not None:
            out["available_sessions"] = error.get("available_sessions")
        return out

    data: Dict[str, Any] = cast(Dict[str, Any], payload.get("data")) if isinstance(payload.get("data"), dict) else {}
    resolved_target = str(data.get("target_name") or target_name)
    # 节点回报它能不能算出 wire（有 blob + 本机有 K_user）。加密对话且算不出时，
    # 事件仍会入队，只是不能在对话空闲时自主唤醒——如实告诉 agent，别让它以为一定会被叫醒。
    # wire_ready：节点能算 wire（有 blob+K_user）或服务端已寄存 keystash 兜底 → 都能自主唤醒。
    wire_ready = bool(data.get("wire_ready")) or _watch_keystash_ready
    encrypted_conv = bool(_kcb) or _watch_encrypted
    resource_id = _wechat_resource_id(conn_node_id, account_key or "") if account_key else ""
    register_watch(
        redis_user,
        user_id=ctx.user_id,
        conversation_id=ctx.conversation_id,
        node_id=conn_node_id,
        resource_id=resource_id,
        target_name=resolved_target,
        read_body=read_body,
        wake=wake,
        watch_id=watch_id,
    )
    return {
        "success": True,
        "data": {
            "watch_id": watch_id,
            "target_name": resolved_target,
            "node_id": conn_node_id,
            "resource_id": resource_id,
            "read_body": read_body,
            "wake": wake,
            "note": (
                "已挂上监听。该会话有新消息时会以 isMeta 消息主动通知你（对话停了会被唤醒），"
                "不用轮询、也不要在这里等。不需要了用 resource_node_wechat_unwatch 撤掉。"
            )
            + (
                ""
                if (not encrypted_conv or wire_ready or not wake)
                else "（注意：这是加密对话，但节点当前拿不到本机主密钥，所以对话停了不会被自动唤醒——"
                "消息会排队，等用户下次说话时你才看到。让用户在资源节点上重新登录一次即可恢复。）"
            ),
        },
    }


async def _execute_via_resource_node(function_name: str, arguments: Any, ctx: ToolContext) -> Dict[str, Any]:
    """把资源节点工具调用路由到「当前用户绑定、且具备该能力」的在线资源节点执行并回传。

    归属隔离：pick_connection_for_user_capability 只在 user_id 命名空间内挑连接；
    多节点具备同能力时要求显式 node_id（或 resource_id），否则歧义拒绝。
    资源寻址：resource_id = wechat:{node_id}:{account_key}，account_key 下发给节点做换号校验。
    发送门禁：send 未获批准且节点没上报 send_unconfirmed 能力时，返回确认卡结果，等用户放行后重跑。
    """
    from subsystems.resource_node_system.manager import invoke_via_resource_node

    user_id = ctx.user_id
    args: Dict[str, Any] = cast(Dict[str, Any], arguments) if isinstance(arguments, dict) else {}
    spec = _RESOURCE_NODE_TOOL_ACTION.get(function_name)
    if not spec:
        return {"success": False, "error": f"未知资源节点工具: {function_name}"}
    capability, action = spec

    # list_watches 是纯服务端查询：委托的权威副本在 Redis，不必打扰节点（节点离线也答得出来）
    if function_name == "resource_node_wechat_list_watches":
        return _list_wechat_watches_for_tool(args, ctx)

    node_id = str(args.get("node_id") or "").strip() or None
    account_key = None
    resource_id = str(args.get("resource_id") or "").strip()
    if resource_id:
        rid_node, rid_account = _parse_wechat_resource_id(resource_id)
        if not rid_node:
            return {
                "success": False,
                "error": f"resource_id 格式不对：{resource_id}（应形如 wechat:节点id:账号key，用 resource_node_wechat_list_accounts 获取）",
                "error_code": "invalid_resource_id",
            }
        if node_id and node_id != rid_node:
            return {
                "success": False,
                "error": f"resource_id 里的节点（{rid_node}）与 node_id（{node_id}）冲突，二选一即可",
                "error_code": "resource_id_node_id_conflict",
            }
        node_id, account_key = rid_node, rid_account

    conn, err = resource_node_hub.pick_connection_for_user_capability(user_id, capability, node_id)
    if err is not None:
        out: Dict[str, Any] = {
            "success": False,
            "error": err.get("message") or "资源节点不可用",
            "error_code": err.get("error"),
        }
        if err.get("node_ids") is not None:
            out["node_ids"] = err.get("node_ids")
        return out
    conn = cast("ResourceNodeConnection", conn)  # pick_connection 契约：err 为 None 时 conn 必非 None

    conn_node_id = (conn.node_id or "").strip() or "unknown"

    # ---- Phase 2.3 监听委托：watch_id 由服务端生成并绑定到当前对话 ----
    if function_name in ("resource_node_wechat_watch", "resource_node_wechat_unwatch"):
        return await _handle_wechat_watch_tool(
            function_name, args, ctx, conn, conn_node_id, account_key, capability
        )

    # 发送门禁（Phase 2.1）：默认必须用户确认；节点上报 send_unconfirmed 才免确认。
    # __double_check_approved 由 runner 在用户放行后重跑时带上（见 flops_runner._safety_prepare）。
    if (
        function_name == "resource_node_wechat_send"
        and not bool(args.get("__double_check_approved"))
        and _WECHAT_SEND_UNCONFIRMED_CAP not in (conn.capabilities or [])
    ):
        return _build_wechat_send_review(
            str(args.get("target_name") or ""), str(args.get("text") or ""), conn_node_id, account_key or ""
        )

    call_args = {k: v for k, v in args.items() if k not in _RESOURCE_NODE_INTERNAL_ARGS}
    if account_key:
        call_args["account_key"] = account_key
    # 解链要在节点上开浏览器读地址栏：热态约 1s，浏览器没在跑时要等冷启动（实测约 7s），
    # 节点内部自己有 20s 的等待上限，这里留够余量别让服务端先超时把结果丢了。
    # 取图同理：Copy 后微信可能要先下载原图（节点等 8s）、再加一次上传（节点等 20s）。
    timeout_sec = (
        45.0
        if function_name in ("resource_node_wechat_resolve_link", "resource_node_wechat_resolve_image")
        else 30.0
    )
    payload = await invoke_via_resource_node(
        conn, capability=capability, action=action, args=call_args, timeout_sec=timeout_sec
    )
    if not isinstance(payload, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 资源节点回包为外部边界，运行时防御
        return {"success": False, "error": "资源节点返回异常"}
    if payload.get("ok"):
        data = payload.get("data")
        # 账号资源补 resource_id：模型后续用它精确寻址（并让节点侧能做换号校验）
        if isinstance(data, dict):
            data = cast(Dict[str, Any], data)
            if isinstance(data.get("accounts"), list):
                for acc in cast(List[Dict[str, Any]], data["accounts"]):
                    if isinstance(acc, dict) and acc.get("account_key"):  # pyright: ignore[reportUnnecessaryIsInstance] —— 资源节点回包为外部边界，运行时防御
                        acc["resource_id"] = _wechat_resource_id(conn_node_id, str(acc["account_key"]))
                        acc.setdefault("node_id", conn_node_id)
            elif data.get("account_key"):
                data["resource_id"] = _wechat_resource_id(conn_node_id, str(data["account_key"]))
                data.setdefault("node_id", conn_node_id)
        return {"success": True, "data": data}
    error: Dict[str, Any] = cast(Dict[str, Any], payload.get("error")) if isinstance(payload.get("error"), dict) else {}
    out: Dict[str, Any] = {
        "success": False,
        "error": error.get("message") or "资源节点执行失败",
        "error_code": error.get("code"),
    }
    if error.get("available_sessions") is not None:
        out["available_sessions"] = error.get("available_sessions")
    if error.get("code") == "account_mismatch":
        # 换号了：把新旧 key 都给模型，让它重新 list_accounts 而不是盲目重试
        out["expected_account_key"] = error.get("expected_account_key")
        out["actual_account_key"] = error.get("actual_account_key")
        out["actual_resource_id"] = _wechat_resource_id(conn_node_id, str(error.get("actual_account_key") or ""))
    return out


_set_chat_dispatch_resource_node_executor(_execute_via_resource_node)


class _RedisConversationStore:
    """产品层 ``ConversationStore`` 实现：把 ``(user_id, conversation_id)`` 寻址映射到
    现有的 Redis cache-aside 读 + 「Redis 根 meta/分条 + SQLite dual-write」写路径。

    仅做 (uid, cid) ↔ conv_key 的转接 + 绑定 redis client；底层调用与历史内联版**完全一致**：
    - load  → hybrid_store.load_merged_conversation(redis, uid, cid)
    - save  → save_merged_conversation(redis, conv_key, conv, unchanged_prefix_len=...)
    - merge_meta → _merge_conv_meta_from_redis_meta_key(conv, redis, conv_key)
    """

    def __init__(self, redis_client: "SyncRedisLike"):
        self._redis: "SyncRedisLike" = redis_client

    @staticmethod
    def _key(user_id: str, conversation_id: str) -> str:
        return f"conversation:{user_id}:{conversation_id}"

    def load(self, owner_id: str, session_id: str) -> Optional[Dict[str, Any]]:
        return hybrid_store.load_merged_conversation(self._redis, owner_id, session_id)

    def save(self, owner_id: str, session_id: str, session: Dict[str, Any], *, unchanged_prefix_len: Optional[int] = None) -> None:
        save_merged_conversation(
            self._redis, self._key(owner_id, session_id), session,
            unchanged_prefix_len=unchanged_prefix_len,
        )

    def merge_meta(self, session: Dict[str, Any], owner_id: str, session_id: str) -> None:
        _merge_conv_meta_from_redis_meta_key(
            session, self._redis, self._key(owner_id, session_id)
        )


# 会话持久化 seam（chat_v2 经它读写；startup 时注入 redis-backed 实现）。
_conversation_store: Optional[SessionStore] = None

# 框架 Database 协议实现（Run 统一第 3 步；第 6 步切换后 Runtime 经它装载/落库会话）。
_kernel_database: Optional[FlopsDatabase] = None


from agent.llm_system.auxiliary_observation import install_httpx_observer, is_observing
from agent.llm_system.request_capture import capture_completion, note_unsupported
from agent.llm_system.request_capture import capture_recommendation_chat, http_options as _capture_http_options
from agent.conversation_system.reply_recommendations import RECOMMENDATION_MODEL_KWARG, wire_observer


class _FlopsLLMStreamClient:
    """产品层对框架的**唯一** LLM seam —— 内部按后端分发，litellm 只是其中一条实现。

    框架的 ``Runtime(llm=...)`` 只认一个 client 实例，各后端在此分流：
    - ``_litellm_stream``：默认路径。OpenRouter / BYOK / 各 OpenAI 兼容网关全走它。
    - ``_siwc_stream``：订阅令牌仅开放 Responses API；进程内转换，8791 仅用于离线调试。
    - DeepSeek：注册的 Responses 后端；关闭环境开关或请求 Chat 专用续写时走 litellm。
    分流判据是 ``_build_completion_kw`` → ``get_litellm_model_and_kwargs`` 写进 kwargs 的
    私有 sentinel ``flops_backend``，在这里 pop 掉、**绝不透传给 litellm**。不看 ``model``
    前缀是因为 siwc 的 market id ``siwc/<slug>`` 早已被改写成 ``openai/<slug>``，与 zhipu /
    suanli / compshare 等一众 OpenAI 兼容供应商同形，分不出来。

    后端无关的两件事留在 ``acompletion`` 本体：wire sanitize（孤儿 tool 消息整形）与首字节
    前的瞬时错误退避重试（3 次尝试、退避 0.8/2.0s、仅 ``_is_transient_llm_error`` 命中才
    重试）。``CancelledError`` 原样上抛给 orchestration 收尾。
    """

    _MAX_ATTEMPTS = 3            # 初始 + 2 次重试
    _BACKOFFS = (0.8, 2.0)       # 秒；attempt i 用 min(i-1, len-1)

    @staticmethod
    def _sanitize_wire(completion_kwargs: Dict[str, Any]) -> None:
        # wire sanitize：把位置上找不到 assistant.tool_calls 锚点的孤儿 tool 消息转 assistant 文本
        try:
            _wire = completion_kwargs.get("messages")
            if isinstance(_wire, list):
                _sanitized: List[Any] = []
                _active_tcids: Set[Any] = set()
                _converted = 0
                for _wm in cast(List[Any], _wire):
                    if not isinstance(_wm, dict):
                        _sanitized.append(_wm)
                        continue
                    _wm = cast(Dict[str, Any], _wm)
                    _r = _wm.get("role")
                    if _r == "assistant":
                        _tcs = _wm.get("tool_calls")
                        if isinstance(_tcs, list) and _tcs:
                            _active_tcids = {
                                cast(Dict[str, Any], _t).get("id") for _t in cast(List[Any], _tcs)
                                if isinstance(_t, dict) and isinstance(cast(Dict[str, Any], _t).get("id"), str)
                            }
                        else:
                            _active_tcids = set()
                        _sanitized.append(_wm)
                    elif _r == "tool":
                        _wtcid = _wm.get("tool_call_id")
                        if isinstance(_wtcid, str) and _wtcid in _active_tcids:
                            _sanitized.append(_wm)
                        else:
                            _orig_c = _wm.get("content")
                            _orig_str = (
                                _orig_c if isinstance(_orig_c, str)
                                else json.dumps(_orig_c, ensure_ascii=False) if _orig_c is not None
                                else ""
                            )
                            _preview = _orig_str[:200] + ("..." if len(_orig_str) > 200 else "")
                            _sanitized.append({
                                "role": "assistant",
                                "content": (
                                    f"[wire sanitize: 此处原是 tool result "
                                    f"(tool_call_id={_wtcid!r})，但 LLM 上下文中"
                                    f"找不到匹配的 assistant.tool_calls 锚点。"
                                    f"原内容片段: {_preview!r}]"
                                ),
                            })
                            _converted += 1
                        _active_tcids.discard(_wtcid)  # 同一 assistant 可能有多个 tool_call，只消耗当前 id
                    else:
                        _sanitized.append(_wm)
                        _active_tcids = set()
                if _converted > 0:
                    completion_kwargs["messages"] = _sanitized
                    logging.getLogger("flops.wire.sanitize").warning(
                        "WIRE SANITIZE: converted %d positionally-orphan tool msgs", _converted,
                    )
        except Exception as _e:
            logging.getLogger("flops.wire.sanitize").warning("WIRE SANITIZE failed: %s", _e)

    @staticmethod
    async def _litellm_stream(**completion_kwargs: Any) -> Any:
        """默认后端：litellm。sentinel 已被 ``acompletion`` 摘走，这里拿到的是干净 kwargs。"""
        note_unsupported()
        return await litellm.acompletion(**completion_kwargs)  # pyright: ignore[reportUnknownMemberType]

    @staticmethod
    async def _recommendation_chat_stream(
        logical_model: str, completion_kwargs: Dict[str, Any],
    ) -> AsyncIterator[StreamChunk]:
        """Use the main model's route without mutating process-wide proxy settings."""
        from agent.llm_system.proxy_config import llm_model_needs_proxy
        from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler  # pyright: ignore[reportMissingTypeStubs]
        from openai import AsyncOpenAI

        model = completion_kwargs["model"]
        api_base = completion_kwargs.get("api_base")
        _, provider, _, base = litellm.get_llm_provider(model, api_base=api_base)
        proxy = get_llm_proxy_url() if llm_model_needs_proxy(logical_model) else None
        # The injected client bypasses LiteLLM's client construction. Match its
        # chat completion timeout resolution for the scoped transport.
        timeout = completion_kwargs.get("timeout") or completion_kwargs.get("request_timeout") or 600
        sse_observer = RecommendationSseObserver()
        async with capture_recommendation_chat() as capture:
            http_opts: Dict[str, Any] = dict(_capture_http_options())
            raw_hooks = cast(Dict[str, Any], http_opts.get("event_hooks") or {})
            hooks: Dict[str, List[Any]] = {
                k: list(cast(List[Any], v)) for k, v in raw_hooks.items()
            }
            hooks.setdefault("response", []).append(sse_observer.on_response)
            http_opts["event_hooks"] = hooks
            async with httpx.AsyncClient(
                proxy=proxy, trust_env=False, timeout=timeout, **http_opts,
            ) as http:
                if provider in ("openai", "custom_openai"):
                    completion_kwargs["max_retries"] = 0
                    client = AsyncOpenAI(
                        api_key=completion_kwargs["api_key"],
                        base_url=api_base or base or "https://api.openai.com/v1",
                        http_client=cast(Any, http),  # SDK also accepts legacy httpx at runtime.
                        max_retries=0,
                    )
                else:
                    handler: Any = AsyncHTTPHandler(timeout=timeout)
                    await handler.close()
                    handler.client = http
                    client = handler
                completion_kwargs["client"] = client
                source = await _FlopsLLMStreamClient._litellm_stream(**completion_kwargs)
                stream = adapt_recommendation_litellm_stream(source, sse_observer)
                try:
                    async for chunk in stream:
                        capture(chunk)
                        yield chunk
                finally:
                    close = getattr(stream, "aclose", None)
                    if close is not None:
                        await close()

    @staticmethod
    async def _siwc_stream(**completion_kwargs: Any) -> AsyncIterator[StreamChunk]:
        """SIWC 后端：进程内把 Chat kwargs 翻成 OpenAI Responses 请求，**直接回四型流**。

        与 litellm 同约定——返回之前上游状态码已定（先拉首块），首字节前的失败照样落进
        ``acompletion`` 的退避重试。转换细节见 ``agent.llm_system.siwc_stream``。
        """
        return await _siwc_open_stream(**completion_kwargs)

    @capture_completion
    async def acompletion(self, **completion_kwargs: Any) -> AsyncIterator[StreamChunk]:
        """本步 LLM 流：sanitize → 按后端取流 → 观测包装。

        seam 对外只产框架声明的四型 ``StreamChunk``：litellm 回的是 OpenAI 鸭子
        chunk，故套一层 ``adapt_litellm_stream``；注册的 Responses 后端（SIWC、
        DeepSeek、智谱 Coding Plan）按 sentinel 分流，协议转换层自己就产四型。下游（观测、框架累积器、
        ``FlopsRunner.on_chunk``）只见四型。
        """
        _xai_request = completion_kwargs.get(_RESPONSES_BACKEND_KWARG) == "xai"
        if _xai_request:
            _xai_responses.authorize_completion(completion_kwargs)
        else:
            _x_research.reject_chat_use(str(completion_kwargs.get("model") or ""))
        recommendation_model = completion_kwargs.pop(RECOMMENDATION_MODEL_KWARG, None)
        managed_retry = completion_kwargs.pop("_flops_retry_managed", False) is True
        max_attempts = 1 if managed_retry else self._MAX_ATTEMPTS
        self._sanitize_wire(completion_kwargs)
        _backend = _responses_backend_for_kwargs(completion_kwargs)
        observe_wire = wire_observer.get()
        if observe_wire is not None:
            snapshot = dict(completion_kwargs)
            if _backend is None:
                snapshot.pop(_RESPONSES_BACKEND_KWARG, None)
            observe_wire(snapshot)
        completion_kwargs.pop(_RESPONSES_BACKEND_KWARG, None)  # sentinel 绝不透传给任何后端
        _model = str(completion_kwargs.get("model") or "")

        # 首字节前瞬时错误退避重试：拿到 stream 对象之前尚未发出任何 chunk，重试幂等且安全。
        # CancelledError 原样上抛（不重试、不吞）——取消收尾由 orchestration 负责。
        _attempt = 0
        while True:
            _attempt += 1
            try:
                if _backend is not None:
                    if _backend.name == "siwc":
                        stream = await self._siwc_stream(**completion_kwargs)
                    else:
                        stream = await _responses_open_stream(_backend, **completion_kwargs)
                elif isinstance(recommendation_model, str):
                    stream = self._recommendation_chat_stream(recommendation_model, completion_kwargs)
                else:
                    # 包装在 await 之后：首字节前的上游错误仍由上面那次 await 抛出，
                    # 落进本循环的退避重试（adapt 是 async generator，调用不触发迭代）。
                    stream = adapt_litellm_stream(await self._litellm_stream(**completion_kwargs))
                return observe_llm_stream(stream, model=_model)
            except asyncio.CancelledError:
                raise
            except Exception as _err:
                if not _xai_request and _is_transient_llm_error(_err) and _attempt < max_attempts:
                    _bo = self._BACKOFFS[min(_attempt - 1, len(self._BACKOFFS) - 1)]
                    private = is_observing()
                    status_code = getattr(_err, "status_code", None)
                    logging.getLogger("flops.llm.stream").warning(
                        "LLM 首字节前瞬时错误，退避重试 attempt=%d/%d backoff=%.1fs backend=%s type=%s status=%r cause=%r err=%r",
                        _attempt, self._MAX_ATTEMPTS, _bo, _backend.name if _backend is not None else "litellm",
                        type(_err).__name__,
                        status_code if not private or isinstance(status_code, int) else None,
                        None if private else _err.__cause__,
                        None if private else str(_err)[:200],
                    )
                    await asyncio.sleep(_bo)
                    continue
                raise


install_httpx_observer()

# LLM 流式补全 seam（chat_v2 每步经它调 LLM；无 redis 依赖，import 期即可实例化）。
_llm_stream_client: LLMStreamClient = _FlopsLLMStreamClient()
_set_chat_dispatch_llm(_llm_stream_client)



# 导入配置
try:
    import config as _config
    LITELLM_OPENROUTER_API_KEY = getattr(_config, "LITELLM_OPENROUTER_API_KEY", os.getenv("LITELLM_OPENROUTER_API_KEY", ""))
    MINIMAX_API_KEY = getattr(_config, "MINIMAX_API_KEY", os.getenv("MINIMAX_API_KEY", ""))
    DASHSCOPE_API_KEY = getattr(_config, "DASHSCOPE_API_KEY", os.getenv("DASHSCOPE_API_KEY", ""))
    BOUNDLESSAI_API_KEY = getattr(_config, "BOUNDLESSAI_API_KEY", os.getenv("BOUNDLESSAI_API_KEY", ""))
    AIPRIMETECH_API_KEY = getattr(_config, "AIPRIMETECH_API_KEY", os.getenv("AIPRIMETECH_API_KEY", ""))
    DEEPSEEK_API_KEY = getattr(_config, "DEEPSEEK_API_KEY", os.getenv("DEEPSEEK_API_KEY", ""))
    BAILIANPLAN_API_KEY = getattr(_config, "BAILIANPLAN_API_KEY", os.getenv("BAILIANPLAN_API_KEY", ""))

    # LLM 调用落盘日志开关已随 llm_system.request_log 模块自读 config。
except ImportError:
    # 如果 config.py 不存在，使用环境变量作为后备
    LITELLM_OPENROUTER_API_KEY = os.getenv("LITELLM_OPENROUTER_API_KEY", "")  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化
    MINIMAX_API_KEY = os.getenv("MINIMAX_API_KEY", "")  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化
    DASHSCOPE_API_KEY = os.getenv("DASHSCOPE_API_KEY", "")  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化
    BOUNDLESSAI_API_KEY = os.getenv("BOUNDLESSAI_API_KEY", "")  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化
    AIPRIMETECH_API_KEY = os.getenv("AIPRIMETECH_API_KEY", "")  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化
    DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化
    BAILIANPLAN_API_KEY = os.getenv("BAILIANPLAN_API_KEY", "")  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化


# 开发: uvicorn server:app --host 0.0.0.0 --port 8300 --reload
from infra.device_attribution import DeviceAttributionMiddleware, current_origin_device_id, sanitize_device_id
from agent.conversation_system.task_origin import task_origin

app = FastAPI()
app.add_middleware(DeviceAttributionMiddleware)
_account_gate_file = os.environ.get("FLOPS_ACCOUNT_MAINTENANCE_FILE")
if _account_gate_file:
    from infra.maintenance_gate import AccountMaintenanceGate

    _account_gate_path = Path(_account_gate_file)
    if not _account_gate_path.is_absolute():
        raise RuntimeError("Account maintenance file requires an absolute path")
    app.add_middleware(AccountMaintenanceGate, marker=_account_gate_path)





# 与前端手动停止文案一致（须与 generate_response 内同名闭包常量保持一致）。
# 唯一定义点在 conversation_system.flops_runner（continue_agent 剥离逻辑按字面匹配，
# 两处字面量不许漂移）；此处仅保留旧名引用。
_CHAT_INTERRUPT_MARK = CHAT_INTERRUPT_MARK


# （_FlopsAgentHooks / _FlopsRunHooks 及其实例已整体退役 —— 全部钩子体与两个
#   staging 助手（stage_ask_user_question / stage_safety_review）迁入
#   conversation_system.flops_runner；Run 统一第 9 步的钩子部分完成。）









# ── driver 工厂与 JSON 修复/简报文本已迁出（Run 统一第 9 步）；保留旧名引用 ──
from agent.llm_system.prompts import (
    _LLM_EXECUTOR_SELECTION_POLICY,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _LLM_RUNTIME_GLOSSARY,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
)
from agent.conversation_system.flops_runner import (
    execute_manual_compaction as _execute_manual_compaction,
    inflight_run_keys as _inflight_run_keys,
    set_executor_inflight_cancel as _set_flops_runner_executor_cancel,
    set_event_serializer as _set_flops_runner_event_serializer,
    set_server_version as _set_flops_runner_server_version,
    set_session_log_opener as _set_flops_runner_session_log_opener,
    set_sse_serializer as _set_flops_runner_sse_serializer,
    set_sidebar_refresh_notifier as _set_flops_runner_sidebar_notifier,
    set_conversation_summary_notifier as _set_flops_runner_summary_notifier,
    set_pending_decision_notifier as _set_flops_runner_pending_decision_notifier,
)


# -------------------- Server 版本 / changelog --------------------
# 与 FlopsDesktop python_core / FlopsMobile / FlopsWeb 等子模块保持一致的轻量约定：
# - version.txt 单行 semver
# - changelog.json 数组：[{version, date, changes: [...]}]，最新在前
# 模块加载时读一次；watchfiles --reload 时自动重新读。
def _read_server_version_and_changelog() -> Tuple[str, List[Any]]:
    # version.txt / changelog.json 跟 server 后端代码一起放在 backend/ 下，
    # 与前端 submodule（FlopsWeb 等）在目录层级上区分开。
    base = Path(__file__).resolve().parent / "backend"
    ver = ""
    try:
        v = (base / "version.txt").read_text(encoding="utf-8").strip()
        if v:
            ver = v
    except Exception:
        pass
    cl: List[Any] = []
    try:
        raw = (base / "changelog.json").read_text(encoding="utf-8")
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            cl = cast(List[Any], parsed)
    except Exception:
        pass
    return ver, cl


SERVER_VERSION, SERVER_CHANGELOG = _read_server_version_and_changelog()

# 模块导入时刻——uvicorn --reload 每次 kill+respawn 都会重置这个时间戳，
# 因此可以用作 worker 的"上线时间"，给 admin 服务器管理面板显示 uptime。
SERVER_STARTED_AT = datetime.now(timezone.utc)


def _read_last_reload_trigger() -> Optional[Dict[str, Any]]:
    """从 Redis 读取最近一次 /api/admin/reload-server 的触发记录。
    跨 worker 重启保留——重启后 admin 面板仍能显示是谁、什么时候触发的本次重启。"""
    if not redis_client_user:
        return None
    try:
        raw = redis_client_user.get("server:last_reload_trigger")
    except Exception:
        return None
    if not raw:
        return None
    try:
        d = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        return cast(Dict[str, Any], d) if isinstance(d, dict) else None
    except Exception:
        return None


@app.get("/api/server-info")
async def get_server_info() -> Dict[str, Any]:
    """前端可调取展示版本号与 changelog；客户端兼容性追踪也可读这里。
    admin 服务器管理面板额外用 started_at / native_skills / last_reload_trigger
    渲染状态卡。"""
    try:
        native_skills = agent.skill_system.native.list_native_skills()
    except Exception:
        native_skills = []
    return {
        "server_version": SERVER_VERSION,
        "changelog": SERVER_CHANGELOG,
        "started_at": SERVER_STARTED_AT.isoformat(),
        "native_skills": native_skills,
        "last_reload_trigger": _read_last_reload_trigger(),
    }

# 配置 CORS：带 Origin 时会覆盖路由的 expose 列表，文件通道头须在此同步声明。
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # 在生产环境中应该限制具体域名
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Flops-Input-Id", "ETag", "Content-Range", "Content-Length", "X-File-Version", "X-File-Size", "X-File-Request-Id", "X-File-Id", "X-File-Session", "X-File-Max-Edit-Bytes"],
)


# -------------------- 客户端最低支持版本网关 --------------------
# 任何请求若带 X-Client-Platform + X-Client-Version 头、且低于
# backend/min_supported_versions.json 中该 platform 的阈值，直接返回 426。
# 客户端在网络层拦截 426 → 弹强制升级遮罩，避免旧端继续打老 schema。
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import JSONResponse, Response
from subsystems.releasing_system.client_compat import is_client_version_supported, get_min_supported_versions

# 兜底接口（即便客户端被网关锁住，这些路径仍要能访问）
_CLIENT_COMPAT_BYPASS_PREFIXES = (
    "/api/server-info",
    "/api/client/compatibility",
    "/api/executor/compatibility",
    "/api/about/components",
    "/api/releases/",
)


class _ClientVersionGate(BaseHTTPMiddleware):
    @override
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.url.path or ""
        # 临时埋点（用完即删，勿 commit）：对 GET /api/conversations/{cid}（不含子路径）测
        # 中间件视角的整请求时长，与 handler 内 [GETTIME] TOTAL 对比 → 差值 = 依赖解析(鉴权)+序列化+排队。
        _probe_this = (
            request.method == "GET"
            and path.startswith("/api/conversations/")
            and path.count("/") == 3
            and not path.endswith("/stream")
        )
        if _probe_this:
            _mw_t0 = time.monotonic()
            try:
                resp = await call_next(request)
            finally:
                _gettime_probe_logger.info(
                    "[MWTIME] %s server_total=%.3f", path, time.monotonic() - _mw_t0
                )
            return resp
        if any(path.startswith(p) for p in _CLIENT_COMPAT_BYPASS_PREFIXES):
            return await call_next(request)
        platform = request.headers.get("x-client-platform")
        version = request.headers.get("x-client-version")
        if platform:
            ok, minimum, msg = is_client_version_supported(platform, version)
            if not ok:
                return JSONResponse(
                    status_code=426,
                    content={
                        "detail": msg,
                        "platform": platform,
                        "min_supported_version": minimum,
                        "reported_version": (version or "").strip(),
                    },
                )
        return await call_next(request)


app.add_middleware(_ClientVersionGate)


# ── 临时硬计时中间件（GET /conversations/{id} 全程：调度→handler→JSON序列化；用完即删，勿 commit）──
class _GetConvProbeMiddleware(BaseHTTPMiddleware):
    @override
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        import re as _re
        path = request.url.path or ""
        is_target = bool(_re.fullmatch(r"/api/conversations/[A-Za-z0-9_-]{16,}", path))
        if not is_target:
            return await call_next(request)
        _m0 = time.monotonic()
        response = await call_next(request)
        _m1 = time.monotonic()
        try:
            _clen = response.headers.get("content-length") or "?"
        except Exception:
            _clen = "?"
        try:
            _gettime_probe_logger.info(
                "[MWTIME] path=%s | full_in_app=%.3f resp_bytes=%s",
                path, _m1 - _m0, _clen,
            )
        except Exception:
            pass
        return response


app.add_middleware(_GetConvProbeMiddleware)


@app.get("/api/client/compatibility")
async def api_client_compatibility():
    """公开：返回各前端平台的最低支持版本表，供客户端自检 / 关于面板展示。"""
    return {"min_supported_versions": get_min_supported_versions()}


app.include_router(resource_node_api_router)

# ── Extracted routers ─────────────────────────────────────────────────────────
from subsystems.user_prefs_system import api as _r_user_prefs
# Admin 抽取（8ecbab2）时 _flatten_conv_meta_for_api 随迁 routers.admin，但会话列表端点仍在用。
# routers.admin 依赖不存在的 common.config（死模块，从未接线），不可导入；
# 用同源实现 database.hybrid_store._flatten_conv_meta（admin 那份即其改名复制品）。
from agent.conversation_system.data.hybrid_store import _flatten_conv_meta as _flatten_conv_meta_for_api  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
from agent.identity_system import api as _r_agentf
from agent.llm_system import api as _r_models
from agent.llm_system import siwc_api as _r_siwc
from agent.llm_system import codex_api as _r_codex
from agent.llm_system import subscription_usage as _r_subscription_usage
from subsystems.auth_system import api as _auth_api
from agent.usage_system import api as _usage_api
from agent.tools.flowdoc import api as _r_flowdoc
from agent.tools.flowtask import api as _r_flowtask
from subsystems.asr_system import api as _r_asr
from subsystems.tts_system import api as _r_tts
from subsystems.asr_system import dev_recorder as _r_dev_recorder
from agent.memory_system import api as _r_dream
from subsystems.asr_system import remote_mic as _r_remote_mic
from subsystems.presence_system import api as _r_beacon
from subsystems.cobrowser_proxy_system import router as _r_cobrowser_proxy_router
from subsystems import external_wait_system as _external_wait
from agent.tools.github import api as _r_github
app.include_router(_r_user_prefs.router)
app.include_router(_r_cobrowser_proxy_router)
app.include_router(_external_wait.router)
app.include_router(_r_agentf.router)
app.include_router(_r_models.router)
app.include_router(_r_codex.router)
app.include_router(_r_subscription_usage.router)
app.include_router(_r_siwc.router)  # Sign in with ChatGPT：/api/user/siwc/*（用户自己的 ChatGPT 订阅）
app.include_router(_auth_api.router)   # transport 公钥
app.include_router(_usage_api.router)
app.include_router(_r_flowdoc.router)  # incl. FlowBase proxy: /api/base/* + /api/base/ws/{table_id}
app.include_router(_r_flowtask.router)
app.include_router(_r_asr.router)
app.include_router(_r_tts.router)
app.include_router(_r_dev_recorder.router)
app.include_router(_r_dream.router)
app.include_router(_r_remote_mic.router)  # 跨设备语音输入：电脑长按 mic 邀请手机收音
app.include_router(_r_beacon.router)  # 设备信标：四端实时在线目录（喂养 remote_mic /phones）

# 子系统需要的 agent 层函数在这里注入（子系统不 import agent 层，分层见 docs/devdoc/BACKEND-LAYOUT.md）
from subsystems.tts_system import audio_persist as _audio_persist
from subsystems.resource_node_system import api as _resource_node_api
from agent.llm_system.model_runtime_params import get_model_runtime_params as _get_model_runtime_params
_audio_persist.configure(
    get_conversation=hybrid_store.get_conversation,
    attach_message_audio=hybrid_store.attach_message_audio,
)
_resource_node_api.configure(runtime_params_lookup=_get_model_runtime_params)
app.include_router(_r_github.router)  # GitHub 集成：/api/integrations/github/*（独立凭证仓库）


# ─────────────────────────────────────────────────────────────────────────────

# 配置 litellm
if LITELLM_OPENROUTER_API_KEY:
    os.environ["LITELLM_OPENROUTER_API_KEY"] = LITELLM_OPENROUTER_API_KEY
    os.environ["OPENROUTER_API_KEY"] = LITELLM_OPENROUTER_API_KEY  # 有些版本可能需要这个
else:
    print("⚠️ 警告: LITELLM_OPENROUTER_API_KEY 未设置")
    print("   请检查 config.py 文件或设置环境变量 LITELLM_OPENROUTER_API_KEY")
if MINIMAX_API_KEY:
    os.environ["MINIMAX_API_KEY"] = MINIMAX_API_KEY
if DASHSCOPE_API_KEY:
    os.environ["DASHSCOPE_API_KEY"] = DASHSCOPE_API_KEY  # LiteLLM DashScope 直连 Qwen 使用
if DEEPSEEK_API_KEY:
    os.environ["DEEPSEEK_API_KEY"] = DEEPSEEK_API_KEY
# 关闭 LiteLLM 的冗余日志：不打印 "Provider List" 链接、每次 completion 的 model/provider 等
litellm.suppress_debug_info = True
logging.getLogger("LiteLLM").setLevel(logging.WARNING)


# 首字节前可安全重试的瞬时 LLM 错误判定。
# 典型：DeepSeek "Server disconnected"（httpx RemoteProtocolError，供应商没发响应就断连，
# 被 litellm 贴成 status_code=500 的 InternalServerError）、5xx、超时、429 限流。
# 这些错误在拿到 stream / 发出首个 chunk *之前* 抛出时可幂等重试；流式途断不适用（见调用点注释）。
_TRANSIENT_LLM_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
_TRANSIENT_LLM_EXC_NAMES = frozenset({
    "InternalServerError", "ServiceUnavailableError", "APIConnectionError",
    "APIConnectionError", "Timeout", "APITimeoutError", "RateLimitError",
})
_TRANSIENT_LLM_MSG_HINTS = (
    "server disconnected", "connection error", "connection reset", "connection aborted",
    "peer closed connection", "temporarily unavailable", "service unavailable",
    "overloaded", "try again", "read timeout", "timed out",
)


def _is_transient_llm_error(e: BaseException) -> bool:
    """该 LLM 异常是否属于首字节前可退避重试的瞬时故障。保守：拿不准判 False（立即上抛）。"""
    # Responses may wrap a deterministic provider context rejection in HTTP 502.
    # It has its own one-shot compaction recovery and must never fall through to
    # the generic whole-step retry budget (especially after visible/hosted output).
    try:
        from agent.conversation_system.context_policy import is_explicit_context_overflow
        if is_explicit_context_overflow(e):
            return False
    except Exception:
        pass
    explicit = getattr(e, "retryable", None)
    if isinstance(explicit, bool):
        return explicit
    status = getattr(e, "status_code", None)
    if isinstance(status, int) and status in _TRANSIENT_LLM_STATUS:
        return True
    if type(e).__name__ in _TRANSIENT_LLM_EXC_NAMES:
        return True
    msg = str(e).lower()
    return any(h in msg for h in _TRANSIENT_LLM_MSG_HINTS)

# 连接到 Redis 数据库
# redis_client (db=21): 存储云盘文件/文件夹等业务数据
redis_client = Redis(
    host='localhost',
    port=6379,
    db=21,
    decode_responses=False,  # 保持bytes格式，避免重复编码
    socket_connect_timeout=5,
    socket_timeout=5,
    retry_on_timeout=True,
    health_check_interval=30
)
redis_clients.redis_client = redis_client  # share with routers/helpers

# redis_client_user (db=7): 存储用户相关数据（用户信息、访问令牌）
# 由 user_system 在 startup 时初始化，这里先设为 None
redis_client_user: "Optional[SyncRedisLike]" = None

# 注意：register_user_apis(app, register_redis_init=False) 必须在文件末尾调用（见文末）。
# 其中含 GET /api/user/{user_id}，若先于本文件内更具体的 /api/user/usage-summary、
# /api/user/layout-preferences 等注册，会错误匹配 user_id="usage-summary" 并返回 404。
# init_user_redis 须在本段 startup_event 之前注册，否则 startup_event 读不到 app.state.redis_user。

from subsystems.user_system.redis_config import redis_url_from_env
_user_redis_url = redis_url_from_env("FLOPS_USER_REDIS_URL")
if os.getenv("FLOPS_ACCOUNT_PEERS") and not _user_redis_url and not _ordinary_account_redis:
    raise RuntimeError("Account peers require FLOPS_USER_REDIS_URL with a named identity")
if _user_redis_url:
    init_user_redis(app, redis_url=_user_redis_url)
else:
    init_user_redis(app)

# Core 私有端口转发与主服务同进程、同生命周期。其导出/授权/流状态只在本
# worker 内存中；shutdown/reload 会先关闭会话并全部清空，不会在重连后暗自恢复。
from subsystems.port_relay_system import install as _install_port_relay
_install_port_relay(app)

# 对话准入：本进程拥有哪些对话分片、每个对话同一时刻只放一个准入（设计与部署现状见 admission 模块文档）。
from agent.conversation_system import admission as _admission
_admission_gate = _admission.AdmissionGate(_admission.ShardConfig.from_env())


@app.on_event("startup")  # pyright: ignore[reportDeprecated] —— FastAPI on_event 沿用（lifespan 迁移另议）
def _startup_claim_conversation_shard() -> None:  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
    """先于 recovery sweep 等一切启动步骤：拿到本分片的独占文件锁才继续，同一份数据第二个 worker 直接起不来。
    锁文件与 SQLite 同目录，测试/harness 的隔离库自然落到隔离目录。"""
    from infra.sqlite import DB_PATH as _sqlite_db_path
    path = _admission.claim_shard(_sqlite_db_path.parent, _admission_gate.config)
    logger.info("conversation shard claimed: %s", path)


# 在 startup 事件中设置 redis_client_user 和导航工具的 Redis 客户端
@app.on_event("startup")  # pyright: ignore[reportDeprecated] —— FastAPI on_event 沿用（lifespan 迁移另议）
def startup_event() -> None:
    global redis_client_user, _chatv2_store
    # 让 redis_client_user 指向 user_system 创建的连接
    redis_client_user = app.state.redis_user
    # 同步到 app_state 供各 router / helper 模块使用
    redis_clients.redis_client_user = redis_client_user
    # ── 注入 server 侧 late-bound 全局到从 tool_defs 拆出的模块（修复 __globals__ 悬空）──
    # 这些 helper 定义在本文件，被拆出的模块按名引用；在 redis_client_user 就绪后统一注入。
    import agent.conversation_system.title_agent as _ts_title
    import agent.conversation_system.message_normalize as _ts_msgnorm
    import agent.tools.sensitive.review as _ts_sensrev
    _ts_title.get_time_offset = get_time_offset
    _ts_msgnorm._enqueue_video_preview_job = _enqueue_video_preview_job  # pyright: ignore[reportPrivateUsage] —— late-bound 注入：模块级 helper 挂到子模块（历史接线，行为不变）
    _ts_msgnorm._send_run_tool_and_wait_stream = _send_run_tool_and_wait_stream  # pyright: ignore[reportPrivateUsage] —— late-bound 注入：模块级 helper 挂到子模块（历史接线，行为不变）
    # 安全审核只需要一件事：审核员的 LLM 调用落盘存证。
    # 执行端相关的 6 个符号已随「查工作区根目录」一并搬到 tools.executor_workspace
    # —— 那是执行端域的知识，不该住在安全审核模块里。
    _ts_sensrev._write_llm_request_log = _write_llm_request_log  # pyright: ignore[reportPrivateUsage] —— late-bound 注入：模块级 helper 挂到子模块（历史接线，行为不变）
    import agent.tools.executor_workspace as _ts_wr
    _ts_wr.redis_client_user = redis_client_user
    # 执行端相关依赖已全部搬到 tools.executor_routing，那边直接 import 即可，
    # 无需注入 —— 注入只该用于「真的绕不开循环依赖」的场合。
    import agent.tools.executor_routing as _ts_route
    _ts_route.redis_client_user = redis_client_user
    import agent.tools.executor_memory as _ts_emem
    _ts_emem.redis_client_user = redis_client_user
    import agent.tools.sensitive.review as _ts_srev
    _ts_srev.redis_client_user = redis_client_user
    # Admin router 的 redis：模块级 register_admin_routes 调用发生在本 startup 之前，
    # 那时 redis_client_user 还是 None，故在此补注入（其余符号在注册时已注入完毕）。
    import subsystems.admin_system.api as _r_admin_mod
    _r_admin_mod.redis_client_user = redis_client_user
    # 设置导航工具模块使用的 Redis 客户端
    set_redis_client(redis_client_user)
    # 视频预览镜像 worker 用同一个 db=7 客户端，patch conv root meta.attachments[*].preview
    _video_preview_set_redis_client(redis_client_user)
    # 上一次进程崩溃可能让 attachment.preview.state 卡在 pending，启动时重新 enqueue
    try:
        _video_preview_recover_pending_on_boot(redis_client_user)
    except Exception:
        logger.exception("video_preview recover_pending_on_boot failed")
    # chat_v2 run 的 Redis 持久化（buffer / meta / active_runs 集合）：
    # 让 SSE 事件历史跨进程存活，使 reload 后前端 subscribe_only 能拿到完整内容。
    _chatv2_store = ChatV2RunStore(redis_client_user)
    # 会话持久化 seam：注入 redis-backed 实现（chat_v2 经 _conversation_store 读写）。
    global _conversation_store
    _conversation_store = _RedisConversationStore(cast("SyncRedisLike", redis_client_user))
    # staging 的挂起落库用同一 ConversationStore（flops_runner 模块注入）
    _set_flops_runner_conversation_store(_conversation_store)
    _set_flops_runner_sidebar_notifier(_inbox_sse_notify_sidebar_refresh)
    _set_flops_runner_summary_notifier(_inbox_sse_notify_conversation_summary)
    _set_flops_runner_pending_decision_notifier(_inbox_sse_notify_pending_decision)
    from agent.conversation_system import reply_recommendations
    reply_recommendations.notify_ready = _inbox_sse_notify_reply_update
    # run.stop() → 执行端在途任务 cancel_tool（/cancel 端点仍保留直接下发以覆盖
    # 无活跃 run 的后台任务场景；双发幂等——执行端对已结束任务的 terminate 是 no-op）
    _set_flops_runner_executor_cancel(_executor_cancel_inflight_for_conversation)
    # §5 常量上收：进程级部署事实一次注入。
    # 单事件 → SSE 字符串的产品序列化器（GAP-1）：FlopsRunner.emit 在边界调它。
    _set_flops_runner_event_serializer(to_sse)
    _set_flops_runner_sse_serializer(lambda gen: _sse_serialize(gen))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType] —— 旧生成器形态，已不用（待清）
    _set_flops_runner_server_version(SERVER_VERSION)
    _set_flops_runner_session_log_opener(_flops_session_log_open)
    # 框架 Database 协议实现（Run 统一第 3 步）：Runtime.load_session/save_session 走它。
    # 第 6 步切换前 chat_v2 尚不经过这里；先注入是为了让接线路径在生产环境随启动被验证。
    global _kernel_database
    _kernel_database = FlopsDatabase(
        redis_client_user, merge_root_meta=_merge_conv_meta_from_redis_meta_key
    )
    # chat_v2 基座 runtime 接上 Database：chat_stream 前奏经 runtime.load_session 装载会话。
    runtime.database = _kernel_database
    # 接上 RunStore（同一 ChatV2RunStore 实例）：run 日志/终态持久化由框架机制承担
    #（构造 create_run、emit 落段、finish/interrupt 落标），产品不再自己 tee。
    runtime.run_store = _chatv2_store  # pyright: ignore[reportAttributeAccessIssue] —— 需在 conversation_system/chatv2_state_impl.py 侧对齐 RunStore 协议（参数名 owner_id/session_id、append_chunks/replace_chunk 返回值）
    # 会话活跃标记的产品语义钩子：标记本体由框架单一 owner 维护（start 写 / 终态守卫清），
    # unread 语义与 inbox 广播是产品 wire，挂在变更钩子上。
    runtime.on_session_run_marked = _on_session_run_marked
    runtime.on_session_run_cleared = _on_session_run_cleared
    # 屏蔽部分路径的 Uvicorn 访问日志（local_executor 心跳、/api/llm/v1 LiteLLM 网关等）
    uvicorn_access = logging.getLogger("uvicorn.access")
    uvicorn_access.addFilter(_SuppressNoisyUvicornAccessLog())
    logging.getLogger("uvicorn.error").addFilter(_SuppressExecutorWebSocketUvicornErrorLog())
    _setup_resource_node_llm_access_file_logging()
    # 会话日志：聊天请求时写入 logs/llm_logs/<user_id>/<conversation_id>.log，不打 stdout
    _setup_session_logging()
    # 加载 native skills（扫 native_skills/ 目录到内存）
    try:
        n = agent.skill_system.native.load_native_skills()
        logger.info("startup: native_skills loaded count=%d", n)
    except Exception as _e:
        logger.warning("startup: native_skills load failed: %s", _e)


@app.on_event("startup")  # pyright: ignore[reportDeprecated] —— FastAPI on_event 沿用（lifespan 迁移另议）
async def _startup_event_loop_lag_probe() -> None:  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
    """临时事件循环卡顿探针（用完即删，勿 commit）：每 50ms 醒一次，测实际间隔。
    若间隔显著 > 50ms 说明事件循环被某个同步块钉住（worker 忙、无法服务新请求/SSE）。
    把 >250ms 的卡顿带时间戳打到 logs/gettime_probe.log，便于和慢 GET 时刻对齐。"""
    try:
        diagnostic_seconds = min(3600, int(os.getenv("FLOPS_LOOP_STALL_DIAGNOSTIC_SECONDS", "0")))
    except ValueError:
        diagnostic_seconds = 0
    if diagnostic_seconds > 0:
        asyncio.create_task(watch_loop_stalls(diagnostic_seconds, _gettime_probe_logger))

    async def _sampler():
        import asyncio as _a
        interval = 0.05
        while True:
            t0 = time.monotonic()
            try:
                await _a.sleep(interval)
            except Exception:
                return
            lag = (time.monotonic() - t0) - interval
            if lag > 0.25:
                _gettime_probe_logger.info("[LOOPLAG] event loop blocked for %.3fs", lag)
    try:
        asyncio.create_task(_sampler())
    except Exception:
        pass


@app.on_event("startup")  # pyright: ignore[reportDeprecated] —— FastAPI on_event 沿用（lifespan 迁移另议）
async def _startup_clawhub_hot_cache_scheduler() -> None:  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
    """ClawHub 热榜 Playwright 缓存：每日北京时间 01:00 若数据非当日则后台重爬。"""
    r = getattr(app.state, "redis_user", None) or redis_client_user
    if not r:
        return
    try:
        import agent.skill_system.clawhub.hot_cache

        agent.skill_system.clawhub.hot_cache.start_scheduler(r)
    except Exception as e:
        logging.getLogger(__name__).warning("clawhub hot cache scheduler init failed: %s", e)



# （_build_internal_request 已退役：内部起 run 直接调 chat_stream(http_request=None)。）

async def _chatv2_self_call_resume(meta: ChatV2RunMeta) -> None:
    """对自身 chat_v2 endpoint 直接发起 in-process 调用，触发 internal_resume 分支。
    返回的 StreamingResponse 不消费——_v2_worker 已在 endpoint 内通过 asyncio.create_task spawn。

    加密对话恢复：在 await chat_stream 之前先从 kernel keystash 取回上一进程暂存的
    K_conv / K_agent，set 进当前 task 的 contextvar；chat_stream 的加密分支会识别
    出 contextvar 已有 K_conv 走 internal_resume bypass，无需 k_conv_wire。
    非加密对话：take 返回 None，contextvar 不动，chat_stream 走正常非加密路径。
    """
    rid = meta.run_id
    if _protected_wait.is_protected_run(rid):
        if _chatv2_store is not None:
            await asyncio.to_thread(_chatv2_store.mark_finished, rid, status="stopped")
        await asyncio.to_thread(
            runtime.clear_session_active_run, meta.conversation_id, owner_id=meta.user_id, run_id=rid,
        )
        return
    log = logging.getLogger(__name__)
    if redis_client_user is not None:
        _research_meta = json.loads(redis_client_user.get(f"conversation:{meta.user_id}:{meta.conversation_id}") or "{}")
        if _research_meta.get("subagent_kind") == "grok":
            # A dispatched server-tool request may already be billed; process recovery never replays it.
            if _chatv2_store is not None:
                _chatv2_store.mark_finished(rid, status="failed")
            if _research_meta.get("active_chat_v2_run_id") == rid:
                patch_conversation_root_meta(redis_client_user, f"conversation:{meta.user_id}:{meta.conversation_id}",
                    {"x_research_execution_status": "interrupted", "x_research_last_usage": _xai_responses.usage_details({})},
                    remove_fields=["active_chat_v2_run_id", "active_chat_v2_run_started_at"])
            _x_research_service.release_claim(redis_client_user, meta.user_id, meta.conversation_id, rid)
            await _conversation_run_finalize_notify(meta.user_id, meta.conversation_id, rid, "interrupted")
            return

    # 从 keystash **peek** 回 K_conv / K_agent（仅加密对话有；非加密 peek 返回 None）。
    # 关键：用 peek（读不删）而非 take（读即 unlink）。reload 风暴下，本恢复进程可能在重做
    # 几十秒的恢复前奏时又撞上一次 reload、grace 到点被 SIGKILL —— 若是 take，被取走 unlink 的
    # 那把 key（只在本进程内存）就永久丢了，下次 recovery take MISS → resume_failed（实测 HIT→MISS）。
    # peek 让 key 一直留在 keyring，进程被爆头也不丢，下次 recovery 还能读到。key 在 run 真正终态
    # （worker finally 正常/异常 / resume_failed）时才 evict；TTL 是兜底。
    _kconv_recovered: Optional[bytes] = None
    _kagent_recovered: Optional[bytes] = None
    try:
        _kconv_recovered = _keystash.peek(f"kconv:{rid}")
        _kagent_recovered = _keystash.peek(f"kagent:{rid}")
    except Exception:
        log.exception("chatv2 self-call: keystash peek failed run_id=%s", rid)
    _keystash_probe(
        f"peek rid={rid[:8]} kconv={'HIT' if _kconv_recovered else 'MISS'} "
        f"kagent={'HIT' if _kagent_recovered else 'MISS'}"
    )

    # 登记进进程内存表：供本恢复进程自身后续 reload 时 flush（幂等；key 已在 keyring 也无妨）。
    if _kconv_recovered is not None or _kagent_recovered is not None:
        _inflight_run_keys[rid] = (_kconv_recovered, _kagent_recovered)

    _kconv_token = None
    _kagent_token = None
    if _kconv_recovered is not None:
        try:
            from agent.crypto_system.crypto_context import set_active_kconv
            _kconv_token = set_active_kconv(_kconv_recovered)
            log.info(
                "chatv2 self-call: K_conv recovered from keystash run_id=%s (%dB)",
                rid, len(_kconv_recovered),
            )
        except Exception:
            log.exception("chatv2 self-call: set_active_kconv failed run_id=%s", rid)
    if _kagent_recovered is not None:
        try:
            from agent.crypto_system.crypto_context import set_active_kagent
            _kagent_token = set_active_kagent(_kagent_recovered)
        except Exception:
            log.exception("chatv2 self-call: set_active_kagent failed run_id=%s", rid)

    body = {"internal_resume_run_id": rid}
    try:
        # 直接调 chat_stream(http_request=None)——恢复续跑不再伪装 HTTP 自调用。
        await chat_stream(
            conversation_id=meta.conversation_id,
            request=body,
            http_request=None,  # pyright: ignore[reportArgumentType] —— 内部自调用不带 HTTP 传输层事实（见 chat_stream 文档）
            user_id=meta.user_id,
            x_flops_device_id=None,  # pyright: ignore[reportArgumentType] —— 同上
        )
    except _ResumeWithdrawn:
        # 用户在续跑起跑前点了停：run 已由 /cancel 落 stopped，这里不改终态、不发失败事件，
        # 只收掉为续跑暂存的钥匙。
        log.info("chatv2 self-call resume withdrawn (stopped before restart) run_id=%s", rid)
        runtime.clear_session_active_run(meta.conversation_id, owner_id=meta.user_id, run_id=rid)
        _inflight_run_keys.pop(rid, None)
        try:
            _keystash.evict(f"kconv:{rid}")
            _keystash.evict(f"kagent:{rid}")
        except Exception:
            pass
    except HTTPException as he:
        log.warning("chatv2 self-call resume HTTP %s run_id=%s detail=%s", he.status_code, rid, he.detail)
        if _chatv2_store is not None:
            try:
                _chatv2_store.append_chunks(
                    rid,
                    [
                        "data: "
                        + json.dumps(
                            {
                                "type": "v2_resume_failed",
                                "run_id": rid,
                                "error": f"http_{he.status_code}: {he.detail}",
                                "done": True,
                            },
                            ensure_ascii=False,
                        )
                        + "\n\n"
                    ],
                )
                _chatv2_store.mark_finished(rid, status="failed")  # 框架终态词表只认 done/stopped/failed：写 resume_failed 会被 active_run 当活 run，挡死待发队列
                runtime.clear_session_active_run(meta.conversation_id, owner_id=meta.user_id, run_id=rid)
                # 续起判死：清掉内存登记 + keystash 里这把已没用的 key，别给后续 reload flush 一个死 run 的 key
                _inflight_run_keys.pop(rid, None)
                try:
                    _keystash.evict(f"kconv:{rid}")
                    _keystash.evict(f"kagent:{rid}")
                except Exception:
                    pass
            except Exception:
                log.exception("chatv2 self-call resume cleanup failed run_id=%s", rid)
    except Exception:
        log.exception("chatv2 self-call resume failed run_id=%s", rid)
        if _chatv2_store is not None:
            try:
                _chatv2_store.append_chunks(
                    rid,
                    [
                        "data: "
                        + json.dumps(
                            {"type": "v2_resume_failed", "run_id": rid, "done": True},
                            ensure_ascii=False,
                        )
                        + "\n\n"
                    ],
                )
                _chatv2_store.mark_finished(rid, status="failed")  # 框架终态词表只认 done/stopped/failed：写 resume_failed 会被 active_run 当活 run，挡死待发队列
                runtime.clear_session_active_run(meta.conversation_id, owner_id=meta.user_id, run_id=rid)
                # 续起判死：清掉内存登记 + keystash 里这把已没用的 key，别给后续 reload flush 一个死 run 的 key
                _inflight_run_keys.pop(rid, None)
                try:
                    _keystash.evict(f"kconv:{rid}")
                    _keystash.evict(f"kagent:{rid}")
                except Exception:
                    pass
            except Exception:
                log.exception("chatv2 self-call resume cleanup failed run_id=%s", rid)


# ── 僵尸 active run 回收（bg_trigger 第一道锁的自愈）──────────────────────────
# 背景（2026-08-23 实测事故）：logs/bg_trigger.log 里同一个 run_id 连续 10 分钟
# SKIP(active run)，微信监听事件全被挡在门外，只能等用户主动发消息才被顺带 drain。
#
# 成因在 KernelChatV2Run.is_active()：`done=False` 且 `worker_task is None` 时它返回 True
# （注释写的是「任务尚未挂上（构造窗口）按活跃处理」）。这个窗口本意是几毫秒，但只要有
# 一条路径让 run 进了 RunPool 却没挂上驱动任务，它就**永久**是「活跃」的，把这道锁焊死。
#
# 判定僵尸要两个条件同时成立，缺一不可——**绝不能误杀正在干活的长任务**：
#   A. worker_task is None —— 本进程没有驱动它。真正在跑的 run 一定有驱动任务；
#      任务已结束的情况 is_active() 自己就返回 False 了，走不到这里。
#   B. 输出停滞 —— run 的 SSE buffer 长度在 _BG_RUN_STALL_SEC 内一个字节都没涨。
#      正常长任务会持续吐 token / 工具事件，buffer 一直在长，永远不会被判僵尸。
# 首次见到只记基线、不下结论，必须观察到「隔了这么久还是没动」才动手。
_BG_RUN_STALL_SEC = 180.0
_BG_RUN_PROGRESS: Dict[str, Tuple[int, float]] = {}  # run_id → (buffer_len, 该长度首次出现的时刻)
_BG_RUN_PROGRESS_CAP = 256


def _bg_run_output_stalled(run_id: str) -> bool:
    """run 的输出是不是已经停滞够久了（读不到长度时一律返回 False，不瞎判）。"""
    if _chatv2_store is None or not run_id:
        return False
    try:
        cur = int(_chatv2_store.buffer_len(run_id))
    except Exception:
        return False
    now = time.time()
    prev = _BG_RUN_PROGRESS.get(run_id)
    if prev is None or prev[0] != cur:
        # 第一次见到，或长度变了（说明还在产出）→ 重置基线，本次不判僵尸
        if len(_BG_RUN_PROGRESS) >= _BG_RUN_PROGRESS_CAP:
            _BG_RUN_PROGRESS.clear()  # 简单封顶：这张表只是启发式采样，清空无副作用
        _BG_RUN_PROGRESS[run_id] = (cur, now)
        return False
    return (now - prev[1]) >= _BG_RUN_STALL_SEC


async def _bg_reap_zombie_active_run(
    user_id: str, conversation_id: str, run_id: str, run: Any
) -> bool:
    """active 标记指向的 run 是僵尸吗？是就地回收并返回 True（调用方可继续唤醒）。

    回收动作与 _chat_v2_sanitize_conversation_payload 里那套「补刀 finish + 清 active 锁」
    完全一致——同一个自愈手法，只是那边由前端 GET 会话触发，这边由后台事件触发。
    """
    if getattr(run, 'worker_task', None) is not None:
        return False  # 有驱动任务 = 真在跑（任务已死的情况 is_active 已经返回 False）
    if not _bg_run_output_stalled(run_id):
        return False  # 还在产出，或刚记下基线——再等等
    _bg_trigger_log.warning(
        "REAP(僵尸 active run：无驱动任务且输出停滞 %.0fs) conv=%s run=%s",
        _BG_RUN_STALL_SEC, conversation_id, run_id,
    )
    try:
        if not run.done:
            await run.finish()
        runtime.clear_session_active_run(conversation_id, owner_id=user_id, run_id=run_id)
    except Exception:
        logging.getLogger(__name__).exception(
            "回收僵尸 active run 失败 conv=%s run_id=%s", conversation_id, run_id
        )
        return False
    _BG_RUN_PROGRESS.pop(run_id, None)
    return True

def _persist_pending_task_events_now(user_id: str, conversation_id: str) -> int:
    """Publish cards atomically; retain receipts until a run consumes the wake.

    A crash after publication or a busy/missing-key wake remains recoverable by
    replay or reconnect. Stable ids make immediate publication idempotent.
    """
    from agent.conversation_system.task_events import poll_task_events
    from agent.conversation_system.store import append_conversation_messages
    messages = poll_task_events(user_id, conversation_id, arrival="trigger")
    if not messages:
        return 0
    append_conversation_messages(
        redis_client_user, f"conversation:{user_id}:{conversation_id}", messages,
    )
    return len(messages)


async def _maybe_spawn_background_run_for_task(
    user_id: str,
    conversation_id: str,
    k_conv_wire: Optional[str] = None,
    k_agent_wire: Optional[str] = None,
    *,
    reuse_ambient_keys: bool = False,
) -> None:
    """executor 的 task_finished 到达且会话**空闲**时，自主 self-call chat_v2 起一个 run
    （background_trigger 模式），让 agent 立刻处理这条后台事件——即"触发"。
    若已有活跃 run，则什么都不做：现有 tool-loop 边界 drain 会把事件当"穿插"喂进去。

    复用 _chatv2_self_call_resume 同款 in-process self-call。加密对话靠 executor 随
    task_finished 带上来的 k_conv_wire（/ k_agent_wire）现场提供 K_conv——直接塞进
    self-call body，由 chat_stream 既有解密路径处理，服务端不持久持有 K_conv。

    ``reuse_ambient_keys``：调用方已把目标对话的 K_conv/K_agent set 进**当前 task 的
    contextvar**（flops 子 agent 完成回收时，从 keystash 取回 spawner 的密钥后如此），
    此时不要求 wire —— create_task 会把 contextvar 复制进 spawn 出去的 worker，chat_stream
    入口 unwrap_request_keys(internal_resume) 复用 ambient K_conv。与 _spawn_send_queue_drain_run
    同款机制。当场验一下 contextvar 真有 K_conv，避免起一个注定 400 的 run。
    """
    log = logging.getLogger(__name__)
    if not redis_client_user or not user_id or not conversation_id:
        return
    _can_reuse = False
    _watch_kconv_token = None  # keystash 兜底 set 的 contextvar token（finally 还原）
    _watch_kagent_token = None  # 加密 agent 的 K_agent keystash 兜底 token（finally 还原）
    _kagent_unavailable = False  # 加密 agent 但拿不到 K_agent（wire/ambient/keystash 全缺）→ 跳过注定 400 的 SPAWN
    if reuse_ambient_keys:
        try:
            from agent.crypto_system.crypto_context import (
                get_active_kconv as _gk,
                get_active_kagent as _ga,
            )
            # K_conv 或 K_agent 任一在 contextvar 即可复用（body 带 internal_key_reuse）：
            # 非加密 conv + 加密绑定 agent 的场景只有 K_agent，也须走复用、否则自调用缺 k_agent_wire 被 400。
            _can_reuse = (_gk() is not None) or (_ga() is not None)
        except Exception:
            _can_reuse = False
    key = f"conversation:{user_id}:{conversation_id}"
    try:
        # 业务只需会话级 meta（活跃标记/加密位）—— 不装载消息；标记权威在根 key，须并入根镜像
        conv = hybrid_store.load_conversation_meta(redis_client_user, user_id, conversation_id)
        if conv:
            _merge_conv_meta_from_redis_meta_key(conv, redis_client_user, key)
        if not conv:
            return
        # 已有活跃 run → 交给穿插路径，不自主起。
        active_rid = str(conv.get("active_chat_v2_run_id") or "").strip()
        if active_rid:
            run = await _chat_v2_get_run(user_id, conversation_id, active_rid)
            if run is not None and await run.is_active():
                # 先辨一下这个「活跃」是不是僵尸（无驱动任务 + 输出长期停滞）。
                # 是僵尸就地回收后继续唤醒；不是就照旧让路给穿插。
                if not await _bg_reap_zombie_active_run(
                    user_id, conversation_id, active_rid, run
                ):
                    _bg_trigger_log.info(
                        "SKIP(active run, 交给穿插) conv=%s run=%s", conversation_id, active_rid
                    )
                    return
        # B 挂起态：对话有待用户确认的挂起交互时，**别自主起 background_trigger run**——会和挂起/
        # 续起 run 并发抢 messages 落库（导致悬空 tool_call / 丢消息，正是重并发场景下的根因）。
        # 后台任务事件留在队列，等用户确认后由续起 run 续跑时的 drain 处理，不丢。
        if SUSPEND_RESUME_USER_INPUT and _get_live_pending_user_interaction(user_id, conversation_id):
            # 挂起中不自主起 run（避免与续起 run 抢 messages 落库），但**仍即时把完成事件写成消息**：
            # 否则事件攒到队列、等用户确认/发新消息时才随那个 run 的 drain 补写 —— 会落在新消息之后、
            # 次序反（完成明明早于新消息）。即时写保留待消费回执，续起/新消息 run 按稳定 ID 去重、
            # 持久化消费后才确认队列。写入位置无碍续起：续起按 tool_call_id 全量扫描定位挂起工具、不依赖尾部位置
            # （框架 Runner.apply_answer）。
            # 非加密恒可写；加密对话仅当 contextvar 有 K_conv（keystash 唤醒已 set）才能现场加密落库，
            # 否则延后到持钥的续起 run。挂起态只写卡、不 SPAWN（续起由用户确认驱动，不自主起 run）。
            _sp_enc = bool(conv.get("encrypted"))
            _sp_kconv = False
            if _sp_enc:
                try:
                    from agent.crypto_system.crypto_context import get_active_kconv
                    _sp_kconv = get_active_kconv() is not None
                except Exception:
                    _sp_kconv = False
            if (not _sp_enc) or _sp_kconv:
                try:
                    _sp_n = await asyncio.to_thread(
                        _persist_pending_task_events_now, user_id, conversation_id
                    )
                    if _sp_n:
                        _bg_trigger_log.info(
                            "WRITE(挂起中即时写%s) conv=%s events=%s（消息按序落库，不攒到续起）",
                            "·加密" if _sp_enc else "·非加密", conversation_id, _sp_n,
                        )
                except Exception:
                    log.exception("挂起中即时写失败 conv=%s", conversation_id)
                    _bg_trigger_log.exception("WRITE-FAIL(挂起中即时写) conv=%s", conversation_id)
            _bg_trigger_log.info("SKIP(对话挂起待用户确认中，后台任务延后到续起) conv=%s", conversation_id)
            return
        # 队列已空（被别的路径抢先 drain）→ 别空跑。best-effort，drain 本身是原子的。
        # 只剩 wake=False 的事件（外部等待登记回执 / 租约过期等）同样不起 run：它们只登记不唤醒。
        try:
            if not has_wakeable_pending_task_events(redis_client_user, user_id, conversation_id):
                _bg_trigger_log.info("SKIP(pending 队列无可唤醒事件) conv=%s", conversation_id)
                return
        except Exception:
            pass
        # 加密对话但既没带 k_conv_wire、也没有 ambient 复用 → 试 keystash 兜底：
        # pre-mint 加密子对话挂 watch 时（其自身 run 内，ambient=child_K_conv）已把自身 K_conv
        # 寄存进 keystash（键 kconv:watch:{conv}）。这里 peek 回来 set 进 contextvar、以
        # internal_key_reuse 驱动 —— 因为子对话没有 K_user-包裹的 k_conv_blob，节点算不出 wire，
        # 唯有这条自持路径能唤醒它。peek（不 take）：一个 watch 会反复触发，key 要留着，unwatch 时才 evict。
        if (
            bool(conv.get("encrypted"))
            and not (k_conv_wire and k_conv_wire.strip())
            and not _can_reuse
        ):
            _wk = None
            try:
                _wk = _keystash.peek(_watch_conv_keystash_name(conversation_id))
            except Exception:
                _wk = None
            if _wk:
                try:
                    from agent.crypto_system.crypto_context import set_active_kconv
                    _watch_kconv_token = set_active_kconv(_wk)
                    _can_reuse = True
                    _bg_trigger_log.info("keystash 兜底命中（watch 子对话自持 K_conv）conv=%s", conversation_id)
                except Exception:
                    _watch_kconv_token = None
            if not _can_reuse:
                _bg_trigger_log.warning(
                    "SKIP(加密对话缺 k_conv_wire 且无 ambient 复用/keystash) conv=%s", conversation_id
                )
                return
        # 非加密 conv 也可能绑定**加密 agent**（如 default agent encrypted=True）：自调用 unwrap 仍要
        # K_agent，缺则 chat_stream 400「encrypted target requires k_agent_wire」→ run 不起（采集中控
        # 94c595 反复栽的根因——subagent 完成路径有 keystash 双钥桥，但 executor 非 subagent 事件
        # 走 9966 那条只带事件 wire、不桥 K_agent）。这里把桥下沉进本函数，让**所有**唤醒入口都受益：
        # 事件没带 k_agent_wire、且 contextvar 无 ambient K_agent 时，按 conv 级 keystash 键
        # kagent:sa:conv:{cid}（spawn 加密子 agent 时寄存、7 天 TTL、同名刷新）peek 回来 set 进 contextvar，
        # 以 internal_key_reuse 驱动。peek 不 take（同 watch 桥，unwatch/TTL 才清）。
        _agent_enc = False
        try:
            _bound_aid = str(conv.get("bound_agent_id") or "").strip()
            if _bound_aid:
                from agent.identity_system.storage import _agent_record_key  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
                _araw = redis_client_user.get(_agent_record_key(user_id, _bound_aid))
                if _araw:
                    _agent_enc = bool(json.loads(_araw).get("encrypted"))
        except Exception:
            _agent_enc = False
        if _agent_enc and not (k_agent_wire and k_agent_wire.strip()):
            _has_ka = False
            try:
                from agent.crypto_system.crypto_context import get_active_kagent as _gka
                _has_ka = _gka() is not None
            except Exception:
                _has_ka = False
            if not _has_ka:
                _ak = None
                try:
                    _, _cka = _subagent_spawner_keystash_names_conv(conversation_id)
                    _ak = _keystash.peek(_cka)
                except Exception:
                    _ak = None
                if _ak:
                    try:
                        from agent.crypto_system.crypto_context import set_active_kagent
                        _watch_kagent_token = set_active_kagent(_ak)
                        _can_reuse = True
                        _bg_trigger_log.info(
                            "keystash 兜底命中（加密 agent conv 级 K_agent）conv=%s", conversation_id
                        )
                    except Exception:
                        _watch_kagent_token = None
                if _watch_kagent_token is None:
                    # keystash 也没有（key 超 TTL / 从没 spawn 过加密子 agent）→ 自调用注定 400。
                    # 非加密 conv 的入队即写（下方 path A）仍会落卡保住可见性；跳过这次必失败的 SPAWN，
                    # 事件留队列待下次带钥 run（用户消息 / 带 wire 事件）drain。
                    _kagent_unavailable = True
    except Exception:
        log.exception("background trigger precheck failed conv=%s", conversation_id)
        _bg_trigger_log.exception("ERROR precheck conv=%s", conversation_id)
        return

    # ── A · 入队即写（治本）───────────────────────────────────────────────
    # idle 唤醒点（已过 active-run / 挂起 / 队列空 三道 SKIP，此刻队列**非空**）：先把 pending 事件
    # **立刻**落成消息 + 存库，无论随后的 SPAWN 是否落地成 run。队列回执仍保留：
    # SPAWN 的 run 按稳定 ID 去重并确认；失败／busy／断线不会抹掉下一次唤醒依据。
    # 用户刷新即可见完成卡，不再「发消息才蹦出来」；**SPAWN 仍照旧发（在队列空门禁之后），负责让
    # agent 去 act** —— 即时写不能提前到门禁之前，否则门禁误判队列空而 SKIP、run 不起、agent 不被驱动。
    # 加密对话：仅当此刻 contextvar 里有 K_conv（keystash 唤醒已 set、reuse_ambient）才能现场加密落库；
    # 无钥则跳过即时写、留给随后 run 的 drain（同非加密效果，只是可见性稍晚）。
    _enc = bool(conv.get("encrypted"))
    _kconv_in_ctx = False
    if _enc:
        try:
            from agent.crypto_system.crypto_context import get_active_kconv
            _kconv_in_ctx = get_active_kconv() is not None
        except Exception:
            _kconv_in_ctx = False
    if (not _enc) or _kconv_in_ctx:
        try:
            _pre_n = await asyncio.to_thread(
                _persist_pending_task_events_now, user_id, conversation_id
            )
            if _pre_n:
                _bg_trigger_log.info(
                    "WRITE(入队即写%s) conv=%s events=%s（消息已落库；随后仍 SPAWN 驱动 agent）",
                    "·加密 keystash-K_conv" if _enc else "·非加密", conversation_id, _pre_n,
                )
        except Exception:
            log.exception("入队即写失败 conv=%s", conversation_id)
            _bg_trigger_log.exception("WRITE-FAIL(入队即写) conv=%s", conversation_id)

    # 加密 agent 但 K_agent 三路（wire/ambient/keystash）全缺：SPAWN 必 400（run 起不来）。path A 的
    # 入队即写已保住可见性（非加密 conv），这里跳过注定失败的自调用，避免刷 400 噪音；事件留队列，待
    # 下次带钥 run（用户消息 / 带 wire 的完成事件）drain 时驱动 agent。
    if _kagent_unavailable:
        _bg_trigger_log.warning(
            "SKIP-SPAWN(加密 agent 缺 K_agent：wire/ambient/keystash 全缺，事件已入队即写待带钥 run) conv=%s",
            conversation_id,
        )
        if _watch_kconv_token is not None:
            try:
                from agent.crypto_system.crypto_context import clear_active_kconv
                clear_active_kconv(_watch_kconv_token)
            except Exception:
                pass
        return

    body: Dict[str, Any] = {"background_trigger": True}
    if _can_reuse:
        # 入口 unwrap_request_keys(internal_resume) 据此复用 contextvar 里已在的 K_conv/K_agent
        body["internal_key_reuse"] = True
    if k_conv_wire and k_conv_wire.strip():
        body["k_conv_wire"] = k_conv_wire.strip()
    if k_agent_wire and k_agent_wire.strip():
        body["k_agent_wire"] = k_agent_wire.strip()
    _bg_trigger_log.info(
        "SPAWN background_trigger run conv=%s (k_conv_wire=%s k_agent_wire=%s ambient=%s)",
        conversation_id, bool(k_conv_wire), bool(k_agent_wire), _can_reuse,
    )
    _self_call_raised = False  # self-call 是否抛错（400/EXC）→ 决定自检判「未落地」的口径
    try:
        # runtime.start 在函数内 spawn 驱动任务；返回的 StreamingResponse 不消费。
        await chat_stream(
            conversation_id=conversation_id,
            request=body,
            http_request=None,  # pyright: ignore[reportArgumentType] —— 内部自调用不带 HTTP 传输层事实（见 chat_stream 文档）
            user_id=user_id,
            x_flops_device_id=None,  # pyright: ignore[reportArgumentType] —— 内部自调用不带 HTTP 传输层事实（见 chat_stream 文档）
        )
    except HTTPException as he:
        # 409 = 期间已有 run 起来了（穿插会处理）；400 = 缺 key 等。
        # C · 落文件日志：这条 INFO 原来只进 stdout（screen，不落盘），历史抓不到失败原因。
        # 现在同步写 bg_trigger.log，下次自调用 raise 能抓到 status + detail 真实异常。
        log.info(
            "background trigger self-call HTTP %s conv=%s detail=%s",
            he.status_code, conversation_id, he.detail,
        )
        _bg_trigger_log.warning(
            "SELF-CALL HTTP %s conv=%s detail=%s", he.status_code, conversation_id, he.detail,
        )
        _self_call_raised = True
    except Exception as _sc_e:
        log.exception("background trigger self-call failed conv=%s", conversation_id)
        _bg_trigger_log.exception("SELF-CALL EXC conv=%s: %s", conversation_id, _sc_e)
        _self_call_raised = True
    finally:
        # 还原 keystash 兜底 set 的 contextvar（worker 已由 create_task 复制到自己的快照，clear 不影响它）
        if _watch_kconv_token is not None:
            try:
                from agent.crypto_system.crypto_context import clear_active_kconv
                clear_active_kconv(_watch_kconv_token)
            except Exception:
                pass
        if _watch_kagent_token is not None:
            try:
                from agent.crypto_system.crypto_context import clear_active_kagent
                clear_active_kagent(_watch_kagent_token)
            except Exception:
                pass

    # ── B · idle 自调用落地自检（补强）───────────────────────────────────
    # self-call 只在函数内 spawn 驱动任务即返回（StreamingResponse 不消费），真正的 entry-drain 在那个
    # **异步任务**里跑；旧实现同协程紧接着读 LLEN 是**竞态**——run 已落地、只是异步 drain 未及，也会读到
    # pending>0，把这种正常情况误报成「未落地」（历史 1232 次里 ~98.5% 是这种噪音）。改判据：
    #   · self-call 抛错（400/EXC，上面已单独 WARN）→ run 真没起 → 判未落地，非加密走兜底入队即写；
    #   · self-call 未抛错 → 让出事件循环给驱动任务 drain 的机会，再复查；仍非空则查 run 是否**真落地**
    #     （active_chat_v2_run_id 置位且 is_active）——只有确未落地才 WARN，否则静默（drain 只是时间问题）。
    try:
        _pending_left = int(
            redis_client_user.llen(pending_task_events_key(user_id, conversation_id)) or 0
        )
        if _pending_left > 0:
            _landed = False
            if not _self_call_raised:
                # 背景协程、非用户请求路径，可容此让步：给刚 spawn 的驱动任务跑到 entry-drain 的机会
                await asyncio.sleep(0.3)
                _pending_left = int(
                    redis_client_user.llen(pending_task_events_key(user_id, conversation_id)) or 0
                )
                if _pending_left <= 0:
                    _landed = True
                else:
                    # 队列仍非空：run 落地会置 active_chat_v2_run_id 且 active → 视为已落地（drain 是时间问题）
                    try:
                        _cm2 = hybrid_store.load_conversation_meta(
                            redis_client_user, user_id, conversation_id
                        )
                        if _cm2:
                            _merge_conv_meta_from_redis_meta_key(_cm2, redis_client_user, key)
                            _rid2 = str(_cm2.get("active_chat_v2_run_id") or "").strip()
                            if _rid2:
                                _r2 = await _chat_v2_get_run(user_id, conversation_id, _rid2)
                                if _r2 is not None and await _r2.is_active():
                                    _landed = True
                    except Exception:
                        pass
            if not _landed:
                _bg_trigger_log.warning(
                    "SELF-CHECK 自调用未落地 conv=%s pending_left=%s self_call_raised=%s",
                    conversation_id, _pending_left, _self_call_raised,
                )
                if not bool(conv.get("encrypted")):
                    try:
                        _fb_n = await asyncio.to_thread(
                            _persist_pending_task_events_now, user_id, conversation_id
                        )
                        if _fb_n:
                            _bg_trigger_log.info(
                                "SELF-CHECK 兜底入队即写 conv=%s events=%s", conversation_id, _fb_n,
                            )
                    except Exception:
                        _bg_trigger_log.exception("SELF-CHECK 兜底入队即写失败 conv=%s", conversation_id)
    except Exception:
        pass


# ── watch 子对话的 keystash 兜底键 ──────────────────────────────────────────────
# pre-mint 加密子对话没有 K_user-包裹的 k_conv_blob（其 K_conv 镜像在父 map、K_user 包不了），
# 节点算不出 wire。挂 watch 时（子对话自身 run 内）把 ambient child_K_conv 寄存于此，事件唤醒兜底。
# ── 外部网站等待（CoBrowser waitForTask）→ 对话投递 ───────────────────────────
# 真源是 subsystems/external_wait_system 的 SQLite outbox（状态转移与 outbox 行同事务提交）；
# Redis pending_task_events 只是投递缓存。这里把已提交的事件按稳定 notification_id 推进队列：
#   · wake=True（站点报告成功/失败/业务取消）→ 走 _maybe_spawn_background_run_for_task 的全部原门禁
#     （忙则交给 Inbox 穿插、挂起只写卡、加密缺钥 SKIP 待带钥 run）；
#   · wake=False（登记回执、租约过期、超时、用户撤销）→ 绝不起 run：空闲的非加密对话立即落卡，
#     忙则由活跃 run 的 Inbox 消费，加密对话留队列待下一次带钥 run。
# 回执进入历史（稳定 _msg_id 已在 SQLite）后 outbox 标 delivered 并清掉站点文本。
_external_wait_inflight: set[str] = set()


def _external_wait_conversation_probe(user_id: str, conversation_id: str) -> Optional[bool]:
    """None = 不是该用户的对话；否则返回对话内容或绑定 agent 是否加密（决定是否保留站点明文）。"""
    if not redis_client_user or not user_id or not conversation_id:
        return None
    key = f"conversation:{user_id}:{conversation_id}"
    try:
        conv = hybrid_store.load_conversation_meta(redis_client_user, user_id, conversation_id)
        if conv:
            _merge_conv_meta_from_redis_meta_key(conv, redis_client_user, key)
    except Exception:
        logging.getLogger(__name__).exception("external wait probe failed conv=%s", conversation_id)
        return None
    if not conv:
        return None
    kcb, kab = _bg_task_key_blobs(user_id, conversation_id)
    return bool(conv.get("encrypted")) or bool(kcb) or bool(kab)


def _external_wait_notification_protection(user_id: str, conversation_id: str) -> Optional[bool | str]:
    """Return the current receipt key scope, or fail closed when it cannot be verified."""
    protected = _external_wait_conversation_probe(user_id, conversation_id)
    if protected is None or redis_client_user is None:
        return None
    try:
        conv = hybrid_store.load_conversation_meta(redis_client_user, user_id, conversation_id)
        if not conv:
            return None
        _merge_conv_meta_from_redis_meta_key(conv, redis_client_user, f"conversation:{user_id}:{conversation_id}")
    except Exception:
        return None
    if conv.get("encrypted"):
        return True
    bound = str(conv.get("bound_agent_id") or "").strip()
    if not bound:
        return None if protected else False
    from agent.identity_system.storage import agent_record_access_facts
    try:
        facts = agent_record_access_facts(redis_client_user, user_id, bound)
    except Exception:
        return None
    if facts is None:
        return None
    return bound if facts[0] else (None if protected else False)


def _external_wait_conversation_encrypted(user_id: str, conversation_id: str) -> bool:
    try:
        conv = hybrid_store.load_conversation_meta(redis_client_user, user_id, conversation_id)  # pyright: ignore[reportArgumentType] —— 调用方已确认 redis_client_user 已注入
    except Exception:
        return True
    return bool((conv or {}).get("encrypted"))


async def _external_wait_conversation_busy(user_id: str, conversation_id: str) -> bool:
    key = f"conversation:{user_id}:{conversation_id}"
    conv = await asyncio.to_thread(hybrid_store.load_conversation_meta, redis_client_user, user_id, conversation_id)  # pyright: ignore[reportArgumentType] —— 调用方已确认 redis_client_user 已注入
    if conv:
        await asyncio.to_thread(_merge_conv_meta_from_redis_meta_key, conv, redis_client_user, key)  # pyright: ignore[reportArgumentType] —— 同上
    rid = str((conv or {}).get("active_chat_v2_run_id") or "").strip()
    if not rid:
        return False
    run = await _chat_v2_get_run(user_id, conversation_id, rid)
    return run is not None and await run.is_active()


def _external_wait_receipt_in_history(conversation_id: str, notification_id: str) -> bool:
    from agent.conversation_system.data.message import get_message
    try:
        return get_message(conversation_id, "task-event-" + notification_id) is not None
    except Exception:
        return False


def _external_wait_publish_quiet(user_id: str, conversation_id: str, notification_id: str) -> bool:
    """只把这一条 wake=False 回执落进历史（不起 run）。队列回执保留，由下一次 run 确认。"""
    from agent.conversation_system.task_events import poll_task_events
    from agent.conversation_system.store import append_conversation_messages
    msg_id = "task-event-" + notification_id
    messages = [m for m in poll_task_events(user_id, conversation_id, arrival="injection")
                if m.get("_msg_id") == msg_id]
    if not messages:
        return False
    append_conversation_messages(redis_client_user, f"conversation:{user_id}:{conversation_id}", messages)
    return True


async def _external_wait_deliver(
    event_id: str,
    *,
    k_conv_wire: Optional[str] = None,
    k_agent_wire: Optional[str] = None,
) -> None:
    if event_id in _external_wait_inflight or not redis_client_user:
        return
    _external_wait_inflight.add(event_id)
    try:
        await _external_wait_deliver_locked(
            event_id, k_conv_wire=k_conv_wire, k_agent_wire=k_agent_wire,
        )
    except Exception:
        logging.getLogger(__name__).exception("external wait delivery failed event=%s", event_id)
    finally:
        _external_wait_inflight.discard(event_id)


_EXTERNAL_WAIT_REWAKE_SECONDS = 30.0


async def _external_wait_deliver_locked(
    event_id: str,
    *,
    k_conv_wire: Optional[str] = None,
    k_agent_wire: Optional[str] = None,
) -> None:
    """One delivery step; safe to repeat (dispatch, sweep, restart, other workers).

    Invariants:
      * the queue never holds two copies of an event (atomic push by notification id);
      * a wake event is "delivered" only once a run consumed it (receipt in history AND
        gone from the queue) — writing the card alone (path A / suspended) is not enough;
      * wake attempts are single-flight via an outbox CAS, retried only while the event is
        unconsumed and the conversation idle (a busy run that ended without another tool
        step leaves it queued), and only once per (re)queue for keyless encrypted targets;
      * wake=False events never call the background trigger.
    """
    xdata = _external_wait.data
    ev = await asyncio.to_thread(xdata.outbox_get, event_id)
    if not ev or ev["state"] in ("delivered", "dropped"):
        return
    uid, cid = str(ev["user_id"]), str(ev["conversation_id"])
    payload: Dict[str, Any] = ev["payload"]
    wait_id = str(payload.get("wait_id") or "")
    phase = str(payload.get("phase") or "")
    wake = bool(ev["wake"])
    now = time.time()
    protected = await asyncio.to_thread(_external_wait_conversation_probe, uid, cid)
    if protected is None:
        remove_running_bg_task(redis_client_user, uid, cid, wait_id)
        await asyncio.to_thread(xdata.outbox_mark_final, event_id, "dropped", now)
        return

    async def settled() -> bool:
        in_hist = await asyncio.to_thread(_external_wait_receipt_in_history, cid, event_id)
        if not in_hist:
            return False
        if wake and await asyncio.to_thread(pending_task_event_queued, redis_client_user, uid, cid, event_id):
            return False  # card is visible but no run has consumed it yet
        if payload.get("notification_agent_ciphertext"):
            await _inbox_sse_notify_conversation_history_changed(uid, cid)
        await asyncio.to_thread(xdata.outbox_mark_final, event_id, "delivered", time.time())
        return True

    if ("notification" in payload
            and await asyncio.to_thread(_external_wait_notification_protection, uid, cid) is not False):
        payload.pop("notification")
        await asyncio.to_thread(xdata.outbox_strip_notification, event_id)
    if await settled():
        return
    in_hist = await asyncio.to_thread(_external_wait_receipt_in_history, cid, event_id)
    pushed = False
    if not in_hist:
        queued = dict(payload)
        if queued.pop("notification", None):
            queued["notification_available"] = True
        pushed = await asyncio.to_thread(push_pending_task_event_once, redis_client_user, uid, cid, queued)
    first = ev["state"] == "pending"
    if first or pushed:
        await asyncio.to_thread(xdata.outbox_mark_queued, event_id, now)
    _bg_trigger_log.info("EXTERNAL-WAIT conv=%s event=%s wake=%s first=%s pushed=%s",
                         cid, event_id, wake, first, pushed)
    if first:
        # ⏳：云端确认（登记）才亮；任何终态熄灭。心跳只续 SET 的 TTL，不写消息。
        label = str(payload.get("origin") or "")
        if phase == "registered":
            add_running_bg_task(redis_client_user, uid, cid, wait_id)
            status, desc = "running", label
        else:
            remove_running_bg_task(redis_client_user, uid, cid, wait_id)
            status, desc = str(payload.get("state") or "exited"), label
            if wake and protected:
                desc = (desc + " · " if desc else "") + "已结束，解锁对话后处理"
        try:
            await _inbox_sse_notify_task_status(uid, conversation_id=cid, task_id=wait_id, status=status,
                                                device_id="", description=desc, exit_code=None)
        except Exception:
            logging.getLogger(__name__).warning("external wait task_status notify failed event=%s", event_id)
    busy = await _external_wait_conversation_busy(uid, cid)
    has_wire = bool((k_conv_wire and k_conv_wire.strip()) or (k_agent_wire and k_agent_wire.strip()))
    if wake:
        if busy:
            return  # the live run's Inbox takes it at its next step; else we retry once it clears
        suspended = bool(SUSPEND_RESUME_USER_INPUT and _get_live_pending_user_interaction(uid, cid))
        if in_hist and suspended:
            return  # card already written while suspended; the resume run consumes it
        if protected and not has_wire and ev.get("last_wake_at") is not None and not pushed:
            return  # keyless encrypted target: one attempt per (re)queue, then wait for a keyed run
        gap = 0.0 if (pushed or has_wire) else _EXTERNAL_WAIT_REWAKE_SECONDS
        if await asyncio.to_thread(xdata.outbox_claim_wake, event_id, time.time(),
                                   previous_wake_at=ev.get("last_wake_at"), min_gap_seconds=gap):
            await _maybe_spawn_background_run_for_task(
                uid, cid, k_conv_wire=k_conv_wire, k_agent_wire=k_agent_wire,
            )
    elif not busy and not await asyncio.to_thread(_external_wait_conversation_encrypted, uid, cid):
        await asyncio.to_thread(_external_wait_publish_quiet, uid, cid, event_id)
    if await settled():
        return
    now_in_hist = await asyncio.to_thread(_external_wait_receipt_in_history, cid, event_id)
    still_queued = wake and await asyncio.to_thread(pending_task_event_queued, redis_client_user, uid, cid, event_id)
    still_idle = not await _external_wait_conversation_busy(uid, cid)
    suspended_now = bool(SUSPEND_RESUME_USER_INPUT and _get_live_pending_user_interaction(uid, cid))
    needs_key_signal = bool(protected and wake and still_queued and still_idle and not suspended_now)
    if (not in_hist and now_in_hist) or (first and needs_key_signal):
        try:
            await _inbox_sse_notify_conversation_history_changed(
                uid, cid, pending_wake_needs_key=needs_key_signal,
            )
        except Exception:
            logging.getLogger(__name__).warning("external wait history notify failed event=%s", event_id)


async def _external_wait_dispatch(
    event_ids: List[str],
    *,
    k_conv_wire: Optional[str] = None,
    k_agent_wire: Optional[str] = None,
) -> None:
    for eid in event_ids:
        await _external_wait_deliver(eid, k_conv_wire=k_conv_wire, k_agent_wire=k_agent_wire)


def _external_wait_refresh_running(now: float) -> None:
    """心跳不写消息，但要让 ⏳ 的会话 SET 不过 24h TTL：按活跃等待续一次。"""
    if not redis_client_user:
        return
    from infra.sqlite import get_conn
    _external_wait.data.init_schema()
    for row in get_conn().execute("SELECT id,user_id,conversation_id FROM external_wait WHERE state='active'"):
        add_running_bg_task(redis_client_user, str(row["user_id"]), str(row["conversation_id"]), str(row["id"]))


async def _external_wait_reconcile_once(now: Optional[float] = None) -> None:
    """截止期结算 + outbox 补投（重启/丢 Redis/丢派发后的唯一恢复路径）。"""
    xdata = _external_wait.data
    t = time.time() if now is None else now
    await _external_wait_dispatch(await asyncio.to_thread(xdata.sweep, t))
    for state in ("pending", "queued"):
        for ev in await asyncio.to_thread(xdata.outbox_by_state, state):
            await _external_wait_deliver(str(ev["event_id"]))


def _external_wait_agent_binding(user_id: str, conversation_id: str) -> Optional[Tuple[str, str, str]]:
    from agent.conversation_system.protected_reply import binding

    return binding(redis_client_user, user_id, conversation_id)


_external_wait.set_hooks(conversation_probe=_external_wait_conversation_probe, dispatch=_external_wait_dispatch,
                         notification_probe=_external_wait_notification_protection,
                         notification_binding_probe=_external_wait_agent_binding,
                         history_changed=lambda uid, cid: _inbox_sse_notify_conversation_history_changed(uid, cid))
def _external_wait_notification_for_delivery(user_id: str, conversation_id: str,
                                             event_id: str) -> Optional[Dict[str, Any]]:
    row = _external_wait.data.outbox_get(event_id)
    if row is None or row["user_id"] != user_id or row["conversation_id"] != conversation_id:
        return None
    if _external_wait_notification_protection(user_id, conversation_id) is not False:
        _external_wait.data.outbox_strip_notification(event_id)
        return None
    notification = row["payload"].get("notification")
    return cast(Dict[str, Any], notification) if isinstance(notification, dict) else None


from agent.conversation_system.task_events import set_external_wait_notification_loader
set_external_wait_notification_loader(_external_wait_notification_for_delivery)


async def _external_wait_recover_on_startup() -> Dict[str, Any]:
    """Runs before the app serves requests, so no request-path settlement can expire a
    wait before the downtime credit is applied (see data.recover_after_restart)."""
    info = await asyncio.to_thread(_external_wait.data.recover_after_restart, time.time())
    await asyncio.to_thread(_external_wait_refresh_running, time.time())
    return info


@app.on_event("startup")  # pyright: ignore[reportDeprecated] —— FastAPI on_event 沿用（lifespan 迁移另议）
async def _startup_external_wait_reconciler() -> None:  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
    log = logging.getLogger(__name__)
    try:
        info = await _external_wait_recover_on_startup()
        if info.get("credited"):
            log.info("external wait lease recovery: %s", info)
    except Exception:
        log.exception("external wait lease recovery failed")

    async def _loop() -> None:
        tick = 0
        while True:
            await asyncio.sleep(_external_wait.limits().sweep_interval_seconds)
            try:
                # Liveness first: the next restart credits only time after this tick.
                await asyncio.to_thread(_external_wait.data.touch_clock, time.time())
                await _external_wait_reconcile_once()
                tick += 1
                if tick % 240 == 0:
                    await asyncio.to_thread(_external_wait_refresh_running, time.time())
            except Exception:
                log.exception("external wait reconcile failed")

    asyncio.create_task(_loop())


@app.on_event("shutdown")  # pyright: ignore[reportDeprecated] —— FastAPI on_event 沿用（lifespan 迁移另议）
async def _shutdown_external_wait_clock() -> None:  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
    try:
        await asyncio.to_thread(_external_wait.data.touch_clock, time.time())
    except Exception:
        logging.getLogger(__name__).exception("external wait clock touch on shutdown failed")


def _watch_conv_keystash_name(conversation_id: str) -> str:
    return f"kconv:watch:{conversation_id}"


# watch 子对话密钥的 keystash TTL：watch 可长期存在，给 7 天（内核 keyring、不落盘、同 UID）；
# 子对话一旦被客户端 mint 成 direct（有了自己的 k_conv_blob），节点就能正常算 wire，此键变冗余、自然过期。
_WATCH_CONV_KEYSTASH_TTL = 7 * 24 * 3600


# flops 子 agent 的 spawner 密钥寄存 TTL：与 watch 子对话同款 7 天（内核 keyring、不落盘、同 UID）。
# 关键：子 agent 是**异步长跑**的——spawn 后 child 可能跑很久（多轮 LLM/工具），其完成回收
# (_flops_subagent_finalize) 唤醒 spawner 的时刻可能离 spawn 很远。若沿用 keystash.put 默认 1h TTL，
# child 完成超 1h 时寄存的 spawner K_conv 已过期 → 唤醒 SKIP(无寄存 K_conv) → 完成信号只入队攒着、
# 等用户手动发消息才 drain（正是本 bug）。给足 7 天，覆盖长跑 child + spawner 长期空闲。
_SUBAGENT_SPAWNER_KEYSTASH_TTL = 7 * 24 * 3600


# ── flops 子 agent：加密 spawner 唤醒的密钥寄存（复用 kernel keystash）──────────────
# spawner 是加密对话时，它的 K_conv 只在其活跃 run 期间在 contextvar 里。subagent_start/continue
# 恰好在 spawner 活跃 run 内被当工具调 → 此刻抓 ambient K_conv 寄存进 keystash（内核 keyring，不落盘），
# 供 child 完成回收（_flops_subagent_finalize）时 **peek** 回来、set 进 contextvar、以 internal_key_reuse
# 唤醒 spawner。**peek 不消费**（与 watch 桥同款）：一个 child 可能多轮完成、且唤醒可能因 spawner 正忙
# 而 SKIP 后择机重试——key 要留着，subagent_stop / 7 天 TTL 兜底清理。
def _subagent_spawner_keystash_names(handle: str) -> Tuple[str, str]:
    """**per-handle** 键名（精确）：flops=child conv id，CLI=task_id。finish 按同一 handle peek。"""
    return (f"kconv:sa:{handle}", f"kagent:sa:{handle}")


def _subagent_spawner_keystash_names_conv(spawner_conversation_id: str) -> Tuple[str, str]:
    """**conv 级** 键名（回退）：按 spawner 对话 id。根治「finish 上报的 task_id ≠ 注册时 handle →
    per-handle peek MISS → 完成卡搁浅」——只要该加密 conv 近期有过带钥 run（spawn 子 agent 那次
    必然带钥），conv 级钥就在，与具体 task_id 无关。一个 conv 的所有子 agent 共用这一把（不随
    单个 subagent_stop evict，留到 7 天 TTL）。"""
    return (f"kconv:sa:conv:{spawner_conversation_id}", f"kagent:sa:conv:{spawner_conversation_id}")


def _stash_spawner_keys_for_subagent(
    handle: str, spawner_conversation_id: Optional[str] = None, *, conversation_key: bool = True
) -> bool:
    """把当前 contextvar 里的 spawner K_conv/K_agent 寄存到 keystash。同时写 **per-handle**（精确）与
    **conv 级**（回退，需传 spawner_conversation_id）两套键——后者兜住 handle 不匹配。返回是否寄存了任一钥。

    非加密 conv + 加密绑定 agent：K_conv 空但 K_agent 有——也要寄存（唤醒自调用需 k_agent_wire，否则
    chat_stream unwrap 400）。两把钥各自独立寄存；任一成功即 True。**无钥上下文（两把都空）直接返回 False，
    绝不用空钥覆盖 keystash 里已有的好钥**（keystash.put 无钥时本就不会调）。"""
    try:
        from agent.crypto_system.crypto_context import get_active_kconv, get_active_kagent
    except Exception:
        return False
    kc = ka = None
    try:
        kc = get_active_kconv() if conversation_key else None
    except Exception:
        kc = None
    try:
        ka = get_active_kagent()
    except Exception:
        ka = None
    if not kc and not ka:
        return False
    # 键配额治本：**优先只写 conv 级**（一个 conv 一对键、同名 put 覆盖刷新、永不随 task_id/continue 增长）——
    # 否则 per-handle 每个 task_id 一对、7 天 TTL 累积会撑爆 @u 内核 keyring 的 200 键硬配额（errno=122 EDQUOT
    # → 之后所有 stash 失败 → 加密子 agent 完成卡搁浅，正是本类 bug 的系统性成因）。仅在拿不到 conv id
    # （理论不至，两个调用点都传）时才回落 per-handle。conv 级键与 task_id 无关 → 天然免疫 handle 不匹配。
    if spawner_conversation_id:
        name_sets = [_subagent_spawner_keystash_names_conv(spawner_conversation_id)]
    else:
        name_sets = [_subagent_spawner_keystash_names(handle)]
    stashed = False
    for nk, na in name_sets:
        if kc:
            try:
                if _keystash.put(nk, kc, ttl_seconds=_SUBAGENT_SPAWNER_KEYSTASH_TTL):
                    stashed = True
            except Exception:
                pass
        if ka:
            try:
                if _keystash.put(na, ka, ttl_seconds=_SUBAGENT_SPAWNER_KEYSTASH_TTL):
                    stashed = True
            except Exception:
                pass
    return stashed


def _evict_spawner_keys_for_subagent(child_conversation_id: str) -> None:
    try:
        nk, na = _subagent_spawner_keystash_names(child_conversation_id)
        _keystash.evict(nk)
        _keystash.evict(na)
    except Exception:
        pass


# ── S9：加密 flops 子对话 —— child_K_conv 存进 spawner meta 的加密字段 ──────────────
# spawner 加密时 spawn 出的 child 也加密：child 自己没有 K_user 包的 blob（服务器无 K_user），
# 改把随机 child_K_conv 存进 spawner 对话 meta 的加密白名单字段 subagent_children（map，受
# spawner K_conv 保护）。服务器 at-rest 解不开（要 spawner K_conv←K_user），零知识保住；
# 客户端解 spawner 对话时顺带解出 map，再据此解 child。child meta 只留明文路由字段。
def _wrap_kconv_wire(kconv_bytes: bytes) -> Optional[str]:
    """服务端把一把自持的 K_conv 包成 transport wire（b64），用于驱动加密 child run。"""
    try:
        import base64
        return base64.b64encode(encrypt_with_transport_pub(TRANSPORT_KEY, bytes(kconv_bytes))).decode("ascii")
    except Exception:
        logging.getLogger(__name__).exception("[flops-subagent] wrap k_conv_wire 失败")
        return None


def _enc_field_ct(value: Any, kconv: bytes) -> str:
    """与 message/meta 加密同形态：value → json → AES-GCM(K_conv) → b64。"""
    import base64
    blob = aes_gcm_encrypt(json.dumps(value, ensure_ascii=False).encode("utf-8"), bytes(kconv))
    return base64.b64encode(blob).decode("ascii")


def _dec_field_ct(ct_b64: str, kconv: bytes) -> Any:
    import base64
    plain = aes_gcm_decrypt(base64.b64decode(ct_b64), bytes(kconv))
    return json.loads(plain.decode("utf-8"))


def _read_spawner_children_map(user_id: str, spawner_id: str, spawner_kconv: bytes) -> Dict[str, str]:
    """解出 spawner meta 里加密的 subagent_children map（{child_id: b64(child_K_conv)}）；无则空。"""
    try:
        raw = redis_client_user.get(f"conversation:{user_id}:{spawner_id}")  # pyright: ignore[reportOptionalMemberAccess] —— 请求处理期 redis_client_user 必已注入（startup 接线）
        meta: Dict[str, Any] = json.loads(raw) if raw else {}
    except Exception:
        return {}
    ct = meta.get("subagent_children_ciphertext") if isinstance(meta, dict) else None  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
    if not ct:
        return {}
    try:
        m = _dec_field_ct(ct, spawner_kconv)
        return cast(Dict[str, str], m) if isinstance(m, dict) else {}
    except Exception:
        logging.getLogger(__name__).exception("[flops-subagent] 解 subagent_children map 失败 spawner=%s", spawner_id)
        return {}


def _store_child_kconv_in_spawner(
    user_id: str, spawner_id: str, spawner_kconv: bytes, child_id: str, child_kconv: bytes
) -> bool:
    """把 child_K_conv 加进 spawner meta 的加密 subagent_children map（读改写，用 spawner K_conv 加密）。"""
    import base64
    m = _read_spawner_children_map(user_id, spawner_id, spawner_kconv)
    m[child_id] = base64.b64encode(bytes(child_kconv)).decode("ascii")
    try:
        new_ct = _enc_field_ct(m, spawner_kconv)
        # 直接 patch 密文字段 + 明文 sentinel（不走 encrypt_fields，因为我们手动加密了 map）
        patch_conversation_root_meta(
            redis_client_user,
            f"conversation:{user_id}:{spawner_id}",
            patch={
                "subagent_children_ciphertext": new_ct,
                "subagent_children": encrypted_meta_sentinel("subagent_children"),
            },
        )
        return True
    except Exception:
        logging.getLogger(__name__).exception("[flops-subagent] 写 subagent_children 失败 spawner=%s", spawner_id)
        return False


def _read_spawner_child_kconv(user_id: str, spawner_id: str, spawner_kconv: bytes, child_id: str) -> Optional[bytes]:
    """从 spawner meta 的加密 map 取出某 child 的 K_conv（bytes）；无则 None。"""
    import base64
    m = _read_spawner_children_map(user_id, spawner_id, spawner_kconv)
    b64 = m.get(child_id)
    if not b64:
        return None
    try:
        return base64.b64decode(b64)
    except Exception:
        return None


# ── 已持久化的对话访问授权（"记住凭证"，与 subagent_children 完全同构，只是语义/字段名不同）──────
# 用户批准 agent 访问/发消息给某加密对话 D 后，把 D 的 K_conv 用**发起方对话 A 自己的 K_conv 加密**
# 写进 A 的 meta 加密字段 authorized_conversations（map {D_id: b64(D_K_conv)}）。此后 A 的 agent 读 D /
# 给 D 发消息就像读自己 spawn 的 child 一样免授权直通（档 A-3）。零知识：凭据只在 A 的 meta、A K_conv
# 加密，服务端 at-rest 解不开。目标删/K_conv 变 → 解出的 key 读不动目标 → 优雅回落到重新授权。
def _read_authorized_conversations_map(user_id: str, requester_id: str, requester_kconv: bytes) -> Dict[str, str]:  # pyright: ignore[reportUnusedFunction] —— 历史测试/授权消费者的兼容入口
    """读取权威凭证 map；读取失败视为无可用授权，写入路径则严格拒绝。"""
    try:
        meta = _conversation_grants.authoritative_meta(redis_client_user, user_id, requester_id)
        return _conversation_grants.credential_map(meta, requester_kconv)
    except Exception:
        return {}


def _store_authorized_conversation_kconv(
    user_id: str, requester_id: str, requester_kconv: bytes, target_id: str, target_kconv: bytes
) -> bool:
    """显式访问授权沿用 read/send；用户引用另走 prepare_refs，只授予 read。"""
    try:
        _conversation_grants.persist_grants(
            redis_client_user, user_id, requester_id, requester_kconv,
            {target_id: target_kconv}, scope="send",
        )
        return True
    except Exception:
        logging.getLogger(__name__).exception("[conv-access] 写 authorized_conversations 失败 requester=%s", requester_id)
        return False


def _read_authorized_conversation_kconv(
    user_id: str, requester_id: str, target_id: str, required_scope: str = "read",
) -> Optional[bytes]:
    """每个消费者检查所需 scope；引用凭证绝不能成为发送消息的授权。"""
    from agent.crypto_system.crypto_context import get_active_kconv
    key = get_active_kconv()
    if key is None:
        return None
    try:
        meta = _conversation_grants.authoritative_meta(redis_client_user, user_id, requester_id)
        return _conversation_grants.grant_key(meta, key, target_id, required_scope)
    except Exception:
        return None


def _get_encrypted_child_kconv(user_id: str, child_id: str, child_meta: Dict[str, Any]) -> Optional[bytes]:
    """取一个加密 flops child 的 K_conv：从其父对话 meta 的加密镜像 map 里解出。

    依赖 ambient K_conv（当前对话的 K_conv）== 父对话 K_conv —— 即本工具在**父对话的 run 内**被调。
    若在别的对话里调（ambient 是别的 K_conv）→ 解不开父 map → None（那属于 S10 授权桥场景）。

    S9 修正版：判据是「child 有父镜像指针 `k_conv_parent`」，**与 child 是否已 direct（客户端已 mint
    自己的 k_conv_blob）正交**——父 agent 永久经父 map 读 child，即使 child 已成普通 direct 加密对话。
    """
    if not isinstance(child_meta, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
        return None
    parent = str(child_meta.get("k_conv_parent") or "").strip()
    if not parent:
        return None
    try:
        from agent.crypto_system.crypto_context import get_active_kconv as _gk
        ambient = _gk()
    except Exception:
        ambient = None
    if not ambient:
        return None
    return _read_spawner_child_kconv(user_id, parent, ambient, child_id)


_ORIG_READ_AUTHORIZED_CONVERSATION_KCONV = _read_authorized_conversation_kconv
_ORIG_GET_ENCRYPTED_CHILD_KCONV = _get_encrypted_child_kconv


# ── K_agent 的三级闸（与上面 K_conv 的 A-2/A-3/档B 同构）────────────────────────────
# K_conv 是 per-conversation 密钥，"A 想读/写 B"天然是跨主体授权问题，故有完整三级闸。
# K_agent 不同：它是 **per-agent 长期密钥**（k_agent_blob = AES-GCM(K_agent, K_user) 挂在 agent
# 记录上，保护该 agent 的 soul/memory），同一用户名下大量对话共用一把。历史上因此**没有**任何
# 闸位——只有"目标与本对话绑同一 agent 且本 run 恰好有 ambient K_agent"这一条极窄来源，缺了就
# 让 self-call 撞 400「encrypted target requires k_agent_wire」→ 目标 run 永不启动、消息躺在待发区
# （实测 40 次）。这里把它补齐成与 K_conv 对称的闸位 + 授权流。
#
# 注意语义差异：持久化凭证按 **agent_id** 索引（不是 target_conv_id）——K_agent 本就是 per-agent，
# 按对话索引会把同一把钥重复存 N 份、且给人"按对话授权"的错觉。授权 agent X 只意味着"可以用 X 的
# 身份/记忆驱动 run"，**不等于**能读任何绑 X 的对话内容（那仍要各自的 K_conv，闸位独立）。
_DEFAULT_AGENT_ID = "default"


def _norm_agent_id(v: Any) -> str:
    """归一化 bound_agent_id：字段缺失/空串 → "default"（隐式默认）。

    实测 steven 名下 1060 条对话里 **353 条根本没有 bound_agent_id 字段**、686 条显式写 "default"。
    裸字符串比较 "default" == "" 会假阴性 → 明明同一个 agent 却判成跨 agent → K_agent 复用失效。
    """
    s = str(v or "").strip()
    return s or _DEFAULT_AGENT_ID


def _agent_record_is_encrypted(user_id: str, agent_id: str) -> bool:
    """该 agent 是否加密（决定驱动它的 run 要不要 K_agent）。读不到 → 视为不加密（没钥可要）。"""
    aid = _norm_agent_id(agent_id)
    if not redis_client_user:
        return False
    try:
        from agent.identity_system.storage import _agent_record_key  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
        raw = redis_client_user.get(_agent_record_key(user_id, aid))
        if not raw:
            return False
        rec: Dict[str, Any] = json.loads(raw)
        return bool(rec.get("encrypted")) if isinstance(rec, dict) else False  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
    except Exception:
        return False


def _read_authorized_agents_map(user_id: str, requester_id: str, requester_kconv: bytes) -> Dict[str, str]:
    """解出发起方 meta 里加密的 authorized_agents map（{agent_id: b64(K_agent)}）；无则空。"""
    try:
        raw = redis_client_user.get(f"conversation:{user_id}:{requester_id}")  # pyright: ignore[reportOptionalMemberAccess] —— 请求处理期 redis_client_user 必已注入（startup 接线）
        meta: Dict[str, Any] = json.loads(raw) if raw else {}
    except Exception:
        return {}
    ct = meta.get("authorized_agents_ciphertext") if isinstance(meta, dict) else None  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
    if not ct:
        return {}
    try:
        m = _dec_field_ct(ct, requester_kconv)
        return cast(Dict[str, str], m) if isinstance(m, dict) else {}
    except Exception:
        logging.getLogger(__name__).exception(
            "[conv-access] 解 authorized_agents map 失败 requester=%s", requester_id)
        return {}


def _store_authorized_agent_kagent(
    user_id: str, requester_id: str, requester_kconv: bytes, agent_id: str, kagent: bytes
) -> bool:
    """把某 agent 的 K_agent 记进发起方 meta 的加密 authorized_agents map（用发起方 K_conv 加密）。"""
    import base64
    aid = _norm_agent_id(agent_id)
    m = _read_authorized_agents_map(user_id, requester_id, requester_kconv)
    m[aid] = base64.b64encode(bytes(kagent)).decode("ascii")
    try:
        patch_conversation_root_meta(
            redis_client_user,
            f"conversation:{user_id}:{requester_id}",
            patch={
                "authorized_agents_ciphertext": _enc_field_ct(m, requester_kconv),
                "authorized_agents": encrypted_meta_sentinel("authorized_agents"),
            },
        )
        return True
    except Exception:
        logging.getLogger(__name__).exception(
            "[conv-access] 写 authorized_agents 失败 requester=%s", requester_id)
        return False


def _read_authorized_agent_kagent(user_id: str, requester_id: str, agent_id: str) -> Optional[bytes]:
    """取发起方已持久化授权过的某 agent 的 K_agent；无则 None。依赖 ambient K_conv == 发起方 K_conv。"""
    import base64
    try:
        from agent.crypto_system.crypto_context import get_active_kconv as _gk
        kc = _gk()
    except Exception:
        kc = None
    if not kc:
        return None
    b64 = _read_authorized_agents_map(user_id, requester_id, kc).get(_norm_agent_id(agent_id))
    if not b64:
        return None
    try:
        return base64.b64decode(b64)
    except Exception:
        return None


def _kagent_access_keystash_name(
    requester_id: str, target_conversation_id: str, target_agent_id: str
) -> str:
    """一次性 K_agent 授权凭据的 keystash 键名（与 kconv:access:{A}:{B} 对称）。

    有具体目标对话 → 按对话；只授权某个 agent（如 subagent_start 指定别的 agent、还没有子对话）
    → 退化成 ``agent:{aid}`` 作目标 token。授权端与取用端必须用同一个 helper 算，否则对不上。
    """
    tok = (target_conversation_id or "").strip() or f"agent:{_norm_agent_id(target_agent_id)}"
    return f"kagent:access:{requester_id}:{tok}"


# ── 授权时机轴（与「凭证来源」轴 access 正交）──────────────────────────────────────
# access / grade 只回答「钥从哪来、现在在不在手上」，**不回答**「用户有没有授权过、什么时候授权的」。
# 两个问题挤进一个字段时 authorized_persisted（grade=A）既像"历史已授权、本来就有权"也像"用户刚刚
# 点了允许"——而且**刚授权完的那次必然长成后者**：/access/decision 批准时会同时①存一次性 keystash
# 凭据②（带 requester_wire 时）把凭证持久化进 A.meta.authorized_conversations，而读闸顺序里档 A-3
# 在档 B 之前，于是续起重跑必然命中 A-3 → 回 grade=A / access=authorized_persisted，与"本来就有权"
# 字面完全一致。消费方（含模型自己）据此误判成"没触发授权"。
#
# 故把「授权时机」拆成独立字段 authorization，取值闭合为三个：
from agent.conversation_system.authorization import (
    AUTHZ_NOT_REQUIRED, AUTHZ_PRE_EXISTING, AUTHZ_JUST_GRANTED,
    AUTHZ_NOTE, authz_note as _authz_note,
    authorization_fields as _authorization_fields,
)
_AUTHZ_NOTE = AUTHZ_NOTE  # 保留既有测试/诊断入口；文案权威定义与续起共用。


def _authz_strongest(*values: str) -> str:
    """合并多把钥各自的授权时机，取「用户参与度最高」的那个。

    一次调用可能同时要目标 K_conv 与目标 K_agent（subagent_continue 就是），两把钥的来路可以不同
    （K_conv 是以前记住的、K_agent 是本次刚批的）。对消费方而言"本次调用有没有刚发生过用户授权"
    是最该知道的事实，故 just_granted > pre_existing > not_required。
    """
    for want in (AUTHZ_JUST_GRANTED, AUTHZ_PRE_EXISTING):
        if want in values:
            return want
    return AUTHZ_NOT_REQUIRED


#: _resolve_kagent_for_target 各 ``resolved_*`` 闸位 → 授权时机轴。
_KAGENT_STATUS_AUTHZ: Dict[str, str] = {
    "not_needed": AUTHZ_NOT_REQUIRED,
    "resolved_same_agent": AUTHZ_NOT_REQUIRED,
    "resolved_target_stash": AUTHZ_NOT_REQUIRED,
    "resolved_pre_existing": AUTHZ_PRE_EXISTING,
    "resolved_just_granted": AUTHZ_JUST_GRANTED,
}


def _kagent_authz(status: str) -> str:
    """把 _resolve_kagent_for_target 的细化 status 映射到 authorization 轴。"""
    return _KAGENT_STATUS_AUTHZ.get(status, AUTHZ_NOT_REQUIRED)


def _resolve_kagent_for_target(
    user_id: str,
    requester_conversation_id: str,
    target_conversation_id: str,
    target_agent_id: str,
    *,
    requester_agent_id: Optional[str] = None,
    consume_one_time: bool = True,
) -> Tuple[Optional[bytes], str]:
    """为"驱动目标对话（或目标 agent）的 run"取 K_agent。返回 ``(key, status)``。

    status：``not_needed``（目标 agent 不加密，无需钥）/ ``needs_authorization``（全缺，该弹授权卡）/
    命中时按**闸位**细分，`` resolved_same_agent`` / ``resolved_pre_existing`` /
    ``resolved_just_granted`` / ``resolved_target_stash`` —— 细分是为了让调用方能区分"本来就有钥"
    与"用户刚授权"（单一个 ``resolved`` 会把这个区别压掉，见上方 authorization 轴的注释）。
    调用方只关心成败时判 ``status == "needs_authorization"`` 即可；要授权时机用 ``_kagent_authz``。

    闸位顺序：
      1. **同 agent 优先复用**（归一化比较）：本 run 的 ambient K_agent → 本对话 conv 级寄存
         ``kagent:sa:conv:{requester}``。同一把钥，不需要任何授权。
      2. 已记住凭证 ``A.meta.authorized_agents[agent_id]``（用户此前批准过）。
      3. 一次性凭据 ``kagent:access:{A}:{target}``（/access/decision 批准时存，take 即删）。
      4. 目标自己的 conv 级寄存 ``kagent:sa:conv:{target}``（目标自己跑过时寄存的，与同/跨 agent 无关）。
    """
    taid = _norm_agent_id(target_agent_id)
    if not _agent_record_is_encrypted(user_id, taid):
        return None, "not_needed"

    # 1. 同 agent → 复用本对话已知的
    raid = _norm_agent_id(
        requester_agent_id if requester_agent_id is not None else _conv_bound_agent_id(user_id, requester_conversation_id)
    )
    if raid == taid:
        try:
            from agent.crypto_system.crypto_context import get_active_kagent as _gka
            amb = _gka()
        except Exception:
            amb = None
        if amb:
            return bytes(amb), "resolved_same_agent"
        try:
            _, _na = _subagent_spawner_keystash_names_conv(requester_conversation_id)
            k = _keystash.peek(_na)
            if k:
                return bytes(k), "resolved_same_agent"
        except Exception:
            pass

    # 2. 已记住凭证（按 agent_id）
    k2 = _read_authorized_agent_kagent(user_id, requester_conversation_id, taid)
    if k2:
        return bytes(k2), "resolved_pre_existing"

    # 3. 一次性凭据（与 kconv:access 对称）
    try:
        name = _kagent_access_keystash_name(requester_conversation_id, target_conversation_id, taid)
        k3 = _keystash.take(name) if consume_one_time else _keystash.peek(name)
        if k3:
            return bytes(k3), "resolved_just_granted"
    except Exception:
        pass

    # 4. 目标自己的 conv 级寄存
    if target_conversation_id:
        try:
            _, _na2 = _subagent_spawner_keystash_names_conv(target_conversation_id)
            k4 = _keystash.peek(_na2)
            if k4:
                return bytes(k4), "resolved_target_stash"
        except Exception:
            pass

    return None, "needs_authorization"


def _conv_bound_agent_id(user_id: str, conversation_id: str) -> str:
    """读某对话归一化后的 bound_agent_id（字段缺失 → default）。"""
    if not redis_client_user or not conversation_id:
        return _DEFAULT_AGENT_ID
    try:
        raw = redis_client_user.get(f"conversation:{user_id}:{conversation_id}")
        m: Dict[str, Any] = json.loads(raw) if raw else {}
        return _norm_agent_id(m.get("bound_agent_id") if isinstance(m, dict) else None)  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
    except Exception:
        return _DEFAULT_AGENT_ID


def _emit_conv_access_request(
    user_id: str,
    requester_conversation_id: str,
    target_conversation_id: str,
    reason: str,
    *,
    mode: str,
    need_conv_key: bool,
    need_agent_key: bool,
    target_agent_id: str = "",
    tool_name: str = "",
) -> Dict[str, Any]:
    """登记跨对话授权请求 + 发 SSE 授权卡 + 返回 needs_authorization 载荷（读/写/K_agent 共用）。

    ``need_conv_key`` / ``need_agent_key`` 告诉客户端这次要上送哪几把钥的 wire：
    目标 K_conv（``target_k_conv_wire``）、目标 bound agent 的 K_agent（``target_k_agent_wire``）。
    新增字段是**追加**的，老客户端只认 conv 那套、行为不变。
    """
    _req_id = uuid.uuid4().hex
    _areq: Dict[str, Any] = {
        "request_id": _req_id,
        "requester_conversation_id": requester_conversation_id,
        "target_conversation_id": target_conversation_id,
        "reason": reason,
        "mode": mode,
        "need_conv_key": bool(need_conv_key),
        "need_agent_key": bool(need_agent_key),
        "target_agent_id": _norm_agent_id(target_agent_id) if need_agent_key else "",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": "pending",
    }
    try:
        redis_client_user.set(  # pyright: ignore[reportOptionalMemberAccess] —— 请求处理期 redis_client_user 必已注入（startup 接线）
            _conv_access_req_key(user_id, _req_id),
            json.dumps(_areq, ensure_ascii=False), ex=7 * 24 * 3600,
        )
    except Exception:
        pass
    logging.getLogger(__name__).info(
        "[conv-access] 授权请求 req=%s requester=%s target=%s mode=%s need_conv=%s need_agent=%s(%s) reason=%r",
        _req_id, requester_conversation_id, target_conversation_id, mode,
        need_conv_key, need_agent_key, _areq["target_agent_id"], reason[:80],
    )
    try:
        _line = "data: " + json.dumps({
            "type": "conversation_access_request",
            "request_id": _req_id,
            "requester_conversation_id": requester_conversation_id,
            "target_conversation_id": target_conversation_id,
            "reason": reason,
            "mode": mode,
            "need_conv_key": bool(need_conv_key),
            "need_agent_key": bool(need_agent_key),
            "target_agent_id": _areq["target_agent_id"],
        }, ensure_ascii=False) + "\n\n"
        asyncio.create_task(_inbox_sse_broadcast_line(user_id, _line))
    except Exception:
        pass
    out: Dict[str, Any] = {
        "success": True, "grade": "B", "status": "needs_authorization",
        "authorization_kind": "access", "authorization_action": mode,
        "request_id": _req_id, "target_conversation_id": target_conversation_id,
        "reason": reason,
        # 透给前端：决定客户端这次要解/上送哪几把钥（flops_runner 把它们搬进 tool_authorization_required
        # SSE → 前端 auth_request → buildAccessDecisionBody）。
        "need_conv_key": bool(need_conv_key),
        "need_agent_key": bool(need_agent_key),
        "target_agent_id": _areq["target_agent_id"],
        "needs": ([] if not need_conv_key else ["target_k_conv"]) + ([] if not need_agent_key else ["target_k_agent"]),
    }
    if tool_name:
        out["tool_name"] = tool_name
    return out


_SUBAGENT_MAX_IMAGES = 4


def _build_subagent_user_content(prompt: str, image_urls: Any) -> Any:
    """把 prompt + image_urls 组装成 flops 子 agent 首条/续接消息的 content。

    无有效图片 → 返回纯文本字符串（与原行为一致，零回归）；
    有图片 → 返回 OpenAI 风格多模态数组 [{type:text}, {type:image_url,image_url:{url}}...]，
    与普通用户发图同款，子 agent 的视觉模型直接看、非视觉模型 read_image 旁路。
    只收 https 直链，上限 _SUBAGENT_MAX_IMAGES 张。"""
    prompt = prompt or ""
    urls: List[str] = []
    if isinstance(image_urls, list):
        for u in cast(List[Any], image_urls):
            if isinstance(u, str):
                s = u.strip()
                if s.lower().startswith("https://"):
                    urls.append(s)
            if len(urls) >= _SUBAGENT_MAX_IMAGES:
                break
    if not urls:
        return prompt
    parts: List[Dict[str, Any]] = []
    if prompt:
        parts.append({"type": "text", "text": prompt})
    for u in urls:
        parts.append({"type": "image_url", "image_url": {"url": u}})
    return parts


async def _spawn_flops_subagent(
    user_id: str,
    prompt: str,
    track: str,
    spawner_conversation_id: str,
    *,
    title: str,
    bound_agent_id: Optional[str] = None,
    kagent_bytes: Optional[bytes] = None,
    model: Optional[str] = None,
    image_urls: Any = None,
) -> Dict[str, Any]:
    """S4B：新建一个 Flops 云端对话作为子 agent，注入委托 prompt 作为首条用户消息，
    自主起一个 run 让它开跑。异步（track∈{notify,none}）——本函数不阻塞等子 agent 跑完，
    起 run 后即返回 session_id（= child conversation_id）。

    对等引用：child 是普通对话，只在 meta 里记 subagent_spawner_conversation_id / subagent_track /
    subagent_kind，仅供完成信号定向（S5B），不做父子树/权限/递归控制。
    默认非加密（简化；加密 child 的密钥 wire 另作 TODO）。
    幂等去重安全垫：同 (spawner, prompt) 短窗口内不重复 spawn。
    """
    import hashlib
    log = logging.getLogger(__name__)
    if not redis_client_user or not user_id:
        return {"success": False, "error": "storage unavailable", "tool_name": "subagent_start"}
    if not isinstance(title, str) or not title.strip():  # pyright: ignore[reportUnnecessaryIsInstance] — runtime API boundary
        return {"success": False, "error": "title 必须是非空白字符串", "delivery": {"status": "not_delivered"}}
    title = title.strip()
    prompt = (prompt or "").strip()
    if not prompt:
        return {"success": False, "error": "prompt 不能为空", "tool_name": "subagent_start"}

    # ── 幂等去重安全垫（60s 窗口）：同 spawner+prompt 命中未过期 → 复用已 spawn 的 child，不再新建。
    _sig = hashlib.sha1(f"{spawner_conversation_id}\x00{title}\x00{prompt}".encode("utf-8")).hexdigest()[:16]
    _dedup_key = f"flops_subagent_spawn_dedup:{user_id}:{_sig}"
    try:
        _existing = redis_client_user.get(_dedup_key)
    except Exception:
        _existing = None
    if _existing is not None:
        _dup_cid = _existing.decode("utf-8") if isinstance(_existing, (bytes, bytearray)) else str(_existing)
        _dup_meta = json.loads(redis_client_user.get(f"conversation:{user_id}:{_dup_cid}") or "{}")
        log.info("[flops-subagent] dedup 命中，复用 child=%s spawner=%s", _dup_cid, spawner_conversation_id)
        return {
            "success": True,
            "agent_type": "flops",
            "session_id": _dup_cid,
            "title": None if _dup_meta.get("encrypted") else _dup_meta.get("title"),
            "title_source": _dup_meta.get("title_source"),
            "track": track,
            "status": "spawned",
            "deduped": True,
            "note": "近 60s 内已用相同委托开过一个 Flops 子 agent，复用它（未重复新建）。",
        }

    child_cid = uuid.uuid4().hex
    now = datetime.now(timezone.utc).isoformat()
    _title = title

    # S9：spawner 加密 → child 也加密（降级：spawner 非加密时 child 非加密，见下）。
    # 此刻在 spawner 活跃 run 上下文里，get_active_kconv() = spawner K_conv（加密才有）。
    _spawner_kconv = None
    try:
        from agent.crypto_system.crypto_context import get_active_kconv as _gk
        _spawner_kconv = _gk()
    except Exception:
        _spawner_kconv = None
    _spawner_encrypted = False
    try:
        _sp_raw0 = redis_client_user.get(f"conversation:{user_id}:{spawner_conversation_id}")
        _spawner_encrypted = bool(json.loads(_sp_raw0).get("encrypted")) if _sp_raw0 else False
    except Exception:
        _spawner_encrypted = False
    _child_encrypted = bool(_spawner_encrypted and _spawner_kconv)
    _child_kconv = None

    meta: Dict[str, Any] = {
        "id": child_cid,
        "user_id": user_id,
        "title": _title,
        "title_source": "flops.conversation.explicit",
        "title_user_set": True,
        "created_at": now,
        "updated_at": now,
        "opened_tool_packages": [],
        # 未显式传 model 时，继承**父对话正在用的模型**（get_conversation_model 读父 meta.model 并校验仍在
        # 可切换列表内）而非用户级默认——默认模型可能欠费/失效，而父能正常工作就保证了子必然能用。
        # get_conversation_model 内部在父模型缺失/失效时才回退 get_user_selected_model，边界安全。
        "model": (model or "").strip()
        or get_conversation_model(user_id, conversation_id=spawner_conversation_id),
        # 对等引用标记（仅用于回收信号定向）
        "subagent_kind": "flops",
        "subagent_track": track,
        "subagent_spawner_conversation_id": spawner_conversation_id,
    }
    if _child_encrypted:
        import secrets as _secrets
        _child_kconv = _secrets.token_bytes(32)
        # 明文路由字段（不敏感）：客户端据此知道去父对话 meta 取 key
        meta["encrypted"] = True
        meta["k_conv_source"] = "parent_meta"
        meta["k_conv_parent"] = spawner_conversation_id
        # 标题密文化（child_K_conv 加密，与 title 加密同形态）
        try:
            meta["title_ciphertext"] = _enc_field_ct(_title, _child_kconv)
            meta["title"] = encrypted_meta_sentinel("title")
        except Exception:
            log.exception("[flops-subagent] child 标题加密失败，降级非加密 child=%s", child_cid)
            _child_encrypted = False
            _child_kconv = None
            meta.pop("encrypted", None); meta.pop("k_conv_source", None)
            meta.pop("k_conv_parent", None); meta.pop("title_ciphertext", None)
            meta["title"] = _title
    if bound_agent_id:
        aid = str(bound_agent_id).strip()
        if aid and is_valid_bound_agent_id(aid):
            try:
                ensure_user_has_at_least_one_agentf_soul(redis_client_user, user_id)
                ensure_agent_soul_file_exists(redis_client_user, user_id, aid)
                meta["bound_agent_id"] = aid
            except Exception:
                log.warning("[flops-subagent] bound_agent_id 绑定失败，忽略 aid=%s", aid)

    try:
        create_empty_conversation(redis_client_user, user_id, child_cid, meta)
        redis_client_user.sadd(f"conversations:{user_id}", child_cid)
    except Exception:
        log.exception("[flops-subagent] 建子对话失败 spawner=%s", spawner_conversation_id)
        return {"success": False, "error": "创建子对话失败", "tool_name": "subagent_start"}

    # S9：加密 child → 把 child_K_conv 存进 spawner meta 的加密 map（受 spawner K_conv 保护）
    if _child_encrypted:
        if not _store_child_kconv_in_spawner(
            user_id, spawner_conversation_id, cast(bytes, _spawner_kconv), child_cid, cast(bytes, _child_kconv)
        ):
            log.warning("[flops-subagent] 存 child_K_conv 到父 meta 失败，child 将无法被客户端解密 child=%s", child_cid)
        # 删父自愈：登记「父 → 未升级加密 child」反向索引（明文 id）。客户端升级 direct 后 SREM。
        add_encrypted_child_of_parent(redis_client_user, user_id, spawner_conversation_id, child_cid)
        # eager-mint：发一条 SSE 提示在线客户端「新加密子对话已生成，请尽快 mint 它的 direct blob」。
        # 客户端此刻多在看父 run（手里有父 K_conv）→ 收到后 GET 该 child → 既有解密管线经父 map 解出
        # child_K_conv 并 POST upgrade → child 秒级变 direct，pre-mint 窗口趋近于零。host 需接此事件。
        try:
            _eager_line = "data: " + json.dumps({
                "type": "subagent_child_spawned",
                "child_conversation_id": child_cid,
                "parent_conversation_id": spawner_conversation_id,
            }, ensure_ascii=False) + "\n\n"
            asyncio.create_task(_inbox_sse_broadcast_line(user_id, _eager_line))
        except Exception:
            pass

    # 首条委托作为真实用户消息进待发队列。content 可为纯文本(str)或多模态数组(带 image_urls)。
    # 加密 child → 用 encrypt_message_for_storage 把整个 content(str/数组皆可，内部 json 化)加密成
    # content_ciphertext；非加密 → 明文 content。起 run 时 arrival=trigger 消费
    # (_pop_send_queue_head_as_trigger 保留 content 原样、加密时用 ambient child_K_conv 解开)。
    _content = _build_subagent_user_content(prompt, image_urls)
    _sq_item: Dict[str, Any] = {
        "role": "user", "content": _content,
        "metadata": {"timestamp": now, "subagent_delegation": True,
                     "origin_device_id": current_origin_device_id()},
    }
    if _child_encrypted:
        try:
            from agent.conversation_system.message_crypto import encrypt_message_for_storage
            _sq_item = encrypt_message_for_storage(_sq_item, _child_kconv)  # content → content_ciphertext
        except Exception:
            log.exception("[flops-subagent] 首条委托加密失败 child=%s", child_cid)
    push_send_queue_item(redis_client_user, user_id, child_cid, _sq_item)
    # 登记会话注册表（session_id = child conversation_id）
    try:
        upsert_subagent_session(
            redis_client_user, user_id, child_cid,
            {
                "kind": "flops",
                "track": track,
                "spawner_conversation_id": spawner_conversation_id,
                "child_conversation_id": child_cid,
                "status": "spawned",
                "encrypted": _child_encrypted,
                # 加密 child：prompt/title 是隐私，别以明文进注册表(Redis at-rest)；留空，
                # 要看内容走 subagent_get_session(父对话内解密)。
                "prompt_preview": "" if _child_encrypted else prompt[:120],
                "title": "" if _child_encrypted else _title,
                "title_source": "flops.conversation.explicit",
            },
        )
    except Exception:
        pass
    cloud_background.begin_wait(redis_client_user, user_id, child_cid, spawner_conversation_id, track)
    # 去重标记落定（child 建成后再写，避免建失败也占坑）
    try:
        redis_client_user.set(_dedup_key, child_cid, ex=60)
    except Exception:
        pass

    # 加密 spawner 唤醒适配：此刻仍在 spawner 活跃 run 上下文里，抓 ambient K_conv 寄存 keystash，
    # 供 child 完成时唤醒加密 spawner（非加密 spawner 无 ambient key，返回 False，什么都不做）。
    if _stash_spawner_keys_for_subagent(child_cid, spawner_conversation_id=spawner_conversation_id):
        log.info("[flops-subagent] spawner 加密，已寄存 K_conv 供完成唤醒 child=%s", child_cid)

    # 起 run：不阻塞（create_task）。加密 child → 服务端自持 child_K_conv 包成 wire 驱动。
    _child_wire = _wrap_kconv_wire(cast(bytes, _child_kconv)) if _child_encrypted else None
    # 绑定加密 agent 的 child：驱动其 run 入口还要 k_agent_wire，否则 self-call 400 → 首条消息搁浅
    # （同 subagent_continue 的躺尸根因）。child 与 spawner 绑同一 agent 时，spawner run 的 ambient
    # K_agent 即 child K_agent，就地包 wire（_wrap_kconv_wire 泛型 transport wrap，K_agent 同样适用）。
    # **与 child 是否加密无关**：明文 child 绑加密 agent 时，驱动它的 run 入口同样要 k_agent_wire。
    # 优先用调用方（分流处）已按三级闸解好的钥；没给则就地再解一次（兼容其它调用点）。
    _child_agent_wire = None
    _ka_for_child = kagent_bytes
    if _ka_for_child is None and bound_agent_id:
        _ka_for_child, _ = _resolve_kagent_for_target(
            user_id, spawner_conversation_id, child_cid, str(bound_agent_id)
        )
    if _ka_for_child is not None:
        _child_agent_wire = _wrap_kconv_wire(bytes(_ka_for_child))  # 泛型 transport wrap，K_agent 同样适用
    async def _kickoff():
        try:
            await _spawn_send_queue_drain_run(user_id, child_cid, _child_wire, _child_agent_wire)
        except Exception:
            log.exception("[flops-subagent] kickoff run 失败 child=%s", child_cid)
    asyncio.create_task(_kickoff())
    await _publish_cloud_background(user_id)

    log.info(
        "[flops-subagent] spawned child=%s spawner=%s track=%s title=%r",
        child_cid, spawner_conversation_id, track, _title,
    )
    return {
        "success": True,
        "agent_type": "flops",
        "session_id": child_cid,
        "child_conversation_id": child_cid,
        "title": title, "title_source": "flops.conversation.explicit",
        "title_update": {"status": "applied"},
        "track": track,
        "status": "spawned",
        "note": (
            "已异步开启 Flops 子 agent 对话；它会在后台自己跑。"
            + ("完成后会主动通知你。" if track == "notify" else "你可用 subagent_get_session 主动查它的状态/结果。")
        ),
    }


async def _flops_subagent_finalize(  # pyright: ignore[reportUnusedFunction] -- legacy compatibility entry; live runs use durable completion routing
    user_id: str, child_conversation_id: str, run_id: str, reason: str
) -> Optional[str]:
    """S5B：flops 子 agent 对话一轮 run 落幕后的回收。

    - 只对「本对话确实是 flops 子 agent」生效（meta 带 subagent_spawner_conversation_id）。
    - 若子对话还有待发/穿插未消费（更多轮要跑）→ 本轮不算完成，跳过（下轮落幕再判）。
    - 更新会话注册表 status=done + result_summary（末条 assistant）。
    - track=notify：push_pending_task_event 到 spawner + 唤醒 spawner（复用异步回收总线）。
      track=none：只更状态，不推 spawner。
    """
    log = logging.getLogger(__name__)
    if not redis_client_user or not user_id or not child_conversation_id:
        return
    try:
        raw = redis_client_user.get(f"conversation:{user_id}:{child_conversation_id}")
        cmeta: Dict[str, Any] = json.loads(raw) if raw else {}
    except Exception:
        cmeta = {}
    if not isinstance(cmeta, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
        return
    spawner = str(cmeta.get("subagent_spawner_conversation_id") or "").strip()
    kind = str(cmeta.get("subagent_kind") or "").strip()
    track = str(cmeta.get("subagent_track") or "").strip()
    if kind not in ("flops", "grok") or not spawner:
        return  # 不是 flops 子 agent，无回收动作

    # 还有更多轮要跑（待发队列非空 / 仍有活跃 run）→ 本轮不算完成，等下轮落幕再回收
    try:
        if send_queue_count(user_id, child_conversation_id) > 0:
            return
        if str(cmeta.get("active_chat_v2_run_id") or "").strip():
            return
    except Exception:
        pass

    # S9：加密 child 的内容/标题都是密文，绝不把明文摘要塞进 spawner 的明文 pending 队列 / 注册表
    # （那会在 Redis at-rest 泄漏 child 内容）。加密 child → summary/title 留空，让 spawner 用
    # subagent_get_session（在父对话内、有 key）去读真正内容。
    _child_is_encrypted = bool(cmeta.get("encrypted"))
    summary_short = ""
    if not _child_is_encrypted:
        summary = ""
        try:
            conv = hybrid_store.load_merged_conversation(redis_client_user, user_id, child_conversation_id)
            for m in reversed(cast(List[Dict[str, Any]], (conv or {}).get("messages") or [])):
                if isinstance(m, dict) and m.get("role") == "assistant" and not m.get("isMeta"):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：历史消息未必是 dict
                    summary = _extract_text_from_message_content(m.get("content") or "")
                    if summary:
                        break
        except Exception:
            pass
        summary_short = summary[:400]

    _wait_revision = (get_subagent_session(redis_client_user, user_id, child_conversation_id) or {}).get("notification_revision")

    # 失败终态判定（保守）：run 落幕 reason 明确属"没跑成"的一类才判失败，其余（含 stop/正常/未知）
    # 一律视为成功——只**新增**红色失败态、绝不把正常子 agent 误染红（无回归）。此前 flops 路径恒发
    # "done"、三端卡永远绿色，flops 子 agent 失败完全隐身；补 agent_ok/status 让卡按既有失败态渲染红、
    # 且完成通知正文的「状态:」行让被唤醒的 spawner agent 知道失败、能向用户汇报。
    _FLOPS_FAIL_REASONS = {
        "error", "failed", "cancelled", "canceled", "interrupted", "killed",
        "circuit_break", "circuit_breaker", "llm_error", "exhausted", "timeout",
    }
    _flops_ok = str(reason or "").strip().lower() not in _FLOPS_FAIL_REASONS
    if kind == "grok" and (reason == "stopped" or cmeta.get("x_research_execution_status") not in ("done", "incomplete")):
        _flops_ok = False
    _flops_status = "done" if _flops_ok else "failed"
    from agent.tools.subagent.api import failure_fields, run_failure_from_chunks
    _model_failure: Dict[str, Any] = {}
    if _chatv2_store is not None:
        _count = _chatv2_store.buffer_len(run_id)
        _terminal = run_failure_from_chunks(_chatv2_store.buffer_range(run_id, max(0, _count - 32)))
        if _terminal:
            _flops_ok = False
            _flops_status = "failed"
            _model_failure = failure_fields(await _enrich_subagent_model_failure(
                {"agent_ok": False, "terminal_error": _terminal},
                {"agent_type": kind, "model": cmeta.get("model")}, user_id, spawner,
            ))

    if _wait_revision != (get_subagent_session(redis_client_user, user_id, child_conversation_id) or {}).get("notification_revision"):
        return
    try:
        result_patch: Dict[str, Any] = {"status": _flops_status, "result_summary": summary_short, "terminal_error": {}, "model_discovery": {}, **_model_failure}
        if _wait_revision:
            if not cloud_background.update_result(redis_client_user, user_id, child_conversation_id, str(_wait_revision), result_patch):
                return
        else:
            upsert_subagent_session(redis_client_user, user_id, child_conversation_id, result_patch)
    except Exception:
        pass

    # A cancellation may arrive while model-failure enrichment awaits I/O.
    latest_meta: Dict[str, Any] = json.loads(redis_client_user.get(f"conversation:{user_id}:{child_conversation_id}") or "{}")
    track = str(latest_meta.get("subagent_track") or "")
    if track != "notify":
        log.info("[flops-subagent] finalize child=%s track=%s ok=%s（不通知 spawner）", child_conversation_id, track, _flops_ok)
        return

    # notify：把完成信号送回 spawner 对话并唤醒它。加密 child 不带明文标题/摘要。
    child_title = "" if _child_is_encrypted else str(cmeta.get("title") or "").strip()
    saved_origin = (_chatv2_store.get_origin_attribution(run_id, user_id, child_conversation_id)
                    if _chatv2_store else None)
    payload = {
        "kind": "subagent_done",
        "subagent_kind": kind,
        "session_id": child_conversation_id,
        "child_conversation_id": child_conversation_id,
        "origin_attribution": task_origin(user_id, spawner, child_conversation_id,
                                          (saved_origin or {}).get("device_id")),
        "title": child_title,
        "summary": summary_short,
        "encrypted": _child_is_encrypted,
        **_model_failure,
        # 失败终态：agent_ok(三端卡规范字段) + status(完成通知正文「状态:」行据此显示)。成功时 agent_ok=True
        # 但不发 status="done"（正文不显示状态行，保持原简洁）；失败时都带上。
        "agent_ok": _flops_ok,
        **({} if _flops_ok else {"status": "failed", "reason": str(reason or "").strip()}),
        **({"purpose": "x_research", "execution_status": cmeta.get("x_research_execution_status"),
            "research_usage": cmeta.get("x_research_last_usage"), "search_performed": cmeta.get("x_research_search_performed", False)} if kind == "grok" else {}),
        "observed_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        push_pending_task_event(redis_client_user, user_id, spawner, payload)
    except Exception:
        log.exception("[flops-subagent] push 完成事件失败 spawner=%s child=%s", spawner, child_conversation_id)
        return
    log.info("[flops-subagent] finalize child=%s → notify spawner=%s", child_conversation_id, spawner)
    await _wake_spawner_for_subagent(user_id, spawner, stash_handle=child_conversation_id)
    # 返回已通知者：订阅 fan-out 会跳过它，避免「原生 spawner 同时又订阅了本对话」被通知两遍。
    return spawner


def _set_native_subagent_track(user_id: str, child_conversation_id: str, track: str) -> bool:
    """改子对话 meta 的 subagent_track（原生 1对1 通知的唯一开关）。

    _flops_subagent_finalize 每次落幕都现读 subagent_track（不缓存、不看注册表 status），故这里一改
    立即生效。**只碰这一个字段**：spawner 指针、父 meta 里的 child_K_conv 镜像（subagent_children）
    全都不动 —— 退订/归档只是"不再提醒"，凭证与可达性原样保留。
    """
    if not redis_client_user or not user_id or not child_conversation_id:
        return False
    try:
        return bool(
            patch_conversation_root_meta(
                redis_client_user,
                f"conversation:{user_id}:{child_conversation_id}",
                {"subagent_track": track},
            )
        )
    except Exception:
        logging.getLogger(__name__).exception(
            "[conv-sub] 改 subagent_track 失败 child=%s track=%s", child_conversation_id, track
        )
        return False


def _conversation_still_busy(user_id: str, conversation_id: str, cmeta: Dict[str, Any]) -> bool:
    """本轮落幕后对话是否"还有活要干"（待发队列非空 / 仍有活跃 run）。

    与 _flops_subagent_finalize 的同款判断一致：还忙就别急着对外播完成，等真正闲下来那次落幕再播。
    （已知既有行为：恰好 mid-run 落幕会跳过这一次播报，下次落幕补上——此处沿用同口径，不放大它。）
    """
    if not redis_client_user:
        return False
    try:
        if send_queue_count(user_id, conversation_id) > 0:
            return True
        if str(cmeta.get("active_chat_v2_run_id") or "").strip():
            return True
    except Exception:
        pass
    return False


async def _conversation_subscribers_fanout(  # pyright: ignore[reportUnusedFunction] -- legacy compatibility entry; live runs use durable completion routing
    user_id: str, conversation_id: str, reason: str, *, skip: Optional[str] = None
) -> int:
    """对话落幕 → 把"它动完了"播给**所有订阅者**（多对多，Phase 1）。

    与原生 spawner 通知并列：原生那条读子对话 meta 的单一 spawner（向后兼容保留），这条读反向索引
    conv_subscribers:{user}:{本对话}，支持任意 A 订阅任意 B（含非自建）。``skip`` 传原生已通知的
    spawner，避免它既是 spawner 又订阅了本对话时被通知两遍。

    载荷不带任何正文（连非加密的都不带）：订阅方要看内容自己调 subagent_get_session，那条路径本就有
    完整的凭证分级/授权闸；这里只当"门铃"，不做内容搬运，天然不泄漏。
    返回实际通知的订阅者数。
    """
    log = logging.getLogger(__name__)
    if not redis_client_user or not user_id or not conversation_id:
        return 0
    try:
        subscribers = get_conversation_subscribers(redis_client_user, user_id, conversation_id)
    except Exception:
        return 0
    targets = [s for s in subscribers if s and s != conversation_id and s != (skip or "")]
    if not targets:
        return 0
    # 有订阅者才付出读 meta 的代价（上面的 SMEMBERS 是廉价热路径门槛）
    try:
        _raw = redis_client_user.get(f"conversation:{user_id}:{conversation_id}")
        cmeta: Dict[str, Any] = json.loads(_raw) if _raw else {}
        if not isinstance(cmeta, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
            cmeta = {}
    except Exception:
        cmeta = {}
    if _conversation_still_busy(user_id, conversation_id, cmeta):
        return 0
    _title = "" if bool(cmeta.get("encrypted")) else str(cmeta.get("title") or "").strip()
    payload = {
        "kind": "conversation_activity",
        "source_conversation_id": conversation_id,
        "title": _title,
        "encrypted": bool(cmeta.get("encrypted")),
        "reason": str(reason or "").strip(),
        "observed_at": datetime.now(timezone.utc).isoformat(),
    }
    sent = 0
    for sub in targets:
        try:
            if not is_conversation_subscribed(redis_client_user, user_id, sub, conversation_id):
                continue
            if not redis_client_user.exists(f"conversation:{user_id}:{sub}"):
                # 订阅方已删 → 顺手把这条悬空订阅清掉，别每轮都重试
                remove_conversation_subscription(redis_client_user, user_id, sub, conversation_id)
                continue
            push_pending_task_event(redis_client_user, user_id, sub, payload)
        except Exception:
            log.exception("[conv-sub] push 订阅通知失败 sub=%s source=%s", sub, conversation_id)
            continue
        sent += 1
        try:
            # 复用原生唤醒（含加密订阅方的 keystash 取钥兜底；拿不到钥优雅降级：事件留队列，
            # 用户下次打开该对话 drain 可见）。stash_handle 用订阅方自己的 conv id：订阅时已按
            # conv 级键寄存过它的 K_conv/K_agent。
            await _wake_spawner_for_subagent(user_id, sub, stash_handle=sub)
        except Exception:
            log.exception("[conv-sub] 唤醒订阅方失败 sub=%s", sub)
    if sent:
        log.info("[conv-sub] fan-out source=%s → %d 个订阅者", conversation_id, sent)
    return sent


def _capture_cloud_completion(user_id: str, conversation_id: str, run_id: str, reason: str,
                              *, wait_revision: Optional[str] = None) -> None:
    """Freeze the exact run and recipients before yielding; never read a latest run."""
    from agent.conversation_system.data import completions
    meta: Dict[str, Any] = json.loads(redis_client_user.get(f"conversation:{user_id}:{conversation_id}") or "{}") if redis_client_user else {}
    targets = set(get_conversation_subscribers(redis_client_user, user_id, conversation_id))
    parent = str(meta.get("subagent_spawner_conversation_id") or "")
    if parent and meta.get("subagent_track") == "notify":
        targets.add(parent)
    targets.discard(conversation_id)
    if wait_revision is None:
        rec = get_subagent_session(redis_client_user, user_id, conversation_id) or {}
        wait_revision = str(rec.get("notification_revision") or "")
        if _conversation_still_busy(user_id, conversation_id, meta):
            wait_revision = ""
    completions.capture(user_id, conversation_id, run_id, reason,
        kind=str(meta.get("subagent_kind") or "flops"), recipients=sorted(targets), wait_revision=wait_revision)


async def _conversation_run_finalize_notify(
    user_id: str, conversation_id: str, run_id: str, reason: str, *, wait_revision: Optional[str] = None
) -> None:
    """Durable run-addressed notifications; neither queue nor registry contains answers."""
    from agent.conversation_system.data import completions
    if reason in {"suspended", "running", "awaiting_input"}:
        return
    completions.init_schema()
    if completions.get(user_id, conversation_id, run_id) is None:
        current = get_subagent_session(redis_client_user, user_id, conversation_id) or {}
        if wait_revision and current.get("notification_revision") != wait_revision:
            return  # No captured completion owns this obsolete callback.
        _capture_cloud_completion(user_id, conversation_id, run_id, reason, wait_revision=wait_revision)
    # Commit delivery references BEFORE clearing the wait. Recovery retries an
    # interrupted fan-out and recipient admission is idempotent.
    wakes = completions.route_pending(user_id, conversation_id, run_id)
    ref = completions.get(user_id, conversation_id, run_id) or {}
    rec = get_subagent_session(redis_client_user, user_id, conversation_id) or {}
    # The durable terminal record owns this version, including after restart.
    # Never let a duplicate/late callback borrow a newer delegation's wait.
    revision = str(ref.get("wait_revision") or "")
    if revision:
        if cloud_background.finish_wait(redis_client_user, user_id, conversation_id, revision,
                                        "done" if ref.get("status") == "completed" else "failed"):
            cloud_background.update_result(redis_client_user, user_id, conversation_id, revision,
                {"result_summary": "", "terminal_error": {}, "model_discovery": {}})
    elif rec.get("kind") == "flops" and not rec.get("notification_revision"):
        upsert_subagent_session(redis_client_user, user_id, conversation_id,
            {"status": "done" if ref.get("status") == "completed" else "failed", "result_summary": ""})
    if revision or rec or wakes:
        await _publish_cloud_background(user_id)
    for uid, recipient in wakes:
        await _wake_spawner_for_subagent(uid, recipient, stash_handle=conversation_id)


async def _wake_completion_or_task(user_id: str, conversation_id: str,
    k_conv_wire: Optional[str] = None, k_agent_wire: Optional[str] = None,
    *, reuse_ambient_keys: bool = False,
) -> None:
    if any(p.get("_completion_ref") for p in _inbound.pending(user_id, conversation_id)):
        await _spawn_send_queue_drain_run(user_id, conversation_id, k_conv_wire, k_agent_wire,
                                          reuse_ambient_keys=reuse_ambient_keys)
    else:
        await _maybe_spawn_background_run_for_task(user_id, conversation_id, k_conv_wire, k_agent_wire,
                                                   reuse_ambient_keys=reuse_ambient_keys)


async def _wake_spawner_for_subagent(
    user_id: str,
    spawner_conversation_id: str,
    *,
    stash_handle: str,
    k_conv_wire: Optional[str] = None,
    k_agent_wire: Optional[str] = None,
) -> None:
    """把一条已入队的 subagent_done 事件对应的 spawner 对话唤醒（notify 档共用；flops 与 CLI 同）。

    - spawner 非加密：直接唤醒（无需 key）。
    - spawner 加密：优先用事件自带的 k_conv_wire（若执行端带来）；否则从 keystash **peek** 回 spawn 时
      寄存的 spawner K_conv/K_agent（键名 stash_handle：flops=child conv id，CLI=task_id），set 进当前
      task contextvar，以 reuse_ambient_keys 唤醒（create_task 继承 contextvar → 免 wire）。peek 不消费：
      唤醒可能因 spawner 正忙 SKIP 后择机重试、child 也可能多轮完成，key 要留着（subagent_stop / 7 天 TTL 清理）。
      两者都拿不到 → 优雅降级：不唤醒，事件仍在队列，用户下次打开 spawner（或带 key 的下次触发）drain 可见。
    """
    log = logging.getLogger(__name__)
    if not redis_client_user or not user_id or not spawner_conversation_id:
        return
    spawner_encrypted = False
    agent_encrypted = False
    try:
        _sp_raw = redis_client_user.get(f"conversation:{user_id}:{spawner_conversation_id}")
        _sp_meta: Dict[str, Any] = json.loads(_sp_raw) if _sp_raw else {}
        spawner_encrypted = bool(_sp_meta.get("encrypted"))
        # 非加密 conv 也可能绑定**加密 agent**：那样自调用 unwrap 仍要 k_agent_wire，缺则 400
        # 「encrypted target requires k_agent_wire」→ run 不起（正是采集中控 94c595 反复栽的根因）。
        _bound_aid = str(_sp_meta.get("bound_agent_id") or "").strip()
        if _bound_aid:
            try:
                from agent.identity_system.storage import _agent_record_key  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
                _araw = redis_client_user.get(_agent_record_key(user_id, _bound_aid))
                if _araw:
                    agent_encrypted = bool(json.loads(_araw).get("encrypted"))
            except Exception:
                agent_encrypted = False
    except Exception:
        spawner_encrypted = False

    # 既非加密 conv、也非加密绑定 agent → 无需任何钥，直接唤醒。
    if not spawner_encrypted and not agent_encrypted:
        try:
            await _wake_completion_or_task(user_id, spawner_conversation_id)
        except Exception:
            log.exception("[subagent] 唤醒 spawner 失败 spawner=%s", spawner_conversation_id)
        return

    # 需要钥（加密 conv 需 K_conv / 加密 agent 需 K_agent）：优先事件自带 wire（执行端算的），否则取回寄存密钥。
    if (k_conv_wire and k_conv_wire.strip()) or (k_agent_wire and k_agent_wire.strip()):
        try:
            await _wake_completion_or_task(
                user_id, spawner_conversation_id, k_conv_wire, k_agent_wire
            )
            log.info(
                "[subagent] 用事件 wire 唤醒 spawner=%s (conv_enc=%s agent_enc=%s)",
                spawner_conversation_id, spawner_encrypted, agent_encrypted,
            )
        except Exception:
            log.exception("[subagent] wire 唤醒失败 spawner=%s", spawner_conversation_id)
        return

    _kc = _ka = None
    try:
        _nk, _na = _subagent_spawner_keystash_names(stash_handle)
        # peek 不消费（与 watch 桥同款）：child 可能多轮完成、且本次唤醒可能因 spawner 正忙而 SKIP、
        # 择机重试——take 会在 SKIP 时也把 key 吞掉，导致重试无 key。留给 subagent_stop / 7 天 TTL 清理。
        _kc = _keystash.peek(_nk)
        _ka = _keystash.peek(_na)
    except Exception:
        _kc = _ka = None
    # 回退链（根治 key-absent）：per-handle MISS —— finish 上报的 task_id 与注册时 handle 不匹配是本类
    # bug 最常见成因 —— 则按 **spawner 对话 id** peek conv 级钥（spawn 那次必然带钥寄存过，与 task_id 无关）。
    # 拿到的钥语义等价，同样 set contextvar → 触发加密即时写 + 唤醒。仅在**需要**且 per-handle 缺时才回退。
    if (spawner_encrypted and not _kc) or (agent_encrypted and not _ka):
        try:
            _ckn, _cka = _subagent_spawner_keystash_names_conv(spawner_conversation_id)
            if spawner_encrypted and not _kc:
                _kc = _keystash.peek(_ckn)
            if agent_encrypted and not _ka:
                _ka = _keystash.peek(_cka)
        except Exception:
            pass
    # 只校验**需要**的钥：加密 conv 缺 K_conv 或 加密 agent 缺 K_agent → 降级不唤醒（有钥时下方即时写保可见）。
    # 非加密 conv 不要求 K_conv（本就没寄存）；非加密 agent 不要求 K_agent。
    if (spawner_encrypted and not _kc) or (agent_encrypted and not _ka):
        _bg_trigger_log.warning(
            "SKIP(唤醒缺钥 conv_enc=%s kc=%s agent_enc=%s ka=%s，可能超 TTL/keystash 不可用) spawner=%s handle=%s",
            spawner_encrypted, bool(_kc), agent_encrypted, bool(_ka),
            spawner_conversation_id, stash_handle,
        )
        return
    _kct = _kat = None
    try:
        from agent.crypto_system.crypto_context import set_active_kconv, set_active_kagent
        if _kc:
            _kct = set_active_kconv(_kc)
        if _ka:
            _kat = set_active_kagent(_ka)
        # 加密即时写 + 唤醒都交给 _maybe_spawn_background_run_for_task：此刻 K_conv/K_agent 已 set 进
        # contextvar，reuse_ambient_keys=True 让它复用。**即时写在其内部的 path A 做**（在"队列空"门禁
        # 之后、SPAWN 之前）——不能在这里提前 drain，否则 _maybe_spawn 的队列空门禁会误判空而 SKIP、
        # 不再 SPAWN run → 完成卡出现了但 agent 循环没被驱动（正是 XENO-PC 实测的第三层断点）。
        await _wake_completion_or_task(user_id, spawner_conversation_id, reuse_ambient_keys=True)
        log.info(
            "[subagent] 用寄存密钥唤醒 spawner=%s (conv_enc=%s agent_enc=%s)",
            spawner_conversation_id, spawner_encrypted, agent_encrypted,
        )
    except Exception:
        log.exception("[subagent] 加密 spawner(keystash) 唤醒失败 spawner=%s", spawner_conversation_id)
    finally:
        try:
            if _kct is not None:
                from agent.crypto_system.crypto_context import clear_active_kconv
                clear_active_kconv(_kct)
        except Exception:
            pass
        try:
            if _kat is not None:
                from agent.crypto_system.crypto_context import clear_active_kagent
                clear_active_kagent(_kat)
        except Exception:
            pass


async def _receive_codex_task_event(websocket: Any, user_id: str, device_id: str, data: Dict[str, Any]) -> None:
    """Commit turn-scoped completion and inbox entry before ACK; replay retries wake."""
    from agent.tools.subagent.data import record_codex_receipt
    task_id = str(data.get("task_id") or "")
    spawner = str(data.get("conversation_id") or "")
    finished = data.get("type") == "task_finished"
    try:
        if finished and data.get("terminal_error"):
            data = await _enrich_subagent_model_failure(data,
                {"agent_type": "claude" if data.get("claude_control") else "codex",
                 "model": data.get("requested_model"), "cwd": data.get("agent_cwd")},
                user_id, spawner, device_id)
        if finished and not data.get("claude_control"):
            from agent.tools.subagent.quota import (
                sanitize_codex_subscription_quota,
                unsupported_codex_subscription_quota,
            )
            _sanitized_quota = sanitize_codex_subscription_quota(data.get("subscription_quota"))
            if _sanitized_quota is not None:
                data["subscription_quota"] = _sanitized_quota
            elif "subscription_quota" not in data or data.get("subscription_quota") is None:
                data["subscription_quota"] = unsupported_codex_subscription_quota(
                    "old_executor",
                    "executor_upgrade_required",
                    "Executor does not support Codex subscription quota reporting; upgrade Core",
                )
            else:
                data.pop("subscription_quota", None)
        data["origin_attribution"] = task_origin(user_id, spawner, task_id, data.get("origin_device_id"))
        saved = record_codex_receipt(redis_client_user, user_id, device_id, spawner, data, finished=finished)
        if data.get("background", data.get("subagent_track", data.get("track")) in ("notify", "none")):
            await _inbox_sse_notify_executor_task(user_id, spawner, task_id,
                "exited" if saved["finished"] else "running", device_id,
                data.get("description") or "", data.get("exit_code"))
        if finished and saved["should_notify"] and _executor_event_can_wake(user_id, device_id, task_id):
            # Even a duplicate must retry the wake: the earlier delivery could
            # have committed then crashed before this call/ACK. Inbox is deduped.
            await _wake_spawner_for_subagent(user_id, spawner, stash_handle=task_id,
                k_conv_wire=data.get("k_conv_wire"), k_agent_wire=data.get("k_agent_wire"))
        await websocket.send_json({"type": "task_event_ack", "task_id": task_id,
                                   "event": "finished" if finished else "started",
                                   **({"event_id": "accepted"} if not finished and data.get("event_id") == "accepted"
                                      else {})})
    except Exception:
        # No ACK: the executor's durable outbox will replay. Never SETNX before
        # enqueue or ACK before durable effects, which would lose notifications.
        logging.getLogger(__name__).exception("Codex task event deferred task=%s", task_id)


def _subagent_cli_task_finished_push(
    user_id: str, task_id: str, assoc: Dict[str, Any], data: Dict[str, Any]
) -> None:
    """S3B：异步 CLI subagent 完成 → 更新注册表 + （track=notify）把 subagent_done 推给 spawner。

    复用 S7 的 subagent_done 渲染。显式打断也给 track=none 的父对话留一条实际终态。
    """
    # Keep this dependency local: focused AST tests execute this production
    # function body without the module import prelude.
    from datetime import timezone
    from typing import cast

    log = logging.getLogger(__name__)
    session_id = str(assoc.get("session_id") or "").strip()
    track = str(assoc.get("track") or "").strip()
    spawner = str(assoc.get("spawner_conversation_id") or "").strip()
    status = str(data.get("status") or "exited")
    exit_code = data.get("exit_code")
    from agent.tools.subagent.api import failure_fields, is_agy_superseded_task_finish, normalize_agy_task_finished
    subagent_kind = str(assoc.get("kind") or data.get("subagent_kind") or "claude")
    rec: Optional[Dict[str, Any]] = None
    if session_id:
        try:
            rec = get_subagent_session(redis_client_user, user_id, session_id)
        except Exception:
            rec = None
    if is_agy_superseded_task_finish(task_id, rec, data, kind=subagent_kind):
        log.info("[subagent-cli] task=%s session=%s 已被后续 AGY 任务接管，跳过状态覆盖、清理与通知", task_id, session_id)
        return
    data = normalize_agy_task_finished(data, kind=subagent_kind)
    rich_failure = failure_fields(data)
    terminal_error = data.get("terminal_error")
    user_interrupted = (data.get("execution_status") == "interrupted" and data.get("agent_ok") is False
                        and exit_code not in (None, 0) and isinstance(terminal_error, dict)
                        and cast(Dict[str, Any], terminal_error).get("code") == "user_interrupted")
    log_tail = str(data.get("log_tail") or "").strip()
    partial = data.get("partial") is True
    ok = (not partial and status in ("exited", "success", "done") and exit_code in (0, None)
          and data.get("agent_ok") is not False)
    new_status = "partial" if partial else "done" if ok else "failed"
    result_text = str(data.get("result_text") or "").strip()
    if subagent_kind == "agy":
        summary = result_text
    else:
        summary = result_text[-4000:] if result_text else log_tail[:400] if log_tail else (
            f"（{status}" + ("" if exit_code is None else f" exit_code={exit_code}") + "）"
        )
    agy_meta: Dict[str, Any] = (
        {k: data[k] for k in (
            "result_state", "result_text_truncated", "result_text_total_chars",
            "actual_model", "actual_model_source", "actual_model_status",
            "execution_status", "background_tools_pending", "delivery",
        ) if data.get(k) not in (None, "", False)}
        if subagent_kind == "agy"
        else {}
    )
    codex_quota_meta: Dict[str, Any] = {}
    if subagent_kind == "codex":
        from agent.tools.subagent.quota import (
            sanitize_codex_subscription_quota,
            unsupported_codex_subscription_quota,
        )
        _sanitized_quota = sanitize_codex_subscription_quota(data.get("subscription_quota"))
        if _sanitized_quota is None:
            _sanitized_quota = unsupported_codex_subscription_quota(
                "old_executor",
                "executor_upgrade_required",
                "Legacy Codex exec or old executor does not support subscription quota reporting",
            )
        codex_quota_meta["subscription_quota"] = _sanitized_quota
    title = str(data.get("title") or "")
    title_source = str(data.get("title_source") or "")
    raw_model = data.get("actual_model") or data.get("model")
    model = (
        raw_model.strip()
        if isinstance(raw_model, str) and raw_model.strip() and raw_model.strip().lower() not in ("auto", "default")
        else ""
    )
    if session_id and (not user_interrupted or not rec or rec.get("task_id") in (None, "", task_id)):
        try:
            if isinstance(rec, dict):
                title = str(data.get("title") or rec.get("title") or "")
                title_source = str(data.get("title_source") or rec.get("title_source") or "")
                if not model and isinstance(rec.get("model"), str):
                    rec_model = str(rec.get("model") or "").strip()
                    if rec_model and rec_model.lower() not in ("auto", "default"):
                        model = rec_model
            upsert_subagent_session(
                redis_client_user, user_id, session_id,
                {"status": new_status, "result_summary": summary, "exit_code": exit_code,
                 **({"terminal_error": {}, "model_discovery": {}} if ok else {}),
                 **({"background_tools_pending": bool(data.get("background_tools_pending")),
                     "result_text_truncated": bool(data.get("result_text_truncated"))}
                    if subagent_kind == "agy" else {}),
                 **rich_failure, **agy_meta, **codex_quota_meta,
                 **({"task_id": task_id} if task_id else {}),
                 **({"turn_sequence": data["turn_sequence"]} if isinstance(data.get("turn_sequence"), int) and not isinstance(data.get("turn_sequence"), bool) and data["turn_sequence"] > 0 else {}),
                 **({"model": model} if model else {}),
                 **{k: data[k] for k in ("title", "title_source") if k in data}},
                terminal_task_id=task_id,
            )
        except Exception:
            pass
    if not spawner or (track != "notify" and not user_interrupted):
        log.info("[subagent-cli] task=%s track=%s（不通知 spawner）", task_id, track)
        return
    payload: Dict[str, Any] = {
        "kind": "subagent_done",
        "subagent_kind": subagent_kind,
        "session_id": session_id,
        "task_id": task_id,
        "origin_attribution": task_origin(user_id, spawner, task_id,
                                          assoc.get("origin_device_id", data.get("origin_device_id"))),
        "title": title, "title_source": title_source,
        **({"model": model} if model else {}),
        "summary": summary,
        **rich_failure,
        **agy_meta,
        **codex_quota_meta,
        "status": new_status,
        **({"partial": True} if partial else {}),
        "exit_code": exit_code,
        # agent_ok：三端卡失败态的规范字段（false=没跑成）。此前只发 status/exit_code，
        # 卡虽也据此判红，但 agent_ok 是注释里写明的 CLI 失败字段，补齐三信号一致。
        "agent_ok": bool(ok),
        "observed_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        push_pending_task_event(redis_client_user, user_id, spawner, payload)
        log.info("[subagent-cli] task=%s → notify spawner=%s status=%s", task_id, spawner, new_status)
    except Exception:
        log.exception("[subagent-cli] push subagent_done 失败 task=%s spawner=%s", task_id, spawner)


# ============================================================================
# 挂起/恢复用户输入：统一驱动敏感确认 + ask_user_question 的"挂起本轮 → 事后续起"。
# 标记键独立于会话 meta，避免与会话并发写互相 clobber；它只承载 resume 检测所需的
# 定位信息（哪个 tool_call 在等、哪种交互、重跑需要的参数），真正的用户回应仍写在各自
# 原有的 sensitive_review:/ask_user_question: 键里（端点与客户端契约不变）。
# ============================================================================
# PUI 原语已迁 conversation_system.interrupt_helpers；保留旧名引用。
from agent.conversation_system.interrupt_helpers import (
    atomic_transition_pending_record as _atomic_transition_pending_record,
    get_pending_user_interaction as _get_pending_user_interaction,
    conv_titles_req_key as _conv_titles_req_key,
    conv_access_req_key as _conv_access_req_key,
    stash_titles_plain as _stash_titles_plain,
)


def _get_live_pending_user_interaction(
    user_id: str, conversation_id: str
) -> Optional[Dict[str, Any]]:
    """同 _get_pending_user_interaction，但**校验底层交互是否仍真的待确认**，否则视同无标记。

    pending_user_interaction 标记只在"挂起→续起 run"重入路径([_clear_pending_user_interaction])
    被清除；若敏感确认/提问经其它路径(旧内联确认、刷新重建后直接 resolve)解决，标记会
    泄漏留存，使后台任务自动触发([_maybe_spawn_background_run_for_task] 闸门)被这条僵尸标记
    永久判成"挂起待确认"而拒绝起 run。这里复用 get_conversation 同款"status==pending 才算 live"语义：
    底层 review/question 已 resolve 或键已不存在 → 标记是僵尸 → **顺手清掉并返回 None**(自愈),
    任何解决路径都不会再留下挡死自动推进的残留。

    此外(2026-07-07)：底层即便仍 pending，只要**挂起之后对话又出现了新消息**(msg_count 增长)，
    就视同用户已放弃这条确认(没回应、直接继续对话)，同样自愈清标记并返回 None——否则一条被遗忘的
    敏感确认会把整条对话的后台任务自动触发焊死到 7 天 TTL 过期为止。"""
    marker = _get_pending_user_interaction(user_id, conversation_id)
    if not marker:
        return None
    kind = str(marker.get("kind") or "")
    still_pending = False
    try:
        if kind == "sensitive_review":
            rid = str(marker.get("review_id") or "").strip()
            raw = redis_client_user.get(  # pyright: ignore[reportOptionalMemberAccess] —— 请求处理期 redis_client_user 必已注入（startup 接线）
                _get_sensitive_review_key(user_id, conversation_id, rid)
            ) if rid else None
            rec: Optional[Dict[str, Any]] = json.loads(raw) if raw else None
            still_pending = isinstance(rec, dict) and rec.get("status") == "pending"
        elif kind == "ask_user_question":
            raw = redis_client_user.get(  # pyright: ignore[reportOptionalMemberAccess] —— 同上
                _get_ask_user_question_key(user_id, conversation_id)
            )
            rec = json.loads(raw) if raw else None
            still_pending = isinstance(rec, dict) and rec.get("status") == "pending"
        elif kind == "conversation_access":
            # 档B对话访问 / 写授权（request_conversation_access / subagent_get_session / subagent_continue）：
            # 底层 conv_access_req 记录 status=="pending" 才算 live。已 approved/rejected → 决策已定，
            # 挂起标记本应被续起 run 清掉；若泄漏留存即僵尸，自愈清除（正是 subagent_done 唤醒被挡死的根因）。
            _arid = str(marker.get("access_request_id") or "").strip()
            raw = redis_client_user.get(_conv_access_req_key(user_id, _arid)) if _arid else None  # pyright: ignore[reportOptionalMemberAccess] —— 同上
            rec = json.loads(raw) if raw else None
            still_pending = isinstance(rec, dict) and rec.get("status") == "pending"
        elif kind == "titles_authorization":
            # 批量标题解密（list_conversations / subagent_find_sessions scope=all）：同上，看 conv_titles_req。
            _trid = str(marker.get("titles_request_id") or "").strip()
            raw = redis_client_user.get(_conv_titles_req_key(user_id, _trid)) if _trid else None  # pyright: ignore[reportOptionalMemberAccess] —— 同上
            rec = json.loads(raw) if raw else None
            still_pending = isinstance(rec, dict) and rec.get("status") == "pending"
        else:
            # 真·未知 kind：保守当 live，但**不再 early-return**——继续走下面的 msg_count「挂起后有新消息即放弃」
            # 自愈。否则任何新增挂起 kind 只要没在这里登记，就会像本次 conversation_access 一样把整条对话的
            # 后台任务自动触发（含 subagent_done 唤醒）永久焊死到 7 天 TTL。
            still_pending = True
    except Exception:
        # 读不动底层记录时别误清——当作仍 live，下次再判。
        return marker
    if not still_pending:
        # 底层已 resolve / 记录缺失 → 僵尸标记，自愈清除（框架 meta 字段）。
        runtime.clear_session_suspended(conversation_id, owner_id=user_id, reason="stale")
        return None
    # 底层仍 pending，但**挂起之后对话又产生了新消息**（用户没回应这条确认、直接继续对话/发新指令）
    # → 视同用户已放弃这条待确认，不该再永久挡住后台任务自动触发([_maybe_spawn_background_run_for_task])。
    # 判据用 message_count：baseline 是挂起落库那一刻的计数（marker.msg_count_at_suspend，与
    # save_merged_conversation 写入 message_count 完全同口径），live 计数更大即挂起后有新消息。
    # 用户真回应确认走的是续起路径、会先 _clear_pending_user_interaction 清标记，不会误判。
    # 没带 baseline 的旧标记(legacy)：跳过此判，保持原挂起语义不回归。
    try:
        baseline = marker.get("msg_count_at_suspend")
        if isinstance(baseline, int) and not isinstance(baseline, bool) and baseline >= 0:
            live = read_message_count_only(
                redis_client_user, f"conversation:{user_id}:{conversation_id}"
            )
            if isinstance(live, int) and live > baseline:  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
                _bg_trigger_log.info(
                    "PUI 挂起后又有新消息(live=%d > baseline=%d)，视同放弃待确认，自愈清标记 conv=%s",
                    live, baseline, conversation_id,
                )
                runtime.clear_session_suspended(conversation_id, owner_id=user_id, reason="abandoned")
                return None
    except Exception:
        # 判定失败别误清——保持原挂起语义，下次再判。
        pass
    return marker



# 资源节点事件上行（Phase 2.2）接线：events 模块不反向依赖 server，靠这三个注入拿到
# 「入队」「唤醒对话」「取加密对话密钥 blob」的能力——和 executor 的 task_finished 同一条链路。
#
# **三个 setter 各自独立 try**：曾经写成一个 try 包三行，结果第三行的 NameError 让前两个
# 看似成功、第三个静默为 None，微信事件从此只入队不唤醒（加密对话撞 k_conv_wire 那道锁），
# 排查了很久。一个失败不该连累另外两个，更不该只留一条笼统的 warning。
_rn_events = None
try:
    from subsystems.resource_node_system import events as _rn_events
except Exception as _e:  # noqa: BLE001
    logging.getLogger(__name__).warning("resource-node events 模块导入失败（微信监听将完全不可用）: %s", _e)

if _rn_events is not None:
    try:
        _rn_events.set_task_event_pusher(push_pending_task_event)
    except Exception as _e:  # noqa: BLE001
        logging.getLogger(__name__).warning("resource-node 接线失败[task_event_pusher]（事件无法入队）: %s", _e)
    try:
        _rn_events.set_background_run_spawner(_maybe_spawn_background_run_for_task)
    except Exception as _e:  # noqa: BLE001
        logging.getLogger(__name__).warning("resource-node 接线失败[background_run_spawner]（事件不会唤醒对话）: %s", _e)
    try:
        # **惰性求值**：_bg_task_key_blobs 定义在本文件更靠后的位置（模块自上而下执行，
        # 此刻它还不存在）。lambda 体在真正调用时才查名字，那时模块已加载完毕。
        def _key_blob_provider(u: str, c: str) -> Tuple[Optional[str], Optional[str]]:
            return _bg_task_key_blobs(u, c)
        _rn_events.set_key_blob_provider(_key_blob_provider)
    except Exception as _e:  # noqa: BLE001
        logging.getLogger(__name__).warning("resource-node 接线失败[key_blob_provider]（加密对话重连后不会被唤醒）: %s", _e)


async def _spawn_user_interaction_resume_run(
    user_id: str,
    conversation_id: str,
    k_conv_wire: Optional[str] = None,
    k_agent_wire: Optional[str] = None,
    answers: Optional[List[Any]] = None,
) -> None:
    """用户回应了挂起的敏感确认/提问后，会话**空闲**则自主 self-call chat_v2 起一个 resume run
    续跑被挂起的那一轮——与 _maybe_spawn_background_run_for_task 同款 in-process self-call，
    区别仅在：触发源是用户回应、门禁是 pending_user_interaction 标记（而非后台任务队列）。

    加密对话靠调用方（submit 端点，最终来自客户端）现场带上来的 k_conv_wire 提供 K_conv，
    服务端零知识不持久持钥。已有活跃 run 时不起——续跑由那个 run 的工具循环就地处理。
    """
    log = logging.getLogger(__name__)
    if not redis_client_user or not user_id or not conversation_id:
        return
    key = f"conversation:{user_id}:{conversation_id}"
    try:
        # 业务只需会话级 meta（活跃标记/加密位）—— 不装载消息；标记权威在根 key，须并入根镜像
        conv = hybrid_store.load_conversation_meta(redis_client_user, user_id, conversation_id)
        if conv:
            _merge_conv_meta_from_redis_meta_key(conv, redis_client_user, key)
        if not conv:
            return
        marker = _get_pending_user_interaction(user_id, conversation_id)
        if not marker:
            _bg_trigger_log.info("SKIP(无 pending_user_interaction 标记) conv=%s", conversation_id)
            return
        active_rid = str(conv.get("active_chat_v2_run_id") or "").strip()
        if active_rid:
            run = await _chat_v2_get_run(user_id, conversation_id, active_rid)
            if run is not None and await run.is_active():
                _bg_trigger_log.info(
                    "SKIP(active run, 交给就地处理) conv=%s run=%s", conversation_id, active_rid
                )
                return
        if bool(conv.get("encrypted")) and not (k_conv_wire and k_conv_wire.strip()):
            _bg_trigger_log.warning(
                "SKIP(加密对话缺 k_conv_wire；客户端需在确认时重发) conv=%s", conversation_id
            )
            return
    except Exception:
        log.exception("resume-run precheck failed conv=%s", conversation_id)
        return

    body: Dict[str, Any] = {"resume_user_interaction": True}
    if answers:
        body["answers"] = list(answers)      # 选择题的回应随请求走（框架 Contributor.ANSWER 贡献）
    if k_conv_wire and k_conv_wire.strip():
        body["k_conv_wire"] = k_conv_wire.strip()
    if k_agent_wire and k_agent_wire.strip():
        body["k_agent_wire"] = k_agent_wire.strip()
    _bg_trigger_log.info(
        "SPAWN resume_user_interaction run conv=%s (k_conv_wire=%s)",
        conversation_id, bool(k_conv_wire),
    )
    try:
        await chat_stream(
            conversation_id=conversation_id,
            request=body,
            http_request=None,  # pyright: ignore[reportArgumentType] —— 内部自调用不带 HTTP 传输层事实（见 chat_stream 文档）
            user_id=user_id,
            x_flops_device_id=None,  # pyright: ignore[reportArgumentType] —— 内部自调用不带 HTTP 传输层事实（见 chat_stream 文档）
        )
    except HTTPException as he:
        log.info(
            "resume_user_interaction self-call HTTP %s conv=%s detail=%s",
            he.status_code, conversation_id, he.detail,
        )
    except Exception:
        log.exception("resume_user_interaction self-call failed conv=%s", conversation_id)
    finally:
        # 兜底：续起 run 结束后，若挂起期间到达的后台任务事件还孤儿在 pending_task_events 里——典型是
        # 续起走了 no-actionable early-return（一连串场景：危险确认后前端确认+pollResume+重连 spawn 了
        # 多个续起 run，第二个发现 marker 已被第一个清掉而提前返回），续起入口跳过了 task_event drain、
        # 又没走到工具循环边界 → 事件没人接续、对话停在 task_event 无回应。这里补起一个 background_trigger
        # run 处理（此时续起 run 已结束、active_run 已清，不会被 SKIP(active) 挡）。
        try:
            if redis_client_user and has_wakeable_pending_task_events(redis_client_user, user_id, conversation_id):
                _bg_trigger_log.info(
                    "resume-run 结束后 pending task_event 非空，兜底补起 background_trigger conv=%s", conversation_id
                )
                await _maybe_spawn_background_run_for_task(
                    user_id, conversation_id, k_conv_wire=k_conv_wire, k_agent_wire=k_agent_wire,
                )
        except Exception:
            log.exception("resume-run pending task_event 兜底 spawn 失败 conv=%s", conversation_id)


@app.on_event("startup")  # pyright: ignore[reportDeprecated] —— FastAPI on_event 沿用（lifespan 迁移另议）
async def _startup_chatv2_install_sigterm_early_event() -> None:  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
    """SIGTERM 早期信号：包装当前已注册的 SIGTERM signal handler（无论 uvicorn 用 add_signal_handler
    还是 signal.signal 装），先 set _chatv2_shutdown_event 让所有 in-flight subscribe_stream 立刻
    yield 一条 v2_reload_pending（在 ASGI tasks 被 cancel 之前把信号送出去），再调原 handler 让 uvicorn
    正常 shutdown。

    背景：uvicorn 顺序是 (1) Shutting down → (2) Wait connections close + 3s timeout →
    (3) Cancel ASGI tasks → (4) Lifespan shutdown hooks。所以 lifespan hook 跑时 SSE generator
    已被 cancel，hook push 进 queue 没人 consume。signal wrapper 在 step (1) 之前就跑，那时 generator
    还活着，能正常 yield chunk 给 ASGI → nginx → client。

    实现：用 signal.signal() 拿到原 handler（asyncio.add_signal_handler 在 unix 底层也是用
    signal.signal 装一个 wakeup-fd writer），包装后链式调用。set event 在 sync signal handler
    上下文里跑，与事件循环同 thread；event.set() 是非 await 的同步操作，安全。
    """
    import signal as _signal_mod
    global _chatv2_shutdown_event
    _chatv2_shutdown_event = asyncio.Event()

    log = logging.getLogger(__name__)
    try:
        prev_handler = _signal_mod.getsignal(_signal_mod.SIGTERM)
    except (ValueError, OSError) as e:
        log.warning("chatv2 SIGTERM wrapper: getsignal failed: %s", e)
        return

    def _wrapped_handler(signum: int, frame: Optional[FrameType]) -> None:
        try:
            if _chatv2_shutdown_event is not None and not _chatv2_shutdown_event.is_set():
                _chatv2_shutdown_event.set()
        except Exception:
            log.exception("chatv2 SIGTERM wrapper: failed to set shutdown event")
        # flush#1（尽早）：在任何 ASGI task 被 cancel 之前，把进行中 run 的 K_conv/K_agent flush 进
        # keystash。这是最早时机；但本 signal wrapper 在当前 uvicorn --reload 下不保证一定跑得到/跑得全，
        # 故 lifespan shutdown 钩子里还有 flush#2 兜底（实测可靠）。两处都调、内存登记 cancel 时不清，谁先跑都行。
        _keystash_flush_inflight("sigterm-wrapper")
        # 调原 handler 让 uvicorn 走正常 graceful shutdown 流程：
        # asyncio 装的 sigterm handler 内部写 wakeup-fd，事件循环醒来后跑 add_signal_handler 的 callback。
        if callable(prev_handler) and prev_handler not in (_signal_mod.SIG_DFL, _signal_mod.SIG_IGN):
            try:
                prev_handler(signum, frame)
            except Exception:
                log.exception("chatv2 SIGTERM wrapper: previous handler raised")

    try:
        _signal_mod.signal(_signal_mod.SIGTERM, _wrapped_handler)
        log.info(
            "chatv2 SIGTERM wrapper installed (early SSE notification before task cancel; prev=%r)",
            prev_handler,
        )
    except (ValueError, OSError) as e:
        log.warning("chatv2 SIGTERM wrapper: signal.signal failed: %s", e)


@app.on_event("startup")  # pyright: ignore[reportDeprecated] —— FastAPI on_event 沿用（lifespan 迁移另议）
async def _startup_chatv2_recovery_sweep() -> None:  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
    """启动时恢复上一进程被打断的 run。编排在框架 ``Runtime.recover``（枚举 /
    孤儿清理 / mark_resuming 断路器 / 后台调度）；此处只提供两个部署钩子：
    以 endpoint 自调用方式重新起跑（_chatv2_self_call_resume，含 keystash 取钥），
    熔断放弃时清 conversation 上的 active_chat_v2_run_id（防前端再订阅一个已
    resume_failed 的 run）。

    用户视角：reload 期间 SSE 短暂断；前端 EventSource 重连（subscribe_only +
    旧 run_id）拿到 buffer 全部历史 + 新 chunks 续推，中间收到一条
    v2_step_rollback 提示"当前 step 重发"。
    """
    if _chatv2_store is None or redis_client_user is None:
        return
    def _on_gave_up(meta: ChatV2RunMeta) -> None:
        runtime.clear_session_active_run(
            meta.conversation_id, owner_id=meta.user_id, run_id=meta.run_id
        )
    await asyncio.to_thread(_durable_input.import_legacy_queues, redis_client_user)
    # 退役租约协议的存量：卡在 processing（从未进历史）的退回 pending；已投递的本就在历史里，保持终态。
    _n_norm = await asyncio.to_thread(_inbound.normalize_legacy_states)
    if _n_norm:
        logger.info("durable input: %d 条 processing 存量退回 pending", _n_norm)
    await runtime.recover(_chatv2_self_call_resume, on_gave_up=_on_gave_up)
    async def recover_pending_inputs() -> None:
        while True:
            try:
                from agent.conversation_system.data import completions
                await asyncio.to_thread(completions.route_pending)
                for uid, cid in await asyncio.to_thread(_inbound.ready_conversations):
                    pending = _inbound.pending(uid, cid)
                    completion = next((p["_completion_ref"] for p in pending if p.get("_completion_ref")), None)
                    if completion:
                        await _wake_spawner_for_subagent(uid, cid, stash_handle=completion["conversation_id"])
                    else:
                        await _spawn_send_queue_drain_run(uid, cid)
            except Exception:
                logger.exception("durable input scheduling scan failed")
            await asyncio.sleep(10)
    app.state.inbound_recovery_task = asyncio.create_task(recover_pending_inputs())



# （pending_user_interaction 僵尸标记的全局 janitor 已退役：标记收进框架后，
#   任何 run 正常收束都会守卫清除（Runner.drive），加上读时懒自愈
#   （_get_live_pending_user_interaction）已覆盖「再无触发点」的会话；旧独立 key
#   残留由其 TTL 自然消亡。）

async def _sweep_disconnected_executors(
    hold: ExecutorReconciliationHold, monotonic_now: float,
) -> None:
    redis_user = redis_client_user
    if redis_user is None or not hold.ready(monotonic_now):
        return

    due = await asyncio.to_thread(due_executor_pending_deaths, redis_user, time.time())
    for uid, dev in due:
        async with _executor_ws_lock:
            still_connected = (uid, dev) in _executor_ws_connections
        if should_reconcile_disconnected(still_connected=still_connected):
            pairs = await asyncio.to_thread(get_running_bg_tasks_for_device, redis_user, uid, dev)
            if pairs:
                await _reap_dead_bg_tasks_for_device(uid, dev, pairs, reason="disconnect_grace_expired")
            await _reap_shared_actor_tasks(uid, dev, None, reason="disconnect_grace_expired")
        await asyncio.to_thread(clear_executor_pending_death, redis_user, uid, dev)


@app.on_event("startup")  # pyright: ignore[reportDeprecated] —— FastAPI on_event 沿用（lifespan 迁移另议）
async def _startup_executor_death_sweeper() -> None:  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册
    """周期性清理宽限已过且仍离线的执行端任务。"""
    if redis_client_user is None:
        return
    release_file = os.environ.get("FLOPS_EXECUTOR_RECONCILE_RELEASE_FILE")
    hold = ExecutorReconciliationHold(Path(release_file) if release_file else None)

    async def _loop() -> None:
        while True:
            await asyncio.sleep(30)
            try:
                await _sweep_disconnected_executors(hold, time.monotonic())
            except Exception:
                logger.exception("executor death sweeper sweep failed")

    asyncio.create_task(_loop())


@app.on_event("startup")  # pyright: ignore[reportDeprecated] —— FastAPI on_event 沿用（lifespan 迁移另议）
async def _startup_remote_mic_death_sweeper() -> None:  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
    """跨设备语音输入掉线对账守护：手机录音页每 ~5s POST /ping 刷 hb_ts；从任务中心把 app 强杀时
    进程即死、卸载 effect 来不及跑、bye 发不出去，accepted 邀请会挂死 → 电脑端 mic chip 一直亮着。
    周期性扫描这些心跳超时（hb 标记 + hb_ts 超 _HEARTBEAT_STALE_MS）的 accepted 邀请，标记
    disconnected + SSE bye 清电脑 chip。

    手机端 AppState→background 已在绝大多数场景即时 sendBye（第一层）；本 sweeper 兜底
    「background 的 bye 请求没送达就被杀」「直接从前台强杀」的残余。只清上报过心跳的新客户端，
    老客户端（无 /ping）不动，保持旧行为不误杀。"""
    if redis_client_user is None:
        return
    log = logging.getLogger(__name__)

    async def _loop():
        SWEEP_INTERVAL = 10  # 心跳阈值 20s，10s 一扫 → 强杀到电脑熄灯最长约 20~30s
        await asyncio.sleep(30)  # 让开 startup 拥塞期
        while True:
            try:
                now_ms = int(time.time() * 1000)
                marked = await asyncio.to_thread(
                    _r_remote_mic.mark_stale_phone_sessions, redis_client_user, now_ms
                )
                for rec in marked:
                    try:
                        await _r_remote_mic.emit_disconnect_bye(rec)
                    except Exception:
                        log.exception("remote_mic death sweeper emit failed")
            except Exception:
                log.exception("remote_mic death sweeper sweep failed")
            await asyncio.sleep(SWEEP_INTERVAL)

    asyncio.create_task(_loop())


@app.on_event("shutdown")  # pyright: ignore[reportDeprecated] —— FastAPI on_event 沿用（lifespan 迁移另议）
async def _shutdown_chatv2_mark_interrupted() -> None:  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
    """SIGTERM/lifespan 关闭：

    1) **强制让所有进程内 SSE subscribe_stream 立即退出** —— 给每个 active run 的 subscribers 推 None。
       否则 worker_task 被 cancel 后 finally → run.finish() 内的 await 会再次抛 CancelledError 中断，
       subscribers 永远收不到结束信号，subscribe_stream 卡在 q.get() 不返回 → ASGI 不关流 →
       前端 reader.read() 永久 pending → reconnect loop 不触发。这是 reload 后前端"既不报错也无新输出"的根因。
    2) 把所有未完成 run 在 Redis 标记 interrupted_by_reload，下次 startup recovery sweep 接管续跑。

    不同于用户主动 cancel：不写「[用户手动打断回复]」、不动 messages，对用户透明。
    """
    log = logging.getLogger(__name__)
    # flush#2（可靠兜底）：lifespan shutdown 钩子确定会在 --reload 下执行（它写 interrupted_by_reload
    # 标记，实测必跑）。即便它在 task cancel 之后才跑也无妨——_inflight_run_keys 是模块内存、worker
    # finally 在 cancel 路径会跳过 pop，故登记仍在，能在这里 flush 进 keystash 供新进程 recovery take。
    # 密钥监护是产品层部署事实，留在这里；run 清扫（标 interrupted + store 落标 + 唤醒订阅者）
    # 已是框架机制（Runtime.shutdown，派生 runtime 共享同一 RunPool）。
    _keystash_flush_inflight("lifespan-shutdown")
    swept = 0
    try:
        swept = await runtime.shutdown()
    except Exception:
        log.exception("chatv2 shutdown: runtime.shutdown failed")
    finally:
        if swept:
            log.info("chatv2 shutdown: %d run(s) interrupted_by_reload（框架清扫）", swept)
        else:
            log.info("chatv2 shutdown: no in-flight run to interrupt")


# -------------------- 文件上传接口 --------------------
# 有界读入 + 线程池 COS，避免阻塞事件循环；并发由 Semaphore 限制（见 docs/devdoc/SERVER-CONCURRENCY.md）。
_FILE_TO_URL_MAX_BYTES: int
try:
    from config import FILE_TO_URL_MAX_BYTES as _FILE_TO_URL_MAX_BYTES  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化
    _FILE_TO_URL_MAX_BYTES = max(1024, int(_FILE_TO_URL_MAX_BYTES))  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化
except Exception:
    _FILE_TO_URL_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB，与 config / nginx 部署约定一致  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化
_FILE_TO_URL_MAX_CONCURRENT: int
try:
    from config import FILE_TO_URL_MAX_CONCURRENT as _FILE_TO_URL_MAX_CONCURRENT  # type: ignore
    _FILE_TO_URL_MAX_CONCURRENT = max(1, int(_FILE_TO_URL_MAX_CONCURRENT))  # pyright: ignore[reportConstantRedefinition, reportUnknownArgumentType] —— 模块加载期一次性初始化
except Exception:
    _FILE_TO_URL_MAX_CONCURRENT = 8  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化


# COS key 命名策略（聊天附件业务专用）；与 multipart 流式解析、Redis 进度等基础设施
# 解耦——后者已抽到 flow_upload.http，本仓库只通过策略闭包注入「Flops 聊天附件
# 应该落在 COS 哪个 key」。

def _f2u_sanitize_cos_path_segment(s: str, max_len: int = 64) -> str:
    """COS 路径单段：仅安全字符，避免 .. 与斜杠注入。"""
    t = re.sub(r"[^a-zA-Z0-9._-]+", "_", (s or "").strip())
    t = t.strip("._-")[:max_len]
    return t if t else "f"


# 文件名中的分钟戳用固定东八区，与中国标准时间一致（无夏令时），避免纯 UTC 与本地观感差一天。
_F2U_COS_FILENAME_TZ = timezone(timedelta(hours=8))


def _f2u_cos_minute_stamp_for_filename(started_ms: int) -> str:
    """上传开始时刻、东八区精确到分钟的 10 位 YYMMDDHHmm（例 2601021220），便于肉眼区分同名文件。"""
    ms = int(started_ms) if int(started_ms) > 0 else int(time.time() * 1000)
    sec = ms // 1000
    return datetime.fromtimestamp(sec, tz=_F2U_COS_FILENAME_TZ).strftime("%y%m%d%H%M")


def _f2u_compute_chat_object_key(
    *,
    upload_user_id: Optional[str],
    client_folder: str,
    progress_id: Optional[str],
    safe_name: str,
    started_ms: int,
) -> Tuple[str, str]:
    """
    返回 (folder_prefix, object_name)，chat 上传专用的 COS 命名策略。

    设计：
      - 已登录：CHAT_FILES/<user_seg>/[<client_folder>/]<8hex>_<YYMMDDHHmm>_<原文件名>
        * 用户根目录直接铺所有文件，不再为每次上传开独立子目录（每个子目录里只有一个文件没意义）
        * 8 位 hex 前缀防同名覆盖；优先取 progress_id 的 hex 前 8 位（聊天侧每次上传都有），
          无 progress_id（外部直传）则随机 token，URL 末段仍以原文件名结尾，便于人/工具识别
        * 中间一段为东八区精确到分钟的 10 位时间（与示例 2601021220 同形），进一步降低同名同 URL 观感冲突
        * client_folder 仅一层、可选，用于 agent 自己分类（比如 "screenshots"）
      - 未登录：保留旧行为，仅用 client_folder 作前缀，object_name = 原文件名（兼容外部调用）
    """
    safe = (safe_name or "file.bin").rsplit("/", 1)[-1].rsplit("\\", 1)[-1] or "file.bin"
    uid = (upload_user_id or "").strip()
    if not uid:
        return str(client_folder or "").strip(), safe

    parts = ["CHAT_FILES", _f2u_sanitize_cos_path_segment(uid, 96)]
    cf = str(client_folder or "").strip().replace("\\", "/").strip("/")
    if cf:
        last = cf.split("/")[-1].strip()
        uf = _f2u_sanitize_cos_path_segment(last, 80)
        if uf and uf != "f":
            parts.append(uf)
    folder = "/".join(parts) + "/"

    if progress_id:
        pid_tail = re.sub(r"[^a-fA-F0-9]", "", str(progress_id))[:8]
        if len(pid_tail) < 4:
            pid_tail = (pid_tail + secrets.token_hex(8))[:8]
    else:
        pid_tail = secrets.token_hex(4)
    minute = _f2u_cos_minute_stamp_for_filename(started_ms)
    return folder, f"{pid_tail}_{minute}_{safe}"


# 流式 multipart 解析、F2UStreamCtx 数据类、_ObjectKeyStrategy 类型别名
# 以及 _file_to_url_from_multipart_stream / _f2u_progress_* 状态机
# 已搬到 flow_upload.http；本仓库通过 register_upload_routes 注入聊天侧的
# object_key_strategy（_chat_object_key_strategy，定义在 register_upload_routes
# 调用处附近）使用。

def _flow_upload_resolve_bearer_user_id_strict(request: Request) -> str:
    """auth_resolver 的强制态：无 / 无效 token 抛 HTTPException。

    实现等价于原 server.py 中的 _f2u_resolve_bearer_user_id；本地 redis_client_user
    是模块级单例，没有时回退到 request.app.state.redis_user。
    """
    auth = request.headers.get("authorization") or request.headers.get("Authorization")
    if not auth or not str(auth).startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Authorization header required")
    token = str(auth)[7:].strip()
    r_user = redis_client_user if redis_client_user else getattr(request.app.state, "redis_user", None)
    if not r_user:
        raise HTTPException(status_code=503, detail="Redis unavailable")
    uid = get_user_id_from_token(token, cast(Redis, r_user))  # user_system 按 redis.Redis 标注；运行时即 user_system 建的同一连接
    if not uid:
        raise HTTPException(status_code=403, detail="Invalid access token")
    return str(uid)


def _flow_upload_resolve_bearer_user_id_optional(request: Request) -> Optional[str]:
    """auth_resolver 的软态：无 token / 任何异常都返回 None。

    仅在「无 progress_id」的兼容上传分支由 flow_upload.http 调用，决定是否能拿到
    user_id 给业务策略（CHAT_FILES/<user>/...）；不影响主鉴权。
    """
    try:
        return _flow_upload_resolve_bearer_user_id_strict(request)
    except Exception:
        return None


def _chat_object_key_strategy(view: "ObjectKeyContext") -> Tuple[str, str]:
    """聊天附件 COS key 策略（业务私货，不属于 flow_upload）。

    复用历史的 _f2u_compute_chat_object_key：CHAT_FILES/<user>/<8hex>_<YYMMDDHHmm>_<原文件名>。
    flow_upload.http.ObjectKeyContext 用 form_fields 通用容器替代了原 F2UStreamCtx
    的 client_folder / conversation_id 字段；这里从 form_fields 取出，调用方透明。
    """
    return _f2u_compute_chat_object_key(
        upload_user_id=getattr(view, "user_id", None),
        client_folder=str(view.form_fields.get("folder", "")),
        progress_id=getattr(view, "progress_id", None),
        safe_name=view.safe_name,
        started_ms=view.started_ms,
    )


# 注册 /api/file_to_url（POST 流式上传）+ /api/file_to_url/progress（SSE 双通道）
from infra.upload_metadata import save_upload_metadata

# Redis 命名空间前缀保持原值，兼容旧数据；extra_form_fields 声明 conversation_id
# 让 flow_upload 解析并塞进 form_fields，由策略闭包按需读取。
# redis_for_progress 用 lambda 而非直接传实例：redis_client_user 在 @app.on_event("startup")
# 才被赋值，模块加载时是 None；ProgressStore 支持接 callable 在每次请求时迟绑定。
register_upload_routes(
    app,
    redis_for_progress=lambda: redis_client_user,
    auth_resolver=_flow_upload_resolve_bearer_user_id_strict,
    auth_resolver_optional=_flow_upload_resolve_bearer_user_id_optional,
    object_key_strategy=_chat_object_key_strategy,
    max_bytes=_FILE_TO_URL_MAX_BYTES,
    max_concurrent=_FILE_TO_URL_MAX_CONCURRENT,
    route_prefix="/api/file_to_url",
    on_uploaded=save_upload_metadata,
    redis_state_prefix="flops:f2u_prog:",
    redis_owner_prefix="flops:f2u_prog_owner:",
    extra_form_fields=["conversation_id"],
)


# ── Cocoder 非文本文件预览上传（独立桶，与聊天附件分家）──────────────────────────
# 为什么不复用 /api/file_to_url：那条路落 CHAT_FILES/（聊天附件层级，且全线没有任何清理逻辑，
# 对象永久保留）。人类在 Cocoder 里点开一张图只是「浏览」，产物不该混进附件体系、更不该永久堆积。
# 这里换桶 + 换顶层前缀 + 换 Redis 进度命名空间，上传管线（流式 multipart / SSE 双通道进度 /
# 并发闸 / 断连取消）完全复用 flow_upload。桶侧配了 7 天生命周期规则，过期对象自动清理。
COCODER_PREVIEW_COS_BUCKET = "flops-cocoder-preview-1302933783"
COCODER_PREVIEW_COS_PREFIX = "COCODER_PREVIEW"


def _cocoder_preview_object_key_strategy(view: "ObjectKeyContext") -> Tuple[str, str]:
    """Cocoder 预览 COS key 策略：COCODER_PREVIEW/<user>/[<folder>/]<8hex>_<YYMMDDHHmm>_<原文件名>。

    形状刻意与聊天附件同构（同一套防同名覆盖的 8hex + 分钟戳），只换顶层前缀——
    排查问题时两边 key 长得一样，只看第一段就知道是哪条通道。
    未登录不落本前缀：这条路由的 auth_resolver 是 strict 的，理论上到不了这个分支，兜底保持通用行为。
    """
    uid = str(getattr(view, "user_id", "") or "").strip()
    safe = (view.safe_name or "file.bin").rsplit("/", 1)[-1].rsplit("\\", 1)[-1] or "file.bin"
    if not uid:
        return str(view.form_fields.get("folder", "") or "").strip(), safe

    parts = [COCODER_PREVIEW_COS_PREFIX, _f2u_sanitize_cos_path_segment(uid, 96)]
    cf = str(view.form_fields.get("folder", "") or "").strip().replace("\\", "/").strip("/")
    if cf:
        uf = _f2u_sanitize_cos_path_segment(cf.split("/")[-1].strip(), 80)
        if uf and uf != "f":
            parts.append(uf)
    folder = "/".join(parts) + "/"

    pid = getattr(view, "progress_id", None)
    if pid:
        pid_tail = re.sub(r"[^a-fA-F0-9]", "", str(pid))[:8]
        if len(pid_tail) < 4:
            pid_tail = (pid_tail + secrets.token_hex(8))[:8]
    else:
        pid_tail = secrets.token_hex(4)
    return folder, f"{pid_tail}_{_f2u_cos_minute_stamp_for_filename(view.started_ms)}_{safe}"


register_upload_routes(
    app,
    redis_for_progress=lambda: redis_client_user,
    auth_resolver=_flow_upload_resolve_bearer_user_id_strict,
    auth_resolver_optional=_flow_upload_resolve_bearer_user_id_optional,
    object_key_strategy=_cocoder_preview_object_key_strategy,
    bucket=COCODER_PREVIEW_COS_BUCKET,
    max_bytes=_FILE_TO_URL_MAX_BYTES,
    max_concurrent=_FILE_TO_URL_MAX_CONCURRENT,
    route_prefix="/api/cocoder_preview_upload",
    # 独立 Redis 命名空间：与聊天上传的进度状态互不串台（progress_id 是各自生成的 uuid）。
    redis_state_prefix="flops:cocoder_prev_prog:",
    redis_owner_prefix="flops:cocoder_prev_prog_owner:",
    extra_form_fields=["conversation_id"],
)

# 用户系统 API 已由 user_system 模块提供
# 创建 get_current_user_id 依赖注入
get_current_user_id = create_get_current_user_id_dependency(app)

from agent.tools.flowdrive.proxy_routes import register_flowdrive_proxy_routes

register_flowdrive_proxy_routes(app, get_current_user_id)

# flow_upload 子模块未标注类型；发版路由按 Callable[..., str] 收，这里给一个带类型的同一对象引用
_file_to_url_fn = cast(Callable[..., str], file_to_url)

# 桌面端自动更新：路由与逻辑在 releasing_system.desktop 模块
from subsystems.releasing_system.desktop import register_desktop_update_routes
register_desktop_update_routes(app, get_current_user_id, _file_to_url_fn)

# Android 应用自动更新：独立集合与 API，见 releasing_system.android 模块
from subsystems.releasing_system.android import register_android_update_routes
register_android_update_routes(app, get_current_user_id, _file_to_url_fn)

from subsystems.releasing_system.cli import register_cli_release_routes
register_cli_release_routes(app, get_current_user_id, _file_to_url_fn)

from subsystems.releasing_system.resource_node_app import register_resource_node_release_routes
register_resource_node_release_routes(app, get_current_user_id, _file_to_url_fn)

from subsystems.releasing_system.resource_node_cli import register_resource_node_cli_release_routes
register_resource_node_cli_release_routes(app, get_current_user_id, _file_to_url_fn)

from subsystems.releasing_system.catalog import register_release_catalog_routes

register_release_catalog_routes(app)

# 关于面板聚合：desktop/cli/core 已发布版本与 changelog（与管理员后台同源、只读、只 published）
from subsystems.releasing_system.about import register_about_components_routes

register_about_components_routes(app)

# APNs 推送（iOS）：登记 device token + 调试下发 + 业务侧 push_event
from subsystems.push_system.apns import register_push_apns_routes

register_push_apns_routes(app, get_current_user_id)  # pyright: ignore[reportArgumentType] —— 仅作 Depends 注入用，同步依赖即可；需在 common/push_apns.py 侧放宽为 Callable[..., Any]


# 已迁 common.push_apns.spawn_push / conversation_system.flops_runner._short_tool_label；保留旧名。


@app.get("/api/executor/compatibility")
async def api_executor_compatibility():
    """公开：当前服务器要求的最低执行器（Core）版本，供客户端展示或自检。"""
    from subsystems.releasing_system.executor_compat import MIN_SUPPORTED_CORE_VERSION

    return {"min_supported_core_version": MIN_SUPPORTED_CORE_VERSION}


# -------------------- 工具测试 API（Web 工具测试页） --------------------

@app.get("/api/tools/catalog")
async def get_tools_catalog(user_id: str = Depends(get_current_user_id)):
    """获取工具包目录（树状列表用），含 /tools 根包（memory_recall / ask_user_question
    等根级工具住这），含各工具名与描述。"""
    catalog = get_tool_catalog_json(include_root=True, include_parameters=False)
    return catalog


# 支持在「工具测试」页直接调用的工具（其余显示「暂不支持测试」）
TOOLS_TESTABLE = frozenset({
    "subagent_list_models",
    "search_engine", "fetch_url_rendered", "fetch_url",
    "get_current_time", "get_weather", "get_lunar_calendar", "get_moon_phase",
    "local_list_files", "local_read_file", "local_stat_file", "local_write_file", "local_edit_file", "local_exec_command", "local_file_to_attachment_url", "local_url_to_workspace_file", "local_detect_run_summary", "install_skill_on_executor", "invoke_skill_on_executor", "list_workspace_skills_on_executor", "local_cursor_agent", "local_cursor_agent_list_sessions", "local_claude_agent", "local_claude_agent_list_sessions",
    "invoke_skill", "list_global_skills", "install_global_skill", "transfer_skill_to_global",
    "doc_get_tree",
    "doc_delete",
    "doc_move",
    "doc_update_meta",
    "doc_read",
    "doc_write_as_md",
    "doc_edit_as_md",
    "doc_patch_as_md",
    "doc_paper_get_sections",
    "doc_paper_read",
    "doc_paper_bake_html",
    "doc_paper_import_from_pdf_url",
    "doc_paper_import_from_arxiv",
    "doc_create_subdoc",
    "doc_manage_subdoc",
    "doc_paper_create_note_subdoc",
    "doc_paper_create_exp_subdoc",
    "get_tasks", "list_flowtask_projects", "show_task_tree_in_project",
    "memory_recall",
})

# 工具测试页经 WS 执行的 local_* / skill 任务登记到此虚拟会话，便于 /api/tools/test/cancel 下发 cancel_tool（与对话内 cancel 同一套执行端中断）。
FLOPS_TOOL_TEST_INFLIGHT_CONVERSATION_ID = "tool-test-inflight"


# ── 直连执行端通道的共用门禁 ────────────────────────────────────────────────────
# 聊天路径是 staging → execute_tool → _execute_via_executor，敏感扫描 + 用户确认是完整的一套。
# 下面三条端点**不走 runner**，直接调 _send_run_tool_and_wait_stream，因此历史上零门禁：
#   POST /api/tools/test         （工具测试页）
#   POST /api/tools/test/stream  （工具测试页·流式）
#   POST /api/cocoder/exec_command（Cocoder 文件树）
# 它们只凭 access_token 就能把任意 local_exec_command 原样下发。共用 helper 补齐两道：

def _strip_caller_internal_tool_args(
    arguments: Dict[str, Any], *, context: str, user_id: str
) -> Dict[str, Any]:
    """直连端点的入口剥离：调用方自带的 ``__`` 前缀内部参数键一律不要。

    剥离本身见 ``agent.tools.internal_args``（与 flops_runner 的聊天路径共用同一份实现 —
    「什么算内部键」是安全不变量，两处各写一遍迟早漂移）。
    ``__double_check_approved`` 这类标志只该由服务端在用户批准后注入（见
    flops_runner._reexec_with_approval / interrupt_helpers 的 sensitive_review 续起）；
    调用方能自带就等于自批准，所有 gate 一起失效。命中时记审计日志，只记 key 名。
    """
    cleaned, internal = strip_internal_tool_args(arguments)
    if not internal:
        return arguments
    logger.warning(
        "security: stripped caller-supplied internal tool args context=%s user_id=%s keys=%s",
        context, user_id, internal,
    )
    return cleaned


def _requested_executor_workspace_root(user_id: str, requested_device: str, *, context: str) -> str:
    """请求里给的执行端选择符（device_id 或 device_name）→ 该端上报的工作区根目录。

    只服务 tmp/ 豁免判定；解析不出来（没注册 / 歧义）就返回空串 —— 空串会让
    ``_should_skip_local_exec_sensitive_scan`` 走「不豁免」分支，fail-closed。
    """
    if not redis_client_user or not requested_device:
        return ""
    try:
        resolved = _resolve_executor_id(user_id, requested_device)
    except Exception as _e:
        # 别静默吞：这里出异常 → 拿不到 workspace_root → tmp/ 豁免失效 → 合法命令会
        # 被多余的 409 拦下。这正是要能在日志里看见的「安全门在误报」信号。
        # 只记异常类型，不记 exception 正文（可能带上设备选择符等外部串）。
        logger.warning(
            "security: executor selector lookup failed (tmp exemption unavailable) "
            "context=%s user_id=%s err=%s",
            context, user_id, type(_e).__name__,
        )
        return ""
    if not resolved.get("ok"):
        return ""
    executor_data: Dict[str, Any] = resolved.get("executor") or {}
    return str(executor_data.get("workspace_root") or "").strip()


def _exec_command_log_fingerprint(command: str) -> str:
    """审计日志里代替命令正文的**结构性**摘要 —— 只给长度，不给任何命令内容。

    shell 命令常内嵌凭证（``curl -H "Authorization: Bearer …"``、``mysql --password=…``、
    ``AWS_SECRET_ACCESS_KEY=…``）。仓库里现成的
    ``agent.tools.github.redact.redact_secrets`` **挡不住这些**：它只认 GitHub token
    家族（``ghp_`` / ``github_pat_`` / …），实测对上面几种一律原样放行 —— 拿它包一层
    只是"看起来脱敏了"的安心符，反而会让人以为命令正文可以照记。与其赌正则覆盖全，
    不如正文根本不进日志：要复现就用 context / user_id / device / 时间点去对会话记录
    （409 的响应体里也已把命令原文回给发起方本人，那不是泄漏）。
    """
    return f"command_len={len(command)}"


def _gate_direct_local_exec_command(
    *, user_id: str, arguments: Dict[str, Any], context: str
) -> None:
    """直连通道的 local_exec_command 敏感扫描门禁（非 local_exec_command 直接返回）。

    命中敏感规则、且不在工作区 tmp/ 豁免内、调用方又没显式 ``acknowledge_risk``
    → 抛 409，body 带命中的规则与确认方式。

    为什么用 ack 标志而不是聊天路径那套完整确认流：这两个端点用的是虚拟会话
    ``tool-test-inflight``，Redis 里没有会话记录，异步确认卡（review 记录 + 挂起续起）
    依赖真实会话上下文，改造面远大于收益。这两个端点的定位本就是「用户自己在页面上点」，
    ack 把「脚本化无感执行」抬高成「调用方必须显式确认风险」，与定位相称。
    """
    command = str(arguments.get("command") or "").strip()
    if not command:
        return
    cwd = str(arguments.get("cwd") or "").strip()
    if _should_skip_local_exec_sensitive_scan(
        cwd,
        command,
        _requested_executor_workspace_root(
            user_id, str(arguments.get("device_id") or ""), context=context
        ) or None,
    ):
        return
    matched = _scan_sensitive_local_exec_command(command)
    if not matched:
        return
    _rules = [str(m.get("id")) for m in matched]
    if arguments.get("acknowledge_risk") is True:
        logger.warning(
            "security: direct-endpoint local_exec_command acknowledged context=%s user_id=%s "
            "device=%s rules=%s %s",
            context, user_id, str(arguments.get("device_id") or ""), _rules,
            _exec_command_log_fingerprint(command),
        )
        return
    raise HTTPException(
        status_code=409,
        detail={
            "error": "sensitive_command_requires_acknowledgement",
            "reason": (
                "命令命中敏感规则，直连执行端通道不会静默下发；"
                "确认风险后带上 acknowledge_risk 重试。"
            ),
            "command": command,
            "cwd": cwd,
            "matched_rules": matched,
            "hint": '确认过风险就在 arguments 里加 "acknowledge_risk": true 重新发起。',
        },
    )


def _sanitize_direct_exec_arguments(
    arguments: Dict[str, Any], *, tool_name: str, context: str, user_id: str
) -> Dict[str, Any]:
    """直连端点共用的「剥键 + 门禁」两步，返回清洗后的 arguments。

    只服务**会拦**的两个端点（工具测试页两条）。Cocoder 因为正常流量必被规则表误伤、
    不能拦，它直接调 ``_audit_direct_local_exec_command`` 留痕（见那边的 docstring）。
    """
    arguments = _strip_caller_internal_tool_args(arguments, context=context, user_id=user_id)
    if tool_name == "local_exec_command":
        _gate_direct_local_exec_command(user_id=user_id, arguments=arguments, context=context)
    return arguments


def _audit_direct_local_exec_command(
    *, user_id: str, arguments: Dict[str, Any], context: str
) -> None:
    """不拦截的直连通道（Cocoder）也要留痕：谁、在哪台机器、命中哪几条规则、命令多长。

    不拦截的原因见 cocoder_exec_command 的 docstring：该端点的正常流量（gitBatch 的
    ``rm -rf <tmp>`` 清理、文件树拖拽的 ``mv``）必然命中规则表，硬拦会打断正常功能。
    """
    command = str(arguments.get("command") or "").strip()
    if not command:
        return
    matched = _scan_sensitive_local_exec_command(command)
    logger.warning(
        "security: direct-endpoint local_exec_command (no gate) context=%s user_id=%s "
        "device=%s rules=%s %s",
        context, user_id, str(arguments.get("device_id") or ""),
        [str(m.get("id")) for m in matched], _exec_command_log_fingerprint(command),
    )


def _tool_test_setup_kagent_from_header(http_request: Request):
    """读 X-Flops-K-Agent-Wire header → 解出 K_agent → set_active_kagent。
    返回 contextvar token（None = header 没传）；caller 在 finally 里 clear。
    形态跟 routers/agentf.py:_request_kagent_context 一致。"""
    wire_b64 = (http_request.headers.get("X-Flops-K-Agent-Wire", "") or "").strip()
    if not wire_b64:
        return None
    try:
        from agent.crypto_system.crypto_context import set_active_kagent
        kagent_bytes = decrypt_with_transport_priv(TRANSPORT_KEY, base64.b64decode(wire_b64))
        if len(kagent_bytes) != 32:
            raise ValueError(f"K_agent must be 32 bytes (got {len(kagent_bytes)})")
        return set_active_kagent(kagent_bytes)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"X-Flops-K-Agent-Wire decrypt failed: {e}")


def _tool_test_clear_kagent(token: Any) -> None:
    if token is None:
        return
    try:
        from agent.crypto_system.crypto_context import clear_active_kagent
        clear_active_kagent(token)
    except Exception:
        pass


@app.post("/api/tools/test")
async def test_tool(
    body: Dict[str, Any],
    http_request: Request,
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """
    执行单个工具调用（仅用于 Web 工具测试页）。
    body: { "domain_path": "/tools/web_search", "tool_name": "search_engine",
            "arguments": {...}, "bound_agent_id"?: str }
    仅允许 TOOLS_TESTABLE 中的工具。
    可选 header: X-Flops-K-Agent-Wire（加密 agent 测试 memory_recall 时需要）。
    """
    domain_path = (body.get("domain_path") or "").strip()
    tool_name = (body.get("tool_name") or "").strip()
    if tool_name in ("read_pages", "read_page_subagent"):
        tool_name = "fetch_url_rendered"
        if isinstance(body.get("arguments"), dict) and "summarize" not in body["arguments"]:
            body["arguments"]["summarize"] = True
    elif tool_name in ("fetch_pages_plain_text", "read_page_raw"):
        tool_name = "fetch_url_rendered"
    arguments = cast(Optional[Dict[str, Any]], body.get("arguments"))
    if not isinstance(arguments, dict):
        arguments = {}
    # 把 body.bound_agent_id 透传给 execute_tool 的 memory_recall 分支
    _test_aid = (body.get("bound_agent_id") or "").strip()
    if _test_aid:
        arguments = {**arguments, "_test_bound_agent_id": _test_aid}

    if not domain_path or not tool_name:
        raise HTTPException(status_code=400, detail="domain_path and tool_name are required")
    if tool_name not in TOOLS_TESTABLE:
        raise HTTPException(status_code=400, detail=f"Tool {tool_name} is not testable via this API")

    # 本端点不走 runner，缺 staging 那层剥离与敏感扫描 —— 在这里补上（见 helper 处说明）。
    arguments = _sanitize_direct_exec_arguments(
        arguments, tool_name=tool_name, context="tools/test", user_id=user_id
    )

    # 注：K_agent contextvar 在 FastAPI 每个请求独立 task 里活；task 结束自然消散，
    # 这里多分支早 return 没显式 clear。stream 端点有统一的 event_stream 入口走 try/finally。
    _tool_test_setup_kagent_from_header(http_request)

    if tool_name == "subagent_list_models":
        kind = str(arguments.get("agent_type") or "")
        device = None
        if kind not in ("flops", "grok"):
            resolved = _resolve_executor_id(user_id, str(arguments.get("device_id") or ""))
            if not resolved.get("ok"):
                raise HTTPException(status_code=400, detail="Select a registered executor device_id")
            device = str(resolved.get("device_id") or "")
        return await _discover_subagent_models_on_device(
            user_id, FLOPS_TOOL_TEST_INFLIGHT_CONVERSATION_ID, kind, device,
            arguments.get("cwd"), bool(arguments.get("refresh")),
        )

    # local_* 与 install/invoke skill 走 WebSocket 下发 run_tool，与对话/流式测试一致
    if tool_name.startswith("local_") or tool_name in ("install_skill_on_executor", "invoke_skill_on_executor"):
        requested_executor_id = (arguments.get("device_id") or "").strip()
        if not requested_executor_id:
            raise HTTPException(status_code=400, detail="local tool test requires device_id in arguments")
        resolved = _resolve_executor_id(user_id, requested_executor_id)
        if not resolved.get("ok"):
            if resolved.get("reason") == "ambiguous":
                raise HTTPException(
                    status_code=400,
                    detail=f"Executor selector '{requested_executor_id}' is ambiguous. Candidates: {resolved.get('candidates') or []}",
                )
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Executor '{requested_executor_id}' is not registered. "
                    f"Available ids: {resolved.get('available_device_ids') or []}, "
                    f"names: {resolved.get('available_device_names') or []}"
                ),
            )
        active_device_id = str(resolved.get("device_id") or "").strip()
        executor_key = _executor_record_key(user_id, active_device_id)
        if not redis_client_user or not redis_client_user.exists(executor_key):
            raise HTTPException(status_code=400, detail=f"Executor {_executor_offline_display(user_id, active_device_id)} is offline")
        try:
            executor_data: Dict[str, Any] = json.loads(redis_client_user.get(executor_key))
        except Exception:
            executor_data = {}
        executor_state = _executor_online_state(executor_data)
        if not executor_state.get("online"):
            raise HTTPException(status_code=400, detail=f"Executor {_executor_offline_display(user_id, active_device_id)} is offline")
        required_caps = _subagent_required_caps(tool_name, arguments)
        executor_caps: List[Any] = cast(List[Any], executor_data.get("capabilities")) if isinstance(executor_data, dict) else []  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
        if not isinstance(executor_caps, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 list
            executor_caps = []
        missing = [c for c in required_caps if c not in executor_caps]
        if missing:
            raise HTTPException(
                status_code=400,
                detail=f"Executor {active_device_id} missing capabilities: {missing}",
            )
        task_id = uuid.uuid4().hex
        if tool_name == "install_skill_on_executor":
            prep = await _flops_prepare_local_install_skill(user_id=user_id, arguments=arguments)
            if not prep.get("success"):
                raise HTTPException(
                    status_code=502,
                    detail=_skill_install_prep_error_detail(prep.get("error") or "Skill install preparation failed"),
                )
            inner_args = cast(Optional[Dict[str, Any]], prep.get("inner_arguments"))
            if not isinstance(inner_args, dict):
                raise HTTPException(status_code=500, detail="Internal error: missing inner_arguments for skill install")
            timeout_seconds = _tool_wait_timeout_seconds("_flops_install_skill_extract", inner_args)
            result = await _send_run_tool_and_wait_stream(
                user_id=user_id,
                device_id=active_device_id,
                task_id=task_id,
                tool_name="_flops_install_skill_extract",
                arguments=inner_args,
                stream_sink=None,
                timeout_seconds=timeout_seconds,
                conversation_id=FLOPS_TOOL_TEST_INFLIGHT_CONVERSATION_ID,
            )
        elif tool_name == "invoke_skill_on_executor":
            slug_t = _normalize_clawhub_skill_slug(_coalesce_skill_slug_argument(arguments))
            if not slug_t:
                raise HTTPException(status_code=400, detail="Invalid or missing skill_slug")
            inner_t: Dict[str, Any] = {"skill_slug": slug_t}
            srp_t = arguments.get("skills_relative_path")
            if srp_t is not None and str(srp_t).strip():
                inner_t["skills_relative_path"] = str(srp_t).strip()
            timeout_seconds = _tool_wait_timeout_seconds("_flops_invoke_skill_prepare", inner_t)
            result = await _send_run_tool_and_wait_stream(
                user_id=user_id,
                device_id=active_device_id,
                task_id=task_id,
                tool_name="_flops_invoke_skill_prepare",
                arguments=inner_t,
                stream_sink=None,
                timeout_seconds=timeout_seconds,
                conversation_id=FLOPS_TOOL_TEST_INFLIGHT_CONVERSATION_ID,
            )
        else:
            timeout_seconds = _tool_wait_timeout_seconds(tool_name, arguments)
            result = await _send_run_tool_and_wait_stream(
                user_id=user_id,
                device_id=active_device_id,
                task_id=task_id,
                tool_name=tool_name,
                arguments=arguments,
                stream_sink=None,
                timeout_seconds=timeout_seconds,
                conversation_id=FLOPS_TOOL_TEST_INFLIGHT_CONVERSATION_ID,
            )
        if tool_name == "install_skill_on_executor":
            ex_err = _skill_install_executor_raw_error(result)
            if ex_err:
                _raise_skill_install_executor_http(ex_err)
        if not result.get("success", True) and "error" in result:
            return {"success": False, "error": result["error"]}
        return result if isinstance(result, dict) else {"success": True}  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御

    if tool_name == "list_workspace_skills_on_executor":
        if domain_path != "/tools/skills":
            raise HTTPException(status_code=400, detail="list_workspace_skills_on_executor requires domain_path=/tools/skills")
        return _list_workspace_skills_payload(user_id, {}, arguments)

    if tool_name in (
        "doc_get_tree",
        "doc_create_from_md",
        "doc_create_folder",
        "doc_delete",
        "doc_move",
        "doc_update_meta",
        "doc_read",
        "doc_write_as_md",
        "doc_edit_as_md",
        "doc_patch_as_md",
        "doc_paper_get_sections",
        "doc_paper_read",
        "doc_paper_bake_html",
        "doc_paper_import_from_pdf_url",
        "doc_create_subdoc",
        "doc_manage_subdoc",
        "doc_paper_create_note_subdoc",
        "doc_paper_create_exp_subdoc",
    ):
        if domain_path != "/tools/flowdoc":
            raise HTTPException(
                status_code=400,
                detail="FlowDoc tools require domain_path=/tools/flowdoc",
            )
        _tc_fd = SimpleNamespace(
            function=SimpleNamespace(
                name=tool_name,
                arguments=json.dumps(arguments, ensure_ascii=False),
            )
        )
        _flops_auth_fd = (http_request.headers.get("Authorization") or "").strip() or None
        return cast(
            Dict[str, Any],
            await execute_tool(
                _tc_fd,
                tool_domains=[domain_path],
                user_id=user_id,
                conversation_id="tool-test",
                client_ip=None,
                stream_sink=None,
                flops_authorization=_flops_auth_fd,
            ),
        )

    if tool_name in ("get_tasks", "list_flowtask_projects", "show_task_tree_in_project"):
        if domain_path != "/tools/planning":
            raise HTTPException(
                status_code=400,
                detail="Planning tools require domain_path=/tools/planning",
            )
        _tc = SimpleNamespace(
            function=SimpleNamespace(
                name=tool_name,
                arguments=json.dumps(arguments, ensure_ascii=False),
            )
        )
        _flops_auth_tt = (http_request.headers.get("Authorization") or "").strip() or None
        return cast(
            Dict[str, Any],
            await execute_tool(
                _tc,
                tool_domains=[domain_path],
                user_id=user_id,
                conversation_id="tool-test",
                client_ip=None,
                stream_sink=None,
                flops_authorization=_flops_auth_tt,
            ),
        )

    handler = get_tool_handler(domain_path, tool_name)
    if not handler:
        raise HTTPException(status_code=404, detail=f"Tool {tool_name} not found in {domain_path}")

    try:
        if tool_name == "search_engine":
            _web_model = auxiliary_task_model_id(get_user_selected_model(user_id) or "", "web_read")
            args = dict(arguments)
            if "queries" not in args and "query" in args:
                q = args.pop("query", None)
                if q is not None:
                    args["queries"] = [q] if isinstance(q, str) else (q if isinstance(q, list) else [str(q)])
            result = await handler(
                **{
                    **args,
                    "api_key": None,
                    "model": _web_model,
                    "litellm_api_base": None,
                    "summarizer_model_id": _web_model,
                },
            )
        elif tool_name == "fetch_url_rendered":
            _web_model = auxiliary_task_model_id(get_user_selected_model(user_id) or "", "web_read")
            args = dict(arguments)
            if "items" not in args and "url" in args:
                u = args.pop("url", None)
                t = args.pop("title", None)
                if u is not None:
                    args["items"] = [{"url": str(u), **({"title": t} if t is not None else {})}]
            mtc = args.get("max_text_chars")
            if mtc is not None:
                try:
                    args["max_text_chars"] = int(mtc)
                except (TypeError, ValueError):
                    args.pop("max_text_chars", None)
            for _k in ("head_keep_chars", "tail_keep_chars", "max_full_chars"):
                _v = args.get(_k)
                if _v is not None:
                    try:
                        args[_k] = int(_v)
                    except (TypeError, ValueError):
                        args.pop(_k, None)
            _auth_hdr_test = (http_request.headers.get("Authorization") or "").strip() or None
            _fb, _auth = _get_flowdoc_config(
                user_id, "tool-test", flops_authorization=_auth_hdr_test
            )
            args["_flowdoc_base_url"] = _fb
            args["_flowdoc_auth_header"] = _auth
            result = await handler(
                **{
                    **args,
                    "api_key": None,
                    "model": _web_model,
                    "litellm_api_base": None,
                    "summarizer_model_id": _web_model,
                },
            )
        elif tool_name == "fetch_url":
            args = dict(arguments)
            args.pop("_user_id", None)
            result = await handler(_user_id=user_id, **args)
        else:
            result = await handler(**arguments)
        return result
    except Exception as e:
        logger.exception("tools/test %s.%s failed", domain_path, tool_name)
        raise HTTPException(status_code=500, detail=str(e))


def _cocoder_require_online_executor(user_id: str, requested_executor_id: str, tool_name: str) -> str:
    """
    /api/cocoder/* 专用 API 的公共前置：解析执行端别名 → 在线校验 → 能力校验。
    语义与 /api/tools/test 的 local_* 分支一致；通过则返回规范化 device_id，否则 raise 400。
    """
    if not requested_executor_id:
        raise HTTPException(status_code=400, detail="device_id is required")
    resolved = _resolve_executor_id(user_id, requested_executor_id)
    if not resolved.get("ok"):
        if resolved.get("reason") == "ambiguous":
            raise HTTPException(
                status_code=400,
                detail=f"Executor selector '{requested_executor_id}' is ambiguous. Candidates: {resolved.get('candidates') or []}",
            )
        raise HTTPException(
            status_code=400,
            detail=(
                f"Executor '{requested_executor_id}' is not registered. "
                f"Available ids: {resolved.get('available_device_ids') or []}, "
                f"names: {resolved.get('available_device_names') or []}"
            ),
        )
    active_device_id = str(resolved.get("device_id") or "").strip()
    _shared_br = _shared_browser_refusal(user_id, active_device_id, tool_name)
    if _shared_br:
        raise HTTPException(status_code=403, detail=_shared_br)
    executor_key = _executor_record_key(user_id, active_device_id)
    if not redis_client_user or not redis_client_user.exists(executor_key):
        raise HTTPException(status_code=400, detail=f"Executor {_executor_offline_display(user_id, active_device_id)} is offline")
    try:
        executor_data: Dict[str, Any] = json.loads(redis_client_user.get(executor_key))
    except Exception:
        executor_data = {}
    if not _executor_online_state(executor_data).get("online"):
        raise HTTPException(status_code=400, detail=f"Executor {_executor_offline_display(user_id, active_device_id)} is offline")
    required_caps = _subagent_required_caps(tool_name, {})
    executor_caps: List[Any] = cast(List[Any], executor_data.get("capabilities")) if isinstance(executor_data, dict) else []  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
    if not isinstance(executor_caps, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 list
        executor_caps = []
    missing = [c for c in required_caps if c not in executor_caps]
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"Executor {active_device_id} missing capabilities: {missing}",
        )
    return active_device_id


async def _cocoder_run_local_tool(
    user_id: str,
    device_id: str,
    tool_name: str,
    arguments: Dict[str, Any],
    task_id: Optional[str] = None,
    cancel_on_disconnect: Optional[Request] = None,
) -> Dict[str, Any]:
    """
    在执行端上跑一个 local_* 工具，把结果规范化为 {"ok": True, **result} | {"ok": False, "error"}。
    工具级失败（含执行端 "Unknown local tool"）不 raise —— 以 200 + ok:false 返回，
    前端靠 error 文案区分「工具未部署」vs「真实错误」（cocoderProbeStat 依赖这一点）。

    cancel_on_disconnect：前端 fetch abort → ASGI disconnect，检测到即向执行端下发
    cancel_tool，让 tree_grep 等支持 stop_event 的工具立即收束——被 abort 的僵尸搜索
    线程跑满 10s 抢 GIL 会把后续搜索也拖过超时。
    """
    task_id = task_id or uuid.uuid4().hex
    try:
        timeout_seconds = _tool_wait_timeout_seconds(tool_name, arguments)
        wait_task = asyncio.ensure_future(
            _send_run_tool_and_wait_stream(
                user_id=user_id,
                device_id=device_id,
                task_id=task_id,
                tool_name=tool_name,
                arguments=arguments,
                stream_sink=None,
                timeout_seconds=timeout_seconds,
                conversation_id=FLOPS_TOOL_TEST_INFLIGHT_CONVERSATION_ID,
            )
        )
        if cancel_on_disconnect is None:
            result = await wait_task
        else:

            async def _watch_disconnect() -> None:
                while not await cancel_on_disconnect.is_disconnected():
                    await asyncio.sleep(0.3)

            watcher = asyncio.ensure_future(_watch_disconnect())
            try:
                done, _pending = await asyncio.wait(
                    {wait_task, watcher}, return_when=asyncio.FIRST_COMPLETED
                )
            except asyncio.CancelledError:
                wait_task.cancel()  # handler 被 cancel 时别把 wait_task 留成孤儿挂到 timeout
                raise
            finally:
                watcher.cancel()
            if wait_task not in done:
                wait_task.cancel()
                await _executor_ws_send_cancel_tool(user_id, device_id, task_id)
                try:
                    await wait_task
                except asyncio.CancelledError:
                    pass
                return {"ok": False, "error": "client disconnected"}
            result = wait_task.result()
    except Exception as e:  # noqa: BLE001
        logger.exception("cocoder %s failed", tool_name)
        return {"ok": False, "error": str(e)}
    if not isinstance(result, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御
        return {"ok": False, "error": "invalid executor result"}
    if result.get("success") is False or result.get("ok") is False:
        # 失败也要把执行端给的其余字段原样带上（reason/partial/failed_at 这类稳定分类码），
        # 只回一句 error 的话前端就只能拿文案做字符串匹配 —— 磁盘透镜删除失败的分类提示
        # （权限不足 / 被占用 / 正在删除中 / 目录删了一半…）正是靠 reason 分的。
        fail: Dict[str, Any] = {k: v for k, v in result.items() if k not in ("ok", "success", "error")}
        fail["ok"] = False
        fail["error"] = str(result.get("error") or f"{tool_name} failed")
        return fail
    out: Dict[str, Any] = {k: v for k, v in result.items() if k not in ("ok", "success")}
    out["ok"] = True
    return out


@app.post("/api/cocoder/list_dirs")
async def cocoder_list_dirs(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """
    批量列举执行端上的多个目录（Cocoder 文件树嵌套展开专用）。
    body: { "device_id": str, "paths": [str, ...] }
    对每个 path 在同一执行端上并发跑 local_list_files(max_depth:0)，一次 HTTP 往返拿回全部结果，
    避免前端逐目录发请求造成的并发竞态 / 超时（每个目录一个请求 → 折叠再展开才恢复）。
    返回: { "ok": True, "results": { <path>: {"ok": True, "base_path", "entries"} | {"ok": False, "error"} } }
    """
    requested_executor_id = str(body.get("device_id") or "").strip()
    raw_paths = body.get("paths")
    if not isinstance(raw_paths, list):
        raise HTTPException(status_code=400, detail="paths must be a list")
    # 去重保序：同一目录只列一次；空串丢弃。
    paths: List[str] = []
    _seen_paths: Set[str] = set()
    for p in cast(List[Any], raw_paths):
        s = str(p or "")
        if s in _seen_paths:
            continue
        _seen_paths.add(s)
        paths.append(s)
    if not requested_executor_id:
        raise HTTPException(status_code=400, detail="device_id is required")
    if not paths:
        return {"ok": True, "results": {}}

    active_device_id = _cocoder_require_online_executor(user_id, requested_executor_id, "local_list_files")

    async def _list_one(path: str) -> Dict[str, Any]:
        result = await _cocoder_run_local_tool(
            user_id,
            active_device_id,
            "local_list_files",
            {"device_id": active_device_id, "path": path, "max_depth": 0},
        )
        if not result.get("ok"):
            return result
        return {
            "ok": True,
            "base_path": result.get("base_path"),
            "entries": result.get("entries") if isinstance(result.get("entries"), list) else [],
        }

    outcomes = await asyncio.gather(*[_list_one(p) for p in paths])
    return {"ok": True, "results": {p: outcomes[i] for i, p in enumerate(paths)}}


@app.post("/api/cobrowser/exec")
async def cobrowser_exec(
    body: Dict[str, Any],
    request: Request,
    user_id: str = Depends(get_current_user_id),
):
    """跨机中继：远端 UI（非同机看浏览器的用户）经 server 直连 executor 上的浏览器（非 LLM 路径）。

    body: { device_id, conversation_id, command, args }
      command ∈ frame.grab / input.click / input.move / input.scroll / input.key / input.type /
               get_state / tab.list / tab.activate / navigate / control.setFollow / control.get
    在目标执行端上跑内部工具 local_browser_relay（能力门 executor.browser），带真实 conversation_id
    命中该对话的窗口组。帧以 base64 JPEG 原样回传（不经视觉上传）。
    """
    requested_executor_id = str(body.get("device_id") or "").strip()
    conversation_id = str(body.get("conversation_id") or "").strip()
    command = str(body.get("command") or "").strip()
    args: Dict[str, Any] = cast(Dict[str, Any], body.get("args")) if isinstance(body.get("args"), dict) else {}
    if not requested_executor_id:
        raise HTTPException(status_code=400, detail="device_id is required")
    if not command:
        raise HTTPException(status_code=400, detail="command is required")

    active_device_id = _cocoder_require_online_executor(user_id, requested_executor_id, "local_browser_relay")
    task_id = uuid.uuid4().hex
    try:
        result = await _send_run_tool_and_wait_stream(
            user_id=user_id,
            device_id=active_device_id,
            task_id=task_id,
            tool_name="local_browser_relay",
            arguments={"command": command, "args": args},
            stream_sink=None,
            timeout_seconds=25.0,
            conversation_id=conversation_id or None,
        )
    except Exception as e:  # noqa: BLE001
        logger.exception("cobrowser relay %s failed", command)
        return {"ok": False, "error": str(e)}
    if not isinstance(result, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御
        return {"ok": False, "error": "invalid executor result"}
    if result.get("success") is False:
        return {"ok": False, "error": str(result.get("error") or "relay failed")}
    # 执行端 relay 工具直接返回主进程 execCommand 结果（含 ok 及各字段）。
    if "ok" in result:
        return result
    return {"ok": True, **{k: v for k, v in result.items() if k != "success"}}


@app.post("/api/cobrowser/windows/sync")
async def cobrowser_windows_sync(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """执行端上报窗口注册表变更（窗口增删 / 导航 / 共享变化），落 Redis 供跨设备与重启后读取。

    body: {
      executor_id,                 # 必填：上报方执行端 id（客观归属）
      upsert:  [窗口记录, ...],     # 增量写入（window_id 由执行端命名空间化为 {executor_id}:{win-N}）
      removed: [window_id, ...],   # 已关闭的窗口
      full_reconcile: bool,        # 启动/重连时的全量对账：该执行端名下多余记录一并清理
    }

    调用方是 FlopsDesktop 主进程（带用户 token，见 browserView.js 的 serverSync）——注意它同步的
    只是窗口**元数据**，不含任何 cookie/登录态（那些留在执行端本机的 persist:flopsbrowser:{convId}）。
    """
    executor_id = str((body or {}).get("executor_id") or "").strip()
    if not executor_id:
        raise HTTPException(status_code=400, detail="executor_id is required")
    upsert = (body or {}).get("upsert")
    removed = (body or {}).get("removed")
    upsert = cast(List[Any], upsert) if isinstance(upsert, list) else []
    removed = [str(x or "").strip() for x in (cast(List[Any], removed) if isinstance(removed, list) else [])]
    removed = [x for x in removed if x and not cobrowser_store.is_newtab_id(x)]

    if bool((body or {}).get("full_reconcile")):
        stats = await asyncio.to_thread(
            cobrowser_store.replace_executor_windows, redis_client_user, user_id, executor_id, upsert
        )
        return {"ok": True, **stats}

    n_up = 0
    n_rm = 0
    if upsert:
        n_up = await asyncio.to_thread(
            cobrowser_store.upsert_windows, redis_client_user, user_id, executor_id, upsert
        )
    if removed:
        n_rm = await asyncio.to_thread(
            cobrowser_store.remove_windows, redis_client_user, user_id, removed
        )
    return {"ok": True, "upserted": n_up, "removed": n_rm}


@app.get("/api/cobrowser/bookmarks")
async def cobrowser_bookmarks_list(user_id: str = Depends(get_current_user_id)):
    """Return the authenticated user's global bookmark collection."""
    items = await asyncio.to_thread(cobrowser_bookmark_store.list_bookmarks, redis_client_user, user_id)
    return {"ok": True, "bookmarks": items}


@app.post("/api/cobrowser/bookmarks")
async def cobrowser_bookmarks_upsert(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """Create or edit a bookmark. Equal URLs collapse to the existing record."""
    try:
        item = await asyncio.to_thread(
            cobrowser_bookmark_store.upsert_bookmark,
            redis_client_user,
            user_id,
            url=str((body or {}).get("url") or ""),
            title=str((body or {}).get("title") or ""),
            folder=(body or {}).get("folder"),
            icon_url=(body or {}).get("iconUrl"),
            bookmark_id=str((body or {}).get("id") or ""),
            record_type=str(body.get("type") or "bookmark"),
            name=str(body.get("name") or ""),
            parent_folder_id=str(body.get("parentFolderId") or "") if "parentFolderId" in body else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    items = await asyncio.to_thread(cobrowser_bookmark_store.list_bookmarks, redis_client_user, user_id)
    return {"ok": True, "bookmark": item, "bookmarks": items}


@app.delete("/api/cobrowser/bookmarks/{bookmark_id}")
async def cobrowser_bookmarks_delete(
    bookmark_id: str,
    user_id: str = Depends(get_current_user_id),
):
    deleted = await asyncio.to_thread(
        cobrowser_bookmark_store.delete_bookmark, redis_client_user, user_id, bookmark_id
    )
    if not deleted:
        raise HTTPException(status_code=404, detail="bookmark not found")
    items = await asyncio.to_thread(cobrowser_bookmark_store.list_bookmarks, redis_client_user, user_id)
    return {"ok": True, "deleted": True, "bookmarks": items}


@app.post("/api/cobrowser/windows/reorder")
async def cobrowser_windows_reorder(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """UI 拖拽调整标签顺序：给该对话的窗口记录打 sort_key。

    body: { conversation_id, order: [window_id, ...] }

    **这是唯一一处 UI 直接写窗口记录的地方**，其余写入都由执行端经 /windows/sync 上报。
    理由是顺序不属于任何一台执行端：标签条里混着多台机器上的窗口，顺序是对话级的人为编排，
    单台机器既看不到全貌也无权决定别人家窗口的位次。写的字段（sort_key）恰好是执行端从不上报的，
    因此与例行 sync 不会互相覆盖（upsert_windows 里对它做了保留）。
    """
    cid = str(body.get("conversation_id") or "").strip()
    order = body.get("order")
    if not cid:
        raise HTTPException(status_code=400, detail="conversation_id is required")
    if not isinstance(order, list):
        raise HTTPException(status_code=400, detail="order must be a list of window_id")
    n = await asyncio.to_thread(
        cobrowser_store.reorder_windows, redis_client_user, user_id, cid, [str(x or "") for x in cast(List[Any], order)]
    )
    return {"ok": True, "updated": n}


def _cobrowser_push_tab_new(
    user_id: str,
    device_id: str,
    conversation_id: str,
    window_id: str,
    url: str,
) -> None:
    """meta 写好之后，给执行端推一条 ``tab.new``，让实体就地跟上（fire-and-forget）。

    范式与 :func:`_cobrowser_reap_after_run` 同款：后台任务、不 await、任何失败都咽掉。
    **这条推送不是成功的前提** —— 标签的存在性已经由 meta 定了，推送只是「在线就顺手把实体建出来」
    这一层优化。执行端离线 / 超时 / 版本旧不认这条命令，结果都只是：这个标签暂时以影子标签的形态
    待在标签条上，用户点一下（或执行端 60s 对账后）就活过来。**因此绝不能把它做成阻塞或报错。**

    带上服务端分配好的 ``windowId``：执行端 ``tab.new`` 走 ensureSession，会按这个 object id
    绑 session，于是实体与 meta 天然是同一条记录，不会各自长出一个。
    """
    if not user_id or not device_id or not window_id:
        return

    async def _go() -> None:
        try:
            await _send_run_tool_and_wait_stream(
                user_id=user_id,
                device_id=device_id,
                task_id=uuid.uuid4().hex,
                tool_name="local_browser_relay",
                arguments={
                    "command": "tab.new",
                    "args": {
                        "windowId": window_id,
                        "url": url,
                        "ownerConversationId": conversation_id,
                    },
                },
                stream_sink=None,
                timeout_seconds=10.0,
                conversation_id=conversation_id or None,
            )
        except Exception:  # noqa: BLE001
            # 离线/无浏览器能力/超时：不是错误，影子标签 + 60s 对账会兜底。
            logger.debug("cobrowser push tab.new skipped win=%s", window_id, exc_info=True)

    try:
        asyncio.create_task(_go())
    except RuntimeError:
        pass


@app.post("/api/cobrowser/windows/open")
async def cobrowser_windows_open(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """UI 开一个新标签（meta 先行）。

    body: { conversation_id, device_id, url?, window_id? }
    window_id 仅供原生默认页预分配身份、幂等异步发布；普通标签仍由服务端分配。

    与 /windows/sync 那条「执行端上报」的路子相反：**这里是 UI 直接对 meta 落笔**，服务端分配
    window_id、写下记录就算成功，标签立刻出现在所有设备的标签条上。实体（执行端那个
    WebContentsView）随后由 fire-and-forget 的 tab.new 推送补上——推不到也不影响本次成功，
    那个标签只是暂时以影子标签形态存在。

    **所以这里不校验执行端是否在线**：在线与否是 UI 侧的交互决策（离线时 UI 自己拦住不让点），
    不是这条写入的前提；何况 UI 检查完到请求到达之间，执行端本来就可能掉线。
    """
    cid = str((body or {}).get("conversation_id") or "").strip()
    device_id = str((body or {}).get("device_id") or "").strip()
    url = str((body or {}).get("url") or "").strip()
    if not cid:
        raise HTTPException(status_code=400, detail="conversation_id is required")
    if not device_id and not cobrowser_store.is_newtab_url(url):
        raise HTTPException(status_code=400, detail="device_id is required")
    _cb_refusal = _shared_browser_refusal(user_id, device_id, "local_browser_relay") if device_id else None
    if _cb_refusal:
        raise HTTPException(status_code=403, detail=_cb_refusal)
    rec = await asyncio.to_thread(
        cobrowser_store.open_window, redis_client_user, user_id, device_id, cid, url,
        str((body or {}).get("window_id") or "").strip(), str((body or {}).get("insert_after") or "").strip(),
    )
    if not rec:
        raise HTTPException(status_code=409, detail="无法新建标签页（该对话标签数已达上限，或状态存储不可用）")
    # A device-neutral page is materialized independently by each viewing client.
    if rec.get("special") != "newtab":
        _cobrowser_push_tab_new(user_id, device_id, cid, str(rec.get("window_id") or ""), str(rec.get("url") or ""))
    return {"ok": True, "window_id": rec.get("window_id"), "window": rec}


# Shared-tab v2.  These routes intentionally sit beside v1 instead of changing
# its payloads in place: an offline old Desktop must never reinterpret a new
# tab identity as its own device-bound WebContentsView.
async def _cobrowser_push_shared_instance(
    user_id: str, device_id: str, tab: Dict[str, Any], *, activate: bool = True,
    claim_mutation_id: str = "",
) -> None:
    if not user_id or not device_id or not tab:
        return
    raw_instances = tab.get("instances")
    instances: List[Dict[str, Any]] = [cast("Dict[str, Any]", item) for item in cast("List[Any]", raw_instances)
                                       if isinstance(item, dict)] if isinstance(raw_instances, list) else []
    row: Optional[Dict[str, Any]] = next((item for item in instances if str(item.get("device_id") or "") == device_id), None)
    if not isinstance(row, dict):
        return
    try:
        await _send_run_tool_and_wait_stream(
            user_id=user_id, device_id=device_id, task_id=uuid.uuid4().hex,
            tool_name="local_browser_relay",
            arguments={"command": "sharedtab.open", "args": {
                "sharedTabId": tab.get("shared_tab_id"), "generation": tab.get("generation"),
                "canonicalRevision": tab.get("canonical_revision"),
                "instanceId": row.get("instance_id"), "url": tab.get("canonical_url"),
                "ownerConversationId": tab.get("conversation_id"),
                "activate": activate, "claimMutationId": claim_mutation_id or None,
            }}, stream_sink=None, timeout_seconds=10.0,
            conversation_id=str(tab.get("conversation_id") or "") or None,
        )
    except Exception:  # noqa: BLE001
        # Metadata is authoritative; an offline instance remains absent until a
        # user explicitly opens it on that device.
        logger.debug("shared cobrowser instance materialization skipped", exc_info=True)


async def _cobrowser_adopt_legacy_shared_instance(user_id: str, device_id: str, window_id: str, tab: Dict[str, Any]) -> None:
    """Tag the already-live v1 WebContentsView instead of opening a duplicate."""
    raw_instances = tab.get("instances")
    instances: List[Dict[str, Any]] = [cast(Dict[str, Any], item) for item in cast(List[Any], raw_instances)
                                       if isinstance(item, dict)] if isinstance(raw_instances, list) else []
    row: Optional[Dict[str, Any]] = next((item for item in instances if str(item.get("device_id") or "") == device_id), None)
    if not isinstance(row, dict):
        return
    cid = str(tab.get("conversation_id") or "")
    try:
        result = await _send_run_tool_and_wait_stream(
            user_id=user_id, device_id=device_id, task_id=uuid.uuid4().hex,
            tool_name="local_browser_relay", arguments={"command": "sharedtab.adopt", "args": {
                "legacyWindowId": window_id, "sharedTabId": tab.get("shared_tab_id"),
                "generation": tab.get("generation"), "instanceId": row.get("instance_id"),
                "ownerConversationId": tab.get("conversation_id"),
            }}, stream_sink=None, timeout_seconds=10.0,
            conversation_id=cid or None,
        )
    except Exception:  # noqa: BLE001
        logger.debug("shared legacy instance adoption skipped", exc_info=True)
        return
    # A v1 tab was highlighted by the device-local active window; as a shared
    # chip it is highlighted only by the workspace selection.  Carry that over
    # when the device was presenting it and nothing is selected yet.  Older
    # executors do not report `presented`, so they never move the selection.
    if not isinstance(result, dict) or result.get("ok") is False or result.get("presented") is not True:  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界
        return
    selected = await asyncio.to_thread(
        cobrowser_store.select_unselected_shared_tab, redis_client_user, user_id, cid, str(tab.get("shared_tab_id") or ""),
    )
    selection = selected.get("selection")
    if selected.get("ok") and isinstance(selection, dict):
        await _inbox_sse_notify_cobrowser_shared_selection(user_id, cid, cast("Dict[str, Any]", selection))


def _require_shared_tab_v2_executor(user_id: str, device_id: str) -> str:
    """Resolve an online executor which actually advertises the v2 protocol."""
    active = _cocoder_require_online_executor(user_id, device_id, "local_browser_shared_tabs")
    return active


@app.get("/api/cobrowser/shared_tabs")
async def cobrowser_shared_tabs_list(conversation_id: str = "", user_id: str = Depends(get_current_user_id)):
    cid = str(conversation_id or "").strip()
    if not cid:
        raise HTTPException(status_code=400, detail="conversation_id is required")
    rows = await asyncio.to_thread(cobrowser_store.list_shared_tabs, redis_client_user, user_id, cid)
    selection = await asyncio.to_thread(cobrowser_store.get_shared_selection, redis_client_user, user_id, cid)
    order = await asyncio.to_thread(cobrowser_store.get_shared_order, redis_client_user, user_id, cid)
    return {"ok": True, "shared_tabs": rows, "shared_selection": selection,
            "shared_order_revision": int(order.get("revision") or 0)}


@app.post("/api/cobrowser/shared_tabs/reorder")
async def cobrowser_shared_tabs_reorder(body: Dict[str, Any], user_id: str = Depends(get_current_user_id)):
    cid = str(body.get("conversation_id") or "").strip()
    raw_order = body.get("order")
    if not cid or not isinstance(raw_order, list):
        raise HTTPException(status_code=400, detail="conversation_id and order are required")
    order = cast("List[Any]", raw_order)
    result = await asyncio.to_thread(
        cobrowser_store.reorder_shared_tabs, redis_client_user, user_id, cid,
        [str(item or "").strip() for item in order], int(body.get("base_revision") or 0),
    )
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result)
    await _inbox_sse_notify_cobrowser_shared_tabs_changed(user_id, cid)
    return result


@app.post("/api/cobrowser/shared_tabs/title")
async def cobrowser_shared_tab_title(body: Dict[str, Any], user_id: str = Depends(get_current_user_id)):
    result = await asyncio.to_thread(
        cobrowser_store.update_shared_title, redis_client_user, user_id,
        str(body.get("shared_tab_id") or "").strip(), int(body.get("generation") or 0),
        int(body.get("canonical_revision") or 0), str(body.get("url") or ""), str(body.get("title") or ""),
    )
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error") or "shared title rejected")
    shared = result.get("shared_tab")
    if result.get("changed") and isinstance(shared, dict):
        shared_tab = cast("Dict[str, Any]", shared)
        await _inbox_sse_notify_cobrowser_shared_tabs_changed(
            user_id, str(shared_tab.get("conversation_id") or "")
        )
    return result


@app.post("/api/cobrowser/shared_tabs/select")
async def cobrowser_shared_tab_select(body: Dict[str, Any], user_id: str = Depends(get_current_user_id)):
    cid = str(body.get("conversation_id") or "").strip()
    result = await asyncio.to_thread(
        cobrowser_store.select_shared_tab, redis_client_user, user_id, cid,
        str(body.get("shared_tab_id") or ""), int(body.get("base_revision") or 0),
    )
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error") or "shared selection rejected")
    selection = result.get("selection")
    if isinstance(selection, dict):
        await _inbox_sse_notify_cobrowser_shared_selection(user_id, cid, cast("Dict[str, Any]", selection))
    return result


@app.post("/api/cobrowser/shared_tabs/open")
async def cobrowser_shared_tabs_open(body: Dict[str, Any], user_id: str = Depends(get_current_user_id)):
    cid = str(body.get("conversation_id") or "").strip()
    did = _require_shared_tab_v2_executor(user_id, str(body.get("device_id") or "").strip())
    url = str(body.get("url") or "").strip()
    if not cid or not did or not url:
        raise HTTPException(status_code=400, detail="conversation_id, device_id and url are required")
    mutation_id = str(body.get("mutation_id") or "").strip()
    tab, created = await asyncio.to_thread(cobrowser_store.create_shared_tab, redis_client_user, user_id, cid, did, url, mutation_id)
    if not tab:
        raise HTTPException(status_code=409, detail="could not create shared tab")
    if not created:
        return {"ok": True, "shared_tab": tab, "selection": None}
    # A foreground user-created tab is the conversation's new active identity.  The tab
    # and its first instance were already committed above; select with CAS so
    # a concurrent real click wins rather than being overwritten by this
    # asynchronous creation response.
    selection: Optional[Dict[str, Any]] = None
    if body.get("select", True) is False:
        await _inbox_sse_notify_cobrowser_shared_tabs_changed(user_id, cid)
        asyncio.create_task(_cobrowser_push_shared_instance(
            user_id, did, tab, activate=False, claim_mutation_id=mutation_id,
        ))
        return {"ok": True, "shared_tab": tab, "selection": None}
    for _attempt in range(2):
        current = await asyncio.to_thread(cobrowser_store.get_shared_selection, redis_client_user, user_id, cid)
        selected = await asyncio.to_thread(
            cobrowser_store.select_shared_tab, redis_client_user, user_id, cid,
            str(tab.get("shared_tab_id") or ""), int(current.get("revision") or 0),
        )
        if selected.get("ok"):
            candidate = selected.get("selection")
            selection = cast("Dict[str, Any]", candidate) if isinstance(candidate, dict) else None
            break
        if selected.get("error") != "selection_conflict":
            break
    if selection is not None:
        await _inbox_sse_notify_cobrowser_shared_selection(user_id, cid, selection)
    await _inbox_sse_notify_cobrowser_shared_tabs_changed(user_id, cid)
    asyncio.create_task(_cobrowser_push_shared_instance(
        user_id, did, tab, activate=True, claim_mutation_id=mutation_id,
    ))
    return {"ok": True, "shared_tab": tab, "selection": selection}


@app.post("/api/cobrowser/shared_tabs/instances/open")
async def cobrowser_shared_instance_open(body: Dict[str, Any], user_id: str = Depends(get_current_user_id)):
    tab_id = str(body.get("shared_tab_id") or "").strip()
    did = _require_shared_tab_v2_executor(user_id, str(body.get("device_id") or "").strip())
    generation = int(body.get("generation") or 0)
    tab = await asyncio.to_thread(cobrowser_store.open_shared_instance, redis_client_user, user_id, tab_id, generation, did)
    if not tab:
        raise HTTPException(status_code=409, detail="shared tab deleted or generation is stale")
    await _inbox_sse_notify_cobrowser_shared_tabs_changed(user_id, str(tab.get("conversation_id") or ""))
    asyncio.create_task(_cobrowser_push_shared_instance(user_id, did, tab, activate=True))
    return {"ok": True, "shared_tab": tab}


@app.post("/api/cobrowser/shared_tabs/navigate")
async def cobrowser_shared_tab_navigate(body: Dict[str, Any], user_id: str = Depends(get_current_user_id)):
    did = _require_shared_tab_v2_executor(user_id, str(body.get("device_id") or "").strip())
    result = await asyncio.to_thread(
        cobrowser_store.navigate_shared_tab, redis_client_user, user_id,
        str(body.get("shared_tab_id") or ""), int(body.get("generation") or 0),
        int(body.get("base_revision") or 0), str(body.get("url") or ""), str(body.get("source") or ""),
    )
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error") or "shared navigation rejected")
    shared = result.get("shared_tab")
    if isinstance(shared, dict):
        shared_tab = cast("Dict[str, Any]", shared)
        # Leaving the device-neutral newtab creates a real entity on the
        # initiating device.  Every existing replica is then sent the same
        # canonical revision; clients without a replica materialize it from
        # the shared-selection inbox, not from a legacy window record.
        tab = await asyncio.to_thread(cobrowser_store.open_shared_instance, redis_client_user, user_id,
                                      str(shared_tab.get("shared_tab_id") or ""), int(shared_tab.get("generation") or 0), did)
        if isinstance(tab, dict):
            for row in cast("List[Dict[str, Any]]", tab.get("instances") or []):
                replica_device = str(row.get("device_id") or "")
                if replica_device:
                    asyncio.create_task(_cobrowser_push_shared_instance(user_id, replica_device, tab, activate=False))
        await _inbox_sse_notify_cobrowser_shared_tabs_changed(user_id, str(shared_tab.get("conversation_id") or ""))
    return result


@app.post("/api/cobrowser/shared_tabs/reload")
async def cobrowser_shared_tab_reload(body: Dict[str, Any], user_id: str = Depends(get_current_user_id)):
    _require_shared_tab_v2_executor(user_id, str(body.get("device_id") or "").strip())
    cid, tab_id, generation, revision = str(body.get("conversation_id") or "").strip(), str(body.get("shared_tab_id") or "").strip(), int(body.get("generation") or 0), int(body.get("canonical_revision") or 0)
    tab = await asyncio.to_thread(cobrowser_store.get_shared_tab_for_reload, redis_client_user, user_id, cid, tab_id, generation, revision)
    if not tab:
        raise HTTPException(status_code=409, detail="stale shared reload")
    if not tab_id or not generation:
        raise HTTPException(status_code=400, detail="shared identity required")
    rows = cast("List[Dict[str, Any]]", tab.get("instances") or [])
    for row in rows:
        target = str(row.get("device_id") or "")
        if target:
            asyncio.create_task(_send_run_tool_and_wait_stream(user_id=user_id, device_id=target, task_id=uuid.uuid4().hex, tool_name="local_browser_relay", arguments={"command": "sharedtab.reload", "args": {"sharedTabId": tab_id, "generation": generation, "canonicalRevision": revision, "hard": bool(body.get("hard"))}}, stream_sink=None, timeout_seconds=10.0, conversation_id=cid))
    return {"ok": True}


@app.post("/api/cobrowser/shared_tabs/migrate_legacy")
async def cobrowser_shared_tab_migrate_legacy(body: Dict[str, Any], user_id: str = Depends(get_current_user_id)):
    """Migrate only the requesting v2 device's v1 entity; never URL-merge."""
    cid = str(body.get("conversation_id") or "").strip()
    did = _require_shared_tab_v2_executor(user_id, str(body.get("device_id") or "").strip())
    result = await asyncio.to_thread(
        cobrowser_store.migrate_legacy_window_to_shared, redis_client_user, user_id, cid,
        str(body.get("window_id") or "").strip(), did,
    )
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error") or "legacy migration rejected")
    tab = result.get("shared_tab")
    if isinstance(tab, dict):
        shared_tab = cast("Dict[str, Any]", tab)
        await _inbox_sse_notify_cobrowser_shared_tabs_changed(user_id, str(shared_tab.get("conversation_id") or ""))
        asyncio.create_task(_cobrowser_adopt_legacy_shared_instance(
            user_id, did, str(body.get("window_id") or ""), cast(Dict[str, Any], tab),
        ))
    return result


@app.post("/api/cobrowser/shared_tabs/instances/close")
async def cobrowser_shared_instance_close(body: Dict[str, Any], user_id: str = Depends(get_current_user_id)):
    _require_shared_tab_v2_executor(user_id, str(body.get("device_id") or "").strip())
    result = await asyncio.to_thread(
        cobrowser_store.close_shared_instance, redis_client_user, user_id,
        str(body.get("shared_tab_id") or ""), int(body.get("generation") or 0), str(body.get("device_id") or ""),
    )
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error") or "shared instance close rejected")
    shared = result.get("shared_tab")
    if isinstance(shared, dict):
        shared_tab = cast("Dict[str, Any]", shared)
        await _inbox_sse_notify_cobrowser_shared_tabs_changed(user_id, str(shared_tab.get("conversation_id") or ""))
    return result


@app.post("/api/cobrowser/shared_tabs/delete")
async def cobrowser_shared_tab_delete(body: Dict[str, Any], user_id: str = Depends(get_current_user_id)):
    # Deleting a shared identity is authenticated user metadata/tombstone work.
    # It fans reap commands out to the identity's recorded devices, so it must
    # not depend on the *requesting* renderer still advertising a live v2
    # executor (that otherwise turns a visible × into a silent no-op).
    result = await asyncio.to_thread(
        cobrowser_store.delete_shared_tab, redis_client_user, user_id,
        str(body.get("shared_tab_id") or ""), int(body.get("generation") or 0),
    )
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error") or "shared tab delete rejected")
    selection = result.get("shared_selection")
    if isinstance(selection, dict):
        await _inbox_sse_notify_cobrowser_shared_selection(user_id, str(result.get("conversation_id") or ""), cast("Dict[str, Any]", selection))
    await _inbox_sse_notify_cobrowser_shared_tabs_changed(user_id, str(result.get("conversation_id") or ""))
    # Best-effort destruction is deliberately separate from metadata deletion.
    raw_instances = result.get("instances")
    instances: List[Dict[str, Any]] = [cast("Dict[str, Any]", item) for item in cast("List[Any]", raw_instances)
                                       if isinstance(item, dict)] if isinstance(raw_instances, list) else []
    for row in instances:
        did = str(row.get("device_id") or "")
        if did:
            asyncio.create_task(_send_run_tool_and_wait_stream(
                user_id=user_id, device_id=did, task_id=uuid.uuid4().hex,
                tool_name="local_browser_relay", arguments={"command": "sharedtab.reap", "args": {
                    "sharedTabId": str(body.get("shared_tab_id") or ""), "generation": int(body.get("generation") or 0),
                }}, stream_sink=None, timeout_seconds=10.0, conversation_id=None,
            ))
    return result


@app.post("/api/cobrowser/shared_tabs/delete_batch")
async def cobrowser_shared_tab_delete_batch(body: Dict[str, Any], user_id: str = Depends(get_current_user_id)):
    """Delete a frozen, bounded same-conversation snapshot without relay floods."""
    cid = str(body.get("conversation_id") or "").strip()
    targets = body.get("targets")
    if not cid or not isinstance(targets, list):
        raise HTTPException(status_code=400, detail="conversation_id and targets are required")
    raw_targets = cast("List[object]", targets)
    if any(not isinstance(row, dict) for row in raw_targets):
        raise HTTPException(status_code=400, detail="targets must contain objects")
    batch_targets = cast("List[Dict[str, Any]]", targets)
    result = await asyncio.to_thread(cobrowser_store.delete_shared_tabs_batch, redis_client_user, user_id, cid, batch_targets)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error") or "shared tab batch delete rejected")
    selection = result.get("shared_selection")
    if isinstance(selection, dict):
        await _inbox_sse_notify_cobrowser_shared_selection(user_id, cid, cast("Dict[str, Any]", selection))
    await _inbox_sse_notify_cobrowser_shared_tabs_changed(user_id, cid)
    by_device: Dict[str, List[Dict[str, Any]]] = {}
    raw_instances = result.get("instances")
    instance_rows = cast("List[Dict[str, Any]]", raw_instances) if isinstance(raw_instances, list) else []
    for row in instance_rows:
        did = str(row.get("device_id") or "")
        tab_id = str(row.get("shared_tab_id") or "")
        generation = int(row.get("generation") or 0)
        if did and tab_id and generation:
            by_device.setdefault(did, []).append({"sharedTabId": tab_id, "generation": generation})
    for did, entries in by_device.items():
        asyncio.create_task(_send_run_tool_and_wait_stream(
            user_id=user_id, device_id=did, task_id=uuid.uuid4().hex,
            tool_name="local_browser_relay", arguments={"command": "sharedtab.reap_many", "args": {"tabs": entries}},
            stream_sink=None, timeout_seconds=10.0, conversation_id=None,
        ))
    return result


@app.post("/api/cobrowser/windows/close")
async def cobrowser_windows_close(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """UI 关一个标签（meta 先行）。

    body: { conversation_id, window_id }
    返回: { ok, action: "removed"|"unshared"|"missing", window_id, executor_id }

    「关闭」还是「取消共享」由服务端判定（见 cobrowser_store.close_window）——判据是「还有哪些
    对话引用它」，只有 meta 有全貌。UI 拿到 action 再决定要不要给执行端补一条 best-effort 的
    实体回收：``removed`` 才回收，``unshared`` 必须留着（那个窗口在别的对话里还开着）。

    执行端在不在线同样不影响这次成功：meta 一删，标签立刻从所有设备的标签条上消失；漏收回收
    命令的实体由执行端的 60s 对账兜底销毁。**这正是「执行端离线就关不掉标签」那个老毛病的根治点。**
    """
    cid = str((body or {}).get("conversation_id") or "").strip()
    window_id = str((body or {}).get("window_id") or "").strip()
    if not cid:
        raise HTTPException(status_code=400, detail="conversation_id is required")
    if not window_id:
        raise HTTPException(status_code=400, detail="window_id is required")
    res = await asyncio.to_thread(
        cobrowser_store.close_window, redis_client_user, user_id, cid, window_id
    )
    if res.get("action") == "not_in_conversation":
        raise HTTPException(status_code=403, detail="window not in this conversation")
    if not res.get("ok"):
        return {"ok": False, "error": "close window failed", **res}
    return res


@app.get("/api/cobrowser/windows")
async def cobrowser_windows_list(
    conversation_id: str = "",
    user_id: str = Depends(get_current_user_id),
):
    """对话 → 窗口：该对话 owner + shared 的全部窗口（跨设备，含已不在线的执行端）。

    返回的是**元数据视图**：调用方据 executor_id 自行判断哪些窗口在本对话绑定的执行端上（可驱动），
    哪些在别的设备上（只可见）。WebContentsView 物理上只能在其 executor 机器上重建。
    """
    cid = str(conversation_id or "").strip()
    if not cid:
        raise HTTPException(status_code=400, detail="conversation_id is required")
    windows = await asyncio.to_thread(
        cobrowser_store.list_conversation_windows, redis_client_user, user_id, cid
    )
    return {"ok": True, "windows": windows}


@app.get("/api/cobrowser/executor_windows")
async def cobrowser_executor_windows(
    executor_id: str = "",
    user_id: str = Depends(get_current_user_id),
):
    """执行端 → 它名下现存的 window_id 全集（**跨对话**）。执行端 60s 实体对账拉的就是这一份。

    调用方是 FlopsDesktop 主进程（browserView.js 的 fetchExecutorWindowIds），语义是「我手上
    这些 WebContentsView，meta 还认哪些」——不在返回集合里的实体会被它销毁。因此这条**必须
    跨对话**：按单个对话查得到的是局部集合，拿去对账会把别的对话的窗口全判成多余。

    路径刻意不挂在 /windows/ 下：那里已经有 ``/windows/{window_id:path}`` 这个 catch-all，
    再加一段会撞上去（谁先注册谁生效，是个一改顺序就静默失效的坑）。
    """
    eid = str(executor_id or "").strip()
    if not eid:
        raise HTTPException(status_code=400, detail="executor_id is required")
    wids = await asyncio.to_thread(
        cobrowser_store.list_executor_window_ids, redis_client_user, user_id, eid
    )
    return {"ok": True, "executor_id": eid, "window_ids": wids}


@app.get("/api/cobrowser/windows/{window_id:path}")
async def cobrowser_window_detail(
    window_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """窗口 → 对话（反查）：该窗口的第一归属对话与共享对话集合。"""
    rec = await asyncio.to_thread(
        cobrowser_store.get_window, redis_client_user, user_id, str(window_id or "").strip()
    )
    if not rec:
        return {"ok": False, "error": "window not found"}
    return {"ok": True, "window": rec}


# Cocoder 搜索单飞：同一 (user, device, path) 根上最多一个在途搜索的 task_id。
# 新搜索到来先对旧 task 下发 cancel_tool（前端防抖重发时 HTTP abort 与此双保险），
# 配合 _cocoder_run_local_tool 的 disconnect 检测，根治执行端僵尸搜索抢 GIL。
_cocoder_search_inflight: Dict[Tuple[str, str, str], str] = {}


@app.post("/api/cocoder/search_files")
async def cocoder_search_files(
    body: Dict[str, Any],
    request: Request,
    user_id: str = Depends(get_current_user_id),
):
    """
    在执行端目录树内全文检索（Cocoder 全局搜索专用）。
    body: { "device_id": str, "query": str, "path"?: str,
            "is_regex"?: bool, "case_sensitive"?: bool, "max_results"?: int,
            "include_patterns"?: [str], "exclude_patterns"?: [str],
            "exclude_dirs"?: [str] (legacy) }
    透传 local_search_files（执行端 tree_grep 引擎，纯 Python：文本扩展名白名单、
    200 条 / 单文件 1.5MB / 总超时 10s 三重硬上限）。
    include_patterns 为 files to include（VS Code 风格）：语法同 exclude_patterns，
    命中 include 的文件才参与搜索；不传/空列表 = 不限制。
    exclude_patterns 为 gitignore 子集规则（目录名 / 名称 glob / 尾 / 目录限定 /
    含 / 根锚定路径；不支持 ! 与 **），不传时执行端用默认排除列表
    （.git/node_modules 等目录 + package-lock.json/*.min.js 等文件）；
    显式传值（含空列表 = 全不排除）完全按传入的算。
    exclude_dirs 为 legacy 目录名列表，执行端上显式传了优先于 patterns。
    返回: { "ok": True, "files": [{"path", "matches": [{"line","col","text"}]}],
            "total_matches", "truncated", "truncate_reason", ... } | { "ok": False, "error" }
    非法正则也是 200 + ok:false（执行端结构化返回），前端直接展示 error 文案。
    """
    device_id = str(body.get("device_id") or "").strip()
    query = body.get("query")
    if not isinstance(query, str) or not query.strip():
        raise HTTPException(status_code=400, detail="query is required")
    active_device_id = _cocoder_require_online_executor(user_id, device_id, "local_search_files")
    arguments: Dict[str, Any] = {"device_id": active_device_id, "query": query}
    path = str(body.get("path") or "").strip()
    if path:
        arguments["path"] = path
    for k in ("is_regex", "case_sensitive"):
        v = body.get(k)
        if isinstance(v, bool):
            arguments[k] = v
    v = body.get("max_results")
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        arguments["max_results"] = int(v)
    # 显式传了列表（含空列表）才转发；缺省不带字段，执行端用自身默认排除列表。
    # 白名单重建 body：新字段必须在这里显式转发，否则静默丢弃（exclude_patterns 曾踩过同类坑）。
    for k in ("include_patterns", "exclude_patterns", "exclude_dirs"):
        v = body.get(k)
        if isinstance(v, list):
            arguments[k] = [str(x).strip() for x in cast(List[Any], v) if isinstance(x, str) and x.strip()]

    search_key = (user_id, active_device_id, path)
    task_id = uuid.uuid4().hex
    old_task_id = _cocoder_search_inflight.get(search_key)
    if old_task_id:
        await _executor_ws_send_cancel_tool(user_id, active_device_id, old_task_id)
    _cocoder_search_inflight[search_key] = task_id
    try:
        return await _cocoder_run_local_tool(
            user_id,
            active_device_id,
            "local_search_files",
            arguments,
            task_id=task_id,
            cancel_on_disconnect=request,
        )
    finally:
        if _cocoder_search_inflight.get(search_key) == task_id:
            _cocoder_search_inflight.pop(search_key, None)


# Independent raw file transport; legacy tool output remains unchanged.
from agent.tools.file_stream import bridge as _file_bridge

async def _cocoder_file_peer(user_id: str, device_id: str, write: bool) -> Any:
    active_id = _cocoder_require_online_executor(user_id, device_id, "local_write_file" if write else "local_read_file")
    if redis_client_user is None:
        raise HTTPException(503, "Executor registry unavailable")
    record = json.loads(redis_client_user.get(_executor_record_key(user_id, active_id)) or "{}")
    if "executor.files.read_stream.v1" not in record.get("capabilities", []):
        raise HTTPException(501, "Executor has no complete file channel")
    _conn_key = _executor_conn_key(user_id, active_id)
    async with _executor_ws_lock:
        peer = _executor_ws_connections.get(_conn_key)
    if peer is None:
        raise HTTPException(409, "Executor disconnected")
    return peer

app.include_router(_file_bridge.router(get_current_user_id, _cocoder_file_peer))


@app.post("/api/cocoder/read_file")
async def cocoder_read_file(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """
    读执行端上单个文件（Cocoder 编辑器打开/探测文件头专用）。
    body: { "device_id": str, "path": str, "offset"?: int, "limit"?: int }（offset/limit 为行语义，透传 local_read_file）。
    返回: { "ok": True, "content", "truncated"?, "total_bytes"?, "total_lines"?, ... } | { "ok": False, "error" }
    """
    device_id = str(body.get("device_id") or "").strip()
    path = str(body.get("path") or "")
    if not path:
        raise HTTPException(status_code=400, detail="path is required")
    active_device_id = _cocoder_require_online_executor(user_id, device_id, "local_read_file")
    # for_agent_vision=False：/api/cocoder/* 按定义是 UI 读路径，绝不是模型的视觉通道。
    # 不带这个字段时执行端会对 png/jpg/gif/webp 走「上传 COS + 注入 isMeta image_url」，
    # 于是用户在 Cocoder 里点一张图 = 静默往聊天附件桶里塞一个永久对象（且拿不到 content）。
    # 由服务端强制关掉而不是让前端传：老版本 Desktop 也立刻受益，不用等客户端升级。
    arguments: Dict[str, Any] = {
        "device_id": active_device_id,
        "path": path,
        "for_agent_vision": False,
    }
    for k in ("offset", "limit"):
        v = body.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            arguments[k] = int(v)
    return await _cocoder_run_local_tool(user_id, active_device_id, "local_read_file", arguments)


@app.post("/api/cocoder/read_files")
async def cocoder_read_files(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """
    批量读执行端上的多个文件（Cocoder Git 面板批量读回命令输出专用）。
    body: { "device_id": str, "paths": [str, ...], "max_bytes"?: 200000 }
    对每个 path 在同一执行端上并发跑 local_read_file（整文件模式，同 200KB 上限），一次 HTTP 往返拿回全部结果，
    避免 gitBatch 批量执行后逐文件发 read_file 请求的 N 次往返（与 list_dirs 批量端点同构）。
    返回: { "ok": True, "results": [{"path", "content", "truncated", "error"?}, ...] }（顺序与入参 paths 一致）。
    单个文件失败不影响其它：该项返回 {"path", "content": "", "truncated": False, "error"}。
    """
    requested_executor_id = str(body.get("device_id") or "").strip()
    raw_paths = body.get("paths")
    if not isinstance(raw_paths, list):
        raise HTTPException(status_code=400, detail="paths must be a list")
    paths: List[str] = [str(p or "") for p in cast(List[Any], raw_paths)]
    if not requested_executor_id:
        raise HTTPException(status_code=400, detail="device_id is required")
    if not paths:
        return {"ok": True, "results": []}

    max_bytes = body.get("max_bytes")
    max_bytes = int(max_bytes) if isinstance(max_bytes, (int, float)) and not isinstance(max_bytes, bool) else 200000

    active_device_id = _cocoder_require_online_executor(user_id, requested_executor_id, "local_read_file")

    async def _read_one(path: str) -> Dict[str, Any]:
        if not path:
            return {"path": path, "content": "", "truncated": False, "error": "path is required"}
        result = await _cocoder_run_local_tool(
            user_id,
            active_device_id,
            "local_read_file",
            {
                "device_id": active_device_id,
                "path": path,
                "max_bytes": max_bytes,
                "for_agent_vision": False,  # 同 read_file：UI 读路径不走模型视觉上传
            },
        )
        if not result.get("ok"):
            return {
                "path": path,
                "content": "",
                "truncated": False,
                "error": str(result.get("error") or "read failed"),
            }
        return {
            "path": path,
            "content": result.get("content") if isinstance(result.get("content"), str) else "",
            "truncated": bool(result.get("truncated")),
        }

    results = await asyncio.gather(*[_read_one(p) for p in paths])
    return {"ok": True, "results": list(results)}


@app.post("/api/cocoder/write_file")
async def cocoder_write_file(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """
    写执行端上单个文件（整文件覆盖写，Cocoder 编辑器保存专用）。
    body: { "device_id": str, "path": str, "content": str }
    返回: { "ok": True, ... } | { "ok": False, "error" }
    """
    device_id = str(body.get("device_id") or "").strip()
    path = str(body.get("path") or "")
    if not path:
        raise HTTPException(status_code=400, detail="path is required")
    content = body.get("content")
    content = "" if content is None else str(content)
    active_device_id = _cocoder_require_online_executor(user_id, device_id, "local_write_file")
    return await _cocoder_run_local_tool(
        user_id,
        active_device_id,
        "local_write_file",
        {"device_id": active_device_id, "path": path, "content": content},
    )


@app.post("/api/cocoder/stat_file")
async def cocoder_stat_file(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """
    stat 执行端上单个文件（size/mtime/head_hash，Cocoder 外部改动探测专用）。
    body: { "device_id": str, "path": str }
    返回: { "ok": True, "size_bytes"?, "mtime"?, "head_hash"?, ... } | { "ok": False, "error" }
    注意：path 允许为空串 —— 前端用 path:"" 探测执行端是否部署了 local_stat_file
    （靠工具级 "path is required" vs "Unknown local tool" 区分），server 不做 path 校验。
    """
    device_id = str(body.get("device_id") or "").strip()
    path = str(body.get("path") or "")
    active_device_id = _cocoder_require_online_executor(user_id, device_id, "local_stat_file")
    return await _cocoder_run_local_tool(
        user_id,
        active_device_id,
        "local_stat_file",
        {"device_id": active_device_id, "path": path},
    )


@app.post("/api/cocoder/disk_scan_start")
async def cocoder_disk_scan_start(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """
    磁盘透镜：在执行端上对一个目录起一次后台扫描（BFS 摸骨架 + 优先级 DFS 聚合），
    立即返回 scan_id，真正的遍历在执行端独立线程里跑，客户端靠 disk_scan_snapshot 轮询进度。
    body: { "device_id": str, "path": str, "options"?: { "topN"?, "maxDepth"?, "stayOnDevice"? } }
    返回: { "ok": True, "scan_id": str, "status": "scanning" } | { "ok": False, "error" }
    """
    device_id = str(body.get("device_id") or "").strip()
    path = str(body.get("path") or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="path is required")
    options: Dict[str, Any] = cast(Dict[str, Any], body.get("options")) if isinstance(body.get("options"), dict) else {}
    active_device_id = _cocoder_require_online_executor(user_id, device_id, "local_disk_scan_start")
    return await _cocoder_run_local_tool(
        user_id,
        active_device_id,
        "local_disk_scan_start",
        {"device_id": active_device_id, "path": path, "options": options},
    )


@app.post("/api/cocoder/disk_scan_snapshot")
async def cocoder_disk_scan_snapshot(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """
    磁盘透镜：轮询取一个已开的 scan_id 当前（可能仍在扫描中的）树状态，size-capped（top_n/max_depth）。
    body: { "device_id", "scan_id", "focus_path"?, "top_n"?, "max_depth"?, "view_path"? }
    focus_path 会让执行端把该子树的聚合优先级提到最前——等价于 SpaceSniffer 的「子扫描」，
    合并进了轮询请求本身，不需要单独的强制扫描接口。
    view_path：下钻时把返回树的根换成扫描树里已存在的某个内部节点（导航，不重扫）；
    缺省仍是扫描根。
    返回: { "ok": True, "status": "scanning"|"done"|"error", "generation": int, "root": TreeNode }
    """
    device_id = str(body.get("device_id") or "").strip()
    scan_id = str(body.get("scan_id") or "").strip()
    if not scan_id:
        raise HTTPException(status_code=400, detail="scan_id is required")
    active_device_id = _cocoder_require_online_executor(user_id, device_id, "local_disk_scan_snapshot")
    return await _cocoder_run_local_tool(
        user_id,
        active_device_id,
        "local_disk_scan_snapshot",
        {
            "device_id": active_device_id,
            "scan_id": scan_id,
            "focus_path": body.get("focus_path"),
            "top_n": body.get("top_n"),
            "max_depth": body.get("max_depth"),
            "view_path": body.get("view_path"),
        },
    )


@app.post("/api/cocoder/disk_scan_stop")
async def cocoder_disk_scan_stop(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """
    磁盘透镜：主动释放一个 scan_id（lens tab 关闭时调用），执行端立即停止对应的扫描线程。
    body: { "device_id": str, "scan_id": str }
    """
    device_id = str(body.get("device_id") or "").strip()
    scan_id = str(body.get("scan_id") or "").strip()
    if not scan_id:
        raise HTTPException(status_code=400, detail="scan_id is required")
    active_device_id = _cocoder_require_online_executor(user_id, device_id, "local_disk_scan_stop")
    return await _cocoder_run_local_tool(
        user_id,
        active_device_id,
        "local_disk_scan_stop",
        {"device_id": active_device_id, "scan_id": scan_id},
    )


@app.post("/api/cocoder/disk_scan_delete")
async def cocoder_disk_scan_delete(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """
    磁盘透镜：永久删除扫描树里的一个节点（目录递归删，文件/软链删自身），删完执行端就地做
    树手术（摘节点 + 沿祖先扣账），下一拍 snapshot 即反映新树。

    **刻意不走** local_delete 那条「模型工具 → 云端复核 → __double_check_approved」链：
    这是用户在透镜里右键点的，不是 agent 背着他删；前端 ConfirmDialog 已经拦了一道确认。
    越界防护落在执行端：path 必须落在该 scan_id 的扫描根**之下**（严格子树，根自己拒删）——
    scan 的根路径只存在于执行端的内存注册表里，server 无从校验，故此处只做参数存在性检查。
    body: { "device_id": str, "scan_id": str, "path": str }
    返回: { "ok": True, "path", "kind", "freed_bytes", "already_gone"? }
        | { "ok": False, "reason": "permission"|"busy"|"is_scan_root"|"outside_scan_root"|..., "error" }
    """
    device_id = str(body.get("device_id") or "").strip()
    scan_id = str(body.get("scan_id") or "").strip()
    path = str(body.get("path") or "").strip()
    if not scan_id:
        raise HTTPException(status_code=400, detail="scan_id is required")
    if not path:
        raise HTTPException(status_code=400, detail="path is required")
    active_device_id = _cocoder_require_online_executor(user_id, device_id, "local_disk_scan_delete")
    return await _cocoder_run_local_tool(
        user_id,
        active_device_id,
        "local_disk_scan_delete",
        {"device_id": active_device_id, "scan_id": scan_id, "path": path},
    )


@app.post("/api/cocoder/preview_url")
async def cocoder_preview_url(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """把执行端上的一个非文本文件推到预览 COS 桶，返回可直接 <img>/<video> 用的 HTTPS URL。

    body: { "device_id": str, "path": str }
    返回: { "ok": True, "url", "filename", "mime_type", "size_bytes", "path" } | { "ok": False, "error" }

    产物落 COCODER_PREVIEW/ 独立桶（7 天生命周期），不进聊天附件体系。
    扩展名白名单由执行端 local_file_to_preview_url 强制（.env/.pem 等永远不可能走到这条路）。
    老执行端没有 executor.files.preview_url 能力位 → 这里 400 "missing capabilities"，
    前端据此提示「升级执行端以启用预览」，而不是让用户撞一个 Unknown local tool。
    """
    device_id = str(body.get("device_id") or "").strip()
    path = str(body.get("path") or "")
    if not path:
        raise HTTPException(status_code=400, detail="path is required")
    active_device_id = _cocoder_require_online_executor(
        user_id, device_id, "local_file_to_preview_url"
    )
    return await _cocoder_run_local_tool(
        user_id,
        active_device_id,
        "local_file_to_preview_url",
        {"device_id": active_device_id, "path": path},
    )


# ffprobe 是子进程，且要访问网络 URL：并发闸 + 超时都不能少，否则一串大文件探测能把
# 事件循环的线程池占满。探测本身只读文件头（实测 PNG 0.17s / H.264 mp4 0.39s）。
_COCODER_MEDIA_INFO_SEM = asyncio.Semaphore(4)
_COCODER_MEDIA_INFO_TIMEOUT_S = 12.0


def _cocoder_media_info_url_allowed(url: str) -> bool:
    """URL 必须落在 Cocoder 预览桶的 COCODER_PREVIEW/ 前缀下。

    这不是形式主义：ffprobe 会真的去访问传进来的 URL，不限制就是一个任意 URL 的
    SSRF 出口（内网地址、file:// 之类）。与 /api/preview/trigger 拒绝非 CHAT_FILES /
    DOC_ATTACHMENTS 的 URL 同一套思路。
    """
    try:
        u = urlparse(url)
    except ValueError:
        return False
    if (u.scheme or "").lower() != "https":
        return False
    expected_host = f"{COCODER_PREVIEW_COS_BUCKET}.cos.ap-guangzhou.myqcloud.com"
    if (u.netloc or "").lower() != expected_host:
        return False
    return (u.path or "").lstrip("/").startswith(f"{COCODER_PREVIEW_COS_PREFIX}/")


def _cocoder_run_ffprobe(url: str) -> Dict[str, Any]:
    """对 URL 跑一次 ffprobe，返回归一化的媒体信息 dict（失败返回 {"ok": False, ...}）。"""
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries",
        "format=format_name,format_long_name,duration,bit_rate:"
        "stream=codec_name,codec_long_name,codec_type,profile,width,height,"
        "pix_fmt,color_space,color_range,bits_per_raw_sample,"
        "avg_frame_rate,r_frame_rate,bit_rate,nb_frames,sample_rate,channels",
        "-of", "json",
        url,
    ]
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True,
            timeout=_COCODER_MEDIA_INFO_TIMEOUT_S, check=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "ffprobe 超时"}
    except FileNotFoundError:
        return {"ok": False, "error": "服务端未安装 ffprobe"}
    except OSError as exc:
        return {"ok": False, "error": f"ffprobe 启动失败: {exc}"}
    if out.returncode != 0:
        return {"ok": False, "error": (out.stderr or "ffprobe 失败").strip()[:300]}
    try:
        data = json.loads(out.stdout or "{}")
    except json.JSONDecodeError:
        return {"ok": False, "error": "ffprobe 输出不是合法 JSON"}

    streams: List[Dict[str, Any]] = [cast(Dict[str, Any], s) for s in cast(List[Any], data.get("streams") or []) if isinstance(s, dict)]
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt: Dict[str, Any] = cast(Dict[str, Any], data.get("format")) if isinstance(data.get("format"), dict) else {}

    def _num(v: Any) -> Optional[float]:
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def _fps(raw: Any) -> Optional[float]:
        """'30/1' → 30.0；'0/0'（静态图/未知）→ None。"""
        if not raw or not isinstance(raw, str) or "/" not in raw:
            return None
        a, _, b = raw.partition("/")
        na, nb = _num(a), _num(b)
        if not na or not nb:
            return None
        return round(na / nb, 3)

    # 「是不是真的动态视频」——这条判据下游要用两次，所以随结果一起回传（is_motion）。
    #
    # 关键前提：ffprobe 对**静态图片也返回 codec_type=video 的流**（一张 JPG 会报
    # codec=mjpeg、pix_fmt=yuvj420p，甚至 r_frame_rate=25/1 这种凭空默认值）。
    # 所以「有 video 流」根本不能当作「这是视频」——前端若照着 video 流有没有来决定
    # 显不显示编码/像素格式/码率，一张 JPG 就会摆出一副视频的样子。
    # 判据用 nb_frames>1 或有 duration —— 静态图两者都没有。
    nb_frames = None
    if video:
        try:
            nb_frames = int(cast(Any, video.get("nb_frames")))  # None → TypeError 由下方 except 兜住（保持原语义）
        except (TypeError, ValueError):
            nb_frames = None
    duration = _num(fmt.get("duration"))

    # 判据必须先看**容器**，不能只看 duration/帧数：
    #   · ffmpeg 的 image2 demuxer 会给单帧 JPG 编一个 duration=0.04（= 1 帧 × 假的 25fps），
    #     光看 duration>0 会把每一张 JPG 都判成视频（连帧率都会显示成 25fps）。
    #   · png/webp/bmp 走 *_pipe demuxer，没有 duration —— 躲过一劫纯属侥幸，不能依赖。
    # 静态图容器：image2 / image2pipe / 各种 *_pipe（png_pipe、jpeg_pipe、webp_pipe…）。
    # 再补一条 nb_frames == 1：AVIF/HEIF 这类装在 mp4 系容器里的静态图不会命中上面的名字。
    # GIF 例外地留给帧数/时长判断——它本来就既能静态也能动画，容器名区分不了。
    fmt_name = str(fmt.get("format_name") or "").lower()
    is_still_container = (
        fmt_name in ("image2", "image2pipe")
        or fmt_name.endswith("_pipe")
        or nb_frames == 1
    )
    is_motion = (
        bool(video)
        and not is_still_container
        and ((nb_frames or 0) > 1 or (duration or 0) > 0)
    )

    return {
        "ok": True,
        # 前端据此决定「视频专属字段」显不显示（编码 / 像素格式 / 码率 / 音频轨）。
        # 不能让前端自己按 video 是否为 None 判断——静态图也有 video 流，见上方注释。
        "is_motion": is_motion,
        "container": fmt.get("format_long_name") or fmt.get("format_name") or None,
        "container_short": fmt.get("format_name") or None,
        "duration": duration,
        "bit_rate": _num(fmt.get("bit_rate")),
        "video": (
            {
                "codec": video.get("codec_name") or None,
                "codec_long": video.get("codec_long_name") or None,
                "profile": video.get("profile") or None,
                "width": video.get("width"),
                "height": video.get("height"),
                # 以下四个是「编码/像素层面」的属性，**静态图片同样有意义**（JPEG 的
                # yuvj444p/bt470bg/8bit 是这张图的真实信息），所以不跟 is_motion 绑定，
                # 由前端无条件显示。各格式给的字段不全（PNG 没有 color_space、
                # MP4 没有 color_range…），缺的就是 None，前端空值行整条不渲染。
                "pix_fmt": video.get("pix_fmt") or None,
                "color_space": video.get("color_space") or None,
                "color_range": video.get("color_range") or None,
                "bits_per_raw_sample": video.get("bits_per_raw_sample") or None,
                "fps": _fps(video.get("avg_frame_rate")) or _fps(video.get("r_frame_rate")) if is_motion else None,
                "nb_frames": nb_frames,
                "bit_rate": _num(video.get("bit_rate")),
            }
            if video
            else None
        ),
        "audio": (
            {
                "codec": audio.get("codec_name") or None,
                "sample_rate": audio.get("sample_rate"),
                "channels": audio.get("channels"),
            }
            if audio
            else None
        ),
    }


@app.post("/api/cocoder/media_info")
async def cocoder_media_info(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """对已上传到预览桶的媒体文件跑 ffprobe，返回编码 / 帧率 / 像素格式等深层元数据。

    body: { "url": str }（必须是 /api/cocoder/preview_url 返回的预览桶 URL）
    返回: { "ok": True, container, duration, bit_rate, video:{...}, audio:{...} }
        | { "ok": False, "error" }

    为什么在服务端而不是执行端：执行端没有 ffprobe，也不能假设用户机器装了（不是
    Python 依赖）；而服务端本来就用 ffprobe 跑视频转码流水线，且文件此刻已经在 COS
    上有公网 URL —— ffprobe 直接读 URL 只取文件头，不必下载整个文件。
    前端能自己拿到的（宽高、时长、大小、扩展名）不走这条路，那些是零成本的 DOM 属性。
    """
    url = str(body.get("url") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="url is required")
    if not _cocoder_media_info_url_allowed(url):
        raise HTTPException(
            status_code=400,
            detail="url 不在 Cocoder 预览桶内；拒绝探测",
        )
    async with _COCODER_MEDIA_INFO_SEM:
        return await asyncio.to_thread(_cocoder_run_ffprobe, url)


@app.post("/api/cocoder/git_query")
async def cocoder_git_query(
    body: Dict[str, Any], request: Request,
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """Structured, read-only Git batches; old executors are rejected by capability."""
    device_id = _cocoder_require_online_executor(user_id, str(body.get("device_id") or ""), "local_git_query")
    raw_commands = body.get("cmds")
    if not isinstance(raw_commands, list):
        raise HTTPException(status_code=400, detail="Git query requires 1..64 commands")
    commands = cast(List[Any], raw_commands)
    if not 1 <= len(commands) <= 64:
        raise HTTPException(status_code=400, detail="Git query requires 1..64 commands")
    arguments: Dict[str, Any] = {
        "repo_path": str(body.get("repo_path") or ""), "cmds": commands,
        "refresh_environment": body.get("refresh_environment") is True,
        "use_wsl": body.get("use_wsl") is True,
        "supersede_key": f"{user_id}:" + str(body.get("supersede_key") or "")[:200]
            if body.get("supersede_key") else "",
    }
    return await _cocoder_run_local_tool(user_id, device_id, "local_git_query", arguments,
                                         cancel_on_disconnect=request)


@app.post("/api/cocoder/exec_command")
async def cocoder_exec_command(
    body: Dict[str, Any],
    request: Request,
    user_id: str = Depends(get_current_user_id),
):
    """
    在执行端上跑一条 shell 命令（Cocoder 文件树拖拽移动 mv/Move-Item 专用）。
    body: { "device_id": str, "command": str }
    返回: { "ok": True, "stdout"?, "stderr"?, "exit_code"?, ... } | { "ok": False, "error" }

    本端点也不走 runner。**不做敏感命令拦截，只记审计日志** ——
    实测该端点的正常流量必然命中规则表：gitBatch 收尾的 ``rm -rf /tmp/.cocoder-git-<nonce>``
    命中 rm_delete(high)、Windows 版 gitBatchPs 命中 ps_remove_item(high)、文件树拖拽的
    ``mv`` 命中 move_overwrite(medium)。而 body 不带 cwd、命令里的 /tmp 也不在执行端工作区
    根之下，`_should_skip_local_exec_sensitive_scan` 的 tmp/ 豁免永远不会生效 ——
    硬拦会直接打断 Cocoder 的 git 面板与拖拽移动。留痕交给 _audit_direct_local_exec_command。

    这里直调审计而**不走** ``_sanitize_direct_exec_arguments``：那一步的 ``__`` 键剥离对本端点
    是空转 —— arguments 是服务端自己从 body 的两个标量拼的，调用方塞不进 ``__`` 键。
    （哪天本端点改成透传调用方给的 arguments 字典，就必须先过那道剥离再审计。）
    """
    device_id = str(body.get("device_id") or "").strip()
    command = str(body.get("command") or "")
    if not command.strip():
        raise HTTPException(status_code=400, detail="command is required")
    active_device_id = _cocoder_require_online_executor(user_id, device_id, "local_exec_command")
    arguments = {"device_id": active_device_id, "command": command}
    _audit_direct_local_exec_command(
        user_id=user_id, arguments=arguments, context="cocoder/exec_command"
    )
    return await _cocoder_run_local_tool(
        user_id,
        active_device_id,
        "local_exec_command",
        arguments,
        cancel_on_disconnect=request,
    )


@app.post("/api/cocoder/terminals")
async def cocoder_terminals(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """本对话里 **agent 自己开的、此刻还活着的**交互式终端。

    给「打开 Cocoder 工作区时补同步」用：终端 tab 的可见性今天来自布局桶，而布局桶是**创建
    时刻的快照** —— 关掉工作区会把整个 cocoder 子桶 pop 掉，agent 终端的 PTY 却还在执行端上
    活着（用户看不见、agent 还在用），再打开工作区也回不来。这个端点回答的正是「有哪些该被
    接回 UI」，让可见性由「活着」派生而不是由那一次快照决定。

    body: { "conversation_id": str }
    返回: { "ok": True,
            "terminals": [{device_id, term_id, cwd, buffered_bytes, total_lines, attached, alive}],
            "offline_devices": [device_id, ...],   # 拿不到会话列表的机器（离线/超时），状态未知
            "pruned": int }                        # 顺手从索引里摘掉的已死条目数

    归属来自 Redis 索引（``agent_terminals:{uid}:{cid}``，见 tools.agent_terminal）：执行端的
    session 表不知道自己属于哪个对话，而布局桶里那份归属会随关工作区被清掉。鉴权靠索引 key
    自带 user_id —— 别的用户的终端根本不在这个集合里。
    """
    conversation_id = str(body.get("conversation_id") or "").strip()
    if not conversation_id:
        raise HTTPException(status_code=400, detail="conversation_id is required")
    registered = _agent_terminal.list_conversation_agent_terminals(
        redis_client_user, user_id, conversation_id
    )
    if not registered:
        return {"ok": True, "terminals": [], "offline_devices": [], "pruned": 0}

    by_device: Dict[str, List[str]] = {}
    for item in registered:
        by_device.setdefault(item["device_id"], []).append(item["term_id"])

    async def _list_one(device_id: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        # 软在线判定：离线机器直接跳过，不像 _cocoder_require_online_executor 那样 400 掉整个请求
        #（多台执行端时，一台离线不该让另一台的终端也查不出来）。
        try:
            raw = redis_client_user.get(_executor_record_key(user_id, device_id)) if redis_client_user else None
            if not raw or not _executor_online_state(json.loads(raw)).get("online"):
                return device_id, None
        except Exception:  # noqa: BLE001
            return device_id, None
        return device_id, await _cocoder_run_local_tool(
            user_id, device_id, "local_terminal_list", {"device_id": device_id}
        )

    pairs = await asyncio.gather(*[_list_one(d) for d in by_device])
    # 「谁还活着 / 谁状态未知 / 谁已经死了」是策略，放在 tools.agent_terminal 里当纯函数测。
    verdict = _agent_terminal.reconcile_agent_terminals(registered, dict(pairs))
    pruned = _agent_terminal.prune_conversation_agent_terminals(
        redis_client_user, user_id, conversation_id, verdict["dead"]
    )
    return {
        "ok": True,
        "terminals": verdict["terminals"],
        "offline_devices": verdict["offline_devices"],
        "pruned": pruned,
    }


@app.post("/api/tools/test/stream")
async def test_tool_stream(
    body: Dict[str, Any],
    http_request: Request,
    user_id: str = Depends(get_current_user_id),
) -> StreamingResponse:
    """
    执行单个工具调用并流式返回 SSE（与聊天界面同一套 tool_result_chunk / tool_result 协议）。
    body 同 /api/tools/test。与聊天一致：先发 tool_result_chunk（可含 patches），再 tool_result。
    """
    domain_path = (body.get("domain_path") or "").strip()
    tool_name = (body.get("tool_name") or "").strip()
    if tool_name in ("read_pages", "read_page_subagent"):
        tool_name = "fetch_url_rendered"
        if isinstance(body.get("arguments"), dict) and "summarize" not in body["arguments"]:
            body["arguments"]["summarize"] = True
    elif tool_name in ("fetch_pages_plain_text", "read_page_raw"):
        tool_name = "fetch_url_rendered"
    _arguments_raw = body.get("arguments")
    # 声明为 Dict：下方 event_stream 闭包要读它，isinstance 收窄不进闭包
    arguments: Dict[str, Any] = cast(Dict[str, Any], _arguments_raw) if isinstance(_arguments_raw, dict) else {}
    # 把 body.bound_agent_id 透传给 execute_tool 的 memory_recall 分支
    _test_aid = (body.get("bound_agent_id") or "").strip()
    if _test_aid:
        arguments = {**arguments, "_test_bound_agent_id": _test_aid}

    if not domain_path or not tool_name:
        raise HTTPException(status_code=400, detail="domain_path and tool_name are required")
    if tool_name not in TOOLS_TESTABLE:
        raise HTTPException(status_code=400, detail=f"Tool {tool_name} is not testable via this API")

    # 同 test_tool：本端点不走 runner。门禁放在建 StreamingResponse 之前 —— 一旦开始吐 SSE
    # 就没法再回 409 了。
    arguments = _sanitize_direct_exec_arguments(
        arguments, tool_name=tool_name, context="tools/test/stream", user_id=user_id
    )

    # X-Flops-K-Agent-Wire header → 解 K_agent → 设 contextvar；event_stream 内
    # finally 块兜底 clear（task 结束本来就会消散，这里求 hygiene）
    _kagent_token = _tool_test_setup_kagent_from_header(http_request)

    # 与聊天一致：用当前请求的 Flops 登录凭证调 FlowDoc（工具测试使用虚拟 conversation_id，Redis 中无 flowdoc_auth_header）
    flops_auth_for_tool_test = (http_request.headers.get("Authorization") or "").strip() or None

    INDEX = 0
    # 模拟 LLM 流式输出：将 arguments JSON 分块发送，与真实日志中 args_chunk 类似
    _args_str = json.dumps(arguments, ensure_ascii=False) if isinstance(arguments, dict) else str(arguments or "{}")  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
    _chunk_delay = 0.04  # 秒，每块间隔

    async def _emit_tool_call_streaming():
        """先发送 tool_call_start → 多次 tool_call_delta（arguments 逐块）→ tool_call_ready → tool_call_executing。"""
        import random
        yield f"data: {json.dumps({'type': 'tool_call_start', 'index': INDEX, 'name': tool_name}, ensure_ascii=False)}\n\n"
        await asyncio.sleep(0)
        # 可变长分块，模拟真实 LLM（参考 logs/llm_logs 中 args_chunk 长度不一）
        start = 0
        while start < len(_args_str):
            chunk_len = min(len(_args_str) - start, max(2, int(random.gauss(8, 4))))
            chunk_len = max(1, chunk_len)
            chunk = _args_str[start : start + chunk_len]
            start += chunk_len
            yield f"data: {json.dumps({'type': 'tool_call_delta', 'index': INDEX, 'arguments_delta': chunk}, ensure_ascii=False)}\n\n"
            await asyncio.sleep(_chunk_delay)
        yield f"data: {json.dumps({'type': 'tool_call_ready', 'index': INDEX, 'name': tool_name, 'arguments': _args_str}, ensure_ascii=False)}\n\n"
        await asyncio.sleep(0)
        yield f"data: {json.dumps({'type': 'tool_call_executing', 'index': INDEX}, ensure_ascii=False)}\n\n"
        await asyncio.sleep(0)

    async def event_stream():
        nonlocal domain_path, tool_name, arguments, user_id, INDEX
        try:
            if tool_name == "subagent_list_models":
                catalog = await test_tool(body, http_request, user_id)
                yield f"data: {json.dumps({'type': 'tool_result', 'index': INDEX, 'tool_name': tool_name, 'result': catalog}, ensure_ascii=False)}\n\n"
                return
            # local_* 与 install/invoke skill：与 test_tool 相同经 WS run_tool，可转发执行端流式 chunk
            if tool_name.startswith("local_") or tool_name in ("install_skill_on_executor", "invoke_skill_on_executor"):
                if not redis_client_user:
                    yield f"data: {json.dumps({'type': 'tool_result', 'index': INDEX, 'tool_name': tool_name, 'result': {'success': False, 'error': 'Redis not available for local executor'}}, ensure_ascii=False)}\n\n"
                    return
                requested_executor_id = (arguments.get("device_id") or "").strip()
                if not requested_executor_id:
                    yield f"data: {json.dumps({'type': 'tool_result', 'index': INDEX, 'tool_name': tool_name, 'result': {'success': False, 'error': 'local tool test requires device_id in arguments'}}, ensure_ascii=False)}\n\n"
                    return
                resolved = _resolve_executor_id(user_id, requested_executor_id)
                if not resolved.get("ok"):
                    if resolved.get("reason") == "ambiguous":
                        payload: Dict[str, Any] = {
                            "type": "tool_result",
                            "index": INDEX,
                            "tool_name": tool_name,
                            "result": {
                                "success": False,
                                "error": f"Executor selector '{requested_executor_id}' is ambiguous",
                                "candidates": resolved.get("candidates") or [],
                            },
                        }
                        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                        return
                    payload = {
                        "type": "tool_result",
                        "index": INDEX,
                        "tool_name": tool_name,
                        "result": {
                            "success": False,
                            "error": f"Executor '{requested_executor_id}' is not registered",
                            "available_device_ids": resolved.get("available_device_ids") or [],
                            "available_device_names": resolved.get("available_device_names") or [],
                        },
                    }
                    yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    return
                active_device_id = str(resolved.get("device_id") or "").strip()
                executor_key = _executor_record_key(user_id, active_device_id)
                if not redis_client_user.exists(executor_key):
                    yield f"data: {json.dumps({'type': 'tool_result', 'index': INDEX, 'tool_name': tool_name, 'result': {'success': False, 'error': f'Executor {_executor_offline_display(user_id, active_device_id)} is offline'}}, ensure_ascii=False)}\n\n"
                    return
                try:
                    executor_data: Dict[str, Any] = json.loads(redis_client_user.get(executor_key))
                except Exception:
                    executor_data = {}
                required_caps = _subagent_required_caps(tool_name, arguments)
                executor_caps: List[Any] = cast(List[Any], executor_data.get("capabilities")) if isinstance(executor_data, dict) else []  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
                if not isinstance(executor_caps, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 list
                    executor_caps = []
                missing = [c for c in required_caps if c not in executor_caps]
                if missing:
                    yield f"data: {json.dumps({'type': 'tool_result', 'index': INDEX, 'tool_name': tool_name, 'result': {'success': False, 'error': f'Executor {active_device_id} missing capabilities: {missing}'}}, ensure_ascii=False)}\n\n"
                    return
                # 模拟 LLM 流式：先发 tool_call_start / delta / ready / executing
                async for ev in _emit_tool_call_streaming():
                    yield ev
                task_id = uuid.uuid4().hex
                if tool_name == "install_skill_on_executor":
                    prep = await _flops_prepare_local_install_skill(user_id=user_id, arguments=arguments)
                    if not prep.get("success"):
                        _pe = _skill_install_prep_error_detail(prep.get("error") or "Skill install preparation failed")
                        yield f"data: {json.dumps({'type': 'tool_result', 'index': INDEX, 'tool_name': tool_name, 'result': {'success': False, 'error': _pe}}, ensure_ascii=False)}\n\n"
                        return
                    inner_args = cast(Optional[Dict[str, Any]], prep.get("inner_arguments"))
                    if not isinstance(inner_args, dict):
                        yield f"data: {json.dumps({'type': 'tool_result', 'index': INDEX, 'tool_name': tool_name, 'result': {'success': False, 'error': 'Internal error: missing inner_arguments for skill install'}}, ensure_ascii=False)}\n\n"
                        return
                    run_tool_name = "_flops_install_skill_extract"
                    run_arguments = inner_args
                    timeout_seconds = _tool_wait_timeout_seconds(run_tool_name, inner_args)
                elif tool_name == "invoke_skill_on_executor":
                    slug_ts = _normalize_clawhub_skill_slug(_coalesce_skill_slug_argument(arguments))
                    if not slug_ts:
                        yield f"data: {json.dumps({'type': 'tool_result', 'index': INDEX, 'tool_name': tool_name, 'result': {'success': False, 'error': 'Invalid or missing skill_slug'}}, ensure_ascii=False)}\n\n"
                        return
                    inner_ts: Dict[str, Any] = {"skill_slug": slug_ts}
                    srp_ts = arguments.get("skills_relative_path")
                    if srp_ts is not None and str(srp_ts).strip():
                        inner_ts["skills_relative_path"] = str(srp_ts).strip()
                    run_tool_name = "_flops_invoke_skill_prepare"
                    run_arguments = inner_ts
                    timeout_seconds = _tool_wait_timeout_seconds(run_tool_name, inner_ts)
                else:
                    run_tool_name = tool_name
                    run_arguments = arguments
                    timeout_seconds = _tool_wait_timeout_seconds(tool_name, arguments)
                result_queue: asyncio.Queue[Tuple[str, Any]] = asyncio.Queue()

                def _test_stream_sink(delta: Dict[str, Any]) -> None:
                    result_queue.put_nowait(("chunk", delta))

                async def _run_local_via_ws() -> None:
                    r = await _send_run_tool_and_wait_stream(
                        user_id=user_id,
                        device_id=active_device_id,
                        task_id=task_id,
                        tool_name=run_tool_name,
                        arguments=run_arguments,
                        stream_sink=_test_stream_sink,
                        timeout_seconds=timeout_seconds,
                        conversation_id=FLOPS_TOOL_TEST_INFLIGHT_CONVERSATION_ID,
                    )
                    result_queue.put_nowait(("done", r))

                _run_task = asyncio.create_task(_run_local_via_ws())  # 持引用防 GC；结果经 result_queue 回收
                yield f"data: {json.dumps({'type': 'tool_result_chunk', 'index': INDEX, 'set': {}}, ensure_ascii=False)}\n\n"
                await asyncio.sleep(0)
                while True:
                    x = await result_queue.get()
                    if x[0] == "chunk":
                        yield f"data: {json.dumps(_sse_tool_result_chunk_payload(INDEX, x[1]), ensure_ascii=False)}\n\n"
                    else:
                        _r = x[1]
                        if tool_name == "install_skill_on_executor":
                            _ex = _skill_install_executor_raw_error(_r)
                            if _ex:
                                _, _det = _skill_install_executor_user_message(_ex)
                                _r = {"success": False, "error": _det, "ok": False}
                        yield f"data: {json.dumps({'type': 'tool_result', 'index': INDEX, 'tool_name': tool_name, 'result': _r}, ensure_ascii=False)}\n\n"
                        return
                return

            # 模拟 LLM 流式：先发 tool_call_start / delta / ready / executing
            async for ev in _emit_tool_call_streaming():
                yield ev

            # 非 local_*：execute_tool + 统一 chunk 协议（见文件头 TOOL STREAMING）
            tool_call = SimpleNamespace(
                function=SimpleNamespace(
                    name=tool_name,
                    arguments=_args_str,
                )
            )
            tool_domains = [domain_path]
            conversation_id = "tool-test"

            stream_queue: asyncio.Queue[Optional[Dict[str, Any]]] = asyncio.Queue()

            def _stream_sink(delta: Dict[str, Any]) -> None:
                stream_queue.put_nowait(delta)

            async def _run() -> Any:
                r = await execute_tool(
                    tool_call,
                    tool_domains=tool_domains,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    client_ip=None,
                    stream_sink=_stream_sink,
                    flops_authorization=flops_auth_for_tool_test,
                )
                stream_queue.put_nowait(None)
                return r

            task = asyncio.create_task(_run())
            yield f"data: {json.dumps(_sse_tool_result_chunk_payload(INDEX, {'set': {}}), ensure_ascii=False)}\n\n"
            await asyncio.sleep(0)
            while True:
                delta = await stream_queue.get()
                if delta is None:
                    break
                yield f"data: {json.dumps(_sse_tool_result_chunk_payload(INDEX, delta), ensure_ascii=False)}\n\n"
                await asyncio.sleep(0)
            try:
                result = await task
            except Exception as e:
                result = {"success": False, "error": str(e)}
            yield f"data: {json.dumps({'type': 'tool_result', 'index': INDEX, 'tool_name': tool_name, 'result': result}, ensure_ascii=False)}\n\n"
        except Exception as e:
            logger.exception("tools/test/stream %s.%s failed", domain_path, tool_name)
            yield f"data: {json.dumps({'type': 'tool_result', 'index': INDEX, 'tool_name': tool_name, 'result': {'success': False, 'error': str(e)}}, ensure_ascii=False)}\n\n"
        finally:
            _tool_test_clear_kagent(_kagent_token)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/tools/test/cancel")
async def cancel_tool_test_run(user_id: str = Depends(get_current_user_id)):
    """中断工具测试页进行中的执行端任务：对登记在虚拟会话上的 run_tool 发送 cancel_tool（与对话 /cancel 中的执行端中断一致）。"""
    n = await _executor_cancel_inflight_for_conversation(user_id, FLOPS_TOOL_TEST_INFLIGHT_CONVERSATION_ID)
    return {"ok": True, "executor_cancel_tools_sent": int(n)}


from agent.tools import init_tool_registry

# ── Tool definitions / config + product helpers, split out of the old tool_defs.py ──
# (was: from tools.tool_defs import *  — the wildcard skipped underscore names and left
#  the moved helpers' module globals dangling; now explicit imports + late-bound wiring at startup.)
from agent.tools.tool_defs import (
    ASK_USER_QUESTION_TTL_SECONDS,
    BROWSER_TOOL_NAMES,
    LOCAL_TOOL_CAPABILITY_REQUIREMENTS,
    SENSITIVE_REVIEW_TTL_SECONDS,
    SUBAGENT_SESSION_DEVICE_TTL_SECONDS,
    SUSPENDED_USER_INPUT_TTL_SECONDS,
    SUSPEND_RESUME_USER_INPUT,
)
from agent.conversation_system.message_normalize import (
    _client_chat_message_nonempty,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _extract_flops_refs_from_request_body,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _extract_text_from_message_content,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _normalize_client_chat_message,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    replay_opened_tool_packages_from_messages,
)
from agent.tools.sensitive.review import (
    _get_ask_user_question_key,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _get_sensitive_review_key,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _scan_sensitive_local_exec_command,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _should_skip_local_exec_sensitive_scan,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
)


# ── 归一化决策出口（与下面四个 pending_* 并存，不动旧键）──────────────────────────
# 为什么要这层：挂起的**底座**早已统一（内核 Runtime.mark_session_suspended 把 marker 连 kind
# 一起写进 session 单槽 + apply_resume 按 kind 统一续跑），但**对外消费面**是四套：四个形状各异
# 的 pending_* 键、四条提交路径、四种载荷。于是每个新前端都得把四类各实现一遍 —— 实测 CLI 实现了
# **0 类**（只认一个事件名用来刷状态行，连 safety 都提交不了，那一轮就永远挂着）。
#
# 归一化后 headless 只认一个键：打印 prompt、按 options 让用户选、POST 到 submit.path 即可。
#
# needs 的准确语义是「**直连服务端**提交时调用方须自备的材料」（目标对话 K_conv、目标 agent
# K_agent、批量标题明文）。**经 core 的调用方（CLI / 桌面端）可以忽略它** —— core 持 K_user，
# 这些材料它自己就能解出来并补进 body（见 runtime_service 的四个决策方法）。所以 needs 非空
# 不等于 headless 不能自助；它只约束 Web / Mobile 这类直连端。
#
# prompt / options 由服务端产出：文案集中一处，CLI 才能直接拿去用；图形端仍可用自己更精细的
# 文案（它们读 detail 或旧键），这里只保证存在一份人话兜底。
_PENDING_DECISION_SUBMIT: Dict[str, str] = {
    "sensitive_review": "/api/conversations/{cid}/safety/decision",
    "ask_user_question": "/api/conversations/{cid}/ask/answer",
    "titles_authorization": "/api/conversations/{cid}/access/titles_decision",
    "conversation_access": "/api/conversations/{cid}/access/decision",
}

_APPROVE_REJECT_LABELS: Dict[str, str] = {
    "read": "允许本次读取",
    "send": "允许本次发送",
    "use_agent": "允许使用该 agent",
}


def _norm_decision_options(approve_label: str) -> List[Dict[str, str]]:
    return [
        {"value": "approve", "label": approve_label},
        {"value": "reject", "label": "拒绝"},
    ]


def _build_pending_decision(
    kind: str, conversation_id: str, detail: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """把某一类挂起的旧形状 detail 归一成统一的待决策对象。认不出的 kind 返回 None。"""
    path_tpl = _PENDING_DECISION_SUBMIT.get(kind)
    if not path_tpl:
        return None
    prompt = ""
    options: List[Dict[str, str]] = []
    needs: List[str] = []
    request_id = str(detail.get("request_id") or detail.get("review_id") or "").strip()

    if kind == "sensitive_review":
        _cmd = str(detail.get("command") or "").strip()
        _rv_raw = detail.get("review")
        _rv: Dict[str, Any] = cast(Dict[str, Any], _rv_raw) if isinstance(_rv_raw, dict) else {}
        _reason = str(_rv.get("reason") or "").strip()
        prompt = "这个对话里的 agent 想执行一个高风险操作，需要你确认。"
        if _cmd:
            prompt += f"\n操作：{_cmd}"
        if _reason:
            prompt += f"\n安全检察员的判断：{_reason}"
        options = _norm_decision_options("允许执行")
    elif kind == "ask_user_question":
        _qs = detail.get("questions")
        _qlist = cast(List[Any], _qs) if isinstance(_qs, list) else []
        prompt = (
            f"这个对话里的 agent 有 {len(_qlist)} 个问题等你选择。"
            if len(_qlist) != 1 else "这个对话里的 agent 有一个问题等你选择。"
        )
        _fd: Dict[str, Any] = (
            cast(Dict[str, Any], _qlist[0]) if _qlist and isinstance(_qlist[0], dict) else {}
        )
        if _fd:
            _qt = str(_fd.get("question") or _fd.get("header") or "").strip()
            if _qt:
                prompt += f"\n{_qt}"
            _opts = _fd.get("options")
            if len(_qlist) == 1 and isinstance(_opts, list):
                for _o in cast(List[Any], _opts):
                    _lbl = (
                        str(cast(Dict[str, Any], _o).get("label") or "").strip()
                        if isinstance(_o, dict) else str(_o).strip()
                    )
                    if _lbl:
                        options.append({"value": _lbl, "label": _lbl})
        # answers 是自由文本/标签拼接，没有 approve/reject 语义；多题时交给 detail.questions。
    elif kind == "titles_authorization":
        _n = int(detail.get("count") or 0)
        prompt = (
            f"这个对话里的 agent 想列出你的对话来定位，其中 {_n} 个是加密对话、标题服务端看不到。"
            "同意后才会用你的密钥把这些标题解出来交给它（只给标题、不含内容）。"
        )
        options = _norm_decision_options("允许解密标题")
        needs = ["titles"]
    elif kind == "conversation_access":
        _action = str(detail.get("action") or "read").strip()
        _tgt = str(detail.get("target_conversation_id") or "").strip()
        _reason2 = str(detail.get("reason") or "").strip()
        if _action == "use_agent":
            prompt = "这个对话里的 agent 想用另一个加密 agent 的身份新开一个子对话。"
        elif _action == "send":
            prompt = "这个对话里的 agent 想给另一条对话发消息并让它跑起来。"
        else:
            prompt = "这个对话里的 agent 想读取另一条加密对话的内容。"
        prompt += "那把密钥只有你手里有，服务端解不开 —— 同意后客户端才会把它交出去（一次性，10 分钟内有效）。"
        if _tgt:
            prompt += f"\n目标对话：{_tgt}"
        if _reason2:
            prompt += f"\n理由：{_reason2}"
        options = _norm_decision_options(_APPROVE_REJECT_LABELS.get(_action, "允许"))
        if bool(detail.get("need_conv_key", True)):
            needs.append("target_k_conv")
        if bool(detail.get("need_agent_key", False)):
            needs.append("target_k_agent")

    return {
        "kind": kind,
        "request_id": request_id,
        "tool_call_id": str(detail.get("tool_call_id") or ""),
        "tool_name": str(detail.get("tool_name") or ""),
        "prompt": prompt,
        "options": options,
        "needs": needs,
        # 经 core 的调用方（CLI / 桌面端）不必自备 needs 里的材料，core 会解并补进 body。
        "core_autofills_needs": True,
        "submit": {"path": path_tpl.format(cid=conversation_id), "method": "POST"},
        # 该 kind 的原始载荷（= 对应旧键内容），供需要细节的图形端用，免得再读一遍旧键。
        "detail": detail,
    }


def _project_pending_interaction(out: Dict[str, Any], user_id: str, conversation_id: str) -> None:
    """把当前挂起态投影进会话读响应（GET 全量 + /meta 共用），供客户端刷新/服务重启后重建可点的
    内嵌确认卡——awaiting 态只活在挂起标记 + redis 请求记录里，历史 messages 渲染不出这些卡。
    四类统一：敏感审核 / ask_user_question / 批量标题授权 / 档 B 对话访问授权。全轻量 redis 读。"""
    if not SUSPEND_RESUME_USER_INPUT:
        return
    try:
        _mk = _get_pending_user_interaction(user_id, conversation_id)
    except Exception:
        _mk = None
    if not _mk:
        return
    kind = str(_mk.get("kind") or "")
    try:
        if kind == "sensitive_review":
            _rid = str(_mk.get("review_id") or "").strip()
            _rraw = redis_client_user.get(_get_sensitive_review_key(user_id, conversation_id, _rid))  # pyright: ignore[reportOptionalMemberAccess] —— 请求处理期 redis_client_user 必已注入（startup 接线）
            _rv: Optional[Dict[str, Any]] = json.loads(_rraw) if _rraw else None
            if isinstance(_rv, dict) and _rv.get("status") == "pending":
                if "protected_interaction_ciphertext" in _rv:
                    out["protected_pending_interaction"] = {"kind": kind, "record": _rv,
                        "purpose": "review:" + _rid, "tool_call_id": _mk.get("tool_call_id"),
                        "tool_name": _mk.get("tool_name")}
                    return
                out["pending_safety_review"] = {
                    "review_id": _rid,
                    "tool_call_id": str(_mk.get("tool_call_id") or ""),
                    "tool_name": str(_mk.get("tool_name") or ""),
                    "command": _rv.get("command"),
                    "cwd": _rv.get("cwd"),
                    "review": {
                        "decision": _rv.get("decision"),
                        "reason": _rv.get("reason"),
                        "advice": _rv.get("advice"),
                        "matched_rules": _rv.get("matched_rules"),
                    },
                }
        elif kind == "ask_user_question":
            _araw = redis_client_user.get(_get_ask_user_question_key(user_id, conversation_id))  # pyright: ignore[reportOptionalMemberAccess] —— 同上
            _av: Optional[Dict[str, Any]] = json.loads(_araw) if _araw else None
            if isinstance(_av, dict) and _av.get("status") == "pending":
                if "protected_interaction_ciphertext" in _av:
                    out["protected_pending_interaction"] = {"kind": kind, "record": _av,
                        "purpose": "questions", "tool_call_id": _mk.get("tool_call_id"),
                        "tool_name": _mk.get("tool_name")}
                    return
                _aq = _av.get("questions")
                if not (isinstance(_aq, list) and _aq):
                    _aq = _mk.get("questions")
                out["pending_ask_user_question"] = {
                    "tool_call_id": str(_mk.get("tool_call_id") or ""),
                    "tool_name": str(_mk.get("tool_name") or "ask_user_question"),
                    "questions": _aq,
                }
        elif kind == "titles_authorization":
            _trid = str(_mk.get("titles_request_id") or "").strip()
            _traw = redis_client_user.get(_conv_titles_req_key(user_id, _trid))  # pyright: ignore[reportOptionalMemberAccess] —— 同上
            _tr: Optional[Dict[str, Any]] = json.loads(_traw) if _traw else None
            if isinstance(_tr, dict) and _tr.get("status") == "pending":
                _tids: Any = _tr.get("target_ids") or []
                out["pending_titles_authorization"] = {
                    "request_id": _trid,
                    "tool_call_id": str(_mk.get("tool_call_id") or ""),
                    "tool_name": str(_mk.get("tool_name") or "list_conversations"),
                    "requester_conversation_id": str(_tr.get("requester_conversation_id") or conversation_id),
                    "target_ids": _tids,
                    "count": len(cast(List[Any], _tids)) if isinstance(_tids, list) else 0,
                }
        elif kind == "conversation_access":
            _arid = str(_mk.get("access_request_id") or "").strip()
            _araw2 = redis_client_user.get(_conv_access_req_key(user_id, _arid))  # pyright: ignore[reportOptionalMemberAccess] —— 同上
            _ar: Optional[Dict[str, Any]] = json.loads(_araw2) if _araw2 else None
            if isinstance(_ar, dict) and _ar.get("status") == "pending":
                out["pending_conversation_access"] = {
                    "request_id": _arid,
                    "tool_call_id": str(_mk.get("tool_call_id") or ""),
                    "tool_name": str(_mk.get("tool_name") or "request_conversation_access"),
                    "requester_conversation_id": str(_ar.get("requester_conversation_id") or conversation_id),
                    "target_conversation_id": str(_ar.get("target_conversation_id") or ""),
                    "reason": _ar.get("reason") or "",
                    # send 写授权（subagent_continue）vs read 读授权（subagent_get_session /
                    # request_conversation_access）：仅供前端切文案，重载后仍显示对的那套。
                    "action": (
                        "use_agent" if _ar.get("mode") == "use_agent"
                        else ("send" if _ar.get("mode") == "send" else "read")
                    ),
                    # 刷新/重启后恢复出来的授权卡，同样要知道本次该解哪几把钥，否则点允许又少带
                    # target_k_agent_wire（老请求无此字段 → 按历史语义只要 conv 钥）。
                    "need_conv_key": bool(_ar.get("need_conv_key", True)),
                    "need_agent_key": bool(_ar.get("need_agent_key", False)),
                    "target_agent_id": str(_ar.get("target_agent_id") or ""),
                }
        # 归一化出口：从上面刚落的那个旧键派生，不再读一次 redis，也天然继承"status==pending"门禁。
        # 挂起槽是单数（内核 marker 写 session 单字段），所以这里是单对象而非数组。
        _legacy_key = {
            "sensitive_review": "pending_safety_review",
            "ask_user_question": "pending_ask_user_question",
            "titles_authorization": "pending_titles_authorization",
            "conversation_access": "pending_conversation_access",
        }.get(kind)
        if _legacy_key:
            _d = out.get(_legacy_key)
            if isinstance(_d, dict):
                _nd = _build_pending_decision(kind, conversation_id, cast(Dict[str, Any], _d))
                if _nd is not None:
                    out["pending_decision"] = _nd
    except Exception:
        pass
from agent.tools.executor_memory import (
    _load_executor_memory,
    _record_executor_memory_success,
)
from agent.tools.skill_install_paths import (
    coalesce_slug_argument as _coalesce_skill_slug_argument,
    default_install_relative as _flops_default_skill_install_relative,
    github_archive_zip_url as _flops_github_archive_zip_url,
    install_relative_path_ok as _flops_skills_install_relative_path_ok,
    native_slug_install_conflict,
    normalize_skill_md_relative as _normalize_skill_md_relative_for_slug,
    parse_github_install_url as _flops_parse_github_skill_install_url,
)


def _check_native_slug_conflict_for_install(*, slug: str, extract_rel: str):
    return native_slug_install_conflict(
        slug=slug, extract_rel=extract_rel,
        is_native_slug=agent.skill_system.native.is_native_slug,
    )


from agent.tools.skill_transfer import (
    empty_source_refusal,
    global_skill_record,
    impure_skill_refusal,
    read_succeeded,
    reserved_name_refusal,
    source_body,
    storage_unavailable_refusal,
    transfer_success_payload,
    unreadable_source_refusal,
    write_failed_refusal,
)
from agent.tools.executor_tool_prep import (
    filter_overlay_packages,
    invoke_skill_success_payload,
    invoke_skill_inner_args,
    is_failed_result,
    missing_slug_refusal,
    subagent_session_busy_refusal,
    subagent_session_live_task,
    subagent_untranslatable_refusal,
)
from agent.tools.executor_target import (
    ambiguous_target_refusal,
    bound_device_is_offline,
    bound_device_offline_refusal,
    browser_device_required_refusal,
    no_target_refusal,
    pick_active_device,
    session_owner_routing,
    unresolved_selector_refusal,
)
from agent.tools.executor_directory import (
    device_display_name,
    list_owned_devices,
    load_owned_device,
    save_device,
    validate_device_name,
)
from agent.tools import executor_sharing as _xshare
from agent.tools.executor_reconcile import (
    dead_tasks_from_snapshot,
    parse_snapshot_task_ids,
    pending_death_deadline,
    should_reconcile_disconnected,
)
from subsystems.admin_system.api import _litellm_nonstream_message_content  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
from agent.conversation_system.request_intent import ChatRequest, parse_chat_request
from agent.conversation_system.request_keys import (
    unwrap_request_keys,
)
from agent.tools.executor_routing import (
    _executor_drain_inflight_for_conversation,
    _executor_register_inflight,
    _bound_executor_id_from_conversation,
    _executor_online_state,
    _executor_unregister_inflight,
    _list_online_local_executors,
    _has_local_tool_default_target,
    _list_registered_local_executors,
    _online_executor_device_ids,
    _resolve_executor_id,
)
from agent.tools.local_exec_command import (
    TOOL_TIMEOUT_CAP_SECONDS,
    TOOL_TIMEOUT_LLM_DEFAULT_SECONDS,
    _LOCAL_EXEC_CONDA_CAPABILITY,
    _executor_effective_timeout_seconds_local_exec,
    _LOCAL_EXEC_WSL_CAPABILITY,
    _detect_executor_os_kind,
    _executor_supports_env_profile,
    _server_local_exec_invokes_cmd_exe,
    _server_local_exec_self_daemonizes,
    _validate_local_exec_env_profile_args,
    _wrap_local_exec_command_with_env_profile,
)
from agent.conversation_system.title_agent import (
    _suggest_conversation_title_sync,  # pyright: ignore[reportUnusedImport] —— 供 backend/tests/server_golden_harness.py 以 server.<name> monkeypatch
)
from agent.tools.tool_routing import (
    SUBAGENT_TOOL_NAMES,
    SUBAGENT_TYPES,
    _is_local_executor_routed_tool,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _required_domain_for_local_executor_tool,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _subagent_agent_type,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _subagent_required_caps,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _subagent_track,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    _subagent_translate_to_executor,  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    validate_subagent_track,
    validate_subagent_title,
)

import agent.tools as tools
# ── Late-bound wiring ──
tools.redis_client_user = redis_client_user
tools.read_image_handler = read_image_handler
tools.get_lunar_calendar_handler = get_lunar_calendar_handler
tools.memory_recall_handler = memory_recall_handler

init_tool_registry()


# ---------------------------------------------------------------------------
# Refactor 1 —— 统一签名工具 adapter（产品层）。每个 adapter 逐字搬自 execute_tool
# 历史 per-tool 分支，签名统一为 (arguments, ctx)；协议字段从 ctx 取，业务 handler /
# helper 仍在本产品仓库内直接引用。dispatcher 命中 _uhandler 即走这里，行为不变。
# 分组迁移：general → flowtask → flowdoc → 4 个 helper-dependent；迁完删空 elif 链。
# ── general tools ──────────────────────────────────────────────────────────
async def _u_select_default_executor_for_current_session(arguments: Dict[str, Any], ctx: ToolContext):
    raw_ex = (arguments.get("device_id") if isinstance(arguments, dict) else None)  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    return await select_default_executor_for_current_session_handler(raw_ex, ctx.user_id, ctx.conversation_id)  # pyright: ignore[reportArgumentType] —— handler 实际接受 None（需在 tools/navigation 侧标 Optional）


async def _u_get_current_time(arguments: Dict[str, Any], ctx: ToolContext):
    return await get_current_time_handler()


async def _u_get_moon_phase(arguments: Dict[str, Any], ctx: ToolContext):
    if isinstance(arguments, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
        year = arguments.get("year")
        month = arguments.get("month")
        day = arguments.get("day")
        try:
            year = int(year) if year is not None else None
            month = int(month) if month is not None else None
            day = int(day) if day is not None else None
        except (ValueError, TypeError):
            year = month = day = None
    else:
        year = month = day = None
    return await get_moon_phase_handler(year, month, day)  # pyright: ignore[reportArgumentType] —— handler 实际接受 None（需在 tools/general 侧标 Optional）


async def _u_get_weather(arguments: Dict[str, Any], ctx: ToolContext):
    if isinstance(arguments, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
        city = arguments.get("city")
        latitude = arguments.get("latitude")
        longitude = arguments.get("longitude")
        start_date = arguments.get("start_date")
        end_date = arguments.get("end_date")
        include_current = arguments.get("include_current")
        daily = arguments.get("daily")
        hourly = arguments.get("hourly")
        daily_variables = arguments.get("daily_variables")
        hourly_variables = arguments.get("hourly_variables")
    else:
        city = latitude = longitude = start_date = end_date = None
        include_current = daily = hourly = daily_variables = hourly_variables = None
    return await get_weather_handler(
        city=city,
        latitude=latitude,
        longitude=longitude,
        client_ip=ctx.client_ip,
        start_date=start_date,
        end_date=end_date,
        include_current=include_current,
        daily=daily,
        hourly=hourly,
        daily_variables=daily_variables,
        hourly_variables=hourly_variables,
    )


async def _u_get_lunar_calendar(arguments: Dict[str, Any], ctx: ToolContext):
    if isinstance(arguments, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
        solar_date = arguments.get("solar_date")
        lunar_year = arguments.get("lunar_year")
        lunar_month = arguments.get("lunar_month")
        lunar_day = arguments.get("lunar_day")
        leap_month = arguments.get("leap_month")
        festival = arguments.get("festival")
        festival_year = arguments.get("festival_year")
    else:
        solar_date = lunar_year = lunar_month = lunar_day = leap_month = festival = festival_year = None
    return await get_lunar_calendar_handler(
        solar_date=solar_date,
        lunar_year=lunar_year,
        lunar_month=lunar_month,
        lunar_day=lunar_day,
        leap_month=leap_month,
        festival=festival,
        festival_year=festival_year,
    )


async def _u_memory_recall(arguments: Dict[str, Any], ctx: ToolContext):
    q = ""
    u = ""
    _offset = 0
    _explicit_aid = ""
    if isinstance(arguments, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
        q = str(arguments.get("query") or "").strip()
        u = str(arguments.get("url") or "").strip()
        try:
            _offset = int(arguments.get("offset") or 0)
        except (TypeError, ValueError, OverflowError):
            _offset = 0
        # 工具测试页透传的 bound_agent_id（test endpoint 写进来）；pop 掉避免泄漏到 handler 实参
        _explicit_aid = str(arguments.pop("_test_bound_agent_id", "") or "").strip()
    main_model_id = get_conversation_model(ctx.user_id, conversation_id=ctx.conversation_id)
    _bound_override = ""
    if ctx.conversation_id in ("tool-test", FLOPS_TOOL_TEST_INFLIGHT_CONVERSATION_ID):
        if _explicit_aid:
            _bound_override = _explicit_aid
        else:
            try:
                from agent.identity_system.storage import (
                    ensure_user_has_at_least_one_agentf_soul,
                    list_agentf_soul_agent_ids,
                )
                ensure_user_has_at_least_one_agentf_soul(redis_client_user, ctx.user_id)
                _ids = list_agentf_soul_agent_ids(redis_client_user, ctx.user_id) or []
                _bound_override = _ids[0] if _ids else "default"
            except Exception:
                _bound_override = "default"
    return await memory_recall_handler(
        query=q,
        url=u,
        user_id=ctx.user_id,
        conversation_id=ctx.conversation_id,
        main_model_id=main_model_id,
        redis_client=redis_client_user,
        bound_agent_id_override=_bound_override,
        offset=_offset,
    )


async def _u_read_image(arguments: Dict[str, Any], ctx: ToolContext):
    _ri_url = ""
    _ri_q = ""
    if isinstance(arguments, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
        _ri_url = str(arguments.get("url") or "").strip()
        _ri_q = str(arguments.get("question") or "").strip()
    _ri_main_model = get_conversation_model(ctx.user_id, conversation_id=ctx.conversation_id)
    return await read_image_handler(
        url=_ri_url,
        question=_ri_q,
        user_id=ctx.user_id,
        conversation_id=ctx.conversation_id,
        main_model_id=_ri_main_model,
    )


for _dom, _name, _adapter in [
    ("/tools", "select_default_executor_for_current_session", _u_select_default_executor_for_current_session),
    ("/tools/general", "get_current_time", _u_get_current_time),
    ("/tools/astro", "get_moon_phase", _u_get_moon_phase),
    ("/tools/general", "get_weather", _u_get_weather),
    ("/tools/general", "get_lunar_calendar", _u_get_lunar_calendar),
    ("/tools", "memory_recall", _u_memory_recall),
    ("/tools", "read_image", _u_read_image),
]:
    register_unified_handler(_dom, _name, _adapter)


# ── 跨对话访问工具（list_conversations / request_conversation_access）──────────────
# 把其他 Flops 对话当作可访问/可委托候选。档 A（免授权）：自己 spawn 的加密子对话（父镜像 key）
# 或自己的明文对话，直接读；档 B（需授权）：他人/无凭据加密对话 → 授权桥（工作包 3）。
def _read_conversation_with_kconv(
    user_id: str, conversation_id: str, kconv: Optional[bytes], *, limit: int = 20,
    include_full_messages: bool = False,
    rounds_mode: bool = False, limit_rounds: int = 1,
    before_round_index: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """读一个对话的尾部内容。kconv 非空 → 用它**显式**解密消息/标题；kconv 为空 → 明文对话直接读。
    这是「读外部对话」核心 helper，档 A 与档 B 共用。

    关键：**不走** hybrid_store.load_merged_conversation —— 它按 `get_active_kconv()` 的 ambient
    K_conv（= 调用方本对话 A 的 key）解目标消息，对外部对话 D 必然用错 key → 失败产 sentinel 且
    剥掉 content_ciphertext，后续再用正确 key 也无从解。改走底层 raw 载入（get_conv_messages 返回
    原始密文、不过加密视图）+ 本函数显式用传入的目标 kconv 解密。全程不碰全局 contextvar。"""
    try:
        conv = hybrid_store.get_conversation(conversation_id)
    except Exception:
        conv = None
    if not conv or (user_id and conv.get("user_id") != user_id):
        return None
    # hybrid_store keeps product metadata nested; active run markers live in the
    # current user's root metadata, not the SQLite conversation row.
    _view_meta: Dict[str, Any] = {**(conv.get("meta") or {}), **conv}
    _is_research_view = _view_meta.get("subagent_kind") == "grok" and _view_meta.get("purpose") == "x_research"
    if _is_research_view and redis_client_user is not None:
        _view_meta.update(json.loads(redis_client_user.get(f"conversation:{user_id}:{conversation_id}") or "{}"))
    lim = max(1, min(int(limit or 20), 100))
    round_meta: Optional[Dict[str, Any]] = None
    total_msg_count: int = 0
    tail: List[Dict[str, Any]] = []
    _use_bounded_sql = (
        getattr(hybrid_store.get_conv_messages, "__module__", "")
        == "agent.conversation_system.data.hybrid_store"
    )
    if rounds_mode:
        lr = max(1, min(int(limit_rounds or 1), 50))
        bri_int: Optional[int] = None
        if before_round_index is not None:
            try:
                bri_int = int(before_round_index)
            except (TypeError, ValueError):
                bri_int = None
        if _use_bounded_sql:
            try:
                from agent.conversation_system.data import message as _msg_data
                tail, round_meta, total_msg_count = _msg_data.load_rounds_window_raw(
                    conversation_id,
                    limit_rounds=lr,
                    before_round_index=bri_int,
                    owner_id=user_id,
                )
            except Exception:
                _use_bounded_sql = False
        if not _use_bounded_sql:
            try:
                raw_messages = hybrid_store.get_conv_messages(conversation_id)
            except Exception:
                raw_messages = []
            total_msg_count = len(raw_messages)
            disp = [
                m for m in raw_messages
                if isinstance(m, dict) and not (m.get("isMeta") or m.get("is_meta"))  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：历史消息未必是 dict
            ]
            starts = [j for j, m in enumerate(disp) if str(m.get("role") or "") == "user"]
            if not starts or starts[0] != 0:
                starts = [0] + [s for s in starts if s != 0]
            total_rounds = len(starts)
            end_round = max(0, min(bri_int, total_rounds)) if bri_int is not None else total_rounds
            start_round = max(0, end_round - lr)
            msg_start = starts[start_round] if start_round < total_rounds else len(disp)
            msg_end = starts[end_round] if end_round < total_rounds else len(disp)
            tail = disp[msg_start:msg_end]
            round_meta = {
                "total_rounds": total_rounds,
                "round_start_index": start_round,
                "round_end_index": max(start_round, end_round - 1),
                "has_more": start_round > 0,
            }
    else:
        if _use_bounded_sql:
            try:
                from agent.conversation_system.data import message as _msg_data
                tail = hybrid_store.get_conv_messages(conversation_id, tail_limit=lim)
                head = _msg_data.load_head_state(conversation_id, owner_id=user_id)
                total_msg_count = (
                    head.canonical_count
                    if head is not None
                    else _msg_data.count_canonical_messages(conversation_id, owner_id=user_id)
                )
            except Exception:
                _use_bounded_sql = False
        if not _use_bounded_sql:
            try:
                raw_messages = hybrid_store.get_conv_messages(conversation_id)
            except Exception:
                raw_messages = []
            total_msg_count = len(raw_messages)
            tail = raw_messages[-lim:]
    out_msgs: List[Dict[str, Any]] = []
    full_msgs: List[Dict[str, Any]] = []
    for m in tail:
        if not isinstance(m, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：历史消息未必是 dict
            continue
        mm = m
        if kconv is not None:
            try:
                from agent.conversation_system.message_crypto import decrypt_message_for_use
                mm = decrypt_message_for_use(m, kconv)  # 用**目标**对话的 key 显式解
            except Exception:
                mm = m
        if mm.get("isMeta"):
            continue
        out_msgs.append({
            "role": mm.get("role"),
            "content": _extract_text_from_message_content(mm.get("content") or "")[:4000],
        })
        # 富消息投影（客户端「查看对话」弹窗用普通对话渲染器展示，普通对话转换器 rawMessagesToLocal
        # 需要这些原始字段才能重建工具卡/思考块/run 分组）：保留原始 OpenAI 结构。
        #  - content 原样（str 或多模态 list）；tool_calls/tool_call_id → 工具卡
        #  - reasoning_content/thinking/reasoning(+reasoning_seconds) → assistant 思考块（缺则弹窗看不到思考）
        #  - run_id → 按 run 分组气泡；kind/arrival → task_event / 用户穿插的内联块
        if include_full_messages:
            def _cap20k(v: Any) -> Any:
                return v[:20000] if not _is_research_view and isinstance(v, str) and len(v) > 20000 else v
            _fm: Dict[str, Any] = {"role": mm.get("role"), "content": _cap20k(mm.get("content"))}
            for _pk in ("tool_calls", "tool_call_id", "run_id", "reasoning_seconds", "kind", "arrival"):
                if mm.get(_pk) is not None:
                    _fm[_pk] = mm.get(_pk)
            for _rk in ("reasoning_content", "thinking", "reasoning"):
                if mm.get(_rk) is not None:
                    _fm[_rk] = _cap20k(mm.get(_rk))
            if isinstance(mm.get("metadata"), dict):
                _fm["metadata"] = mm.get("metadata")
                if _is_research_view or cast(Dict[str, Any], mm["metadata"]).get("x_research_usage") is not None:
                    from agent.llm_system.responses_metadata import project_research_display
                    _fm["metadata"] = project_research_display(cast(Dict[str, Any], mm["metadata"]), k_conv=kconv,
                        message=mm if _is_research_view else None, user_id=user_id,
                        model=str(_view_meta.get("model") or ""))
            full_msgs.append(_fm)
    title = conv.get("title")
    if kconv is not None and conv.get("title_ciphertext"):
        try:
            title = _dec_field_ct(conv["title_ciphertext"], kconv)
        except Exception:
            pass
    result: Dict[str, Any] = {
        "conversation_id": conversation_id,
        "title": title,
        "message_count": int(total_msg_count or 0),
        "returned": len(out_msgs),
        "messages": out_msgs,
    }
    if include_full_messages:
        _live_run_id = str(_view_meta.get("active_chat_v2_run_id") or "")
        if (_chatv2_store is not None and _is_research_view and before_round_index is None and _live_run_id
                and not any(m.get("role") == "assistant" and m.get("run_id") == _live_run_id for m in full_msgs)):
            _live_meta = _chatv2_store.get_meta(_live_run_id)
            if (_live_meta is not None and _live_meta.user_id == user_id
                    and _live_meta.conversation_id == conversation_id):
                from agent.conversation_system.x_research_view import live_message
                _live_message = live_message(_chatv2_store.buffer_range(_live_run_id), run_id=_live_run_id,
                                             encrypted=bool(conv.get("encrypted")), k_conv=kconv)
                if _live_message is not None:
                    full_msgs.append(_live_message)
        result["messages_full"] = full_msgs
    if round_meta is not None:
        result.update(round_meta)
    return result


# 批量标题解密授权（list_conversations 触发）相关常量
_TITLE_PLAIN_CACHE_TTL = 300          # 解密后标题明文缓存 5min（也兼作"近 5min 已授权免重弹"）
_TITLES_REQ_TTL = 7 * 24 * 3600       # 授权请求记录 7d
_TITLES_REQ_DEDUP_TTL = 120           # 同一发起方 120s 内不重复弹窗
# 一次最多解密多少个加密标题。原为 50（防旧「逐条 fetch meta」路径的 50 次网络往返）；改批量本地解密
# 后（K_user 一次解全部、毫秒级），提到 200 = 与 list 的 limit 上限对齐，让一次授权把**当前显示列表里
# 全部隐藏标题**都解出来，而不是只解任意 50 个（用户 216 个隐藏对话时，50 上限=大部分留密文的根因）。
_TITLES_MAX_BATCH = 200               # 一次最多请求解密的加密标题数（与 list limit 上限对齐）


async def _flops_list_conversations_or_authorize_titles(
    *, user_id: str, requester_conversation_id: str,
    keyword: str = "", encrypted_only: bool = False,
    want_titles: bool = True, limit: int = 50,
) -> Dict[str, Any]:
    """列全量 Flops 对话（把任意对话当可编排候选）；加密标题不可见时走挂起式批量解密授权。
    list_conversations 与 subagent_find_sessions(agent_type=flops, scope=all) 共用这条路径
    （S-align 期二收敛）。有隐藏标题时返回 status=titles_presented，由 flops_runner.after_execute
    据此真挂起本轮，等用户在客户端点 允许/拒绝 → 续起 run 据决策重建列表。"""
    limit = max(1, min(int(limit or 50), 200))
    keyword = str(keyword or "").strip().lower()
    enc_only = bool(encrypted_only)
    if not redis_client_user:
        return {"success": False, "error": "storage unavailable"}

    def _collect_list_rows_sync() -> Tuple[List[Dict[str, Any]], Dict[str, str], Dict[str, Dict[str, str]]]:
        assert redis_client_user is not None
        try:
            raw_ids = redis_client_user.smembers(f"conversations:{user_id}") or []
        except Exception:
            raw_ids = []
        cids: List[str] = []
        for m in raw_ids:
            cid = m.decode("utf-8") if isinstance(m, (bytes, bytearray)) else str(m)
            if cid:
                cids.append(cid)

        # Batch MGET conversation root metas instead of M serial Redis GET round-trips.
        raw_metas: List[Any] = []
        for start in range(0, len(cids), 500):
            batch_keys = [f"conversation:{user_id}:{c}" for c in cids[start : start + 500]]
            try:
                raw_metas.extend(redis_client_user.mget(batch_keys))
            except Exception:
                for bk in batch_keys:
                    try:
                        raw_metas.append(redis_client_user.get(bk))
                    except Exception:
                        raw_metas.append(None)

        # Decrypt requester's authorized_conversations and spawner child maps ONCE outside the M-iteration loop.
        from agent.crypto_system.crypto_context import get_active_kconv
        ambient_kconv = get_active_kconv()
        req_auth_map: Dict[str, str] = {}
        req_scopes: Dict[str, Any] = {}
        if ambient_kconv is not None:
            try:
                req_meta = _conversation_grants.authoritative_meta(
                    redis_client_user, user_id, requester_conversation_id,
                )
                req_auth_map = _conversation_grants.credential_map(req_meta, ambient_kconv)
                scopes_raw = req_meta.get("authorized_conversation_scopes", {})
                if isinstance(scopes_raw, dict):
                    req_scopes = cast(Dict[str, Any], scopes_raw)
            except Exception:
                req_auth_map = {}
                req_scopes = {}
        spawner_children_cache: Dict[str, Dict[str, str]] = {}

        def _cached_child_kconv(child_id: str, child_meta: Dict[str, Any]) -> Optional[bytes]:
            if ambient_kconv is None:
                return None
            parent = str(child_meta.get("k_conv_parent") or "").strip()
            if not parent:
                return None
            cmap = spawner_children_cache.get(parent)
            if cmap is None:
                try:
                    cmap = _read_spawner_children_map(user_id, parent, ambient_kconv)
                except Exception:
                    cmap = {}
                spawner_children_cache[parent] = cmap
            b64 = cmap.get(child_id)
            if not b64:
                return None
            try:
                return base64.b64decode(b64)
            except Exception:
                return None

        def _cached_auth_kconv(target_id: str) -> Optional[bytes]:
            if ambient_kconv is None or target_id not in req_auth_map:
                return None
            allowed = req_scopes.get(target_id, ["read", "send"])
            if not isinstance(allowed, list) or "read" not in allowed:
                return None
            try:
                val = base64.b64decode(req_auth_map[target_id], validate=True)
                return val if len(val) == 32 else None
            except Exception:
                return None

        out_rows: List[Dict[str, Any]] = []
        out_authz: Dict[str, str] = {}
        out_hidden_crypto: Dict[str, Dict[str, str]] = {}
        for cid, raw in zip(cids, raw_metas):
            try:
                meta: Dict[str, Any] = json.loads(raw) if raw else {}
            except Exception:
                meta = {}
            if not isinstance(meta, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
                continue
            encrypted = bool(meta.get("encrypted"))
            if enc_only and not encrypted:
                continue
            title_hidden = encrypted and bool(meta.get("title_ciphertext"))
            title_plain = None if title_hidden else meta.get("title")
            title_source = "plain"
            # 与读取正文使用同一凭证来源：自己的钥/父镜像无需授权，已记住的凭证是历史授权。
            # 只有真正解出标题才算命中；失效凭证仍走原来的标题授权桥，不读取一次性正文授权。
            if title_hidden:
                title_authz = AUTHZ_NOT_REQUIRED
                title_key: Optional[bytes] = None
                if cid == requester_conversation_id:
                    title_key = ambient_kconv
                if not title_key:
                    title_key = (
                        _cached_child_kconv(cid, meta)
                        if _get_encrypted_child_kconv is _ORIG_GET_ENCRYPTED_CHILD_KCONV
                        else _get_encrypted_child_kconv(user_id, cid, meta)
                    )
                if not title_key:
                    title_key = (
                        _cached_auth_kconv(cid)
                        if _read_authorized_conversation_kconv is _ORIG_READ_AUTHORIZED_CONVERSATION_KCONV
                        else _read_authorized_conversation_kconv(user_id, requester_conversation_id, cid)
                    )
                    title_authz = AUTHZ_PRE_EXISTING
                if title_key:
                    try:
                        decrypted_title = _dec_field_ct(meta["title_ciphertext"], title_key)
                        if isinstance(decrypted_title, str) and decrypted_title:
                            title_plain = decrypted_title
                            title_hidden = False
                            title_source = "authorized"
                            out_authz[cid] = title_authz
                    except Exception:
                        pass
            if keyword:
                if not title_plain or keyword not in str(title_plain).lower():
                    continue  # 仍是密文标题 → 匹配不到，跳过
            out_rows.append({
                "id": cid,
                "updated_at": meta.get("updated_at"),
                "encrypted": encrypted,
                "title": (title_plain if title_plain else ("[加密标题·需授权解密]" if title_hidden else "")),
                "title_source": title_source,
                "is_own_subagent_child": (str(meta.get("subagent_spawner_conversation_id") or "") == requester_conversation_id),
                "is_current": (cid == requester_conversation_id),
            })
            if title_hidden:
                # 收好每条隐藏对话的密文/blob（keyed by cid），下面从「最终显示的 rows」里挑 hidden_ids 时取用。
                out_hidden_crypto[cid] = {
                    "title_ciphertext": str(meta.get("title_ciphertext") or ""),
                    "k_conv_blob": str(meta.get("k_conv_blob") or ""),
                    "k_conv_parent": str(meta.get("k_conv_parent") or ""),
                }
        return out_rows, out_authz, out_hidden_crypto

    rows, title_authorizations, hidden_crypto = await asyncio.to_thread(_collect_list_rows_sync)
    hidden_ids: List[str] = []  # 加密且现有凭证不可解的标题 → 需授权解密
    rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    rows = rows[:limit]
    # hidden_ids 从**最终显示的 rows**（已按 updated_at 排序 + 截到 limit）里挑隐藏标题的 id —— 保证
    # 「要解密的集合」== 「用户看到的隐藏集合」。原实现是遍历全量 963 对话的 smembers **任意顺序**里取前 50，
    # 与显示列表错位：显示列表里的隐藏标题大多不在这任意 50 里（→ 留密文），当前对话反被漏掉；而这 50 里
    # 又有一堆离屏对话被白解密。这是「大部分密文 + 当前对话没解出」的根因（与 _TITLES_MAX_BATCH 上限叠加）。
    hidden_ids = [
        str(r.get("id") or "")
        for r in rows
        if str(r.get("title") or "") == "[加密标题·需授权解密]"
    ][:_TITLES_MAX_BATCH]
    authorization = _authz_strongest(*(
        title_authorizations.get(str(row["id"]), AUTHZ_NOT_REQUIRED) for row in rows
    ))

    resp: Dict[str, Any] = {
        "success": True,
        "conversations": rows,
        "total": len(rows),
        "note": "标题为明文的可直接定位；要读某对话内容用 subagent_get_session(agent_type=flops, session_id=对话id)（自己 spawn 的加密子对话或自己的明文对话免授权，他人加密对话需用户授权）。",
    }

    # 有加密标题仍不可见 → **挂起式**（像敏感操作确认的阻塞等待模式）：登记请求 + 发 SSE 授权窗，
    # 返回 status=titles_presented 作为触发信号；flops_runner.after_execute 据此真挂起本轮，
    # 直到用户在客户端点 允许/拒绝（或超时）。approve → 直接返回明文标题列表，reject/超时 → 返回
    # 密文标题列表。服务端没有 K_user，用户不点就无法帮 agent 解密标题。
    if hidden_ids and want_titles:
        # hidden_ids 已在上面从最终显示 rows 里挑好并截到 _TITLES_MAX_BATCH，这里不再重复截断。
        _req_id = uuid.uuid4().hex
        # 已凭现有密钥解出的标题只能在内存中转，不能混进持久化的 base_conversations。
        # 决策端点把新批准的明文合并进同一中转，续起在 approve/reject 两条路径都取走一次。
        known_titles = {str(row["id"]): str(row["title"]) for row in rows
                        if row.get("encrypted") and row.get("title_source") == "authorized"}
        base_rows = [
            {**row, "title": "[加密标题·需授权解密]", "title_source": "plain"}
            if str(row["id"]) in known_titles else dict(row)
            for row in rows
        ]
        _stash_titles_plain(_req_id, known_titles)
        _rec = {
            "request_id": _req_id,
            "kind": "titles",
            "requester_conversation_id": requester_conversation_id,
            "target_ids": hidden_ids,
            # 批量解密下发：每条隐藏对话的 title_ciphertext + k_conv_blob(+父指针)，客户端一次取回本地批量解。
            "targets": [{"id": h, **hidden_crypto.get(h, {})} for h in hidden_ids],
            # base 密文行随请求记录一起持久化（7d，重启不丢）：续起重入时据此 + 明文缓存
            # 重建列表结果，无需重跑工具、也不依赖已结束那轮 run 的内存态。
            "base_conversations": base_rows,
            "base_authorization": authorization,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "status": "pending",
        }
        try:
            redis_client_user.set(_conv_titles_req_key(user_id, _req_id), json.dumps(_rec, ensure_ascii=False), ex=_TITLES_REQ_TTL)
        except Exception:
            pass
        logging.getLogger(__name__).info(
            "[conv-titles] 批量标题解密请求(挂起式) req=%s requester=%s count=%d",
            _req_id, requester_conversation_id, len(hidden_ids),
        )
        try:
            _line = "data: " + json.dumps({
                "type": "conversation_titles_request",
                "request_id": _req_id,
                "requester_conversation_id": requester_conversation_id,
                "count": len(hidden_ids),
                "target_ids": hidden_ids,
            }, ensure_ascii=False) + "\n\n"
            asyncio.create_task(_inbox_sse_broadcast_line(user_id, _line))
        except Exception:
            pass
        # 触发挂起：把重建最终结果所需的信息带回（conversations 密文行 + hidden_ids + req_id）。
        resp["status"] = "titles_presented"
        resp["titles_request_id"] = _req_id
        resp["requester_conversation_id"] = requester_conversation_id
        resp["hidden_ids"] = hidden_ids
        resp["note"] = f"有 {len(hidden_ids)} 个加密对话的标题不可见；正在等待用户在客户端授权解密（本次调用会挂起直到用户决策）。"
    else:
        resp.update(_authorization_fields(authorization))
        resp["note"] = _authz_note(authorization) + resp["note"]
    return resp


async def _u_list_conversations(arguments: Dict[str, Any], ctx: ToolContext):
    # [S-align 期二] 已并入 subagent_find_sessions(agent_type=flops, scope=all)；保留注册作迁移期兼容。
    a = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    return await _flops_list_conversations_or_authorize_titles(
        user_id=ctx.user_id, requester_conversation_id=ctx.conversation_id,
        keyword=str(a.get("keyword") or ""), encrypted_only=bool(a.get("encrypted_only")),
        want_titles=(a.get("request_title_decrypt", True) is not False),
        limit=int(a.get("limit") or 50),
    )


async def _flops_read_conversation_or_authorize(
    *, user_id: str, requester_conversation_id: str, target: str,
    limit: int = 20, reason: str = "", resume_no_new_request: bool = False,
    include_full_messages: bool = False,
    rounds_mode: bool = False, limit_rounds: int = 1,
    before_round_index: Optional[int] = None,
    conversation_projection: _conversation_refs.ConversationProjection | None = None,
) -> Dict[str, Any]:
    """读一个 Flops 对话内容，缺钥时走挂起授权桥。request_conversation_access 与
    subagent_get_session(flops) 共用这条读取/授权路径（S-align 期一收敛）：

    - 档 A-1：明文自有对话 → 服务器直接可读，免授权；
    - 档 A-2：本对话自 spawn 的加密子对话（父镜像 key，ambient=本对话 K_conv）→ 免授权；
    - 档 B：加密且非本对话可解 → keystash 命中一次性授权凭据即读取（读完即弃）；否则登记
      conv_access_req + 发 SSE 授权窗 + 返回 needs_authorization，由 flops_runner.after_execute
      截断落库挂起标记、真挂起本轮，等用户在客户端点 允许/拒绝 → 续起 run 重跑发起它的工具。

    requester_conversation_id = 发起读取的对话：授权凭据 keystash 键 kconv:access:{requester}:{D}
    与决策端点归属校验都用它。resume_no_new_request=True 时（续起重入）凭据失效不再新建请求，
    直接回 authorization_expired 让 agent 重新发起。

    **返回里的三个判据字段各管一件事，别混用**（见 AUTHZ_* 常量上方的长注释）：
    - ``grade`` ``A``/``B``：钥现在在不在手上（A=直通可读、B=走了授权桥）。**不表示有没有经过
      用户授权** —— 用户刚批准那次凭证已被持久化，命中档 A-3 回的就是 grade=A。
    - ``access``：凭证**来源**（plaintext_own / own_subagent_child / authorized_persisted /
      authorized_once）。
    - ``authorization``：用户授权的**时机**（not_required / pre_existing / just_granted）。
      要判断"这次是不是刚弹过授权卡"只看这个字段。
    """
    limit = max(1, min(int(limit or 20), 100))
    # 本次调用是不是「挂起 → 用户批准 → 续起重跑」这一跳。__resume_no_new_request 只由
    # interrupt_helpers.apply_resume 在授权请求记录 status==approved 时注入，模型自带的同名参数会被
    # _strip_model_internal_args 在 staging 入口剥掉（见 agent/tools/internal_args.py）→ 可信判据。
    _just_granted = bool(resume_no_new_request)
    if not target:
        return {"success": False, "error": "target_conversation_id 必填"}
    if not redis_client_user:
        return {"success": False, "error": "storage unavailable"}
    tkey = f"conversation:{user_id}:{target}"
    if not redis_client_user.exists(tkey):
        return {"success": False, "error": f"目标对话不存在或不属于你: {target}"}
    try:
        tmeta: Dict[str, Any] = json.loads(redis_client_user.get(tkey))
        if not isinstance(tmeta, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
            tmeta = {}
    except Exception:
        tmeta = {}
    encrypted = bool(tmeta.get("encrypted"))
    if conversation_projection is not None:
        # Canonical ownership and encryption are authoritative for searchable views.
        row = await asyncio.to_thread(hybrid_store.get_conversation, target)
        if not row or row.get("user_id") != user_id:
            return {"success": False, "status": "conversation_unavailable", "error": "目标对话不存在或不可访问"}
        encrypted = bool(row.get("encrypted")) or encrypted

    async def read_content(key: bytes | None) -> Dict[str, Any] | None:
        if conversation_projection is None:
            return await asyncio.to_thread(
                _read_conversation_with_kconv,
                user_id, target, key, limit=limit,
                include_full_messages=include_full_messages, rounds_mode=rounds_mode,
                limit_rounds=limit_rounds, before_round_index=before_round_index,
            )
        ref = {"kind": "conversation_full", "source": {"conversation_id": target}}
        try:
            return await asyncio.to_thread(
                _conversation_refs.read_ref, redis_client_user, user_id, ref, key,
                conversation_projection=conversation_projection,
            )
        except _conversation_refs.RefError as exc:
            return {"success": False, "status": exc.code, "error": exc.message}

    # 档 A-1：明文自有对话 → 服务器直接可读，免授权
    if not encrypted:
        content = await read_content(None)
        if content is None:
            return {"success": False, "error": "读取目标对话失败"}
        if content.get("success") is False:
            return content
        return {"success": True, "grade": "A", "access": "plaintext_own", **content,
                **_authorization_fields(AUTHZ_NOT_REQUIRED), "note": _authz_note(AUTHZ_NOT_REQUIRED)}
    # 档 A-2：本对话自己 spawn 的加密子对话（父镜像 key，ambient=本对话 K_conv）→ 免授权
    _ck = _get_encrypted_child_kconv(user_id, target, tmeta)
    if _ck:
        content = await read_content(_ck)
        if content is None:
            return {"success": False, "error": "读取目标子对话失败"}
        if content.get("success") is False:
            return content
        return {"success": True, "grade": "A", "access": "own_subagent_child", **content,
                **_authorization_fields(AUTHZ_NOT_REQUIRED), "note": _authz_note(AUTHZ_NOT_REQUIRED)}
    # 档 A-3：本对话之前已授权过该目标、凭证被「记住」（authorized_conversations map，本对话 K_conv 加密）
    # → 像自己 spawn 的 child 一样免授权直通。凭证读不动目标（已删/失效）→ 回落档 B 重新授权。
    _ak = _read_authorized_conversation_kconv(user_id, requester_conversation_id, target)
    if _ak:
        content = await read_content(_ak)
        if content is not None:
            if content.get("success") is False:
                return content
            # 这条分支**同时**是"历史已授权"与"用户刚批准"的落点（决策端点 approve 时就把凭证持久化了，
            # 而本闸在档 B 之前）。两者只有 authorization 能分开，grade/access 字面完全一样。
            _authz = AUTHZ_JUST_GRANTED if _just_granted else AUTHZ_PRE_EXISTING
            return {"success": True, "grade": "A", "access": "authorized_persisted", **content,
                    **_authorization_fields(_authz), "note": _authz_note(_authz)}
    # 档 B：加密且非本对话可解 → 授权解密桥。
    # 先看「是否已被授权」：用户批准时 /access/decision 已把 D 的 K_conv 暂存进 keystash（内核内存，
    # 不落盘），键 kconv:access:{A}:{D}。take 命中 → 本次读取（一次性，读完即弃，符合默认一次性授权）。
    _grant_name = f"kconv:access:{requester_conversation_id}:{target}"
    _granted = None
    try:
        _granted = _keystash.take(_grant_name)
    except Exception:
        _granted = None
    if _granted:
        content = await read_content(_granted)
        if content is None:
            return {"success": False, "error": "读取目标对话失败（授权已到但读取失败）"}
        if content.get("success") is False:
            return content
        # 一次性凭据只由 /access/decision 批准时写入（TTL 600s、take 即删）→ 命中必然意味着
        # "用户刚刚批准过"，与是不是续起重跑无关。
        return {"success": True, "grade": "B", "access": "authorized_once", **content,
                **_authorization_fields(AUTHZ_JUST_GRANTED),
                "note": _authz_note(AUTHZ_JUST_GRANTED)
                        + "本次为一次性授权读取；如需再读需用户再次授权（或把结果存进你自己对话 meta 复用）。"}
    # 续起重入专用：授权已批准、但一次性凭据（keystash）已失效（如决策后进程重启，keystash 是
    # 内核内存态、不落盘）。此时不再新建一次授权请求 + 弹窗（会产生孤儿请求），直接回失效信号，
    # 由 apply_resume 转成明确的 authorization_expired 提示让 agent 重新发起。
    if resume_no_new_request:
        return {"success": False, "status": "authorization_expired",
                "target_conversation_id": target,
                "error": "一次性授权凭据已失效（可能服务在授权后短暂重启）"}
    # 未授权 → 登记授权请求 + 发 SSE 授权窗 + 挂起（真挂起：after_execute 据 needs_authorization
    # 截断落库挂起标记、run 收尾结束，等用户点 允许/拒绝 → 续起 run 重跑发起工具读到内容/回拒绝）。
    _req_id = uuid.uuid4().hex
    _areq = {
        "request_id": _req_id,
        "requester_conversation_id": requester_conversation_id,
        "target_conversation_id": target,
        "reason": reason,
        "limit": limit,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": "pending",
    }
    try:
        redis_client_user.set(
            _conv_access_req_key(user_id, _req_id),
            json.dumps(_areq, ensure_ascii=False), ex=7 * 24 * 3600,
        )
    except Exception:
        pass
    # 审计日志
    logging.getLogger(__name__).info(
        "[conv-access] 授权请求 req=%s requester=%s target=%s reason=%r",
        _req_id, requester_conversation_id, target, reason[:80],
    )
    # SSE 授权窗（镜像 task_status 卡形态）：客户端据此弹「agent 想访问 XX，是否允许」
    try:
        _line = "data: " + json.dumps({
            "type": "conversation_access_request",
            "request_id": _req_id,
            "requester_conversation_id": requester_conversation_id,
            "target_conversation_id": target,
            "reason": reason,
        }, ensure_ascii=False) + "\n\n"
        asyncio.create_task(_inbox_sse_broadcast_line(user_id, _line))
    except Exception:
        pass
    return {
        "success": True,
        "grade": "B",
        "status": "needs_authorization",
        "request_id": _req_id,
        "target_conversation_id": target,
        "reason": reason,
        "note": "已请求用户在客户端授权访问该加密对话。本次工具调用将挂起等待用户拍板：批准后会自动续跑并把对话内容作为本工具的返回值给你，拒绝则返回拒绝结果——你无需自己重试或重新调用，等待即可。",
    }


async def _u_request_conversation_access(arguments: Dict[str, Any], ctx: ToolContext):
    # [S-align 期一] 已并入 subagent_get_session(agent_type=flops)；保留注册作迁移期兼容，
    # 读任意对话/档B授权统一走 _flops_read_conversation_or_authorize。新调用推荐改用 subagent_get_session。
    a = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    target = str(a.get("target_conversation_id") or "").strip()
    reason = str(a.get("reason") or "").strip()
    if not target:
        return {"success": False, "error": "target_conversation_id 必填"}
    return await _flops_read_conversation_or_authorize(
        user_id=ctx.user_id, requester_conversation_id=ctx.conversation_id,
        target=target, limit=int(a.get("limit") or 20), reason=reason,
        resume_no_new_request=bool(a.get("__resume_no_new_request")),
    )


def _conv_brief(user_id: str, conversation_id: str) -> Dict[str, Any]:
    """订阅列表用的一行摘要：id + 是否加密 + 标题（加密对话不回明文标题）。"""
    out: Dict[str, Any] = {"conversation_id": conversation_id, "exists": False}
    if not redis_client_user:
        return out
    try:
        raw = redis_client_user.get(f"conversation:{user_id}:{conversation_id}")
        if not raw:
            return out
        m: Dict[str, Any] = json.loads(raw)
        if not isinstance(m, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
            return out
    except Exception:
        return out
    out["exists"] = True
    out["encrypted"] = bool(m.get("encrypted"))
    out["title"] = "" if out["encrypted"] else str(m.get("title") or "").strip()
    return out


async def _u_conversation_subscription(arguments: Dict[str, Any], ctx: ToolContext):
    """订阅/退订/查看「另一个对话跑完就通知我」。

    与原生子对话通知（子 meta 的 subagent_track，spawn 时定死单一 spawner）并存：这里是多对多，
    任意对话可订阅任意属于本用户的对话（含非自建）。凭证与订阅**解耦**——退订只删关系，绝不动
    父 meta 的 child_K_conv 镜像 / authorized_conversations，故退订后照样能 subagent_get_session。
    """
    a = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    action = str(a.get("action") or "").strip().lower()
    target = str(a.get("target_conversation_id") or "").strip()
    reason = str(a.get("reason") or "").strip()
    me = str(ctx.conversation_id or "").strip()
    user_id = ctx.user_id
    if not redis_client_user:
        return {"success": False, "error": "storage unavailable"}
    if action not in ("subscribe", "unsubscribe", "list"):
        return {"success": False, "error": "action 只能是 subscribe / unsubscribe / list"}
    if not me:
        return {"success": False, "error": "缺少当前对话上下文"}

    if action == "list":
        subs = get_conversation_subscriptions(redis_client_user, user_id, me)
        by = get_conversation_subscribers(redis_client_user, user_id, me)
        return {
            "success": True, "action": "list",
            **_authorization_fields(AUTHZ_NOT_REQUIRED),
            "subscribed_to": [_conv_brief(user_id, c) for c in subs],
            "subscribed_by": [_conv_brief(user_id, c) for c in by],
            "note": "subscribed_to=本对话订阅了谁（它们跑完会通知你）；subscribed_by=谁订阅了本对话。",
        }

    if not target:
        return {"success": False, "error": "target_conversation_id 必填（action=subscribe/unsubscribe）"}
    if target == me:
        return {"success": False, "error": "不能订阅本对话自己"}
    if not redis_client_user.exists(f"conversation:{user_id}:{target}"):
        return {"success": False, "error": f"目标对话不存在或不属于你: {target}"}

    if action == "unsubscribe":
        cloud_background.cancel_wait(redis_client_user, user_id, target, me)
        removed = remove_conversation_subscription(redis_client_user, user_id, me, target)
        # 原生档：目标若是本对话 spawn 的 flops 子对话，它的通知开关在子 meta 的 subagent_track 上，
        # 与订阅表是两条路——一并关掉，否则"退订了还在响"。
        native_off = False
        try:
            _raw = redis_client_user.get(f"conversation:{user_id}:{target}")
            _tm: Dict[str, Any] = json.loads(_raw) if _raw else {}
            if (
                isinstance(_tm, dict)  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
                and str(_tm.get("subagent_spawner_conversation_id") or "").strip() == me
                and str(_tm.get("subagent_track") or "").strip() == "notify"
            ):
                native_off = _set_native_subagent_track(user_id, target, "none")
        except Exception:
            native_off = False
        await _publish_cloud_background(user_id)
        return {
            "success": True, "action": "unsubscribe",
            **_authorization_fields(AUTHZ_NOT_REQUIRED),
            "target_conversation_id": target,
            # subscription 是**正向**判别字段：原先要靠 removed_subscription / native_notify_disabled
            # 两个 bool 自己推断"到底退没退"，读者漏看一个就误判。旧字段保留不动（向后兼容）。
            "subscription": ("removed" if (removed or native_off) else "not_subscribed"),
            "removed_subscription": removed, "native_notify_disabled": native_off,
            "credentials_retained": True,
            "note": (
                "已退订：该对话之后跑完不再通知你。"
                "**此前拿到的解密凭证仍然保留**——你随时还能用 "
                f"subagent_get_session(agent_type=\"flops\", session_id=\"{target}\") 读它，不需要重新授权。"
                if (removed or native_off) else
                "本对话本来就没有订阅该对话（无需退订）。"
            ),
        }

    # action == "subscribe"
    if is_conversation_subscribed(redis_client_user, user_id, me, target):
        return {"success": True, "action": "subscribe", "target_conversation_id": target,
                "subscription": "already_active", "already_subscribed": True,
                **_authorization_fields(AUTHZ_NOT_REQUIRED),
                "note": "本对话已订阅该对话，无需重复订阅（本次没有新建订阅）。"}
    try:
        _traw = redis_client_user.get(f"conversation:{user_id}:{target}")
        tmeta: Dict[str, Any] = json.loads(_traw) if _traw else {}
        if not isinstance(tmeta, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
            tmeta = {}
    except Exception:
        tmeta = {}

    # 可达性探测（**不消费**一次性凭据）：明文 / 自建加密子对话 / 已记住的授权凭证 三档直接放行。
    # authorization = 授权时机（与 access 正交）：已记住的凭证在**续起重跑**里就是"用户刚批准"，
    # 不续起就是"以前批准过"——否则订阅成功的返回里这两种情形字面一样（读路径同一个坑）。
    access = ""
    authorization = AUTHZ_NOT_REQUIRED
    authorized_at: Optional[str] = None
    _just_granted = bool(a.get("__resume_no_new_request"))
    if not bool(tmeta.get("encrypted")):
        access = "plaintext_own"
    elif _get_encrypted_child_kconv(user_id, target, tmeta):
        access = "own_subagent_child"
    elif _read_authorized_conversation_kconv(user_id, me, target):
        access = "authorized_persisted"
        authorization = AUTHZ_JUST_GRANTED if _just_granted else AUTHZ_PRE_EXISTING
    if not access:
        # 加密且本对话无凭证 → 复用既有授权桥（登记 conv_access_req + 发 SSE 授权窗 + 挂起本轮）。
        # 用户点允许 → 续起 run 重跑本工具，此时凭证已在（或 keystash 一次性凭据可取）→ 落订阅。
        probe = await _flops_read_conversation_or_authorize(
            user_id=user_id, requester_conversation_id=me, target=target, limit=1,
            reason=(reason or "订阅该对话的完成通知"),
            resume_no_new_request=bool(a.get("__resume_no_new_request")),
        )
        if not isinstance(probe, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
            return {"success": False, "error": "订阅前的可达性检查失败"}
        if probe.get("status") == "needs_authorization":
            return {
                **probe, "action": "subscribe", "target_conversation_id": target,
                "note": "已向用户发起访问授权请求（订阅加密对话需要先拿到它的解密凭证）。本轮将挂起等用户拍板：批准后会自动续跑并完成订阅，你无需重试。",
            }
        if not probe.get("success"):
            return {"success": False, "action": "subscribe", "target_conversation_id": target,
                    "error": str(probe.get("error") or "无法访问目标对话，订阅未建立")}
        access = str(probe.get("access") or "authorized_once")
        authorization = str(probe.get("authorization") or AUTHZ_JUST_GRANTED)
        authorized_at = str(probe.get("authorized_at") or "").strip() or None

    # 订阅方（本对话）的 K_conv/K_agent 按 conv 级键寄存：目标落幕唤醒本对话时要用它解密驱动。
    # 此刻正处在本对话自己的 run 里，ambient 就是本对话的钥（非加密对话无 ambient，返回 False 无妨）。
    try:
        _stash_spawner_keys_for_subagent(me, me)
    except Exception:
        pass
    added = add_conversation_subscription(redis_client_user, user_id, me, target)
    logging.getLogger(__name__).info(
        "[conv-sub] subscribe %s → %s access=%s authz=%s added=%s", me, target, access, authorization, added
    )
    return {
        "success": True, "action": "subscribe", "target_conversation_id": target,
        "access": access, **_authorization_fields(authorization, authorized_at),
        "subscription": "created", "subscribed": True,
        "note": (
            _authz_note(authorization)
            + "已订阅：该对话每跑完一轮会给你推一条通知并唤醒你。通知只当门铃用、不带正文，"
            f"要看内容用 subagent_get_session(agent_type=\"flops\", session_id=\"{target}\")。"
            "不想再收提醒时用 conversation_subscription(action=\"unsubscribe\") —— 退订不会收回访问权。"
        ),
    }


for _dom2, _name2, _adapter2 in [
    ("/tools/subagent", "list_conversations", _u_list_conversations),
    ("/tools/subagent", "request_conversation_access", _u_request_conversation_access),
    ("/tools/subagent", "conversation_subscription", _u_conversation_subscription),
]:
    register_unified_handler(_dom2, _name2, _adapter2)


# ── flowtask tools（均需 user_id + FlowTask access_token）─────────────────────
async def _u_get_tasks(arguments: Dict[str, Any], ctx: ToolContext):
    # FlowTask 工具需要 user_id 和 access_token
    access_token = get_user_access_token(ctx.user_id)
    if not access_token:
        return {
            "success": False,
            "error": "无法获取用户的访问令牌，请确保用户已登录 FlowTask"
        }
    # 提取参数
    if isinstance(arguments, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
        year = arguments.get("year")
        month = arguments.get("month")
        day = arguments.get("day")
        done = arguments.get("done")
        date_field = arguments.get("date_field", "createddatetime")
        # 类型转换
        try:
            year = int(year) if year is not None else None
            month = int(month) if month is not None else None
            day = int(day) if day is not None else None
            if done is not None:
                done = bool(done)
        except (ValueError, TypeError) as e:
            logger.warning(f"参数类型转换失败: {e}")
        return await get_tasks_handler(
            user_id=ctx.user_id,
            access_token=access_token,
            year=year,
            month=month,
            day=day,
            done=done,
            date_field=date_field
        )
    else:
        return await get_tasks_handler(user_id=ctx.user_id, access_token=access_token)


async def _u_list_flowtask_projects(arguments: Dict[str, Any], ctx: ToolContext):
    access_token = get_user_access_token(ctx.user_id)
    if not access_token:
        return {
            "success": False,
            "error": "无法获取用户的访问令牌，请确保用户已登录 FlowTask",
        }
    include_archived = False
    if isinstance(arguments, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
        raw = arguments.get("include_archived")
        if raw is not None:
            include_archived = bool(raw)
    return await list_flowtask_projects_handler(
        user_id=ctx.user_id,
        access_token=access_token,
        include_archived=include_archived,
    )


async def _u_show_task_tree_in_project(arguments: Dict[str, Any], ctx: ToolContext):
    access_token = get_user_access_token(ctx.user_id)
    if not access_token:
        return {
            "success": False,
            "error": "无法获取用户的访问令牌，请确保用户已登录 FlowTask",
        }
    project_id = None
    full_task_ids = False
    include_task_fields = None
    hide_finished_subtrees = False
    if isinstance(arguments, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
        project_id = arguments.get("project_id")
        raw_full = arguments.get("full_task_ids")
        if raw_full is not None:
            full_task_ids = bool(raw_full)
        include_task_fields = arguments.get("include_task_fields")
        raw_hide = arguments.get("hide_finished_subtrees")
        if raw_hide is not None:
            hide_finished_subtrees = bool(raw_hide)
    if project_id is not None:
        project_id = str(project_id).strip()
    return await show_task_tree_in_project_handler(
        user_id=ctx.user_id,
        access_token=access_token,
        project_id=project_id or "",
        full_task_ids=full_task_ids,
        include_task_fields=include_task_fields,
        hide_finished_subtrees=hide_finished_subtrees,
    )


async def _u_get_task_detail(arguments: Dict[str, Any], ctx: ToolContext):
    access_token = get_user_access_token(ctx.user_id)
    if not access_token:
        return {
            "success": False,
            "error": "无法获取用户的访问令牌，请确保用户已登录 FlowTask",
        }
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    return await get_task_detail_handler(
        user_id=ctx.user_id,
        access_token=access_token,
        task_id=str(args.get("task_id", "")).strip(),
    )


async def _u_canvas_query(arguments: Dict[str, Any], ctx: ToolContext):
    """Canvas reads use the same trusted identity/token boundary as task tools."""
    access_token = get_user_access_token(ctx.user_id)
    if not access_token:
        return {"success": False, "error": "无法获取用户的访问令牌，请确保用户已登录 FlowTask"}
    handler = get_tool_handler("/tools/planning", ctx.function_name)
    if handler is None:
        return {"success": False, "error": "Canvas query handler is not registered"}
    args = dict(arguments)
    # Identity is supplied by the session, never by model-generated arguments.
    args.pop("user_id", None)
    args.pop("access_token", None)
    return await handler(user_id=ctx.user_id, access_token=access_token, **args)


async def _u_create_task(arguments: Dict[str, Any], ctx: ToolContext):
    access_token = get_user_access_token(ctx.user_id)
    if not access_token:
        return {"success": False, "error": "无法获取用户的访问令牌，请确保用户已登录 FlowTask"}
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    return await create_task_handler(
        user_id=ctx.user_id,
        access_token=access_token,
        project_id=str(args.get("project_id", "")).strip(),
        title=str(args.get("title", "")).strip(),
        note=str(args.get("note", "") or "") if args.get("note") is not None else "",
        parent_task_id=str(args.get("parent_task_id") or "").strip() if args.get("parent_task_id") else None,
        existing_child_id=str(args.get("existing_child_id") or "").strip() if args.get("existing_child_id") else None,
        end_datetime=str(args.get("end_datetime") or "").strip() if args.get("end_datetime") else None,
        priority=str(args.get("priority") or "").strip() if args.get("priority") else None,
        task_type=str(args.get("type") or "task").strip(),
        unorganized=bool(args.get("unorganized", False)),
        files=args.get("files") if args.get("files") else None,
    )


async def _u_update_task(arguments: Dict[str, Any], ctx: ToolContext):
    access_token = get_user_access_token(ctx.user_id)
    if not access_token:
        return {"success": False, "error": "无法获取用户的访问令牌，请确保用户已登录 FlowTask"}
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    # 只传已提供的字段；未传的靠 handler 的 _UNSET sentinel 跳过
    kw: Dict[str, Any] = {"user_id": ctx.user_id, "access_token": access_token, "task_id": str(args.get("task_id", "")).strip()}
    for _k in ("title", "note", "done", "priority", "end_datetime", "completed_time", "doing", "start_datetime", "acceptance_status"):
        if _k in args and args[_k] is not None:
            kw[_k] = args[_k]
    if "files" in args:
        kw["files"] = args.get("files")
    if "users" in args:
        kw["users"] = args.get("users")
    return await update_task_handler(**kw)


async def _u_move_task_to_project(arguments: Dict[str, Any], ctx: ToolContext):
    access_token = get_user_access_token(ctx.user_id)
    if not access_token:
        return {"success": False, "error": "无法获取用户的访问令牌，请确保用户已登录 FlowTask"}
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    return await move_task_to_project_handler(
        user_id=ctx.user_id,
        access_token=access_token,
        task_id=str(args.get("task_id", "")).strip(),
        target_project_id=str(args.get("target_project_id", "")).strip(),
    )


async def _u_move_task(arguments: Dict[str, Any], ctx: ToolContext):
    access_token = get_user_access_token(ctx.user_id)
    if not access_token:
        return {"success": False, "error": "无法获取用户的访问令牌，请确保用户已登录 FlowTask"}
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    # parent_task_id 留空/未传 → None（脱父进未整理区，与 handler 语义一致）
    return await move_task_handler(
        user_id=ctx.user_id,
        access_token=access_token,
        task_id=str(args.get("task_id", "")).strip(),
        parent_task_id=str(args.get("parent_task_id") or "").strip() or None,
    )


async def _u_delete_task(arguments: Dict[str, Any], ctx: ToolContext):
    access_token = get_user_access_token(ctx.user_id)
    if not access_token:
        return {"success": False, "error": "无法获取用户的访问令牌，请确保用户已登录 FlowTask"}
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    return await delete_task_handler(
        user_id=ctx.user_id,
        access_token=access_token,
        task_id=str(args.get("task_id", "")).strip(),
    )


for _dom, _name, _adapter in [
    ("/tools/planning", "get_tasks", _u_get_tasks),
    ("/tools/planning", "get_task_detail", _u_get_task_detail),
    ("/tools/planning", "list_flowtask_projects", _u_list_flowtask_projects),
    ("/tools/planning", "show_task_tree_in_project", _u_show_task_tree_in_project),
    ("/tools/planning", "get_canvas_layout", _u_canvas_query),
    ("/tools/planning", "preview_canvas_changes", _u_canvas_query),
    ("/tools/planning", "get_canvas_screenshot", _u_canvas_query),
    ("/tools/planning", "create_task", _u_create_task),
    ("/tools/planning", "update_task", _u_update_task),
    ("/tools/planning", "move_task", _u_move_task),
    ("/tools/planning", "move_task_to_project", _u_move_task_to_project),
    ("/tools/planning", "delete_task", _u_delete_task),
]:
    register_unified_handler(_dom, _name, _adapter)


# ── github tools（按 ctx.user_id 取该用户的加密 token；严格 per-user）───────────
_GITHUB_NO_TOKEN = {
    "success": False,
    "error": "未配置 GitHub token。请到设置页的「GitHub 集成」区配置你自己的 GitHub token 后再试。",
    "agent_hint": "用户尚未配置 GitHub 凭证。请告知用户去设置里配置，不要反复重试本工具。",
}


async def _github_dispatch(handler: Callable[..., Any], arguments: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    """按已鉴权的 ctx.user_id 取有效 token（OAuth 近过期自动刷新），再调具体 handler。

    未配置 → 统一"未配置"文案；OAuth 过期且刷新失败 → 明确"请重新授权"错误。
    """
    tv = await _github_ensure_valid_token(ctx.user_id)
    if not tv.get("ok"):
        if tv.get("error"):
            return {
                "success": False,
                "error": tv["error"],
                "agent_hint": "让用户去设置页的「GitHub 集成」区重新连接 / 授权 GitHub，不要反复重试本工具。",
            }
        return dict(_GITHUB_NO_TOKEN)
    return await handler(tv["token"], arguments if isinstance(arguments, dict) else {})  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）


async def _u_github_repo(arguments: Dict[str, Any], ctx: ToolContext):
    return await _github_dispatch(github_repo_handler, arguments, ctx)


async def _u_github_issue(arguments: Dict[str, Any], ctx: ToolContext):
    return await _github_dispatch(github_issue_handler, arguments, ctx)


async def _u_github_pr(arguments: Dict[str, Any], ctx: ToolContext):
    return await _github_dispatch(github_pr_handler, arguments, ctx)


async def _u_github_ssh_key(arguments: Dict[str, Any], ctx: ToolContext):
    return await _github_dispatch(github_ssh_key_handler, arguments, ctx)


async def _u_github_release(arguments: Dict[str, Any], ctx: ToolContext):
    return await _github_dispatch(github_release_handler, arguments, ctx)


async def _u_github_api(arguments: Dict[str, Any], ctx: ToolContext):
    return await _github_dispatch(github_api_handler, arguments, ctx)


for _dom, _name, _adapter in [
    ("/tools/github", "github_repo", _u_github_repo),
    ("/tools/github", "github_issue", _u_github_issue),
    ("/tools/github", "github_pr", _u_github_pr),
    ("/tools/github", "github_ssh_key", _u_github_ssh_key),
    ("/tools/github", "github_release", _u_github_release),
    ("/tools/github", "github_api", _u_github_api),
]:
    register_unified_handler(_dom, _name, _adapter)


# ── show_visual / get_visual：注入 owner，让图卡的 visual_id 归属到当前用户 ──
# 通用的 kwargs_adapter 只从 ctx 注入 stream_sink，拿不到 user_id；而图卡落库需要
# owner_id 才能做归属与越权拦截（见 database/visual_data.py）。故走 unified handler，
# 与 github 工具取 per-user token 是同一条路子。
# owner_id / requester_id 一律从 ctx 取并**先剔除模型侧同名入参**——身份不能由模型自称。
async def _u_show_visual(arguments: Dict[str, Any], ctx: ToolContext):
    shape_error = _reject_nested_flowdoc_arguments(arguments, tool_name="show_visual")
    if shape_error is not None:
        return shape_error
    handler = get_tool_handler("/tools", "show_visual")
    args = dict(arguments) if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    args.pop("owner_id", None)
    return await handler(owner_id=str(ctx.user_id or ""), **args)  # pyright: ignore[reportOptionalCall] —— 注册表内建工具，init_tool_registry 时必已注册


async def _u_get_visual(arguments: Dict[str, Any], ctx: ToolContext):
    handler = get_tool_handler("/tools", "get_visual")
    args = dict(arguments) if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    args.pop("requester_id", None)
    return await handler(requester_id=str(ctx.user_id or ""), **args)  # pyright: ignore[reportOptionalCall] —— 注册表内建工具，init_tool_registry 时必已注册


for _dom, _name, _adapter in [
    ("/tools", "show_visual", _u_show_visual),
    ("/tools", "get_visual", _u_get_visual),
]:
    register_unified_handler(_dom, _name, _adapter)


# ── web_search tools ──
async def _u_search_engine(arguments: Dict[str, Any], ctx: ToolContext):
    handler = get_tool_handler("/tools/web_search", "search_engine")
    # 只注入同渠道辅助模型身份；实际筛选时才解析凭据与 Chat/Responses 后端。
    _web_model = auxiliary_task_model_id(get_conversation_model(ctx.user_id, conversation_id=ctx.conversation_id) or "", "web_read")
    if isinstance(arguments, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
        args = dict(arguments)
        if "queries" not in args and "query" in args:
            q = args.pop("query", None)
            if q is not None:
                args["queries"] = [q] if isinstance(q, str) else (q if isinstance(q, list) else [str(q)])
        return await handler(  # pyright: ignore[reportOptionalCall] —— 注册表内建工具，init_tool_registry 时必已注册
            **{
                **args,
                "api_key": None,
                "model": _web_model,
                "litellm_api_base": None,
                "summarizer_model_id": _web_model,
            }
        )
    else:
        return await handler(arguments)


async def _u_fetch_url_rendered(arguments: Dict[str, Any], ctx: ToolContext):
    handler = get_tool_handler("/tools/web_search", "fetch_url_rendered")
    if isinstance(arguments, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
        args = dict(arguments)
        if "items" not in args and "url" in args:
            u = args.pop("url", None)
            t = args.pop("title", None)
            if u is not None:
                args["items"] = [{"url": str(u), **({"title": t} if t is not None else {})}]
        mtc = args.get("max_text_chars")
        if mtc is not None:
            try:
                args["max_text_chars"] = int(mtc)
            except (TypeError, ValueError):
                args.pop("max_text_chars", None)
        for _k in ("head_keep_chars", "tail_keep_chars", "max_full_chars"):
            _v = args.get(_k)
            if _v is not None:
                try:
                    args[_k] = int(_v)
                except (TypeError, ValueError):
                    args.pop(_k, None)
        # summarize=true 分支要跑概括模型，与 search_engine 同一条 web_read 辅助模型配置
        _web_model = auxiliary_task_model_id(
            get_conversation_model(ctx.user_id, conversation_id=ctx.conversation_id) or "", "web_read"
        )
        args["api_key"] = None
        args["model"] = _web_model
        args["litellm_api_base"] = None
        args["summarizer_model_id"] = _web_model
        _fb, _auth = _get_flowdoc_config(
            ctx.user_id, ctx.conversation_id, flops_authorization=ctx.authorization
        )
        args["_flowdoc_base_url"] = _fb
        args["_flowdoc_auth_header"] = _auth
        if ctx.stream_sink is not None:
            args["stream_sink"] = ctx.stream_sink
        return await handler(**args)  # pyright: ignore[reportOptionalCall] —— 注册表内建工具，init_tool_registry 时必已注册
    else:
        return await handler(arguments)


async def _u_fetch_url(arguments: Dict[str, Any], ctx: ToolContext):
    """user_id 从 ctx 注入（图片转存 COS 的目录按用户分），不接受模型自称。"""
    handler = get_tool_handler("/tools/web_search", "fetch_url")
    args = dict(arguments) if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    args.pop("_user_id", None)
    return await handler(_user_id=str(ctx.user_id or ""), **args)  # pyright: ignore[reportOptionalCall] —— 注册表内建工具，init_tool_registry 时必已注册


for _dom, _name, _adapter in [
    ("/tools/web_search", "search_engine", _u_search_engine),
    ("/tools/web_search", "fetch_url_rendered", _u_fetch_url_rendered),
    ("/tools/web_search", "fetch_url", _u_fetch_url),
]:
    register_unified_handler(_dom, _name, _adapter)


# ── flowdoc tools（统一走 _get_flowdoc_config gate；每工具 base_url 错误文案不同，保留原样）──
def _flowdoc_gate_for_adapter(ctx: ToolContext, *, no_base_msg: str, no_auth_msg: str = "未配置 FlowDoc 认证") -> Tuple[str, str, Optional[Dict[str, Any]]]:
    """复刻历史 doc_* 分支顶部的 base_url/auth_header 门禁；返回 (base_url, auth_header, err_or_None)。
    契约：err 非 None 时前两项不被读取（调用方一律 ``if err: return err``），故按 str 标注。"""
    base_url, auth_header = _get_flowdoc_config(
        ctx.user_id, ctx.conversation_id, flops_authorization=ctx.authorization
    )
    if not base_url:
        return None, None, {"success": False, "error": no_base_msg}  # pyright: ignore[reportReturnType] —— 见契约：出错时前两项不被读取
    if not auth_header:
        return None, None, {"success": False, "error": no_auth_msg}  # pyright: ignore[reportReturnType] —— 见契约：出错时前两项不被读取
    return base_url, auth_header, None


async def _u_doc_get_tree(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(
        ctx,
        no_base_msg="未配置 FLOWDOC_API_BASE_URL，无法获取文档树",
        no_auth_msg="未配置 FlowDoc 认证（会话 flowdoc_auth_header 或环境变量 FLOWDOC_AUTH_HEADER）",
    )
    if err:
        return err
    root_id = (arguments.get("root_id") if isinstance(arguments, dict) else None) or None  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    depth = arguments.get("depth") if isinstance(arguments, dict) else None  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    return await doc_get_tree_handler(
        root_id=root_id,
        depth=depth,
        base_url=base_url,
        auth_header=auth_header,
        time_zone=get_user_time_zone(redis_clients.redis_client_user, ctx.user_id),
    )


async def _u_doc_search(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL，无法搜索文档")
    if err:
        return err
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    return await doc_search_handler(
        query=(args.get("query") or "") or "",
        mode=(args.get("mode") or "title") or "title",
        root_id=(args.get("root_id") or None) or None,
        max_results=cast(int, args.get("max_results")) if args.get("max_results") is not None else 20,
        base_url=base_url,
        auth_header=auth_header,
        time_zone=get_user_time_zone(redis_clients.redis_client_user, ctx.user_id),
    )


async def _u_doc_create_from_md(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL，无法创建文档")
    if err:
        return err
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    parent_id = (args.get("parent_id") or "") or ""
    title = (args.get("title") or "") or ""
    init_md = args.get("initial_content_from_md")
    if init_md is None:
        init_md = ""
    elif not isinstance(init_md, str):
        init_md = str(init_md)
    return await doc_create_from_md_handler(
        parent_id=parent_id,
        title=title,
        initial_content_from_md=init_md,
        base_url=base_url,
        auth_header=auth_header,
        # ```flowdoc-visual id=… 简写物化时用来校验 visual 归属（见 crawler._materialize_visuals）
        owner_id=str(ctx.user_id or ""),
    )


async def _u_doc_create_folder(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL，无法创建文件夹")
    if err:
        return err
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    folder_name = args.get("name")
    if folder_name is None:
        folder_name = ""
    elif not isinstance(folder_name, str):
        folder_name = str(folder_name)
    parent_for_folder = args.get("parent_id")
    if parent_for_folder is None:
        parent_for_folder = ""
    elif not isinstance(parent_for_folder, str):
        parent_for_folder = str(parent_for_folder)
    return await doc_create_folder_handler(
        name=folder_name,
        parent_id=parent_for_folder,
        base_url=base_url,
        auth_header=auth_header,
    )


async def _u_doc_delete(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL，无法删除文档")
    if err:
        return err
    item_ids: Any = (arguments.get("item_ids") if isinstance(arguments, dict) else None) or []  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    if not isinstance(item_ids, list):
        item_ids = [item_ids] if item_ids else []
    return await doc_delete_handler(item_ids=cast(List[str], item_ids), base_url=base_url, auth_header=auth_header)


async def _u_doc_move(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL，无法移动文档")
    if err:
        return err
    item_id = (arguments.get("item_id") if isinstance(arguments, dict) else None) or ""  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    parent_id = (arguments.get("parent_id") if isinstance(arguments, dict) else None) or ""  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    return await doc_move_handler(item_id=item_id, parent_id=parent_id, base_url=base_url, auth_header=auth_header)


async def _u_doc_update_meta(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL，无法更新 meta")
    if err:
        return err
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    item_id = (args.get("item_id") or "") or ""
    title = args.get("title") if isinstance(args.get("title"), str) else None
    return await doc_update_meta_handler(item_id=item_id, title=title, base_url=base_url, auth_header=auth_header)


async def _u_doc_read(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL，无法读取文档")
    if err:
        return err
    doc_id = (arguments.get("doc_id") if isinstance(arguments, dict) else None) or ""  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    result = await doc_read_handler(doc_id=doc_id, base_url=base_url, auth_header=auth_header)
    if (
        isinstance(result, dict)  # pyright: ignore[reportUnnecessaryIsInstance] —— FlowDoc 回包为外部边界，运行时防御
        and result.get("success")
        and isinstance(result.get("markdown"), str)
    ):
        _ch = result.get("content_hash")
        _flowdoc_mark_read_ok(
            ctx.user_id, ctx.conversation_id, doc_id,
            content_hash=_ch if isinstance(_ch, str) else None,
        )
    return result


async def _u_doc_write_as_md(arguments: Dict[str, Any], ctx: ToolContext):
    shape_error = _reject_nested_flowdoc_arguments(arguments, tool_name="doc_write_as_md")
    if shape_error:
        return shape_error
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL，无法写入文档")
    if err:
        return err
    doc_id = (arguments.get("doc_id") if isinstance(arguments, dict) else None) or ""  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    markdown = (arguments.get("markdown") if isinstance(arguments, dict) else None) or ""  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    _gate_w = _flowdoc_require_recent_read(ctx.user_id, ctx.conversation_id, doc_id)
    if _gate_w:
        return {"success": False, "error": _gate_w}
    result = await doc_write_as_md_handler(
        doc_id=doc_id,
        markdown=markdown,
        base_url=base_url,
        auth_header=auth_header,
        owner_id=str(ctx.user_id or ""),
    )
    if isinstance(result, dict) and result.get("success"):  # pyright: ignore[reportUnnecessaryIsInstance] —— FlowDoc 回包为外部边界，运行时防御
        _flowdoc_mark_read_ok(ctx.user_id, ctx.conversation_id, doc_id)
    return result


async def _u_doc_edit_as_md(arguments: Dict[str, Any], ctx: ToolContext):
    shape_error = _reject_nested_flowdoc_arguments(arguments, tool_name="doc_edit_as_md")
    if shape_error:
        return shape_error
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL，无法编辑文档")
    if err:
        return err
    doc_id = (arguments.get("doc_id") if isinstance(arguments, dict) else None) or ""  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    payload = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    spec, spec_err = _parse_edit_spec_from_payload(payload)
    if spec_err:
        return {"success": False, "error": spec_err}
    spec = cast(Dict[str, Any], spec)  # 契约：spec_err 为 None 时 spec 必非 None
    _gate_e = _flowdoc_require_recent_read(ctx.user_id, ctx.conversation_id, doc_id)
    if _gate_e:
        return {"success": False, "error": _gate_e}
    replace_all_ed = (
        _parse_replace_all_flag(arguments.get("replace_all"))
        if isinstance(arguments, dict)  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
        else False
    )
    handler_kwargs: Dict[str, Any] = {
        "doc_id": doc_id,
        "new_string": spec["new_string"],
        "replace_all": replace_all_ed,
        "base_url": base_url,
        "auth_header": auth_header,
        "owner_id": str(ctx.user_id or ""),
        # read→edit 窗口外部改写预警：对比最近一次 doc_read 的正文指纹（无记录则 None 跳过）
        "expected_content_hash": _flowdoc_last_read_hash(ctx.user_id, ctx.conversation_id, doc_id),
    }
    if spec["mode"] == "exact":
        handler_kwargs["old_string"] = spec["old_string"]
    else:
        handler_kwargs["prefix"] = spec["prefix"]
        handler_kwargs["suffix"] = spec["suffix"]
    result = await doc_edit_as_md_handler(**handler_kwargs)
    if isinstance(result, dict) and result.get("success"):  # pyright: ignore[reportUnnecessaryIsInstance] —— FlowDoc 回包为外部边界，运行时防御
        _flowdoc_mark_read_ok(ctx.user_id, ctx.conversation_id, doc_id)
    return result


async def _u_doc_attach_file_from_url(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL")
    if err:
        return err
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    doc_id = (args.get("doc_id") or "") or ""
    source_url = (args.get("source_url") or "") or ""
    fn = args.get("filename") if isinstance(args.get("filename"), str) else None
    as_image = bool(args.get("as_image"))
    alt = args.get("alt") if isinstance(args.get("alt"), str) else None
    width_raw = args.get("width")
    if isinstance(width_raw, bool):  # 防 True/False 被当 int
        width_val = None
    elif isinstance(width_raw, int):
        width_val = width_raw
    elif isinstance(width_raw, str) and width_raw.strip().isdigit():
        width_val = int(width_raw.strip())
    else:
        width_val = None
    caption = args.get("caption") if isinstance(args.get("caption"), str) else None
    crop_raw = args.get("crop")
    crop_val = None
    if isinstance(crop_raw, list) and len(cast(List[Any], crop_raw)) == 4:
        try:
            crop_val = [float(v) for v in cast(List[Any], crop_raw)]
        except (TypeError, ValueError):
            crop_val = None
    return await doc_attach_file_from_url_handler(
        doc_id=doc_id,
        source_url=source_url,
        base_url=base_url,
        auth_header=auth_header,
        filename=fn,
        as_image=as_image,
        alt=alt,
        width=width_val,
        caption=caption,
        crop=crop_val,
    )


async def _u_doc_paper_get_sections(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL")
    if err:
        return err
    doc_id = (arguments.get("doc_id") if isinstance(arguments, dict) else None) or ""  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    return await doc_paper_get_sections_handler(doc_id, base_url=base_url, auth_header=auth_header)


async def _u_doc_paper_read(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL")
    if err:
        return err
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    doc_id = (args.get("doc_id") or "") or ""
    mc = args.get("max_chars", 24000)
    try:
        mc_i = int(mc)
    except (TypeError, ValueError):
        mc_i = 24000
    outp = (args.get("output") or "text") or "text"
    sp = cast(Optional[List[str]], args.get("section_path"))
    if not isinstance(sp, list):
        sp = None
    oi = args.get("outline_index")
    if oi is not None:
        try:
            oi = int(oi)
        except (TypeError, ValueError):
            oi = None
    return await doc_paper_read_handler(
        doc_id,
        base_url=base_url,
        auth_header=auth_header,
        section_id=(args.get("section_id") or None),
        outline_index=oi,
        section_path=sp,
        max_chars=mc_i,
        output=str(outp).strip().lower(),
    )


async def _u_doc_transcription_read(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL")
    if err:
        return err
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    doc_id = (args.get("doc_id") or "") or ""
    mc = args.get("max_chars", 24000)
    try:
        mc_i = int(mc)
    except (TypeError, ValueError):
        mc_i = 24000
    outp = (args.get("output") or "text") or "text"
    return await doc_transcription_read_handler(
        doc_id,
        base_url=base_url,
        auth_header=auth_header,
        max_chars=mc_i,
        output=str(outp).strip().lower(),
    )


async def _u_doc_transcription_write(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL")
    if err:
        return err
    if "entries" not in arguments:
        return {"success": False, "error": "entries required"}
    return await doc_transcription_write_handler(
        arguments.get("doc_id") or "",
        entries=arguments["entries"],
        mode=arguments.get("mode", "replace"),
        metadata=arguments.get("metadata"),
        base_url=base_url,
        auth_header=auth_header,
    )


async def _u_doc_transcription_create(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL")
    if err:
        return err
    return await doc_transcription_create_handler(
        title=arguments.get("title") or "",
        parent_id=arguments.get("parent_id") or "",
        base_url=base_url,
        auth_header=auth_header,
    )


async def _u_doc_paper_bake_html(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL")
    if err:
        return err
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    doc_id = (args.get("doc_id") or "") or ""
    fr = args.get("force_refresh")
    return await doc_paper_bake_html_handler(
        doc_id,
        base_url=base_url,
        auth_header=auth_header,
        force_refresh=bool(fr),
    )


async def _u_doc_paper_import_from_pdf_url(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL")
    if err:
        return err
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    src = (args.get("source_pdf_url") or "").strip()
    pid = args.get("parent_id")
    pid_s = str(pid).strip() if pid not in (None, "") else None
    tit = (args.get("title") or "").strip() or None
    tbh = args.get("try_bake_html")
    if tbh is None:
        tbh = True
    return await doc_paper_import_from_pdf_url_handler(
        src,
        base_url=base_url,
        auth_header=auth_header,
        parent_id=pid_s,
        title=tit,
        try_bake_html=bool(tbh),
    )


async def _u_doc_paper_import_from_arxiv(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL")
    if err:
        return err
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    axid = (args.get("arxiv_id") or "").strip()
    pid = args.get("parent_id")
    pid_s = str(pid).strip() if pid not in (None, "") else None
    tit = (args.get("title") or "").strip() or None
    tbh = args.get("try_bake_html")
    if tbh is None:
        tbh = True
    return await doc_paper_import_from_arxiv_handler(
        axid,
        base_url=base_url,
        auth_header=auth_header,
        parent_id=pid_s,
        title=tit,
        try_bake_html=bool(tbh),
    )


async def _u_doc_create_subdoc(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL")
    if err:
        return err
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    parent_for_sd = (args.get("parent_id") or "") or ""
    subdoc_t = (args.get("subdoc_type") or "") or ""
    raw_name = args.get("name")
    if raw_name is None or raw_name == "":
        name_opt = None
    else:
        name_opt = str(raw_name).strip() or None
    return await doc_create_subdoc_handler(
        parent_id=parent_for_sd,
        subdoc_type=subdoc_t,
        name=name_opt,
        base_url=base_url,
        auth_header=auth_header,
    )


async def _u_doc_manage_subdoc(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL")
    if err:
        return err
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    sd_id = (args.get("subdoc_id") or "") or ""
    sd_action = (args.get("action") or "") or ""
    return await doc_manage_subdoc_handler(
        subdoc_id=sd_id,
        action=sd_action,
        base_url=base_url,
        auth_header=auth_header,
    )


async def _u_doc_paper_create_note_subdoc(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL")
    if err:
        return err
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    pid_paper = (args.get("paper_doc_id") or "") or ""
    return await doc_paper_create_note_subdoc_handler(pid_paper, base_url=base_url, auth_header=auth_header)


async def _u_doc_paper_create_exp_subdoc(arguments: Dict[str, Any], ctx: ToolContext):
    base_url, auth_header, err = _flowdoc_gate_for_adapter(ctx, no_base_msg="未配置 FLOWDOC_API_BASE_URL")
    if err:
        return err
    args = arguments if isinstance(arguments, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
    pid_paper = (args.get("paper_doc_id") or "") or ""
    return await doc_paper_create_exp_subdoc_handler(pid_paper, base_url=base_url, auth_header=auth_header)


for _dom, _name, _adapter in [
    ("/tools/flowdoc", "doc_get_tree", _u_doc_get_tree),
    ("/tools/flowdoc", "doc_create_from_md", _u_doc_create_from_md),
    ("/tools/flowdoc", "doc_create_folder", _u_doc_create_folder),
    ("/tools/flowdoc", "doc_delete", _u_doc_delete),
    ("/tools/flowdoc", "doc_move", _u_doc_move),
    ("/tools/flowdoc", "doc_update_meta", _u_doc_update_meta),
    ("/tools/flowdoc", "doc_read", _u_doc_read),
    ("/tools/flowdoc", "doc_search", _u_doc_search),
    ("/tools/flowdoc", "doc_write_as_md", _u_doc_write_as_md),
    ("/tools/flowdoc", "doc_edit_as_md", _u_doc_edit_as_md),
    ("/tools/flowdoc", "doc_attach_file_from_url", _u_doc_attach_file_from_url),
    ("/tools/flowdoc", "doc_create_subdoc", _u_doc_create_subdoc),
    ("/tools/flowdoc", "doc_manage_subdoc", _u_doc_manage_subdoc),
    ("/tools/flowdoc/paper", "doc_paper_get_sections", _u_doc_paper_get_sections),
    ("/tools/flowdoc/paper", "doc_paper_read", _u_doc_paper_read),
    ("/tools/flowdoc/paper", "doc_paper_bake_html", _u_doc_paper_bake_html),
    ("/tools/flowdoc/paper", "doc_paper_import_from_pdf_url", _u_doc_paper_import_from_pdf_url),
    ("/tools/flowdoc/paper", "doc_paper_import_from_arxiv", _u_doc_paper_import_from_arxiv),
    ("/tools/flowdoc/paper", "doc_paper_create_note_subdoc", _u_doc_paper_create_note_subdoc),
    ("/tools/flowdoc/paper", "doc_paper_create_exp_subdoc", _u_doc_paper_create_exp_subdoc),
    ("/tools/flowdoc/transcription", "doc_transcription_read", _u_doc_transcription_read),
    ("/tools/flowdoc/transcription", "doc_transcription_write", _u_doc_transcription_write),
    ("/tools/flowdoc/transcription", "doc_transcription_create", _u_doc_transcription_create),
]:
    register_unified_handler(_dom, _name, _adapter)


# ── helper-dependent tools（sync_/flowbase_ 前缀族）──────
async def _u_sync(arguments: Dict[str, Any], ctx: ToolContext):
    # 飞书同步工具：base_url/auth_header 转发到 flowdoc-server 的 /api/feishu/sync/*
    # （见 tools/feishu_sync/client.py），与 flowbase / paper 工具同构。推送时正文由
    # 服务端从该文档导出 Markdown（crawl_export_doc），无需手动提供。
    fs_base_url, fs_auth_header = _get_flowdoc_config(
        ctx.user_id, ctx.conversation_id, flops_authorization=ctx.authorization
    )
    return await execute_sync_tool(
        ctx.function_name,
        arguments if isinstance(arguments, dict) else {},  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
        base_url=fs_base_url,
        auth_header=fs_auth_header,
    )


async def _u_flowbase(arguments: Dict[str, Any], ctx: ToolContext):
    # FlowBase 数据工具：owner_user_id（=user_id）做归属校验；base_url/auth_header
    # 是访问 FlowBase 后端（在 flowdoc-server，/api/base/*）的传输凭证——所有操作都
    # 经它走 HTTP（见 tools/flowbase/client.py），与 paper 工具同构。
    fb_base_url, fb_auth_header = _get_flowdoc_config(
        ctx.user_id, ctx.conversation_id, flops_authorization=ctx.authorization
    )
    return await execute_flowbase_tool(
        ctx.function_name,
        arguments if isinstance(arguments, dict) else {},  # pyright: ignore[reportUnnecessaryIsInstance] —— arguments 声明为 Dict 但源自 tool_call（LLM 侧结构，运行时未必遵守）
        owner_user_id=ctx.user_id,
        base_url=fb_base_url,
        auth_header=fb_auth_header,
    )


# sync_* / flowbase_* 是前缀族（各自多个已注册工具名），共用一个 adapter，逐个已注册工具挂上：
for _dom, _defs in list(TOOL_REGISTRY.items()):
    if not isinstance(_defs, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
        continue
    for _tn in list(_defs.keys()):
        if _tn.startswith("sync_"):
            register_unified_handler(_dom, _tn, _u_sync)
        elif _tn.startswith("flowbase_"):
            register_unified_handler(_dom, _tn, _u_flowbase)


# ── skills gates（历史在 execute_tool preamble 硬编码分发；现走注册表 _uhandler）──
# 包门禁（/tools/skills 未打开时的报错）由注册表 dispatch 的「未打开包」分支自动产出，
# 与旧 preamble 文案一致；adapter 只保留原分发逻辑（以 ctx 取 user_id/conversation_id）。
async def _u_list_workspace_skills_on_executor(arguments: Dict[str, Any], ctx: ToolContext):
    conv_data: Dict[str, Any] = {}
    if redis_client_user and ctx.conversation_id:
        conv_key = f"conversation:{ctx.user_id}:{ctx.conversation_id}"
        if redis_client_user.exists(conv_key):
            try:
                raw_conv = redis_client_user.get(conv_key)
                conv_data = json.loads(raw_conv) if raw_conv else {}
            except Exception:
                conv_data = {}
            if not isinstance(conv_data, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
                conv_data = {}
    return _list_workspace_skills_payload(ctx.user_id, conv_data, arguments)


async def _u_skills_registry_dispatch(arguments: Dict[str, Any], ctx: ToolContext):
    # search_skills_on_registry / list_hot_skills_on_registry / get_skill_detail_from_registry
    return await _skills_registry_dispatch(ctx.function_name, arguments)


async def _u_list_global_skills(arguments: Dict[str, Any], ctx: ToolContext):
    return _handle_list_global_skills(ctx.user_id)


async def _u_install_global_skill(arguments: Dict[str, Any], ctx: ToolContext):
    return await _handle_install_global_skill(ctx.user_id, arguments)


async def _u_invoke_skill(arguments: Dict[str, Any], ctx: ToolContext):
    return _handle_invoke_skill(ctx.user_id, ctx.conversation_id, arguments)


for _dom, _name, _adapter in [
    ("/tools/skills", "list_workspace_skills_on_executor", _u_list_workspace_skills_on_executor),
    ("/tools/skills", "search_skills_on_registry", _u_skills_registry_dispatch),
    ("/tools/skills", "list_hot_skills_on_registry", _u_skills_registry_dispatch),
    ("/tools/skills", "get_skill_detail_from_registry", _u_skills_registry_dispatch),
    ("/tools/skills", "invoke_skill", _u_invoke_skill),
    ("/tools/skills", "list_global_skills", _u_list_global_skills),
    ("/tools/skills", "install_global_skill", _u_install_global_skill),
]:
    register_unified_handler(_dom, _name, _adapter)




from agent.conversation_system.chatv2_state_impl import (
    conversation_cancel_key as get_conversation_cancel_key,
)
# （is_conversation_cancelled 已退役：打断意愿的读方只剩框架 stop watcher——
#   store.stop_requested；检查点读 run.stop_requested 内存标志。）


# -------------------- 执行端共享：调用方 device_id → 真实命名空间 --------------------
# 共享设备对被授权方以组合 id（<did>@shared:<owner>）出现；凡是要查注册信息 / 找 WebSocket 的地方
# 一律经下面三个 helper 翻译回 (owner, did)。组合 id 未授权时留在调用方自己的命名空间 → 查不到，
# 表现为「未注册 / 离线」。授权检查是一次 HEXISTS，与现有同步 Redis 读同量级。
def _xref(user_id: str, device_id: Any) -> "_xshare.ExecRef":
    return _xshare.resolve_ref(redis_client_user, user_id, str(device_id or "").strip())


def _executor_record_key(user_id: str, device_id: Any) -> str:
    """调用方有权使用的执行端注册信息 key（自己的 / 共享来的）。"""
    return _xshare.record_key(redis_client_user, user_id, str(device_id or "").strip())


def _executor_conn_key(user_id: str, device_id: Any) -> Tuple[str, str]:
    """_executor_ws_connections 的 key：(主账号, 原始 device_id)。"""
    ref = _xref(user_id, device_id)
    return (ref.owner, ref.device_id)


def _load_accessible_device(r: Any, user_id: str, device_id: str) -> Optional[Dict[str, Any]]:
    """调用方有权使用的执行端注册信息（自己的原样；共享来的转成被授权方视角）。无权 / 不存在 → None。"""
    ref = _xref(user_id, device_id)
    payload = load_owned_device(r, ref.owner, ref.device_id)
    if payload is None:
        return None
    return _xshare.decorate_shared(payload, ref.owner, ref.device_id) if ref.shared else payload


def _shared_browser_refusal(user_id: str, device_id: Any, tool_name: str) -> Optional[str]:
    """共享设备首版不开放浏览器能力：是浏览器工具且目标是共享设备 → 返回拒绝文案。"""
    name = str(tool_name or "")
    if not (name.startswith("local_browser") or name in BROWSER_TOOL_NAMES):
        return None
    if not _xshare.is_shared_id(device_id):
        return None
    return "共享执行端暂不开放浏览器能力（Cobrowser / local_browser_*），请改用自己的设备。"


def _executor_display_name(user_id: str, device_id: str) -> str:
    """读 Redis 拿 device_name；用于把执行端友好名注入 local_* 工具返回，给前端卡片图标 tooltip 用。"""
    if not redis_client_user or not device_id:
        return ""
    try:
        raw = redis_client_user.get(_executor_record_key(user_id, device_id))
        if not raw:
            return ""
        payload: Dict[str, Any] = json.loads(raw)
        return str(payload.get("device_name") or "").strip() if isinstance(payload, dict) else ""  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
    except Exception:
        return ""


def _executor_offline_display(user_id: str, device_id: str) -> str:
    """离线/报错场景下拿执行端友好名；缓存命中就用 name，否则退回 device_id。"""
    name = _executor_display_name(user_id, device_id)
    return name if name else str(device_id or "")


def _executor_display_names(user_id: str, device_ids: List[str]) -> Dict[str, str]:
    """批量版 _executor_display_name：一次 MGET 拿多台机器的 device_name。

    没注册 / 注册信息过期 / 没设过名的 device_id 不进 map（调用方据此决定是否退回显示 id），
    所以返回的 map 可能比传入的 id 少。逐台 GET 会在一次会话加载里打出 N 次往返，故走 MGET。
    """
    ids: List[str] = []
    for d in device_ids:
        s = str(d or "").strip()
        if s and s not in ids:
            ids.append(s)
    if not redis_client_user or not user_id or not ids:
        return {}
    try:
        raws: List[Any] = redis_client_user.mget([_executor_record_key(user_id, d) for d in ids])
    except Exception:
        return {}
    out: Dict[str, str] = {}
    for did, raw in zip(ids, raws or []):
        if not raw:
            continue
        try:
            payload: Dict[str, Any] = json.loads(raw)
        except Exception:
            continue
        if not isinstance(payload, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
            continue
        nm = str(payload.get("device_name") or "").strip()
        if nm:
            out[did] = nm
    return out


def _augment_conversation_executor_names(payload: Any, user_id: str) -> None:
    """给会话 payload 补执行端友好名：``mentioned_devices`` 每条注入 ``device_name``，
    并附一份 ``executor_device_names``（device_id → 名）额外覆盖会话默认/活跃/绑定执行端。

    为什么读路径现算而不落库：device_name 是用户在「设置 → 可用设备」随时能改的备注，
    存进会话里就地过期（稳定引用一律用 device_id，见 WS 建连处的字段约定）。

    为什么需要：工具卡的执行端徽章在**工具返回前**拿不到 result.device_id/device_name
    （那是 _augment_local_result_with_executor 在结果上注入的），只能退回会话级兜底
    （chat-ui ConversationDefaultExecutorContext = 会话默认执行端 / mentioned_devices 里
    最近用过的那台）。兜底链上此前只有裸 device_id，徽章 tooltip 就只能显示 dev_xxx 原文。

    就地改写传入 dict，但 mentioned_devices 的条目一律新建（不改原 list 里的对象），
    避免把这份派生字段顺着调用方持有的引用写回库里。
    """
    if not isinstance(payload, dict):
        return
    payload = cast(Dict[str, Any], payload)
    items = payload.get("mentioned_devices")
    items = cast(List[Any], items) if isinstance(items, list) else []
    wanted: List[str] = [
        str(cast(Dict[str, Any], it).get("device_id") or "") for it in items if isinstance(it, dict)
    ]
    # 兜底链上另外三个来源（见 chat-ui readConvDefaultDeviceId）：这些 id 未必出现在
    # mentioned_devices 里（会话刚绑定还没调过任何工具），单靠上面那份 map 会漏。
    wanted += [
        str(payload.get("session_default_device_id") or ""),
        str(payload.get("active_device_id") or ""),
        str(payload.get("bound_device_id") or ""),
    ]
    names = _executor_display_names(user_id, wanted)
    if not names:
        return
    if items:
        merged: List[Any] = []
        for it in items:
            nm = ""
            if isinstance(it, dict) and not str(cast(Dict[str, Any], it).get("device_name") or "").strip():
                nm = names.get(str(cast(Dict[str, Any], it).get("device_id") or "").strip(), "")
            merged.append({**it, "device_name": nm} if nm else it)
        payload["mentioned_devices"] = merged
    payload["executor_device_names"] = names


def _augment_local_result_with_executor(
    result: Any, function_name: str, user_id: str, active_device_id: str
) -> None:
    """local_* 与 executor 型 subagent_* 工具：把 device_id / device_name 注入返回 dict（前端卡片图标用，不覆盖已有字段）。"""
    if not isinstance(result, dict):
        return
    result = cast(Dict[str, Any], result)
    if not isinstance(function_name, str) or not (  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
        function_name.startswith("local_") or function_name in SUBAGENT_TOOL_NAMES
    ):
        return
    if not active_device_id:
        return
    result.setdefault("device_id", active_device_id)
    _shared_parsed = _xshare.parse_shared_id(active_device_id)
    if _shared_parsed is not None:
        # 共享执行端：对调用方统一用组合 id（执行端回包里可能带它自己的原始 device_id），并标 shared。
        result["device_id"] = active_device_id
        result["executor_shared"] = True
        result["executor_owner_user_id"] = _shared_parsed[0]
    if "device_name" not in result:
        nm = _executor_display_name(user_id, active_device_id)
        if nm:
            result["device_name"] = nm

    # 记录 subagent 会话 → 所属执行端：claude/cursor 的 session 只存在于建它的那台机，
    # 后续 subagent_continue / subagent_get_session 据此自动路由，无需主 agent 再指定 device_id。
    if function_name in SUBAGENT_TOOL_NAMES and redis_client_user:
        _sid = str(result.get("session_id") or "").strip()
        if _sid:
            try:
                redis_client_user.set(
                    f"subagent_session_device:{user_id}:{_sid}",
                    active_device_id,
                    ex=SUBAGENT_SESSION_DEVICE_TTL_SECONDS,
                )
            except Exception:
                pass


def _subagent_session_device(user_id: str, session_id: str) -> str:
    """按 session_id 反查它所属的执行端 device_id（subagent_start/continue 成功时记录）；查无返回空串。

    读优先统一会话注册表（S2），回退旧 subagent_session_device 键（向后兼容早期会话）。
    """
    if not (redis_client_user and user_id and session_id):
        return ""
    # 新表优先
    try:
        rec = get_subagent_session(redis_client_user, user_id, session_id)
        if isinstance(rec, dict):
            dev = str(rec.get("device_id") or "").strip()
            if dev:
                return dev
    except Exception:
        pass
    # 回退旧键
    try:
        v = redis_client_user.get(f"subagent_session_device:{user_id}:{session_id}")
    except Exception:
        return ""
    if v is None:
        return ""
    return (v.decode("utf-8") if isinstance(v, (bytes, bytearray)) else str(v)).strip()


def _executor_redis_merge_workspace_skill(
    user_id: str,
    device_id: str,
    *,
    skill_slug: str,
    skill_md_relative: str = "",
    description: str = "",
    skill_source: Any = None,
    replace_skill_source: bool = False,
) -> None:
    """install_skill_on_executor 成功后写入 Redis，避免仅依赖桌面下一轮心跳。skill_source 为缓存，与磁盘 flops-skill-source.json 对齐。"""
    if not redis_client_user or not user_id or not device_id or not skill_slug:
        return
    key = _executor_record_key(user_id, device_id)
    if not redis_client_user.exists(key):
        return
    try:
        payload: Dict[str, Any] = json.loads(redis_client_user.get(key))
    except Exception:
        return
    if not isinstance(payload, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
        return
    skills_raw = payload.get("workspace_skills")
    skills = _normalize_workspace_skills_list(skills_raw) if isinstance(skills_raw, list) else []
    prev = next((x for x in skills if str(x.get("skill_slug") or "").strip() == skill_slug), None)
    merged = [x for x in skills if str(x.get("skill_slug") or "").strip() != skill_slug]
    rel = _normalize_skill_md_relative_for_slug(skill_md_relative, skill_slug)
    desc = str(description or "").strip()
    entry: Dict[str, Any] = {"skill_slug": skill_slug, "skill_md_relative": rel}
    if desc:
        entry["description"] = desc
    if replace_skill_source:
        ss_new = _sanitize_skill_source_payload(skill_source) if skill_source is not None else None
        if ss_new:
            entry["skill_source"] = ss_new
    else:
        if prev:
            ss_prev = _sanitize_skill_source_payload(prev.get("skill_source"))
            if ss_prev:
                entry["skill_source"] = ss_prev
    merged.append(entry)
    payload["workspace_skills"] = merged
    payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    try:
        redis_client_user.set(key, json.dumps(payload))
    except Exception:
        pass


def _executor_redis_remove_workspace_skill(user_id: str, device_id: str, skill_slug: str) -> None:
    """卸载成功后从 Redis 执行端条目中移除该 skill_slug（执行端随后仍会心跳同步，此处减少列表滞后）。"""
    if not redis_client_user or not user_id or not device_id or not skill_slug:
        return
    key = _executor_record_key(user_id, device_id)
    if not redis_client_user.exists(key):
        return
    try:
        payload: Dict[str, Any] = json.loads(redis_client_user.get(key))
    except Exception:
        return
    if not isinstance(payload, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
        return
    skills_raw = payload.get("workspace_skills")
    skills = _normalize_workspace_skills_list(skills_raw) if isinstance(skills_raw, list) else []
    slug = str(skill_slug).strip()
    merged = [x for x in skills if str(x.get("skill_slug") or "").strip() != slug]
    if len(merged) == len(skills):
        return
    payload["workspace_skills"] = merged
    payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    try:
        redis_client_user.set(key, json.dumps(payload))
    except Exception:
        pass




def _list_workspace_skills_payload(
    user_id: str,
    conv_data: Dict[str, Any],
    arguments: Any,
) -> Dict[str, Any]:
    """服务端读取 Redis 中某执行端的 workspace_skills（install/WS 同步）；不要求执行端在线。"""
    if not redis_client_user:
        return {"success": False, "error": "Redis unavailable"}
    args: Dict[str, Any] = cast(Dict[str, Any], arguments) if isinstance(arguments, dict) else {}
    requested_executor_id = str(args.get("device_id") or "").strip()
    online_executors = _list_online_local_executors(user_id)
    online_ids = _online_executor_device_ids(online_executors)
    reg_all = _list_registered_local_executors(user_id)

    if len(online_executors) > 1 and not _has_local_tool_default_target(
        conv_data=conv_data,
        online_executors=online_executors,
        requested_executor_id=requested_executor_id,
    ):
        return {
            "success": False,
            "error": "Multiple local executors are online. Specify device_id, or call select_default_executor_for_current_session first.",
            "requires_device_id": True,
            "tool_name": "list_workspace_skills_on_executor",
            "available_executors": [
                {
                    "device_id": ex.get("device_id"),
                    "device_name": ex.get("device_name"),
                    "capabilities": ex.get("capabilities", []),
                    "workspace_skills": _normalize_workspace_skills_list(ex.get("workspace_skills")),
                    "workspace_root": ex.get("workspace_root", ""),
                    "online": bool(ex.get("online")),
                }
                for ex in online_executors
            ],
            "hint": "Pass device_id on this tool call, or set the session default via select_default_executor_for_current_session(device_id=...).",
        }

    resolved: Optional[Dict[str, Any]] = None
    if requested_executor_id:
        resolved = _resolve_executor_id(user_id, requested_executor_id)
        if not resolved.get("ok"):
            reason = resolved.get("reason")
            if reason == "ambiguous":
                return {
                    "success": False,
                    "error": f"Executor selector '{requested_executor_id}' is ambiguous.",
                    "error_code": "executor_selector_ambiguous",
                    "requested_device_id": requested_executor_id,
                    "candidates": resolved.get("candidates") or [],
                }
            return {
                "success": False,
                "error": f"Executor '{requested_executor_id}' is not registered for this user.",
                "error_code": "executor_not_registered",
                "requested_device_id": requested_executor_id,
                "available_device_ids": resolved.get("available_device_ids") or [],
                "available_device_names": resolved.get("available_device_names") or [],
            }

    bound_id = _bound_executor_id_from_conversation(conv_data)
    reg_ids = {str(e.get("device_id") or "").strip() for e in reg_all if str(e.get("device_id") or "").strip()}

    active_device_id = ""
    if isinstance(resolved, dict) and resolved.get("ok"):
        active_device_id = str(resolved.get("device_id") or "").strip()
    elif bound_id and bound_id in reg_ids:
        active_device_id = bound_id
    elif len(online_ids) == 1:
        active_device_id = online_ids[0]
    elif len(reg_all) == 1:
        active_device_id = str(reg_all[0].get("device_id") or "").strip()

    if not active_device_id:
        return {
            "success": False,
            "error": "No target executor: pass device_id, set session default with select_default_executor_for_current_session, or register exactly one device.",
        }

    executor_key = _executor_record_key(user_id, active_device_id)
    if not redis_client_user.exists(executor_key):
        return {
            "success": False,
            "error": "Executor not registered",
            "device_id": active_device_id,
        }

    try:
        payload: Dict[str, Any] = json.loads(redis_client_user.get(executor_key))
    except Exception:
        payload = {}
    if not isinstance(payload, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
        payload = {}
    skills = _normalize_workspace_skills_list(payload.get("workspace_skills"))
    st = _executor_online_state(payload)
    return {
        "success": True,
        "device_id": active_device_id,
        "device_name": payload.get("device_name"),
        "workspace_root": payload.get("workspace_root"),
        "executor_online": bool(st.get("online")),
        "workspace_skills": skills,
        "skill_count": len(skills),
        "source": "redis_workspace_skills",
        "note": "数据来自服务端 Redis（由执行端连接/心跳上报；离线时为上次同步结果）。",
    }


# -------------------- Chatbot APIs --------------------
# Redis 结构说明（对话相关，使用 redis_client_user，db=7）：
# - 键：agent:{user_id}:{agent_id} -> JSON 逻辑 agent（含 soul 等）；user_agents:{user_id} -> SET of agent_id（列举用，见 agentf_system.storage）
# - 兼容：旧键 agentf:{user_id}/{agent_id}/SOUL.md 与 agentf:{user_id}/SOUL.md 会在 SET 为空时 reconcile 或按 agent 读取时迁入并删除；API 仍为 GET|POST /api/agentf?file=
# - 对话存储（详见 tools/conversation_redis_store.py）：根键 conversation:{user_id}:{conversation_id} 仅存元数据 JSON；
#   每条消息为 message:{user_id}:{conversation_id}:{msg_id}，顺序表 conversation:...:message_order；
#   上下文压缩归档为 compaction:... 与 compaction_order。HTTP API 仍返回合并后的 messages / context_summaries。
# - 键：conversations:{user_id} -> Set 对话ID列表

# -------------------- Local Executor: WebSocket 长连接（取代 HTTP 轮询） --------------------
# (user_id, device_id) -> WebSocket
_executor_ws_connections: Dict[Tuple[str, str], WebSocket] = {}
# 派发 / 等结果 / 去重 / 暂存 / ack 都在框架 ExecutorLink（agent.tools.executor_link.link）：
# ws_executor 把每条回传交 link.receive，_send_run_tool_and_wait_stream 经 link.dispatch 派发。
# request_id -> asyncio.Future（等待 set_device_name_ack）
_executor_set_name_pending: Dict[str, "asyncio.Future[Any]"] = {}
_portfwd_control_pending: Dict[str, Tuple[str, str, "asyncio.Future[Any]"]] = {}
_executor_ws_lock = asyncio.Lock()
_executor_ws_ids: Dict[Tuple[str, str], str] = {}
_executor_ws_closers: Set[asyncio.Task[None]] = set()
_executor_ws_log_queue: Optional[Queue[Optional[str]]] = None
_executor_ws_log_thread: Optional[Thread] = None


def _write_executor_ws_log(events: Queue[Optional[str]]) -> None:
    test_root = os.environ.get("FLOPS_TEST_ROOT")
    directory = Path(test_root) / "logs" if test_root else logs_dir()
    directory.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        directory / "executor-ws.jsonl", maxBytes=2_000_000, backupCount=3, encoding="utf-8", delay=True,
    )
    try:
        while (line := events.get()) is not None:
            handler.emit(logging.LogRecord("flops.executor_ws", logging.INFO, "", 0, line, (), None))
    finally:
        handler.close()


@app.on_event("startup")  # pyright: ignore[reportDeprecated] —— 沿用应用的启动钩子
async def start_executor_ws_log() -> None:
    global _executor_ws_log_queue, _executor_ws_log_thread
    events: Queue[Optional[str]] = Queue(maxsize=1024)
    _executor_ws_log_queue = events
    _executor_ws_log_thread = Thread(target=_write_executor_ws_log, args=(events,), daemon=True)
    _executor_ws_log_thread.start()


@app.on_event("shutdown")  # pyright: ignore[reportDeprecated] —— 与启动钩子配对
async def stop_executor_ws_log() -> None:
    global _executor_ws_log_queue, _executor_ws_log_thread
    if _executor_ws_closers:
        await asyncio.gather(*_executor_ws_closers, return_exceptions=True)
    events, writer = _executor_ws_log_queue, _executor_ws_log_thread
    _executor_ws_log_queue = _executor_ws_log_thread = None
    if events is not None and writer is not None and writer.is_alive():
        try:
            await asyncio.to_thread(events.put, None, True, 1)
        except Full:
            return
        await asyncio.to_thread(writer.join, 1)


def _log_executor_ws(
    event: str, conn_id: str, started: float, *, previous_id: Optional[str] = None,
    close_code: Optional[int] = None, error_kind: Optional[str] = None,
    device_id: Optional[str] = None,
) -> None:
    events = _executor_ws_log_queue
    if events is None:
        return
    try:
        events.put_nowait(json.dumps({
            "at": datetime.now(timezone.utc).isoformat(),
            "event": event,
            "conn_id": conn_id,
            "device_id": device_id,
            "previous_id": previous_id,
            "close_code": close_code,
            "error_kind": error_kind,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
        }))
    except Full:
        pass


async def _close_executor_ws(
    ws: WebSocket, conn_id: str, event: str, *, device_id: Optional[str] = None,
) -> None:
    started = time.monotonic()
    try:
        await asyncio.wait_for(ws.close(), timeout=5)
    except Exception as exc:
        _log_executor_ws(event, conn_id, started, error_kind=type(exc).__name__, device_id=device_id)
    else:
        _log_executor_ws(event, conn_id, started, close_code=1000, device_id=device_id)

# -------------------- Interactive Terminal: 浏览器 xterm.js ↔ 云端中继 ↔ 执行端 PTY --------------------
# term_id -> {
#   "user_id", "device_id",                        # 该 term 归属（执行端定位 + 鉴权隔离）
#   "clients": List[{"ws", "queue"}],              # 同一 term 的所有在线客户端（同一用户多窗口可并存）
#   "pending": deque[client],                       # 已发 term_open、等自己那份 term_ready 回包的客户端（FIFO）
#   "await_output": client | None,                 # 刚收到 reattach 的 term_ready(replay=True)，紧随的 scrollback 大包归它
# }
# PTY 与 scrollback 都在执行端（客户端断线不丢 shell）；服务端做多路复用转发：
# - 客户端 term_input/term_resize/term_kill → 执行端 WS（term_id 服务端强制覆写，防伪造）；多客户端各自的输入都送达
# - 执行端实时 term_output/term_exit/term_error → 广播给该 term 所有在线客户端，各经每连接有界队列异步外送：
#   慢客户端只丢自己的输出帧（重连 reattach 时执行端 scrollback 重放兜底），
#   绝不阻塞 ws_executor 收包循环——那条循环同时承载 run_tool 的 result 回传。
# - reattach 回包 term_ready(replay=True) + 随后的 scrollback 大包：只发给刚 attach 的那个客户端（pending 队首），
#   绝不广播——否则已在线客户端收到 replay=True 会 term.reset() 清屏重画，一开新窗口老窗口就黑屏闪一下。
#   执行端消息只带 term_id、不带客户端身份，故靠「本连接刚发过 term_open」的 pending FIFO 做关联：
#   执行端串行处理 term_open、回包顺序即收包顺序，且 _attach 在 sess.lock 下把 ready+scrollback 原子相邻发出，
#   所以 replay 的 term_ready 之后紧邻的那一帧 term_output 必是它的 scrollback。
# - 最后一个客户端断开才向执行端发 term_detach（中间某个走掉不影响其它，shell 不 detach）。
_terminal_routes: Dict[str, Dict[str, Any]] = {}
_terminal_routes_lock = asyncio.Lock()
_TERMINAL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


# 写给 LLM 看的执行端术语表 + 选择策略：放 module 级避免三处 build_runtime_context_dict 调用点重复定义而漂移。
# 字段命名规范（统一为 device_*）：
#   - device_id：执行端的稳定唯一 ID；用户改 device_name 后它仍不变；工具参数、跨轮记忆、内部引用一律用它
#   - device_name：用户可在 Web 设置 → 可用设备页面随时改的人类可读备注；不稳定，仅在面向用户的措辞里用

# 进行中的执行端任务登记表见 tools/executor_routing.py —— 状态与读写它的函数同处一模块。


# 执行端终态的去重 / 暂存与 run 的派发登记已归框架（flops_agent.executor.link +
# RunStore.record_dispatch）；Redis 键在 agent/tools/executor_link.py 与 chatv2_state_impl.py。


# -------------------- Chat v2: detached run + buffer + subscribers --------------------
# Redis-backed run store；reload 后前端 subscribe_only 能从 Redis buffer LRANGE 拿到完整事件历史。
# startup_event 中初始化（晚于 redis_client_user）。
_chatv2_store: Optional[ChatV2RunStore] = None

# SIGTERM 早期信号：在 uvicorn graceful shutdown 把 ASGI tasks cancel **之前** set。subscribe_stream
# 看到此 event 立即主动 yield 一条 v2_reload_pending 给 client（让前端 console 收到 + UI 切「Resuming…」+
# 退出 reader 走 reconnect）。否则 hook 跑在 task cancel 之后，push 进 queue 没人 consume。
_chatv2_shutdown_event: Optional[asyncio.Event] = None
_CHATV2_RELOAD_PENDING_CHUNK = (
    "data: "
    + json.dumps(
        {"type": "v2_reload_pending", "message": "服务器热更新中，稍后将继续"},
        ensure_ascii=False,
    )
    + "\n\n"
)


# Run 统一第 6 步起：_ChatV2Run = conversation_system.kernel_chatv2.KernelChatV2Run
#（框架 flops_agent.engine.execution.Run 的产品子类）。store 经 runtime.run_store
# 注入（见 startup），由 PersistingChatV2Coalescer 落盘。此处仅保留使用点。

# （_inflight_run_keys 已迁 conversation_system.flops_runner.inflight_run_keys —— 运行监护
#   随 Runner 走；server 只剩 SIGTERM flush 与端点登记两个使用点，经别名导入。）


def _keystash_probe(event: str) -> None:
    """临时探针：把 keystash flush / take 的发生写到 logs/keystash_probe.log（带 pid），
    用来在真实热重载里确认 flush 钩子有没有跑、take 拿到没拿到。定位稳定后可删。"""
    try:
        import os as _os
        line = f"{datetime.now(timezone.utc).isoformat()} pid={_os.getpid()} {event}\n"
        with open(logs_dir() / "keystash_probe.log", "a", encoding="utf-8") as _f:
            _f.write(line)
    except Exception:
        pass


def _keystash_flush_inflight(where: str) -> None:
    """把进程内存里所有进行中 run 的 K_conv/K_agent flush 进 keystash，供新进程 recovery take。
    幂等：keystash.put 覆盖写。在两个 shutdown 钩子里都调（signal wrapper + lifespan shutdown），
    谁先跑都行——不依赖单一钩子可靠性。这是加密对话密钥进 keystash 的唯一入口（运行期不存），
    把 keyring 暴露面压到 reload 握手期。"""
    try:
        items = list(_inflight_run_keys.items())
        _keystash_probe(f"flush@{where} n={len(items)} rids={[r[:8] for r,_ in items]}")
        if not items:
            return
        for _rid, (_kc, _ka) in items:
            try:
                if _kc is not None:
                    _keystash.put(f"kconv:{_rid}", _kc)
                if _ka is not None:
                    _keystash.put(f"kagent:{_rid}", _ka)
            except Exception:
                logging.getLogger(__name__).exception("keystash flush failed run_id=%s", _rid)
                _keystash_probe(f"flush@{where} PUT-FAIL rid={_rid[:8]}")
    except Exception:
        logging.getLogger(__name__).exception("keystash flush loop failed (%s)", where)

# user_id -> subscriber queues（对话列表「进行中」等即时状态，进程内推送；多副本需日后接 Redis pubsub）
_inbox_sse_subscribers: Dict[str, Set["asyncio.Queue[str]"]] = {}
_inbox_sse_lock = asyncio.Lock()


async def _chat_v2_get_run(user_id: str, conversation_id: str, run_id: str) -> Optional[_ChatV2Run]:
    """查找一个 run：框架 RunPool（运行中的权威源）→ store latest 索引（run_id 为空
    时定位近完成 run）→ RunStore 只读重建（完结回放 / reload 后旧 run_id 重连）。

    进程 registry 已退役：近完成 run 的 30 分钟回放窗口由 store（meta/buffer 的
    _DONE_TTL + latest 指针降 TTL）承载，重连一律从 Redis 重建只读 run。
    归属校验不省：run_id 来自客户端，池按全局 id 索引，重建时 expect_* 双校验。"""
    target_run_id = run_id
    if target_run_id:
        _pr = runtime.runs.get(target_run_id)
        if (
            isinstance(_pr, _ChatV2Run)
            and _pr.user_id == user_id
            and _pr.conversation_id == conversation_id
        ):
            return _pr
    else:
        _pr = runtime.runs.find(conversation_id)
        if isinstance(_pr, _ChatV2Run) and _pr.user_id == user_id:
            return _pr
        if _chatv2_store is not None:
            target_run_id = _chatv2_store.get_latest_run_id(user_id, conversation_id)
    if not target_run_id or _chatv2_store is None:
        return None
    return await _ChatV2Run.from_redis(
        _chatv2_store,
        target_run_id,
        expect_user_id=user_id,
        expect_conversation_id=conversation_id,
    )


async def _chat_v2_subscribe_stream(run: _ChatV2Run, replay_from: int = 0) -> AsyncIterator[str]:
    """订阅一个框架 Run 的 SSE 流（Run 统一第 6 步起走 ``run.subscribe(from_cursor)``）。

    对客户端字节不变的三条约定：
    - 回放段（Delivery.replayed=True，来自合并后 log）原样吐，不注入游标；
    - 实时段注入 ``_replay_from``（值 = Delivery.cursor，与历史 buf_len 同口径 ——
      单实例合并，见 PersistingChatV2Coalescer）；
    - SIGTERM 时抢在 ASGI cancel 之前吐 reload_pending。
    """
    # subscribe 按协议标 AsyncIterator，实现是 async generator（下方要 __anext__ 进 create_task / aclose）
    agen = cast("AsyncGenerator[Delivery, None]", run.subscribe(from_cursor=max(0, int(replay_from or 0))))
    get_task = None
    try:
        while True:
            shutdown_evt = _chatv2_shutdown_event
            if shutdown_evt is not None and shutdown_evt.is_set():
                # SIGTERM 已经触发：主动 yield reload_pending（在 ASGI cancel 之前）让 nginx 转发到 client。
                yield _CHATV2_RELOAD_PENDING_CHUNK
                return
            if shutdown_evt is None:
                # 启动阶段 event 还没建：退化为直取
                try:
                    delivery = await agen.__anext__()
                except StopAsyncIteration:
                    return
            else:
                get_task = asyncio.create_task(agen.__anext__())
                shutdown_task = asyncio.create_task(shutdown_evt.wait())
                try:
                    done_set, _ = await asyncio.wait(
                        [get_task, shutdown_task], return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    if not shutdown_task.done():
                        shutdown_task.cancel()
                if shutdown_task in done_set and not get_task.done():
                    # 真关机：先取消挂着的 __anext__ 再吐 reload_pending（finally 会 aclose 生成器）
                    get_task.cancel()
                    yield _CHATV2_RELOAD_PENDING_CHUNK
                    return
                try:
                    delivery = get_task.result()
                except StopAsyncIteration:
                    return
                except asyncio.CancelledError:
                    continue
            frame = delivery.event
            if isinstance(frame, str) and '"protected_agent_run":' in frame:
                from agent.conversation_system import protected_reply

                payload: Dict[str, Any] = json.loads(frame.removeprefix("data: "))
                marker = payload.get("protected_agent_run")
                if payload.get("type") == "encrypted_chunk" and isinstance(marker, dict):
                    marker = cast(Dict[str, Any], marker)
                    from agent.conversation_system.agent_run_crypto import authorized_receipt

                    revision = await asyncio.to_thread(
                        protected_reply.binding, redis_client_user, run.owner_id, run.session_id,
                    )
                    if revision is None or marker.get("run_id") != run.id or (
                        marker.get("agent_id"), marker.get("binding_revision"), marker.get("agent_key_revision"),
                    ) != revision:
                        return
                    event_id = marker.get("receipt_event_id")
                    if isinstance(event_id, str) and not await asyncio.to_thread(
                        authorized_receipt, protected_reply.RunAuthorization(run.owner_id, run.session_id, revision), event_id,
                    ):
                        return
            if delivery.replayed:
                yield delivery.event
            else:
                yield sse_inject_replay_cursor(delivery.event, delivery.cursor)
    finally:
        # 断连竞态：ASGI cancel 打在 asyncio.wait 上不会连带取消 get_task，
        # agen 帧仍在 __anext__ 里 running，直接 aclose 会炸
        # "aclose(): asynchronous generator is already running" —— 先掐灭在途 __anext__。
        if get_task is not None and not get_task.done():
            get_task.cancel()
            try:
                await get_task
            except BaseException:
                pass
        try:
            await agen.aclose()
        except RuntimeError:
            pass


# Run 统一第 6 步：chat_v2 的框架 Runtime 基座（进程级、无状态）。每请求以
# with_overrides 派生 —— 挂当次的管道 Runner 与落盘合并器；run_class 恒为产品子类
#（KernelChatV2Run：is_active / from_redis / finish 落 store 标记等外围面）。
runtime = _KernelRuntime(
    run_class=_ChatV2Run,
    session_class=FlopsSession,
    runner=FlopsRunner,
    inbox=FlopsInbox(),           # 回合外输入（穿插队列 + 后台任务事件）经框架 Inbox 投递

    coalescer=ChatV2StreamCoalescer,  # pyright: ignore[reportArgumentType] —— 需在 llm_system/stream_coalescer.py 侧对齐 Coalescer 协议参数名（chunk→event）
    llm=_flops_llm_client,        # LLM seam 归位框架（B1）：稳定包装对象，桩点 set_llm_stream_client 仍生效
    llm_stream_retry=_LLMStreamRetryPolicy(
        # Issue #6：流中途断开整步重发。分类器复用首字节前那套 —— 口径一致，
        # MidStreamFallbackError（status 503）天然命中。
        is_retriable=_is_transient_llm_error,
    ),
)
# 进程级 Agent 身份：人设经 FlopsAgent.persona（SOUL 动态读）、记忆经 FlopsMemory，
# 由 FlopsRunner.build_system_prompt 组织进 system（框架 Runner 从 Agent 读的形状）。
runtime.agent = _FlopsAgent(memory=_FlopsMemory(runtime.llm))


def _chat_v2_run_is_live(run_id: Any) -> bool:
    """陈旧指针防护：仅当 run 在 Redis 中确实处于活/待恢复态时才算「运行中」。

    侧栏/inbox 过去只看 active_chat_v2_run_id 非空就判 running —— 一旦指针指向的 run 已结束却没
    被清（run_id 分叉、save_merged 把旧指针刷回），就会永久误报 running。这里以 chatv2:run:{rid}:meta
    的 status 为准，meta 缺失时兜底看 active_runs 集合成员。同步 redis（单次 HGETALL / SISMEMBER），
    可安全用于 _sync_load 线程池与 inbox 快照。run_id 为空直接返回 False，不触碰 Redis（常见路径零开销）。
    """
    rid = str(run_id or "").strip()
    if not rid or _chatv2_store is None:
        return False
    try:
        meta = _chatv2_store.get_meta(rid)
    except Exception:
        meta = None
    if meta is not None:
        return meta.status in ("running", "interrupted_by_reload")
    # meta 不存在（已过期 / 从未建）：退回 active_runs 集合判活。
    try:
        return _chatv2_store.is_active_member(rid)
    except Exception:
        return False


async def _chat_v2_sanitize_conversation_payload(
    conversation: Dict[str, Any],
    user_id: str,
    conversation_id: str,
) -> bool:
    """若 active_chat_v2_run_id 指向的 run 已结束或彻底不存在（含 Redis），从 payload 中移除该字段。

    Redis fallback：进程内查不到时还要看 chatv2:run:{rid}:meta。这覆盖 server reload 后用户首次
    GET conversation 的场景：上一进程的 owned run 没了，但 Redis 中 meta 仍可能 status=running
    （SIGTERM 时 hook 还没跑完 / mark_interrupted 失败），此时不应过早清字段，避免破坏后续重连或 recovery。
    """
    rid = str(conversation.get("active_chat_v2_run_id") or "").strip()
    if not rid:
        return False
    run = runtime.runs.get(rid)
    if not isinstance(run, _ChatV2Run) or run.user_id != user_id or run.conversation_id != conversation_id:
        run = None
    if run is not None and await run.is_active():
        return False
    # owned run 存在但已不活跃：要么已正常 done，要么 worker_task 已结束却没来得及 finish（半死）。
    # 后者会让下面的 Redis meta 仍停在 status=running、从而不肯清 active 锁 → 这里补一刀 finish 把
    # meta 落定、并清掉 Redis 上的 active run 记录，让半死 run 不再永久粘锁（case 2 自愈）。
    # 仅在 worker_task 确已结束时补刀；worker 仍活着的 run 上面 is_active 已 return，不会走到这。
    if run is not None and not run.done:
        try:
            await run.finish()
            await runtime.clear_session_active_run_async(conversation_id, owner_id=user_id, run_id=rid)
        except Exception:
            logging.getLogger(__name__).exception(
                "reconcile 补刀 finish 半死 chat_v2 run 失败 run_id=%s", rid
            )
    # 进程内已 done 或不存在：再问 Redis
    if _chatv2_store is not None:
        try:
            meta = await asyncio.to_thread(_chatv2_store.get_meta, rid)
        except Exception:
            meta = None
        if meta and meta.user_id == user_id and meta.conversation_id == conversation_id:
            # "running" = 正在跑；"interrupted_by_reload" = reload 在途、startup recovery sweep
            # 即将续跑（mark_resuming 把状态改回 running 有一拍时间差）。这两种都属"活/待恢复"，
            # 绝不能清字段——否则 reload 窗口内撞进来的 GET 会把指针误删并落库，resume 后前端永远
            # 拿不到 run_id、挂不上正在续跑的流（internal_resume 分支刻意不回写该字段）。
            if meta.status in ("running", "interrupted_by_reload"):
                return False
    conversation.pop("active_chat_v2_run_id", None)
    conversation.pop("active_chat_v2_run_started_at", None)
    # 光从返回 payload 里 pop 不改持久层没用：Redis 根 key 里死掉的 rid 会一直留着，侧栏 / inbox
    # （直接读根 key 的判定）与跨设备 follow 仍会误判 running。落地清走框架撤标入口
    # （守卫防误删并发新 run 的指针；patch_meta 手术写不碰 message_order）。
    # reason="stale"：用户此刻正打开/读会话，产品钩子不标 chat_v2_unread。
    try:
        await runtime.clear_session_active_run_async(
            conversation_id, owner_id=user_id, run_id=rid, reason="stale"
        )
    except Exception:
        logging.getLogger(__name__).exception(
            "sanitize 落地清陈旧 active_chat_v2_run_id 失败 conv=%s rid=%s", conversation_id, rid
        )
    return True



#: store 里仍算"还会跑"的 run 状态：在跑（含 mark_resuming 后），或被热重载打断、等启动恢复续跑。
_RESUMABLE_RUN_STATUSES = frozenset({"running", "interrupted_by_reload"})


class _ResumeWithdrawn(Exception):
    """续跑起跑前发现 run 已被用户停掉：不是失败，安静放弃。"""


def _resume_still_wanted(run_id: str) -> bool:
    """续跑是否仍该起跑：store 里该 run 没被打断（/cancel 会把无句柄的 run 落 stopped）。"""
    meta = _chatv2_store.get_meta(run_id) if _chatv2_store is not None else None
    return meta is not None and meta.status in _RESUMABLE_RUN_STATUSES


def _stop_stored_run(user_id: str, conversation_id: str, run_id: str) -> bool:
    """本进程没有该 run 的句柄时，把 store 里仍"还会跑"的 run 落 stopped。

    对话归本进程所有（分片归属，见 admission.py），所以无句柄的活 run 只可能在等续跑
    （或已成孤儿）；打断意愿必须落到 run 记录本身，而不是只靠 120s 的会话级取消键 ——
    续跑起跑时会清掉那把键，且再热重载一次就把 run 重新捞起来。落 stopped 后它退出
    恢复集合，续跑在起跑前（_resume_still_wanted）看到它就放弃。
    同步函数、调用方在 runs.find 之后不得插入 await：保证与续跑"复查 + runtime.start
    登记句柄"这一同步段互斥（单进程事件循环内）。
    """
    if _chatv2_store is None or not run_id:
        return False
    meta = _chatv2_store.get_meta(run_id)
    if meta is None or (meta.user_id, meta.conversation_id) != (user_id, conversation_id):
        return False
    if meta.status not in _RESUMABLE_RUN_STATUSES:
        return False
    _chatv2_store.mark_finished(run_id, status="stopped")
    return True


async def _chat_v2_abort_active_run(
    user_id: str,
    conversation_id: str,
    *,
    set_cancel_signal: bool = True,
) -> Dict[str, Any]:
    """
    强制结束本会话在进程内的 chat_v2 run：设置取消标记、取消 worker 任务、finish run、清理 Redis 中的 active_chat_v2_run_id。
    用于 /cancel：避免仅发信号导致 run 仍 is_active → 新消息 409 conflict。
    """
    out: Dict[str, Any] = {"stopped": False, "run_id": None, "had_in_process_run": False}
    if set_cancel_signal and redis_client_user:
        cancel_key = get_conversation_cancel_key(user_id, conversation_id)
        redis_client_user.set(cancel_key, "1", ex=120)

    run_id: Optional[str] = None
    run: Optional[_ChatV2Run] = None
    task: Optional["asyncio.Task[Any]"] = None

    _pr = runtime.runs.find(conversation_id)
    if isinstance(_pr, _ChatV2Run) and _pr.user_id == user_id:
        run = _pr
        run_id = str(getattr(run, "run_id", "") or "").strip() or None
    if run and not run.done and run.worker_task and not run.worker_task.done():
        task = run.worker_task
        out["had_in_process_run"] = True
    if run is not None and not run.done:
        # 进程内直接置停：不等 stop watcher 的 tick —— 让随后 task.cancel 触发的
        # CancelledError 分支确定性地看到 stop_requested（打断快照据此落盘）。
        await run.stop()

    if not run_id:
        # 无进程内句柄：从 runs.find 到 _stop_stored_run 之间不得有 await（见其文档）。
        try:
            # 等续跑的 run 先落 stopped（会话指针可能已被清，latest 索引兜底找到它）
            latest = _chatv2_store.get_latest_run_id(user_id, conversation_id) if _chatv2_store else ""
            if _stop_stored_run(user_id, conversation_id, latest):
                runtime.clear_session_active_run(conversation_id, owner_id=user_id, run_id=latest)
                out["stopped"] = True
                out["run_id"] = latest
                out["note"] = "stopped_pending_resume"
        except Exception:
            logger.exception("[chat_v2_abort] stop stored run failed user=%s conv=%s", user_id, conversation_id)
        try:
            rkey = f"conversation:{user_id}:{conversation_id}"
            if not out.get("stopped") and redis_client_user and redis_client_user.exists(rkey):
                # 只需 active_chat_v2_run_id：直接读根 key（权威源），不装载消息
                _raw_m = redis_client_user.get(rkey)
                conv: Optional[Dict[str, Any]] = json.loads(_raw_m) if _raw_m else None
                rid = str(conv.get("active_chat_v2_run_id") or "").strip() if isinstance(conv, dict) else ""
                if rid:
                    _stop_stored_run(user_id, conversation_id, rid)
                    runtime.clear_session_active_run(conversation_id, owner_id=user_id, run_id=rid)
                    out["stopped"] = True
                    out["run_id"] = rid
                    out["note"] = "cleared_stale_redis_active_run"
        except Exception:
            pass
        if not out.get("stopped"):
            out["note"] = "no_in_process_run"
        return out

    out["run_id"] = run_id

    if run is None:
        _stop_stored_run(user_id, conversation_id, run_id)
        runtime.clear_session_active_run(conversation_id, owner_id=user_id, run_id=run_id)
        out["stopped"] = True
        out["note"] = "run_handle_missing_cleared_redis"
        return out

    if run.done:
        runtime.clear_session_active_run(conversation_id, owner_id=user_id, run_id=run_id)
        out["stopped"] = True
        out["note"] = "run_already_done"
        return out

    if task and not task.done():
        task.cancel()
        # 用 asyncio.wait（而非 wait_for + await task）等 worker 收尾：被 cancel 的 worker
        # 经 _v2_worker 的 finally 抛出 CancelledError 结束，wait 不会去 result() 它、也就不会
        # 把这个 CancelledError 重新抛出来。早先 `await asyncio.wait_for(task)` 会把 worker 的
        # CancelledError 冒泡成本 handler 的异常，被 Starlette 当 500 —— 表现为"打断对话偶发 500"。
        # 真正属于本请求的取消（客户端断开）仍会让 asyncio.wait 抛 CancelledError，正常向上传播。
        _done, pending = await asyncio.wait({task}, timeout=60.0)
        if pending:
            logger.error(
                "[chat_v2_abort] worker 未在 60s 内结束 user=%s conv=%s run=%s",
                user_id,
                conversation_id,
                run_id,
            )
            await run.finish()
            runtime.clear_session_active_run(conversation_id, owner_id=user_id, run_id=run_id)
            out["stopped"] = False
            out["error"] = "worker_did_not_finish_in_time"
            return out

    if not run.done:
        await run.finish()
    runtime.clear_session_active_run(conversation_id, owner_id=user_id, run_id=run_id)
    out["stopped"] = True
    out["note"] = "aborted"
    return out


async def _inbox_sse_register(user_id: str) -> "asyncio.Queue[str]":
    q: "asyncio.Queue[str]" = asyncio.Queue()
    async with _inbox_sse_lock:
        _inbox_sse_subscribers.setdefault(user_id, set()).add(q)
    return q


async def _inbox_sse_unregister(user_id: str, q: "asyncio.Queue[str]") -> None:
    async with _inbox_sse_lock:
        subs = _inbox_sse_subscribers.get(user_id)
        if not subs:
            return
        subs.discard(q)
        if not subs:
            del _inbox_sse_subscribers[user_id]


async def _inbox_sse_broadcast_line(user_id: str, line: str) -> None:
    async with _inbox_sse_lock:
        targets = list(_inbox_sse_subscribers.get(user_id, ()))
    for q in targets:
        try:
            q.put_nowait(line)
        except Exception:
            pass


@app.get("/api/user/conversation-pins")
async def get_conversation_pins(user_id: str = Depends(get_current_user_id)):
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not available")
    return await asyncio.to_thread(read_pins, redis_client_user, user_id)


@app.post("/api/user/conversation-pins")
async def post_conversation_pins(
    body: Dict[str, Any] = Body(...),
    user_id: str = Depends(get_current_user_id),
):
    """operations: add/remove(id), move(id, anchor_id, after), initialize(conversation_ids).

    set_collapsed(id, collapsed) 显式设置折叠；initialize_collapsed(collapsed_ids) 仅首次迁移。
    add 不移动已存在项；move 不复活已删除项；initialize 仅首次生效。
    start=true 指向列表头，无锚点默认追加。每批操作原子提交，响应及 SSE 为整桶。
    """
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not available")
    raw = body.get("operations")
    if not isinstance(raw, list) or not raw or len(cast(List[Any], raw)) > 500:
        raise HTTPException(status_code=422, detail="operations must contain 1..500 operations")
    operations: List[Dict[str, Any]] = []
    for value in cast(List[Any], raw):
        if not isinstance(value, dict):
            raise HTTPException(status_code=422, detail="Invalid pin operation")
        op = cast(Dict[str, Any], value)
        if op.get("op") not in ("add", "remove", "move", "initialize", "set_collapsed", "initialize_collapsed"):
            raise HTTPException(status_code=422, detail="Unknown pin operation")
        if op["op"] in ("initialize", "initialize_collapsed"):
            ids = op.get("conversation_ids" if op["op"] == "initialize" else "collapsed_ids")
            if not isinstance(ids, list) or len(cast(List[Any], ids)) > 500 or any(
                not isinstance(x, str) or not x.strip() or len(x) > 200 for x in cast(List[Any], ids)
            ):
                raise HTTPException(status_code=422, detail="Invalid conversation_ids")
        elif not isinstance(op.get("id"), str) or not op["id"].strip() or len(op["id"]) > 200:
            raise HTTPException(status_code=422, detail="Invalid conversation id")
        if op["op"] == "set_collapsed" and not isinstance(op.get("collapsed"), bool):
            raise HTTPException(status_code=422, detail="collapsed must be boolean")
        if "anchor_id" in op and not isinstance(op["anchor_id"], str):
            raise HTTPException(status_code=422, detail="Invalid anchor_id")
        if any(k in op and not isinstance(op[k], bool) for k in ("after", "start")):
            raise HTTPException(status_code=422, detail="after/start must be boolean")
        operations.append(op)
    state = await asyncio.to_thread(patch_pins, redis_client_user, user_id, operations)
    await _inbox_sse_broadcast_line(user_id, f"data: {json.dumps({'type': 'conversation_pins', **state})}\n\n")
    return state


async def _inbox_sse_notify_conversation_history_changed(
    user_id: str, conversation_id: str, *, pending_wake_needs_key: bool = False,
) -> None:
    """Invalidate history after a receipt is persisted, independently of run status."""
    payload: Dict[str, Any] = {"type": "conversation_history_changed", "conversation_id": conversation_id}
    if pending_wake_needs_key:
        payload["pending_wake_needs_key"] = True
    await _inbox_sse_broadcast_line(user_id, f"data: {json.dumps(payload)}\n\n")


async def _inbox_sse_notify_reply_update(
    user_id: str, conversation_id: str, protected: bool, *, authorization_changed: bool = False,
) -> None:
    payload = {"type": "reply_recommendations_changed", "conversation_id": conversation_id,
               "authorization_changed": authorization_changed, "protected": protected}
    await _inbox_sse_broadcast_line(user_id, f"data: {json.dumps(payload)}\n\n")


async def _inbox_sse_notify_conversation_run(
    user_id: str,
    conversation_id: str,
    running: bool,
    run_id: Optional[str] = None,
) -> None:
    payload: Dict[str, Any] = {"type": "conversation_run", "conversation_id": conversation_id, "running": running}
    # 带上本轮 run_id：Desktop 接收端据此走增量跟随路径（无 run_id 时增量无法触发，退化为全量 refetch）。
    if run_id:
        payload["run_id"] = str(run_id)
    line = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
    await _inbox_sse_broadcast_line(user_id, line)


async def _inbox_sse_notify_cowriter_layout(
    user_id: str,
    conversation_id: str,
    layout: Optional[Dict[str, Any]],
    seq: int,
) -> None:
    """协同布局改动 → 广播给该用户所有在线端（Desktop / 移动端），实现跨端实时跟随。

    为什么走 inbox 通道而不是 chat SSE：工具驱动的那条帧是 `runner.emit()` 发的，活在**一次
    run 的流**里 —— 没有 run 在跑时根本没有那条流，而"用户在手机上划走马灯"恰恰是 run 之外的
    动作。inbox SSE 是 per-user 的常驻订阅（客户端一直挂着），是唯一能触达空闲端的通道。

    帧格式**用整桶**（layout 就是 cowriter_layout 本身，不带 layout_mode）：Desktop 的
    applyCowriterLayoutFromServerPayload 对"无 layout_mode"正是走分桶分支（与 hydrate 同一条
    路径），移动端 collabLayoutFromConversationMeta 同理。工具驱动那条 delta 帧带 layout_mode、
    走单模式分支，两者并存互不影响。

    不带来源标识：两端都有 `seq <= 已应用 → 丢弃` 的守卫，发起方收到自己的回声要么被 seq 挡掉、
    要么幂等地再套一遍同样的状态；而两端的写入都发生在用户操作回调里、不在"跟随后自动回写"的
    effect 里，所以不存在回声→再写→再广播的环。
    """
    payload: Dict[str, Any] = {
        "type": "cowriter_layout",
        "conversation_id": conversation_id,
        "seq": int(seq),
        "layout": layout if isinstance(layout, dict) else None,
    }
    line = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
    await _inbox_sse_broadcast_line(user_id, line)


async def _inbox_sse_notify_cobrowser_shared_selection(
    user_id: str,
    conversation_id: str,
    selection: Dict[str, Any],
) -> None:
    """Deliver shared-tab selection over the existing idle-client inbox SSE.

    Its CAS/tombstone authority remains separate from cowriter_layout; inbox is
    only the established real-time delivery channel for workspace selection.
    """
    payload: Dict[str, Any] = {
        "type": "cobrowser_shared_selection",
        "conversation_id": conversation_id,
        "selection": selection,
    }
    line = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
    await _inbox_sse_broadcast_line(user_id, line)


async def _inbox_sse_notify_cobrowser_shared_tabs_changed(user_id: str, conversation_id: str) -> None:
    """Invalidate one workspace's shared-tab metadata through the realtime inbox."""
    line = f"data: {json.dumps({'type': 'cobrowser_shared_tabs_changed', 'conversation_id': conversation_id}, ensure_ascii=False)}\n\n"
    await _inbox_sse_broadcast_line(user_id, line)


async def _inbox_sse_notify_conversation_unread(user_id: str, conversation_id: str, unread: bool) -> None:
    payload = {"type": "conversation_unread", "conversation_id": conversation_id, "unread": unread}
    line = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
    await _inbox_sse_broadcast_line(user_id, line)


def _on_session_run_marked(session: Any, run_id: str) -> None:
    """框架活跃标记写入后的产品语义层（原 _chat_v2_write_active_run_meta 的 wire 部分）：
    run 起跑视为已读（清 chat_v2_unread，patch_meta 手术写）+ inbox 广播 running=True。
    标记本体（active_chat_v2_run_id/started_at）已由框架单一 owner 写好，此处不碰。"""
    uid = str(getattr(session, "owner_id", "") or "")
    cid = str(getattr(session, "session_id", "") or "")
    if not uid or not cid:
        return
    had_unread = False
    try:
        if redis_client_user is not None:
            raw = redis_client_user.get(f"conversation:{uid}:{cid}")
            if raw:
                _m: Dict[str, Any] = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
                had_unread = bool(isinstance(_m, dict) and _m.get("chat_v2_unread"))  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
        if had_unread and _kernel_database is not None:
            _kernel_database.patch_meta(cid, {"chat_v2_unread": None}, owner_id=uid)
    except Exception:
        logger.exception("on_session_run_marked unread handling failed conv=%s", cid)

    async def _notify() -> None:
        await _inbox_sse_notify_conversation_run(uid, cid, True, run_id=run_id)
        if had_unread:
            await _inbox_sse_notify_conversation_unread(uid, cid, False)

    try:
        asyncio.create_task(_notify())
    except RuntimeError:
        pass


def _cobrowser_reap_after_run(user_id: str, conversation_id: str) -> None:
    """run 落幕后，给**持有该对话浏览器窗口的执行端**发一个「复查是否可回收」的信号。

    这是架构文档里挂了很久的遗留项。注意它**不是**「run 结束就关窗口」——浏览器窗口归属对话
    而非某一次 run，下一轮 agent 很可能接着用同一个页面（登录态、滚动位置都在里面）。执行端侧
    ``conversation.reapIfOrphan`` 的判据与 idle GC 完全一致（无消费者 **且** 已闲置超 TTL），
    所以这个信号的作用只是**提前触发一次判定**，让早就闲置的窗口不用等下一次 5 分钟扫描。

    工程约束：全程 best-effort，绝不影响 run 的落幕流程——
    - 后台任务 fire-and-forget，不 await，不抛错到调用方（与相邻的 _notify 同款）；
    - 先查该对话有没有窗口记录，没有就直接返回，不去打扰任何执行端（绝大多数 run 走这条）；
    - 只发给记录里实际持有窗口的那些 executor，不需要路由推断；
    - 执行端离线/不支持/超时都静默忽略，idle GC 本来就会兜底。
    """
    if not redis_client_user or not user_id or not conversation_id:
        return

    async def _go() -> None:
        try:
            windows = await asyncio.to_thread(
                cobrowser_store.list_conversation_windows, redis_client_user, user_id, conversation_id
            )
            if not windows:
                return
            device_ids = {str(w.get("executor_id") or "").strip() for w in windows}
            device_ids.discard("")
            for device_id in device_ids:
                try:
                    await _send_run_tool_and_wait_stream(
                        user_id=user_id,
                        device_id=device_id,
                        task_id=uuid.uuid4().hex,
                        tool_name="local_browser_relay",
                        arguments={"command": "conversation.reapIfOrphan", "args": {}},
                        stream_sink=None,
                        timeout_seconds=8.0,
                        conversation_id=conversation_id,
                    )
                except Exception:  # noqa: BLE001
                    # 离线/无浏览器能力/超时：不是错误，idle GC 会兜底。
                    pass
        except Exception:  # noqa: BLE001
            logger.debug("cobrowser reap-after-run skipped conv=%s", conversation_id, exc_info=True)

    try:
        asyncio.create_task(_go())
    except RuntimeError:
        pass


def _on_session_run_cleared(session: Any, run_id: str, reason: str) -> None:
    """框架撤标后的产品语义层（原 _chat_v2_clear_redis_active_run 的 wire 部分）：
    run 结束标未读 + inbox 广播 running=False。reason="stale"（sanitize 清陈旧指针，
    用户此刻正打开会话）不标未读 —— 与旧 sanitize 落地清的语义一致。"""
    uid = str(getattr(session, "owner_id", "") or "")
    cid = str(getattr(session, "session_id", "") or "")
    if not uid or not cid:
        return
    set_unread = reason != "stale"
    if set_unread and _kernel_database is not None:
        try:
            _kernel_database.patch_meta(cid, {"chat_v2_unread": True}, owner_id=uid)
        except Exception:
            logger.exception("on_session_run_cleared unread handling failed conv=%s", cid)

    async def _notify() -> None:
        await _inbox_sse_notify_conversation_run(uid, cid, False, run_id=run_id)
        if set_unread:
            await _inbox_sse_notify_conversation_unread(uid, cid, True)

    try:
        asyncio.create_task(_notify())
    except RuntimeError:
        pass

    # 浏览器窗口：run 落幕后提前触发一次「是否可回收」判定（best-effort，不影响落幕流程）。
    _cobrowser_reap_after_run(uid, cid)

    # S5B：若本对话是一个 flops 子 agent（meta 带 subagent_spawner_conversation_id），它这一轮
    # 跑完 → 更新注册表状态；track=notify 时把完成信号 push 回 spawner 对话并唤醒它。
    # 并列跑多对多订阅 fan-out（任意对话订阅任意对话；原生已通知的 spawner 会被剔除去重）。best-effort。
    if redis_client_user is not None:
        try:
            rec = get_subagent_session(redis_client_user, uid, cid) or {}
            meta = json.loads(redis_client_user.get(f"conversation:{uid}:{cid}") or "{}")
            state = _chatv2_store.get_meta(run_id) if _chatv2_store is not None else None
            terminal_reason = "interrupted" if reason == "stale" else str(getattr(state, "status", "") or reason)
            # Suspended work resumes under the same run identity. It is not a
            # completion, even though its active marker has just been cleared.
            if terminal_reason not in {"suspended", "running"} and not meta.get("pending_user_interaction"):
                revision = str(rec.get("notification_revision") or "") if rec.get("status") in {"spawned", "running", "awaiting_input"} else ""
                if _conversation_still_busy(uid, cid, meta):
                    revision = ""  # A newer queued delegation owns the wait, not this terminal run.
                _capture_cloud_completion(uid, cid, run_id, terminal_reason, wait_revision=revision)
                asyncio.create_task(_conversation_run_finalize_notify(uid, cid, run_id, terminal_reason, wait_revision=revision))
        except RuntimeError:
            pass

    # ── 撤标后复查（消费者侧的另一半，配 enqueue/inject 端点的「先 RPUSH 再读标记」）──
    #
    # 「收束前查队列」单独并不够：查（收束点）与落幕（此处撤标）之间不是原子的，
    # 落在这个窗口里的入队/穿插会两头落空 —— 生产者看见标记还在，判定「交给收束点
    # 消费」而不自起 run；收束点却已经过去了。撤标之后再查一遍就把窗口封死：
    #
    #   RPUSH 在收束点之前   → 收束点自己消费（穿插续跑 / 待发起新 run）
    #   RPUSH 落在窗口里     → 本处复查看见 → spawn drain run
    #   RPUSH 在撤标之后     → 生产者读到标记已空 → 自己 spawn
    #
    # 两侧都 spawn 也无害：drain run 起跑后队列已空则 plan_step 直接 send_queue_empty 收束。
    #
    # 残留穿插条目先扫回待发队列（取消/挂起/报错落幕同理）—— 穿插队列没有「无活跃 run
    # 时的消费者」，留在那儿就是下一轮莫名冒出来；扫回待发队列则在 UI 里可见、
    # 并复用待发队列那套既有机械。挂起时**只扫不发**（挂起本就不该自动续跑），
    # 由 _spawn_send_queue_drain_run 的 pending_user_interaction 门禁把住。
    if not redis_client_user:
        return
    try:
        moved = sweep_user_injections_into_send_queue(redis_client_user, uid, cid)
        if moved:
            _bg_trigger_log.info(
                "SWEEP 穿插残留 %d 条 → 待发队列队首 conv=%s reason=%s", moved, cid, reason
            )
        if send_queue_count(uid, cid) <= 0:
            return
    except Exception:
        logger.exception("撤标后队列复查失败 conv=%s", cid)
        return
    # 加密对话：本回调仍跑在 run 的 worker task 上下文里，K_conv/K_agent contextvar
    # 还活着；create_task 复制当前 context，spawn 出去的 drain run 直接复用，不必
    # 让客户端重新提供 wire（那正是 d56d909「wire 缺失 → 400 被吞 → 消息搁浅」的土壤）。
    try:
        asyncio.create_task(_spawn_send_queue_drain_run(uid, cid, reuse_ambient_keys=True))
    except RuntimeError:
        pass


async def _inbox_sse_notify_task_status(
    user_id: str,
    conversation_id: str,
    task_id: str,
    status: str,
    device_id: str = "",
    description: str = "",
    exit_code: Optional[int] = None,
) -> None:
    """后台任务级实时状态：任务启动/完成/失败时推给该用户全部在线端。
    与 conversation_run 互补——conversation_run 覆盖「agent 在跑」，本事件覆盖「agent 未跑
    但后台任务还在跑」。接收端据 status 增删会话运行集，驱动 tab ⏳ 与 pill 脉冲/刷新。"""
    payload: Dict[str, Any] = {
        "type": "task_status",
        "conversation_id": conversation_id,
        "task_id": task_id,
        "status": status,
        "device_id": device_id or "",
        "description": description or "",
    }
    if exit_code is not None:
        try:
            payload["exit_code"] = int(exit_code)
        except Exception:
            payload["exit_code"] = exit_code
    line = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
    await _inbox_sse_broadcast_line(user_id, line)


async def _inbox_sse_notify_executor_task(
    user_id: str, conversation_id: str, task_id: str, status: str,
    device_id: str, description: str, exit_code: Optional[int], *, clear_legacy_id: bool = False,
) -> None:
    """Publish the status of the logical task after recording a member's event."""
    if redis_client_user is None:
        return
    identity = background_task_aliases(redis_client_user, user_id, [task_id]).get(task_id)
    if identity:
        # Legacy executors can initially announce a task before learning its session ID.
        if clear_legacy_id:
            await _inbox_sse_notify_task_status(user_id, conversation_id, task_id, "exited", device_id)
        active = running_bg_task_ids_by_conversation_checked(redis_client_user, user_id, [conversation_id])
        if active is None:
            return
        if identity in active.get(conversation_id, []):
            status, exit_code = "running", None
        elif status == "running":
            return
        elif status == "disconnected":
            # The pinned Desktop task reducer recognizes "exited" as a removal.
            status = "exited"
        else:
            assoc = get_subagent_task_assoc(redis_client_user, user_id, task_id) or {}
            latest = get_subagent_session(redis_client_user, user_id, str(assoc.get("session_id") or "")) or {}
            if (latest.get("device_id") == device_id and latest.get("kind") == assoc.get("kind")
                    and latest.get("spawner_conversation_id") == conversation_id
                    and latest.get("status") in ("done", "failed")):
                status = "failed" if latest["status"] == "failed" else "exited"
                exit_code = latest.get("exit_code")
        task_id = identity
    await _inbox_sse_notify_task_status(
        user_id, conversation_id, task_id, status, device_id, description, exit_code,
    )


def _executor_event_can_wake(user_id: str, device_id: str, task_id: str) -> bool:
    """Recheck the original grant before scheduling a wake."""
    ids = _xshare.parse_shared_id(device_id)
    if ids is None:
        return True
    owner, raw = ids
    record = _xshare.load_task_actor(redis_client_user, owner, raw, task_id)
    return bool(record and record.get("actor") == user_id
                and _xshare.task_grant_active(redis_client_user, owner, raw, record))


def _shared_executor_event_keys(data: Dict[str, Any], route: "_xshare.EventRoute") -> Dict[str, Any]:
    """被授权方任务的回传事件：只放行**核对过**的 k_conv_wire。

    钥匙来自主人的机器，必须证明它就是派发时下发给执行端暂存的那把（任务账里的
    sha256(nonce‖K_conv) 摘要）；对不上 / 没有摘要 / 已撤权 → 当作没带钥匙。K_agent 从不交给
    主人机器，事件里带的 k_agent_wire 一律丢弃（加密 agent 唤醒走 conv 级 keystash 桥）。
    解出来的钥匙只用于比对，不落地、不进日志。
    """
    out = dict(data)
    out.pop("k_agent_wire", None)
    wire = out.pop("k_conv_wire", None)
    if not (route.granted and route.task_record and isinstance(wire, str) and wire.strip()):
        return out
    try:
        from flops_agent.crypto import decrypt_with_transport_priv
        kc = decrypt_with_transport_priv(TRANSPORT_KEY, base64.b64decode(wire.strip()))
    except Exception:
        logger.warning("shared executor event: k_conv_wire unwrap failed task=%s", out.get("task_id"))
        return out
    if len(kc) == 32 and _xshare.verify_kconv(route.task_record, kc):
        out["k_conv_wire"] = wire.strip()
    else:
        logger.warning("shared executor event: k_conv_wire does not match escrowed key task=%s", out.get("task_id"))
    return out


def _reap_dead_bg_tasks_for_device_sync(
    user_id: str, device_id: str, task_pairs: List[Tuple[str, str]]
) -> None:
    """把某执行端名下已死的后台任务从会话运行集 + 设备反向索引里剔除（同步 Redis 部分）。
    task_pairs=[(conv_id, task_id), ...]。仅做 Redis 剔除，SSE 通知由调用方异步发。"""
    if redis_client_user is None or not user_id or not device_id:
        return
    for conv_id, task_id in task_pairs:
        try:
            remove_running_bg_task(redis_client_user, user_id, conv_id, task_id)
        except Exception as _e:
            logger.warning(f"reap remove_running_bg_task failed task={task_id}: {_e}")
        try:
            remove_running_bg_task_device_index(
                redis_client_user, user_id, device_id, conv_id, task_id
            )
        except Exception as _e:
            logger.warning(f"reap remove device index failed task={task_id}: {_e}")


async def _reap_shared_actor_tasks(
    owner_user_id: str, device_id: str, live_ids: Optional[Set[str]], *, reason: str
) -> None:
    """对账被授权方在 (owner, device) 上的后台任务：live_ids=None 表示整机已判死（掉线宽限到期）。"""
    if redis_client_user is None:
        return
    try:
        actors = await asyncio.to_thread(_xshare.shared_actors, redis_client_user, owner_user_id, device_id)
    except Exception:
        return
    pub = _xshare.compose_shared_id(owner_user_id, device_id)
    for actor in actors:
        try:
            indexed = await asyncio.to_thread(get_running_bg_tasks_for_device, redis_client_user, actor, pub)
            dead = list(indexed) if live_ids is None else dead_tasks_from_snapshot(indexed, live_ids)
            if dead:
                await _reap_dead_bg_tasks_for_device(actor, pub, dead, reason=reason)
        except Exception as _e:
            logger.warning(f"shared actor reap failed actor={actor} device={device_id}: {_e}")


async def _reap_dead_bg_tasks_for_device(
    user_id: str, device_id: str, task_pairs: List[Tuple[str, str]], *, reason: str
) -> None:
    """执行端掉线 / 快照差集判定为已死的后台任务：剔除运行集 + 广播 task_status(disconnected)，
    让 tab ⏳ / pill 实时熄灯。幂等——SREM 本身幂等，重复剔除无副作用。"""
    if not task_pairs:
        return
    await asyncio.to_thread(
        _reap_dead_bg_tasks_for_device_sync, user_id, device_id, task_pairs
    )
    logger.info(
        "reaped %d dead bg task(s) for user=%s device=%s reason=%s",
        len(task_pairs), user_id, device_id, reason,
    )
    for conv_id, task_id in task_pairs:
        try:
            await _inbox_sse_notify_executor_task(
                user_id,
                conversation_id=conv_id,
                task_id=task_id,
                status="disconnected",
                device_id=device_id,
                description="",
                exit_code=None,
            )
        except Exception as _e:
            logger.warning(f"reap notify task_status(disconnected) failed task={task_id}: {_e}")


async def _inbox_sse_notify_pending_decision(
    user_id: str, conversation_id: str, kind: str
) -> None:
    """挂起待决策的**用户级**提醒（四类对齐用）。

    授权类（conversation_access / titles_authorization）本就在发起处单独发了带载荷的
    conversation_access_request / conversation_titles_request 事件；safety / ask 此前只有
    run-SSE —— 后台触发的 run 撞上敏感确认或提问时，用户没打开那个对话就完全看不到，那一轮
    一直挂着等不到人。这里补一条**不带任何敏感载荷**的轻提醒：只说"哪条对话有一个什么类型的
    待决策"，客户端据此去拉 GET 会话（那里有 pending_decision 的完整投影）。
    不带载荷也就不会在加密对话上泄漏内容。"""
    payload: Dict[str, Any] = {
        "type": "pending_decision_waiting",
        "conversation_id": str(conversation_id or ""),
        "kind": str(kind or ""),
    }
    line = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
    await _inbox_sse_broadcast_line(user_id, line)


async def _inbox_sse_notify_sidebar_refresh(
    user_id: str,
    reason: str = "structure",
    origin_client_instance_id: Optional[str] = None,
) -> None:
    """通用结构刷新信号：本用户其他标签页收到后 silent 拉一次 conversations / projects / folders。
    reason 仅作日志 / 调试提示用，前端可不读。
    origin_client_instance_id：发起这次写的标签页 id（从 X-Client-Instance-Id 取），客户端比对自家 cid
    后会 skip 自回显。None 时不带，前端无法 skip（兼容旧客户端 / 服务端内部触发）。"""
    payload: Dict[str, Any] = {"type": "sidebar_refresh", "reason": reason}
    if origin_client_instance_id:
        payload["origin_client_instance_id"] = origin_client_instance_id
    line = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
    await _inbox_sse_broadcast_line(user_id, line)


async def _inbox_sse_notify_conversation_summary(
    user_id: str,
    conversation_id: str,
    summary: Dict[str, Any],
) -> None:
    """智能概括落库后推送窄卡片 patch，在线端无需重拉完整列表。"""
    payload = {
        "type": "conversation_summary",
        "conversation_id": conversation_id,
        "summary": summary,
    }
    await _inbox_sse_broadcast_line(
        user_id, f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
    )


# 给 backend/routers/*（按职责拆分的子路由）一个统一入口触发上面这条
emitters.inbox_sidebar_refresh_emitter = _inbox_sse_notify_sidebar_refresh


async def _inbox_sse_notify_remote_dictation(user_id: str, payload: Dict[str, Any]) -> None:
    """远程听写帧（跨设备语音输入）：手机 ASR 结果经 routers/asr.py tee 到这里，电脑端从
    inbox SSE 收 begin/result/done 灰字流。payload 已由发送方拼好（event/session_id/
    forward_device_id/text 等），这里只补 type 并广播给该用户全部在线端 —— inbox SSE 是
    用户级广播，接收端按 forward_device_id 判断是否发给自己。"""
    line = f"data: {json.dumps({'type': 'remote_dictation', **payload}, ensure_ascii=False)}\n\n"
    await _inbox_sse_broadcast_line(user_id, line)


# 给 routers/asr.py（远程听写 tee）与 routers/remote_mic.py 的注入口，同上一条 slot 模式
emitters.remote_dictation_emitter = _inbox_sse_notify_remote_dictation


async def _inbox_sse_notify_remote_mic_invite(user_id: str, payload: Dict[str, Any]) -> None:
    """跨设备语音输入邀请（inbox SSE 定向通道）：目标手机在线（beacon 有活记录，正握 SSE）时，
    routers/remote_mic.py 把邀请经这条 SSE 帧下行，FlopsMobile 收到后弹应用内确认卡片
    （RemoteMicInviteOverlay）。payload 由发送方拼好（invite_id/desktop_name/desktop_device_id/
    target_device_id[新，四端按各自 beacon device_id 过滤]/phone_token_hash[iOS 兜旧 App 构建]），
    这里只补 type 并广播 —— 用户级广播，非目标端按 device_id 不匹配或未知 type 静默忽略。"""
    line = f"data: {json.dumps({'type': 'remote_mic_invite', **payload}, ensure_ascii=False)}\n\n"
    await _inbox_sse_broadcast_line(user_id, line)


# 给 routers/remote_mic.py（前台邀请 tee）的注入口，同上一条 slot 模式
emitters.remote_mic_invite_emitter = _inbox_sse_notify_remote_mic_invite


async def _inbox_sse_notify_cobrowser_proxy_preference(user_id: str, payload: Dict[str, Any]) -> None:
    """内建浏览器在线代理方案/激活变更实时通知（inbox SSE）。"""
    line = f"data: {json.dumps({'type': 'cobrowser_proxy_preference_changed', **payload}, ensure_ascii=False)}\n\n"
    await _inbox_sse_broadcast_line(user_id, line)


emitters.cobrowser_proxy_preference_emitter = _inbox_sse_notify_cobrowser_proxy_preference


#: inbox（侧栏 running/unread）真正会从根 blob 里读的顶层字段。两个调用方都只读这两个，
#: 作为 _inbox_snapshot_conv_pairs(only_fields=...) 的实参跳过绝大多数 json.loads。
#: 往覆盖循环里加字段时**必须**同步加到这里，否则新字段会恒为 None。
_INBOX_FLAG_FIELDS: Tuple[str, ...] = ("active_chat_v2_run_id", "chat_v2_unread")


def _inbox_snapshot_conv_pairs(
    user_id: str,
    only_conv_ids: Optional[List[str]] = None,
    only_fields: Optional[Tuple[str, ...]] = None,
    *,
    raise_on_error: bool = False,
) -> List[Tuple[str, Dict[str, Any]]]:
    """一次 MGET 批量取出该用户全部对话 JSON，返回 [(conv_id, conv_data_dict), ...]。

    取代过去"对每个对话顺序 exists()+get() 两次同步 RTT"的写法——用户对话攒多了
    会在调用线程上打出几百次串行 Redis 往返；这里收敛成一次 MGET。
    注意：本函数仍是同步 Redis，调用方必须在线程池里跑（asyncio.to_thread），
    不能直接在事件循环上调，否则照样阻塞 loop。

    ``only_conv_ids``：限定读这几条（跳过 SMEMBERS 整表）。会话列表分页时只需要当页
    那 20 条的 running/unread，没必要把该用户全部对话的根 blob（每条 1~12KB，攒到
    900 条就是几 MB + 同样规模的 json.loads）都拉一遍。inbox SSE 快照仍传 None 走全量。

    ``only_fields``：**声明调用方只会读这几个顶层标量字段**，换取跳过绝大多数 json.loads。
    根 blob 的体积几乎全是 messages，而 inbox 只要 active_chat_v2_run_id / chat_v2_unread
    两个顶层布尔量。JSON 里的 key 必然以 ``"字段名"`` 的字面量出现，所以原始字节里
    连这个子串都搜不到时，该字段在对象里必然不存在——此时回一个空 dict 即可，
    调用方 ``.get(field)`` 得 None，与真解出来再取一个不存在的 key 完全等价。
    实测 steven 的 927 条里 917 条（99%）两个 key 都不出现：整段 191ms → 15ms。
    命中任一 key 的那几条仍走完整解析，语义不打折。
    传 None 则一律完整解析（需要读其它字段的调用方必须走这条路）。"""
    pairs: List[Tuple[str, Dict[str, Any]]] = []
    if not redis_client_user:
        if raise_on_error:
            raise RuntimeError("redis unavailable")
        return pairs
    if only_conv_ids is not None:
        conv_ids = [str(c) for c in only_conv_ids if c]
    else:
        conversations_key = f"conversations:{user_id}"
        try:
            conversation_ids = redis_client_user.smembers(conversations_key)
        except Exception:
            if raise_on_error:
                raise
            return pairs
        conv_ids = [
            (raw.decode("utf-8") if isinstance(raw, bytes) else str(raw))
            for raw in (conversation_ids or [])
        ]
    if not conv_ids:
        return pairs
    keys = [f"conversation:{user_id}:{cid}" for cid in conv_ids]
    try:
        values: List[Any] = redis_client_user.mget(keys)
    except Exception:
        if raise_on_error:
            raise
        return pairs
    # only_fields 的字节探针：JSON 里的 key 一定是 `"字段名"` 这个字面量（字段名全 ASCII，
    # 不受 ensure_ascii / 转义影响）。bytes / str 两种 redis 解码模式各备一份。
    probes_b: Optional[Tuple[bytes, ...]] = None
    probes_s: Optional[Tuple[str, ...]] = None
    if only_fields:
        probes_s = tuple(f'"{f}"' for f in only_fields)
        probes_b = tuple(p.encode("utf-8") for p in probes_s)
    for cid, val in zip(conv_ids, values):
        if not val:  # key 不存在 -> None，等价于旧逻辑的 exists() 为假，跳过
            continue
        if probes_b is not None:
            probes = probes_b if isinstance(val, (bytes, bytearray)) else cast(Tuple[str, ...], probes_s)  # probes_s 与 probes_b 同时置值
            if not any(p in cast(Any, val) for p in probes):
                # 这几个字段一个都不在原始字节里 → 解出来也全是缺席。给个空 dict：
                # 调用方 .get() 得 None，与完整解析等价，但省掉整条 blob 的 parse。
                # 注意仍要 append —— 空 dict 表示"根 key 存在但字段缺席"（覆盖成 False），
                # 与"根 key 不存在"（跳过、保留 SQLite 兜底）是两种不同语义。
                pairs.append((cid, {}))
                continue
        try:
            pairs.append((cid, _json_loads(val)))
        except Exception:
            continue
    return pairs


async def _register_executor_ws(
    key: Tuple[str, str], websocket: WebSocket, conn_id: str, started: float,
    msg: Dict[str, Any], core_version: str,
) -> None:
    user_id, device_id = key
    device_name = (msg.get("device_name") or "").strip() or "UnknownDevice"
    workspace_root = (msg.get("workspace_root") or "").strip()
    capabilities: List[Any] = cast(List[Any], msg.get("capabilities"))
    if not isinstance(capabilities, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— WS 载荷未必是 list
        capabilities = []
    # Redis 状态与连接表在同一临界区同步发布。网络关闭由独立任务负责。
    async with _executor_ws_lock:
        previous = _executor_ws_connections.get(key)
        previous_id = _executor_ws_ids.get(key)
        now = datetime.now(timezone.utc).isoformat()
        executor_key = f"local_executor:{user_id}:{device_id}"
        prev_registered_at = None
        prev_workspace_skills: Optional[List[Any]] = None
        if redis_client_user and redis_client_user.exists(executor_key):
            try:
                old: Dict[str, Any] = json.loads(redis_client_user.get(executor_key))
                if isinstance(old, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
                    prev_registered_at = old.get("registered_at")
                    pw = old.get("workspace_skills")
                    if isinstance(pw, list):
                        prev_workspace_skills = cast(List[Any], pw)
            except Exception:
                pass
        if msg.get("workspace_skills") is not None:
            workspace_skills = _normalize_workspace_skills_list(msg.get("workspace_skills"))
        else:
            workspace_skills = _normalize_workspace_skills_list(prev_workspace_skills)
        executor_data = {
            "user_id": user_id,
            "device_id": device_id,
            "device_name": device_name,
            "workspace_root": workspace_root,
            "capabilities": capabilities,
            "workspace_skills": workspace_skills,
            "core_version": core_version,
            "status": "online",
            "ws_connected": True,
            "last_heartbeat_at": now,
            "updated_at": now,
            "registered_at": (str(prev_registered_at).strip() if prev_registered_at else "") or now,
        }
        if redis_client_user:
            redis_client_user.sadd(f"local_executors:{user_id}", device_id)
            redis_client_user.set(executor_key, json.dumps(executor_data))
            # 重连即撤销「掉线待对账」标记：宽限期内回来的设备不该被 sweeper 对账掉。
            # 死掉的任务由随后补发的 task_snapshot 差集精确剔除，不误杀仍在跑的。
            try:
                clear_executor_pending_death(redis_client_user, user_id, device_id)
            except Exception as _e:
                _log_executor_ws("clear_pending_failed", conn_id, started, error_kind=type(_e).__name__, device_id=device_id)
        _executor_ws_connections[key] = websocket
        _executor_ws_ids[key] = conn_id
    if previous is not None:
        _log_executor_ws("takeover", conn_id, started, previous_id=previous_id, device_id=device_id)
        closer = asyncio.create_task(_close_executor_ws(previous, previous_id or conn_id, "takeover_close", device_id=device_id))
        _executor_ws_closers.add(closer)
        closer.add_done_callback(_executor_ws_closers.discard)


async def _unregister_executor_ws(
    key: Tuple[str, str], websocket: WebSocket, conn_id: str, started: float,
) -> bool:
    user_id, device_id = key
    async with _executor_ws_lock:
        if _executor_ws_connections.get(key) is not websocket:
            return False
        del _executor_ws_connections[key]
        _executor_ws_ids.pop(key, None)
        if redis_client_user:
            executor_key = f"local_executor:{user_id}:{device_id}"
            try:
                raw_record = redis_client_user.get(executor_key)
                if raw_record:
                    payload = json.loads(raw_record)
                    payload["status"] = "offline"
                    payload["ws_connected"] = False
                    payload["updated_at"] = datetime.now(timezone.utc).isoformat()
                    redis_client_user.set(executor_key, json.dumps(payload))
            except Exception as exc:
                _log_executor_ws("offline_write_failed", conn_id, started, error_kind=type(exc).__name__, device_id=device_id)
            # 给网络抖动和热重载留出对账宽限期。
            try:
                mark_executor_pending_death(
                    redis_client_user, user_id, device_id, pending_death_deadline(time.time()),
                )
            except Exception as exc:
                _log_executor_ws("mark_pending_failed", conn_id, started, error_kind=type(exc).__name__, device_id=device_id)
        return True


@app.websocket("/api/ws/executor")
async def ws_executor(websocket: WebSocket):
    """本地执行器 WebSocket 长连接：首条消息 auth，之后接收 run_tool、回复 stream_chunk + result。"""
    conn_id = uuid.uuid4().hex
    started = time.monotonic()
    key: Optional[Tuple[str, str]] = None
    authed_device_id: Optional[str] = None
    close_code: Optional[int] = None
    error_kind: Optional[str] = None
    try:
        await websocket.accept()
        _log_executor_ws("accepted", conn_id, started)
        raw = await websocket.receive_text()
        msg: Dict[str, Any] = json.loads(raw) if isinstance(raw, str) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
        if msg.get("type") != "auth":
            await websocket.send_json({"type": "auth_fail", "error": "First message must be auth"})
            return
        token = (msg.get("access_token") or msg.get("token") or "").strip()
        device_id = (msg.get("device_id") or "").strip()
        if not token or not device_id:
            await websocket.send_json({"type": "auth_fail", "error": "access_token and device_id required"})
            return
        from subsystems.releasing_system.executor_compat import is_core_version_supported

        core_raw = msg.get("core_version")
        core_reported = None
        if isinstance(core_raw, str):
            core_reported = core_raw.strip() or None
        elif core_raw is not None:
            core_reported = str(core_raw).strip() or None
        ok_cv, eff_core_ver, cv_err = is_core_version_supported(core_reported)
        if not ok_cv:
            await websocket.send_json({"type": "auth_fail", "error": cv_err})
            return
        user_id = get_user_id_from_token(token, websocket.app.state.redis_user)
        if not user_id:
            await websocket.send_json({"type": "auth_fail", "error": "Invalid token"})
            return
        await _register_executor_ws((user_id, device_id), websocket, conn_id, started, msg, eff_core_ver)
        key = (user_id, device_id)
        authed_device_id = device_id
        await websocket.send_json({"type": "auth_ok", "device_id": device_id})
        _log_executor_ws("auth_ok", conn_id, started, device_id=authed_device_id)

        while _executor_ws_connections.get(key) is websocket:
            raw = await websocket.receive_text()
            if _executor_ws_connections.get(key) is not websocket:
                break
            data: Dict[str, Any] = json.loads(raw) if isinstance(raw, str) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
            if data.get("type") == "portfwd_control_result":
                req_id = str(data.get("request_id") or "").strip()
                pending = _portfwd_control_pending.get(req_id)
                if pending and pending[0] == user_id and pending[1] == device_id and not pending[2].done():
                    pending[2].set_result(dict(data))
                continue
            if data.get("type") == "set_device_name_ack":
                req_id = (data.get("request_id") or "").strip()
                if req_id:
                    fut = _executor_set_name_pending.get(req_id)
                    if fut and not fut.done():
                        fut.set_result(dict(data))
                continue
            if str(data.get("type", "")).startswith("file_"):
                _file_bridge.receive(websocket, data)
                continue
            if data.get("type") == "update_capabilities":
                caps = data.get("capabilities")
                if isinstance(caps, list) and user_id and device_id and redis_client_user:
                    executor_key = f"local_executor:{user_id}:{device_id}"
                    if redis_client_user.exists(executor_key):
                        try:
                            payload: Dict[str, Any] = json.loads(redis_client_user.get(executor_key))
                            payload["capabilities"] = [str(c) for c in cast(List[Any], caps) if c]
                            payload["updated_at"] = datetime.now(timezone.utc).isoformat()
                            redis_client_user.set(executor_key, json.dumps(payload))
                        except Exception:
                            pass
                continue
            if data.get("type") == "update_workspace_skills":
                skills = data.get("workspace_skills")
                if user_id and device_id and redis_client_user:
                    executor_key = f"local_executor:{user_id}:{device_id}"
                    if redis_client_user.exists(executor_key):
                        try:
                            payload = json.loads(redis_client_user.get(executor_key))
                            payload["workspace_skills"] = _normalize_workspace_skills_list(
                                skills if isinstance(skills, list) else []
                            )
                            payload["updated_at"] = datetime.now(timezone.utc).isoformat()
                            redis_client_user.set(executor_key, json.dumps(payload))
                        except Exception:
                            pass
                continue
            # 共享执行端：这条连接认证的是主账号，但任务可能是被授权方派发的。事件归属由服务端
            # 自己记的任务账决定（executor_sharing.route_event），不信执行端报的 user_id。
            ev_uid, ev_did = user_id, device_id
            ev_route: Optional[_xshare.EventRoute] = None
            if data.get("type") in ("task_started", "task_finished") and redis_client_user is not None:
                ev_route = await asyncio.to_thread(
                    _xshare.route_event, redis_client_user, user_id, device_id,
                    str(data.get("task_id") or "").strip(), str(data.get("conversation_id") or "").strip(),
                )
                if ev_route.shared:
                    ev_uid, ev_did = ev_route.user_id, ev_route.device_id
                    data = _shared_executor_event_keys(data, ev_route)
            if (data.get("codex_control") or data.get("claude_control")) and data.get("type") in ("task_started", "task_finished"):
                asyncio.create_task(_receive_codex_task_event(websocket, ev_uid, ev_did, dict(data)))
                continue
            if data.get("type") == "task_started":
                # 执行端后台任务*启动*的异步推送：维护会话级「运行中后台任务」集合 + 实时广播 task_status。
                # 覆盖「agent 未跑但后台任务在跑」——tab ⏳ / pill 脉冲的数据源。SADD 幂等；执行端重连时
                # 对全部 running 任务重发本事件，服务端重启后借此重建集合。
                bg_tid = (data.get("task_id") or "").strip()
                conv_id_from_event = (data.get("conversation_id") or "").strip()
                if not bg_tid or not conv_id_from_event or not redis_client_user:
                    continue
                if data.get("kind") == "subagent":
                    try:
                        remember_subagent_background(
                            redis_client_user, ev_uid, bg_tid, ev_did, conv_id_from_event,
                            data.get("subagent_kind"), data.get("session_id"),
                        )
                        if redis_client_user.exists(f"task_finished_dedup:{bg_tid}"):
                            await websocket.send_json({"type": "task_event_ack", "task_id": bg_tid, "event": "started"})
                            continue
                    except Exception:
                        logger.warning("Unable to reconcile subagent start task=%s", bg_tid, exc_info=True)
                try:
                    add_running_bg_task(redis_client_user, ev_uid, conv_id_from_event, bg_tid)
                except Exception as _e:
                    logger.warning(f"add_running_bg_task failed task={bg_tid}: {_e}")
                # 设备反向索引双写：掉线对账 / 快照差集据此反查该设备名下运行任务。
                try:
                    add_running_bg_task_device_index(
                        redis_client_user, ev_uid, ev_did, conv_id_from_event, bg_tid
                    )
                except Exception as _e:
                    logger.warning(f"add device index failed task={bg_tid}: {_e}")
                try:
                    asyncio.create_task(
                        _inbox_sse_notify_executor_task(
                            ev_uid,
                            conversation_id=conv_id_from_event,
                            task_id=bg_tid,
                            status="running",
                            device_id=ev_did,
                            description=data.get("description") or "",
                            exit_code=None,
                            clear_legacy_id=True,
                        )
                    )
                except Exception as _e:
                    logger.warning(f"notify task_status(running) failed task={bg_tid}: {_e}")
                # 可靠投递 ack：让执行端 outbox 删掉 {task_id}|started 条目、停止重放（SADD 已幂等）。
                try:
                    await websocket.send_json(
                        {"type": "task_event_ack", "task_id": bg_tid, "event": "started"}
                    )
                except Exception:
                    pass
                continue
            if data.get("type") == "task_finished":
                # 执行端后台任务完成的异步推送：脱离当前 run_tool，不经投递中枢（link）。
                # 重连重发可能让同一 task_id 多次出现——用 Redis SETNX 做幂等。
                bg_tid = (data.get("task_id") or "").strip()
                conv_id_from_event = (data.get("conversation_id") or "").strip()
                if not bg_tid or not conv_id_from_event or not redis_client_user:
                    if bg_tid:
                        logger.warning(f"task_finished missing routing fields, dropped: task_id={bg_tid}")
                    continue
                if data.get("kind") == "subagent":
                    try:
                        remember_subagent_background(
                            redis_client_user, ev_uid, bg_tid, ev_did, conv_id_from_event,
                            data.get("subagent_kind"), data.get("session_id"),
                        )
                    except Exception:
                        logger.warning("Unable to reconcile subagent finish task=%s", bg_tid, exc_info=True)
                # —— 幂等副作用（每次都做，含重连重发）：从会话运行集 + 设备索引移除 + 回 ack ——
                # 关键：SREM 与 ack 必须在 dedup 闸**之前**无条件执行。否则首投若 SREM 没落地（进程被
                # --reload 打断 / SREM 抛错 / conversation_id 不一致打错 key），之后的重投都在 dedup 处
                # continue 永远清不掉 running 集 → 任务卡成僵尸（99e3bffc 根因）。ack 同理每次都回，让
                # 执行端 outbox 删掉 {task_id}|finished、停止重放；否则可靠投递会无限重发。
                try:
                    remove_running_bg_task(redis_client_user, ev_uid, conv_id_from_event, bg_tid)
                    remove_running_bg_task_device_index(
                        redis_client_user, ev_uid, ev_did, conv_id_from_event, bg_tid
                    )
                except Exception as _e:
                    logger.warning(f"remove_running_bg_task(idempotent) failed task={bg_tid}: {_e}")
                try:
                    await websocket.send_json(
                        {"type": "task_event_ack", "task_id": bg_tid, "event": "finished"}
                    )
                except Exception:
                    pass
                # dedup 按 (task_id, phase) 复合：常规任务无 phase → key 不变；两阶段事件
                # （browser_download 的 started/done 现用**同一** task_id 让前端 ⏳ 圆点按 id 配对）
                # 靠 phase 区分，两条都能处理，不会把 done 当成 started 的重连重发丢弃。
                _evt_phase = str(data.get("phase") or "").strip()
                dedup_key = f"task_finished_dedup:{bg_tid}" + (f":{_evt_phase}" if _evt_phase else "")
                try:
                    if not redis_client_user.set(dedup_key, "1", nx=True, ex=604800):
                        # 已处理过（重连重发）——运行集/索引已在上面幂等移除、ack 已回；
                        # 写完成消息 / 唤醒这类不可重复副作用不再走一遍。
                        continue
                except Exception as _e:
                    logger.warning(f"task_finished dedup setnx failed task={bg_tid}: {_e}")
                # S3B：这条 task 是不是一个异步 CLI subagent？是则按 track 语义回收（更新注册表 +
                # notify 推 subagent_done 到 spawner），不走通用【后台任务完成】注入；none 只更状态不推。
                _sa_assoc = None
                try:
                    _sa_assoc = get_subagent_task_assoc(redis_client_user, ev_uid, bg_tid)
                except Exception:
                    _sa_assoc = None
                if not _sa_assoc and data.get("kind") == "subagent" and data.get("subagent_track") in ("notify", "none"):
                    # A fast terminal error may precede the launch reply/association.
                    _sa_assoc = {"kind": data.get("subagent_kind"), "track": data["subagent_track"],
                                 "session_id": data.get("session_id"), "spawner_conversation_id": conv_id_from_event,
                                 "device_id": ev_did, "cwd": data.get("agent_cwd"),
                                 "requested_model": data.get("requested_model")}
                if _sa_assoc:
                    _can_wake: Optional[Callable[[], bool]] = None
                    if ev_route is not None and ev_route.shared:
                        from functools import partial
                        _sa_assoc = {**_sa_assoc, "device_id": ev_did, "spawner_conversation_id": conv_id_from_event}
                        _can_wake = partial(_executor_event_can_wake, ev_uid, ev_did, bg_tid)
                    try:
                        asyncio.create_task(_subagent_cli_task_finished_with_models(
                            ev_uid, bg_tid, dict(_sa_assoc), dict(data), can_wake=_can_wake,
                        ))
                    except Exception as _e:
                        logger.warning(f"subagent task_finished handle failed task={bg_tid}: {_e}")
                else:
                    try:
                        push_pending_task_event(
                            redis_client_user,
                            ev_uid,
                            conv_id_from_event,
                            {
                                "task_id": bg_tid,
                                "origin_attribution": task_origin(ev_uid, conv_id_from_event, bg_tid,
                                                                  data.get("origin_device_id")),
                                "status": data.get("status"),
                                "exit_code": data.get("exit_code"),
                                "runtime_seconds": data.get("runtime_seconds"),
                                "log_path": data.get("log_path"),
                                "log_size_bytes": data.get("log_size_bytes"),
                                "log_tail": data.get("log_tail") or "",
                                "log_tail_truncated": bool(data.get("log_tail_truncated")),
                                "command": data.get("command"),
                                "description": data.get("description") or "",
                                "cwd": data.get("cwd"),
                                "device_id": ev_did,
                                "ended_at": data.get("ended_at"),
                                # observed_at：服务端收到本完成事件的时刻（ISO，与 subagent_done /
                                # 微信事件同口径）。drain 按序插位（drain_task_events_at_chat_entry）据此
                                # 把"早于新用户消息"的完成事件插到该消息之前，修正挂起/穿插场景的次序颠倒。
                                "observed_at": datetime.now(timezone.utc).isoformat(),
                                # kind：事件种类。缺省（旧执行端 / 后台命令）= 子进程任务完成，
                                # 渲染成【后台任务完成】那套。目前另有 "browser_download"
                                # （内建浏览器下载，分 started/done 两阶段），下面几个 download_*
                                # 字段只在那种 kind 下有值。渲染分支见 task_events.py。
                                "kind": data.get("kind") or "",
                                "phase": data.get("phase") or "",
                                "download_url": data.get("download_url") or "",
                                "download_filename": data.get("download_filename") or "",
                                "download_save_path": data.get("download_save_path") or "",
                                "download_total_bytes": data.get("download_total_bytes") or 0,
                                "download_received_bytes": data.get("download_received_bytes") or 0,
                                # kind="browser_wait"（等待画面变化的后台模式）专属。
                                "wait_changed": bool(data.get("wait_changed")),
                                "wait_reason": data.get("wait_reason") or "",
                                "wait_url": data.get("wait_url") or "",
                                "wait_title": data.get("wait_title") or "",
                                "wait_window_id": data.get("wait_window_id") or "",
                                "wait_elapsed_seconds": data.get("wait_elapsed_seconds") or 0,
                                "wait_timeout_seconds": data.get("wait_timeout_seconds") or 0,
                            },
                        )
                    except Exception as _e:
                        logger.warning(f"push_pending_task_event failed task={bg_tid}: {_e}")
                # 任务结束：从会话运行集移除 + 广播 task_status（final）——让 tab ⏳ / pill 实时熄灯。
                # 幂等：SETNX dedup 保证重连重发不会重复走到这里，SREM 本身也幂等。
                try:
                    remove_running_bg_task(redis_client_user, ev_uid, conv_id_from_event, bg_tid)
                except Exception as _e:
                    logger.warning(f"remove_running_bg_task failed task={bg_tid}: {_e}")
                # 设备反向索引双删（与会话 SET 同步）。
                try:
                    remove_running_bg_task_device_index(
                        redis_client_user, ev_uid, ev_did, conv_id_from_event, bg_tid
                    )
                except Exception as _e:
                    logger.warning(f"remove device index failed task={bg_tid}: {_e}")
                try:
                    asyncio.create_task(
                        _inbox_sse_notify_executor_task(
                            ev_uid,
                            conversation_id=conv_id_from_event,
                            task_id=bg_tid,
                            status=(data.get("status") or "exited"),
                            device_id=ev_did,
                            description=data.get("description") or "",
                            exit_code=data.get("exit_code"),
                            clear_legacy_id=True,
                        )
                    )
                except Exception as _e:
                    logger.warning(f"notify task_status(final) failed task={bg_tid}: {_e}")
                # 自主触发：会话空闲就起一个 background_trigger run 让 agent 立刻处理；
                # 有活跃 run 则不起（tool-loop drain 当穿插）。executor 随事件带来的
                # k_conv_wire / k_agent_wire 用于加密对话现场提供 K_conv。
                try:
                    _kcw = data.get("k_conv_wire") if isinstance(data.get("k_conv_wire"), str) else None
                    _kaw = data.get("k_agent_wire") if isinstance(data.get("k_agent_wire"), str) else None
                    _bg_trigger_log.info(
                        "RECV task_finished conv=%s task=%s status=%s exit=%s k_conv_wire=%s k_agent_wire=%s subagent=%s",
                        conv_id_from_event, bg_tid, data.get("status"), data.get("exit_code"),
                        bool(_kcw), bool(_kaw), bool(_sa_assoc),
                    )
                    if _sa_assoc:
                        # 异步 CLI subagent：track=notify → 唤醒 spawner（加密走 wire/keystash，stash_handle=task_id）；
                        # track=none → 不唤醒（fire-and-forget，用户主动 subagent_get_session 查）。关联消费掉。
                        # Query, persist, notify and wake run in order in the detached completion handler.
                        pass
                    elif ev_route is not None and ev_route.shared and not _executor_event_can_wake(ev_uid, ev_did, bg_tid):
                        # 撤权后才完成的被授权方任务：完成事件已入发起方队列、⏳ 已熄灯，
                        # 但不再由主人机器触发自主 run（等发起方下一次带钥 run 时写入/处理）。
                        _bg_trigger_log.info(
                            "SKIP(共享执行端已撤权，不自主唤醒) conv=%s task=%s", conv_id_from_event, bg_tid
                        )
                    else:
                        asyncio.create_task(
                            _maybe_spawn_background_run_for_task(
                                ev_uid, conv_id_from_event, _kcw, _kaw
                            )
                        )
                except Exception as _e:
                    logger.warning(f"schedule background run failed task={bg_tid}: {_e}")
                continue
            if data.get("type") == "task_snapshot":
                # 执行端重连后补发的「当前 running 全量快照」：与设备反向索引做差集，索引里有而
                # 快照里没有的 task = 已死（典型：断电重启，内存注册表清空 → 快照为空 → 该设备名下
                # 全部僵尸被剔除），立即熄灯。比 executor_pending_death 宽限计时更快收敛。
                if not redis_client_user:
                    continue
                try:
                    live_ids = parse_snapshot_task_ids(data)
                    if live_ids is None:
                        # 读不懂的快照不判死 —— 误剔不可恢复，漏剔有 sweeper 兜底。
                        logger.warning(
                            "task_snapshot unreadable, skipping diff device=%s", device_id
                        )
                        continue
                    indexed = get_running_bg_tasks_for_device(
                        redis_client_user, user_id, device_id
                    )
                    dead = dead_tasks_from_snapshot(indexed, live_ids)
                    if dead:
                        asyncio.create_task(
                            _reap_dead_bg_tasks_for_device(
                                user_id, device_id, dead, reason="reconnect_snapshot_diff"
                            )
                        )
                    # 被授权方在这台机器上的后台任务记在各自账号下（组合 device_id），同一份快照对账。
                    asyncio.create_task(
                        _reap_shared_actor_tasks(user_id, device_id, live_ids, reason="reconnect_snapshot_diff")
                    )
                except Exception as _e:
                    logger.warning(f"task_snapshot diff failed device={device_id}: {_e}")
                continue
            mtype_s = data.get("type")
            if isinstance(mtype_s, str) and mtype_s.startswith("term_"):
                await _terminal_forward_to_client(user_id, device_id, data)
                continue
            # 投递协议的回传（stream_chunk / stream_meta / result / failed）交框架投递中枢：
            # 推给等待者、按 task_id 去重、无人等待时暂存；终态一律回 ack 让执行端删 outbox。
            _ack = _executor_link.receive(data)
            if _ack is not None:
                try:
                    await websocket.send_json(_ack)
                except Exception:
                    pass
    except WebSocketDisconnect as exc:
        close_code = exc.code
    except asyncio.CancelledError:
        error_kind = "CancelledError"
        raise
    except Exception as exc:
        error_kind = type(exc).__name__
    finally:
        _file_bridge.disconnect(websocket)
        superseded = key is not None and not await _unregister_executor_ws(key, websocket, conn_id, started)
        _log_executor_ws(
            "superseded" if superseded else "disconnect", conn_id, started,
            close_code=close_code, error_kind=error_kind, device_id=authed_device_id,
        )
        if not superseded:
            await _close_executor_ws(websocket, conn_id, "close", device_id=authed_device_id)


async def _terminal_send_to_executor(user_id: str, device_id: str, payload: Dict[str, Any]) -> bool:
    _conn_key = _executor_conn_key(user_id, device_id)
    async with _executor_ws_lock:
        ws = _executor_ws_connections.get(_conn_key)
    if ws is None:
        return False
    try:
        await ws.send_json(payload)
        return True
    except Exception:
        return False


@app.websocket("/api/ws/port-control")
async def ws_port_control(websocket: WebSocket):
    """同账号设备的窄端口控制面：status/export/revoke，经已认证 executor 转发。"""
    if websocket.headers.get("origin"):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    req_id = ""
    try:
        raw = await asyncio.wait_for(websocket.receive_text(), timeout=10)
        msg: Dict[str, Any] = json.loads(raw)
        token = str(msg.get("access_token") or "").strip()
        target = str(msg.get("device_id") or "").strip()
        op = str(msg.get("op") or "").strip()
        user_id = get_user_id_from_token(token, websocket.app.state.redis_user) if token else None
        if not user_id:
            await websocket.send_json({"ok": False, "error": "invalid_token"})
            return
        if not target or len(target) > 128 or _xshare.is_shared_id(target):
            await websocket.send_json({"ok": False, "error": "bad_device"})
            return
        if op not in {"status", "export", "revoke"}:
            await websocket.send_json({"ok": False, "error": "unknown_op"})
            return
        record_raw = redis_client_user.get(f"local_executor:{user_id}:{target}") if redis_client_user else None
        try:
            record: Dict[str, Any] = json.loads(record_raw) if record_raw else {}
        except (TypeError, ValueError):
            record = {}
        if record.get("user_id") != user_id or record.get("device_id") != target:
            await websocket.send_json({"ok": False, "error": "device_not_found"})
            return
        if "executor.portfwd.control.v1" not in (record.get("capabilities") or []):
            await websocket.send_json({"ok": False, "error": "unsupported"})
            return
        if op == "export":
            port = msg.get("port")
            if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
                await websocket.send_json({"ok": False, "error": "bad_port"})
                return
        elif op == "revoke" and not str(msg.get("id") or "").strip():
            await websocket.send_json({"ok": False, "error": "bad_id"})
            return
        req_id = secrets.token_urlsafe(18)
        fut: "asyncio.Future[Any]" = asyncio.get_running_loop().create_future()
        _portfwd_control_pending[req_id] = (user_id, target, fut)
        async with _executor_ws_lock:
            executor = _executor_ws_connections.get((user_id, target))
        if executor is None:
            await websocket.send_json({"ok": False, "error": "device_offline"})
            return
        payload: Dict[str, Any] = {"type": "portfwd_control", "request_id": req_id, "op": op}
        if op == "export":
            payload.update({"port": msg["port"], "name": str(msg.get("name") or "")[:64]})
        elif op == "revoke":
            payload["id"] = str(msg.get("id") or "")[:64]
        await executor.send_json(payload)
        try:
            reply = await asyncio.wait_for(fut, timeout=12)
        except asyncio.TimeoutError:
            await websocket.send_json({"ok": False, "error": "executor_timeout"})
            return
        await websocket.send_json({k: v for k, v in dict(reply).items()
                                   if k not in {"type", "request_id"}})
    except Exception:
        try:
            await websocket.send_json({"ok": False, "error": "control_failed"})
        except Exception:
            pass
    finally:
        if req_id:
            _portfwd_control_pending.pop(req_id, None)
        try:
            await websocket.close()
        except Exception:
            pass
def _terminal_enqueue(client: Dict[str, Any], line: str) -> None:
    """把已序列化的一帧塞进某客户端的外送队列；满了就丢它自己这一帧（不阻塞、不影响其它客户端）。"""
    try:
        client["queue"].put_nowait(line)
    except asyncio.QueueFull:
        pass


async def _terminal_forward_to_client(user_id: str, device_id: str, data: Dict[str, Any]) -> None:
    """ws_executor 收到 term_* 时调用：查路由表把消息分发给对应客户端。

    实时输出/退出/错误广播给该 term 所有在线客户端；reattach 的 replay 回包（term_ready(replay=True)
    + 紧随的 scrollback 大包）只发给刚 attach 的那个客户端，避免广播 replay 把已在线客户端刷成黑屏。
    """
    term_id = str(data.get("term_id") or "").strip()
    if not term_id:
        return
    line = json.dumps(data, ensure_ascii=False)
    async with _terminal_routes_lock:
        group: Optional[Dict[str, Any]] = _terminal_routes.get(term_id)
        # 本函数的 (user_id, device_id) 是执行端连接身份 = (主账号, 原始 device_id)；
        # 被授权方打开的终端在组里另记 owner / raw_device_id（共享执行端）。
        if (
            not group
            or group.get("owner", group["user_id"]) != user_id
            or group.get("raw_device_id", group["device_id"]) != device_id
        ):
            return  # 无客户端在看 / 归属不符：term_output 静默丢弃，执行端 scrollback 兜底
        mtype = data.get("type")
        # session_gone 是 attach_only 的 term_open 的**回包**，与 term_ready 同属"谁问谁收"：
        # 它必须消费掉 pending 队首（否则那条登记一直挂着，下一个客户端的 term_ready 会被投错人），
        # 也不该广播（别的客户端没发 term_open，凭空收到"终端已结束"会把自己的 tab 也标死）。
        is_ready = mtype == "term_ready" or (mtype == "term_error" and data.get("code") == "session_gone")

        if is_ready:
            # term_ready 归属触发它的那个客户端（pending 队首）——replay=True/False 同理，都是
            # 某个客户端刚发 term_open 的回包，不该广播（尤其 replay=True 会让别人清屏重画）。
            target = group["pending"][0] if group["pending"] else None
            if target is not None:
                group["pending"].popleft()
                # replay=True 后紧邻的 scrollback term_output 也只归这个客户端；预约它。
                group["await_output"] = target if data.get("replay") else None
                _terminal_enqueue(target, line)
            else:
                # 没有登记的等待者（异常/竞态路径）：退回广播，宁可多刷一次也别把回包吞掉。
                group["await_output"] = None
                for c in group["clients"]:
                    _terminal_enqueue(c, line)
            return

        if mtype == "term_output" and group.get("await_output") is not None:
            # reattach 的 scrollback 重放大包：只给刚 attach 的那个客户端，别广播（否则其它客户端历史被重复灌）。
            target = group["await_output"]
            group["await_output"] = None
            _terminal_enqueue(target, line)
            return

        # 其余（实时 term_output / term_exit / term_error）：广播给该 term 所有在线客户端。
        for c in group["clients"]:
            _terminal_enqueue(c, line)


@app.websocket("/api/ws/terminal")
async def ws_terminal(websocket: WebSocket):
    """交互式终端客户端通道（Cocoder 真终端）。

    query 认证：access_token / device_id / term_id [/ cols / rows / cwd / attach_only]。
    连上即向执行端发 term_open——执行端已有同 term_id 会话则视为 reattach（重放 scrollback），
    没有则 spawn 新 PTY。之后：客户端发 term_input/term_resize/term_kill（JSON），
    服务端推 term_ready/term_output/term_exit/term_error。

    ``attach_only=1``：只接回旧会话，没有就回 ``term_error(code="session_gone")`` 而**不新建**。
    客户端从布局里恢复出来的 tab 用它——那个 term_id 只是一条 UI 记录，session 可能早没了
    （被关掉 / shell 自己 exit / TTL 回收），照旧 create 会给用户一个同 id 的空壳 shell：
    画面干净、历史没了、cwd 退回默认目录。老执行端不认这个字段，行为与改动前一致（照旧 create）。
    """
    qp = websocket.query_params
    token = (qp.get("access_token") or "").strip()
    # cookie 模式（Web 无 JS token）：query 无有效 access_token 时回退 SSO Cookie estore_access_token。
    if not token or token in ("null", "undefined"):
        from subsystems.auth_system.current_user import ws_access_token
        token = ws_access_token(websocket) or ""
    device_id = (qp.get("device_id") or "").strip()
    term_id = (qp.get("term_id") or "").strip()
    await websocket.accept()

    async def _fail(err: str) -> None:
        try:
            await websocket.send_json({"type": "term_error", "term_id": term_id, "error": err})
        except Exception:
            pass
        try:
            await websocket.close()
        except Exception:
            pass

    if not token or not device_id or not _TERMINAL_ID_RE.match(term_id):
        await _fail("access_token, device_id and valid term_id required")
        return
    user_id = get_user_id_from_token(token, websocket.app.state.redis_user)
    if not user_id:
        await _fail("Invalid token")
        return
    term_ref = _xref(user_id, device_id)
    if _xshare.is_shared_id(device_id) and not term_ref.shared:
        await _fail(f"Executor {device_id} is not available")
        return
    try:
        cols = int(qp.get("cols") or 80)
        rows = int(qp.get("rows") or 24)
    except (TypeError, ValueError):
        cols, rows = 80, 24
    cwd = (qp.get("cwd") or "").strip()
    attach_only = str(qp.get("attach_only") or "").strip().lower() in ("1", "true", "yes")

    # 旧版执行端（无 executor.terminal 能力）收到 term_open 会静默忽略，客户端会白等——先拒掉。
    try:
        executor_raw = redis_client_user.get(_executor_record_key(user_id, device_id)) if redis_client_user else None
        executor_caps: List[Any] = (cast(Dict[str, Any], json.loads(executor_raw) or {}).get("capabilities") or []) if executor_raw else []
    except Exception:
        executor_caps = []
    if "executor.terminal" not in executor_caps:
        await _fail(f"执行端 {device_id} 的 Core 版本不支持交互式终端，请升级后重试")
        return

    queue: "asyncio.Queue[str]" = asyncio.Queue(maxsize=512)
    client: Dict[str, Any] = {"ws": websocket, "queue": queue}
    async with _terminal_routes_lock:
        group: Optional[Dict[str, Any]] = _terminal_routes.get(term_id)
        if group is not None and group["user_id"] != user_id:
            decision = "forbidden"  # term_id 归属他人：拒绝，不接管
        elif group is not None and group["device_id"] != device_id:
            decision = "device_conflict"  # 同用户但绑到了另一台执行端：拒绝，免得输入串到别的设备
        else:
            if group is None:
                group = {
                    "user_id": user_id,
                    "device_id": device_id,
                    # 执行端侧身份（共享执行端时 ≠ 上面两个）：执行端回包按它对账，撤权按它找组。
                    "owner": term_ref.owner,
                    "raw_device_id": term_ref.device_id,
                    "clients": [],
                    "pending": deque(),
                    "await_output": None,
                }
                _terminal_routes[term_id] = group
            # 同一 term 多客户端并存：本连接加入 clients，并登记进 pending 等自己的 term_ready 回包。
            group["clients"].append(client)
            group["pending"].append(client)
            decision = "ok"
    my_group = group  # finally 里按身份对账用（防 term_id 复用把别人的组误删）
    if decision == "forbidden":
        await _fail("term_id already in use")
        return
    if decision == "device_conflict":
        await _fail("term_id already attached on another device")
        return

    async def _pump_to_client() -> None:
        while True:
            line = await queue.get()
            await websocket.send_text(line)

    pump_task = asyncio.create_task(_pump_to_client())
    try:
        opened = await _terminal_send_to_executor(
            user_id, device_id,
            {
                "type": "term_open", "term_id": term_id, "cols": cols, "rows": rows, "cwd": cwd,
                "attach_only": attach_only,
            },
        )
        if not opened:
            await _fail(f"Executor {device_id} is offline")
            return
        while True:
            raw = await websocket.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            mtype = data.get("type")
            if mtype not in ("term_input", "term_resize", "term_kill"):
                continue
            payload: Dict[str, Any] = {"type": mtype, "term_id": term_id}
            if mtype == "term_input":
                payload["data_b64"] = str(data.get("data_b64") or "")
            elif mtype == "term_resize":
                payload["cols"] = data.get("cols")
                payload["rows"] = data.get("rows")
            if not await _terminal_send_to_executor(user_id, device_id, payload):
                try:
                    await websocket.send_json(
                        {"type": "term_error", "term_id": term_id, "error": f"Executor {device_id} is offline"}
                    )
                except Exception:
                    pass
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.exception("terminal ws: %s", e)
    finally:
        pump_task.cancel()
        was_last = False
        async with _terminal_routes_lock:
            group = _terminal_routes.get(term_id)
            if group is my_group and group is not None:
                # 按身份摘除本连接（同一 ws 只在 clients 里出现一次，故只摘一次）。
                group["clients"] = [c for c in group["clients"] if c is not client]
                try:
                    group["pending"].remove(client)
                except ValueError:
                    pass
                if group.get("await_output") is client:
                    group["await_output"] = None  # 它没等到 scrollback 就走了，别把大包发给死连接
                if not group["clients"]:
                    del _terminal_routes[term_id]
                    was_last = True
        if was_last:
            # 最后一个客户端走了才 detach：shell 留着（执行端置 detached，输出只进 scrollback，TTL 后回收）。
            # 中间某个客户端断开时 group 还有别人，不发 term_detach，其它客户端不受影响。
            await _terminal_send_to_executor(user_id, device_id, {"type": "term_detach", "term_id": term_id})
        try:
            await websocket.close()
        except Exception:
            pass


# 超时策略常量已随「按能力构造命令」搬到 tools.local_exec_command（见文件头 import）。


def _apply_llm_default_timeouts_for_local_tools(tool_name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    """仅聊天 LLM 路径调用：缺省字段时写入推荐默认，避免模型漏传导致过短超时。"""
    out = dict(args)
    if tool_name == "local_exec_command":
        if out.get("timeout_seconds") is None:
            out["timeout_seconds"] = TOOL_TIMEOUT_LLM_DEFAULT_SECONDS
    elif tool_name in ("local_cursor_agent", "local_claude_agent", "subagent_start", "subagent_continue"):
        if out.get("stream_idle_timeout_seconds") is None:
            out["stream_idle_timeout_seconds"] = TOOL_TIMEOUT_LLM_DEFAULT_SECONDS
    elif tool_name == "local_task_wait":
        # 等待短任务用：缺省 30s 比 1h 合理得多；执行端硬上限 180s 会再 clamp。
        if out.get("timeout_seconds") is None:
            out["timeout_seconds"] = 30
    return out


FLOPS_SKILL_COS_CACHE_REDIS_PREFIX = "flops_skill_cos:v1:"


def _flops_skill_cos_cache_key(reg_id: str, slug: str, resolved_version: str) -> str:
    return f"{FLOPS_SKILL_COS_CACHE_REDIS_PREFIX}{reg_id}:{slug}:{resolved_version}"


def _flops_skill_cos_cache_key_github(owner: str, repo: str, ref: str) -> str:
    o = _flops_sanitize_cos_path_segment(owner)
    r = _flops_sanitize_cos_path_segment(repo)
    t = _flops_sanitize_cos_path_segment(ref, fallback="ref")
    return f"{FLOPS_SKILL_COS_CACHE_REDIS_PREFIX}github:{o}:{r}:{t}"


def _flops_sanitize_cos_path_segment(raw: str, *, fallback: str = "x", max_len: int = 200) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", str(raw or "").strip())
    if not s:
        s = fallback
    return s[:max_len]


def _normalize_clawhub_skill_slug(raw: Any) -> Optional[str]:
    """与 agent.skill_system.registry.clawhub_api_skill_slug 一致：API 仅认技能名单段。"""
    return agent.skill_system.registry.clawhub_api_skill_slug(str(raw or ""))


def _valid_skill_overlay_package_path(p: str) -> bool:
    s = (p or "").strip()
    return bool(s.startswith("/tools/") and s != "/tools" and s in TOOL_REGISTRY)








def _conversation_skill_catalog_upsert_after_install(
    user_id: str,
    conversation_id: str,
    *,
    device_id: str,
    skill_slug: str,
    extract_to_relative: str,
) -> None:
    if not redis_client_user:
        return
    key = f"conversation:{user_id}:{conversation_id}"
    if not redis_client_user.exists(key):
        return
    # 只增改 skill_catalog 一个 meta 字段 —— 不装载消息
    conv = hybrid_store.load_conversation_meta(redis_client_user, user_id, conversation_id)
    if not isinstance(conv, dict):
        return
    rel = str(extract_to_relative or "").strip().replace("\\", "/").strip("/")
    if not _flops_skills_install_relative_path_ok(rel):
        rel = _flops_default_skill_install_relative(skill_slug)
    md_rel = f"{rel}/SKILL.md"
    cat = cast(List[Any], conv.get("skill_catalog"))
    if not isinstance(cat, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：会话字段未必是 list
        cat = []
    ex_id = str(device_id or "").strip()
    merged: List[Dict[str, Any]] = []
    for e in cat:
        if not isinstance(e, dict):
            continue
        e = cast(Dict[str, Any], e)
        if str(e.get("skill_slug") or "") == skill_slug and str(e.get("device_id") or "") == ex_id:
            continue
        merged.append(e)
    merged.append(
        {
            "skill_slug": skill_slug,
            "skill_md_relative": md_rel,
            "device_id": ex_id,
        }
    )
    patch_conversation_root_meta(redis_client_user, key, patch={"skill_catalog": merged})


# ── 云端全局技能工具处理函数 ─────────────────────────────────────────────────

def _handle_list_global_skills(user_id: str) -> Dict[str, Any]:
    """list_global_skills 工具处理：列出用户全局技能 + native 内置技能。"""
    if not redis_client_user:
        return {"success": False, "error": "Redis unavailable"}
    try:
        user_skills = agent.skill_system.user_global.list_global_skills(redis_client_user, user_id)
        native_skills = agent.skill_system.native.list_native_skills()
        return {
            "success": True,
            "native_skills": native_skills,
            "global_skills": user_skills,
            "total_native": len(native_skills),
            "total_global": len(user_skills),
        }
    except Exception as e:
        logger.error("list_global_skills failed user=%s err=%s", user_id, e)
        return {"success": False, "error": str(e)}


async def _handle_install_global_skill(user_id: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    """install_global_skill 工具处理：从 FlopsHub 直接安装纯提示词技能到用户全局。"""
    if not redis_client_user:
        return {"success": False, "error": "Redis unavailable"}
    slug = _normalize_clawhub_skill_slug(_coalesce_skill_slug_argument(arguments))
    if not slug:
        return {"success": False, "error": "Invalid or missing skill_slug"}
    # 检查是否与 native slug 冲突
    if agent.skill_system.native.is_native_slug(slug):
        return {
            "success": False,
            "error": f"Cannot install global skill with native skill name '{slug}'. Native skills are reserved by the platform.",
            "error_code": "native_slug_conflict",
        }
    # 从 FlopsHub 读元数据
    meta = await asyncio.to_thread(agent.skill_system.flopshub.get_skill_meta, redis_client_user, slug)
    if not meta:
        return {
            "success": False,
            "error": f"Skill '{slug}' not found in FlopsHub. Use search_skills_on_registry(registry=\"flopshub\") to browse available skills.",
        }
    if not meta.get("is_pure_prompt"):
        return {
            "success": False,
            "error": f"Skill '{slug}' is not a pure-prompt skill (is_pure_prompt=false) and cannot be installed globally.",
            "error_code": "not_pure_prompt",
            "purity_reasoning": meta.get("purity_reasoning", ""),
            "detected_local_dependencies": meta.get("detected_local_dependencies", []),
            "hint": "Use install_skill_on_executor to install this skill to a local executor instead.",
        }
    if not meta.get("has_skill_md"):
        return {
            "success": False,
            "error": f"Skill '{slug}' has no stored SKILL.md body in FlopsHub. Contact the platform admin.",
            "error_code": "no_skill_md",
        }
    # 读取 SKILL.md 正文
    skill_md_body = await asyncio.to_thread(agent.skill_system.flopshub.get_skill_md_body, redis_client_user, slug)
    if not skill_md_body:
        return {"success": False, "error": f"Failed to retrieve SKILL.md body for '{slug}' from FlopsHub"}
    # 写入用户全局
    write_result = await asyncio.to_thread(
        agent.skill_system.user_global.write_global_skill,
        redis_client_user,
        user_id,
        slug,
        skill_md_body=skill_md_body,
        is_pure_prompt=True,
        purity_reasoning=str(meta.get("purity_reasoning") or ""),
        purity_confidence=str(meta.get("purity_confidence") or "high"),
        detected_local_dependencies=meta.get("detected_local_dependencies", []),
        source={"source": "flopshub", "slug": slug, "version": meta.get("version", "")},
        description=str(meta.get("description") or ""),
    )
    if not write_result.get("success"):
        return {"success": False, "error": f"Failed to save global skill: {write_result.get('error')}"}
    return {
        "success": True,
        "skill_slug": slug,
        "name": meta.get("name", slug),
        "description": meta.get("description", ""),
        "version": meta.get("version", ""),
        "installed_at": write_result.get("installed_at"),
        "message": f"技能「{slug}」已从 FlopsHub 安装到全局。可用 invoke_skill(skill_slug=\"{slug}\") 激活。",
    }


def _handle_invoke_skill(
    user_id: str,
    conversation_id: str,
    arguments: Dict[str, Any],
) -> Dict[str, Any]:
    """invoke_skill 工具处理：激活云端全局技能（native 或用户全局），注入当前对话。"""
    slug = _normalize_clawhub_skill_slug(_coalesce_skill_slug_argument(arguments))
    if not slug:
        return {"success": False, "error": "Invalid or missing skill_slug"}

    # 1. 优先查 native skills（内存）
    body: Optional[str] = agent.skill_system.native.get_native_skill_body(slug)
    skill_source = "native" if body is not None else None

    # 2. 查用户全局 Redis
    if body is None:
        if not redis_client_user:
            return {"success": False, "error": "Redis unavailable"}
        body = agent.skill_system.user_global.read_global_skill_body(redis_client_user, user_id, slug)
        if body is not None:
            skill_source = "global"

    if body is None:
        return {
            "success": False,
            "error": f"Global skill '{slug}' not found. Use list_global_skills to see available skills, or install it first.",
            "error_code": "skill_not_found",
            "skill_slug": slug,
            "hint": "Available options: (1) install_global_skill for FlopsHub skills, (2) transfer_skill_to_global for local skills.",
        }

    # 3. 注入对话
    args_opt = str(arguments.get("args") or "").strip()
    inj = str(body)
    if args_opt:
        inj = f"【本技能调用参数（args）】\n{args_opt}\n\n{inj}"

    source_label = "（内置技能）" if skill_source == "native" else "（全局技能）"
    if conversation_id and redis_client_user:
        try:
            conv_key = f"conversation:{user_id}:{conversation_id}"
            if redis_client_user.exists(conv_key):
                # 只设 skill meta 字段 —— 不装载消息
                conv = hybrid_store.load_conversation_meta(redis_client_user, user_id, conversation_id)
                if isinstance(conv, dict):
                    # 云端技能：纯提示词，无 executor tool packages overlay
                    conv["skill_tool_package_overlay"] = []
                    conv["active_skill_prompt"] = ""
                    conv["active_skill_user_injection"] = f"【技能：{slug}】{source_label}\n\n{inj}"
                    conv["active_skill_meta"] = {
                        "skill_slug": slug,
                        "device_id": "",
                        "skill_md_relative": "",
                        "is_global": True,
                        "is_native": skill_source == "native",
                    }
                    # 只动 skill_* meta 字段；原 save_merged_conversation 全量重写所有消息
                    # （加密大会话约 3s+）。改 meta-only patch。
                    patch_conversation_root_meta(
                        redis_client_user, conv_key,
                        {
                            "skill_tool_package_overlay": conv["skill_tool_package_overlay"],
                            "active_skill_prompt": conv["active_skill_prompt"],
                            "active_skill_user_injection": conv["active_skill_user_injection"],
                            "active_skill_meta": conv["active_skill_meta"],
                        },
                    )
        except Exception as _e:
            logger.warning("invoke_skill conversation update failed: %s", _e)

    return {
        "ok": True,
        "success": True,
        "skill_slug": slug,
        "skill_source": skill_source,
        "body_char_count": len(body),
        "message": f"技能「{slug}」{source_label}已注入对话，正文已进会话。此为纯提示词技能，无需执行端。",
    }


# ── /tools/skills 搜索路由中加 redis_client 透传 ─────────────────────────────

# ── 原来的 _conversation_apply_invoke_skill ──────────────────────────────────

def _conversation_apply_invoke_skill(
    user_id: str,
    conversation_id: str,
    *,
    device_id: str,
    skill_slug: str,
    skill_md_relative: str,
    open_tool_packages: List[str],
    body: str,
    args_optional: str,
) -> None:
    if not redis_client_user:
        return
    key = f"conversation:{user_id}:{conversation_id}"
    if not redis_client_user.exists(key):
        return
    # 只设 skill meta 字段 —— 不装载消息
    conv = hybrid_store.load_conversation_meta(redis_client_user, user_id, conversation_id)
    if not isinstance(conv, dict):
        return
    validated = [p.strip() for p in open_tool_packages if isinstance(p, str) and _valid_skill_overlay_package_path(p)]  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
    conv["skill_tool_package_overlay"] = validated
    inj = str(body or "")
    ao = str(args_optional or "").strip()
    if ao:
        inj = f"【本技能调用参数（args）】\n{ao}\n\n{inj}"
    # 技能正文经 chat_stream 在 tool 结果之后插入一条 isMeta user（见 pop_root_meta_skill_user_injection），不再塞进 system
    conv["active_skill_prompt"] = ""
    conv["active_skill_user_injection"] = f"【技能：{skill_slug}】\n\n{inj}"
    conv["active_skill_meta"] = {
        "skill_slug": skill_slug,
        "device_id": str(device_id or "").strip(),
        "skill_md_relative": str(skill_md_relative or "").strip(),
    }
    # 只动 skill_* meta 字段；原 save_merged_conversation 全量重写所有消息
    # （加密大会话约 3s+）。改 meta-only patch。
    patch_conversation_root_meta(
        redis_client_user, key,
        {
            "skill_tool_package_overlay": conv["skill_tool_package_overlay"],
            "active_skill_prompt": conv["active_skill_prompt"],
            "active_skill_user_injection": conv["active_skill_user_injection"],
            "active_skill_meta": conv["active_skill_meta"],
        },
    )
    # 与 chat 内静默开包可能重复，幂等：无轮次前置时（如单测 API）也保证可 local_*
    try:
        _try_persist_auto_open_tool_package(
            user_id, conversation_id, _FLOPS_ON_EXECUTOR_BASIC_PACKAGE_PATH
        )
    except Exception:
        pass


async def _flops_download_github_archive_zip(
    client: httpx.AsyncClient,
    owner: str,
    repo: str,
    try_refs: List[str],
    *,
    max_bytes: int,
) -> Tuple[bytes, str]:
    """
    依次尝试 ref 列表，GET GitHub archive zip；返回 (bytes, 实际命中的 ref)。
    """
    last_status: Optional[int] = None
    zip_timeout = httpx.Timeout(agent.skill_system.clawhub.client.CLAWHUB_ZIP_TIMEOUT_SEC)
    for ref in try_refs:
        if not ref:
            continue
        url = _flops_github_archive_zip_url(owner, repo, ref)
        async with client.stream("GET", url, follow_redirects=True, timeout=zip_timeout) as r:
            if r.status_code == 404:
                last_status = 404
                continue
            last_status = r.status_code
            r.raise_for_status()
            chunks: List[bytes] = []
            total = 0
            async for part in r.aiter_bytes():
                if not part:
                    continue
                total += len(part)
                if total > max_bytes:
                    raise RuntimeError(
                        f"GitHub archive exceeds max size ({max_bytes} bytes). Refusing to buffer further."
                    )
                chunks.append(part)
        return b"".join(chunks), ref
    if last_status == 404:
        raise RuntimeError(
            "GitHub archive not found for the given ref(s). "
            "Try /tree/branch in github_url or set github_ref (e.g. main/master)."
        )
    raise RuntimeError(f"GitHub archive download failed (last HTTP {last_status})")


async def _flops_prepare_github_skill_install(*, user_id: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    """
    从公开 GitHub 拉取 archive zip，与 ClawHub 相同：服务端下载 → 上传 COS → Redis 缓存 → 执行端从 COS 下载；
    解压时仍剥掉 GitHub zip 单层根目录并校验 SKILL.md。
    """
    if not redis_client_user:
        return {"success": False, "error": "Redis unavailable for skill COS cache"}

    raw_url = str(arguments.get("github_url") or arguments.get("source_github_url") or "").strip()
    parsed = _flops_parse_github_skill_install_url(raw_url)
    if not parsed:
        return {
            "success": False,
            "error": "Invalid github_url: use https://github.com/owner/repo or https://github.com/owner/repo/tree/ref (public repos only).",
        }
    owner, repo, ref_from_path = parsed
    ref_arg = str(arguments.get("github_ref") or "").strip()
    overwrite = bool(arguments.get("overwrite"))

    if ref_from_path:
        try_refs = [ref_from_path]
    elif ref_arg:
        try_refs = [ref_arg]
    else:
        try_refs = ["main", "master"]

    slug = _normalize_clawhub_skill_slug(_coalesce_skill_slug_argument(arguments))
    if not slug:
        slug = _normalize_clawhub_skill_slug(repo)
    if not slug:
        return {
            "success": False,
            "error": "Set skill_slug (folder name under .flops/skills) or use a valid GitHub repo name.",
        }

    rel_raw = str(arguments.get("skills_relative_path") or arguments.get("relative_install_dir") or "").strip()
    if rel_raw:
        extract_rel = rel_raw.replace("\\", "/").strip("/")
        if not _flops_skills_install_relative_path_ok(extract_rel):
            return {
                "success": False,
                "error": "skills_relative_path must be under .flops/skills/ or skills/ (e.g. .flops/skills/my-skill) and must not contain '..'.",
            }
    else:
        extract_rel = _flops_default_skill_install_relative(slug)

    if (conflict_gh := _check_native_slug_conflict_for_install(slug=slug, extract_rel=extract_rel)) is not None:
        return conflict_gh

    resolved_ref = try_refs[0] if len(try_refs) == 1 else ""
    cache_key = _flops_skill_cos_cache_key_github(owner, repo, resolved_ref or "main")
    if len(try_refs) > 1:
        cache_key = _flops_skill_cos_cache_key_github(owner, repo, "__default_branch__")

    cos_url: Optional[str] = None
    try:
        raw_cached = redis_client_user.get(cache_key)
        if raw_cached:
            rec: Dict[str, Any] = json.loads(raw_cached.decode("utf-8") if isinstance(raw_cached, bytes) else raw_cached)
            if isinstance(rec, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
                u = str(rec.get("url") or "").strip()
                if u.startswith("http://") or u.startswith("https://"):
                    cos_url = u
                    resolved_ref = str(rec.get("ref") or resolved_ref or try_refs[0])
    except Exception:
        cos_url = None

    _proxy = None
    try:
        _proxy = get_llm_proxy_url()
    except Exception:
        _proxy = None
    proxy_s = str(_proxy).strip() if _proxy else ""
    client_kw: Dict[str, Any] = {
        "follow_redirects": True,
        "headers": {"User-Agent": "FlopsSkillInstall/1.0"},
        "timeout": httpx.Timeout(60.0),
    }
    if proxy_s:
        client_kw["proxy"] = proxy_s
        client_kw["trust_env"] = False
    else:
        client_kw["trust_env"] = True

    zip_max = int(agent.skill_system.clawhub.client.DEFAULT_SKILL_ZIP_MAX_BYTES)

    if not cos_url:
        try:
            async with httpx.AsyncClient(**client_kw) as client:
                zip_bytes, hit_ref = await _flops_download_github_archive_zip(
                    client, owner, repo, try_refs, max_bytes=zip_max
                )
                resolved_ref = hit_ref
        except httpx.HTTPStatusError as e:
            body = ""
            try:
                body = (e.response.text or "")[:800]
            except Exception:
                body = ""
            return {
                "success": False,
                "error": f"GitHub HTTP {e.response.status_code}: {body or e.response.reason_phrase}",
            }
        except httpx.RequestError as e:
            # 连接超时、TLS、代理不可用、DNS、防火墙等；部署机须能直连或通过代理访问 github.com
            detail = (str(e) or "").strip() or repr(e) or type(e).__name__
            return {
                "success": False,
                "error": f"GitHub fetch failed (server cannot reach GitHub): {detail}",
            }
        except RuntimeError as e:
            return {"success": False, "error": str(e)}
        except Exception as e:
            detail = (str(e) or "").strip() or repr(e) or type(e).__name__
            return {"success": False, "error": f"GitHub fetch failed: {detail}"}

        safe_o = _flops_sanitize_cos_path_segment(owner)
        safe_r = _flops_sanitize_cos_path_segment(repo)
        safe_ref = _flops_sanitize_cos_path_segment(resolved_ref, fallback="ref")
        folder = f"skills-cache/github/{safe_o}/{safe_r}/"
        object_name = f"{safe_ref}.zip"
        try:
            cos_url = await asyncio.to_thread(
                bytes_to_cos_url,
                zip_bytes,
                folder_name=folder,
                object_name=object_name,
                content_type="application/zip",
            )
        except Exception as e:
            return {"success": False, "error": f"COS upload failed: {e}"}

        stable_cache_key = _flops_skill_cos_cache_key_github(owner, repo, resolved_ref)
        record = {
            "source": "github",
            "owner": owner,
            "repo": repo,
            "ref": resolved_ref,
            "url": cos_url,
            "user_id": user_id,
            "cached_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            redis_client_user.set(stable_cache_key, json.dumps(record, ensure_ascii=False))
            if stable_cache_key != cache_key:
                redis_client_user.set(cache_key, json.dumps(record, ensure_ascii=False))
        except Exception as e:
            return {"success": False, "error": f"Failed to persist COS cache mapping: {e}"}

    inner: Dict[str, Any] = {
        "download_url": cos_url,
        "extract_to_relative": extract_rel,
        "overwrite": overwrite,
        "slug": slug,
        "installed_version": f"github:{resolved_ref}",
        "strip_single_archive_root": True,
        "timeout_seconds": min(1800, int(TOOL_TIMEOUT_CAP_SECONDS)),
        "skill_source_record": {
            "source": "github",
            "github": {"url": raw_url.strip()[:2000], "ref": resolved_ref},
            "installed_version": f"github:{resolved_ref}",
        },
    }
    return {"success": True, "inner_arguments": inner}


async def _flops_prepare_local_install_skill(*, user_id: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    """
    从 ClawHub 解析技能并下载 zip，上传到 COS；Redis 持久记录 registry+slug+version → 缓存 URL。
    命中缓存则跳过上游下载与 COS 重复上传。生成执行端内部工具参数（HTTPS download_url 指向 COS）。
    若 arguments 含 github_url（或 source_github_url）则从公开 GitHub 拉取 archive zip，经 COS 缓存（与 ClawHub 同源链路），不经 ClawHub registry。
    失败时返回 {"success": False, "error": "..."}；成功返回 {"success": True, "inner_arguments": {...}}。
    """
    gh = str(arguments.get("github_url") or arguments.get("source_github_url") or "").strip()
    if gh:
        return await _flops_prepare_github_skill_install(user_id=user_id, arguments=arguments)

    if not redis_client_user:
        return {"success": False, "error": "Redis unavailable for skill COS cache"}

    reg_id = str(arguments.get("registry") or "clawhub").strip().lower()

    # ── FlopsHub：直接从 Redis 拿 COS zip URL ────────────────────────────────
    if reg_id == "flopshub":
        slug_fh = _normalize_clawhub_skill_slug(_coalesce_skill_slug_argument(arguments))
        if not slug_fh:
            return {"success": False, "error": "Invalid or missing skill_slug (FlopsHub skill slug)."}
        meta_fh = await asyncio.to_thread(agent.skill_system.flopshub.get_skill_meta, redis_client_user, slug_fh)
        if not meta_fh:
            return {"success": False, "error": f"Skill '{slug_fh}' not found in FlopsHub."}
        cos_url_fh = str(meta_fh.get("zip_cos_url") or "").strip()
        if not cos_url_fh:
            return {"success": False, "error": f"Skill '{slug_fh}' in FlopsHub has no zip_cos_url."}
        overwrite_fh = bool(arguments.get("overwrite"))
        rel_raw_fh = str(arguments.get("skills_relative_path") or "").strip()
        if rel_raw_fh:
            extract_rel_fh = rel_raw_fh.replace("\\", "/").strip("/")
            if not _flops_skills_install_relative_path_ok(extract_rel_fh):
                return {"success": False, "error": "skills_relative_path must be under .flops/skills/ or skills/."}
        else:
            extract_rel_fh = _flops_default_skill_install_relative(slug_fh)
        if (conflict_fh := _check_native_slug_conflict_for_install(slug=slug_fh, extract_rel=extract_rel_fh)) is not None:
            return conflict_fh
        return {
            "success": True,
            "inner_arguments": {
                "download_url": cos_url_fh,
                "extract_to_relative": extract_rel_fh,
                "overwrite": overwrite_fh,
                "slug": slug_fh,
                "installed_version": str(meta_fh.get("version") or ""),
                "strip_single_archive_root": True,
                "timeout_seconds": min(1800, int(TOOL_TIMEOUT_CAP_SECONDS)),
                "skill_source_record": {
                    "source": "flopshub",
                    "flopshub": {"slug": slug_fh, "version": meta_fh.get("version", "")},
                    "installed_version": str(meta_fh.get("version") or ""),
                },
            },
        }

    if reg_id != "clawhub":
        return {
            "success": False,
            "error": f"Unsupported registry '{reg_id}'. Supported: clawhub, flopshub.",
        }

    slug = _normalize_clawhub_skill_slug(_coalesce_skill_slug_argument(arguments))
    if not slug:
        return {"success": False, "error": "Invalid or missing skill_slug (ClawHub skill slug)."}

    version_override = arguments.get("version")
    if version_override is not None and str(version_override).strip() == "":
        version_override = None
    overwrite = bool(arguments.get("overwrite"))

    rel_raw = str(arguments.get("skills_relative_path") or arguments.get("relative_install_dir") or "").strip()
    if rel_raw:
        extract_rel = rel_raw.replace("\\", "/").strip("/")
        if not _flops_skills_install_relative_path_ok(extract_rel):
            return {
                "success": False,
                "error": "skills_relative_path must be under .flops/skills/ or skills/ (e.g. .flops/skills/my-skill) and must not contain '..'.",
            }
    else:
        extract_rel = _flops_default_skill_install_relative(slug)

    if (conflict_ch := _check_native_slug_conflict_for_install(slug=slug, extract_rel=extract_rel)) is not None:
        return conflict_ch

    site = str(arguments.get("clawhub_site") or agent.skill_system.clawhub.client.DEFAULT_CLAWHUB_SITE).strip()
    if not site:
        site = agent.skill_system.clawhub.client.DEFAULT_CLAWHUB_SITE

    token = None
    try:
        if _CONFIG_CLAWHUB_TOKEN and str(_CONFIG_CLAWHUB_TOKEN).strip():
            token = str(_CONFIG_CLAWHUB_TOKEN).strip()
    except Exception:
        token = None

    _clawhub_proxy = None
    try:
        _clawhub_proxy = get_llm_proxy_url()
    except Exception:
        _clawhub_proxy = None

    resolved_version: str = ""
    registry_base: str = ""
    cos_url: Optional[str] = None
    zip_bytes: Optional[bytes] = None
    cache_key: str = ""

    try:
        async with agent.skill_system.clawhub.client.create_clawhub_httpx_client(proxy=_clawhub_proxy) as client:
            registry_base = await agent.skill_system.clawhub.client.discover_registry_base(
                client, site=site, redis_client=redis_client_user
            )
            skill = await agent.skill_system.clawhub.client.fetch_skill_metadata(client, registry_base, slug, token=token)
            blocked = agent.skill_system.clawhub.client.moderation_blocked(skill)
            if blocked:
                return {"success": False, "error": blocked}
            resolved_version = agent.skill_system.clawhub.client.resolve_version(
                skill, str(version_override) if version_override else None
            )
            # 与 npm clawhub install 一致：显式 version 时再校验该版本存在
            if version_override is not None and str(version_override).strip():
                await agent.skill_system.clawhub.client.fetch_skill_version_metadata(
                    client, registry_base, slug, resolved_version, token=token
                )

            cache_key = _flops_skill_cos_cache_key(reg_id, slug, resolved_version)
            try:
                raw_cached = redis_client_user.get(cache_key)
                if raw_cached:
                    rec: Dict[str, Any] = json.loads(raw_cached.decode("utf-8") if isinstance(raw_cached, bytes) else raw_cached)
                    if isinstance(rec, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
                        u = str(rec.get("url") or "").strip()
                        if u.startswith("http://") or u.startswith("https://"):
                            cos_url = u
            except Exception:
                cos_url = None

            if not cos_url:
                zip_bytes = await agent.skill_system.clawhub.client.download_skill_zip(
                    client, registry_base, slug, resolved_version, token=token
                )
    except httpx.HTTPStatusError as e:
        body = ""
        try:
            body = (e.response.text or "")[:800]
        except Exception:
            body = ""
        return {
            "success": False,
            "error": f"ClawHub HTTP {e.response.status_code}: {body or e.response.reason_phrase}",
        }
    except Exception as e:
        return {"success": False, "error": f"ClawHub fetch failed: {e}"}

    if not cos_url:
        if zip_bytes is None:
            return {"success": False, "error": "ClawHub zip download missing after metadata fetch"}
        if not registry_base:
            return {"success": False, "error": "ClawHub registry base missing after metadata fetch"}

        safe_reg = _flops_sanitize_cos_path_segment(reg_id)
        safe_slug = _flops_sanitize_cos_path_segment(slug)
        safe_ver = _flops_sanitize_cos_path_segment(resolved_version, fallback="v")
        folder = f"skills-cache/{safe_reg}/{safe_slug}/"
        object_name = f"{safe_ver}.zip"
        try:
            cos_url = await asyncio.to_thread(
                bytes_to_cos_url,
                zip_bytes,
                folder_name=folder,
                object_name=object_name,
                content_type="application/zip",
            )
        except Exception as e:
            return {"success": False, "error": f"COS upload failed: {e}"}

        record = {
            "registry": reg_id,
            "slug": slug,
            "version": resolved_version,
            "url": cos_url,
            "user_id": user_id,
            "cached_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            redis_client_user.set(cache_key, json.dumps(record, ensure_ascii=False))
        except Exception as e:
            return {"success": False, "error": f"Failed to persist COS cache mapping: {e}"}

    inner: Dict[str, Any] = {
        "download_url": cos_url,
        "extract_to_relative": extract_rel,
        "overwrite": overwrite,
        "slug": slug,
        "installed_version": resolved_version,
        "strip_single_archive_root": True,
        "timeout_seconds": min(1800, int(TOOL_TIMEOUT_CAP_SECONDS)),
        "skill_source_record": {
            "source": "clawhub",
            "clawhub": {
                "registry": reg_id,
                "slug": slug,
                "version": resolved_version,
                "site": site,
            },
            "installed_version": resolved_version,
        },
    }
    return {"success": True, "inner_arguments": inner}


def _tool_wait_timeout_seconds(tool_name: str, arguments: Dict[str, Any]) -> float:
    """服务端等待执行端 WebSocket 回包时长；以工具 arguments 为准，缺省字段按一天计。"""
    cap = float(TOOL_TIMEOUT_CAP_SECONDS)
    if tool_name in ("local_cursor_agent", "local_claude_agent", "subagent_start", "subagent_continue"):
        raw_t = arguments.get("timeout_seconds")
        if raw_t is None or (isinstance(raw_t, str) and not str(raw_t).strip()):
            total = 0
        else:
            try:
                total = int(raw_t)
            except (TypeError, ValueError):
                total = 0
        raw_i = arguments.get("stream_idle_timeout_seconds")
        if raw_i is None or (isinstance(raw_i, str) and not str(raw_i).strip()):
            idle = int(cap)
        else:
            try:
                idle = int(raw_i)
            except (TypeError, ValueError):
                idle = int(cap)
        idle_f = max(1.0, min(float(idle), cap))
        total_eff = float(total) if total > 0 else cap
        total_eff = max(1.0, min(total_eff, cap))
        return max(1.0, min(cap, max(idle_f, total_eff)))
    if tool_name == "local_exec_command":
        raw = arguments.get("timeout_seconds")
        if raw is None or (isinstance(raw, str) and not str(raw).strip()):
            s = int(cap)
        else:
            try:
                s = int(raw)
            except (TypeError, ValueError):
                s = int(cap)
        if s <= 0:
            s = int(cap)
        return max(1.0, min(float(s), cap))
    if tool_name == "_flops_install_skill_extract":
        raw = arguments.get("timeout_seconds")
        if raw is None or (isinstance(raw, str) and not str(raw).strip()):
            s = 1800
        else:
            try:
                s = int(raw)
            except (TypeError, ValueError):
                s = 1800
        if s <= 0:
            s = 1800
        return max(1.0, min(float(s), cap))
    if tool_name == "_flops_invoke_skill_prepare":
        return min(120.0, cap)
    if tool_name == "_flops_uninstall_skill":
        return min(120.0, cap)
    # 其它 local_*（读文件、列目录等）：不在 schema 暴露超时时，服务端等待一天即可
    if (tool_name or "").startswith("local_"):
        return cap
    return cap


def _skill_install_prep_error_detail(raw: Optional[str]) -> str:
    """服务端准备阶段（拉 GitHub / COS / Redis），与执行端、仓库布局区分。"""
    base = str(raw or "").strip() or "Skill install preparation failed"
    if base.startswith("【服务端准备】"):
        return base
    return f"【服务端准备】{base}"


def _skill_install_executor_raw_error(result: Any) -> Optional[str]:
    """执行端 _flops_install_skill_extract 返回 ok:false，或 WS 层 success:false。"""
    if not isinstance(result, dict):
        return None
    result = cast(Dict[str, Any], result)
    if result.get("success") is False:
        e = result.get("error")
        if e is None:
            return "执行端任务失败"
        s = str(e).strip()
        return s or "执行端任务失败"
    if result.get("ok") is False:
        e = result.get("error")
        if e is None:
            return "执行端安装失败"
        s = str(e).strip()
        return s or "执行端安装失败"
    return None


def _skill_install_executor_user_message(err: str) -> Tuple[int, str]:
    """(HTTP 状态码, 给用户看的 detail)，区分仓库布局 / 执行端拉包 / 其它。"""
    e = str(err or "").strip() or "执行端安装失败"
    low = e.lower()
    if "skill.md" in low and ("skill root" in low or "no skill.md" in low):
        return (
            422,
            "【仓库布局】解压后目录根下没有 SKILL.md（不是「连不上 GitHub」）。"
            "请使用根目录含 SKILL.md 的单技能仓库。详情："
            + e,
        )
    if "target directory already exists" in low:
        return (409, f"【执行端】{e}")
    if "download failed" in low:
        return (
            502,
            "【执行端下载安装包】由执行端从服务端缓存 URL 拉取，与「服务端访问 GitHub」不是同一环节；"
            f"请检查执行端网络/代理/证书。{e}",
        )
    if "failed to extract" in low:
        return (422, f"【执行端解压】{e}")
    if "exceeds max" in low or "payload exceeds" in low:
        return (422, f"【执行端】{e}")
    if low.startswith("timeout"):
        return (504, f"【执行端超时】{e}")
    return (422, f"【执行端安装】{e}")


def _raise_skill_install_executor_http(err: str) -> None:
    code, detail = _skill_install_executor_user_message(err)
    raise HTTPException(status_code=code, detail=detail)


def _raise_executor_skill_uninstall_http(err: str) -> None:
    raise HTTPException(status_code=422, detail=f"卸载失败：{err}")


async def _executor_ws_send_cancel_tool(user_id: str, device_id: str, task_id: str) -> bool:
    if not task_id or not device_id:
        return False
    _conn_key = _executor_conn_key(user_id, device_id)
    async with _executor_ws_lock:
        ws = _executor_ws_connections.get(_conn_key)
    if not ws:
        return False
    try:
        await ws.send_json({"type": "cancel_tool", "task_id": task_id})
        return True
    except Exception:
        return False


async def _executor_ws_send_set_device_name_and_wait_ack(
    user_id: str, device_id: str, new_name: str, timeout_seconds: float = 8.0
) -> Dict[str, Any]:
    """下发 set_device_name 并等待 executor ack；离线/超时/executor 失败均返回 ok=False + error。"""
    if not device_id:
        return {"ok": False, "error": "missing device_id"}
    _conn_key = _executor_conn_key(user_id, device_id)
    async with _executor_ws_lock:
        ws = _executor_ws_connections.get(_conn_key)
    if not ws:
        return {"ok": False, "error": "executor offline"}
    req_id = uuid.uuid4().hex
    loop = asyncio.get_event_loop()
    fut: "asyncio.Future[Any]" = loop.create_future()
    _executor_set_name_pending[req_id] = fut
    try:
        await ws.send_json(
            {"type": "set_device_name", "request_id": req_id, "device_name": new_name}
        )
        try:
            ack: Any = await asyncio.wait_for(fut, timeout=timeout_seconds)
            return cast(Dict[str, Any], ack) if isinstance(ack, dict) else {"ok": False, "error": "invalid ack"}
        except asyncio.TimeoutError:
            return {"ok": False, "error": "executor ack timeout"}
    except Exception as e:
        return {"ok": False, "error": f"send failed: {e}"}
    finally:
        _executor_set_name_pending.pop(req_id, None)


async def _executor_cancel_inflight_for_conversation(user_id: str, conversation_id: str) -> int:
    """对会话内所有进行中的执行端任务发送 cancel_tool（执行端应 terminate 对应子进程）。"""
    if not conversation_id or not str(conversation_id).strip():
        return 0
    pairs = await _executor_drain_inflight_for_conversation(user_id, conversation_id)
    n = 0
    for task_id, device_id in pairs:
        if await _executor_ws_send_cancel_tool(user_id, device_id, task_id):
            n += 1
    return n


def _shared_conv_key_escrow(conversation_id: str, executor_caps: List[Any]) -> Optional[bytes]:
    """共享执行端上的后台命令：取本次 run 的 K_conv 交执行端本地暂存（仅该对话、仅新 Core）。

    - 执行端未声明 ``executor.keys.conv_escrow.v1``（老 Core）→ 不下发，完成后不自动唤醒
      加密对话（事件照常入队，下一次带钥 run 写入）。
    - 非加密对话 / 本 run 没有 K_conv → 不下发（非加密对话本就无需钥匙即可唤醒）。
    - K_agent **不**交给主人机器（它跨对话）：加密 agent 的唤醒改走既有的 conv 级 keystash 桥
      （``kagent:sa:conv:{cid}``，与子 agent 完成回收同一把），这里顺手寄存。
    """
    caps = {str(c) for c in executor_caps if c}
    if _xshare.CONV_KEY_ESCROW_CAPABILITY not in caps or not conversation_id:
        return None
    try:
        from agent.crypto_system.crypto_context import get_active_kagent, get_active_kconv
        kc = get_active_kconv()
        ka = get_active_kagent()
    except Exception:
        return None
    if ka:
        try:
            _, _cka = _subagent_spawner_keystash_names_conv(conversation_id)
            _keystash.put(_cka, ka, ttl_seconds=_SUBAGENT_SPAWNER_KEYSTASH_TTL)
        except Exception:
            pass
    if kc and len(kc) == 32:
        return bytes(kc)
    return None


def _bg_task_key_blobs(user_id: str, conversation_id: str) -> Tuple[Optional[str], Optional[str]]:
    """读会话 root meta 的 k_conv_blob（加密对话）与绑定 agent 的 k_agent_blob（加密 agent），
    随后台任务 run_tool 下发给 executor，供其在 task_finished 时算 wire（自主起 run 用）。
    非加密 / 读不到 → 返回 (None, None)。服务端只是转发这些 K_user-包裹的 blob，不解它们。"""
    if not redis_client_user or not user_id or not conversation_id:
        return None, None
    kcb: Optional[str] = None
    kab: Optional[str] = None
    try:
        raw = redis_client_user.get(f"conversation:{user_id}:{conversation_id}")
        if raw:
            meta = json.loads(raw)
            if bool(meta.get("encrypted")):
                kcb = str(meta.get("k_conv_blob") or "").strip() or None
            bound_aid = str(meta.get("bound_agent_id") or "").strip()
            if bound_aid:
                try:
                    from agent.identity_system.storage import _agent_record_key  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
                    araw = redis_client_user.get(_agent_record_key(user_id, bound_aid))
                    if araw:
                        ameta = json.loads(araw)
                        if bool(ameta.get("encrypted")):
                            kab = str(ameta.get("k_agent_blob") or "").strip() or None
                except Exception:
                    pass
    except Exception:
        pass
    return kcb, kab


_BG_TASK_HEAVY_FIELDS = frozenset({"agent_blocks", "stdout", "response"})


def _strip_bg_task_heavy_fields(task: Any) -> Any:
    """防御旧版 Core 回包携带完整 agent_blocks/stdout/response 撑爆列表响应或对话上下文。"""
    if not isinstance(task, dict):
        return task
    task_dict = cast(Dict[str, Any], task)
    if not any(k in task_dict for k in _BG_TASK_HEAVY_FIELDS):
        return task_dict
    return {k: v for k, v in task_dict.items() if k not in _BG_TASK_HEAVY_FIELDS}


async def _send_run_tool_and_wait_stream(
    user_id: str,
    device_id: str,
    task_id: str,
    tool_name: str,
    arguments: Dict[str, Any],
    stream_sink: Optional[Callable[[Dict[str, Any]], None]],
    timeout_seconds: float,
    conversation_id: Optional[str] = None,
    k_conv_blob: Optional[str] = None,
    k_agent_blob: Optional[str] = None,
    resume: bool = False,
    k_conv_escrow: Optional[bytes] = None,
    ephemeral: bool = False,
) -> Dict[str, Any]:
    """经 WebSocket 派发 run_tool 并等 stream_chunk + result（框架 ExecutorLink.dispatch 的 WS 接线）。

    ``resume=True`` = 重启续派（框架经 ctx.resume_of 判定、上方 _execute_via_executor 传入）：
    先取暂存的终态，没有就登记等待、等执行端重连后 outbox 回放 —— **不发 run_tool**，
    避免执行端重复执行；此时 WS 可以还没连上。

    共享执行端（device_id 是组合 id、授权有效）：翻译到主账号的连接；浏览器工具拒绝；
    登记任务账让回传事件回到发起账号；不下发发起方的 K_user 包裹 blob（主人机器解不开、也不该拿），
    ``k_conv_escrow`` 给出时把**这一个对话**的 K_conv 下发给执行端本地暂存（用户确认的设计），
    任务账里只记它的校验摘要。
    """
    ref = _xref(user_id, device_id)
    if ref.shared:
        _br = _shared_browser_refusal(user_id, device_id, tool_name)
        if _br:
            return {"success": False, "error": _br, "error_code": "shared_executor_browser_disabled"}
    elif _xshare.is_shared_id(device_id):
        # 组合 id 却没有授权（已撤权 / 伪造）：与「未注册」同一种失败，不说明原因。
        return {"success": False, "error": f"Executor {device_id} is not available", "error_code": "executor_not_registered"}
    key = (ref.owner, ref.device_id)
    async with _executor_ws_lock:
        ws = _executor_ws_connections.get(key)
    if not ws and not resume:
        return {"success": False, "error": f"Executor {device_id} is offline (no WebSocket)"}
    from infra.device_attribution import current_origin_device_id
    extra: Dict[str, Any] = {"origin_device_id": current_origin_device_id()}
    if ephemeral:
        extra["delivery"] = "ephemeral"
        _executor_link_mark_ephemeral(task_id)
    if tool_name in {"local_codex_agent", "local_claude_agent", "local_cursor_agent", "local_agy_agent"}:
        extra["owner_dispatched"] = not ref.shared and user_id == ref.owner
    if conversation_id:
        extra["conversation_id"] = str(conversation_id).strip()
    if ref.shared:
        # 执行端只认得自己的原始 device_id；组合 id 不外泄给执行端。
        if isinstance(arguments, dict) and str(arguments.get("device_id") or "").strip() == ref.public_id:  # pyright: ignore[reportUnnecessaryIsInstance] —— 调用方传入的参数是外部数据，运行时防御
            arguments = {**arguments, "device_id": ref.device_id}
        _kcheck: Optional[Dict[str, str]] = None
        if k_conv_escrow and len(k_conv_escrow) == 32:
            extra["k_conv_escrow"] = base64.b64encode(bytes(k_conv_escrow)).decode("ascii")
            _kcheck = _xshare.new_kconv_check(bytes(k_conv_escrow))
        if not resume and str(conversation_id or "").strip():
            task_level = bool(_kcheck) or _xshare.dispatch_may_emit_events(tool_name, arguments)
            recorded = await asyncio.to_thread(
                _xshare.record_shared_dispatch,
                redis_client_user, ref, task_id, str(conversation_id or "").strip(),
                kconv_check=_kcheck,
                task_level=task_level,
            )
            if task_level and not recorded:
                return {"success": False, "error": "Shared executor task registration failed"}
    else:
        # 加密对话的后台任务：随 run_tool 下发 K_user-包裹的 k_conv_blob / k_agent_blob，
        # executor 据此在 task_finished 时算出 k_conv_wire 供服务端自主起 run（服务端零持有 K_conv）。
        if k_conv_blob:
            extra["k_conv_blob"] = str(k_conv_blob).strip()
        if k_agent_blob:
            extra["k_agent_blob"] = str(k_agent_blob).strip()
    payload_run = _executor_protocol.run_tool(task_id, tool_name, arguments, **extra)
    await _executor_register_inflight(user_id, conversation_id or "", task_id, device_id)
    try:
        if ref.shared and not resume:
            if not _xref(user_id, device_id).shared:
                return {"success": False, "error": "Executor access revoked", "error_code": "executor_not_registered"}
            if conversation_id and (k_conv_escrow or (
                bool(arguments.get("background")) and _xshare.dispatch_may_emit_events(tool_name, arguments)
            )):
                # K_agent remains in the server keystash for encrypted bindings.
                _stash_spawner_keys_for_subagent(task_id, conversation_id, conversation_key=False)
        return await _executor_link.dispatch(
            task_id=task_id,
            message=payload_run,
            send=(ws.send_json if ws is not None else None),
            stream_sink=stream_sink,
            timeout=timeout_seconds,
            resume=resume,
        )
    finally:
        await _executor_unregister_inflight(user_id, conversation_id or "", task_id, device_id)


# -------------------- Local Executor: devices 列表（在线 = WebSocket 已连接） --------------------
@app.get("/api/local_executor/devices")
async def list_local_executors(user_id: str = Depends(get_current_user_id)):
    """查看当前用户在线/最近注册的本地执行器。

    Redis 读走线程池：同步 redis-py 在 async 端点里逐台循环会钉死事件循环。
    """
    devices = await asyncio.to_thread(_list_accessible_devices_sync, user_id)
    return {"devices": devices}


def _list_accessible_devices_sync(user_id: str) -> List[Dict[str, Any]]:
    """自己的执行端（shared=False，附带已授权给谁）+ 别人共享给我的（shared=True，组合 device_id）。"""
    owned = list_owned_devices(redis_client_user, user_id, _executor_online_state)
    for d in owned:
        d["shared"] = False
        did = str(d.get("device_id") or "")
        try:
            d["shared_with"] = _xshare.list_grantees(redis_client_user, user_id, did) if did else []
        except Exception:
            d["shared_with"] = []
    shared = _xshare.list_shared_devices(redis_client_user, user_id, _executor_online_state)
    from agent.tools.executor_directory import sort_devices
    return owned + sort_devices(shared)


def _share_write_rate_limit(user_id: str) -> None:
    """授权限频（每主账号）。超限 429。"""
    limit, window = _xshare.SHARE_WRITE_LIMIT
    if _xshare.rate_limit_exceeded(redis_client_user, "write", user_id, limit, window):
        raise HTTPException(status_code=429, detail="too many share changes, try again later")


def _require_owned_device_for_sharing(user_id: str, device_id: str) -> Dict[str, Any]:
    """授权管理只认**自己的**设备：组合 id（共享来的）永远不是自己的 → 403，转授权由此杜绝。"""
    if _xshare.is_shared_id(device_id):
        raise HTTPException(status_code=403, detail="shared devices cannot be re-shared")
    payload_obj = load_owned_device(redis_client_user, user_id, device_id)
    if payload_obj is None:
        raise HTTPException(status_code=404, detail="device not found")
    return payload_obj


@app.get("/api/local_executor/devices/{device_id}/shares")
async def list_local_executor_shares(device_id: str, user_id: str = Depends(get_current_user_id)):
    """主账号查看某台执行端授权给了谁。"""
    await asyncio.to_thread(_require_owned_device_for_sharing, user_id, device_id)
    grantees = await asyncio.to_thread(_xshare.list_grantees, redis_client_user, user_id, device_id)
    return {"ok": True, "device_id": device_id, "grantees": grantees, "notice": _xshare.KEY_CUSTODY_NOTICE}


@app.post("/api/local_executor/devices/{device_id}/shares")
async def grant_local_executor_share(
    device_id: str,
    payload: Dict[str, Any] = Body(...),
    user_id: str = Depends(get_current_user_id),
):
    """把自己名下（在线或有记录的离线）执行端授权给另一个账号：对方获得与主账号同等的操作权限
    （首版浏览器能力除外），不能再转授。body: {"user_id": "<对方账号 ID>"}。"""
    grantee = str((payload or {}).get("user_id") or "").strip()
    if not grantee:
        raise HTTPException(status_code=400, detail="user_id is required")
    if grantee == user_id:
        raise HTTPException(status_code=400, detail="cannot share a device with yourself")
    await asyncio.to_thread(_require_owned_device_for_sharing, user_id, device_id)
    await asyncio.to_thread(_share_write_rate_limit, user_id)
    miss_limit, miss_window = _xshare.SHARE_LOOKUP_MISS_LIMIT
    if await asyncio.to_thread(
        _xshare.rate_limit_exceeded, redis_client_user, "miss", user_id, miss_limit, miss_window, consume=False
    ):
        raise HTTPException(status_code=429, detail="too many unknown accounts, try again later")
    if not await asyncio.to_thread(_xshare.user_exists, redis_client_user, grantee):
        await asyncio.to_thread(
            _xshare.rate_limit_exceeded, redis_client_user, "miss", user_id, miss_limit, miss_window
        )
        raise HTTPException(status_code=404, detail="user not found")
    rec = await asyncio.to_thread(_xshare.grant, redis_client_user, user_id, device_id, grantee)
    logger.info("executor share granted owner=%s device=%s grantee=%s", user_id, device_id, grantee)
    return {
        "ok": True,
        "device_id": device_id,
        "grantee": {"user_id": grantee, "granted_at": rec.get("granted_at") or ""},
        "notice": _xshare.KEY_CUSTODY_NOTICE,
    }


@app.delete("/api/local_executor/devices/{device_id}/shares/{grantee_user_id:path}")
async def revoke_local_executor_share(
    device_id: str,
    grantee_user_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """撤回授权：之后对方的新请求立即拒绝；关闭对方在这台机器上的交互终端与文件流连接，
    并通知执行端丢弃为对方暂存的对话密钥。**不强停**对方已启动的后台任务 / 子 agent
    （它们跑完后完成事件仍回到对方账号，但不再自动唤醒）。"""
    grantee = str(grantee_user_id or "").strip()
    await asyncio.to_thread(_require_owned_device_for_sharing, user_id, device_id)
    existed = await asyncio.to_thread(_xshare.revoke, redis_client_user, user_id, device_id, grantee)
    summary = await _executor_share_revoke_cleanup(user_id, device_id, grantee)
    logger.info(
        "executor share revoked owner=%s device=%s grantee=%s existed=%s summary=%s",
        user_id, device_id, grantee, existed, summary,
    )
    return {"ok": True, "device_id": device_id, "revoked": existed, **summary}


_revoke_close_tasks: Set["asyncio.Task[None]"] = set()


async def _executor_share_revoke_cleanup(owner_user_id: str, device_id: str, grantee: str) -> Dict[str, Any]:
    """撤权后关闭被授权方在 (owner, device) 上仍开着的可控通道。授权已先删，新请求此时已被拒。

    顺序有讲究：先让执行端丢弃为对方暂存的对话密钥、中断文件流（都是一次非阻塞发送），
    最后才关终端客户端 —— 关 WebSocket 要等对端握手，对端不配合时会卡到超时，绝不能让它
    拖住密钥清理；每个客户端的关闭也各自限时、并发进行。
    """
    pub = _xshare.compose_shared_id(owner_user_id, device_id)
    await asyncio.to_thread(_xshare.forget_actor_conversations, redis_client_user, owner_user_id, device_id, grantee)
    async with _executor_ws_lock:
        owner_ws = _executor_ws_connections.get((owner_user_id, device_id))
    # 1) 对话密钥：通知执行端丢弃为对方任务暂存的 K_conv（新 Core 认；老 Core 本就没收到过）。
    task_ids = await asyncio.to_thread(_xshare.actor_task_ids, redis_client_user, owner_user_id, device_id, grantee)
    forgot_sent = False
    if owner_ws is not None and task_ids:
        try:
            await asyncio.wait_for(owner_ws.send_json({"type": "conv_keys_forget", "task_ids": task_ids}), 5)
            forgot_sent = True
        except Exception:
            forgot_sent = False
    # 2) 文件流：对方经这台执行端的进行中传输立即失败。
    aborted_files = _file_bridge.abort_user(owner_ws, grantee) if owner_ws is not None else 0
    # 3) 交互终端：摘路由（之后执行端输出不再送达对方），执行端侧 detach（shell 不杀），再限时关客户端。
    detach_ids: List[str] = []
    victims: List[Any] = []
    async with _terminal_routes_lock:
        for term_id, group in list(_terminal_routes.items()):
            if (
                group.get("user_id") == grantee
                and group.get("owner") == owner_user_id
                and group.get("raw_device_id") == device_id
            ):
                _clients = cast(List[Dict[str, Any]], group.get("clients") or [])
                victims.extend(c.get("ws") for c in _clients if c.get("ws") is not None)
                del _terminal_routes[term_id]
                detach_ids.append(term_id)
    for term_id in detach_ids:
        if owner_ws is not None:
            try:
                await asyncio.wait_for(owner_ws.send_json({"type": "term_detach", "term_id": term_id}), 5)
            except Exception:
                pass

    async def _close_client(ws: Any) -> None:
        try:
            await asyncio.wait_for(
                ws.send_json({"type": "term_error", "error": "executor access revoked", "code": "access_revoked"}), 2
            )
        except Exception:
            pass
        try:
            await asyncio.wait_for(ws.close(), 2)
        except Exception:
            pass

    for ws in victims:
        # 后台关闭：路由已摘、执行端已 detach，对方即使不配合握手也收不到任何终端输出，
        # 撤权请求本身不等它。
        _t = asyncio.create_task(_close_client(ws))
        _revoke_close_tasks.add(_t)
        _t.add_done_callback(_revoke_close_tasks.discard)
    return {
        "closed_terminals": len(victims),
        "aborted_file_transfers": aborted_files,
        "key_forget_task_count": len(task_ids),
        "key_forget_delivered": forgot_sent,
        "public_device_id": pub,
        "background_tasks": "not_stopped",
    }


@app.patch("/api/local_executor/devices/{device_id}")
async def rename_local_executor(
    device_id: str,
    payload: Dict[str, Any] = Body(...),
    user_id: str = Depends(get_current_user_id),
):
    """改设备名：通过 WS 让本地 core 落本地 JSON 配置；ack 成功后服务端 Redis 也同步更新。

    设计选择：
    - **离线设备不能改名**：避免 Web 写了 server 但 core 不知道、core 重连上报旧名又把别名冲掉的幽灵态。
    - **core 本地配置即唯一源**：服务端不维护额外别名表；core 收到指令写本地 JSON，下次 auth 上报新名。
    """
    try:
        new_name = validate_device_name((payload or {}).get("device_name"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    payload_obj = await asyncio.to_thread(
        load_owned_device, redis_client_user, user_id, device_id
    )
    if payload_obj is None:
        raise HTTPException(status_code=404, detail="device not found")

    state = _executor_online_state(payload_obj)
    if not state.get("online"):
        raise HTTPException(status_code=409, detail="device offline; cannot rename")

    ack = await _executor_ws_send_set_device_name_and_wait_ack(user_id, device_id, new_name)
    if not ack.get("ok"):
        raise HTTPException(status_code=502, detail=str(ack.get("error") or "executor failed to rename"))

    saved_name = str(ack.get("device_name") or new_name)
    payload_obj["device_name"] = saved_name
    payload_obj["updated_at"] = datetime.now(timezone.utc).isoformat()
    await asyncio.to_thread(save_device, redis_client_user, user_id, device_id, payload_obj)

    return {"ok": True, "device_id": device_id, "device_name": saved_name}


@app.get("/api/local_executor/{device_id}/bg_tasks")
async def list_local_executor_bg_tasks(
    device_id: str,
    running_only: bool = True,
    limit: Optional[int] = None,
    offset: int = 0,
    user_id: str = Depends(get_current_user_id),
):
    """查询某台执行端当前内存中的后台任务（local_task_list 工具的 HTTP 包装）。

    供前端"对话默认执行端"hover 卡片实时显示该执行端正在跑哪些 bg task。
    设备必须归属当前用户；离线则返回 online=false 且 tasks=[]，不抛 500。
    """
    payload_obj = await asyncio.to_thread(
        _load_accessible_device, redis_client_user, user_id, device_id
    )
    if payload_obj is None:
        raise HTTPException(status_code=404, detail="device not found")
    state = _executor_online_state(payload_obj)
    device_name = device_display_name(payload_obj, device_id)
    online = bool(state.get("online"))
    out: Dict[str, Any] = {
        "ok": True,
        "device_id": device_id,
        "device_name": device_name,
        "online": online,
        "last_heartbeat_at": state.get("last_heartbeat_at") or payload_obj.get("last_heartbeat_at"),
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "tasks": [],
        "count": 0,
    }
    if not online:
        return out
    task_id = f"web_bg_tasks_{uuid.uuid4().hex[:12]}"
    indexed = (get_running_bg_tasks_for_device(redis_client_user, user_id, device_id)
               if running_only else [])
    rpc_args: Dict[str, Any] = {"running_only": bool(running_only)}
    if not running_only:
        eff_limit = max(1, min(int(limit if limit is not None else 200), 500))
        eff_offset = max(0, int(offset or 0))
        rpc_args["limit"] = eff_limit
        rpc_args["offset"] = eff_offset
    try:
        result = await _send_run_tool_and_wait_stream(
            user_id=user_id,
            device_id=device_id,
            task_id=task_id,
            tool_name="local_task_list",
            arguments=rpc_args,
            stream_sink=None,
            timeout_seconds=6.0,
            conversation_id=None,
            ephemeral=True,
        )
    except Exception as exc:
        out["ok"] = False
        out["error"] = f"rpc failed: {exc}"
        return out
    if isinstance(result, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御
        if result.get("success") is False or result.get("ok") is False:
            out["ok"] = False
            out["error"] = str(result.get("error") or "executor reported failure")
            if result.get("error_code"):
                out["error_code"] = str(result.get("error_code"))
        else:
            raw_tasks = result.get("tasks")
            tasks: List[Any] = [
                _strip_bg_task_heavy_fields(t)
                for t in (cast(List[Any], raw_tasks) if isinstance(raw_tasks, list) else [])
            ]
            _list_ref = _xref(user_id, device_id)
            if _list_ref.shared:
                # 执行端的任务表是整机的：被授权方只看自己对话发起的任务（主人的任务不外露给他）。
                _mine = set(await asyncio.to_thread(
                    _xshare.actor_conversation_ids, redis_client_user, _list_ref.owner, _list_ref.device_id, user_id,
                ))
                tasks = [
                    t for t in tasks
                    if isinstance(t, dict) and str(cast(Dict[str, Any], t).get("conversation_id") or "") in _mine
                ]
            rows = logical_executor_task_rows(tasks, device_id) if running_only else tasks
            out["tasks"] = rows
            out["count"] = len(rows)
            if not _list_ref.shared:
                for _meta_key in ("total_count", "offset", "limit", "has_more", "truncated"):
                    if _meta_key in result:
                        out[_meta_key] = result[_meta_key]
            # 顺手对账（消 task_finished 迟到窗口内的 tab/pill 分歧）：这次 RPC 拿回的是该执行端「当前
            # running 全量」（list_tasks include_running_only=True 与重连 task_snapshot 同性质、是全量）。
            # 服务端运行集/设备索引里有、而执行端 live 集里没有的 task = 已完成但 task_finished 迟到
            # （执行端 outbox 压着、等重连才 replay）→ 立即 SREM + 熄灯，不再等那 N 分钟。
            # 安全（误剔不可恢复，见 executor_reconcile 模块头）：只在 running_only（拿到纯 running 全量）
            # 且 tasks 可读（isinstance list）时对账；读不懂不判死。执行端在 emit task_started 前必先注册，
            # 故服务端已索引的 task 若在跑必出现在 live 集里，空集只会在真的无 running 时出现。
            # 只剔运行集/索引 + 发 task_status(disconnected)；**绝不**写完成卡 / SPAWN 唤醒——那是
            # task_finished handler 凭 dedup 键的单一职责，本对账不碰 dedup，两路径幂等不打架
            # （SREM 幂等；完成卡/唤醒仍由随后到达的 task_finished 按 dedup 正常触发）。
            if running_only and isinstance(raw_tasks, list) and redis_client_user is not None:
                try:
                    live_ids: Set[str] = set()
                    for _t in tasks:
                        if not isinstance(_t, dict):
                            continue
                        _tid_val = cast(Dict[str, Any], _t).get("task_id")
                        if _tid_val is None:
                            continue
                        _tid_s = str(_tid_val).strip()
                        if _tid_s:
                            live_ids.add(_tid_s)
                    dead = dead_tasks_from_snapshot(indexed, live_ids)
                    if dead:
                        asyncio.create_task(
                            _reap_dead_bg_tasks_for_device(
                                user_id, device_id, dead, reason="pill_live_query_diff"
                            )
                        )
                except Exception as _e:
                    logger.warning(f"pill live-query diff failed device={device_id}: {_e}")
    return out


@app.get("/api/local_executor/{device_id}/bg_tasks/{task_id}")
async def get_local_executor_bg_task_detail(
    device_id: str,
    task_id: str,
    tail_bytes: int = 16384,
    user_id: str = Depends(get_current_user_id),
):
    """单个后台任务详情 + 日志尾部（前端"任务详情"弹窗用）。

    新 core（声明 executor.task.detail 能力）走 local_task_detail 一次 RPC 拿快照+实时日志尾；
    旧 core 回落 local_task_list 找快照，无日志尾部，log_tail_supported=False 让前端提示升级。
    任务不存在/已被 GC 时返回 ok=False 软错误，不抛 500。
    """
    if tail_bytes == -1:
        # Receipt-only mode also works through the existing Desktop Core proxy.
        # Query the authenticated user's task, without contacting the executor.
        assoc = await asyncio.to_thread(get_subagent_task_assoc, redis_client_user, user_id, task_id)
        receipt: Optional[Dict[str, Any]] = None
        if assoc and assoc.get("claude_control") and assoc.get("device_id") == device_id:
            delivery = assoc.get("delivery")
            delivery_fields = cast(Dict[str, Any], delivery) if isinstance(delivery, dict) else {}
            receipt = {
                "task_id": task_id,
                "conversation_id": assoc.get("spawner_conversation_id"),
                "delivery": {key: delivery_fields[key] for key in ("status", "mode", "submission_mode") if key in delivery_fields},
                "execution_status": assoc.get("execution_status"),
                "status": assoc.get("status"),
            }
        return {"ok": True, "receipt": receipt}
    payload_obj = await asyncio.to_thread(
        _load_accessible_device, redis_client_user, user_id, device_id
    )
    if payload_obj is None:
        raise HTTPException(status_code=404, detail="device not found")
    state = _executor_online_state(payload_obj)
    device_name = device_display_name(payload_obj, device_id)
    online = bool(state.get("online"))
    caps = payload_obj.get("capabilities")
    caps = cast(List[Any], caps) if isinstance(caps, list) else []
    supports_detail = "executor.task.detail" in caps
    out: Dict[str, Any] = {
        "ok": True,
        "device_id": device_id,
        "device_name": device_name,
        "online": online,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "log_tail_supported": supports_detail,
        "task": None,
    }
    if not online:
        out["ok"] = False
        out["error"] = "executor offline"
        return out
    tail_bytes = max(256, min(int(tail_bytes or 16384), 65536))
    rpc_task_id = f"web_bg_task_detail_{uuid.uuid4().hex[:12]}"
    resolved_list: Optional[Dict[str, Any]] = None
    try:
        if task_id.startswith("subagent:"):
            lookup = await _send_run_tool_and_wait_stream(
                user_id=user_id, device_id=device_id, task_id=rpc_task_id + "_resolve",
                tool_name="local_task_list", arguments={"running_only": False}, stream_sink=None,
                timeout_seconds=6.0, conversation_id=None, ephemeral=True,
            )
            resolved_list = lookup
            lookup_tasks = lookup.get("tasks")
            rows = logical_executor_task_rows(
                cast(List[Any], lookup_tasks) if isinstance(lookup_tasks, list) else [], device_id,
            )
            execution_id = next(
                (cast(Dict[str, Any], row).get("execution_task_id") for row in rows
                 if isinstance(row, dict) and cast(Dict[str, Any], row).get("task_id") == task_id),
                None,
            )
            if not execution_id:
                return {**out, "ok": False, "error": "task not found"}
            task_id = str(execution_id)
        if supports_detail:
            result = await _send_run_tool_and_wait_stream(
                user_id=user_id,
                device_id=device_id,
                task_id=rpc_task_id,
                tool_name="local_task_detail",
                arguments={"task_id": task_id, "tail_bytes": tail_bytes},
                stream_sink=None,
                timeout_seconds=6.0,
                conversation_id=None,
                ephemeral=True,
            )
        elif resolved_list is not None:
            result = resolved_list
        else:
            result = await _send_run_tool_and_wait_stream(
                user_id=user_id,
                device_id=device_id,
                task_id=rpc_task_id,
                tool_name="local_task_list",
                arguments={"running_only": False},
                stream_sink=None,
                timeout_seconds=6.0,
                conversation_id=None,
                ephemeral=True,
            )
    except Exception as exc:
        out["ok"] = False
        out["error"] = f"rpc failed: {exc}"
        return out
    if not isinstance(result, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御
        out["ok"] = False
        out["error"] = "executor returned unexpected payload"
        return out
    if result.get("success") is False or result.get("ok") is False:
        out["ok"] = False
        out["error"] = str(result.get("error") or "executor reported failure")
        if result.get("error_code"):
            out["error_code"] = str(result.get("error_code"))
        return out
    if supports_detail:
        task = result.get("task")
        out["task"] = _strip_bg_task_heavy_fields(task) if isinstance(task, dict) else None
    else:
        raw_tasks = result.get("tasks")
        tasks: List[Any] = cast(List[Any], raw_tasks) if isinstance(raw_tasks, list) else []
        matched_task = next(
            (cast(Dict[str, Any], t) for t in tasks if isinstance(t, dict) and str(cast(Dict[str, Any], t).get("task_id") or "") == task_id),
            None,
        )
        out["task"] = _strip_bg_task_heavy_fields(matched_task) if matched_task is not None else None
    _detail_ref = _xref(user_id, device_id)
    if out["task"] is not None and _detail_ref.shared:
        _mine = set(await asyncio.to_thread(
            _xshare.actor_conversation_ids, redis_client_user, _detail_ref.owner, _detail_ref.device_id, user_id,
        ))
        if str(cast(Dict[str, Any], out["task"]).get("conversation_id") or "") not in _mine:
            out["task"] = None
    if out["task"] is None:
        out["ok"] = False
        out["error"] = "task not found"
    return out


def _skill_registry_http_token_proxy() -> Tuple[Optional[str], Optional[str]]:
    token = None
    try:
        if _CONFIG_CLAWHUB_TOKEN and str(_CONFIG_CLAWHUB_TOKEN).strip():
            token = str(_CONFIG_CLAWHUB_TOKEN).strip()
    except Exception:
        token = None
    proxy = None
    try:
        proxy = get_llm_proxy_url()
    except Exception:
        proxy = None
    return token, proxy


@app.get("/api/skill-registry/search")
async def api_skill_registry_search(
    user_id: str = Depends(get_current_user_id),
    registry: str = Query("clawhub"),
    q: str = Query(..., min_length=1),
    limit: int = Query(25, ge=1, le=200),
    clawhub_site: Optional[str] = Query(None),
):
    """按意图语义搜索技能（ClawHub /api/v1/search）。"""
    token, proxy = _skill_registry_http_token_proxy()
    site = (clawhub_site or "").strip() or None
    return await agent.skill_system.registry.registry_search_skills(
        registry=registry,
        query=q,
        limit=limit,
        clawhub_site=site,
        token=token,
        proxy=proxy,
    )


@app.get("/api/skill-registry/hot")
async def api_skill_registry_hot(
    user_id: str = Depends(get_current_user_id),
    registry: str = Query("clawhub"),
    sort: str = Query("trending"),
    limit: int = Query(25, ge=1, le=200),
    clawhub_site: Optional[str] = Query(None),
):
    """技能列表/热榜（ClawHub /api/v1/skills）。"""
    token, proxy = _skill_registry_http_token_proxy()
    site = (clawhub_site or "").strip() or None
    return await agent.skill_system.registry.registry_list_skill_hotspots(
        registry=registry,
        sort=sort,
        limit=limit,
        clawhub_site=site,
        token=token,
        proxy=proxy,
        redis_client=redis_client_user,
    )


@app.get("/api/skill-registry/detail")
async def api_skill_registry_detail(
    user_id: str = Depends(get_current_user_id),
    registry: str = Query("clawhub"),
    skill_slug: str = Query(..., min_length=1),
    include_versions: bool = Query(False),
    versions_limit: int = Query(25, ge=1, le=200),
    clawhub_site: Optional[str] = Query(None),
):
    """技能详情（不安装）。"""
    token, proxy = _skill_registry_http_token_proxy()
    site = (clawhub_site or "").strip() or None
    return await agent.skill_system.registry.registry_get_skill_detail(
        registry=registry,
        skill_slug=skill_slug,
        include_versions=include_versions,
        versions_limit=versions_limit,
        clawhub_site=site,
        token=token,
        proxy=proxy,
        redis_client=redis_client_user,
    )


@app.post("/api/skill-registry/install-to-executor")
async def api_skill_registry_install_to_executor(
    request: Request,
    user_id: str = Depends(get_current_user_id),
):
    """
    将技能安装到指定在线执行端（与对话内 install_skill_on_executor / 工具测试页同源）。
    body: device_id 必填。ClawHub：registry, skill_slug, version?, …。GitHub：github_url（或 source_github_url）, github_ref?, skill_slug?, skills_relative_path?, overwrite?
    """
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON object body required")
    body = cast(Dict[str, Any], body)
    device_id = str(body.get("device_id") or "").strip()
    if not device_id:
        raise HTTPException(status_code=400, detail="device_id is required")
    resolved = _resolve_executor_id(user_id, device_id)
    if not resolved.get("ok"):
        if resolved.get("reason") == "ambiguous":
            raise HTTPException(
                status_code=400,
                detail=f"Executor selector '{device_id}' is ambiguous. Candidates: {resolved.get('candidates') or []}",
            )
        raise HTTPException(
            status_code=400,
            detail=(
                f"Executor '{device_id}' is not registered. "
                f"Available ids: {resolved.get('available_device_ids') or []}"
            ),
        )
    active_device_id = str(resolved.get("device_id") or "").strip()
    executor_key = _executor_record_key(user_id, active_device_id)
    if not redis_client_user.exists(executor_key):
        raise HTTPException(status_code=400, detail=f"Executor {active_device_id} is offline")
    try:
        executor_data: Dict[str, Any] = json.loads(redis_client_user.get(executor_key))
    except Exception:
        executor_data = {}
    executor_state = _executor_online_state(executor_data)
    if not executor_state.get("online"):
        raise HTTPException(status_code=400, detail=f"Executor {active_device_id} is offline")
    executor_caps: List[Any] = cast(List[Any], executor_data.get("capabilities")) if isinstance(executor_data, dict) else []  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
    if not isinstance(executor_caps, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 list
        executor_caps = []
    missing = [c for c in (LOCAL_TOOL_CAPABILITY_REQUIREMENTS.get("install_skill_on_executor") or []) if c not in executor_caps]
    if missing:
        raise HTTPException(status_code=400, detail=f"Executor missing capabilities: {missing}")

    body_d: Dict[str, Any] = body if isinstance(body, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
    gh_url = str(body_d.get("github_url") or body_d.get("source_github_url") or "").strip()
    if gh_url:
        arguments: Dict[str, Any] = {"github_url": gh_url}
        gr = str(body_d.get("github_ref") or "").strip()
        if gr:
            arguments["github_ref"] = gr
        slug_c = _coalesce_skill_slug_argument(body_d)
        if slug_c is not None and str(slug_c).strip():
            arguments["skill_slug"] = str(slug_c).strip()
        if body_d.get("skills_relative_path") is not None and str(body_d.get("skills_relative_path") or "").strip():
            arguments["skills_relative_path"] = str(body_d.get("skills_relative_path")).strip()
        if body_d.get("overwrite") is not None:
            arguments["overwrite"] = bool(body_d.get("overwrite"))
    else:
        arguments = {
            "registry": str(body_d.get("registry") or "clawhub").strip().lower(),
            "skill_slug": _coalesce_skill_slug_argument(body_d),
        }
        if body.get("version") is not None:
            arguments["version"] = body.get("version")
        if body.get("skills_relative_path") is not None:
            arguments["skills_relative_path"] = body.get("skills_relative_path")
        if body.get("overwrite") is not None:
            arguments["overwrite"] = bool(body.get("overwrite"))
        if body.get("clawhub_site") is not None and str(body.get("clawhub_site") or "").strip():
            arguments["clawhub_site"] = str(body.get("clawhub_site")).strip()

    prep = await _flops_prepare_local_install_skill(user_id=user_id, arguments=arguments)
    if not prep.get("success"):
        raise HTTPException(
            status_code=502,
            detail=_skill_install_prep_error_detail(prep.get("error") or "Skill install preparation failed"),
        )
    inner_args = cast(Optional[Dict[str, Any]], prep.get("inner_arguments"))
    if not isinstance(inner_args, dict):
        raise HTTPException(status_code=500, detail="Internal error: missing inner_arguments for skill install")
    task_id = uuid.uuid4().hex
    timeout_seconds = _tool_wait_timeout_seconds("_flops_install_skill_extract", inner_args)
    result = await _send_run_tool_and_wait_stream(
        user_id=user_id,
        device_id=active_device_id,
        task_id=task_id,
        tool_name="_flops_install_skill_extract",
        arguments=inner_args,
        stream_sink=None,
        timeout_seconds=timeout_seconds,
        conversation_id=None,
    )
    ex_err = _skill_install_executor_raw_error(result)
    if ex_err:
        _raise_skill_install_executor_http(ex_err)
    if isinstance(result, dict) and result.get("ok") is True:  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御
        try:
            slug_i = _normalize_clawhub_skill_slug(str(inner_args.get("slug") or ""))
            if slug_i and active_device_id:
                rel_i = str(result.get("extract_to_relative") or inner_args.get("extract_to_relative") or "").strip()
                if not rel_i:
                    rel_i = _flops_default_skill_install_relative(slug_i)
                src_rec = inner_args.get("skill_source_record")
                _executor_redis_merge_workspace_skill(
                    user_id,
                    active_device_id,
                    skill_slug=slug_i,
                    skill_md_relative=rel_i,
                    skill_source=cast(Dict[str, Any], src_rec) if isinstance(src_rec, dict) else None,
                    replace_skill_source=True,
                )
        except Exception as _e:
            logger.warning("workspace_skills redis merge after web install failed: %s", _e)
    return result if isinstance(result, dict) else {"success": True}  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御


@app.post("/api/skill-registry/uninstall-from-executor")
async def api_skill_registry_uninstall_from_executor(
    request: Request,
    user_id: str = Depends(get_current_user_id),
):
    """
    从指定在线执行端工作区卸载技能：删除 .flops/skills/<slug> 或 skills/<slug>（以 SKILL.md 所在目录为准）。
    body: device_id, skill_slug 必填；skill_md_relative 建议填写（与「已安装」列表一致），以便多路径时精确定位。
    """
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON object body required")
    body = cast(Dict[str, Any], body)
    device_id = str(body.get("device_id") or "").strip()
    skill_slug = str(body.get("skill_slug") or body.get("slug") or "").strip()
    skill_md_relative = str(body.get("skill_md_relative") or "").strip()
    if not device_id:
        raise HTTPException(status_code=400, detail="device_id is required")
    if not skill_slug and not skill_md_relative:
        raise HTTPException(status_code=400, detail="skill_slug or skill_md_relative is required")
    resolved = _resolve_executor_id(user_id, device_id)
    if not resolved.get("ok"):
        if resolved.get("reason") == "ambiguous":
            raise HTTPException(
                status_code=400,
                detail=f"Executor selector '{device_id}' is ambiguous. Candidates: {resolved.get('candidates') or []}",
            )
        raise HTTPException(
            status_code=400,
            detail=(
                f"Executor '{device_id}' is not registered. "
                f"Available ids: {resolved.get('available_device_ids') or []}"
            ),
        )
    active_device_id = str(resolved.get("device_id") or "").strip()
    executor_key = _executor_record_key(user_id, active_device_id)
    if not redis_client_user.exists(executor_key):
        raise HTTPException(status_code=400, detail=f"Executor {active_device_id} is offline")
    try:
        executor_data: Dict[str, Any] = json.loads(redis_client_user.get(executor_key))
    except Exception:
        executor_data = {}
    executor_state = _executor_online_state(executor_data)
    if not executor_state.get("online"):
        raise HTTPException(status_code=400, detail=f"Executor {active_device_id} is offline")
    executor_caps: List[Any] = cast(List[Any], executor_data.get("capabilities")) if isinstance(executor_data, dict) else []  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
    if not isinstance(executor_caps, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 list
        executor_caps = []
    missing = [c for c in (LOCAL_TOOL_CAPABILITY_REQUIREMENTS.get("install_skill_on_executor") or []) if c not in executor_caps]
    if missing:
        raise HTTPException(status_code=400, detail=f"Executor missing capabilities: {missing}")

    inner_args: Dict[str, Any] = {}
    if skill_slug:
        inner_args["skill_slug"] = skill_slug
    if skill_md_relative:
        inner_args["skill_md_relative"] = skill_md_relative
    task_id = uuid.uuid4().hex
    timeout_seconds = _tool_wait_timeout_seconds("_flops_uninstall_skill", inner_args)
    result = await _send_run_tool_and_wait_stream(
        user_id=user_id,
        device_id=active_device_id,
        task_id=task_id,
        tool_name="_flops_uninstall_skill",
        arguments=inner_args,
        stream_sink=None,
        timeout_seconds=timeout_seconds,
        conversation_id=None,
    )
    ex_err = _skill_install_executor_raw_error(result)
    if ex_err:
        _raise_executor_skill_uninstall_http(ex_err)
    slug_done = str(skill_slug or "").strip()
    if isinstance(result, dict) and str(result.get("skill_slug") or "").strip():  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御
        slug_done = str(result.get("skill_slug")).strip()
    if slug_done:
        try:
            _executor_redis_remove_workspace_skill(user_id, active_device_id, slug_done)
        except Exception:
            pass
    return result if isinstance(result, dict) else {"ok": True}  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御


# ── 用户全局技能 API ──────────────────────────────────────────────────────────

@app.get("/api/global-skills")
async def api_list_global_skills(
    user_id: str = Depends(get_current_user_id),
):
    """列出当前用户的全局技能（用户安装的 + native 内置）。"""
    return _handle_list_global_skills(user_id)


@app.delete("/api/global-skills/{slug}")
async def api_delete_global_skill(
    slug: str,
    user_id: str = Depends(get_current_user_id),
):
    """卸载用户全局技能（不影响 native 技能）。"""
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    if agent.skill_system.native.is_native_slug(slug):
        raise HTTPException(status_code=400, detail=f"Cannot uninstall native skill '{slug}'")
    result = agent.skill_system.user_global.delete_global_skill(redis_client_user, user_id, slug)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error", "Delete failed"))
    return result


@app.post("/api/global-skills/install-from-flopshub")
async def api_install_global_skill_from_flopshub(
    request: Request,
    user_id: str = Depends(get_current_user_id),
):
    """从 FlopsHub 安装纯提示词技能到用户全局（等同 install_global_skill 工具）。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    result = await _handle_install_global_skill(user_id, cast(Dict[str, Any], body) if isinstance(body, dict) else {})
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error", "Install failed"))
    return result


@app.post("/api/skill-registry/transfer-to-global")
async def api_skill_registry_transfer_to_global(
    request: Request,
    user_id: str = Depends(get_current_user_id),
):
    """
    把本地执行端已安装的技能「转移为全局安装」。
    body: {device_id（可选，多机时必填）, skill_slug（必填）, skills_relative_path（可选）}
    服务端：向执行端读取 SKILL.md → AI 评估纯提示词 → 若是则写入用户全局 Redis。
    """
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON object body required")
    body = cast(Dict[str, Any], body)

    slug = _normalize_clawhub_skill_slug(
        _coalesce_skill_slug_argument(body) or str(body.get("skill_slug") or "")
    )
    if not slug:
        raise HTTPException(status_code=400, detail="skill_slug is required")

    # 检查 native slug 冲突
    if agent.skill_system.native.is_native_slug(slug):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot install global skill with native skill name '{slug}'. Native skills are reserved.",
        )

    # 解析 executor
    requested_executor_id = str(body.get("device_id") or "").strip()
    online_executors = _list_online_local_executors(user_id)
    online_ids = _online_executor_device_ids(online_executors)

    if requested_executor_id:
        resolved = _resolve_executor_id(user_id, requested_executor_id)
        if not resolved.get("ok"):
            raise HTTPException(status_code=400, detail=f"Executor '{requested_executor_id}' not found or ambiguous")
        active_device_id = str(resolved.get("device_id") or "").strip()
    elif len(online_ids) == 1:
        active_device_id = online_ids[0]
    else:
        if not online_ids:
            raise HTTPException(status_code=400, detail="No online executor available for this user")
        raise HTTPException(
            status_code=400,
            detail="Multiple executors online. Specify device_id.",
            headers={"X-Available-Executor-Ids": ",".join(online_ids[:10])},
        )

    if not active_device_id:
        raise HTTPException(status_code=400, detail="No online executor available")

    executor_key = _executor_record_key(user_id, active_device_id)
    if not redis_client_user.exists(executor_key):
        raise HTTPException(status_code=400, detail=f"Executor {active_device_id} is offline")

    try:
        executor_data: Dict[str, Any] = json.loads(redis_client_user.get(executor_key))
    except Exception:
        executor_data = {}
    executor_state = _executor_online_state(executor_data)
    if not executor_state.get("online"):
        raise HTTPException(status_code=400, detail=f"Executor {active_device_id} is offline")

    # 向执行端读取 SKILL.md（复用 _flops_invoke_skill_prepare，不注入对话）
    inner_args: Dict[str, Any] = {"skill_slug": slug}
    srp = str(body.get("skills_relative_path") or "").strip()
    if srp:
        inner_args["skills_relative_path"] = srp
    task_id = uuid.uuid4().hex
    timeout_read = _tool_wait_timeout_seconds("_flops_invoke_skill_prepare", inner_args)
    try:
        read_result = await _send_run_tool_and_wait_stream(
            user_id=user_id,
            device_id=active_device_id,
            task_id=task_id,
            tool_name="_flops_invoke_skill_prepare",
            arguments=inner_args,
            stream_sink=None,
            timeout_seconds=timeout_read,
            conversation_id=None,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read skill from executor: {e}")

    if not isinstance(read_result, dict) or read_result.get("ok") is not True:  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御
        err = ""
        if isinstance(read_result, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 同上
            err = str(read_result.get("error") or read_result.get("message") or "")
        raise HTTPException(
            status_code=400,
            detail=f"Failed to read SKILL.md from executor. Is the skill installed? {err}".strip(),
        )

    skill_body = str(read_result.get("body") or "").strip()
    if not skill_body:
        raise HTTPException(status_code=400, detail="SKILL.md on executor is empty or unreadable")

    # AI 评估纯提示词
    purity = await agent.skill_system.purity_eval.evaluate_skill_purity(skill_body)
    if not purity.get("is_pure_prompt"):
        return JSONResponse(
            status_code=422,
            content={
                "success": False,
                "error": "This skill requires local tools or scripts and cannot be installed globally.",
                "error_code": "not_pure_prompt",
                "is_pure_prompt": False,
                "purity_confidence": purity.get("confidence"),
                "purity_reasoning": purity.get("reasoning"),
                "detected_local_dependencies": purity.get("detected_local_dependencies", []),
            },
        )

    # 写入用户全局
    write_result = await asyncio.to_thread(
        agent.skill_system.user_global.write_global_skill,
        redis_client_user,
        user_id,
        slug,
        skill_md_body=skill_body,
        is_pure_prompt=True,
        purity_reasoning=str(purity.get("reasoning") or ""),
        purity_confidence=str(purity.get("confidence") or "high"),
        detected_local_dependencies=purity.get("detected_local_dependencies", []),
        source={"source": "transfer", "device_id": active_device_id},
        description="",
    )
    if not write_result.get("success"):
        raise HTTPException(status_code=500, detail=f"Failed to save global skill: {write_result.get('error')}")

    return {
        "success": True,
        "skill_slug": slug,
        "is_pure_prompt": True,
        "purity_confidence": purity.get("confidence"),
        "purity_reasoning": purity.get("reasoning"),
        "installed_at": write_result.get("installed_at"),
    }


# ── FlopsHub Admin API ────────────────────────────────────────────────────────

@app.get("/api/admin/flopshub/skills")
async def api_admin_flopshub_list(
    limit: int = 50,
    offset: int = 0,
    user_id: str = Depends(get_current_user_id),
):
    """（管理员）列出 FlopsHub 已发布技能。"""
    if user_id not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Admin only")
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    return await asyncio.to_thread(agent.skill_system.flopshub.list_skills, redis_client_user, limit, offset)


@app.get("/api/admin/flopshub/skills/{slug}")
async def api_admin_flopshub_detail(
    slug: str,
    user_id: str = Depends(get_current_user_id),
):
    """（管理员）获取 FlopsHub 某技能详情。"""
    if user_id not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Admin only")
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    meta = await asyncio.to_thread(agent.skill_system.flopshub.get_skill_meta, redis_client_user, slug)
    if not meta:
        raise HTTPException(status_code=404, detail=f"Skill '{slug}' not found in FlopsHub")
    return {"success": True, "skill": meta}


@app.post("/api/admin/flopshub/skills/publish")
async def api_admin_flopshub_publish(
    request: Request,
    user_id: str = Depends(get_current_user_id),
):
    """
    （管理员）发布技能到 FlopsHub。
    body JSON 字段：
      slug（必填）、name、description、zip_cos_url（必填）、skill_md_body（可选，纯提示词时推荐提供）、
      version、tags
    服务端自动运行 AI 评估 is_pure_prompt（不阻断发布，仅打标签）。
    """
    if user_id not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Admin only")
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON body required")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON object body required")
    body = cast(Dict[str, Any], body)
    slug = str(body.get("slug") or "").strip()
    if not slug:
        raise HTTPException(status_code=400, detail="slug is required")
    zip_cos_url = str(body.get("zip_cos_url") or "").strip()
    if not zip_cos_url:
        raise HTTPException(status_code=400, detail="zip_cos_url is required")
    skill_md_body = str(body.get("skill_md_body") or "").strip()
    name = str(body.get("name") or slug)
    description = str(body.get("description") or "")
    version = str(body.get("version") or "1.0.0")
    tags: List[Any] = cast(List[Any], body.get("tags")) if isinstance(body.get("tags"), list) else []

    # AI 自动评估 is_pure_prompt（不阻断发布）
    purity_result: Dict[str, Any] = {}
    eval_content = skill_md_body or description
    if eval_content:
        try:
            purity_result = await agent.skill_system.purity_eval.evaluate_skill_purity(eval_content)
        except Exception as _e:
            logger.warning("flopshub publish purity eval failed slug=%s err=%s", slug, _e)
            purity_result = {"is_pure_prompt": False, "confidence": "low", "reasoning": f"评估失败: {_e}", "detected_local_dependencies": []}
    else:
        purity_result = {"is_pure_prompt": False, "confidence": "low", "reasoning": "无 SKILL.md 内容可供评估", "detected_local_dependencies": []}

    result = await asyncio.to_thread(
        agent.skill_system.flopshub.publish_skill,
        redis_client_user,
        slug=slug,
        name=name,
        description=description,
        zip_cos_url=zip_cos_url,
        is_pure_prompt=bool(purity_result.get("is_pure_prompt")),
        purity_confidence=str(purity_result.get("confidence") or "low"),
        purity_reasoning=str(purity_result.get("reasoning") or ""),
        detected_local_dependencies=purity_result.get("detected_local_dependencies", []),
        skill_md_body=skill_md_body or None,
        version=version,
        published_by=user_id,
        tags=[str(t) for t in tags if isinstance(t, str)],
    )
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error", "Publish failed"))
    return {**result, "purity_eval": purity_result}


@app.post("/api/admin/flopshub/skills/upload-and-publish")
async def api_admin_flopshub_upload_and_publish(
    file: UploadFile = File(...),
    slug: str = Form(...),
    name: str = Form(""),
    description: str = Form(""),
    version: str = Form("1.0.0"),
    tags: str = Form(""),
    user_id: str = Depends(get_current_user_id),
):
    """
    （管理员）上传技能 zip 文件并发布到 FlopsHub。
    表单字段：file（zip）、slug（必填）、name、description、version、tags（逗号分隔）。
    服务端自动：上传 zip 到 COS → 读取 SKILL.md → AI 评估 is_pure_prompt → 发布。
    """
    if user_id not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Admin only")
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    if not slug or not agent.skill_system.flopshub.validate_slug(slug):
        raise HTTPException(status_code=400, detail=f"Invalid slug: {slug!r}")

    # 读取 zip 内容
    zip_bytes = await file.read()
    if not zip_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    # 上传到 COS
    try:
        cos_url = await asyncio.to_thread(
            bytes_to_cos_url,  # pyright: ignore[reportUnknownArgumentType] —— flow_upload 子模块未标注类型
            zip_bytes,
            folder_name=f"flopshub/{slug}/{version}/",
            object_name=f"{slug}.zip",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"COS upload failed: {e}")

    # 解压 zip 读取 SKILL.md（从内存 zip 直接读，不写磁盘）
    skill_md_body = ""
    try:
        import io, zipfile
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            # 支持有顶层目录的 zip（strip 单层根）
            names = zf.namelist()
            skill_md_candidates = [n for n in names if n.endswith("SKILL.md")]
            if skill_md_candidates:
                # 选最短路径（最浅的 SKILL.md）
                skill_md_candidates.sort(key=lambda x: x.count("/"))
                with zf.open(skill_md_candidates[0]) as f:
                    skill_md_body = f.read(512 * 1024).decode("utf-8", errors="replace")
    except Exception as _e:
        logger.warning("flopshub upload: failed to read SKILL.md from zip slug=%s err=%s", slug, _e)

    # AI 评估
    purity_result: Dict[str, Any] = {}
    eval_content = skill_md_body or description
    if eval_content:
        try:
            purity_result = await agent.skill_system.purity_eval.evaluate_skill_purity(eval_content)
        except Exception as _e:
            logger.warning("flopshub upload purity eval failed slug=%s err=%s", slug, _e)
            purity_result = {"is_pure_prompt": False, "confidence": "low", "reasoning": f"评估失败: {_e}", "detected_local_dependencies": []}
    else:
        purity_result = {"is_pure_prompt": False, "confidence": "low", "reasoning": "zip 中无 SKILL.md 也无 description", "detected_local_dependencies": []}

    tags_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else []

    result = await asyncio.to_thread(
        agent.skill_system.flopshub.publish_skill,
        redis_client_user,
        slug=slug,
        name=name or slug,
        description=description,
        zip_cos_url=cos_url,
        is_pure_prompt=bool(purity_result.get("is_pure_prompt")),
        purity_confidence=str(purity_result.get("confidence") or "low"),
        purity_reasoning=str(purity_result.get("reasoning") or ""),
        detected_local_dependencies=purity_result.get("detected_local_dependencies", []),
        skill_md_body=skill_md_body or None,
        version=version,
        published_by=user_id,
        tags=tags_list,
    )
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error", "Publish failed"))
    return {**result, "cos_url": cos_url, "purity_eval": purity_result, "skill_md_extracted": bool(skill_md_body)}


@app.delete("/api/admin/flopshub/skills/{slug}")
async def api_admin_flopshub_delete(
    slug: str,
    user_id: str = Depends(get_current_user_id),
):
    """（管理员）从 FlopsHub 删除技能。"""
    if user_id not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Admin only")
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    result = await asyncio.to_thread(agent.skill_system.flopshub.delete_skill, redis_client_user, slug)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error", "Delete failed"))
    return result


@app.get("/api/validate_login")
async def validate_login_get(user_id: str = "", access_token: str = "") -> Dict[str, Any]:
    """GET 版登录校验（query: user_id + access_token），对齐 FlopsWeb userSystem 前端
    （core/api.js validateLogin 用 GET）。与 user_system 子模块的 POST(cookie/SSO) 版并存——
    POST 与 GET 是同路径不同方法，FastAPI 各自路由，互不影响。
    注：admin 抽取时被误扫进 routers/admin.py（死模块），从 v1.0-pre-refactor-merge 原样恢复。"""
    uid = (user_id or "").strip()
    tok = (access_token or "").strip()
    if not uid or not tok:
        raise HTTPException(status_code=401, detail="user_id and access_token are required")
    if redis_client_user is None:
        raise HTTPException(status_code=503, detail="user store not ready")
    try:
        authed, device_name = cast(Tuple[bool, str], check_access_token(tok, uid, cast(Redis, redis_client_user)))  # user_system 未标注类型；按 redis.Redis 标注取连接
    except Exception:
        authed, device_name = False, ""
    if not authed:
        raise HTTPException(status_code=403, detail="Token validation failed")
    user: Dict[str, Any] | None
    if _profile_store is not None:
        user = _profile_store.get_user(uid)
    else:
        raw = redis_client_user.get(f"user:{uid}")
        user = json.loads(raw) if raw else None
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    _sensitive = {
        "password",
        "srp_salt",
        "srp_verifier",
        "password_envelope",
        "k_user_envelope",
        "k_user_recovery_blob",
    }
    public_user = {k: v for k, v in user.items() if k not in _sensitive}
    return {"message": "Login validated successfully", "user": public_user, "device_name": device_name}


@app.post("/api/conversations")
async def create_conversation(
    request: Request,
    user_id: str = Depends(get_current_user_id),
    x_flops_device_id: str = Header(None, alias="X-Flops-Device-Id"),
    x_client_instance_id: Optional[str] = Header(None, alias="X-Client-Instance-Id"),
):
    """
    创建新对话。可选 JSON 体：
      - bound_agent_id: <逻辑 agent>（Web 新会话页选用）
      - flowtask_project_id: <FlowTask 项目 id>（Web 在某项目展开下"+ 新对话"时携带）
    """
    body: Dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：请求体未必是 JSON object
        body = {}

    conversation_id = uuid.uuid4().hex
    now = datetime.now(timezone.utc).isoformat()
    
    meta: Dict[str, Any] = {
        "id": conversation_id,
        "user_id": user_id,
        "title": "新对话",
        "created_at": now,
        "updated_at": now,
        # 新工具包系统：默认不打开任何工具包，由 agent 按需 open_tool_packages
        "opened_tool_packages": [],
        "bound_device_id": x_flops_device_id or None,
        "active_device_id": x_flops_device_id or None,
        # 对话级模型：用「用户默认模型」做种子；此后本对话可在 picker 里各自切换（对话级覆盖）
        "model": get_user_selected_model(user_id),
    }

    # Phase 0 加密对话字段（additive）：client 把 K_conv 用 K_user 包好的 base64 blob
    # 传上来；server 不解，只是落地 + 透传给 client。enc 标志位决定后续 chat 路径走
    # 加密路径还是老明文路径。两个字段必须同时给或同时不给。
    enc_flag = bool(body.get("encrypted"))
    k_conv_blob_in = (body.get("k_conv_blob") or "").strip() if isinstance(body.get("k_conv_blob"), str) else ""
    if enc_flag:
        if not k_conv_blob_in:
            raise HTTPException(
                status_code=400,
                detail="encrypted=true requires k_conv_blob (AES-GCM(K_conv, K_user) base64)",
            )
        meta["encrypted"] = True
        meta["k_conv_blob"] = k_conv_blob_in
    elif k_conv_blob_in:
        raise HTTPException(
            status_code=400,
            detail="k_conv_blob provided without encrypted=true",
        )

    raw_bound = body.get("bound_agent_id")
    if raw_bound is not None:
        aid = str(raw_bound).strip()
        if aid:
            if not is_valid_bound_agent_id(aid):
                raise HTTPException(status_code=400, detail="invalid bound_agent_id")
            ensure_user_has_at_least_one_agentf_soul(redis_client_user, user_id)
            ensure_agent_soul_file_exists(redis_client_user, user_id, aid)
            meta["bound_agent_id"] = aid

    raw_proj = _normalize_optional_flowtask_project_id_for_assignment(
        user_id, body.get("flowtask_project_id")
    )
    if raw_proj:  # 非空字符串才校验属于该用户
        owned = await _fetch_user_flowtask_project_id_set(user_id)
        if owned is None:
            # FlowTask 不可达：宁可拒绝也不能写脏，避免后续侧栏永远查不到
            raise HTTPException(
                status_code=503,
                detail="FlowTask 服务暂不可用，无法校验项目归属",
            )
        if raw_proj not in owned:
            raise HTTPException(
                status_code=403,
                detail="该 FlowTask 项目不属于当前用户或不存在",
            )
        meta["flowtask_project_id"] = raw_proj

    raw_folder = body.get("flowtask_folder_id")
    target_folder_id: Optional[str] = None
    if raw_folder is not None:
        if not isinstance(raw_folder, str):
            raise HTTPException(
                status_code=400, detail="flowtask_folder_id must be string or null"
            )
        s = raw_folder.strip()
        if s and s.lower() != "null":
            if not raw_proj:
                raise HTTPException(
                    status_code=400,
                    detail="设置 flowtask_folder_id 必须同时指定 flowtask_project_id",
                )
            folder = load_flowtask_folder(redis_client_user, user_id, s)
            if not isinstance(folder, dict):
                raise HTTPException(status_code=404, detail="文件夹不存在")
            if str(folder.get("project_id") or "").strip() != raw_proj:
                raise HTTPException(
                    status_code=400, detail="文件夹不属于该 FlowTask 项目"
                )
            target_folder_id = s
            meta["flowtask_folder_id"] = s

    create_empty_conversation(redis_client_user, user_id, conversation_id, meta)
    conversation = hybrid_store.load_merged_conversation(
        redis_client_user, user_id, conversation_id
    ) or {**meta, "messages": []}
    
    # 添加到用户对话列表
    conversations_key = f"conversations:{user_id}"
    redis_client_user.sadd(conversations_key, conversation_id)  # pyright: ignore[reportOptionalMemberAccess] —— 请求处理期 redis_client_user 必已注入（startup 接线）

    if raw_proj:
        add_conversation_to_flowtask_project(
            redis_client_user, user_id, raw_proj, conversation_id
        )
    if target_folder_id:
        add_conversation_to_flowtask_folder(
            redis_client_user, user_id, target_folder_id, conversation_id
        )

    ba = str(conversation.get("bound_agent_id") or "").strip()
    if ba and is_valid_bound_agent_id(ba):
        conversation["agent_profile"] = get_agent_profile(redis_client_user, user_id, ba)
    else:
        conversation["agent_profile"] = {"agent_id": "", "display_name": "", "call_name": ""}

    # 通知本用户其他标签页：列表里多了一条；带上发起方 cid 让自家 SSE 跳过
    try:
        await _inbox_sse_notify_sidebar_refresh(
            user_id, "conversation_create", x_client_instance_id,
        )
    except Exception:
        pass
    return conversation


@app.post("/api/conversations/{conversation_id}/continue")
async def continue_conversation(
    conversation_id: str,
    body: Dict[str, Any] = Body(...),
    user_id: str = Depends(get_current_user_id),
):
    """从一个已存在的对话整段 fork 出一个新对话（"续聊"）。

    新对话从一开始就带着源对话的完整历史（trim 黑名单过滤后），agent 视角下就是
    "我们之前聊到 X，现在继续"。源对话本身不动；新对话有独立的 K_conv（per-conv
    密钥），消息全部从 K_parent 重加密到 K_child。

    Body 字段（加密对话）：
      - k_parent_wire: base64 RSA-OAEP(K_parent, transport.pub)
      - k_child_wire:  base64 RSA-OAEP(K_child,  transport.pub)
      - k_child_blob:  base64 AES-GCM(K_child, K_user)  # 同 POST /api/conversations 的 k_conv_blob
      - new_title_ciphertext: base64 AES-GCM(plain_title + "（续）", K_child)
      - wrapped_parent_kconv: base64 AES-GCM(K_parent_bytes, K_child)  # child 自包含父对话 key 兜底
    Body 字段（明文对话）：
      - new_title: 字符串

    返回：新对话的完整 dict（与 POST /api/conversations 同形态）。

    crypto lifecycle：跟 chat_v2 / POST title 一档，K_parent 走 contextvar 让
    decrypt_message_for_use 能拿到，请求结束 finally 清掉。
    """
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not available")
    src_key = f"conversation:{user_id}:{conversation_id}"
    if not redis_client_user.exists(src_key):
        raise HTTPException(status_code=404, detail="Source conversation not found")

    raw_src = redis_client_user.get(src_key)
    src_meta: Dict[str, Any] = {}
    try:
        if raw_src:
            blob = raw_src.decode("utf-8") if isinstance(raw_src, bytes) else str(raw_src)
            src_meta = json.loads(blob) if blob else {}
    except Exception:
        src_meta = {}
    if not isinstance(src_meta, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
        src_meta = {}
    src_encrypted = bool(src_meta.get("encrypted"))

    k_parent_bytes: Optional[bytes] = None
    k_child_bytes: Optional[bytes] = None
    k_child_blob_b64: Optional[str] = None
    new_title_ciphertext: Optional[str] = None
    wrapped_parent_kconv_b64: Optional[str] = None
    new_title_plain: Optional[str] = None

    if src_encrypted:

        def _decode_wire(field: str) -> bytes:
            raw = body.get(field)
            if not isinstance(raw, str) or not raw.strip():
                raise HTTPException(status_code=400, detail=f"missing {field}")
            try:
                kb = decrypt_with_transport_priv(TRANSPORT_KEY, base64.b64decode(raw))
            except Exception as e:
                raise HTTPException(status_code=400, detail=f"{field} decrypt failed: {e}")
            if len(kb) != 32:
                raise HTTPException(
                    status_code=400, detail=f"{field}: K must be 32 bytes (got {len(kb)})"
                )
            return kb

        k_parent_bytes = _decode_wire("k_parent_wire")
        k_child_bytes = _decode_wire("k_child_wire")
        k_child_blob_b64 = (body.get("k_child_blob") or "").strip() if isinstance(body.get("k_child_blob"), str) else ""
        new_title_ciphertext = (body.get("new_title_ciphertext") or "").strip() if isinstance(body.get("new_title_ciphertext"), str) else ""
        wrapped_parent_kconv_b64 = (body.get("wrapped_parent_kconv") or "").strip() if isinstance(body.get("wrapped_parent_kconv"), str) else ""
        # 源 title 在 K_child 下重加密的快照，可选；缺则 UI 用占位
        source_title_ciphertext = (body.get("source_title_ciphertext") or "").strip() if isinstance(body.get("source_title_ciphertext"), str) else None
        if not k_child_blob_b64:
            raise HTTPException(status_code=400, detail="missing k_child_blob")
        if not new_title_ciphertext:
            raise HTTPException(status_code=400, detail="missing new_title_ciphertext")
        if not wrapped_parent_kconv_b64:
            raise HTTPException(status_code=400, detail="missing wrapped_parent_kconv")
    else:
        source_title_ciphertext = None
        raw_title = body.get("new_title")
        if not isinstance(raw_title, str) or not raw_title.strip():
            raise HTTPException(status_code=400, detail="missing new_title")
        new_title_plain = raw_title.strip()[:200]

    # K_parent 走 contextvar 让 fork 内部解密拿到（虽然 fork 函数直接收 k_parent 字节
    # 已能完成解密，但保持跟 chat_v2 同款 lifecycle 习惯 + 兜底任何子调用读 contextvar）。
    def _run_fork_sync() -> Dict[str, Any]:
        _tok = None
        try:
            if k_parent_bytes is not None:
                from agent.crypto_system.crypto_context import set_active_kconv
                _tok = set_active_kconv(k_parent_bytes)
            from agent.conversation_system.fork import fork_conversation
            return fork_conversation(
                redis_client_user,
                user_id,
                conversation_id,
                k_parent=k_parent_bytes,
                k_child=k_child_bytes,
                k_child_blob_b64=k_child_blob_b64,
                new_title_ciphertext=new_title_ciphertext,
                new_title_plain=new_title_plain,
                wrapped_parent_kconv_b64=wrapped_parent_kconv_b64,
                source_title_ciphertext=source_title_ciphertext,
            )
        finally:
            if _tok is not None:
                try:
                    from agent.crypto_system.crypto_context import clear_active_kconv
                    clear_active_kconv(_tok)
                except Exception:
                    pass

    try:
        result = await asyncio.to_thread(_run_fork_sync)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))

    # 装配返回：跟 POST /api/conversations 的返回形态对齐
    new_cid = result["id"]
    selected_model = await asyncio.to_thread(
        lambda: get_conversation_model(user_id, result["meta"]) or str(result["meta"].get("model") or "")
    )
    fork_usage_public: Optional[Dict[str, Any]] = None
    # Compute using only the child's verified projection and current configuration.
    # Enrichment failure must not undo a durable fork or expose decrypted history.
    try:
        from agent.conversation_system.fork_usage import initialize_fork_usage
        from agent.conversation_system.request_keys import unwrap_key
        _fork_agent_key = unwrap_key(
            body.get("k_agent_wire"), label="K_agent",
            decrypt=lambda ciphertext: decrypt_with_transport_priv(TRANSPORT_KEY, ciphertext),
        ) if body.get("k_agent_wire") else None
        result_meta = cast(Dict[str, Any], result["meta"])
        result_plain = cast(
            List[Dict[str, Any]],
            result.get("plain_messages") if result.get("plain_messages") is not None else (result.get("messages") or []),
        )
        result_summaries = cast(List[Dict[str, Any]], result.get("context_summaries") or [])
        preloaded_for_usage: Dict[str, Any] = {
            **result_meta,
            "messages": result_plain,
            "context_summaries": result_summaries,
        }
        fork_usage_public = await initialize_fork_usage(
            runtime=runtime, redis=redis_client_user, user_id=user_id,
            conversation_id=new_cid, child_key=k_child_bytes, agent_key=_fork_agent_key,
            model_id=selected_model,
            preloaded_conversation=preloaded_for_usage,
        )
    except Exception as exc:
        logger.warning("fork context usage unavailable (%s)", type(exc).__name__)

    # Reuse the child payload we just persisted instead of re-scanning all K rows
    # from SQLite on the event loop.
    result_stored_msgs = cast(List[Dict[str, Any]], result.get("messages") or [])
    conversation: Dict[str, Any] = {
        **cast(Dict[str, Any], result["meta"]),
        "messages": [
            {k: v for k, v in m.items() if k not in ("conversation_id", "user_id", "seq", "is_canonical")}
            for m in result_stored_msgs
        ],
        "context_summaries": list(cast(List[Dict[str, Any]], result.get("context_summaries") or [])),
    }

    if fork_usage_public is not None:
        conversation["context_usage"] = fork_usage_public
    else:
        from agent.conversation_system.context_usage import context_usage_for_api
        conversation["context_usage"] = await asyncio.to_thread(
            context_usage_for_api, conversation, user_id=user_id, conversation_id=new_cid,
            selected_model_id=selected_model,
        )
    conversation.pop("context_usage_snapshot", None)

    ba = str(conversation.get("bound_agent_id") or "").strip()
    if ba and is_valid_bound_agent_id(ba):
        conversation["agent_profile"] = await asyncio.to_thread(get_agent_profile, redis_client_user, user_id, ba)
    else:
        conversation["agent_profile"] = {"agent_id": "", "display_name": "", "call_name": ""}

    # fork 返回整段 messages（MB 级）：与 GET /{id} 同款预序列化下线程，别让
    # jsonable_encoder + dumps 在事件循环上钉全站 SSE
    _content = await asyncio.to_thread(
        json.dumps, conversation, ensure_ascii=False, separators=(",", ":")
    )
    return Response(content=_content, media_type="application/json")


@app.post("/api/conversations/{conversation_id}/context-usage")
async def preview_fork_context_usage(
    conversation_id: str,
    body: Dict[str, Any] = Body(...),
    user_id: str = Depends(get_current_user_id),
):
    """Read-only, key-bearing estimate for an existing fork; never starts a run."""
    from agent.conversation_system.fork_usage import initialize_fork_usage
    from agent.conversation_system.context_usage import context_usage_for_api
    from agent.conversation_system.request_keys import unwrap_key
    from agent.conversation_system.data import context_usage_boundary

    meta = await asyncio.to_thread(hybrid_store.load_conversation_meta, redis_client_user,
                                   user_id, conversation_id, include_summaries=False)
    if meta is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if not meta.get("forked_from"):
        raise HTTPException(status_code=400, detail="Context preview requires a fork")
    model = get_conversation_model(user_id, meta) or str(meta.get("model") or "")
    usage = None
    try:
        def optional_key(field: str, label: str) -> Optional[bytes]:
            return unwrap_key(body[field], label=label, decrypt=lambda ciphertext:
                              decrypt_with_transport_priv(TRANSPORT_KEY, ciphertext)) if body.get(field) else None
        usage = await initialize_fork_usage(
            runtime=runtime, redis=redis_client_user, user_id=user_id,
            conversation_id=conversation_id, model_id=model,
            child_key=optional_key("k_conv_wire", "K_conv"),
            agent_key=optional_key("k_agent_wire", "K_agent"), persist=False,
        )
    except Exception as exc:
        logger.warning("fork context preview unavailable (%s)", type(exc).__name__)
    if usage is None:
        boundary = await asyncio.to_thread(context_usage_boundary.load, user_id, conversation_id)
        if boundary is not None:
            meta["message_count"] = boundary["message_count"]
            meta["messages"] = [{"_msg_id": boundary["last_message_id"]}] if boundary["last_message_id"] else []
        usage = context_usage_for_api(meta, user_id=user_id, conversation_id=conversation_id,
                                      selected_model_id=model, snapshot={})
        usage["reason"] = "fork_preview_unavailable"
    return {"context_usage": usage}


def _slim_client_context_for_conversation_list(cc: Any) -> Optional[Dict[str, Any]]:
    """列表接口附带轻量 client_context（无 hints），供 FlowDoc 等按文档过滤会话。"""
    if not isinstance(cc, dict):
        return None
    cc = cast(Dict[str, Any], cc)
    out: Dict[str, Any] = {}
    for k in ("schema_version", "surface", "integration"):
        if k in cc and cc[k] is not None:
            out[k] = cc[k]
    cw = cc.get("cowriter")
    if isinstance(cw, dict):
        cw = cast(Dict[str, Any], cw)
        cow: Dict[str, Any] = {}
        if cw.get("mode") is not None:
            cow["mode"] = cw["mode"]
        ad = cw.get("active_document")
        if isinstance(ad, dict):
            ad = cast(Dict[str, Any], ad)
            doc: Dict[str, Any] = {}
            if ad.get("id") is not None:
                doc["id"] = ad["id"]
            if ad.get("title") is not None:
                doc["title"] = ad["title"]
            if doc:
                cow["active_document"] = doc
        if cow:
            out["cowriter"] = cow
    if not out:
        return None
    return out


@app.get("/api/conversations/index")
async def get_conversation_index(user_id: str = Depends(get_current_user_id)):
    """Pure freshness index: never include card, ciphertext or key fields."""
    pairs = await asyncio.to_thread(hybrid_store.list_conversation_id_updated_pairs, user_id)
    return [{"id": cid, "updated_at": updated_at, "title_rev": title_rev}
            for cid, updated_at, title_rev in pairs]


@app.get("/api/conversations")
async def get_conversations(
    request: Request = cast(Request, None),
    user_id: str = Depends(get_current_user_id),
    flowtask_project_id: Optional[str] = Query(
        default=None,
        description=(
            "按 FlowTask 项目过滤会话："
            "省略=不过滤；"
            "传 'null' 或空串=仅返回未归项目的会话；"
            "传具体 id=仅返回归属该项目的会话。"
        ),
    ),
    flowtask_folder_id: Optional[str] = Query(
        default=None,
        description=(
            "按项目内文件夹过滤会话："
            "省略=不过滤；"
            "传 'null' 或空串=仅返回未归文件夹的会话（含直属项目和未归项目）；"
            "传具体 id=仅返回该文件夹下的会话。"
        ),
    ),
    limit: Optional[int] = Query(
        default=None,
        ge=1,
        # 上限 200 而非 DAO 的 _LIST_MAX(500)：sql_window 路径要多取 1 条判 has_more，
        # 贴着 DAO 上限传会被 clamp 掉那一条、has_more 恒 False。
        le=200,
        description=(
            "分页页大小（上限 200）。省略=返回全量（旧行为，Web/Desktop 侧栏靠它做"
            "「服务端列表即权威」的删除对账）；传值=只返回 updated_at DESC 排序后的一页。"
        ),
    ),
    query: str = "",
    mode: str = "simple",
    offset: int = Query(
        default=0,
        ge=0,
        description="分页起点（跳过多少条）。仅在传了 limit 时有意义。",
    ),
):
    """获取用户的对话列表（HybridStore：SQLite 为源，Redis 缓存兜底）。

    query：去首尾空白、大小写不敏感的标题子串；空串不过滤。
    mode：当前仅 simple；加密标题无法在服务端匹配。过滤在分页之前执行。

    两种返回形态，按是否传 ``limit`` 分流——这样老客户端（不传 limit）拿到的东西一个字节
    都没变：

    - 不传 ``limit``：裸数组 ``[conv, ...]``，全量。
    - 传 ``limit``：``{"conversations": [...], "limit", "offset", "has_more", "total"}``。

    分页永远切在 ``updated_at DESC`` 排序之后（无过滤时直接下推 SQLite 的
    ``ORDER BY updated_at DESC LIMIT ? OFFSET ?``，与这里 Python 侧的 ISO 字典序同序），
    所以翻页稳定不重不漏。注意 offset 分页的固有语义：翻页途中若有会话被更新而上浮，
    可能跨页重复/漏掉一条——客户端按 id 去重即可（FlopsMobile ConversationContext 已做）。
    """
    if request is not None and "ids" in request.query_params:  # pyright: ignore[reportUnnecessaryComparison] —— 非 HTTP 的直接调用允许省略 request
        raise HTTPException(status_code=400, detail="Use POST /api/conversations/by_ids for ID batches")

    return await _load_conversation_list(
        user_id, None, flowtask_project_id, flowtask_folder_id, limit, query, mode, offset
    )


@app.post("/api/conversations/by_ids")
async def post_conversations_by_ids(
    ids: List[str] = Body(..., embed=True),
    user_id: str = Depends(get_current_user_id),
):
    """Fetch bounded card batches without putting UUIDs in the request URL."""
    if len(ids) > 500:
        raise HTTPException(status_code=400, detail="At most 500 conversation ids are allowed")
    return await _load_conversation_list(user_id, [cid.strip() for cid in ids if cid.strip()])


async def _load_conversation_list(
    user_id: str,
    requested_ids: Optional[List[str]] = None,
    flowtask_project_id: Optional[str] = None,
    flowtask_folder_id: Optional[str] = None,
    limit: Optional[int] = None,
    query: str = "",
    mode: str = "simple",
    offset: int = 0,
):
    # simple 只匹配明文标题；加密标题仍由客户端解密，不匹配占位符。
    # 保留 mode 参数，后续搜索模式可独立演进，不改变现有列表契约。
    if mode != "simple":
        raise HTTPException(status_code=400, detail="Unsupported conversation search mode")
    title_query = query.strip().casefold()

    # 解析过滤参数：None = 不过滤；"" / "null" = 未归项目；其它 = 指定项目 id
    filter_mode: Optional[str] = None  # None / "unassigned" / "project"
    filter_project_id: Optional[str] = None
    if flowtask_project_id is not None:
        s = str(flowtask_project_id).strip()
        if s == "" or s.lower() == "null":
            filter_mode = "unassigned"
        else:
            filter_mode = "project"
            filter_project_id = s

    folder_filter_mode: Optional[str] = None  # None / "unassigned" / "folder"
    folder_filter_id: Optional[str] = None
    if flowtask_folder_id is not None:
        s = str(flowtask_folder_id).strip()
        if s == "" or s.lower() == "null":
            folder_filter_mode = "unassigned"
        else:
            folder_filter_mode = "folder"
            folder_filter_id = s

    has_filter = bool(title_query) or filter_mode is not None or folder_filter_mode is not None
    # flowtask_project_id / flowtask_folder_id 都住在 meta_json 里（不是 promoted 列），
    # 过滤只能在 Python 侧做 → 带过滤时仍得全扫再切片；无过滤时把 LIMIT/OFFSET 下推 SQLite。
    sql_window = limit is not None and not has_filter

    def _project(raw_conv: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """SQLite 行 → 列表项。被过滤掉返回 None。"""
        # 把 SQLite shape (meta 子 dict) 摊平回 legacy flat shape + ISO 时间戳
        conv_data = _flatten_conv_meta_for_api(raw_conv)
        if title_query and (
            conv_data.get("encrypted")
            or title_query not in str(conv_data.get("title") or "新对话").casefold()
        ):
            return None
        ftpid = conv_data.get("flowtask_project_id")
        ftpid_norm = str(ftpid).strip() if isinstance(ftpid, str) and ftpid.strip() else None
        ftfid = conv_data.get("flowtask_folder_id")
        ftfid_norm = str(ftfid).strip() if isinstance(ftfid, str) and ftfid.strip() else None
        if filter_mode == "unassigned" and ftpid_norm is not None:
            return None
        if filter_mode == "project" and ftpid_norm != filter_project_id:
            return None
        if folder_filter_mode == "unassigned" and ftfid_norm is not None:
            return None
        if folder_filter_mode == "folder" and ftfid_norm != folder_filter_id:
            return None
        # 只返回对话基本信息，不包括完整消息列表
        _cl = conv_data.get("cowriter_layout")
        _cc_slim = _slim_client_context_for_conversation_list(conv_data.get("client_context"))
        return {
            "id": conv_data["id"],
            "user_id": conv_data["user_id"],
            "title": conv_data.get("title") or "新对话",
            # 客户端列表本地解密 title 用：encrypted flag + title_ciphertext + k_conv_blob
            # 三件套缺一不可，否则 ConversationList.jsx _decryptConvListTitles 直接跳过、
            # title 留 sentinel [encrypted title]
            "encrypted": bool(conv_data.get("encrypted")),
            "title_ciphertext": conv_data.get("title_ciphertext"),
            # 最后一条消息的固定短预览；加密对话与 title 完全同链路，客户端用 K_conv 解
            # preview_ciphertext。旧会话没有这些字段时保持 null，不做回填。
            "preview": conv_data.get("preview"),
            "preview_ciphertext": conv_data.get("preview_ciphertext"),
            # 智能概括：两段均与 preview 同走 K_conv；旧会话为空时客户端回退 preview。
            "summary_overall": conv_data.get("summary_overall"),
            "summary_overall_ciphertext": conv_data.get("summary_overall_ciphertext"),
            "summary_latest": conv_data.get("summary_latest"),
            "summary_latest_ciphertext": conv_data.get("summary_latest_ciphertext"),
            "k_conv_blob": conv_data.get("k_conv_blob"),
            # S9：加密 flops 子对话的密钥路由字段（明文，不敏感）。客户端据此：
            # ① 精确判定 pre-mint child = encrypted 且无 k_conv_blob 且有 k_conv_parent；
            # ② 按 k_conv_parent 分组批量自动 mint（同父共享一次父 meta 请求）。
            "k_conv_source": conv_data.get("k_conv_source"),
            "k_conv_parent": conv_data.get("k_conv_parent"),
            "created_at": conv_data.get("created_at"),
            "updated_at": conv_data.get("updated_at"),
            # message_count 直接来自 SQLite 列（dual-write 维护中），
            # 避免每条 conv 多一次 Redis LLEN 往返
            "message_count": int(conv_data.get("message_count") or 0),
            "bound_agent_id": conv_data.get("bound_agent_id"),
            "bound_device_id": conv_data.get("bound_device_id"),
            "active_device_id": conv_data.get("active_device_id"),
            # 注：memory_impressions 曾在这里透传（截尾 12 段），占整个列表响应 ~56% 体积，
            # 而 Web/Desktop 的「会话信息」弹窗读的是 GET /api/conversations/{id} 那份、
            # 手机端根本不读 —— 列表里没有任何消费方，已下线。需要就走单会话接口。
            # 可选：chat_v2 是否有进行中的 run（旧版客户端可忽略）。
            # 延后到切完当页并合并 Redis 根 key 后再判活，避免在未切片行及随后会被
            # Redis 覆盖的 SQLite 残留 run_id 上发无效 N+1 HGETALL。
            "_sqlite_active_run_id": conv_data.get("active_chat_v2_run_id"),
            "chat_v2_running": False,
            # 可选：chat_v2 刚结束一轮后未打开会话读过（旧版可忽略）
            "chat_v2_unread": bool(conv_data.get("chat_v2_unread")),
            # CoWriter 布局与轻量宿主上下文（FlowDoc 侧栏按文档筛选历史）
            "cowriter_layout": _cl if isinstance(_cl, dict) else None,
            "client_context": _cc_slim,
            # FlowTask 项目归属（侧栏分组用）；未归属为 null
            "flowtask_project_id": ftpid_norm,
            # 项目内文件夹归属（Flops 自有，不与 FlowTask 同步）；未归属为 null
            "flowtask_folder_id": ftfid_norm,
        }

    def _sync_load() -> Any:
        conversations: List[Dict[str, Any]] = []
        has_more = False
        total: Optional[int] = None

        if requested_ids is not None:
            for raw_conv in hybrid_store.list_conversation_cards_by_ids(user_id, requested_ids):
                item = _project(raw_conv)
                if item is not None:
                    conversations.append(item)
        elif sql_window:
            # 多取 1 条只为判 has_more，不进响应；优先走窄卡片投影（不拉整份 meta_json）。
            _win_lim = int(cast(int, limit))
            try:
                batch = hybrid_store.list_user_conversation_cards_slice(
                    user_id, _win_lim + 1, offset
                )
            except Exception:
                batch = hybrid_store.list_user_conversations_slice(
                    user_id, _win_lim + 1, offset
                )
            has_more = len(batch) > _win_lim
            for raw_conv in batch[:_win_lim]:
                item = _project(raw_conv)
                if item is not None:
                    conversations.append(item)
            try:
                total = hybrid_store.count_user_conversations(user_id)
            except Exception:
                total = None
        else:
            # 全量路径：走窄投影（meta 只带 _project 会读的那几个字段，交给 SQLite 的
            # json_extract 在 C 层挑）。SELECT * 会把整条 meta_json 搬进来全量 parse，
            # 而 memory_impressions / usage_runs / attachments 这些大头列表一个都不读。
            batch = None
            try:
                batch = hybrid_store.list_user_conversation_cards(
                    user_id, title_query=title_query or None,
                )
            except Exception:
                # json_extract 撞上非法 meta_json 会整条查询报错（_row_to_dict 则静默
                # 降级成空 meta）→ 退回全量路径，宁可慢也不能少返回会话。
                logger.warning(
                    "conversation card projection failed for %s; falling back to full rows",
                    user_id,
                    exc_info=True,
                )
                batch = None
            if batch is not None:
                for raw_conv in batch:
                    item = _project(raw_conv)
                    if item is not None:
                        conversations.append(item)
            else:
                # HybridStore: SQLite-indexed via user_id；内部分页累积。845/18 个用户的 conv 数
                # 远低于单页上限，但为防御写一个 loop。
                page_cursor = 1
                while True:
                    batch = hybrid_store.list_user_conversations(
                        user_id, page=page_cursor, page_size=500
                    )
                    if not batch:
                        break
                    for raw_conv in batch:
                        item = _project(raw_conv)
                        if item is not None:
                            conversations.append(item)
                    if len(batch) < 500:
                        break
                    page_cursor += 1

        # 按更新时间倒序排序（ISO 字符串字典序 == 时间序）。sql_window 路径 SQLite 已按
        # updated_at DESC 给序（同序，float epoch 与 ISO 字典序单调一致），这里再排一次
        # 只为两条路径出同一份契约。
        conversations.sort(key=lambda x: x.get("updated_at") or "", reverse=True)

        if limit is not None and not sql_window:
            # 带过滤：只能排完序再切窗（切在排序之后，翻页才稳定）
            total = len(conversations)
            has_more = offset + int(limit) < total
            conversations = conversations[offset : offset + int(limit)]

        _page_ids = [c["id"] for c in conversations]

        # chat_v2_unread / chat_v2_running（active_chat_v2_run_id）的权威源是 Redis legacy 根 key：
        # Desktop mark_read 清的是根 key，而上面这批字段是从 SQLite meta_json 读的，两处不同源，
        # SQLite 里的旧 True 会永久残留 → 手机端下拉刷新永远看到未读/转圈。用一次批量 MGET 的根 key
        # 值覆盖 SQLite 值（与 inbox SSE 快照 _both_snapshots 同源同判定）。根 key 缺失则保留 SQLite 兜底。
        # 分页时只读当页那几条（否则一页 20 条也要把该用户全部对话的根 blob 拉一遍）。
        #
        # 全量时**必须**挨条读，不能拿 SQLite 的值当筛子只回查「SQLite 说真」的那几条：
        # 两个存储在这两个字段上是**双向**发散的，谁都不是谁的超集。实测（2026-08-17）：
        #   - SQLite 残留 True、根 key 已清：mark_read 的手术式清除只写根 key
        #     （GET /api/conversations/{id} 里 root.pop + raw set，刻意不走 save_merged
        #     以免为一个 flag 全量重写大会话）→ steven 927 条里 63 条；
        #   - 根 key 说 True、SQLite 压根没这个 key：hyf 5 条 / golden_harness_test 1434 条，
        #     那些行的 meta_json 连 title/model/message_count 都不全，是 dual-write 之前
        #     留下的老行。
        # 按 SQLite 选候选会把第二类的未读徽章直接吃掉，所以这里老老实实全量 MGET；
        # 省钱靠 only_fields 的字节探针（99% 的 blob 免于 json.loads），不靠少读。
        try:
            _root_pairs = _inbox_snapshot_conv_pairs(
                user_id,
                only_conv_ids=_page_ids if limit is not None or requested_ids is not None else None,
                # 下面的覆盖循环只读这两个字段，声明出来让 99% 的 blob 免于 json.loads
                only_fields=_INBOX_FLAG_FIELDS,
            )
        except Exception:
            _root_pairs = []
        _root_by_cid = {cid: cd for cid, cd in _root_pairs if isinstance(cd, dict)}  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
        for _c in conversations:
            _fallback_rid = _c.pop("_sqlite_active_run_id", None)
            _rd = _root_by_cid.get(_c["id"])
            if _rd is None:
                _c["chat_v2_running"] = _chat_v2_run_is_live(_fallback_rid)
                continue
            _c["chat_v2_running"] = _chat_v2_run_is_live(_rd.get("active_chat_v2_run_id"))
            _c["chat_v2_unread"] = bool(_rd.get("chat_v2_unread"))

        # has_running_tasks：会话是否有运行中的后台任务（单次 SMEMBERS pipeline，避免每会话一次 RTT）。
        # 与 chat_v2_running 正交——后者是 agent 在跑，本字段是「agent 未跑但后台任务在跑」。
        try:
            _run_task_map = running_bg_task_ids_by_conversation(
                redis_client_user, user_id, _page_ids
            )
        except Exception:
            _run_task_map = {}
        _cloud_task_map = _cloud_background_projection(user_id)
        for _c in conversations:
            _c["has_running_tasks"] = _c["id"] in _run_task_map or _c["id"] in _cloud_task_map

        if limit is None:
            payload: Any = conversations  # 旧契约：裸数组、全量
        else:
            payload = {
                "conversations": conversations,
                "limit": int(limit),
                "offset": offset,
                "has_more": has_more,
                "total": total if total is not None else (offset + len(conversations)),
            }
        # 不走 FastAPI 默认序列化：jsonable_encoder 递归遍历 + 再 json.dumps 一遍，全量
        # 900 条实测 60~120ms + 40ms，且都发生在事件循环上（同 GET /conversations/{cid}
        # 的处理，见那边注释）。payload 本就是纯 JSON 标量/dict/list，直接在**本线程池**
        # 里 dumps 完带走，连回 loop 再序列化那一跳都省了。
        return _json_dumps_bytes(payload)

    # SQLite scan + ISO 转换 + 字段拼装 + 序列化 跑线程池
    return Response(
        content=await asyncio.to_thread(_sync_load), media_type="application/json"
    )


_INBOX_CLOUD_RECONCILE_SECONDS = 25.0


@app.get("/api/conversations/inbox/stream")
async def conversations_inbox_stream(user_id: str = Depends(get_current_user_id)):
    """侧栏对话列表用 SSE：推送 chat_v2 会话级 running 状态，连接先发 inbox_snapshot。需 Authorization: Bearer。

    使用 GET + 标准 SSE，前端可用 fetch + ReadableStream 携带 Bearer（EventSource 无法自定义头）。
    未连接本条流的客户端仍可仅用 GET /api/conversations 的 chat_v2_running 字段（轮询/事件刷新）。"""
    async def event_stream():
        # 同步 Redis 快照走线程池，避免在事件循环上对该用户全部对话做批量读时阻塞 loop
        # （否则对话多的用户每开一个标签页/SSE 重连都会把整个 worker 卡住，表现为 nginx
        # connect() failed 111 + 进程满核）。与 _redis_get_conversation_json_for_api 同款处理。
        # 一次 MGET 同时算出 running / unread 两份，避免重复取数。
        def _both_snapshots() -> Tuple[Optional[Dict[str, bool]], Dict[str, bool], Optional[Dict[str, List[str]]]]:
            run_out: Dict[str, bool] = {}
            unread_out: Dict[str, bool] = {}
            # 同样只读这两个字段：SSE 每次连接/重连都要跑这段，全量 parse 是纯浪费
            try:
                pairs = _inbox_snapshot_conv_pairs(
                    user_id, only_fields=_INBOX_FLAG_FIELDS, raise_on_error=True,
                )
            except Exception:
                return None, unread_out, None
            for conv_id, conv_data in pairs:
                # 活性判定（非「指针非空」）：陈旧 run_id 不再让侧栏永久转圈。
                if _chat_v2_run_is_live(conv_data.get("active_chat_v2_run_id")):
                    run_out[conv_id] = True
                if conv_data.get("chat_v2_unread"):
                    unread_out[conv_id] = True
            # 后台任务运行集：cid -> [task_id,...]（单次 SMEMBERS pipeline）。查询失败返回 None
            # （而非 {}），避免客户端将未知状态误判为“已确认无后台任务”。
            tasks_out = running_bg_task_ids_by_conversation_checked(
                redis_client_user, user_id, [cid for cid, _ in pairs]
            )
            return run_out, unread_out, tasks_out

        def _safe_cloud_projection() -> Optional[Dict[str, Dict[str, Any]]]:
            try:
                return _cloud_background_projection(user_id, raise_on_error=True)
            except Exception:
                return None

        q = await _inbox_sse_register(user_id)
        try:
            snap_run, snap_unread, snap_tasks = await asyncio.to_thread(_both_snapshots)
            base_incomplete = snap_run is None or snap_tasks is None
            cloud_revision = str(time.time_ns())
            cloud_tasks = await asyncio.to_thread(_safe_cloud_projection)
            yield f"data: {json.dumps({'type': 'inbox_snapshot', 'running': snap_run, 'unread': snap_unread, 'tasks': snap_tasks, 'cloud_tasks': cloud_tasks, 'cloud_revision': cloud_revision, 'reply_update_events': True}, ensure_ascii=False)}\n\n"
            pins = await asyncio.to_thread(read_pins, redis_client_user, user_id)
            yield f"data: {json.dumps({'type': 'conversation_pins', **pins})}\n\n"
            reconcile_at = time.monotonic() + _INBOX_CLOUD_RECONCILE_SECONDS
            while True:
                # A live SSE socket does not prove every completion broadcast
                # arrived. Reconcile read-only from queue/run facts, even while
                # unrelated events keep the connection busy. Never reap tasks.
                if time.monotonic() >= reconcile_at:
                    revision = str(time.time_ns())
                    cloud_tasks = await asyncio.to_thread(_safe_cloud_projection)
                    if base_incomplete:
                        snap_run, snap_unread, snap_tasks = await asyncio.to_thread(_both_snapshots)
                        base_incomplete = snap_run is None or snap_tasks is None
                        yield f"data: {json.dumps({'type': 'inbox_snapshot', 'running': snap_run, 'unread': snap_unread, 'tasks': snap_tasks, 'cloud_tasks': cloud_tasks, 'cloud_revision': revision, 'reply_update_events': True}, ensure_ascii=False)}\n\n"
                    else:
                        yield f"data: {json.dumps({'type': 'cloud_background', 'cloud_tasks': cloud_tasks, 'cloud_revision': revision}, ensure_ascii=False)}\n\n"
                    reconcile_at = time.monotonic() + _INBOX_CLOUD_RECONCILE_SECONDS
                try:
                    line = await asyncio.wait_for(q.get(), timeout=max(0.001, reconcile_at - time.monotonic()))
                    yield line
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            await _inbox_sse_unregister(user_id, q)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "Content-Type": "text/event-stream",
            "Transfer-Encoding": "chunked",
        },
    )


def _redis_get_conversation_json_for_api(
    r: "SyncRedisLike",
    key: str,
    *,
    msg_start: Optional[int] = None,
    msg_end: Optional[int] = None,
    msg_tail_limit: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """在默认线程池执行，避免同步 Redis/SQLite 阻塞 asyncio 事件循环。

    现走 HybridStore：cache-aside conv meta + SQLite messages + SQLite compactions。
    返回 shape 与 legacy store.load_merged_conversation 兼容（flat meta + ISO 时间戳）。
    `r` 参数保留是为了签名向后兼容；hybrid_store 内部用 redis_clients.redis_client_user。

    ``msg_start``/``msg_end``/``msg_tail_limit``：分页下推透传给
    ``hybrid_store.load_merged_conversation``——不传时整段拉取解密（旧行为）；
    传了则只拉那一段、只解密那一段，见该函数文档。"""
    parsed = parse_conversation_key(key)
    if not parsed:
        return None
    uid, cid = parsed
    return hybrid_store.load_merged_conversation(
        r, uid, cid, msg_start=msg_start, msg_end=msg_end, msg_tail_limit=msg_tail_limit
    )


def _redis_set_conversation_json_for_api(r: "SyncRedisLike", key: str, conversation: Dict[str, Any]) -> None:
    save_merged_conversation(r, key, conversation)


# GET 会话 messages 分页：省略 messages_limit 时保持全量（旧客户端）；仍从 Redis 读整段 JSON，主要减少下行与浏览器解析。
FLOPS_API_MESSAGES_MAX_LIMIT = 500


def _flops_messages_window_meta(
    out: Dict[str, Any], messages_limit: Optional[int], conv_id: str
) -> None:
    """分页下推版：``out['messages']`` 已经是 ``hybrid_store.load_merged_conversation``
    按 ``msg_tail_limit=messages_limit`` 从 SQL 层直接拉回来、且只解密了这一段的结果——
    这里**不再重新切片**，只补 ``messages_window`` 元信息。

    ``total`` 优先信 ``out['message_count']``（会话行上维护的计数，逐条写入时同步更新，
    实测跟真实行数一致）；拿不到才退化用返回条数顶替（此时等价于"没有更早的了"）。

    ``user_count_before`` 用 ``hybrid_store.count_user_turns_before``——纯 SQL 明文列
    计数，口径与旧版 in-memory 的 ``_is_standalone_user_turn`` 逐字一致（role=='user' 且
    非 isMeta 且 arrival!='injection'），regenerate 靠这个数把"窗口内第几个 user"换算成
    全局序号，算错会让安全闸误判。"""
    raw = cast(List[Any], out.get("messages"))
    if not isinstance(raw, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：会话字段未必是 list
        out["messages"] = []
        out["messages_window"] = {
            "total": 0, "returned_start": 0, "returned_end": -1,
            "has_older": False, "user_count_before": 0,
        }
        return
    n_returned = len(raw)
    _total_field = out.get("message_count")
    total = _total_field if isinstance(_total_field, int) and _total_field >= n_returned else n_returned
    if messages_limit is None or messages_limit <= 0 or n_returned >= total:
        out["messages_window"] = {
            "total": total, "returned_start": 0, "returned_end": total - 1 if total else -1,
            "has_older": False, "user_count_before": 0,
        }
        return
    start = total - n_returned
    out["messages_window"] = {
        "total": total,
        "returned_start": start,
        "returned_end": total - 1,
        "has_older": start > 0,
        "user_count_before": hybrid_store.count_user_turns_before(conv_id, start) if start > 0 else 0,
    }






def _merge_conv_meta_from_redis_meta_key(conversation: Dict[str, Any], r: "SyncRedisLike", key: str) -> None:
    """把 Redis 根 key 上的会话级字段并入 conversation（根 key 仅存元数据）。供保存前与工具并行写 meta 对齐。"""
    try:
        raw = r.get(key)
        if raw is None:
            return
        s = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        meta = json.loads(s)
    except Exception:
        return
    if not isinstance(meta, dict):
        return
    for field in ("created_at", "updated_at", "active_chat_v2_run_started_at"):
        stamp = cast(Dict[str, Any], meta).get(field)
        if stamp not in (None, ""):
            parse_instant(stamp, naive_time_zone=None)
    # 授权的唯一写者是 SQLite 事务；根 key 可能被旧 run 快照覆盖，不能用它扩大 scope。
    _parts = key.split(":", 2)
    if len(_parts) == 3:
        _grants = _conversation_grants.sqlite_grant_fields(_parts[1], _parts[2])
        for field in _conversation_grants.GRANT_FIELDS:
            if field in _grants:
                conversation[field] = _grants[field]
            else:
                conversation.pop(field, None)
    # 下面这几个 run-scoped 字段的权威源**只有**根 key（chat_v2 worker / cleanup / mark_read 手术式
    # 直写），必须与根 key 精确镜像——包括"不存在"。仅 copy-if-present 不够：conversation 常从
    # hybrid/SQLite 载入，而 SQLite meta_json 会残留上一轮结束时的陈旧 chat_v2_unread=True（见
    # 15970 注释里同源的"SQLite 旧 True 永久残留"）。run 期间根 key 已被 21460 pop 掉 unread，但若这里
    # 不把 conversation 上的陈旧 unread 一并删掉，紧随其后的 save_merged 会用 conversation 全量 SET 回写
    # 根 key，把 chat_v2_unread=True 与刚写入的 active_chat_v2_run_id 一起复活 → inbox 快照把 running
    # 对话误标 unread（本 bug 根因）。active_chat_v2_run_id 反向亦然（run 结束后 conversation 不该再留）。
    _root_mirror = (
        "chat_v2_unread",
        "active_chat_v2_run_id",
        "active_chat_v2_run_started_at",
        "pending_user_interaction",
    )
    for mk in (
        "opened_tool_packages",
        "session_default_device_id",
        "session_default_executor_id",
        "active_executor_id",
        "active_device_id",
        "bound_device_id",
        "bound_agent_id",
        "agent_binding_revision",
        "flowdoc_auth_header",
        "chat_v2_unread",
        "active_chat_v2_run_id",
        "active_chat_v2_run_started_at",
        "pending_user_interaction",
        "skill_catalog",
        "skill_tool_package_overlay",
        "active_skill_meta",
        "active_skill_prompt",
        "flowtask_project_id",
        "model",
        # CoWriter/CoPlanner/Cocoder 布局：两个写者（HTTP 端点 POST /cowriter_layout、run 内
        # agent 工具 apply_cowriter_layout_after_*）都在改动当下直接 patch 根 key，根 key 恒为
        # 最新 —— 无条件并回来即可。不并的话，run 里带着入场快照的 session.meta 一做全量 SET，
        # 就把用户本轮改的 tab/分栏整块擦回入场态（run 结束的后台 hydrate 再把它强推回 UI =
        # 「布局白改了」的直接根因）。
        "cowriter_layout",
        "cowriter_layout_seq",
        # S9：加密 flops 子对话的密钥镜像存父对话 meta 的加密字段（subagent_children_ciphertext），
        # 由 spawn 时 _store_child_kconv_in_spawner 手术式直写父根 key。父对话自己的 run 在 save 前
        # 若不把它并回内存 meta，随后的全量 SET 会把它擦掉 → 父 agent / 客户端都读不到子对话密钥
        # （档 A 免授权读失效、客户端解父时预缓存子 key 失效）。与 title/cowriter_layout 同款并回。
        "subagent_children_ciphertext",
        "subagent_children",
    ):
        if mk in meta:
            conversation[mk] = meta[mk]
        elif mk in _root_mirror:
            # 根 key 无此字段 → 权威判定为"未设置"，删掉 conversation 上可能残留的陈旧值，
            # 避免随后 save_merged 全量 SET 时把它复活回根 key。
            conversation.pop(mk, None)


def _protected_message_history_view(user_id: str, conversation_id: str, rows: List[Any]) -> List[Any]:
    from agent.conversation_system.agent_run_crypto import authorized_receipt, message_scope, public_metadata
    from agent.conversation_system.message_crypto import ENCRYPTED_FIELDS
    from agent.conversation_system.protected_reply import RunAuthorization, binding

    receipt_ids: List[str] = []
    for row in rows:
        mid = cast(Dict[str, Any], row).get("_msg_id") if isinstance(row, dict) else None
        if isinstance(mid, str) and mid.startswith("task-event-xwait:"):
            receipt_ids.append(mid.removeprefix("task-event-"))
    from agent.conversation_system.data import completions

    failures = completions.protected_receipt_failures(user_id, conversation_id, receipt_ids)
    legacy_results = completions.protected_receipt_legacy_results(user_id, conversation_id, receipt_ids)

    authorization = None
    checked_binding = False
    receipt_permissions: Dict[str, bool] = {}
    output: List[Any] = []
    for row in rows:
        msg = cast(Dict[str, Any], row) if isinstance(row, dict) else None
        marker = message_scope(msg) if msg is not None else None
        if msg is None or marker is None:
            event = msg.get("task_event") if msg is not None else None
            receipt_id = str(msg.get("_msg_id") or "").removeprefix("task-event-") if msg is not None else ""
            if msg is not None and isinstance(event, dict) and (receipt_id in failures or receipt_id in legacy_results):
                patched_event: Dict[str, Any] = dict(cast(Dict[str, Any], event))
                if receipt_id in failures:
                    patched_event["protected_run_status"] = failures[receipt_id]
                if receipt_id in legacy_results and receipt_id not in failures:
                    patched_event["protected_result_ciphertext"] = legacy_results[receipt_id]
                row = {**msg, "task_event": patched_event}
            output.append(row)
            continue
        if not checked_binding:
            checked_binding = True
            revision = binding(redis_client_user, user_id, conversation_id)
            if revision is not None:
                authorization = RunAuthorization(user_id, conversation_id, revision)
        allowed = authorization is not None and authorization.binding_revision == (
            marker.get("agent_id"), marker.get("binding_revision"), marker.get("agent_key_revision"),
        )
        receipt = marker.get("receipt_event_id")
        if allowed and isinstance(receipt, str) and authorization is not None:
            if receipt not in receipt_permissions:
                receipt_permissions[receipt] = authorized_receipt(authorization, receipt)
            allowed = receipt_permissions[receipt]
        if allowed:
            output.append(msg)
        else:
            locked = dict(msg)
            for plain, cipher in ENCRYPTED_FIELDS:
                locked.pop(plain, None)
                locked.pop(cipher, None)
            safe = public_metadata(cast(Dict[str, Any], msg.get("metadata") or {}))
            locked["metadata"] = {"protected_agent_run": marker,
                                  "background_event_anchor": safe.get("background_event_anchor")}
            output.append(locked)
    return output


@app.get("/api/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: str,
    user_id: str = Depends(get_current_user_id),
    messages_limit: Optional[int] = Query(
        default=None,
        ge=1,
        le=FLOPS_API_MESSAGES_MAX_LIMIT,
        description="仅返回末尾最多 N 条原始 messages；省略则全量（兼容旧客户端）",
    ),
    mark_read: bool = Query(
        default=True,
        description="是否把本次加载视为'打开会话'：清 chat_v2_unread 并广播 unread=False。"
        "默认 True 保持旧语义；非前台聚焦的加载（如 Desktop 后台 tab 挂载 / done 回调刷新）"
        "应传 false，避免误清未读把别端刚点亮的绿点瞬间灭掉。",
    ),
):
    """获取单个对话的完整信息"""
    # ── 临时硬计时埋点（拆 GET /conversations/{cid} 各阶段；用完即删，勿 commit）──
    _g0 = time.monotonic()
    key = f"conversation:{user_id}:{conversation_id}"
    conversation = await asyncio.to_thread(
        _redis_get_conversation_json_for_api, redis_client_user, key,  # pyright: ignore[reportArgumentType] —— 请求处理期 redis_client_user 必已注入（startup 接线）
        msg_tail_limit=messages_limit,
    )
    _g_load = time.monotonic()
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    # hybrid_store.load_merged_conversation 读 conv:{cid} 缓存 / SQLite，**不含**只手术式写进
    # legacy 根 key conversation:{uid}:{cid} 的会话级字段（如 active_chat_v2_run_id —— run 启动时
    # 走 raw set 落根 key、刻意不经 save_merged_conversation 以避全量重写税）。/meta 与其它 10+ 读路径
    # 都靠 _merge_conv_meta_from_redis_meta_key 把根 key meta 并回来，唯独本全量 GET 漏了——导致
    # active_chat_v2_run_id 读不到，跨设备 follow 改走全量 refetch 后接收端拿不到 run_id、restore
    # effect 不订阅实时流（用户消息能显示但 agent 流卡死的直接根因）。补上同款并入，再做 unread/sanitize。
    await asyncio.to_thread(
        _merge_conv_meta_from_redis_meta_key, conversation, redis_client_user, key,  # pyright: ignore[reportArgumentType] —— 同上
    )

    # sanitize 会就地删掉 active_chat_v2_run_id；广播前先抓住它，否则 conversation_run 事件丢 run_id。
    _sanitize_run_id = str(conversation.get("active_chat_v2_run_id") or "").strip() or None
    dirty = False
    # mark_read=False：本次加载不是"用户打开会话"（Desktop 后台 tab 挂载 / done 回调刷内容），
    # 不清未读、不广播 unread=False —— 否则会把别端 run 结束刚点亮的绿点瞬间清掉（全用户 SSE 广播）。
    if mark_read and "chat_v2_unread" in conversation:
        conversation.pop("chat_v2_unread", None)
        dirty = True
        await _inbox_sse_notify_conversation_unread(user_id, conversation_id, False)
    stale_run_cleared = await _chat_v2_sanitize_conversation_payload(conversation, user_id, conversation_id)
    if stale_run_cleared:
        await _inbox_sse_notify_conversation_run(user_id, conversation_id, False, run_id=_sanitize_run_id)
        dirty = True
    if dirty:
        # meta-only write: 只 persist root meta 字段变更（unread flag / stale run id），
        # 不重写消息列表 —— 避免全量落库 ~数千条消息只为清一个布尔 flag。
        def _clear_root_flags_sync() -> bool:
            raw_root = redis_client_user.get(key)  # pyright: ignore[reportOptionalMemberAccess]
            root_obj = json.loads(raw_root) if raw_root else None
            if not isinstance(root_obj, dict):
                return False
            root_d = cast(Dict[str, Any], root_obj)
            if mark_read:
                root_d.pop("chat_v2_unread", None)
                if stale_run_cleared:
                    root_d.pop("active_chat_v2_run_id", None)
                    root_d.pop("active_chat_v2_run_started_at", None)
                redis_client_user.set(key, json.dumps(root_d, ensure_ascii=False))  # pyright: ignore[reportOptionalMemberAccess]
            return True

        try:
            root_ok = await asyncio.to_thread(_clear_root_flags_sync)
            if not root_ok:
                await asyncio.to_thread(
                    _redis_set_conversation_json_for_api, redis_client_user, key, conversation  # pyright: ignore[reportArgumentType]
                )
        except Exception:
            await asyncio.to_thread(
                _redis_set_conversation_json_for_api, redis_client_user, key, conversation  # pyright: ignore[reportArgumentType]
            )
    _g_sanitize = time.monotonic()
    ba = str(conversation.get("bound_agent_id") or "").strip()
    if ba and is_valid_bound_agent_id(ba):
        conversation["agent_profile"] = await asyncio.to_thread(get_agent_profile, redis_client_user, user_id, ba)
    else:
        conversation["agent_profile"] = {"agent_id": "", "display_name": "", "call_name": ""}
    _g_agentprof = time.monotonic()
    out = dict(conversation)
    protected_rows = out.get("messages")
    if isinstance(protected_rows, list):
        out["messages"] = await asyncio.to_thread(
            _protected_message_history_view, user_id, conversation_id, cast(List[Any], protected_rows),
        )
    # has_running_tasks：本会话是否有运行中的后台任务（单次 SCARD + 云端等待投影）。
    # 查询异常或 Redis 不可用时返回 None（未知），禁止降级为 False 以免客户端误判空闲并替换回复建议。
    try:
        def _projected_running_tasks_state() -> Optional[bool]:
            bg_state = running_bg_tasks_state(redis_client_user, user_id, conversation_id)
            if bg_state is True:
                return True
            try:
                cloud = _cloud_background_projection(
                    user_id, first_match_for=conversation_id, raise_on_error=True,
                )
            except Exception:
                return None
            if cloud:
                return True
            return False if bg_state is False else None

        out["has_running_tasks"] = await asyncio.to_thread(_projected_running_tasks_state)
    except Exception:
        out["has_running_tasks"] = None
    try:
        def _pending_wake_needs_key() -> bool:
            if out.get("active_chat_v2_run_id"):
                return False
            is_protected_conv = bool(out.get("encrypted")) or bool(
                cast(Dict[str, Any], out.get("agent_profile") or {}).get("encrypted")
            )
            if not is_protected_conv:
                return False
            if SUSPEND_RESUME_USER_INPUT and _get_live_pending_user_interaction(user_id, conversation_id):
                return False
            return bool(redis_client_user and has_wakeable_pending_task_events(redis_client_user, user_id, conversation_id))

        if await asyncio.to_thread(_pending_wake_needs_key):
            out["pending_wake_needs_key"] = True
    except Exception:
        pass
    # 执行端友好名（mentioned_devices[].device_name + executor_device_names）：只补 out，
    # 上面的 dirty 回写已经做完，派生字段不会跟着落库。一次 MGET，走线程池不钉事件循环。
    await asyncio.to_thread(_augment_conversation_executor_names, out, user_id)
    # 上下文环一律回 run 落库的**纯数字投影快照**（context_projection_snapshot：run 内在真明文上
    # 算完、随 run 末尾保存落库，只含 token/char 数字、无正文），不分加密与否——GET 没有钥匙，
    # 加密对话本就只能这样；明文对话以前在这里重算一遍（含另拼整套 system 估长），2026-09-07 统一
    # 为读快照：system 的唯一定义在 Runner，GET 不再有第二份拼法。标 source=snapshot + as_of
    # 供客户端展示「截至…」；从未跑过 run / 快照未落地 → plaintext_available False，客户端用
    # SSE 缓存（lastGoodProjectionRef）兜底。
    _cur_model = await asyncio.to_thread(
        _read_only_conversation_model_for_display, user_id, conversation,
    )
    _proj_snap = cast(Optional[Dict[str, Any]], conversation.get("context_projection_snapshot"))
    if isinstance(_proj_snap, dict) and (
        _proj_snap.get("total_projection_tokens") is not None
        or _proj_snap.get("verbatim_tail_l1_chars") is not None
    ):
        _proj_out = {k: v for k, v in _proj_snap.items() if k != "as_of"}
        _proj_out["plaintext_available"] = False
        _proj_out["source"] = "snapshot"
        _proj_out["as_of"] = _proj_snap.get("as_of")
        # 快照的**窗口派生**字段（model_max_input_tokens / verbatim_*_tokens）可能因节点重报
        # OLLAMA_CONTEXT_LENGTH、换模型、改人工表而过期——这些量只依赖模型窗口、与正文无关，
        # 按**当前**窗口就地覆盖，让配置变更即时反映到环，无需等新 run。正文派生量保留快照原值。
        try:
            _cur_window = model_max_input_tokens_for(_cur_model) if _cur_model else 0
            if _cur_window and _proj_snap.get("model_max_input_tokens") != _cur_window:
                _proj_out["model_max_input_tokens"] = _cur_window
                _proj_out["verbatim_max_tokens"] = verbatim_max_tokens_limit(_cur_model)
                _proj_out["verbatim_hard_max_tokens"] = verbatim_hard_max_tokens(_cur_model)
                _proj_out["verbatim_min_tail_tokens"] = verbatim_min_tail_tokens(_cur_model)
                _proj_out["window_refreshed"] = True  # 窗口派生值已按当前窗口重算（正文量仍为快照）
        except Exception:
            pass  # 重算失败：回退为快照原值，不影响其余字段返回
        out["context_projection_l1"] = _proj_out
    else:
        out["context_projection_l1"] = {"plaintext_available": False}
    from agent.conversation_system.context_usage import context_usage_for_api
    out["context_usage"] = await asyncio.to_thread(
        context_usage_for_api, conversation, user_id=user_id, conversation_id=conversation_id,
        selected_model_id=_cur_model,
    )
    out.pop("context_usage_snapshot", None)  # private hashes/anchor stay in the numeric store
    _g_proj_done = time.monotonic()
    def _project_detail_tail() -> None:
        _flops_messages_window_meta(out, messages_limit, conversation_id)
        # Restore pending confirmation cards from state that is independent of message history.
        _project_pending_interaction(out, user_id, conversation_id)

    await asyncio.to_thread(_project_detail_tail)
    _g_end = time.monotonic()
    _gettime_probe_logger.info(
        "[GETTIME] cid=%s n_msg=%d | load=%.3f sanitize=%.3f agentprof=%.3f proj=%.3f tail=%.3f | TOTAL=%.3f",
        conversation_id,
        len(cast(List[Any], out.get("messages")) or []) if isinstance(out.get("messages"), list) else -1,
        _g_load - _g0,
        _g_sanitize - _g_load,
        _g_agentprof - _g_sanitize,
        _g_proj_done - _g_agentprof,
        _g_end - _g_proj_done,
        _g_end - _g0,
    )
    # 大会话响应（MB 级）不走 FastAPI 默认序列化：jsonable_encoder 递归 + json.dumps
    # 都在事件循环上跑，~1s 级钉住整个 loop —— 正在流式的对话 token 被攒住成"末 token
    # 迟到"（LOOPLAG 探针实锤，2026-07-23）。payload 本就是纯 JSON dict，直接线程里
    # dumps（separators 与 FastAPI JSONResponse 对齐，字节兼容）。
    _content = await asyncio.to_thread(
        json.dumps, out, ensure_ascii=False, separators=(",", ":")
    )
    return Response(content=_content, media_type="application/json")


@app.get("/api/chat/v2/reply-recommendations")
async def get_reply_recommendations(
    conversation_id: str,
    include_status: bool = False,
    user_id: str = Depends(get_current_user_id),
) -> JSONResponse:
    from agent.conversation_system import reply_recommendations

    reader = reply_recommendations.get_status_result if include_status else reply_recommendations.get_result
    result = await asyncio.to_thread(
        reader, redis_client_user, user_id, conversation_id,
    )
    return JSONResponse(content=result, headers={"Cache-Control": "no-store"})


@app.get("/api/conversations/{conversation_id}/reply-recommendation-history")
async def get_reply_recommendation_history(
    conversation_id: str,
    run_id: str | None = Query(None, min_length=1, max_length=256),
    after: str = Query("", max_length=256),
    include_options: bool = False,
    user_id: str = Depends(get_current_user_id),
) -> JSONResponse:
    from agent.conversation_system import reply_recommendations

    history = await asyncio.to_thread(
        reply_recommendations.read_history, redis_client_user, user_id, conversation_id,
        run_id, after, include_options=include_options,
    )
    return JSONResponse(content=history, headers={"Cache-Control": "no-store"})


@app.get("/api/conversations/{conversation_id}/protected-replies")
async def get_protected_replies(
    conversation_id: str, user_id: str = Depends(get_current_user_id),
) -> JSONResponse:
    from agent.conversation_system import protected_reply

    def read() -> list[dict[str, Any]]:
        return protected_reply.store().history_for(
            user_id, conversation_id,
            lambda scope: protected_reply.authorized(redis_client_user, scope, tail=False),
        )

    return JSONResponse(content=await asyncio.to_thread(read), headers={"Cache-Control": "no-store"})


@app.post("/api/conversations/{conversation_id}/protected-replies")
async def submit_protected_reply(
    conversation_id: str, body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
) -> JSONResponse:
    from agent.conversation_system import protected_reply, reply_recommendations

    scope = protected_reply.parse_scope(body.get("scope"), user_id, conversation_id)
    if scope is None or set(body) != {"scope", "options_id", "turn_id", "ciphertext", "key_wire"}:
        raise HTTPException(400, "Invalid protected reply")
    options_id, turn_id, ciphertext, wire = (body[name] for name in ("options_id", "turn_id", "ciphertext", "key_wire"))
    if not all(isinstance(value, str) and value for value in (options_id, turn_id, ciphertext, wire)):
        raise HTTPException(400, "Invalid protected reply")
    if options_id != scope.source_run_id or len(turn_id) > 80 or len(wire) > 4096 or len(ciphertext) > 24000:
        raise HTTPException(400, "Invalid protected reply")
    try:
        key = decrypt_with_transport_priv(TRANSPORT_KEY, base64.b64decode(wire, validate=True))
    except Exception:
        raise HTTPException(403, "Protected reply unavailable") from None
    outcome: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    run: _ChatV2Run | None = None
    state = "busy"
    async with _chat_start_gate(user_id, conversation_id):
        ordinary = (scope.source_run_id, scope.source_message_id, scope.source_message_version, False)
        if await runtime.active_run_async(conversation_id, owner_id=user_id):
            state = "busy"
        elif len(key) != 32 or await asyncio.to_thread(
            reply_recommendations._current, redis_client_user, user_id, conversation_id,  # pyright: ignore[reportPrivateUsage] — same gate as publishing
        ) != ordinary or not await asyncio.to_thread(
            protected_reply.authorized, redis_client_user, scope,
        ) or not await asyncio.to_thread(
            protected_reply.offer_published, scope, options_id,
        ):
            state = "revoked"
        else:
            session = await runtime.load_session(conversation_id, owner_id=user_id, create_if_missing=False)
            if session is None:
                state = "revoked"
            else:
                model = get_conversation_model(user_id, session.meta)
                storage = await asyncio.to_thread(protected_reply.store)

                def permitted() -> bool:
                    return (
                        run is not None and not run.stop_requested
                        and protected_reply.authorized(redis_client_user, scope)
                        and protected_reply.offer_published(scope, options_id)
                        and not _get_live_pending_user_interaction(user_id, conversation_id)
                        and not send_queue_count(user_id, conversation_id)
                    )

                async def execute() -> None:
                    result = "failed"
                    try:
                        result = await storage.submit(
                            scope, key, options_id, turn_id, ciphertext, lambda _: permitted(),
                            lambda messages, text: protected_reply.respond(runtime.llm, messages, text, model),
                            model=model,
                        )
                    finally:
                        if not outcome.done():
                            outcome.set_result(result)
                        if result == "complete":
                            await _inbox_sse_notify_reply_update(user_id, conversation_id, True)

                run = cast(
                    _ChatV2Run,
                    runtime.start(session, run_id=_protected_wait.REPLY_RUN_PREFIX + uuid.uuid4().hex,
                                  context=_protected_wait.ProtectedConversationRun(execute)),
                )
                run.user_id = user_id
                run.conversation_id = conversation_id
                await run.initialize_store()
    if run is not None:
        try:
            state = await asyncio.wait_for(asyncio.shield(outcome), timeout=12)
        except asyncio.TimeoutError:
            state = "pending"
    return JSONResponse(content={"state": "accepted" if state == "complete" else state, "turn_id": turn_id},
                        headers={"Cache-Control": "no-store"})


@app.get("/api/conversations/{conversation_id}/protected-replies/snapshot")
async def get_protected_reply_snapshot(
    conversation_id: str, include_history: bool = True, user_id: str = Depends(get_current_user_id),
) -> JSONResponse:
    from agent.conversation_system import protected_reply

    def build_response() -> JSONResponse:
        snapshot = protected_reply.read_snapshot(
            redis_client_user, user_id, conversation_id, include_history=include_history,
        )
        return JSONResponse(content=snapshot, headers={"Cache-Control": "no-store"})

    return await asyncio.to_thread(build_response)



@app.get("/api/conversations/{conversation_id}/meta")
async def get_conversation_meta(
    conversation_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """轻量获取单条对话的**会话级 meta**（不含 messages）。

    与 ``GET /api/conversations/{id}`` 的返回结构对齐——同样的顶层字段
    （``encrypted`` / ``k_conv_blob`` / ``bound_agent_id`` / ``agent_profile`` /
    ``cowriter_layout`` / ``title`` / ``context_summaries`` 等 + 挂起态字段），
    **唯独不带 messages 与 messages_window**。

    存在意义：Desktop Core resume / subscribe 加密路径只要 meta（拿
    ``k_conv_blob`` 解 K_conv、拿 ``agent_profile`` 预热 K_agent），却被迫走
    全量 GET——加载 100+ 条 messages 再逐条解密只为读几个 meta 字段，是那
    ~3s 延迟的来源。本端点走 ``hybrid_store.load_conversation_meta``，跳过
    ``get_conv_messages`` 的 SQLite 全表扫描与逐条解密。

    纯读：与全量 GET 不同，**不清 chat_v2_unread、不回写**（meta 探查不等于
    "打开会话"）。仅对返回 payload 内的 ``active_chat_v2_run_id`` 做一次内存态
    sanitize（不落库），让客户端看到准确的进行中状态——避免用 stale messages
    snapshot 回写覆盖 message_order（见 _chat_v2_clear_redis_active_run 注释）。
    鉴权与全量 GET 一致（同 user_id 归属校验，越权 → 404）。
    """
    conversation = await asyncio.to_thread(
        hybrid_store.load_conversation_meta,
        redis_client_user,
        user_id,
        conversation_id,
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    # hybrid_store 读 conv:{cid} 缓存 / SQLite，**不含**只手术式写进 legacy 根 key
    # conversation:{uid}:{cid} 的会话级字段（如 active_chat_v2_run_id —— run 启动时
    # 走 raw set 落根 key、刻意不经 save_merged_conversation 以避全量重写税）。其它 10+
    # 读路径都靠 _merge_conv_meta_from_redis_meta_key 把根 key meta 并回来，唯独本 /meta
    # 端点漏了——导致 active_chat_v2_run_id 永远读不到，跨设备 follow 的接收端拿不到 run_id
    # 而不订阅实时流（Desktop→Web inbox 不工作的直接根因）。补上同款并入，再做 sanitize。
    _meta_root_key = f"conversation:{user_id}:{conversation_id}"
    if redis_client_user is not None:
        await asyncio.to_thread(_merge_conv_meta_from_redis_meta_key, conversation, redis_client_user, _meta_root_key)

    # 仅修正返回 payload 的进行中状态，**不回写**（payload 无 messages，save 会
    # 用空 snapshot 覆盖 message_order）。
    await _chat_v2_sanitize_conversation_payload(conversation, user_id, conversation_id)

    ba = str(conversation.get("bound_agent_id") or "").strip()
    if ba and is_valid_bound_agent_id(ba):
        conversation["agent_profile"] = await asyncio.to_thread(get_agent_profile, redis_client_user, user_id, ba)
    else:
        conversation["agent_profile"] = {"agent_id": "", "display_name": "", "call_name": ""}

    out = dict(conversation)
    # 与全量 GET 对称：执行端友好名（Desktop resume 走本端点拿 meta，徽章兜底同样要名字）
    await asyncio.to_thread(_augment_conversation_executor_names, out, user_id)
    # Meta-only callers still need the same public context-usage contract as the
    # detail GET. Read only the canonical count/tail identity from indexed
    # columns; never trust the snapshot's own boundary and never load message
    # payloads merely to validate it.
    from agent.conversation_system.context_usage import context_usage_for_api
    from agent.conversation_system.data import context_usage_boundary
    _usage_boundary = await asyncio.to_thread(
        context_usage_boundary.load, user_id, conversation_id,
    )
    _usage_view = dict(conversation)
    if _usage_boundary is not None:
        _usage_view["message_count"] = _usage_boundary["message_count"]
        _last_id = _usage_boundary["last_message_id"]
        _usage_view["messages"] = [{"_msg_id": _last_id}] if _last_id else []
    out["context_usage"] = await asyncio.to_thread(
        context_usage_for_api, _usage_view, user_id=user_id, conversation_id=conversation_id,
        selected_model_id=await asyncio.to_thread(
            _read_only_conversation_model_for_display, user_id, conversation),
    )
    out.pop("context_usage_snapshot", None)
    # 挂起/恢复：与全量 GET 对称，附带"待确认"交互态供 resume 重建可点内嵌卡片（四类统一）。
    def render_meta() -> JSONResponse:
        _project_pending_interaction(out, user_id, conversation_id)
        return JSONResponse(content=out)

    return await asyncio.to_thread(render_meta)


@app.get("/api/conversations/{conversation_id}/messages/before")
async def get_conversation_messages_before(
    conversation_id: str,
    before_index: int = Query(
        ...,
        ge=1,
        description="全量 messages 中的**开区间**上界：返回子数组 raw[0:before_index] 的尾部最多 limit 条",
    ),
    limit: int = Query(
        default=200,
        ge=1,
        le=FLOPS_API_MESSAGES_MAX_LIMIT,
        description="本次最多返回的原始消息条数",
    ),
    user_id: str = Depends(get_current_user_id),
):
    """
    拉取更早的原始 messages 片段，与 GET 主接口 messages_window.returned_start 配合做上滚加载。

    分页下推：先拿一次便宜的会话行（cache-aside 单行，含 message_count）算出这次要
    的 [start, n) 区间，再按这个区间去 SQL 层直接取、只解密这一段——不再像旧版那样
    整段拉取解密后在内存里切。
    """
    conv_meta = await asyncio.to_thread(hybrid_store.get_conversation, conversation_id)
    if conv_meta is None or conv_meta.get("user_id") != user_id:
        raise HTTPException(status_code=404, detail="Conversation not found")
    _total_field = conv_meta.get("message_count")
    total = _total_field if isinstance(_total_field, int) and _total_field >= 0 else 0
    n = min(before_index, total)
    start = max(0, n - limit)

    def _load_before_page() -> Tuple[List[Any], int]:
        raw_chunk = hybrid_store.load_conversation_messages_slice(
            conversation_id, conv_meta, msg_start=start, msg_end=n,
        )
        view_chunk = _protected_message_history_view(user_id, conversation_id, raw_chunk)
        ucb = hybrid_store.count_user_turns_before(conversation_id, start) if start > 0 else 0
        return view_chunk, ucb

    page_messages, user_count_before = await asyncio.to_thread(_load_before_page)
    return {
        "messages": page_messages,
        "window": {
            "total": total,
            "returned_start": start,
            "returned_end": n - 1 if n else -1,
            "has_older": start > 0,
            "user_count_before": user_count_before,
        },
    }


@app.get("/api/preview/by-url")
async def get_preview_state_by_url(
    url: str = Query(..., min_length=1, description="附件 URL（任意上下文：chat / doc / 未来 flowdrive）"),
    user_id: str = Depends(get_current_user_id),
):
    """URL 维度的预览状态读取（轻量轮询用）。

    sidecar 写入由 `video_preview` worker 维护；任何上下文只要拿到 URL 就能查。
    - sidecar 命中 → `{"preview": {...}}`
    - 未命中 → `{"preview": {}}`（语义：还没人为这个 URL 起过 preview 任务）

    不强校验 URL 与 user 的归属：sidecar 内容只是"这个 COS 对象浏览器能不能直接放"
    的元数据，不算敏感。校验需要登录态，但拿到的 URL 通常是来自页面里已经能看到的链接。
    """
    preview = await asyncio.to_thread(_read_url_video_preview, redis_client_user, url) or {}
    return {"preview": preview}


@app.post("/api/preview/trigger")
async def trigger_video_preview(
    body: Dict[str, Any] = Body(...),
    user_id: str = Depends(get_current_user_id),
):
    """前端按钮触发：对一个 COS 视频 URL 立即起后台 H.264 镜像任务。

    场景：浏览器在前端报 onError（编码不被支持 / 容器损坏 / 老视频从未走过 worker）→
    用户手动点"立即生成预览镜像"。

    幂等：
    - 已 ready / pending → 直接返回当前 sidecar 状态，不重复入队
    - skipped 且按「通用兼容」(=H.264) 跳过 → 直接返回（两端都能播，确实无需镜像）
    - skipped 但按旧「浏览器友好」跳过（可能是 VP9/AV1，移动端原生播不了）→ 重新入队转 H.264
    - failed / 无 sidecar → 标 pending + enqueue；返回 pending（前端切到占位 + 轮询）

    校验：URL 必须落在支持的 COS 桶 / 顶层目录（CHAT_FILES / DOC_ATTACHMENTS）内，
    避免任意 URL 触发后台下载。
    """
    url = str(body.get("url") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="url is required")
    if not _video_preview_parse_url(url):
        raise HTTPException(
            status_code=400,
            detail="url 不在支持的 COS 路径（CHAT_FILES / DOC_ATTACHMENTS）下；拒绝触发",
        )

    existing = await asyncio.to_thread(_read_url_video_preview, redis_client_user, url)
    if isinstance(existing, dict):
        _st = existing.get("state")
        if _st in ("ready", "pending"):
            return {"preview": existing}
        # 只有按新策略「通用兼容」(=H.264) skip 的才真正无需镜像；旧「浏览器友好」skip
        # 可能是 VP9/AV1 这类移动端原生播不了的编码，落到下面重新入队转 H.264。
        if _st == "skipped" and existing.get("reason") == "codec_already_universally_compatible":
            return {"preview": existing}

    pending_state: Dict[str, Any] = {"state": "pending", "updated_at": datetime.now(timezone.utc).isoformat()}
    filename = str(body.get("filename") or "").strip()
    mime_type = str(body.get("mime_type") or "video/mp4").strip().lower()

    def _mark_pending_and_enqueue() -> Dict[str, Any]:
        _patch_url_video_preview(redis_client_user, url, pending_state)
        _enqueue_video_preview_job(
            "",  # 没有 conv 上下文：只写 URL sidecar
            url,
            filename=filename,
            mime_type=mime_type,
        )
        return pending_state

    state = await asyncio.to_thread(_mark_pending_and_enqueue)
    return {"preview": state}


@app.post("/api/conversations/{conversation_id}/upgrade_to_encrypted")
async def upgrade_conversation_to_encrypted(
    conversation_id: str,
    body: Dict[str, Any] = Body(...),
    user_id: str = Depends(get_current_user_id),
):
    """拒绝无法验证正文等价的客户端整表加密升级。"""
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis 未就绪")
    key = f"conversation:{user_id}:{conversation_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="对话不存在")
    raise HTTPException(
        status_code=409,
        detail="现有对话暂不支持原地升级为加密。请新建加密对话。",
    )


@app.post("/api/conversations/{conversation_id}/cowriter_layout")
async def post_conversation_cowriter_layout(
    conversation_id: str,
    body: Dict[str, Any] = Body(...),
    user_id: str = Depends(get_current_user_id),
):
    """客户端同步 CoWriter 布局（用户打开/关闭文档 tab、退出分栏等）；与工具驱动的在线状态共用 Redis meta。"""
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not available")
    key = f"conversation:{user_id}:{conversation_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="Conversation not found")
    # 业务只读写 cowriter_layout(_seq) 两个 meta 字段 —— 不装载消息
    conv = hybrid_store.load_conversation_meta(redis_client_user, user_id, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    layout_mode = str(body.get("layout_mode") or body.get("layoutMode") or "default").strip().lower()
    # **未知 mode 显式拒绝，不再静默降级成 default。**
    #
    # 旧实现把不认识的值一律当成 "default"，而 default 分支是破坏性的（弹掉当前活跃 mode 的整个
    # 子桶）。于是"客户端加了新 mode 但服务端白名单忘了同步"这种纯疏忽，表现为**无声删用户数据**：
    # cobrowser 上线后每点一次浏览器，就把用户正开着的 cowriter/coplanner/cocoder 保存态删掉，
    # 刷新即退成纯净对话。宁可 400 让调用方立刻炸出来，也不要安静地毁数据。
    #
    # 兼容性：合法集合 = LAYOUT_MODES + "default"，已覆盖现网所有客户端会发的值
    # （Desktop 发 cowriter/coplanner/cocoder/cobrowser/default，FlopsWeb 无 cobrowser），
    # 因此这个 400 只会在真正的新增/笔误上触发 —— 那正是我们要它响的时候。
    if layout_mode not in ("default",) + LAYOUT_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"unknown layout_mode: {layout_mode!r}（合法值：default / {' / '.join(LAYOUT_MODES)}）",
        )
    seq = int(conv.get("cowriter_layout_seq") or 0) + 1
    conv["cowriter_layout_seq"] = seq
    # per-mode 分桶：各 mode 的布局互不覆盖。旧单槽格式经 bucketize 迁移后再改。
    bucket = bucketize_cowriter_layout(conv.get("cowriter_layout"))
    if body.get("mode_only") and layout_mode in LAYOUT_MODES:
        if layout_mode in BUCKETLESS_MODES:
            # cobrowser 这类无「打开项」的 mode：标签由主进程按 conversationId 分组，前端不维护
            # 打开项列表，因此 mode_only 就是它的**打开动作**，要现建最小占位桶。
            # 若沿用下面「目标桶已有内容才切」的规则，空桶会被拒 → 永远打不开。
            bucket[layout_mode] = {"open": True}
            bucket["active_mode"] = layout_mode
        elif isinstance(bucket.get(layout_mode), dict) and bucket.get(layout_mode):
            # 只切 active_mode（胶囊切换），不带 doc_ids/project_ids，不能当成「清空该 mode 桶」。
            # 目标桶已有内容才切过去；否则保持原样（不误删、不误建空桶）。
            bucket["active_mode"] = layout_mode
        conv["cowriter_layout"] = bucket
        conv["updated_at"] = datetime.now(timezone.utc).isoformat()
        patch_conversation_root_meta(
            redis_client_user, key,
            {
                "cowriter_layout": conv["cowriter_layout"],
                "cowriter_layout_seq": seq,
                "updated_at": conv["updated_at"],
            },
        )
        await _inbox_sse_notify_cowriter_layout(user_id, conversation_id, conv.get("cowriter_layout"), seq)
        return {"ok": True, "cowriter_layout_seq": seq, "cowriter_layout": conv.get("cowriter_layout")}
    if layout_mode == "default":
        # 退出布局：只清「当前活跃 mode」的子桶（不动其它 mode 的保存态），active 归 default。
        prev_active = str(bucket.get("active_mode") or "").strip().lower()
        if prev_active in LAYOUT_MODES:
            bucket.pop(prev_active, None)
        _remaining = [k for k in LAYOUT_MODES if isinstance(bucket.get(k), dict) and bucket.get(k)]
        bucket["active_mode"] = _remaining[0] if _remaining else "default"
    elif layout_mode in BUCKETLESS_MODES:
        # 非 mode_only 的 cobrowser 请求 = 退出该 mode（客户端 closeCobrowserMode 就这么发）。
        # 与 cowriter「doc_ids 空 = 关掉最后一个文档」同构，只是它没有列表可空。
        bucket.pop(layout_mode, None)
        _remaining = [k for k in LAYOUT_MODES if isinstance(bucket.get(k), dict) and bucket.get(k)]
        bucket["active_mode"] = _remaining[0] if _remaining else "default"
    elif layout_mode == "cowriter":
        ids_raw = body.get("doc_ids") if isinstance(body.get("doc_ids"), list) else body.get("cowriterDocIds")
        if not isinstance(ids_raw, list):
            ids_raw = []
        doc_ids = list(dict.fromkeys([str(x).strip() for x in cast(List[Any], ids_raw) if str(x).strip()]))
        active = str(body.get("active_doc_id") or body.get("cowriterActiveDocId") or "").strip()
        if active and active not in doc_ids:
            doc_ids.append(active)
        if not active and doc_ids:
            active = doc_ids[0]
        if not doc_ids:
            # 空列表 = 关掉了最后一个文档：清 cowriter 子桶并退回 default。
            bucket.pop("cowriter", None)
            _remaining = [k for k in LAYOUT_MODES if isinstance(bucket.get(k), dict) and bucket.get(k)]
            bucket["active_mode"] = _remaining[0] if _remaining else "default"
        else:
            slot: Dict[str, Any] = {"doc_ids": doc_ids, "active_doc_id": active or None}
            focus = body.get("focus")
            if isinstance(focus, dict) and focus:
                slot["focus"] = focus
            bucket["cowriter"] = slot
            bucket["active_mode"] = "cowriter"
    else:
        # coplanner / cocoder：多项目布局（project_ids / active_project_id）。
        ids_raw = body.get("project_ids") if isinstance(body.get("project_ids"), list) else body.get("projectIds")
        if not isinstance(ids_raw, list):
            ids_raw = []
        proj_ids = list(dict.fromkeys([str(x).strip() for x in cast(List[Any], ids_raw) if str(x).strip()]))
        active = str(body.get("active_project_id") or body.get("activeProjectId") or "").strip()
        if active and active not in proj_ids:
            proj_ids.append(active)
        if not active and proj_ids:
            active = proj_ids[0]
        if not proj_ids:
            bucket.pop(layout_mode, None)
            _remaining = [k for k in LAYOUT_MODES if isinstance(bucket.get(k), dict) and bucket.get(k)]
            bucket["active_mode"] = _remaining[0] if _remaining else "default"
        else:
            slot = {"project_ids": proj_ids, "active_project_id": active or None}
            # cocoder：额外记住「已打开文件」列表 + 当前激活文件（file key = deviceId:absPath，与 root id 同构），
            # 供刷新/重开会话恢复文件 tab。可选字段：仅当客户端显式带 open_files 时才写（coplanner 不带，不受影响）。
            of_raw = body.get("open_files") if isinstance(body.get("open_files"), list) else body.get("openFiles")
            if isinstance(of_raw, list):
                open_files = list(dict.fromkeys([str(x).strip() for x in cast(List[Any], of_raw) if str(x).strip()]))
                af = str(body.get("active_file") or body.get("activeFile") or "").strip()
                slot["open_files"] = open_files
                slot["active_file"] = (af if af in open_files else (open_files[0] if open_files else None)) or None
                # 预览 tab（VS Code 风格临时 tab，标签斜体）：随 open_files 一起写；不在列表内（含 None）则清空。
                pf = str(body.get("preview_file") or body.get("previewFile") or "").strip()
                slot["preview_file"] = pf if pf in open_files else None
                # 终端面板激活项：客户端传裸 key（term:{device}:{id}），open_files 里同一终端可能带
                # ||name 后缀，故去后缀后比对；不在列表里则清空。
                at = str(body.get("active_term") or body.get("activeTerm") or "").strip()
                _terms = {k.split("||", 1)[0] for k in open_files if k.startswith("term:")}
                slot["active_term"] = at if at in _terms else None
            # 文件树展开状态：可选字段，显式带则写，未带则沿用旧值不丢（与 safe_mode 同款模式）。
            ek_raw = body.get("expanded_keys") if isinstance(body.get("expanded_keys"), list) else body.get("expandedKeys")
            if isinstance(ek_raw, list):
                slot["expanded_keys"] = list(dict.fromkeys([str(x) for x in cast(List[Any], ek_raw)]))
            # cocoder 保护模式（Safe Mode）：开启后前端停自动保存。显式带则写，未带则沿用旧值不丢。
            if layout_mode == "cocoder":
                sm = body.get("safe_mode")
                if sm is None:
                    sm = body.get("safeMode")
                if sm is not None:
                    slot["safe_mode"] = bool(sm)
                else:
                    _prev_cocoder: Dict[str, Any] = cast(Dict[str, Any], bucket.get("cocoder")) if isinstance(bucket.get("cocoder"), dict) else {}
                    if isinstance(_prev_cocoder.get("safe_mode"), bool):
                        slot["safe_mode"] = _prev_cocoder["safe_mode"]
            bucket[layout_mode] = slot
            bucket["active_mode"] = layout_mode
    conv["cowriter_layout"] = bucket
    conv["updated_at"] = datetime.now(timezone.utc).isoformat()
    # 布局同步只动 cowriter_layout(+seq+updated_at) 这几个 meta 字段；原 save_merged_conversation
    # 会把全部消息全量重写（加密大会话约 3s+）。改 meta-only patch（带 change-guard）。
    patch_conversation_root_meta(
        redis_client_user, key,
        {
            "cowriter_layout": conv["cowriter_layout"],
            "cowriter_layout_seq": seq,
            "updated_at": conv["updated_at"],
        },
    )
    await _inbox_sse_notify_cowriter_layout(user_id, conversation_id, conv.get("cowriter_layout"), seq)
    return {"ok": True, "cowriter_layout_seq": seq, "cowriter_layout": conv.get("cowriter_layout")}


@app.post("/api/conversations/{conversation_id}/flowtask_project")
async def post_conversation_flowtask_project(
    conversation_id: str,
    body: Dict[str, Any] = Body(...),
    user_id: str = Depends(get_current_user_id),
    x_client_instance_id: Optional[str] = Header(None, alias="X-Client-Instance-Id"),
):
    """改绑 / 解绑此对话的 FlowTask 项目（Coplanner 项目选择器）。

    与创建端 (/api/conversations) 的项目校验同契约：非空必须归属当前用户，否则 403；FlowTask 不可
    达时宁可 503 也不写脏。只 patch 根 meta 的 flowtask_project_id（meta-only，避开全量重写），并同步
    维护项目反向索引。改项目会清掉 flowtask_folder_id（文件夹属于旧项目，跨项目无意义），一并清反向索引。
    """
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not available")
    key = f"conversation:{user_id}:{conversation_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="Conversation not found")

    # 读旧归属，便于改绑后清旧项目 / 旧文件夹反向索引
    prev_ftpid: Optional[str] = None
    prev_ftfid: Optional[str] = None
    try:
        raw_meta = redis_client_user.get(key)
        if raw_meta:
            meta_blob = raw_meta.decode("utf-8") if isinstance(raw_meta, bytes) else str(raw_meta)
            meta_obj: Dict[str, Any] = json.loads(meta_blob) if meta_blob else {}
            if isinstance(meta_obj, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
                v = meta_obj.get("flowtask_project_id")
                if isinstance(v, str) and v.strip():
                    prev_ftpid = v.strip()
                vf = meta_obj.get("flowtask_folder_id")
                if isinstance(vf, str) and vf.strip():
                    prev_ftfid = vf.strip()
    except Exception:
        prev_ftpid = None
        prev_ftfid = None

    raw_proj = _normalize_optional_flowtask_project_id_for_assignment(
        user_id, body.get("flowtask_project_id")
    )
    if raw_proj:  # 非空才校验归属；空 = 解绑
        owned = await _fetch_user_flowtask_project_id_set(user_id)
        if owned is None:
            raise HTTPException(
                status_code=503, detail="FlowTask 服务暂不可用，无法校验项目归属"
            )
        if raw_proj not in owned:
            raise HTTPException(
                status_code=403, detail="该 FlowTask 项目不属于当前用户或不存在"
            )

    new_ftpid = raw_proj or None
    if new_ftpid == prev_ftpid:
        return {"ok": True, "flowtask_project_id": new_ftpid}

    # meta-only patch：设新项目或清空；改项目一并清掉旧文件夹绑定（文件夹属于旧项目）
    remove_fields = ["flowtask_folder_id"] if prev_ftfid else None
    if new_ftpid:
        patch_conversation_root_meta(
            redis_client_user, key,
            {"flowtask_project_id": new_ftpid, "updated_at": datetime.now(timezone.utc).isoformat()},
            remove_fields=remove_fields,
        )
    else:
        patch_conversation_root_meta(
            redis_client_user, key,
            {"updated_at": datetime.now(timezone.utc).isoformat()},
            remove_fields=["flowtask_project_id"] + (remove_fields or []),
        )

    # 同步反向索引：先摘旧项目 / 旧文件夹，再挂新项目
    if prev_ftpid:
        try:
            remove_conversation_from_flowtask_project(
                redis_client_user, user_id, prev_ftpid, conversation_id
            )
        except Exception:
            logging.getLogger(__name__).warning(
                "remove flowtask reverse index on reassign failed: uid=%s pid=%s cid=%s",
                user_id, prev_ftpid, conversation_id,
            )
    if prev_ftfid:
        try:
            remove_conversation_from_flowtask_folder(
                redis_client_user, user_id, prev_ftfid, conversation_id
            )
        except Exception:
            logging.getLogger(__name__).warning(
                "remove flowtask folder reverse index on reassign failed: uid=%s fid=%s cid=%s",
                user_id, prev_ftfid, conversation_id,
            )
    if new_ftpid:
        add_conversation_to_flowtask_project(
            redis_client_user, user_id, new_ftpid, conversation_id
        )

    try:
        await _inbox_sse_notify_sidebar_refresh(
            user_id, "conversation_update", x_client_instance_id,
        )
    except Exception:
        pass
    return {"ok": True, "flowtask_project_id": new_ftpid}


@app.post("/api/conversations/{conversation_id}/agent")
async def post_conversation_agent(
    conversation_id: str,
    body: Dict[str, Any] = Body(...),
    user_id: str = Depends(get_current_user_id),
    x_client_instance_id: Optional[str] = Header(None, alias="X-Client-Instance-Id"),
):
    """仅更新明文绑定 meta；消息与 K_conv 保持原样，由客户端确认上下文身份风险。"""
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not available")
    key = f"conversation:{user_id}:{conversation_id}"
    conv = hybrid_store.load_conversation_meta(redis_client_user, user_id, conversation_id)
    if conv is None or not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="Conversation not found")
    raw_agent = body.get("bound_agent_id")
    if not isinstance(raw_agent, str) or not is_valid_bound_agent_id(raw_agent.strip()):
        raise HTTPException(status_code=400, detail="invalid bound_agent_id")
    aid = raw_agent.strip()
    if aid not in list_agentf_soul_agent_ids(redis_client_user, user_id):
        raise HTTPException(status_code=404, detail="Agent not found")
    _merge_conv_meta_from_redis_meta_key(conv, redis_client_user, key)
    await _chat_v2_sanitize_conversation_payload(conv, user_id, conversation_id)
    if conv.get("active_chat_v2_run_id"):
        raise HTTPException(status_code=409, detail="请先停止当前生成，再切换 agent")
    profile = get_agent_profile(redis_client_user, user_id, aid)
    if conv.get("bound_agent_id") != aid:
        if _chat_has_shared_run_store():
            async with _chat_start_gate(user_id, conversation_id):
                if await runtime.active_run_async(conversation_id, owner_id=user_id):
                    raise HTTPException(status_code=409, detail="请先停止当前生成，再切换 agent")
                if not patch_conversation_root_meta(redis_client_user, key, patch={"bound_agent_id": aid}):
                    raise HTTPException(status_code=409, detail="对话状态已变化，请刷新后重试")
        elif not patch_conversation_root_meta(redis_client_user, key, patch={"bound_agent_id": aid}):
            raise HTTPException(status_code=409, detail="对话状态已变化，请刷新后重试")
    conv["bound_agent_id"] = aid
    conv["agent_profile"] = profile
    try:
        await _inbox_sse_notify_sidebar_refresh(user_id, "conversation_agent", x_client_instance_id)
        await _inbox_sse_notify_reply_update(user_id, conversation_id, bool(profile.get("encrypted")), authorization_changed=True)
    except Exception:
        pass
    return {"ok": True, "conversation": conv}


@app.post("/api/conversations/{conversation_id}/title")
async def post_conversation_title(
    conversation_id: str,
    body: Dict[str, Any] = Body(...),
    user_id: str = Depends(get_current_user_id),
    x_client_instance_id: Optional[str] = Header(None, alias="X-Client-Instance-Id"),
):
    """用户在 chat 顶栏手动改名后写入：覆盖 title 并打上 title_user_set 标记，从此自动起名 agent 不再覆盖。
    加密对话需带 k_conv_wire（与 chat_v2 同款 transport-encrypted K_conv），server 用它把新明文 title 重加密。
    """
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not available")
    key = f"conversation:{user_id}:{conversation_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="Conversation not found")

    raw_title = body.get("title")
    if not isinstance(raw_title, str):
        raise HTTPException(status_code=400, detail="title must be a string")
    new_title = raw_title.strip()
    if not new_title:
        raise HTTPException(status_code=400, detail="title cannot be empty")
    if len(new_title) > 200:
        new_title = new_title[:200]

    # 业务只需 title/encrypted 两个 meta 字段 —— 不装载消息（收尾乌龙同类：2026-07-24 修）
    conv = hybrid_store.load_conversation_meta(redis_client_user, user_id, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    _kconv_token = None
    if bool(conv.get("encrypted")):
        k_conv_wire_b64 = (body.get("k_conv_wire") or "").strip() if isinstance(body.get("k_conv_wire"), str) else ""
        if not k_conv_wire_b64:
            raise HTTPException(
                status_code=400,
                detail="encrypted conversation requires k_conv_wire to set title",
            )
        try:
            from agent.crypto_system.crypto_context import set_active_kconv
            _kconv_bytes = decrypt_with_transport_priv(TRANSPORT_KEY, base64.b64decode(k_conv_wire_b64))
            if len(_kconv_bytes) != 32:
                raise ValueError(f"K_conv must be 32 bytes (got {len(_kconv_bytes)})")
            _kconv_token = set_active_kconv(_kconv_bytes)
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"K_conv decrypt failed: {e}")

    try:
        # 新 plain title 覆盖；同时 drop 老 ciphertext 让 save 走"明文→重新加密"分支
        # （否则 _encrypt_conv_meta_string_field 看到 plain+ct 共存会判定为 GET 回环 save，保留老 ct）
        # 只 patch 根 meta：encrypt_fields=["title"] 会丢旧 ciphertext 按新明文重加密；
        # 故意不更新 updated_at（改名不算对话本体活动，别把老对话拽到侧栏顶部）。
        patch_conversation_root_meta(
            redis_client_user, key,
            patch={"title": new_title, "title_user_set": True},
            encrypt_fields=["title"],
        )
    finally:
        if _kconv_token is not None:
            try:
                from agent.crypto_system.crypto_context import clear_active_kconv
                clear_active_kconv(_kconv_token)
            except Exception:
                pass

    try:
        await _inbox_sse_notify_sidebar_refresh(
            user_id, "conversation_title", x_client_instance_id,
        )
    except Exception:
        pass
    return {"ok": True, "title": new_title, "title_user_set": True}


@app.get("/api/conversations/{conversation_id}/compact")
async def get_compaction_status(
    conversation_id: str,
    request_id: str = "",
    user_id: str = Depends(get_current_user_id),
) -> JSONResponse:
    """Read the current or latest manual-compaction state without message data."""
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not available")
    key = f"conversation:{user_id}:{conversation_id}"
    if not redis_client_user.exists(key):
        await asyncio.to_thread(
            _durable_input.restore_conversation_cache,
            redis_client_user,
            user_id,
            conversation_id,
        )
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="Conversation not found")
    result = await asyncio.to_thread(manual_compaction_status, user_id, conversation_id, request_id)
    return JSONResponse(
        status_code=200,
        content=result,
        headers={
            "Cache-Control": "no-store",
            "X-Flops-Compaction-Modes": "standard,extreme_latest_run",
            "X-Flops-Compaction-Request-Status": "1",
        },
    )


@app.post("/api/conversations/{conversation_id}/compact")
async def compact_conversation(
    conversation_id: str,
    body: Optional[Dict[str, Any]] = Body(default=None),
    user_id: str = Depends(get_current_user_id),
) -> JSONResponse:
    """手动立即触发当前对话的上下文压缩（跳过自动百分比触发线，保留保尾/配对/预算/代际原子提交）。

    鉴权与隔离：Bearer 登录态（get_current_user_id），仅可操作本人会话；跨用户或不存在一律 404。
    加密边界：加密会话/绑定加密 Agent 须随请求体提供 k_conv_wire / k_agent_wire（与 chat_v2 同源解包），
    密钥仅存活于本请求 contextvar，finally 立即撤销，不写日志、不落盘、不自动开启请求录制。
    """
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not available")
    key = f"conversation:{user_id}:{conversation_id}"
    if not redis_client_user.exists(key):
        await asyncio.to_thread(_durable_input.restore_conversation_cache, redis_client_user, user_id, conversation_id)
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="Conversation not found")

    req_body: Dict[str, Any] = dict(body) if isinstance(body, dict) else {}
    mode_raw = req_body.get("mode", "standard")
    mode = str(mode_raw).strip() if isinstance(mode_raw, str) else ""
    if mode not in {"standard", "extreme_latest_run"}:
        return JSONResponse(status_code=422, content={
            "ok": False, "compacted": False, "status": "rejected",
            "code": "unsupported_compaction_mode",
            "message": "当前服务不支持所请求的压缩模式。",
            "conversation_id": conversation_id,
        }, headers={"Cache-Control": "no-store"})
    client_request_id = req_body.get("client_request_id")
    if client_request_id is not None:
        try:
            client_request_id = str(uuid.UUID(str(client_request_id)))
        except (ValueError, TypeError, AttributeError):
            return JSONResponse(status_code=422, content={
                "ok": False, "compacted": False, "status": "rejected",
                "code": "invalid_client_request_id",
                "message": "压缩请求标识无效。",
                "conversation_id": conversation_id,
            }, headers={"Cache-Control": "no-store"})
    request_id = f"manual-compact-{client_request_id or uuid.uuid4()}"

    async def _is_conv_run_active() -> bool:
        existing_run = await _chat_v2_get_run(user_id, conversation_id, "")
        return bool(existing_run is not None and await existing_run.is_active())

    if await _is_conv_run_active():
        msg = "对话正在运行中，请等待本轮回复结束后再压缩。"
        return JSONResponse(
            status_code=409,
            content={
                "ok": False,
                "compacted": False,
                "status": "conflict",
                "code": "run_active",
                "message": msg,
                "detail": msg,
                "conversation_id": conversation_id,
            },
            headers={"Cache-Control": "no-store"},
        )

    if is_compaction_running(user_id, conversation_id):
        msg = "当前对话正在压缩中，请稍候。"
        return JSONResponse(
            status_code=409,
            content={
                "ok": False,
                "compacted": False,
                "status": "conflict",
                "code": "compaction_in_progress",
                "message": msg,
                "detail": msg,
                "conversation_id": conversation_id,
            },
            headers={"Cache-Control": "no-store"},
        )

    raw_meta = redis_client_user.get(key)
    try:
        meta_preview: Any = json.loads(raw_meta or "{}") if raw_meta else {}
    except Exception:
        meta_preview = {}
    if isinstance(meta_preview, dict) and cast(Dict[str, Any], meta_preview).get("purpose") == "x_research":
        raise HTTPException(status_code=403, detail="X 研究会话不支持手动上下文压缩。")

    from agent.identity_system.storage import _agent_record_key  # pyright: ignore[reportPrivateUsage]
    _kconv_token = None
    _kagent_token = None
    try:
        _kconv_bytes, _kagent_bytes, _kconv_token, _kagent_token = unwrap_request_keys(
            transport_key=TRANSPORT_KEY,
            conv_raw_meta=raw_meta,
            body=req_body,
            internal_resume=False,
            load_agent_raw=lambda aid: redis_client_user.get(_agent_record_key(user_id, aid)),  # pyright: ignore[reportOptionalMemberAccess]
            log=logger,
            log_prefix=f"[{request_id}] ",
        )
        result = await _execute_manual_compaction(
            runtime=runtime,
            user_id=user_id,
            conversation_id=conversation_id,
            request_id=request_id,
            keys={"k_conv": _kconv_bytes, "k_agent": _kagent_bytes},
            is_run_active_fn=_is_conv_run_active,
            mode=mode,
        )
    finally:
        if _kconv_token is not None:
            try:
                from agent.crypto_system.crypto_context import clear_active_kconv
                clear_active_kconv(_kconv_token)
            except Exception:
                pass
        if _kagent_token is not None:
            try:
                from agent.crypto_system.crypto_context import clear_active_kagent
                clear_active_kagent(_kagent_token)
            except Exception:
                pass

    if result is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    http_status = int(result.pop("http_status", 200))
    result.setdefault("request_id", request_id)
    result.setdefault("mode", mode)
    return JSONResponse(
        status_code=http_status,
        content=result,
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/conversations/{conversation_id}/cancel")
async def cancel_conversation(
    conversation_id: str,
    request: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
    x_flops_device_id: str = Header(None, alias="X-Flops-Device-Id")
):
    """取消当前对话的执行：协作信号 + 强制结束 chat_v2 worker，清理 active_chat_v2_run_id（避免仅发信号仍 409）。"""
    key = f"conversation:{user_id}:{conversation_id}"
    if not redis_client_user.exists(key):  # pyright: ignore[reportOptionalMemberAccess] —— 请求处理期 redis_client_user 必已注入（startup 接线）
        raise HTTPException(status_code=404, detail="Conversation not found")

    device_id = (request.get("device_id") or "").strip() or (x_flops_device_id or "").strip()

    executor_cancel_tools_sent = await _executor_cancel_inflight_for_conversation(user_id, conversation_id)
    abort_result = await _chat_v2_abort_active_run(user_id, conversation_id, set_cancel_signal=True)
    if abort_result.get("error") == "worker_did_not_finish_in_time":
        raise HTTPException(
            status_code=503,
            detail="Interrupt timed out; the server could not stop the run in time. Try again in a few seconds.",
        )

    # 只往根 meta 写 cancelled_at（+ device）；原先 load 全量 + save_merged_conversation 全量重写
    # 所有消息（加密 ~3000 条 ≈ 3.6s），只为写个时间戳——是打断 3.5s 的真凶。改 meta-only patch。
    # active_chat_v2_run_id / unread 已由上面 _chat_v2_abort_active_run 处理，这里不重复动。
    _cancel_patch = {"cancelled_at": datetime.now(timezone.utc).isoformat()}
    if device_id:
        _cancel_patch["cancelled_by_device_id"] = device_id
    patch_conversation_root_meta(redis_client_user, key, _cancel_patch)

    stopped = bool(abort_result.get("stopped"))
    return {
        "ok": True,
        "conversation_id": conversation_id,
        "stopped": stopped,
        "run_id": abort_result.get("run_id"),
        "had_in_process_run": bool(abort_result.get("had_in_process_run")),
        "executor_cancel_tools_sent": int(executor_cancel_tools_sent),
        "message": "已中断" if stopped else "已发送中断（无进行中的运行或已清理）",
        "note": abort_result.get("note"),
    }


def _open_protected_interaction_for_decision(
    user_id: str, conversation_id: str, record: Dict[str, Any], purpose: str, wire: Optional[str],
) -> Tuple[Dict[str, Any], Any]:
    from agent.conversation_system.agent_run_crypto import AgentRunCrypto, open_interaction
    from agent.conversation_system.protected_reply import RunAuthorization, binding

    if "protected_interaction_ciphertext" not in record:
        return record, None
    try:
        revision = binding(redis_client_user, user_id, conversation_id)
        if revision is None or not wire or len(wire) > 4096:
            raise ValueError("missing key or binding")
        key = decrypt_with_transport_priv(TRANSPORT_KEY, base64.b64decode(wire, validate=True))
        if len(key) != 32:
            raise ValueError("invalid key")
        marker: Dict[str, Any] = record["protected_agent_run"]
        scope = AgentRunCrypto(RunAuthorization(user_id, conversation_id, revision), "", key).prior(
            marker, str(marker.get("run_id") or ""),
        )
        return open_interaction(record, purpose, scope), scope
    except Exception:
        raise HTTPException(403, "Protected interaction key or authorization unavailable") from None


@app.post("/api/conversations/{conversation_id}/safety/decision")
async def submit_sensitive_review_decision(
    conversation_id: str,
    request: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
    x_flops_device_id: str = Header(None, alias="X-Flops-Device-Id")
):
    """提交敏感操作确认结果（approve/reject）"""
    review_id = str(request.get("review_id") or "").strip()
    decision = str(request.get("decision") or "").strip().lower()
    # 挂起/恢复模式下，加密对话续起需要客户端在确认时重发 k_conv_wire（零知识，服务端不持久持钥）。
    k_conv_wire = str(request.get("k_conv_wire") or "").strip() or None
    k_agent_wire = str(request.get("k_agent_wire") or "").strip() or None
    if not review_id or decision not in ["approve", "reject"]:
        raise HTTPException(status_code=400, detail="review_id and decision(approve|reject) are required")

    conv_key = f"conversation:{user_id}:{conversation_id}"
    if not redis_client_user.exists(conv_key):  # pyright: ignore[reportOptionalMemberAccess] —— 请求处理期 redis_client_user 必已注入（startup 接线）
        raise HTTPException(status_code=404, detail="Conversation not found")

    review_key = _get_sensitive_review_key(user_id, conversation_id, review_id)
    _review_ttl = SUSPENDED_USER_INPUT_TTL_SECONDS if SUSPEND_RESUME_USER_INPUT else SENSITIVE_REVIEW_TTL_SECONDS
    from agent.conversation_system.agent_run_crypto import seal_interaction

    def _apply_review_decision(raw_rec: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
        opened, review_crypto = _open_protected_interaction_for_decision(
            user_id, conversation_id, raw_rec, "review:" + review_id, k_agent_wire,
        )
        cur_status = str(opened.get("status") or "")
        if cur_status != "pending":
            return None, cur_status
        updated = dict(opened)
        updated["status"] = "approved" if decision == "approve" else "rejected"
        updated["resolved_at"] = datetime.now(timezone.utc).isoformat()
        updated["resolved_by_device_id"] = (x_flops_device_id or "").strip() or None
        sealed = seal_interaction(updated, "review:" + review_id, review_crypto)
        return sealed, str(updated["status"])

    transitioned, stored_rec, resolved_status = _atomic_transition_pending_record(
        redis_client_user, review_key, ttl_seconds=_review_ttl, transform=_apply_review_decision,
    )
    if stored_rec is None:
        raise HTTPException(status_code=404, detail="Sensitive review request not found or expired")
    if not transitioned:
        return {
            "ok": True,
            "review_id": review_id,
            "status": resolved_status or stored_rec.get("status"),
            "message": "Review already resolved",
        }

    # 挂起/恢复：本轮早已结束，写完决定后自主续起一个 run 把被挂起的工具调用跑完（或回灌拒绝）。
    # 关闭时维持老行为：仍在阻塞的本轮 run 会轮询到这条决定自行解阻塞。
    if SUSPEND_RESUME_USER_INPUT:
        asyncio.create_task(
            _spawn_user_interaction_resume_run(user_id, conversation_id, k_conv_wire, k_agent_wire)
        )

    return {
        "ok": True,
        "review_id": review_id,
        "status": resolved_status,
        "message": "Review decision accepted",
    }


@app.post("/api/conversations/{conversation_id}/ask/answer")
async def submit_ask_user_question_answer(
    conversation_id: str,
    request: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
    x_flops_device_id: str = Header(None, alias="X-Flops-Device-Id")
):
    """提交 ask_user_question 的用户选择（answers）。写 redis 解阻塞当前正阻塞等待的本轮 run。

    answers: [{header, question, answer}]（answer 为所选 label 拼接或自由文本）。
    每会话至多一个待回应提问，故按会话定位，无需 question_id。"""
    answers = cast(List[Any], request.get("answers"))
    # 挂起/恢复模式下，加密对话续起需要客户端在回应时重发 k_conv_wire（零知识，服务端不持久持钥）。
    k_conv_wire = str(request.get("k_conv_wire") or "").strip() or None
    k_agent_wire = str(request.get("k_agent_wire") or "").strip() or None
    if not isinstance(answers, list) or not answers:  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：请求体字段未必是 list
        raise HTTPException(status_code=400, detail="answers (non-empty list) required")

    conv_key = f"conversation:{user_id}:{conversation_id}"
    if not redis_client_user.exists(conv_key):  # pyright: ignore[reportOptionalMemberAccess] —— 请求处理期 redis_client_user 必已注入（startup 接线）
        raise HTTPException(status_code=404, detail="Conversation not found")

    aq_key = _get_ask_user_question_key(user_id, conversation_id)
    _aq_ttl = SUSPENDED_USER_INPUT_TTL_SECONDS if SUSPEND_RESUME_USER_INPUT else ASK_USER_QUESTION_TTL_SECONDS
    from agent.conversation_system.agent_run_crypto import seal_interaction

    def _apply_ask_answer(raw_rec: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
        opened, question_crypto = _open_protected_interaction_for_decision(
            user_id, conversation_id, raw_rec, "questions", k_agent_wire,
        )
        cur_status = str(opened.get("status") or "")
        if cur_status != "pending":
            return None, cur_status
        updated = dict(opened)
        updated["status"] = "answered"
        updated["answers"] = answers
        updated["resolved_at"] = datetime.now(timezone.utc).isoformat()
        updated["resolved_by_device_id"] = (x_flops_device_id or "").strip() or None
        sealed = seal_interaction(updated, "questions", question_crypto)
        return sealed, "answered"

    transitioned, stored_rec, resolved_status = _atomic_transition_pending_record(
        redis_client_user, aq_key, ttl_seconds=_aq_ttl, transform=_apply_ask_answer,
    )
    if stored_rec is None:
        raise HTTPException(status_code=404, detail="No pending question (expired or already answered)")
    if not transitioned:
        return {"ok": True, "status": resolved_status or stored_rec.get("status"), "message": "already resolved"}

    # 挂起/恢复：本轮早已结束，写完答案后自主续起一个 run 把答案作工具结果喂回续跑。
    # 关闭时维持老行为：仍在阻塞的本轮 run 会轮询到答案自行解阻塞。
    if SUSPEND_RESUME_USER_INPUT:
        asyncio.create_task(
            _spawn_user_interaction_resume_run(
                user_id, conversation_id, k_conv_wire, k_agent_wire, answers=answers,
            )
        )

    return {"ok": True, "status": "answered"}


def _get_client_ip_from_request(req: Request) -> Optional[str]:
    """从请求中解析客户端 IP（用于天气等按 IP 定位）。优先 X-Forwarded-For，否则 request.client.host。"""
    forwarded = req.headers.get("x-forwarded-for") if req else None
    if forwarded:
        return forwarded.split(",")[0].strip() or None
    if req and req.client:
        return req.client.host
    return None


# 已搬入 tools.message_normalize（随贡献分支收敛）；保留旧名引用。
_replay_opened_tool_packages_from_messages = replay_opened_tool_packages_from_messages


def _resolve_kconv_for_queue(request: Any, user_id: str, conversation_id: str) -> Optional[bytes]:
    """加密对话：从请求 k_conv_wire 解出 K_conv（用于入队时加密 content 落盘）；非加密返回 None。失败 400。"""
    from agent.conversation_system.request_keys import conversation_crypto_state

    if not redis_client_user:
        raise HTTPException(status_code=503, detail="storage unavailable")
    try:
        raw = redis_client_user.get(f"conversation:{user_id}:{conversation_id}")
        encrypted, _ = conversation_crypto_state(raw)
    except Exception as e:
        raise HTTPException(status_code=503, detail="cannot determine conversation encryption state") from e
    if raw is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if not encrypted:
        return None
    wire = ""
    if isinstance(request, dict) and isinstance(cast(Dict[str, Any], request).get("k_conv_wire"), str):
        wire = str(cast(Dict[str, Any], request).get("k_conv_wire")).strip()  # 上一行已校验为 str，str() 为恒等
    if not wire:
        raise HTTPException(status_code=400, detail="encrypted conversation requires k_conv_wire")
    try:
        kcb = decrypt_with_transport_priv(TRANSPORT_KEY, base64.b64decode(wire))
        if len(kcb) != 32:
            raise ValueError("K_conv must be 32 bytes")
        return kcb
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"K_conv decrypt failed: {e}")


@app.post("/api/conversations/{conversation_id}/refs/resolve")
async def resolve_conversation_reference(
    conversation_id: str, request: Dict[str, Any], user_id: str = Depends(get_current_user_id),
):
    """点击引用读取当前内容；无授权弹窗、无执行副作用。"""
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="storage unavailable")
    key = _resolve_kconv_for_queue(request, user_id, conversation_id)
    ref = request.get("ref")
    if not isinstance(ref, dict):
        raise HTTPException(status_code=400, detail="ref is required")
    result = await asyncio.to_thread(
        _conversation_refs.resolve_ref, redis_client_user, user_id, conversation_id,
        key, cast(Dict[str, Any], ref),
    )
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@app.post("/api/conversations/{conversation_id}/send_queue")
async def enqueue_send_message(
    conversation_id: str,
    request: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
    x_flops_device_id: str = Header(None, alias="X-Flops-Device-Id"),
):
    """P2 待发队列入队：agent 在跑时用户发的消息先排这里（服务端存，多端可见），本段 run 收尾时
    自动作为触发按序发（一条处理完再发下一条）。content 用 K_conv 加密后落盘（明文不存）。"""
    # Public /send_queue never accepts protected recommendation adoptions (even if
    # the HTTP body sets _direct_input) and never trusts client _expected_agent_binding.
    if request.get("protected_recommendation_adoption") is not None:
        raise HTTPException(409, "Protected recommendation cannot be queued")
    sanitized = {k: v for k, v in request.items() if k != "_expected_agent_binding"}
    return await _enqueue_send_message_internal(
        conversation_id, sanitized, user_id, x_flops_device_id,
        from_chat_stream=False, expected_agent_binding=None,
    )


async def _enqueue_send_message_internal(
    conversation_id: str,
    request: Dict[str, Any],
    user_id: str,
    x_flops_device_id: Optional[str],
    *,
    from_chat_stream: bool = False,
    expected_agent_binding: Optional[Tuple[str, str, str]] = None,
) -> Dict[str, Any]:
    from datetime import timezone

    if not redis_client_user:
        raise HTTPException(status_code=503, detail="storage unavailable")
    try:
        _research_raw: Any = json.loads(redis_client_user.get(f"conversation:{user_id}:{conversation_id}") or "{}")
        if not isinstance(_research_raw, dict):
            raise ValueError("invalid conversation state")
        _research_target = cast(Dict[str, Any], _research_raw)
    except (ValueError, TypeError):
        raise HTTPException(503, "Conversation encryption state unavailable") from None
    if _research_target.get("purpose") == "x_research":
        raise HTTPException(403, "X 研究会话仅可通过 subagent_continue 续接，不接受普通聊天消息。")
    if request.get("drain_only") is True:
        _resolve_kconv_for_queue(request, user_id, conversation_id)
        await _spawn_send_queue_drain_run(user_id, conversation_id,
            str(request.get("k_conv_wire") or "") or None,
            str(request.get("k_agent_wire") or "") or None)
        return {"ok": True, "protocol": 2}
    ref_credentials = request.pop(_conversation_refs.CREDENTIALS_FIELD, None)
    from agent.conversation_system.message_normalize import _extract_flops_attachments_from_raw_message  # pyright: ignore[reportPrivateUsage]
    attachments = _extract_flops_attachments_from_raw_message(request.get("message"))
    message = _normalize_client_chat_message(request.get("message"))
    flops_refs = _extract_flops_refs_from_request_body(request)
    if not _client_chat_message_nonempty(message) and not flops_refs:
        raise HTTPException(status_code=400, detail="message is required")
    kconv = _resolve_kconv_for_queue(request, user_id, conversation_id)
    flops_refs, _ = await asyncio.to_thread(
        _conversation_refs.prepare_refs, redis_client_user, user_id, conversation_id,
        kconv, flops_refs, ref_credentials,
        lambda raw: decrypt_with_transport_priv(TRANSPORT_KEY, raw),
    )
    meta: Dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "device_id": (request.get("device_id") or x_flops_device_id or "").strip() or None,
        "origin_device_id": sanitize_device_id(x_flops_device_id),
    }
    if from_chat_stream or request.get("_direct_input") is True:
        meta["supersede_suspension"] = True
    if "thinking_strength" in request:
        meta["thinking_strength"] = request["thinking_strength"]
    if flops_refs:
        meta["flops_refs"] = flops_refs
    if attachments:
        meta["flops_attachments"] = attachments
    item_id = str(request.get("client_msg_id") or uuid.uuid4().hex)
    # Freeze the model and translated effort at acceptance, before queue delay
    # or a later UI/model change. Only non-secret thinking fields are retained.
    from agent.conversation_system import run_thinking as _run_thinking
    from agent.llm_system.model_config import get_conversation_model as _thinking_model
    meta[_run_thinking.FIELD] = _run_thinking.capture(
        _thinking_model(user_id, conversation_id=conversation_id), request, input_id=item_id,
    ).dump()
    item_msg: Dict[str, Any] = {"role": "user", "content": message, "metadata": meta, "arrival": "trigger"}
    if expected_agent_binding is not None:
        item_msg["_expected_agent_binding"] = [
            expected_agent_binding[0], expected_agent_binding[1], expected_agent_binding[2],
        ]
    try:
        from agent.conversation_system.message_crypto import encrypt_message_for_storage
        # resolver 只在已确认明文对话时返回 None；加密状态未知/缺钥均已拒绝。
        # 明文对话保留原政策，不把 None 传给严格的 Ref 加密入口。
        stored = encrypt_message_for_storage(item_msg, kconv) if kconv is not None else item_msg
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"encrypt failed: {e}")
    try:
        accepted = await asyncio.to_thread(
            _durable_input.receive, user_id, conversation_id, item_id, item_msg, kconv,
        )
    except _inbound.Conflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except LookupError:
        raise HTTPException(status_code=404, detail="Conversation not found")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # 无活跃 run：入队即搁浅（没有任何消费者）——自起一个 send_queue_trigger run 立刻
    # 消费（「等一轮工作结束再发」的"没在工作就立刻发"半边；2026-07-23 事故补齐）。
    # 有活跃 run 则一切如旧：由那个 run 的收束点 pending_input 按序消费。
    # from_chat_stream（来自 _chat_stream NEW_MESSAGE）：调用方 acceptance_stream 紧接着
    # 会同步 await _spawn_send_queue_drain_run，此处不再重复 create_task 抢锁。
    if not from_chat_stream and not request.get("_direct_input"):
        try:
            if runtime.active_run(conversation_id, owner_id=user_id) is None:
                _sq_wire = str(request.get("k_conv_wire") or "").strip() or None
                _sq_agent_wire = str(request.get("k_agent_wire") or "").strip() or None
                asyncio.create_task(
                    _spawn_send_queue_drain_run(user_id, conversation_id, _sq_wire, _sq_agent_wire)
                )
        except Exception:
            logger.exception("send_queue drain spawn check failed conv=%s", conversation_id)
    public_stored = {k: v for k, v in stored.items() if k != "_expected_agent_binding"}
    return {"ok": True, "protocol": 2, "id": item_id, "receipt": accepted, "item": {**public_stored, "id": item_id}}


_input_schedule_locks: Dict[Tuple[str, str], asyncio.Lock] = {}


async def _spawn_send_queue_drain_run(
    user_id: str, conversation_id: str,
    k_conv_wire: Optional[str] = None, k_agent_wire: Optional[str] = None,
    *, reuse_ambient_keys: bool = False,
) -> None:
    # Coalesce same-process notifications while session loading awaits I/O.
    # SQLite leases remain the cross-process ownership authority.
    lock = _input_schedule_locks.setdefault((user_id, conversation_id), asyncio.Lock())
    async with lock:
        await _spawn_send_queue_drain_run_unlocked(user_id, conversation_id,
            k_conv_wire, k_agent_wire, reuse_ambient_keys=reuse_ambient_keys)


async def _spawn_send_queue_drain_run_unlocked(
    user_id: str,
    conversation_id: str,
    k_conv_wire: Optional[str] = None,
    k_agent_wire: Optional[str] = None,
    *,
    reuse_ambient_keys: bool = False,
) -> None:
    """待发队列非空且会话空闲时自主 self-call 起一个 send_queue_trigger run 消费队首。

    与 _spawn_user_interaction_resume_run 同款 in-process self-call；加密对话靠入队
    请求现场带的 k_conv_wire 提供 K_conv（服务端零知识不持久持钥）。竞态无害：
    起跑后队列已被别的 run 抢先弹空时，plan_step 直接收束（send_queue_empty）。

    ``reuse_ambient_keys``：调用方仍在**上一个 run 的 worker task 上下文**里（撤标后
    复查那条路），K_conv/K_agent contextvar 还活着且被 create_task 复制进来 —— 直接
    复用，不要求 wire。此时不持久化任何密钥，零知识不破。"""
    log = logging.getLogger(__name__)
    _can_reuse = False
    if not redis_client_user or not user_id or not conversation_id:
        return
    try:
        if send_queue_count(user_id, conversation_id) <= 0:
            _bg_trigger_log.info("SKIP(待发队列空) conv=%s", conversation_id)
            return
        active_id = runtime.active_run(conversation_id, owner_id=user_id)
        if active_id is not None:
            if _protected_wait.is_protected_run(active_id):
                active = runtime.runs.find(conversation_id)
                if active is not None and active.id == active_id and active.task is not None:
                    active.task.add_done_callback(lambda _: asyncio.create_task(
                        _spawn_send_queue_drain_run(user_id, conversation_id, k_conv_wire, k_agent_wire,
                                                    reuse_ambient_keys=reuse_ambient_keys)
                    ))
            _bg_trigger_log.info("SKIP(active run, 交给收束点消费) conv=%s", conversation_id)
            return
        # 挂起中的会话不自动续：用户还没拍板那个确认/提问，待发条目留在队列里等
        # 续起后按序发（「挂起本就不该自动续」）。撤标后复查会把穿插残留扫进待发
        # 队列，所以这道门禁必须在这里、而不是只在收束点。
        pending_inputs = _inbound.pending(user_id, conversation_id)
        head: Optional[Dict[str, Any]] = None
        while pending_inputs:
            candidate = pending_inputs[0]
            if reuse_ambient_keys and candidate.get("state") == "waiting_key":
                candidate = next((entry for entry in pending_inputs if entry.get("state") != "waiting_key"), candidate)
                if candidate.get("state") == "waiting_key":
                    return  # All inputs need a newly supplied key; avoid empty-run loops.
            if "_expected_agent_binding" in candidate:
                from agent.conversation_system import protected_reply as _pr_queue
                raw_expected = candidate.get("_expected_agent_binding")
                expected_tuple: Optional[Tuple[str, str, str]] = None
                if isinstance(raw_expected, (list, tuple)):
                    raw_seq = cast(List[Any] | Tuple[Any, ...], raw_expected)
                    if len(raw_seq) == 3:
                        expected_tuple = (str(raw_seq[0]), str(raw_seq[1]), str(raw_seq[2]))
                if expected_tuple is None or _pr_queue.binding(redis_client_user, user_id, conversation_id) != expected_tuple:
                    _inbound.cancel(user_id, conversation_id, candidate["client_msg_id"], clear_payload=True)
                    _bg_trigger_log.warning(
                        "CANCEL(入队后加密 agent 绑定已变化，拒绝消费待发条目) conv=%s client_msg_id=%s",
                        conversation_id, candidate["client_msg_id"],
                    )
                    pending_inputs = _inbound.pending(user_id, conversation_id)
                    continue
            head = candidate
            break
        if head is None:
            return
        if _get_pending_user_interaction(user_id, conversation_id):
            if head.get("metadata", {}).get("supersede_suspension"):
                runtime.clear_session_suspended(conversation_id, owner_id=user_id,
                    reason="superseded_by_new_message")
            else:
                return  # Explicitly queued input waits for the user's interaction decision.
        # 「打算复用」不等于「真有得复用」：本函数也会从 sanitize 清陈旧指针那条路
        # 被叫到，那里没有 run 上下文、contextvar 是空的。当场验一下，空就退回原来
        # 的「缺 wire 就不起」判断，别 spawn 一个注定 400 的 run。
        if reuse_ambient_keys:
            try:
                from agent.crypto_system.crypto_context import get_active_kconv
                _can_reuse = get_active_kconv() is not None
            except Exception:
                _can_reuse = False
        conv_raw = redis_client_user.get(f"conversation:{user_id}:{conversation_id}")
        if conv_raw is None:
            _durable_input.restore_conversation_cache(redis_client_user, user_id, conversation_id)
            conv_raw = redis_client_user.get(f"conversation:{user_id}:{conversation_id}")

        _conv_meta: Dict[str, Any] = json.loads(conv_raw) if conv_raw else {}
        if (
            bool(_conv_meta.get("encrypted"))
            and not (k_conv_wire and k_conv_wire.strip())
            and not _can_reuse
        ):
            _inbound.waiting_for_key(user_id, conversation_id, "等待客户端提供会话密钥")
            _bg_trigger_log.warning("SKIP(加密对话缺 k_conv_wire) conv=%s", conversation_id)
            return
        # ── K_agent 门禁（此前缺失 → 40 次「SPAWN 后必 400」的直接成因）─────────────────
        # 目标绑加密 agent 时，run 入口 unwrap_request_keys 同样要 k_agent_wire。此前这里只守 K_conv，
        # 于是照常 SPAWN 一个注定 400 的 run，400 被 except 吞掉只剩一行日志，消息永远躺待发区。
        # 现在：缺钥先按 conv 级 keystash 桥兜底（与 _maybe_spawn_background_run_for_task 同款），
        # 还拿不到就**不发**这个注定失败的 run，落显式 SKIP-SPAWN 让它可观测。
        # 注意 _can_reuse 只证明 ambient 有 K_conv，**不保证有 K_agent**，故这里独立验。
        _tgt_aid = str(_conv_meta.get("bound_agent_id") or "").strip()
        if _tgt_aid and _agent_record_is_encrypted(user_id, _tgt_aid):
            _have_agent = bool(k_agent_wire and k_agent_wire.strip())
            if not _have_agent and _can_reuse:
                try:
                    from agent.crypto_system.crypto_context import get_active_kagent as _gka2
                    _have_agent = _gka2() is not None
                except Exception:
                    _have_agent = False
            if not _have_agent:
                _bridged = None
                try:
                    _, _na3 = _subagent_spawner_keystash_names_conv(conversation_id)
                    _bridged = _keystash.peek(_na3)
                except Exception:
                    _bridged = None
                if _bridged:
                    k_agent_wire = _wrap_kconv_wire(bytes(_bridged))
                    _have_agent = bool(k_agent_wire)
                    if _have_agent:
                        _bg_trigger_log.info(
                            "keystash 兜底命中（加密 agent conv 级 K_agent）conv=%s", conversation_id)
            if not _have_agent:
                _inbound.waiting_for_key(user_id, conversation_id, "等待客户端提供 agent 密钥")
                _bg_trigger_log.warning(
                    "SKIP-SPAWN(加密 agent 缺 K_agent：wire/ambient/keystash 全缺，待发条目留队列等带钥 run) conv=%s agent=%s",
                    conversation_id, _norm_agent_id(_tgt_aid),
                )
                return
    except Exception:
        log.exception("send_queue drain precheck failed conv=%s", conversation_id)
        return
    body: Dict[str, Any] = {"send_queue_trigger": True}
    head_meta: Dict[str, Any] = head.get("metadata") or {}
    if head_meta.get("device_id"):
        body["device_id"] = head_meta["device_id"]
    if "thinking_strength" in head_meta:
        body["thinking_strength"] = head_meta["thinking_strength"]

    if _can_reuse:
        # 入口 unwrap_request_keys 据此复用 contextvar 里已在的 K_conv/K_agent
        # （外部请求带上这个标记也无害：它们的 context 是干净的，取到 None 后照旧要 wire）
        body["internal_key_reuse"] = True
    if k_conv_wire and k_conv_wire.strip():
        body["k_conv_wire"] = k_conv_wire.strip()
    # 加密 bound agent：入口 unwrap_request_keys 要求 k_agent_wire，缺则 400（正是
    # 首夜事故：只带 k_conv_wire 被吞，消息搁浅）。前端入队与发消息同款双 wire 重发。
    if k_agent_wire and k_agent_wire.strip():
        body["k_agent_wire"] = k_agent_wire.strip()
    _bg_trigger_log.info(
        "SPAWN send_queue_trigger run conv=%s (k_conv_wire=%s k_agent_wire=%s ambient=%s)",
        conversation_id, bool(k_conv_wire), bool(k_agent_wire), _can_reuse,
    )
    try:
        await chat_stream(
            conversation_id=conversation_id,
            request=body,
            http_request=None,  # pyright: ignore[reportArgumentType] —— 内部自调用不带 HTTP 传输层事实（见 chat_stream 文档）
            user_id=user_id,
            x_flops_device_id=None,  # pyright: ignore[reportArgumentType] —— 同上
        )
    except HTTPException as he:
        # 落文件日志（bg_trigger.log）：console 会被滚掉，静默失败排查过一次就够了。
        _bg_trigger_log.warning(
            "FAIL send_queue_trigger self-call HTTP %s conv=%s detail=%s",
            he.status_code, conversation_id, he.detail,
        )
    except Exception:
        log.exception("send_queue_trigger self-call failed conv=%s", conversation_id)
        _bg_trigger_log.warning("FAIL send_queue_trigger self-call EXC conv=%s", conversation_id)


@app.get("/api/conversations/{conversation_id}/send_queue")
async def get_send_queue(conversation_id: str, user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """列出待发队列（content_ciphertext，由客户端用自己的 K_conv 解密显示）。"""
    if not redis_client_user:
        return {"ok": True, "items": []}
    return {"ok": True, "protocol": 2, "items": list_send_queue_items(redis_client_user, user_id, conversation_id)}


@app.delete("/api/conversations/{conversation_id}/send_queue/{item_id}")
async def delete_send_queue_item_endpoint(
    conversation_id: str, item_id: str, user_id: str = Depends(get_current_user_id)
):
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="storage unavailable")
    return {"ok": False, "removed": False, "protocol": 2,
            "message": "消息由服务端可靠投递；旧版客户端不能认领删除，请升级客户端。"}


@app.post("/api/conversations/{conversation_id}/send_queue/{item_id}/cancel")
async def cancel_durable_input(conversation_id: str, item_id: str,
                               user_id: str = Depends(get_current_user_id)):
    cancelled = await asyncio.to_thread(_inbound.cancel, user_id, conversation_id, item_id)
    return {"ok": cancelled, "cancelled": cancelled, "protocol": 2,
            "receipt": await asyncio.to_thread(_inbound.get, user_id, conversation_id, item_id)}


@app.post("/api/conversations/{conversation_id}/send_queue/drain")
async def drain_durable_input(conversation_id: str, request: Dict[str, Any],
                              user_id: str = Depends(get_current_user_id)):
    # This endpoint never claims/deletes a message. Keys are transient execution capabilities.
    await _spawn_send_queue_drain_run(user_id, conversation_id,
        str(request.get("k_conv_wire") or "") or None,
        str(request.get("k_agent_wire") or "") or None)
    return {"ok": True, "protocol": 2}


@app.get("/api/conversations/{conversation_id}/inbound/{client_msg_id}")
async def get_input_receipt(conversation_id: str, client_msg_id: str,
                            user_id: str = Depends(get_current_user_id)):
    result = await asyncio.to_thread(_inbound.get, user_id, conversation_id, client_msg_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Message receipt not found")
    return {"ok": True, "receipt": result, "protocol": 2}


@app.post("/api/conversations/{conversation_id}/send_queue/{item_id}/inject")
async def inject_send_queue_item_endpoint(
    conversation_id: str, item_id: str, user_id: str = Depends(get_current_user_id)
):
    """「立刻穿插」：把某条待发消息移出待发队列 → 进穿插队列，活跃 run 的 tool-loop 边界 drain
    成 arrival=injection 喂进当前 run（下一轮可见）。无活跃 run → 409（前端仅在跑时显示该按钮）。"""
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="storage unavailable")
    key = f"conversation:{user_id}:{conversation_id}"
    try:
        # 只需 active_chat_v2_run_id：直接读根 key（权威源），不装载消息
        _raw_m = redis_client_user.get(key)
        conv: Dict[str, Any] = json.loads(_raw_m) if _raw_m else {}
    except Exception:
        conv = {}
    if not str(conv.get("active_chat_v2_run_id") or "").strip():
        raise HTTPException(status_code=409, detail="no active run to inject into")
    if not await asyncio.to_thread(_inbound.request_injection, user_id, conversation_id, item_id):
        raise HTTPException(status_code=409, detail="消息已被消费或已取消，请刷新状态")
    return {"ok": True, "injected": item_id, "protocol": 2}



# ─────────────────────────────────────────────────────────────────────────────
#  Kernel event → SSE wire mapping (product side).
#
#  The agent loop (chat_stream → generate_response) is being converted to yield
#  structured ``flops_agent.entities.events`` objects instead of raw SSE strings.  This
#  ``to_sse`` reproduces the exact byte format each event used to be emitted as,
#  so the conversion is a pure transport reformat — the frontend parses the same
#  JSON frames.  During migration the generator yields a MIX of already-formatted
#  SSE strings (not yet converted) and event objects; ``_sse_serialize`` below
#  normalizes both so downstream consumers (run.append / SSE-encrypt) only ever
#  see strings.
# ─────────────────────────────────────────────────────────────────────────────
def to_sse(event: Any) -> str:
    """Serialize one kernel event to its SSE ``data:`` frame (byte-faithful)."""
    e = event
    if isinstance(e, _ev.TextDelta):
        return f"data: {json.dumps({'content': e.text, 'done': False})}\n\n"
    if isinstance(e, _ev.ReasoningDelta):
        if e.phase == "start":
            return f"data: {json.dumps({'type': 'thinking'})}\n\n"
        return f"data: {json.dumps({'type': 'thinking_delta', 'content': e.text, 'done': False})}\n\n"
    if isinstance(e, _ev.ToolCallStarted):
        return f"data: {json.dumps({'type': 'tool_call_start', 'index': e.index, 'name': e.name})}\n\n"
    if isinstance(e, _ev.ToolCallArgsDelta):
        return f"data: {json.dumps({'type': 'tool_call_delta', 'index': e.index, 'arguments_delta': e.args_delta})}\n\n"
    if isinstance(e, _ev.ToolCallReady):
        return f"data: {json.dumps({'type': 'tool_call_ready', 'index': e.index, 'name': e.name, 'arguments': e.arguments}, ensure_ascii=False)}\n\n"
    if isinstance(e, _ev.ToolExecuting):
        return f"data: {json.dumps({'type': 'tool_call_executing', 'index': e.index})}\n\n"
    if isinstance(e, _ev.ToolResultDelta):
        return f"data: {json.dumps(_sse_tool_result_chunk_payload(e.index, e.delta), ensure_ascii=False)}\n\n"
    if isinstance(e, _ev.ToolResult):
        return f"data: {json.dumps({'type': 'tool_result', 'tool_name': e.name, 'result': e.result, 'index': e.index})}\n\n"
    if isinstance(e, _ev.StepCompleted):
        return f"data: {json.dumps({'type': 'step_complete', 'step': e.step + 1})}\n\n"
    if isinstance(e, _ev.LoopFinished):
        return f"data: {json.dumps({'content': '', 'done': True, 'send_queue_pending': e.pending_input_count})}\n\n"
    if isinstance(e, _ev.InteractionRequested):
        # 工具要问人（框架挂起前发）。选择题沿用客户端已消费的 ask_user_question_required 帧；
        # 其它种类走通用帧（目前没有：敏感确认 / 授权仍由产品 after_execute 自发各自的帧）。
        if e.kind == "ask_user_question":
            return f"data: {json.dumps({'type': 'ask_user_question_required', 'tool_name': e.tool_name, 'index': e.index, 'questions': e.payload.get('questions')}, ensure_ascii=False)}\n\n"
        return f"data: {json.dumps({'type': 'interaction_requested', 'kind': e.kind, 'tool_name': e.tool_name, 'index': e.index, 'tool_call_id': e.tool_call_id, 'payload': e.payload}, ensure_ascii=False)}\n\n"
    if isinstance(e, _ev.InteractionResolved):
        # 续起：用户回应已注入成挂起工具的结果。带 resumed + tool_call_id，客户端据此把「那张挂起/
        # 提交中的工具卡」精确置为 completed（安全审核 / ask / 批量标题 / 档B访问 共用）。
        return f"data: {json.dumps({'type': 'tool_result', 'tool_name': e.tool_name, 'result': e.result, 'resumed': True, 'tool_call_id': e.tool_call_id}, ensure_ascii=False)}\n\n"
    if isinstance(e, _ev.Suspended):
        # 挂起 = 本轮正常结束（客户端与 done 同样收尾），帧体就是挂起标记。
        return f"data: {json.dumps({'type': 'suspended_awaiting_user', **e.marker, 'done': True}, ensure_ascii=False)}\n\n"
    if isinstance(e, _ev.Cancelled):
        return f"data: {json.dumps({'type': 'cancelled', 'done': True})}\n\n"
    if isinstance(e, _ev.Error):
        from agent.tools.subagent.api import model_error_from_exception
        payload: Dict[str, Any] = {'content': '', 'error': e.message, 'done': True}
        terminal = model_error_from_exception(e.exc)
        if terminal:
            payload['terminal_error'] = terminal
        return f"data: {json.dumps(payload)}\n\n"
    if isinstance(e, _ev.LLMStreamRetrying):
        # Issue #6：流中途断开自动重发。旧前端不识别该 type 会忽略 —— 复位半截
        # 气泡的渲染由 FlopsDesktop 侧 companion 改动消费。
        return f"data: {json.dumps({'type': 'llm_retrying', 'attempt': e.attempt, 'max_attempts': e.max_attempts, 'backoff_s': e.backoff_s, 'partial_len': e.partial_len, 'exc_type': e.exc_type})}\n\n"
    if isinstance(e, _ev.ProductEvent):
        return f"data: {json.dumps(e.payload, ensure_ascii=e.ensure_ascii)}\n\n"
    raise TypeError(f"to_sse: unknown event type {type(e).__name__}")


async def _sse_serialize(gen: AsyncIterator[Any]) -> AsyncIterator[str]:
    """Normalize a mixed stream of SSE strings + kernel events to SSE strings.

    Pass-through for ``str`` (already-formatted frames not yet converted);
    ``to_sse`` for event objects.  Lets the loop body migrate incrementally.
    """
    async for item in gen:
        yield item if isinstance(item, str) else to_sse(item)


def _open_conversation_session_log(user_id: str, conversation_id: str):
    """打开该对话的 LLM 会话日志（追加）并挂上 _session_log_file contextvar；失败静默返 None。"""
    try:
        user_dir = Path(__file__).resolve().parent / "logs" / "llm_logs" / _sanitize_log_path(user_id)
        user_dir.mkdir(parents=True, exist_ok=True)
        f = open(user_dir / (_sanitize_log_path(conversation_id) + ".log"), "a", encoding="utf-8")
        _session_log_file.set(f)
        return f
    except Exception:
        return None


def _regenerate_confirm_detail(req: ChatRequest, session: FlopsSession, exc: TruncationNeedsConsent) -> Dict[str, Any]:
    """框架 TruncationNeedsConsent → 产品 409 payload（重答确认流）。

    计数一律取自异常（框架用 FlopsSession.is_user_turn 判定，与前端 after_user_index
    口径一致——守卫只在真丢独立用户回合时才抛，绝不会出现「0 条」凭空确认）。
    user 锚再补 preview 等确认框字段。"""
    detail: Dict[str, Any] = {
        "error": "non_latest_regenerate_requires_confirm",
        "message": (
            "重新处理的锚点之后还有用户消息，继续会丢掉它们。"
            "客户端确认后带 confirm_non_latest_regenerate=true 重试。"
        ),
        "messages_to_drop": exc.dropped,
        "user_messages_to_drop": exc.dropped_user_messages,
        "total_messages": exc.total,
    }
    if req.regenerate_user_message_id:
        detail["regenerate_user_message_id"] = req.regenerate_user_message_id
        return detail
    if req.regenerate_reply_message_id:
        detail["regenerate_reply_message_id"] = req.regenerate_reply_message_id
        return detail
    if req.regenerate_after_message_id:
        detail["regenerate_after_message_id"] = req.regenerate_after_message_id
        return detail
    if req.regenerate_after_task_id:
        detail["regenerate_after_task_id"] = req.regenerate_after_task_id
        return detail
    # user 锚：补 target/latest preview（前端确认框展示用）
    turns = session.user_turns()
    n = req.after_user_index if (req.after_user_index is not None
                                 and 0 <= req.after_user_index < len(turns)) else len(turns) - 1
    from agent.conversation_system.message_normalize import _extract_text_from_message_content as _txt  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
    detail["after_user_index"] = n
    detail["latest_user_index"] = len(turns) - 1
    detail["target_preview"] = (_txt(session.messages[turns[n]].get("content") or "") or "")[:120] if turns else ""
    detail["latest_preview"] = (_txt(session.messages[turns[-1]].get("content") or "") or "")[:120] if turns else ""
    return detail


def _flops_session_log_open(user_id: str, conversation_id: str):
    """Runner 注入的会话日志开启器：打开文件 + 挂 contextvar，close() 一并还原。"""
    f = _open_conversation_session_log(user_id, conversation_id)

    class _Handle:
        def close(self) -> None:
            _session_log_file.set(None)
            if f is not None:
                try:
                    f.close()
                except Exception:
                    pass

    return _Handle()


def _sse_response(stream: AsyncIterator[str], *, force_kconv: Optional[bytes] = None) -> StreamingResponse:
    """SSE 出口统一形状。加密对话把每个 chunk 整体加密成 encrypted_chunk（客户端用 K_conv
    解开还原内层 JSON 分发），明文对话 pass-through。force_kconv 显式带钥 —— contextvar
    在 worker task 里可能丢，不能依赖环境。"""
    from agent.crypto_system.sse_crypto import maybe_encrypt_sse_stream
    return StreamingResponse(
        maybe_encrypt_sse_stream(stream, force_kconv=force_kconv),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # 禁用 nginx 缓冲
            "Content-Type": "text/event-stream",
            "Transfer-Encoding": "chunked",
        },
    )


async def _chat_v2_clear_stale_active_marker(
    user_id: str, conversation_id: str, key: str, run_id_from_client: str
) -> None:
    """订阅端要找的 run 已不存在：根 meta 还挂着这个 run_id 的 active 标记就剥掉并广播。

    纯 meta 操作 —— 仅读根 meta，不再全量加载/解密消息历史。"""
    if not run_id_from_client:
        return
    try:
        conv_stale = await asyncio.to_thread(
            hybrid_store.load_conversation_meta,
            redis_client_user,
            user_id,
            conversation_id,
            include_summaries=False,
        )
        if (
            conv_stale
            and str(conv_stale.get("active_chat_v2_run_id") or "").strip() == run_id_from_client
        ):
            await asyncio.to_thread(
                patch_conversation_root_meta,
                redis_client_user, key,
                remove_fields=["active_chat_v2_run_id", "active_chat_v2_run_started_at"],
            )
            await _inbox_sse_notify_conversation_run(user_id, conversation_id, False, run_id=run_id_from_client)
    except Exception:
        pass



from contextlib import AsyncExitStack, asynccontextmanager
from agent.conversation_system import protected_wait as _protected_wait


def _chat_has_shared_run_store() -> bool:
    return _chatv2_store is not None and getattr(runtime, "run_store", None) is _chatv2_store


@asynccontextmanager
async def _chat_start_gate(
    user_id: str, conversation_id: str, *, wait_for_slot: bool = True, wait_seconds: Optional[float] = 5.0,
) -> AsyncGenerator[None, None]:
    """Serialize run admission for one conversation inside the process that owns it.

    In-process by design (see ``agent.conversation_system.admission``): the slot dies with
    the process, so a reload can never leave a lock behind for the next worker to wait out.
    ``wait_for_slot=False`` never waits; ``wait_seconds=None`` waits as long as the live
    holder needs (internal resumes, which must not fail just because admission is busy)."""
    store = _chatv2_store
    if store is None or not _chat_has_shared_run_store():
        raise HTTPException(503, "Chat storage unavailable")
    slot = AsyncExitStack()
    try:  # only the acquire is translated; errors from the guarded block pass through untouched
        await slot.enter_async_context(
            _admission_gate.admit(
                conversation_id, slot_key=f"{user_id}:{conversation_id}",
                timeout=wait_seconds if wait_for_slot else 0,
            )
        )
    except _admission.AdmissionBusy:
        raise HTTPException(409, "Chat admission busy") from None
    except _admission.NotOwner:
        raise HTTPException(421, "Conversation is served by another shard") from None
    async with slot:
        yield


@app.post("/api/conversations/{conversation_id}/protected-wait/{wait_id}/{phase}")
async def protected_wait_turn(
    conversation_id: str, wait_id: str, phase: str, request: Dict[str, Any],
    http_request: Request, user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """Advance a durable receipt with a request-scoped receipt key."""
    if not (http_request.headers.get("Authorization") or "").lower().startswith("bearer "):
        raise HTTPException(403, "Authenticated Desktop request required")
    origin = request.get("origin")
    aid = request.get("agent_id")
    binding_id = request.get("binding_id")
    if (phase not in ("registered", "terminal") or not isinstance(origin, str) or not origin
            or not isinstance(aid, str) or not aid or not isinstance(binding_id, str) or not binding_id):
        raise HTTPException(404, "Receipt unavailable")
    binding: Dict[str, str] = {
        "conversationId": conversation_id, "agentId": aid, "origin": origin,
        "phase": phase, "id": binding_id,
    }
    from agent.conversation_system import protected_reply

    xdata = _external_wait.data
    eid = xdata.event_id_for(wait_id, phase)

    def load() -> Optional[Tuple[Dict[str, Any], str]]:
        from agent.conversation_system.data.message import get_message, message_canonical_state
        scope = xdata.protected_receipt_scope(user_id, conversation_id, wait_id, phase)
        if (scope is None or (scope["origin"], scope["agent_id"], scope["binding_id"]) != (origin, aid, binding_id)
                or _external_wait_notification_protection(user_id, conversation_id) != aid):
            return None
        current_binding = _external_wait_agent_binding(user_id, conversation_id)
        if scope["binding_revision"] is not None and (
            current_binding is None or scope["binding_revision"] != list(current_binding)
        ):
            return None
        delivered = bool(scope["delivered"] or _external_wait_receipt_in_history(conversation_id, eid))
        if not delivered:
            return scope, ""
        mid = "task-event-" + eid
        if message_canonical_state(conversation_id, mid, owner_id=user_id) is not True:
            return None
        event: Dict[str, Any] = (get_message(conversation_id, mid) or {}).get("task_event") or {}
        blob = event.get("notification_agent_ciphertext")
        if (not isinstance(blob, str) or event.get("notification_conversation_id") != conversation_id
                or (event.get("kind"), event.get("phase"), event.get("notification_agent_id"),
                    event.get("origin"), event.get("notification_binding_id"), event.get("wait_id"))
                != ("external_wait", phase, aid, origin, binding_id, wait_id)):
            return None
        return {**scope, "delivered": True}, blob

    found = await asyncio.to_thread(load)
    if found is None:
        raise HTTPException(404, "Receipt unavailable")
    digest = request.get("notification_digest")
    if digest is not None:
        if not found[0]["delivered"]:
            return {"state": "pending"}
        if digest != _hashlib.sha256(found[1].encode("utf-8")).hexdigest():
            raise HTTPException(404, "Receipt unavailable")
        return {"state": "available"}
    if not found[0]["delivered"]:
        await _external_wait_deliver(eid)
        found = await asyncio.to_thread(load)
        if found is None:
            raise HTTPException(404, "Receipt unavailable")
        if not found[0]["delivered"]:
            return {"state": "pending" if request.get("receipt_key_wire") else "waiting_for_key"}
    wire = request.get("receipt_key_wire")
    if wire is None:
        await asyncio.to_thread(xdata.wait_for_protected_receipt_key, eid)
        return {"state": "waiting_for_key"}
    if not isinstance(wire, str) or not wire or len(wire) > 4096:
        raise HTTPException(403, "Receipt key unavailable")
    try:
        receipt_key = decrypt_with_transport_priv(TRANSPORT_KEY, base64.b64decode(wire, validate=True))
    except Exception:
        raise HTTPException(403, "Receipt key unavailable") from None
    if len(receipt_key) != 32:
        raise HTTPException(403, "Receipt key unavailable")

    # Core displays the authorized receipt title when this attempt returns. It
    # retries on 409, so leave the chat admission slot to its current holder.
    async with _chat_start_gate(user_id, conversation_id, wait_for_slot=False):
        found = await asyncio.to_thread(load)
        if found is None:
            raise HTTPException(404, "Receipt unavailable")
        scope, blob = found
        notification = _protected_wait.open_receipt(blob, receipt_key, binding)
        if notification is None:
            raise HTTPException(403, "Receipt key unavailable")
        if scope["standard_run_id"]:
            from agent.conversation_system.data import completions

            standard_run_id = str(scope["standard_run_id"])
            store = _chatv2_store
            run_meta = await asyncio.to_thread(store.get_meta, standard_run_id) if store else None
            status = run_meta.status if run_meta is not None else await asyncio.to_thread(
                completions.status, user_id, conversation_id, standard_run_id,
            )
            state = "accepted"
            if status in ("failed", "interrupted", "interrupted_by_reload"):
                state = "execution_failed"
            elif status in ("stopped", "cancelled"):
                state = "stopped"
            return {"state": state, "run_id": standard_run_id, "run_status": status}
        if scope["result"]:
            return {"state": "ready", "ciphertext": scope["result"]}
        if not notification:
            return {"state": "empty"}
        if (await runtime.active_run_async(conversation_id, owner_id=user_id)
                or _get_live_pending_user_interaction(user_id, conversation_id)
                or send_queue_count(user_id, conversation_id)):
            return {"state": "pending"}
        session = await runtime.load_session(conversation_id, owner_id=user_id, create_if_missing=False)
        if session is None:
            raise HTTPException(404, "Receipt unavailable")
        authorization = await asyncio.to_thread(
            protected_reply.RunAuthorization.admit, redis_client_user, user_id, conversation_id, aid,
        )
        if authorization is None:
            raise HTTPException(404, "Receipt unavailable")
        from hmac import compare_digest
        from agent.conversation_system.agent_run_crypto import AgentRunCrypto, receipt_key_for_agent
        from agent.conversation_system.data import run_boundary

        raw_agent_wire = request.get("k_agent_wire")
        if not isinstance(raw_agent_wire, str) or not raw_agent_wire or len(raw_agent_wire) > 4096:
            return {"state": "waiting_for_key"}
        try:
            agent_key = decrypt_with_transport_priv(TRANSPORT_KEY, base64.b64decode(raw_agent_wire, validate=True))
        except Exception:
            raise HTTPException(403, "Agent key unavailable") from None
        if len(agent_key) != 32 or not compare_digest(receipt_key, receipt_key_for_agent(agent_key, binding)):
            raise HTTPException(403, "Agent key does not match the receipt")

        run_id = uuid.uuid4().hex
        run_crypto = AgentRunCrypto(authorization, run_id, agent_key, eid, notification)
        if not await asyncio.to_thread(run_crypto.authorized, redis_client_user):
            raise HTTPException(404, "Receipt unavailable")
        if _protected_wait.open_receipt(blob, receipt_key, binding,
                                        binding_revision=authorization.binding_revision) is None:
            raise HTTPException(403, "Receipt binding is no longer current")
        anchor = "task-event-" + eid
        try:
            anchor_index = await asyncio.to_thread(session.index_of, anchor)
        except MessageNotFound:
            raise HTTPException(404, "Receipt unavailable") from None
        request_context = parse_chat_request(
            {"background_trigger": True},
            device_header=http_request.headers.get("X-Flops-Device-Id"),
        )
        request_context.background_event_anchor = anchor
        if not await asyncio.to_thread(xdata.claim_standard_receipt, eid, run_id, time.time()):
            return {"state": "pending"}
        await asyncio.to_thread(
            run_boundary.record,
            user_id=user_id, conversation_id=conversation_id, run_id=run_id,
            messages=session.messages, start_exclusive_end=anchor_index, trigger_kind="background",
        )
        run = cast(_ChatV2Run, runtime.start(
            session, run_id=run_id, context=request_context, keys={
                "k_conv": None, "k_agent": agent_key, "bound_agent_authorization": authorization,
                "agent_run_crypto": run_crypto,
            },
        ))
        run.user_id = user_id
        run.conversation_id = conversation_id
        await run.initialize_store()
    return {"state": "accepted", "run_id": run_id, "run_status": "running"}


@app.post("/api/conversations/{conversation_id}/chat_v2")
async def chat_stream(
    conversation_id: str,
    request: Dict[str, Any],
    http_request: Request,
    user_id: str = Depends(get_current_user_id),
    x_flops_device_id: str = Header(None, alias="X-Flops-Device-Id"),
) -> StreamingResponse:
    if _protected_wait.is_protected_run(str(request.get("internal_resume_run_id") or "").strip()):
        raise HTTPException(409, "Protected receipt requires a fresh key")
    if not _chat_has_shared_run_store() or (request.get("subscribe_only") and not any(request.get(field) for field in (
        "internal_resume_run_id", "background_trigger", "resume_user_interaction", "send_queue_trigger",
    ))):
        return await _chat_stream(conversation_id, request, http_request, user_id, x_flops_device_id)
    # Recovery resumes wait out a live holder instead of failing the interrupted run.
    internal_resume = http_request is None and bool(request.get("internal_resume_run_id"))  # pyright: ignore[reportUnnecessaryComparison] —— 内部自调用传 None（见 _chat_stream docstring）
    resume_wait: Optional[float] = None if internal_resume else 5.0
    async with _chat_start_gate(user_id, conversation_id, wait_seconds=resume_wait):
        return await _chat_stream(conversation_id, request, http_request, user_id, x_flops_device_id)


async def _chat_stream(
    conversation_id: str, request: Dict[str, Any], http_request: Request, user_id: str, x_flops_device_id: str,
) -> StreamingResponse:
    """流式对话接口（SSE）：装载 → 贡献落位 → 起 run → 订阅流。每个调用独立并发，
    对话内轮次与工具调用串行。

    服务端内部起 run（恢复续跑 / 后台触发 / 挂起续起）**直接调本函数并传
    ``http_request=None``**：内部调用没有传输层事实（path / client_ip /
    Authorization 取内部默认），不构造假 Request 伪装 HTTP。"""
    # wire 只在本请求内消费；不得进入 ChatRequest / runner context / 消息 metadata。
    ref_credentials = request.pop(_conversation_refs.CREDENTIALS_FIELD, None)
    _req = parse_chat_request(
        request,
        device_header=x_flops_device_id,
        client_ip=(  # pyright: ignore[reportArgumentType] —— 解析可得 None（历史行为原样透传）；需在 request_intent 侧标 Optional
            _get_client_ip_from_request(http_request) if http_request is not None else "internal"  # pyright: ignore[reportUnnecessaryComparison] —— 内部自调用传 None（见 docstring）
        ),
        authorization=(
            (http_request.headers.get("Authorization") or "").strip()
            if http_request is not None else ""  # pyright: ignore[reportUnnecessaryComparison] —— 同上
        ),
    )
    authorization = _req.authorization
    request_id = _req.request_id
    request_start_time = _req.received_at
    # 加密对话用 contextvar 透传 K_conv 给 store.py；这里先 None 占位，让外层 except
    # 能无脑 reference 而不撞 NameError（异常可能发生在 K_conv 初始化之前的任何点）
    _kconv_token = None
    _kagent_token = None  # 同理，K_agent contextvar 透传给 agent storage / memory steward
    # 实际密钥字节：仅在本请求内存里持有；运行期不进 keystash，只在 SIGTERM flush（见
    # _inflight_run_keys 与早期 SIGTERM wrapper）。加密对话才会赋值；非加密保持 None。
    _kconv_bytes: Optional[bytes] = None
    _kagent_bytes: Optional[bytes] = None
    # 本请求登记进 _inflight_run_keys 的 run_id（None=未登记）；供异常早抛时清理，避免泄漏内存登记。
    # 仅在「未 spawn worker 就出错」时由 except 清；正常 spawn 后由 worker 终态清，故 except 里要判断。
    _inflight_registered_rid: Optional[str] = None
    try:
        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} ========== 收到聊天请求 ==========")
        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 用户ID: {user_id}, 对话ID: {conversation_id}")

        key = f"conversation:{user_id}:{conversation_id}"
        if not redis_client_user.exists(key):  # pyright: ignore[reportOptionalMemberAccess] -- request storage is initialized
            await asyncio.to_thread(_durable_input.restore_conversation_cache, redis_client_user, user_id, conversation_id)
        if not redis_client_user.exists(key):  # pyright: ignore[reportOptionalMemberAccess] -- request storage is initialized
            logger.error(f"[{request_id}] {get_time_offset(request_start_time)} 对话不存在: {conversation_id}")
            raise HTTPException(status_code=404, detail="Conversation not found")

        # 每请求密钥解包（conversation_system/request_keys）：零知识 —— 服务端不持钥，
        # K_conv / K_agent 由客户端用传输公钥包好带上来，当场解开放进 contextvar，
        # 本请求生命周期内使用，finally 还原。判断不出加密状态一律 503 拒绝。
        from agent.identity_system.storage import _agent_record_key  # pyright: ignore[reportPrivateUsage] —— 产品层跨模块共用的内部 helper
        # internal_key_reuse：撤标后复查 spawn 的 drain run —— 它由 create_task 从上一个
        # run 的 worker context 里复制而来，K_conv/K_agent contextvar 还在，直接复用而不
        # 要求 wire（wire 缺失被吞成 400 正是 d56d909 那类「消息搁浅」的来源）。
        # 双门：既要 body 标记，又要意图本身是服务端自调用。外部请求即便两个都伪造也拿不到
        # 好处 —— 它们的 context 是干净的，get_active_kconv() 取到 None 后照旧要求 wire。
        _internal_key_reuse = bool(
            _req.body.get("internal_key_reuse") and _req.intent.is_internal
        )
        from agent.conversation_system import protected_reply
        bound_agent_revision = None
        if _req.body.get("k_agent_wire") or _req.internal_resume or _internal_key_reuse:
            bound_agent_revision = await asyncio.to_thread(
                protected_reply.binding, redis_client_user, user_id, conversation_id,
            )
        _kconv_bytes, _kagent_bytes, _kconv_token, _kagent_token = unwrap_request_keys(
            transport_key=TRANSPORT_KEY,
            conv_raw_meta=redis_client_user.get(key),  # pyright: ignore[reportOptionalMemberAccess] —— 同上
            body=_req.body,
            internal_resume=_req.internal_resume or _internal_key_reuse,
            load_agent_raw=lambda aid: redis_client_user.get(_agent_record_key(user_id, aid)),  # pyright: ignore[reportOptionalMemberAccess] —— 同上
            log=logger,
            log_prefix=f"[{request_id}] ",
        )

        bound_agent_authorization = None
        if _kconv_bytes is None and _kagent_bytes is not None:
            if bound_agent_revision is None or bound_agent_revision != await asyncio.to_thread(
                protected_reply.binding, redis_client_user, user_id, conversation_id,
            ):
                raise HTTPException(409, "Agent binding changed during key admission")
            bound_agent_authorization = protected_reply.RunAuthorization(
                user_id, conversation_id, bound_agent_revision,
            )

        if not _req.intent.starts_execution:
            # 接流分支：不改历史、不起 run —— 找到正在跑的 run 挂上订阅流即返回。
            run = await _chat_v2_get_run(user_id, conversation_id, _req.run_id_from_client)
            if run is None:
                await _chat_v2_clear_stale_active_marker(user_id, conversation_id, key, _req.run_id_from_client)
                raise HTTPException(status_code=404, detail="chat_v2 run not found")
            return _sse_response(
                _chat_v2_subscribe_stream(run, replay_from=max(0, _req.replay_from)),
                force_kconv=_kconv_bytes,
            )

        _specialist_meta: Dict[str, Any] = json.loads(redis_client_user.get(key) or "{}") if redis_client_user else {}
        if _specialist_meta.get("purpose") == "x_research":
            raise HTTPException(403, "X 研究会话仅可通过 subagent_continue 续接，不接受普通聊天请求。")

        _req.validate()
        if _req.intent is Intent.NEW_MESSAGE:
            _adoption_raw = _req.body.get("protected_recommendation_adoption")
            # Only attach _expected_agent_binding to explicit protected recommendation
            # adoptions; ordinary typed/dictated/edited user messages keep standard
            # queue/delivery semantics without extra cancellation constraints.
            _expected_binding_for_queue: Optional[Tuple[str, str, str]] = (
                bound_agent_authorization.binding_revision
                if (_adoption_raw is not None and bound_agent_authorization is not None)
                else None
            )

            async def _admit_new_message() -> Dict[str, Any]:
                if _adoption_raw is not None:
                    from agent.conversation_system import protected_reply, reply_recommendations
                    if not isinstance(_adoption_raw, dict):
                        raise HTTPException(400, "Invalid protected recommendation adoption")
                    _adoption_dict = cast(Dict[str, Any], _adoption_raw)
                    _ad_scope = protected_reply.parse_scope(_adoption_dict.get("scope"), user_id, conversation_id)
                    _ad_options_id = _adoption_dict.get("options_id")
                    if (
                        _ad_scope is None
                        or not isinstance(_ad_options_id, str)
                        or not _ad_options_id
                        or _ad_options_id != _ad_scope.source_run_id
                        or set(_adoption_dict) != {"scope", "options_id"}
                    ):
                        raise HTTPException(400, "Invalid protected recommendation adoption")
                    _scope_binding = (
                        _ad_scope.agent_id,
                        _ad_scope.binding_revision,
                        _ad_scope.agent_key_revision,
                    )
                    if (
                        bound_agent_authorization is None
                        or bound_agent_authorization.binding_revision != _scope_binding
                        or not await asyncio.to_thread(
                            protected_reply.authorized, redis_client_user, _ad_scope, tail=False,
                        )
                    ):
                        raise HTTPException(409, "Protected recommendation is no longer authorized")
                    _client_mid = str(_req.body.get("client_msg_id") or "").strip()
                    _existing_receipt = (
                        await asyncio.to_thread(_inbound.get, user_id, conversation_id, _client_mid)
                        if _client_mid
                        else None
                    )
                    if _existing_receipt is None:
                        _ordinary = (
                            _ad_scope.source_run_id,
                            _ad_scope.source_message_id,
                            _ad_scope.source_message_version,
                            False,
                        )
                        if (
                            await runtime.active_run_async(conversation_id, owner_id=user_id)
                            or await asyncio.to_thread(
                                reply_recommendations._current, redis_client_user, user_id, conversation_id,  # pyright: ignore[reportPrivateUsage] — same gate as publishing
                            ) != _ordinary
                            or not await asyncio.to_thread(
                                protected_reply.offer_published, _ad_scope, _ad_options_id,
                            )
                            or await asyncio.to_thread(
                                lambda: protected_reply.store().read_offer(
                                    _ad_scope,
                                    _ad_options_id,
                                    lambda s: protected_reply.authorized(redis_client_user, s, tail=True),
                                )
                            ) is None
                        ):
                            raise HTTPException(409, "Protected recommendation is no longer authorized")
                    elif _existing_receipt.get("state") == "cancelled":
                        raise HTTPException(409, "Protected recommendation is no longer authorized")
                _accept_meta = json.loads(redis_client_user.get(key) or "{}")  # pyright: ignore[reportOptionalMemberAccess] -- request storage is initialized
                apply_flowdoc_auth_meta(redis_client_user, key, _accept_meta, authorization,
                    log=logger, log_prefix=f"[{request_id}] ")
                apply_client_context_meta(redis_client_user, key, _accept_meta, _req.body.get("client_context"),
                    log=logger, log_prefix=f"[{request_id}] ")
                _enqueue_payload: Dict[str, Any] = {
                    **_req.body,
                    _conversation_refs.CREDENTIALS_FIELD: ref_credentials,
                }
                return await _enqueue_send_message_internal(
                    conversation_id, _enqueue_payload, user_id, x_flops_device_id,
                    from_chat_stream=True, expected_agent_binding=_expected_binding_for_queue,
                )

            # External chat_stream already holds _chat_start_gate(user_id, conversation_id)
            # across admission and enqueue, serializing against concurrent chat_v2 adoptions,
            # legacy POST /protected-replies, and conversation agent rebinding.
            accepted = await _admit_new_message()
            async def acceptance_stream():
                if _expected_binding_for_queue is not None:
                    from agent.conversation_system import protected_reply as _pr_accept
                    if await asyncio.to_thread(
                        _pr_accept.binding, redis_client_user, user_id, conversation_id,
                    ) != _expected_binding_for_queue:
                        await asyncio.to_thread(_inbound.cancel, user_id, conversation_id, accepted["id"], clear_payload=True)
                        yield "data: " + json.dumps(
                            {"error": "Agent binding changed before chat execution", "error_status": 409, "done": True},
                            ensure_ascii=False,
                        ) + "\n\n"
                        return
                yield "data: " + json.dumps({"type": "input_accepted", **accepted}, ensure_ascii=False) + "\n\n"
                await _spawn_send_queue_drain_run(user_id, conversation_id,
                    str(_req.body.get("k_conv_wire") or "") or None,
                    str(_req.body.get("k_agent_wire") or "") or None)
                active_id = runtime.active_run(conversation_id, owner_id=user_id)
                active = (
                    await _chat_v2_get_run(user_id, conversation_id, active_id)
                    if active_id and not _protected_wait.is_protected_run(active_id)
                    else None
                )
                if active is not None:
                    async for frame in _chat_v2_subscribe_stream(active):
                        yield frame
                else:
                    yield 'data: {"done":true,"accepted_only":true}\n\n'
            response = _sse_response(acceptance_stream(), force_kconv=_kconv_bytes)
            response.headers["X-Flops-Input-Id"] = str(accepted["id"])
            return response

        if _chatv2_store is not None and _chat_has_shared_run_store():
            latest = await asyncio.to_thread(_chatv2_store.get_latest_run_id, user_id, conversation_id)
            if _protected_wait.is_protected_run(latest) and await asyncio.to_thread(_chat_v2_run_is_live, latest):
                raise HTTPException(409, "Protected receipt is being processed")

        # 组合合法性（400 序列与文案在 ChatRequest.validate，逐条与历史内联同序同文）
        _req.validate()
        _req.log_user_message(logger, f"[{request_id}] {get_time_offset(request_start_time)} ")


        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 装载会话（runtime.load_session → FlopsDatabase，SQLite source-of-truth）")
        # Run 统一：会话装载走框架 load_session（Database 细粒度原语组装）。底层读与
        # 旧 load_merged_conversation 同源（hybrid_store），解密沿用请求段设好的
        # K_conv contextvar（FlopsDatabase 环境取钥）。
        # 线程下放在框架 load_session 内部（重活不卡事件循环是框架分内事），
        # contextvars（K_conv 解密环境）自动随行。
        # 与旧行为的一处有意差异：meta 在装载时即并入根 key 手术字段
        # （merge_root_meta），run-scoped 镜像字段从此整个请求期与根 key 精确一致。
        session = await runtime.load_session(
            conversation_id,
            owner_id=user_id,
            # 显式传钥（伪代码形态 keys=request_keys）；contextvar 环境仍在（本请求
            # 其余读写路径继续用），两者同一把 K_conv。
            keys={"k_conv": _kconv_bytes} if _kconv_bytes is not None else None,
            create_if_missing=False,
        )
        if session is None or not session.meta:
            raise HTTPException(status_code=404, detail="Conversation not found")
        session = cast(FlopsSession, session)  # runtime.session_class=FlopsSession（构建期装配）
        # 装载一致性断言（2026-07-24 排查「大会话每轮丢上一轮问答」）：load 出的消息数
        # 与 message_order 不一致 = 读写分家，随后的等长全量重写会把缺失版写回去抹掉
        # 上一轮 —— 必须当场现形。
        try:
            _order_n = int(redis_client_user.llen(f"conversation:{user_id}:{conversation_id}:message_order") or 0)  # pyright: ignore[reportOptionalMemberAccess] —— 同上
            if _order_n and abs(_order_n - len(session.messages)) > 0:
                logger.error(
                    f"[{request_id}] 装载不一致：load={len(session.messages)} 条 vs message_order={_order_n} 条 "
                    f"conv={conversation_id} —— 读路径缺条，本轮落库可能覆盖缺失段！"
                )
        except Exception:
            pass
        session.meta["messages"] = session.messages
        # Flops↔FlowDoc 用户系统互通：本请求登录凭证落 meta，供后台/自主 run 回退认证
        # （前台工具直接走 live header；见 store.apply_flowdoc_auth_meta 注释）。
        apply_flowdoc_auth_meta(
            redis_client_user, key, session.meta, authorization,
            log=logger, log_prefix=f"[{request_id}] ",
        )

        # 可选：宿主上下文（FlowDoc CoWriter / FlopsWeb 手动 CoWriter）→ meta + system 运行时简报
        apply_client_context_meta(
            redis_client_user, key, session.meta, _req.body.get("client_context"),
            log=logger, log_prefix=f"[{request_id}] {get_time_offset(request_start_time)} ",
        )

        # 内部自起 run（background_trigger / resume_user_interaction）：body 不带 run_id → 空 run_id 回退到
        # latest run，若它恰好 is_active 会被下面的 409 挡死（resume 续起一直不执行的真凶；background_trigger
        # 触发时通常无 active run 才没暴露）。这俩本就要新起 run（spawner 已基于 active_chat_v2_run_id precheck、
        # 挂起轮的 run 也已 return→finish），故只对「普通外部请求」做 active-run 检查，internal self-call 不进
        # 此分支、自动跳过 latest-run 409。
        if _req.internal_resume and _chatv2_store is not None:
            _resume_meta = _chatv2_store.get_meta(_req.internal_resume_run_id)
            if _resume_meta is not None and (
                _resume_meta.user_id != user_id or _resume_meta.conversation_id != conversation_id
            ):
                raise HTTPException(status_code=404, detail="chat_v2 run not found")
            if not _resume_still_wanted(_req.internal_resume_run_id):
                raise _ResumeWithdrawn(_req.internal_resume_run_id)
        if (not _req.background_trigger and not _req.resume_user_interaction
                and not _req.send_queue_trigger):
            existing_run = await _chat_v2_get_run(user_id, conversation_id, _req.run_id_from_client)
            if existing_run is not None and await existing_run.is_active():
                raise HTTPException(status_code=409, detail="A chat_v2 run is already active for this session.meta")
        elif _req.background_trigger and http_request is not None:  # pyright: ignore[reportUnnecessaryComparison] —— 外部 HTTP 触发背景唤醒须经空闲/非挂起/队列非空门禁
            existing_run = await _chat_v2_get_run(user_id, conversation_id, _req.run_id_from_client)
            if existing_run is not None and await existing_run.is_active():
                raise HTTPException(status_code=409, detail="A chat_v2 run is already active for this session.meta")
            if SUSPEND_RESUME_USER_INPUT and _get_live_pending_user_interaction(user_id, conversation_id):
                raise HTTPException(status_code=409, detail="Conversation is suspended awaiting user interaction")
            if not await asyncio.to_thread(has_wakeable_pending_task_events, redis_client_user, user_id, conversation_id):
                raise HTTPException(status_code=409, detail="No wakeable pending task events")
        _req.refs, ref_grant_patch = await asyncio.to_thread(
            _conversation_refs.prepare_refs, redis_client_user, user_id, conversation_id,
            _kconv_bytes, _req.refs, ref_credentials,
            lambda raw: decrypt_with_transport_priv(TRANSPORT_KEY, raw),
        )
        if bound_agent_authorization is not None and not await asyncio.to_thread(
            bound_agent_authorization.authorized, redis_client_user,
        ):
            raise HTTPException(409, "Agent binding changed before chat execution")
        session.meta.update(ref_grant_patch)
        if "flops_refs" in _req.body:
            _req.body["flops_refs"] = _req.refs
        # 新一轮请求开始时清理旧取消标记
        redis_client_user.delete(get_conversation_cancel_key(user_id, conversation_id))  # pyright: ignore[reportOptionalMemberAccess] —— 同上
        logger.info(
            f"[{request_id}] {get_time_offset(request_start_time)} "
            f"当前对话已有 {len(session.meta.get('messages', []))} 条消息"
        )
        # Allocate the persistent run identity before any branch-specific history
        # contribution. The boundary is the exact canonical prefix that existed
        # before this run; regenerate resets it below to its preserved anchor.
        chat_run_id = _req.internal_resume_run_id if _req.internal_resume else uuid.uuid4().hex
        _run_start_exclusive_end = len(session.messages)
        _run_boundary_trigger = "resume" if _req.internal_resume else "new_run"
        from agent.conversation_system.agent_run_crypto import AgentRunCrypto, receipt_key_for_agent

        agent_run_crypto: Optional[AgentRunCrypto] = None

        async def plan_agent_run_crypto() -> Optional[AgentRunCrypto]:

            if bound_agent_authorization is not None and _kagent_bytes is not None:
                protected_history = await asyncio.to_thread(session.has_protected_history)
                anchor_message = (
                    await asyncio.to_thread(session.get_message, _req.background_event_anchor)
                    if _req.background_event_anchor
                    else None
                )
                event: Dict[str, Any] = anchor_message.get("task_event") or {} if anchor_message is not None else {}
                blob = event.get("notification_agent_ciphertext")
                if isinstance(blob, str):
                    event_id = str(event.get("notification_id") or "")
                    receipt_binding = {
                        "conversationId": conversation_id, "agentId": str(event.get("notification_agent_id") or ""),
                        "origin": str(event.get("origin") or ""), "phase": str(event.get("phase") or ""),
                        "id": str(event.get("notification_binding_id") or ""),
                    }
                    notification = _protected_wait.open_receipt(
                        blob, receipt_key_for_agent(_kagent_bytes, receipt_binding), receipt_binding,
                        binding_revision=bound_agent_authorization.binding_revision,
                    )
                    if notification is None:
                        raise HTTPException(403, "Receipt key unavailable")
                    scope = AgentRunCrypto(
                        bound_agent_authorization, chat_run_id, _kagent_bytes, event_id, notification,
                    )
                    if not await asyncio.to_thread(scope.authorized, redis_client_user):
                        raise HTTPException(404, "Receipt unavailable")
                    return scope
                from agent.conversation_system.task_events import peek_pending_task_events
                pending_events = await asyncio.to_thread(peek_pending_task_events, user_id, conversation_id)
                for pev in reversed(pending_events):
                    pblob = pev.get("notification_agent_ciphertext")
                    if (pev.get("kind") != "external_wait" or not isinstance(pblob, str) or not pblob
                            or pev.get("notification_conversation_id") != conversation_id
                            or pev.get("notification_agent_id") != bound_agent_authorization.binding_revision[0]):
                        continue
                    peid = str(pev.get("notification_id") or "")
                    pbinding = {
                        "conversationId": conversation_id, "agentId": str(pev.get("notification_agent_id") or ""),
                        "origin": str(pev.get("origin") or ""), "phase": str(pev.get("phase") or ""),
                        "id": str(pev.get("notification_binding_id") or ""),
                    }
                    pnotif = _protected_wait.open_receipt(
                        pblob, receipt_key_for_agent(_kagent_bytes, pbinding), pbinding,
                        binding_revision=bound_agent_authorization.binding_revision,
                    )
                    if pnotif is None:
                        continue
                    pscope = AgentRunCrypto(
                        bound_agent_authorization, chat_run_id, _kagent_bytes, peid, pnotif,
                    )
                    if await asyncio.to_thread(pscope.authorized, redis_client_user):
                        return pscope
                if protected_history:
                    return AgentRunCrypto(bound_agent_authorization, chat_run_id, _kagent_bytes)
            return None

        # ── 贡献落位：本接口对历史的六种写行为，在此分派执行 ─────────────────
        _cenv: Dict[str, Any] = dict(
            session=session,
            meta=session.meta, store=_conversation_store,
            redis_client=redis_client_user, conv_key=key,
            user_id=user_id, conversation_id=conversation_id, log=logger,
            log_prefix=lambda: f"[{request_id}] {get_time_offset(request_start_time)} ",
        )
        # continue 前置：剥打断尾注，剥出锚点则就地转 regenerate（改写 _req 与 body）
        await asyncio.to_thread(lambda: maybe_convert_continue_to_regenerate(_req, **_cenv))
        # Capture pre-run boundary AFTER continue mark-stripping so deleting a trailing
        # interrupt placeholder cannot leave _run_start_exclusive_end past len(session.messages).
        _run_start_exclusive_end = len(session.messages)
        _query = None   # 六种写行为里只有新消息产生框架 Query
        if _req.regenerate:
            # 重答 = 会话实体操作直写：回复 ID 从完整历史解析回合；user 精确 ID 优先，兼容旧框架序号（rewind_to_user_turn，
            # 越界回退最后一轮），事件精确锚保留本条、删除其后全部（含相邻元消息）。
            # 老 task_id 只接受唯一匹配。「越过其他用户发言须确认」
            # 由框架 consent 守卫承担，端点只做 404/400/409 的 HTTP 翻译。
            def _do_regenerate_rewind() -> None:
                if _req.regenerate_user_message_id:
                    session.rewind_to_user_message(_req.regenerate_user_message_id, consent=_req.confirm_truncate)
                elif _req.regenerate_reply_message_id:
                    session.rewind_to_reply(_req.regenerate_reply_message_id, consent=_req.confirm_truncate)
                elif _req.regenerate_after_message_id or _req.regenerate_after_task_id:
                    session.rewind_to_task_event(
                        message_id=_req.regenerate_after_message_id,
                        task_id=_req.regenerate_after_task_id, consent=_req.confirm_truncate,
                    )
                elif _req.after_user_index is None and _req.raw_client_message is None:
                    try:
                        session.rewind_to_latest_turn(consent=_req.confirm_truncate)
                    except MessageNotFound as _no_turn:
                        raise HTTPException(status_code=400, detail=str(_no_turn))
                else:
                    _aui = _req.after_user_index
                    if _aui is None:
                        if session.last_user_turn_index() is None:
                            raise HTTPException(status_code=400, detail="No user message to regenerate from")
                        _n = -1
                    else:
                        _turns = session.user_turns()
                        if not _turns:
                            raise HTTPException(status_code=400, detail="No user message to regenerate from")
                        _n = _aui if (0 <= _aui < len(_turns)) else -1
                        if _n == -1:
                            logger.warning(
                                f"[{request_id}] after_user_index={_aui} 超出范围，回退到最后一条 user"
                            )
                    session.rewind_to_user_turn(_n, consent=_req.confirm_truncate)

            try:
                await asyncio.to_thread(_do_regenerate_rewind)
            except MessageNotFound as _missing:
                raise HTTPException(status_code=404, detail=str(_missing))
            except AmbiguousTaskEvent as _ambiguous:
                raise HTTPException(status_code=409, detail={
                    "error": "ambiguous_task_event", "message": str(_ambiguous),
                })
            except TruncationNeedsConsent as _tc:
                logger.warning(
                    f"[{request_id}] regenerate 命中截断确认闸: {_tc}"
                )
                raise HTTPException(status_code=409, detail=await asyncio.to_thread(
                    _regenerate_confirm_detail, _req, session, _tc,
                ))
            if session.messages:
                anchor = session.messages[-1]
                task_event = anchor.get("task_event")
                if isinstance(task_event, dict) and cast(Dict[str, Any], task_event).get("kind") == "external_wait":
                    _req.background_event_anchor = str(anchor.get("_msg_id") or "")
            agent_run_crypto = await plan_agent_run_crypto()
            _prefix_len = await asyncio.to_thread(
                lambda: apply_regenerate_edit(
                    _req, session=session, meta=session.meta,
                    log=logger, log_prefix=_cenv["log_prefix"],
                )
            )
            await asyncio.to_thread(
                lambda: persist_rewound_history(
                    session, session.meta, store=_conversation_store,
                    user_id=user_id, conversation_id=conversation_id,
                    unchanged_prefix_len=_prefix_len,
                    log=logger, log_prefix=_cenv["log_prefix"],
                    redis_client=redis_client_user,
                )
            )
            # Re-answer keeps its selected user/task anchor as the first item of
            # the new run.  This derives from the completed entity rewind, never
            # from a timestamp or a search for the last user message.
            _run_start_exclusive_end = max(0, len(session.messages) - 1)
            _run_boundary_trigger = "regenerate"
        elif _req.continue_agent:
            await asyncio.to_thread(lambda: prepare_continue(_req, **_cenv))             # 尾部形态校验（400）+ meta patch
        elif _req.internal_resume:
            prepare_internal_resume(_req, **_cenv)      # reload 恢复：可续检查
        elif _req.background_trigger:
            prepare_background_trigger(_req, **_cenv)   # 自主 run：无新用户消息
            _run_boundary_trigger = "background"
            if _req.background_event_anchor:
                try:
                    _run_start_exclusive_end = await asyncio.to_thread(
                        session.index_of, _req.background_event_anchor,
                    )
                except MessageNotFound:
                    _run_start_exclusive_end = len(session.messages)
        elif _req.send_queue_trigger:
            pass   # 待发队列自起 run：队首在 run 入场消费（_assemble_run_context），端点无贡献
        elif _req.resume_user_interaction:
            resume_marker: Dict[str, Any] = session.meta.get(session.suspended_field) or {}
            marker_scope = resume_marker.get("protected_agent_run")
            if isinstance(marker_scope, dict):
                receipt_id = cast(Dict[str, Any], marker_scope).get("receipt_event_id")
                if isinstance(receipt_id, str):
                    _req.background_event_anchor = "task-event-" + receipt_id
            prepare_resume_interaction(_req, **_cenv)   # 挂起回应续跑：可续检查
            # 回应是框架的 ANSWER 贡献：不落成 user 消息，首步由 Runner.apply_answer 经产品
            # resolve_interaction 翻成挂起工具的结果。选择题的 answers 随请求带来；确认 / 授权类
            # 的决策在各自 Redis 记录里，content 为空。
            _answers = _req.body.get("answers")
            _query = _KernelQuery(
                by=_Contributor.ANSWER,
                content=list(cast(List[Any], _answers)) if isinstance(_answers, list) and _answers else None,
            )
        else:
            # 用户发了新消息（新用户输入）→ **及时**作废任何未答的挂起确认（ask_user_question 选择题 /
            # 敏感确认 / 授权确认）。与「挂起后有新消息即放弃」策略一致，但不等 gate 惰性自愈——当场清挂起
            # 标记（框架 suspended 态 + meta 字段 + 旧 key），让本轮及之后的未读标记 / agent 循环 / 状态流转
            # 都不被一条被遗忘的待答问题卡住（用户真回答问题走 resume_user_interaction 分支、不经这里；
            # Mobile 点不动回答卡时改发新消息，也能靠这条恢复正常）。
            if _get_pending_user_interaction(user_id, conversation_id):
                try:
                    runtime.clear_session_suspended(
                        conversation_id, owner_id=user_id, reason="superseded_by_new_message"
                    )
                except Exception:
                    pass
                logging.getLogger(__name__).info(
                    "[pui] 新用户消息作废未答挂起确认（自动放弃）conv=%s", conversation_id
                )
            _query = await asyncio.to_thread(lambda: append_user_message(_req, **_cenv))  # 新消息落历史（框架自动命名标题）

        if not _req.regenerate:
            agent_run_crypto = await plan_agent_run_crypto()

        # （pre-loop 装配 —— 逻辑 agent 解析 / 压缩估算与 repair / 压缩调度 /
        #   入口 drain / llm_messages 投影 —— 已随 emit 翻转收进 FlopsRunner._generate_events。）
        # 本次用户发送/重新回答对应的单次 run id（与 chat_v2 的 v2_run 一致，并写入 usage_runs）
        # internal_resume：复用上一进程被中断时的旧 run_id，让前端 subscribe_only 能续上原 buffer。
        # 加密对话：把本 run 的 K_conv/K_agent 登记进进程内存表（不进 keystash）。登记点在前奏
        # （load+解密+投影）之前，确保「还在驱动中」的 run 也能被 SIGTERM flush 拿到。续起路径
        # 已在 _chatv2_self_call_resume.take 后登记过，这里对其是同值重申（幂等）；新 run 则首次登记。
        if agent_run_crypto is None and (_kconv_bytes is not None or _kagent_bytes is not None):
            _inflight_run_keys[chat_run_id] = (_kconv_bytes, _kagent_bytes)
            _inflight_registered_rid = chat_run_id

        run_id = chat_run_id

        # Persist the O(1) content-free boundary BEFORE runtime.start spawns the worker so
        # the boundary captures a consistent pre-worker snapshot without racing run writes.
        # Failure is safe: extreme compaction later refuses a missing boundary rather than guessing.
        if not _req.internal_resume:
            try:
                from agent.conversation_system.data import run_boundary as _run_boundary
                await asyncio.to_thread(
                    _run_boundary.record,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    run_id=chat_run_id,
                    messages=session.messages,
                    start_exclusive_end=_run_start_exclusive_end,
                    trigger_kind=_run_boundary_trigger,
                )
            except Exception as _boundary_exc:
                logger.warning(
                    "[%s] durable run boundary unavailable (%s); extreme compaction will refuse",
                    request_id, type(_boundary_exc).__name__,
                )

        # ══ 起 run（§5 装配消亡）：构建期 runtime 已配齐 runner/coalescer，
        # 请求级事实只剩两样 —— keys 走框架槽位，context 就是 ChatRequest 本身。
        # start() 内无 await：Run 构造（create_run 落盘 + latest 索引 + 池注册）在同一
        # 同步段完成，驱动任务在下一个 await 点才起跑。TTS / prelude 帧 / teardown /
        # 会话日志 / 计时器全部由 Runner 自绑自算。
        # keys：明文对话与加密对话走同一条路——加密与否只在上面 unwrap_request_keys 里判断
        # 一次，未加密的位就是 None（两位独立：对话加密而 agent 未加密时 k_agent 为 None）。
        # 框架原样透传给 Database 读写，看到 None 即按明文处理；后面各层不再问"加没加密"。
        # 续跑复查放在紧贴 runtime.start 的同步段里（与 /cancel 的 _stop_stored_run 互斥）：
        # 前奏期间被点停的 run 在此放弃；此后点停则已有句柄，走进程内 stop。
        if _req.internal_resume and not _resume_still_wanted(run_id):
            raise _ResumeWithdrawn(run_id)
        run = cast(_ChatV2Run, runtime.start(  # runtime.run_class=_ChatV2Run（构建期装配）
            session, _query, run_id=run_id,
            keys={
                "k_conv": _kconv_bytes, "k_agent": _kagent_bytes,
                "bound_agent_authorization": bound_agent_authorization,
                "agent_run_crypto": agent_run_crypto,
            },
            context=_req,
        ))
        run.user_id = user_id
        run.conversation_id = conversation_id

        if _chat_has_shared_run_store():
            await run.initialize_store()

        # active_chat_v2_run_id 由框架在 runtime.start() 内单一 owner 写入
        # （unread/inbox 广播经 on_session_run_marked 钩子）；端点不再自写。

        return _sse_response(
            _chat_v2_subscribe_stream(run, replay_from=max(0, _req.replay_from)),
            force_kconv=_kconv_bytes,
        )

    except BaseException:
        # 在 spawn worker 之前就出错（如前奏抛异常 / 加密校验 400）：worker 永远不会跑、也就不会
        # 由其终态清理内存登记 → 这里补清，否则会泄漏一条死 run 的 K_conv 内存登记，且后续 reload
        # 会把它误 flush 进 keystash。已 spawn worker 的成功路径是 return（不进本 except），故安全。
        if _inflight_registered_rid is not None:
            _inflight_run_keys.pop(_inflight_registered_rid, None)
        # 加密对话异常出口：把 contextvar 里残留的 K_conv / K_agent 主动 reset，
        # 避免泄到同一 task 后续的别的请求（理论上 FastAPI 每个请求独立 context，但保险起见）
        if _kconv_token is not None:
            try:
                from agent.crypto_system.crypto_context import clear_active_kconv
                clear_active_kconv(_kconv_token)
            except Exception:
                pass
        if _kagent_token is not None:
            try:
                from agent.crypto_system.crypto_context import clear_active_kagent
                clear_active_kagent(_kagent_token)
            except Exception:
                pass
        raise

@app.get("/api/conversations/{conversation_id}/subscriptions")
async def list_conversation_subscriptions(
    conversation_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """本对话的订阅关系：它订阅了谁（subscribed_to）、谁订阅了它（subscribed_by）。

    供前端展示"这条对话跑完会通知谁 / 它会被谁的动静打扰"。加密对话不回明文标题。
    另附 native_children：本对话 spawn 出、仍开着原生完成通知（subagent_track=notify）的子对话
    —— 那条是与订阅表并存的老通道，UI 要一起展示才不会让用户困惑"退订了怎么还在响"。
    """
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="storage unavailable")
    if not redis_client_user.exists(f"conversation:{user_id}:{conversation_id}"):
        raise HTTPException(status_code=404, detail="conversation not found")
    subs = get_conversation_subscriptions(redis_client_user, user_id, conversation_id)
    by = get_conversation_subscribers(redis_client_user, user_id, conversation_id)
    # 原生子对话取自 subagent 注册表（subagent_enc_children 索引只含"未升级加密 child"，覆盖不全）
    native: List[Dict[str, Any]] = []
    try:
        for rec in list_subagent_sessions(redis_client_user, user_id, limit=200) or []:
            if not isinstance(rec, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
                continue
            if str(rec.get("kind") or "") != "flops":
                continue
            if str(rec.get("spawner_conversation_id") or "") != conversation_id:
                continue
            _cid = str(rec.get("child_conversation_id") or rec.get("session_id") or "").strip()
            if not _cid:
                continue
            _b = _conv_brief(user_id, _cid)
            if not _b.get("exists"):
                continue
            # 以子对话 meta 的 subagent_track 为准（注册表里的 track 是 spawn 时快照，可能已被退订改掉）
            try:
                _cm: Dict[str, Any] = json.loads(redis_client_user.get(f"conversation:{user_id}:{_cid}") or "{}")
                _tk = str(_cm.get("subagent_track") or "").strip() if isinstance(_cm, dict) else ""  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
            except Exception:
                _tk = ""
            _b["native_track"] = _tk
            _b["notifying"] = (_tk == "notify")
            native.append(_b)
    except Exception:
        logging.getLogger(__name__).exception("[conv-sub] 列原生子对话失败 conv=%s", conversation_id)
    return {
        "ok": True,
        "conversation_id": conversation_id,
        "subscribed_to": [_conv_brief(user_id, c) for c in subs],
        "subscribed_by": [_conv_brief(user_id, c) for c in by],
        "native_children": native,
    }


@app.delete("/api/conversations/{conversation_id}/subscriptions/{target_id}")
async def delete_conversation_subscription(
    conversation_id: str,
    target_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """用户手动退订：本对话不再接收 target 的完成通知。

    与工具层 conversation_subscription(action=unsubscribe) 同语义：删订阅关系 + 关掉原生
    subagent_track，**绝不碰任何密钥/凭证**（退订=不再提醒，不是收回访问权）。退订无需任何钥，
    故可以纯服务端完成、不用客户端参与。
    """
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="storage unavailable")
    if not redis_client_user.exists(f"conversation:{user_id}:{conversation_id}"):
        raise HTTPException(status_code=404, detail="conversation not found")
    removed = remove_conversation_subscription(redis_client_user, user_id, conversation_id, target_id)
    native_off = False
    try:
        _raw = redis_client_user.get(f"conversation:{user_id}:{target_id}")
        _tm: Dict[str, Any] = json.loads(_raw) if _raw else {}
        if (
            isinstance(_tm, dict)  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
            and str(_tm.get("subagent_spawner_conversation_id") or "").strip() == conversation_id
            and str(_tm.get("subagent_track") or "").strip() == "notify"
        ):
            native_off = _set_native_subagent_track(user_id, target_id, "none")
    except Exception:
        native_off = False
    return {
        "ok": True, "conversation_id": conversation_id, "target_conversation_id": target_id,
        "removed_subscription": removed, "native_notify_disabled": native_off,
        "credentials_retained": True,
    }


@app.post("/api/conversations/{conversation_id}/access/decision")
async def submit_conversation_access_decision(
    conversation_id: str,
    request: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """档 B 授权解密桥（工作包 3）：用户在客户端对「agent 想读对话 D」弹窗点 允许/拒绝。

    允许时客户端已用 K_user 解出 D 的 K_conv 并经 transport.pub 包成 target_k_conv_wire 上送；
    服务端 unwrap → D 的 K_conv 暂存进 keystash（键 kconv:access:{requester}:{D}，内核内存不落盘，
    一次性）→ 往发起方对话注入一条『授权通过/被拒』isMeta 并唤醒它；发起方 agent 被唤醒后再次调用
    request_conversation_access(D) 即命中 keystash 授权、读到 D 内容（读完即弃）。

    可选 requester_k_conv_wire：发起方对话加密时用于唤醒它（客户端此刻多在看发起方对话，手里有其
    K_conv）；缺则事件仍入队，用户下次打开发起方对话时可见（不丢）。
    conversation_id 路径参数 = 发起方对话（requester）。零知识：服务端不持久持有任何 K_conv。
    """
    request_id = str(request.get("request_id") or "").strip()
    decision = str(request.get("decision") or "").strip().lower()
    target_wire = str(request.get("target_k_conv_wire") or "").strip() or None
    requester_wire = str(request.get("requester_k_conv_wire") or "").strip() or None
    # 加密 bound agent：续起 run 入口还要 k_agent_wire，缺则 400 被吞、续起不执行（同 titles 决策）。
    requester_agent_wire = str(request.get("requester_k_agent_wire") or "").strip() or None
    # 目标 bound agent 的 K_agent（与 target_k_conv_wire 对称）：驱动**目标**对话的 run 要它。
    # 老客户端不送 → None，一切照旧（只有跨 agent/无凭证场景才真的需要它）。
    target_agent_wire = str(request.get("target_k_agent_wire") or "").strip() or None
    if not request_id or decision not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="request_id 与 decision(approve|reject) 必填")
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="storage unavailable")
    req_key = _conv_access_req_key(user_id, request_id)

    def _apply_access_decision(raw_rec: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Tuple[str, str]]:
        if raw_rec.get("status") != "pending":
            return None, (str(raw_rec.get("requester_conversation_id") or "").strip(),
                          str(raw_rec.get("target_conversation_id") or "").strip())
        req_conv = str(raw_rec.get("requester_conversation_id") or "").strip()
        tgt_conv = str(raw_rec.get("target_conversation_id") or "").strip()
        # 路径 conversation_id 必须是发起方（防越权用别的对话的 token 提交）
        if req_conv and conversation_id and req_conv != conversation_id:
            raise HTTPException(status_code=403, detail="conversation_id 与授权请求的发起方不一致")
        if decision == "approve":
            if bool(raw_rec.get("need_conv_key", True)) and not target_wire:
                raise HTTPException(status_code=400, detail="approve 需带 target_k_conv_wire（D 的 K_conv 经 transport.pub 包）")
        updated = dict(raw_rec)
        updated["status"] = "approved" if decision == "approve" else "rejected"
        updated["resolved_at"] = datetime.now(timezone.utc).isoformat()
        return updated, (req_conv, tgt_conv)

    transitioned, areq_opt, meta_pair = _atomic_transition_pending_record(
        redis_client_user, req_key, ttl_seconds=7 * 24 * 3600, transform=_apply_access_decision,
    )
    if areq_opt is None:
        raise HTTPException(status_code=404, detail="授权请求不存在或已过期")
    areq: Dict[str, Any] = areq_opt
    if not transitioned:
        return {"ok": True, "status": areq.get("status"), "message": "该授权请求已处理"}
    requester, target = cast(Tuple[str, str], meta_pair)
    logging.getLogger(__name__).info(
        "[conv-access] 决策 req=%s decision=%s requester=%s target=%s",
        request_id, decision, requester, target,
    )

    _agent_key_missing = False
    if decision == "approve":
        # 本次请求要哪几把钥：老请求没有 need_* 字段 → 按历史语义视作"要 conv 钥"（向后兼容）。
        _need_conv_key = bool(areq.get("need_conv_key", True))
        _need_agent_key = bool(areq.get("need_agent_key", False))
        if _need_conv_key and not target_wire:
            raise HTTPException(status_code=400, detail="approve 需带 target_k_conv_wire（D 的 K_conv 经 transport.pub 包）")
        # 目标 agent 的 K_agent 缺失时**不再硬 400**：老 core 的桌面端（renderer 只发最小 body、
        # 解钥在 core，而 core 还没有 target K_agent 这条通路）会把用户卡在一句看不懂的英文 detail 上。
        # 降级为：照常受理 approve、照常存 K_conv 那部分，只在回包里标明这把钥没拿到，让 agent 侧拿到
        # 结构化信号（授权成功但目标 run 起不来），而不是把失败伪装成"提交失败"。
        _agent_key_missing = bool(_need_agent_key and not target_agent_wire)
        if _agent_key_missing:
            logging.getLogger(__name__).warning(
                "[conv-access] approve 缺 target_k_agent_wire（客户端未上送，多为老 core 桌面端）"
                " req=%s requester=%s target=%s agent=%s —— 已受理授权但目标 run 仍会缺 K_agent",
                request_id, requester, target, _norm_agent_id(areq.get("target_agent_id")),
            )
        d_kconv = None
        if target_wire:
            # unwrap D 的 K_conv → keystash 暂存（一次性授权凭据，内核内存不落盘·零知识不破）。
            # 续起 run 重跑 request_conversation_access 时 take() 命中即读到 D 内容（读完即弃）。
            try:
                import base64 as _b64
                d_kconv = decrypt_with_transport_priv(TRANSPORT_KEY, _b64.b64decode(target_wire))
            except Exception as e:
                raise HTTPException(status_code=400, detail=f"target_k_conv_wire 解包失败: {e}")
            try:
                _keystash.put(f"kconv:access:{requester}:{target}", bytes(d_kconv), 600)
            except Exception:
                raise HTTPException(status_code=500, detail="授权凭据暂存失败")
        # 「记住凭证」（用户拍板）：把 D 的 K_conv 用**发起方 A 自己的 K_conv 加密**持久化进 A 的 meta，
        # 此后 A 读 D / 给 D 发消息就像自己 spawn 的 child 一样免授权直通（档 A-3）。需 requester_wire 才
        # 拿得到 A 的 K_conv 来加密；缺则跳过持久化（仍有 keystash 一次性凭据兜底本次续跑，不回归）。
        if requester_wire and d_kconv is not None:
            try:
                _req_kconv = decrypt_with_transport_priv(TRANSPORT_KEY, base64.b64decode(requester_wire))
                if _store_authorized_conversation_kconv(user_id, requester, bytes(_req_kconv), target, bytes(d_kconv)):
                    logging.getLogger(__name__).info(
                        "[conv-access] 已持久化授权凭证 requester=%s target=%s（此后免授权直通）", requester, target)
            except Exception:
                logging.getLogger(__name__).exception(
                    "[conv-access] 持久化授权凭证失败（不影响本次续跑，一次性凭据仍在） requester=%s target=%s",
                    requester, target)

        # ── 目标 bound agent 的 K_agent（与上面 K_conv 完全对称的两处落点）──────────────
        # ① keystash 一次性凭据 kagent:access:{A}:{target|agent:aid}（600s、take 即删）
        # ② 若客户端同时上了 requester_k_conv_wire → 用 A 的 K_conv 加密持久化进 A.meta
        #    authorized_agents（**按 agent_id 索引**：K_agent 本就是 per-agent，按对话存会把同一把钥
        #    重复 N 份、且给人"按对话授权"的错觉。授权 agent X ≠ 能读任何绑 X 的对话内容，那仍要各自 K_conv）
        if target_agent_wire:
            _t_aid = _norm_agent_id(areq.get("target_agent_id"))
            try:
                import base64 as _b64a
                d_kagent = decrypt_with_transport_priv(TRANSPORT_KEY, _b64a.b64decode(target_agent_wire))
            except Exception as e:
                raise HTTPException(status_code=400, detail=f"target_k_agent_wire 解包失败: {e}")
            try:
                _keystash.put(
                    _kagent_access_keystash_name(requester, target, _t_aid), bytes(d_kagent), 600)
            except Exception:
                raise HTTPException(status_code=500, detail="agent 授权凭据暂存失败")
            if requester_wire:
                try:
                    _rk = decrypt_with_transport_priv(TRANSPORT_KEY, base64.b64decode(requester_wire))
                    if _store_authorized_agent_kagent(user_id, requester, bytes(_rk), _t_aid, bytes(d_kagent)):
                        logging.getLogger(__name__).info(
                            "[conv-access] 已持久化 agent 授权凭证 requester=%s agent=%s（此后免授权直通）",
                            requester, _t_aid)
                except Exception:
                    logging.getLogger(__name__).exception(
                        "[conv-access] 持久化 agent 授权凭证失败（一次性凭据仍在） requester=%s agent=%s",
                        requester, _t_aid)

    # 续起被挂起那轮（真挂起，与 titles / ask / 敏感确认统一）：写完决策后自主起一个 resume run，
    # apply_resume 带凭据重跑 request_conversation_access 读到内容（approve）或回拒绝（reject）作为
    # 挂起工具调用的返回值注入续跑。加密发起方续跑需 requester_wire（客户端此刻在看它、手里有 K_conv）；
    # 缺则 SKIP，用户下次打开发起方对话时读时投影重现挂起卡（重启不丢，approve 凭据是内存态仅本进程内有效）。
    if SUSPEND_RESUME_USER_INPUT and requester:
        asyncio.create_task(
            _spawn_user_interaction_resume_run(user_id, requester, requester_wire, requester_agent_wire)
        )
    _out: Dict[str, Any] = {"ok": True, "status": areq["status"], "request_id": request_id}
    if decision == "approve" and _agent_key_missing:
        _out["agent_key_missing"] = True
        _out["target_agent_id"] = _norm_agent_id(areq.get("target_agent_id"))
        _out["message"] = (
            "授权已记下，但本次没有收到目标 agent 的密钥，所以目标对话的 run 仍然起不来。"
            "这通常是桌面端的本地 core 版本偏旧（它还不会上送目标 agent 密钥）—— 升级客户端后重试即可；"
            "网页端请刷新后重试。"
        )
    return _out


@app.post("/api/conversations/{conversation_id}/subagent_view")
async def get_subagent_conversation_view(
    conversation_id: str,
    request: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """客户端「点开 subagent 卡片查看子对话」的数据接口：复用 _flops_read_conversation_or_authorize
    的读取/授权语义（与 subagent_get_session 工具同一条路径），供弹窗展示子对话标题/状态/最近消息。

    conversation_id 路径 = 发起方(父/当前查看)对话；body.target = 要看的子对话(flops child)id。
    加密自有 child 的 K_conv 从父 meta 的加密镜像 map 解出——依赖 ambient K_conv == 父 K_conv，
    故客户端把**父对话 K_conv** 经 transport.pub 包成 k_conv_wire 上送（同 /access/decision 的做法），
    服务端 unwrap 后临时 set 进 contextvar，读完即清（零知识：不持久持钥）。

    resume_no_new_request=True：被动查看不挂起任何 run、不新建授权请求/弹窗；无可用钥时只回
    needs_authorization 让弹窗展示「需在对话中授权」——真正的授权仍走对话内工具挂起流程。
    """
    target = str(request.get("target") or request.get("target_conversation_id") or "").strip()
    if not target:
        raise HTTPException(status_code=400, detail="target 必填")
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="storage unavailable")
    def _load_view_preflight_sync() -> Tuple[bool, Dict[str, Any], Optional[Dict[str, Any]]]:
        assert redis_client_user is not None
        vals = redis_client_user.mget([
            f"conversation:{user_id}:{conversation_id}",
            f"conversation:{user_id}:{target}",
        ])
        exists_src = vals[0] is not None
        t_meta: Dict[str, Any] = json.loads(vals[1] or "{}") if exists_src else {}
        sub_rec = get_subagent_session(redis_client_user, user_id, target) if exists_src else None
        return exists_src, t_meta, sub_rec

    _exists_src, _target_meta, rec = await asyncio.to_thread(_load_view_preflight_sync)
    if not _exists_src:
        raise HTTPException(status_code=404, detail="发起方对话不存在或不属于你")
    _cloud_kind = "grok" if _target_meta.get("subagent_kind") == "grok" else "flops"
    _requested_kind = request.get("agent_type")
    if _requested_kind is not None and _requested_kind not in ("flops", "grok"):
        raise HTTPException(status_code=400, detail="云端查看仅支持 grok/flops。")
    if _requested_kind is not None and _target_meta and _requested_kind != _cloud_kind:
        raise HTTPException(status_code=400, detail="agent_type 与目标云端会话类型不匹配。")
    limit = max(1, min(int(request.get("limit") or 20), 100))
    kconv_wire = str(request.get("k_conv_wire") or "").strip() or None
    # 轮次分页（对齐 claude：默认只看最近一轮 + 「加载更早」向前翻）。limit_rounds=N 取最近 N 轮；
    # before_round_index=K 取 K 之前的 N 轮（客户端把当前最旧轮下标回传实现向前翻）。
    limit_rounds = max(1, min(int(request.get("limit_rounds") or 1), 50))
    _bri = request.get("before_round_index")
    before_round_index = None
    if _bri is not None:
        try:
            before_round_index = int(_bri)
        except (TypeError, ValueError):
            before_round_index = None

    _tok = None
    if kconv_wire:
        try:
            from agent.crypto_system.crypto_context import set_active_kconv as _sak
            _parent_kconv = decrypt_with_transport_priv(TRANSPORT_KEY, base64.b64decode(kconv_wire))
            _tok = _sak(bytes(_parent_kconv))
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"k_conv_wire 解包失败: {e}")
    try:
        res: Dict[str, Any] = await _flops_read_conversation_or_authorize(
            user_id=user_id, requester_conversation_id=conversation_id,
            target=target, limit=limit,
            reason="客户端查看子对话内容",
            resume_no_new_request=True,
            include_full_messages=True,  # 弹窗用普通对话渲染器展示，需 tool_calls/tool_call_id 拼工具卡
            rounds_mode=True, limit_rounds=limit_rounds, before_round_index=before_round_index,
        )
    finally:
        if _tok is not None:
            try:
                from agent.crypto_system.crypto_context import clear_active_kconv as _cak
                _cak(_tok)
            except Exception:
                pass
    if not isinstance(res, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
        raise HTTPException(status_code=500, detail="读取子对话失败")
    res.setdefault("session_id", target)
    # 无可用钥：resume_no_new_request 下回 authorization_expired（专为续起设计的信号）——对被动查看
    # 统一归一为 needs_authorization，弹窗据此显示锁定态，不暴露 expired 语义。
    if not res.get("success") and res.get("status") == "authorization_expired":
        res = {
            "success": True, "status": "needs_authorization",
            "session_id": target, "target_conversation_id": target,
            "note": "该加密子对话当前无可用密钥；需在对话中向其发起访问、由你授权后才能查看。",
        }
    # 叠加登记表富元数据（运行态 / track / 标题兜底），供弹窗即使锁定也能显示状态。
    if rec is not None and rec.get("kind") in ("flops", "grok"):
        res.setdefault("subagent_status", rec.get("status"))
        res.setdefault("agent_type", rec.get("kind"))
        res.setdefault("track", rec.get("track"))
        if not res.get("title"):
            res["title"] = rec.get("title") or ""
        res.setdefault("prompt_preview", rec.get("prompt_preview"))
        res.setdefault("is_running", rec.get("status") in ("spawned", "running", "awaiting_input"))
    if _target_meta:
        res["agent_type"] = _cloud_kind
    if _cloud_kind == "grok":
        res.update(purpose="x_research", research_usage=_target_meta.get("x_research_last_usage"),
                   search_performed=_target_meta.get("x_research_search_performed", False),
                   execution_status=_target_meta.get("x_research_execution_status", "unknown"),
                   is_running=bool(_target_meta.get("active_chat_v2_run_id")))
    return res


@app.post("/api/conversations/{conversation_id}/executor_subagent_view")
async def get_executor_subagent_view(
    conversation_id: str,
    request: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """查看 claude/cursor/codex 型 CLI subagent 会话内容：把 subagent_get_session 转发到执行端，返回其
    agent_blocks（与主对话流里子 agent 卡同构，可直接喂 CursorAgentCard）。

    claude/cursor/codex 会话存在**执行端本地**(~/.claude/projects/.../<session_id>.jsonl)、非服务端 flops
    对话，故走执行端 get_session（不经 subagent_view，无加密/parent wire 需求）。也让**后台**(track=
    notify/none)跑完的 CLI subagent 事后可查看：执行端按需读 transcript 重建完整 agent_blocks。
    """
    session_id = str(request.get("session_id") or "").strip()
    agent_type = str(request.get("agent_type") or "").strip().lower()
    if not session_id:
        raise HTTPException(status_code=400, detail="session_id 必填")
    if agent_type not in ("claude", "cursor", "codex", "agy"):
        raise HTTPException(status_code=400, detail="agent_type 须为 claude/cursor/codex/agy")
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="storage unavailable")
    # device_id：优先 body；否则从 subagent 会话注册表取该会话所在执行端。
    device_id = str(request.get("device_id") or "").strip()
    if not device_id:
        try:
            _rec = get_subagent_session(redis_client_user, user_id, session_id) or {}
            device_id = str(_rec.get("device_id") or "").strip()
        except Exception:
            device_id = ""
    if not device_id:
        raise HTTPException(status_code=400, detail="无法确定会话所在执行端(device_id)，请指定 device_id")
    resolved = _resolve_executor_id(user_id, device_id)
    if not resolved.get("ok"):
        raise HTTPException(status_code=400, detail=f"执行端 '{device_id}' 未注册或选择器不明确")
    active_device_id = str(resolved.get("device_id") or "").strip()
    executor_key = _executor_record_key(user_id, active_device_id)
    if not redis_client_user.exists(executor_key):
        raise HTTPException(status_code=400, detail=f"执行端 {active_device_id} 离线")
    try:
        executor_data: Dict[str, Any] = json.loads(redis_client_user.get(executor_key))
    except Exception:
        executor_data = {}
    if not _executor_online_state(executor_data).get("online"):
        raise HTTPException(status_code=400, detail=f"执行端 {active_device_id} 离线")
    _caps: List[Any] = cast(List[Any], executor_data.get("capabilities")) if isinstance(executor_data, dict) else []  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
    _need_cap = (SUBAGENT_TYPES.get(agent_type) or {}).get("capability")
    if _need_cap and _need_cap not in (_caps or []):
        raise HTTPException(status_code=400, detail=f"执行端缺能力 {_need_cap}")
    # 组 get_session 参数：mode=full 取完整 agent_blocks（弹窗要看整段对话）。
    # rounds_mode：弹窗默认 'current' —— 只回当前轮（修"运行中显示的不是当前轮"+ 避免长会话过线）；
    # "加载更早"由前端传 rounds_mode='all' 拉整段历史。仅 claude 型有效（cursor 原生读取尚未实现）。
    _rounds_mode = str(request.get("rounds_mode") or "").strip().lower()
    if _rounds_mode not in ("current", "all"):
        _rounds_mode = "current"
    metadata_only = request.get("metadata_only") is True
    if metadata_only and "executor.subagent.metadata.v1" not in (_caps or []):
        return {"ok": False, "session_id": session_id, "title_status": "executor_upgrade_required"}
    _get_args = {"agent_type": agent_type, "session_id": session_id, "mode": "metadata" if metadata_only else "full", "rounds_mode": _rounds_mode}
    _cwd = str(request.get("cwd") or "").strip()
    if _cwd:
        _get_args["cwd"] = _cwd
    exec_tool, exec_args = _subagent_translate_to_executor("subagent_get_session", _get_args)
    if not exec_tool:
        raise HTTPException(status_code=400, detail="无法把 get_session 翻译成执行端工具")
    result = await _send_run_tool_and_wait_stream(
        user_id=user_id,
        device_id=active_device_id,
        task_id=uuid.uuid4().hex,
        tool_name=exec_tool,
        arguments=exec_args,
        stream_sink=None,
        timeout_seconds=60.0,
        conversation_id=conversation_id,
    )
    if not isinstance(result, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 执行端回包为外部边界，运行时防御
        raise HTTPException(status_code=502, detail="执行端返回异常")
    if metadata_only:
        out_meta: Dict[str, Any] = {
            key: result.get(key)
            for key in ("ok", "session_id", "title", "title_status", "title_source", "title_native_source")
        }
        raw_meta_model = result.get("model")
        raw_meta_model_src = result.get("model_source")
        meta_model = raw_meta_model.strip() if isinstance(raw_meta_model, str) else ""
        meta_model_src = raw_meta_model_src.strip() if isinstance(raw_meta_model_src, str) else ""
        if not meta_model or meta_model.lower() in ("auto", "default"):
            meta_model = ""
            try:
                _saved_rec = get_subagent_session(redis_client_user, user_id, session_id) or {}
                _saved_m = _saved_rec.get("model")
                if isinstance(_saved_m, str) and _saved_m.strip() and _saved_m.strip().lower() not in ("auto", "default"):
                    meta_model = _saved_m.strip()
                    meta_model_src = "flops.subagent_session.model"
            except Exception:
                pass
        if meta_model:
            out_meta["model"] = meta_model
            if meta_model_src:
                out_meta["model_source"] = meta_model_src
        return out_meta
    # 字段名归一：执行端 get_session(mode=full/range/grep) 把选中的块放在 "blocks"（原始 agent_blocks
    # 已被 pop），而客户端卡片读 "agent_blocks"——不归一会导致卡片"暂无输出"。补一份别名。
    if not isinstance(result.get("agent_blocks"), list):
        _blocks = result.get("blocks")
        if isinstance(_blocks, list):
            result["agent_blocks"] = _blocks
    result.setdefault("agent_type", agent_type)
    result.setdefault("session_id", session_id)
    result.setdefault("device_id", active_device_id)
    return result


@app.post("/api/conversations/{conversation_id}/executor_subagent_metadata")
async def get_executor_subagent_metadata(
    conversation_id: str,
    request: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """Lightweight projection of the existing get_session tool, never a transcript fallback."""
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="storage unavailable")
    if not redis_client_user.exists(f"conversation:{user_id}:{conversation_id}"):
        raise HTTPException(status_code=404, detail="conversation not found")
    return await get_executor_subagent_view(conversation_id, {**request, "metadata_only": True}, user_id)


@app.get("/api/conversations/{conversation_id}/access/titles_request_targets")
async def get_conversation_titles_request_targets(
    conversation_id: str,
    request_id: str,
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """批量标题授权的一次性下发：取回本请求里全部隐藏对话的 {id, title_ciphertext, k_conv_blob, k_conv_parent}，
    客户端据此用 K_user **本地批量解密**全部标题（毫秒级），替代逐条 fetch meta（50 条 = 50~100 次往返）。
    conversation_id = 发起方（requester），归属校验防越权。零知识：只回本就 at-rest 在各对话 meta 里的
    密文/blob（仅 K_user 可解），服务端不解不持钥。"""
    rid = str(request_id or "").strip()
    if not rid:
        raise HTTPException(status_code=400, detail="request_id 必填")
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="storage unavailable")
    raw = redis_client_user.get(_conv_titles_req_key(user_id, rid))
    if not raw:
        raise HTTPException(status_code=404, detail="标题授权请求不存在或已过期")
    try:
        rec: Dict[str, Any] = json.loads(raw)
    except Exception:
        rec = {}
    if not isinstance(rec, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
        raise HTTPException(status_code=404, detail="标题授权请求损坏")
    requester = str(rec.get("requester_conversation_id") or "").strip()
    if requester and conversation_id and requester != conversation_id:
        raise HTTPException(status_code=403, detail="conversation_id 与授权请求的发起方不一致")
    return {"request_id": rid, "targets": rec.get("targets") or []}


@app.post("/api/conversations/{conversation_id}/access/titles_decision")
async def submit_conversation_titles_decision(
    conversation_id: str,
    request: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """批量标题解密授权（list_conversations 触发，**真挂起**）：用户在客户端对「agent 想看你 N 个加密
    对话的标题」内嵌卡点 允许/拒绝。允许时客户端已用 K_user 批量解出各对话标题明文并打包上送
    （titles=[{conversation_id, title}]）；服务端把明文标题缓存 + 把决策写进 conv_titles_req 记录
    （status=approved/rejected）→ 续起一个 run，apply_resume 据 base 密文行 + 明文缓存重建
    list_conversations 结果作为挂起那次工具调用的返回值注入续跑（approve 明文 / reject 密文）。

    conversation_id 路径参数 = 发起方对话（requester）。零知识：服务端无 K_user、不解标题，只收客户端
    解好的明文短驻留缓存（仅标题）。加密发起方续起需 requester_k_conv_wire（客户端此刻在看它、手里有
    其 K_conv）；缺则续起 run 会 SKIP，用户下次打开该对话时读时投影会重现挂起卡（重启不丢）。
    """
    request_id = str(request.get("request_id") or "").strip()
    decision = str(request.get("decision") or "").strip().lower()
    titles: List[Any] = cast(List[Any], request.get("titles")) if isinstance(request.get("titles"), list) else []
    # 挂起/续起：加密发起方对话续跑需客户端重发 k_conv_wire（零知识，服务端不持久持钥）。
    # 加密 bound agent：续起 run 的 server 入口 unwrap_request_keys 还要求 k_agent_wire，缺则 400
    # 被 spawner 吞、续起 run 永不执行（安全审核/ask 决策端点都带双 wire，titles/access 也必须带）。
    requester_wire = str(request.get("requester_k_conv_wire") or "").strip() or None
    requester_agent_wire = str(request.get("requester_k_agent_wire") or "").strip() or None
    if not request_id or decision not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="request_id 与 decision(approve|reject) 必填")
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="storage unavailable")
    req_key = _conv_titles_req_key(user_id, request_id)

    def _apply_titles_decision(raw_rec: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Tuple[str, Set[Any]]]:
        req_conv = str(raw_rec.get("requester_conversation_id") or "").strip()
        if raw_rec.get("status") != "pending":
            return None, (req_conv, set())
        if req_conv and conversation_id and req_conv != conversation_id:
            raise HTTPException(status_code=403, detail="conversation_id 与授权请求的发起方不一致")
        updated = dict(raw_rec)
        updated["status"] = "approved" if decision == "approve" else "rejected"
        updated["resolved_at"] = datetime.now(timezone.utc).isoformat()
        return updated, (req_conv, set(raw_rec.get("target_ids") or []))

    transitioned, areq_opt, titles_meta = _atomic_transition_pending_record(
        redis_client_user, req_key, ttl_seconds=_TITLES_REQ_TTL, transform=_apply_titles_decision,
    )
    if areq_opt is None:
        raise HTTPException(status_code=404, detail="标题授权请求不存在或已过期")
    areq: Dict[str, Any] = areq_opt
    if not transitioned:
        return {"ok": True, "status": areq.get("status"), "message": "该标题授权请求已处理"}
    requester, _allowed_ids = cast(Tuple[str, Set[Any]], titles_meta)

    _cached_n = 0
    if decision == "approve":
        _titles_plain_map: Dict[str, str] = {}
        for it in titles:
            if not isinstance(it, dict):
                continue
            it = cast(Dict[str, Any], it)
            cid = str(it.get("conversation_id") or "").strip()
            title = it.get("title")
            # 只接受本请求 target 内的 id（防注入任意对话标题）；title 必须是字符串
            if cid and cid in _allowed_ids and isinstance(title, str):
                _titles_plain_map[cid] = title
        # 零知识：解密后的明文标题**只进程内内存中转**（不落 Redis/磁盘），紧接着的续起 run 取走重建
        # 列表即弃。以前写 conv_title_plain:{uid}:{cid}(Redis,1h) 是明文 at-rest 泄漏，已移除。
        try:
            _stash_titles_plain(request_id, _titles_plain_map, merge=True)
        except Exception:
            pass
        _cached_n = len(_titles_plain_map)

    logging.getLogger(__name__).info(
        "[conv-titles] 决策(真挂起) req=%s decision=%s requester=%s cached=%d",
        request_id, decision, requester, _cached_n,
    )
    # 续起被挂起那轮：写完决策后自主起一个 resume run，apply_resume 把重建结果注入挂起的工具调用续跑。
    if SUSPEND_RESUME_USER_INPUT and requester:
        asyncio.create_task(
            _spawn_user_interaction_resume_run(user_id, requester, requester_wire, requester_agent_wire)
        )
    return {"ok": True, "status": areq["status"], "request_id": request_id, "cached": _cached_n}


@app.post("/api/conversations/{conversation_id}/upgrade_encrypted_kconv")
async def upgrade_encrypted_child_kconv(
    conversation_id: str,
    request: Request,
    user_id: str = Depends(get_current_user_id),
):
    """S9 修正版：把一个「加密 flops 子对话」mint 成普通 direct 加密对话（通道①，客户端直解）。

    客户端首次解出 child_K_conv 后，用**自己的 K_user** 重包 k_conv_blob = AES-GCM(child_K_conv, K_user)
    上送；服务端只存 opaque blob（零知识不破）、翻 k_conv_source=direct。**保留 k_conv_parent**——
    父镜像（父.meta.subagent_children）永久保留，父 agent 服务端读 child 不受影响（通道②）。
    从「未 mint」反向索引 SREM（删父护栏只护未 mint 的 child）。

    仅对 encrypted 且尚未 direct 的自有对话生效；幂等（已 direct 直接 ok）。
    """
    key = f"conversation:{user_id}:{conversation_id}"
    if not redis_client_user or not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="Conversation not found")
    try:
        body = await request.json()
    except Exception:
        body = {}
    blob = (cast(Dict[str, Any], body).get("k_conv_blob") or "").strip() if isinstance(body, dict) else ""
    if not blob:
        raise HTTPException(status_code=400, detail="k_conv_blob required")
    try:
        meta: Dict[str, Any] = json.loads(redis_client_user.get(key))
        if not isinstance(meta, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis 载荷未必是 dict
            meta = {}
    except Exception:
        meta = {}
    if not bool(meta.get("encrypted")):
        raise HTTPException(status_code=400, detail="not an encrypted conversation")
    parent_id = str(meta.get("k_conv_parent") or "").strip()
    if meta.get("k_conv_source") == "direct" and meta.get("k_conv_blob"):
        # 已 mint 成 direct → 幂等成功
        return {"ok": True, "already_direct": True}
    # 落 k_conv_blob + 翻 direct（通道①就位）。**保留 k_conv_parent**（通道②父镜像永久，父 agent 仍可读）。
    patch_conversation_root_meta(
        redis_client_user, key,
        patch={"k_conv_blob": blob, "k_conv_source": "direct"},
    )
    # 从父的「未 mint 加密 child」索引里剔除（child 已对客户端独立，父删护栏不再拦它）
    if parent_id:
        remove_encrypted_child_of_parent(redis_client_user, user_id, parent_id, conversation_id)
    logging.getLogger(__name__).info(
        "[flops-subagent] child=%s 已 mint direct（客户端直解就位；父 %s 镜像永久保留供父 agent 读）",
        conversation_id, parent_id,
    )
    return {"ok": True, "upgraded": True}


@app.delete("/api/conversations/{conversation_id}")
async def delete_conversation(
    conversation_id: str,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    x_client_instance_id: Optional[str] = Header(None, alias="X-Client-Instance-Id"),
):
    """删除对话"""
    key = f"conversation:{user_id}:{conversation_id}"
    _cascade = str(request.query_params.get("cascade") or "").strip().lower() in ("1", "true", "yes")

    def _delete_conversation_sync() -> Tuple[str, Any]:
        assert redis_client_user is not None
        raw_meta = redis_client_user.get(key)
        if not raw_meta:
            return ("not_found", None)

        # S9 删父护栏：若本对话是某些加密 flops 子对话的「密钥托管父」且这些 child 尚未升级 direct，
        # 直接删父会让它们的 child_K_conv 永久丢失（存在父 meta 加密 map 里）。默认拦截（409 + 列表），
        # 除非 ?cascade=true（连同这些 child 一起删）。已升级 direct 的 child 不受影响、不在此列。
        _unupgraded = list_unupgraded_encrypted_children(redis_client_user, user_id, conversation_id)
        if _unupgraded and not _cascade:
            return ("conflict", _unupgraded)

        from agent.conversation_system.store import delete_conversation_completely
        if _unupgraded and _cascade:
            for _cid in _unupgraded:
                try:
                    _ck = f"conversation:{user_id}:{_cid}"
                    delete_conversation_completely(redis_client_user, _ck)
                    redis_client_user.srem(f"conversations:{user_id}", _cid)
                except Exception:
                    logging.getLogger(__name__).warning("cascade delete child failed cid=%s", _cid)
        # 清掉本对话作为父的「未升级 child」索引 key（无论是否级联）
        try:
            redis_client_user.delete(subagent_children_index_key(user_id, conversation_id))
        except Exception:
            pass

        # Single parse of raw_meta for k_conv_parent + flowtask reverse-index fields.
        prev_ftpid: Optional[str] = None
        prev_ftfid: Optional[str] = None
        try:
            meta_blob = raw_meta.decode("utf-8") if isinstance(raw_meta, bytes) else str(raw_meta)
            meta_obj: Dict[str, Any] = json.loads(meta_blob) if meta_blob else {}
            if isinstance(meta_obj, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
                _pp = str(meta_obj.get("k_conv_parent") or "").strip()
                if _pp:
                    remove_encrypted_child_of_parent(redis_client_user, user_id, _pp, conversation_id)
                v = meta_obj.get("flowtask_project_id")
                if isinstance(v, str) and v.strip():
                    prev_ftpid = v.strip()
                vf = meta_obj.get("flowtask_folder_id")
                if isinstance(vf, str) and vf.strip():
                    prev_ftfid = vf.strip()
        except Exception:
            prev_ftpid = None
            prev_ftfid = None

        # 订阅网两侧痕迹一并清掉（它订的 / 订它的），否则留下悬空关系每轮 fan-out 空转
        try:
            purge_conversation_subscriptions(redis_client_user, user_id, conversation_id)
        except Exception:
            pass

        # 彻底删除：根 meta + 已知子键 + SQLite FK ON DELETE CASCADE
        delete_conversation_completely(redis_client_user, key)
        pins_val = patch_pins(redis_client_user, user_id, [{"op": "remove", "id": conversation_id}])

        # 从用户对话列表中移除
        redis_client_user.srem(f"conversations:{user_id}", conversation_id)

        # 同步清理内建浏览器窗口记录
        try:
            cobrowser_store.clear_conversation(redis_client_user, user_id, conversation_id)
        except Exception:  # noqa: BLE001
            logger.exception("cobrowser clear_conversation on delete failed: %s", conversation_id)

        # 同步清理 FlowTask 项目反向索引（若有归属）
        if prev_ftpid:
            try:
                remove_conversation_from_flowtask_project(
                    redis_client_user, user_id, prev_ftpid, conversation_id
                )
            except Exception:
                logging.getLogger(__name__).warning(
                    "remove flowtask reverse index on delete failed: uid=%s pid=%s cid=%s",
                    user_id, prev_ftpid, conversation_id,
                )
        if prev_ftfid:
            try:
                remove_conversation_from_flowtask_folder(
                    redis_client_user, user_id, prev_ftfid, conversation_id
                )
            except Exception:
                logging.getLogger(__name__).warning(
                    "remove flowtask folder reverse index on delete failed: uid=%s fid=%s cid=%s",
                    user_id, prev_ftfid, conversation_id,
                )
        return ("ok", pins_val)

    status_tag, payload = await asyncio.to_thread(_delete_conversation_sync)
    if status_tag == "not_found":
        raise HTTPException(status_code=404, detail="Conversation not found")
    if status_tag == "conflict":
        _unupgraded = cast(List[Any], payload)
        raise HTTPException(
            status_code=409,
            detail={
                "error": "encrypted_children_depend_on_this",
                "message": (
                    f"此对话托管着 {len(_unupgraded)} 个加密子对话的密钥；直接删除会让它们永久无法解密。"
                    "请先在客户端打开这些子对话（会自动升级为独立加密），或用 cascade=true 连同它们一起删除。"
                ),
                "children": _unupgraded,
            },
        )
    pins = cast(Dict[str, Any], payload)
    await _inbox_sse_broadcast_line(user_id, f"data: {json.dumps({'type': 'conversation_pins', **pins})}\n\n")

    try:
        await _inbox_sse_notify_sidebar_refresh(
            user_id, "conversation_delete", x_client_instance_id,
        )
    except Exception:
        pass
    return {"message": "Conversation deleted successfully"}


# ---- FlowTask Project ↔ Conversation -------------------------------------
# Phase 1：仅做"会话归属 = 侧栏分组"。项目本身（CRUD、归档、改名）由 FlowTask 负责；
# 这里只读 FlowTask 的项目列表 + 透传创建项目；移入/移出会话由 Flops 自己存。
# 个人项目（{uid}_personal）与 FlowTask 一致，在侧栏中可见、可分配。


# ── dad2026 父亲节网站：RSA 非对称加密密码验证 ──────────────────────────
# 流程：前端 GET /api/dad2026/pubkey 获取公钥 → 用公钥加密生日 → POST 密文
# → 后端私钥解密 → SHA256 比对。后端不存明文，传输不泄露明文。
import hashlib as _hashlib
from cryptography.hazmat.primitives import serialization as _serialization
from cryptography.hazmat.primitives.asymmetric import padding as _padding
from cryptography.hazmat.primitives import hashes as _hashes
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey as _RSAPrivateKey

_DAD2026_PW_HASH = "d6f2c05aa03eff073a2d17604b23e0b1687a04a9c0dc66837d1a8142f72e56dd"

# Prod default is the on-server key dir; FLOPS_DAD2026_KEY_DIR lets off-server
# (local dev) runs point at a locally-generated keypair. Unset ⇒ unchanged.
_DAD2026_KEY_DIR = _os.getenv("FLOPS_DAD2026_KEY_DIR", "/home/ubuntu/dad2026/private")
_DAD2026_PRIV_KEY = cast(_RSAPrivateKey, _serialization.load_pem_private_key(  # dad2026_priv.pem 为 RSA 私钥（下方 OAEP decrypt）
    open(_os.path.join(_DAD2026_KEY_DIR, "dad2026_priv.pem"), "rb").read(),
    password=None,
))
_DAD2026_PUB_KEY_PEM = open(_os.path.join(_DAD2026_KEY_DIR, "dad2026_pub.pem"), "rb").read()

import time as _dad2026_time
_DAD2026_RATE_LIMIT: dict[str, list[float]] = {}
_DAD2026_RATE_WINDOW = 60.0
_DAD2026_RATE_MAX = 5

_DAD2026_PHOTOS = [
    {
        "filename": "IMG_7601.jpeg",
        "url": "https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/steven/dad2026/0c84bda5_2606211553_IMG_7601.jpeg",
        "aspect": "4/3",
    },
    {
        "filename": "IMG_7617.jpeg",
        "url": "https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/steven/dad2026/44f7dd42_2606211553_IMG_7617.jpeg",
        "aspect": "4/3",
    },
    {
        "filename": "IMG20190731105743.JPG",
        "url": "https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/steven/dad2026/5ff1b1ab_2606211553_IMG20190731105743.JPG",
        "aspect": "16/9",
    },
    {
        "filename": "20190731_120539.JPG",
        "url": "https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/steven/dad2026/82b2859f_2606211553_20190731_120539.JPG",
        "aspect": "16/9",
    },
]


@app.get("/api/dad2026/pubkey")
async def dad2026_get_pubkey():
    """返回 RSA 公钥（PEM），前端用 Web Crypto 加密密码。"""
    return Response(content=_DAD2026_PUB_KEY_PEM, media_type="text/plain")


@app.post("/api/dad2026/verify")
async def dad2026_verify_password(request: Request):
    """RSA 解密前端密文 → SHA256 → 与预计算哈希比对。"""
    client_ip = request.client.host if request.client else "unknown"
    now = _dad2026_time.time()
    window = _DAD2026_RATE_LIMIT.setdefault(client_ip, [])
    window[:] = [t for t in window if now - t < _DAD2026_RATE_WINDOW]
    if len(window) >= _DAD2026_RATE_MAX:
        return JSONResponse(
            {"success": False, "error": "尝试次数过多，请稍后再试"},
            status_code=429,
        )
    window.append(now)
    try:
        body = await request.json()
        encrypted_b64 = str(body.get("encrypted") or "").strip()
    except Exception:
        return JSONResponse(
            {"success": False, "error": "请提供加密后的密码"},
            status_code=400,
        )
    try:
        import base64 as _b64
        ciphertext = _b64.b64decode(encrypted_b64)
        plaintext = _DAD2026_PRIV_KEY.decrypt(
            ciphertext,
            _padding.OAEP(
                mgf=_padding.MGF1(algorithm=_hashes.SHA256()),
                algorithm=_hashes.SHA256(),
                label=None,
            ),
        )
        pw_hash = _hashlib.sha256(plaintext).hexdigest()
    except Exception:
        return JSONResponse(
            {"success": False, "error": "解密失败"},
            status_code=400,
        )
    if pw_hash == _DAD2026_PW_HASH:
        return {"success": True, "photos": _DAD2026_PHOTOS}
    return JSONResponse(
        {"success": False, "error": "密码不正确"},
        status_code=403,
    )


# 注册用户系统 API（Redis 初始化已由上文 init_user_redis 完成）。
# 必须在本文件所有 @app 路由之后注册，否则 /api/user/{user_id} 会吞掉 /api/user/usage-summary 等路径。
# 注入 file_to_url（来自 flow_upload）让头像上传不再走 user_system 内置 cos_upload 兼容回退。
_sqlite_accounts = os.getenv("FLOPS_SQLITE_ACCOUNTS") == "1"
app.state.sqlite_accounts = _sqlite_accounts
if _sqlite_accounts:
    init_user_mutation_schema()
    _profile_store = SQLiteSessionStore(
        redis_provider=lambda: app.state.redis_user,
        issue_token=issue_or_reuse_access_token,
        resolve_token=get_user_id_from_token,
    )
else:
    _profile_store = None
_peer_configuration = os.getenv("FLOPS_ACCOUNT_PEERS")
if _peer_configuration:
    if _profile_store is None:
        raise RuntimeError("Account peers require SQLite authority")
    _account_peers = configured_account_peers(_peer_configuration)
    app.include_router(account_peer_router(_profile_store, _account_peers))
else:
    _account_peers = {}

register_user_apis(
    app, register_redis_init=False, file_to_url=_file_to_url_fn,
    profile_store=_profile_store,
    session_store_cls=SQLiteSessionStore if _sqlite_accounts else RedisSessionStore,
)

if _sqlite_accounts:
    @app.on_event("startup")  # pyright: ignore[reportDeprecated] —— 保持现有 Redis 启动顺序
    async def _start_user_mirror_worker() -> None:  # pyright: ignore[reportUnusedFunction]
        app.state.user_mirror_task = asyncio.create_task(
            run_user_mirror_worker(lambda: app.state.redis_user),
        )
        if _account_peers:
            app.state.user_peer_cleanup_task = asyncio.create_task(run_peer_cleanup_worker(_account_peers))

    @app.on_event("shutdown")  # pyright: ignore[reportDeprecated] —— 与启动事件配对
    async def _stop_user_mirror_worker() -> None:  # pyright: ignore[reportUnusedFunction]
        for name in ("user_mirror_task", "user_peer_cleanup_task"):
            task = getattr(app.state, name, None)
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass


# ── Admin API router 接线 ────────────────────────────────────────────────────
# routers/admin.py 是 8ecbab2 从本文件抽取的，但那次抽取只搬了函数体、没搬依赖，
# import 路径多为臆造 → 模块从未可导入、从未接线，Web Admin 面板 22 个端点全 404
# （2026-07-21 发现并修复）。抽取出的函数体深度引用本文件的模块级 helper / 常量，
# 直接 import server 会循环，故沿用本仓库既有 late-bound 注入模式一次性注入。
#
# ⚠️ 增减 admin.py 里对本文件符号的引用后，必须跑 scripts/check_admin_deps.py
#    （AST 静态核对注入完整性）——漏注入只会在该端点被调用时才炸 NameError。
# 必须在 register_user_apis 之后：admin 路由与 /api/user/{user_id} 无前缀冲突，
# 但保持"所有 @app 路由之后"的既有约定。
from subsystems.admin_system.api import register_admin_routes
register_admin_routes(
    app,
    _current_user_id_impl=get_current_user_id,
    _llm_stream_client=_llm_stream_client,
    ADMIN_USER_IDS=ADMIN_USER_IDS,
    SERVER_EXECUTOR_DEVICE_ID=_CONFIG_SERVER_EXECUTOR_DEVICE_ID,
    FLOPS_ADMIN_VISION_TEST_IMAGE_URL=FLOPS_ADMIN_VISION_TEST_IMAGE_URL,
    FLOPS_ADMIN_VISION_TEST_TEXT_READING_IMAGE_URL=FLOPS_ADMIN_VISION_TEST_TEXT_READING_IMAGE_URL,
    FLOPS_VISION_TEST_BASIC_TEXT_USER_PROMPT=FLOPS_VISION_TEST_BASIC_TEXT_USER_PROMPT,
    FLOPS_VISION_TEST_JUDGE_MODEL=FLOPS_VISION_TEST_JUDGE_MODEL,
    FLOPS_VISION_TEST_RUBRIC=FLOPS_VISION_TEST_RUBRIC,
    FLOPS_VISION_TEST_TEXT_READING_RUBRIC=FLOPS_VISION_TEST_TEXT_READING_RUBRIC,
    FLOPS_VISION_TEST_TEXT_READING_USER_PROMPT=FLOPS_VISION_TEST_TEXT_READING_USER_PROMPT,
    FLOPS_VISION_TEST_THINKING_EASY_USER_PROMPT=FLOPS_VISION_TEST_THINKING_EASY_USER_PROMPT,
    FLOPS_VISION_TEST_THINKING_HARD_USER_PROMPT=FLOPS_VISION_TEST_THINKING_HARD_USER_PROMPT,
    FLOPS_VISION_TEST_THINKING_USER_PROMPT=FLOPS_VISION_TEST_THINKING_USER_PROMPT,
    FLOPS_VISION_TEST_USER_PROMPT=FLOPS_VISION_TEST_USER_PROMPT,
    ROUTE_RESOURCE_NODE_ID_HEADER=ROUTE_RESOURCE_NODE_ID_HEADER,
    _LLM_EXECUTOR_SELECTION_POLICY=_LLM_EXECUTOR_SELECTION_POLICY,
    _LLM_RUNTIME_GLOSSARY=_LLM_RUNTIME_GLOSSARY,
    _VISION_TEST_KINDS=_VISION_TEST_KINDS,
    _get_model_vision_capabilities=_get_model_vision_capabilities,
    _list_online_local_executors=_list_online_local_executors,
    _load_all_admin_vision_row_states=_load_all_admin_vision_row_states,
    _load_executor_memory=_load_executor_memory,
    _maybe_apply_dashscope_context_cache=_maybe_apply_dashscope_context_cache,
    _merge_opened_and_skill_overlay=_merge_opened_and_skill_overlay,
    _normalize_ollama_chat_body=_normalize_ollama_chat_body,
    _normalize_workspace_skills_list=_normalize_workspace_skills_list,
    _persist_admin_vision_row_state_branch=_persist_admin_vision_row_state_branch,
    _persist_vision_capability=_persist_vision_capability,
    _sanitize_body_for_ollama_proxy=_sanitize_body_for_ollama_proxy,
    _session_default_device_id_for_prompt=_session_default_device_id_for_prompt,
    _skill_registry_http_token_proxy=_skill_registry_http_token_proxy,
    _skill_registry_tool_limit=_skill_registry_tool_limit,
    _vision_capability_ok_response=_vision_capability_ok_response,
    _vision_capability_skip_response=_vision_capability_skip_response,
    _write_llm_request_log=_write_llm_request_log,
    build_admin_llm_export_how=build_admin_llm_export_how,
    build_all_models_catalog_map=build_all_models_catalog_map,
    build_available_tools_for_chat=build_available_tools_for_chat,
    build_chat_system_prompt_content=build_chat_system_prompt_content,
    build_llm_messages_with_context_projection=build_llm_messages_with_context_projection,
    build_llm_messages_with_read_pages_stripped=build_llm_messages_with_read_pages_stripped,
    build_platform_system_body_for_memory_dedupe=build_platform_system_body_for_memory_dedupe,
    build_runtime_context_dict=build_runtime_context_dict,
    check_access_token=check_access_token,
    context_cache_effect_label=context_cache_effect_label,
    ensure_agent_soul_file_exists=ensure_agent_soul_file_exists,
    ensure_user_has_at_least_one_agentf_soul=ensure_user_has_at_least_one_agentf_soul,
    envelope=envelope,
    expand_canonical_to_llm_messages=expand_canonical_to_llm_messages,
    extract_context_cache_stats_from_usage=extract_context_cache_stats_from_usage,
    filter_ui_hidden_models=filter_ui_hidden_models,
    get_agent_memory_system_section_text=get_agent_memory_system_section_text,
    get_available_domains=get_available_domains,
    get_conversation_model=get_conversation_model,
    get_opened_package_prompts=get_opened_package_prompts,
    get_soul_text_for_agent=get_soul_text_for_agent,
    get_tool_catalog_json=get_tool_catalog_json,
    iter_chat_completion_sse_via_resource_node=iter_chat_completion_sse_via_resource_node,
    list_agentf_soul_agent_ids=list_agentf_soul_agent_ids,
    llm_proxy_env_for_model=llm_proxy_env_for_model,
    parse_usage_from_chunk_or_response=parse_usage_from_chunk_or_response,
    resource_node_hub=resource_node_hub,
    skill_system=agent.skill_system,
    srp_helper=srp_helper,
    stream_extra_kwargs_for_usage=stream_extra_kwargs_for_usage,
    supported_strengths_for_model=supported_strengths_for_model,
    thinking_kwargs_for_model=thinking_kwargs_for_model,
    thinking_kwargs_force=thinking_kwargs_force,
    tool_calls_name_first_in_messages=tool_calls_name_first_in_messages,
    wire_assistant_messages_for_model=wire_assistant_messages_for_model,
)

# transport pubkey 端点（Phase 0 加密体系地基）：客户端拉一次 forever 缓存，
# 用于把 K_conv 加密后发到服务器。priv 在 /home/ubuntu/secrets/transport.priv，
# 启动时 lru_cache 加载一次。无业务依赖，放哪都行。

# 自助注册（邮箱验证码）：/api/auth/send_email_code、verify_email_code、register、bind_email。
# 手机号绑定（短信验证码）：/api/auth/send_sms_code、verify_sms_code、bind_phone。
# 必须在 register_user_apis 之后，借用其 app.state.redis_user。
from subsystems.auth_system import register_auth_verify_routes
from subsystems.auth_system.notifier import build_default_notifier, build_default_sms_notifier
from subsystems.auth_system.captcha import build_default_verifier as _build_captcha_verifier
try:
    from config import FLOPS_CAPTCHA_APP_ID as _CAPTCHA_APP_ID
except Exception:
    _CAPTCHA_APP_ID = None  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化
register_auth_verify_routes(
    app,
    notifier=build_default_notifier(),
    get_current_user_id=get_current_user_id,
    sqlite_accounts=_sqlite_accounts,
    captcha_verifier=_build_captcha_verifier(),
    captcha_app_id=_CAPTCHA_APP_ID,
    # FLOPS_SMS_* 未配置 → DummySmsNotifier（验证码打日志不真发）；SDK 缺失 → None（端点不注册）
    sms_notifier=build_default_sms_notifier(),
)


from agent.member_proxy_system import router as _member_proxy_router
app.include_router(_member_proxy_router)


def _read_only_conversation_model_for_display(user_id: str, conversation: Dict[str, Any]) -> str:
    """Resolve model id solely for read-only GET detail/meta context display.

    X-research subagent sessions legitimately store an xai/* model and must remain
    readable (e.g. GET /meta for encrypted-child key minting and detail viewing)
    without relaxing chat, model-selection, or capability-test guards in
    get_conversation_model.
    """
    if conversation.get("purpose") == "x_research":
        return str(conversation.get("model") or "")
    return get_conversation_model(user_id, conversation) or str(conversation.get("model") or "")


def _apply_uvicorn_default_graceful_shutdown() -> None:
    """Uvicorn 在 Config() 里已把 timeout_graceful_shutdown 设为 None 之后才 import 本模块，patch __init__ 无效。
    在首次加载本模块时，调用栈上仍有 Config.load，直接改当前 Config 实例（含 --reload 子进程）。

    3 秒：留给 _shutdown_chatv2_mark_interrupted 跑完所有 in-flight run 的 mark_interrupted（每条 1 次 HSET，
    十几条规模毫秒级），并允许 SSE 连接做最后的 flush。如果 0.x 秒，shutdown hook 可能跑不完导致 Redis
    状态没标到，下次启动 recovery sweep 就可能漏处理。
    """
    _UVICORN_GRACEFUL_SHUTDOWN_SEC = 3.0
    try:
        import inspect

        import uvicorn.config as uc
    except ImportError:
        return
    for fr in inspect.stack():
        if fr.function != "load":
            continue
        cfg = fr.frame.f_locals.get("self")
        if isinstance(cfg, uc.Config) and cfg.timeout_graceful_shutdown is None:
            cfg.timeout_graceful_shutdown = _UVICORN_GRACEFUL_SHUTDOWN_SEC  # pyright: ignore[reportAttributeAccessIssue] —— uvicorn 标 int，运行时作秒数用（float 亦可），沿用原值不改语义
            return


_apply_uvicorn_default_graceful_shutdown()
