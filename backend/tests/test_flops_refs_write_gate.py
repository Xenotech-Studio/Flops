"""Ref 加密写入开关：2026-10-07 起默认开启；关闭态（回滚路径）保持旧明文写入，
已有 Ref 密文覆盖与 fork 不能降级。"""
from copy import deepcopy
from types import SimpleNamespace
import uuid

import pytest

from agent.conversation_system import message_crypto as crypto

KEY = b'w' * 32
REFS = [{"key": "private", "title": "私有", "mention_text": "@私有"}]


def test_default_gate_is_open():
    assert crypto.FLOPS_REFS_ENCRYPTION_WRITES_ENABLED is True


def test_closed_gate_preserves_legacy_refs(monkeypatch):
    monkeypatch.setattr(crypto, "FLOPS_REFS_ENCRYPTION_WRITES_ENABLED", False)
    msg = {"content": "hello", "metadata": {"flops_refs": deepcopy(REFS)}}
    stored = crypto.encrypt_message_for_storage(msg, KEY)
    assert stored["metadata"] == msg["metadata"]
    assert "content_ciphertext" in stored and "content" not in stored
    assert crypto.decrypt_message_for_use(stored, KEY) == msg


@pytest.mark.parametrize('refs', [REFS, []])
def test_existing_ciphertext_keeps_strict_encryption_when_gate_is_closed(refs):
    old = crypto.encrypt_message_for_storage({"metadata": {"flops_refs": REFS}}, KEY, encrypt_refs=True)
    incoming = {"metadata": {"flops_refs": refs}}
    with pytest.raises(ValueError, match="K_conv"):
        crypto.encrypt_message_for_storage(incoming, None, existing=old)
    stored = crypto.encrypt_message_for_storage(incoming, KEY, existing=old)
    assert "flops_refs" not in stored["metadata"]
    assert crypto.decrypt_message_for_use(stored, KEY)["metadata"]["flops_refs"] == refs
    assert crypto.encrypt_message_for_storage(old, None) == old


def test_actual_storage_does_not_upgrade_new_refs_or_downgrade_existing_refs(monkeypatch):
    monkeypatch.setattr(crypto, "FLOPS_REFS_ENCRYPTION_WRITES_ENABLED", False)
    from infra import redis_clients
    from agent.conversation_system.data import conversation as conversations, message as messages
    from agent.conversation_system.store import _persist_one_message
    monkeypatch.setattr(redis_clients, "redis_client_user", None)
    conversations.init_schema(); messages.init_schema()
    cid = "refs-gate-" + uuid.uuid4().hex
    conversations.save_conversation({"id": cid, "user_id": "test", "encrypted": True})
    pipe = SimpleNamespace(rpush=lambda *args: None)
    def save(msg, key=KEY):
        _persist_one_message(None, pipe, "order", "test", cid, msg, 0, None, True, key)
        return messages.get_message(cid, msg["_msg_id"])
    fresh = {"role": "user", "content": "hello", "metadata": {"flops_refs": REFS}}
    assert save(deepcopy(fresh))["metadata"]["flops_refs"] == REFS
    encrypted = crypto.encrypt_message_for_storage(fresh, KEY, encrypt_refs=True)
    stored = save(encrypted)
    for refs in (REFS, []):
        view = crypto.replace_message_flops_refs(crypto.decrypt_message_for_use(stored, KEY), refs)
        stored = save(view)
        assert "flops_refs" not in stored["metadata"]
        assert crypto.decrypt_message_for_use(stored, KEY)["metadata"]["flops_refs"] == refs
    view = crypto.decrypt_message_for_use(stored, KEY)
    with pytest.raises(ValueError, match="K_conv"):
        save(view, None)


def test_store_refuses_plain_overwrite_if_previous_record_cannot_be_read(monkeypatch):
    from agent.conversation_system import store
    def unavailable(*args):
        raise RuntimeError("read unavailable")
    monkeypatch.setattr(store._message_data, "get_message", unavailable)
    with pytest.raises(RuntimeError, match="read unavailable"):
        store._persist_one_message(None, None, "order", "u", "c", {"metadata": {"flops_refs": REFS}}, 0, None, True, KEY)
