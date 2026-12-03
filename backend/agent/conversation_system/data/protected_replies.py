"""Ciphertext-only storage for protected reply continuations."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Coroutine, cast

from ..protected_reply_envelope import Purpose, ReplyScope, open_envelope, seal

TIMEOUT = 8.0
NO_EXPIRY = 0.0


class ProtectedReplyStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        with self._connect() as db:
            db.executescript("""
              CREATE TABLE IF NOT EXISTS offers (
                id TEXT NOT NULL, scope TEXT NOT NULL, expires REAL NOT NULL,
                options_ciphertext TEXT NOT NULL, context_ciphertext TEXT NOT NULL,
                PRIMARY KEY (scope, id)
              );
              CREATE TABLE IF NOT EXISTS turns (
                scope TEXT NOT NULL, id TEXT NOT NULL, offer_id TEXT NOT NULL,
                input_ciphertext TEXT NOT NULL, output_ciphertext TEXT,
                state TEXT NOT NULL CHECK (state IN ('pending', 'complete', 'cancelled', 'failed')),
                PRIMARY KEY (scope, id),
                FOREIGN KEY (scope, offer_id) REFERENCES offers(scope, id)
              );
              CREATE UNIQUE INDEX IF NOT EXISTS pending_turn ON turns(scope) WHERE state='pending';
            """)

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _scope(scope: ReplyScope) -> str:
        return json.dumps(asdict(scope), sort_keys=True)

    def publish(self, scope: ReplyScope, key: bytes, identifier: str, options: list[str],
                messages: list[dict[str, Any]], expires: float, model: str,
                *, authorized: Callable[[ReplyScope], bool] | None = None,
                can_replace_unpublished: Callable[[ReplyScope], bool] | None = None) -> bool:
        encoded = self._scope(scope)
        options_ct = seal(key, scope, "options", identifier, options)
        context_ct = seal(key, scope, "model-context", identifier, {"messages": messages, "model": model})
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if authorized is not None and not authorized(scope):
                return False
            existing = db.execute(
                "SELECT 1 FROM offers WHERE scope=? AND id=? LIMIT 1",
                (encoded, identifier),
            ).fetchone()
            if existing is not None:
                has_turns = db.execute(
                    "SELECT 1 FROM turns WHERE scope=? AND offer_id=? LIMIT 1",
                    (encoded, identifier),
                ).fetchone() is not None
                if has_turns or can_replace_unpublished is None or not can_replace_unpublished(scope):
                    return False
                db.execute(
                    "UPDATE offers SET expires=?, options_ciphertext=?, context_ciphertext=? "
                    "WHERE scope=? AND id=?",
                    (expires, options_ct, context_ct, encoded, identifier),
                )
            else:
                db.execute(
                    "INSERT INTO offers VALUES (?, ?, ?, ?, ?)",
                    (identifier, encoded, expires, options_ct, context_ct),
                )
            if authorized is not None:
                # We just verified under BEGIN IMMEDIATE that (encoded, identifier) is the
                # current authorized tail for (account_id, conversation_id), so any other
                # offer for this conversation is strictly older and superseded.
                db.execute(
                    "DELETE FROM offers "
                    "WHERE json_extract(scope,'$.account_id')=? AND json_extract(scope,'$.conversation_id')=? "
                    "AND NOT (scope=? AND id=?) "
                    "AND NOT EXISTS (SELECT 1 FROM turns t WHERE t.scope=offers.scope AND t.offer_id=offers.id)",
                    (scope.account_id, scope.conversation_id, encoded, identifier),
                )
                db.execute(
                    "UPDATE offers SET options_ciphertext='',context_ciphertext='' "
                    "WHERE json_extract(scope,'$.account_id')=? AND json_extract(scope,'$.conversation_id')=? "
                    "AND NOT (scope=? AND id=?) "
                    "AND (options_ciphertext!='' OR context_ciphertext!='')",
                    (scope.account_id, scope.conversation_id, encoded, identifier),
                )
            return True

    def has_unexpired_finite_offer(self, scope: ReplyScope, identifier: str) -> bool:
        """True only for pre-patch offers carrying a finite unexpired TTL (> now)."""
        with self._connect() as db:
            found = db.execute(
                "SELECT 1 FROM offers "
                "WHERE scope=? AND id=? AND options_ciphertext!='' AND expires>0 AND expires>? LIMIT 1",
                (self._scope(scope), identifier, time.time()),
            ).fetchone()
        return found is not None

    def has_active_offers(self, uid: str, cid: str) -> bool:
        with self._connect() as db:
            found = db.execute(
                "SELECT 1 FROM offers "
                "WHERE json_extract(scope,'$.account_id')=? AND json_extract(scope,'$.conversation_id')=? "
                "AND (options_ciphertext!='' OR context_ciphertext!='') LIMIT 1",
                (uid, cid),
            ).fetchone()
        return found is not None

    def prune_stale_offers(
        self, uid: str, cid: str,
        make_predicate: Callable[[], Callable[[ReplyScope], bool] | None],
    ) -> int:
        """Scrub only offers positively proven stale using live state read inside BEGIN IMMEDIATE."""
        pruned = 0
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT scope, id FROM offers "
                "WHERE json_extract(scope,'$.account_id')=? AND json_extract(scope,'$.conversation_id')=? "
                "AND (options_ciphertext!='' OR context_ciphertext!='')",
                (uid, cid),
            ).fetchall()
            if not rows:
                return 0
            is_stale = make_predicate()
            if is_stale is None:
                return 0
            for encoded, offer_id in rows:
                try:
                    parsed_scope = ReplyScope(**json.loads(encoded))
                except (TypeError, ValueError):
                    continue
                if not is_stale(parsed_scope):
                    continue
                has_turns = db.execute(
                    "SELECT 1 FROM turns WHERE scope=? AND offer_id=? LIMIT 1",
                    (encoded, offer_id),
                ).fetchone() is not None
                if has_turns:
                    db.execute(
                        "UPDATE offers SET options_ciphertext='',context_ciphertext='' WHERE scope=? AND id=?",
                        (encoded, offer_id),
                    )
                else:
                    db.execute("DELETE FROM offers WHERE scope=? AND id=?", (encoded, offer_id))
                pruned += 1
        return pruned

    def read_offer(self, scope: ReplyScope, identifier: str,
                   authorized: Callable[[ReplyScope], bool]) -> dict[str, Any] | None:
        if not authorized(scope):
            return None
        with self._connect() as db:
            found = db.execute(
                "SELECT options_ciphertext FROM offers "
                "WHERE scope=? AND id=? AND options_ciphertext!='' AND (expires=0 OR expires>?)",
                (self._scope(scope), identifier, time.time()),
            ).fetchone()
        if found is None or not authorized(scope):
            return None
        return {"scope": asdict(scope), "options_id": identifier, "ciphertext": found[0]}

    def history(self, scope: ReplyScope, authorized: Callable[[ReplyScope], bool]) -> list[dict[str, Any]]:
        if not authorized(scope):
            return []
        with self._connect() as db:
            rows = db.execute("SELECT id,input_ciphertext,output_ciphertext FROM turns "
                              "WHERE scope=? AND state='complete' ORDER BY rowid LIMIT 100",
                              (self._scope(scope),)).fetchall()
        if not authorized(scope):
            return []
        return [{"scope": asdict(scope), "turn_id": turn_id, "purpose": purpose, "ciphertext": blob}
                for turn_id, user, answer in rows
                for purpose, blob in (("edited-input", user), ("assistant-result", answer))]

    def history_for(self, uid: str, cid: str, authorized: Callable[[ReplyScope], bool]) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT scope FROM turns WHERE state='complete' AND json_extract(scope,'$.account_id')=? "
                "AND json_extract(scope,'$.conversation_id')=? GROUP BY scope ORDER BY max(rowid) DESC LIMIT 20",
                (uid, cid),
            ).fetchall()
        history: list[dict[str, Any]] = []
        for (encoded,) in reversed(rows):
            history.extend(self.history(ReplyScope(**json.loads(encoded)), authorized))
        return history[-100:]

    def expire_offers(self, now: float) -> None:
        """Drop an expired offer's options and source context, retaining sealed turn history."""
        with self._connect() as db:
            db.execute("DELETE FROM offers WHERE expires>0 AND expires<=? AND NOT EXISTS (SELECT 1 FROM turns t "
                       "WHERE t.scope=offers.scope AND t.offer_id=offers.id)", (now,))
            db.execute("UPDATE offers SET options_ciphertext='',context_ciphertext='' WHERE expires>0 AND expires<=? "
                       "AND (options_ciphertext!='' OR context_ciphertext!='')", (now,))

    async def submit(self, scope: ReplyScope, key: bytes, offer_id: str, turn_id: str, ciphertext: str,
                     authorized: Callable[[ReplyScope], bool],
                     process: Callable[[list[dict[str, Any]], str], Coroutine[Any, Any, str]], *, model: str) -> str:
        if not authorized(scope):
            return "revoked"
        input_payload = open_envelope(key, scope, "edited-input", turn_id, ciphertext)
        if not isinstance(input_payload, dict):
            return "invalid"
        fields = cast(dict[str, Any], input_payload)
        if fields.get("options_id") != offer_id:
            return "invalid"
        text = fields.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 4096:
            return "invalid"
        encoded = self._scope(scope)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            known = db.execute("SELECT input_ciphertext,state FROM turns WHERE scope=? AND id=?",
                               (encoded, turn_id)).fetchone()
            if known is not None:
                prior = open_envelope(key, scope, "edited-input", turn_id, known[0])
                return known[1] if prior == input_payload else "invalid"
            if db.execute("SELECT 1 FROM turns WHERE scope=? AND state='pending'", (encoded,)).fetchone():
                return "busy"
            offer = db.execute(
                "SELECT context_ciphertext FROM offers "
                "WHERE scope=? AND id=? AND context_ciphertext!='' AND (expires=0 OR expires>?)",
                (encoded, offer_id, time.time()),
            ).fetchone()
            if offer is None or not authorized(scope):
                return "revoked"
            prior_context = open_envelope(key, scope, "model-context", offer_id, offer[0])
            if not isinstance(prior_context, dict):
                return "invalid"
            context = cast(dict[str, Any], prior_context)
            if context.get("model") != model:
                return "revoked"
            messages = context.get("messages")
            if not isinstance(messages, list):
                return "invalid"
            messages = cast(list[dict[str, Any]], messages)
            prior = db.execute("SELECT id,input_ciphertext,output_ciphertext FROM turns "
                               "WHERE scope=? AND state='complete' ORDER BY rowid LIMIT 101", (encoded,)).fetchall()
            if len(prior) > 100:
                return "history_limit"
            for prior_id, prior_input, prior_answer in prior:
                for role, purpose, blob in (("user", "edited-input", prior_input),
                                            ("assistant", "assistant-result", prior_answer)):
                    content = open_envelope(key, scope, cast(Purpose, purpose), prior_id, blob)
                    if not isinstance(content, dict) or not isinstance(cast(dict[str, Any], content).get("text"), str):
                        return "invalid"
                    messages.append({"role": role, "content": content["text"]})
            db.execute("INSERT INTO turns VALUES (?, ?, ?, ?, NULL, 'pending')", (encoded, turn_id, offer_id, ciphertext))

        task = asyncio.create_task(process(messages, text))
        state, result = "failed", None
        try:
            deadline = time.monotonic() + TIMEOUT
            while not task.done():
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not authorized(scope):
                    break
                await asyncio.wait({task}, timeout=min(remaining, .05))
            if not authorized(scope):
                state = "cancelled"
            elif task.done():
                answer = task.result()
                if answer.strip():
                    result = seal(key, scope, "assistant-result", turn_id, {"text": answer})
                    state = "complete"
        except Exception:
            # Never expose provider exceptions, request bytes or tool logs.
            pass
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            with self._connect() as db:
                if not authorized(scope):
                    state, result = "cancelled", None
                db.execute("UPDATE turns SET state=?, output_ciphertext=? WHERE scope=? AND id=? AND state='pending'",
                           (state, result, encoded, turn_id))
        return state
