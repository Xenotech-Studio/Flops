"""聊天工具目录与开包计划：可用工具表构建、静默开包前插、skill overlay 合并。
原 server.py 工具目录簇，随 driver 收尾战役迁入（Run 统一第 9 步）。"""
from __future__ import annotations

import logging

import json
import uuid
from typing import Any, Dict, List, Optional, Set

import app_state
from conversation_system.store import patch_conversation_root_meta
from database import hybrid_store
from llm_system.vision_caps import get_model_vision_capabilities as _get_model_vision_capabilities
from tools.local_exec_command import _project_local_exec_command_tool_for_caps
from tools.registry import TOOL_REGISTRY, get_tools_for_domain
from tools.tool_defs import LOCAL_TOOL_CAPABILITY_REQUIREMENTS, RESOURCE_NODE_TOOL_CAPABILITY_REQUIREMENTS
from tools.tool_routing import (
    _is_local_executor_routed_tool,
    _is_resource_node_routed_tool,
    _required_domain_for_local_executor_tool,
    _required_domain_for_resource_node_tool,
)


logger = logging.getLogger(__name__)


_FLOPS_ON_EXECUTOR_BASIC_PACKAGE_PATH = "/tools/on_executor/basic"

def _tool_registry_domain_for_function(function_name: str) -> Optional[str]:
    """返回 TOOL_REGISTRY 中注册了带 _handler 的该工具的路径（不含 /tools 根）。"""
    for d, defs in TOOL_REGISTRY.items():
        if not isinstance(d, str) or not d.strip() or d == "/tools":
            continue
        ent = defs.get(function_name) if isinstance(defs, dict) else None
        if isinstance(ent, dict) and ent.get("_handler"):
            return d
    return None

def _try_persist_auto_open_tool_package(user_id: str, conversation_id: str, package_path: str) -> bool:
    """
    将已注册的非根工具包并入 opened_tool_packages 并写回 Redis。
    已在 opened 中则返回 True；路径非法或未注册则 False。
    """
    p = (package_path or "").strip()
    if not p or p == "/tools" or not p.startswith("/tools/"):
        return False
    if p not in TOOL_REGISTRY or not TOOL_REGISTRY.get(p):
        return False
    if not app_state.redis_client_user:
        return False
    key = f"conversation:{user_id}:{conversation_id}"
    if not app_state.redis_client_user.exists(key):
        return False
    try:
        conv = hybrid_store.load_merged_conversation(app_state.redis_client_user, user_id, conversation_id)
        if not isinstance(conv, dict):
            return False
        opened = conv.get("opened_tool_packages") or []
        if not isinstance(opened, list):
            opened = []
        opened_set = {
            x.strip()
            for x in opened
            if isinstance(x, str) and x.strip() and x.startswith("/tools/") and x != "/tools"
        }
        if p in opened_set:
            return True
        opened_set.add(p)
        conv["opened_tool_packages"] = sorted(opened_set)
        # 只动 opened_tool_packages 一个 meta 字段；原 save_merged_conversation 全量重写所有消息
        # （加密大会话约 3s+）。改 meta-only patch。
        patch_conversation_root_meta(
            app_state.redis_client_user, key, {"opened_tool_packages": conv["opened_tool_packages"]}
        )
        logger.info("auto_open_tool_package: %s conversation=%s", p, conversation_id)
        return True
    except Exception as _e:
        logger.warning("auto_open_tool_package failed: %s err=%s", p, _e)
        return False

def _merge_opened_and_skill_overlay(
    opened_packages: List[str],
    overlay: Optional[List[str]],
) -> List[str]:
    seen: set[str] = set()
    out: List[str] = []
    for p in list(opened_packages or []) + list(overlay or []):
        ps = str(p or "").strip()
        if not ps or ps == "/tools" or ps in seen:
            continue
        seen.add(ps)
        out.append(ps)
    return out

def _required_package_path_for_tool_name(function_name: str) -> Optional[str]:
    """子包内工具所需的包路径（不含根 /tools）；无则 None。"""
    if function_name == "list_workspace_skills_on_executor":
        return "/tools/skills"
    if function_name in (
        "search_skills_on_registry",
        "list_hot_skills_on_registry",
        "get_skill_detail_from_registry",
        "invoke_skill",
        "list_global_skills",
        "install_global_skill",
        "transfer_skill_to_global",
    ):
        return "/tools/skills"
    if _is_local_executor_routed_tool(function_name):
        return _required_domain_for_local_executor_tool(function_name)
    if _is_resource_node_routed_tool(function_name):
        return _required_domain_for_resource_node_tool(function_name)
    reg_dom = _tool_registry_domain_for_function(function_name)
    if reg_dom:
        return reg_dom
    return None

def _tc_dict_parsed_arguments(tc: dict) -> dict:
    fn = tc.get("function") if isinstance(tc, dict) else None
    if not isinstance(fn, dict):
        return {}
    args_raw = fn.get("arguments")
    if isinstance(args_raw, dict):
        return args_raw
    try:
        obj = json.loads(args_raw) if args_raw else {}
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}

def _package_paths_from_open_close_args(args: dict) -> List[str]:
    package_paths = args.get("package_paths") if isinstance(args, dict) else None
    if isinstance(package_paths, str):
        package_paths = [package_paths]
    if not isinstance(package_paths, list):
        return []
    out: List[str] = []
    for p in package_paths:
        ps = (p or "").strip()
        if ps and ps.startswith("/tools/") and ps != "/tools":
            out.append(ps)
    return out

def _compute_auto_open_tool_packages_prefix_plan(
    tool_calls_dict: List[dict],
    conversation: dict,
) -> List[str]:
    """
    若本轮 assistant 的 tool_calls 会触发静默开包，则应在执行前插入 open_tool_packages，
    使持久化消息与 UI 历史中出现「打开工具包」记录，并与 regenerate 时 _replay_opened_tool_packages_from_messages 一致。
    按 tool_calls 顺序扫描，尊重同轮中模型显式 open/close 的先后语义。
    """
    if not tool_calls_dict:
        return []
    _op_loop = conversation.get("opened_tool_packages") or []
    if not isinstance(_op_loop, list):
        _op_loop = []
    _op_loop = [
        p.strip()
        for p in _op_loop
        if isinstance(p, str) and p.strip() and p.startswith("/tools/") and p != "/tools"
    ]
    _sk_ov = conversation.get("skill_tool_package_overlay") or []
    if not isinstance(_sk_ov, list):
        _sk_ov = []
    eff_list = _merge_opened_and_skill_overlay(_op_loop, _sk_ov)
    eff: Set[str] = set(eff_list)
    plan: List[str] = []
    plan_seen: Set[str] = set()
    for tc in tool_calls_dict:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        name = fn.get("name") if isinstance(fn, dict) else None
        name = str(name or "").strip()
        args = _tc_dict_parsed_arguments(tc)
        if name == "open_tool_packages":
            for p in _package_paths_from_open_close_args(args):
                if p in TOOL_REGISTRY and TOOL_REGISTRY.get(p):
                    eff.add(p)
            continue
        if name == "close_tool_packages":
            for p in _package_paths_from_open_close_args(args):
                eff.discard(p)
            continue
        need = _required_package_path_for_tool_name(name)
        if need and need not in eff:
            if need not in plan_seen:
                plan.append(need)
                plan_seen.add(need)
            eff.add(need)
    return plan

def _merge_silent_on_executor_basic_for_invoke_skill_tool_calls(
    tool_calls_dict: List[dict],
    conversation: dict,
) -> List[dict]:
    """
    若本轮含有 invoke_skill_on_executor 且 /tools/on_executor/basic 尚不在已开包+overlay 的等效集合中：
    在**最后一条** `invoke_skill_on_executor` **之后** 插入一条仅打开该包的 `open_tool_packages`
   （与「静默开包」历史形态一致，便于重放；执行顺序为 … → invoke → open_basic → …）。
    """
    if not tool_calls_dict:
        return tool_calls_dict
    p_basic = _FLOPS_ON_EXECUTOR_BASIC_PACKAGE_PATH
    if p_basic not in TOOL_REGISTRY or not TOOL_REGISTRY.get(p_basic):
        return tool_calls_dict
    _op = conversation.get("opened_tool_packages") or []
    if not isinstance(_op, list):
        _op = []
    _sk = conversation.get("skill_tool_package_overlay") or []
    if not isinstance(_sk, list):
        _sk = []
    if p_basic in set(_merge_opened_and_skill_overlay(_op, _sk)):
        return tool_calls_dict
    last_inv: int = -1
    for i, tc in enumerate(tool_calls_dict):
        if not isinstance(tc, dict):
            continue
        fn = str((tc.get("function") or {}).get("name") or "")
        if fn == "invoke_skill_on_executor":
            last_inv = i
    if last_inv < 0:
        return tool_calls_dict
    _syn_id = f"call_{uuid.uuid4().hex[:12]}_flops_open_on_ex_basic"
    syn = {
        "id": _syn_id,
        "type": "function",
        "function": {
            "name": "open_tool_packages",
            "arguments": json.dumps({"package_paths": [p_basic]}, ensure_ascii=False),
        },
    }
    out = list(tool_calls_dict)
    out[last_inv + 1 : last_inv + 1] = [syn]
    return out

def build_available_tools_for_chat(
    opened_packages: List[str],
    online_executors: List[Dict[str, Any]],
    skill_overlay_packages: Optional[List[str]] = None,
    *,
    user_id: Optional[str] = None,
    model_id: Optional[str] = None,
    online_resource_nodes: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """
    构建发给 LLM 的可用工具列表：/tools 导航 + 已打开包内工具（含执行端包按能力过滤）。
    与 chat 请求中实际使用的逻辑一致，可供测试脚本等复用。
    skill_overlay_packages：invoke_skill_on_executor 激活的额外包路径，与 opened_packages 合并去重保序。
    user_id：用于 /tools/skills 中仅读 Redis 的工具（如 list_workspace_skills_on_executor）在「无在线执行端但曾注册设备」时仍可出现。
    model_id：当前对话模型；用于 read_image 的反向过滤——模型自身支持视觉时把 read_image 摘掉（它自己能看图）。
      为 None 时不做该过滤（read_image 保留可见），供无模型上下文的诊断/导出路径使用。
    """
    # read_image 是根级常驻工具，但仅对「不支持视觉」的模型有意义：视觉模型自己能看图，应摘掉它。
    _model_is_vision = False
    if model_id and str(model_id).strip():
        try:
            _caps = _get_model_vision_capabilities(str(model_id).strip())
            _model_is_vision = bool(
                _caps.get("image_understanding", {}).get("supports")
                or _caps.get("text_reading", {}).get("supports")
            )
        except Exception:
            _model_is_vision = False
    union_caps: List[str] = []
    for ex in online_executors or []:
        caps = ex.get("capabilities")
        if isinstance(caps, list):
            for c in caps:
                if isinstance(c, str) and c not in union_caps:
                    union_caps.append(c)
    # 资源节点能力并集（resource.*，与 executor.* 分离）。Phase 1：微信。
    rn_union_caps: List[str] = []
    for rn in online_resource_nodes or []:
        caps = rn.get("capabilities")
        if isinstance(caps, list):
            for c in caps:
                if isinstance(c, str) and c not in rn_union_caps:
                    rn_union_caps.append(c)
    merged_opened = _merge_opened_and_skill_overlay(opened_packages, skill_overlay_packages)
    tool_domains = ["/tools"] + list(merged_opened)
    available_tools: List[Dict[str, Any]] = []
    seen_tool_names = set()
    reg_has_executors = False
    uid = str(user_id or "").strip()
    if uid and app_state.redis_client_user:
        try:
            reg_has_executors = (app_state.redis_client_user.scard(f"local_executors:{uid}") or 0) > 0
        except Exception:
            reg_has_executors = False
    for domain in tool_domains:
        if domain.startswith("/tools/on_executor"):
            if not online_executors:
                continue
        elif domain.startswith("/tools/on_resource_node"):
            if not online_resource_nodes:
                continue
        elif domain == "/tools/skills":
            if not online_executors and not reg_has_executors:
                continue
        for tool in get_tools_for_domain(domain):
            try:
                tool_name = tool.get("function", {}).get("name")
            except Exception:
                tool_name = None
            if not tool_name or tool_name in seen_tool_names:
                continue
            # read_image 仅对非视觉模型出现：视觉模型能直接看图，无需旁路工具。
            if tool_name == "read_image" and _model_is_vision:
                continue
            if domain.startswith("/tools/on_executor") or domain == "/tools/skills":
                req = LOCAL_TOOL_CAPABILITY_REQUIREMENTS.get(tool_name) or []
                if req and any(r not in union_caps for r in req):
                    continue
            if domain.startswith("/tools/on_resource_node"):
                req = RESOURCE_NODE_TOOL_CAPABILITY_REQUIREMENTS.get(tool_name) or []
                if req and any(r not in rn_union_caps for r in req):
                    continue
            if tool_name == "local_exec_command":
                tool = _project_local_exec_command_tool_for_caps(tool, union_caps)
            seen_tool_names.add(tool_name)
            available_tools.append(tool)
    return available_tools

def _sanitize_skill_source_payload(raw: Any) -> Optional[Dict[str, Any]]:
    """
    与 FlopsDesktop/python_core/shared/flops_skill_source.sanitize_skill_source_record 保持语义一致。
    仅允许 github / clawhub；字段超长截断。
    """
    if not isinstance(raw, dict):
        return None
    src = str(raw.get("source") or "").strip().lower()
    if src not in ("github", "clawhub"):
        return None
    out: Dict[str, Any] = {"schema_version": 1, "source": src}
    if isinstance(raw.get("installed_at"), str) and str(raw.get("installed_at") or "").strip():
        out["installed_at"] = str(raw["installed_at"]).strip()[:80]
    if isinstance(raw.get("installed_version"), str) and str(raw.get("installed_version") or "").strip():
        out["installed_version"] = str(raw["installed_version"]).strip()[:200]
    gh = raw.get("github")
    if isinstance(gh, dict):
        url = str(gh.get("url") or "").strip()[:2000]
        ref = str(gh.get("ref") or "").strip()[:200]
        gho: Dict[str, str] = {}
        if url:
            gho["url"] = url
        if ref:
            gho["ref"] = ref
        if src == "github" and not gho.get("url"):
            return None
        if gho:
            out["github"] = gho
    ch = raw.get("clawhub")
    if isinstance(ch, dict):
        reg = str(ch.get("registry") or "clawhub").strip()[:64] or "clawhub"
        slug = str(ch.get("slug") or "").strip()[:200]
        ver = str(ch.get("version") or "").strip()[:200]
        site = str(ch.get("site") or "").strip()[:500]
        cho: Dict[str, str] = {"registry": reg}
        if slug:
            cho["slug"] = slug
        if ver:
            cho["version"] = ver
        if site:
            cho["site"] = site
        if src == "clawhub" and not cho.get("slug"):
            return None
        out["clawhub"] = cho
    if src == "github" and "github" not in out:
        return None
    if src == "clawhub" and "clawhub" not in out:
        return None
    return out

def _normalize_workspace_skills_list(raw: Any) -> List[Dict[str, Any]]:
    """规范化执行端上报的 workspace_skills（写入 Redis / 注入 runtime）。skill_source 为安装来源缓存，非权威。"""
    if not isinstance(raw, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("skill_slug") or "").strip()
        if not slug:
            continue
        rel = str(item.get("skill_md_relative") or "").strip().replace("\\", "/")
        desc = str(item.get("description") or "").strip()
        one: Dict[str, Any] = {"skill_slug": slug}
        if rel:
            one["skill_md_relative"] = rel
        if desc:
            one["description"] = desc
        ss = _sanitize_skill_source_payload(item.get("skill_source"))
        if ss:
            one["skill_source"] = ss
        out.append(one)
    return out
