"""v3 projection/plan/usage prepare only the history they read (root-conftest sandbox).

Real: encrypted storage round trips (hybrid_store bounded reload), context_policy
project/plan/ensure/compact, compress usage helpers. Every comparison runs the same
conversation with ``LAZY_PREPARE`` off (the previous eager behaviour) and on, and
requires byte-identical results; decryptions are counted per message id.
"""
import json
import threading
from contextlib import contextmanager
from dataclasses import asdict

import pytest

from agent.conversation_system import compress, context_policy, message_crypto
from agent.conversation_system.data import message as message_data
from agent.conversation_system.store import replace_conversation_message
from flops_agent.engine import stable_compaction as stable
from infra.sqlite import get_conn
from test_message_identity_invariant import MODEL, UID, Conv, _as_v2_era, env, rounds  # noqa: F401

FIXED = 1_234


@contextmanager
def decrypt_log():
    """Message ids whose stored ciphertext is decrypted while the block runs."""
    seen: list[str] = []
    original = message_crypto.decrypt_message_for_use

    def counting(message, key):
        seen.append(str(message.get("_msg_id")))
        return original(message, key)

    message_crypto.decrypt_message_for_use = counting
    try:
        yield seen
    finally:
        message_crypto.decrypt_message_for_use = original


def conversation(c, messages=None):
    """The in-memory conversation a request holds after ensure (bounded reload)."""
    return c.ensure(messages if messages is not None else c.reloaded())


def run(c, conv, fn, *, lazy):
    context_policy.LAZY_PREPARE = lazy
    try:
        with c.scope(), decrypt_log() as seen:
            return fn(conv), seen
    finally:
        context_policy.LAZY_PREPARE = True


def project(conv):
    return context_policy.project(conv, fixed_overhead_tokens=FIXED, format_metadata=compress._default_format_metadata)  # noqa: SLF001


def dump(result):
    return json.dumps(asdict(result) if hasattr(result, "__dataclass_fields__") else result,
                      ensure_ascii=False, sort_keys=True, default=str)


def compare(c, conv, fn):
    eager, eager_seen = run(c, conv, fn, lazy=False)
    lazy, lazy_seen = run(c, conv, fn, lazy=True)
    assert dump(lazy) == dump(eager)
    return eager_seen, lazy_seen


def needed_prefix_ids(c, conv):
    state = conv[stable.STATE_KEY]
    ids = [m["_msg_id"] for m in conv["messages"]]
    return {ids[i] for i in state["reinject_indices"]} | {ids[i - 1] for i in state["reinject_indices"]}


@pytest.mark.parametrize("reinject", [True, False])
def test_projection_is_identical_and_decrypts_only_reinjected_turns(env, reinject):
    c = Conv(env, rounds(8), encrypted=True)
    assert c.compact().startswith("ok:")
    if not reinject:
        state, _ = c.state()
        assert context_policy.persistence.compare_and_swap(UID, c.cid, state["projection_id"],
                                                          {**state, "reinject_indices": []})
    conv = conversation(c)
    state = conv[stable.STATE_KEY]
    assert state["history_digest_version"] == stable.IDENTITY_DIGEST_VERSION
    eager_seen, lazy_seen = compare(c, conv, project)
    prefix = {m["_msg_id"] for m in conv["messages"][:state["tail_start"]]}
    assert prefix <= set(eager_seen)                                  # old behaviour: whole prefix
    assert set(lazy_seen) == (needed_prefix_ids(c, conv) if reinject else set())
    assert len(lazy_seen) == len(set(lazy_seen))


def test_usage_and_budget_helpers_are_identical(env):
    c = Conv(env, rounds(8), encrypted=True)
    assert c.compact().startswith("ok:")
    conv = conversation(c)
    compare(c, conv, lambda x: compress.prepare_context_projection(
        x, primary_system_l1_tokens=900, tools_schema_l1_tokens=300, model_id=MODEL))
    compare(c, conv, lambda x: compress.combined_projection_decision_tokens(
        x, 0, 0, primary_system_l1_tokens=900, tools_schema_l1_tokens=300, model_id=MODEL))


@pytest.mark.parametrize("force", [False, True])
def test_plan_is_identical(env, monkeypatch, force):
    monkeypatch.setattr(compress, "model_max_input_tokens_for", lambda _m: 30_000)
    c = Conv(env, rounds(8), encrypted=True)
    assert c.compact().startswith("ok:")
    session = c.load()
    for message in rounds(8, start=8):
        session.append(message)
    c.sync(session)
    conv = conversation(c)
    _, lazy_seen = compare(c, conv, lambda x: context_policy.plan(
        x, model_id=MODEL, fixed_overhead_tokens=FIXED, force=force))
    plan, _ = run(c, conv, lambda x: context_policy.plan(x, model_id=MODEL, fixed_overhead_tokens=FIXED,
                                                        force=True), lazy=True)
    assert plan is not None
    assert set(lazy_seen) <= needed_prefix_ids(c, conv)


@pytest.mark.parametrize("where", ["unused_prefix", "reinjected_tool", "reinjected_call"])
def test_corrupted_ciphertext_matches_previous_behaviour(env, where):
    c = Conv(env, rounds(8), encrypted=True)
    assert c.compact().startswith("ok:")
    conv = conversation(c)
    state = conv[stable.STATE_KEY]
    index = {"unused_prefix": 0, "reinjected_tool": state["reinject_indices"][-1],
             "reinjected_call": state["reinject_indices"][-1] - 1}[where]
    row = dict(conv["messages"][index])
    field = "tool_calls_ciphertext" if where == "reinjected_call" else "content_ciphertext"
    assert row.get(field)
    row[field] = row[field][:-8] + ("A" * 8)                         # authentic tag no longer verifies
    conv["messages"][index] = row
    compare(c, conv, project)


def test_missing_key_fails_exactly_where_ciphertext_must_be_read(env):
    c = Conv(env, rounds(8), encrypted=True)
    assert c.compact().startswith("ok:")
    conv = conversation(c)
    context_policy.LAZY_PREPARE = False
    with pytest.raises(ValueError, match="K_conv missing"):
        project(conv)                                                 # old: any stored ciphertext
    context_policy.LAZY_PREPARE = True
    with pytest.raises(ValueError, match="K_conv missing"):
        project(conv)                                                 # new: reinjected rows are sealed
    state = conv[stable.STATE_KEY]
    no_reinject = {**conv, stable.STATE_KEY: {**state, "reinject_indices": []}}
    keyed, _ = run(c, no_reinject, project, lazy=False)
    assert dump(project(no_reinject)) == dump(keyed)                 # plaintext tail only: nothing sealed read
    keyless_reload = {**no_reinject, "messages": [message_data.get_message(c.cid, m["_msg_id"])
                                                  for m in no_reinject["messages"]]}
    with pytest.raises(ValueError, match="K_conv missing"):
        project(keyless_reload)                                       # sealed tail is never guessed


def test_v2_and_unsummarized_conversations_keep_eager_preparation(env, monkeypatch):
    with monkeypatch.context() as m:
        _as_v2_era(m)
        v2 = Conv(env, rounds(8), encrypted=True)
        assert v2.compact().startswith("ok:")
        conv = {**v2.ensure(v2.reloaded())}
    assert conv[stable.STATE_KEY]["history_digest_version"] == stable.HISTORY_DIGEST_VERSION
    with v2.scope():
        assert context_policy._projection_input(conv, conv[stable.STATE_KEY])[1] is None  # noqa: SLF001
    compare(v2, conv, project)
    fresh = Conv(env, rounds(8), encrypted=True)
    conv = conversation(fresh)
    assert conv["active_context_summary_id"] is None
    compare(fresh, conv, project)
    compare(fresh, conv, lambda x: context_policy.plan(x, model_id=MODEL, fixed_overhead_tokens=FIXED, force=True))


def test_new_compaction_and_prefix_rewrite_fallback_project_identically(env):
    c = Conv(env, rounds(8), encrypted=True)
    assert c.compact().startswith("ok:")
    session = c.load()
    for message in rounds(6, start=8):
        session.append(message)
    c.sync(session)
    assert c.compact().startswith("ok:")                              # real incremental generation
    compare(c, conversation(c), project)
    edited = dict(c.reloaded()[1])
    edited.pop("content_ciphertext", None)
    edited.update(content="edited inside the newest summary", _content_is_replacement=True)
    with c.scope():
        replace_conversation_message(c.env.r, c.key, 1, edited)
    conv = conversation(c)
    assert c.state()[0]["reason"] == "summarized_history_rewritten"
    compare(c, conv, project)


def test_projection_follows_the_snapshot_it_is_given_and_never_mutates_it(env):
    c = Conv(env, rounds(8), encrypted=True)
    assert c.compact().startswith("ok:")
    conv = conversation(c)
    before = json.dumps(conv["messages"], sort_keys=True, default=str)
    meta_before = get_conn().execute("SELECT meta_json FROM conversations WHERE id=?", (c.cid,)).fetchone()[0]
    results: list[str] = []
    errors: list[BaseException] = []

    def worker():
        try:
            with c.scope():
                results.append(dump(project(conv)))
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors and len(set(results)) == 1
    assert json.dumps(conv["messages"], sort_keys=True, default=str) == before    # no plaintext written back
    assert all(not (m.get("content") and m.get("content_ciphertext")) for m in conv["messages"][:5])
    assert get_conn().execute("SELECT meta_json FROM conversations WHERE id=?", (c.cid,)).fetchone()[0] == meta_before
    session = c.load()
    session.messages[-1]["content"] = "tail rewritten between requests"
    session.messages[-1].pop("content_ciphertext", None)
    c.sync(session)
    newer = conversation(c)
    eager, _ = run(c, newer, project, lazy=False)
    with c.scope():
        assert dump(project(newer)) == dump(eager) and "tail rewritten" in dump(eager)
