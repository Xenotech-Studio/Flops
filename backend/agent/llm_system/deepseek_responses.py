"""DeepSeek 官方 API 的 **Responses 后端配置**（通用 Responses 后端的第二个实例）。

端点与能力均为 2026-11-12 用生产 key 实测（``https://api-docs.deepseek.com/guides/
responses_api/`` + 直打 httpx）：

- ``POST https://api.deepseek.com/v1/responses``，plain Bearer 鉴权（``/responses``
  不带 ``/v1`` 也通，统一用带 ``/v1`` 的规范路径）；
- 必填：``model`` + ``input``/``instructions`` 至少一个；
- 吃：``temperature`` / ``top_p`` / ``max_output_tokens`` / ``tools``（function）/
  ``tool_choice`` / ``stream`` / ``reasoning.effort``；
- **静默忽略**：``store``（回显恒 false，天然满足"不留痕"）、``parallel_tool_calls``、
  ``metadata``、``stream_options``、``previous_response_id``，以及任何未知键（实测传
  ``foo:1`` / Chat 的 ``max_tokens`` 都是 200）—— 与 OpenAI "未知参数直接 400" 相反，
  但本层照旧只发白名单参数，不赌上游的宽容；
- 思考：发 ``response.reasoning_text.delta`` 明文增量（OpenAI 只给 summary/encrypted），
  故 ``emit_reasoning=True``；``reasoning.effort="none"`` 实测能真正关掉思考
  （reasoning_tokens=0、无 reasoning 条目），这是 Chat 口 ``thinking.type=disabled``
  在 Responses 口的对应物 —— 见 :func:`_payload_adapter`。

**未核实**：``web_search`` 内建工具（仅 v4-pro，本系统不下发）、``custom`` 工具
（文档称仅限 ``apply_patch``）、``text.format`` 结构化输出。
"""
from __future__ import annotations

import os
from typing import Any, Dict, cast

from agent.llm_system import responses_backend as _core
from agent.llm_system.model_identity import market_id_of
from agent.llm_system.responses_backend import ResponsesBackendConfig

#: 本后端的 sentinel 值（写进 completion kwargs 的 ``flops_backend``）。
DEEPSEEK_BACKEND = "deepseek"

#: DeepSeek 直连的 market id 前缀（``deepseek/<slug>``）。
DEEPSEEK_MARKET_PREFIX = "deepseek/"

DEEPSEEK_API_BASE = "https://api.deepseek.com"


def responses_api_enabled() -> bool:
    """deepseek/ 是否走 Responses 口。置 ``FLOPS_DEEPSEEK_RESPONSES=0`` 即整体回落
    chat/completions（原路径一字未动，见 ``auxiliary_model.get_litellm_model_and_kwargs``）。"""
    raw = str(os.getenv("FLOPS_DEEPSEEK_RESPONSES", "") or "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _payload_adapter(chat_body: Dict[str, Any], payload: Dict[str, Any]) -> None:
    """Chat 口的思考旋钮 → Responses 口的 ``reasoning.effort``。

    产品层对 ``deepseek/`` 的 thinking profile 是 ``thinking_enabled_block``
    （``thinking_config._thinking_kwargs``），下发形如
    ``extra_body={"thinking": {"type": "enabled"|"disabled"}}``。Responses 口不认这个块
    （实测：顶层传 ``thinking.type=disabled`` 被静默忽略、模型照常思考）—— 不翻译就等于
    "关思考"这个用户可见开关在 Responses 路悄悄失效，故必须在这里落位：

    - ``disabled`` → ``reasoning={"effort": "none"}``（实测真关：reasoning_tokens=0）；
    - ``enabled``  → 不发 ``reasoning``（模型自决深度，与 Chat 口同义）。

    ``reasoning_effort`` 若已由通用层写进 payload（本产品当前不对 deepseek 发它），
    这里只在 thinking 块明确表态时覆盖。
    """
    extra_body = chat_body.get("extra_body")
    if not isinstance(extra_body, dict):
        return
    thinking = cast(Dict[str, Any], extra_body).get("thinking")
    if not isinstance(thinking, dict):
        return
    ttype = str(cast(Dict[str, Any], thinking).get("type") or "").strip().lower()
    if ttype == "disabled":
        payload["reasoning"] = {"effort": "none"}
    elif ttype == "enabled":
        payload.pop("reasoning", None)


DEEPSEEK_BACKEND_CONFIG: ResponsesBackendConfig = _core.register(ResponsesBackendConfig(
    name=DEEPSEEK_BACKEND,
    base_url=DEEPSEEK_API_BASE + "/v1",
    endpoint_path="/responses",
    label="deepseek",
    upstream_label="DeepSeek",
    # 两种形态都要剥：视觉模型走 openai/ 改写（见 get_litellm_model_and_kwargs），
    # 其余仍是 litellm 原生 deepseek/ provider 名。
    model_prefix_strip=("openai/", "deepseek/"),
    store=False,  # 上游静默忽略，仍显式发——真相不靠上游默认值兜着
    forward_params={
        "temperature": "temperature",
        "top_p": "top_p",
        "max_tokens": "max_output_tokens",
        "max_completion_tokens": "max_output_tokens",
    },
    consumed_params=frozenset({"extra_body"}),
    payload_adapter=_payload_adapter,
    emit_reasoning=True,
    use_proxy=False,  # 国内 API：走代理会更慢且常被按地域拒（同 LLM_DIRECT_PREFIXES）
    missing_token_message="缺少 DeepSeek API Key（请到「设置 → 模型」填写，或配置后台 DEEPSEEK_API_KEY）",
    chat_fallback_ok=True,  # 静默救回的 prefix 续写只有 chat 的 beta 口支持
))


def is_deepseek_market_id(model_id: str) -> bool:
    """该 model id 是否 DeepSeek 直连（剥 owner 后看 market 前缀）。"""
    return market_id_of(str(model_id or "").strip()).startswith(DEEPSEEK_MARKET_PREFIX)


__all__ = [
    "DEEPSEEK_API_BASE",
    "DEEPSEEK_BACKEND",
    "DEEPSEEK_BACKEND_CONFIG",
    "DEEPSEEK_MARKET_PREFIX",
    "is_deepseek_market_id",
    "responses_api_enabled",
]
