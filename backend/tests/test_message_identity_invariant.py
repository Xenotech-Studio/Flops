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


# ── 5. Summary prefix by ordered ids ─────────────────────────────────────────────


# ── 6. Migration v2 -> v3 ─────────────────────────────────────────────────────────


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


