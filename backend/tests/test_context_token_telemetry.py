from __future__ import annotations

from agent.conversation_system.context_token_telemetry import (
    build_final_wire_token_estimate,
    with_provider_prompt_delta,
)
from agent.llm_system.reasoning_wire import (
    reasoning_history_policy_for_model,
    wire_assistant_messages_for_model,
)
from agent.llm_system.wire_prep import build_llm_messages_with_read_pages_display_stripped
from agent.usage_system.metering import build_llm_call_meta
from flops_agent.engine.compaction import ProjectionConfig


def test_reasoning_survives_projection_then_reaches_supported_wire_and_telemetry() -> None:
    canonical = [
        {
            "role": "assistant",
            "content": "工具调用前的可见说明",
            "reasoning_content": "canonical reasoning must survive exactly once",
            # A legacy duplicate must not result in a second reasoning block.
            "thinking": "legacy duplicate that must not be replayed",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "search", "arguments": '{"q":"x"}'},
                }
            ],
        }
    ]

    projected = ProjectionConfig().expand_canonical_to_llm_messages(
        canonical,
        format_metadata=lambda _meta: "",
        grade=False,
    )
    assert projected[0]["reasoning_content"] == canonical[0]["reasoning_content"]
    assert "thinking" not in projected[0]

    prepared = build_llm_messages_with_read_pages_display_stripped(projected)
    wire = wire_assistant_messages_for_model(
        "flops_official:deepseek/deepseek-v4-pro",
        prepared,
        has_tools=True,
    )
    assert wire[0]["reasoning_content"] == canonical[0]["reasoning_content"]

    estimate = build_final_wire_token_estimate(
        wire,
        [],
        system_layers={},
        canonical_projection_estimate=0,
    )
    assert estimate["history"]["assistant_reasoning"] > 0


def test_reasoning_wire_policy_omits_unknown_models() -> None:
    message = [{"role": "assistant", "content": "answer", "reasoning_content": "private reasoning"}]

    assert reasoning_history_policy_for_model("deepseek/deepseek-v4-pro") == "required_with_tools"
    assert reasoning_history_policy_for_model("zhipu/glm-5.2") == "preserve_with_tools"
    assert reasoning_history_policy_for_model("openai/gpt-5") == "omit"

    wire = wire_assistant_messages_for_model("openai/gpt-5", message, has_tools=True)
    assert "reasoning_content" not in wire[0]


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


def test_emergency_trim_count_is_persisted_as_a_number_only() -> None:
    meta = build_llm_call_meta(
        model="test/model",
        usage={"prompt_tokens": 10, "completion_tokens": 1},
        request_params={"context_emergency_trimmed_fields": 3},
    )
    assert meta["context_emergency_trimmed_fields"] == 3
