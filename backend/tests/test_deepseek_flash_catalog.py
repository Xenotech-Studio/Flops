"""DeepSeek V4.1-Flash catalog and wire-routing regressions."""
from __future__ import annotations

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
VISION_EXP = "deepseek/deepseek-v4-flash-vision-exp"


def test_deepseek_flash_catalog_pricing_and_compatibility() -> None:
    assert AVAILABLE_LITELLM_MODEL_MAP["DeepSeek Flash (V4.1) 直连"] == FLASH
    assert VISION_EXP not in AVAILABLE_LITELLM_MODEL_MAP.values()
    assert MODEL_PRICE_REFERENCE[FLASH] == {"input": 0.15, "output": 0.60}
    assert MODEL_PRICE_REFERENCE["deepseek/deepseek-v4-flash"] == {"input": 0.15, "output": 0.60}
    assert MODEL_PRICE_REFERENCE[VISION_EXP] == {"input": 0.15, "output": 0.60}
    assert MODEL_PRICE_REFERENCE["deepseek/deepseek-v4-pro"] == {"input": 0.66, "output": 1.98}
    assert MODEL_CONTEXT_WINDOW[FLASH] == 1_000_000
    assert manual_context_window("flops_official:" + FLASH) == 1_000_000
    assert FLASH in DEFAULT_MODEL_ALLOWLIST_IDS
    assert VISION_EXP not in DEFAULT_MODEL_ALLOWLIST_IDS
    assert FLASH in SHAREHOLDER_PACKAGE_MARKET_IDS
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
