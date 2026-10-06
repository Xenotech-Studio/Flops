"""Ref 在实际编辑、fork、存储与三条投影入口中的回归（只用测试库）。"""
from copy import deepcopy
import json
from types import SimpleNamespace
import uuid

import pytest

from agent.conversation_system.message_crypto import (
    FlopsRefsDecryptionError,
    decrypt_message_for_use,
    encrypt_message_for_storage,
    merge_preexisting_ciphertext,
)
from agent.conversation_system.message_normalize import (
    _apply_regenerate_user_message_replace,
    _extract_flops_refs_from_request_body,
    _format_flops_refs_is_meta_content,
    format_message_metadata,
)


@pytest.fixture(autouse=True)
def enable_refs_encryption_in_tests(monkeypatch):
    from agent.conversation_system import message_crypto
    monkeypatch.setattr(message_crypto, "FLOPS_REFS_ENCRYPTION_WRITES_ENABLED", True)


KEY = b"a" * 32
CHILD_KEY = b"b" * 32
REFS = [{"key": "doc:摘录", "kind": "flowdoc_selection", "title": "标题",
         "content_md": "摘录正文", "mention_text": "@标题", "source": {"doc_id": "doc"}}]


def _user():
    return {"role": "user", "content": "请读 @标题", "metadata": {"flops_refs": deepcopy(REFS)}}


@pytest.mark.parametrize("new_refs", [[], [{**REFS[0], "title": "新标题", "content_md": "新正文"}]])
def test_regenerate_explicitly_replaces_or_clears_refs_and_companion_projection(new_refs):
    original = encrypt_message_for_storage(_user(), KEY)
    view = decrypt_message_for_use(original, KEY)
    view["metadata"]["flops_refs_ciphertext"] = original["metadata"]["flops_refs_ciphertext"]
    history = [view, {"role": "user", "isMeta": True, "content": "旧 Ref 投影"}]
    _apply_regenerate_user_message_replace(history, "编辑后的正文", [], new_refs, active_device_id="d")
    assert history[0]["metadata"]["flops_refs"] == new_refs
    assert "flops_refs_ciphertext" not in history[0]["metadata"]
    assert len(history) == (2 if new_refs else 1)
    if new_refs:
        assert "新正文" in history[1]["content"] and history[1]["isMeta"] is True
    stored = merge_preexisting_ciphertext(encrypt_message_for_storage(history[0], KEY), original)
    assert decrypt_message_for_use(stored, KEY)["metadata"]["flops_refs"] == new_refs


def test_regenerate_failure_leaves_entire_history_untouched():
    stored = encrypt_message_for_storage(_user(), KEY)
    stored["metadata"]["flops_refs_ciphertext"] = "damaged"
    history = [decrypt_message_for_use(stored, KEY), {"role": "user", "isMeta": True, "content": "原投影"}]
    before = deepcopy(history)
    with pytest.raises(FlopsRefsDecryptionError):
        _apply_regenerate_user_message_replace(history, "changed", [], [], active_device_id=None)
    assert history == before


@pytest.mark.parametrize("broken", [False, True])
def test_fork_reencrypts_refs_with_child_key_or_aborts_before_any_write(monkeypatch, broken):
    from agent.conversation_system import fork

    stored = encrypt_message_for_storage(_user(), KEY)
    if broken:
        stored["metadata"]["flops_refs_ciphertext"] = "damaged"
    before = deepcopy(stored)
    from agent.conversation_system import message_crypto
    monkeypatch.setattr(message_crypto, "FLOPS_REFS_ENCRYPTION_WRITES_ENABLED", False)
    monkeypatch.setattr(fork, "_read_source_messages_and_compactions", lambda *args: ([stored], []))
    writes = []
    monkeypatch.setattr(fork, "_write_new_conv_pipeline", lambda *args: writes.append(args))
    redis = SimpleNamespace(exists=lambda key: True, get=lambda key: json.dumps({"encrypted": True}))
    kwargs = dict(k_parent=KEY, k_child=CHILD_KEY, k_child_blob_b64="wrapped-child",
                  new_title_ciphertext="child-title", new_title_plain=None, wrapped_parent_kconv_b64="wrapped-parent")
    if broken:
        with pytest.raises(FlopsRefsDecryptionError):
            fork.fork_conversation(redis, "owner", "source", **kwargs)
        assert writes == []
    else:
        fork.fork_conversation(redis, "owner", "source", **kwargs)
        child_message = writes[0][4][0]
        assert "flops_refs" not in child_message["metadata"]
        assert child_message["metadata"]["flops_refs_ciphertext"] != stored["metadata"]["flops_refs_ciphertext"]
        assert decrypt_message_for_use(child_message, CHILD_KEY)["metadata"]["flops_refs"] == REFS
        assert "flops_refs_decryption_error" in decrypt_message_for_use(child_message, KEY)["metadata"]
    assert stored == before


def test_model_estimation_and_admin_export_exclude_ciphertext_and_error_metadata():
    from agent.conversation_system import compress
    from subsystems.admin_system.api import _format_message_metadata_for_llm_export

    visible = {"timestamp": "now", "device_id": "d", "custom_operation": "allowed"}
    protected = {**visible, "flops_refs": REFS, "flops_refs_ciphertext": "SECRET_BASE64" * 1000,
                 "future_ciphertext": "OTHER_BASE64", "flops_refs_decryption_error": "decrypt_failed"}
    expected = "sent_at=now; device_id=d; custom_operation=allowed"
    for formatter in (format_message_metadata, compress._default_format_metadata, _format_message_metadata_for_llm_export):
        assert formatter(protected) == expected
        hidden_message = {"role": "user", "content": "hello", "metadata": protected}
        visible_message = {**hidden_message, "metadata": visible}
        assert compress.expand_canonical_to_llm_messages([hidden_message], format_metadata=formatter) == (
            compress.expand_canonical_to_llm_messages([visible_message], format_metadata=formatter)
        )
        config = compress._projection_config()
        assert config.projection_char_weight(hidden_message, formatter) == config.projection_char_weight(visible_message, formatter)
    # isMeta 只按已知明文字段投影，扩展字段中的存储密文不应混入提示。
    ref = {**REFS[0], "flops_refs_ciphertext": "SECRET_BASE64", "flops_refs_decryption_error": "decrypt_failed"}
    projected = _format_flops_refs_is_meta_content([ref])
    assert "摘录正文" in projected
    assert "SECRET_BASE64" not in projected and "decrypt_failed" not in projected


@pytest.mark.parametrize("kind", [
    "flowdoc_full", "flowdoc_selection", "local_file_full", "local_file_lines", "local_dir",
    "flowtask_task", "flowtask_subtree", "url_full", "browser_tab_full", "browser_tab_selection",
    "git_commit", "git_commit_file", "git_working_file", "shell_selection", "shell_session", "local_path",
])
def test_current_and_legacy_kinds_survive_request_crypto_and_projection(kind):
    refs = _extract_flops_refs_from_request_body({"flops_refs": [{**REFS[0], "kind": kind}]})
    stored = encrypt_message_for_storage({"metadata": {"flops_refs": refs}}, KEY)
    plain = decrypt_message_for_use(stored, KEY)["metadata"]["flops_refs"]
    assert plain == refs and plain[0]["kind"] == kind
    assert "摘录正文" in _format_flops_refs_is_meta_content(plain)


def test_real_storage_and_read_view_support_mixed_formats_and_clear(monkeypatch):
    from infra import redis_clients
    from infra.sqlite import get_conn
    from agent.conversation_system.data import conversation as conversations, message as messages, hybrid_store
    from agent.conversation_system.store import _persist_one_message
    from agent.conversation_system.message_crypto import clear_message_flops_refs

    monkeypatch.setattr(redis_clients, "redis_client_user", None)
    conversations.init_schema()
    messages.init_schema()
    cid = "refs-test-" + uuid.uuid4().hex
    conversations.save_conversation({"id": cid, "user_id": "test", "encrypted": True})
    legacy = {**_user(), "conversation_id": cid, "user_id": "test", "_msg_id": "old", "_msg_index": 0}
    messages.save_message(legacy)  # 明确模拟已经存在的旧记录，不是新业务写入。
    pipeline = SimpleNamespace(rpush=lambda *args: None)
    current = {**_user(), "_msg_id": "new"}
    _persist_one_message(None, pipeline, "test-order", "test", cid, current, 1, "old", True, KEY)
    row = get_conn().execute("SELECT metadata_json FROM messages WHERE conversation_id=? AND msg_id='new'", (cid,)).fetchone()
    assert "flops_refs_ciphertext" in json.loads(row[0])
    assert "flops_refs" not in json.loads(row[0])
    assert "摘录正文" not in row[0]
    for mid in ("old", "new"):
        raw = messages.get_message(cid, mid)
        assert hybrid_store._apply_encryption_view(raw, encrypted=True, kconv=KEY)["metadata"]["flops_refs"] == REFS
    raw_new = messages.get_message(cid, "new")
    no_key_view = hybrid_store._apply_encryption_view(raw_new, encrypted=True, kconv=None)
    _persist_one_message(None, pipeline, "test-order", "test", cid, no_key_view, 1, "old", True, None, push_order=False)
    assert messages.get_message(cid, "new")["metadata"] == raw_new["metadata"]
    cleared = clear_message_flops_refs(decrypt_message_for_use(messages.get_message(cid, "new"), KEY))
    _persist_one_message(None, pipeline, "test-order", "test", cid, cleared, 1, "old", True, KEY, push_order=False)
    assert decrypt_message_for_use(messages.get_message(cid, "new"), KEY)["metadata"]["flops_refs"] == []
    # 缺钥拒写发生在本条顺序/SQLite 写入之前。
    with pytest.raises(ValueError, match="K_conv"):
        _persist_one_message(None, pipeline, "test-order", "test", cid, {**_user(), "_msg_id": "rejected"}, 2, "new", True, None)
    assert messages.get_message(cid, "rejected") is None
