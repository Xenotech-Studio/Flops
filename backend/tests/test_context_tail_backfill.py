"""Regressions for tool grading shrinking a compacted conversation's raw tail."""
from __future__ import annotations

from copy import deepcopy
import asyncio
import json
from types import SimpleNamespace

import pytest

from flops_agent.engine import compaction as cp
from flops_agent.seams.compaction_store import CompactionRecord


def tool_turn(index: int, content: str) -> list[dict]:
    return [
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": f"call-{index}", "type": "function",
            "function": {"name": "subagent_get_session", "arguments": "{}"},
        }]},
        {"role": "tool", "tool_call_id": f"call-{index}", "content": content},
    ]

def conversation():
    prefix = [{"role": "assistant", "content": f"Earlier decision {i}: " + "detail " * 350}
              for i in range(12)]
    record = CompactionRecord(id="summary-test", covers_exclusive_end=len(prefix),
                              summary_text="Earlier decisions and references. " * 15)
    messages = prefix + tool_turn(1, "report " * 1700) + tool_turn(2, "done") + tool_turn(3, "done")
    return messages, record

def project(messages, record, **kwargs):
    return cp.build_context_projection(
        cp.ProjectionConfig(), messages, record, format_metadata=lambda _: "",
        min_tail_tokens=3000, min_tail_messages=4, max_total_tokens=12000,
        **kwargs,
    )


def test_backfill_keeps_tool_call_and_result_together():
    prefix = tool_turn(0, "old report " * 500)
    messages = prefix + [{"role": "user", "content": "continue"}]
    record = CompactionRecord(id="paired", covers_exclusive_end=2, summary_text="Earlier report. " * 10)
    result = project(messages, record)
    assert result.tail_start == 0
    call_ids = {call["id"] for msg in result.messages for call in msg.get("tool_calls", [])}
    assert all(msg["tool_call_id"] in call_ids for msg in result.messages if msg["role"] == "tool")


@pytest.fixture
def product_config(monkeypatch):
    from agent.conversation_system import compress
    monkeypatch.setattr(compress, "_flops_config", SimpleNamespace(
        FLOPS_CONTEXT_COMPRESS_ENABLED=True,
        FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_TAIL_TOKENS=3000,
        FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_TAIL_MESSAGES=4,
        FLOPS_CONTEXT_COMPRESS_REINJECT_TOOL_RESULTS=0,
    ))
    monkeypatch.setattr(compress, "model_max_input_tokens_for", lambda _: 20000)
    return compress


def test_encrypted_history_without_key_is_not_measured_as_empty(product_config):
    from agent.conversation_system.message_crypto import encrypt_message_for_storage
    source = [encrypt_message_for_storage({'role': 'user', 'content': 'Unreadable without its key.'}, b'x' * 32)]
    with pytest.raises(ValueError, match='K_conv missing'):
        product_config.prepare_context_projection({'messages': source})


