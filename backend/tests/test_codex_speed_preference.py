"""Tests for Codex subscription speed_preference (Standard / Fast / Ultrafast)."""
from __future__ import annotations

import asyncio
import http.server
import json
import threading
import time
from typing import Any
from unittest.mock import patch

import pytest
import redis
from fastapi import HTTPException

from agent.conversation_system import durable_input, reply_recommendations, request_intent, run_thinking
from agent.llm_system import codex_catalog, codex_stream, codex_tokens, model_config, responses_backend
from agent.llm_system.responses_backend import ResponsesUpstreamError
from infra import redis_clients


@pytest.fixture(autouse=True)
def _sandbox_redis(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Any:
    sock = getattr(request.config, "_flops_test_redis_socket", None)
    assert sock, "TestSandbox unix socket is required"
    client = redis.Redis(unix_socket_path=sock, db=7, decode_responses=True)
    client.flushdb()
    monkeypatch.setattr(redis_clients, "redis_client_user", client)
    yield client
    client.flushdb()
    client.close()


def _seed_codex_user(
    user_id: str,
    models: list[dict[str, Any]],
    *,
    connected: bool = True,
    needs_reauth: bool = False,
) -> None:
    """Seed isolated synthetic Codex catalog record into TestSandbox Redis (no real credentials)."""
    raw, _ = codex_tokens.read(user_id, "credentials")
    if not connected:
        codex_tokens.compare_write(user_id, {"credentials": raw}, {"credentials": (None, None)})
        return
    record: dict[str, Any] = {
        "access_token": "synthetic-test-token",
        "expires_at": int(time.time()) + 3600,
        "needs_reauth": needs_reauth,
        "models": codex_catalog._parse_models({"models": models}),  # pyright: ignore[reportPrivateUsage]
        "models_at": int(time.time()),
        "catalog_schema_version": codex_catalog.CATALOG_SCHEMA_VERSION,
    }
    assert codex_tokens.compare_write(user_id, {"credentials": raw}, {"credentials": (record, None)})


def test_codex_catalog_parses_service_tiers_without_guessing() -> None:
    parsed = codex_catalog._parse_models({  # pyright: ignore[reportPrivateUsage]
        "models": [
            {
                "slug": "gpt-6.2-astra",
                "display_name": "GPT-6.2 Astra",
                "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "ultra"}],
                "default_reasoning_level": "medium",
                "service_tiers": [
                    {"id": "priority", "name": "Fast", "description": "2x speed"},
                    {"id": "ultrafast", "name": "Ultrafast", "description": "4.5x speed"},
                    {"id": "flex", "name": "Flex", "description": "API only"},
                    {"id": "unknown-tier", "name": "Unknown", "description": "ignore"},
                ],
            },
            {
                "slug": "gpt-6.3-astra",
                "display_name": "GPT-6.3 Astra",
                "supported_reasoning_levels": [{"effort": "high"}, {"effort": "ultra"}],
                "additional_speed_tiers": ["fast"],  # deprecated alone: must NOT guess entitlement
            },
            {
                "slug": "gpt-6.1-sol",
                "display_name": "GPT-6.1 Sol",
                "supported_reasoning_levels": [],  # speed-only model (no reasoning levels)
                "service_tiers": [{"id": "priority", "name": "Fast", "description": "2x speed"}],
            },
        ],
    })
    by_slug = {m["slug"]: m for m in parsed}
    assert [t["id"] for t in by_slug["gpt-6.2-astra"]["service_tiers"]] == ["priority", "ultrafast"]
    # Deprecated additional_speed_tiers and reasoning 'ultra' must not produce speed modes
    assert by_slug["gpt-6.3-astra"]["service_tiers"] == []
    assert [t["id"] for t in by_slug["gpt-6.1-sol"]["service_tiers"]] == ["priority"]


def test_models_config_emits_owner_scoped_model_speed_modes() -> None:
    _seed_codex_user(
        "user_speed_a",
        [
            {
                "slug": "gpt-6.2-astra",
                "display_name": "GPT-6.2 Astra",
                "supported_reasoning_levels": [{"effort": "medium"}],
                "service_tiers": [
                    {"id": "priority", "name": "Fast"},
                    {"id": "ultrafast", "name": "Ultrafast"},
                ],
            },
            {
                "slug": "gpt-6-luna",
                "display_name": "GPT-6 Luna",
                "supported_reasoning_levels": [{"effort": "medium"}],
                "service_tiers": [],
            },
        ],
    )
    _seed_codex_user(
        "user_speed_b",
        [
            {
                "slug": "gpt-6.2-astra",
                "display_name": "GPT-6.2 Astra",
                "supported_reasoning_levels": [{"effort": "medium"}],
                "service_tiers": [{"id": "priority", "name": "Fast"}],
            },
        ],
    )

    cfg_a = model_config.get_model_config_payload("user_speed_a")
    cfg_b = model_config.get_model_config_payload("user_speed_b")

    assert cfg_a["model_speed_modes"] == {
        "user_speed_a:codex/gpt-6.2-astra": ["fast", "ultrafast"],
    }
    assert cfg_b["model_speed_modes"] == {
        "user_speed_b:codex/gpt-6.2-astra": ["fast"],
    }
    # Owner isolation: user_speed_b never sees user_speed_a's ultrafast entitlement
    assert "user_speed_a:codex/gpt-6.2-astra" not in cfg_b["model_speed_modes"]
    # Model with empty service_tiers is not advertised with any accelerated mode
    assert "user_speed_a:codex/gpt-6-luna" not in cfg_a["model_speed_modes"]


def test_resolve_speed_preference_rejects_invalid_owner_provider_and_revoked() -> None:
    _seed_codex_user(
        "owner_a",
        [
            {
                "slug": "gpt-6.2-sol",
                "display_name": "GPT-6.2 Sol",
                "service_tiers": [{"id": "priority", "name": "Fast"}],
            },
        ],
    )
    model_a = "owner_a:codex/gpt-6.2-sol"

    # Standard / omitted / empty -> wire None (works for all clients & providers)
    assert codex_catalog.resolve_speed_preference("owner_a", model_a, None) == ("standard", None)
    assert codex_catalog.resolve_speed_preference("owner_a", model_a, "") == ("standard", None)
    assert codex_catalog.resolve_speed_preference("owner_a", model_a, "standard") == ("standard", None)
    assert codex_catalog.resolve_speed_preference("owner_a", "flops_official:deepseek/deepseek-chat", None) == ("standard", None)
    assert codex_catalog.resolve_speed_preference("owner_a", "flops_official:deepseek/deepseek-chat", "standard") == ("standard", None)

    # Supported Fast -> wire 'priority'
    assert codex_catalog.resolve_speed_preference("owner_a", model_a, "fast") == ("fast", "priority")

    # Unsupported tier (ultrafast not in owner_a's catalog for gpt-6.2-sol) -> explicit 400
    with pytest.raises(codex_catalog.SpeedPreferenceError) as exc_unsupported:
        codex_catalog.resolve_speed_preference("owner_a", model_a, "ultrafast")
    assert exc_unsupported.value.status_code == 400
    assert exc_unsupported.value.code == "speed_preference_unsupported_model"

    # Invalid values (including reasoning 'ultra' and raw wire 'priority') -> explicit 400
    for bad in ("ultra", "priority", "flex", "turbo", 123, True):
        with pytest.raises(codex_catalog.SpeedPreferenceError) as exc_bad:
            codex_catalog.resolve_speed_preference("owner_a", model_a, bad)
        assert exc_bad.value.status_code == 400
        assert exc_bad.value.code == "invalid_speed_preference"

    # Non-Codex provider -> explicit 400
    for other_model in (
        "owner_a:siwc/gpt-6.2-sol",
        "flops_official:deepseek/deepseek-chat",
        "flops_official:openrouter/openai/gpt-5.3-codex",
    ):
        with pytest.raises(codex_catalog.SpeedPreferenceError) as exc_prov:
            codex_catalog.resolve_speed_preference("owner_a", other_model, "fast")
        assert exc_prov.value.status_code == 400
        assert exc_prov.value.code == "speed_preference_unsupported_provider"

    # Owner mismatch -> explicit 403
    with pytest.raises(codex_catalog.SpeedPreferenceError) as exc_owner:
        codex_catalog.resolve_speed_preference("owner_b", model_a, "fast")
    assert exc_owner.value.status_code == 403
    assert exc_owner.value.code == "speed_preference_owner_mismatch"

    # Codex auth expired / needs_reauth -> explicit 400
    _seed_codex_user(
        "owner_a",
        [{"slug": "gpt-6.2-sol", "service_tiers": [{"id": "priority", "name": "Fast"}]}],
        needs_reauth=True,
    )
    with pytest.raises(codex_catalog.SpeedPreferenceError) as exc_auth:
        codex_catalog.resolve_speed_preference("owner_a", model_a, "fast")
    assert exc_auth.value.status_code == 400
    assert exc_auth.value.code == "speed_preference_codex_disconnected"


def test_local_http_fixture_captures_wire_json_and_routing_hint_headers() -> None:
    """Real local HTTP server verifies exact wire JSON & HTTP headers for standard / fast / ultrafast."""
    captured: list[dict[str, Any]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length).decode("utf-8")
            captured.append({
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "json": json.loads(raw),
            })
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            done_event = {
                "type": "response.completed",
                "response": {
                    "id": "resp_test_1",
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "id": "msg_1",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "ok"}],
                        }
                    ],
                    "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
                },
            }
            self.wfile.write(f"data: {json.dumps(done_event)}\n\n".encode("utf-8"))
            self.wfile.flush()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        from dataclasses import replace

        local_cfg = replace(
            codex_stream.CODEX_BACKEND_CONFIG,
            base_url=f"http://127.0.0.1:{port}",
            use_proxy=False,
        )
        cache_key = codex_stream.session_cache_key("u_wire", "c_wire")

        async def _send(extra_kwargs: dict[str, Any]) -> None:
            body = {
                "model": "gpt-6.2-astra",
                "messages": [{"role": "user", "content": "hi"}],
                "prompt_cache_key": cache_key,
                **extra_kwargs,
            }
            payload, _ = responses_backend.build_responses_payload(body, local_cfg)
            async for _ in responses_backend.iter_responses_events(payload, "synthetic-token", local_cfg):
                pass

        asyncio.run(_send({}))
        asyncio.run(_send({"service_tier": "priority"}))
        asyncio.run(_send({"service_tier": "ultrafast"}))

        assert len(captured) == 3

        # 1) Standard: NO service_tier in JSON, NO x-codex-routing-hint header, Flops UA intact
        std = captured[0]
        assert "service_tier" not in std["json"]
        assert "x-codex-routing-hint" not in std["headers"]
        assert std["headers"]["user-agent"].startswith("Flops/")
        assert std["headers"]["originator"] == "flops"
        assert std["headers"]["session-id"] == cache_key

        # 2) Fast: service_tier == 'priority' + x-codex-routing-hint == 'model=gpt-6.2-astra;tier=priority'
        fast = captured[1]
        assert fast["json"]["service_tier"] == "priority"
        assert fast["headers"]["x-codex-routing-hint"] == "model=gpt-6.2-astra;tier=priority"
        assert fast["headers"]["user-agent"].startswith("Flops/")
        assert fast["headers"]["originator"] == "flops"

        # 3) Ultrafast: service_tier == 'ultrafast' + x-codex-routing-hint == 'model=gpt-6.2-astra;tier=ultrafast'
        ultra = captured[2]
        assert ultra["json"]["service_tier"] == "ultrafast"
        assert ultra["headers"]["x-codex-routing-hint"] == "model=gpt-6.2-astra;tier=ultrafast"
        assert ultra["headers"]["user-agent"].startswith("Flops/")
        assert ultra["headers"]["originator"] == "flops"
    finally:
        server.shutdown()
        server.server_close()


def test_codex_stream_rejects_unrecognized_wire_service_tier() -> None:
    body = {
        "model": "gpt-6.2-astra",
        "messages": [{"role": "user", "content": "hi"}],
        "service_tier": "turbo",
    }
    with pytest.raises(ResponsesUpstreamError) as exc:
        responses_backend.build_responses_payload(body, codex_stream.CODEX_BACKEND_CONFIG)
    assert exc.value.status_code == 400


def test_run_thinking_freezes_speed_and_preserves_legacy_compatibility() -> None:
    _seed_codex_user(
        "owner_freeze",
        [
            {
                "slug": "gpt-6.2-astra",
                "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "high"}],
                "default_reasoning_level": "medium",
                "service_tiers": [
                    {"id": "priority", "name": "Fast"},
                    {"id": "ultrafast", "name": "Ultrafast"},
                ],
            },
        ],
    )
    model = "owner_freeze:codex/gpt-6.2-astra"

    # Standard omits speed keys in dump for backward compatibility
    sel_std = run_thinking.capture(model, {"thinking_strength": "high"}, input_id="m1", user_id="owner_freeze")
    dumped_std = sel_std.dump()
    assert "speed_preference" not in dumped_std
    assert "service_tier" not in dumped_std
    assert sel_std.speed_kwargs() == {}
    loaded_legacy = run_thinking.ThinkingSelection.load(dumped_std)
    assert loaded_legacy is not None
    assert loaded_legacy.speed_preference == "standard"
    assert loaded_legacy.service_tier is None

    # Fast / Ultrafast freeze cleanly and keep thinking kwargs pure
    sel_fast = run_thinking.capture(
        model,
        {"thinking_strength": "high", "speed_preference": "fast"},
        input_id="m2",
        user_id="owner_freeze",
    )
    assert sel_fast.kwargs() == {"reasoning_effort": "high", "reasoning_summary": "auto"}
    assert sel_fast.speed_kwargs() == {"service_tier": "priority"}
    dumped_fast = sel_fast.dump()
    assert dumped_fast["speed_preference"] == "fast"
    assert dumped_fast["service_tier"] == "priority"
    restored_fast = run_thinking.ThinkingSelection.load(dumped_fast)
    assert restored_fast == sel_fast

    sel_ultra = run_thinking.capture(
        model,
        {"speed_preference": "ultrafast"},
        input_id="m3",
        user_id="owner_freeze",
    )
    assert sel_ultra.speed_kwargs() == {"service_tier": "ultrafast"}
    assert run_thinking.ThinkingSelection.load(sel_ultra.dump()) == sel_ultra

    # Tampered/mismatched speed/tier pair is rejected on load
    assert run_thinking.ThinkingSelection.load({**dumped_fast, "service_tier": "ultrafast"}) is None
    assert run_thinking.ThinkingSelection.load({**dumped_std, "service_tier": "priority"}) is None


def test_request_intent_and_background_trigger_and_auxiliary_isolation() -> None:
    # Old client (no speed_preference) validates cleanly
    req_old = request_intent.parse_chat_request({"message": "hello"}, device_header=None)
    req_old.validate()
    assert req_old.speed_preference is None

    # Standard validates cleanly
    req_std = request_intent.parse_chat_request({"message": "hello", "speed_preference": "standard"}, device_header=None)
    req_std.validate()
    assert req_std.speed_preference is None

    # Background trigger rejects accelerated speed_preference
    req_bg = request_intent.parse_chat_request(
        {"background_trigger": True, "speed_preference": "fast"},
        device_header=None,
    )
    with pytest.raises(HTTPException) as exc_bg:
        req_bg.validate()
    assert exc_bg.value.status_code == 400

    # Invalid type rejected at validate()
    req_bad = request_intent.parse_chat_request({"message": "hello", "speed_preference": 42}, device_header=None)
    with pytest.raises(HTTPException) as exc_bad:
        req_bad.validate()
    assert exc_bad.value.status_code == 400

    # Reply recommendations strip service_tier so auxiliary calls never inherit speed
    rec_req = reply_recommendations.build_request(
        {
            "model": "openai/gpt-6.2-astra",
            "messages": [{"role": "user", "content": "hi"}],
            "service_tier": "ultrafast",
            "flops_backend": "codex",
        },
        {"role": "assistant", "content": "hello"},
        "owner:codex/gpt-6.2-astra",
        0,
    )
    assert "service_tier" not in rec_req


def test_durable_input_fingerprint_and_queue_resume_revocation() -> None:
    # Verify durable_input identity treats omitted vs explicit 'standard' equivalently,
    # while 'fast' is distinct identity.
    base_msg = {"role": "user", "content": "run tests", "metadata": {}}
    std_msg = {"role": "user", "content": "run tests", "metadata": {"speed_preference": "standard"}}
    fast_msg = {"role": "user", "content": "run tests", "metadata": {"speed_preference": "fast"}}

    def _identity(msg: dict[str, Any]) -> dict[str, Any]:
        ident = {k: v for k, v in msg.items() if k not in ("metadata", "_expected_agent_binding")}
        ident["metadata"] = {
            k: v
            for k, v in (msg.get("metadata") or {}).items()
            if k not in ("timestamp", "device_id", "origin_device_id", "supersede_suspension", "thinking_selection")
            and not (k == "thinking_strength" and not v)
            and not (k == "speed_preference" and (not v or (isinstance(v, str) and v.strip().lower() == "standard")))
        }
        return ident

    assert durable_input.fingerprint(_identity(base_msg)) == durable_input.fingerprint(_identity(std_msg))
    assert durable_input.fingerprint(_identity(base_msg)) != durable_input.fingerprint(_identity(fast_msg))

    # Simulate revocation between capture (queued/suspended) and execution:
    _seed_codex_user(
        "owner_rev",
        [
            {
                "slug": "gpt-6.2-astra",
                "service_tiers": [
                    {"id": "priority", "name": "Fast"},
                    {"id": "ultrafast", "name": "Ultrafast"},
                ],
            },
        ],
    )
    model = "owner_rev:codex/gpt-6.2-astra"
    frozen = run_thinking.capture(model, {"speed_preference": "ultrafast"}, input_id="q1", user_id="owner_rev")
    assert frozen.service_tier == "ultrafast"

    # Catalog updates and removes ultrafast before execution
    _seed_codex_user(
        "owner_rev",
        [
            {
                "slug": "gpt-6.2-astra",
                "service_tiers": [{"id": "priority", "name": "Fast"}],
            },
        ],
    )
    with pytest.raises(codex_catalog.SpeedPreferenceError) as exc_revoked:
        codex_catalog.resolve_speed_preference("owner_rev", model, frozen.speed_preference)
    assert exc_revoked.value.status_code == 400
    assert exc_revoked.value.code == "speed_preference_unsupported_model"


def test_server_enqueue_and_run_store_restore_freeze_speed_preference() -> None:
    """Verify server enqueue validation, SQLite freezing, RunStore checkpoint, and restore across resume."""
    import server
    from agent.conversation_system.chatv2_state_impl import ChatV2RunStore
    from agent.conversation_system.data import conversation as conv_data, inbound
    from infra import redis_clients

    uid = "user_srv_speed"
    cid = "conv_srv_speed_1"
    _seed_codex_user(
        uid,
        [
            {
                "slug": "gpt-6.2-astra",
                "display_name": "GPT-6.2 Astra",
                "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "high"}],
                "default_reasoning_level": "medium",
                "service_tiers": [
                    {"id": "priority", "name": "Fast"},
                    {"id": "ultrafast", "name": "Ultrafast"},
                ],
            },
            {
                "slug": "gpt-6-luna",
                "display_name": "GPT-6 Luna",
                "supported_reasoning_levels": [{"effort": "medium"}],
                "service_tiers": [],
            },
        ],
    )
    codex_model = f"{uid}:codex/gpt-6.2-astra"
    assert redis_clients.redis_client_user is not None
    server.redis_client_user = redis_clients.redis_client_user
    conv_data.save_conversation({"id": cid, "user_id": uid, "title": "speed test", "model": codex_model, "encrypted": False})
    redis_clients.redis_client_user.set(
        f"conversation:{uid}:{cid}",
        json.dumps({"id": cid, "user_id": uid, "model": codex_model, "encrypted": False}),
    )

    # 1) Supported speed_preference='fast' enqueues cleanly and freezes ThinkingSelection
    with patch.object(server, "_spawn_send_queue_drain_run", return_value=None):
        accepted = asyncio.run(
            server._enqueue_send_message_internal(  # pyright: ignore[reportPrivateUsage]
                cid,
                {"client_msg_id": "mid_fast_1", "message": "hello fast", "speed_preference": "fast"},
                uid,
                None,
                from_chat_stream=True,
            )
        )
    assert accepted["ok"] is True
    pending = inbound.pending(uid, cid)
    assert len(pending) == 1
    meta = pending[0]["metadata"]
    assert meta["speed_preference"] == "fast"
    frozen = run_thinking.ThinkingSelection.load(meta[run_thinking.FIELD])
    assert frozen is not None
    assert frozen.speed_preference == "fast"
    assert frozen.service_tier == "priority"
    assert frozen.model == codex_model

    # 2) RunStore checkpoint & restore preserves speed_preference / service_tier across resume
    store = ChatV2RunStore(redis_clients.redis_client_user)
    run_id = "run_speed_resume_1"
    store.create_run(run_id, uid, cid)
    store.save_thinking_selection(run_id, uid, cid, frozen.dump())
    restored, source = run_thinking.restore(
        store=store,
        user_id=uid,
        conversation_id=cid,
        run_id=run_id,
        messages=[],
        marker=None,
    )
    assert source == "run_snapshot"
    assert restored is not None
    assert restored.speed_preference == "fast"
    assert restored.service_tier == "priority"

    # 3) Switching conversation model to gpt-6-luna (no service_tiers) rejects accelerated enqueue with HTTP 400
    luna_model = f"{uid}:codex/gpt-6-luna"
    conv_data.save_conversation({"id": cid, "user_id": uid, "title": "speed test", "model": luna_model, "encrypted": False})
    redis_clients.redis_client_user.set(
        f"conversation:{uid}:{cid}",
        json.dumps({"id": cid, "user_id": uid, "model": luna_model, "encrypted": False}),
    )
    with pytest.raises(HTTPException) as exc_luna:
        asyncio.run(
            server._enqueue_send_message_internal(  # pyright: ignore[reportPrivateUsage]
                cid,
                {"client_msg_id": "mid_bad_luna", "message": "should reject", "speed_preference": "fast"},
                uid,
                None,
                from_chat_stream=True,
            )
        )
    assert exc_luna.value.status_code == 400
    assert "speed_preference_unsupported_model" in str(exc_luna.value.detail)

    # 4) Old client without speed_preference still enqueues cleanly on gpt-6-luna
    with patch.object(server, "_spawn_send_queue_drain_run", return_value=None):
        accepted_old = asyncio.run(
            server._enqueue_send_message_internal(  # pyright: ignore[reportPrivateUsage]
                cid,
                {"client_msg_id": "mid_old_luna", "message": "old client"},
                uid,
                None,
                from_chat_stream=True,
            )
        )
    assert accepted_old["ok"] is True


def test_codex_catalog_schema_version_owner_override_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    import config as _config

    monkeypatch.setattr(
        _config,
        "CODEX_CATALOG_SCHEMA_VERSION_BY_OWNER",
        {
            "test-owner-override": " 0.177.4 ",
            "test-owner-invalid": "0.177.4-beta",
            "test-owner-badtype": 177,
            codex_catalog.OFFICIAL_OWNER: "0.999.0",
        },
        raising=False,
    )
    assert codex_catalog.catalog_schema_version("test-owner-override") == "0.177.4"
    assert codex_catalog.catalog_schema_version("test-owner-unlisted") == codex_catalog.CATALOG_SCHEMA_VERSION
    assert codex_catalog.catalog_schema_version("test-owner-invalid") == codex_catalog.CATALOG_SCHEMA_VERSION
    assert codex_catalog.catalog_schema_version("test-owner-badtype") == codex_catalog.CATALOG_SCHEMA_VERSION
    assert codex_catalog.catalog_schema_version(codex_catalog.OFFICIAL_OWNER) == codex_catalog.CATALOG_SCHEMA_VERSION
    assert codex_catalog.catalog_schema_version("") == codex_catalog.CATALOG_SCHEMA_VERSION

