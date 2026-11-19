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

def test_tool_demotion_backfills_history_without_replacing_summary():
    messages, record = conversation()
    before = project(messages, record)
    assert before.tail_start == record.covers_exclusive_end
    messages += tool_turn(4, "started")
    original = deepcopy(messages)
    after = project(messages, record)
    assert after.tail_start < record.covers_exclusive_end
    assert after.tail_tokens >= 3000
    assert after.total_tokens <= 12000
    assert after.messages[0]["content"] == cp.SUMMARY_SYSTEM_TAG + record.summary_text.strip()
    assert messages == original
    assert record.covers_exclusive_end == 12


def test_valid_summary_survives_both_short_tail_and_growth_past_trigger():
    messages, record = conversation()
    messages += tool_turn(4, "started")
    policy = cp.CompactionPolicy(enabled=True, verbatim_min_tail_tokens_abs=3000,
                                 verbatim_min_tail_messages=4)
    for history in (messages, messages + [{"role": "assistant", "content": "large " * 50000}]):
        outcome = cp.repair_active(policy, cp.ProjectionConfig(), history, record, [record],
                                   lambda _: "", active_id=record.id)
        assert not outcome.changed


def test_backfill_stops_at_budget_and_keeps_the_summary():
    messages, record = conversation()
    messages += tool_turn(4, "started")
    base = cp.build_context_projection(cp.ProjectionConfig(), messages, record,
                                       format_metadata=lambda _: "")
    constrained = cp.build_context_projection(
        cp.ProjectionConfig(), messages, record, format_metadata=lambda _: "",
        min_tail_tokens=3000, min_tail_messages=4,
        fixed_overhead_tokens=500, max_total_tokens=base.total_tokens + 510,
    )
    assert constrained.tail_start == record.covers_exclusive_end
    assert constrained.tail_tokens < 3000
    assert constrained.total_tokens <= base.total_tokens + 510
    assert constrained.messages[0]["content"].startswith(cp.SUMMARY_SYSTEM_TAG)


def test_backfill_keeps_tool_call_and_result_together():
    prefix = tool_turn(0, "old report " * 500)
    messages = prefix + [{"role": "user", "content": "continue"}]
    record = CompactionRecord(id="paired", covers_exclusive_end=2, summary_text="Earlier report. " * 10)
    result = project(messages, record)
    assert result.tail_start == 0
    call_ids = {call["id"] for msg in result.messages for call in msg.get("tool_calls", [])}
    assert all(msg["tool_call_id"] in call_ids for msg in result.messages if msg["role"] == "tool")


def test_reinjection_does_not_duplicate_backfilled_tool_results():
    messages = tool_turn(0, "older report " * 100) + tool_turn(1, "restored report " * 100)
    record = CompactionRecord(id="paired", covers_exclusive_end=4, summary_text="Earlier reports. " * 10)
    messages += [{"role": "user", "content": "continue"}]
    result = project(messages, record, reinject_tool_results_count=6, reinject_budget_chars=24000)
    assert result.tail_start == 0
    assert not any(str(msg.get("content", "")).startswith(cp.REINJECT_SYSTEM_TAG)
                   for msg in result.messages)
    assert len([msg for msg in result.messages if msg["role"] == "tool"]) == 2


def test_budget_accounts_for_tools_fixed_overhead_and_exempt_results():
    messages = tool_turn(0, "full document " * 5000) + [{"role": "user", "content": "continue"}]
    messages[0]["tool_calls"][0]["function"]["name"] = "doc_read"
    record = CompactionRecord(id="document", covers_exclusive_end=2, summary_text="Document summary. " * 10)
    result = cp.build_context_projection(
        cp.ProjectionConfig(tool_soft_trim_exempt_names=frozenset({"doc_read"})),
        messages, record, format_metadata=lambda _: "", min_tail_tokens=3000,
        max_total_tokens=5000, fixed_overhead_tokens=2000,
    )
    assert result.tail_start == 2
    assert result.total_tokens <= 5000
    assert "full document" not in json.dumps(result.messages)


def test_only_selected_history_is_prepared_and_original_is_untouched():
    messages, record = conversation()
    messages += tool_turn(4, "started")
    for i in range(record.covers_exclusive_end):
        messages[i] = {"role": "assistant", "sealed": messages[i]["content"]}
    touched = []
    def prepare(message):
        if "sealed" not in message:
            return message
        touched.append(message)
        return {"role": "assistant", "content": message["sealed"]}
    result = project(messages, record, prepare_message=prepare)
    assert 0 < len(touched) < record.covers_exclusive_end
    assert all("content" not in msg for msg in messages[:record.covers_exclusive_end])
    assert any("Earlier decision" in str(msg.get("content")) for msg in result.messages)


def test_truncated_history_still_rehomes_invalid_summary():
    messages, record = conversation()
    earlier = CompactionRecord(id="earlier", covers_exclusive_end=2, summary_text="Valid earlier decisions. " * 10)
    outcome = cp.repair_active(cp.CompactionPolicy(enabled=True), cp.ProjectionConfig(),
                               messages[:4], record, [earlier, record], lambda _: "", active_id=record.id)
    assert outcome.changed and outcome.new_active_id == earlier.id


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


def test_encrypted_backfill_counter_api_and_wire_share_the_same_window(product_config):
    from agent.conversation_system.message_crypto import encrypt_message_for_storage
    from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv
    key = bytes(range(32))
    messages, record = conversation()
    messages += tool_turn(4, "started")
    for i in range(record.covers_exclusive_end):
        messages[i] = encrypt_message_for_storage(messages[i], key)
    stored = deepcopy(messages)
    conv = {"messages": messages, "model": "test-context-model",
            "active_context_summary_id": record.id,
            "context_summaries": [{"id": record.id, "summary_text": record.summary_text,
                                   "covers_exclusive_end": record.covers_exclusive_end}]}
    token = set_active_kconv(key)
    try:
        projection = product_config.prepare_context_projection(conv)
        count = product_config.combined_projection_decision_tokens(conv, 0, 0)
        api = product_config.build_context_projection_l1_for_api(conv, model_id=conv['model'])
        wire = product_config.build_llm_messages_with_context_projection(messages, conv, model_id=conv['model'])
    finally:
        clear_active_kconv(token)
    assert projection.tail_start < record.covers_exclusive_end
    assert projection.total_tokens == count == api['total_projection_tokens']
    assert projection.tail_tokens == api['verbatim_tail_tokens']
    assert projection.messages == wire
    assert any('Earlier decision' in str(m.get('content')) for m in wire)
    assert conv['active_context_summary_id'] == record.id
    assert messages == stored


def test_summary_generation_decrypts_covered_source_without_changing_history(product_config):
    from agent.conversation_system.message_crypto import encrypt_message_for_storage
    from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv
    key = bytes(range(32))
    source = [encrypt_message_for_storage({'role': 'user', 'content': 'Important previous decision.'}, key),
              {'role': 'assistant', 'content': 'Recent response.'}]
    stored = deepcopy(source)
    token = set_active_kconv(key)
    try:
        transcript = product_config._build_from_scratch_transcript(source, 2)
    finally:
        clear_active_kconv(token)
    assert 'Important previous decision.' in transcript
    assert source == stored


def test_encrypted_history_without_key_is_not_measured_as_empty(product_config):
    from agent.conversation_system.message_crypto import encrypt_message_for_storage
    source = [encrypt_message_for_storage({'role': 'user', 'content': 'Unreadable without its key.'}, b'x' * 32)]
    with pytest.raises(ValueError, match='K_conv missing'):
        product_config.prepare_context_projection({'messages': source})


def test_drain_persists_new_messages_then_refreshes_only_summary(product_config, monkeypatch):
    compress = product_config
    # Compatibility path with an injected legacy Redis store. Atomic generations
    # and real owned SQLite sessions are covered in test_context_policy_generations.
    monkeypatch.setattr(compress.context_policy, 'ENABLED', False)
    monkeypatch.setattr(compress, 'model_max_input_tokens_for', lambda _: 80000)
    messages = [{'role': 'assistant', 'content': 'history ' * 600} for _ in range(80)]
    messages += tool_turn(99, 'latest tool already completed')
    record = {'id': 'old', 'summary_text': 'Earlier history. ' * 30, 'covers_exclusive_end': 10}
    conv = {'messages': messages, 'model': 'test-context-model',
            'active_context_summary_id': 'old', 'context_summaries': [record]}
    persisted = []
    fresh = {}
    async def persist():
        persisted.extend(deepcopy(messages))
    def worker(**kwargs):
        assert persisted == messages
        assert conv['active_context_summary_id'] == 'old'
        fresh.update({'active_context_summary_id': 'new', 'context_summaries': [record, {
            'id': 'new', 'summary_text': 'New faithful summary. ' * 30, 'covers_exclusive_end': 65,
        }], 'messages': []})
        return 'ok:new_id=new'
    monkeypatch.setattr(compress, '_run_compaction_worker_sync', worker)
    monkeypatch.setattr(compress._hybrid, 'load_conversation_meta', lambda *a, **kw: fresh)
    result = asyncio.run(compress.await_context_compaction_if_past_hard_limit(
        user_id='context_drain_test', conversation_id='context_drain_conv',
        redis_client=object(), redis_key='conversation:context_drain_test:context_drain_conv',
        meta=conv, main_model_id='test-context-model', before_drain=persist,
    ))
    assert result is True
    assert conv['messages'] is messages
    assert conv['active_context_summary_id'] == 'new'
    assert messages[-1]['content'] == 'latest tool already completed'


def test_failed_recompression_retains_valid_active_summary(product_config, monkeypatch):
    compress = product_config
    monkeypatch.setattr(compress.context_policy, 'ENABLED', False)
    messages = [{'role': 'assistant', 'content': 'history ' * 600} for _ in range(80)]
    record = {'id': 'old', 'summary_text': 'Earlier history. ' * 30, 'covers_exclusive_end': 10}
    conv = {'messages': messages, 'model': 'test-context-model',
            'active_context_summary_id': 'old', 'context_summaries': [record]}
    monkeypatch.setattr(compress, 'load_merged_conversation', lambda *a: conv)
    def fail_summary(*a):
        raise RuntimeError('provider temporarily unavailable')
    monkeypatch.setattr(compress, '_call_summary_llm', fail_summary)
    result = compress._run_compaction_worker_sync(
        redis_client=object(), redis_key='conversation:context_recompress_test:context_recompress_conv',
        main_model_id='test-context-model', primary_system_l1_chars=0,
        tools_schema_l1_chars=0, request_id='context_recompress_request',
    )
    assert result == 'skip:context_generation_error'
    assert conv['active_context_summary_id'] == 'old'
    assert conv['context_summaries'] == [record]
