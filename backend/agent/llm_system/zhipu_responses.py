"""智谱 Coding Plan Responses 配置：服务端自动思考，不提供强度旋钮。"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict

from agent.llm_system import responses_backend as _core
from agent.llm_system.responses_backend import ResponsesBackendConfig

ZHIPU_BACKEND = "zhipu-coding"
ZHIPU_RESPONSES_API_BASE = "https://open.bigmodel.cn/api/v1"


def responses_api_enabled() -> bool:
    """设置 FLOPS_ZHIPU_RESPONSES=0 即回退原有 litellm Chat 路径。"""
    raw = str(os.getenv("FLOPS_ZHIPU_RESPONSES", "") or "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _payload_adapter(chat_body: Dict[str, Any], payload: Dict[str, Any]) -> None:
    """always_on_no_knob：不下发 reasoning，也不翻译 Chat thinking 块。"""
    if chat_body.get("reasoning_effort"):
        logging.getLogger(__name__).warning(
            "智谱 Coding Responses 不支持关闭思考或设置强度；reasoning_effort=%s 不下发",
            chat_body["reasoning_effort"],
        )
    payload.pop("reasoning", None)


ZHIPU_BACKEND_CONFIG = _core.register(ResponsesBackendConfig(
    name=ZHIPU_BACKEND,
    base_url=ZHIPU_RESPONSES_API_BASE,
    endpoint_path="/responses",
    label="zhipu-coding",
    upstream_label="智谱 Coding Plan",
    model_prefix_strip=("openai/", "zhipu-coding/"),
    store=False,
    forward_params={"max_tokens": "max_output_tokens"},
    consumed_params=frozenset({"extra_body"}),
    payload_adapter=_payload_adapter,
    emit_reasoning=True,
    use_proxy=False,
    missing_token_message="缺少智谱 Coding Plan API Key（请到「设置 → 模型」填写）",
))
