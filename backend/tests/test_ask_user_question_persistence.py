"""ask_user_question 自定义答案持久化、SSE 续起回执与加密恢复端到端回归测试。

使用 conftest.py 的隔离 SQLite/Redis TestSandbox，驱动真实 FastAPI ASGI 接口：
1. /api/conversations/{cid}/chat_v2 触发 ask_user_question 挂起
2. /api/conversations/{cid}/ask/answer 提交自定义答案「谁」
3. 验证续起 SSE 推回 tool_result(resumed=True, tool_call_id, result.answers)
4. 验证 GET /api/conversations/{cid} 持久化 tool 消息包含完整自定义答案（不丢不改）
5. 验证加密会话消息存储加密/解密往返完整保留自定义答案且不泄露明文
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any, Dict, List

import pytest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from server_golden_harness import DEVICE_ID, _ScriptedLLM, _chunk, _tc


def _parse_sse_frames(text: str) -> List[Dict[str, Any]]:
    frames: List[Dict[str, Any]] = []
    for line in text.splitlines():
        if not line.startswith("data: "):
            continue
        payload = line[len("data: "):].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
            if isinstance(obj, dict):
                frames.append(obj)
        except Exception:
            pass
    return frames


def test_ask_user_question_custom_answer_persisted_and_emitted_on_resume(monkeypatch):
    import httpx
    import redis as _redis
    import server
    from agent.llm_system import user_provider_keys as _upk
    from agent.tools import chat_dispatch
    from agent.conversation_system import flops_runner
    from subsystems.user_system import user_apis as _uapis

    monkeypatch.setattr(server, "SUSPEND_RESUME_USER_INPUT", True)
    monkeypatch.setattr(flops_runner, "SUSPEND_RESUME_USER_INPUT", True)

    test_user = "ask_custom_answer_persist_test_user"
    custom_answer = [{"header": "自定义测试", "question": "你今天想喝什么?", "answer": "谁"}]
    ask_args = json.dumps(
        {
            "questions": [
                {
                    "header": "自定义测试",
                    "question": "你今天想喝什么?",
                    "options": [
                        {"label": "咖啡", "description": "选择这个预设答案。"},
                        {"label": "茶", "description": "也可以在其他里输入自己的答案。"},
                    ],
                }
            ]
        },
        ensure_ascii=False,
    )
    llm = _ScriptedLLM([
        [_chunk(tool_calls=[_tc(0, "call_custom_1", "ask_user_question", ask_args)])],
        [_chunk(content="收到，你自定义回答了「谁」。")],
    ])

    async def _run() -> None:
        server.app.state.redis_user = _redis.Redis(
            host=os.getenv("FLOWSYS_REDIS_HOST", _uapis.REDIS_HOST),
            port=int(os.getenv("FLOWSYS_REDIS_PORT", _uapis.REDIS_PORT)),
            db=int(os.getenv("FLOWSYS_REDIS_DB", _uapis.REDIS_USER_DB)),
            decode_responses=False,
        )
        monkeypatch.setattr(server, "_video_preview_recover_pending_on_boot", lambda _r: None)
        server.startup_event()
        _upk.set_user_provider_key(test_user, "deepseek", "sk-ask-custom-test-fake")
        monkeypatch.setattr(server, "_suggest_conversation_title_sync", lambda *a, **k: (False, "", None))
        monkeypatch.setattr(chat_dispatch, "_llm_stream_client", llm)
        orig_override = server.app.dependency_overrides.get(server.get_current_user_id)
        server.app.dependency_overrides[server.get_current_user_id] = lambda: test_user
        try:
            transport = httpx.ASGITransport(app=server.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                c_res = await client.post("/api/conversations", json={"title": "Ask Custom Test"})
                assert c_res.status_code == 200, c_res.text
                cid = c_res.json()["id"]
                llm.run_ctx = {"server": server, "user_id": test_user, "conversation_id": cid}

                # 1) Turn 1: suspend on ask_user_question
                r1 = await client.post(
                    f"/api/conversations/{cid}/chat_v2",
                    json={"message": "再问一个问题，我试试自定义回答", "model": "deepseek-chat"},
                    headers={"X-Flops-Device-Id": DEVICE_ID},
                )
                assert r1.status_code == 200, r1.text
                frames1 = _parse_sse_frames(r1.text)
                assert any(f.get("type") == "suspended_awaiting_user" for f in frames1), frames1

                # 2) Submit custom answer 「谁」
                ans_res = await client.post(
                    f"/api/conversations/{cid}/ask/answer",
                    json={"answers": custom_answer},
                    headers={"X-Flops-Device-Id": DEVICE_ID},
                )
                assert ans_res.status_code == 200, ans_res.text
                assert ans_res.json().get("status") == "answered"

                # 3) Wait for resume run to finish and check persisted history + resume SSE frames
                conv_data: Dict[str, Any] = {}
                resume_run_id = ""
                for _ in range(60):
                    await asyncio.sleep(0.05)
                    g = await client.get(f"/api/conversations/{cid}")
                    assert g.status_code == 200
                    conv_data = g.json()
                    if not resume_run_id:
                        resume_run_id = str(conv_data.get("active_chat_v2_run_id") or "")
                    msgs = conv_data.get("messages") or []
                    if any(
                        m.get("role") == "assistant" and "收到" in str(m.get("content") or "")
                        for m in msgs
                    ):
                        break

                msgs = conv_data.get("messages") or []
                tool_msgs = [m for m in msgs if m.get("role") == "tool" and m.get("tool_call_id") == "call_custom_1"]
                assert len(tool_msgs) == 1, f"Expected 1 persisted tool msg, got {tool_msgs}"
                tool_payload = json.loads(tool_msgs[0]["content"])
                assert tool_payload["status"] == "answered"
                assert tool_payload["success"] is True
                assert tool_payload["answers"] == custom_answer

                # Verify SSE replay of resume run includes tool_result(resumed=True, answers=custom_answer)
                runs = [
                    str(m.get("run_id") or "")
                    for m in msgs
                    if m.get("role") == "assistant" and m.get("run_id")
                ]
                rid_to_check = resume_run_id or (runs[-1] if runs else "")
                if rid_to_check:
                    replay_res = await client.post(
                        f"/api/conversations/{cid}/chat_v2",
                        json={"subscribe_only": True, "run_id": rid_to_check, "replay_from": 0},
                        headers={"X-Flops-Device-Id": DEVICE_ID},
                    )
                    assert replay_res.status_code == 200
                    replay_frames = _parse_sse_frames(replay_res.text)
                    resumed_tr = [
                        f for f in replay_frames
                        if f.get("type") == "tool_result"
                        and f.get("resumed") is True
                        and f.get("tool_call_id") == "call_custom_1"
                    ]
                    assert len(resumed_tr) == 1, replay_frames
                    assert resumed_tr[0]["result"]["answers"] == custom_answer
        finally:
            if orig_override is None:
                server.app.dependency_overrides.pop(server.get_current_user_id, None)
            else:
                server.app.dependency_overrides[server.get_current_user_id] = orig_override

    asyncio.run(_run())


def test_ask_user_question_custom_answer_encrypted_storage_roundtrip():
    from agent.conversation_system.message_crypto import (
        decrypt_message_for_use,
        encrypt_message_for_storage,
    )

    k_conv = os.urandom(32)
    payload = {
        "success": True,
        "status": "answered",
        "questions": [{"header": "自定义测试", "question": "你今天想喝什么?", "options": ["咖啡", "茶"]}],
        "answers": [{"header": "自定义测试", "question": "你今天想喝什么?", "answer": "谁"}],
    }
    plain_msg = {
        "role": "tool",
        "tool_call_id": "call_enc_ask_1",
        "content": json.dumps(payload, ensure_ascii=False),
    }
    stored = encrypt_message_for_storage(plain_msg, k_conv)
    assert "content_ciphertext" in stored and stored["content_ciphertext"]
    assert "谁" not in json.dumps(stored, ensure_ascii=False)
    assert stored["role"] == "tool"
    assert stored["tool_call_id"] == "call_enc_ask_1"

    restored = decrypt_message_for_use(stored, k_conv)
    assert isinstance(restored["content"], str)
    parsed = json.loads(restored["content"])
    assert parsed["status"] == "answered"
    assert parsed["answers"] == payload["answers"]
