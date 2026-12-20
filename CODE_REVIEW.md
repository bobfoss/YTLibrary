# YT Library code review

**Snapshot:** core `6dfe460` (schema 40), checks at `25c77f5` and the seven sibling revisions
below. Worktree: `codex/library-isolation-refactor`. The original review added
only fixtures, tests, measurement and documentation. The twelve ranked findings
are resolved below. Remaining verification and proposed layout work are
separate from [accepted work](TODO.md).

**Recommendation:** protect user-authored data first. Establish a repeatable test
boundary before moving code. No profile registry, profile column, new
configuration format, service restart or data migration is proposed here.
Improving one library's boundaries should make adding another library a
natural extension, not a fundamental rewrite.

This is a risk-based review, not a claim that every line, OS path or plugin
was exercised. References use the snapshot's file and line numbers, relative
to `yt_library/` unless qualified. Run [the offline checks](tests/README.md)
before acting on a finding. R1–R12 now have regression tests using temporary
databases and, for R10 and R11, complete browser documents.

## Decisions in priority order

| ID | Classification and present severity | Confidence | Effort / payoff | Dependency |
|---|---|---|---|---|
| R1 | **Resolved:** retain annotated videos on playlist deletion | Regression tested | M / high | None |
| R2 | **Resolved:** report playlist scan results from the CLI | Regression tested | S / high | None |
| R3 | **Resolved:** keep annotation edits inside the caller's transaction | Regression tested | S / high | None |
| R4 | **Resolved:** preserve the cause of blocked scheduled queue starts | Regression tested | S / high | None |
| R5 | **Resolved:** scope scheduling, dispatch, status and cancellation to one library | Regression tested | L / high | R6 |
| R6 | **Resolved:** bind paths and verify the CLI queue target | Regression tested | M / high | None |
| R7 | **Resolved:** bind hosted plugin configuration to the library | Regression and compatibility tested | M / high | R6 |
| R8 | **Resolved:** separate source observations from acquisition and persistence | Regression and differential tested | L / high | Characterize source transitions |
| R9 | **Resolved:** type search requests and separate the result stages | Regression and differential tested | M / high | Differential fixtures |
| R10 | **Resolved:** isolate browser reads, tab state and request coordination | Full-document and live QA tested | M / high | Keep separate JS gate |
| R11 | **Resolved:** bind startup and write pauses to installation maintenance | Regression and isolated controller tested | M / medium | R6, R7 |
| R12 | **Resolved:** index playlist date matches per batch | Regression, differential and timing tested | S / high for large playlists | Equivalence test |

### R1. Retain personal work when removing a playlist

Complete discovery of a missing owned playlist erases the playlist through
`core.py:5926,5951,5902`. An authenticated missing scan follows
`core.py:8359,8373,8393`. A missing foreign playlist is verified first;
a successful later fetch can reach the same delete helper directly at
`core.py:7931–7945`. Keep that ownership distinction. Unknown ownership and
a merely incomplete scan are **not** permission to delete.

**Resolved.** The original probe lost a note-only and a tag-only video for
both ownership paths. The watched control survived. The shared deletion
helper in `database.py` now retains a video for either a nonblank note or
any tag, independently of reactions, watches, other memberships and clips.
The playlist's own annotations are discarded, not archived. Only tag names
left unused by its deletion are removed. This does not recover prior losses.

[Retention regressions](tests/test_playlist_retention.py) cover both ownership
paths, authenticated removal and explicit deletion, including search, tag
sharing, queue cleanup, rollback, repeat removal and rediscovery. The
[v20 migration test](tests/test_schema.py) exercises the same cleanup when
upgrading a database without annotation tables or note columns.

### R2. Read actual playlist scan results from the CLI

**Resolved.** After local or service dispatch, `scan-hidden` used to select a
nonexistent `error` column after the worker had consumed a job. The shared
`_queued_task_status` reader now uses `playlist_scans.scan_error` by playlist
ID. It prints scan-time counts on success, the saved detail or status on
failure, and just the label if no scan row remains. Recovery results still
use the queue ID. No schema change, retry or dispatch change was needed.

[CLI workflow tests](tests/test_cli_workflows.py) exercise both runners with
real queue and scan rows on fresh and upgraded databases. They check mixed
results, retained counts after failure, removal, cancellation and pending
work. Local dispatch selects only the requested IDs; interrupting a remote
poll does not stop the service.

### R3. Make annotation writes composable

**Resolved.** The original helper committed unrelated pending writes on
success and rolled them back on failure. `save_entity_annotation` now uses
a savepoint. Standalone edits still persist. The PUT handler, the only
production caller, explicitly begins the outer transaction so even the
first edit can be rolled back before request processing finishes.

[Transaction tests](tests/test_annotations.py) check visibility from a
second connection, caller rollback, failure during tag replacement and
SQLite-initiated rollback. They verify notes, tag links, unused names and
full-text search together. [Route tests](tests/test_library_routes.py)
cover all four entity types and inject a failure after the helper returns.

### R4. Carry the reason for a blocked start

**Resolved.** The dispatcher returns `blocked_by` for a YouTube hold,
proxy failure or maintenance refusal. Admin's schedule reports that cause
as `lastErrorKind` alongside the original message, committed plan counts
and next run. An already running dispatcher is not a refusal.

[Route tests](tests/test_library_routes.py) exercise a persistent hold,
failed and successful retries, explicit resume and maintenance starting
after planning. Proxy recovery cannot dismiss unrelated failures.
[Scheduler tests](tests/test_scheduler_workflows.py) cover unclassified
failures, subsequent runs and the separate UTC Archivarix retry policy.

### R5. Give one runtime ownership of one library's running work

**Resolved.** [Worker model](design.md#worker-model) defines the service
runtime, dispatcher and shutdown boundary. The scheduler, manual actions,
automatic retries and Admin status all use the same library dispatcher.
Playlist and History slots now belong to it, alongside its parallel pools.
CLI-local jobs drain independently. Startup reconciles the selected database
before starting any workers. The outbound request pacer stays process-wide.

[Runtime isolation](tests/test_runtime_isolation.py) reproduces the original
duplicate-start failure with identical IDs in two libraries. It checks
A-stop/B-continue, drain, retained rows, restart, late launches and plugin
teardown. [Dispatch lifecycle](tests/test_dispatch_lifecycle.py) covers live
priority, per-service limits, plugin failure and interrupted retries, queue
holds, 429 and cleanup on exceptions. These tests use real dispatch threads
and local fixtures; they do not authorize concurrent production profiles.

**Media binding (P4).** Clip and playlist workers now use the same selected
locations as the other writers and the [thumbnail resolver](yt_library/thumbnails.py).
No shared media cache is assumed.

### R6. Bind the paths and execution target at entry

**Resolved.** [Library paths and CLI dispatch](design.md#library-paths-and-cli-dispatch)
defines the immutable binding, identity handshake and local-only exception.
Both CLI batches stop on an unverifiable listener rather than dispatching
against another queue. The scheduler, manual starts and retries use the same
bound paths, separate from preferences and process-wide pacing.

[Entry tests](tests/test_library_target.py) cover startup, overrides, live
settings, credential rotation, two libraries sharing a listener and a switch
between requests. [Transport tests](tests/test_cli_workflows.py) cover
refusal, malformed or legacy responses, timeout, interruption and holds.
R5 builds on this binding. Plugin-owned storage policy remains separate (R7).

### R7. Bind hosted plugin configuration to the library

**Resolved.** Manual activation used to leave storage selection to the
plugin, unlike managed installation. Both now use `plugin_storage.py`.
An explicit config wins; otherwise use the active library's
`<plugin_data_directory>/<id>/config.json`. The host passes the path through
the existing context contract. Standalone defaults and plugin database
ownership are unchanged. [Pin legacy locations before rollout](README.md#pin-existing-plugin-data-before-upgrading);
there is no discovery or migration.

[Hosted storage](tests/test_plugin_storage.py) and [installer](tests/test_plugin_installation.py)
regressions cover independent SQLite data across reloads, changed working
directories, overrides, read-only previews, rejected providers, startup
failure, first-writer preservation, updates, rollback and reinstall. In separate
offline smoke tests all seven [plugin revisions](#plugin-inventory) reached
ready across three starts in two synthetic libraries (default and custom
roots), with plugin-owned initialization for Subtitles and a fixture import
for PocketTube. Database and output targets stayed local to each library.

### R8. Separate source evidence from the database decisions it informs

`core.py:247,276,565,703,3771,4476,6509,7890,8268` spans classification,
source priority and writes. Long calls and loosely shaped dictionaries
make a missing observation easy to mistake for an explicit negative.
Keep the Python and SQL classifiers semantically aligned; playlist removal
is a collection overlay (`queries.py:97,686`), not another YouTube status.
Retain the independent recovery record. This is exposure to future drift,
not a proposal to redo the prior availability fixes.

**Resolved.** [Source policy](yt_library/library/) handles video priority
and availability, channel-page authority, playlist evidence and archive
media independently of I/O. The SQLite adapters retain caller ownership of
transactions. Header checks and enumeration share one header writer;
ordinary and Liked videos share ingestion but preserve their distinct
membership and reaction rules. No schema or API change.

[Source regressions](tests/test_source_observations.py) cover the priority
matrix, classification parity, explicit clears, partial visibility,
rollback and account-local state through worker and read paths. A separate
comparison with the pre-extraction writers matched 1,720 deterministic
transitions and the video, playlist, channel and search read models.
[Recovery failure tests](tests/test_recovery_transaction.py) exposed a
separate transaction bug: commit `618b6d5` rolls back partial identity
writes before recording an error. The recovery worker covers all statements
and 39/40 branches. The remaining implicit loop exhaustion is unreachable:
at least one attempt runs and the final attempt cannot continue. No coverage
exclusion was added.

### R9. Give search one typed request and an explicit result pipeline

`server.py:239,380,477,1375,1796` normalizes overlapping native and plugin
filters. `queries.py:754,2540,3106,4288` combines SQL eligibility, provider
supplements, grouping, selected facets, order, page and hydration. SQL
filtering and post-query grouping solve different problems; deleting either
path as duplication would be unsafe. `omni_search_data` originally required
the handler to assemble a 49-parameter call.

**Resolved.** [Typed inputs](yt_library/search_request.py) separate scope,
fields, filters and paging from provider evidence. HTTP and keyword callers
use the same selection, grouping and hydration paths. Collections keep their
occurrence model. Shared SQL predicates preserve the collection-only removal
overlay and the difference between unknown and empty selections. No schema,
wire, browser or provider contract change.

[Regression matrix](tests/test_search_pipeline.py): compare HTTP and Python
pages, stable facet populations, tied keys, channel scope, repeated playlist
positions, partial/failed providers, exclusion, projected videos, overlapping
matches and exclusive tracks. Separate comparisons against `b8436d5` matched
532 serialized query inputs (adapting old keywords to the new model) and
all 561 HTTP statuses and serialized JSON responses, including count-only
and failure paths. The combined facet pass now owns empty buckets and totals;
SQL returns observed buckets only. Removing the retired list counters kept
576 serialized pages identical across native, projected and hidden rows.
The regression matrix also checks empty results, dynamic categories and
stable counts across native filter changes and pagination.

**Large-page baseline:** add 10,000 public videos to Amber, each in one
playlist, 100 tied titles, alternate likes, a watch every third video.
Search titles for `Equal`, filter liked, sort title, offset 480, limit 40.
Both implementations returned 5,000 eligible results. Before and after,
SQLite traced 36 statements (14 reads) for omni and 19 (11 reads) for the
playlist. The final page plans retained the omni candidate scan and temporary
sort (2 steps) and the playlist-key and video-history index lookups with
ranking and sorting (24 steps). These are comparison points, not timing or
planner guarantees.

### R10. Isolate browser state by responsibility, not by plugin

**Resolved.** `templates/browser-state.js` owns bounded page reads, independent
History activity, view and tab-count caches, native and plugin facet snapshots,
render/prefetch lifetimes and the tab's Search URL. The old playlist path
could write some counts into fresh maps after Refresh. A separate channel
History map could also suppress a fresh tab lookup. Requests now retain their
original read owner. The active History total and lazy count share one cache.

Bootstrap, Admin status and log reads share cancellation and settlement checks.
Admin keeps separate runtime, full status and action cadences and incremental
queue and log streams. A canceled resume cannot suppress the next refresh;
retired stream callbacks cannot overwrite its data. No URL, plugin API, schema
or profile-selection change. The recursive tree and card builders stay shared.

[Full-document regressions](tests/README.md#browser-documents) reproduced
both late-count writes and the Admin resume and stream races before the move.
The original measured units exceeded 95% on both measures. Afterward the new
module and [selected integration scopes](tests/browser/coverage.js) reached
100% statements and branches. This does **not** cover all of `index.js` or
`admin.js`. Keep the independent DOM gate and real browser checks.

### R11. Make maintenance and startup boundaries explicit

**Resolved.** [Package maintenance](design.md#plugin-distribution-and-management)
belongs to the checkout. The CLI makes one controller eligibility decision
from the parsed service launch. A custom launch cannot apply, recover or
refresh the standard installation. The scheduler and dispatcher check the
same operation as the HTTP handler. Notes and tags now share the retryable
write pause; reads, stop, restart and authorized recovery remain available.

[Entry tests](tests/test_library_target.py) verify pre-import order, overrides
and activation settings after interruption. [Installer tests](tests/test_plugin_installation.py)
exercise staged changes, offline apply, interruption and rollback with fake
package execution. [HTTP tests](tests/test_maintenance.py) cover recovery,
paused writes, retry and the GET/HEAD image boundary. The [browser suite](tests/browser/documents.test.js)
checks both Admin response orders and rapid requests. Isolated controller QA
preserved a held job and allowed the same unsaved draft to be retried after
restart. No real package replacement or SCM installation was attempted.
P4 covers the related media writers and stored paths.

### R12. Measure repeated membership lookups before indexing

**Resolved.** [Date enrichment](design.md#playlist-membership-and-dates)
indexes the selected playlist once per batch. Both indexes refer to the same
mutable rows. They keep ambiguous IDs distinct from absent ones, so a known
but conflicting occurrence cannot fall through to another video. Matching
takes expected linear work in members plus evidence, excluding database
writes. No persistent cache, membership reconciliation or retry policy change.

Median seconds over three fresh temporary migrated databases per size,
comparing `bdeaeb8` with R12. Use unique video IDs, empty occurrence IDs
and one API timestamp (`2025-01-01T01:02:03Z`) per member. Time just
`apply_added_dates`, excluding setup and commit; assert one write per
member, then zero for the same evidence on that database.

| Members | First pass before → after | Unchanged repeat before → after |
|---:|---:|---:|
| 100 | 0.003 → 0.002 | 0.002 → 0.001 |
| 1,000 | 0.089 → 0.018 | 0.078 → 0.010 |
| 10,000 | 8.442 → 0.192 | 9.010 → 0.107 |

These are local matching times, not whole-scan timings. Two passes on
4,000 generated cases matched the original return values, write counts,
row IDs and all columns with a fixed clock. [Regression tests](tests/test_playlist_date_collection.py)
bound comparisons for both keys and check rollback, source ownership,
ambiguity, API/Music cooldowns and cancellation. Authentication and rate
limits still clear the interrupted timer; proxy errors retain the attempt.
[Offline web tests](tests/test_playlist_date_web.py) cover continuation,
session and Music substitution boundaries. Isolated API checks verified
date sources and both sort orders for repeated occurrences before and
after restart, with the queue hold preserved.

**Post-review: membership scans (P52).** Time `reconcile_memberships` alone
against the same in-memory membership schema, excluding setup and commit.
Compare to `e9f8020` after the occurrence-conflict fix. Median of three
runs, in milliseconds; set IDs are distinct and nonempty in the first
four rows. Reversals park and update each row, no-op scans write nothing.

| Membership | Before | After |
|---|---:|---:|
| 500 unchanged | 28 | 6 |
| 2,000 unchanged | 378 | 27 |
| 5,000 unchanged | 2,467 | 73 |
| 5,000 reversed | 1,668 | 164 |
| 2,000 unique videos without occurrence IDs | 378 | 28 |
| 2,000 copies of a video without occurrence IDs | 1,230 | 26 |

10,000 deterministic comparisons matched every column, row ID, write count
and error, including 5,997 ambiguous inputs. No network, external storage
or persistent index is involved. These are local timings, not scan durations.

## Post-refactor review

R1–R12 established an independently constructed runtime, library-relative
paths, isolated hosted storage and shared observation and presentation rules.
They did not establish interchangeability of two active libraries. Use these
checks when evaluating that boundary; see [remaining work](TODO.md).

| ID | Evidence and next boundary | Disposition |
| --- | --- | --- |
| P1 | A repeated discovery token returned a partial list that deleted an omitted owned playlist and its unretained videos. A short History batch could also end verification. | Checked pagination, cancellation and retries through [both workers and the CLI](tests/test_feed_discovery.py). |
| P2 | A valid session alone does not identify the intended owner. | A [lazy runtime observation](tests/test_library_account.py) is shared with providers but isolated between libraries. No automatic enrollment or expected-account policy. |
| P3 | Channel fallback used the checkout's Archivarix cookie instead of the selected library's. | [Direct and video-discovered channels](tests/test_channel_jobs.py) now use the dispatch binding. Failures retain queue and subject semantics. |
| P4 | Thumbnail writers and HTTP resolution assumed checkout paths. | [Storage](tests/test_thumbnails.py), [clip](tests/test_clip_jobs.py) and [playlist](tests/test_playlist_jobs.py) tests cover configured folders, different bytes for identical names and external roots. |
| P5 | A tab can outlive its listener. | [Document binding](tests/test_browser_binding.py) covers both shells, the host client, streams, assets and retained Search. Require a matching header for all writes, including older clients. Keep reads compatible and reload explicitly on mismatch. |
| P6 | Different database names under one configuration directory can still share sibling files. | [Read-only comparison](tests/test_storage_preflight.py) covers host-visible locations before concurrent tests. Private storage declarations remain plugin-owned. |
| P7 | Pacing, diagnostic state and service resume intent have different lifetimes. | [Diagnostics per dispatcher](tests/test_library_target.py), a [single process budget](tests/test_pacing_lifetime.py), one [target per child](tests/test_service_lifecycle.py) and [bound restart intent](tests/test_service_controller.py). |
| P8 | Folder and ZIP playlist imports differed on current scanned membership. | [Both commands](tests/test_takeout_playlists.py) use [shared readers](yt_library/sources/takeout.py), enrich dates after a scan and commit headers and members together. Retain the explicit folder-only filename fallback. |
| P9 | Large worker and source functions still obscure transaction boundaries. | [Worker modules](yt_library/workers/) and [Admin actions](tests/test_admin_queue.py) split under 100% line and branch checks. [Playlist jobs](tests/test_playlist_jobs.py) separate discovery, header, enumeration and persistence. Continue with source and dispatch owners. |
| P10 | Independent unit fixtures do not exercise every combined transition. | [Concurrent runtimes](tests/test_concurrent_libraries.py) cover simultaneous edits and plugin work, interrupted restart and retry, settings, media, hold and outcome persistence. Real listener replacement is a separate browser and controller check. |
| P11 | A rejected manual plan could commit a generator's earlier inserts and reprioritize unrelated pending work. | [Planning entry points](tests/test_plugin_plans.py) check rollback before error handling, commit before dispatch, hook isolation and automatic follow-ups. |
| P12 | A failed Takeout archive or reconciliation left an Admin run marked running. | [Source and request tests](tests/test_takeout_requests.py) distinguish input and processing failures, verify rollback and retry, and retain CLI exit behavior. |
| P13 | Starting metadata could clear manual work queued after the empty check. Other batch plans could count a concurrent insert as their own. | [Two-connection tests](tests/test_admin_queue.py) verify read-before-write planning, scoped reuse, rollback and commit before dispatch. No metadata rebuild or clear is needed. |
| P14 | Invalid queue parameters and a stale standalone plugin toggle could end a request without a response. | [Admin actions](tests/test_admin_queue.py) reject invalid integers before planning, preserve blank defaults and distinguish managed packages, missing plugins and unchanged state. |
| P15 | Starting a conflicting listener could interrupt jobs in the existing library, clear a hold and leave a plugin host open. Windows could even admit two listeners. | [Service entry](tests/test_library_target.py) reserves the address before library changes and releases resources across failed startup, shutdown and normal restart. This is not a database lease. |
| P16 | A signed-out response kept a browse task, but consumed a video session's next or panel task as an error or success. | [Transport and worker tests](tests/test_plugin_transport.py) check interruption, scoped hold, retained queue identity, successful retry and the distinction between sign-out, challenge and malformed data. |
| P17 | Video requests were measured before a second encoding. Account, watch and panel pages were checked only after an unrestricted read. | [Stream fixtures](tests/test_plugin_transport.py) verify the sent bytes and pre-decode limits, exact fit, overflow, cleanup and the separate projected size limit. [Identity](tests/test_youtube_identity.py) also rejects oversize input before decoding. |
| P18 | An in-flight My Activity session could replace a newer Admin upload between parsing and opener construction, during staging or with an unchanged timestamp. | [Rotation tests](tests/test_activity_rotation.py) exercise worker, Admin and plugin sessions, interrupted writes and competing libraries. [File validation](tests/test_cookie_files.py) keeps malformed rows out of status and errors. |
| P19 | Local session checks accepted unrelated domain suffixes; the YouTube diagnostic and validation paths selected cookies separately. | [Local session fixtures](tests/test_local_sessions.py) verify shared domain boundaries, distinct allowed hosts, legacy header compatibility, redaction, disposable copies and no network use for local checks. |
| P20 | The playlist fallback accepted explicit History sign-out, or interpreted `player_status=missing` as a missing file. Either could consume retryable work. | [History and probe](tests/test_feed_discovery.py) share sign-out evidence. [Playlist jobs](tests/test_playlist_jobs.py) retain the row and prior membership, then retry after a confirmed login. Worker decisions use explicit status, not diagnostic text. |
| P21 | Plugin My Activity pages could publish a repeated token, terminal replay or empty non-terminal page that the account collector rejected. | [Account and plugin collection](tests/test_activity_collection.py) share lazy continuation validation and form generation. Verify record-level progress, genuine completion, consumer cancellation and distinct requested sizes. |
| P22 | Account sync classified error messages as rejected or expired cookies; plugins signaled credential failure on transient file changes and unrelated redirects. A continuation could miss a real sign-in. | [Source and consumer tests](tests/test_activity_collection.py) verify typed credential failures across both pages, strict response origins, redirect and shell evidence, transient errors, cleanup and queue disposition. |
| P23 | A simultaneous My Activity save could commit after the overlap read but before the first write, mixing first-collection counts with existing rows. | [Two-library storage test](tests/test_activity_storage.py) forces a competing save. Use the shared database writer reservation before reading prior evidence, preserve caller-owned rollback, and leave unrelated libraries free to commit. |
| P24 | Even a tiny account update hydrated both My Activity source tables to compute overlap. The CLI and worker repeated the gap rule. | [Storage regressions](tests/test_activity_storage.py) bound row materialization and verify overlapping IDs across kinds, legacy rows, first collection and repeated input. Count prior rows in SQLite and keep only the first lookup per resolved source ID in this batch. |
| P25 | Matching date-only YouTube rows revisited every previously matched candidate for each repeat and hydrated unrelated exact rows. | [Repeated-watch and timezone tests](tests/test_activity_storage.py) bound event lookups. Retain only needed candidates per video and local day; consume once in ordinal order. Compare report totals, tie order and progress, not just merged counts. |
| P26 | Takeout reconciliation kept complete playback records for every source even if there were no matching pairs. | [Mixed-source storage tests](tests/test_activity_storage.py) preserve timestamp validation and ambiguous groups, fetching playback evidence only for candidate ID pairs. A 517-pair fixture crosses two batch boundaries and checks each assignment. |
| P27 | Takeout truncated the UTC instant to derive its watch date, so History, its heatmap and Search could disagree with local reconciliation and plugin snapshots. | [ZIP and extracted-folder imports](tests/test_takeout_requests.py) use the library timezone for new exact dates. Test both sides of midnight, unchanged UTC timestamps, unknown times, timezone changes, repeat imports and the independent date-only play. No backfill. |
| P28 | Reconciliation could overwrite newly saved progress and a waiting timezone refresh could apply an older setting. | Reserve the library writer before [reading occurrences](tests/test_activity_storage.py) or resolving the [current timezone for Admin](tests/test_takeout_requests.py). Verify competing writes, independent sibling commits, retry, rollback and both request orderings. |
| P29 | A partial video or channel write could restore obsolete fields after a concurrent update. Two discoverers could both plan follow-ups for one new ID. | [Write tests](tests/test_entity_storage.py) preserve the latest reaction and channel status. [Discovery tests](tests/test_plugin_services.py) exercise the input bound, a reused mapping, independent connections, retry and atomic queue insertion. |
| P30 | Queue changes could be paired with a later count or miss pruned events; retiring a runtime left independent stream loops active. | [Admin HTTP tests](tests/test_admin_streams.py) interleave writers during queue and log pages, hold cursors per connection, verify complete gap resets and end only the selected library’s streams. |
| P31 | Log counts classified tokens in Python but a separate SQL predicate hid matching rows. | [Log filter tests](tests/test_worker_logs.py) compare all pages against the same selection. Preserve mixed-token precedence, classify distinct levels, bind the accepted levels and use the creation-order index for pages. |
| P32 | Live Admin logs classified mixed-case prefixes differently from pages and repeated missing recovery titles as IDs. | [Browser tests](tests/browser/documents.test.js) and [HTTP events](tests/test_admin_streams.py) compare server-owned rows, source and cumulative verbosity through replay, reload and filter changes. Keep grouped events for existing clients. |
| P33 | A failed Archivarix search, missing stream or premature EOF could write `NOT_FOUND` and consume the job. | [Synthetic transport and worker tests](tests/test_archivarix.py) reserve that result for a completed search, retain failed attempts for retry, and distinguish stream quota, HTTP 429 and stop. |
| P34 | Sparse archive updates erased resolved identity, and channel details could cross IDs or pollute another cache entry. | [Archive transport and SQLite tests](tests/test_archivarix.py) verify compatible partial evidence, wrong channels, handle resolution, malformed events and cache isolation. |
| P35 | A visible item with unknown playability or a members-only restriction consumed a hidden-video notice. | [Reader tests](tests/test_playlist_readers.py) exercise the selected panel or page through the common availability classifier and both playlist writers. A count gap alone never creates slots. |
| P36 | Playlist, plugin and diagnostic yt-dlp setup was duplicated. A newly created cookie file could be blamed for an earlier anonymous request. | [Cross-entry tests](tests/test_ytdlp.py) exercise a single disposable session per call, host options, cookie replacement, retry differences, stop and error handling. |
| P37 | Clip discovery could publish partial order and queue scans after a repeated token or Stop. | [Discovery tests](tests/test_feed_discovery.py) exercise the shared History, playlist and Clip pagination guards, embedded Clip data, malformed pages, sign-out, retry and final-page cancellation. |
| P38 | With no player verdict, watch titles implied playable and Clip sources implied unavailable. Bare error codes and accessible membership badges also diverged. | [Paired player fixtures](tests/test_clip_observations.py) check direct and Clip-source reads, preserve unknown observations and verify both badge formats against stored detail rows. |
| P39 | A Clip timeout or unrelated page marked it unavailable, touched a previously linked video and could start more work. | [Worker tests](tests/test_clip_jobs.py) and [page fixtures](tests/test_clip_observations.py) separate inconclusive, explicit removal, restoration, ID mismatch, sparse identity, authentication failure and cancellation. Compare the entire source row before and after. |
| P40 | A refreshed relative Clip age kept the prior label’s timestamp, reversing Search order. Cards could show the prefix twice or show missing views as zero. | [Observation tests](tests/test_clip_observations.py) exercise both scan orders, repeated, missing and older labels, leap dates, exact dates and both sorts. [Document tests](tests/browser/documents.test.js) compare cards and detail. |
| P41 | The Clips sort menu worked only until preference saving reverted a server rejection. | Native contexts derive from the Search kind order. [Route tests](tests/test_library_routes.py) cover per-library persistence and rejection. [Browser tests](tests/browser/documents.test.js) cover rapid updates and links. |
| P42 | Matching display names could classify another channel’s playlist as owned, allowing deletion when absent from discovery. | [Owner evidence tests](tests/test_owner_evidence.py) cover discovery, header-only and full scans, foreign verification, matching-ID renames, sparse observations and rollback. The live paths use one ownership decision; historical migrations are unchanged. |
| P43 | Playlist ownership could change after an authenticated 404 but before deletion. Discovery also read the library twice to decide which scans were new. | [Playlist job tests](tests/test_playlist_jobs.py) exercise a second writer during artwork collection and at seven read/write boundaries, rollback, tombstones and prior date evidence. Ownership is checked after acquisition under the writer reservation; the saved insertions drive scan planning. |
| P44 | A Clip marked mine could transfer a library owner’s name or artwork to another channel, overwrite a known ID or relabel the library owner on a sparse refresh. | [Clip owner tests](tests/test_owner_evidence.py) distinguish direct evidence from a batch-local fallback, including overlapping library IDs, duplicate records, replaced owners and rollback. No inferred channel write. |
| P45 | Zero-start Clips lost their start on write; detail and cards treated unknown starts as zero while Search skipped them. | [Bounds tests](tests/test_clip_bounds.py) distinguish absent from zero in all three parsers, storage, provider inputs and facet counts. [Browser tests](tests/browser/documents.test.js) require a real interval for a duration. |
| P46 | Clip detail resolved through the first ten partial ID search matches, so a real Clip could return 404. | [Route tests](tests/test_search_pipeline.py) put the exact ID on the third Search page. Share source projection and watch/annotation hydration; constrain detail by exact primary key, including absent-source and unrecognized references. |
| P47 | SQLite lowercased only ASCII while native search terms used Unicode folding. Exact text could miss, and joining columns created false phrases. | [Search tests](tests/test_search_hits.py) cover per-field comparisons and original-text highlights across Search, collections, History and activity, plus literal wildcards and unchanged note/tag semantics. |
| P48 | A refresh could replace cache-only release history or save an unreadable file. Admin and service verification accepted different partial plugin identities. | [Installer regressions](tests/test_plugin_installation.py) retain prior releases within the actual on-disk limit, isolate bundle previews, and use one exact ID/distribution match for controls, selection, staging and restart verification. |
| P49 | A stale controller action could raise twice or mark a failed operation successful. Preparation could record a newer environment than the resolved plan, and health timeouts claimed nothing changed. | [Controller regressions](tests/test_plugin_controller.py) cover full simulated installation and replacement, late commands, interrupted phases and stale plans with [synthetic artifacts](tests/package_fixture.py). |
| P50 | CLI plans skipped wheel checks until installation, and staging began downloads before validating the whole plan. Malformed declarations and resolver records leaked parser errors. | [Validation tests](tests/test_package_validation.py) check both entry points, exact artifacts, duplicate and malformed reports, compatibility and cleanup. Only the controller stages dependencies; neither path persists their URLs. |
| P51 | Repeated occurrence IDs or mixed duplicate/hidden evidence could transfer dates or silently replace saved members. | [Scan regressions](tests/test_playlist_added_dates.py) preserve the prior member rows on ambiguous claims and distinguish confirmed re-adds. [Worker tests](tests/test_playlist_jobs.py) verify error reporting and absence of follow-ups. |
| P52 | Membership reconciliation searched the same rows and movement plan once per item. | A batch-local plan indexes occurrences and positions before the savepoint. [Comparison tests](tests/test_playlist_added_dates.py) bound work independently of elapsed time; see [R12 benchmarks](#r12-measure-repeated-membership-lookups-before-indexing). |
| P53 | A cancelled or tiny History export could still read every provider in full. SQL cancellation could be lost or mask unrelated errors. | [Snapshot regressions](tests/test_plugin_history_snapshot.py) check preflight, one shared provider budget, lazy cancellation and release of interrupted reads. Provider failures stay separate from a host stop. |
| P54 | A whole-second watch could appear newer than a later fraction of the same second. Reconciliation could attach progress to the wrong occurrence. | [Precision tests](tests/test_history_precision.py) compare SQL and Python ordering, aggregate timestamps, queue priority, provider matches and occurrence-owned progress. Exact ties retain the event-ID tie-break. No backfill. |
| P55 | Channel-scoped Search included unidentified playlist slots, and an annotated video could return the opposite note label to its filter. | [HTTP regressions](tests/test_search_pipeline.py) compare filtered pages, totals and facets. Reuse the SQL video classifications before hydration and reserve unidentified slots for searches that can include them. |
| P56 | The Playlisted videos tab counted a different set before opening. The active tab could also inherit temporary filters from the previous playlist. | [Document tests](tests/browser/documents.test.js) compare lazy one-row requests with active reads, saved preferences, filtered History totals and independent plugin retries. The channel-wide search remains separate. |
| P57 | Plugin navigation repeatedly walked ancestor chains and rescanned all groups for each level of a child-first tree. | [Navigation tests](tests/test_plugin_navigation.py) check validation, bounded unmatched expansion, sibling isolation, deep child-first selection and bootstrap/search agreement across channels and playlists. Validate each chain and visit each selected group once. |
| P58 | One non-JSON provider status could prevent the app or Admin loading. Invalid route payloads failed during transmission, and bad JSON numbers could reach save handlers. | [HTTP tests](tests/test_plugin_responses.py) check independent status snapshots, malformed diagnostics, absent and failed routes, asset errors, exact request limits, no mutation on rejected input, no replay and successful retry. |
| P59 | Startup consumed one-shot declarations before status, navigation, asset serving or scheduling could read them. | [Declaration tests](tests/test_plugin_declarations.py) exercise both discovery interfaces, invalid and valid Admin controls, one-shot iterables, detached results and live method-based worker capacity. |
| P60 | Reading a worker declaration again after selection could lose a job, strand a running record or block unrelated providers on an exception. | [Plugin task tests](tests/test_plugin_jobs.py) cover direct start, rejected manual enqueue, provider isolation, retry and a definition that changes after selection. [Dispatch tests](tests/test_dispatch_lifecycle.py) preserve pending jobs, service limits and interruption. |
| P61 | An interrupted task was counted and relaunched immediately. A failed terminal write could strand a running record after consumption. | [Task lifecycle tests](tests/test_plugin_jobs.py) compare before/after with a concurrent reader, inject a failed terminal update, try invalid results, keep the event cursor unchanged on rollback and check retry, siblings and progress. |
| P62 | Truncated plugin IDs and options could route an operation to an undeclared value. Invalid payloads and overlong scopes reached storage. | [Declaration tests](tests/test_plugin_declarations.py) check bounded reads and 80/81 character identities. [Planning](tests/test_plugin_plans.py) and [execution](tests/test_plugin_jobs.py) enforce the same finite, bounded JSON object contract with complete plan rollback. |
| P63 | Invalid text, nested card data or a late provider exception could interrupt shared search, History, detail or queue responses. | [Search contracts](tests/test_plugin_search_contract.py), [HTTP responses](tests/test_plugin_responses.py) and [planning](tests/test_plugin_plans.py) cover channel and standalone hooks, invalid and partial contributions, required filters, sibling projections, rollback and retry. |
| P64 | Admin drafts rejected port zero only in the browser. A proxy URL with multiple @ characters could leave part of its credentials in a diagnostic. | [Offline proxy tests](tests/test_proxy_transport.py) verify port limits and rejected settings, request logs, wrapped errors, probe semantics, credential removal, tunneling and TLS destination names. |
| P65 | Missing or malformed subscriptions were skipped before treating the response as a complete replacement; this could remove valid subscriptions and notification settings. | [Snapshot tests](tests/test_subscription_snapshot.py) exercise the explicit CLI command, invalid or repeated pages, stated totals, duplicates, storage preflight, valid empty lists and a successful retry. |
| P66 | New account-import memberships bypassed date validation, stored ambiguous or future dates and could move Last updated. | [Snapshot date tests](tests/test_snapshot_dates.py) check the same evidence rules on insertion and retry, existing and repeated IDs, occupied and retained positions, missing dates, Last updated and the follow-up scan. |
| P67 | A failed OAuth refresh could replace a saved token before validating it. Provider errors could expose private response data. | [Offline OAuth tests](tests/test_youtube_oauth_workflow.py) cover explicit authorization, local readiness, proxied and direct refresh, invalid results, rate-limit interruption, private diagnostics and atomic replacement failure. |
| P68 | Manual archive thumbnail searches trusted old scan counts, treated a title hit as a full media check and could block writers while downloading. | [CLI tests](tests/test_thumbnail_search.py) compare current playlist counts, check known and external IDs, concurrent writes, closure and rollback. [Transport tests](tests/test_archivarix.py) cover malformed listings. |
| P69 | Release checks skipped quoted filenames, accepted a mismatched wheel distribution in check mode, and resolved package-level factories differently on version updates. | [Version tests](tests/test_release.py) and [offline rehearsals](tests/test_release_candidates.py) cover exact paths, shared package and wheel identities, catalog selection, proxy staging and artifact verification without publication. |
| P70 | Running multiple schema scripts could commit the current version before later steps failed, making a retry skip a partial upgrade. | [Transaction tests](tests/test_migration_transactions.py) exercise fresh and late failures, original data and index preservation, retry, writer contention and a competing upgrader. Startup rechecks the version under the writer and commits the full upgrade together. |
| P71 | The pre-v20 upgrade could tombstone a foreign playlist and delete its video when two distinct YouTube channels shared a name. | [Upgrade fixtures](tests/test_migration_evidence.py) verify that the live ownership rule protects the foreign playlist, while owner inference and Takeout evidence still retain their historical roles. No retroactive changes. |
| P72 | Duplicate pre/post-bootstrap definitions omitted the My Activity foreign key on pre-v13 upgrades. A missing migration step could still report the target version. | [Early schema tests](tests/test_migration_evidence.py) and [failure injection](tests/test_migration_transactions.py) verify one prerequisite pass, links and indexes on existing tables, and a final version check before committing. No rebuild of existing version 40 databases. |
| P73 | A short body could overwrite a cookie file or annotation, dispatch an incomplete plugin request or launch maintenance. Invalid Admin flags silently disabled settings. | [Mutation tests](tests/test_request_bodies.py) and [settings tests](tests/test_setting_writes.py) verify exact bytes, shared JSON validation, route-specific limits, no side effects on rejection and successful retry. |

## Workflow inventory

These traces connect decisions to observables. They are navigation aids for
the next change, not a list of independent layers to rewrite.

| Workflow | Entry → shared path → result | Preserve and challenge |
|---|---|---|
| Initialize, Update, Rebuild | `server.py:1068,2789,2865` and scheduler `:873` → `core.py:10199,10252,10410–10450` → `plugins.py:1975`, persistent queue → `workers/dispatcher.py` → Admin `server.py:1260` | Update origin reaches hooks; Initialize alone includes LL in these plans. Rebuild replaces selected automatic work. Assert commit before start, rollback before dispatch, interruption and resume. |
| Manual and batch metadata | `server.py:1088,2810` → worker `workers/metadata.py` → `core.py:4476,703,565` → detail `queries.py:1677` | No invented watch progress. Validate positive, inconclusive and negative evidence, newly discovered channel and plugin callbacks, no duplicate work on retry. |
| Playlist scans | `server.py:1135`, `cli.py:253` → `workers/playlists.py` → `core.py:7890,8268,8373` → `playlist_membership.py:28`, `playlist_dates.py:194` → `queries.py:496,754` | Header-only vs enumeration; preserve order, duplicate occurrences, authoritative visibility and missing slot evidence. Test short/ambiguous scans, cancellation, R1 and R2. |
| History | `cli.collect_my_activity`, `workers/account.py`, `workers/history.py` → `core.save_my_activity_events`, `history_projection.py` → `queries.py` | Match one-to-one; exact UTC, date-only and undated are different. Preserve repeated watches, zero ordinals, heatmap offsets and independent provider history. |
| Clips and recovery | `server.py:2813`, `cli.py:296` → `workers/clips.py`, `workers/recovery.py` → `core.py:6264,6509` → `queries.py:1677,4334` | Clip identity differs from source. Verify automatic vs explicit, terminal suppression, thumbnail-only, authoritative media absence and later YouTube changes. |
| Search, channel and playlist scope | `templates/index.js:5508,5525,5770` → `server.py:1535,1596,1796` → `queries.py:754,2540,3106` → `server.py:314` and browser cards | Group matching playables before paging; do not collapse watches or playlist positions. Exercise R9, including stable facets and provider failure. |
| Notes, tags and details | `server.py:3183,2185` → `annotations.py:136` → FTS and links → `server.py:1683`, `annotations.py:208,253` | Test invalid input, edit, clear, search, reload, old note markup and segmented hits. Preserve removal and rollback safeguards (R1/R3). |
| Settings | `server.py:2269,2450,999` → `config.py:760,784` → `server.py:733,2653` | Serialize concurrent writes; failed replacement leaves memory/disk aligned. Preserve live settings versus restart-required ones. |
| Plugin lifecycle | `server.py:3149` → `plugin_installation.py:199,228,256,292,347` → `plugins.py:1476,1612,2646` | Validate catalog, stage, pause, restart, enable/disable, verify/rollback. Keep plugins optional. Verify no plugin file cleanup under another root. |
| Restart and recovery | `scripts/service.ps1:280,342,529,895,914` → `scripts/service_runtime.py:184` → `server.py:3467` → `core.py:10925` | PID/readiness, desired running/paused state, retained holds and interrupted runs are different facts. Validate with an isolated controller, never by restarting the live library for this review. |

## Plugin inventory

Original boundary inspection; revisions are independent of core. Paths are
relative to the named repository. The last column documents the **pre-R7**
fallbacks, not current hosted defaults. Keep standalone use and explicit
configurations working.

| Plugin / commit | Host contribution worth preserving | Earlier fallback without a config path |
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
  plugins (`workers/dispatcher.py`). `core.py:80` references worker types under
  `TYPE_CHECKING`, not a runtime dependency. Stream reconfiguration at
  `core.py:88` is an import side effect; test CLI/redirected output before
  moving process setup to the entry point.
- **Dependency direction:** [Transport](yt_library/plugin_transport.py) owns
  session policy and no longer imports the plugin host. The [My Activity
  source](yt_library/sources/my_activity.py) parses and orders events without the CLI
  or storage. The CLI initializes the schema once; it and the queued account
  worker share normalization, [activity persistence](yt_library/storage/my_activity.py)
  and [write-path tests](tests/test_activity_collection.py). The same source
  identity and update path serves watch and subscription evidence. The two
  canonical projections retain their own precedence and counting rules.
  [Reconciliation](yt_library/history_reconciliation.py) matches and merges
  evidence on the supplied connection without loading the application, account
  or plugin host. [Calendar helpers](yt_library/time_utils.py) own the local
  day and timezone validation used by imports, configuration and Admin.
  [Video and channel writers](yt_library/storage/entities.py) only need the
  caller's connection. Both writers and queries can use [broadcast rules](yt_library/library/broadcasts.py)
  without importing the polling schedule, configuration or network stack.
  [Queue queries](yt_library/queue_queries.py) share ordering, fields and
  joins for Admin pages, snapshot and delta events and explicit job subsets.
  `playlist_dates.py` still imports core locally for web transport and logging.
  Move dependencies to actual owners, not a generic utilities package.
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

Python 3.12, coverage.py 7.18, 38 production Python files initially and 47
after R12. Discovery includes a Node wrapper. The separate browser suite
uses the same offline handler. No new coverage exclusions.

| Measure | Starting point | Initial review | After R12 | Next gate |
|---|---:|---:|---:|---|
| Unittest cases | 733 | 780 | 910 | Full suite; no new skips |
| Statements | 12,169/16,077 (75.69%) | 12,518/16,077 (77.86%) | 13,482/16,452 (81.95%) | ≥95% on each affected unit and ultimately overall |
| Branches | 4,234/6,290 (67.31%) | 4,374/6,290 (69.54%) | 4,661/6,306 (73.91%) | ≥95% separately; critical transitions exercised |
| Browser behavior | Node wrapper | 184/184 Node tests | 183 Node + 33 DOM | Run both suites and live QA; retained URL tested through navigation instead of a source match |

The aggregate goal was **not** achieved at R12. No single
percentage authorizes a move. SQL executed inside a covered line still needs
a semantic matrix: R1 was reproducible even with full line and branch coverage
of `reconcile_missing_library_playlists`.

[Run the gate](tests/README.md#coverage-contract) on both sides of a move.
It protects fully covered files or symbols and rejects missing modules.
The CLI and shim, config, paths, history identity, annotations, request pacing, account
identity, worker-run recorder, queue planning, scheduler and selected server
and canonical write paths are protected. This includes playlist pruning,
service entry, CLI target checks, annotation writes, the annotation PUT handler,
queue starts, hosted storage, plugin activation, package preview/configuration,
the four observation modules, their main write adapters, the request parser,
the GET and mutation routers, shell rendering, the search pipeline, package
bootstrap, the file-serving boundary and playlist date acquisition and matching.

| Area at R12 | Statement / branch at R12 | Add before moving |
|---|---:|---|
| `WorkerQueueDispatcher` | 100.00 / 100.00 | Keep R5 interleaving, cancellation and shutdown tests with the owner |
| `cli.py` | 100.00 / 100.00 | Retain R6 identity and R11 pre-import and service launch checks |
| `core.py` | 73.55 / 63.18 | 749 missed branches; prioritize import failure and queue transitions |
| `server.py` | 88.60 / 88.45 | Rejected actions, body validation, status/event reconnect and shutdown |
| `queries.py` | 94.29 / 89.40 | Preserve R9 matrix; check list, detail and History units individually before moving |
| `plugins.py` | 83.40 / 69.31 | Lifecycle, version negotiation, bounded calls, invalid contributions, teardown |
| `plugin_transport.py` / `plugin_installation.py` | 63.04 / 43.48 and 68.18 / 53.12 | Fake HTTP/session expiry, preparation and post-apply verification |
| `scripts/service_runtime.py` | 65.56 / 47.83 | Simulate restarts, hold preservation and interrupted run state; controller QA separately |

The pre-binding [service lifecycle suite](tests/test_service_lifecycle.py)
brings both Python service scripts to 100% statements and branches, including
the distinction between shutdown and explicit stop. The PowerShell controller
and real SCM are outside that measurement. Repository checkpoint: 1,039 tests,
87.07% statements and 79.63% branches; see the gate for enforced floors.

The [Takeout](yt_library/sources/takeout.py), [My Activity](yt_library/sources/my_activity.py)
and [Archivarix](yt_library/sources/archivarix.py) readers and [link helpers](yt_library/links.py)
are independent of persistence. Archive searches share their transport,
but only an exact ID or completed search settles a video lookup. Optional
channel lookups can return partial evidence. Queries use the history and playlist owners
for evidence labels and the video owner for availability. A clean-process test
checks that importing queries does not load core or the application.

## Proposed physical layout

This is a destination for demonstrated boundaries, **not** an instruction to
create empty packages or rename everything now.

```text
yt_library/
    application/  runtime.py  configuration.py  paths.py
    storage/      entities.py  my_activity.py
    library/      videos.py  channels.py  playlists.py  recovery.py  clips.py  history.py  annotations.py
    sources/      youtube.py  my_activity.py  takeout.py  archivarix.py  youtube_data_api.py
    queries/      search.py  filters.py  collections.py  history.py  details.py
    workers/      dispatcher.py  lifecycle.py  diagnostics.py
                  account.py  metadata.py  playlists.py  clips.py  history.py  recovery.py
    plugins/      host.py  contracts.py  transport.py  installation.py
```

Only create a file when it has a coherent responsibility. Keep good existing
boundaries in place where a move would add no value. Prefer explicit Python
dependencies and focused data types. The runtime constructs collaborators;
it is not a global registry or a parameter to every helper. Keep the CLI
shim and versioned public contracts. As with `workers/`, for `queries.py` and
`plugins.py`, switch each module to a package in a single verified step with
intentional exports; do not leave a same-named module and package competing
for resolution. Check imports, patch targets, resource lookup, console
commands, release packaging and plugin discovery in a clean interpreter.
Move code and change behavior in separate commits.

## Review pass ledger and proposed sequence

| Pass | Evidence reviewed | Open verification |
|---|---|---|
| 1. Architecture | Imports, entry points, construction, existing owners | Clean-process import and packaging after each move |
| 2. Scope | Resource table, A/B configs, callbacks, stores, holds, media binding and diagnostics | Browser context and restart state |
| 3. Integrity | Schema, scan and deletion paths, migrations, R1–R3 regressions | Rollback injection and older schemas at each changed boundary |
| 4. Acquisition | Metadata, channel, playlist, recovery, history, date boundaries | Recorded offline response permutations for each extraction |
| 5. Concurrency | Scheduler, queue plans, worker starts, R4 and R5 interruption matrix | Recheck ownership at each subsequent extraction |
| 6. Reads | Search, occurrence projection, counts, detail, synthetic timing | R9 differential and performance checks |
| 7. HTTP | In-memory requests for details, search, Admin, edits, Update and maintenance | Stream delivery, disconnects and shutdown |
| 8. Browser | Request state, filters, paging, full documents and scoped JS coverage | Maintain R10 checks; other renderers still need coverage |
| 9. Extensions | Host and seven plugin boundaries, core fake providers | Per-repository deeper workflow reviews and tests |
| 10. Maintainability | Coverage inventory, gaps, brittle name and file checks | Raise independent floors; incremental typing at new seams |
| 11. Operations | Isolated controller, held queue, fake package lifecycle, service startup | Backup/restore and real package rollback rehearsal |
| 12. Convergence | R1–R12 ranked by risk, ownership and payoff | Approve next scope; recheck evidence against HEAD |

1. **Review and safety net (this milestone).** Keep the original worktree
   untouched. See [fixtures and verification](tests/README.md). This is the
   first pass, not a release or approval for a broad refactor.
2. **Correctness track, separately approved.** R1–R4 and R11 are complete.
   Keep product policy changes separate from file moves.
3. **First architectural slice.** R6 path and target verification, R5
   runtime ownership and R7 hosted plugin storage are complete. Preserve
   the single-library defaults and existing browser contract.
4. **Dispatch and source ownership.** R8 source boundaries and R12 date
   matching are complete. Preserve the dispatcher, runtime and source gates.
   Compare database effects, API payloads and queue events.
5. **Queries, browser, plugins.** R9 query stages and R10 browser state are complete.
   Retain the R7 isolation checks and R10 browser gate.
   Finish with two independent end-to-end library environments; only then
   make multi-profile product decisions.

Each implementation milestone needs one reversible scope, negative and
positive behavior tests, full local checks, isolated live QA as applicable
and a substantive commit. A reproducible defect is not a license to silently
change policy. Record accepted work in TODO, durable contracts in the design
and outcomes here; do not turn the review into a parallel specification.
