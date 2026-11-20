"""An explicit edit overrides only content's ciphertext-preservation heuristic."""

from unittest.mock import Mock

import pytest

from agent.conversation_system import message_normalize, store
from agent.conversation_system.message_crypto import (
    decrypt_message_for_use,
    encrypt_message_for_storage,
)


@pytest.mark.parametrize("replacement", ["x", "好", [{"type": "text", "text": "x"}]])
def test_explicit_short_edit_beats_old_ciphertext_without_losing_other_fields(
    monkeypatch, replacement
):
    key = b"e" * 32
    old = encrypt_message_for_storage(
        {
            "role": "user",
            "content": "long original content " * 20,
            "reasoning_content": "preserve unrelated encrypted fields " * 10,
        },
        key,
    )
    # A read/write view can retain old ciphertext alongside plaintext. Editing
    # must invalidate it before encryption, then explicitly bypass only its ratchet.
    messages = [{**old, "_msg_id": "u0", "content": "old plaintext"}]
    message_normalize._apply_regenerate_user_message_replace(
        messages,
        replacement,
        [],
        [],
        active_device_id=None,
    )
    assert "content_ciphertext" not in messages[0]
    written = []
    monkeypatch.setattr(store._message_data, "get_message", lambda *args: old)
    monkeypatch.setattr(
        store, "_hs_double_write_msg", lambda uid, cid, msg, idx, **_kw: written.append(msg)
    )
    store._persist_one_message(
        Mock(), Mock(), "order", "test-edit", "test-c", messages[0], 0, None, True, key
    )
    assert decrypt_message_for_use(written[0], key)["content"] == replacement
    assert (
        written[0]["reasoning_content_ciphertext"]
        == old["reasoning_content_ciphertext"]
    )
    assert "_content_is_replacement" not in written[0]


def test_explicit_encrypted_edit_without_key_cannot_fall_back_to_plaintext(monkeypatch):
    write = Mock()
    monkeypatch.setattr(store, "_hs_double_write_msg", write)
    with pytest.raises(ValueError, match="K_conv is required"):
        store._persist_one_message(
            Mock(),
            Mock(),
            "order",
            "test-edit",
            "test-c",
            {"role": "user", "content": "new", "_content_is_replacement": True},
            0,
            None,
            True,
            None,
        )
    write.assert_not_called()
