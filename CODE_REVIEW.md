# YT Library code review

**Snapshot:** core `6dfe460` (schema 40), checks at `25c77f5` and the seven sibling revisions
below. Worktree: `codex/library-isolation-refactor`. Findings are proposals;
the only changes in this milestone are offline fixtures, tests, measurement
and documentation. Production code, plugin repos and the running installation
are unchanged. [TODO](TODO.md) remains for accepted work.

**Recommendation:** protect user-authored data first. Establish a repeatable test
boundary before moving code. No profile registry, profile column, new
configuration format, service restart or data migration is proposed here.
Improving one library's boundaries should make adding another library a
natural extension, not a fundamental rewrite.

This is a risk-based review, not a claim that every line, OS path or plugin
was exercised. References use the snapshot's file and line numbers, relative
to `yt_library/` unless qualified. Run [the offline checks](tests/README.md)
before acting on a finding. The [diagnostic probes](tests/review_probes.py)
are separate from the coverage run. They create their own temporary databases.

## Decisions in priority order

| ID | Classification and present severity | Confidence | Effort / payoff | Dependency |
|---|---|---|---|---|
| R1 | Data integrity: automatic pruning loses annotations, high | Reproduced | M / high | Retention choice |
| R2 | Defect: CLI playlist completion cannot read its result, medium | Reproduced | S / high | None |
| R3 | Transaction composition risk: annotation save commits the caller, medium | Reproduced | S / high | Audit standalone callers |
| R4 | Reliability: scheduled hold causes and retry semantics, medium | Code path confirmed | S / high | Agree on status contract |
| R5 | Profile readiness: process-owned workers and scheduler, high blocker, not a current multi-user incident | Confirmed | L / high | Dispatcher tests and R6 |
| R6 | Profile readiness: binding paths, service identity and credentials, high blocker | Confirmed design, collision conditional | M / high | Offline path and lifecycle tests |
| R7 | Plugin isolation: implicit hosted storage roots, high blocker | Confirmed defaults, actual sharing conditional | M / high | R6 and plugin compatibility plan |
| R8 | Architecture: acquisition and persistence boundaries, medium | Confirmed | L / high | Characterize source transitions |
| R9 | Architecture: query contracts and paging, medium | Confirmed complexity, no new count bug established | M / high | Differential fixtures |
| R10 | Browser isolation and testability, medium | Confirmed | M / high | Full-asset tests before extraction |
| R11 | Operational reliability: maintenance and startup ownership, medium | Confirmed asymmetry, policy pending | M / medium | Explicit maintenance scope |
| R12 | Optional: playlist date matching cost, low | Measured synthetically | S / conditional | Equivalence test |

### R1. Retain personal work when removing a playlist

Complete discovery of a missing owned playlist erases the playlist through
`core.py:5926,5951,5902`. An authenticated missing scan follows
`core.py:8359,8373,8393`. A missing foreign playlist is verified first;
a successful later fetch can reach the same delete helper directly at
`core.py:7931–7945`. Keep that ownership distinction. Unknown ownership and
a merely incomplete scan are **not** permission to delete.

`database.py:45–97` deletes the playlist and prunes videos without a like,
dislike, watch, other membership or source clip. It does not consider
a note or tag. Notes live on the parent, tag links cascade, and the note
index is cleaned up (`schema.sql:88–92,172–187,214–217`). The probe lost
the playlist, a note-only video and a tag-only video for **both** ownership
paths; the watched control survived. This demonstrates a risk, not that a
specific user's data was lost. Existing deletion tests
(`tests/test_schema.py:2576,2680,2877`) protect other retention reasons.

**Proposed policy:** treat a nonblank note or any attached tag as an
independent reason to keep the video. Continue pruning a truly disposable
row. Separately decide whether an annotated removed playlist should remain
as a detached record or have its annotations archived with its tombstone.
Do not silently restore it to active lists, invent membership or change the
definition of availability. Check explicit deletion separately from automatic
pruning. There is no automatic repair for previously deleted data.

**Proof before fixing:** exercise all three entry points, note-only/tag-only,
an unannotated control, shared membership, clips, reactions, history, tags
shared across entity types, note search, queue cleanup, repeated removal
and rediscovery. Check the v20 caller at `database.py:216` against older
schemas before referencing newer columns or tables. This is a policy change,
not part of moving files.

### R2. Read actual playlist scan results from the CLI

`cli.py:106–123,207–221,253–292` polls the same completion reader after
remote or local dispatch. It selects `error`; `schema.sql:280–287` and
`core.py:7989,8344` store `scan_error`. The probe produced
`OperationalError: no such column: error`. This is a reporting failure
after a job can already have been consumed, not proof the scan failed.
`tests/test_cli.py:188` replaces the batch runner and misses the read.

Use the actual column in one result reader. Verify OK counts, failed detail,
no scan row, mixed batches, polling cancellation and queue retention through
both runners on a fresh and upgraded DB. Keep recovery results keyed by
queue ID and preserve CLI-only selection versus service-owned dispatch.
No schema change or requeue is indicated.

### R3. Make annotation writes composable

`server.py:2239` opens a transaction, but `annotations.py:136–188` also
enters the same connection. The inner context commits the caller's pending
writes. In the probe a channel title changed, a video note was saved, and
a caller rollback left the changed title. The normal single PUT does not
currently demonstrate a partial save. The issue is hidden ownership when
composing writes, including future library operations.

Use the caller-owned approach of `worker_runs.py:110`, or a savepoint for
a helper that needs local atomicity. Audit callers expecting standalone
commit. Test rollback after the helper returns, failure midway through tag
replacement, and success visible to a second connection. Assert notes,
tag links, orphan-tag cleanup and full-text search together.

### R4. Carry the reason for a blocked start

`workers.py:2868–2914` distinguishes maintenance, YouTube and proxy
holds. `server.py:873–900` assigns every blocked scheduled start the
internal kind `proxy`; `server.py:742,1043–1059` can then clear unrelated errors.
The visible message initially comes from the dispatcher. A hold is not a
failed plan: the queue may already be committed. Preserve explicit resume,
UTC Archivarix retry, optional broadcast hooks and local CLI ownership.

Return a stable reason alongside the current text, not a string heuristic.
Exercise a real persisted YouTube hold followed by clearing a proxy error,
an actual proxy failure and a maintenance refusal. Verify the next run,
Admin status, queue intent and counts, and that manual and scheduled hooks
retain different origins. Fix independently of scheduler extraction.

### R5. Give one runtime ownership of one library's running work

`server.py:3467–3557` already constructs a config store and plugin manager.
But `server.py:903,1043,1255–1270,2790` use a singleton scheduler and
dispatcher. A local CLI creates a dispatcher (`cli.py:188`), yet dispatch
still calls process-wide playlist and history workers
(`workers.py:1886,2204,3501–3538`). Stop reaches module instances at
`workers.py:2967–2990`. Per-job metadata, clip, recovery and plugin pools
are separate and have additional cleanup at `workers.py:3604–3635`.
`CLIP_WORKER` at `workers.py:1035` has no other production Python reference;
check tests, consumers and compatibility before deleting any singleton.

Construct the runtime once at the composition boundary. Inject only needed
collaborators into HTTP, CLI, retries and scheduled jobs. Keep one persistent
queue per library as the source of dispatch order. Give the dispatcher its
exclusive slots as well as its parallel pools. Share a snapshot of owned
workers for cancellation; distinguish requesting a stop from draining,
joining and clearing. Do not join while holding a lock workers need.
Keep pacing limits deliberately process-wide where warranted.

**High regression risk.** Prove A-stop/B-continue with identical IDs for
exclusive and parallel work, live priority edits, duplicate starts, plugin
failure/drain, auth or proxy rejection, queued 429, interruption and restart
without consuming unfinished rows. Current tests isolate per-job pools with
singleton calls mocked; they **do not** prove simultaneous runtimes work.
Do not remove legacy workers before tracing their Admin and startup readers.

### R6. Bind the paths and execution target at entry

`config.py:24,626,760,784` already provides config-relative resolution and
serialized preferences. Preserve absolute overrides, default locations and
live settings. `cli.py:48–92,158–202` compares the requested database with
the CLI config, not the database of the service answering at that address.
`server.py:3306` reports process status, not a library identity. Two configs
sharing a listener could cause remote dispatch against the wrong queue
while polling the local DB. No such live collision was attempted.
An invalid JSON status raises instead of providing an actionable diagnostic;
unknown service identity must not trigger a competing local runner.

Resolve immutable paths and command overrides once. Pass a narrow binding
to each job, never a global current library. Before supporting multiple
targets, negotiate a non-sensitive identity with the service and distinguish
a mismatch from an offline service. Do not publish filesystem paths or
credentials. Test two config roots, mismatched service, absent service,
malformed responses, settings reload and credential rotation mid-job.
Keep diagnostic authentication caching (`workers.py:142,189`, keyed by
path/stat/proxy) distinct from account identity (`youtube_identity.py:43`).
`request_pacing.py:97–105` replaces a process-wide gate on configuration.
Decide explicitly what is shared; creating a limiter per worker could
silently multiply traffic.

### R7. Prefer explicit plugin state roots while preserving compatibility

`plugins.py:329,1476,1612` already binds lookups and relative paths to the
host. Managed installs set an explicit config under the data directory if
none exists (`plugin_installation.py:271–290`). That is different from
manually enabled or editable installations **without** a config path.
Do not infer that all existing plugins currently share data.

Use the existing explicit path first, preserve overrides and standalone
defaults, then consider a versioned hosted-directory capability only if a
real gap remains. Validate two independent configs, a nondefault data root,
reload, disabled and failed providers, upgrade, uninstall/reinstall without
data loss, and no fallback into another root. Do not rewrite existing paths
or migrate plugin data incidentally. See [the inventory](#plugin-inventory).

### R8. Separate source evidence from the database decisions it informs

`core.py:247,276,565,703,3771,4476,6509,7890,8268` spans classification,
source priority and writes. Long calls and loosely shaped dictionaries
make a missing observation easy to mistake for an explicit negative.
Keep the Python and SQL classifiers semantically aligned; playlist removal
is a collection overlay (`queries.py:97,686`), not another YouTube status.
Retain the independent recovery record. This is exposure to future drift,
not a proposal to redo the prior availability fixes.

Extract one decision at a time, with a small typed observation where a real
ambiguity exists. Keep policy independent of downloading and SQLite; apply
the resulting changes inside an owned transaction. Avoid a universal entity
framework. Compare permutations of old/new, missing/explicit,
authenticated/inconclusive, reaction removal, termination reversal, media
absence, partial playlist visibility, retained slots and note preservation
across worker, API, list, facet and detail. Treat every authenticated
observation as library-local even for the same public identifier.

### R9. Give search one typed request and an explicit result pipeline

`server.py:239,380,477,1375,1796` normalizes overlapping native and plugin
filters. `queries.py:754,2540,3106,4288` combines SQL eligibility, provider
supplements, grouping, selected facets, order, page and hydration. SQL
filtering and post-query grouping solve different problems; deleting either
path as duplication would be unsafe. `omni_search_data` alone accepts 49
parameters. Introduce small input groups (scope, fields, filters, paging)
at the parser; compare old/new serialized requests and outputs. Separate
candidate selection from page hydration without changing where order or
grouping is decided. Keep all caches and scratch tables bound to a request
or its library.

Require differential tests for native-only versus an empty, failing or
overlapping generic provider; channel and playlist scope; repeated positions;
removed versus unavailable; an exclusive provider track; equal sort keys;
changing options; incomplete counts; first/last/out-of-range pages. Verify
stable unselected facet populations separately from selected row totals.
Record query counts and plans for a large synthetic page before optimizing.

### R10. Isolate browser state by responsibility, not by plugin

`templates/index.js:1016–1057,1086–1101,1193,3412,3500,5525,5688–5752`
owns several caches, generations, in-flight work and a retained Search URL.
A future library change within one document must invalidate all related
state, including stale promises settling after cancellation. Retain separate
lifetimes for view results, option counts and history activity. A retained
URL belongs to the tab; theme may remain device-wide. Reuse the recursive
filter and contribution path (`index.js:105–228`) and card builders. Admin
queue deltas and runtime vs full status polling
(`templates/admin.js:790,1289,1316,1333,2078`) have different costs and
cadences. Share request coordination, not a single polling interval.

First test full-asset loading and behavior through public events. Current
Node tests sometimes extract named source (`tests/js/browser-assets.test.js:25`);
a rename can break them even when behavior is unchanged. Assert two
out-of-order responses, rejected loads, back/forward, rapid filters, restored
preferences, hidden detail filters, grouped cards, repeated history and no
stale updates after reload. Preserve URLs and API compatibility. This is
future readiness, not evidence of a present cross-account display.

### R11. Make maintenance and startup boundaries explicit

The shim at `yt_library_manager.py:10` checks only no arguments or a leading
`serve`. `cli.py:404,416,555` also accepts a leading config override and
implicit serve. The host checks whether runtime settings match controller
defaults (`server.py:3496`); a custom-config service must **not** silently
operate on the default installation. `server.py:3119,3183,3190` pauses many
POSTs and settings DELETE during maintenance, but annotation PUT has no
equivalent check. Decide whether edits to library data are intended to
continue. Test all verbs, explicit exceptions for stop/restart, default and
overridden startup, interrupted install, rollback and disabled providers.
Keep package maintenance process-wide, distinct from data writes.
Before locating any additional private storage, review the static resource
boundary (`server.py:2077,3443,3537`); serve only intended assets. No live
service or filesystem exposure was probed.

### R12. Measure repeated membership lookups before indexing

`playlist_dates.py:43–81` pre-counts occurrence and video IDs, then scans
the member list for each candidate. Unique IDs can take quadratic comparisons.
A single local run in a temporary migrated DB used 100/1,000/10,000 unique
video IDs, no set IDs and one valid API date per member. Timing the call
only (excluding fixture creation and commit) gave 0.007/0.087/7.394 s,
then 0.003/0.076/6.837 s to reapply unchanged evidence with zero changed rows.
This isolates matching cost, not typical end-to-end scan time. Consider
per-call indexes for unique keys. Do not persist another cache or merge
ambiguous duplicates. Compare row IDs, conflicting dates, prior source,
missing IDs, API/Music cooldowns and cancellation against the existing
function. `playlist_dates.py:194` stores an attempt before fetching and
handles stop/auth/429 differently from proxy failures. Confirm intent before
changing that policy. This is independent of library isolation.

## Workflow inventory

These traces connect decisions to observables. They are navigation aids for
the next change, not a list of independent layers to rewrite.

| Workflow | Entry → shared path → result | Preserve and challenge |
|---|---|---|
| Initialize, Update, Rebuild | `server.py:1068,2789,2865` and scheduler `:873` → `core.py:10199,10252,10410–10450` → `plugins.py:1975`, persistent queue → `workers.py:2794` → Admin `server.py:1260` | Update origin reaches hooks; Initialize alone includes LL in these plans. Rebuild replaces selected automatic work. Assert commit before start, rollback before dispatch, interruption and resume. |
| Manual and batch metadata | `server.py:1088,2810` → worker `workers.py:353` → `core.py:4476,703,565` → detail `queries.py:1677` | No invented watch progress. Validate positive, inconclusive and negative evidence, newly discovered channel and plugin callbacks, no duplicate work on retry. |
| Playlist scans | `server.py:1135`, `cli.py:253` → `workers.py:1038` → `core.py:7890,8268,8373` → `playlist_membership.py:28`, `playlist_dates.py:194` → `queries.py:496,754` | Header-only vs enumeration; preserve order, duplicate occurrences, authoritative visibility and missing slot evidence. Test short/ambiguous scans, cancellation, R1 and R2. |
| History | `core.py:11465`, `my_activity.py:744`, `workers.py:1889` → `core.py:7244,7681` → `history_projection.py:31,60,223` → `queries.py:4388,4562` | Match one-to-one; exact UTC, date-only and undated are different. Preserve repeated watches, zero ordinals, heatmap offsets and independent provider history. |
| Clips and recovery | `server.py:2813`, `cli.py:296` → `workers.py:785,2232` → `core.py:6264,6509` → `queries.py:1677,4334` | Clip identity differs from source. Verify automatic vs explicit, terminal suppression, thumbnail-only, authoritative media absence and later YouTube changes. |
| Search, channel and playlist scope | `templates/index.js:5508,5525,5770` → `server.py:1535,1596,1796` → `queries.py:754,2540,3106` → `server.py:314` and browser cards | Group matching playables before paging; do not collapse watches or playlist positions. Exercise R9, including stable facets and provider failure. |
| Notes, tags and details | `server.py:3183,2185` → `annotations.py:136` → FTS and links → `server.py:1683`, `annotations.py:208,253` | Test invalid input, edit, clear, search, reload, old note markup and segmented hits. Add removal and rollback safeguards (R1/R3). |
| Settings | `server.py:2269,2450,999` → `config.py:760,784` → `server.py:733,2653` | Serialize concurrent writes; failed replacement leaves memory/disk aligned. Preserve live settings versus restart-required ones. |
| Plugin lifecycle | `server.py:3149` → `plugin_installation.py:199,228,256,292,347` → `plugins.py:1476,1612,2646` | Validate catalog, stage, pause, restart, enable/disable, verify/rollback. Keep plugins optional. Verify no plugin file cleanup under another root. |
| Restart and recovery | `scripts/service.ps1:280,342,529,895,914` → `scripts/service_runtime.py:184` → `server.py:3467` → `core.py:10925` | PID/readiness, desired running/paused state, retained holds and interrupted runs are different facts. Validate with an isolated controller, never by restarting the live library for this review. |

## Plugin inventory

Read-only boundary inspection; revisions are independent of core. Paths
are relative to the named repository. These are not installed-plugin or
network tests. Keep standalone use and explicit configurations working.

| Plugin / commit | Host contribution worth preserving | When the host supplies no explicit config |
|---|---|---|
| Comments `2a74b97` | `yt_comments/plugin.py:103,128–149` uses host sessions, discovery and follow-up jobs | `:28–39` resolves a sibling Comments directory. Two nearby roots can resolve the same file. |
| Live Chat `fc28599` | `yt_live_chat/plugin.py:137–142,273` obtains canonical videos and account identity; owns captures | `:126–131`, `yt_live_chat/config.py:10–21`: source/package root. Check capture and DB paths together. |
| PocketTube `041cfb8` | `yt_pockettube/plugin.py:121,271,284` owns exports and group projections, respects cancellation | `:77–84`, `yt_pockettube/config.py:10,23`: working-directory default. Check export roots. |
| Subtitles `0e7e222` | `yt_subtitles/plugin.py:184,333,415` uses library lookups; owns downloads and language policy | `:164–169`, `yt_subtitles/config.py:14–29`: source/package root. Include output and optional cookie overrides. |
| LLM `d71474e` | `yt_llm/plugin.py:68–94,152,180`: instance lifecycle, video contributions and conversations | `yt_llm/config.py:16–19,35–40`: DB defaults to working directory. Keep sessions confined to the owning instance. |
| Music `7044724` | `yt_music/plugin.py:86,157,185` uses host browse, playback summaries and video lookups | `:37–49`: host-relative `plugin-data/music`. Check custom data roots. Preserve track semantics and distinct navigation. |
| Insights / YT Data Mining `230cd5c` | `yt_data_mining/plugin.py:90` uses a bounded history snapshot and cancellation | `:32–49`: host-relative `plugin-data/data_mining`. Preserve independent derived data and rebuild boundaries. |

For each hosted plugin, run its own tests in an isolated checkout before
changing it. Test absent/disabled/incompatible/failing providers with fakes
in core (`tests/test_plugins.py:402,412,836,856,1007`). Verify the same
filter tree, card builders, preferences and loading behavior using the actual
plugin in its own integration pass. Do not import sibling code into core tests.

## Architecture and state ownership

- **Construction:** `yt_library_manager.py:6` → `cli.py:22–39,416` →
  `server.py:3467` → configuration, migration, recovery, plugin host,
  handler and scheduler. The server imports core, plugins, queries and
  workers (`server.py:85,131,132,150`). Workers in turn use core and
  plugins (`workers.py:33,136`). `core.py:80` references worker types under
  `TYPE_CHECKING`, not a runtime dependency. Stream reconfiguration at
  `core.py:88` is an import side effect; test CLI/redirected output before
  moving process setup to the entry point.
- **Real back-edges:** `plugins.py:1492` loads transport which imports a
  private host context manager at `plugin_transport.py:82,104`. Preserve
  auth propagation and worker cancellation by passing the bounded session
  policy or extracting the existing context manager to a neutral module.
  `playlist_dates.py:29,203` and `my_activity.py:823` import core locally.
  Move shared time normalization, typed source errors and import orchestration
  to actual owners before rearranging those imports. Do not create a generic
  utilities package to disguise coupling.
- **Existing seams to keep:** `database.py:35,236` handles connection and
  migration, `worker_runs.py:110` validates lifecycle writes,
  `playlist_membership.py:28` reconciles occurrences, `history_projection.py:125`
  unifies playback evidence, and `annotations.py:136` owns note/tag updates.
  Thin adapters and deliberate read projections are not redundant.

| Lifetime | Proposed owner and invariant |
|---|---|
| Process / installation | Listener, package inventory, installer lock, service controller, log retention; explicitly coordinated outbound budget. Immutable constants are fine. No account data in process selectors. |
| Library | Resolved DB, assets, grants and cookie paths, config store, credentials, identity cache, scheduler, dispatcher, queue/run state, plugin instances and plugin data. Each SQLite DB is self-contained; no profile predicates added. |
| Job / request | Stable library binding and launch inputs, own connection/transaction, stop token and provider session. Do not change library halfway through a job. Document settings designed to affect subsequent dispatches. |
| Browser document / tab | Navigation, retained search, abort controllers, prefetch, generation, plugin presentation and option caches. Clear or key by binding if switching is introduced. Never key account-dependent state by video ID alone across libraries. |

A second database is a useful **test fixture**, not an authentication system.
Defer simultaneous scheduling policy, per-tab selection, identity model,
credential sharing, proxy ownership, package enablement policy, shared media,
cross-library search, UI and any access control model.

## Coverage and readiness

Python 3.12, coverage.py 7.18, the same 38 production Python files in each
measurement. Test discovery includes a Node wrapper, not 184 more Python
tests. Runtime, schema and templates unchanged. No new coverage exclusions.

| Measure | Starting point | This milestone | Next gate |
|---|---:|---:|---|
| Unittest cases | 733 | 780 | Full suite; no new skips |
| Statements | 12,169/16,077 (75.69%) | 12,518/16,077 (77.86%) | ≥95% on each affected unit and ultimately overall |
| Branches | 4,234/6,290 (67.31%) | 4,374/6,290 (69.54%) | ≥95% separately; critical transitions exercised |
| Browser behavior | Node wrapper | 184/184 Node tests | Full-assets and browser QA before UI moves |

The aggregate goal is **not** achieved. With a fixed denominator, another
2,756 statements and 1,602 branches would be needed for 95%. No single
percentage authorizes a move. SQL executed inside a covered line still needs
a semantic matrix: R1 is reproducible even with full line and branch coverage
of `reconcile_missing_library_playlists`.

[Run the gate](tests/README.md#coverage-contract) on both sides of a move.
It protects 14 fully covered files or symbols and rejects missing modules.
The CLI shim, config, history identity, annotations, request pacing, account
identity, worker-run recorder, queue planning, scheduler and selected server
and canonical write paths are protected. R1–R3 probes are intentionally
outside the passing suite. They must become assertions when fixing each issue.

| Current area | Statement / branch | Add before moving |
|---|---:|---|
| `WorkerQueueDispatcher` | 84.49 / 75.00 | Concurrent stop, exclusive drain, limits, retry, callback errors and restart (R5) |
| `cli.py` | 97.86 / 92.86 | Real playlist completion after consumption (R2) |
| `core.py` | 74.00 / 63.96 | 780 missed branches; prioritize retention, sources, import failure, precedence and queue transitions |
| `server.py` | 73.33 / 71.23 | Controller binding, rejected actions, body validation, status/event reconnect and shutdown |
| `queries.py` | 92.64 / 85.22 | Cross-provider differential matrix (R9); omni alone is 98.58 / 95.45 |
| `plugins.py` | 81.78 / 67.60 | Lifecycle, version negotiation, bounded calls, invalid contributions, teardown |
| `plugin_transport.py` / `plugin_installation.py` | 63.04 / 43.48 and 65.00 / 46.21 | Fake HTTP/session expiry, staged install failure and rollback |
| `scripts/service_runtime.py` | 65.56 / 47.83 | Simulate restarts, hold preservation and interrupted run state; controller QA separately |

## Proposed physical layout

This is a destination for demonstrated boundaries, **not** an instruction to
create empty packages or rename everything now.

```text
yt_library/
    application/  runtime.py  configuration.py  paths.py
    library/      videos.py  channels.py  playlists.py  clips.py  history.py  annotations.py
    sources/      youtube.py  my_activity.py  takeout.py  archivarix.py  youtube_data_api.py
    queries/      search.py  filters.py  collections.py  history.py  details.py
    workers/      dispatcher.py  planning.py  metadata.py  playlists.py  history.py  recovery.py
    plugins/      host.py  contracts.py  transport.py  installation.py
```

Only create a file when it has a coherent responsibility. Keep good existing
boundaries in place where a move would add no value. Prefer explicit Python
dependencies and focused data types. The runtime constructs collaborators;
it is not a global registry or a parameter to every helper. Keep the CLI
shim and versioned public contracts. For `queries.py`, `workers.py` and
`plugins.py`, switch each module to a package in a single verified step with
intentional exports; do not leave a same-named module and package competing
for resolution. Check imports, patch targets, resource lookup, console
commands, release packaging and plugin discovery in a clean interpreter.
Move code and change behavior in separate commits.

## Review pass ledger and proposed sequence

| Pass | Evidence reviewed | Open verification |
|---|---|---|
| 1. Architecture | Imports, entry points, construction, existing owners | Clean-process import and packaging after each move |
| 2. Scope | Resource table, A/B configs, callbacks, stores, holds | Real independent dispatchers and browser context |
| 3. Integrity | Schema, scan and deletion paths, migrations, R1–R3 probes | Agreed retention rules, rollback injection and older schemas |
| 4. Acquisition | Metadata, channel, playlist, recovery, history, date boundaries | Recorded offline response permutations for each extraction |
| 5. Concurrency | Scheduler, queue plans, worker starts, stop vs drain | R4/R5 interleaving and interruption matrix |
| 6. Reads | Search, occurrence projection, counts, detail, synthetic timing | R9 differential and performance checks |
| 7. HTTP | In-memory requests for details, search, Admin, edits and Update | Events, maintenance, target selection and shutdown |
| 8. Browser | Request state, filter and paging paths, 184 Node tests | Whole-document behavior and separate JS coverage |
| 9. Extensions | Host and seven plugin boundaries, core fake providers | Per-repository deeper workflow reviews and tests |
| 10. Maintainability | Coverage inventory, gaps, brittle name and file checks | Raise independent floors; incremental typing at new seams |
| 11. Operations | Controller, queue intent, package lifecycle, service startup | Non-production controller, backup/restore and rollback rehearsal |
| 12. Convergence | R1–R12 ranked by risk, ownership and payoff | Approve next scope; recheck evidence against HEAD |

1. **Review and safety net (this milestone).** Keep the original worktree
   untouched. See [fixtures and verification](tests/README.md). This is the
   first pass, not a release or approval for a broad refactor.
2. **Correctness track, separately approved.** Decide R1 retention; turn
   each probe into a regression. R2 can proceed independently. Handle R3,
   R4 and any agreed R11 behavior separately from file moves.
3. **First architectural slice.** Complete R6 paths and R5 preflight tests.
   Extract construction and immutable paths with the current single-library
   defaults, then bind the existing scheduler. Prove offline and service
   entry points use the same effective paths with overrides. No new UI.
4. **Dispatch and source ownership.** Once dispatcher coverage and the
   concurrency matrix pass, move worker ownership into the runtime. Extract
   one domain decision at a time under R8. Measure and separately consider
   R12. Compare before/after database effects, API payloads and queue events.
5. **Queries, browser, plugins.** Use R9/R10 invariants to separate request
   preparation, search, caches and rendering. Align R7 one plugin at a time.
   Finish with two independent end-to-end library environments; only then
   make multi-profile product decisions.

Each implementation milestone needs one reversible scope, negative and
positive behavior tests, full local checks, isolated live QA as applicable
and a substantive commit. A reproducible defect is not a license to silently
change policy. Record accepted work in TODO, durable contracts in the design
and outcomes here; do not turn the review into a parallel specification.
