# YT Library Development State

Last consolidated: 2026-08-26. This handoff summarizes the current checkout.
Recheck the live service, queue, schema, and test count before relying on
snapshot values.

Application version: **1.1.0**, defined in `yt_library/__init__.py` and exposed
by `--version`, the browser/Admin headers, and `service.version` in status APIs.
`CHANGELOG.md` records releases since the 1.0 baseline. Starting with 1.0, preserve
existing browser URLs or provide redirects when changing them; obsolete pre-1.0
routes are not restored retroactively. App, schema, and plugin API versions are
independent.

## How To Use This Document

This is the fast reorientation guide for a new development chat. It preserves
durable engineering knowledge without making an old chat transcript part of
the product source.

- `AGENTS.md` is authoritative for the working agreement and verification
  requirements.
- `TODO.md` is authoritative for unfinished work and deferred decisions.
- `design.md` is authoritative for the current architecture and plugin
  contract.
- `README.md` is authoritative for setup and user-facing operation.
- This file summarizes the decisions and current implementation that connect
  those sources. Update it when a later change materially alters the handoff.

Do not add personal-library query results, cookie contents, local database
facts, transient PIDs, or other runtime-only data here.

## Product And Data Model

- YT Library is a local-first personal-library manager, not primarily a
  downloader or media server. Metadata, account organization, history,
  reconciliation, evidence, and search remain the product center.
- SQLite stores one best-known current state rather than a metadata revision
  archive. Failed or unavailable responses must not erase the last useful
  identity.
- `videos` owns canonical video metadata. `playlist_items` owns membership and
  unavailable-slot evidence. `history_events` owns repeated watch occurrences.
  Equal video IDs do not collapse history occurrences.
- Exact instants are UTC with `Z`. Date-only history observations remain
  date-only and retain ordinal order; the UI must not fabricate a midnight
  timestamp.
- Membership scans reconcile surviving rows in place, including reorders.
  Stable YouTube occurrence IDs resolve duplicates; ambiguous duplicate changes
  preserve the prior list and report an error. Incomplete scans do not delete
  unexposed members. Takeout imports use the same persistence rules.
- `first_seen_at` is assigned only to new memberships after a complete baseline,
  never to existing undated members, first-scan baselines, or header-only checks.
  `added_at_source` records `youtube_api`, `music_web`, `takeout`, or `unknown`.
  Existing dates survive missing or conflicting enrichment evidence.
- API item IDs also supply `set_video_id` through guarded base64url decoding,
  verified against all 22 Summer sets and 2,121 WL2 web occurrences. Evidence
  stays temporary until an unambiguous database membership match; unknown
  formats and identity/date conflicts are not adopted. Existing reliable dates
  and provenance survive ID-only enrichment. This adds no API polling trigger.
- Playlist cards display **Date added**, else **First seen**, else no line.
  Playlist-member chronological sorting uses the same chosen value, unknowns
  last; other video views never borrow an arbitrary membership date.
- Successful member scans fill missing dates using opt-in API access, then
  occurrence-matched Music web evidence. Requests are paced outside transactions;
  automatic attempts have independent one-day API/Music cooldowns, reset by new
  memberships. Manual member scans bypass them; skipped sources log their retry
  time. Schema 38 adds the source timers without guessing from old shared checks;
  the retained `date_checked_at` is bookkeeping only. Cancellation resets only
  the interrupted source. Header-only scans never collect member dates.
  `youtube_data_api_enabled` defaults off and is exposed in Advanced Admin.
  Update no longer runs the broad API account snapshot merely because a token
  exists; that operation remains available through the explicit CLI command.
- YouTube direct pages and authenticated account surfaces are authoritative for
  current YouTube state. Takeout is strong historical evidence. Archivarix is
  independent recovery evidence and must not redefine canonical YouTube
  availability.
- Unavailable livestreams with a completed Archivarix lookup display as
  **Streamed live**. The shared read model preserves any observed dates and
  leaves a missing broadcast end time empty.
- Metadata fetches use direct IDs or URLs. YouTube search is not a metadata
  fallback.
- Nullable feature fields are intentional three-way observations. Unknown,
  observed absence, and observed presence are distinct states.
- Playlist rows may support an inferred public availability, but playability
  changes require an explicit positive or negative signal. Missing negative
  evidence is not proof of `is_playable = 1`.
- `playlists.last_changed_at` is the latest defensible playlist-change evidence,
  not the latest scan or row write. Exact playlist creation and item-added
  timestamps can advance it; after an authoritative baseline, a detected
  membership, order, collaborator, or meaningful metadata difference advances
  it at observation time. Failed, first-baseline, and no-op scans do not.
- Authenticated playlist discovery never advances `last_changed_at`. Missing
  discovery counts remain unknown and cannot overwrite authoritative scan
  counts; a differing reported count queues a confirming membership scan.
- `playlists.youtube_updated_date` separately stores YouTube's displayed
  date-only playlist update evidence. Exact and relative authenticated web
  labels are normalized to `YYYY-MM-DD` in the configured display timezone;
  the raw label is transient and no timestamp is invented. A relative label may
  correct the stored date backward by one day after its post-midnight wording
  advances from `today` to `yesterday` (or another relative-day increment),
  while larger source disagreements retain the later date. The field does not
  advance `last_changed_at` or drive sorting; it is temporarily displayed as a
  separate **YT Last updated** value on shared playlist cards and detail pages
  while its coverage is surveyed.
- Explicit playlist metadata-only queue jobs stop after authenticated header
  metadata. They do not enumerate or rewrite member videos, update the
  membership scan record, enqueue video metadata or placeholder recovery, or
  advance `last_changed_at`; only `metadata_checked_at` and generic persistence
  bookkeeping record the check.
- Supported databases upgrade through ordered migrations. The fresh schema and
  every supported upgrade path must describe the same current model. The
  schema version is 39, which retains the most recent successful cookie check
  for each service.

## Browser And Search Model

- Native route labels come from `BROWSER_SECTIONS` in `server.py`. Plugins
  supply their existing collection or page label. The HTML shell and
  `beginViewTitle` identify the view immediately. Only the shared pager adds
  page numbers from page two onward, with the History date taking precedence.

- Search payloads provide structured match evidence for visible cards and
  History occurrences. Core paints all matches using one theme style.
  Providers can supply plain-text match segments or delimited FTS text, and
  existing marked snippets remain supported. Cards display a labeled excerpt
  when the matching text is outside the visible fields for that layout.

- Search is the default library surface. `/search` is broad omni-search;
  `/videos`, `/clips`, `/playlists`, and `/channels` provide canonical scoped
  contexts.
- Detailed Search cards use full-width watch timelines on a shared calendar
  scale from the first library history year through today. Nearby dated plays
  stack, with explicit counts for dense stacks. Video and Music summaries use
  their own occurrence dates, and undated observations have no timeline marks.
- Omni-search facet trees live beneath their category navigation links, in the
  same sections used by scoped views. Broad search retains result-kind parent
  checkboxes; scoped views omit them. Plugin-only filters join their declared
  collection section (Meta by default). Channels is the first Search in
  option and covers creator names, channel names and aliases. Titles matches
  item titles, and IDs is a separate field below Descriptions. The Channels
  list omits Titles. Searching inside a channel offers video titles and omits
  Channels because the channel is already fixed. Video, clip, and plugin item
  details (including tracks) hide all sidebar filters and keep navigation links.
- History is a separate occurrence view with repeated watches, its activity
  heatmap, and chronological paging. It is not another canonical-video search
  preset. Optional `history_occurrences_v1` providers join this read model before
  search, pagination and heatmap aggregation. Music overlaps are matched one-to-one
  by Google activity ID or exact video/time; stored core rows are unchanged.
  Mixed History preserves native live ordinals within each day and interleaves
  timed listens using sorting anchors, without assigning times to date-only rows.
  Saved exact Music listens remain in History after cookie expiry. Feed-only
  observations without exact dates sort last and stay outside the daily heatmap.
- Video details use the optional `video_listen_occurrences_v1` hook for one
  video ID. Core separates matched listens from native watches and uses the
  same newest-first activity rows as mixed Search cards.
- Nonblank channel searches and omni-search group native and supported plugin
  matches before sorting and pagination. Videos and tracks share a YouTube ID
  when they represent the same playable, and mixed activity shows separate
  watch and listen lines. Clips keep distinct result identities. The shared
  card renderer places excerpts after the description and opens the matching
  video detail panel in context.
  Compact, grid and detailed cards show one, three and all hits per type.
  Omni-search also keeps independent entities and dedicated plugin views.
  Playlist detail search and blank channel browsing retain the scoped video model.
  An empty channel query still represents that channel's video universe,
  including its title, filters, and complete scoped counts.
- SQLite owns filtering, stable facet counts, sorting, totals, and pagination.
  The browser hydrates only the requested page and must preserve existing
  controls and results while a replacement response loads.
- Search and detail request generations reject stale work. A filter refresh
  keeps the current tree rendered so parent/child selection does not flicker or
  temporarily disappear.
- Global and channel History share one workflow for cards, activity data,
  paging, date changes, scroll synchronization, and rollback after failed or
  superseded transitions.
- Card DOM is shared. Page-specific adapters and CSS may change layout, but
  should not fork core identity, metadata, annotation, or decorator behavior.
- Playlist cards alone show **Last updated**, sourced from
  `playlists.last_changed_at`; video, Clip, channel, and occurrence cards do not
  reinterpret their persistence `updated_at` values as user-facing changes.
- Playlist **Newest** and **Oldest** search ordering uses that same
  `last_changed_at` value. It does not substitute newest-member upload time,
  scan time, or persistence bookkeeping; unknown dates sort last in **Newest**.
- Native decorators precede the ordered plugin contribution slot. Unless a
  distinct meaning requires otherwise, new decorators reuse the established
  typography, sizing, spacing, and muted metadata color.
- Shared video cards and details show **Auto-dubbed** from explicit YouTube
  watch-page disclosures, primary badges, or player `audioTrack.isAutoDubbed`
  evidence. This is independent of **Made with AI**, and inconclusive scans
  preserve the previous observation. Existing videos remain unknown until
  refreshed; no language-based inference or bulk backfill is applied.

## Notes And Tags

- User-authored notes and tags are core personal-library data. External or
  machine-generated labels remain plugin-owned unless the user explicitly
  converts them into a personal tag.
- Notes and tags attach to canonical videos, clips, playlists, and channels.
  Video annotations attach by video ID, never to individual history
  occurrences.
- Each entity has one note. Tags are normalized reusable rows linked through
  explicit per-entity mapping tables. Notes use a rebuildable FTS5 projection;
  tags remain relational.
- Notes and tags participate in search. Note presence has With notes and
  Without notes filters; tags do not create an unbounded facet tree.
- Cards share annotation hydration. Compact cards retain the concise annotation
  treatment, while grid and detailed cards show tags as well.
- Unsaved note edits survive failed saves and trigger discard protection for
  internal navigation, Back/Forward, reload, tab close, and window close.

## Optional Plugin Boundary

- YT Music is a sixth local development plugin in the sibling `YT Music`
  repository (`yt-music`, entry point `music`). It adds Music → Music at `/music`,
  prefers exact My Activity records explicitly linked to `music.youtube.com`,
  and uses the authenticated YTM feed when Google authentication is unavailable.
  Exact listens and the coarse feed remain separate in its own database; neither
  creates or removes core watch occurrences. It uses generic browse transport,
  exact activity projections and collection sections/headers. Manual history
  refresh is under Admin > Advanced > Plugins > YT Music; the Music page is
  read-only. Its package is not yet published in the release catalog.
  Collection item details at `/music/<video-id>` reuse the video detail card and
  retain the listen sparkline. Track cards show separate watches and listens
  newest first. Collections use `library_watch_summaries_v1` to reconcile
  watches once per page. Music cards link there from Search, History,
  and the collection. The detail title and external icon open YouTube Music.
- My Activity record identity combines Google's opaque token and timestamp;
  the same token can identify different YouTube/Music occurrences. Exact watch
  event identity remains video ID plus timestamp, with no schema migration.

- Five plugins have public repositories under `bobfoss` on
  GitHub, listed in `plugins/catalog.json`; all five and YTL are licensed
  GPL-3.0-or-later. All five have approved, hash-verified wheel/sdist releases.
  `scripts/build_plugin_release.py`, `smoke_plugin_wheel.py`, and
  `plugin_packages.py` provide clean-commit wheel/sdist candidates, fresh-config
  wheel startup checks, catalog/artifact validation, protected editable inventory,
  and non-mutating dependency preflight. Wheels carry plugin-owned
  `ytl-plugin.json` API/feature/config-template declarations. Existing packages
  are pinned during resolution; development installs cannot be replaced.
  The preparation CLI remains non-mutating. Windows Advanced Admin now supports
  install/update/enable/disable/code-only removal. `plugin_installation.py`
  stages dependencies, persists operations, and uses `service.ps1 plugin` under
  the existing controller mutex. The CLI shim applies verified offline packages
  before server/plugin imports; the SCM supervisor stays running unchanged.
  Queue intent is captured after downloads, immediately before pausing workers.
  New installs are disabled, using external `plugin-data/<id>/` config; existing
  paths and all plugin data survive removal. Editable code stays protected.
  Interrupted apply is never replayed automatically. Package replacement can
  roll back before activation, but startup errors do not roll back databases.
  CI publication automation and artifact retention remain in `TODO.md`.
- Plugins are optional, separately packaged repositories with their own data,
  schema, migrations, configuration, caches, source artifacts, and tests.
- Core must not import a plugin package, depend on its database, add its domain
  vocabulary, or preserve plugin behavior when it is disabled or uninstalled.
- Integration uses stable YouTube IDs and bounded, read-only host projections.
  Plugins never open or attach the YT Library database.
- YT Library owns activation, compatibility checks, common queue rows, run and
  log persistence, lifecycle dispatch, generic Admin placement, request
  policy, and failure containment.
- A host extension must be domain-neutral and reusable by an unrelated plugin.
  Plugin-specific policy, labels, facets, matching rules, views, and actions
  remain in the plugin.
- The Python plugin API and browser API are both version 2 at this snapshot.
  Advanced Admin supports plugin-owned single-select settings, and plugin
  worker runs can scope retry history independently of displayed subject IDs.
  Breaking changes bump the owning version; additive host services are
  feature-negotiated.
- Plugins are discovered through `yt_library.plugins` entry points but load
  only when explicitly enabled. Missing, disabled, incompatible, or failing
  plugins must not prevent core startup or rendering.
- YT Comments uses additive host services for authenticated My Activity reads,
  highlighted YouTube watch sessions and `next` continuations, same-plugin
  follow-up planning, and explicit video discovery. Discovery queues metadata
  only for newly added IDs and never creates watch occurrences. The plugin owns
  account participation, thread storage, its schema, search, and presentation.
  Comment-history discovery queues only unchecked newly indexed participation,
  including new comments in known threads and pending work from interrupted
  discovery. It does not refresh every stale thread on Update. Existing threads
  refresh alongside targeted video metadata scans after the configured minimum
  age, or through explicit Refresh comments.
  Comments is a Videos facet with comments/no comments children and persisted
  choices; the additive `video_facet_result_cards_v1` feature lets it retain
  separate thread result cards when the comments child is enabled.
  Search in → Comments starts unchecked on fresh searches; an explicit field
  selection is restored from the URL. Meta → Comments remains independent.
  The generic `unified_search_cards_v1` contract integrates query-matching plugin
  cards into native sorting and pagination. Providers return lightweight video-bound
  descriptors, then hydrate only the selected page. Video facets apply before
  pagination; dynamic Most liked is offered only when matching plugin cards exist.
- The additive `browser_collections_v1` contract lets a plugin declare
  `browser_collection = {"label": "..."}` and a browser `collection.fetch`
  provider. Its `/<plugin-id>` shell route and Meta sidebar link appear only
  while enabled. Meta sits between Videos and Playlists. Collection pages reuse
  search cards, pagination, query URLs, and the main sort control, with a saved
  `meta` sort context; they bypass native/search-field filters and hide those
  controls. YT Comments uses `/comments` to browse participating threads even
  with a blank query. Blank global search still omits comment cards. All
  collection data access remains in the plugin; no schema migration is needed.
- YT Live Chat uses the same global-card and collection contracts for
  Meta → Live chats (`/live_chat`). One card groups each video's current capture
  with matching message excerpts. Blank collection queries browse captures;
  global cards require a nonblank prefix match. Presence facets and Search in
  remain plugin-owned, and all chat authors are eligible. Broadcast end/start
  drive Newest/Oldest, with capture completion as the missing-date fallback.
  YTLC is independent of YT Comments and shares core's existing Meta section.
- `plugin_search_filters_v1` carries plugin-declared boolean options through
  global matching, hydration, and collection requests, with namespaced URLs and
  saved preferences. YTLC uses it for own/others messages, defaulting to both.
  Video-provider options use the shared collapsible filter tree under the facet's
  positive presence checkbox; collection pages use shared filter rows in their
  provider sidebar group. Presence toggles cascade to child choices in the
  active search. Direct option edits update preferences; blank Search URLs still
  omit the options.
  With only the positive Live chats presence branch selected, author options
  restrict video eligibility even when the query matches native metadata or is
  blank. Own and Others membership counts overlap and use the current captures.
  Optional counts load separately from local results;
  unavailable account identity leaves the counts unknown, not zero.
  A video-provider presence facet can exclude both branches in an explicit
  search URL, but cannot save that combination as the default for Videos.
  `youtube_account_identity_v1` exposes the active cookie account's channel ID
  through a lazy, host-owned account-page lookup (15-minute memory cache,
  invalidated by cookie content/path or proxy changes, including changes during
  verification). It neither adds OAuth nor exposes cookies or stale identity.
  `partial_video_search_v1` lets plugins report unavailable matching separately
  from known local presence. Global search omits affected contributions with
  explicit incomplete results/counts; unresolvable include/exclude constraints
  still fail closed. YTLC owns Own/Others policy. Partial responses are not
  cached in the browser, and Refresh preserves query/filter choices. No schema change.
  Playlist and channel video searches use the same partial-result handling:
  unavailable optional matching leaves native scoped matches visible with a
  warning and incomplete counts. Failed explicit presence restrictions still
  fail closed; partial facet counts are not cached.
- Plugin search can enrich canonical videos and clips, project bounded virtual
  videos, decorate native entity cards, add scoped channel-video tabs, and
  plan work through the host contract. It must not couple core queries or
  templates to the plugin domain.

- Music collection filters use live, bounded canonical video lookup projections
  for availability category, reactions and playlist membership. The host supports
  grouped plugin collection options with stable provider-owned counts.
  Collection options mount below the active collection link in its declared
  sidebar section, including Music, rather than above the navigation;
  Music also registers as a home Search result provider, exposing those filters
  under Music with independent result inclusion and stable provider facet counts.
  Grouped plugin options reuse the core collapsible facet renderer, child controls,
  group selection state and persisted expansion keys on both pages.
  Music keeps its history storage separate and requires no core schema changes.
  Search labels canonical cards from their exclusive history provider, using
  the same one-to-one activity-ID/exact-time matching as History. YTM-only
  listens show Music. In omni-search any listen makes a mixed card Music,
  including when only video fields match and YT Music supplies `is_listen`
  via History. These labels preserve the canonical identity and facet counts.
  Music is checked by default on Search; its off state survives URL reloads.
  Music occurrences join the shared server sort before pagination. Newest uses
  exact listen times and places undated backup entries after dated results.
  For videos with mixed history, Search excludes matched listens from the Video
  card's watch summary using the same occurrence matching as History. Newest
  and Oldest use the later of the last watch and any grouped last listen.
  Search and the Music page group listens by video ID before sorting and
  pagination, using the latest listen and total saved plays. Exclusive Music
  results in Search can use the canonical card for metadata. History keeps
  individual listens.
  Disabled result providers exclude their exclusively classified canonical videos
  before Search counts and pagination, using shared history matching. Scoped
  Videos searches use that same exclusion and retain their native video filters.
  Search and History share canonical-first provider title/channel/duration
  fallbacks, artwork selection and playback terminology. The shared video-card
  builder owns cached/HTTPS thumbnail rendering and empty placeholders; Music
  uses its feature-negotiated artwork option instead of constructing image DOM.

## Service, Configuration, And Queue

- Run the service from the project `.venv`; do not infer the active Python from
  `PATH` or a standalone `yt-dlp.exe`.
- Use `scripts\service.ps1` for status, start, restart, and stop. It serializes
  mutations across threads and Windows sessions, waits for listener and API
  readiness, and owns stable control and stream logs. It launches the service
  hidden when the optional SCM service is absent and controls that service when
  installed; callers do not invoke SCM directly.
- `scripts\windows-service.ps1` provides opt-in elevated installation under the
  current user's Windows account, automatic delayed startup, SCM host recovery,
  credential refresh, and reversible removal back to direct mode. The Python
  service host supervises the project venv process; the existing controller
  retains queue semantics and rich contention feedback. In installed mode,
  controller restarts replace the supervised child without stopping the SCM
  host; process ancestry is the non-elevated ownership fallback when Windows
  hides cross-session command lines.
- The current stdout/stderr paths remain stable. Before each child launch, the
  previous run and manifest are moved to `.codex\service-logs\archive`, bounded
  to 20 runs and 250 MiB while retaining at least the newest run.
- A restart preserves the dispatcher state only when the queue was running
  before the restart. Always record the old and new service PID and verify the
  queue state after readiness.
- A verified restart commonly spends most of its wall time waiting for the
  application to become healthy. Do not treat process launch alone as service
  success.
- Runtime settings live in `yt_library.config.json`, not SQLite. The server
  clock shown in Admin is calibrated from server UTC and runs locally with a
  monotonic clock between periodic status synchronizations.
- The persistent dispatcher rereads SQLite before every launch. Priority
  changes and newly queued jobs can affect the remaining run without rebuilding
  an in-memory batch. When account, playlist, or history work reaches the front
  of the eligible queue, active workers finish before it starts; lower-priority
  jobs do not refill slots and indefinitely delay this exclusive work.
- Automatic broadcast rechecks now use configurable age/recent-watch cadence
  and deterministic staggered hour slots: hourly for recent watches/new streams
  and imminent upcoming broadcasts, six-hourly for intermediate streams or
  distant upcoming broadcasts, daily for long-running streams. New history
  occurrences and manual refresh retain full metadata work. Unavailable videos
  cannot remain active in canonical writes or browser/plugin projections; no
  end timestamp is inferred. No Data API status polling was integrated.
- A separate five-minute local planner gives subscribed workers the opportunity
  to retry recently ended broadcasts. Plugins own the cooldowns and check
  their own availability evidence; the host only queues due jobs, preserving
  existing queue rows and stopped/running intent.
- Update, Initialize, and Rebuild share the declarative queue planner. Update
  promotes its complete selected batch ahead of older backlog while retaining
  internal ordering. Rebuild replaces only regenerable core plan rows and
  preserves manual, plugin, recovery, Clip, and future non-plan work.
  My Activity account sync queues newly imported watch IDs through the same
  metadata helper as live YouTube history, within the import transaction.
  Repeated account polls do not requeue unchanged occurrences; new listens
  refresh metadata without assigning watch completion.
- Cookie uploads are validated for the selected service and saved atomically.
  The Admin tracker retains the last authentication check's result and time
  through uploads and automatic cookie rotation. It also retains the time of
  the last valid check across failures. Existing valid verdicts seed this date.
  File validity remains separate in cookie settings. Transition logging records
  entry into a non-valid state without repeating identical warnings. A service
  block caused by timeout, proxy, or quota evidence is separate from cookie
  validity.
- An outbound HTTP 429 during queued work, including subtitle downloads, stops the current dispatch run across services and logs the reason. A regular queue start can retry retained work.
  Plugins that use their own downloader can report HTTP 429 through a worker warning, error, failed result, or exception. YT Subtitles forwards the diagnostic during extraction.
- A YouTube cookie rejection or expiry and an explicit YouTube bot challenge
  each stop the entire queue. Admin shows the reason. Scheduled updates can
  still enqueue work. **Start queue** clears the hold for a manual retry.
  The shared yt-dlp worker service records an explicit rejection even when a
  plugin would otherwise handle the extraction failure itself.
- Admin shows OAuth credential readiness to the right of cookie statuses when
  the API checkbox is checked. It inspects only the configured token file and
  distinguishes ready, refresh-on-use, missing/invalid and sign-in-required
  states. This is not live Google verification and never refreshes credentials,
  opens consent, or spends API quota during status polling. Unsaved enabling
  shows Save to enable; disabled collection does not inspect the token file.
- Inconclusive YouTube metadata checks do not automatically requeue videos with
  completed Archivarix recovery evidence; explicit manual recovery remains
  available. A later transient Archivarix failure updates the latest search
  outcome but preserves prior recovered status, channel, capture, and media
  evidence.
- Admin polling, queue/log streams, visibility changes, and wake refreshes are
  designed to tolerate a frozen or sleeping browser page. A wake refresh may
  replace stale work rather than waiting indefinitely for a pre-sleep request.

## Verified Implementation Snapshot

The following areas were implemented and committed before this consolidation:

- Core tags and notes, FTS search, annotations on all card layouts, collapsed
  empty editors, and unsaved-change protection (`9aeba1b`, `7d5bac6`,
  `58dc98f`, `44e7de8`).
- Versioned optional-plugin host services, native-before-plugin ordering,
  scoped plugin search, and manual planning context (`fb378df`, `d2e0c7f`,
  `bfaa264`, `5fef3db`).
- Sleep/wake-safe Admin behavior, serialized restart recovery, server clock,
  uptime presentation, and service-aware cookie validation (`7e6d612`,
  `ae1b3fd`, `8273dba`, `5fe60b7`, `2f76da1`).
- Scoped detail search, channel empty-query facets, stable filter refreshes,
  and restored History heatmap scrolling (`d20f54e`, `af97394`, `9b679e9`,
  `6392d5e`).
- Explicit playlist playability observations plus repair of unsupported
  inferred-positive rows (`6839161`).
- YouTube AI-disclosure extraction with a three-way stored state, native
  decorator, filter, and shared decorator styling (`769f500`, `bfc23b0`). The
  extractor distinguishes YouTube's separate **Auto-dubbed** disclosure from
  **Made with AI** rather than treating the shared `How this was made` container
  as the category signal.
- Advanced Search is planned and documented, not implemented (`16656e7`).

The latest implementation milestone reported 509 Python tests and 109 browser
asset tests passing, plus Ruff, API smoke checks, and live browser QA. Those
counts are evidence for that milestone, not permanent expectations.

## Active And Deferred Work

YT Insights (YTI, formerly YTDM)'s initial optional Insights page is implemented (`YTI_PLAN.md`, 2026-12-01)
in sibling package `YT Data Mining` / `yt-data-mining`, plugin ID `data_mining`.
The legacy package/config ID is unchanged; the former `/data_mining` page URL is
removed. The `/insights` page provides estimated time, occurrence coverage, channel
shares, delay/completion/repeat metrics, drill-downs and channel popovers. Core
adds negotiated `library_history_snapshot_v1` and `browser_pages_v1` services;
it never imports YTI. No core schema change or new YouTube collection is needed.
The plugin atomically rebuilds its own cache, retains complete prior results on
refresh failures, and excludes uncertain live-stream progress from estimates.
Upload inventories, AI/OpenAI integration, and discovery remain deferred.

Use `TODO.md` for the complete and current list. The main outstanding themes at
this snapshot are:

1. Investigate foreign-playlist continuation only with a reproducible fixture;
   preserve the best nonzero scan and never synthesize hidden rows from a count
   discrepancy alone.
2. Design and implement Advanced Search on the existing server-owned search
   model while preserving simple search, shareable URLs, and future saved
   searches.
3. Persist scheduled Update last-run and failure state across restarts.
4. Improve hierarchy and partial-selection clarity in nested filters.
5. Maintain `CHANGELOG.md` for versioned releases; publishing automation and
   supported Docker packaging remain in `TODO.md`.
6. Keep Download and Comments as separately packaged optional plugins; Comments
   now has its own implementation in the sibling YT Comments repository.
7. Keep deleted-view reconciliation review-first and reversible; incomplete or
   suspicious history scans must never create deletion evidence.

## New Development Chat Checklist

1. Read `AGENTS.md`, `TODO.md`, this file, and the relevant sections of
   `design.md` before proposing changes.
2. Verify the exact cwd, branch, `git status`, current schema, and recent log.
   Preserve unrelated tracked and untracked work.
3. Run `scripts\service.ps1 status` and record the listener, PID, queue state,
   queue count, and any block before a runtime change.
4. Read the owning implementation and tests. Treat this handoff as orientation,
   not as evidence that current code still matches an older decision.
5. Keep implementation in the owning module, add focused regressions, and run
   the full repository checks required by `AGENTS.md`.
6. For UI work, wait for rendered cards and counts, verify the installed
   browser behavior, reload persistence, rapid-input behavior, and console
   state.
7. Restart only when the changed surface requires it, then verify API readiness
   and restore the prior queue-running state.
8. Commit each coherent validated milestone with a substantive body. Push only
   when explicitly requested.

## Handoff Provenance

This file was consolidated from the former long-running **Current YTL
development** chat, the current repository documentation and implementation,
Git history, and live service status. The predecessor chat remains historical
evidence, but new work should rely on the repository sources above so task
history size does not become a development dependency.
