"""DeepSeek V4.1-Flash catalog and wire-routing regressions."""
from __future__ import annotations

import json

from agent.llm_system import model_config
from agent.llm_system.auxiliary_model import (
    DEEPSEEK_AUXILIARY_MODEL,
    get_litellm_model_and_kwargs,
)
from agent.llm_system.model_config import (
    AVAILABLE_LITELLM_MODEL_MAP,
    DEFAULT_MODEL_ALLOWLIST_IDS,
    MODEL_CONTEXT_WINDOW,
    MODEL_PRICE_REFERENCE,
    manual_context_window,
)
from agent.llm_system.official_subscription import SHAREHOLDER_PACKAGE_MARKET_IDS
from agent.llm_system import wire_prep


FLASH = "deepseek/deepseek-flash"
V4_FLASH = "deepseek/deepseek-v4-flash"
VISION_EXP = "deepseek/deepseek-v4-flash-vision-exp"


class _FakeRedis:
    def __init__(self, values: dict[str, bytes]) -> None:
        self._values = values

    def exists(self, key: str) -> bool:
        return key in self._values

    def get(self, key: str) -> bytes | None:
        return self._values.get(key)


def test_deepseek_flash_catalog_pricing_and_compatibility() -> None:
    assert AVAILABLE_LITELLM_MODEL_MAP["DeepSeek Flash (V4.1) 直连"] == FLASH
    assert V4_FLASH not in AVAILABLE_LITELLM_MODEL_MAP.values()
    assert VISION_EXP not in AVAILABLE_LITELLM_MODEL_MAP.values()
    assert MODEL_PRICE_REFERENCE[FLASH] == {"input": 0.15, "output": 0.60}
    # 退役 ID 仅保留历史价格记录，不能再被新请求选择。
    assert MODEL_PRICE_REFERENCE[V4_FLASH] == {"input": 0.15, "output": 0.60}
    assert MODEL_PRICE_REFERENCE[VISION_EXP] == {"input": 0.15, "output": 0.60}
    assert MODEL_PRICE_REFERENCE["deepseek/deepseek-v4-pro"] == {"input": 0.66, "output": 1.98}
    assert MODEL_CONTEXT_WINDOW[FLASH] == 1_000_000
    assert manual_context_window("flops_official:" + FLASH) == 1_000_000
    assert FLASH in DEFAULT_MODEL_ALLOWLIST_IDS
    assert V4_FLASH not in DEFAULT_MODEL_ALLOWLIST_IDS
    assert VISION_EXP not in DEFAULT_MODEL_ALLOWLIST_IDS
    assert FLASH in SHAREHOLDER_PACKAGE_MARKET_IDS
    assert V4_FLASH not in SHAREHOLDER_PACKAGE_MARKET_IDS
    assert VISION_EXP not in SHAREHOLDER_PACKAGE_MARKET_IDS
    assert DEEPSEEK_AUXILIARY_MODEL == FLASH


def test_deepseek_flash_uses_openai_compat_and_base64_wire(monkeypatch) -> None:
    model, kwargs = get_litellm_model_and_kwargs(FLASH)
    assert model == "openai/deepseek-flash"
    assert kwargs["api_base"] == "https://api.deepseek.com"

    monkeypatch.setattr(
        wire_prep,
        "image_url_to_base64_data_uri",
        lambda url: "data:image/png;base64,converted",
    )
    wire = wire_prep.materialize_image_urls_as_base64_for_model(
        [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.test/a.png"}}]}],
        "flops_official:" + FLASH,
    )
    assert wire[0]["content"][0]["image_url"]["url"] == "data:image/png;base64,converted"


def test_retired_v4_flash_saved_allowlist_is_filtered_and_conversation_falls_back(monkeypatch) -> None:
    user_id = "test-user"
    flash_full_id = f"{user_id}:{FLASH}"
    retired_full_id = f"{user_id}:{V4_FLASH}"
    redis = _FakeRedis(
        {
            f"user_model_allowlist:{user_id}": json.dumps([retired_full_id]).encode(),
        }
    )
    monkeypatch.setattr(model_config.redis_clients, "redis_client_user", redis)
    monkeypatch.setattr(
        model_config,
        "build_user_catalog_map",
        lambda _uid: {"DeepSeek Flash (V4.1) 直连": flash_full_id},
    )

    # 已存旧勾选会在 get_model_config_payload 所用的 allowlist 读取口径中被过滤。
    assert model_config.get_user_allowlist(user_id) == [flash_full_id]

    # 历史对话旧 model 不再属于 catalog，必须安全回退用户默认模型。
    monkeypatch.setattr(model_config, "get_user_selected_model", lambda _uid: flash_full_id)
    assert model_config.get_conversation_model(user_id, {"model": retired_full_id}) == flash_full_id
