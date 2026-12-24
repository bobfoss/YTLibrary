# YT Library development state

Start with the [working method](AGENTS.md#how-to-approach-a-change). Use this
handoff to find the relevant paths, then verify them in the current checkout.
[Design](design.md#system-shape) maps the owners and public contracts;
[README](README.md) covers setup and operation; [TODO](TODO.md) owns the backlog.
Do not infer live configuration, enabled plugins or queue state from this file.

For architectural work, start with the [review and proposed sequence](CODE_REVIEW.md)
and [isolated checks](tests/README.md). The two synthetic libraries exercise
existing boundaries; they are not a multi-profile feature. A proposed module
layout is not the current implementation map. The cleanup pass reached the
independent Python statement and branch targets. Keep the [coverage
gate](tests/README.md#coverage-contract) and the [migration regressions](tests/README.md#database-upgrades)
green. The next architecture review precedes any multi-profile work.

## Current model

- Application, schema and plugin API versions are independent. Check
  `yt_library/__init__.py`, `SCHEMA_VERSION` in `yt_library/database.py` and
  `yt_library/plugins.py`. Schema 39 records the last valid cookie check;
  40 adds outcome scope to queued work and plugin runs. Preserve both fresh
  bootstrap and in-place upgrades. See [release history](CHANGELOG.md).
- [Field ownership](design.md#source-authority-and-derived-state) matters more
  than write order. Look in `yt_library/library/` for observation and merge
  rules, `storage/entities.py` for video and channel writes, and the calling workflow for commit
  or rollback. YouTube owns current video availability. Playlist retention
  and Archivarix recovery are independent evidence. A missing reaction or
  inconclusive channel page preserves the prior observation; an explicit
  `INDIFFERENT` or confirmed active channel can clear obsolete state.
- Do not infer playability from a missing negative signal. **Made with AI**
  and **Auto-dubbed** are separate observations. An unavailable broadcast can
  be presented as ended after a completed archive lookup without an invented
  end timestamp or any change to the underlying YouTube verdict.
- [Playlist membership](design.md#playlist-membership-and-dates) survives
  reorders. Match `set_video_id` before relying on video ID. Ambiguous duplicate
  changes preserve the previous list; incomplete scans cannot remove unexposed
  rows. Only new members after a complete baseline get **First seen**.
  Prefer **Date added** for member display and sorting. Header-only checks
  never enumerate members, refresh their dates or schedule child work.
- **Last updated** and playlist date ordering use `last_changed_at`, not the
  scan time. **YT Last updated** is separate, date-only YouTube evidence.
  Automatic API and Music date enrichment have independent cooldowns; manual
  member scans bypass them. OAuth enrichment is opt-in. Broad account
  collection is a separate CLI action.
- [Watch progress](design.md#watch-progress-design) belongs to individual
  History occurrences. Core and plugin playback projections reconcile overlaps
  before counting. Google activity tokens alone are not unique. Match an
  activity identity first, then exact video/time one-to-one. Keep date-only
  rows untimed and retain live ordinals. Undated listens sort after dated
  entries and do not appear on the daily heatmap.

## Browser paths

- [Search](design.md#browser-routes-and-search-context) is the default.
  `/videos`, `/clips`, `/playlists` and `/channels` are scoped routes, not saved
  searches. Broad and scoped views share the recursive facet tree. Playable
  details hide sidebar filters but retain navigation and prior list state.
- `search_request.py` owns search inputs; `queries.search_omni` and
  `queries.search_collection` share video predicates and hydrate visible pages.
  The sidebar keeps the full query. The host separates `-word` and `-"a phrase"`
  exclusions and keeps positive quotes in detail links. `search_hits.py`
  owns word prefixes, quoted whole phrases and ID matching. Music requires
  `search_prefixes_v1`. Update core before installing this plugin version.
  Omni-search and nonblank channel searches group related matches before
  sorting and paging. Blank channel browsing and playlist detail keep their
  scoped video population. Missing optional matches can leave visible native
  results with a warning; an unevaluable explicit restriction must not silently
  broaden the result. Do not cache partial responses or treat unknown counts
  as zero.
- [Shared cards](design.md#shared-presentation) show one playable with its
  matching excerpts. Videos and tracks can share a YouTube ID; a clip is
  distinct from its source. Mixed cards show watches and listens separately.
  Sparklines plot watches and listens with distinct symbols. Detailed Search
  and playable details share the all-time timeline and calendar scale. Clip
  details show source activity. Undated observations have no mark.
  Global and channel History use the same occurrence workflow, with repeat
  watches, heatmap, date jumps and independent layout preferences.
- Notes and tags belong to the entity. Note text uses FTS5; reusable tags use
  normalized names and entity links. Deleting a playlist drops its own
  annotations but keeps videos with a note or tag. Keep the editor plain,
  protect unsaved changes, and link timestamps only when rendering playable
  notes on cards.
- Initial headings and browser titles use native section or plugin labels.
  The shared pager adds page numbers to the title, not the heading. Keep the
  prior page visible while loading and reject old responses, including after
  browser sleep and wake.
- `templates/library-client.js` binds API calls, Admin streams, plugin assets
  and cached artwork to the library that served the document. A mismatch
  requires a deliberate reload, not a retry against a new library.
- `templates/browser-state.js` owns document reads, prefetch, render generations,
  tab Search retention and reusable request slots. Admin keeps separate status,
  log and stream lifetimes. Run the [full-document tests](tests/README.md#browser-documents)
  for these changes; the dependency-free Node suite alone is not that check.

## Optional integrations

Use the [extension guide](design.md#choosing-a-plugin-extension) and
[verification checklist](design.md#development-and-verification-checklist).
These are examples of domain choices in separate packages, not branches for
core to implement. Availability depends on the installed package and settings.

- **Before rollout:** [pin any old implicit plugin paths](README.md#pin-existing-plugin-data-before-upgrading).
  Manual and managed setups now share the library's `plugin-data/<id>/config.json`
  default. Existing overrides win; YTL does not search for or migrate old data.
- The [catalog](plugins/catalog.json) covers Comments, Live Chat, PocketTube,
  Subtitles, YTLLM, Music and Insights. Windows Advanced Admin protects editable installs and
  retains data on code removal. Package rollback does not undo database
  migrations. See [package management](design.md#plugin-distribution-and-management).
- Comments follows the signed-in user's participation, not all comments.
  Discovery queues unchecked participation; targeted refresh is distinct.
  **Search in → Comments** starts unchecked. Its collection at `/comments`
  remains independent of global Search.
- Live Chat (`/live_chat`) can include all authors. **Own** and **Others**
  can overlap on the same video. Missing account identity makes dependent
  counts unknown. PocketTube projects known playlist and channel IDs; group
  membership does not create canonical entities.
- Music (`music`) provides `/music` and `/music/<video-id>`. It prefers exact
  My Activity listens and uses a separate feed fallback when Google
  authentication is unavailable. Saved exact events survive cookie expiry.
  The collection groups tracks; [History](design.md#optional-history-occurrences)
  keeps individual listens without rewriting native watches. Track details
  reuse shared playback and card behavior.
- Insights uses `/insights` with the stable internal ID `data_mining`. It
  consumes the shared History snapshot, computes estimates in its own cache
  and preserves the last complete analysis on failure. See the
  [metric rules](YTI_PLAN.md#metric-rules). The plugin ID remains `data_mining`.
- [Release automation](RELEASING.md) lives in YTL. Plugin callers pin the
  shared workflow and its Python tools to the same commit. Rehearse locally,
  review GitHub drafts separately, and verify published assets before changing
  the catalog. A plugin's public source alone does not permit installation.

## Runtime checkpoints

- Follow [service and verification instructions](AGENTS.md#working-agreement).
  Use the project virtual environment and `scripts\service.ps1`, including
  under the optional Windows service host. Recheck the listener, queue intent,
  backlog and holds rather than assuming a restart should start all work.
- [Library paths and CLI dispatch](design.md#library-paths-and-cli-dispatch)
  bind the scheduler and queue to the selected library. A reachable service
  with an unknown or different identity is not an offline service.
- [Package maintenance](design.md#plugin-distribution-and-management) belongs
  to the checkout. CLI service entry checks the effective launch before plugin
  imports. The pause covers HTTP edits, scheduling and queue starts, not reads,
  queue stop, restart or authorized recovery. Custom launches cannot manage
  the standard installation.
- The [library runtime](design.md#worker-model) owns its scheduler and
  [dispatcher](yt_library/workers/dispatcher.py), diagnostics and lazy
  [YouTube account lookup](yt_library/youtube_identity.py). A successful
  lookup identifies a cookie's channel; it does not select a library.
  Stop requests cancellation; wait for draining to finish before
  clearing or rebuilding a queue. Request pacing remains process-wide.
- [Initialize, Update and Rebuild](design.md#worker-model) share one planner.
  Update promotes its batch ahead of older backlog. It does not poll Liked
  videos or rescan ordinary playlists just because time passed. New history
  occurrences can refresh metadata and reactions. Manual and scheduled
  Update both plan recent broadcast retries with automatic plugin cooldowns.
  Live Chat and Subtitles require `broadcast_retry_window_v1` and share the
  host's 72-hour window from broadcast end. Upgrade core first.
  Rebuild replaces only regenerable plan rows. Hooks can fire from more
  than one path, so planning must be idempotent.
- HTTP 429 stops a run with interrupted work retained. YouTube cookie rejection,
  expiry or a bot challenge holds the queue until **Start queue**. Archivarix
  daily quota has a separate retry policy. File validity, last authentication
  verdict, last valid check and service blocks are distinct. Admin's OAuth
  readiness check is local, not a live grant verification.
