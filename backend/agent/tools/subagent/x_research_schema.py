"""Additive public schema for the dedicated cloud X researcher."""
from __future__ import annotations

from typing import Any

BRIEFING = """grok=Grok X 信息研究专项执行者，直接使用用户已启用的 xAI BYOK 和服务端 x_search。
适用于 X 原帖、当事人发言、事件时间线、争议与反证研究；不是普通网页搜索或主聊天模型替代。
先提供问题、时间范围、账号及待核实主张；同一研究优先 continue，按实际引用区分事实、推论和缺口。
只支持 track=notify/none（每次必填），不接受 agent_id/image_urls/force。
grok/flops 是云端 Agent，无需 executor/device_id/cwd；这些字段只适用于 CLI 执行端类型，云端填了也忽略，省略即可。
围绕委托目标研究到问题充分回答后自然停止；Flops 不额外限制研究轮数、输出长度或总时长。图片/视频理解默认关闭。
费用记入用户 xAI API 团队，仍受供应商模型与服务限制。未启用时返回设置路径。
续接省略 search_options 继承原范围，显式改变会记录；账号与 UTC 日期过滤不保证限制线程背景。
message_id 支持幂等，同 ID 必须保持相同正文和选项；busy/unknown 时先 get_session，禁止换 ID 盲重投。
停止本地研究不能保证上游停止收费。未实际检索的内容不得称为最新 X 搜索结果。"""

SEARCH_OPTIONS: dict[str, Any] = {
    "type": "object", "additionalProperties": False,
    "description": "仅 grok。UTC 日期范围 [from_date,to_date)，账号过滤不适用于所有线程背景。",
    "properties": {
        "allowed_x_handles": {"type": "array", "maxItems": 20, "items": {"type": "string", "pattern": "^[A-Za-z0-9_]{1,15}$"}, "description": "只搜索这些账号（不含 @）；与 excluded_x_handles 互斥。"},
        "excluded_x_handles": {"type": "array", "maxItems": 20, "items": {"type": "string", "pattern": "^[A-Za-z0-9_]{1,15}$"}, "description": "排除这些账号（不含 @）；与 allowed_x_handles 互斥。"},
        "from_date": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$", "description": "UTC 起始日，包含。"},
        "to_date": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$", "description": "UTC 结束日，不包含。"},
        "enable_image_understanding": {"type": "boolean", "default": False},
        "enable_video_understanding": {"type": "boolean", "default": False},
    },
}


_TOOL_GROK_CONTRACT_START_CONTINUE = (
    "grok（Grok X 信息研究）：使用本人已启用的 xAI BYOK 与服务端 x_search；仅支持 track=notify/none，"
    "不接受 agent_id/image_urls/force；无需 device_id/cwd；message_id 幂等（同 ID 不可改正文/选项，busy/unknown 先 get_session）。"
    "未实际检索不得称为最新 X 结果；完整研究规程见已开 /tools/subagent 包说明。"
)
_TOOL_GROK_CONTRACT_GET = (
    "grok（Grok X 信息研究）：读取 X 研究结果，省略 mode/msg_id/run_id，按需传 limit；无需 device_id/cwd。"
)
_TOOL_GROK_CONTRACT_LIST = (
    "grok（Grok X 信息研究）：云端专项（本人 xAI BYOK），无需 device_id/cwd。"
)


def extend_schemas(tools: list[dict[str, Any]]) -> None:
    for tool in tools:
        function: dict[str, Any] = tool.get("function") or {}
        name = str(function.get("name") or "")
        if not name.startswith("subagent_"):
            continue
        properties = function["parameters"]["properties"]
        enum = properties["agent_type"]["enum"]
        if "grok" not in enum:
            enum.append("grok")
        properties["agent_type"]["description"] = str(properties["agent_type"].get("description") or "") + " grok=Grok X 信息研究专项，使用本人已启用的 xAI BYOK。"
        for field in ("device_id", "cwd"):
            if field in properties:
                properties[field]["description"] += " 仅 CLI 执行端类型使用；grok/flops 云端类型可省略，填了也忽略。"
        if name in ("subagent_start", "subagent_continue"):
            function["description"] += "\n\n" + _TOOL_GROK_CONTRACT_START_CONTINUE
        elif name == "subagent_get_session":
            function["description"] += "\n\n" + _TOOL_GROK_CONTRACT_GET
        else:
            function["description"] += "\n\n" + _TOOL_GROK_CONTRACT_LIST
        if name in ("subagent_start", "subagent_continue"):
            properties["model"]["description"] += " Grok 仅接受 subagent_list_models(agent_type=grok) 返回的本人专项模型 id，通常省略使用绑定模型。"
            properties["search_options"] = SEARCH_OPTIONS
            properties["message_id"]["description"] += " Grok 同样适用；不会因重试重复发送已接受的研究。"
            for field in ("timeout_seconds", "stream_idle_timeout_seconds"):
                properties[field]["description"] += " 仅适用于执行端 agent；Grok 不使用此参数，不设研究计时上限。"
    tools.append({"type": "function", "function": {
        "name": "subagent_stop", "description": "停止 Grok X 研究的本地执行。不能保证上游停止或停止计费；返回实际已知费用状态。",
        "parameters": {"type": "object", "additionalProperties": False,
                       "properties": {"agent_type": {"type": "string", "enum": ["grok"]},
                                      "session_id": {"type": "string"}}, "required": ["agent_type", "session_id"]}}})
