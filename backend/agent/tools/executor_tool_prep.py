"""执行端工具的入参与出参整形 —— 「对外一个工具名，对内下发另一个」。

agent 看到的工具（``invoke_skill_on_executor``、``subagent_start``）与执行端真正跑的
工具（``_flops_invoke_skill_prepare``、``run_claude_agent``）不是同一个。中间这层翻译
是有意的：对外的名字按**意图**取，对内的名字按**实现**取，于是执行端换实现不必让
模型重新学一遍工具表。

代价是每个分支都要自己把「意图参数」翻成「实现参数」。这些翻译此前与网络下发、
会话落库、记忆记账缠在一个 380 行的分支链里，本模块把其中**不需要 IO 的部分**拎出来
单独测。

拒绝也是产物
------------

翻译失败（技能名缺失、agent_type 不认识、该执行端还没实现这个工具）产出的是一个
**结构化拒绝**，不是异常。因为它的读者是模型：告诉它「支持的类型有哪些」，它下一轮
就能自己改对；抛异常则只会得到一句 tool failed，然后原样重试。
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, cast


# ── invoke_skill ─────────────────────────────────────────────────────────────

def invoke_skill_inner_args(args: Dict[str, Any], slug: str) -> Dict[str, Any]:
    """``invoke_skill_on_executor`` → ``_flops_invoke_skill_prepare`` 的入参。

    只带 slug 与可选的安装路径 —— agent 传的其余字段（``args`` 等）是给技能正文用的，
    不该混进准备阶段的参数里。
    """
    inner: Dict[str, Any] = {"skill_slug": slug}
    rel = args.get("skills_relative_path") if isinstance(args, dict) else None  # pyright: ignore[reportUnnecessaryIsInstance] —— args 来自 LLM 工具调用参数，运行时类型不受静态声明保证（调用方也会传 None）
    if rel is not None and str(rel).strip():
        inner["skills_relative_path"] = str(rel).strip()
    return inner


def filter_overlay_packages(raw: Any, is_valid: Callable[[str], bool]) -> List[str]:
    """技能声明要打开的工具包，逐个过白名单。

    这个列表来自执行端上的 SKILL.md —— 也就是**用户装的第三方内容**。不校验就等于让
    一份 markdown 决定 agent 能用哪些工具。非白名单项静默丢弃：技能少开一个包只是
    功能不全，放进一个不存在/不该开的包则会污染整个会话的工具表。
    """
    if not isinstance(raw, list):
        return []
    raw_list = cast(List[Any], raw)
    return [p for p in raw_list if isinstance(p, str) and is_valid(p)]


def invoke_skill_success_payload(
    *, slug: str, packages: List[str], prepare_result: Dict[str, Any], hint: str
) -> Dict[str, Any]:
    """技能注入成功后回给 agent 的结果。

    ``ok`` 与 ``success`` 都给：执行端一路用 ``ok``，工具层统一看 ``success``，
    两边此处交汇。少给一个，下游就会把成功当失败（或反之）。
    """
    return {
        "ok": True,
        "success": True,
        "skill_slug": slug,
        "opened_tool_packages": packages,
        "skill_md_relative": prepare_result.get("skill_md_relative"),
        "body_char_count": prepare_result.get("body_char_count"),
        "message": hint,
    }


def missing_slug_refusal() -> Dict[str, Any]:
    return {"success": False, "error": "Invalid or missing skill_slug"}


# ── subagent ─────────────────────────────────────────────────────────────────

def subagent_untranslatable_refusal(
    *, function_name: str, agent_type: Any, supported_types: List[str]
) -> Dict[str, Any]:
    """翻译不出执行端工具时的拒绝。

    分两种，因为模型该做的事不同：

    - ``subagent_get_session`` / ``subagent_stop`` —— **这个动作本身还没落地**，
      换个 agent_type 也没用，要告诉它升级 core；
    - 其余 —— 是 ``agent_type`` 不认识，附上支持列表，它下一轮就能自己改对。

    合成一句「不支持」的话，模型会拿另一个同样不支持的 agent_type 再试一遍。
    """
    if function_name in ("subagent_get_session", "subagent_stop"):
        return {
            "success": False,
            "error": f"{function_name} 尚未在该执行端落地（需升级到支持的 core beta 后可用）。",
            "agent_type": agent_type,
        }
    return {
        "success": False,
        "error": (
            f"未知或不支持的 subagent agent_type: {agent_type!r}。"
            f"当前支持: {sorted(supported_types)}。"
        ),
        "agent_type": agent_type,
        "supported_agent_types": sorted(supported_types),
    }


def subagent_session_live_task(
    *, session_rec: Any, running_task_ids: List[str]
) -> Optional[str]:
    """CLI 型会话（claude/cursor/codex）此刻是否还有一个**确证在跑**的异步 task；有则返回其 task_id。

    两个证据都要：注册表说 status=running（派发时写）**且**那个 task_id 仍在 spawner 对话的
    运行集里（task_started 加、task_finished / 掉线对账 / 重连快照差集减）。只看注册表会被
    「task_finished 丢了」的陈旧 running 卡死；只看运行集则认不出是哪个会话。判「忙」方向
    保守：拿不齐证据一律当空闲，宁可放行也不把正常续接挡在门外。
    """
    if not isinstance(session_rec, dict):
        return None
    rec = cast(Dict[str, Any], session_rec)
    if str(rec.get("status") or "").strip() != "running":
        return None
    tid = str(rec.get("task_id") or "").strip()
    if not tid or tid not in set(running_task_ids or []):
        return None
    return tid


def subagent_session_busy_refusal(
    *, session_id: str, agent_type: Any, task_id: str, spawner_conversation_id: str
) -> Dict[str, Any]:
    """同一 CLI 会话上一轮还没跑完就又来 continue → 拒绝，不再并发开第二个进程。

    并发续接从来不是模型想要的：codex 会直接撞「thread already has an active writer」，
    claude 则两个进程同写一份 session 文件——重复干活、互相踩。典型来路是模型把「执行端
    离线」「等结果」误读成失败又派一次（2026-09-14 事故）。拒绝里给足下一步：等 subagent_done、
    先 subagent_get_session 看进度、或确认它真的死了再 force=true 顶替。
    """
    return {
        "success": False,
        "error_code": "subagent_session_busy",
        "error": (
            f"会话 {session_id} 上一轮（task_id={task_id}）仍在执行端运行中，本次 continue 未派发——"
            "同一会话不能并发跑两个进程（codex 会报 active writer 冲突、claude 会重复干活）。"
            "请等它的完成通知（subagent_done），或先 subagent_get_session 看进度；"
            "只有确认它确实卡死/已不在跑（例如 subagent_get_session 返回 running=false）"
            "时，才带 force=true 重新 continue 顶替它。"
        ),
        "agent_type": agent_type,
        "session_id": session_id,
        "running_task_id": task_id,
        "spawner_conversation_id": spawner_conversation_id,
        "hint": "等 subagent_done / 先 subagent_get_session 看进度；确认已停才 force=true。",
    }


def is_failed_result(result: Any) -> bool:
    """执行端返回是否算失败 —— 判据是「明说了 success=False 且给了原因」。

    宽松是有意的：结果结构由执行端版本决定，认不出的形态按成功处理，否则一次协议
    升级就会把所有正常结果判成失败。真正的失败执行端一定会明说。
    """
    if not isinstance(result, dict):
        return False
    result_dict = cast(Dict[str, Any], result)
    return result_dict.get("success") is False and bool(result_dict.get("error"))


__all__ = [
    "invoke_skill_inner_args",
    "filter_overlay_packages",
    "invoke_skill_success_payload",
    "missing_slug_refusal",
    "subagent_untranslatable_refusal",
    "subagent_session_live_task",
    "subagent_session_busy_refusal",
    "is_failed_result",
]
