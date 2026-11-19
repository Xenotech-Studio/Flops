# Python canvas layout model v1

Default placement, queries, previews and write receipts use this package. No browser,
active client, or FlowTaskServer copy is involved. `prepareCanvasScreenshot` alone
keeps the existing optional renderer. The internal dispatch name
`planMeasuredPlacement` remains for compatibility, but returns **estimated** geometry.

Output: persisted `storedRelPos`, resolved primary parent/region/ancestors,
`worldPosition`, `size` with source `layout-model-v1` and `measuredAt: null`, hidden
state/reason, full-project suspected collisions/region overflow. No task mutations.
The existing authorized gateway reads persisted tasks again after writes and runs
this model; whole-project checks precede pagination. Previews operate on copies.

## Rules and authoritative source

All paths below are relative to `FlopsWeb/src/flowtask-core`. `sources.json` records
the calibration's `coreCommit`, `fontCalibration`, `arialAdvances14` and hashes of
12 relevant source files. The `files` hashes are retained for traceability and
optional manual diagnosis only; they do not participate in runtime validation.

| Rule | JS source | Python implementation |
|---|---|---|
| 150px border-box card, border 1px, Arial, `(40-font)/2` padding, line height `1.5em`, pre-wrap | `components/FlowChart/EditableNode/EditableNode.css:89–123`; JSX:225–254 | `card_height`; default font14, text interior122 at font14 |
| Avatar40, milestone icon, collapse button are absolute decorations, not body rows; no date/badge row in this component | EditableNode.jsx:273–330; CSS:251–272 | Excluded from card bounds; not a collision guarantee for decorations |
| Conservative region slot height: CJK segment capacity vs Latin0.58em, baseline52, extra collapse34/icon6 | `graph/edgeStateUtils.js:547–587` | `slot_height`, deliberately distinct from CSS card height |
| Primary parent explicit if linked, otherwise Unicode-min parent; recursively add relPos | `graph/taskUtils.jsx:383–471`; `edgeStateUtils.js:696–715` | `get_layout`; persisted offsets authoritative, no global reflow |
| Chore sort order/created/DDL, natural-ID ties; done/week/month filters | `edgeStateUtils.js:132–243` | `ordered_members`, absolute UTC comparisons; recent completed tasks remain visible in week/month filters |
| Periodic occurrenceDate (camel/snake aliases) → start → created, local day descending, recentLimit default20 clamped1–500 | `edgeStateUtils.js:156–165,248–309` | `ordered_members`, preserves the task's explicit viewer offset; legacy offset-free values mean Asia/Shanghai |
| Region offset: unified zero or explicit zone, legacy edge mode, fallback75/108 | `edgeStateUtils.js:483–539` | `mode_offset` |
| Region subtree bounding box; alternating±14 only for chore, gap10, pad8, handles22, header44, footer22, hidden hint18 | `edgeStateUtils.js:726–836` | `get_layout` region projection using JS slot heights (not CSS height approximation) |
| Rigid descendant translation; filtered nodes park at parent.x+10000,parent.y+j*8 | `taskUtils.jsx:47–135` | `get_layout`; hidden nodes excluded from collision checks |
| Persisted collapsible milestone/region hides descendants | `graph/descendants.js:26–37` | `get_layout`; no transient focus reveal |
| Unorganized viewport pin, margin12/innerX26/innerY20/header22/gap10 | `taskUtils.jsx:138–154,300–365` | Default viewport(0,0,1) only; window1440×900. Fixed card width does not depend on window width |
| Nearby candidates only parent/sibling columns; advance below collisions, nearest Euclidean candidate, x tie | `graph/nearbyPlacement.js:5–35` | `nearby`; same algorithm, approximate dimensions; gap10 |
| Moving subtree box, exclude moving nodes, preserve inserted child's world position | `graph/measuredPlacement.jsx:66–119` | `plan` |
| Structural preview, single-node deletion, parent cleanup, cross-project subtree retaining offsets | `graph/previewCanvasChanges.jsx:30–176`; `choreFlowMutations.js:599–644` | `preview`, `preview_projects`; region insertion inherits member order and uses the existing region projection; date ordering and recentLimit remain authoritative |
| Full graph overlap/region overflow, exclude intended container containment | `graph/layoutFacts.js:2–34` | `inspect`, always `suspected` |

**Position qualification:** persisted relPos is authoritative *input*, not always
final position. Ordinary nodes sum it along the primary chain. Regions override
member positions using the rules above. Unorganized viewport pinning is estimated.
Updating/querying never rewrites old coordinates. Cross-project previews preserve
stored offsets and let the destination graph resolve parents/projected positions.

## Calibrated snapshot and manual maintenance

ASCII advances are calibrated once from CSS's `14px Arial` using local Chromium,
stored as constants. Runtime uses only Python: CJK1em, combining/variation marks0,
Latin word tokens, newline handling and approximate hanging CJK closing punctuation.
These are model assumptions rather than new frontend layout rules. The JS slot
estimator is mirrored separately because it actually controls region positions.

This model is a snapshot of one calibration, not a live mirror of frontend code.
Placement, queries, previews and write receipts always use its existing constants
and rules: frontend changes do not invalidate the model, trigger remeasurement or
block task writes. There is no automatic source-drift detection or gate.
`check_sources(core=None)` remains available only for an explicitly requested manual
SHA256 comparison; no runtime path, automated test or CI gate invokes it.
Regression tests change frontend files in a temporary checkout and verify all four
model dispatch methods still produce the same results without calling the diagnostic.

Synthetic JS-generated goldens cover 20 nodes: Latin/CJK/mixed titles, explicit and
trailing newlines, font18, unbreakable identifier, milestone collapse, region subtree,
chore hidden-done, periodic date ordering/recentLimit. Two candidate placement cases
compare exactly. Dimensions tolerance15%, coordinate tolerance20px; hidden is exact.
The regression suite additionally checks chain2→0, siblings3→0, external-neighbor
stability, insertion, delete-parent, cross-project, invalid coordinates, all-graph
checks and default dispatch with a forbidden browser/renderer.

When this snapshot no longer matches the desired behavior, a human reviews the
frontend changes, updates the model if needed, reruns measurement in the authoritative
calibration environment and commits the reviewed source record and goldens:

```
cd FlopsWeb && yarn build
cd ..
python3 backend/tests/generate_flowtask_layout_goldens.py --refresh-sources
python3 -m pytest backend/tests/test_flowtask_layout_model.py
```

Never update goldens simply to silence a failure. `--refresh-sources` also refreshes
font metrics; omit it to regenerate only DOM expectations against the pinned version.
No private project snapshots are committed in fixtures. Real sample aggregate
results and caveats are recorded in the canvas perception report.

## Limits

Approximate Unicode line breaking, shaping/kerning/emoji, custom fonts and UI scale,
editing textarea state, decoration overlap, transient dragging/focus reveal, user
viewport/panel offsets and local unorganized sort preferences are not guaranteed.
Missing default offsets use core's zero default; invalid numeric offsets reject the
model result rather than returning fabricated coordinates. Natural-ID sorting is
appropriate for UUIDs; arbitrary non-ASCII IDs may differ from browser localeCompare.
Nested region layout inherits JS's slot estimator and traversal semantics, including
its own limitations. No revisions/CAS or cross-project transaction is introduced.

A zero suspected-overlap count is **not** proof of pixel-perfect separation. The
optional explicit screenshot remains available for difficult cases, without being
a required/default dependency for any tool write or layout query.
