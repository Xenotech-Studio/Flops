"""执行 server.py 中实际队列入口函数，隔离应用启动与外部服务。"""
import ast
import asyncio
import base64
from datetime import datetime
import json
import logging
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Optional

from fastapi import Depends, Header, HTTPException
import pytest

from agent.conversation_system.message_crypto import decrypt_message_for_use
from agent.conversation_system.message_normalize import (
    _client_chat_message_nonempty,
    _extract_flops_refs_from_request_body,
    _normalize_client_chat_message,
)


@pytest.fixture(autouse=True)
def enable_refs_encryption_in_tests(monkeypatch):
    from agent.conversation_system import message_crypto
    monkeypatch.setattr(message_crypto, "FLOPS_REFS_ENCRYPTION_WRITES_ENABLED", True)


KEY = b"q" * 32
REF = {"key": "source", "kind": "flowdoc_full", "title": "私有标题", "mention_text": "@私有标题"}


@pytest.fixture
def queue_api():
    from infra.device_attribution import sanitize_device_id
    from agent.conversation_system import conversation_refs
    # 不 import server（那会启动整组基础设施）；编译原文件的真实函数体，无测试副本。
    path = Path(__file__).resolve().parents[2] / "server.py"
    tree = ast.parse(path.read_text())
    names = {"_resolve_kconv_for_queue", "enqueue_send_message"}
    nodes = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names]
    for node in nodes:
        node.decorator_list = []
    import typing
    scope = dict(Any=Any, Dict=Dict, Optional=Optional, cast=typing.cast, Depends=Depends, Header=Header,
                 HTTPException=HTTPException, get_current_user_id=lambda: "u", base64=base64, json=json,
                 datetime=datetime, asyncio=asyncio, logging=logging, TRANSPORT_KEY=object(),
                 decrypt_with_transport_priv=lambda *args: KEY,
                 _normalize_client_chat_message=_normalize_client_chat_message,
                 _extract_flops_refs_from_request_body=_extract_flops_refs_from_request_body,
                 _client_chat_message_nonempty=_client_chat_message_nonempty,
                 _conversation_refs=conversation_refs,
                 runtime=SimpleNamespace(active_run=lambda *args, **kwargs: object()))
    from agent.conversation_system.data import inbound
    from agent.conversation_system.message_crypto import encrypt_message_for_storage
    def receive(uid, cid, mid, item, key):
        stored = encrypt_message_for_storage(item,key) if key else item
        scope["push_send_queue_item"](scope["redis_client_user"],uid,cid,stored)
        return {"client_msg_id":mid,"state":"pending"}
    scope.update(uuid=uuid, _inbound=inbound, _durable_input=SimpleNamespace(receive=receive), sanitize_device_id=sanitize_device_id)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), scope)
    return scope


@pytest.mark.parametrize("encrypted", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
def test_queue_preserves_plain_policy_and_encrypts_refs_for_encrypted_conversations(queue_api, encrypted, enabled, monkeypatch):
    from agent.conversation_system import message_crypto
    monkeypatch.setattr(message_crypto, "FLOPS_REFS_ENCRYPTION_WRITES_ENABLED", enabled)
    queue_api["redis_client_user"] = SimpleNamespace(get=lambda key: json.dumps({"encrypted": encrypted}))
    stored_items = []
    queue_api["push_send_queue_item"] = lambda r, u, c, item: stored_items.append(item) or "queued"
    body = {"message": "请读", "flops_refs": [REF], "k_conv_wire": base64.b64encode(b"wire").decode()}
    result = asyncio.run(queue_api["enqueue_send_message"]("c", body, "u", None))
    assert result["ok"] and len(stored_items) == 1
    item = stored_items[0]
    assert ("flops_refs_ciphertext" in item["metadata"]) == (encrypted and enabled)
    if encrypted:
        if enabled:
            assert "flops_refs" not in item["metadata"]
            assert "私有标题" not in json.dumps(item, ensure_ascii=False)
        item = decrypt_message_for_use(item, KEY)
    assert item["metadata"]["flops_refs"][0]["title"] == REF["title"]


@pytest.mark.parametrize("raw,status", [(None, 404), ("not-json", 503), ("[]", 503), ("{\"encrypted\":true}", 400)])
def test_queue_refuses_unknown_state_or_missing_key_before_writing(queue_api, raw, status):
    queue_api["redis_client_user"] = SimpleNamespace(get=lambda key: raw)
    writes = []
    queue_api["push_send_queue_item"] = lambda *args: writes.append(args)
    with pytest.raises(HTTPException) as error:
        asyncio.run(queue_api["enqueue_send_message"]("c", {"message": "q", "flops_refs": [REF]}, "u", None))
    assert error.value.status_code == status
    assert writes == []


def test_queue_does_not_downgrade_to_plain_on_storage_failure(queue_api):
    def failing_get(key):
        raise RuntimeError("storage offline")
    queue_api["redis_client_user"] = SimpleNamespace(get=failing_get)
    with pytest.raises(HTTPException) as error:
        queue_api["_resolve_kconv_for_queue"]({}, "u", "c")
    assert error.value.status_code == 503
