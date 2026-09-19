"""Regression coverage for post-turn smart conversation summaries."""
import asyncio
import base64
import json
import logging
import os
import sys
from types import SimpleNamespace

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent.crypto import aes_gcm_decrypt, aes_gcm_encrypt  # noqa: E402
from agent.conversation_system import smart_summary as S  # noqa: E402
from agent.conversation_system.store import conversation_meta_key  # noqa: E402
from agent.crypto_system.crypto_context import (  # noqa: E402
    clear_active_kagent,
    clear_active_kconv,
    set_active_kagent,
    set_active_kconv,
)
import pytest  # noqa: E402


class FakeRedis:
    def __init__(self, values=None):
        self.values = values or {}

    def get(self, key):
        value = self.values.get(key)
        return value.encode("utf-8") if isinstance(value, str) else value

    def set(self, key, value):
        self.values[key] = value.decode("utf-8") if isinstance(value, bytes) else value

    def exists(self, key):
        return int(key in self.values)


KCONV = bytes(range(32))
KAGENT = bytes(reversed(range(32)))
UID = "summary-user"
CID = "summary-conv"
KEY = conversation_meta_key(UID, CID)


@pytest.fixture(autouse=True)
def disable_summary_file_log(monkeypatch):
    monkeypatch.setenv("FLOPS_SMART_SUMMARY_LOG", "0")


def _encrypted_impression(text):
    blob = aes_gcm_encrypt(json.dumps(text, ensure_ascii=False).encode("utf-8"), KAGENT)
    return base64.b64encode(blob).decode("ascii")


def test_summary_input_uses_latest_impression_and_exact_turn_limits():
    token = set_active_kagent(KAGENT)
    try:
        meta = {
            "memory_impressions": [
                {"summary": "old impression"},
                {"summary_ciphertext": _encrypted_impression("latest encrypted impression")},
            ]
        }
        messages = [
            {"role": "user", "content": "first " + "x" * 80},
            {"role": "assistant", "content": "first reply " + "a" * 80},
            {"role": "tool", "content": "must not be used"},
            {"role": "user", "content": "second"},
            {"role": "assistant", "content": "second reply"},
            {"role": "user", "content": "third"},
            {"role": "assistant", "content": "third reply"},
            {"role": "user", "content": "fourth"},
            {"role": "assistant", "content": "fourth reply"},
        ]
        source = S.build_smart_summary_input(meta, messages)
        assert "latest encrypted impression" in source
        assert "old impression" not in source
        assert "first" not in source  # only newest three user turns
        assert "用户消息1：second" in source
        assert "对应最后 agent 输出1：second reply" in source
        assert "用户消息3：fourth" in source

        long_source = S.build_smart_summary_input({}, [
            {"role": "user", "content": "u" * 70},
            {"role": "assistant", "content": "a" * 60},
        ])
        assert "用户消息1：" + "u" * 50 in long_source
        assert "对应最后 agent 输出1：" + "a" * 30 in long_source
    finally:
        clear_active_kagent(token)


def test_summary_input_skips_short_latest_user_messages():
    source = S.build_smart_summary_input({}, [
        {"role": "user", "content": "先检查任务状态"},
        {"role": "assistant", "content": "正在检查第一项"},
        {"role": "user", "content": "再核对执行日志"},
        {"role": "assistant", "content": "正在检查第二项"},
        {"role": "user", "content": "11"},
        {"role": "assistant", "content": "收到"},
        {"role": "user", "content": "最后整理检查结果"},
        {"role": "assistant", "content": "正在整理"},
        {"role": "user", "content": "嗯"},
    ])
    assert "用户消息1：先检查任务状态" in source
    assert "用户消息2：再核对执行日志" in source
    assert "用户消息3：最后整理检查结果" in source
    assert "11" not in source
    assert "嗯" not in source


def test_summary_failure_preserves_stale_summary_without_notification(monkeypatch):
    redis = FakeRedis({
        KEY: json.dumps({
            "encrypted": False,
            "preview": "mechanical fallback",
            "summary_overall": "stale overall",
            "summary_latest": "stale latest",
        }),
    })
    monkeypatch.setattr(S, "_suggest_conversation_summary_with_reason", lambda *_args: (None, "LLM 失败", None, None))
    sent = []

    async def notify(key, card):
        sent.append((key, card))

    result = asyncio.run(S.refresh_conversation_summary_after_turn(
        redis, KEY, [{"role": "user", "content": "do work"}], "model", "req", notify,
    ))
    assert result is False
    saved = json.loads(redis.get(KEY))
    assert saved["preview"] == "mechanical fallback"
    assert saved["summary_overall"] == "stale overall"
    assert saved["summary_latest"] == "stale latest"
    assert sent == []


def test_summary_skips_when_same_conversation_is_already_in_flight(monkeypatch):
    redis = FakeRedis({KEY: json.dumps({"preview": "mechanical fallback"})})
    called = []
    monkeypatch.setattr(S, "_suggest_conversation_summary_with_reason", lambda *_args: called.append(True))
    S._summary_inflight_conv_keys.add(KEY)
    try:
        assert asyncio.run(S.refresh_conversation_summary_after_turn(
            redis, KEY, [{"role": "user", "content": "do work"}], "model", "req",
        )) is False
    finally:
        S._summary_inflight_conv_keys.discard(KEY)
    assert called == []


def test_summary_rejects_partial_or_oversized_model_response():
    assert S._parse_summary_response('{"summary_overall":"任务"}') is None
    assert S._parse_summary_response('{"summary_latest":"进展"}') is None
    parsed = S._parse_summary_response(json.dumps({
        "summary_overall": "任" * 40,
        "summary_latest": "进" * 40,
    }))
    assert parsed == {"summary_overall": "任" * 30, "summary_latest": "进" * 30}


@pytest.mark.parametrize(("content", "expected"), [
    ("前导说明：{\"summary_overall\":\"整理需求\",\"summary_latest\":\"已开始修复\"}", {
        "summary_overall": "整理需求", "summary_latest": "已开始修复",
    }),
    ("前导说明：{\"summary_overall\":\"任务含\\\"引号\",\"summary_latest\":\"已开始修复\"}", {
        "summary_overall": '任务含"引号', "summary_latest": "已开始修复",
    }),
    ("{\"summary_overall\":\"整理需求\",\"summary_latest\":\"已开始修复\"} 尾注", {
        "summary_overall": "整理需求", "summary_latest": "已开始修复",
    }),
    ("```json\n{\"summary_overall\":\"整理需求\",\"summary_latest\":\"已开始修复\"}\n```", {
        "summary_overall": "整理需求", "summary_latest": "已开始修复",
    }),
    ("说明 {\"summary_overall\":\"执行\\\"修复\\\"\",\"summary_latest\":\"已开始修复\"}", {
        "summary_overall": "执行\"修复\"", "summary_latest": "已开始修复",
    }),
    ("“summary_overall”： “整理需求\n持续处理”\n“summary_latest”： “已开始修复”", {
        "summary_overall": "整理需求 持续处理", "summary_latest": "已开始修复",
    }),
    ('summary_overall: "整理需求"\nsummary_latest: \'已开始修复\'', {
        "summary_overall": "整理需求", "summary_latest": "已开始修复",
    }),
    ("这是没有 JSON 的普通文本", None),
])
def test_summary_parser_accepts_wrapped_and_fallback_formats(content, expected):
    assert S._parse_summary_response(content, "parse-test") == expected


def test_summary_parser_logs_rejected_original_output(caplog):
    raw = "```json\nnot a summary\n```"
    with caplog.at_level(logging.WARNING, logger=S.__name__):
        assert S._parse_summary_response(raw, "rejected-test") is None
    assert "rejected-test" in caplog.messages[-1]
    assert raw in caplog.messages[-1]


def test_summary_retries_without_response_format_when_unsupported(monkeypatch):
    calls = []

    def completion(**kwargs):
        calls.append(kwargs)
        if "response_format" in kwargs:
            raise RuntimeError("unsupported response_format")
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content='{"summary_overall":"修复概括", "summary_latest":"已降级重试"}',
        ))])

    monkeypatch.setattr(S, "get_auxiliary_model_id", lambda *_args: "aux-model")
    monkeypatch.setattr(
        S, "auxiliary_task_litellm_bundle",
        lambda *_args: SimpleNamespace(litellm_model="provider/model", api_key="k", api_base=None),
    )
    monkeypatch.setattr(S, "temperature_kwargs", lambda *_args: {})
    monkeypatch.setattr(S.litellm, "completion", completion)
    monkeypatch.setattr(S, "parse_usage_from_chunk_or_response", lambda _response: None)

    result, reason, _usage, _ms = S._suggest_conversation_summary_with_reason(
        {}, [{"role": "user", "content": "请修复智能概括"}], "main-model", "retry-test",
    )
    assert result == {"summary_overall": "修复概括", "summary_latest": "已降级重试"}
    assert reason == ""
    assert len(calls) == 2
    assert calls[0]["response_format"] == {"type": "json_object"}
    assert "response_format" not in calls[1]


def test_summary_storage_uses_preview_style_kconv_encryption(monkeypatch):
    redis = FakeRedis({KEY: json.dumps({"encrypted": True, "preview": "fallback"})})
    monkeypatch.setattr(S, "_suggest_conversation_summary_with_reason", lambda *_args: ({
        "summary_overall": "实现智能概括",
        "summary_latest": "已写入测试",
    }, "", {"prompt_tokens": 3, "completion_tokens": 4}, 12.5))
    token = set_active_kconv(KCONV)
    try:
        assert asyncio.run(S.refresh_conversation_summary_after_turn(
            redis, KEY, [{"role": "user", "content": "do work"}], "model", "req",
        )) is True
    finally:
        clear_active_kconv(token)
    saved = json.loads(redis.get(KEY))
    assert saved["summary_overall"] == "[encrypted summary_overall]"
    assert saved["summary_latest"] == "[encrypted summary_latest]"
    assert json.loads(aes_gcm_decrypt(
        base64.b64decode(saved["summary_overall_ciphertext"]), KCONV
    ).decode("utf-8")) == "实现智能概括"
    assert json.loads(aes_gcm_decrypt(
        base64.b64decode(saved["summary_latest_ciphertext"]), KCONV
    ).decode("utf-8")) == "已写入测试"


@pytest.mark.parametrize(("result", "reason", "status"), [
    ({"summary_overall": "修复日志", "summary_latest": "已写入概括"}, "", "success"),
    (None, "LLM 失败", "failed"),
])
def test_summary_file_log_records_success_and_failure(monkeypatch, tmp_path, result, reason, status):
    monkeypatch.setenv("FLOPS_SMART_SUMMARY_LOG", "1")
    monkeypatch.setattr(S, "LOGS_DIR", tmp_path)
    monkeypatch.setattr(S, "_suggest_conversation_summary_with_reason", lambda *_args: (
        result, reason, {"prompt_tokens": 3}, 12.5,
    ))
    redis = FakeRedis({KEY: json.dumps({"preview": "fallback"})})
    asyncio.run(S.refresh_conversation_summary_after_turn(
        redis, KEY, [{"role": "user", "content": "do work"}], "model", "req", user_id=UID,
        conversation_id=CID, run_id="run-1",
    ))
    line = S.smart_summary_log_file_path(UID, CID).read_text().strip()
    assert f"status={status}" in line and "request_id=req" in line
    assert f"conversation_id={CID}" in line and "run_id=run-1" in line
    assert " model=" in line and "input_has_impression=False" in line
    assert "input_impression_chars=0" in line and "llm_ms=12.5" in line
    assert "usage={'prompt_tokens': 3}" in line
    assert "input_turns=[{'user_chars': 7, 'agent_chars': 0}]" in line
    assert (
        f"overall_chars={len((result or {}).get('summary_overall', ''))} "
        f"latest_chars={len((result or {}).get('summary_latest', ''))}"
    ) in line
    assert f"[smart_summary overall]\n{(result or {}).get('summary_overall', '')}".rstrip() in line
    assert "[smart_summary latest]" in line
    if (result or {}).get("summary_latest"):
        assert f"[smart_summary latest]\n{result['summary_latest']}" in line


def test_summary_file_log_records_inflight_skip(monkeypatch, tmp_path):
    monkeypatch.setenv("FLOPS_SMART_SUMMARY_LOG", "1")
    monkeypatch.setattr(S, "LOGS_DIR", tmp_path)
    redis = FakeRedis({KEY: json.dumps({"preview": "fallback"})})
    S._summary_inflight_conv_keys.add(KEY)
    try:
        assert not asyncio.run(S.refresh_conversation_summary_after_turn(
            redis, KEY, [], "model", "req", user_id=UID, conversation_id=CID,
        ))
    finally:
        S._summary_inflight_conv_keys.discard(KEY)
    line = S.smart_summary_log_file_path(UID, CID).read_text().strip()
    assert "status=skipped" in line and "reason='in_flight'" in line
