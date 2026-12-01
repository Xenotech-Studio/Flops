"""Storage identity invariant: one msg_id names one model-visible content forever.

Real: FlopsDatabase / store write boundary, hybrid_store reloads (bounded decryption),
SQLite rows, Redis order list, context_policy ensure/compact, reference anchors and the
upgrade-to-encrypted endpoint. Fake: only the summary model call. Root-conftest sandbox.
"""
import asyncio
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
import redis

from infra import redis_clients
from infra.sqlite import get_conn, transaction
from fastapi import HTTPException
from agent.conversation_system import compress, context_policy
from agent.conversation_system.data import context_policy as persistence
from agent.conversation_system.data import hybrid_store
from agent.conversation_system.data import message as message_data
from agent.conversation_system.flops_database import FlopsDatabase
from agent.conversation_system.flops_runner import CHAT_INTERRUPT_MARK
from agent.conversation_system.flops_session import FlopsSession
from agent.conversation_system.store import replace_conversation_message, save_merged_conversation
from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv
from flops_agent import Runtime
from flops_agent.engine import stable_compaction as stable
from flops_agent.engine.compaction import CompactionPolicy, ProjectionConfig
from flops_agent.entities.session import MessageNotFound
from flops_agent.seams.database import sync_session

UID = "identity-owner-" + uuid4().hex[:6]
MODEL = f"{UID}:synthetic/model"


@pytest.fixture
def env(monkeypatch):
    r = redis.Redis(decode_responses=True)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    monkeypatch.setattr(context_policy, "ENABLED", True)
    monkeypatch.setattr(compress, "context_compress_enabled", lambda: True)
    policy = CompactionPolicy(enabled=True, reserved_tail_messages=6, verbatim_min_tail_tokens_abs=0,
                              quality_gate_enabled=False)
    monkeypatch.setattr(compress, "context_policy_config", lambda: (ProjectionConfig(), policy))
    monkeypatch.setattr(compress, "model_max_input_tokens_for", lambda _m: 200_000)
    monkeypatch.setattr(compress, "context_wire_safe_tokens", lambda _m: 10**9)
    ns = SimpleNamespace(during_summary=None)

    def summary(_prompt, _model):
        hook, ns.during_summary = ns.during_summary, None
        if hook is not None:
            hook()
        return "## Goals\nSynthetic identity-invariant summary for the storage tests. " * 3

    monkeypatch.setattr(compress, "call_context_summary", summary)
    monkeypatch.setattr(compress, "check_context_summary", lambda *_a: None)
    db = FlopsDatabase(r)
    ns.r, ns.db = r, db
    ns.rt = Runtime(database=db, llm=None, session_class=FlopsSession)
    return ns


def rounds(n, *, start=0):
    out = []
    for i in range(start, start + n):
        out.append({"role": "user", "content": f"question {i}", "metadata": {"timestamp": "2026-11-20T01:02:03+00:00"}})
        out.append({"role": "assistant", "content": "t", "run_id": f"run-{i}", "tool_calls": [
            {"id": f"call-{i}", "type": "function", "function": {"name": "synthetic_tool", "arguments": "{}"}}]})
        out.append({"role": "tool", "tool_call_id": f"call-{i}", "run_id": f"run-{i}",
                    "content": json.dumps({"result": f"r{i} " + "x" * 3000})})
        out.append({"role": "assistant", "content": f"done {i}", "run_id": f"run-{i}"})
    return out


class Conv:
    def __init__(self, env, msgs, *, encrypted=False):
        self.env, self.cid = env, "identity-" + uuid4().hex[:10]
        self.k = os.urandom(32) if encrypted else None
        self.keys = {"k_conv": self.k} if self.k else None
        env.db.create_session(self.cid, meta={"id": self.cid, "model": MODEL, "encrypted": encrypted}, owner_id=UID)
        self.session = self.load()
        for m in msgs:
            self.session.append(dict(m))
        self.sync(self.session)

    key = property(lambda self: f"conversation:{UID}:{self.cid}")

    def scope(self):
        k = self.k

        class _Scope:
            def __enter__(self):
                if k:
                    set_active_kconv(k)

            def __exit__(self, *_a):
                if k:
                    clear_active_kconv()
        return _Scope()

    def load(self):
        return self.env.rt.load_session_sync(self.cid, owner_id=UID, keys=self.keys)

    def sync(self, session):
        sync_session(self.env.db, session, keys=self.keys)

    def reloaded(self):
        with self.scope():
            return hybrid_store.load_merged_conversation(None, UID, self.cid)["messages"]

    def rows(self, canonical_only=False):
        sql = "SELECT * FROM messages WHERE conversation_id=?" + (" AND is_canonical=1" if canonical_only else "")
        return [dict(r) for r in get_conn().execute(sql + " ORDER BY msg_index, is_canonical", (self.cid,))]

    def ids(self):
        return message_data.canonical_message_ids(self.cid, owner_id=UID)

    def order(self):
        return self.env.r.lrange(f"conversation:{UID}:{self.cid}:message_order", 0, -1)

    def compact(self):
        with self.scope():
            return compress._run_compaction_worker_sync(
                redis_client=self.env.r, redis_key=self.key, main_model_id=MODEL,
                primary_system_l1_chars=0, tools_schema_l1_chars=0, request_id="identity", force=True)

    def ensure(self, messages):
        with self.scope():
            conv = {**(self.env.db.load_meta(self.cid, owner_id=UID) or {}), "messages": messages}
            context_policy.ensure(UID, self.cid, conv, MODEL)
            return conv

    def state(self):
        return persistence.load(UID, self.cid)


def _body_bytes(rows):
    keys = ("msg_id", "content", "content_ciphertext", "tool_calls_json", "tool_calls_ciphertext",
            "reasoning_content", "reasoning_content_ciphertext")
    return [{k: r[k] for k in keys} for r in rows]


# ── 1. Unchanged content keeps identity and bytes ─────────────────────────────

@pytest.mark.parametrize("during_write", [False, True])
def test_revoked_agent_run_cannot_append_tool_result(env, monkeypatch, during_write):
    from agent.conversation_system.protected_reply import RunAuthorization, active_run_authorization
    from agent.conversation_system.store import patch_conversation_root_meta
    from agent.identity_system.storage import _agent_record_key

    c = Conv(env, [{"role": "user", "content": "synthetic question"}])
    aid = "synthetic-protected-tool-agent"
    env.r.set(_agent_record_key(UID, aid), json.dumps({"encrypted": True, "k_agent_blob": "synthetic-wrap"}))
    assert patch_conversation_root_meta(env.r, c.key, {"bound_agent_id": aid})
    authorization = RunAuthorization.admit(env.r, UID, c.cid, aid)
    assert authorization is not None
    if during_write:
        from agent.conversation_system import store

        write = store._hs_double_write_msg

        def revoke_after_write(*args, **kwargs):
            write(*args, **kwargs)
            current = json.loads(env.r.get(c.key))
            current.pop("bound_agent_id")
            env.r.set(c.key, json.dumps(current))

        monkeypatch.setattr(store, "_hs_double_write_msg", revoke_after_write)
    else:
        assert patch_conversation_root_meta(env.r, c.key, {"bound_agent_id": ""})
    original_ids = c.ids()
    marker = "synthetic revoked tool result"
    token = active_run_authorization.set(authorization)
    try:
        with pytest.raises(PermissionError, match="authorization expired"):
            env.db.append_messages(c.cid, [{
                "role": "tool", "tool_call_id": "synthetic-call", "content": marker,
            }], owner_id=UID)
    finally:
        active_run_authorization.reset(token)
    assert c.ids() == original_ids
    assert all(marker not in repr(row) for row in c.rows())


def test_sealed_message_in_plain_conversation_cannot_be_rewritten_as_plaintext(env):
    from agent.conversation_system.message_crypto import encrypt_message_for_storage

    secret = "synthetic protected reply"
    sealed = encrypt_message_for_storage({"role": "assistant", "content": secret}, os.urandom(32))
    c = Conv(env, [{"role": "user", "content": "ordinary question"}, sealed])
    original = _body_bytes(c.rows(True))
    c.sync(c.load())
    assert _body_bytes(c.rows(True)) == original

    with pytest.raises(ValueError, match="persist protected plaintext"):
        replace_conversation_message(
            env.r, c.key, 1, {"_msg_id": c.ids()[-1], "role": "assistant", "content": secret},
        )
    assert _body_bytes(c.rows(True)) == original
    assert all(secret not in repr(row) for row in c.rows())


@pytest.mark.parametrize("encrypted", [False, True])
def test_resaves_keep_identity_and_ciphertext_bytes(env, encrypted):
    c = Conv(env, rounds(3), encrypted=encrypted)
    ids, before = c.ids(), _body_bytes(c.rows(True))
    c.sync(c.session)                                              # equal-length tail replace
    meta = {**(c.env.db.load_meta(c.cid, owner_id=UID) or {}), "messages": c.reloaded()}
    with c.scope():                                                # GET round trip full rewrite
        save_merged_conversation(c.env.r, c.key, meta)
    keyless = {**(c.env.db.load_meta(c.cid, owner_id=UID) or {}),
               "messages": hybrid_store.load_merged_conversation(None, UID, c.cid)["messages"]}
    save_merged_conversation(c.env.r, c.key, keyless)              # keyless internal resave
    run = c.load()                                                 # decrypted plaintext resave
    for m in run.messages:
        for ct in ("content_ciphertext", "tool_calls_ciphertext"):
            m.pop(ct, None)
    with c.scope():
        save_merged_conversation(c.env.r, c.key, {**(c.env.db.load_meta(c.cid, owner_id=UID) or {}),
                                                  "messages": run.messages})
    assert c.ids() == ids and _body_bytes(c.rows(True)) == before
    assert len(c.rows()) == len(ids)                               # no orphan copies


# ── 2. Model-visible changes reissue identity ──────────────────────────────────

@pytest.mark.parametrize("encrypted", [False, True])
def test_interrupt_mark_and_continue_strip_reissue_tail_identity(env, encrypted):
    c = Conv(env, rounds(2), encrypted=encrypted)
    tail_id = c.ids()[-1]
    c.session.messages[-1]["content"] = "done 1\n\n" + CHAT_INTERRUPT_MARK
    c.session.messages[-1].pop("content_ciphertext", None)
    c.sync(c.session)
    marked = c.ids()[-1]
    assert marked != tail_id and c.session.messages[-1]["_msg_id"] == marked
    assert c.order()[-1] == marked
    old = message_data.get_message(c.cid, tail_id)
    assert old is not None and message_data.current_successor(c.cid, tail_id, owner_id=UID) == marked
    reloaded = c.reloaded()
    assert reloaded[-1]["content"].endswith(CHAT_INTERRUPT_MARK)


@pytest.mark.parametrize("encrypted", [False, True])
def test_user_edit_reissues_identity_and_relinks_successor(env, encrypted):
    c = Conv(env, rounds(3), encrypted=encrypted)
    ids = c.ids()
    edited = dict(c.reloaded()[4])
    edited.pop("content_ciphertext", None)
    edited.update(content="question 1 (edited)", _content_is_replacement=True)
    with c.scope():
        replace_conversation_message(c.env.r, c.key, 4, edited)
    now = c.ids()
    assert now[4] != ids[4] and now[:4] == ids[:4] and now[5:] == ids[5:]
    assert c.order() == now
    canonical = {r["msg_id"]: r for r in c.rows(True)}
    assert canonical[now[5]]["parent_msg_id"] == now[4]
    anchors, replaced = message_data.get_reference_anchor(c.cid, UID, msg_id=ids[4])
    assert [a["_msg_id"] for a in anchors] == [now[4]] and replaced is False   # refs follow the edit
    assert c.reloaded()[4]["content"] == "question 1 (edited)"


@pytest.mark.parametrize("encrypted", [False, True])
def test_tool_call_truncation_reissues_identity(env, encrypted):
    msgs = rounds(1)
    msgs[1]["tool_calls"].append({"id": "call-extra", "type": "function",
                                  "function": {"name": "synthetic_tool", "arguments": "{}"}})
    c = Conv(env, msgs[:2], encrypted=encrypted)
    run = c.load()
    old = c.ids()[1]
    index = run.truncate_tool_calls_after("call-0")
    assert index == 1
    with c.scope():
        c.env.db.replace_message(c.cid, index, run.messages[index], owner_id=UID, keys=c.keys)
    assert c.ids()[1] != old
    assert [t["id"] for t in c.reloaded()[1]["tool_calls"]] == ["call-0"]


def test_user_metadata_rendered_to_model_is_part_of_identity(env):
    c = Conv(env, rounds(1))
    old = c.ids()[0]
    c.session.messages[0]["metadata"] = {**c.session.messages[0]["metadata"], "device_id": "device-b"}
    replace_conversation_message(c.env.r, c.key, 0, dict(c.session.messages[0]))
    assert c.ids()[0] != old


def test_assistant_audio_metadata_is_not_model_visible(env):
    c = Conv(env, rounds(1))
    ids = c.ids()
    assert message_data.update_message_metadata(c.cid, ids[-1], {"audio": {"url": "https://example.invalid/a"}})
    assert c.ids() == ids
    with pytest.raises(ValueError, match="new message identity"):
        message_data.update_message_metadata(c.cid, ids[0], {"device_id": "elsewhere"})


def test_keyless_ciphertext_change_cannot_keep_identity(env):
    c = Conv(env, rounds(1), encrypted=True)
    first = dict(message_data.get_message(c.cid, c.ids()[0]))
    other = Conv(env, [{"role": "user", "content": "different"}], encrypted=True)
    first["content_ciphertext"] = message_data.get_message(other.cid, other.ids()[0])["content_ciphertext"]
    first.pop("content", None)
    old = c.ids()[0]
    replace_conversation_message(c.env.r, c.key, 0, first)         # no K_conv in scope
    assert c.ids()[0] != old


# ── 3. Lowest-layer guard ───────────────────────────────────────────────────────

def test_direct_row_overwrite_with_new_content_is_refused(env):
    c = Conv(env, rounds(1))
    row = message_data.get_message(c.cid, c.ids()[0])
    with pytest.raises(message_data.MessageIdentityViolation, match="content"):
        message_data.save_message({**row, "conversation_id": c.cid, "user_id": UID, "content": "rewritten"})
    message_data.save_message({**row, "conversation_id": c.cid, "user_id": UID})   # identical: allowed


# ── 4. Client anchors ───────────────────────────────────────────────────────────

def test_regenerate_anchor_follows_reissue_but_not_discard(env):
    c = Conv(env, rounds(2))
    reply = c.ids()[-1]
    c.session.messages[-1]["content"] = "done 1\n\n" + CHAT_INTERRUPT_MARK
    c.sync(c.session)
    session = c.load()
    assert session.messages[session.index_of(reply)]["_msg_id"] == c.ids()[-1]
    first_reply = c.ids()[3]
    session.truncate_after(c.ids()[0], consent=True)
    c.sync(session)
    session = c.load()
    with pytest.raises(MessageNotFound):
        session.index_of(first_reply)


# ── 5. Summary prefix by ordered ids ─────────────────────────────────────────────

@pytest.mark.parametrize("encrypted", [False, True])
def test_summary_survives_tail_change_and_drops_on_prefix_reissue(env, encrypted):
    c = Conv(env, rounds(8), encrypted=encrypted)
    assert c.compact().startswith("ok:")
    state, active = c.state()
    assert state["history_digest_version"] == stable.IDENTITY_DIGEST_VERSION
    c.session = c.load()
    c.session.messages[-1]["content"] = "tail edit"
    c.session.messages[-1].pop("content_ciphertext", None)
    c.sync(c.session)
    conv = c.ensure(c.reloaded())
    assert conv["active_context_summary_id"] == active.id
    edited = dict(c.reloaded()[1])
    edited.pop("content_ciphertext", None)
    edited.update(content="inside summary", _content_is_replacement=True)
    with c.scope():
        replace_conversation_message(c.env.r, c.key, 1, edited)
    conv = c.ensure(c.reloaded())
    assert conv["active_context_summary_id"] is None
    assert c.state()[0]["reason"] == "summarized_history_rewritten"


def test_prefix_reissue_during_summary_defeats_commit_but_tail_append_does_not(env):
    c = Conv(env, rounds(8))

    def append_tail():
        run = c.load()
        run.append({"role": "user", "content": "arrived during summary"})
        c.sync(run)

    env.during_summary = append_tail
    assert c.compact().startswith("ok:")
    before, _ = c.state()

    def edit_prefix():
        edited = dict(c.reloaded()[2])
        edited.update(content="edited during summary")
        replace_conversation_message(c.env.r, c.key, 2, edited)

    run = c.load()
    for m in rounds(4, start=8):
        run.append(dict(m))
    c.sync(run)
    env.during_summary = edit_prefix
    assert c.compact() in ("skip:summary_source_changed", "skip:concurrent_generation")
    assert c.state()[0]["projection_id"] != before["projection_id"] or c.state()[0] == before


def test_identity_state_has_no_content_digests(env):
    c = Conv(env, rounds(8), encrypted=True)
    assert c.compact().startswith("ok:")
    meta_json = get_conn().execute("SELECT meta_json FROM conversations WHERE id=?", (c.cid,)).fetchone()[0]
    reloaded = c.reloaded()
    with c.scope():
        prepared = context_policy._prepared({"encrypted": True, "messages": reloaded})  # noqa: SLF001
    for message in prepared:
        assert stable.message_digest(message) not in meta_json
    for end in range(1, len(prepared) + 1, 7):
        assert stable.chain_digest(prepared, 0, end) not in meta_json


# ── 6. Migration v2 -> v3 ─────────────────────────────────────────────────────────

def _as_v2_era(monkeypatch):
    """Make the product behave like the previous release (content digests only)."""
    real_initial = stable.initial_state

    def initial(*a, **k):
        k.pop("identity_field", None)
        return real_initial(*a, **k)

    def no_adopt(*_a, **_k):
        raise stable.ProjectionFailure("history_identity_incomplete")
    monkeypatch.setattr(context_policy.stable, "initial_state", initial)
    monkeypatch.setattr(context_policy.stable, "adopt_identity", no_adopt)


@pytest.mark.parametrize("encrypted", [False, True])
def test_verified_v2_summary_is_rekeyed_with_its_decisions(env, monkeypatch, encrypted):
    c = Conv(env, rounds(8), encrypted=encrypted)
    with monkeypatch.context() as m:
        _as_v2_era(m)
        assert c.compact().startswith("ok:")
    v2, active = c.state()
    assert v2["history_digest_version"] == stable.HISTORY_DIGEST_VERSION
    conv = c.ensure(c.reloaded())
    v3, _ = c.state()
    assert v3["history_digest_version"] == stable.IDENTITY_DIGEST_VERSION
    for key in ("projection_id", "generation", "reason", "active_summary_id", "tail_start"):
        assert v3[key] == v2[key]
    assert v3["identity_adopted_from"] == 2 and conv["active_context_summary_id"] == active.id


def test_v2_summary_whose_source_was_edited_in_place_is_not_adopted(env, monkeypatch):
    """Old releases rewrote rows under the same id; such a summary must not be trusted."""
    c = Conv(env, rounds(8))
    with monkeypatch.context() as m:
        _as_v2_era(m)
        assert c.compact().startswith("ok:")
    first = c.ids()[0]
    with get_conn() as conn:   # the old in-place write path, deliberately bypassing the guard
        conn.execute("UPDATE messages SET content='legacy in-place edit' WHERE conversation_id=? AND msg_id=?",
                     (c.cid, first))
    conv = c.ensure(c.reloaded())
    state, _ = c.state()
    assert conv["active_context_summary_id"] is None
    assert state["reason"] == "summarized_history_rewritten"
    assert state["history_digest_version"] == stable.IDENTITY_DIGEST_VERSION


def test_adopted_legacy_boundary_keeps_its_unverified_label(env, monkeypatch):
    c = Conv(env, rounds(8))
    with monkeypatch.context() as m:
        _as_v2_era(m)
        c.ensure(c.reloaded())
    v2, _ = c.state()
    assert v2["reason"] == "legacy_adoption"
    c.ensure(c.reloaded())
    v3, _ = c.state()
    assert v3["reason"] == "legacy_adoption" and v3["history_digest_version"] == stable.IDENTITY_DIGEST_VERSION


# ── 7. Keyless upgrades and verified re-encoding ───────────────────────────

def _client_encrypt(messages, key):
    from flops_agent.crypto import aes_gcm_encrypt
    import base64
    out = []
    for m in messages:
        m = dict(m)
        for plain, ct in (("content", "content_ciphertext"), ("tool_calls", "tool_calls_ciphertext"),
                          ("reasoning_content", "reasoning_content_ciphertext")):
            if plain in m:
                value = m.pop(plain)
                m.pop(ct, None)
                m[ct] = base64.b64encode(aes_gcm_encrypt(json.dumps(value).encode(), key)).decode()
        out.append(m)
    return out


@pytest.mark.parametrize("payload", ["unchanged", "changed", "corrupt", "reordered", "missing-ids", "empty"])
def test_keyless_upgrade_is_rejected_without_writes(env, monkeypatch, payload):
    import server
    monkeypatch.setattr(server, "redis_client_user", env.r)
    c = Conv(env, rounds(8))
    assert c.compact().startswith("ok:")
    # Add an existing plaintext version. A rejected upgrade must preserve it
    # along with the canonical rows, without manufacturing new orphan rows.
    tail = c.reloaded()[-1]
    replace_conversation_message(env.r, c.key, len(c.ids()) - 1, {**tail, "content": "edited tail"})
    assert any(not row["is_canonical"] for row in c.rows())
    client = c.reloaded()
    if payload == "changed":
        client[0] = {**client[0], "content": "different model input"}
    elif payload == "reordered":
        client[0], client[1] = client[1], client[0]
    elif payload == "missing-ids":
        client = [{k: v for k, v in row.items() if k != "_msg_id"} for row in client]
    elif payload == "empty":
        client = []
    encrypted = _client_encrypt(client, os.urandom(32))
    if payload == "corrupt":
        encrypted[0]["content_ciphertext"] = "invalid ciphertext"

    def snapshot():
        conn = get_conn()
        metadata = conn.execute("SELECT * FROM conversations WHERE id=?", (c.cid,)).fetchone()
        summaries = conn.execute("SELECT * FROM compactions WHERE conversation_id=? ORDER BY id", (c.cid,))
        redis_keys = {key: env.r.execute_command("DUMP", key, NEVER_DECODE=True) for key in env.r.scan_iter(match=f"*{c.cid}*")}
        return c.rows(), tuple(metadata), [tuple(row) for row in summaries], redis_keys

    before = snapshot()
    before_state = c.state()
    body = {"k_conv_blob": "synthetic-blob", "messages": encrypted}
    for _ in range(2):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(server.upgrade_conversation_to_encrypted(c.cid, body, user_id=UID))
        assert exc.value.status_code == 409
        assert snapshot() == before
    assert c.state() == before_state
    assert not c.load().meta["encrypted"]


def test_verified_reencode_is_checked_and_rolls_back_in_sqlite(env):
    c = Conv(env, [{"role": "user", "content": "original"}])
    before = c.rows()
    key = os.urandom(32)
    old = message_data.get_message(c.cid, c.ids()[0])
    assert old is not None
    plain = {field: value for field, value in old.items() if value is not None}
    encrypted = _client_encrypt([plain], key)[0]
    changed = _client_encrypt([{**plain, "content": "changed"}], key)[0]
    with pytest.raises(message_data.MessageIdentityViolation):
        message_data.save_message(changed, reencode_key=key)
    with pytest.raises(message_data.MessageIdentityViolation):
        message_data.save_message(encrypted, reencode_key=os.urandom(32))
    assert c.rows() == before

    class CancelWrite(Exception):
        pass

    with pytest.raises(CancelWrite), transaction(immediate=True) as conn:
        message_data.save_message(encrypted, connection=conn, reencode_key=key)
        written = c.rows()
        assert len(written) == 1
        assert written[0]["msg_id"] == old["_msg_id"]
        assert written[0]["content"] is None
        assert written[0]["content_ciphertext"]
        raise CancelWrite
    assert c.rows() == before


def test_bound_agent_run_stores_tool_and_assistant_with_a_per_run_key(env, monkeypatch):
    from agent.conversation_system.agent_run_crypto import AgentRunCrypto, active_agent_run_crypto
    from agent.conversation_system.protected_reply import RunAuthorization, active_run_authorization
    from agent.conversation_system.store import patch_conversation_root_meta
    from agent.identity_system.storage import _agent_record_key

    c = Conv(env, [{"role": "user", "content": "ordinary question"}])
    aid = "synthetic-run-crypto-agent"
    env.r.set(_agent_record_key(UID, aid), json.dumps({"encrypted": True, "k_agent_blob": "synthetic-wrap"}))
    assert patch_conversation_root_meta(env.r, c.key, {"bound_agent_id": aid})
    auth = RunAuthorization.admit(env.r, UID, c.cid, aid)
    assert auth is not None
    scope = AgentRunCrypto(auth, "synthetic-run", b"a" * 32)
    secret = "synthetic protected content"
    token = active_agent_run_crypto.set(scope)
    auth_token = active_run_authorization.set(auth)
    try:
        env.db.append_messages(c.cid, [
            {"role": "tool", "run_id": scope.run_id, "content": secret, "tool_call_id": "synthetic-call"},
            {"role": "assistant", "run_id": scope.run_id, "content": secret, "reasoning_content": secret,
             "metadata": {"responses_history": secret, "background_event_anchor": "synthetic-event"}},
        ], owner_id=UID)
    finally:
        active_run_authorization.reset(auth_token)
        active_agent_run_crypto.reset(token)

    history = c.reloaded()
    assert [m.get("content") for m in history] == ["ordinary question", None, None]
    assert secret not in repr(c.rows())
    assert secret not in env.r.get(c.key)
    assert [scope.open(m, env.r)["content"] for m in history[1:]] == [secret, secret]
    assert scope.open(history[-1], env.r)["reasoning_content"] == secret
    assert scope.open(history[-1], env.r)["metadata"]["responses_history"] == secret
    assert history[-1]["metadata"]["background_event_anchor"] == "synthetic-event"

    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "FlopsDesktop"))
    from python_core.client.srp_client import decrypt_agent_run_message_local

    def open_in_core(binding):
        return decrypt_agent_run_message_local(
            history[-1], user_id=UID, conversation_id=c.cid, binding=binding, agent_key=scope.agent_key,
        )

    assert open_in_core(auth.binding_revision)["content"] == secret
    assert open_in_core(auth.binding_revision)["metadata"]["responses_history"] == secret
    assert open_in_core((aid, "revoked", auth.binding_revision[2])) == history[-1]

    original_ids = c.ids()
    token = active_agent_run_crypto.set(scope)
    try:
        opened = scope.open(history[-1], env.r)
        opened["metadata"]["extra_internal_detail"] = secret
        env.db.replace_message(c.cid, 2, opened, owner_id=UID)
    finally:
        active_agent_run_crypto.reset(token)
    assert c.ids() == original_ids
    assert all(secret not in repr(row) for row in c.rows())

    from agent.conversation_system.compress import prepare_context_history_message

    with pytest.raises(PermissionError, match="requires a keyed Agent run"):
        prepare_context_history_message(history[-1])
    followup = AgentRunCrypto(auth, "followup-run", scope.agent_key)
    continuation_token = active_agent_run_crypto.set(followup)
    try:
        assert prepare_context_history_message(history[-1])["content"] == secret
    finally:
        active_agent_run_crypto.reset(continuation_token)
    assert AgentRunCrypto(auth, "different-run", scope.agent_key).key != scope.key
    with pytest.raises(PermissionError, match="scope mismatch"):
        AgentRunCrypto(auth, "different-run", scope.agent_key).open(history[-1], env.r)
    c.sync(c.load())
    assert all(secret not in repr(row) for row in c.rows())
    assert patch_conversation_root_meta(env.r, c.key, {"bound_agent_id": ""})
    with pytest.raises(PermissionError, match="authorization expired"):
        scope.open(history[-1], env.r)


def test_protected_run_seals_summary_and_suspended_interaction(env):
    from agent.conversation_system.agent_run_crypto import AgentRunCrypto, active_agent_run_crypto, open_interaction
    from agent.conversation_system.protected_reply import RunAuthorization
    from agent.conversation_system.store import patch_conversation_root_meta
    from agent.identity_system.storage import _agent_record_key
    from flops_agent.seams.compaction_store import CompactionRecord

    c = Conv(env, [{"role": "user", "content": "ordinary question"}])
    aid = "synthetic-summary-and-suspension-agent"
    env.r.set(_agent_record_key(UID, aid), json.dumps({"encrypted": True, "k_agent_blob": "synthetic-wrap"}))
    assert patch_conversation_root_meta(env.r, c.key, {"bound_agent_id": aid})
    authorization = RunAuthorization.admit(env.r, UID, c.cid, aid)
    assert authorization is not None
    scope = AgentRunCrypto(authorization, "synthetic-first", b"k" * 32)
    private = "synthetic summary and suspended question content"
    visible = {"kind": "ask_user_question", "run_id": scope.run_id, "tool_call_id": "synthetic-call"}
    token = active_agent_run_crypto.set(scope)
    try:
        c.env.db.patch_meta(c.cid, {
            "pending_user_interaction": {**visible, "questions": [private]},
        }, owner_id=UID)
        assert persistence.compare_and_swap(
            UID, c.cid, None, {"projection_id": "synthetic", "active_summary_id": "synthetic-sum", "tail_start": 1},
            CompactionRecord(id="synthetic-sum", summary_text=private, covers_exclusive_end=1),
        )
        stored = json.loads(env.r.get(c.key))["pending_user_interaction"]
        from agent.tools.general import data as visual_data
        graphic = visual_data.create_visual(UID, private, "svg", f"<svg><text>{private}</text></svg>")
        assert graphic["title"] == private and private in graphic["code"]
    finally:
        active_agent_run_crypto.reset(token)
    assert private not in repr(stored)
    assert all(stored[key] == value for key, value in visible.items())
    assert private not in "\n".join(get_conn().iterdump())
    assert visual_data.get_visual(graphic["id"], UID)["code"] == ""

    later = AgentRunCrypto(authorization, "synthetic-next", scope.agent_key)
    token = active_agent_run_crypto.set(later)
    try:
        assert open_interaction(stored, "suspend")["questions"] == [private]
        assert persistence.load_record(UID, c.cid, "synthetic-sum").summary_text == private
        assert patch_conversation_root_meta(env.r, c.key, {"bound_agent_id": ""})
        with pytest.raises(PermissionError, match="authorization expired"):
            open_interaction(stored, "suspend")
    finally:
        active_agent_run_crypto.reset(token)
