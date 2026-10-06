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


@pytest.mark.parametrize("with_plain", [False, True])
@pytest.mark.parametrize("key", [None, OTHER_KEY])
def test_ciphertext_is_canonical_for_roundtrip_with_or_without_plaintext(with_plain, key):
    stored = encrypt_message_for_storage(message(), KEY)
    incoming = deepcopy(stored)
    if with_plain:
        incoming["metadata"][PLAIN] = [{"title": "untrusted read sentinel"}]
    before = deepcopy(incoming)
    assert encrypt_message_for_storage(incoming, key) == stored
    assert incoming == before


@pytest.mark.parametrize("refs", [REFS, []])
def test_plaintext_requires_key_even_for_empty_array(refs):
    original = message(refs)
    with pytest.raises(ValueError, match="K_conv"):
        encrypt_message_for_storage(original, None)
    assert original == message(refs)
    assert decrypt_message_for_use(encrypt_message_for_storage(original, KEY), KEY) == original


@pytest.mark.parametrize("original", [{"role": "user"}, {"metadata": {}}, {"metadata": {"device_id": "d"}}])
def test_neither_field_does_not_create_refs_or_metadata(original):
    assert encrypt_message_for_storage(original, None) == original
    assert decrypt_message_for_use(original, KEY) == original


@pytest.mark.parametrize("value", [None, "[]", {}])
def test_invalid_plaintext_shape_is_rejected(value):
    with pytest.raises(ValueError, match="JSON array"):
        encrypt_message_for_storage(message(value), KEY)


def test_legacy_unknown_kind_survives_read_and_new_write():
    legacy = message([{"kind": "local_path", "key": "legacy", "extension": {"v": 2}}])
    assert decrypt_message_for_use(legacy, KEY) == legacy
    stored = encrypt_message_for_storage(legacy, KEY)
    assert PLAIN not in stored["metadata"]
    assert decrypt_message_for_use(stored, KEY) == legacy


def test_explicit_replace_removes_old_ciphertext_before_save():
    old = encrypt_message_for_storage(message(), KEY)
    view = deepcopy(old)
    view["metadata"][PLAIN] = deepcopy(REFS)
    new_refs = [{**REFS[0], "title": "修改后", "mention_text": "@修改后"}]
    replaced = replace_message_flops_refs(view, new_refs)
    assert CT not in replaced["metadata"]
    assert CT in view["metadata"]
    stored = merge_preexisting_ciphertext(encrypt_message_for_storage(replaced, KEY), old)
    assert decrypt_message_for_use(stored, KEY)["metadata"][PLAIN] == new_refs


def test_explicit_clear_is_not_undone_by_null_ciphertext_ratchet():
    old = encrypt_message_for_storage(message(), KEY)
    cleared = clear_message_flops_refs(decrypt_message_for_use(old, KEY))
    assert cleared["metadata"][PLAIN] == []
    stored = encrypt_message_for_storage(cleared, KEY)
    assert len(stored["metadata"][CT]) <= 60
    assert merge_preexisting_ciphertext(stored, old) == stored
    assert decrypt_message_for_use(stored, KEY)["metadata"][PLAIN] == []


def test_missing_refs_during_legacy_overwrite_carries_ciphertext_forward():
    old = encrypt_message_for_storage(message(), KEY)
    incoming = {"role": "user", "metadata": {"timestamp": "later"}}
    before = deepcopy(incoming)
    stored = merge_preexisting_ciphertext(incoming, old)
    assert stored["metadata"] == {"timestamp": "later", CT: old["metadata"][CT]}
    assert incoming == before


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


def test_wrong_key_is_retryable_and_other_fields_still_decrypt():
    original = encrypt_message_for_storage(message(), KEY)
    original.update(encrypt_message_for_storage({"content": "正文"}, OTHER_KEY))
    failed = decrypt_message_for_use(original, OTHER_KEY)
    assert failed["content"] == "正文"
    assert failed["metadata"][CT] == original["metadata"][CT]
    with pytest.raises(FlopsRefsDecryptionError):
        require_decrypted_flops_refs(failed)
    retried = decrypt_message_for_use(failed, KEY)
    assert retried["metadata"][PLAIN] == REFS
    assert ERROR not in retried["metadata"] and CT not in retried["metadata"]
    require_decrypted_flops_refs(retried)


def test_locked_refs_cannot_be_mistaken_for_an_editable_empty_array():
    stored = encrypt_message_for_storage(message(), KEY)
    with pytest.raises(FlopsRefsDecryptionError):
        clear_message_flops_refs(stored)
    with pytest.raises(FlopsRefsDecryptionError):
        require_decrypted_flops_refs(stored)
