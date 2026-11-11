# Durable input delivery

SQLite `conversation_inbound` is the receipt and scheduling authority. Redis
contains only notifications/caches after the legacy migration. A receipt is
returned only after COMMIT. `(user_id, conversation_id, client_msg_id)` identifies
one logical input; equal text with different IDs remains distinct. A conflicting
payload for an existing ID is rejected. Encrypted conversations reject plaintext
inbound records even if a cache incorrectly claims they are unencrypted.

The inbox has one job: an input the client sent is never lost before it reaches
history. States are `pending`, `waiting_key`, `delivered` (final: it is in history)
and `cancelled`. Nothing is leased or reserved. A conversation has at most one
active run, and only that run delivers; delivery appends the user message and sets
`state='delivered'`/`message_id`/`delivered_at` in one SQLite transaction that first
re-checks the state, so a repeated attempt appends nothing. A deterministic message
ID backs this up.

After delivery the inbox is done. Answering the input is the run's job: run end,
user stop and hot-reload resume do no inbox bookkeeping, and a resumed run continues
from the history that already contains the input. The inbox therefore never replays
a delivered input, and never tracks whether the reply succeeded (that is visible in
history). Rows `completed`/`failed` were written by the retired lease protocol
(2026-10-28 .. 2026-11-11) and are kept as history; `processing` rows are returned to
`pending` once at startup.

Pending inputs survive process restarts. The server scans SQLite every ten seconds;
missing conversation/agent keys leave `waiting_key` records. Opening an unlocked
client supplies transient keys in a wakeup request. No keys are persisted in the
inbox. Explicit injection changes the same record's delivery preference; the
runner uses the same transactional delivery path at an input boundary.

## Upgrade

1. Build/test isolated checkouts. Do not expose partial backend edits to reload.
2. Before production DDL, perform an online SQLite backup and migration:

   `PYTHONPATH=backend python -m agent.conversation_system.data.migrate_inbound --database /path/flops.sqlite --backup /safe/path/before-inbound.sqlite`

   SQLite's online backup includes WAL commits. The destination must not already
   exist; `quick_check` verifies it. DDL is additive, transactional and rerunnable.
   Reentry after a successful backup uses `--database` without a second `--backup`.
3. Land the fully tested backend together. On startup, legacy Redis queue items
   are copied with their existing IDs to SQLite. Their Redis copies are removed
   only after commit. Repeating import is idempotent. Unknown legacy formats fail
   closed and remain in Redis for reconciliation.
4. Deploy clients. Legacy DELETE returns `removed=false`: it cannot claim or erase
   an input. Explicit cancellation uses POST `/send_queue/{id}/cancel`, records a
   terminal state and retains payload/receipt. New clients preflight protocol 2
   before sending; an old server cannot consume their local outbox by accident.

## Rollback

Never restore the old backup over a database that has accepted subsequent writes.
Application rollback must first drain/reconcile all outstanding inbound records;
retain the additive tables and receipts so accepted input is not discarded. Keep
protocol-2 clients gated while an older server is installed. A populated inbox
cannot be destructively downgraded by the migration tool.

For an unused migration only, `--database /path/flops.sqlite --rollback` checks that
there are zero receipts and transactionally drops the two new tables. It is safe to
repeat. When receipts exist, leave the tables in place; after reconciliation and
explicit archival/removal of those records, the same command can remove the schema.
The backup is a recovery artifact for a coordinated full database restore, not a
routine application rollback mechanism.

## Delivery versus execution

This protocol guarantees idempotent input admission and atomic context delivery.
Execution after delivery belongs to the run and its hot-reload resume; an external
side effect completed just before a crash requires the tool's own idempotency
mechanism. A failed or user-stopped run leaves the delivered input in history; the
inbox does not re-run it and does not automatically repeat external actions.
