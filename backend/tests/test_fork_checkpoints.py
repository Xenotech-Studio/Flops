"""New forks select only authenticated, completely retained summary prefixes."""
import asyncio
import base64
import copy
import json
import os
import threading

import pytest

from test_context_boundary_consistency import Conv, UID, MODEL, rounds, env as boundary_env
from agent.conversation_system import context_policy, fork
from agent.conversation_system.data import context_policy as persistence, hybrid_store
from agent.conversation_system.fork import fork_conversation
from agent.conversation_system.store import replace_conversation_message
from agent.crypto_system.crypto_context import set_active_kconv, clear_active_kconv
from flops_agent.engine import stable_compaction as stable
from infra import sqlite


@pytest.fixture
def env(boundary_env, monkeypatch, tmp_path):
    from agent.conversation_system.data import conversation, message, compaction, run_boundary, compaction_diagnostics
    monkeypatch.setattr(sqlite, "DB_PATH", tmp_path / "fork.sqlite")
    monkeypatch.setattr(sqlite, "_local", threading.local())
    for module in (conversation, message, compaction, run_boundary, compaction_diagnostics):
        monkeypatch.setattr(module, "_schema_ready", False)
        module.init_schema()
    yield boundary_env
    sqlite.get_conn().close()


def _fork_fixture(env, source):
    encrypted = source.k is not None
    child_key = os.urandom(32) if encrypted else None
    result = fork_conversation(
        env.r, UID, source.cid, k_parent=source.k, k_child=child_key,
        k_child_blob_b64="child-blob" if encrypted else None,
        new_title_ciphertext="child-title" if encrypted else None,
        new_title_plain=None if encrypted else "checkpoint fork",
        wrapped_parent_kconv_b64="parent-wrap" if encrypted else None,
    )
    return result, child_key


@pytest.mark.parametrize("encrypted", [False, True])
def test_fork_preserves_covered_orphan_and_latest_summary(env, encrypted):
    source = Conv(env, rounds(12), encrypted=encrypted)
    assert source.compact().startswith("ok:")
    first_state, first = source.state()
    session = source.load_session()
    session.append({"role": "tool", "tool_call_id": "orphan", "content": "not retained"})
    for message in rounds(12, start=12):
        session.append(message)
    source.sync(session)
    assert source.compact().startswith("ok:")
    state, active = source.state()
    assert first.covers_exclusive_end < 48 < active.covers_exclusive_end
    assert len(state["summary_checkpoints"]) == 2
    result, key = _fork_fixture(env, source)
    child_state, archive = persistence.load(UID, result["id"])
    assert archive is not None and archive.id == active.id
    assert child_state["tail_start"] == active.covers_exclusive_end
    assert child_state["prefix_history_sha256"] != first_state["prefix_history_sha256"]
    assert result["meta"]["active_context_summary_id"] == active.id
    assert len(hybrid_store.list_conv_compactions(result["id"])) == 1


def _three_checkpoints(env, encrypted=False):
    source = Conv(env, rounds(12), encrypted=encrypted)
    archives = []
    for batch in range(3):
        if batch:
            session = source.load_session()
            for message in rounds(12, start=batch * 12):
                session.append(message)
            source.sync(session)
        assert source.compact().startswith("ok:")
        archives.append(source.state()[1])
    return source, archives


@pytest.mark.parametrize("encrypted", [False, True])
@pytest.mark.parametrize("fault", ["missing", "boundary", "empty", "bad_checkpoint", "prefix_edit", "all_edited"])
def test_fork_skips_invalid_newer_checkpoints(env, encrypted, fault):
    source, archives = _three_checkpoints(env, encrypted)
    state, active = source.state()
    expected = archives[1]
    if fault in ("missing", "boundary", "empty"):
        with sqlite.transaction() as conn:
            if fault == "missing":
                conn.execute("DELETE FROM compactions WHERE conversation_id=? AND id=?", (source.cid, active.id))
            elif fault == "boundary":
                conn.execute("UPDATE compactions SET covers_exclusive_end=covers_exclusive_end-1 WHERE conversation_id=? AND id=?", (source.cid, active.id))
            else:
                conn.execute("UPDATE compactions SET summary_text='' WHERE conversation_id=? AND id=?", (source.cid, active.id))
    elif fault == "bad_checkpoint":
        updated = copy.deepcopy(state)
        updated["summary_checkpoints"][-1]["prefix_sha256"] = "corrupt"
        updated["prefix_history_sha256"] = "corrupt"
        assert persistence.compare_and_swap(UID, source.cid, state["projection_id"], updated)
    else:
        index = 0 if fault == "all_edited" else archives[1].covers_exclusive_end
        replacement = {**source.reloaded()[index], "content": "real edit changes message identity"}
        replacement.pop("content_ciphertext", None)
        with source.scope():
            replace_conversation_message(env.r, source.key, index, replacement)
        expected = None if fault == "all_edited" else expected
    result, _key = _fork_fixture(env, source)
    child_state, child_archive = persistence.load(UID, result["id"])
    assert (child_archive.id if child_archive else None) == (expected.id if expected else None)
    if expected is None:
        assert child_state is None
    else:
        assert child_state["tail_start"] == expected.covers_exclusive_end


@pytest.mark.parametrize("offset", [-1, 0, 1])
@pytest.mark.parametrize("rewrite", [False, True])
def test_fork_trim_boundary_and_partial_tool_rewrite(offset, rewrite):
    messages = [{"_msg_id": str(i), "role": "user", "content": str(i)} for i in range(10)]
    index = 5 + offset
    messages[index] = {"_msg_id": str(index), "role": "assistant", "content": "keep text" if rewrite else None,
                       "tool_calls": [{"id": "orphan", "type": "function", "function": {"name": "t", "arguments": "{}"}}]}
    archive = {"id": "cp", "covers_exclusive_end": 5, "summary_text": "before boundary"}
    state = {"history_digest_version": 3, "history_identity_field": "_msg_id", "active_summary_id": "cp",
             "tail_start": 5, "prefix_history_sha256": stable.chain_digest(messages, end=5, identity_field="_msg_id")}
    preserved = fork._preserved_compactions(messages, fork._trim_messages_for_fork(messages), [archive])
    selected = fork._verified_fork_compaction({stable.STATE_KEY: state, "active_context_summary_id": "cp"}, messages, preserved)
    assert selected == ([] if offset < 0 else [archive])


@pytest.mark.parametrize("encrypted", [False, True])
def test_fallback_keeps_trust_and_child_real_edit_invalidates(env, encrypted):
    source, archives = _three_checkpoints(env, encrypted)
    state, active = source.state()
    marker = {"source_verified": False, "summary_id": archives[0].id, "trusted_by": "user", "accepted_at": "fixture"}
    updated = copy.deepcopy(state)
    updated["legacy_summary_trust"] = marker
    assert persistence.compare_and_swap(UID, source.cid, state["projection_id"], updated)
    with sqlite.transaction() as conn:
        conn.execute("DELETE FROM compactions WHERE conversation_id=? AND id=?", (source.cid, active.id))
    result, key = _fork_fixture(env, source)
    cid = result["id"]
    child_state, archive = persistence.load(UID, cid)
    assert archive.id == archives[1].id
    assert child_state["legacy_summary_trust"] == marker
    assert child_state["reason"] == "user_trusted_legacy_summary"
    assert child_state["projection_id"] != state["projection_id"]
    token = set_active_kconv(key) if key else None
    try:
        child = hybrid_store.load_merged_conversation(env.r, UID, cid)
        context_policy.ensure(UID, cid, child, MODEL)
        assert persistence.load(UID, cid)[1].id == archives[1].id
        replacement = {**child["messages"][0], "content": "child prefix actually edited"}
        replacement.pop("content_ciphertext", None)
        replace_conversation_message(env.r, f"conversation:{UID}:{cid}", 0, replacement)
        edited = hybrid_store.load_merged_conversation(env.r, UID, cid)
        context_policy.ensure(UID, cid, edited, MODEL)
        assert persistence.load(UID, cid)[1] is None
    finally:
        if token is not None:
            clear_active_kconv(token)
    assert json.loads(sqlite.get_conn().execute("SELECT meta_json FROM conversations WHERE id=?",
                                              (source.cid,)).fetchone()[0])[stable.STATE_KEY] == updated


def test_fork_concurrent_new_generation_cannot_leak_past_snapshot(env, monkeypatch):
    source, archives = _three_checkpoints(env)
    original = fork._read_source_messages_and_compactions
    snapshot = source.reloaded()

    def read(*args):
        session = source.load_session()
        for message in rounds(12, start=36):
            session.append(message)
        source.sync(session)
        assert source.compact().startswith("ok:")
        # Simulate a new archive committed between message and archive reads.
        return snapshot, original(*args)[1]

    monkeypatch.setattr(fork, "_read_source_messages_and_compactions", read)
    result, _key = _fork_fixture(env, source)
    state, archive = persistence.load(UID, result["id"])
    assert archive.id == archives[-1].id
    assert result["message_count"] == len(snapshot)
    assert source.state()[1].id != archive.id
    assert state["tail_start"] <= len(snapshot)


def test_fork_concurrent_prefix_edit_rejects_stale_generation(env, monkeypatch):
    source, _archives = _three_checkpoints(env)
    original = fork._read_source_messages_and_compactions

    def read(*args):
        replacement = {**source.reloaded()[0], "content": "concurrent real edit"}
        replace_conversation_message(env.r, source.key, 0, replacement)
        return original(*args)

    monkeypatch.setattr(fork, "_read_source_messages_and_compactions", read)
    result, _key = _fork_fixture(env, source)
    assert persistence.load(UID, result["id"]) == (None, None)


@pytest.mark.parametrize("encrypted", [False, True])
def test_formal_continue_api_preserves_covered_history_and_continues(env, encrypted, monkeypatch, tmp_path):
    # The unrelated demo route requires import-time RSA keys; use disposable keys.
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    (tmp_path / "dad2026_priv.pem").write_bytes(private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (tmp_path / "dad2026_pub.pem").write_bytes(private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    monkeypatch.setenv("FLOPS_DAD2026_KEY_DIR", str(tmp_path))
    import server
    import httpx
    from flops_agent.crypto.transport import encrypt_with_transport_pub
    from agent.conversation_system.store import save_merged_conversation

    source = Conv(env, rounds(12), encrypted=encrypted)
    env.db.patch_meta(source.cid, {"bound_agent_id": "default"}, owner_id=UID)
    assert source.compact().startswith("ok:")
    session = source.load_session()
    session.append({"role": "tool", "tool_call_id": "orphan", "content": "discard"})
    for message in rounds(12, start=12):
        session.append(message)
    source.sync(session)
    assert source.compact().startswith("ok:")
    source_state = source.state()
    child_key = os.urandom(32) if encrypted else None
    body = {"new_title": "API checkpoint child"}
    if encrypted:
        def wire(key):
            return base64.b64encode(encrypt_with_transport_pub(server.TRANSPORT_KEY, key)).decode()
        body = dict(k_parent_wire=wire(source.k), k_child_wire=wire(child_key),
                    k_child_blob="synthetic", new_title_ciphertext="synthetic", wrapped_parent_kconv="synthetic")
    token_string = "fork-fixture-token"
    env.r.set(f"user:{UID}", json.dumps({"id": UID}))
    env.r.set(f"access_token:{UID}:{token_string}", "fixture-device")
    env.r.set(f"access_token_lookup:{token_string}", UID)
    monkeypatch.setattr(server, "redis_client_user", env.r)
    monkeypatch.setattr(server.app.state, "redis_user", env.r, raising=False)

    async def request():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://fixture") as client:
            response = await client.post(f"/api/conversations/{source.cid}/continue", json=body,
                                         headers={"Authorization": f"Bearer {token_string}"})
            assert response.status_code == 200, response.text[:500]
            child = response.json()
            assert "context_usage_snapshot" not in child
            assert child["context_usage"]["basis"] == "wire_estimate"
            assert child["context_usage"]["current_tokens"] > 0
            reloaded = await client.get(f"/api/conversations/{child['id']}?mark_read=false&messages_limit=20",
                                       headers={"Authorization": f"Bearer {token_string}"})
            assert reloaded.status_code == 200
            assert reloaded.json()["context_usage"]["current_tokens"] == child["context_usage"]["current_tokens"]
            assert "context_usage_snapshot" not in reloaded.json()
            return child

    child = asyncio.run(request())
    assert child["active_context_summary_id"] == source_state[1].id
    assert len(child["messages"]) == 97
    token = set_active_kconv(child_key) if child_key else None
    try:
        child = hybrid_store.load_merged_conversation(env.r, UID, child["id"])
        child["messages"].append({"role": "user", "content": "new child followup"})
        save_merged_conversation(env.r, f"conversation:{UID}:{child['id']}", child)
        child = hybrid_store.load_merged_conversation(env.r, UID, child["id"])
        context_policy.ensure(UID, child["id"], child, MODEL)
        projection = context_policy.project(child, fixed_overhead_tokens=0, format_metadata=lambda _: "")
        assert projection.tail_start == source_state[1].covers_exclusive_end
        assert not any("Synthetic summary number 1" in str(m.get("content")) for m in projection.messages)
        assert any("Synthetic summary number 2" in str(m.get("content")) for m in projection.messages)
        assert projection.messages[-1]["content"] == "new child followup"
    finally:
        if token is not None:
            clear_active_kconv(token)
    assert source.state() == source_state


@pytest.mark.parametrize("fault", [None, "missing", "digest", "uncheckpointed", "future", "identity"])
def test_reported_boundaries_choose_12829_without_later_information(fault):
    messages = [{"_msg_id": f"synthetic-{i}", "role": "user", "content": "fixture"} for i in range(13872)]
    for index in (13191, 13513, 13530):
        messages[index] = {"_msg_id": f"synthetic-{index}", "role": "tool", "tool_call_id": "orphan", "content": "drop"}
    ends = (12829, 13325, 13733)
    digests = stable.chain_digests_at(messages, list(ends), identity_field="_msg_id")
    checkpoints = [{"summary_id": f"cp-{end}", "covers_exclusive_end": end, "prefix_sha256": digests[end]} for end in ends]
    archives = [{"id": cp["summary_id"], "covers_exclusive_end": cp["covers_exclusive_end"], "summary_text": str(cp["covers_exclusive_end"])} for cp in checkpoints]
    state = {"history_digest_version": 3, "history_identity_field": "_msg_id", "active_summary_id": "cp-13733",
             "tail_start": 13733, "prefix_history_sha256": digests[13733], "summary_checkpoints": checkpoints}
    if fault == "missing":
        archives.pop(0)
    elif fault == "digest":
        checkpoints[0]["prefix_sha256"] = "bad"
    elif fault == "uncheckpointed":
        checkpoints.pop(0)
    elif fault == "future":
        # Even a mathematically valid chain cannot authorize an archive outside
        # the captured source generation / fork history.
        state["summary_checkpoints"] = [{"summary_id": "future", "covers_exclusive_end": 14000,
                                        "prefix_sha256": stable.chain_digest(messages, identity_field="_msg_id")}]
        archives = [{"id": "future", "covers_exclusive_end": 14000, "summary_text": "future"}]
    elif fault == "identity":
        messages[0].pop("_msg_id")
    trimmed = fork._trim_messages_for_fork(messages)
    assert len(trimmed) == 13869
    selected = fork._verified_fork_compaction(
        {stable.STATE_KEY: state, "active_context_summary_id": "cp-13733"}, messages,
        fork._preserved_compactions(messages, trimmed, archives))
    assert [record["id"] for record in selected] == (["cp-12829"] if fault is None else [])


@pytest.mark.parametrize("encrypted", [False, True])
def test_simultaneous_forks_own_distinct_generations(env, encrypted):
    from concurrent.futures import ThreadPoolExecutor
    source, archives = _three_checkpoints(env, encrypted)
    before = source.state()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: _fork_fixture(env, source), range(2)))
    ids = [result[0]["id"] for result in results]
    assert ids[0] != ids[1]
    states = [persistence.load(UID, cid) for cid in ids]
    assert all(record.id == archives[-1].id for _, record in states)
    assert states[0][0]["projection_id"] != states[1][0]["projection_id"]
    assert states[0][0]["prefix_history_sha256"] != states[1][0]["prefix_history_sha256"]
    assert source.state() == before


@pytest.mark.parametrize("version", [2, 3])
def test_encrypted_native_history_rekey_follows_source_validation(env, version):
    from agent.llm_system import responses_metadata as native
    from agent.conversation_system import compress
    source = Conv(env, rounds(12), encrypted=True)
    message = source.reloaded()[3]
    items = [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": message["content"]}]}]
    message["metadata"]["responses_history"] = native.pack_history(
        message, items, user_id=UID, model=MODEL, encrypted=True, k_conv=source.k)
    with source.scope():
        replace_conversation_message(env.r, source.key, 3, message)
    assert source.compact().startswith("ok:")
    state, active = source.state()
    if version == 2:
        messages = source.reloaded()
        with source.scope():
            prepared = context_policy._prepared({"messages": messages, "encrypted": True})
        updated = stable.initial_state(*compress.context_policy_config(), prepared, active,
                                       format_metadata=context_policy.format_message_metadata, window_usable=200_000)
        assert persistence.compare_and_swap(UID, source.cid, state["projection_id"], updated)
    before = source.reloaded()[3]
    result, key = _fork_fixture(env, source)
    assert persistence.load(UID, result["id"])[1].id == active.id
    token = set_active_kconv(key)
    try:
        child = hybrid_store.load_merged_conversation(env.r, UID, result["id"])
        from agent.conversation_system.message_crypto import decrypt_message_for_use
        decrypted = decrypt_message_for_use(child["messages"][3], key)
        restored = native.unpack_history(decrypted, user_id=UID, model=MODEL, k_conv=key)
        assert restored.items == items
        assert child["messages"][3]["metadata"]["responses_history"]["ciphertext"] != before["metadata"]["responses_history"]["ciphertext"]
    finally:
        clear_active_kconv(token)
    assert source.reloaded()[3] == before


@pytest.mark.parametrize("encrypted", [False, True])
@pytest.mark.parametrize("running", [False, True])
@pytest.mark.parametrize("orphan", ["assistant", "tool", "partial"])
def test_early_orphan_before_every_checkpoint_is_preserved(env, encrypted, running, orphan):
    from agent.conversation_system.message_crypto import decrypt_message_for_use
    from agent.conversation_system.store import save_merged_conversation

    messages = rounds(80)
    call = {"id": "early-unanswered", "type": "function",
            "function": {"name": "synthetic_tool", "arguments": "{}"}}
    if orphan == "tool":
        messages[246] = {"role": "tool", "tool_call_id": "missing-call", "content": "covered orphan"}
    else:
        messages[245]["tool_calls"].append(call)
        if orphan == "assistant":
            messages[245]["tool_calls"] = [call]
    source = Conv(env, messages, encrypted=encrypted)
    assert source.compact().startswith("ok:")
    before_state = source.state()
    assert before_state[0]["tail_start"] > 246
    session = source.load_session()
    session.append({"role": "tool", "tool_call_id": "call-0", "content": "tail result without visible call"})
    session.append({"role": "assistant", "content": "unfinished tail", "tool_calls": [call]})
    source.sync(session)
    if running:
        with source.scope():
            loaded = hybrid_store.load_merged_conversation(env.r, UID, source.cid)
            loaded["active_chat_v2_run_id"] = "synthetic-running"
            save_merged_conversation(env.r, source.key, loaded)
    before = source.reloaded()
    result, key = _fork_fixture(env, source)
    child_state, archive = persistence.load(UID, result["id"])
    assert archive.id == before_state[1].id
    assert child_state["tail_start"] == before_state[0]["tail_start"]
    assert not result["meta"].get("active_chat_v2_run_id")
    child = hybrid_store.get_conv_messages(result["id"])
    parent_plain = [decrypt_message_for_use(m, source.k) if source.k else m for m in before]
    child_plain = [decrypt_message_for_use(m, key) if key else m for m in child]
    end = archive.covers_exclusive_end
    for parent, copied in zip(parent_plain[:end], child_plain[:end]):
        for field in ("role", "content", "tool_calls", "tool_call_id"):
            assert copied.get(field) == parent.get(field)
        assert copied["_msg_id"] != parent["_msg_id"]
    assert len(child_plain) == len(parent_plain) - 1
    assert not child_plain[-1].get("tool_calls")
    assert not any(m.get("content") == "tail result without visible call" for m in child_plain)
    token = set_active_kconv(key) if key else None
    try:
        loaded = hybrid_store.load_merged_conversation(env.r, UID, result["id"])
        context_policy.ensure(UID, result["id"], loaded, MODEL)
        projected = context_policy.project(loaded, fixed_overhead_tokens=0, format_metadata=lambda _: "")
        assert projected.tail_start == end
        assert "early-unanswered" not in json.dumps(projected.messages)
        assert "covered orphan" not in json.dumps(projected.messages)
    finally:
        if token is not None:
            clear_active_kconv(token)
    assert source.reloaded() == before
    assert source.state() == before_state


@pytest.mark.parametrize("fork_end,expected", [(4, None), (5, "old"), (7, "old"), (8, "new")])
def test_checkpoint_cannot_cross_captured_fork_point(fork_end, expected):
    messages = [{"_msg_id": str(i), "role": "user", "content": "synthetic"} for i in range(10)]
    checkpoints = [{"summary_id": name, "covers_exclusive_end": end,
                    "prefix_sha256": stable.chain_digest(messages, end=end, identity_field="_msg_id")}
                   for name, end in [("old", 5), ("new", 8)]]
    archives = [{"id": cp["summary_id"], "covers_exclusive_end": cp["covers_exclusive_end"],
                 "summary_text": "synthetic " + cp["summary_id"]} for cp in checkpoints]
    state = {"history_digest_version": 3, "history_identity_field": "_msg_id", "active_summary_id": "new",
             "tail_start": 8, "prefix_history_sha256": checkpoints[-1]["prefix_sha256"],
             "summary_checkpoints": checkpoints}
    selected = fork._verified_fork_compaction(
        {stable.STATE_KEY: state, "active_context_summary_id": "new"}, messages[:fork_end], archives)
    assert [r["id"] for r in selected] == ([] if expected is None else [expected])


@pytest.mark.parametrize("fault", ["no_generation", "legacy_v1", "pointer_mismatch"])
def test_archives_do_not_authenticate_themselves(fault):
    messages = [{"_msg_id": str(i), "role": "user", "content": "synthetic"} for i in range(8)]
    archive = {"id": "archive", "covers_exclusive_end": 5, "summary_text": "synthetic"}
    state = {"history_digest_version": 3, "history_identity_field": "_msg_id", "active_summary_id": "archive",
             "tail_start": 5, "prefix_history_sha256": stable.chain_digest(messages, end=5, identity_field="_msg_id")}
    if fault == "legacy_v1":
        state["history_digest_version"] = 1
    meta = {stable.STATE_KEY: state, "active_context_summary_id": "archive"}
    if fault == "no_generation":
        meta.pop(stable.STATE_KEY)
    elif fault == "pointer_mismatch":
        meta["active_context_summary_id"] = "different"
    assert fork._verified_fork_compaction(meta, messages, [archive]) == []
