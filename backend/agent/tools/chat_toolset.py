"""聊天工具目录与开包计划：可用工具表构建、静默开包前插、skill overlay 合并。
原 server.py 工具目录簇，随 driver 收尾战役迁入（Run 统一第 9 步）。"""
from __future__ import annotations

import logging

import json
import uuid
from typing import Any, Dict, List, Optional, Set, cast

from infra import redis_clients
from agent.conversation_system.store import patch_conversation_root_meta
from agent.conversation_system.data import hybrid_store
from agent.llm_system.vision_caps import get_model_vision_capabilities as _get_model_vision_capabilities
from agent.tools.local_exec_command import _project_local_exec_command_tool_for_caps
from agent.tools.registry import TOOL_REGISTRY
from agent.tools.tool_routing import (
    _is_local_executor_routed_tool,  # pyright: ignore[reportPrivateUsage]
    _is_resource_node_routed_tool,  # pyright: ignore[reportPrivateUsage]
    _required_domain_for_local_executor_tool,  # pyright: ignore[reportPrivateUsage]
    _required_domain_for_resource_node_tool,  # pyright: ignore[reportPrivateUsage]
)


logger = logging.getLogger(__name__)


_FLOPS_ON_EXECUTOR_BASIC_PACKAGE_PATH = "/tools/on_executor/basic"

def _tool_registry_domain_for_function(function_name: str) -> Optional[str]:
    """返回 TOOL_REGISTRY 中注册了带 _handler 的该工具的路径（不含 /tools 根）。"""
    for d, defs in TOOL_REGISTRY.items():
        if not d.strip() or d == "/tools":
            continue
        ent = defs.get(function_name)
        if ent and ent.get("_handler"):
            return d
    return None

def _try_persist_auto_open_tool_package(user_id: str, conversation_id: str, package_path: str) -> bool:  # pyright: ignore[reportUnusedFunction] —— 供 tools/chat_dispatch.py 消费（跨文件用法，本文件独立视角看不到）
    """
    将已注册的非根工具包并入 opened_tool_packages 并写回 Redis。
    已在 opened 中则返回 True；路径非法或未注册则 False。
    """
    p = (package_path or "").strip()
    if not p or p == "/tools" or not p.startswith("/tools/"):
        return False
    if p not in TOOL_REGISTRY or not TOOL_REGISTRY.get(p):
        return False
    if not redis_clients.redis_client_user:
        return False
    key = f"conversation:{user_id}:{conversation_id}"
    if not redis_clients.redis_client_user.exists(key):
        return False
    try:
        conv = hybrid_store.load_merged_conversation(redis_clients.redis_client_user, user_id, conversation_id)
        if not isinstance(conv, dict):
            return False
        opened: List[Any] = conv.get("opened_tool_packages") or []
        if not isinstance(opened, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— conv 是 Redis/JSON 落库回读的宽松结构，字段实际形状不受注解保证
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
            redis_clients.redis_client_user, key, {"opened_tool_packages": conv["opened_tool_packages"]}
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

def _tc_dict_parsed_arguments(tc: Dict[str, Any]) -> Dict[str, Any]:
    fn = tc.get("function") if isinstance(tc, dict) else None  # pyright: ignore[reportUnnecessaryIsInstance] —— tc 源自消息里落库/回放的 tool_call 项，声明类型未必被调用方遵守
    if not isinstance(fn, dict):
        return {}
    fn = cast(Dict[str, Any], fn)
    args_raw = fn.get("arguments")
    if isinstance(args_raw, dict):
        return cast(Dict[str, Any], args_raw)
    try:
        obj: Any = json.loads(args_raw) if args_raw else {}
        if isinstance(obj, dict):
            return cast(Dict[str, Any], obj)
        return {}
    except Exception:
        return {}

def _package_paths_from_open_close_args(args: Dict[str, Any]) -> List[str]:
    raw_package_paths = args.get("package_paths") if isinstance(args, dict) else None  # pyright: ignore[reportUnnecessaryIsInstance] —— args 源自模型 tool_call 参数，声明类型未必被调用方遵守
    package_paths: List[Any]
    if isinstance(raw_package_paths, str):
        package_paths = [raw_package_paths]
    elif isinstance(raw_package_paths, list):
        package_paths = cast(List[Any], raw_package_paths)
    else:
        return []
    out: List[str] = []
    for p in package_paths:
        ps = (p or "").strip()
        if ps and ps.startswith("/tools/") and ps != "/tools":
            out.append(ps)
    return out

def _compute_auto_open_tool_packages_prefix_plan(  # pyright: ignore[reportUnusedFunction] —— 供 conversation_system/flops_runner.py 静默开包前插消费（跨文件用法，本文件独立视角看不到）
    tool_calls_dict: List[Dict[str, Any]],
    conversation: Dict[str, Any],
) -> List[str]:
    """
    若本轮 assistant 的 tool_calls 会触发静默开包，则应在执行前插入 open_tool_packages，
    使持久化消息与 UI 历史中出现「打开工具包」记录，并与 regenerate 时 _replay_opened_tool_packages_from_messages 一致。
    按 tool_calls 顺序扫描，尊重同轮中模型显式 open/close 的先后语义。
    """
    if not tool_calls_dict:
        return []
    _op_loop_raw: List[Any] = conversation.get("opened_tool_packages") or []
    if not isinstance(_op_loop_raw, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— conversation 是 Redis/JSON 落库回读的宽松结构，字段实际形状不受注解保证
        _op_loop_raw = []
    _op_loop: List[str] = [
        p.strip()
        for p in _op_loop_raw
        if isinstance(p, str) and p.strip() and p.startswith("/tools/") and p != "/tools"
    ]
    _sk_ov: List[Any] = conversation.get("skill_tool_package_overlay") or []
    if not isinstance(_sk_ov, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— conversation 是 Redis/JSON 落库回读的宽松结构，字段实际形状不受注解保证
        _sk_ov = []
    eff_list = _merge_opened_and_skill_overlay(_op_loop, _sk_ov)
    eff: Set[str] = set(eff_list)
    plan: List[str] = []
    plan_seen: Set[str] = set()
    for tc in tool_calls_dict:
        if not isinstance(tc, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— tc 源自模型侧 tool_calls，声明类型未必被调用方遵守
            continue
        fn: Dict[str, Any] = tc.get("function") or {}
        name = fn.get("name") if isinstance(fn, dict) else None  # pyright: ignore[reportUnnecessaryIsInstance] —— fn 声明为 Dict 但源自模型侧 tool_call，运行时未必遵守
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

def _merge_silent_on_executor_basic_for_invoke_skill_tool_calls(  # pyright: ignore[reportUnusedFunction] —— 供 conversation_system/flops_runner.py 消费（跨文件用法，本文件独立视角看不到）
    tool_calls_dict: List[Dict[str, Any]],
    conversation: Dict[str, Any],
) -> List[Dict[str, Any]]:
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
    _op: List[Any] = conversation.get("opened_tool_packages") or []
    if not isinstance(_op, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— conversation 是 Redis/JSON 落库回读的宽松结构，字段实际形状不受注解保证
        _op = []
    _sk: List[Any] = conversation.get("skill_tool_package_overlay") or []
    if not isinstance(_sk, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— conversation 是 Redis/JSON 落库回读的宽松结构，字段实际形状不受注解保证
        _sk = []
    if p_basic in set(_merge_opened_and_skill_overlay(_op, _sk)):
        return tool_calls_dict
    last_inv: int = -1
    for i, tc in enumerate(tool_calls_dict):
        if not isinstance(tc, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— tc 源自模型侧 tool_calls，声明类型未必被调用方遵守
            continue
        fn_obj: Dict[str, Any] = tc.get("function") or {}
        fn = str(fn_obj.get("name") or "")
        if fn == "invoke_skill_on_executor":
            last_inv = i
    if last_inv < 0:
        return tool_calls_dict
    _syn_id = f"call_{uuid.uuid4().hex[:12]}_flops_open_on_ex_basic"
    syn: Dict[str, Any] = {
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

def flops_capabilities(
    online_executors: List[Dict[str, Any]],
    online_resource_nodes: Optional[List[Dict[str, Any]]],
    *,
    user_id: Optional[str] = None,
    model_id: Optional[str] = None,
) -> Set[str]:
    """Flops 此刻的能力标签集合（给框架 Runner.available_capabilities / registry.visible_tools）：
    执行端与资源节点的能力位原样并入，外加四个产品定义的标签——
    executor:online（有执行端在线）、executor:known（在线或曾注册过设备）、resource_node:online、
    model:vision（当前模型自己能看图，read_image 对它多余）。model_id 为 None 时不判视觉。"""
    caps: Set[str] = set()
    for ex in online_executors or []:
        ex_caps = ex.get("capabilities")
        if isinstance(ex_caps, list):
            for c in cast(List[Any], ex_caps):
                if isinstance(c, str):
                    caps.add(c)
    for rn in online_resource_nodes or []:
        rn_caps = rn.get("capabilities")
        if isinstance(rn_caps, list):
            for c in cast(List[Any], rn_caps):
                if isinstance(c, str):
                    caps.add(c)
    if online_executors:
        caps.add("executor:online")
        caps.add("executor:known")
    else:
        uid = str(user_id or "").strip()
        if uid and redis_clients.redis_client_user:
            try:
                if (redis_clients.redis_client_user.scard(f"local_executors:{uid}") or 0) > 0:
                    caps.add("executor:known")
                else:
                    from agent.tools.executor_sharing import list_shared_refs
                    if list_shared_refs(redis_clients.redis_client_user, uid):
                        caps.add("executor:known")
            except Exception:
                pass
    if online_resource_nodes:
        caps.add("resource_node:online")
    if model_id and str(model_id).strip():
        try:
            _c = _get_model_vision_capabilities(str(model_id).strip())
            _iu: Dict[str, Any] = _c.get("image_understanding", {})
            _tr: Dict[str, Any] = _c.get("text_reading", {})
            if _iu.get("supports") or _tr.get("supports"):
                caps.add("model:vision")
        except Exception:
            pass
    return caps


def executor_union_caps(online_executors: List[Dict[str, Any]]) -> List[str]:
    out: List[str] = []
    for ex in online_executors or []:
        ex_caps = ex.get("capabilities")
        if isinstance(ex_caps, list):
            for c in cast(List[Any], ex_caps):
                if isinstance(c, str) and c not in out:
                    out.append(c)
    return out


def project_tools_for_caps(tools: List[Dict[str, Any]], online_executors: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按执行端能力并集裁剪个别工具的 schema（目前只有 local_exec_command 的 conda / WSL 字段）。"""
    caps = executor_union_caps(online_executors)
    out: List[Dict[str, Any]] = []
    for t in tools:
        t_fn: Dict[str, Any] = t.get("function") or {}
        out.append(_project_local_exec_command_tool_for_caps(t, caps) if t_fn.get("name") == "local_exec_command" else t)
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
    """run 外（估算 / 管理端诊断）的可见工具：与 FlopsRunner.visible_tools 同一算法——框架
    registry.visible_tools(域, 能力标签) + local_exec_command 投影。run 内别调这个，用 Runner 的覆写点。"""
    from flops_agent.tools import DEFAULT_REGISTRY
    domains = ["/tools"] + _merge_opened_and_skill_overlay(opened_packages, skill_overlay_packages)
    caps = flops_capabilities(online_executors, online_resource_nodes, user_id=user_id, model_id=model_id)
    return project_tools_for_caps(DEFAULT_REGISTRY.visible_tools(domains, caps), online_executors)


def _sanitize_skill_source_payload(raw: Any) -> Optional[Dict[str, Any]]:
    """
    与 FlopsDesktop/python_core/shared/flops_skill_source.sanitize_skill_source_record 保持语义一致。
    仅允许 github / clawhub；字段超长截断。
    """
    if not isinstance(raw, dict):
        return None
    raw = cast(Dict[str, Any], raw)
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
        gh = cast(Dict[str, Any], gh)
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
        ch = cast(Dict[str, Any], ch)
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

def _normalize_workspace_skills_list(raw: Any) -> List[Dict[str, Any]]:  # pyright: ignore[reportUnusedFunction] —— 供 conversation_system/flops_runner.py 与 routers/admin.py 消费（跨文件用法，本文件独立视角看不到）
    """规范化执行端上报的 workspace_skills（写入 Redis / 注入 runtime）。skill_source 为安装来源缓存，非权威。"""
    if not isinstance(raw, list):
        return []
    raw = cast(List[Any], raw)
    out: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        item = cast(Dict[str, Any], item)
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
