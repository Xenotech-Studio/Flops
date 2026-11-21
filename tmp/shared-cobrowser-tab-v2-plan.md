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

Body `{shared_tab_id, generation, base_revision, url, source:"explicit", device_id}`.
CAS increments `canonical_revision`; `source` must be explicit. Automatic
navigation reports only instance state and cannot change canonical URL.

### `POST /api/cobrowser/shared_tabs/instances/close`

Body `{shared_tab_id, generation, device_id}`. Deletes only that device
instance. It never creates an instance and never deletes the shared tab.

### `POST /api/cobrowser/shared_tabs/delete`

Body `{shared_tab_id, generation, device_id}`. Writes a durable tombstone and atomically
removes all instances/indexes. Every future stale instance write is rejected.

### legacy gate

The real executor-presence capability `executor.browser.shared_tabs.v2` gates
every v2 materialization and migration request; this is not an inferred app
version. A migration is a CAS, one legacy window → one shared tab, and installs
a non-expiring legacy alias. Subsequent v1 `/windows/sync` reports for that
retired identity are ignored, including after v2 deletion. URL equality is
never used to merge historical v1 windows (it cannot establish session
equality). Multi-conversation v1 records remain unmigrated until a deliberate
product migration exists.

## Implementation status (local source only)

- Implemented: v2 server store and routes, generation/revision checks,
  non-expiring tombstones, single-device initial materialization, local-instance
  close and global delete/reap dispatch.
- Implemented: Desktop accepts `sharedtab.open` / `sharedtab.reap`, tags a
  local WebContentsView with shared identity and excludes it from v1 sync.
- Implemented: shared-tab selection UI, in-memory blurred one-frame preview,
  explicit local open / remote control choices, canvas contain drawing and the
  matching pointer-coordinate transform.
- Implemented: real capability gate, idempotent device-scoped legacy migration
  and permanent v1 anti-resurrection aliases. New UI creation is v2-only; an
  unavailable local v2 executor is an explicit error, never a remote fallback.
- Implemented: Agent `local_browser_shared_tabs` with explicit `device_id` and
  create/list/open-local/close-local/delete semantics. It never changes Agent
  routing to another device.
- Navigation rule: address bar and Agent direct navigation are explicit; a
  physical link click receives one publish budget. Redirects receive no second
  budget, so OAuth/login redirect chains remain local. Electron does not expose
  a universal authentication-redirect classification, hence the deliberate
  conservative one-shot gesture rule.
