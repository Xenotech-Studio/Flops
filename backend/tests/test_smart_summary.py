"""Regression coverage for post-turn smart conversation summaries."""
import asyncio
import base64
import json
import os
import sys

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
    monkeypatch.setattr(S, "_suggest_conversation_summary_with_reason", lambda *_args: (None, "LLM 失败"))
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


def test_summary_storage_uses_preview_style_kconv_encryption(monkeypatch):
    redis = FakeRedis({KEY: json.dumps({"encrypted": True, "preview": "fallback"})})
    monkeypatch.setattr(S, "_suggest_conversation_summary_with_reason", lambda *_args: ({
        "summary_overall": "实现智能概括",
        "summary_latest": "已写入测试",
    }, ""))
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
