"""Ref 字段的真实 AES 信封、回环、主动修改及错误恢复契约。"""
from copy import deepcopy
import base64
import json

import pytest

from flops_agent.crypto.aes import aes_gcm_decrypt, aes_gcm_encrypt
from agent.conversation_system.message_crypto import (
    FlopsRefsDecryptionError,
    clear_message_flops_refs,
    decrypt_message_for_use,
    encrypt_message_for_storage,
    merge_preexisting_ciphertext,
    replace_message_flops_refs,
    require_decrypted_flops_refs,
)


@pytest.fixture(autouse=True)
def enable_refs_encryption_in_tests(monkeypatch):
    from agent.conversation_system import message_crypto
    monkeypatch.setattr(message_crypto, "FLOPS_REFS_ENCRYPTION_WRITES_ENABLED", True)


KEY = b"r" * 32
OTHER_KEY = b"s" * 32
PLAIN = "flops_refs"
CT = "flops_refs_ciphertext"
ERROR = "flops_refs_decryption_error"
REFS = [{
    "key": "flowdoc_selection:doc:1-2:8:私有摘录前缀",
    "kind": "flowdoc_selection",
    "title": "私有标题",
    "content_md": "第一行\n第二行 🙂",
    "mention_text": "@私有标题 (1-2)",
    "char_count": 8,
    "captured_at": 123,
    "source": {"doc_id": "doc", "device_id": "dev", "path": "/private/file", "host_title": "私有父文档"},
    "future_field": {"unchanged": True},
}]


def message(refs=REFS):
    return {"role": "user", "metadata": {"timestamp": "now", "device_id": "device", PLAIN: deepcopy(refs)}}


def test_whole_array_is_encrypted_with_existing_envelope_without_mutating_input():
    original = message()
    before = deepcopy(original)
    stored = encrypt_message_for_storage(original, KEY)
    assert original == before
    assert stored["metadata"] is not original["metadata"]
    assert PLAIN not in stored["metadata"]
    assert stored["metadata"]["device_id"] == "device"
    ciphertext = stored["metadata"][CT]
    decoded = json.loads(aes_gcm_decrypt(base64.b64decode(ciphertext), KEY))
    assert decoded == REFS
    assert "私有" not in json.dumps(stored, ensure_ascii=False)
    assert "/private/file" not in json.dumps(stored)
    assert encrypt_message_for_storage(original, KEY)["metadata"][CT] != ciphertext
    stored_before = deepcopy(stored)
    restored = decrypt_message_for_use(stored, KEY)
    assert restored == original
    assert stored == stored_before


@pytest.mark.parametrize("ciphertext", ["not-base64!", "", None, base64.b64encode(aes_gcm_encrypt(b'{}', KEY)).decode()])
def test_broken_ciphertext_preserves_original_and_drops_stale_plaintext(ciphertext):
    original = message()
    original["metadata"][CT] = ciphertext
    before = deepcopy(original)
    result = decrypt_message_for_use(original, KEY)
    assert original == before
    assert result["metadata"][CT] == ciphertext
    assert result["metadata"][ERROR] == "decrypt_failed"
    assert PLAIN not in result["metadata"]
    stored = encrypt_message_for_storage(result, None)
    assert stored["metadata"][CT] == ciphertext
    assert PLAIN not in stored["metadata"] and ERROR not in stored["metadata"]
    with pytest.raises(FlopsRefsDecryptionError):
        clear_message_flops_refs(result)
    with pytest.raises(FlopsRefsDecryptionError):
        replace_message_flops_refs(result, REFS)


def test_locked_refs_cannot_be_mistaken_for_an_editable_empty_array():
    stored = encrypt_message_for_storage(message(), KEY)
    with pytest.raises(FlopsRefsDecryptionError):
        clear_message_flops_refs(stored)
    with pytest.raises(FlopsRefsDecryptionError):
        require_decrypted_flops_refs(stored)
