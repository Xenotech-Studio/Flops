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
    assert archive is not None and archive.id != active.id and archive.summary_text == active.summary_text and archive.supersedes is None
    assert child_state["tail_start"] == active.covers_exclusive_end
    assert child_state["prefix_history_sha256"] != first_state["prefix_history_sha256"]
    assert result["meta"]["active_context_summary_id"] == archive.id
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
    assert (child_archive is None) == (expected is None)
    if expected is not None:
        assert child_archive.id != expected.id
        assert child_archive.summary_text == expected.summary_text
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
    assert archive.id != archives[1].id and archive.summary_text == archives[1].summary_text
    assert child_state["legacy_summary_trust"] == marker
    assert child_state["reason"] == "user_trusted_legacy_summary"
    assert child_state["projection_id"] != state["projection_id"]
    token = set_active_kconv(key) if key else None
    try:
        child = hybrid_store.load_merged_conversation(env.r, UID, cid)
        context_policy.ensure(UID, cid, child, MODEL)
        assert persistence.load(UID, cid)[1].id == archive.id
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
    assert archive.id != archives[-1].id and archive.summary_text == archives[-1].summary_text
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
    assert child["active_context_summary_id"] != source_state[1].id
    child_archive = persistence.load(UID, child["id"])[1]
    assert child_archive.id == child["active_context_summary_id"]
    assert child_archive.summary_text == source_state[1].summary_text
    assert len(child["messages"]) == 97
    assert source.state() == source_state
    from agent.conversation_system.store import delete_conversation_completely
    delete_conversation_completely(env.r, source.key)
    assert hybrid_store.get_conversation(source.cid) is None
    token = set_active_kconv(child_key) if child_key else None
    try:
        child = hybrid_store.load_merged_conversation(env.r, UID, child["id"])
        child["messages"].append({"role": "user", "content": "new child followup"})
        save_merged_conversation(env.r, f"conversation:{UID}:{child['id']}", child)
        child = hybrid_store.load_merged_conversation(env.r, UID, child["id"])
        context_policy.ensure(UID, child["id"], child, MODEL)
        from agent.conversation_system.flops_runner import FlopsRunner
        from agent.conversation_system.flops_session import FlopsSession

        child_session = FlopsSession(child["id"], owner_id=UID, messages=child["messages"], meta=child)
        runner = FlopsRunner(runtime=env.rt, session=child_session, query=None, run=None)
        runner.user_id, runner.conversation_id = UID, child["id"]
        runner.chat_messages = child_session.messages
        runner.main_model_for_compress = runner.model_for_user = MODEL
        wire = asyncio.run(runner.project_messages())
        assert child[stable.STATE_KEY]["tail_start"] == source_state[1].covers_exclusive_end
        assert not any("Synthetic summary number 1" in str(m.get("content")) for m in wire)
        assert any("Synthetic summary number 2" in str(m.get("content")) for m in wire)
        assert wire[-1]["content"] == "new child followup"
        from agent.conversation_system import compress
        assert compress._run_compaction_worker_sync(
            redis_client=env.r, redis_key=f"conversation:{UID}:{child['id']}", main_model_id=MODEL,
            primary_system_l1_chars=0, tools_schema_l1_chars=0, request_id="child-compaction",
            force=True,
        ).startswith("ok:")
        _, next_archive = persistence.load(UID, child["id"])
        assert next_archive.supersedes == child_archive.id
        assert next_archive.covers_exclusive_end > child_archive.covers_exclusive_end
    finally:
        if token is not None:
            clear_active_kconv(token)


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
    assert len({record.id for _, record in states} | {archives[-1].id}) == 3
    assert all(record.summary_text == archives[-1].summary_text for _, record in states)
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
    assert persistence.load(UID, result["id"])[1].summary_text == active.summary_text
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
    assert archive.id != before_state[1].id and archive.summary_text == before_state[1].summary_text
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


@pytest.mark.parametrize("ordinary_checkpoint", [True, False])
def test_fork_never_adopts_protected_summary(env, monkeypatch, ordinary_checkpoint):
    from agent.conversation_system import agent_run_crypto, protected_reply

    source, archives = _three_checkpoints(env)
    scope = agent_run_crypto.AgentRunCrypto(
        protected_reply.RunAuthorization(UID, source.cid, ("agent", "binding", "key")),
        "source-run", os.urandom(32), "source-receipt",
    )
    monkeypatch.setattr(protected_reply.RunAuthorization, "authorized", lambda *_: True)
    # Model a source receipt that becomes invalid before the second fork.
    receipt = {"valid": True}
    monkeypatch.setattr(agent_run_crypto, "authorized_receipt", lambda *_: receipt["valid"])
    token = agent_run_crypto.active_agent_run_crypto.set(scope)
    try:
        sealed = [agent_run_crypto.seal_summary(a.summary_text, UID, source.cid, a.id) for a in archives]
    finally:
        agent_run_crypto.active_agent_run_crypto.reset(token)
    with sqlite.transaction() as conn:
        for index in range(2 if ordinary_checkpoint else 0, len(archives)):
            conn.execute("UPDATE compactions SET summary_text=? WHERE conversation_id=? AND id=?",
                         (sealed[index], source.cid, archives[index].id))
    for valid in (True, False):
        receipt["valid"] = valid
        result, _ = _fork_fixture(env, source)
        state, record = persistence.load(UID, result["id"])
        if ordinary_checkpoint:
            assert record.summary_text == archives[1].summary_text
            assert state["tail_start"] == archives[1].covers_exclusive_end
            assert all(row["summary_text"] not in sealed
                       for row in hybrid_store.list_conv_compactions(result["id"]))
        else:
            assert state is record is None
            assert "active_context_summary_id" not in result["meta"]


def test_child_cas_failure_rolls_back_unpublished_fork(env, monkeypatch):
    source = Conv(env, rounds(12))
    assert source.compact().startswith("ok:")
    child_id = "synthetic-cas-loser"
    monkeypatch.setattr(fork, "_new_cid", lambda: child_id)
    monkeypatch.setattr(persistence, "compare_and_swap", lambda *args, **kwargs: False)
    with pytest.raises(RuntimeError, match="concurrently initialized"):
        _fork_fixture(env, source)
    assert hybrid_store.get_conversation(child_id) is None
    assert not env.r.exists(f"conversation:{UID}:{child_id}")
    assert not env.r.sismember(fork.descendants_key(UID, source.cid), child_id)


def test_oversized_fork_without_checkpoint_refuses_full_summary_input(env, monkeypatch):
    from agent.conversation_system import compress

    source = Conv(env, rounds(12))
    result, _ = _fork_fixture(env, source)
    child_id = result["id"]
    monkeypatch.setattr(compress, "model_max_input_tokens_for", lambda _: 1000)
    child = hybrid_store.load_merged_conversation(env.r, UID, child_id)
    context_policy.ensure(UID, child_id, child, MODEL)
    before = persistence.load(UID, child_id)
    assert before[0]["tail_start"] == 0 and before[1] is None
    assert compress._run_compaction_worker_sync(
        redis_client=env.r, redis_key=f"conversation:{UID}:{child_id}", main_model_id=MODEL,
        primary_system_l1_chars=0, tools_schema_l1_chars=0, request_id="oversized-fork",
        force=True,
    ) == "skip:fork_summary_input_over_budget"
    assert not env.calls
    assert persistence.load(UID, child_id) == before

    from agent.conversation_system import flops_runner
    from agent.conversation_system.flops_session import FlopsSession

    session = FlopsSession(child_id, owner_id=UID, messages=child["messages"], meta=child)
    runner = flops_runner.FlopsRunner(runtime=env.rt, session=session, query=None, run=None)
    runner.user_id, runner.conversation_id = UID, child_id
    runner.chat_messages = session.messages
    runner.main_model_for_compress = runner.model_for_user = MODEL
    runner._step_system_content = "Synthetic system prompt"
    monkeypatch.setattr(flops_runner, "context_wire_safe_tokens", lambda _: 1000)
    with pytest.raises(flops_runner.PreflightError, match="已阻止发送"):
        asyncio.run(runner._build_completion_kw(
            backfill=False, compaction_retry=False, context_prepared=True,
        ))
    assert persistence.load(UID, child_id) == before


def test_fork_recovers_legacy_parent_protected_summary(env):
    from agent.conversation_system.agent_run_crypto import AgentRunCrypto, _SUMMARY_PREFIX
    from agent.conversation_system.data import run_boundary
    from agent.conversation_system.protected_reply import RunAuthorization
    from flops_agent.crypto.aes import AesGcmError, aes_gcm_decrypt, aes_gcm_encrypt

    source = Conv(env, rounds(12))
    assert source.compact().startswith("ok:")
    _, active = source.state()
    legacy, _ = _fork_fixture(env, source)
    _, legacy_active = persistence.load(UID, legacy["id"])
    assert legacy_active is not None
    parent_run = "synthetic-summary-origin-run"
    run_boundary.record(user_id=UID, conversation_id=source.cid, run_id=parent_run,
        messages=[], start_exclusive_end=0, trigger_kind="background")
    revision = ("default", "initial", "fixture")
    parent_scope = AgentRunCrypto(RunAuthorization(UID, source.cid, revision), parent_run, b"a" * 32)
    child_scope = AgentRunCrypto(RunAuthorization(UID, legacy["id"], revision), parent_run, b"a" * 32)
    purpose = "summary:" + active.id
    blob = aes_gcm_encrypt(active.summary_text.encode(), parent_scope.derive_key(purpose))
    with pytest.raises(AesGcmError):
        aes_gcm_decrypt(blob, child_scope.derive_key(purpose))
    envelope = _SUMMARY_PREFIX + json.dumps([parent_scope.marker, base64.b64encode(blob).decode()])
    sqlite.get_conn().executemany(
        "UPDATE compactions SET summary_text=? WHERE conversation_id=? AND id=?",
        [(envelope, source.cid, active.id), (envelope, legacy["id"], legacy_active.id)],
    )

    new, _ = _fork_fixture(env, source)
    assert new["meta"].get("active_context_summary_id") is None
    assert not hybrid_store.list_conv_compactions(new["id"])

    canonical = hybrid_store.load_merged_conversation(None, UID, legacy["id"])
    assert canonical is not None
    messages = copy.deepcopy(canonical["messages"])
    context_policy.ensure(UID, legacy["id"], canonical, MODEL)
    repaired, current = persistence.load(UID, legacy["id"])
    assert repaired["reason"] == "inherited_protected_summary"
    assert repaired["tail_start"] == 0 and current is None
    assert canonical["messages"] == messages
    assert persistence.load_record(UID, legacy["id"], legacy_active.id) is None
    assert persistence.load_record(UID, source.cid, active.id) is not None
