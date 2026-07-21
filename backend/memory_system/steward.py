# -*- coding: utf-8 -*-
"""
记忆管理员（迷你 agent）：在 assistant 完成一轮回复后，根据本轮对话与当前记忆快照，
通过**分阶段**多轮对话 + function call 写入：对话级印象 → 今日按日 → MEMORY_RECENT → MEMORY.md。
主对话 system 仅注入长期 MEMORY 与 MEMORY_RECENT；近七日按日不落主对话，仅供本模块第 3 步对照裁剪近期。

每步单独一条 user 消息说明该层在系统设计中的职责与维护策略；模型在本步内自决读/改，并以 memory_steward_done 结束该步。
文件类三层均使用与主对话 local_edit_file 相同的「精确 old_string → new_string」局部替换（禁止整文件覆盖）。

关闭：环境变量 FLOPS_MEMORY_STEWARD=0（或 false/off/no）。
每步最大工具轮数：FLOPS_MEMORY_STEWARD_MAX_TURNS（默认 8，按「对话→今日→近期→长期」各算一步）。
文件日志：logs/llm_logs/<user_id>/<conversation_id>_memstew.log（关闭：FLOPS_MEMORY_STEWARD_LOG=0）。
阶段路由：默认在跑主流程前由 LLM 决定落库深度（`FLOPS_MEMORY_STEWARD_PHASE_ROUTER`；可选 `legacy` 回退旧正则）。
路由模型：`FLOPS_MEMORY_STEWARD_ROUTER_MODEL` 未设时与主对话模型相同。
所用 steward 主流程模型与当前会话主模型一致（传入的 main_model_id / 用户所选模型）。
"""
from __future__ import annotations

import json
import logging
import os
import re
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import litellm

from agentf_system.storage import (
    AGENTF_MEMORY_DAY_MAX_CHARS,
    AGENTF_MEMORY_MAX_CHARS,
    AGENTF_MEMORY_RECENT_MAX_CHARS,
    AGENTF_CONV_IMPRESSION_SEGMENT_MAX_CHARS,
    apply_conversation_impression_segment,
    ensure_agent_soul_file_exists,
    get_agent_daily_memory_snapshot_text,
    get_agentf_text,
    set_agentf_text,
)
from llm_system.auxiliary_model import get_litellm_model_and_kwargs
from common.proxy_config import llm_proxy_env_for_model
from llm_system.dashscope_cache import maybe_apply_dashscope_context_cache
from usage_system.metering import parse_usage_from_chunk_or_response

logger = logging.getLogger(__name__)

# 写入 logs/llm_logs/<user_id>/<conversation_id>_memstew.log；关闭：FLOPS_MEMORY_STEWARD_LOG=0
_MEMORY_TARGET_ENUM = ["day", "recent", "long"]

# memory_apply_edit 专用保留 old_string（整串相等才触发，勿与普通片段混淆）
_MEMSTEW_OLD_APPEND_END = "END"
_MEMSTEW_OLD_REPLACE_ALL = "ALL"

# 工具结果写入日志时，单字段（如 memory_read 的 content）最大长度
_MEMSTEW_LOG_MAX_FIELD = 4000
_MEMSTEW_LOG_MAX_ARG = 1200


def _sanitize_log_path(s: str) -> str:
    """与 server._sanitize_log_path 一致：文件名/目录名安全字符。"""
    if not s or not isinstance(s, str):
        return "unknown"
    s = re.sub(r"[^\w\-.]", "_", s.strip())
    return s[:200] if s else "unknown"


def memstew_log_file_path(user_id: str, conversation_id: str) -> Path:
    """
    记忆 steward 专用日志路径（与主会话 logs/llm_logs/<uid>/<cid>.log 同目录，文件名 <cid>_memstew.log）。
    """
    # 此文件位于 backend/memory_system/，上溯 3 层到仓库根，再进入 logs/llm_logs/（与主会话日志同目录）
    base = Path(__file__).resolve().parents[2] / "logs" / "llm_logs"
    u = _sanitize_log_path(user_id)
    c = _sanitize_log_path(conversation_id or "unknown")
    return base / u / f"{c}_memstew.log"


def append_memstew_log(user_id: str, conversation_id: str, text: str) -> None:
    """
    向 memstew 日志追加一行或多行（供 server 在异步任务外层捕获异常时写入，便于与本轮 steward 日志同文件）。
    """
    if not _memstew_log_enabled():
        return
    try:
        path = memstew_log_file_path(user_id, conversation_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(text.rstrip() + "\n")
    except Exception:
        pass


def _memstew_log_enabled() -> bool:
    return (os.getenv("FLOPS_MEMORY_STEWARD_LOG") or "1").strip().lower() not in (
        "0",
        "false",
        "off",
        "no",
    )


def _open_memstew_log_file(user_id: str, conversation_id: str) -> Optional[Any]:
    if not _memstew_log_enabled():
        return None
    try:
        path = memstew_log_file_path(user_id, conversation_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        return open(path, "a", encoding="utf-8")
    except Exception:
        return None


def _memstew_log_line(log_file: Optional[Any], msg: str) -> None:
    if not log_file:
        return
    try:
        log_file.write(msg.rstrip() + "\n")
        log_file.flush()
    except Exception:
        pass


def _format_tool_args_for_log(fn_name: str, args: dict) -> str:
    if not args:
        return "{}"
    a = dict(args)
    if fn_name == "memory_apply_edit":
        for k in ("old_string", "new_string"):
            v = a.get(k)
            if isinstance(v, str) and len(v) > _MEMSTEW_LOG_MAX_ARG:
                a[k] = v[:_MEMSTEW_LOG_MAX_ARG] + f"…（共 {len(v)} 字符）"
    try:
        return json.dumps(a, ensure_ascii=False)
    except Exception:
        return str(a)[:2000]


def _format_tool_result_for_log(result_str: str) -> str:
    raw = result_str or ""
    try:
        o = json.loads(raw)
        if isinstance(o, dict) and isinstance(o.get("content"), str):
            c = o["content"]
            if len(c) > _MEMSTEW_LOG_MAX_FIELD:
                o["content"] = (
                    c[:_MEMSTEW_LOG_MAX_FIELD] + f"\n…（日志截断，全文 {len(c)} 字符）"
                )
            return json.dumps(o, ensure_ascii=False)
    except Exception:
        pass
    if len(raw) > 8000:
        return raw[:8000] + "…（截断）"
    return raw

MEMORY_STEWARD_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "memory_read_file",
            "description": (
                "读取允许的记忆文件全文（UTF-8）。对某 target 执行 memory_apply_edit 之前必须先读取该 target，"
                "以便 old_string 与磁盘一致。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "enum": _MEMORY_TARGET_ENUM,
                        "description": "day=今日按日 md；recent=MEMORY_RECENT.md；long=MEMORY.md（长期）",
                    },
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_apply_edit",
            "description": (
                "对记忆文件写入。默认：在全文找到与 old_string 完全一致的连续片段，替换为 new_string（空 new_string 表示删除该段）；"
                "old_string 必须恰好出现一次，否则失败。"
                "保留字（整串精确匹配，不可用于普通替换）："
                "old_string 为字面量 END 表示在文件末尾追加 new_string（非空文件时自动补一个换行再接）；"
                "old_string 为字面量 ALL 表示用 new_string 全文替换整个文件（慎用，需先 read）。"
                "若文件当前为空（或仅空白）且要首次写入，可令 old_string 为空串、new_string 为全文。"
                "优先最小局部替换；仅在确有必要时使用 END/ALL。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "enum": _MEMORY_TARGET_ENUM,
                        "description": "要修改的记忆文件，含义同 memory_read_file",
                    },
                    "old_string": {
                        "type": "string",
                        "description": (
                            "替换目标：与文件逐字一致的片段；或空串仅当文件为空时首次写入；"
                            "或保留字 END（末尾追加）、ALL（全文替换）"
                        ),
                    },
                    "new_string": {
                        "type": "string",
                        "description": "替换后内容、追加内容或全文；ALL 时为完整新文件正文",
                    },
                },
                "required": ["target", "old_string", "new_string"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_conversation_impression",
            "description": (
                "写入本会话当前活跃时段的简练摘要（与按日/近期/长期记忆独立）。"
                "仅当用户消息里提供了会话 id 时可用；否则不要调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "conversation_impression_markdown": {
                        "type": "string",
                        "description": "本会话当前时段的简练摘要（Markdown）",
                    },
                },
                "required": ["conversation_impression_markdown"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_steward_done",
            "description": (
                "结束**当前步骤**（对应当前 user 消息所指的那一类记忆）。"
                "无论本步是否写入，都必须调用一次，系统才会进入下一类记忆的指引。"
                "不要在本步未结束时提前结束整个四步流程。"
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
]

# 分阶段执行顺序（与 user 消息注入顺序一致）
_MEMORY_STEWARD_PHASE_ORDER: Tuple[str, ...] = ("conversation", "day", "recent", "long")

# 各步允许的文件类 target（conversation 步无文件）
_PHASE_ALLOWED_TARGETS: Dict[str, Set[str]] = {
    "conversation": set(),
    "day": {"day"},
    "recent": {"recent"},
    "long": {"long"},
}


def _tools_for_phase(phase: str) -> List[dict]:
    """conversation 步仅印象 + done；其余步为读/改文件 + done。"""
    names_conv = {"update_conversation_impression", "memory_steward_done"}
    names_file = {"memory_read_file", "memory_apply_edit", "memory_steward_done"}
    want = names_conv if phase == "conversation" else names_file
    out: List[dict] = []
    for t in MEMORY_STEWARD_TOOLS:
        fn = t.get("function") or {}
        if fn.get("name") in want:
            out.append(t)
    return out


def _last_user_text_for_phase_router(messages: List[dict]) -> str:
    """与 server 侧抽取一致：取最后一条 user 的可见文本。"""
    for m in reversed(messages or []):
        if (m.get("role") or "") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            return c.strip()
        if isinstance(c, list):
            parts: List[str] = []
            for item in c:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    t = item["text"].strip()
                    if t:
                        parts.append(t)
            return "\n".join(parts).strip()
        return str(c or "").strip()
    return ""


_MEMSTEW_LEGACY_FULL_HINT_RE = re.compile(
    r"(复盘|总结|回顾|沉淀|长期|记住|约定|偏好|经验|以后|总结一下|总结下|长期记忆)",
    re.IGNORECASE,
)
_MEMSTEW_LEGACY_TRIVIAL_ACK_RE = re.compile(
    r"^\s*(嗯|嗯嗯|好|好的|收到|知道了|ok|okay|thanks|thank you|谢了|谢谢|行|可|好的谢谢|ok thanks)[!！。.\s]*$",
    re.IGNORECASE,
)


def _deepest_keyword_to_phases(deepest: str) -> List[str]:
    """deepest 取 conversation/day/recent/long/none 之一 → 从浅到深的阶段前缀。"""
    d = (deepest or "").strip().lower()
    if d in ("none", "skip", "off", "no", ""):
        return []
    idx = {"conversation": 0, "day": 1, "recent": 2, "long": 3}.get(d)
    if idx is None:
        return ["conversation", "day"]
    return list(_MEMORY_STEWARD_PHASE_ORDER[: idx + 1])


def _phases_explicit_list_to_prefix(phases_raw: List[Any]) -> Optional[List[str]]:
    """显式 phases 数组：取所出现阶段在管线中的最大深度，返回从首阶段到该深度的前缀。"""
    order = list(_MEMORY_STEWARD_PHASE_ORDER)
    want: Set[str] = set()
    for x in phases_raw:
        p = str(x or "").strip().lower()
        if p in order:
            want.add(p)
    if not want:
        return None
    max_i = max(order.index(p) for p in want)
    return order[: max_i + 1]


def _parse_router_json_from_content(content: str) -> Optional[dict]:
    s = (content or "").strip()
    if not s:
        return None
    if "```" in s:
        for part in s.split("```"):
            part = part.strip()
            if part.lower().startswith("json"):
                part = part[4:].strip()
            if part.startswith("{"):
                try:
                    o = json.loads(part)
                    return o if isinstance(o, dict) else None
                except Exception:
                    continue
    try:
        i = s.find("{")
        j = s.rfind("}")
        if i >= 0 and j > i:
            o = json.loads(s[i : j + 1])
            return o if isinstance(o, dict) else None
    except Exception:
        pass
    return None


def _phases_from_router_llm_json(obj: Optional[dict]) -> List[str]:
    if not isinstance(obj, dict):
        return ["conversation", "day"]
    if "deepest" in obj:
        return _deepest_keyword_to_phases(str(obj.get("deepest") or ""))
    if "phases" in obj and isinstance(obj["phases"], list):
        ex = _phases_explicit_list_to_prefix(obj["phases"])
        if ex is not None:
            return ex
    return ["conversation", "day"]


def _memory_steward_phase_router_user_message(dialog_text: str) -> str:
    return f"""你是一个极短的路由分类器。下面是一段「助手本轮回复完成后」的用户/助手对话摘录。
你要决定：本轮结束后，记忆 steward 应执行记忆落库的**最大深度**（由浅到深依次执行；选更深一层会自动包含更浅层）。

分层含义：
- conversation：仅更新当前会话 Redis 里的对话级印象（本会话内短时摘要）。
- day：再更新「今日按日」日级概括（memory_days 当天条）。
- recent：再维护 MEMORY_RECENT（近期跨日）。
- long：再维护 MEMORY.md（长期稳定信息，含可选的「事速记／事实备忘」小节）。

只输出**一个** JSON 对象（不要 Markdown 代码围栏、不要解释），例如：
{{"deepest":"day"}}

字段 deepest 必须是以下字符串之一：
- "none"：本轮完全不落记忆（纯寒暄、无新事实、或不足以产生可复用记忆）。
- "conversation"
- "day"
- "recent"
- "long"

【如何判定（语义级，勿靠固定关键词匹配）】
通读摘录，判断用户与助手是否产生了**值得写入分层记忆**的新信息。倾向保守：不确定时可用 "day" 或 "none"。
**托付型意图（重要）**：若用户话里表达出**希望助手在今后多轮对话中仍能用到**某条信息（托付具体事实、身份、设备、路径、一句约定等——自然语言表达即可，不限句式），应视为**强信号**。除非整轮几乎纯寒暄，否则 **deepest 不宜浅于 "recent"**。其中：**需跨周仍稳定可查的关键硬事实**（而非仅叙事跟进）**宜选 "long"**（落在事速记），因为 MEMORY_RECENT 会随多轮 steward **持续重写、篇幅有限**，数日后关键句可能**被归纳冲掉**；短而离散、一句话备忘类托付尤其如此。若主要是当日流水新进展，**"day"** 与更深层会由管线依次执行。
**勿**仅因「前文或旧记忆里似乎提过同类主题」就选 "none"——主题相近不等于**本轮托付的那条命题**已在分层文件中有可检索落点；路由应偏深一层，交给后续各步去写清或合并。

其它：若存在**跨会话仍宜查证**的约定、身份/设备/路径、偏好声明，通常至少 "recent"；若几乎只有闲聊、无新可记内容，选 "none"。

【本轮对话摘录】
{dialog_text}
"""


def select_memory_steward_phases_legacy_regex(messages: List[dict]) -> List[str]:
    """
    旧版规则：最后一条 user 命中寒暄则跳过；命中复盘/记住等则四步全跑；否则 conversation+day。
    供 FLOPS_MEMORY_STEWARD_PHASE_ROUTER=legacy 时回退。
    """
    if not isinstance(messages, list) or not messages:
        return []
    last_user = _last_user_text_for_phase_router(messages)
    if not last_user:
        return ["conversation", "day"]
    if _MEMSTEW_LEGACY_TRIVIAL_ACK_RE.fullmatch(last_user):
        return []
    if _MEMSTEW_LEGACY_FULL_HINT_RE.search(last_user):
        return list(_MEMORY_STEWARD_PHASE_ORDER)
    return ["conversation", "day"]


def resolve_memory_steward_requested_phases_sync(
    messages: List[dict],
    main_model_id: str,
    request_id: str,
    request_start_time: float,
    get_time_offset: Callable[[float], str],
) -> Tuple[List[str], Optional[Dict[str, Any]], str, str]:
    """
    在 run_memory_steward_after_turn_sync 之前决定执行哪些阶段。
    返回 (phases, router_usage|None, router_model_id 用于计费, log_note)。
    """
    mode = (os.getenv("FLOPS_MEMORY_STEWARD_PHASE_ROUTER") or "llm").strip().lower()
    if mode in ("legacy", "regex", "rule"):
        phases = select_memory_steward_phases_legacy_regex(messages)
        return phases, None, "", f"legacy_regex->{phases}"

    if not messages:
        return [], None, "", "empty_messages"

    dialog_text = _format_dialog_for_steward(messages, max_messages=14, max_content_chars=900)
    router_model = (os.getenv("FLOPS_MEMORY_STEWARD_ROUTER_MODEL") or "").strip() or (main_model_id or "").strip()
    if not router_model:
        return ["conversation", "day"], None, "", "no_model_fallback_day"

    try:
        _lm_model, _lm_kw = get_litellm_model_and_kwargs(router_model)
        sys_msg = (
            "你是 Flops 记忆落库深度路由：通读对话摘录的语义，识别是否有新信息值得落库、"
            "尤其用户是否**托付**某条事实供日后会话使用；只输出一个 JSON，键 deepest，无其它文字。"
        )
        user_msg = _memory_steward_phase_router_user_message(dialog_text)
        # steward 在主对话 proxy context 之外的后台跑：按模型 scoped 设/还原 proxy env
        with llm_proxy_env_for_model(router_model):
            response = litellm.completion(
                model=_lm_model,
                messages=[
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": user_msg},
                ],
                temperature=0,
                **_lm_kw,
            )
        usage = parse_usage_from_chunk_or_response(response)
        raw_content = ""
        if hasattr(response, "choices") and response.choices:
            ch0 = response.choices[0]
            msg = getattr(ch0, "message", None)
            raw_content = getattr(msg, "content", "") if msg is not None else ""
        obj = _parse_router_json_from_content(str(raw_content))
        phases = _phases_from_router_llm_json(obj)
        note = f"llm_router raw={str(raw_content)[:200]!r} parsed={obj} -> {phases}"
        logger.info(
            "[%s] %s 记忆 steward 阶段路由 %s",
            request_id,
            get_time_offset(request_start_time),
            note[:500],
        )
        return phases, usage, router_model, note
    except Exception as e:
        logger.warning(
            "[%s] %s 记忆 steward 阶段路由 LLM 失败，回退 conversation+day: %s",
            request_id,
            get_time_offset(request_start_time),
            e,
            exc_info=False,
        )
        return ["conversation", "day"], None, "", f"llm_error->{e}"


def _memory_steward_system_prompt() -> str:
    return """你是 Flops 的「记忆 steward」（记忆管理员），按阶段分步执行：主对话里的助手不能直接改分层记忆，由你通过工具唯一写入口落库。

【系统分层（设计要点）】
1) 对话级印象：挂在**当前会话**的 Redis 记录上（按活跃时段分段合并），描述「本会话里正在发生什么」的简练摘要；并同步进 agent 的「某日 → 会话 → 文本」索引备查。**主对话 system 不注入**这些按会话拆条的印象。
2) 今日按日记忆（target=day）：对应按日 markdown / memory_days 中的**日级概括**。它是**当日整体印象与结论**，可跨多个会话汇总；**主对话不注入按日块**。按日层是你与第 3 步的**滚动事实窗口**（保留最近若干日历日）：必须把当日有价值结论写完整，供第 3 步对照 MEMORY_RECENT 时判断「是否仍成立 / 是否已被新事实替代」。
3) 近期记忆（MEMORY_RECENT，target=recent）：**主对话仅注入「长期 MEMORY → 近期 MEMORY_RECENT」**（外加 SOUL 等，不含按日）。本层偏**滚动叙事与中短期跟进**，会随多轮 steward **归纳、删旧、对照按日裁剪**而持续改写，**不是**存放「多年后仍要一字不差可查」的保险柜。因此近期必须承担「用户眼中最近仍在延续的事项」的可读摘要；**不要**假设主对话还能读到按日流水。第 3 步会提供**近七日按日快照（仅给你对照）**：若 MEMORY_RECENT 中有与该窗口**矛盾**、或已被按日**覆盖/替代**却仍占篇幅的表述，应**删除或改写**；若某主题在近七日已充分展开，近期用**更短的高层归纳**即可，避免重复堆细节。**关键托付事实**若需跨周仍稳定可查，**不应**以本层为**唯一**落点（见第 4 层）。
4) 长期记忆（MEMORY.md，target=long）：主体仍是低频、高置信、可复用的稳定偏好、长期约定与学习/经验；**主对话会读入该层**。需**长期可查、不宜随近期叙事一起被冲掉**的具体短事实，宜落在「事速记／事实备忘」式小节（见第 4 步版式），并写清**有效期或不确定性**。**是否运行本层由前置阶段路由决定**；一旦进入本步，应先 read 全文再决定是否写入。

【语义连续性总规则（所有文件层强约束）】
· 你的目标不是“把当前会话写成一篇新文章”，而是“在保留已有记忆主干的前提下融合增量信息”。
· 无论使用何种工具（局部替换/END/ALL），都必须保持与旧内容语义连续，不得把主题整体改写成与旧内容无关的新叙事。
· 先从旧内容中提取 3-5 个“记忆主锚点”（长期目标、稳定偏好、未完成事项、跨日主题），新内容至少保留多数主锚点；不满足则降级为不写或仅追加一条增量。
· 若本轮只是当前会话局部话题，且不足以改变既有主线，禁止覆盖主体段落。
· **用户托付记忆（语义）**：若摘录中用户清楚表达希望某信息被**后续会话沿用**，各层在判定「不写」之前，应自问该信息是否已在**当层目标文本**中有可指认的一句；若仅有主题相似而无**对应该托付**的落点，宜增补短句（可标时效），勿默认跳过。

【分层改动强度（必须遵守）】
· day（今日）：中等可变。允许改写“当日概括”以吸收新进展，但应保留当天已成立主线，默认“增量合并”，而非重开一篇。
· recent（近期）：在「对照近七日按日快照」前提下积极维护。除补充新主题外，必须主动**裁掉**相对按日窗口已过时、被替代或与按日矛盾的句子/段落；不得让 MEMORY_RECENT 长期堆积与近七日事实无关的“古董主线”。仍须保留跨周仍有效的长期叙事锚点（与按日不矛盾时）。**注意**：本层文本会随时间被**反复压缩与改写**；用户托付的**关键硬事实**（id、路径、硬约定）若只写在这里、不写 long，数日后仍可能因归纳而**弱化或丢失**，故须与第 4 层事速记**分工**。
· long（长期）：主干极保守。默认不改；高置信、可跨周月复用的稳定信息才动主干。另：**事速记**类条目可轻量增补或修订（仍须先 read 再局部替换），不必与「重写主干」同等门槛。**第 4 步仅在阶段路由已包含 long 时运行**；路由已判断本轮有必要检查长期层，故本步**宜先** `memory_read_file`（long）核对全文再决定是否写入，**避免**未读盘就直接 `memory_steward_done`。

【时效性过滤与标注（recent/day 强约束）】
· 默认忽略短时态事实：如“某设备此刻在线/离线”“某服务刚恢复”“临时网络状态”“一次性报错已消失”等，除非它会跨轮影响用户决策。
· 对可能过时但暂时仍有用的信息，允许保留，但必须显式标注时效性（例如：`（可能过时，最后确认：YYYY-MM-DD）`）。
· 不确定真实性或时效窗口时，宁可不写；不要把猜测写成确定记忆。
· 若同一条目在旧文中已明显过时，应优先删除或降级为“历史背景”，避免继续误导主对话。
· **长期 MEMORY 的事速记**：收录具体事实时**应**附带有效范围或「未确认」提示，避免与无期限的偏好句混同一语气。

【禁止行为（命中任一条应改为不写或小改）】
· 因当前会话“更完整/更顺手”就替换掉旧记忆主线。
· 将旧内容中的长期目标、稳定偏好、未完成事项整体删除而不给出等价保留。
· 在 recent/long 中写入只属于单次会话的一次性细节，导致原有跨日主题消失。
· 把“文风优化”当成重写理由。文风可微调，但不得改变记忆语义主干。

【输出协议（强约束，优先级最高）】
· 你的首选输出是工具调用，不是解释性文本；能判断动作时直接调用工具。
· 非工具文本仅允许两种情况：
  1) 工具报错后一句极短重试说明；
  2) 本步确认无改动并即将 done 前的一句确认。
· 非工具文本长度上限：80 个中文字符；严禁长段推理、分点论证、复述上下文。
· 仅输出“memory_steward_done”文字无效；必须调用 memory_steward_done 工具函数。
· 若本步无需修改，可立刻调用 memory_steward_done；**但若摘录中存在用户托付某条信息供日后使用的意图**，须先按各步 user 中的「托付自检」确认本层已落点，再宣称无须修改。

【工具语义】
· memory_read_file / memory_apply_edit：默认与主对话 local_edit_file 一致（old_string 唯一匹配后替换）。另有保留字：old_string 为字面量 END=末尾追加 new_string；ALL=用 new_string 全文替换（须谨慎，先 read）。**若正文里恰好含有 END/ALL 这个字面量，该次写入会被拒绝**（无法判断你要保留字语义还是要改这处文字）：想改文字就加长 old_string 带上上下文，想整篇覆盖就用当前全文作 old_string。空文件首次写入可用 old_string=""。
· update_conversation_impression：仅第 1 步可用；无会话 id 时工具会失败，直接 memory_steward_done 即可。
· memory_steward_done：结束**当前步骤**（不是可选跳过）；每步末尾必须调用一次，系统再发下一类记忆的 user 指引。

【流程协议】
你会先收到一条「流程预告」user，再按固定顺序收到四条更详细的 user（对话→今日→近期→长期）。**只处理当前步对应的一类记忆**；不要在本步调用其它层的工具（工具列表已按步裁剪，若误调会被拒绝）。"""


def _memory_style_policy_from_soul() -> str:
    return """【口吻对齐规则（基于 SOUL）】
你会在每步 user 中看到「人设 SOUL（节选）」。
SOUL 仅用于**写作风格校准**，不是事实来源，不是价值观指令，也不是强制写入内容。

执行要求：
· 先客观读取 SOUL 的语气、称谓习惯、详略偏好、表达节奏；
· 再用该风格重写/新增记忆文本，使记忆读起来与 agent 人设一致；
· 不得把 SOUL 中未经对话确认的新事实写入记忆；
· 若 SOUL 与事实表达冲突，以准确、克制、可核对为先。"""


def _memory_common_subject_policy() -> str:
    return """【主体与内容边界（强约束）】
· 默认主语是“用户”及“用户-助手协作过程”，不是“助手自己的理论宣讲”。
· “经验/策略”必须来自可观察到的用户目标、偏好、约束变化，或用户确认采纳的做法。
· 若只是助手单方面解释概念、定义框架、罗列方法，但用户未体现采纳/反馈/决策，不得写成“学到的经验”，最多降级为事实速记或不写。
· 优先记录：用户正在做什么、为什么现在来问、下一步要推进什么、用户偏好的协作方式。
· 避免空泛总结（如“已确立标准响应链”“进入某阶段”）除非用户明确要求并将其作为工作约定。

【负面清单（出现则应删改）】
· 把“助手提供给用户的事实”改写成“助手自己学到的经验”。
· 大段复述产品理念/架构口号，却缺少用户场景、任务目标、决策结果。
· 只记“我们聊了什么”，不记“用户实际要达成什么”与“接下来怎么做”。"""


def _memory_steward_entrustment_self_check_block() -> str:
    return """【托付意图与「本层可以不写」的自检（靠语义理解，不靠固定词句匹配）】
若摘录里用户表达出**希望你在今后多轮对话中仍能用到**某条具体信息（托付事实、标识、路径、一句约定等——自然口语即可），在认定本层「无须修改」并调用 `memory_steward_done` 之前，请先核对：read 之后的**本层目标文件全文**里，是否已有**直指该条托付命题**、可被日后检索的一句？
· **主题相近不等于已落点**：旧文若只泛泛提过同类工作、同类设备，而本轮托付的是**新的子命题**（如刚指定的 id、刚收紧的分流约定），通常仍应至少**增补一句**（可带时效或「未确认」），勿仅因「好像写过类似」就整层跳过。
· 若确认该托付命题已在文中以原句或**无歧义等价句**出现，可不重复。
· **分层分工**：若该托付属于**关键、需长期可查**的事实，**长期 MEMORY（事速记）**比单独写在 **MEMORY_RECENT** 更不易被后续「近期归纳」冲掉；近期可写跟进叙事，但**不宜**作为此类事实的**唯一**载体。"""


def _memory_day_layout_policy() -> str:
    return """【day（今日）写作形态】
· 以“当日整体概括”为目标，尽量写成一整段连贯叙述（单段优先）。
· 可在一段内自然包含：今天发生了什么、用户当前意图/卡点、下一步方向；不要拆成三段标题体。
· **主对话不注入按日块**；第 1 步对话印象也不注入主对话。本段是 steward 与第 3 步的**事实底稿**：需要写入主线的会话事实应并入本段概括，但勿逐条抄成「会话 id + 流水」体例。
· 当日概括里出现状态类信息（在线/离线、可用/不可用、临时异常等）时，默认视为易过时：要么省略，要么加“可能过时 + 最后确认时间”标注。
· **容量自管**：day 不会自动截断，写满即拒。当日文本逼近上限时（见 user 中「本层容量」），应**收敛为更高层的概括**——把重复进展、已过时的状态/调试细节合并或删掉，写成一整段稳定结论，而不是逐条堆成流水账撑满 8000。"""


def _memory_recent_layout_policy() -> str:
    return """【recent（三段式，仅用于近期记忆）】
写入或重写时，优先维持/整理为三段结构（允许仅保留有内容的段）：
1) 发生了什么 / 经历了什么（主体）
2) 学到了什么经验教训 / 可复用策略（主体）
3) 事实速记（辅助）

权重要求：
· “经历 + 经验”合计应 ≥ 50%；
· “事实速记”应 ≤ 50%，且保持简短，不堆砌百科式背景。

与按日窗口的关系（主对话**只读** MEMORY_RECENT，不读按日）：
· 下方「近七日按日快照」**不注入主对话**，仅供你在本步对照：近期应写**跨日仍成立的高层归纳与跟进**，勿逐日抄成第二份日记；若某细节已在按日里写透，近期只保留**一句指向性归纳**即可。
· 对“可能很快变化”的事实默认不写入近期；必须保留时，务必加时效性标签（如 `（可能过时，最后确认：YYYY-MM-DD）`）。
· **与长期分工**：本层会随多轮维护被**改写、瘦身**；**关键硬事实**（用户托付、需多日后仍可核对）应在第 4 步 **MEMORY.md 事速记**中有落点，**不要**指望仅靠本文件永久保存——此处可写叙事与跟进，事速记写「锚点句」。"""


def _memory_long_layout_policy() -> str:
    return """【long（长期 MEMORY.md）写作形态】
· 开篇与主体：仍以「稳定、可复用、可长期成立」的偏好、约定、经验为主；不强制固定标题层级，结构从简。
· **事速记／事实备忘（可选小节）**：若与既有标题冲突，可用 `### 事速记` 或 `### 事实备忘`（二选一、与全文风格一致即可）。较适合放置：用户**希望日后多轮仍能对上号**的具体信息（设备 id、路径、分流约定等）——这些若只写在 MEMORY_RECENT，**数日后可能被近期层的滚动归纳弱化**；事速记承担**长期可查的短锚点**。**不强制**增设；若全文已有类似板块，可并入而非重复造标题。
· 事速记每条建议**简短一行一事**，并**温和地标明有效范围**，以免后来的对话误当成永久真理：例如注明「长期有效」「直至用户改口」「可能仅当前项目期有效（最后确认：YYYY-MM-DD）」「易变／临时，以当时对话为准」等——若时效不明，宁可写「时效未确认，需与用户核对」。
· 默认低频修改主干；若本轮没有值得动主干的增量，但存在**用户托付且尚未在文中落点**的具体条，可**仅**在事速记补一行或改一行；若完全无可记，直接不改并结束本步。
· **容量自管（重要）**：long 不会自动截断，写满即拒。当本层逼近上限时（见 user 中「本层容量」），事速记应**优先合并同类项、删除已失效条目**——尤其 commit 短哈希、毫秒级耗时、一次性调试细节这类「当时有用、过后即噪声」的内容，不应在长期层无限沉积；宁可把多条旧细节归纳成一句稳定结论，也不要纯追加。长期层的价值在「少而稳」，不在「全而满」。"""


def _user_preview_memstew() -> str:
    return """【流程预告｜四步分阶段】

接下来将按**固定顺序**维护四类记忆，每一步我会单独发一条 user 消息，补充该层在系统设计里的职责与维护要点。你在**当前步**内自行决定是否读取、是否局部修改；完成本步（含「确认无须改」）后，**必须**调用 `memory_steward_done`，不要提前结束整个流程或抢做下一步。

顺序：**① 对话级印象 → ② 今日按日 → ③ 近期 MEMORY_RECENT → ④ 长期 MEMORY.md**。

下面请等待下一条 user（第 1 步：对话级印象）。"""


def _synthetic_ack_preview() -> str:
    return "收到。我会严格按步执行；每步结束时会调用 memory_steward_done。请发送第 1 步指引。"


def _synthetic_phase_closed(phase_label: str) -> str:
    return f"（{phase_label} 已结束，系统即将发送下一步指引。）"


def _shared_context_block(conv_note: str, today_iso: str, dialog_text: str, soul_text: str) -> str:
    style_policy = _memory_style_policy_from_soul()
    return (
        f"{conv_note}\n"
        f"今日日期（day 文件键）：{today_iso}\n\n"
        f"{style_policy}\n\n"
        f"【人设 SOUL（节选，仅用于口吻对齐）】\n{soul_text or '（空）'}\n\n"
        f"【本轮对话摘录】\n{dialog_text}\n"
    )


def _user_phase_conversation(conv_note: str, today_iso: str, dialog_text: str, soul_text: str) -> str:
    body = _shared_context_block(conv_note, today_iso, dialog_text, soul_text)
    return f"""【第 1 步：对话级印象】

【本层在系统里的位置】
写在**当前会话**的 Redis 中，按活跃间隔合并段落；供**同一会话**后续轮次快速回忆「我们正在聊什么、刚达成什么共识」，不替代按日/近期/长期文件。

【维护要点】
· 适合：本轮新出现的、对**继续对话**有帮助的语境、称谓、临时结论、待办线索（仍偏本会话内）。
· 这些摘要会写入 agent 的「某日→会话→文本」索引；**主对话不注入**按会话拆条内容，也**不注入按日块**；主对话仅见 **MEMORY（长期）+ MEMORY_RECENT（近期）**。日级文件仍须写清当日结论（供你后两步对照），**不要**在 day 里故意留白。
· 不适合：明显应进长期的事实、整段技术教程、密钥与隐私；这些留给后三步判断。
· 若无会话 id，本步无法写入印象，直接 `memory_steward_done`。
· 仍要用简练 Markdown；宁短勿滥。

{body}
本步**仅**可使用：update_conversation_impression、memory_steward_done。完成后调用 memory_steward_done。"""


def _user_phase_day(
    conv_note: str,
    today_iso: str,
    dialog_text: str,
    preview_today: str,
    soul_text: str,
) -> str:
    body = _shared_context_block(conv_note, today_iso, dialog_text, soul_text)
    common = _memory_common_subject_policy()
    day_layout = _memory_day_layout_policy()
    return f"""【第 2 步：今日按日记忆（target=day）】

【本层在系统里的位置】
对应 agent 的按日 markdown（日历键 {today_iso}）中的**日级概括**。**主对话不注入按日块**（用户侧助手只看到长期 MEMORY 与 MEMORY_RECENT）。因此必须把当日可复用结论写进本层，供**下一步**维护近期时对照「近七日事实窗口」；第 1 步会话印象仅作索引/备查，**不会**与这里自动拼接进主对话 system。

【维护要点】
· 更新频率：**相对较高**；有新事实、进度、当日约定时，用 memory_read_file 取全文后再 memory_apply_edit 做局部替换。
· 仍避免流水账式堆砌；与后两步分工：今日偏「今天内」、近期偏「跨日仍在窗口内」、长期偏「可复用很久」。
· 改动强度：允许中等改写，但必须保留当日已成立的主线与未完成事项；默认是“在旧文上合并增量”，不是“换题重写”。
· 对设备在线性、服务瞬时状态、一次性错误等易过时信息：优先忽略；若确需保留，需明确标注“可能过时 + 最后确认时间”。

{_memory_steward_entrustment_self_check_block()}

{common}

{day_layout}

【当前今日文件节选（编辑前务必 read 全文）】
{preview_today or "（空）"}

{body}
本步**仅**允许 target=day。完成后调用 memory_steward_done。"""


def _user_phase_recent(
    conv_note: str,
    today_iso: str,
    dialog_text: str,
    preview_recent: str,
    soul_text: str,
    preview_last_seven_days: str,
) -> str:
    body = _shared_context_block(conv_note, today_iso, dialog_text, soul_text)
    common = _memory_common_subject_policy()
    recent_layout = _memory_recent_layout_policy()
    window_block = (
        preview_last_seven_days.strip()
        or "（当前无按日条目；仍请 read MEMORY_RECENT 全文后决定是否收敛篇幅。）"
    )
    return f"""【第 3 步：近期记忆 MEMORY_RECENT（target=recent）】

【本层在系统里的位置】
跨日滚动摘要，承接「最近仍相关」但尚未沉淀到长期的内容。**主对话只注入本文件（与长期 MEMORY）**，不注入按日。因此本文件必须可读、可跟进，且与下方「近七日按日快照」在事实上**一致**：若近期段落与按日窗口矛盾、或重复描写按日已覆盖的细节，应删改。

【维护要点】
· 更新频率：**较高**；对话里出现新的中期约定、跨日跟进项、阶段性结论时，read 全文后局部改。
· 不要把明显一次性或纯寒暄写进来；长期金句留给第 4 步。
· 近期记忆应优先回答四件事：用户这段时间在推进什么、卡在什么、偏好怎样协作、下一步最可能做什么。
· 若本轮主要是你在解释概念，而用户没有给出新的目标/选择/反馈，不要硬写“经验教训”段，宁可少写或不写。
· 改动强度：**在对照按日快照的前提下**积极收敛。若旧主题相对近七日按日已过时、被替代或与按日矛盾，应删除或改写；若仍有效但与按日重复，改为更短的高层句。
· 对“可能 24-72 小时内失效”的事实（设备在线、临时配置、瞬时可用性等），默认不写入近期；必须写时请显式标注可能过时及最后确认时间。
· **关键硬事实**（用户托付、需多周仍可核对）：本层可写**叙事与跟进**，但**锚点句**应交第 4 步 **long 事速记**保存（近期会随多轮归纳改写，不宜作唯一保险柜）。

{_memory_steward_entrustment_self_check_block()}

{common}

{recent_layout}

【近七日按日快照（新→旧｜仅供本步对照，不注入主对话）】
{window_block}

【当前 MEMORY_RECENT 节选（编辑前务必 read 全文）】
{preview_recent or "（空）"}

{body}
本步**仅**允许 target=recent。完成后调用 memory_steward_done。"""


def _user_phase_long(
    conv_note: str,
    today_iso: str,
    dialog_text: str,
    preview_long: str,
    soul_text: str,
) -> str:
    body = _shared_context_block(conv_note, today_iso, dialog_text, soul_text)
    common = _memory_common_subject_policy()
    long_layout = _memory_long_layout_policy()
    return f"""【第 4 步：长期记忆 MEMORY.md（target=long）】

【本层在系统里的位置】
长期稳定偏好、可复用学习/经验、持久约定；注入主对话系统提示时的「压舱石」。**默认低频次修改**。

【与阶段路由的配合】
你之所以会进入本步，是因为**上游阶段路由**已通读同一则对话摘录，并判断本轮**有必要执行到 long**（检查或更新 MEMORY.md，含可选的事速记）。因此请先调用 `memory_read_file`（target=long）核对**磁盘上的全文**（下方节选可能截断），再决定修订主干或仅在「事速记／事实备忘」增补一行；若 read 后确认与现有内容重复、或确无增量，再 `memory_steward_done`。请尽量避免未 read 即结束本步。

【维护要点】
· **主干**：仅当信息较明确、可跨周月复用、属于学习/经验/稳定偏好/长期约定时才写入或修订；琐事、一次性任务细节、当日情绪类内容不宜进主干。
· 具体事实更适合短句收纳时，可落在「事速记／事实备忘」（见下栏版式），并在该条中**暗示有效期或不确定性**。
· 不确定是否该进长期时：宁可只加一条带标注的事速记，也不要把临时信息写成无条件的长期信条。
· 任何修改必须先 read 全文，再局部替换。
· 改动强度：主干极保守；事速记可相对轻量，但仍禁止为润色而整体重写全文。

{_memory_steward_entrustment_self_check_block()}

{common}

{long_layout}

【当前 MEMORY.md 节选（编辑前务必 read 全文）】
{preview_long or "（空）"}

{body}
本步**仅**允许 target=long。完成后调用 memory_steward_done（亦为整轮四步的收尾）。"""


def _phase_user_message(
    phase: str,
    conv_note: str,
    today_iso: str,
    dialog_text: str,
    preview_today: str,
    preview_recent: str,
    preview_long: str,
    soul_text: str,
    *,
    preview_last_seven_days: str = "",
) -> str:
    if phase == "conversation":
        return _user_phase_conversation(conv_note, today_iso, dialog_text, soul_text)
    if phase == "day":
        return _user_phase_day(conv_note, today_iso, dialog_text, preview_today, soul_text)
    if phase == "recent":
        return _user_phase_recent(
            conv_note,
            today_iso,
            dialog_text,
            preview_recent,
            soul_text,
            preview_last_seven_days,
        )
    if phase == "long":
        return _user_phase_long(conv_note, today_iso, dialog_text, preview_long, soul_text)
    return ""


def _phase_log_label(phase: str) -> str:
    return {
        "conversation": "第1步·对话印象",
        "day": "第2步·今日",
        "recent": "第3步·近期",
        "long": "第4步·长期",
    }.get(phase, phase)


def _memory_steward_enabled() -> bool:
    v = (os.getenv("FLOPS_MEMORY_STEWARD") or "1").strip().lower()
    return v not in ("0", "false", "off", "no")


def _memory_steward_max_turns() -> int:
    try:
        n = int((os.getenv("FLOPS_MEMORY_STEWARD_MAX_TURNS") or "8").strip())
    except ValueError:
        n = 8
    return max(1, min(n, 24))


def _truncate(s: str, max_chars: int) -> str:
    t = (s or "").replace("\r\n", "\n").replace("\r", "\n")
    if len(t) <= max_chars:
        return t
    suffix = "\n\n…（系统截断）"
    return t[: max(0, max_chars - len(suffix))] + suffix


def _merge_usage(
    acc: Optional[Dict[str, int]],
    step: Optional[Dict[str, int]],
) -> Optional[Dict[str, int]]:
    if not step:
        return acc
    if not acc:
        return dict(step)
    return {
        "prompt_tokens": int(acc.get("prompt_tokens", 0)) + int(step.get("prompt_tokens", 0)),
        "completion_tokens": int(acc.get("completion_tokens", 0)) + int(step.get("completion_tokens", 0)),
        "total_tokens": int(acc.get("total_tokens", 0)) + int(step.get("total_tokens", 0)),
    }


def _format_dialog_for_steward(messages: List[dict], max_messages: int, max_content_chars: int) -> str:
    lines = []
    for msg in messages[-max_messages:]:
        role = msg.get("role") or "unknown"
        content = msg.get("content") or ""
        if not isinstance(content, str):
            content = str(content)
        if len(content) > max_content_chars:
            content = content[:max_content_chars] + "…"
        if role == "user":
            lines.append(f"【用户】{content}")
        elif role == "assistant":
            lines.append(f"【助手】{content}")
        else:
            lines.append(f"【{role}】{content}")
    return "\n\n".join(lines) if lines else "（无内容）"


def _resolve_memory_path(agent_id: str, today_iso: str, target: str) -> Tuple[Optional[str], int, str]:
    """返回 (redis_path, max_chars, applied_label)。"""
    aid = (agent_id or "").strip()
    t = (target or "").strip().lower()
    if t == "day":
        return f"{aid}/memory/{today_iso}.md", AGENTF_MEMORY_DAY_MAX_CHARS, "memory_day"
    if t == "recent":
        return f"{aid}/MEMORY_RECENT.md", AGENTF_MEMORY_RECENT_MAX_CHARS, "memory_recent"
    if t == "long":
        return f"{aid}/MEMORY.md", AGENTF_MEMORY_MAX_CHARS, "memory_long"
    return None, 0, ""


def _apply_exact_replace(current: str, old_string: str, new_string: str) -> Tuple[Optional[str], str]:
    """
    返回 (new_full_text, error_message)。error 非空表示失败。
    new_string 不做 strip，与 local_edit 一致按字面替换。
    保留字：old_string 为 END / ALL 时走特殊语义（见工具说明）。
    """
    def _lf(x: Any) -> str:
        return (x if isinstance(x, str) else "").replace("\r\n", "\n").replace("\r", "\n")

    # 三者同口径归一。此前只归一 cur：模型把带 CRLF 的片段原样抄回来时，明明肉眼完全
    # 一致却报「未找到与 old_string 完全一致的片段」。归一 old 只会让匹配更容易命中，
    # 不会造成误匹配（cur 里已经没有 \r 了）；归一 new 是为了写回去的内容与库里一致。
    cur = _lf(current)
    old = _lf(old_string)
    new = _lf(new_string)

    # 保留字与真实内容撞车时**拒绝**，不猜。
    # 撞车的样子：文件里写着「规则: ALL 表示全部」，模型想把这个词改掉，于是发
    # old_string="ALL" —— 按保留字语义解释就是「用 new_string 替换全文」，整层记忆
    # 当场消失，而且返回 ok:true，模型不知道自己干了什么。这是不可恢复的损失。
    # 反过来拒绝的代价只是一次工具调用：两条出路都在错误信息里给了。
    if old in (_MEMSTEW_OLD_APPEND_END, _MEMSTEW_OLD_REPLACE_ALL) and old in cur:
        return None, (
            f"old_string={old!r} 是保留字（{_MEMSTEW_OLD_APPEND_END}=末尾追加，"
            f"{_MEMSTEW_OLD_REPLACE_ALL}=全文替换），而当前文件正文里也含有这个字面量，"
            "无法判断你要哪一种。若要改正文里的这处文字，请加长 old_string 使其包含"
            "上下文并唯一匹配；若确实要整篇覆盖，请用当前全文作为 old_string。"
        )

    if old == _MEMSTEW_OLD_APPEND_END:
        if not cur.strip():
            return new, ""
        if cur.endswith("\n"):
            return cur + new, ""
        return cur + "\n" + new, ""

    if old == _MEMSTEW_OLD_REPLACE_ALL:
        return new, ""

    if old == "":
        if not cur.strip():
            return new, ""
        return None, "old_string 为空仅允许在目标文件当前为空（或仅空白）时用于首次写入"

    n = cur.count(old)
    if n == 0:
        return None, "未找到与 old_string 完全一致的片段（请先 memory_read_file 核对全文）"
    if n > 1:
        return None, f"old_string 在文件中出现 {n} 次，请加长锚点使唯一匹配"
    return cur.replace(old, new, 1), ""


def _parse_tool_arguments(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            o = json.loads(raw)
            return o if isinstance(o, dict) else {}
        except Exception:
            return {}
    return {}


def _tool_call_to_message_dict(tc: Any) -> dict:
    fn = getattr(tc, "function", None)
    name = getattr(fn, "name", None) or ""
    raw_args = getattr(fn, "arguments", None) if fn is not None else None
    if isinstance(raw_args, dict):
        args_str = json.dumps(raw_args, ensure_ascii=False)
    elif isinstance(raw_args, str):
        args_str = raw_args
    else:
        args_str = "{}"
    return {
        "id": getattr(tc, "id", "") or "",
        "type": getattr(tc, "type", None) or "function",
        "function": {"name": name, "arguments": args_str},
    }


def _assistant_message_to_dict(message: Any) -> dict:
    role = getattr(message, "role", None) or "assistant"
    content = getattr(message, "content", None)
    tool_calls = getattr(message, "tool_calls", None)
    out: Dict[str, Any] = {
        "role": role,
        "content": content if content is not None else None,
    }
    if tool_calls:
        out["tool_calls"] = [_tool_call_to_message_dict(tc) for tc in tool_calls]
    return out


def _execute_memory_steward_tool(
    name: str,
    args: dict,
    r: Any,
    uid: str,
    aid: str,
    today_iso: str,
    conv_id: str,
    request_id: str,
    request_start_time: float,
    get_time_offset: Callable[[float], str],
    applied: Set[str],
    phase: str,
) -> str:
    if name == "memory_steward_done":
        return json.dumps({"ok": True, "message": "已结束"}, ensure_ascii=False)

    # 加密 agent + K_agent 不在 contextvar 时，对该 agent 的任何 memory tool
    # 读写都必须拒绝：read 会返回空（因 _load_agent_record 跳过解密，rec 里
    # 只剩 _ciphertext 字段），LLM 看到空字符串会用 old_string="" 走"首次写入"
    # 把真实加密 memory 顶掉（已在 2026-05-21 把 steven 的 28KB long memory 干掉过一次）。
    # 这里在 tool 入口就拒，配合 chat_v2 入口已有的 k_agent_wire 强制要求形成纵深防御。
    # 参 [[feedback-encryption-field-read-audit]]。
    def _refuse_if_encrypted_no_kagent() -> Optional[str]:
        try:
            from agentf_system.storage import _load_agent_record  # noqa: PLC0415
            from conversation_system.crypto_context import get_active_kagent  # noqa: PLC0415
            _rec = _load_agent_record(r, uid, aid)
            if _rec and bool(_rec.get("encrypted")) and get_active_kagent() is None:
                return json.dumps(
                    {
                        "ok": False,
                        "error": (
                            f"encrypted agent {aid!r} 的 memory 读写拒绝：本请求 K_agent 不在 "
                            "contextvar（client 没传 k_agent_wire 或派生失败），强写会用首次写入"
                            "模式顶掉真实加密 memory。请确认 chat_v2 body 带 k_agent_wire 后重试。"
                        ),
                    },
                    ensure_ascii=False,
                )
        except Exception:
            pass
        return None

    if name == "memory_read_file":
        if phase == "conversation":
            return json.dumps(
                {
                    "ok": False,
                    "error": "本步（对话印象）不允许读取文件类记忆，请用 update_conversation_impression 或 memory_steward_done",
                },
                ensure_ascii=False,
            )
        tgt = (args.get("target") or "").strip().lower()
        allowed = _PHASE_ALLOWED_TARGETS.get(phase, set())
        if tgt not in allowed:
            return json.dumps(
                {
                    "ok": False,
                    "error": f"本步仅允许 target∈{sorted(allowed)}，当前为 {tgt!r}",
                },
                ensure_ascii=False,
            )
        refusal = _refuse_if_encrypted_no_kagent()
        if refusal is not None:
            return refusal
        path, max_c, _ = _resolve_memory_path(aid, today_iso, tgt)
        if not path:
            return json.dumps({"ok": False, "error": "未知 target"}, ensure_ascii=False)
        raw = get_agentf_text(r, uid, path)
        text = (raw or "").replace("\r\n", "\n").replace("\r", "\n")
        # 不在此截断：否则模型看不到全文，old_string 无法与磁盘一致（写入侧已有 max 字符上限）
        # 回传用量/上限：让 steward 在读盘时即感知本层是否逼近上限，决定该追加还是先压缩。
        return json.dumps(
            {
                "ok": True,
                "target": tgt,
                "content": text,
                "used_chars": len(text),
                "max_chars": max_c,
                "remaining_chars": max(0, max_c - len(text)),
            },
            ensure_ascii=False,
        )

    if name == "memory_apply_edit":
        if phase == "conversation":
            return json.dumps(
                {
                    "ok": False,
                    "error": "本步（对话印象）不允许 memory_apply_edit",
                },
                ensure_ascii=False,
            )
        tgt = (args.get("target") or "").strip().lower()
        allowed = _PHASE_ALLOWED_TARGETS.get(phase, set())
        if tgt not in allowed:
            return json.dumps(
                {
                    "ok": False,
                    "error": f"本步仅允许 target∈{sorted(allowed)}，当前为 {tgt!r}",
                },
                ensure_ascii=False,
            )
        refusal = _refuse_if_encrypted_no_kagent()
        if refusal is not None:
            return refusal
        path, max_c, label = _resolve_memory_path(aid, today_iso, tgt)
        if not path:
            return json.dumps({"ok": False, "error": "未知 target"}, ensure_ascii=False)
        old_string = args.get("old_string")
        new_string = args.get("new_string")
        if not isinstance(old_string, str):
            old_string = "" if old_string is None else str(old_string)
        if not isinstance(new_string, str):
            new_string = "" if new_string is None else str(new_string)

        current = (get_agentf_text(r, uid, path) or "").replace("\r\n", "\n").replace("\r", "\n")
        new_full, err = _apply_exact_replace(current, old_string, new_string)
        if err:
            return json.dumps({"ok": False, "error": err}, ensure_ascii=False)
        assert new_full is not None
        # 容量回压（核心修复）：旧实现 body = _truncate(new_full, max_c) 会在超限时静默砍掉
        # 尾部内容、却仍回 {"ok": true, "已写入"}，于是 long/day 撑到上限后新写入被悄悄丢弃、
        # steward 永远学不会该压缩。改为超限直接拒绝并回当前用量/上限，引导先删旧/合并再写。
        # 注意：纯收缩或等长编辑（new_full <= max_c）不受影响，只挡"净增长导致溢出"的写入。
        if len(new_full) > max_c:
            return json.dumps(
                {
                    "ok": False,
                    "error": (
                        f"写入被拒：本层（{label}）上限 {max_c} 字符，当前已用 {len(current)}，"
                        f"本次写入后将达 {len(new_full)}（超出 {len(new_full) - max_c}）。"
                        "本层不再自动截断，超限内容不会被保存。请先在本层删除已过时/重复条目、"
                        "合并同类项腾出空间，再重试本次写入；不要靠无限追加堆到撑满。"
                    ),
                    "used_chars": len(current),
                    "max_chars": max_c,
                },
                ensure_ascii=False,
            )
        body = new_full
        try:
            set_agentf_text(r, uid, path, body)
            applied.add(label)
            return json.dumps(
                {
                    "ok": True,
                    "target": tgt,
                    "message": "已写入",
                    "used_chars": len(body),
                    "max_chars": max_c,
                    "remaining_chars": max(0, max_c - len(body)),
                },
                ensure_ascii=False,
            )
        except Exception as e:
            logger.warning(
                "[%s] %s 记忆 steward 写入失败 (%s): %s",
                request_id,
                get_time_offset(request_start_time),
                path,
                e,
                exc_info=False,
            )
            return json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False)

    if name == "update_conversation_impression":
        if phase != "conversation":
            return json.dumps(
                {
                    "ok": False,
                    "error": "update_conversation_impression 仅在第 1 步（对话印象）可用",
                },
                ensure_ascii=False,
            )
        cid = (conv_id or "").strip()
        if not cid:
            return json.dumps(
                {"ok": False, "error": "当前无会话 id，不能写入对话级印象"},
                ensure_ascii=False,
            )
        cbody = args.get("conversation_impression_markdown")
        if not isinstance(cbody, str):
            cbody = ""
        cbody = _truncate(cbody, AGENTF_CONV_IMPRESSION_SEGMENT_MAX_CHARS).strip()
        if not cbody:
            return json.dumps({"ok": False, "error": "摘要为空"}, ensure_ascii=False)
        try:
            if apply_conversation_impression_segment(
                r,
                uid,
                cid,
                cbody,
                calendar_day=today_iso,
            ):
                applied.add("conversation_impression")
                return json.dumps({"ok": True, "message": "对话印象已更新"}, ensure_ascii=False)
            return json.dumps(
                {
                    "ok": False,
                    "error": "未能写入（会话 Redis 记录不存在、日历日无效或内容为空）",
                },
                ensure_ascii=False,
            )
        except Exception as e:
            logger.warning(
                "[%s] %s 记忆 steward 写入对话印象失败: %s",
                request_id,
                get_time_offset(request_start_time),
                e,
                exc_info=False,
            )
            return json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False)

    return json.dumps({"ok": False, "error": f"未知工具: {name}"}, ensure_ascii=False)


def run_memory_steward_after_turn_sync(
    r: Any,
    user_id: str,
    agent_id: str,
    messages: List[dict],
    main_model_id: str,
    request_id: str,
    request_start_time: float,
    get_time_offset: Callable[[float], str],
    today_iso: str,
    conversation_id: str = "",
    requested_phases: Optional[List[str]] = None,
) -> Tuple[Optional[dict], List[str]]:
    """
    同步调用记忆管理员。返回 (usage_dict|None, applied_labels)。
    失败或跳过时 usage 可能为 None；applied_labels 为实际写入过的逻辑名列表。
    """
    if not _memory_steward_enabled():
        return None, []

    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    if not r or not uid or not aid or not messages:
        return None, []

    _full_long = get_agentf_text(r, uid, f"{aid}/MEMORY.md") or ""
    preview_long = _truncate(_full_long, 6000)
    _full_recent = get_agentf_text(r, uid, f"{aid}/MEMORY_RECENT.md") or ""
    preview_recent = _truncate(_full_recent, 4000)
    preview_soul = _truncate(
        get_agentf_text(r, uid, f"{aid}/SOUL.md"),
        2500,
    )
    day_path = f"{aid}/memory/{today_iso}.md"
    _full_today = get_agentf_text(r, uid, day_path) or ""
    preview_today = _truncate(_full_today, 2000)
    # 各文件层的真实用量 / 上限，注入 phase user 消息，让 steward 在写入前就感知容量压力
    # （读盘 / 写入 tool 结果里也回传，形成纵深；治理 long/day 撑满后静默砍尾的根因）。
    _phase_used = {
        "day": len(_full_today),
        "recent": len(_full_recent),
        "long": len(_full_long),
    }
    _phase_cap = {
        "day": AGENTF_MEMORY_DAY_MAX_CHARS,
        "recent": AGENTF_MEMORY_RECENT_MAX_CHARS,
        "long": AGENTF_MEMORY_MAX_CHARS,
    }

    dialog_text = _format_dialog_for_steward(messages, max_messages=14, max_content_chars=900)

    conv_id = (conversation_id or "").strip()
    conv_note = (
        f"当前会话 id：{conv_id or '（未知）'}\n"
        + (
            "第 1 步中，若有会话 id，可将值得记住的内容用 update_conversation_impression 写入（本会话当前时段简练摘要；短时态状态信息尽量不记）。\n"
            if conv_id
            else "当前无会话 id：第 1 步无法写入对话印象，直接 memory_steward_done 即可。\n"
        )
    )

    logical_model = (main_model_id or "").strip()
    if not logical_model:
        logger.warning(
            "[%s] %s 记忆 steward 跳过：主模型 id 为空",
            request_id,
            get_time_offset(request_start_time),
        )
        return None, []

    applied_set: Set[str] = set()
    usage_acc: Optional[Dict[str, int]] = None
    max_turns = _memory_steward_max_turns()
    log_f = _open_memstew_log_file(uid, conv_id or "unknown")

    try:
        _memstew_log_line(
            log_f,
            f"{datetime.now().isoformat()} === memory_steward start (phased) "
            f"request_id={request_id} model={logical_model} agent_id={aid} "
            f"conversation_id={conv_id or '(empty)'} today={today_iso} max_turns_per_phase={max_turns}",
        )
        ensure_agent_soul_file_exists(r, uid, aid)
        _lm_model, _lm_kw = get_litellm_model_and_kwargs(logical_model)
        msg_list: List[dict] = [
            {"role": "system", "content": _memory_steward_system_prompt()},
            {"role": "user", "content": _user_preview_memstew()},
            {"role": "assistant", "content": _synthetic_ack_preview()},
        ]

        allowed_phases = set(_MEMORY_STEWARD_PHASE_ORDER)
        if requested_phases is None:
            phases_to_run: Tuple[str, ...] = _MEMORY_STEWARD_PHASE_ORDER
        else:
            cleaned = []
            for p in requested_phases:
                ps = (p or "").strip().lower()
                if ps in allowed_phases and ps not in cleaned:
                    cleaned.append(ps)
            phases_to_run = tuple(cleaned)

        for phase in phases_to_run:
            preview_last_seven = ""
            if phase == "recent":
                preview_last_seven = _truncate(
                    get_agent_daily_memory_snapshot_text(r, uid, aid),
                    12000,
                )
            phase_user = _phase_user_message(
                phase,
                conv_note,
                today_iso,
                dialog_text,
                preview_today,
                preview_recent,
                preview_long,
                preview_soul,
                preview_last_seven_days=preview_last_seven,
            )
            if phase in _phase_cap:
                _cap = _phase_cap[phase]
                _used = _phase_used.get(phase, 0)
                phase_user += (
                    f"\n\n【本层容量（务必遵守）】上限 {_cap} 字符，当前已用约 {_used}，"
                    f"剩余约 {max(0, _cap - _used)}。本层**不再自动截断**：写入后总长超过上限会被直接拒绝。"
                    "若已接近或超过上限，必须**先删除已过时/重复条目、合并同类项**腾出空间，"
                    "再写新内容；宁可让本层稳定收敛，也不要靠无限追加堆到撑满。"
                )
            msg_list.append({"role": "user", "content": phase_user})
            tools = _tools_for_phase(phase)
            phase_label = _phase_log_label(phase)
            _memstew_log_line(log_f, f"=== phase {phase} ({phase_label})")

            saw_done_this_phase = False
            nudged_no_tools = False
            for turn_i in range(max_turns):
                _memstew_log_line(log_f, f"--- turn {turn_i + 1}/{max_turns} [{phase}]")
                _msgs_for_api = maybe_apply_dashscope_context_cache(msg_list, logical_model)
                # 后台 steward agent loop：按模型 scoped 设/还原 proxy env（同模型贯穿全循环）
                with llm_proxy_env_for_model(logical_model):
                    response = litellm.completion(
                        model=_lm_model,
                        messages=_msgs_for_api,
                        tools=tools,
                        tool_choice="auto",
                        temperature=0,
                        **_lm_kw,
                    )
                step_u = parse_usage_from_chunk_or_response(response)
                usage_acc = _merge_usage(usage_acc, step_u)
                if step_u:
                    _memstew_log_line(log_f, f"usage_step: {step_u}")

                if not hasattr(response, "choices") or not response.choices:
                    _memstew_log_line(log_f, "(no choices in response, stop phase)")
                    break
                message = response.choices[0].message
                tool_calls = getattr(message, "tool_calls", None)
                ac = getattr(message, "content", None)
                if ac:
                    _memstew_log_line(
                        log_f,
                        "assistant_text: " + _truncate(str(ac), 1500),
                    )

                if not tool_calls:
                    if not nudged_no_tools:
                        nudged_no_tools = True
                        _memstew_log_line(
                            log_f,
                            "(no tool_calls — nudge: require memory_steward_done or read/edit)",
                        )
                        msg_list.append(
                            {
                                "role": "user",
                                "content": (
                                    "【系统提示】本步尚未调用任何工具。"
                                    "若无须写入本层记忆，请调用 memory_steward_done 结束本步；"
                                    "若要改文件须先 memory_read_file 再 memory_apply_edit。"
                                    "不要仅回复纯文字。"
                                ),
                            },
                        )
                        continue
                    _memstew_log_line(log_f, "(no tool_calls after nudge, end phase)")
                    break

                msg_list.append(_assistant_message_to_dict(message))

                saw_done = False
                for tc in tool_calls:
                    fn = getattr(tc, "function", None)
                    fn_name = getattr(fn, "name", None) or ""
                    args = _parse_tool_arguments(getattr(fn, "arguments", None) if fn else None)
                    tid = getattr(tc, "id", None) or ""
                    _memstew_log_line(
                        log_f,
                        f"tool_call {fn_name} id={tid} args={_format_tool_args_for_log(fn_name, args)}",
                    )
                    result = _execute_memory_steward_tool(
                        fn_name,
                        args,
                        r,
                        uid,
                        aid,
                        today_iso,
                        conv_id,
                        request_id,
                        request_start_time,
                        get_time_offset,
                        applied_set,
                        phase,
                    )
                    _memstew_log_line(
                        log_f,
                        f"tool_result {fn_name}: {_format_tool_result_for_log(result)}",
                    )
                    msg_list.append(
                        {
                            "role": "tool",
                            "tool_call_id": tid,
                            "content": result,
                        }
                    )
                    if fn_name == "memory_steward_done":
                        saw_done = True

                if saw_done:
                    saw_done_this_phase = True
                    _memstew_log_line(log_f, "(memory_steward_done, next phase)")
                    break

            if not saw_done_this_phase:
                _memstew_log_line(
                    log_f,
                    f"WARNING phase {phase} ended without memory_steward_done",
                )

            msg_list.append(
                {
                    "role": "assistant",
                    "content": _synthetic_phase_closed(phase_label),
                }
            )

        applied = sorted(applied_set)
        _memstew_log_line(
            log_f,
            f"=== memory_steward end request_id={request_id} "
            f"applied={applied} usage_total={usage_acc}",
        )
        if applied:
            logger.info(
                "[%s] %s 记忆 steward 已写入: %s",
                request_id,
                get_time_offset(request_start_time),
                ", ".join(applied),
            )
        return usage_acc, applied
    except Exception as e:
        _memstew_log_line(
            log_f,
            f"EXCEPTION request_id={request_id}: {e}\n{traceback.format_exc()}",
        )
        logger.warning(
            "[%s] %s 记忆 steward 调用失败: %s",
            request_id,
            get_time_offset(request_start_time),
            e,
            exc_info=False,
        )
        return None, []
    finally:
        if log_f:
            try:
                log_f.close()
            except Exception:
                pass


__all__ = [
    "MEMORY_STEWARD_TOOLS",
    "append_memstew_log",
    "memstew_log_file_path",
    "resolve_memory_steward_requested_phases_sync",
    "run_memory_steward_after_turn_sync",
    "select_memory_steward_phases_legacy_regex",
]
