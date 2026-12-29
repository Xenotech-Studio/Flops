import json

import pytest

from agent.llm_system.terminal_normalize import (
    finalize_exec_terminal_result,
    normalize_terminal_output,
)
from agent.llm_system.wire_prep import build_llm_messages_with_read_pages_display_stripped


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("10%\r50%\r100%\n", "100%"),
        ("x" * 4097 + "\r\n", "x" * 4097),
        ("\x1b[31mred\x1b[0m\x1b[", "\x1b[31mred\x1b[0m"),
        ("abc\x1b[2DX\n", "aXc"),
        ("\x1b[1G\x1b[1B\x1b\x1b[1D", ""),
    ],
)
def test_terminal_output_is_a_fixed_point(raw, expected):
    terminal = normalize_terminal_output(raw)
    assert terminal == expected
    assert normalize_terminal_output(terminal) == terminal


def test_finalizing_a_tail_does_not_split_a_color_sequence():
    terminal = finalize_exec_terminal_result({"stdout": "\x1b[31mred"}, cap=6)
    assert terminal == {"stdout": "red"}
    assert finalize_exec_terminal_result(terminal, cap=6) == terminal


def test_model_history_uses_stored_terminal_fields():
    messages = [
        {
            "role": "assistant",
            "tool_calls": [{"id": "call_1", "function": {"name": "local_codex_agent"}}],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "content": json.dumps({"stdout": "10%\r100%", "stderr": "done\n", "agent_blocks": [{}]}),
        },
    ]

    projected = build_llm_messages_with_read_pages_display_stripped(messages)
    assert json.loads(projected[-1]["content"]) == {
        "stdout": "10%\r100%",
        "stderr": "done\n",
        "agent_blocks_omitted": 1,
    }
