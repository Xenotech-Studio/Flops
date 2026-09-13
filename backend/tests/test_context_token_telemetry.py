from __future__ import annotations

from agent.conversation_system.context_token_telemetry import (
    build_final_wire_token_estimate,
    with_provider_prompt_delta,
)


def test_final_wire_telemetry_is_numeric_and_keeps_reasoning_separate() -> None:
    estimate = build_final_wire_token_estimate(
        [
            {"role": "system", "content": "primary system"},
            {
                "role": "system",
                "content": "Prior conversation (compressed checkpoint).\n摘要",
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "用户问题"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,very-large"},
                    },
                ],
            },
            {
                "role": "assistant",
                "content": "助手正文",
                "reasoning_content": "助手思考",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "search", "arguments": '{"q":"x"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "工具结果"},
        ],
        [
            {
                "type": "function",
                "function": {"name": "search", "parameters": {"type": "object"}},
            }
        ],
        system_layers={
            "soul": 11,
            "memory": 22,
            "platform": 33,
            "runtime": 44,
            "skills": 55,
        },
        canonical_projection_estimate=1234,
    )

    assert estimate["calculator_version"] == "projection-v1"
    assert estimate["system"] == {
        "soul": 11,
        "memory": 22,
        "platform": 33,
        "runtime": 44,
        "skills": 55,
    }
    assert estimate["history"]["assistant_reasoning"] > 0
    assert estimate["history"]["tool_calls"] > 0
    assert estimate["history"]["tool_results"] > 0
    assert estimate["history"]["summary"] > 0
    assert estimate["history"]["images"] > 0
    assert estimate["canonical_projection_estimate"] == 1234
    assert estimate["estimate_total"] == estimate["final_wire_estimate"]
    assert all(isinstance(v, int) for v in estimate["system"].values())
    assert all(isinstance(v, int) for v in estimate["history"].values())


def test_provider_delta_is_only_written_when_usage_exists() -> None:
    base = {"estimate_total": 100}
    assert with_provider_prompt_delta(base, 0) == {
        "estimate_total": 100,
        "provider_usage_present": 0,
    }
    assert with_provider_prompt_delta(base, 135) == {
        "estimate_total": 100,
        "provider_usage_present": 1,
        "provider_minus_estimate": 35,
    }
