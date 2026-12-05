"""Regression tests for read-only /meta & detail GET on X-research child conversations
while keeping all main-chat, model-select, and capability-test xAI restrictions strict.
"""
from __future__ import annotations

import base64
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import redis
from fastapi import HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.conversation_system.store import create_empty_conversation
from agent.llm_system import x_research, xai_auth
from agent.llm_system.auxiliary_model import get_litellm_api_key
from agent.llm_system.model_config import (
    get_conversation_model,
    set_conversation_model,
    set_user_selected_model,
)


def _ensure_disposable_dad_keys(tmp_path: Path) -> Path:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    (tmp_path / "dad2026_priv.pem").write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    (tmp_path / "dad2026_pub.pem").write_bytes(
        key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    return tmp_path


def _setup_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, uid: str):
    if "server" not in sys.modules:
        monkeypatch.setenv("FLOPS_DAD2026_KEY_DIR", str(_ensure_disposable_dad_keys(tmp_path)))
    import server
    from subsystems.auth_system.current_user import get_current_user_id

    backing = redis.Redis(db=7)
    monkeypatch.setenv("FLOPS_MEMORY_STEWARD", "0")
    monkeypatch.setattr(server, "_chatv2_shutdown_event", None)
    monkeypatch.setattr(server, "_video_preview_recover_pending_on_boot", lambda _: None)
    monkeypatch.setattr(server, "_suggest_conversation_title_sync", lambda *a, **kw: (False, "", None))
    monkeypatch.setattr(server.app.state, "redis_user", backing, raising=False)
    monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: uid)
    monkeypatch.setitem(server.app.dependency_overrides, get_current_user_id, lambda: uid)
    server.startup_event()
    return server, backing, TestClient(server.app)


def _seed_conversation(backing: Any, uid: str, cid: str, meta: dict[str, Any]) -> None:
    create_empty_conversation(backing, uid, cid, meta)
    backing.sadd(f"conversations:{uid}", cid)


def test_x_research_child_meta_and_detail_are_readable_while_chat_guards_stay_403(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    uid = "test-x-research-meta-user"
    server, backing, client = _setup_client(monkeypatch, tmp_path, uid)
    now = datetime.now(timezone.utc).isoformat()
    xai_model = f"{uid}:{x_research.MARKET_MODEL}"
    parent_id = "conv-parent-main-1"
    child_id = "conv-grok-child-1"
    non_research_xai_id = "conv-invalid-xai-1"

    _seed_conversation(backing, uid, parent_id, {
        "id": parent_id,
        "user_id": uid,
        "title": "Main Encrypted Parent",
        "created_at": now,
        "updated_at": now,
        "encrypted": True,
        "k_conv_blob": base64.b64encode(b"synthetic-parent-blob").decode(),
        "opened_tool_packages": [],
    })
    _seed_conversation(backing, uid, child_id, {
        "id": child_id,
        "user_id": uid,
        "title": "[encrypted title]",
        "title_ciphertext": base64.b64encode(b"synthetic-title-ct").decode(),
        "created_at": now,
        "updated_at": now,
        "opened_tool_packages": [],
        "model": xai_model,
        "purpose": "x_research",
        "subagent_kind": "grok",
        "subagent_track": "notify",
        "subagent_spawner_conversation_id": parent_id,
        "x_research_execution_status": "done",
        "encrypted": True,
        "k_conv_source": "parent_meta",
        "k_conv_parent": parent_id,
    })
    _seed_conversation(backing, uid, non_research_xai_id, {
        "id": non_research_xai_id,
        "user_id": uid,
        "title": "Illegal non-research xai conv",
        "created_at": now,
        "updated_at": now,
        "opened_tool_packages": [],
        "model": xai_model,
    })

    # 1) Read-only GET /meta on legitimate x_research child returns 200 (not 403)
    meta_res = client.get(f"/api/conversations/{child_id}/meta")
    assert meta_res.status_code == 200, meta_res.text
    meta_body = meta_res.json()
    assert meta_body["id"] == child_id
    assert meta_body["purpose"] == "x_research"
    assert meta_body["k_conv_parent"] == parent_id
    assert meta_body["k_conv_source"] == "parent_meta"
    assert meta_body["context_usage"]["selected_model_id"] == xai_model

    # 2) Read-only GET /{id} on legitimate x_research child returns 200 (not 403)
    detail_res = client.get(f"/api/conversations/{child_id}")
    assert detail_res.status_code == 200, detail_res.text
    detail_body = detail_res.json()
    assert detail_body["id"] == child_id
    assert detail_body["purpose"] == "x_research"
    assert detail_body["context_usage"]["selected_model_id"] == xai_model

    # 3) Encrypted-child k_conv upgrade succeeds and promotes to direct
    minted_blob = base64.b64encode(b"synthetic-direct-kconv-blob").decode()
    upgrade_res = client.post(
        f"/api/conversations/{child_id}/upgrade_encrypted_kconv",
        json={"k_conv_blob": minted_blob},
    )
    assert upgrade_res.status_code == 200, upgrade_res.text
    upgraded_raw = backing.get(f"conversation:{uid}:{child_id}")
    assert upgraded_raw is not None
    upgraded_meta = json.loads(upgraded_raw)
    assert upgraded_meta["k_conv_source"] == "direct"
    assert upgraded_meta["k_conv_blob"] == minted_blob

    # 4) Non-bypass verification: every main-chat, select, send_queue, compact, and capability-test guard stays 403
    bad_meta_res = client.get(f"/api/conversations/{non_research_xai_id}/meta")
    assert bad_meta_res.status_code == 403
    assert "X 信息研究 subagent" in bad_meta_res.json()["detail"]

    with pytest.raises(HTTPException) as exc_get_model:
        get_conversation_model(uid, {"model": xai_model})
    assert exc_get_model.value.status_code == 403

    with pytest.raises(HTTPException) as exc_select_user:
        set_user_selected_model(uid, xai_model)
    assert exc_select_user.value.status_code == 403

    with pytest.raises(HTTPException) as exc_select_conv:
        set_conversation_model(uid, parent_id, xai_model)
    assert exc_select_conv.value.status_code == 403

    with pytest.raises(HTTPException) as exc_litellm_key:
        get_litellm_api_key(xai_model)
    assert exc_litellm_key.value.status_code == 403

    select_http = client.post("/api/models/select", json={"model": xai_model})
    assert select_http.status_code == 403

    select_conv_http = client.post(
        "/api/models/select",
        json={"model": xai_model, "conversation_id": parent_id},
    )
    assert select_conv_http.status_code == 403

    send_queue_res = client.post(
        f"/api/conversations/{child_id}/send_queue",
        json={"message": "hello"},
    )
    assert send_queue_res.status_code == 403

    compact_res = client.post(f"/api/conversations/{child_id}/compact", json={})
    assert compact_res.status_code == 403

    # 5) xAI auth_only key check route stays functional
    with patch.object(xai_auth, "check_api_key", new=AsyncMock(return_value={"ok": True, "message": "ok"})) as mock_chk:
        test_res = client.post(
            "/api/models/provider_key/test",
            json={"provider": "xai", "api_key": "xai-synthetic-test-key", "mode": "auth_only"},
        )
        assert test_res.status_code == 200
        assert test_res.json()["ok"] is True
        mock_chk.assert_awaited_once_with("xai-synthetic-test-key")

    # Keep server reference alive cleanly
    assert server.app is not None
