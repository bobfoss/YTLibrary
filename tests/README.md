# Refactoring checks

Use the separate checkout and its own virtual environment. Do not copy the
running installation's configuration, databases, plugin environments, queue,
exports, cookies, grants or media. Work from the refactor repository root.

## Offline libraries

The suite makes fresh SQLite databases under temporary directories. For
repeatable, disposable inspection outside a test, create a **new** directory:

```powershell
.\.venv\Scripts\python.exe -m tests.library_fixture .codex/qa
```

This refuses an existing target. Pick another name for a fresh pair. Each
child has a real config and migrated schema. No listener starts. Defaults are
loopback on 18765 (Amber) and 18766 (Cobalt), schedules and automatic retries
off, no enabled plugins and no credentials. The ports are suggestions, not
reservations. These configs do not sandbox outbound network calls. Never run
real fetches from a test. The service controller does **not** automatically
select either child. Do not start a service with defaults from this checkout.

Before using two or more synthetic libraries, compare their actual config
files. Run the [storage check](../yt_library/application/check_storage.py)
from the refactor root (no service or plugin startup):

```powershell
.\.venv\Scripts\python.exe -m yt_library.application.check_storage .codex\qa\amber\yt_library.config.json .codex\qa\cobalt\yt_library.config.json
```

Require exit 0. Exit 1 means overlapping host-known locations, 2 means the
check could not run. Review [test cases](test_storage_preflight.py) for
aliases, nested folders, database sidecars and pinned plugin overrides.
Independently check command-line overrides and plugin-private paths.

Both libraries have the same IDs. `example0001` is public, liked and watched
twice in Amber, unlisted, disliked and watched once in Cobalt. A recovery
record does not replace either observation. `PLexample` has five positions
and four distinct results, including a repeated video, a members-only item,
one unavailable video and one unresolved slot. Notes, tags, channel, clip,
history precision and progress let tests detect accidental crossover.

For no-listener HTTP QA use [OfflineService](offline_service.py) and see
[the route tests](test_library_routes.py).
They exercise HTTP parsing and serialization, the handler, plugin host with
no installed providers, SQL and response bodies. They do not test real
browser rendering or the Windows service lifecycle.

[Account lookup (P2)](test_library_account.py) uses the same runtime constructor
with controlled provider discovery and synthetic account pages. Two providers
and the host share one lookup; a sibling with identical cookie bytes can
complete independently. Exercise replacement through the Admin route and
keep both positive and negative caches scoped to their library.

The original review probes now run as regression tests: [playlist retention
(R1)](test_playlist_retention.py), [CLI completion and interruption
(R2)](test_cli_workflows.py), [annotation transactions (R3)](test_annotations.py)
and [scheduled starts (R4)](test_scheduler_workflows.py). The HTTP tests
also exercise request rollback and check that Admin reports the right
cause, counts and retry behavior when a scheduled start is blocked.

[Runtime isolation (R5)](test_runtime_isolation.py) runs two dispatchers
and their real child threads with identical SQLite keys. Controlled jobs
hold the work open while Admin stops one library and checks the other.
[Dispatcher tests](test_dispatch_lifecycle.py) cover live ordering, limits,
refusals, cancellation, plugin failure and interruption, cleanup and retry.
Use synchronization events and bounded joins, not assumptions about thread
speed. No provider or network access is required.

[Plugin plans](test_plugin_plans.py) compare all columns in the queue, event
stream and log before and after a rejected generator. Use two connections to
test visibility at dispatch and a competing insert. A hook failure must leave
other work intact and record the error. Worker follow-ups must remain
automatic and must not launch another dispatcher.

[Admin stream tests](test_admin_streams.py) use the HTTP handler, real SQLite
triggers and an in-memory client. Compare queue pages with targeted reads and
snapshot chunks, trace changes at the first cursor, and span delta batches.
Exercise all five log sources, heartbeat, disconnect, reconnect and cleanup.
Network writes must happen outside read transactions.
Race a writer between a page count and its rows, and between different
sources in a log poll. Simulate event pruning while a client is behind.
Check that shutdown releases one library's streams while a second stays usable.
[Worker log tests](test_worker_logs.py) compare totals and concatenated pages
for each verbosity threshold, source and mixed level. Include both placeholder
origins, multiple plugins, missing subjects and more levels than a small SQLite
variable limit. Check the page query plan with a large synthetic log.

[Admin queue plans](test_admin_queue.py) exercise a competing SQLite writer
at selection time and after an empty check. Verify pending work survives,
counts match the plan, a failed insert rolls back events as well as jobs, and
dispatch sees the committed result.

[Request pacing](test_pacing_lifetime.py) uses a fake clock and concurrent
workers to check that saving dispatch settings does not reset the current
interval. Exercise live disable, multiple callers and early wakeups;
do not use real outbound traffic to measure spacing.

[Combined acceptance (P10)](test_concurrent_libraries.py) starts both real
schedulers and dispatchers with [a synthetic hosted plugin](plugin_fixture.py).
Exercise simultaneous HTTP writes, settings and artwork with colliding IDs.
Restart one runtime, check its persisted hold, resume and retry it while
the sibling is still working, and reopen both core and plugin state. Use
events, not sleeps; keep the handler transport in memory. Pair with the
isolated controller and browser checks for actual process replacement.

[Target selection (R6)](test_library_target.py) connects the real CLI to
the in-memory HTTP handler, including listener swaps between discovery,
start and polling. [Transport tests](test_cli_workflows.py) distinguish a
refused connection from a timeout or an unverifiable response. For live QA
use a separate loopback listener and synthetic databases with a persistent
YouTube hold in each before queueing work. Verify both libraries, including
the one that must not be started.

[Plugin transport](test_plugin_transport.py) opens real host sessions with
temporary synthetic cookies and offline response streams. Check request
origins, host context, pagination, input and response limits, failure and
stream cleanup for video, browse and My Activity separately. Pair with
[provider entry points](test_plugin_services.py) and
[queued job lifecycle](test_plugin_jobs.py). Verify [account and plugin
continuations](test_activity_collection.py) with replay, overlap, subscription-only
progress, empty terminal pages, page-size overrides and early consumer exit.
Run sign-in, redirect, encoding and transport failures through both page
types. Only credential failures should select a provider's login fallback.
A rejected second launch must
retain the active run ID. Check cancellation, retry, invalid payloads and
the terminal history of an unavailable worker separately.

[Batch checks](test_batch_jobs.py) exercise History stop and completion
boundaries, overlap, progress guards and account-source failures. Test cookie
rotation even at unchanged file size and timestamp. A slow diagnostic must
not block a second dispatcher. Every module in [workers](../yt_library/workers/)
is protected at 100% statements and branches. Mock collaborators at their
lookup site, including both job modules for a mixed queue.

[Cookie validation](test_cookie_files.py) and [My Activity rotation](test_activity_rotation.py)
use only synthetic files. Interleave a real Admin upload with worker staging
and plugin sessions. Check unchanged timestamps, parse-time replacements,
concurrent rotations, deleted files and cleanup after failure.
Use [session checks](test_local_sessions.py) for domain boundaries, expiry,
diagnostics and legacy file compatibility. Keep private cookies out of tests.
Compare sign-out evidence through [History](test_feed_discovery.py) and
[playlist fallback](test_playlist_jobs.py). Verify queue identity through
rejection and retry, and handle an inconclusive check without a cookie hold.

Exercise [all three yt-dlp entry points](test_ytdlp.py) with the same fake
extractor. Check pacing and disposable cookie copies even on cancellation,
host-owned proxy and plugin options, playlist row semantics, and the
probe's bounded diagnostic output. No yt-dlp installation is required for
the fake; retain the [dispatcher checks](test_plugins.py) for queue stops.

Use [session streams](session_fixture.py) and [synthetic activity pages](activity_fixture.py)
to compare [the CLI and the account job](test_activity_collection.py).
Check stored evidence, event ordering and overlap, not just the printed totals.
Preserve worker-only metadata scheduling and CLI-only saved HTML support.
[Malformed inputs and paging guards](test_activity_inputs.py) cover changed
response shapes, stable identities, repeated tokens and no-progress pages.
[Entity storage](test_entity_storage.py) checks independent connections,
caller rollback and fresh imports. Cover [plugin discovery](test_plugin_services.py)
including row limits, a reused input object, competing writers and queue failure.
Vary the order of partial and authoritative observations on separate connections.
Compare the [broadcast rules](test_broadcasts.py)
in Python and SQLite; keep the read-only archive display projection separate.

[Activity storage](test_activity_storage.py) distinguishes preexisting source
occurrences from new canonical watches. Exercise conflicts and batch rollback,
legacy IDs, repeated observations, subscription precedence, ambiguous matches
and transfer of playback progress to one exact watch per ordinal.
Check each source table after a token change: keep the original ID and collection
time, update only supplied observations, and reject an ID that conflicts with
an independently matching instant.
Interleave another writer at the first read: the same database waits, the
sibling library commits and a retry counts the original occurrence once.
Use the small-batch row-factory test to bound source rows crossing into
Python. Wall-clock measurements belong in review notes, not assertions.
Use repeated plays and equal timestamps to verify one-pass date matching.
Run the same midnight boundary through two different library timezones;
compare the progress and remaining unmatched rows as well as the totals.
For Takeout, span multiple pair batches with a collision at the boundary.
Validate unmatched timestamps too, without loading unrelated playback data.
Across [Admin ZIP and CLI folder imports](test_takeout_requests.py), check
the local day on both sides of UTC midnight in History, the heatmap, Search
and plugin snapshots. Reimport and change timezone without moving date-only plays.

[History snapshot tests](test_plugin_history_snapshot.py) use lazy providers and
an actual SQLite interrupt. Bound collection across providers, distinguish host
cancellation from provider failure and database errors, and verify release of
the read connection on interruption. Check [shared projections](test_history_projection.py)
for identity matches, unlabelled events, missing metadata and date-only watches.
Use [mixed-precision events](test_history_precision.py) to compare the newest
watch across History, Search, provider summaries, Liked videos, clip sources,
queue selection and progress transfer. Cover ties at different precisions
and compare single-row pages with the combined result sort.

[Feed discovery](test_feed_discovery.py) exercises raw synthetic page sequences
through the real worker and CLI write paths. Compare stored rows, tombstones,
queue retention and logs on cancellation, malformed or repeated continuations,
sign-out, retry and clean completion. A mocked final list alone cannot prove
that an incomplete response is safe. Include Clip discovery from embedded
and browse pages, duplicate-only continuations, a missing web configuration
and Stop during the final request.

[Clip bounds](test_clip_bounds.py) cover zero and missing starts from discovery,
full and partial responses through storage, planning, Search, detail and plugin
facets. Check the duration badge in the [rendered document](browser/documents.test.js).
[Clip observations](test_clip_observations.py) send identical player data
through video and Clip readers. Check the source independently of the Clip,
including a playable members-only badge, missing player status, a status
with no reason, title-only data and an unknown source ID.

[Channel jobs](test_channel_jobs.py) bind direct and discovered channel
fallback to the selected library, including a custom credential location.
Mock the transport, not the dispatcher. Check the failing subject, video
commit boundary, remaining queue and retry behavior independently.

[Thumbnail tests](test_thumbnails.py) follow the stored path back through
GET and HEAD. Give two libraries the same file names but different bytes,
keep a third copy in the checkout, and verify the selected folder wins
even on a miss. Exercise recovery, cancellation and failed replacement.
Check real dispatch as well: [clip jobs](test_clip_jobs.py) and
[playlist jobs](test_playlist_jobs.py) cover source follow-up, member
completeness, account and proxy holds, partial results and cache binding.
Inject a failure during discovery scheduling, a metadata acknowledgement,
member follow-up and date collection. Check which changes a second connection
can see, not just the final run status. Include mixed batches and retries.

Use [Takeout request tests](test_takeout_requests.py) for corrupt archives,
damaged members, failed reconciliation and retry. A failed import must roll
back the library changes while retaining its terminal Admin run and log.
The [activity storage tests](test_activity_storage.py) also import the
reconciler in a fresh interpreter. Check that it does not initialize runtime
layers and that compatibility, worker and HTTP callers use the same functions.
Race progress and date changes using independent SQLite connections. Trigger a
second timezone request just as the first tries to acquire the writer. Check
the latest saved timezone against both matched occurrences and stored dates.

Run [Takeout playlist tests](test_takeout_playlists.py) through both CLI
commands. Compare unscanned seeds, dates after a scan, stale or unmatched
rows, ambiguous occurrences, tombstones, rollback and connection lifetime.
Check [history and subscription exports](test_takeout_sources.py) with JSON
and HTML inputs. [Public links](test_links.py) must round-trip across source
and query consumers without loading the application for a read-only import.

[Hosted storage (R7)](test_plugin_storage.py) activates a fake plugin with its
own SQLite database. Use identical keys with different values across libraries,
then change the working directory and reload. Check explicit paths, failed and
disabled providers and the root protected by the HTTP handler. Pair these with
[installer tests](test_plugin_installation.py) for read-only previews, first-run
templates, rollback, updates and reinstall. Keep real-plugin smoke checks
separate from core discovery and use only disposable plugin data.

[Archive streams](test_archivarix.py) supply synthetic session and SSE bodies
through the real request, parsing and worker paths. Compare the requested
identity, opener, timeouts, response closure, holds, prior recovery evidence
and remaining jobs. Never substitute an exception for a completed search.

[Source observations (R8)](test_source_observations.py) compare Python and SQL
classification and exercise source priority, missing versus explicit evidence,
both playlist writers, Liked videos, worker retry and API reads. Use identical
IDs in separate libraries and verify notes and account state survive.
[Recovery transaction tests](test_recovery_transaction.py) inject a failure
after an identity write. Check rollback, queue retention and successful retry,
not just the logged error. Gate `yt_library/workers/recovery.py::PlaceholderRecoveryWorker._run`
explicitly when changing this path.

[Search pipeline (R9)](test_search_pipeline.py) compares full HTTP and
keyword-call responses, including omitted versus empty selections. Exercise
grouped matches, changing filters, stable facets, tied sort keys, repeated
positions, exclusive tracks, missing and failing providers and out-of-range
pages. A matching page alone does not verify the full eligible population.
Compare channel-scoped rows, totals and facets with unscoped Search: keep
known unavailable members but never assign an unidentified slot to a channel.
Check the note filter, counts, result label and hydrated text after edits.
Resolve Clip detail by exact key and compare with its hydrated Search row
even when partial ID matches push it beyond the first page.
[Match evidence](test_search_hits.py) checks literal characters, Unicode
expansions, separate fields and provider excerpts against source text. Keep
History counts, calendar offsets, playlist repeats and highlights consistent.
Use [the large-page baseline](../CODE_REVIEW.md#r9-give-search-one-typed-request-and-an-explicit-result-pipeline)
when evaluating SQL changes.

[Maintenance (R11)](test_maintenance.py) uses temporary controller state and
real HTTP parsing. Check all write verbs, retry after the pause, readable
status and events, stop/restart, controller-only recovery and image GET/HEAD.
Pair with [service entry](test_library_target.py) for clean imports and
overrides, and [offline installation](test_plugin_installation.py) for
interruption and rollback. Exercise repeated catalog refreshes (immutable
cached releases, exact serialized byte limit and a concurrent operation).
Check partial and duplicate installed identities through the Admin response,
selection, staging and restart health check. [Controller tests](test_plugin_controller.py)
use [synthetic wheels](package_fixture.py) and a real on-disk operation journal.
Simulate service control, downloads and installation in a temporary checkout.
The separate offline resolver and wheel smoke tests use no-index pip with
either dry-run or a disposable install target and no dependency downloads.
Never change the environment or call the running controller in tests.
Use the [package validation matrix](test_package_validation.py) for the
catalog, inspection and preparation CLIs. Send the same synthetic resolver
report through dry run and staging; rejected reports must leave no ready
directory or download dependencies before the entire plan is accepted.

[Service entry](test_library_target.py) injects binding, activation, schema,
plugin, scheduler and shutdown failures. On Windows also check duplicate
binding on a disposable loopback port and a controller restart after active
requests. Compare queue, holds, run status and the sibling library before
and after. A socket check is not a test of storage isolation.

[Service lifecycle](test_service_lifecycle.py) exercises supervisor launch,
health, drain, shutdown, backoff, log rotation and controller metadata in
temporary roots. Fake the child process, clock, HTTP and Windows service
manager at the boundary. These tests do not install a service or replace an
isolated rehearsal with the PowerShell controller. [Controller tests](test_service_controller.py)
use PowerShell 7 to run selected production functions in temporary directories,
not the script entry point. They exercise the real interpreter boundary,
including paths that need escaping in a read-only SQLite URI. Simulate a
replacement listener, a changed config, shutdown, prior pause, in-progress
drain, proxy block and interrupted queue restoration. The installation helper
must carry the original library ID across the stop, not reread the new target.

[Membership tests](test_playlist_added_dates.py) check explicit occurrences
before video and positional fallback. Include mixed blank/explicit IDs,
repeated IDs in either observation, hidden slots and confirmed re-adds.
Compare complete saved rows, scan errors and worker follow-ups. Bound ID
comparisons for unique videos, stable occurrences and a single repeated
video; unchanged membership must not issue writes.

[Playlist date tests (R12)](test_playlist_date_collection.py) check both lookup
keys, conflicts, replay without writes, rollback and source-specific timers.
Pair with [offline Music responses](test_playlist_date_web.py) and the
[account snapshot](test_youtube_data_api.py). Count comparisons in tests;
use the [matching benchmark](../CODE_REVIEW.md#r12-measure-repeated-membership-lookups-before-indexing)
to compare elapsed time separately from acquisition and membership changes.

## Database upgrades

[Migration transaction tests](test_migration_transactions.py) interrupt fresh
and older installations, compare the original database after failure, and
retry. [Evidence tests](test_migration_evidence.py) exercise historical
playlist ownership and My Activity identities. For a migration change also
run the actual `yt_library/schema.sql` from each prior version in a disposable
database. Check both `integrity_check` and `foreign_key_check` and assert
that representative rows and worker state survived. Never use the live
database as a migration fixture.

## Release tools

[Version tests](test_release.py) and [candidate tests](test_release_candidates.py)
exercise the maintainer commands with temporary files. Keep GitHub, the build
backend, pip downloads and release verification inputs local to the fixture.
The isolated selection probe runs the current host against a synthetic catalog;
it does not prove compatibility with a particular released host. Use the
[release rehearsal](../RELEASING.md) for that comparison before a release.

## Browser documents

Use Node 24 and pnpm with this checkout's Python virtual environment. Install
the locked, test-only dependencies once and run the suite from the repo root:

```powershell
pnpm --dir tests/browser install --frozen-lockfile --ignore-scripts
pnpm --dir tests/browser test
```

[R10](browser/documents.test.js) loads the [offline handler's HTML, scripts
and example responses](browser_fixture.py) in jsdom. Exercise public events
with controlled clocks, fetches and event streams. Include missing and failing
providers, rapid navigation, partial reads, canceled work that completes late,
independent documents, back/forward restoration and interrupted Admin polling.
On a channel, compare inactive count requests with the displayed tab, including
saved playlist visibility, a previously filtered playlist, sparse History
totals and failed plugin counts. Only the page size should change for a count.
Prefer event-driven tests over extracting functions or matching source text.

[Document binding](test_browser_binding.py) pairs real HTTP parsing with
the two synthetic databases. Change the listener target beneath a loaded tab
in isolated QA: verify that edits, reads and streams cannot follow it, then
reload and check the replacement library's own Search, notes and queue.
`OfflineService.request` binds writes to its own library by default. Use
`raw_request` to verify exact client headers, including omitted or duplicated
values, and to check that a query-only binding cannot authorize a write.

[Istanbul](browser/coverage.js) instruments whole served assets and gates the
state module, library client and named integration scopes at 95% each for statements and
branches. Update scopes with the owners. This supplements the dependency-free
`tests/js` suite in unittest; it does not measure every renderer, installed
plugins or browser layout. Test the real UI separately on an isolated service.

## Coverage contract

Install [development requirements](../requirements-dev.txt) in this checkout.
Run [the normal checks](../AGENTS.md#testing-guidelines) and the following
command. It runs the full unittest discovery under branch measurement in a
fresh temporary directory and leaves the latest ignored `coverage.json` at the
root. A nonzero result means stop. The example names the scopes of a search
change; supply **each** affected file, class or function, before and after a
move. Paths are repository-relative with forward slashes.

```powershell
.\.venv\Scripts\python.exe -m tests.check_coverage "yt_library/search_request.py" "yt_library/queries.py::search_omni" "yt_library/queries.py::search_collection"
```

- **Goal:** at least 95% of executable statements **and** branches across
  production Python, aiming for 100% of reachable behavior. No broad
  architectural rewrite before the safety net is ready.
- **Current floor:** 98.0% statements and 95.5% branches independently.
  Raise these as durable gains land. Do not lower them or drop untested files
  for a green result. [The checker](check_coverage.py) inventories root Python,
  the application and Python scripts recursively, including unimported files.
  It rejects missing scopes and protects fully covered units at 100%.
- **Before extracting any unit:** reach 95% on each measure for that unit;
  exercise **every reachable critical transition** (write, rollback, ownership,
  credential invalidation, hold, retry, cancellation and restart as relevant).
  Record any infeasible path and get review for exceptions. Move scope names
  with their implementation. Verify old callers before retiring shims.
- Prefer real behavior assertions through each entry point, not snapshots of
  function text. Use real temporary SQLite, fake time and fake transports.
  Compare returned values, database effects and intentionally absent effects.
  Run the same scenarios against each side of a move. A high execution
  percentage cannot detect a missing assertion, untested SQL predicate or
  undocumented policy.
- Verify Node actually runs; its unittest wrapper can skip if Node is absent.
  Python percentages exclude JS, PowerShell, SQL internals and sibling plugins.
  Calls inside uninstrumented subprocesses do not earn coverage. Report
  these areas separately. Exercise full
  browser assets, rapid input, failures, reload and sibling views before UI
  changes. A fragment-based Node test is not a browser coverage metric.

See the [review register](../CODE_REVIEW.md) for blockers and priorities.
