# Timezone rehearsal artifacts

These artifacts are stored outside the modules imported by production. Apply
`flowbase-report-dates.patch` only to an isolated FlowDocServer source export
first. Run `python flowbase SOURCE_DB NEW_PRIVATE_DB` with that export on
`PYTHONPATH`. The command checks actual day/week/month aggregations and aborts
the transaction on any difference.
Run `python flowbase-system CUSTOM_MIGRATED_DB --rehearsal-output NEW_PRIVATE_DB`
to migrate the verified UTC system timestamps. Run it again without the
output option to check that the new file has zero candidates and issues.

Run the FlowTask utility with the matching FlowTaskServer code on `PYTHONPATH`.
Its CLI requires an explicit connection and limits apply to a private isolated
Redis Unix socket. This is an operator requirement as well: a Unix socket alone
does not prove a server is isolated. The Redis audit utility never writes.
Keep backups and undo logs in operator-owned mode-0700 directories.

`bash scripts/timezone-cutover run HOOK_DIRECTORY PRIVATE_STATE_DIRECTORY`
executes reviewed hooks in order. The directory must contain an executable
for each named phase. Supply explicit host-specific hooks rather than placing
production connection strings or credentials in this repository. Every hook
must be bounded, and a nonzero status stops the forward path.

The rollback hook receives the state directory and reads its phase marker.
Before restoring bytes it must prove admission is closed and no writer can
write. For phases before migrate, it only restores service/admission state.
From migrate onward it must check the backup identity and detect writes that
occurred after the failed release. If admission could have reopened, fail
closed until the operator can re-establish isolation and verify write history.
Hooks must support recovery after partial execution and be idempotent.

The runner holds a local flock and records each phase before invoking the hook.
After machine, process, or SIGKILL interruption, invoke the same runner with
`recover` and the same hook/state directories. The runner reopens admission
only when rollback succeeds. The local lock does not fence external writers.
No production hook bundle is supplied or implicitly selected.

`flowtask-strict-read.patch` is a candidate for the task, project, snapshot
and event display paths that use `display_instant`. It rejects persisted naive
timestamps and leaves the legacy-client input normalization intact. It does
not remove other persisted-time fallbacks and must not be applied ahead of
migration and coverage verification.

`test-flowtask-http EXPORT DEPENDENCIES` starts the full FlowTask app on an
ephemeral loopback port. Apply the strict patch to the export first. It checks
real authentication, the strict read before/after migration and rollback, old
client input, numeric epochs, schedule dates and walls, and TTL.
`test-flowdoc-http EXPORT DEPENDENCIES MIGRATED_BACKUP` starts the full FlowDoc
app on another ephemeral loopback port and checks the migrated copy through
its authenticated rows endpoint, including an unrelated user's denial.
Pass `--expect-legacy` with the original backup to check that its row endpoint
rejects unconverted system timestamps. The migrated path also tests old client
datetime input. Unzoned user fields retain their floating wall-time behavior;
fields opted into a report timezone are absolute clocks.

`test-flops-http OVERLAY SQLITE_BACKUP` uses the complete Flops ASGI app and
real token validation with a private copy of a SQLite backup. Export
`backend/infra/time_policy.py`, `backend/agent/identity_system/storage.py`, and
`backend/agent/conversation_system/data/message.py` to the same relative
paths in the overlay. Apply `flops-strict-impressions.patch` and
`flops-strict-message.patch` there. The test checks the real messages route
before and after SQLite migration and rollback and tests the metadata DAO
write boundary. It needs space for a full copy plus SQLite journal and undo.

`maintenance-admission` closes HTTP and WebSocket admission and holds a shared
lock from admission through the end of each admitted request. `test-admission`
tests this with a live in-flight request. The real FlowTask and FlowDoc probes
also close admission and stop/restart their owned loopback worker. These
helpers neither stop production workers nor fence out-of-process writers.

`check-tcp-writers --port PORT --db DB [--allow-pid PID ...]` returns nonzero
if a selected Redis connection cannot be attributed to a listed local PID.
It samples current TCP connections. It cannot fence later reconnects, prove a
PID is quiescent, or inventory clients that have yet to select the DB.

Run `python scripts/timezone-rehearsal/test-cutover` for admission closure,
in-flight drain, failure rollback, and crash recovery in isolated subprocesses.
