# Shared Cobrowser Tab v2 — implementation handoff

## Fixed product contract

- A `shared_tab_id` is the cross-device tab identity. A device browser entity is
  an `instance_id` belonging to exactly one `(shared_tab_id, device_id)` pair.
- Creating a tab creates one instance only: on the initiating device. Other
  devices receive the shared tab, not a duplicate WebContentsView.
- Only explicit user navigation and explicit Agent navigation publish a
  canonical URL revision. Login, OAuth and other automatic redirects remain an
  instance-local URL. Existing instances never follow a canonical revision
  automatically; a later local open starts from the current canonical URL.
- Closing a local instance retains the shared tab. Closing the shared tab
  writes a durable generation tombstone, deletes every instance, and prevents
  stale/offline clients from recreating it.
- Remote previews are in-memory, short-lived and blurred until the user
  explicitly selects remote view/control. They are never written to Redis.
- Incognito/private tabs remain local-only and never get a shared-tab record.

## Serial implementation plan

1. Server model: v2 shared-tab and instance records, revision CAS, durable
   tombstones and legacy-write rejection. Preserve v1 read routes while v2
   clients migrate.
2. Desktop lifecycle: map a WebContentsView to an instance; resolve its shared
   tab before restore; do not materialize remote instances on the local device.
3. UI: render shared tabs, use a selection state when local instance is absent,
   add local-open and explicit remote-control actions, device context menu and
   destructive shared-delete confirmation.
4. Relay: canvas contain geometry is the sole source for image drawing and
   input coordinate mapping; previews use only the already-relayed frame cache.
5. Compatibility and tests: repeated delete, stale upsert, offline reconnect,
   URL revision conflict/redirect filtering, local-only close and private-tab
   exclusion.

## API contracts

### `GET /api/cobrowser/shared_tabs?conversation_id=`

Returns `{shared_tabs:[{shared_tab_id, conversation_id, canonical_url,
canonical_revision, title, generation, instances:[{instance_id, device_id,
state,last_known_url,last_known_title,last_seen_at}]}]}`. Deleted tabs never
appear.

### `POST /api/cobrowser/shared_tabs/open`

Body `{conversation_id, device_id, url, client_mutation_id?}`. Atomically
creates a shared tab and one device instance, then best-effort asks that device
to materialize it. Return the shared tab and instance.

### `POST /api/cobrowser/shared_tabs/navigate`

Body `{shared_tab_id, generation, base_revision, url, source:"explicit"}`.
CAS increments `canonical_revision`; `source` must be explicit. Automatic
navigation reports only instance state and cannot change canonical URL.

### `POST /api/cobrowser/shared_tabs/instances/close`

Body `{shared_tab_id, generation, device_id}`. Deletes only that device
instance. It never creates an instance and never deletes the shared tab.

### `POST /api/cobrowser/shared_tabs/delete`

Body `{shared_tab_id, generation}`. Writes a durable tombstone and atomically
removes all instances/indexes. Every future stale instance write is rejected.

### legacy gate

v1 `/windows/sync` records mapped to a deleted/migrated v2 tab are ignored.
New v2 Desktop clients must use instance upserts carrying shared-tab generation;
the server rejects a missing or stale generation for mapped v2 records.

## Implementation status (local source only)

- Implemented: v2 server store and routes, generation/revision checks,
  non-expiring tombstones, single-device initial materialization, local-instance
  close and global delete/reap dispatch.
- Implemented: Desktop accepts `sharedtab.open` / `sharedtab.reap`, tags a
  local WebContentsView with shared identity and excludes it from v1 sync.
- Implemented: shared-tab selection UI, in-memory blurred one-frame preview,
  explicit local open / remote control choices, canvas contain drawing and the
  matching pointer-coordinate transform.
- Compatibility limitation to resolve before broad release: v1 clients do not
  yet advertise an explicit migration capability, so server-side v1 writes can
  only be denied after an installation-version gate is supplied by executor
  presence. Do not remove the v1 routes until that rollout gate exists.
