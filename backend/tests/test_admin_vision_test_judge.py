"""Unit tests for admin vision-test judge error reporting, proxy env & BYOK fallback."""
from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from typing import Any, AsyncIterator, Dict, List, Optional
from unittest.mock import patch

from flops_agent.entities.contracts import FinishStreamChunk, TextStreamChunk
from subsystems.admin_system import api as admin_api


class _FakeRedis:
    def __init__(self, admin_uid: str) -> None:
        self._kv: Dict[str, str] = {
            f"user:{admin_uid}": json.dumps({"id": admin_uid, "username": admin_uid}),
        }

    def exists(self, key: str) -> int:
        return 1 if key in self._kv else 0

    def get(self, key: str) -> Optional[str]:
        return self._kv.get(key)


class _StubStreamClient:
    def __init__(self, *, subject_text: str, judge_exc: Optional[Exception] = None, judge_text: str = "") -> None:
        self.subject_text = subject_text
        self.judge_exc = judge_exc
        self.judge_text = judge_text
        self.calls: List[Dict[str, Any]] = []

    async def acompletion(self, **kwargs: Any) -> AsyncIterator[Any]:
        self.calls.append(dict(kwargs))
        model = str(kwargs.get("model") or "")
        if "judge" in model or "qwen-plus" in model:
            if self.judge_exc is not None:
                raise self.judge_exc

            async def _judge_gen() -> AsyncIterator[Any]:
                yield TextStreamChunk(text=self.judge_text)
                yield FinishStreamChunk(reason="stop", usage={"prompt_tokens": 10, "completion_tokens": 5})

            return _judge_gen()

        async def _subject_gen() -> AsyncIterator[Any]:
            yield TextStreamChunk(text=self.subject_text)
            yield FinishStreamChunk(reason="stop", usage={"prompt_tokens": 100, "completion_tokens": 40})

        return _subject_gen()


def test_judge_failure_preserves_subject_reply_and_reports_judge_model() -> None:
    admin_uid = "test_admin_vision_judge"
    fake_redis = _FakeRedis(admin_uid)
    subject_reply = "浅色木纹桌面，前景有带草莓与奶油的纸杯蛋糕，后方是白色键盘和黑色鼠标。"
    judge_err = RuntimeError("DashscopeException - Access denied (overdue-payment)")
    stub_client = _StubStreamClient(subject_text=subject_reply, judge_exc=judge_err)

    proxy_models: List[str] = []
    resolve_calls: List[tuple[str, Optional[str]]] = []
    persisted_caps: List[Any] = []

    @contextmanager
    def _fake_proxy_env(model_id: str):
        proxy_models.append(model_id)
        yield

    def _fake_resolve(model_id: str, *, byok_fallback_user_id: Optional[str] = None):
        resolve_calls.append((model_id, byok_fallback_user_id))
        return model_id, {}

    patches = {
        "redis_client_user": fake_redis,
        "ADMIN_USER_IDS": {admin_uid},
        "_llm_stream_client": stub_client,
        "FLOPS_ADMIN_VISION_TEST_IMAGE_URL": "https://example.invalid/test.jpeg",
        "FLOPS_VISION_TEST_USER_PROMPT": "请描述图片",
        "FLOPS_VISION_TEST_RUBRIC": "至少包含桌面与甜点或外设细节",
        "FLOPS_VISION_TEST_JUDGE_MODEL": "dashscope/qwen-plus",
        "_VISION_TEST_KINDS": frozenset({"image_understanding"}),
        "_admin_check_model_owner": lambda _m, _u: None,
        "_get_litellm_model_and_kwargs": _fake_resolve,
        "_temperature_kwargs": lambda _m, _t: {},
        "stream_extra_kwargs_for_usage": lambda _m: {},
        "thinking_kwargs_for_model": lambda _m: {},
        "thinking_kwargs_force": lambda _m, _mode: {},
        "thinking_kwargs_smart": lambda _m, **_kw: {},
        "supported_strengths_for_model": lambda _m: [],
        "_maybe_apply_dashscope_context_cache": lambda msgs, _m: msgs,
        "wire_assistant_messages_for_model": lambda _m, msgs: msgs,
        "materialize_image_urls_as_base64_for_model": lambda msgs, _m: msgs,
        "llm_proxy_env_for_model": _fake_proxy_env,
        "parse_usage_from_chunk_or_response": lambda _x: {},
        "extract_context_cache_stats_from_usage": lambda _x: {},
        "context_cache_effect_label": lambda _s, _a: "none",
        "_write_llm_request_log": lambda **_kw: None,
        "_persist_vision_capability": lambda *a, **kw: persisted_caps.append((a, kw)),
        "_vision_capability_skip_response": lambda kind, reason: {
            f"model_{kind}": {"persisted": False, "skip_reason": reason}
        },
    }

    with patch.multiple(admin_api, create=True, **patches):
        out = asyncio.run(
            admin_api._admin_vision_test_run_impl(
                body={
                    "model_id": "openai/gpt-6-luna",
                    "test_kind": "image_understanding",
                    "save_llm_logs": False,
                },
                user_id=admin_uid,
            )
        )

    assert out["ok"] is False
    assert out["pass"] is None
    assert out["judge"] is None
    assert "overdue-payment" in out["judge_error"]
    assert out["judge_model_logical"] == "dashscope/qwen-plus"
    assert out["subject_reply"] == subject_reply
    assert out["model_image_understanding"] == {"persisted": False, "skip_reason": "judge_failed"}
    assert persisted_caps == []
    # Both subject and judge calls entered llm_proxy_env_for_model and forwarded admin BYOK fallback.
    assert proxy_models == ["openai/gpt-6-luna", "dashscope/qwen-plus"]
    assert resolve_calls == [
        ("openai/gpt-6-luna", admin_uid),
        ("dashscope/qwen-plus", admin_uid),
    ]


def test_judge_success_uses_proxy_env_and_byok_fallback() -> None:
    admin_uid = "test_admin_vision_judge_ok"
    stub_client = _StubStreamClient(
        subject_text="",
        judge_text='{"pass": true, "reason": "准确识别了纸杯蛋糕、键盘与鼠标"}',
    )
    proxy_models: List[str] = []
    resolve_calls: List[tuple[str, Optional[str]]] = []

    @contextmanager
    def _fake_proxy_env(model_id: str):
        proxy_models.append(model_id)
        yield

    def _fake_resolve(model_id: str, *, byok_fallback_user_id: Optional[str] = None):
        resolve_calls.append((model_id, byok_fallback_user_id))
        return model_id, {}

    patches = {
        "_llm_stream_client": stub_client,
        "FLOPS_VISION_TEST_JUDGE_MODEL": "openrouter/qwen/qwen-plus",
        "_admin_check_model_owner": lambda _m, _u: None,
        "_get_litellm_model_and_kwargs": _fake_resolve,
        "_temperature_kwargs": lambda _m, _t: {},
        "stream_extra_kwargs_for_usage": lambda _m: {},
        "llm_proxy_env_for_model": _fake_proxy_env,
        "_write_llm_request_log": lambda **_kw: None,
    }

    with patch.multiple(admin_api, create=True, **patches):
        parsed = asyncio.run(
            admin_api._admin_run_vision_test_judge(
                "木纹桌面与纸杯蛋糕",
                "描述图片",
                "基准说明",
                admin_user_id=admin_uid,
            )
        )

    assert parsed["pass"] is True
    assert proxy_models == ["openrouter/qwen/qwen-plus"]
    assert resolve_calls == [("openrouter/qwen/qwen-plus", admin_uid)]
