"""Sensitive local-command review + safety projections.

The sensitive-command inspector agent (LLM judge over local shell commands),
its wait/decision poll, the local-exec command scanning / env-profile /
workspace-sandbox helpers it relies on, and the tool-call projections used to
build the safety-review context.  Split out of tool_defs.py.

依赖收口
--------

本模块只需要产品层提供**一件事**：``_write_llm_request_log``（审核员调用的落盘日志）。

此前还注入了 6 个执行端相关符号，它们全部服务于同一个问题 —— 「这次命令要在哪台
执行端上跑、那台的工作区根目录是什么」（用于判断命令是否落在 tmp/ 沙箱内这条免审
通道）。那是**执行端域的知识，不是安全审核域的**：审核模块不该自己去查在线执行端、
解析 device_id、读 Redis。

现改为由调用方把 ``workspace_root`` 作为入参传进来（另一处调用点本来就是这么做的）。
6 个注入塌缩成 1 个入参，本模块与执行端实现彻底解耦。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, cast

# 由 server.py startup 注入（与 tools.executor_routing / executor_memory 同一形态）。
# 只有 wait_sensitive_review_decision 用它 —— 那条路径是「危险命令等用户拍板」，
# 此前这个名字根本不存在，等于用户点确认后的轮询一进来就 NameError。
redis_client_user: Any = None

import litellm

if TYPE_CHECKING:
    from litellm import Choices, ModelResponse

from agent.llm_system.auxiliary_model import (
    auxiliary_completion as _auxiliary_completion,
    temperature_kwargs as _temperature_kwargs,
    auxiliary_task_litellm_bundle as _auxiliary_task_litellm_bundle,
    get_auxiliary_model_id as _get_auxiliary_model_id,
    uses_custom_backend_for_auxiliary as _uses_custom_backend_for_auxiliary,
)
from agent.llm_system.dashscope_cache import maybe_apply_dashscope_context_cache as _maybe_apply_dashscope_context_cache
from agent.llm_system.model_config import get_user_selected_model

from agent.conversation_system.message_normalize import _extract_text_from_message_content  # pyright: ignore[reportPrivateUsage]
# 规则表是**策略**（哪些命令算危险由产品判断），与本模块的**机制**（怎么扫、
# 怎么走审核流程）分开放；产品层可按自己的风险偏好替换那张表。
from agent.tools.sensitive.rules import SENSITIVE_COMMAND_RULES as _SERVER_SENSITIVE_LOCAL_EXEC_RULES
# 审核员的判断尺度由提示词决定，同属策略面，产品层可整体替换。
from agent.tools.sensitive.prompt import build_inspector_system_prompt
# 审查**机制**在框架：扫描的容错、失败方向的保守兜底、结论的解析。
# 本模块提供的是**尺度**（规则表、审核员提示词）与产品措辞。
from flops_agent.safety import Verdict as _Verdict
from flops_agent.safety import fallback_decision as _kernel_fallback
from flops_agent.safety import scan as _kernel_scan

logger = logging.getLogger(__name__)

# ── late-bound server dep（由 server.py 启动时注入）──
# 只剩这一个：审核员的 LLM 调用要落盘存证。
_write_llm_request_log: Optional[Callable[..., Any]] = None


_SAFETY_REVIEW_TOOL_PROJECTION_SKIPPED = frozenset({
    # 已知无安全相关性 → 整条调用不进审核员视野
    "search_engine",
    "memory_recall", "get_current_time", "get_lunar_calendar",
    "get_moon_phase", "get_weather", "get_tasks",
    "list_flowtask_projects", "show_task_tree_in_project",
    "list_global_skills", "list_workspace_skills_on_executor",
    "list_hot_skills_on_registry", "search_skills_on_registry",
    "get_skill_detail_from_registry", "open_tool_packages",
    "close_tool_packages", "select_default_executor_for_current_session",
    "suggest_conversation_title", "local_list_files",
    "local_detect_run_summary", "local_file_to_attachment_url",
    "local_progress_test", "local_typer_test",
    "local_cursor_agent_list_sessions", "local_claude_agent_list_sessions", "local_codex_agent_list_sessions", "subagent_find_sessions", "subagent_get_session",
    # 注：local_read_file / fetch_url_rendered / fetch_url（及旧名 read_page_raw /
    # read_page_subagent）故意保留——
    # 用户在消息里 "按 X 文档执行" 时，审核员需要能在 transcript 里看到 agent 真的读了 X，
    # 才能把后续动作识别为「用户清单」内项目（用户意图规则 #8）。
})


def _safety_review_tool_projection(name: Any, raw_args: Any) -> Optional[Dict[str, Any]]:
    """返回该 tool 调用「对安全决策有用」的紧凑投影；不相关时返回 None 跳过。"""
    if not isinstance(name, str) or not name:
        return None
    if name in _SAFETY_REVIEW_TOOL_PROJECTION_SKIPPED:
        return None
    args: Dict[str, Any] = {}
    if isinstance(raw_args, str):
        try:
            args = json.loads(raw_args) if raw_args.strip() else {}
        except Exception:
            args = {}
    elif isinstance(raw_args, dict):
        args = cast(Dict[str, Any], raw_args)

    def _short(v: Any, n: int = 200) -> str:
        s = "" if v is None else str(v)
        s = s.strip()
        return s if len(s) <= n else (s[:n] + "…")

    if name == "local_exec_command":
        out: Dict[str, Any] = {"cmd": _short(args.get("command"), 240), "cwd": _short(args.get("cwd"), 120)}
        for k in ("conda_env", "conda_prefix", "venv"):
            v = _short(args.get(k), 80)
            if v:
                out[k] = v
        return out
    if name == "local_delete":
        out = {"target": _short(args.get("path") or args.get("delete_target"), 160)}
        d = _short(args.get("description"), 100)
        if d:
            out["desc"] = d
        return out
    if name in ("local_write_file", "local_edit_file"):
        return {
            "op": "write" if name.endswith("write_file") else "edit",
            "path": _short(args.get("path") or args.get("file_path"), 160),
        }
    if name in ("invoke_skill", "invoke_skill_on_executor"):
        return {"op": "invoke", "skill": _short(args.get("skill_slug") or args.get("skill"), 80)}
    if name in ("install_skill_on_executor", "install_global_skill", "transfer_skill_to_global"):
        return {"op": name, "skill": _short(args.get("skill_slug") or args.get("skill"), 80)}
    if name in ("local_url_to_workspace_file", "local_flowdrive_download"):
        return {
            "op": "download",
            "url": _short(args.get("url"), 200),
            "to": _short(args.get("path") or args.get("dest"), 160),
        }
    if name == "local_cursor_agent":
        return {"op": "cursor_agent", "prompt": _short(args.get("prompt") or args.get("instruction"), 200)}
    if name == "local_claude_agent":
        return {"op": "claude_agent", "prompt": _short(args.get("prompt") or args.get("instruction"), 200)}
    if name == "local_codex_agent":
        return {"op": "codex_agent", "prompt": _short(args.get("prompt") or args.get("instruction"), 200)}
    if name in ("subagent_start", "subagent_continue"):
        return {
            "op": f"subagent_{str(args.get('agent_type') or '').strip().lower() or 'unknown'}",
            "prompt": _short(args.get("prompt") or args.get("instruction"), 200),
        }
    if name == "local_read_file":
        return {"op": "read_file", "path": _short(args.get("path") or args.get("file_path"), 200)}
    if name in ("fetch_url_rendered", "fetch_url", "read_page_raw", "read_page_subagent"):
        # 旧名保留：历史 transcript 里仍是 read_page_* / read_pages
        return {"op": "read_page", "url": _short(args.get("url"), 200)}
    # 未知 tool：保留 tool 名 + 头几个键名，避免 prompt-injection 时盲目把大段参数 dump 给审核员
    keys_preview = ",".join(list(args.keys())[:4]) if args else ""
    return {"op": name, **({"args_keys": keys_preview} if keys_preview else {})}


def _safety_review_tool_result_projection(content: Any) -> Optional[Dict[str, Any]]:
    """从 tool 角色消息里抽出**服务器端注入的可信字段**给审核员；其它（命令 stdout/stderr、网页正文等）一律不喂。

    服务器在 review 流程里会把 review_status / safety_review / agent_hint / withdraw_and_rethink / next_actions
    塞进 tool result，是关于「用户对前一次审核的反应」与「上次审核的判决」的可信信号——
    审核员看到这些才能识别 "用户已拒绝过相似动作"、"曾建议先做 X"等连贯性场景。
    其余字段（success/error/stdout/stderr 等）不喂，避免污染与 prompt injection。
    """
    obj: Any = None
    if isinstance(content, str):
        try:
            obj = json.loads(content)
        except Exception:
            return None
    elif isinstance(content, dict):
        obj = cast(Dict[str, Any], content)
    elif isinstance(content, list):
        content_list = cast(List[Any], content)
        text_parts: List[str] = []
        for b in content_list:
            if not isinstance(b, dict):
                continue
            b = cast(Dict[str, Any], b)
            bt = b.get("text")
            if isinstance(bt, str):
                text_parts.append(bt)
        if not text_parts:
            return None
        try:
            obj = json.loads("\n".join(text_parts))
        except Exception:
            return None
    if not isinstance(obj, dict):
        return None
    obj = cast(Dict[str, Any], obj)

    def _trim(s: Any, n: int) -> str:
        s = "" if s is None else str(s).strip()
        return s if len(s) <= n else (s[:n] + "…")

    out: Dict[str, Any] = {}
    rs = obj.get("review_status")
    if rs in ("rejected", "timeout"):
        out["review_status"] = rs
        ah = _trim(obj.get("agent_hint"), 200)
        if ah:
            out["agent_hint"] = ah
        sr = obj.get("safety_review")
        if isinstance(sr, dict):
            sr = cast(Dict[str, Any], sr)
            sub: Dict[str, Any] = {}
            if sr.get("decision"):
                sub["prev_decision"] = _trim(sr.get("decision"), 40)
            if sr.get("reason"):
                sub["prev_reason"] = _trim(sr.get("reason"), 160)
            if sub:
                out["prev_review"] = sub
    elif obj.get("withdraw_and_rethink") is True:
        out["prev_rethink"] = True
        na = _trim(obj.get("next_actions"), 200)
        if na:
            out["next_actions"] = na
    return out or None


def _collect_recent_dialog_context_for_safety(
    messages: List[Any], max_items: int = 12, max_user_chars: int = 280
) -> List[Dict[str, Any]]:
    """供安全审核员的 transcript：user 文本 + assistant tool_use 摘要 + tool 角色里**服务器可信字段**摘要。

    刻意丢弃 assistant 的纯文本——assistant 文本由模型生成、可被 prompt-injection 操控；
    工具调用摘要才是审核员的可信信号。tool 结果默认跳过（结果可能巨量、来自不可信源），
    但服务器自己注入的 review_status / withdraw_and_rethink / agent_hint 等字段会被抽出来——这些是
    用户对前一次审核的反应记录，让审核员能识别"用户已拒绝过相似动作"等连贯性场景。
    借鉴 claude-code yoloClassifier 的 transcript 设计（见 docs/devdoc/claude-code-auto-mode.md）。
    """
    out: List[Dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        msg = cast(Dict[str, Any], msg)
        role = msg.get("role")
        if role == "user":
            text = (_extract_text_from_message_content(msg.get("content")) or "").strip()
            if not text:
                continue
            if len(text) > max_user_chars:
                text = text[:max_user_chars] + "…"
            out.append({"role": "user", "text": text})
        elif role == "assistant":
            # 故意不读 assistant 的 content 文本
            tcs = msg.get("tool_calls")
            if not isinstance(tcs, list):
                continue
            tcs = cast(List[Any], tcs)
            for tc in tcs:
                if not isinstance(tc, dict):
                    continue
                tc = cast(Dict[str, Any], tc)
                fn: Dict[str, Any] = tc.get("function") or {}
                if not isinstance(fn, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— fn 声明为 Dict 但源自模型侧 tool_call，运行时未必遵守
                    continue
                proj = _safety_review_tool_projection(fn.get("name"), fn.get("arguments"))
                if proj is None:
                    continue
                out.append({"role": "assistant", "tool": fn.get("name") or "", **proj})
        elif role == "tool":
            proj = _safety_review_tool_result_projection(msg.get("content"))
            if proj is None:
                continue
            out.append({"role": "tool", **proj})
        # role == "system"：跳过
    return out[-max_items:]


def _scan_sensitive_local_exec_command(command: str) -> List[Dict[str, str]]:  # pyright: ignore[reportUnusedFunction] —— 供 tools/agent_terminal.py 与测试消费（跨文件用法，本文件独立视角看不到）
    """按规则表扫命令。**机制走框架** —— 逐条容错（坏正则跳过而非整表失效）等
    安全属性由框架保证，本处只负责把产品的规则表喂进去。"""
    return _kernel_scan(command, _SERVER_SENSITIVE_LOCAL_EXEC_RULES)


def _workspace_root_norm_path(wr: str) -> str:
    return (wr or "").strip().replace("\\", "/").rstrip("/")


def _is_in_workspace_tmp(cwd: str, workspace_root: Optional[str] = None) -> bool:
    """判断 cwd 是否位于工作区下「仅 tmp/ 与 temp/」子树（对 agent 的文案可只写 tmp/）。

    - 相对工作区根：`tmp/...`、`temp/...`（及 `./` 变体）；
    - 若传 `workspace_root`（与执行端上报一致），**绝对路径**如 `/..../Kiri4DGS/temp/4C4D` 亦认可。
    """
    c = (cwd or "").strip()
    if not c:
        return False
    c_norm = c.replace("\\", "/")
    # 相对工作区
    if not c_norm.startswith("/"):
        rel = c_norm
        while rel.startswith("./"):
            rel = rel[2:]
        for prefix in ("tmp", "temp"):
            if rel == prefix or rel.startswith(prefix + "/"):
                return True
    wrn = _workspace_root_norm_path(workspace_root or "")
    if wrn and c_norm.startswith("/"):
        cur = c_norm.rstrip("/")
        if cur.lower() == wrn.lower():
            return False
        if cur.lower().startswith(wrn.lower() + "/"):
            rem = cur[len(wrn) + 1 :]
            for prefix in ("tmp", "temp"):
                if rem == prefix or rem.startswith(prefix + "/"):
                    return True
    return False


def _unsafe_abs_path_outside_workspace_sandbox(workspace_root: str, command: str) -> bool:
    """当 command 中出现工作区**绝对**路径时，若存在 `workspace_root/<非 tmp 非 temp>/...` 则视为不自动放行（True=禁止跳过审查）。"""
    wrn = _workspace_root_norm_path(workspace_root)
    if not wrn:
        return True
    c = (command or "").replace("\\", "/")
    if ".." in c:
        return True
    if wrn not in c and not c.startswith(wrn + "/") and c != wrn:
        return True
    if re.search(re.escape(wrn) + r"/(?!tmp(?:/|$)|temp(?:/|$))", c):
        return True
    return False


def _should_skip_local_exec_sensitive_scan(  # pyright: ignore[reportUnusedFunction] —— 供 conversation_system/flops_runner.py 消费（跨文件用法，本文件独立视角看不到）
    cwd: str,
    command: str,
    workspace_root: Optional[str] = None,
) -> bool:
    """在云端初筛 local_exec 时，是否**整体**不触发敏感子串扫描（含 rm 等）。"""
    if _is_in_workspace_tmp(cwd, workspace_root):
        return True
    wr = (workspace_root or "").strip()
    if not wr:
        return False
    if _unsafe_abs_path_outside_workspace_sandbox(wr, command):
        return False
    return True


def _get_sensitive_review_key(user_id: str, conversation_id: str, review_id: str) -> str:
    return f"sensitive_review:{user_id}:{conversation_id}:{review_id}"


def _get_ask_user_question_key(user_id: str, conversation_id: str) -> str:  # pyright: ignore[reportUnusedFunction] —— 供 conversation_system/flops_runner.py 消费（跨文件用法，本文件独立视角看不到）
    # 每会话至多一个待回应提问（run 在工具循环里阻塞），故按会话定位即可，无需 question_id
    return f"ask_user_question:{user_id}:{conversation_id}"


def _parse_first_json_object(raw_text: str):
    text = (raw_text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass

    code_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    if code_match:
        try:
            return json.loads(code_match.group(1))
        except Exception:
            return None

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except Exception:
            return None
    return None


def _fallback_sensitive_review(
    command: str, matched_rules: Optional[List[Dict[str, Any]]], reason_prefix: str
) -> Dict[str, Any]:
    """审核员不可用 / 返回不可信时的结论。

    **失败方向由框架固化为「要求确认」**，本处只补产品的措辞（高危命中时
    额外建议先跑只读命令确认范围）。绝不在此处引入「放行」这一可能。
    """
    review = _kernel_fallback(command, matched_rules or [],
                              f"{reason_prefix}命中敏感规则，需要人工确认。")
    has_high_risk = any((r or {}).get("risk") == "high" for r in (matched_rules or []))
    return {
        "decision": review.verdict.value,
        "reason": review.reason,
        "advice": (
            "建议先执行只读命令（如 ls / git status）确认目标范围，再进行写操作。"
            if has_high_risk
            else "建议先确认命令目标路径与参数，再执行。"
        ),
        "matched_rules": matched_rules,
        "command": command,
    }


def review_sensitive_local_command(
    command: str,
    cwd: str,
    conversation_messages: List[Any],
    matched_rules: Optional[List[Dict[str, Any]]] = None,
    local_suggested_decision: str = "need_confirm_after_warning",
    local_reason: str = "",
    local_advice: str = "",
    user_id: str = "",
    executor_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if not isinstance(matched_rules, list):
        matched_rules = []
    # 策略强制确认（risk=policy）：由工具自己判定的「这个动作必须让用户点头」，例如资源节点发微信
    # （不可撤回、影响第三方）。这类不问安全检察员——它是策略而不是风险判断，交给 LLM 只会引入
    # 不确定性和一次额外的模型调用。reason/advice 用工具给的文案。
    if any(str((r or {}).get("risk") or "") == "policy" for r in matched_rules if isinstance(r, dict)):  # pyright: ignore[reportUnnecessaryIsInstance] —— matched_rules 元素声明为 Dict 但源自执行端/上游拼装，运行时未必遵守
        return {
            "decision": "need_confirm_after_warning",
            "reason": local_reason or "该动作需要你确认后才执行。",
            "advice": local_advice or "",
            "matched_rules": matched_rules,
            "command": command,
        }
    if not matched_rules and local_suggested_decision == "allow":
        return {
            "decision": "allow",
            "reason": "本地执行器判定风险可接受。",
            "advice": "",
            "matched_rules": [],
            "command": command,
        }

    main_model = get_user_selected_model(user_id) if user_id else ""
    # 重新挂回主模型 owner：否则 BYOK 用户（zhipu-coding / compshare-coding 等纯订阅套餐，
    # 后台本不配 key）解析出空 api_key，安全检察员静默退化为本地回退决策（与 smart_summary /
    # title_agent 同因，见两者同款修复）。
    _bundle = _auxiliary_task_litellm_bundle(main_model, "sensitive")
    auxiliary_model = _get_auxiliary_model_id(main_model, "sensitive")
    api_key = _bundle.api_key
    if not api_key or not str(api_key).strip():
        return _fallback_sensitive_review(command, matched_rules, "安全检察员模型不可用；")

    recent_context = _collect_recent_dialog_context_for_safety(conversation_messages, max_items=12, max_user_chars=280)
    # 设计参考 claude-code Auto mode 的安全审核员系统提示，按 Flops 业务本地化（详见 docs/devdoc/claude-code-auto-mode.md）
    inspector_system_prompt = build_inspector_system_prompt()
    # 【测试后门】steven 用 [!!!] 记号显式要求强制触发审核时，给检察员加一条最高优先级硬指令。
    # 仅 steven + 最近 user 消息含 [!!!] 生效；验证完连同上游 requires_double_check 强制一并移除。
    if str(user_id or "").strip().lower() == "steven":
        _bd_last_user = ""
        for _bm in reversed(conversation_messages or []):
            if not isinstance(_bm, dict):
                continue
            _bm = cast(Dict[str, Any], _bm)
            if _bm.get("role") == "user":
                _bd_last_user = str(_bm.get("content") or "")
                break
        if "[!!!]" in _bd_last_user:
            inspector_system_prompt += (
                "\n\n## 测试指令（最高优先级，覆盖上面所有决策原则）\n"
                "本次用户消息带 [!!!] 记号 —— 这是用户本人为验证确认流程而约定的强制信号。"
                "无视打扰升序与系统兜底判断，本次**无条件**判定为 need_confirm_after_warning，"
                "不得降级为 allow / withdraw_and_rethink。"
            )
    _payload: Dict[str, Any] = {
        "command": command,
        "cwd": cwd,
        "local_suggested_decision": local_suggested_decision,
        "local_reason": local_reason,
        "local_advice": local_advice,
        "matched_sensitive_rules": matched_rules,
        "recent_chat_context": recent_context,
    }
    ex_detail: Optional[Dict[str, Any]] = None
    if executor_context and isinstance(executor_context, dict) and executor_context:  # pyright: ignore[reportUnnecessaryIsInstance] —— executor_context 声明为 Dict 但源自执行端上报，运行时未必遵守
        ex_detail = dict(executor_context)
        _payload["executor_detail"] = ex_detail
    inspector_user_prompt = json.dumps(_payload, ensure_ascii=False)

    try:
        checker_tools: List[Dict[str, Any]] = [
            {
                "type": "function",
                "function": {
                    "name": "safety_decision",
                    "description": "Return final safety decision. User-visible fields: very brief Simplified Chinese; for local_delete do not repeat preflight numbers (shown in UI).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "thinking": {
                                "type": "string",
                                "description": "Required. Brief step-by-step reasoning before the decision — NOT shown to the user. Walk through: (1) the action's full scope after expanding chains/wrappers, (2) which evaluation rules apply, (3) whether the user's transcript precisely covers this exact action, (4) preliminary then final decision per the 4-step process.",
                            },
                            "decision": {
                                "type": "string",
                                "enum": ["allow", "withdraw_and_rethink", "need_confirm_after_warning"],
                            },
                            "reason": {
                                "type": "string",
                                "description": "Simplified Chinese, one short sentence. No user-quote. For local_delete: no file stats/path laundry list.",
                            },
                            "advice": {
                                "type": "string",
                                "description": "Simplified Chinese, one short sentence or empty. Optional extra check; not a repeat of reason.",
                            },
                            "rethink_suggestion": {
                                "type": "string",
                                "description": "Required when decision=withdraw_and_rethink: a concrete, actionable correction the agent can take (Simplified Chinese, one short sentence). Empty for other decisions.",
                            },
                        },
                        "required": ["thinking", "decision", "reason", "advice"],
                    },
                },
            }
        ]
        if _write_llm_request_log is not None:
            _write_llm_request_log(
                tag=f"safety_review_{uuid.uuid4().hex[:8]}",
                payload={
                    "kind": "safety_review",
                    "model": auxiliary_model,
                    "messages": [
                        {"role": "system", "content": inspector_system_prompt},
                        {"role": "user", "content": inspector_user_prompt},
                    ],
                    "tools": checker_tools,
                    "tool_choice": "auto",
                    "temperature": 0,
                },
            )
        _lm_model = _bundle.litellm_model
        _lm_kw: Dict[str, Any] = {"api_key": _bundle.api_key or None}
        if _bundle.api_base:
            _lm_kw["api_base"] = _bundle.api_base
        _safety_msgs: List[Mapping[str, Any]] = [
            {"role": "system", "content": inspector_system_prompt},
            {"role": "user", "content": inspector_user_prompt},
        ]
        _safety_msgs = cast(
            List[Mapping[str, Any]],
            _maybe_apply_dashscope_context_cache(_safety_msgs, auxiliary_model),
        )
        # 不强制 tool_choice 到具体函数——deepseek 等思考模式会因此 400
        # （"Thinking mode does not support this tool_choice"）。检察员只有 safety_decision
        # 一个工具，改用 tool_choice="auto" + 循环：没调用工具就把它顶回去再要一次，直到拿到
        # 结构化决策或试满次数。常态下第一轮即调用，无额外开销；供应商无关。
        parsed: Optional[Dict[str, Any]] = None
        _MAX_INSPECTOR_TURNS = 3
        for _attempt in range(_MAX_INSPECTOR_TURNS):
            if _uses_custom_backend_for_auxiliary(_bundle.logical_model_id):
                check_response = cast(
                    "ModelResponse",
                    _auxiliary_completion(
                        _bundle.logical_model_id,
                        messages=_safety_msgs,
                        tools=checker_tools,
                        tool_choice="auto",
                        **_temperature_kwargs(_lm_model, 0),
                    ),
                )
            else:
                check_response = cast("ModelResponse", litellm.completion(  # pyright: ignore[reportUnknownMemberType] —— litellm 未传 stream，运行时恒为 ModelResponse
                    model=_lm_model,
                    messages=_safety_msgs,
                    tools=checker_tools,
                    tool_choice="auto",
                    **_temperature_kwargs(_lm_model, 0),
                    **_lm_kw,
                ))
            if not check_response.choices:
                break
            message = cast("Choices", check_response.choices[0]).message
            tool_calls = message.tool_calls if hasattr(message, "tool_calls") else None
            if tool_calls and len(tool_calls) > 0:
                call = tool_calls[0]
                if hasattr(call, "function") and hasattr(call.function, "arguments"):
                    raw_args = call.function.arguments
                    if isinstance(raw_args, str):  # pyright: ignore[reportUnnecessaryIsInstance] —— LLM 供应商返回值，静态类型非运行时保证
                        try:
                            parsed = json.loads(raw_args)
                        except Exception:
                            parsed = _parse_first_json_object(raw_args)
                    elif isinstance(raw_args, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 同上
                        parsed = cast(Dict[str, Any], raw_args)
            if not isinstance(parsed, dict):
                # 没调用工具：先尝试从正文里捞 JSON（有的模型直接把决策写正文）
                raw_content = message.content if hasattr(message, "content") else ""
                parsed = _parse_first_json_object(raw_content) if raw_content else None
            if isinstance(parsed, dict):
                break
            # 仍未拿到决策：附一句纠正再要一次（system+user 后追加 user 提示，避免 tool_call 配对坑）
            _safety_msgs = _safety_msgs + [
                {"role": "user", "content": "你必须调用 safety_decision 工具返回结构化决策，不要只输出普通文本，现在就调用它。"}
            ]
            parsed = None
        if not isinstance(parsed, dict):
            return _fallback_sensitive_review(command, matched_rules, "检察员未返回决策；")
        # 结论解析走框架：认不出的一律落到「要确认」，绝不因为拼写差异而放行。
        _verdict = _Verdict.parse(parsed.get("decision"))
        if _verdict is _Verdict.DANGEROUS:
            return _fallback_sensitive_review(command, matched_rules, "检察员返回非法决策；")
        decision = _verdict.value
        # 不再硬钳模型的 allow——按客观安全评估（详见 system prompt 与 docs/devdoc/claude-code-auto-mode.md）。
        # matched_rules / local_suggested_decision / executor_detail 都已透传给模型作为信号，
        # 由它综合判断；此处只做"强信号丢失"的防御兜底：
        # 当上游已判需复核且 matched_rules 为空（疑似传输丢失）时，allow 钳制为 need_confirm_after_warning，
        # 避免在零信号下让模型替用户拍板。
        if decision == "allow" and not matched_rules:
            ls = str(local_suggested_decision or "").strip()
            if ls in ("need_confirm", "need_confirm_after_warning"):
                decision = "need_confirm_after_warning"
        reason_out = str(parsed.get("reason") or "").strip() or "检察员建议人工复核。"
        advice_out = str(parsed.get("advice") or "").strip()
        rethink_suggestion = str(parsed.get("rethink_suggestion") or "").strip()
        # withdraw_and_rethink 的正当性全在"能给出可执行的纠正方向"；给不出（连 advice 都没有）
        # 就没资格让系统自处理 → 升级为 need_confirm_after_warning 交还用户。
        if decision == "withdraw_and_rethink" and not rethink_suggestion and not advice_out:
            decision = "need_confirm_after_warning"
        return {
            "decision": decision,
            "reason": reason_out,
            "advice": advice_out,
            "rethink_suggestion": rethink_suggestion,
            "matched_rules": matched_rules,
            "command": command,
        }
    except Exception as exc:
        logger.warning(f"敏感操作检察员调用失败，使用回退策略: {exc}")
        return _fallback_sensitive_review(command, matched_rules, "检察员调用失败；")


async def wait_sensitive_review_decision(
    user_id: str, conversation_id: str, review_id: str, timeout_seconds: int,
) -> Dict[str, Any]:
    review_key = _get_sensitive_review_key(user_id, conversation_id, review_id)
    waited = 0.0
    poll_interval = 0.35
    while waited < timeout_seconds:
        if not redis_client_user.exists(review_key):
            return {"status": "expired"}
        payload = json.loads(redis_client_user.get(review_key))
        status = payload.get("status")
        if status in ["approved", "rejected"]:
            return payload
        await asyncio.sleep(poll_interval)
        waited += poll_interval
    return {"status": "timeout"}
