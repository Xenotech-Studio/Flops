"""技能转全局 —— 「把这台机器上的一份技能，变成到处都能用的一份」。

本地技能装在某台执行端的 workspace 里，只有那台机在线时才用得上。转全局是把它的正文
搬进用户的云端存储，此后任何设备都能激活。

只有**纯提示词技能**能转
------------------------

本地技能可以调本机脚本、读本机文件、依赖本机装的工具。这类技能搬到云端会变成一个
到处都跑不通的空壳 —— 而且失败得很晚（用户在另一台机上激活了、用起来了，才发现它
要的东西不在）。所以转移前先判定它是不是纯提示词，不是就拒绝，并告诉用户仍可在本机
用 ``invoke_skill_on_executor``。

判定由 LLM 做（正文是自然语言，没法用规则可靠地判）。**这意味着每次转移都有一次
付费调用**，所以本模块把闸门顺序定死：免费且确定的检查排在前面，花钱的排最后。
"""
from __future__ import annotations

from typing import Any, Dict, cast


def reserved_name_refusal(slug: str) -> Dict[str, Any]:
    """撞上平台内置技能名 —— 云端不许覆盖。

    这个检查**必须排在最前面**：它免费、本地、结论确定。排在读取执行端之后，等于为
    一个注定被拒的名字白跑一趟网络；排在纯度评估之后，等于为它白花一次 LLM 调用。
    """
    return {
        "success": False,
        "error": (
            f"Cannot install global skill with native skill name '{slug}'. "
            "Native skills are reserved by the platform."
        ),
        "error_code": "native_slug_conflict",
        "slug": slug,
    }


def unreadable_source_refusal(read_result: Any) -> Dict[str, Any]:
    """读不到执行端上的 SKILL.md。

    最常见的原因不是「读失败」而是「这个技能根本没装在这台机上」—— 所以提示词直接
    问出来，比一句 read failed 有用。原始结果附上，便于排查。
    """
    return {
        "success": False,
        "error": "Failed to read SKILL.md from executor. Is the skill installed?",
        "executor_result": read_result if isinstance(read_result, dict) else {},
    }


def empty_source_refusal() -> Dict[str, Any]:
    return {"success": False, "error": "SKILL.md on executor is empty or unreadable"}


def impure_skill_refusal(purity: Dict[str, Any]) -> Dict[str, Any]:
    """技能依赖本机的东西，不能转全局。

    把判定依据（信心、理由、检测到的本地依赖）原样带出来：用户多半不认同这个结论，
    得让他看见是哪几行让它被判为「不纯」。同时明确指出**本机仍然可用** —— 否则这个
    拒绝读起来像技能坏了。
    """
    return {
        "success": False,
        "error": "This skill cannot be transferred to global: it requires local tools or scripts.",
        "error_code": "not_pure_prompt",
        "is_pure_prompt": False,
        "purity_confidence": purity.get("confidence"),
        "purity_reasoning": purity.get("reasoning"),
        "detected_local_dependencies": purity.get("detected_local_dependencies", []),
        "hint": (
            "Only pure-prompt skills (no local executables/files required) can be installed "
            "globally. Use invoke_skill_on_executor to use this skill locally."
        ),
    }


def storage_unavailable_refusal() -> Dict[str, Any]:
    return {"success": False, "error": "Redis unavailable for global skill storage"}


def write_failed_refusal(write_result: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "success": False,
        "error": f"Failed to save global skill: {write_result.get('error')}",
    }


def transfer_success_payload(
    *, slug: str, purity: Dict[str, Any], write_result: Dict[str, Any]
) -> Dict[str, Any]:
    """转移成功。带上「接下来怎么用」——这是用户此刻唯一关心的事。"""
    return {
        "ok": True,
        "success": True,
        "skill_slug": slug,
        "is_pure_prompt": True,
        "purity_confidence": purity.get("confidence"),
        "purity_reasoning": purity.get("reasoning"),
        "installed_at": write_result.get("installed_at"),
        "message": (
            f"技能「{slug}」已成功转移为全局安装。"
            f'现在可以用 invoke_skill(skill_slug="{slug}") 在任何设备上激活它。'
        ),
    }


def source_body(read_result: Any) -> str:
    """从执行端读回的结果里取 SKILL.md 正文；取不到返回空串。"""
    if not isinstance(read_result, dict):
        return ""
    read_result = cast(Dict[str, Any], read_result)
    return str(read_result.get("body") or "").strip()


def read_succeeded(read_result: Any) -> bool:
    """执行端的读取是否成功 —— 要求**明确的** ok=True，不认默认值。

    与工具结果的宽松判定相反：那边认不出按成功处理（怕协议升级误伤），这边认不出
    按失败处理。因为下一步是拿这份正文写进用户的云端存储 —— 写进去一份空的/错的，
    用户在别的设备上激活时才会发现，且原始内容已经不在手边了。
    """
    if not isinstance(read_result, dict):
        return False
    return cast(Dict[str, Any], read_result).get("ok") is True


def global_skill_record(
    *, body: str, purity: Dict[str, Any], device_id: str
) -> Dict[str, Any]:
    """写入云端的字段。评估结论一并存档 —— 将来判定口径变了，能查出哪些是老标准放行的。"""
    return {
        "skill_md_body": body,
        "is_pure_prompt": True,
        "purity_reasoning": str(purity.get("reasoning") or ""),
        "purity_confidence": str(purity.get("confidence") or "high"),
        "detected_local_dependencies": purity.get("detected_local_dependencies", []),
        "source": {"source": "transfer", "device_id": device_id},
        "description": "",
    }


__all__ = [
    "reserved_name_refusal",
    "unreadable_source_refusal",
    "empty_source_refusal",
    "impure_skill_refusal",
    "storage_unavailable_refusal",
    "write_failed_refusal",
    "transfer_success_payload",
    "source_body",
    "read_succeeded",
    "global_skill_record",
]
