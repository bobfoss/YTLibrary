# Project TODO

This is the backlog for unfinished work and deferred decisions. See
[development state](DEVELOPMENT_STATE.md) for what exists and the
[design guide](design.md#design-principles) for rules that already apply.

## Library isolation follow-up

On the isolated refactor branch, follow the [post-refactor review](CODE_REVIEW.md#post-refactor-review).
The cleanup pass met the [coverage goals](tests/README.md#coverage-contract).
The initial multi-profile architecture review is complete. Keep profile
implementation separate from the remaining cleanup.

- Keep one process pacing budget (P7). Resolve conflicting settings before
  allowing different profiles to change it.
  Run the [storage check](tests/README.md#offline-libraries)
  before exercising multiple libraries together.
- Reduce large workflow owners behind stronger behavioral tests and coverage
  gates (P9). Keep reader, transaction and dispatch responsibilities distinct.
- Keep the [two-runtime acceptance test](tests/test_concurrent_libraries.py) passing.

### Multi-profile support (deferred)

YTL still serves one library per service. Revisit the open decisions below
before starting implementation.

**Agreed direction**

- One person runs a server and controls all its YouTube identities. Use the
  supplied YouTube cookies for each identity. Skip Google sign-in and separate
  YTL logins. Keep optional YouTube Data API authorization independent.
- During profile creation, show the identity YouTube reports and ask the
  owner to confirm it. Use YouTube's channel name as the profile display name,
  with no local rename field. Track the channel ID independently of the name.
- Keep metadata and artwork separate for each profile. Expect little overlap
  in watched videos, so there is no need for a shared cache or deduplication.

**Proposed architecture to revisit**

- One listener and a registry of stable profile IDs, each pointing to a
  [library runtime](yt_library/server.py) with its own SQLite database,
  configuration, credentials, queue, scheduler and plugin data. Install plugin
  packages once and manage enablement per profile.
- Keep the existing library in place as the default and preserve old links.
  Consider profile-specific URLs and independent browser tabs. Bind requests,
  jobs and CLI operations to their original profile.
- Reuse the [YouTube identity check](yt_library/youtube_identity.py) to verify
  replacement cookies before saving. Decide how to handle mismatches and
  unverifiable sessions, including My Activity and optional API grants.
  Keep local browsing available when credentials expire.
- Decide how simultaneous schedules share pacing fairly, which failures stop
  multiple queues, and how restarts restore each queue's intent. Resolve
  whether proxy settings, Archivarix credentials and annotations are shared.

## Ranked Remaining Cleanup

### 1. Foreign Playlist Continuation Extraction

Foreign playlists can expose fewer rows than their reported count. Continue preserving the best nonzero scan and logging reported versus exposed counts. Investigate continuation behavior only with a concrete fixture and never synthesize unavailable rows from a count gap.

### 2. Saved Searches

Evaluate user-defined saved searches on the existing [scoped Search
model](design.md#browser-routes-and-search-context). Preserve explicit entity
kinds, source constraints, filters, default sort, layout and scope. History
already has its own layout selector; keep its occurrence model and heatmap
separate from saved Search results.

## Planned Features

- **YTI follow-up:** Initial Insights, activity grids, estimated time and
  coverage, channel shares, delay/completion/repeat metrics, and channel-card
  summaries are implemented in the optional YT Insights plugin. Evaluate
  them before collecting upload inventories for release coverage. Richer
  playback evidence, AI/OpenAI integration, and discovery remain deferred;
  [YTI_PLAN.md](YTI_PLAN.md) records the calculation rules and scope.

- Make watches in a video's sparkline clickable to jump to the corresponding
  watch occurrence or date in the History timeline.
- Add an Advanced Search mode that builds on the existing server-owned search
  model while keeping simple search as the default. Support composable entity,
  field, date-range, exact-phrase, exclusion, and facet criteria through the UI
  without requiring users to edit URL parameters directly; keep the resulting
  state shareable in the URL and compatible with future saved searches.
- **YTLLM:** Add a general natural-language interface for asking questions
  against YT Library data. Keep database access bounded and read-only through
  the plugin host rather than opening or writing the core database directly,
  and make answers traceable to the underlying library records or query
  criteria.
- Persist scheduled Update last-run and failure status across service restarts;
  hourly and daily scheduling and next-run status are available now.
- Make parent-child relationships in hierarchical filters more visually obvious, including enabled, disabled, selected, and partially selected states.
- Extend [plugin maintenance](design.md#plugin-distribution-and-management)
  with bounded cleanup of old local operation artifacts, cross-platform support
  and plugin-owned database backup and rollback policies. Package rollback
  alone cannot undo database migrations.
- Keep [CHANGELOG.md](CHANGELOG.md) current for each release, covering
  user-facing changes, fixes, schema impact and operational notes.
- Package YT Library as a supported Docker image and add a documented Docker
  Compose and CI workflow covering first-run initialization, schema upgrades,
  persistent config/database/cookie/thumbnail mounts, health checks, and
  versioned image publishing alongside GitHub releases.
- Add an optional Download plugin for preserving downloaded videos and clips
  through the versioned plugin host, with independent video and clip tracking
  and no automatic media eviction.

## Deferred Decisions

- Detect views that the user removed from YouTube watch history, but defer the
  implementation until a review-first workflow is designed and validated. The
  current full-history reconciliation can already remove missing YouTube-only
  events and detach YouTube ordering from Takeout/My Activity-backed events;
  replace that implicit destructive behavior with an explicit audit trail.
  Begin with non-destructive, video-scoped candidates recording the affected
  occurrence count, first/last observation, confirming run IDs, and current
  video playability. Only create candidates after a successful complete scan or
  a fully validated overlap range; partial, interrupted, unauthenticated, or
  structurally suspicious feeds must never produce deletion evidence.
  Playable videos whose every previously observed occurrence disappears are the
  strongest signal of a user deletion. Unavailable/private/access-gated videos,
  partially missing occurrences, and unusually large disappearance sets remain
  review-only. Require repeated successful confirmation before any automatic
  action. Approved candidates should soft-delete all prior occurrences for that
  video from normal History, counts, and heatmaps while retaining reversible
  evidence and preventing old Takeout/My Activity imports from resurrecting
  them; a genuinely new watch should remain visible. Surface candidate review
  and Keep/Remove actions in Advanced Admin, then consider a default-off
  `Automatically remove confirmed deleted views` option only after real-world
  candidate results establish that the signal is reliable.
- The PocketTube plugin projects only playlist and channel IDs already present in YT Library. Consider a generic discovery/import workflow for unmatched plugin references only if the proven read-only integration leaves a real need; do not fabricate canonical rows from group membership alone.
- Previous-database queue backfill remains a one-off recovery operation. Promote it to a supported command only if the workflow repeats and can define source-version and conflict rules.
- `watch_resume_seconds` remains less trustworthy than the observed progress percentage. Do not expand resume-time behavior until additional examples explain the mismatch.
- Watch-progress history needs an evidence survey before expanding the model.
  `history_events` owns progress observed on individual live-history occurrences;
  canonical cards derive their displayed progress from the maximum occurrence.
  Manual metadata scans do not assign completion. There is no watched-interval
  chronology that can reliably distinguish resumed sessions from full rewatches.
  Follow [Insights metric rules](YTI_PLAN.md#metric-rules) for initial estimates and explicit evidence coverage;
  evaluate richer observation history only with supporting fixtures.
- Playlist Newest sorting now uses the same observed `playlists.last_changed_at`
  value displayed as **Last updated**, independent of polling cadence. Exact
  per-item chronology remains incomplete: membership reconciliation now preserves
  rows and dates, tracks First seen only for new members after a complete baseline,
  and enriches missing added dates from opt-in API, Music web, and Takeout evidence.
  Date added is preferred over First seen for member-card display and date sorting.
  A reference web/API comparison found Music's undocumented
  `playlistItemData.voteSortValue` matches exact item-added timestamps in the
  tested non-voting playlists. Expand voting-enabled fixtures before supporting
  that signal there; explicit voting-enabled responses are currently rejected.
  Continue investigating duplicate occurrences without stable IDs; ambiguous
  membership changes preserve the prior snapshot rather than discarding dates.
  Music omissions do not change normal membership. YouTube's separate displayed
  update date is now captured in `playlists.youtube_updated_date` and is
  temporarily shown as **YT Last updated**. Survey its coverage and conflicts
  across the library before deciding whether it should replace the observed
  value for display and sorting, then remove or promote the temporary label.
- Audit check-versus-change semantics app-wide. A scan, poll, fetch, or row write
  must update its explicit checked/observed bookkeeping without automatically
  becoming a user-visible **updated** event. Inventory generic `updated_at`
  fields and labels across videos, playlists, channels, history, plugins, and
  admin status surfaces; retain distinct change timestamps only where a durable
  before/after comparison or source timestamp supports them.

## Suggested Order

1. Investigate foreign playlist continuation extraction when a reproducible fixture is available.
2. Define saved-search criteria alongside Advanced Search.
3. Persist scheduled Update last-run and failure status across service restarts.
4. Improve the visual hierarchy and partial-selection states of nested filters.

## Resolved decisions

### Legacy Archivarix Availability Verification

- Archivarix evidence no longer changes canonical YouTube availability as of
  commit `07c3ee7`. The live-data audit confirmed that 194 public/playable
  videos with `DELETED_*` or `NOT_FOUND` recovery evidence are correctly
  modeled and require no repair.
- Six possible legacy-overwrite candidates were rescanned directly on
  2026-08-10, but YouTube returned inconclusive `no_metadata` results. These
  candidates are resolved by product decision: future authoritative scans may
  update their canonical state naturally, but no targeted retry, repair,
  inference, or speculative backfill remains planned. Their independent
  `video_recovery` evidence is preserved.
