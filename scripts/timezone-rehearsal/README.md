# Timezone rehearsal artifacts

These artifacts are stored outside the modules imported by production. Apply
`flowbase-write-only.patch` and then `flowbase-report-dates.patch` to an isolated
FlowDocServer source export. Run
`python flowbase SOURCE_DB NEW_PRIVATE_DB --absolute-fields PRIVATE_INVENTORY.json`
with that export on `PYTHONPATH`. The inventory maps table IDs to lists of field
IDs that have been reviewed as absolute datetimes with a Shanghai legacy default.
Keep it with the protected original backup and rehearsal report for audit and
rollback. An empty mapping preserves all unzoned datetime fields. The command
checks actual day/week/month aggregations and aborts the transaction on any difference.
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
and event display paths that use `display_instant`. The recurrence cutoff,
recycle-bin restore and calendar export also use strict stored instants.
Snapshot listing uses the stored creation clock. Verify that snapshots have
that field before deploying the patch. Legacy-client input normalization
continues at the write boundary.

`test-flowtask-http EXPORT DEPENDENCIES` starts the full FlowTask app on an
ephemeral loopback port. Apply the write-only patch followed by the strict patch to the export first. It checks
real authentication, the strict read before/after migration and rollback, old
client input, numeric epochs, schedule dates and walls, and TTL.
`test-flowdoc-http EXPORT DEPENDENCIES MIGRATED_BACKUP` starts the full FlowDoc
app on another ephemeral loopback port and checks the migrated copy through
its authenticated rows endpoint, including an unrelated user's denial.
Pass `--expect-legacy` with the original backup to check that its row endpoint
rejects unconverted system timestamps. The migrated path also tests old client
datetime input. Unzoned user fields retain their floating wall-time behavior;
fields opted into a report timezone are absolute clocks.

`test-flops-http OVERLAY [SANITIZED_SQLITE_BACKUP]` uses the complete Flops ASGI app and
real token validation with a synthetic fixture by default. Export
`backend/infra/time_policy.py`, `backend/agent/identity_system/storage.py`, and
`backend/agent/conversation_system/data/message.py` to the same relative
paths in an isolated export of the deployed sources. The test checks the real messages route
before and after SQLite migration and rollback and tests the metadata DAO
write boundary. It needs space for a full copy plus SQLite journal and undo.

`maintenance-admission` closes HTTP and WebSocket admission and holds a shared
lock from admission through the end of each admitted request. `test-admission`
tests this with a live in-flight request. The real FlowTask and FlowDoc probes
also close admission and stop/restart their owned loopback worker. These
helpers neither stop production workers nor fence out-of-process writers.

`test-screen-services FLOWTASK_EXPORT FLOWDOC_EXPORT` launches all three full
ASGI apps in new Screen sessions on independent loopback ports. It requires
the database sandbox, closes admission and changes generation to reject late
requests to a still-listening old app, stops only its recorded worker PID
identities, rejects additional Redis peers, migrates an isolated FlowTask
fixture, restarts and performs authenticated reads, then stops and rolls back.
The production Screen sessions also use Uvicorn but have reload supervisors.
The fixture deliberately does not run a reload supervisor or signal production.

`test-flops-redis-roots RDB SQLITE_EVIDENCE` restores an existing RDB into a
private socket-only process and rehearses root clock conversion and rollback.
Root created/updated clocks use matching owner-and-conversation SQLite epochs
as evidence where available. Shanghai defaults are counted separately.

`flowbase-system` also migrates change-feed server clocks, catalog clocks and
known timestamp leaves in historical JSON. It uses recorded schema versions to
distinguish an old date from a datetime after a field type change. Run
`test-flowbase-history MIGRATED_DB` with the patched FlowDoc export on
`PYTHONPATH` to verify strict change-feed replay and legacy rejection.

The host controls can be rehearsed without changing the host network:

```sh
sudo -n unshare --net --fork sh -c 'ip link set lo up && exec python3 -u "$1"' \
  rehearsal "$PWD/scripts/timezone-rehearsal/test-host-cutover-isolation"
```

This test blocks new connections to only the three service ports inside an
empty disposable namespace. Existing sockets can still send work, so the
rule is usable for first-stage ingress closure only. A second test on a
disposable Redis verifies that Redis 6 ACL key patterns apply across selected
logical databases, including an unrelated DB. The shared host's unrestricted
default Redis identity cannot be fenced per logical DB using this rule.

`check-tcp-writers --port PORT --db DB [--allow-pid PID ...]` returns nonzero
if a selected Redis connection cannot be attributed to a listed local PID.
It samples current TCP connections. It cannot fence later reconnects, prove a
PID is quiescent, or inventory clients that have yet to select the DB.

Run `python scripts/timezone-rehearsal/test-cutover` for admission closure,
in-flight drain, failure rollback, and crash recovery in isolated subprocesses.

The FlowTask and FlowBase release candidates are tested in their isolated
source exports with `test-flowtask-http` and `test-write-only flowbase`.
The Flops online SQLite tool preserves original values in
`flops_timezone_online_undo` and checks original row identity and clock
payload before updating. Use the read-only scan to verify remaining fields.

`flops-redis-field-cas` plans root and impression clock changes together.
Pass `--sqlite-evidence` to classify historical root clocks. The dry run
prints a plan digest. In a private restored Redis instance, `--apply DIGEST
--run-id ID` compares the current record with the plan and saves the original
in the same transaction as the update. TTL is retained. `--rollback --run-id ID`
uses the recorded replacement as its comparison value and retains the undo
records for audit.
