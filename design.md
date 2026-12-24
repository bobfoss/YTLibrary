# YT Library Manager Design

This is the architecture and plugin contract. [AGENTS.md](AGENTS.md) defines
how to make and verify changes. See [DEVELOPMENT_STATE.md](DEVELOPMENT_STATE.md)
for the implementation handoff, [README.md](README.md) for operation and
[TODO.md](TODO.md) for future work. A planned feature is not a contract.

## Design principles

**One owner for each fact, one implementation for each shared behavior.**
A single reported symptom is a reason to inspect the whole workflow, not a
reason to assume either that the defect is local or that every view should
behave identically.

- **Trace the responsibility, not the wording.** Compare entry points through
  validation, storage, selection, presentation and failure recovery. Two paths
  can duplicate a decision without sharing any text. Fix the decision where it
  belongs and test the callers, not just the extracted helper.
- **Share mechanics; preserve meaning.** A history occurrence and a search
  result can use the same card without sharing an identity or count. A manual
  scan can bypass a cooldown without needing another acquisition pipeline.
  Put the difference at the boundary as data, a policy or a small adapter.
- **Prefer the simplest design that meets the requirement.** Reuse an existing
  owner before introducing another layer. Do not add a table, background poll,
  compatibility branch or framework merely because it might be useful later.
  Remove replaced paths once supported callers and stored data are covered.
- **Make uncertainty visible.** A check is not a change. Missing evidence is
  not confirmed absence. Use the same classification in queries, facets,
  labels and actions. Keep historical evidence explicitly labeled.
- **Make common behavior available through the host.** A plugin declares what
  it contributes; core provides the reusable behavior. New providers should
  not require edits to a switch over plugin names. See the
  [extension guide](#choosing-a-plugin-extension).
- **Scale by bounding work.** Filter, group, sort and page before expensive
  hydration; batch by stable ID and load long content on demand. Measure before
  adding a cache. Identify its source, invalidation, completeness and recovery
  rules; a failed refresh must not replace complete data with partial results.

## Product Direction

YT Library Manager is a local-first tool for understanding and managing a personal YouTube library. It mirrors playlist structure, enriches videos with metadata and cached images, reconciles hidden or deleted videos from Takeout and Archivarix evidence, and exposes searchable history and playlist views through a small web UI.

Prefer authenticated web evidence when practical. Use direct IDs or URLs,
not YouTube search, for metadata. Choose the extractor appropriate to the
surface: for example, playlist scans normally start with yt-dlp. The Data API
is opt-in for playlist dates; broad account collection is an explicit action.

The core product goal is not to become a downloader or media server. It is a personal library-management layer that makes YouTube account state easier to inspect, search, preserve, and reconcile. Downloading may be adjacent later, but the current center of gravity is metadata, organization, history, and evidence.

Version 1.0 establishes the supported application baseline. Continue improving
the domain model and maintainability while protecting source evidence, personal
data, and existing browser links. Schema changes require supported migrations;
breaking plugin-contract changes require the owning API version to change.

## System Shape

The compatibility CLI shim is `yt_library_manager.py`. Use these owners in
`yt_library/` rather than creating a second implementation in a route or view:

| Responsibility | Implementation |
| --- | --- |
| Commands, library paths, settings and shared preference writes | `cli.py`, `application/paths.py`, `config.py` |
| Thumbnail publication, stored routes and file resolution | `thumbnails.py` |
| Fresh SQLite schema and in-place upgrades | `schema.sql`, `schema.py`, `database.py` |
| Acquisition, integration writes and queue planning | `core.py`, `youtube_data_api.py` |
| Canonical video and channel SQLite writes | `storage/entities.py` |
| My Activity source evidence, canonical watch and subscription writes | `storage/my_activity.py` |
| My Activity response checks, events and pagination for CLI, worker and plugin sessions | `sources/my_activity.py` |
| Takeout archive selection, playlist, subscription and watch-history readers | `sources/takeout.py` |
| Archivarix full-text and event-stream readers for video and channel lookups | `sources/archivarix.py` |
| Disposable yt-dlp sessions for playlists, plugins and diagnostics; shared access signals | `sources/ytdlp.py`, `sources/youtube_access.py` |
| External media links and channel references | `links.py` |
| UTC instants, timezone validation and local calendar dates | `time_utils.py` |
| Source priority, observation authority and canonical classification | `library/videos.py`, `library/channels.py`, `library/playlists.py`, `library/recovery.py`, `library/broadcasts.py` |
| Time and configuration dependent broadcast scheduling | `broadcasts.py` |
| Membership identity and date enrichment | `playlist_membership.py`, `playlist_dates.py` |
| History identities, stored occurrence reconciliation and playback summaries | `history.py`, `history_reconciliation.py`, `history_projection.py` |
| Queue ordering, projections, counts and change cursors | `queue_queries.py` |
| Worker log classification, pages and per-connection Admin event batches | `log_queries.py`, `admin_events.py` |
| HTTP routing, search requests, read models, annotations and match evidence | `server.py`, `search_request.py`, `queries.py`, `annotations.py`, `search_hits.py` |
| Dispatch, run persistence, network policy and pacing | `workers/`, `worker_runs.py`, `network.py`, `request_pacing.py` |
| Optional integrations and package management | `plugins.py`, `plugin_storage.py`, `plugin_transport.py`, `plugin_history.py`, `plugin_packages.py`, `plugin_installation.py` |
| Browser, Admin and shared rendering | `templates/`; see [shared presentation](#shared-presentation) |

Read models import labels, canonical classifiers and link helpers from their
owners. Keep `queries.py` independent of configuration, acquisition,
database bootstrap, writers and workers. Takeout readers may reuse pure helpers, but never
decide where to persist evidence. Report an incomplete archive or missing
watch source as `TakeoutSourceError`; the CLI owns process exit and Admin
owns the HTTP response. Commit imported evidence together. Admin records
the run separately so a rollback can still end with a failed run and log.

On Windows, service lifecycle has two layers. `scripts/service.ps1` is the
authoritative controller for queue intent, serialized start/stop/restart,
process ownership checks, readiness, recovery state, and caller-visible
contention. By default it launches the project venv as a hidden background
process. An opt-in, per-repository SCM registration can instead launch the
standard-library `scripts/windows_service_host.py` supervisor under the user's
Windows account. SCM provides boot startup and session-independent lifetime;
the host captures and archives child streams, retries failed children with
bounded backoff, and converts in-app restart requests into supervised child
replacement. The controller uses that same child-replacement path for installed
mode restarts while retaining its lock, queue intent, recovery record, process
ownership checks, readiness verification, and caller-visible result. This layer
does not replace or bypass the controller's operational contract.

The controller, supervisor and CLI share [service target resolution](yt_library/application/service_target.py).
Resolve the controller target after taking the operation lock. The supervisor
keeps that target for one child's lifetime, including drain and shutdown;
only the next launch rereads the config. Reading a target does not initialize
the app or open its database. Reject malformed configuration instead of
contacting the default listener. Unrelated invalid preferences must not
prevent identifying the listener to stop it.

Both queue intent and interrupted-restart records carry the library routing ID.
Only a matching boolean request may automatically start work. An interrupted
restart records its own intent before draining; otherwise a current pause
supersedes an earlier running flag, except while a proxy block prevents a
requested run. An offline controller captures intent before launch. Verify
the listener and use the bound start endpoint without releasing holds. The
supervisor uses the same binding for startup, monitoring and shutdown. A
legacy listener can be replaced but cannot donate an unverified run request.
These files record the state of one supervised service, not an inventory of
multiple profiles or a replacement for the queue in each database.

Primary surfaces:

- `/` normalizes to `/search`.
- `/search` is the unscoped omni-search across videos, clips, playlists, and channels.
- `/videos`, `/clips`, `/playlists`, and `/channels` are canonical category-scoped search views. Query parameters refine text, fields, facets, sort, and pagination; they do not redefine the path's entity scope.
- Channel-scoped video results require a known video with that channel ID.
  Unidentified playlist slots remain visible in unscoped and playlist-member
  searches but cannot be attributed to a channel, even the playlist owner.
- `/history` is the separate occurrence view. It preserves repeated watches, occurrence ordering, pagination, and the daily heatmap instead of collapsing videos into canonical search results.
- `/videos/{id}`, `/clips/{id}`, `/playlists/{id}`, and `/channels/{id}` are detail views. Playlist details reuse the video facet model for their member list. Channel details open on History, the leftmost tab, followed by Playlisted videos, Playlists, and any plugin tabs.
- `/admin`: status dashboard and worker control plane for metadata, playlist scans, placeholder recovery, and history.

`yt_library.__version__` owns the application version independently of the
schema and plugin API versions. The CLI, browser/Admin headers and status API
expose that value. [CHANGELOG.md](CHANGELOG.md) records releases.
Starting with the 1.0 baseline, route or parameter changes must preserve public
browser links or provide redirects. Previously retired pre-1.0 hash routes and
obsolete named-view URLs do not gain compatibility aliases retroactively.

Omni-search uses `/api/search` for canonical results and server-integrated
providers. The server applies the requested scope, fields and facets, folds
playlist and history evidence into distinct videos, retains unresolved slots,
and groups eligible provider matches **before** sorting and pagination.
The browser never merges a second History result set. Independent plugin
collections and the older browser-only result contract are described in
[search integration](#search-facets-cards-and-virtual-videos).

Clip date sorting uses an exact `clipped_at` value when available. Otherwise it
derives a coarse sortable date from YouTube's relative `clipped_at_text` and the
time that label was first observed. An age change replaces the label and its
observation time together. Omitted or repeated labels keep the pair. The
server supplies the relative label with one “Clipped” prefix, including
older rows without a prefix. Cards add it only for exact timestamps. Unknown
view counts stay blank; observed zero is not unknown.
`youtube_feed_ordinal` preserves the Clips
feed's authoritative order within those coarse date buckets; manually scanned
clips that are not present in the account feed have no feed ordinal.

The main browser is also view-driven. `/api/bootstrap` returns only navigation structure and aggregate counts; playlist, video, channel, and detail endpoints fetch the current view's rows from SQLite with server-side filtering, sorting, and pagination. The browser caches completed request keys for navigation within the session and preserves the currently rendered view while a new page is loading. It does not download a whole-library metadata snapshot during startup.

### Library paths and CLI dispatch

`LibraryPaths` is an immutable set of locations, not a global selection.
Resolve config entries relative to the config file and command arguments
relative to the calling directory. Bind service overrides before constructing
the plugin host, HTTP handlers and scheduler. Admin cookie checks and uploads
use the same paths as the running workers. Keep `ConfigStore` responsible
for live preferences; copy the current settings with bound paths at dispatch
without writing overrides back to disk. Job-specific overrides travel with
the queued row. A worker reads the credential at its bound location, not a
cached copy of the secret from startup. Direct channel jobs and channels
discovered from a video use the same library's Archivarix cookie and proxy
for optional fallback. A caller without that binding uses anonymous fallback,
never a credential from the checkout or the YouTube session.

Admin and My Activity publish through [the same file owner](yt_library/cookie_files.py).
Capture the export revision around parsing, including identity, timestamp and
contents. Stage a rotated jar outside the publication lock. Recheck its
revision at replacement; a newer upload or rotation wins, and a removed
export stays absent. This coordinates writers within the host, not external
processes. Never include a malformed cookie row in a diagnostic.

Match an export domain exactly or at a DNS label boundary. Admin validates
the expected hosts for each upload; this is not a login check. Local session
readers keep their service-specific rules (including Google login cookies
for YouTube), and only the local YouTube and Archivarix readers support
legacy exports with text before the Netscape header. A local expiry check
does not establish which account the service currently recognizes.

Pass the observed session status separately from the message and diagnostics.
Clip, metadata, playlist and recovery workers must not derive queue policy
from those strings. History collection and the playlist fallback's remote
History check share explicit sign-out evidence. Only a confirmed sign-in
passes that remote check. A generic page or transport error is a failed
check, not a rejection. Keep its prior playlist membership; only rejection
or expiry triggers the YouTube cookie hold. Challenges, proxy failure and
rate limiting have separate stop rules.

Different database filenames alone do not isolate two configurations.
Before concurrent tests, use the [offline storage comparison](tests/README.md#offline-libraries).
It reports overlapping configured locations, including SQLite sidecars,
media and exports, credentials and enabled plugin config directories.
Potential sharing is a finding, not permission to move files. The check is
read-only, does not open plugin configs and cannot cover plugin-owned overrides,
job-specific paths, command-line overrides or changes after inspection.
It is not a startup restriction, runtime registry or account identity check.

History and metadata share one diagnostic probe cache per dispatcher.
Key observations by cookie location, content and proxy, and expire a probe
after five minutes. A diagnostic is not an identity verdict. Keep account
identity checks independent; never enroll an account from a cached message.

Store cached artwork as a logical path, not a machine location. `thumbs/`
names playlist covers, `video_thumbs/` names watch and channel artwork and
`archivarix_thumbs/` names recovered artwork, including recovered avatars.
Clip source images, clip and source owners, playlist owners and collaborators
use the bound video folder. Standalone workers without explicit cache paths
default to folders beside their database.
Each prefix maps only to the corresponding configured cache. A previously
stored checkout-relative folder is accepted if it is still the configured
folder for this library. Never look in another library on a miss. An explicit
CLI output folder must match the serving configuration to display its files.

`service.libraryId` is an opaque comparison of the normalized config file
and effective database locations. It is not an account ID, credential or
authorization check. It is stable across preference writes, credential
rotation and restarts at the same locations. It does not identify a database
replacement at the same path. No path or credential is part of the status
identifier's wire format.

Both HTML shells give `templates/library-client.js` the original routing
ID. Use its `request` for local API calls; it sends `X-YT-Library-Id`,
preserves headers and abort signals, and requires the same origin. Use
`resource` for plugin assets and Admin event streams, and `image` for cached
artwork: these carry `_ytl` because the browser sets their request headers.
Keep external artwork, browser links and plugin API parameters unchanged.
Tab Search retention is scoped to that ID; the local color theme is not
library data. Never adopt another library's binding in a running document.

Before dispatch the HTTP parser requires exactly one matching
`X-YT-Library-Id` header on every POST, PUT and DELETE, including plugins,
maintenance, queue stop and restart. A query parameter cannot bind a write.
Reads and public links can omit the binding. Missing required headers,
duplicates on a write or mismatches return 409 with
`X-YT-Library-Changed: 1` and close the connection without processing the body.
Use the original ID from the document or the verified service status. Do not
automatically replay failed edits or discard unsaved notes; reload deliberately
to open the new library. This is a breaking change for unbound writers. It
does not provide access control or protect against an older listener that
ignores the binding.

For requests that carry a body, verify the exact media type and bounded
byte count before writing or calling a provider. A short transfer is a
failure even when the received bytes alone would parse. Enforce the limit
for that route: 2 MiB for cookie exports, 128 KiB for annotations, 64 KiB
for plugin actions, and 4 KiB for package maintenance. Reject malformed
settings without changing the saved configuration or live controls.

For queued CLI work, require a running match at `/api/admin/service/status`,
send `X-YT-Library-Id` to `POST /api/admin/queue/start-bound`, and check
identity again on the start response and `/api/admin/runtime/status` polls.
The separate endpoint prevents an older service from ignoring a precondition
on the ordinary Admin start route. It cannot resume holds. Only a refused
initial connection permits local fallback; an explicitly different database
is local-only by design. Do not switch runners mid-batch.

The process shares one outbound pacing budget. The plugin host's account
lookup separately validates cookie content and rejects a mid-request replacement.

Import job classes and the dispatcher from `yt_library.workers`. Keep resource
arbitration in `workers/dispatcher.py`, thread and stop behavior in
`workers/lifecycle.py` and per-library probes in `workers/diagnostics.py`.
Job modules own their queue outcomes. Do not create a second dispatcher or
eagerly import it during CLI package maintenance.

### Browser routes and search context

The browser path is the authoritative search context. `/search` can enable or disable any result category. A scoped path always searches only its category, even if query parameters are copied or edited. Default and path-implied values should be omitted from generated URLs.

Core sets the tab title and toolbar heading when navigation begins. The
initial HTML and in-app navigation use the same native section labels and
declared plugin collection or page labels. Detail views can supply a resolved
item name and a richer heading. The shared pager appends the confirmed page
number to the tab title from page two onward, including on unscoped Search,
whose heading stays empty. Dated History links use the selected day instead.
Page numbers never appear in the heading. Admin has its own static title.

The left sidebar separates search controls from navigation:

- **Search in** separates Channels (creator names and aliases), Titles,
  Descriptions, IDs, Notes, Tags and provider fields. Show only applicable
  fields: the Channels list omits Titles; searching within one channel omits
  Channels. A text field and a presence facet answer different questions.
- `/search` renders each facet tree below its category link in the matching
  navigation section. Videos and Clips share the Videos section; Playlists
  and Channels have their own sections. Result-kind parent checkboxes remain
  filter controls distinct from the navigation links. Their native child facets are video
  availability, reactions, completion, playlist membership, uploader category,
  note presence, and plugin video facets; Clip ownership and note presence;
  playlist availability, ownership, and note presence; and channel subscription,
  status, and note presence. Plugin-only result filters join their declared
  collection section, or Meta by default. Plugin video facets remain with Videos.
- Navigation and filters are grouped under Videos, Playlists, and Channels,
  with plugin sections between Videos and Playlists. Category and group names are real links.
  Plain clicks use in-app navigation, while browser affordances such as
  status-bar targets and open-in-new-tab remain available.

On a scoped category page, the path supplies the result kind. The sidebar omits
the redundant kind parent and mounts only that kind's facet groups immediately
below its active category link. The search placeholder names the scope, such as
**Search videos**, **Search clips**, **Search playlists**, or **Search
channels**. Playlist detail is a scoped video search: it reuses the same video
facets beneath Videos, removes inapplicable playlist-membership filtering, and
uses **Search this playlist**. This shared mount keeps broad and scoped filters
on one rendering, event, and query path.

Video, clip, and plugin collection item details (including tracks) hide
**Search in** and omit all sidebar facets. Navigation remains available.
The video and clip search boxes start a search in their respective categories.
Opening an individual item requires no extra search to populate facet counts.

History keeps its own **Search in** fields and searches occurrences without
showing category facets. Detail navigation retains the last omni-search URL in
session state so returning to Search restores the prior query, counts, filters,
sort, and page.

`browser-state.js` creates the document's request and cache owner. The last
Search URL is tab-local (session storage with an in-memory fallback); theme
is a device preference. Keep both out of result caches. A new render invalidates
old DOM work and adjacent-page prefetch, not reusable reads. Search and plugin
collections share a six-page cache. History has its own six-page cache.
History activity, other views and channel tab counts have their own limits.
A known zero is a cached count, not a miss.
Native, video-provider and clip-provider snapshots use separate context keys;
incomplete responses cannot seed them.

Capture the read owner and request inputs before awaiting provider work.
Refresh replaces the read owners together so late completions cannot populate
new caches. Annotation saves invalidate detail and search reads; plugin
`refreshSearch()` resets Search results and facets. Returning from browser
page cache reloads the bootstrap unless it would discard an unsaved note.
This is not an in-document library switch: a different library would also
need a fresh navigation, preference and plugin context.

The old named shortcuts such as Liked, Playlisted, Subscribed, and Terminated
are not separate views or navigation entries. Their behavior is expressed by
the applicable category facets. Playlist and channel group trees remain real
scoped navigation because they carry user-defined membership context.

Use the same recursive tree, controls, event handling and preference store
for native and plugin filters. Toggling a parent cascades through descendants;
partial selection, disabled state, disclosure and restored expansion must work
at every depth. A change to one branch's mechanics belongs in the tree.
Only top-level facets determine whether a result kind is enabled. Use the
same rule for the sidebar and the search request, including before counts
arrive. Clearing all broadcast statuses deselects Livestreams alone, just as
clearing all notification settings deselects Subscribed alone. Restoring an
unrelated filter must leave those branches off. Plugin text options can
narrow matches independently of the presence filter.
Hide inapplicable options immediately. Do not invent leaf counts while loading.
**Hide empty filters** hides known zeros, not unknown counts.

Facet counts describe eligible candidates in the current context, not the
visible page. Use the same predicates and counting unit as the matching rows,
but do not narrow a facet's own counts by its current selection. Overlapping
options need not sum to the total. Stable counts must not mask a scope or query
change. Keep unknown or incomplete results distinguishable from zero matches.

On the server, `search_request.py` translates wire names into a `SearchRequest`
with scope, fields, filters and paging. Omitted selections are unrestricted;
`__none__` explicitly selects nothing. The handler resolves providers separately.
An empty required membership is not the absence of a restriction. Do not share
provider matches, history indexes or temporary SQL tables between libraries.

`split_search_query` separates attached `-word` and `-"quoted phrase"`
exclusions, retaining the quotes on each phrase for the field matcher. A
leading `\-` quotes a minus. The URL and cache
key retain the expression. `matchQuery` carries the positive text for links
and highlights. Exclusions use the same selected fields and matching rules
as positive searches. Apply them to each result identity before counts and
paging, including all contributions to a grouped playable. A query containing
only exclusions starts from the current browse scope. History applies the
same expression to occurrence rows and the heatmap.

All positive words and phrases must occur in the same field value in any
order. Unquoted words match word prefixes. Double quotes require consecutive
whole words in order. IDs are opaque, so unquoted fragments match anywhere
and a quoted ID must match the complete value. Apply the same rules to
each exclusion independently. Native fields use Unicode case folding and
indexed fields keep their FTS5 tokenizer. The SQLite connection caches
only its own parsed expressions.

`queries.search_omni` prepares playable matches and history, selects candidates,
combines SQL and supplemental facets, groups and orders eligible results, then
hydrates the page. The bounded SQL candidate window is not a page or a total:
account for tracks that replace native videos before slicing. The handler
requests provider excerpts only for visible matches. `queries.search_collection`
shares video facet predicates but ranks playlist occurrences in SQL and restores
each position's evidence after video hydration. Keep the collection limit (500),
omni limit (5,000), and History's occurrence paging distinct. The keyword-based
Python entry points are adapters, not independent implementations.

Card layouts persist independently for Search, playlist detail, History,
channel playlists, channel playlisted videos and channel History. Defaults are
compact for History, detailed for channel History and grid for the others.
Sort and page size are saved per library. Search, Videos, Clips, Playlists,
Channels, each group type, plugin collections and playlist members have
separate sort contexts. An explicit sort in a link overrides the saved
choice without replacing it. Query validation and preference storage share
the search sort vocabulary in `search_request.py`. Recently subscribed is
channel-only; playlist member order is independent. Native video, clip,
playlist, and channel IDs are displayed on detailed cards only; grid and
compact cards favor descriptive metadata. Detailed cards and entity detail views
place the canonical ID beside the title as a separate button that copies the ID
without navigating.

Global History and channel-scoped History use the same browser workflow for
page and activity loading, occurrence-card rendering, pagination, adjacent-page
prefetch, and stale-generation rejection. `history-workflow.js` also owns the
transaction boundary for heatmap year, Today, and Sync changes so a failed or
superseded transition restores the complete prior date, page, and sync state.
While global History is selected, the sidebar search box filters History's
occurrence rows in place and persists the query on `/history`; it does not
activate canonical omni-search. Its Channels, Descriptions, IDs and Titles
selectors are persisted on the History URL. The heatmap applies the same query
and fields so daily counts and page offsets agree with the occurrence list.

### Shared presentation

Use one card structure with compact, grid and detailed layouts, not three
independent renderers. In `yt_library/templates/`, `video-card.js` owns
`createBase`, title/ID and decorator slots, common playable rows and escaped
highlighting. `collection-card.js` composes that base for collection entities.
Adapters in `index.js` supply data and context, including playlist positions,
clip bounds, playback summaries and occurrence dates. They must not reproduce
the card shell. Keep optional slots empty when evidence is missing.

- Share thumbnail, identity, publication, duration, watch/listen and annotation
  treatments wherever applicable. Preserve the distinction between a clip
  and its source. Use the same decorator type, size and spacing; vary glyphs
  or colors for meaning. Place native decorators before ordered plugin slots.
- Emit match evidence for visible results; use the same highlighting for
  cards, History and provider content. Mark each matching word or phrase in
  the original text, including when case folding expands a character (for
  example, ß to ss). Mark the matching fragment for a partial ID.
  Keep note full-text matching, tag normalization and provider-owned
  matching distinct. Highlight visible fields in place or
  show a labeled excerpt. Group related matches by playable and type: compact
  shows one line per type, grid up to three, detailed all, with an overflow
  indicator when truncated. A provider link opens the relevant detail panel
  in context. See [match contracts](#search-facets-cards-and-virtual-videos).
- In omni-search, a video and a track with the same YouTube ID share a card.
  Any included listen makes it Music, not whichever activity has the larger
  count. Show watches and listens separately, newest first. Date ordering uses
  the most recent of the two. History keeps individual reconciled events.
  A clip keeps its own ID and destination even when its source matches.
- Plot dated watches and listens together on shared cards. Use circles for
  watches and diamonds for listens, keyed to the activity rows. Both charts
  group nearby dates and expose daily counts on hover. Detailed Search and
  playable details use the same calendar range, from January of the first
  library activity year through today in the display timezone. Bootstrap
  supplies this range from the history already loaded for counts. Detail
  requests reconcile listens only for the requested video or clip source.
  A clip labels its source activity separately. Undated plays count without a mark.
- Personal notes and tags belong to the entity, not each watch. Protect
  unsaved edits across failed saves and navigation. Link timestamps only in
  rendered playable notes, preserving highlights; the editor remains plain
  text. Clip offsets are relative to a known source and clip start.
- Signal loading immediately through the shared loading status. Do not clear
  headers, controls, results, heatmaps or pagination while awaiting a replacement.
  Reject stale completions, including late plugin work. Show explicit errors
  rather than presenting stale data as a successful new search. Ordinary lists
  share pagination; incremental queue and log streams have different semantics.

Admin actions that send URL-parameter POST requests share one JSON/error
transport. Callers continue to own their distinct user-interface policy:
ordinary actions refresh status and schedule follow-up polling, queue stop
updates its controls before the request, and restart-sensitive settings wait
for a replacement service. Cookie replacement remains a separate raw-text
request because its body and security handling are meaningfully different.

Bootstrap, Admin runtime status (5 seconds), full status (30 seconds) and
paged logs have independent request slots. A forced refresh cancels only the
previous request in that slot. Check ownership on settlement even after abort.
Suspending Admin retires both event streams and the current action-poll cycle;
resume starts fresh requests. Queue snapshots and deltas are not status polls.
Admin requests `/api/admin/logs/events?view=rows`. Live log rows and pages
share one server projection, including `visible_levels` for cumulative
verbosity. Filter incoming rows by source and those levels, without parsing
labels or guessing subjects in the browser. The original grouped event
format is still available when the view is omitted.

SQLite is the source of truth for local state. Cached thumbnails and avatars are derived local assets. Cookie files, Takeout zips, databases, logs, and thumbnail folders are private runtime data and should remain uncommitted.

## Plugin Architecture And Developer Contract

YT Library supports optional, separately packaged Python plugins. The current
host contract is Python plugin API version 2. Browser extensions use a separate
browser API version 2. Both versions are exact compatibility checks, not version
ranges.

A breaking Python contract change must bump `PLUGIN_API_VERSION`; a breaking
browser registration or host-object change must independently bump
`window.YTLibraryBrowserPlugins.apiVersion`. Update host contract tests and
reference plugins in the same development slice as either change.

Additive Python services are feature-negotiated. A plugin may declare
`required_host_features`; the host refuses to activate it when any named
feature is unavailable. Check `PLUGIN_HOST_FEATURES` in `yt_library/plugins.py`
and the separate `window.YTLibraryBrowserPlugins.features` in `index.js`.
Activated plugins receive the immutable Python set as `context.host_features`.
Do not infer capabilities from the application version or a plugin name.

This section is the handoff for designing and implementing another plugin.
`yt_library/plugins.py` owns the host contract and provider lifecycle.
`yt_library/plugin_transport.py` owns the video, browse and My Activity
sessions. It reports access failures only to the current worker context;
it does not import the plugin manager or select a library. Use the host
context factories, not a direct import of a transport implementation.
HTTP integration lives
in `yt_library/server.py`, queue dispatch lives in `yt_library/workers/dispatcher.py`, and
the browser host lives in `yt_library/templates/index.js`. YT Subtitles is the
reference implementation in the sibling `YT Subtitles` repository, especially
`yt_subtitles/plugin.py`, `yt_subtitles/browser.js`, and `pyproject.toml`.

### Architectural boundary

The plugin system must preserve these properties:

- YT Library has no import, package, schema, database, or startup dependency on
  a plugin. Removing the plugin package must leave normal YTL behavior intact.
- A plugin is its own project and owns its domain data, schema, migrations,
  configuration, caches, and source artifacts. It must not add domain tables to
  the YTL database or ask YTL to migrate or write its database.
- YTL owns activation, host queue rows, worker runs and logs, lifecycle
  dispatch, shared network policy, generic UI and query composition. It does
  not take ownership of plugin records or domain rules.
- Integration uses stable identifiers and bounded data returned through the
  contract. Video-oriented plugins join by YouTube video ID; playlist-oriented
  plugins join by YouTube playlist ID.
  Do not create cross-database foreign keys or attach a plugin database to YTL.
- YTL core code must remain domain-neutral. Plugin-specific terms, queries,
  markup, and styles belong in the plugin. If a new host hook is required, add
  a generic capability that another plugin could also use.
- Installing and enabling are separate. Installation only makes an entry point
  discoverable; activation requires an explicit YTL configuration entry.
- Plugin discovery, startup, status, request, planning, execution, asset, and
  shutdown failures are contained. A broken optional plugin must not prevent
  YTL from starting or rendering its core views.

### Generic host rule

Every concept that exists only because a plugin is installed is plugin-owned.
This includes domain labels, default or catch-all groups, matching and
classification rules, facets, badges, views, actions, API vocabulary, and
configuration. The plugin declares those concepts through the versioned
contract; YTL may validate, namespace, place, persist generic UI state for, and
resolve them against canonical YTL identifiers.

Core YTL must not create or preserve plugin semantics in native importers,
discovery paths, tables, rows, configuration keys, routes, queries, templates,
or styles. Disabling or uninstalling a plugin must remove its domain behavior
and presentation without a plugin-specific condition in core and without
requiring core data to stand in for the absent plugin.

A host change for a plugin feature is valid only when it is expressed entirely
in domain-neutral terms and is reusable by an unrelated plugin. The contract
defines generic inputs, bounds, validation, containment, and outputs. The
plugin supplies the domain name, labels, policy, and data. If a proposed YTL
change cannot be specified and tested without naming the requesting plugin or
its domain, implement it in the plugin instead.

Host contract tests use generic fake plugins and prove behavior without loading
a real plugin package. Plugin repositories separately test their declarations
against the public contract. YTL must not import a plugin implementation merely
to test or support it.

Removing historical coupling may require a bounded, versioned YTL migration
that deletes obsolete core-owned plugin artifacts while preserving canonical
library data and unrelated user state. Such a migration is compatibility
cleanup, not permission to retain plugin-specific runtime behavior. After the
migration, no active YTL path may recreate or depend on those artifacts.

The plugin object is loaded into the YTL service process and may be called from
HTTP request threads and background worker threads. Its status, definitions,
filters, projections, and caches must therefore be inexpensive, deterministic,
and thread-safe. Expensive scans should be materialized in the plugin's own
store or cached behind a revision marker rather than repeated per request.

### Choosing a plugin extension

Start with the responsibility, then select the narrowest public contract.
Use existing host services **in code**, not just as visual examples. If the
contract lacks a shared behavior, extend it generically and negotiate the new
feature. If only the domain meaning differs, keep that decision in the plugin.
Do not import host internals, reach into host DOM or copy a renderer.

| Need | Reuse from YTL | Keep in the plugin |
| --- | --- | --- |
| Current video facts | [Activated context](#packaging-discovery-and-activation): `library_videos(ids)` with `library_video_lookup_v1` and `library_video_filter_metadata_v1` | Which explicit IDs to request; interpretation of domain data |
| History and playback | [History projections](#optional-history-occurrences), [bounded snapshot](#additional-collection-and-authenticated-browse-services) | Occurrence evidence, provenance and analysis |
| Search and filters | [Facets and matching](#search-facets-cards-and-virtual-videos), `search.filters`, host tree, scoped counts, sorting and paging | Options, labels, presence and match sets, stable provider counts and targets |
| Cards and details | [Host UI helpers](#browser-assets-and-browser-api-version-2), [entity slots](#native-entity-card-extensions), shared highlights and playback rows | Batched custom metadata, actions and panel content |
| Navigation | [Group projections](#navigation-group-projections), [collections and pages](#additional-collection-and-authenticated-browse-services) | Hierarchy, membership, labels and genuinely custom page content |
| HTTP and acquisition | [Namespaced routes](#namespaced-backend-http-api), host sessions, authenticated browse, proxy and request pacing | Bounded parameters, domain extraction and validation |
| Scheduled or manual work | [Queue and runtime](#host-owned-worker-queue), [lifecycle hooks](#lifecycle-hooks), Admin actions and metrics | Deterministic task identity, eligibility, outcomes and retry policy |

For example, a provider can define overlapping **Own** and **Others** options.
It supplies the relevant ID sets; core handles recursive selection and filtering
of native results. A plugin that projects groups can define a catch-all group;
core must not retain that group when the provider is disabled.

### Packaging, discovery, and activation

Plugins are discovered through the `yt_library.plugins` Python entry-point
group. The entry-point name, configured key, and the object returned as
`plugin_id` must match and must satisfy `^[a-z][a-z0-9_-]*$`.

A minimal `pyproject.toml` contains:

```toml
[build-system]
requires = ["setuptools>=69"]
build-backend = "setuptools.build_meta"

[project]
name = "yt-example"
version = "0.1.0"
requires-python = ">=3.12"

[project.entry-points."yt_library.plugins"]
example = "yt_example.plugin:create_plugin"

[tool.setuptools]
packages = ["yt_example"]

[tool.setuptools.package-data]
yt_example = ["browser.css", "browser.js"]
```

The plugin must be installed into the same Python environment that runs YTL.
For local development, use the YTL virtual environment rather than creating or
invoking a separate plugin environment:

```powershell
$python = "C:\Users\michael.keenan\personal\YT Library\.venv\Scripts\python.exe"
& $python -m pip install -e "C:\path\to\YT Example"
```

YTL configuration is keyed by plugin ID. The host uses `enabled`, the optional
display `name` and the `config` file pointer. Plugin-specific fields pass
through to `PluginContext`:

```json
{
  "plugins": {
    "example": {
      "enabled": true,
      "config": "../YT Example/yt_example.config.json"
    }
  }
}
```

Boolean shorthand is accepted (`"example": true`), but the object form is
preferred because it can carry a pointer to plugin-owned configuration. Paths
should be resolved with `context.resolve_path(...)`; relative values are based
on the directory containing `yt_library.config.json`, not the process working
directory. `context.root` is the YTL repository root, `context.config_path` is
the active YTL config path, `context.plugin_id` is the configured ID, and
`context.plugin_config` is a copy of that plugin's settings.

Use `context.resolve_path(context.plugin_config["config"])` when hosted.
`plugin_storage.py` supplies the same target for manual activation, managed
installation and Admin preview. A nonblank explicit path wins unchanged.
Otherwise use `<plugin_data_directory>/<id>/config.json`. The default root
is `plugin-data` beside the active YTL config. Different libraries need
distinct roots and overrides. Do not fall back to the working directory,
an adjacent checkout or package files on a hosted read or write failure.

The plugin owns the file contents, database and auxiliary paths. Resolve its
relative storage settings against its **own** config directory. Honor explicit
overrides. Standalone tools can retain their own defaults. No new capability,
profile registry or plugin database access by core is needed.

With the negotiated `library_video_lookup_v1` feature, a plugin may call
`context.library_videos(video_ids)` while activated to retrieve bounded,
read-only canonical metadata for up to 250,000 explicit video IDs. Results
include `video_id`, `title`, `channel_id`, `upload_date`,
availability/playability, video type, and broadcast lifecycle fields. The host
performs the lookup; plugins must not open the YTL database directly.
The additive `library_video_filter_metadata_v1` feature includes canonical
`availability_category`, raw `reaction`, and boolean `playlist_member` (any
current `playlist_items` row). Missing IDs are omitted, not synthesized. Status
metrics based on this lookup should cache their result and refresh only when
plugin data changes or after a reasonable interval rather than querying the
full identity set on every status poll.

On service startup, YTL follows this lifecycle:

1. Retain a status record for every valid configured plugin.
2. Do not discover or import a disabled plugin. Its state is `disabled` and it
   remains visible in Advanced Admin so it can be re-enabled.
3. For an enabled plugin, require exactly one installed entry point with the
   configured name.
4. Load its zero-argument factory, create the plugin object, and validate its
   ID, Python API version, browser assets, and worker definitions. The host
   retains declared capabilities, required features, browser asset paths and
   static worker definitions for that activation. Iterables may be one-shot.
5. Prepare the settings copy, creating a missing implicit config as `{}`
   before `start(context)`. Neither step rewrites the YTL config. Contain
   preparation or startup failures as plugin state `error`.
6. On each status response, call `status()` and expose a detached JSON
   snapshot as `pluginStatus`. If a declaration, status or Admin contribution
   fails validation, report only that plugin as failed for this poll. Do not
   include a partial payload or suppress the next status check.
7. On service shutdown, call `shutdown()` in reverse load order and suppress a
   shutdown failure so core shutdown can finish.

Missing, duplicate, incompatible, or failing entry points are reported as
`missing`, `error`, or `incompatible`; the host continues running. Enabling or
disabling from Advanced Admin writes YTL config and restarts the service. The
host refuses that state change while any worker is active. Pending plugin queue
rows are retained while disabled and become eligible again after re-enabling.

A ready plugin's generic status record contains `id`, `name`, `enabled`,
`state`, `version`, `apiVersion`, sorted `capabilities`, optional
`browserAssets`, optional `workerProcesses`, optional `adminMetrics`, and the
plugin's complete status object under `pluginStatus`. Unavailable records
instead retain `id`, configured `name`, `enabled`, `state`, and `message`.
Browser code should consume this generic shape and keep other domain-specific
details nested under `pluginStatus`.

Plugins may include `adminMetrics` in their `status()` object to expose up to
12 read-only statistics in the Advanced Admin Plugins panel. The host validates
and copies them to the generic status record. Each metric requires a unique
ID-shaped `id`, a nonempty `label`, a nonnegative integer `value`, and a
`format` of `integer` or `bytes`; `description` is optional and becomes hover
text. The host owns number and byte formatting, and metrics never grant the
plugin access to Admin DOM.

### Plugin distribution and management

The catalogued plugins have versioned GitHub Releases containing an exact
wheel, source tarball and checksum/commit metadata. `plugins/catalog.json`
selects approved immutable releases; it is not an inventory of development
plugins. The catalogued plugins and YTL are licensed `GPL-3.0-or-later`.

Each wheel carries `ytl-plugin.json` schema 1 beside its Python package: plugin
ID, Python API version, nullable browser API version, sorted required host
features, and an opaque first-run `config_template`. Core never interprets a
plugin's configuration keys or database schema.

`yt_library/plugin_packages.py` owns catalog and artifact validation, metadata-only
inventory, compatibility checks, downloads, and non-mutating dependency planning.
The existing `scripts/plugin_packages.py` remains its CLI shim.
`scripts/build_plugin_release.py` builds candidates from clean Git archives;
`scripts/smoke_plugin_wheel.py` executes a trusted wheel with fresh external
configuration and verifies entry points, declarations, and assets. Only publish
tested bytes against their exact source commit, then download and verify the
published hashes before updating the catalog. The [release workflow](RELEASING.md)
shares these tools across repositories. Only verified version tags can stage a
GitHub draft. Publication and catalog approval are separate maintainer actions.
Keep all approved release records and their artifacts available for older hosts.

Validation checks exact catalog repository/tag URLs, size, SHA-256, identity,
license, Python/platform support, both plugin APIs, host features, and dependency
metadata. It rejects unsafe plugin archive paths, startup hooks, and wheel data
installs. A matching checksum establishes consistency with the trusted catalog,
not a sandbox or independent publisher signature. Plugins execute with YTL's
permissions. Package endpoints require bounded JSON, same-origin requests, an
Admin header and process-specific nonce; they accept catalog IDs/versions and
expected installed versions, never arbitrary URLs, paths, or pip arguments.

Advanced Admin's existing plugin panel displays available and installed packages,
versions, source links/paths, runtime state, release notes, compatibility reasons,
and Install/Update/Enable/Disable/Remove controls. Installation defaults to
disabled. Editable and unknown-origin installations cannot be updated or removed;
their enabled state can still be managed. Unlisted plugins remain manual.
The bundled catalog is merged with a cached copy refreshed explicitly from YTL's
fixed GitHub URL. Each refresh extends the effective catalog, including earlier
cached releases. A conflict or an oversized merged file leaves the previous
catalog intact. Release tooling previews additions against the bundle alone,
so local Admin history never enters a release. There are no automatic code updates.
Admin, preparation, activation and health checks require an installed plugin
to match both its ID and distribution name exactly once. A partial match or a
duplicate is a conflict, not an installation that can be managed.

The host repository is `bobfoss/YTLibrary`; plugin repository names use `YT-`
prefixes. Existing catalog repository/release URLs retain their original
lowercase spelling, which GitHub continues to serve after the case-only renames.
Keep those immutable records unchanged so existing cached catalogs remain
compatible. Distribution names, plugin IDs, and released artifact bytes are
unchanged by repository renaming.

`yt_library/plugin_installation.py` owns durable operation state and offline
application. Windows Admin launches `scripts/service.ps1 plugin -OperationId ID`
detached from the HTTP process. The existing global controller mutex covers the
entire operation, including contention with other chats and service actions:

1. Prepare while the old service remains online. Resolve core and all installed
   plugins' requirements/extras with every existing dependency version pinned.
   Validate the entire wheel-only report, including filenames, platform,
   unique distributions and the selected artifact, before downloading new
   dependencies from PyPI. The CLI dry run shares these checks but stops
   without these downloads. Never save temporary dependency URLs in the plan.
   Verify staged hashes.
   Include Subtitles' curl-cffi extra. Fetch the exact approved prior wheel before
   an update; refuse updates without a rollback artifact.
2. Retain the exact environment used for dependency resolution. Reject any
   change before preparation completes, when arming or before application.
   Reject stale installed selections, pause mutations and
   dispatch, then capture current queue intent and stop workers through the
   controller's existing graceful-stop path. Interrupted queue work remains queued.
3. Arm the operation and restart through the existing SCM-child replacement or
   direct-process path. The compatibility shim delegates to the CLI. Once
   parsing selects explicit or implicit `serve`, the CLI checks the launch
   and applies maintenance before importing the server, workers or plugin host.
   Reload the resulting settings before discovery, including on interrupted
   apply or rollback. Help, invalid commands and non-service jobs never apply.
   Revalidate the environment and staged hashes, disable the affected plugin, and
   run bounded offline pip with explicit arguments, no dependency resolution,
   and hash-required wheel installation.
4. Persist the requested activation state, boot normally, verify installed identity
   and service/plugin status, restore prior queue intent, and finalize the operation.
   The SCM supervisor needs no new protocol or privileged restart.

Progress survives page/service reloads in ignored `.plugin-manager/`. Admin
rejects overlapping actions and provides controller reconnection for interrupted
queued/prepared/verification phases. An interrupted applying phase is not replayed;
next startup disables the target and reports manual inspection required.
Only the current operation in its verification phase may finish successfully.
Do not change a replacement operation or overwrite a terminal outcome when
handling late commands. A failed service check does not imply rollback.
Controller failures retain normal service recovery information; `service.ps1 start`
can restore pending queue intent. Automatic maintenance currently requires Windows,
PowerShell 7, and the project's `.venv`; other platforms use manual installation.

Maintenance belongs to the **checkout**, not to a library. Only its standard
config, listener and effective service paths can manage packages, refresh
the catalog or reconnect the controller. Spelling the same values explicitly
is equivalent. Other launches can inspect the catalog but must stop before
plugin discovery if this checkout is armed or mid-apply. Never use a different
library's settings to apply a pending operation.

The scheduler, queue starts and HTTP writes observe the same checkout's
`prepared`, `armed` and `applying` pause. Reject new POST, PUT (including
notes and tags) and DELETE requests with HTTP 409 before reading the body
or changing data. Keep reads, queue stop, service restart and authenticated
package recovery available. Package actions keep their own same-origin,
token, installation and operation checks. Verification releases the pause
so queue intent can be restored before finalization.

Package inventory previews the effective path without creating files. Managed
installation records the path in YTL settings and can seed a new implicit file
from the verified wheel's `config_template` even before enabling the plugin.
Never replace an existing config, initialize an explicit path on behalf of a
plugin, or search for older defaults. [Pin old paths before rollout](README.md#pin-existing-plugin-data-before-upgrading).
Removal uninstalls only code, never plugin databases/configuration or shared
dependencies.
Core does not open plugin databases. Serve explicit browser and plugin assets;
the filesystem fallback for GET and HEAD accepts only regular raster images
directly in [configured thumbnail directories](#library-paths-and-cli-dispatch).
Never serve directory listings, operation state or plugin data.

A failed replacement may reinstall the prior wheel before activation; new
dependencies are conservatively retained. No plugin database has been opened by
the new code at that point. Startup/health failure is reported without pretending
that package rollback can undo a plugin database migration. Inspect runtime status
and disable a faulty plugin; explicit data recovery remains plugin-owned.

Maintainer builds need `build`; runtime validation needs `packaging`. All outbound
downloads/resolution honor the configured proxy. pip 26.2's SOCKS compatibility
workaround uses documented certifi-only mode, never disabled certificate checking.
Lifecycle checks use disposable environments, generic failure fixtures, and
published package installs without replacing editable development checkouts.

### Python plugin object

The entry-point factory takes no arguments and returns one object. A minimal
backend-only implementation is:

```python
from __future__ import annotations

from typing import Any


class ExamplePlugin:
    plugin_id = "example"
    plugin_name = "YT Example"
    plugin_version = "0.1.0"
    plugin_api_version = 2
    capabilities = frozenset({"example_status"})
    browser_assets: tuple[dict[str, str], ...] = ()

    def __init__(self) -> None:
        self._ready = False

    def start(self, context: Any) -> None:
        self._config_path = context.resolve_path(context.plugin_config["config"])
        self._ready = True

    def status(self) -> dict[str, Any]:
        return {"state": "ready" if self._ready else "stopped"}

    def handle_api(
        self,
        method: str,
        path: str,
        query: dict[str, list[str]],
    ) -> tuple[int, Any] | None:
        if method == "GET" and path == "status":
            return 200, self.status()
        return None

    def shutdown(self) -> None:
        self._ready = False


def create_plugin() -> ExamplePlugin:
    return ExamplePlugin()
```

A complete plugin should provide the following metadata and methods. The host
strictly validates `plugin_id` and `plugin_api_version`; the explicit name,
version, capabilities, API handler, and shutdown method keep status, browser
assets, and failure behavior predictable rather than relying on host fallbacks:

- `plugin_id`: exact entry-point/config ID.
- `plugin_name`: user-facing name.
- `plugin_version`: plugin release string. It is also used to cache-bust browser
  asset URLs.
- `plugin_api_version`: currently exactly `2`.
- `capabilities`: iterable of strings advertised at the top level of plugin
  status. Browser features should declare and check a capability rather than
  infer support from the plugin name.
- `start(context)`: validate plugin-owned configuration and initialize bounded
  resources. Do not start an untracked background loop here.
- `status()`: return a JSON object. Return `state: "ready"` only when advertised
  features are usable. This method is called by browser bootstrap and frequent
  Admin polling, so it must not scan a large database.
- `handle_api(method, path, query)`: return `(HTTP status, JSON-serializable
  payload)` or `None` for an unknown route.
- `shutdown()`: close plugin-owned resources and make future accidental calls
  harmless.

Optional features add `browser_assets` and `handle_browser_asset`,
`filter_videos`, `project_videos`, `project_playlist_groups`,
`project_channel_groups`, or the worker
methods described below. A plugin can avoid importing YTL at runtime by using
`Any` or plugin-owned typing protocols for host contexts. The dependency
direction remains plugin to host; YTL must never import the plugin package
directly.

### Namespaced backend HTTP API

The current generic HTTP surfaces are:

- `GET /api/plugins` returns all configured plugin status records.
- `GET /api/plugins/{plugin_id}/{path}` delegates to `handle_api`.
- `POST /api/plugins/{plugin_id}/{path}` delegates a bounded JSON object to
  `handle_api_request`.
- `GET /plugins/{plugin_id}/assets/{path}` delegates declared browser assets.
- `/api/bootstrap` and `/api/admin/status` include the same generic plugin
  status records.

`path` has no leading slash. Query parameters come from
`urllib.parse.parse_qs`, so every present parameter maps to a list of strings.
The plugin should parse, validate, and bound every parameter, explicitly cap
pagination and batch IDs, and return 400 for invalid input. Query values are
URL-decoded, but plugins should explicitly use `urllib.parse.unquote` for
dynamic route segments. Returning `None` produces 404. Plugin exceptions are
contained and returned as 503 without taking down the request handler.
Status and route data must encode as UTF-8 JSON, including nested values.
The host rejects nonfinite numbers and invalid text before dispatching JSON
mutations. An invalid plugin response returns 503; this does not imply the
operation was rolled back. The host never automatically replays it.

JSON mutations require the `plugin_json_mutations_v1` host feature. They are
same-origin `application/json` POST requests with an object body capped at 64
KiB. The browser host exposes them as `postJson(path, body, params)`. Plugins
implement `handle_api_request(method, path, query, body)` without changing the
legacy GET-only `handle_api` signature. Use this synchronous primitive only for
bounded local mutations such as saving preferences or short interactive
messages. Long-running operations remain in the host-owned worker queue.

The `youtube_watch_session_v1` feature adds
`context.youtube_video_session(video_id)`. The returned video-bound session
provides parsed watch-page initial data and an allowlisted `request_json`
transport for `get_panel`. YTL owns cookies, proxy policy, authentication
headers, request pacing, body limits, and serialization. Plugins must keep
server-issued commands in memory, must not log or persist them, and must not
automatically retry a command whose delivery is uncertain.

`youtube_account_identity_v1` adds `context.youtube_account_identity()`, returning
only `channel_id` and UTC `checked_at` for the active YouTube cookie account.
The library runtime owns a single lazy lookup and gives the host its callable.
All providers in that runtime share the observation; a provider never needs
to locate credentials, pick an account or implement its own identity cache.
The observed channel is not an enrolled owner or a routing ID.
The host fetches the authenticated account settings page through its configured
proxy and pacer, and accepts only its channel-settings avatar identity. Lookup
is lazy, serialized, and cached for 15 minutes (failed lookups for one minute);
cookie content, configured path, or proxy changes invalidate the cache. The
cookie fingerprint is rechecked after verification, so an account change during
a request cannot populate the cache. Missing cookies clear prior identity. A missing, signed-out, or
unrecognized account raises an error instead of retaining stale identity.
This service does not use OAuth or expose authentication material to plugins.

### Browser assets and browser API version 2

The `unified_search_cards_v1` host feature lets video-bound plugin cards join
native search ordering and pagination. Browser plugins opt in with
`search.serverResults: true`; the host requests these through `result_plugin`
only for nonblank queries with the video's present facet and Search in field
enabled. The Python `search_result_descriptors(query)` method returns lightweight
mappings with unique `id`, `video_id`, `title`, UTC `newest_at`/`oldest_at`, and
nullable nonnegative integer `like_count`. Missing dates remain empty. Descriptors
are bounded by the common plugin task limit, and video filters apply to the
associated source videos. Core merges descriptors into the common ordering before
pagination and calls `hydrate_search_results(ids, query)` only for that page;
it must return a mapping from requested IDs to plugin-owned card payloads.
The query layer does not import a provider package or read its schema.
For grouped matches the host instead calls the provider's
[playable excerpt hook](#search-facets-cards-and-virtual-videos) for the
selected page. Do not emit a second card for the same evidence.

`standalone_search_cards_v1` extends that ordering and hydration pipeline to
independent collections. Browser providers declare `search.serverCollectionResults`
and may opt into blank Search via `fetchEmptyQuery`. The host sends
`standalone_result_plugin` and the provider's filter snapshot. The Python method
`standalone_search_result_descriptors(query, *, filters=None)` returns
`descriptors` and stable `filterCounts`. Descriptors may omit `video_id` and
provide a positive `feed_ordinal` to retain the source order of undated entries.
Native video filters do not govern standalone cards. The host sorts the combined
results before pagination and uses the existing `hydrate_search_results` method.
An optional `history_event_id` identifies the provider-local occurrence returned by
`history_occurrences`. If History matches it to the latest event shown on an
eligible provider-only canonical card, Search shows the canonical card once.
An optional positive `play_count` identifies a track summary. Search ranks it
using the provider's latest listen and play count. When a canonical candidate
belongs exclusively to that provider, the summary replaces it, retaining the
canonical metadata for exact listens.

The additive `plugin_search_filters_v1` feature supports plugin-owned boolean
search options. Python plugins declare `search_filter_keys`; opted-in methods
`filter_videos`, `search_result_descriptors`, and `hydrate_search_results` accept
the optional keyword `filters`. Legacy calls retain their original signatures.
The HTTP parameter `plugin_filters_<plugin-id>` is a JSON boolean mapping,
validated and forwarded unchanged through matching and page hydration.
Browser `search.filters` entries declare `key`, `label`, unique `hashParam`, and
namespaced `disabledPreferenceKey` (`plugins.<id>.*`). They default checked,
render inside their plugin's sidebar facet, and persist in preferences and URLs.
Collection pages mount only their provider's options directly below its navigation
link inside the declared sidebar section (or Meta by default);
native filters remain hidden. Nested options use the host's shared tree:
a presence-branch toggle also changes its child
selections in that search. Direct option edits update saved preferences;
navigating away from a search does not save its cascaded selections.
Nested options follow their parent facet's count-loading state;
they remain available when search reports that counts are unavailable.
Generated Search URLs omit these text-matching options when the query is blank;
saved preferences still restore them, and existing explicit URL options still
override preferences. Nonblank global searches and collection URLs retain the
options. Scoped Search links, including playlist and channel video searches,
omit standalone providers and options outside the current category. Omit an
applicable provider's all-checked options only when saved preferences would
restore that selection. Keep the complete set for a restriction or an override.
Apply the same rule to incoming scoped links and generated URLs. API requests
still carry the effective filter values.
With `browser_collection_filter_groups_v1`, options may declare a `group` label.
Collections may return `filterCounts`, keyed by option key. Use the same
unit as the collection (for example, distinct tracks, not listen occurrences).
Counts remain visible during refresh; the provider owns query matching and
stable counts independent of filter selection.
Video providers may also declare browser `search.fetchFilterCounts({query}, host)`
for collection counts and a Python `video_search_option_memberships(query)`
method mapping declared option keys to video IDs. For video facets, the host
counts those memberships with an empty provider query against the native search
candidate population, without applying the provider's selected options.
Requests are separate from
results and responses for old queries or views are discarded. A null count
means unavailable, not zero; it never makes complete results incomplete.
Option-aware providers may implement `restrict_video_filter(video_ids, *, filters)`
to narrow an explicit positive video facet selection (including blank queries).
The host validates the returned subset and applies it to every video match,
including native matches. The unrestricted presence memberships and negative
facet are unchanged. A failure to apply the explicit restriction fails closed.
`collection.fetch` also receives a `filters` snapshot in its request object;
the plugin maps these to its collection API. Native collection filters remain
hidden, and provider options do not introduce another sort or Meta section.
`browser_collection_item_details_v1` lets a collection opt into an item route
with `browser_collection.item_details` and `collection.itemDetail.fetch` and
`render` callbacks. The host serves `/<collection>/<item-id>`, provides local
item links, and exposes the shared video detail card and canonical video reader.
The provider owns item lookup, provider-specific history and outbound URLs.
The shared card helpers accept `externalLabel` and optional `externalIconHtml`
alongside `externalUrl`. A collection can register the same label and static
SVG on `collection.itemDetail` for History and Search cards linking to its
provider URL. Native YouTube links retain the default external arrow.
`browser_result_filter_groups_v1` extends the same options to standalone home
Search providers. Prefer `search.serverCollectionResults` and
`standalone_search_cards_v1` when results participate in global sorting.
Browser-only providers receive `sort`, `filters`, query and pagination in
`search.fetch`. Both routes can supply stable `filterCounts` and opt into
blank queries with `fetchEmptyQuery`. Use the same provider query and option
keys for a collection and its equivalent Search results.
Grouped options use the same `searchFacetHtml` and `metaFilterChildrenHtml`
renderers as native facets, including collapsed branches, tri-state group
selection, zero-count hiding and stable saved expansion state. Standalone plugin
categories reuse the native category tree; ungrouped provider options stay flat.

`partial_video_search_v1` lets `filter_videos` return a nonempty `search_error`
alongside authoritative `video_ids` and empty `search_match_ids`. This means
presence is known but matching is unavailable; provider policy and explanations
remain plugin-owned. Global search retains valid presence constraints, skips
that provider's result descriptors, and continues native and other providers.
A wholly failed optional video provider is omitted. If its explicit include or
exclude constraint cannot be established, search instead returns 503 with an
explanation; it never ignores that constraint. Scoped playlist and channel
video searches also retain valid native matches on optional failure, but
explicit restrictions that cannot be resolved still fail closed.
Descriptor and hydration failures are also reported through
`pluginErrors`, `resultsIncomplete`, `countsAreExact: false`, and
`totalIsExact: false`. Counts describe only the available subset, not a complete
answer. Return UTF-8 text and JSON-compatible values, including all nested
fields on hydrated items and excerpts. The host snapshots visible provider
data before composing the response. An iterator that raises partway through
is a failed contribution, not an authoritative prefix. The browser
qualifies totals/pagination, marks filter counts unknown,
does not cache partial responses/counts, and preserves query/controls for
Refresh or an explicit filter change. Failed searches clear stale result cards.

Optional browser `search.prepareResults(items, host)` hydrates cached profile or
video presentation data for the selected page. `search.sortOptions` may contribute
`{value: 'most_liked', label: 'Most liked'}` to the main dropdown when the plugin
has matches anywhere in the filtered result set, including on later pages.
Known like counts sort descending; results without counts follow. If this option
becomes unavailable, the view falls back to its normal default ordering. Sort
preferences and URL state use the existing shared search controls. Legacy
standalone `search.fetch` plugins retain their previous behavior.

A plugin declares assets as dictionaries containing `path` and `type`:

```python
from pathlib import Path

browser_assets = (
    {"path": "browser.css", "type": "style"},
    {"path": "browser.js", "type": "script"},
)

def handle_browser_asset(self, path: str) -> tuple[str, bytes]:
    content_types = {
        "browser.css": "text/css; charset=utf-8",
        "browser.js": "text/javascript; charset=utf-8",
    }
    return content_types[path], Path(__file__).with_name(path).read_bytes()
```

Asset types are only `style` and `script`. Paths must start with an alphanumeric
character, contain only letters, digits, `.`, `_`, `/`, or `-`, and may not
contain a `..` segment. Only declared exact paths are served. Bodies may be
bytes or text. YTL sends `no-cache`, and appends `plugin_version` to asset URLs
for cache busting.

Assets load only when the plugin is enabled, its effective state is `ready`,
and the asset declaration validates. Plugin scripts run in the YTL page and are
therefore trusted local code. They must namespace their CSS classes, avoid
unnecessary globals, tolerate missing DOM elements, and contain their own
failures. Plugin CSS and JavaScript belong in the plugin package, not YTL's
templates.

The browser script registers synchronously when loaded:

```javascript
(() => {
  'use strict';
  const api = window.YTLibraryBrowserPlugins;
  if (!api || api.apiVersion !== 2) return;

  api.register({
    id: 'example',
    videoDetail: {
      capability: 'example_detail',
      render: async (videoId, host) => {
        if (!host.supports('example_detail')) return null;
        const payload = await host.requestJson(
          `videos/${encodeURIComponent(videoId)}`,
        );
        const panel = document.createElement('article');
        panel.className = 'card example-panel';
        panel.textContent = String(payload.summary || '');
        return panel;
      },
    },
    clipDetail: {
      capability: 'example_detail',
      render: async (clip, host) => {
        if (!host.supports('example_detail')) return null;
        const panel = document.createElement('article');
        panel.className = 'card example-panel';
        panel.textContent = `${clip.source_video_id}: ${clip.start_ms}-${clip.end_ms}`;
        return panel;
      },
    },
  });
})();
```

The registered `id` must equal the backend plugin ID. Duplicate or invalid IDs
are rejected. A browser feature should name a backend capability; the host
enables it only when the plugin is enabled, ready, and advertises that
capability.

Use the browser host for plugin API requests rather than raw `fetch`. The
host supplies the same document routing checks as native views.
The browser `host` object passed to extension functions contains:

- `pluginId`: current plugin ID.
- `status`: current generic status record, including `pluginStatus`.
- `supports(capability)`: readiness and capability check.
- `requestJson(path, params)`: namespaced GET request to the plugin. Scalar or
  array values become query parameters; non-2xx responses throw.
- `postJson(path, body, params)`: feature-gated namespaced JSON POST request.
  The body must be an object; non-2xx responses throw.
- `libraryVideos(videoIds)`: bounded lookup of canonical YTL video summaries;
  the host batches requests in groups of 100 and returns a `Map` keyed by ID.
- `libraryChannels(channelIds)`: bounded lookup of canonical YTL channel rows;
  the host batches requests in groups of 100 and returns a `Map` keyed by ID.
- `libraryVideoDetail(videoId)`: canonical detail lookup; a missing video
  returns `null`. Use batch lookup for lists.
- `refreshSearch()`: invalidate the Search cache and render page one.
- `enqueueWorker(processId)`: enqueue a declared process for this plugin.
- `ui.createSearchVideoCard(video, options)`, `ui.createVideoCard(options)`
  and `ui.createVideoDetailCard(video, options)`: shared card construction.
- `ui.playbackRowsHtml(video, dateLabel)` and `ui.watchedLineHtml(video, terms, dateLabel)`:
  shared activity rows and single-line formatting.
- `ui.watchSparklineHtml(video)` renders the shared chart from `watch_dates`
  and `listen_dates`. Pass one calendar date per dated occurrence, including
  repeats. Set `is_listen` on a primary listen row to identify its symbol.
  `ui.createVideoDetailCard` uses these same fields for the all-time timeline.
- `ui.formatTime(value)` and `ui.dateKey(value)`: shared display timezone.
- `ui.offerEarlierRows(container, start, pageSize, fetchRows)`: prepend earlier
  detail rows on demand, with retry. Supply `fetchRows(offset, limit)`.
- `ui.escapeHtml(value)`, `ui.localVideoHref(videoId)`,
  `ui.localChannelHref(channelId)` and `ui.localCollectionItemHref(itemId)`.
- `ui.searchHighlight.textHtml(text, query)`: escaped full text with matches.
- `ui.searchHighlight.excerptHtml(text, query, options)`: escaped excerpt
  centered on the first match; `before` and `after` are optional lengths.
- `ui.searchHighlight.snippetHtml(snippet)`: escapes everything and restores
  only literal `<mark>`/`</mark>` delimiters as YTL search-highlight markup.
- `ui.searchHighlight.hitHtml(hit)` and `ui.searchHighlight.apply(node, hit)`:
  render structured evidence using the same escaped text and themed markup as
  native cards. Use these for search excerpts and highlighted detail text.

Shared video cards accept a cached `thumbnailPath` and an optional HTTPS
`thumbnailUrl` fallback. The cached image takes precedence; remote artwork uses
lazy loading and no referrer. `thumbnailPlaceholder` reserves an empty image area
for occurrence layouts. Plugins using this option require
`browser_video_card_artwork_v1` (browser feature `videoCardArtwork: 1`). Search,
History and plugin adapters pass options to this renderer rather than building
their own thumbnail DOM. Provider metadata uses the same canonical-first
fallback helper for distinct Search results and History occurrences.

Use `textContent` for ordinary plugin data. When markup is required, use host
escaping and highlighting helpers. Never insert an untrusted API string through
raw `innerHTML`.

### Native entity-card extensions

Browser API version 2 includes the `entityCards` feature. Plugins should
feature-detect it with `api.features?.entityCards === 1`.

`entityCards` decorates native cards without requiring the plugin to implement
search. It is capability-gated and supports the canonical native kinds
`video`, `clip`, `playlist`, and `channel`:

```javascript
(() => {
  'use strict';
  const api = window.YTLibraryBrowserPlugins;
  if (!api || api.apiVersion !== 2 || api.features?.entityCards !== 1) return;

  api.register({
    id: 'example',
    entityCards: {
      capability: 'example_cards',
      kinds: ['video', 'clip'],
      prepare: async (entities, host, context) => {
        const ids = entities.map(entity => entity.id);
        return host.requestJson('card-summaries', {
          id: ids,
          view: context.view,
        });
      },
      render: (entity, preparedState, _host, context) => {
        const summary = preparedState?.summaries?.[entity.id];
        if (!summary) return null;
        const action = document.createElement('button');
        action.type = 'button';
        action.textContent = String(summary.actionLabel || 'Open');
        action.dataset.view = context.view;
        const metadata = document.createElement('span');
        metadata.textContent = String(summary.label || '');
        return {
          actions: [action],
          primaryMetadata: [],
          secondaryMetadata: [metadata],
        };
      },
    },
  });
})();
```

Each descriptor is a frozen `{kind, id, item}` object. `id` is the canonical
YT Library identity (`video_id`, `clip_id`, `playlist_id`, or `channel_id`), and
`item` is the bounded read model already used to render that card. Cards without
a canonical ID are not offered to extensions. `context` is a frozen
`{view, layout}` object. Current views include `search`, `playlist`, `history`,
`channel-history`, `channel-playlisted-videos`, `channel-playlists`,
`video-detail`, and `clip-detail`; layout is `grid`, `compact`, or `detailed`
where the view supports it. Channel details separate playlist-member videos
from playlists owned by that channel, with independent tab URLs and layout
preferences for both collections. Inactive native tab counts request the
first row through the same reader as the active tab. Playlisted videos
uses the saved playlist visibility preferences, not temporary choices on
the last playlist. Its cached count includes that visibility. Channel-wide
Search is separate from these tabs, including when only a filter is active.
Plugin tabs supply their own count and paged loader.

The host deduplicates descriptors by kind and ID, then calls `prepare` at most
once per plugin for the rendered batch. A repeated history occurrence is still
rendered separately, but it does not cause another preparation request. Do all
bounded I/O in `prepare`; `render` must return synchronously with `actions`,
`primaryMetadata`, and `secondaryMetadata` arrays containing plugin-owned
`HTMLElement` instances, or return `null`. Actions are placed beside native
title actions. Primary metadata is placed with the card's principal status
facts, including video availability. Secondary metadata follows later native
facts such as uploader category and precedes native descriptions and source
lists. Omitted arrays are treated as empty.

Plugins compose in browser registration order. The host wraps contributions by
plugin ID, replaces a plugin's previous contribution on re-decoration, contains
preparation and per-card rendering failures, and rejects stale asynchronous
work after navigation. Readiness and the declared capability are checked before
preparation, so disabled, unavailable, and capability-missing plugins do not
decorate. One plugin's asset, preparation, or rendering failure does not block
native cards or another plugin.

Search-match presentation is intentionally separate from entity decoration and
uses the structured `search.resultPresentation` contract below. Plugins do not
receive native card elements and must not query or mutate host card DOM.
`videoDetail: {capability, render}` panels also remain independent.

### Search, facets, cards, and virtual videos

There are two browser search patterns. Choose one deliberately.

The preferred pattern for data associated with host entities is an entity
facet. `videoFacet` keeps a result as a canonical YTL video; `clipFacet` does
the same for clips while allowing plugin presence and bounded text matches to
participate in the host query:

```javascript
api.register({
  id: 'example',
  search: {
    capability: 'example_search',
    label: 'Example data',
    searchField: {
      key: 'example',
      label: 'Example data',
      defaultEnabled: true,
      appliesToKinds: ['videos', 'clips'],
    },
    videoFacet: {
      presentLabel: 'has example data',
      absentLabel: 'no example data',
      presentHashParam: 'with-example',
      absentHashParam: 'without-example',
    },
    clipFacet: {
      presentLabel: 'has example data',
      absentLabel: 'no example data',
      presentHashParam: 'clips-with-example',
      absentHashParam: 'clips-without-example',
    },
    catalogCount: status => Number(status?.pluginStatus?.itemCount || 0),
    resultPresentation: {
      kinds: ['video', 'clip'],
      prepare: async (results, host, {query}) => {
        const ids = results
          .filter(result => result.pluginSearchMatches.includes('example'))
          .map(result => result.id);
        return host.requestJson('matches', {q: query, id: ids});
      },
      render: (result, prepared, host) => {
        const match = prepared?.matches?.[result.id];
        if (!match) return null;
        const summary = document.createElement('div');
        summary.className = 'description example-match';
        summary.innerHTML = host.ui.searchHighlight.snippetHtml(match.snippet);
        return {kindLabel: 'Example match', summary};
      },
    },
  },
});
```

`searchField` adds a checkbox under **Search in**. Its key follows the plugin ID
syntax and must be unique. `defaultEnabled: false` starts the field unchecked
on fresh searches and scoped lists. Explicit `in` URL selections override defaults
and survive reloads, including when every field is checked.
Use `homeDefaultEnabled` to override the default only on broad home Search.
An optional nonempty `appliesToKinds` array limits
the field to matching result-kind identifiers. The host hides and disables the
field when a scoped path selects another kind, or when broad Search has none of
its applicable kinds selected; its checked state is retained so returning to an
applicable kind restores the prior choice. Omit `appliesToKinds` for a field
that applies everywhere. `videoFacet` and `clipFacet` add independent facets
under the corresponding Videos or Clips filter root, with independently
selectable present and absent values. Both
are enabled on a fresh search by default, so simply installing a plugin does
not narrow the core video set. Optional
`presentDisabledPreferenceKey`/`absentDisabledPreferenceKey` values may make
those disabled states persist; omit them when the facet should reset on reload.
Saved keys must follow YTL's plugin preference namespaces:
`plugins.{plugin_id}.search` or
`plugins.{plugin_id}.filters.{lowercase_key}`. A separate, non-facet plugin
search kind starts disabled unless its valid `preferenceKey` is enabled in YTL
filter preferences or it declares `search.defaultEnabled: true`. Explicit
URL selections override these defaults. When a standalone History provider
is excluded, `exclude_history_plugin` omits its exclusively classified canonical
videos before Search counts and paging. Scoped Videos uses the same mechanism.
This does not remove underlying watch records.

The matching backend method is:

```python
def filter_videos(self, query: str) -> dict[str, object]:
    return {
        "video_ids": all_video_ids_with_plugin_data,
        "search_match_ids": matching_video_ids if query.strip() else (),
    }

def filter_clips(self, query: str, clips: tuple[dict[str, object], ...]) -> dict[str, object]:
    return {
        "clip_ids": clip_ids_with_plugin_data,
        "search_match_ids": matching_clip_ids if query.strip() else (),
    }
```

The host supplies `filter_clips` only valid descriptors containing `clip_id`,
`source_video_id`, `start_ms`, and `end_ms`. A known start of zero is valid.
Missing bounds stay unknown; neither Search nor detail may invent a start
to construct an interval or display a duration. Require a nonnegative start
and a later end for both. Plugins that index source-video
content must apply those bounds before returning a clip search match. A source
match outside the requested interval is not a clip match. The plugin may keep
one source-owned payload and reuse it for every referencing clip; the host does
not require clip-local duplication.

Both values must be iterable collections of nonempty IDs, not strings or
mappings. `search_match_ids` must be a subset of `video_ids`. The host may call
this for facet membership with an empty query, for text matching with the
current query, or both. Cache the complete membership behind a cheap plugin
revision and use an index for query matches. Returning hundreds of thousands of
IDs is supported, but building them by scanning large text or relational tables
on every search is not.

The host applies the returned sets to its normal search model, preserves native
availability/reaction/completion/membership filtering, computes stable present
and absent facet counts, and annotates page results with:

- `result.pluginFacets[plugin_id]`: whether the video or clip has plugin data.
- `result.pluginSearchMatches`: plugin IDs whose text matched the query.

Browser API version 2 advertises
`api.features?.searchResultPresentations === 1`. A
`search.resultPresentation` definition declares a nonempty unique `kinds`
array, an optional asynchronous `prepare(results, host, context)`, and a
required synchronous `render(result, preparedState, host, context)`. Search
result descriptors are frozen
`{kind, id, item, pluginFacets, pluginSearchMatches}` objects. The context
contains the current `query`.

The host calls `prepare` once per plugin and rendered page, then calls `render`
for each applicable native result. `render` returns `null` or an object with an
optional `kindLabel` string and optional plugin-owned `summary` HTMLElement.
The first label contribution wins and summaries compose in browser registration
order. A contributed summary replaces the native description without changing
the canonical entity represented by the card. Preparation and rendering
failures are isolated and surfaced with the other plugin-search warnings.
Plugins perform all I/O in `prepare`, create a distinct summary element per
result, and use the host highlighting helpers for marked snippets. There is no
imperative native-card decoration hook.

Scoped playlist searches preserve `pluginSearchMatches` and reuse native-card
presentations. Nonblank channel searches request video results from
`/api/search` with `video_channel_id`. Core checks the source video's channel
and active filters, then counts, sorts and paginates distinct videos. The
compatible host features are `grouped_channel_search_v1` and
`playable_search_matches_v1`. Providers
may supply `channel_search_video_ids(query, *, video_ids)` to avoid loading
metadata during matching. Existing scoped descriptors also supply eligible IDs.
Core calls `playable_search_lines(video_ids, query)` once per provider for
matching playables on the page, passing the same declared author filters.
Providers match by YouTube ID through their existing descriptors or scoped match
IDs. Core still accepts the legacy `channel_search_lines` hook and exposes its
results under the existing `channelMatches` response key. Each line has
a plugin-owned stable `target`, a marked `snippet`, and optional `offsetMs` and
`label`. With `search_hit_segments_v1` (browser feature `searchHitSegments: 1`),
return a provider-defined `field` and `segments` such as
`[{"text":"At the "},{"text":"Café","match":true}]` for precise matches.
For SQLite FTS, a provider can supply `markedText` delimited by U+FDD0 and
U+FDD1 instead. The host normalizes either to plain text and match flags. The
legacy snippet remains accepted for existing providers. Standalone result
items can carry a `searchHits` array. Providers that declare
`standalone_search_fields` can implement
`hydrate_standalone_search_results(ids, query, *, search_fields, **filters)` to
receive the same supported fields used for result selection. Use the stable
target to identify a comment, message, or cue when opening its detail panel.
Omni-search requests the same grouping with `group_video_matches=1`.
It reuses global descriptors and video match sets, keeping independent entities
and providers without either excerpt hook on their existing paths. For Most
liked, a grouped video uses the largest like count among its matching results.
Video and track results representing the same YouTube ID share a card.
Mixed activity keeps separately formatted watch and listen dates and counts.
Omni-search labels a shared card Music if it has any listens, regardless of
watch count. A provider can mark history occurrences with `is_listen: true`
so this label also applies when only video fields or panel content match.
This evidence respects provider exclusion and does not add search matches,
change facet counts or redirect video links.
Date sorting uses the later of those dates before pagination.
Distinct clips retain their clip IDs and detail destinations. Their optional
source watch metadata explicitly refers to the source video.

The base card positions consolidated matches after the description. Compact and
grid show one and three lines per type with an overflow indicator. Detailed
shows all. The video URL carries the query, native fields,
panel and optional target. After mounting, core calls the selected provider's
`videoDetail.revealMatch(panel, context, host)` with current matches. Providers
reveal the normal context and return the element to scroll to. A plugin can
also supply `search.renderContent(item, host)` for its standalone cards. Core
batches parent video metadata, renders the shared header and applies decorators.

The second pattern is an independent result type. Use it only when the result
is not best represented by an existing entity. For global ordering, use the
[server descriptor contract](#browser-assets-and-browser-api-version-2).
The browser-only alternative is for independently ordered results. Omit both
`videoFacet` and `clipFacet`, implement
`search.fetch({query, limit, offset, sort, filters}, host)`, and return:

```javascript
{
  total: 123,
  totalIsExact: true,
  results: [/* bounded plugin-owned result objects */],
}
```

Implement `search.renderResult(item, host)` to return an `HTMLElement`.
`fetchEmptyQuery: true` opts into empty-query fetches. `preferenceKey` can make
the separate search kind an opt-in saved filter. The host composes plugin and
core pagination, surfaces request failures without failing core search, and
uses `catalogCount` for unloaded counts. The plugin owns the ordering within
its separate result page. Host sort selection remains authoritative for native
entity results.

Standalone providers that support the host's text fields may declare a
`standalone_search_fields` set and accept a `search_fields` keyword in
`standalone_search_result_descriptors`. The host passes the intersection of the
provider's fields and the active Search in controls. Titles covers item titles,
IDs covers identifiers, and Channels covers channel and creator names and aliases.

A plugin may combine `videoFacet` with `separateResults: true` and the same
`fetch`/`renderResult` contract (`video_facet_result_cards_v1`). Its selector
stays nested under Videos; separate cards are fetched only while Videos and
the facet's present child are enabled. Its Search in field should apply to
`videos`. `filter_videos` supplies presence and search matches for shared native
filters and counts. Separate result cards are not a requirement to duplicate
a grouped playable: when a provider supplies a supported excerpt hook, the
grouped search path uses that contribution on the matching playable instead.

A video-oriented plugin may expose read-only virtual videos for IDs absent from
YTL:

```python
def project_videos(self, requested_video_ids: frozenset[str]):
    return [
        {"video_id": video_id, "title": title_snapshot}
        for video_id in requested_video_ids
        if video_id in self_catalog
    ]
```

The response must be an iterable of unique objects containing a requested,
nonempty `video_id` and optional `title`. Returning an unrequested or duplicate
ID is a contract error. YTL combines projections from ready plugins, renders a
virtual video with an unknown availability and `Not in library` badge, and may
use it for search or `/api/videos/{video_id}` detail fallback. It never inserts
or hydrates that projection into the YTL database.

`videoDetail: {capability, render}` adds a lazy plugin-owned panel to video
detail. `render(videoId, host)` returns an `HTMLElement` or `null`. Failures are
contained so the core detail card remains usable.

`clipDetail: {capability, render}` is the corresponding clip-detail surface.
`render(clip, host)` receives the host clip read model, including `clip_id`,
`source_video_id`, `start_ms`, and `end_ms`, and returns an `HTMLElement` or
`null`. A plugin that stores source-video data should keep the clip identity and
bounds in YTL, then use this descriptor to request only the bounded plugin data;
it should not duplicate or hydrate the source video into the host database.

Browser API version 2 also advertises `features.channelVideoTabs === 1`.
`channelVideoTabs` lets a plugin contribute a paginated native-video tab to
channel detail without giving the plugin access to YTL's database:

```javascript
channelVideoTabs: [{
  id: 'example-videos',
  label: 'Example videos',
  capability: 'example_channel_videos',
  emptyMessage: 'No example videos match this channel.',
  count: async (channel, host) => {
    const payload = await host.requestJson(`channels/${channel.channel_id}`, { limit: 1 });
    return payload.total;
  },
  load: async (channel, host, { limit, offset }) => {
    const payload = await host.requestJson(
      `channels/${channel.channel_id}`,
      { limit, offset },
    );
    return {
      videoIds: payload.videoIds,
      total: payload.total,
      limit: payload.limit,
      offset: payload.offset,
    };
  },
}]
```

Tab IDs are plugin-local lowercase slugs. The host namespaces them in the URL,
isolates count and load failures, hydrates returned IDs through bounded canonical
video lookups, renders normal YTL cards, applies entity-card decorators, and
owns pagination and layout. Missing canonical videos are omitted rather than
being inserted or inferred by the plugin.

For both detail surfaces, return a lightweight panel shell during initial
render. Fetch large data only when the user expands or requests it, paginate
it, and avoid loading full transcripts or other large payloads before that.

### Navigation-group projections

A ready plugin advertising `playlist_groups` must implement
`project_playlist_groups()` and return one bounded current-state projection:

```python
{
    "revision": "optional-plugin-revision",
    "groups": [
        {
            "group_key": "local-key",
            "name": "Group name",
            "parent_key": None,
            "position": 0,
            "icon": None,
        }
    ],
    "memberships": [
        {"group_key": "local-key", "playlist_id": "PL...", "position": 0}
    ],
}
```

The host accepts at most 10,000 groups and 250,000 memberships, requires unique
group keys and group/playlist pairs, validates a cycle-free parent hierarchy,
and rejects invalid projections as a contained plugin error. It namespaces keys
as `plugin:<plugin_id>:<local-key>` so plugin and native groups cannot collide.
Names, keys, optional icons, and revision markers are length-bounded.

A plugin may mark exactly one group in a projection with
`"include_unmatched": True`. That group must not declare explicit memberships.
When YTL supplies its bounded set of canonical identifiers to the projection,
the generic host derives memberships for identifiers absent from every explicit
group in that plugin projection. The plugin owns the group key, name, and rule;
the host owns only validation and set resolution. Without a canonical identifier
set, no derived memberships are emitted.

`/api/bootstrap` merges valid projected groups with native groups and retains
memberships only for playlist IDs already present in YTL. Selecting a projected
group resolves its descendants and passes the resulting explicit playlist-ID
set through the normal playlist search model. Missing playlist IDs are not
inserted into YTL, and the plugin never receives a YTL database connection.
Projection failures appear in bootstrap diagnostics without preventing native
navigation or search.

The parallel `channel_groups` capability requires `project_channel_groups()`
with the same group shape and memberships containing `channel_id` instead of
`playlist_id`. The host namespaces these keys as
`plugin-channel:<plugin_id>:<local-key>`, retains memberships only for canonical
channels already present in YTL, and renders the complete validated hierarchy
under Channels. Selecting a group includes all descendants and filters the
normal channel search model through an explicit channel-ID set. Unknown channel
references remain plugin-owned and never create YTL rows.

Native and projected navigation hierarchies share one disclosure model. Parent
rows expose a separate accessible toggle, while the group label remains the
search action. Count-free plugin container labels are not search actions, so
both the container label and its adjacent chevron operate the same disclosure
node. Only collapsed node IDs are saved in config, so new groups are expanded
by default and no plugin-specific state enters the core contract.

### Optional History Occurrences

`history_occurrences_v1` lets an enabled plugin implement `history_occurrences()`.
Return at most 250,000 events with stable, unique, nonempty `id` values.
Supply `video_id` when known; an absent ID must not be invented. Optional
fields include UTC `watched_at`, date-only `watch_date`, shared Google
`activity_id`, `is_listen`, `title`, `channel`, `duration`, HTTPS
`url`/`thumbnail_url`, `label`, `action` and the raw `played_label`.
This is a read-only projection, not an import.
The host validates each provider atomically and reports provider errors alongside
remaining History data. Disabling a plugin removes its contribution.

For video details, the optional `video_listen_occurrences_v1` hook
`video_listen_occurrences(video_id)` supplies just that video's listens in
the same occurrence format. The host validates each provider's entire response
against the requested ID. It matches listens to native history using the same
one-to-one rules as History and Search. Only unmatched watches contribute to
watch time, count, progress and watch marks. A matched pair contributes one
listen mark. Each provider supplies a separate `track_activity` summary
through this projection. The shared card orders watch and listen rows by most
recent activity, with undated counts last. This lookup never requests a
provider's entire history or changes an existing video into a track.

For track cards, hosts offering `library_watch_summaries_v1` expose
`context.library_watch_summaries(listens)`. Pass listening occurrences for
the requested page in the same format as History, up to 5,000 video IDs and
250,000 occurrences. Core matches the supplied listens once and returns a
map by video ID with the latest native watch, watch count, completion and
`watch_dates` for the remaining watches.
IDs with no remaining watches are omitted. A track can pass its summary as
`watch_activity` to `ui.playbackRowsHtml` or the shared detail card. Track
details reuse the canonical video response when it contains a matching
listen summary. Track cards keep listens as their primary activity and
combine the separate date arrays for the chart. History continues to show
individual occurrences.

A request-local indexed SQLite table merges native and provider occurrences.
Shared activity IDs take precedence; exact video/time overlaps match one-to-one.
Matched rows retain native progress and metadata. Repeated plays at other times,
or distinct unmatched events at the same instant, remain separate. Missing core
metadata uses supplied identity without creating canonical video rows.

History list, search, totals, channel filters, bootstrap counts and heatmap use
this same merged universe. Within each local day, native live-history ordinals
remain authoritative. Exact timestamps anchor additional listens into that
sequence; date-only rows remain after their preceding anchor, with leading
date-only rows before timed entries. Conflicting native timestamps use monotonic
sorting anchors to preserve known watch order, without changing displayed or
stored timestamps. Entries without a reliable day sort last, retain raw date-group
labels, and do not enter daily heatmap counts. No midnight time is fabricated.

Music contributes saved exact listens even while its standalone page uses the
feed backup after cookie expiry; otherwise dated history would disappear on an
authentication failure. With no saved exact listens, it contributes the feed as
undated observations. Music page filters do not constrain the History page.

### Additional collection and authenticated browse services

With `browser_collections_v1`, declare `browser_collection = {"label": "..."}`
and register `collection.fetch` to serve a provider's searchable list at
`/<plugin_id>`. Reuse the host search box, query URL, sort selector, pager,
layouts and provider filter tree. Do not build another list controller.
The host keys collection pages by provider ID, query, sort, filters, limit and
offset. Navigation reuses pending and completed prefetches. Failed and partial
responses can be retried. Use `host.refreshSearch()` after a change that
invalidates the collection.
Declare a page instead for a genuinely different interaction, such as analytics.

`browser_pages_v1` supports a plugin-owned page without a search collection.
Declare `browser_page = {"label": "...", "section": "..."}` (section defaults
to Meta). The host owns `/<plugin_id>` routing and rejects reserved routes and
simultaneous page/collection declarations. Ready pages appear without counts;
Search remains the landing view. Register browser `page: {capability, mount}`
against `features.browserPages === 1`. `mount(root, host)` returns an instance
with `update({params: URLSearchParams})` and optional `destroy()`. The host keeps
the root while the URL changes, aborts `host.signal` when leaving, disposes late
mount results, and contains mount/update failures. Plugins own their page root
and must reject stale async results rather than modify host DOM.

`browser_page_paths_v1` additionally permits a canonical `browser_page.path`
such as `/reports`. It must be a single local route, must not claim a host route
or another configured plugin ID, and must not collide with a loaded page alias.
The declared path replaces the default `/<plugin_id>` page URL; the old route
is not retained. Disabled/unavailable plugins supply no page route.
This lets a page rename its public URL without migrating persistent identities.

Page hosts extend the normal request/UI helpers with `navigate(params, replace)`,
`preferences()` and serialized `savePreferences(values)`. Preferences are flat
string maps under `plugin_page_preferences.<plugin_id>` in runtime config,
bounded to 30 keys (80 characters each) and 256-character values. Navigation
uses normal browser history; pages hide native search facets and pagination.

`library_history_snapshot_v1` provides
`context.library_history_snapshot(max_rows=250000, stop_requested=None)`.
It returns detached `{rows, complete, errors, timezone, as_of, revision}` using
the shared reconciled History universe. A read-only main-DB transaction owns
the native snapshot, temporary projection, canonical metadata joins and bounded
chunked reads; it closes before control returns to the plugin. Provider exports
are collected beforehand, so independent plugin stores are not one distributed
transaction. The host checks the request before calling providers. Their combined
contributions and the reconciled rows each have the requested row limit; an
excess provider row ends collection without opening the database. Limits and
provider errors make `complete` false. Cancellation raises `InterruptedError`;
it is checked between providers, while consuming events, during SQL and between
result batches. It cannot interrupt a provider blocked inside its own call.
Consumers must never replace a complete cache with an incomplete export.

Rows include stable occurrence/video identities, provider ID/label, exact UTC
watch or local date with precision, occurrence-owned progress/observation time,
canonical-first title/channel/duration with duration provenance, publication
metadata, video type, availability and broadcast start/end/status. Missing
metadata stays unknown. The fingerprint includes normalized rows and timezone;
provider participation and changed source metadata therefore invalidate it.
The service makes no outbound requests and exposes neither SQL nor connections.

With `search_prefixes_v1`, use the public helpers in `yt_library.search_hits`
for both positive queries and individual exclusions. Register the callable
from `text_matcher()` once per connection and pass it a field value and the
case-folded query. Use `search_segments(value, query)` for the same field's
highlighted text. Both accept `identifier=True` for ID matching. A field
that fails any term yields no segments.

For indexed fields, `fts_expression(query, PREFIX_TOKENS)` builds a bound
FTS5 MATCH value using the `search_phrases_v1` syntax. Scope each complete
expression to one column before combining columns with OR. Use the same
expression for eligibility, excerpts and detail highlights. Preserve quotes
through provider calls and detail links.

With `search_exclusions_v1`, a plugin declares `search_exclusion_paths` as a
set of relative GET paths such as `{"collection", "filter-counts"}`. The host
passes positive text in `q` and a list of excluded words or quoted phrases
in `excluded_terms`.
The provider applies these to its result identities before counts and paging.
Other paths retain their existing query contract. Standalone providers can
declare `standalone_search_exclusions = True` to accept an optional
`excluded_terms` tuple when computing descriptors and facet counts. For
grouped Search the host also resolves excluded IDs with the existing provider
lookups so that one source cannot restore a match removed by another.

Optional `browser_collection.section` (feature `browser_collection_sections_v1`)
places a plugin collection under that sidebar heading. Collections without it
continue to share Meta. Sections appear between Videos and Playlists only while
their providers are ready; core does not name a plugin's section.

`browser_collection_headers_v1` allows `collection.renderHeader(payload, host)`
to return an HTMLElement beneath the collection controls. Failures are contained
as provider warnings. A collection response may include numeric `catalogTotal`
to refresh its sidebar count independently of filtered result totals.
`browser_worker_actions_v1` adds `host.enqueueWorker(processId)`, limited to that
plugin's declared processes and backed by the existing Admin queue action.

With `youtube_browse_session_v1`, `context.youtube_browse_session(origin)` opens
a browse-only authenticated client at `https://www.youtube.com` or
`https://music.youtube.com`. The returned `browse(browse_id=...)` or
`browse(continuation=...)` uses host-owned cookies, client context, origin auth,
account/brand headers, configured proxy and pacing. Requests are bounded to
64 KiB, responses to 16 MiB, and cross-origin redirects are rejected. No mutation
endpoints or authentication material are exposed.

With `my_activity_watch_pages_v1`, the existing context manager returned by
`context.my_activity_session()` offers `youtube_watch_pages()`. It yields
`{events, complete, activityRecords}`; each event has stable `event_id`, `video_id`,
`watched_at` in UTC, `title`, `url` and `source`. After bootstrap, pages request
up to 1,000 activity records. The account collector uses the source page size.
Both validate continuations before yielding: reject a repeated token, a page
with records but no new record IDs or an empty page with another token.
An empty terminal page and new records without watches are valid. The host
keeps continuation/session details private and never prefetches another page;
consumers must bound pages and honor cancellation. Credential errors expose
`authentication_required = True` so providers can distinguish fallback policy
from transient failures. This signal requires an unusable export (missing,
invalid or lacking usable Google cookies), an explicit sign-in redirect or
a sign-in shell instead of the expected data. Both bootstrap and continuation
responses are checked. An export changing during load, other redirects,
file or network errors and unrecognized metadata are not evidence of rejection.
Account sync records those failures as errors without interpreting diagnostic
text. Opaque record tokens are scoped by timestamp because
Google reuses them across distinct watch occurrences.

### Host-owned worker queue

A plugin may declare worker processes through a `worker_processes` iterable or
zero-argument method. Use a method for settings-dependent definitions. It
must work before `start()` for validation and return a fresh iterable on each
call, including after configuration is loaded. If any processes are declared, `plan_worker` and
`run_worker` are required. The plugin does not create its own queue tables or
untracked host threads.

If a method-based declaration fails, status and targeted planning report the
error. Bulk planning and dispatch skip that provider and retain its pending
jobs. A selected job uses the validated definition from that selection for
its entire launch, including the service for capacity and runtime access.
Later selections read current definitions again. A direct start resolves the
definition before starting a thread or creating a run record.

```python
def worker_processes(self):
    return (
        {
            "id": "fetch",
            "name": "Fetch example data",
            "description": "Queue one bounded retrieval per eligible video.",
            "service": "youtube",
            "max_in_flight": 4,
            "admin_surface": "advanced",
            "button_label": "Fetch example data",
            "confirm": "Queue retrieval for all eligible videos?",
            "hooks": ("video_scan",),
            "admin_actions": (
                {
                    "id": "fetch-video",
                    "placement": "videos",
                    "surface": "advanced",
                    "button_label": "Fetch example data",
                    "inputs": (
                        {
                            "name": "video_id",
                            "label": "Video ID",
                            "placeholder": "11-character YouTube ID",
                            "required": True,
                            "max_length": 11,
                        },
                    ),
                },
            ),
        },
    )
```

Process and action rules:

- Process, action, input, hook, metric, setting and worker outcome IDs must start with a
  lowercase letter, contain only lowercase letters, digits, `_`, or `-`, and be
  at most 80 characters. Invalid identifiers are rejected, not shortened.
- `service` is `local`, `youtube`, or `archivarix`. It classifies capacity;
  `youtube` and `archivarix` tasks share their respective YTL global in-flight
  limit. Every process also honors its own `max_in_flight`, clamped to 1-100.
  The classification alone does not provide a client. A plugin that requires
  `youtube_ytdlp_v1` may use the host service below from a `youtube` process.
- `admin_surface` is `none`, `basic`, or `advanced`. A non-`none` value creates
  a default bulk action in the **Plugins** panel using the process description,
  button label, and confirmation.
- Explicit `admin_actions` use unique IDs, `surface` `basic` or `advanced`, and
  placement `plugin` or `videos`. `plugin` renders in the Plugins panel;
  `videos` renders in Advanced Admin's Videos panel. The Enabled switch itself
  is always an Advanced Admin control.
- Inputs are currently text inputs. Each supports `name`, `label`,
  `placeholder`, `required`, and `max_length` (clamped to 1-2000). Query values
  arrive at `plan_worker` as lists of strings.
- Snake-case and the corresponding camel-case definition keys are accepted,
  but plugin Python should prefer snake_case. If `admin_surface` creates the
  legacy `default` action, do not also declare an explicit action named
  `default`.

The Admin enqueue route is:

```text
POST /api/admin/plugins/{plugin_id}/processes/{worker_id}/enqueue?name=value
```

The endpoint invokes planning inside YTL's queue transaction, records a queue
log, commits, then starts the common dispatcher. Manual actions set the queue
row's `manual` flag. A rejected plan, including a generator that fails after
yielding tasks, rolls back inserts, changes to existing jobs, queue events and
the plan log before the error response. A blocked start leaves the committed
work queued. Validate inputs before yielding: the host cannot roll back
side effects in a plugin's own storage.

`plan_worker(worker_id, context, params)` receives a bounded, read-only
`PluginPlanningContext`:

- `context.plugin_id` identifies the current plugin.
- With `broadcast_retry_window_v1`, `context.broadcast_retry_window` is the
  shared `timedelta` for early retries after a known broadcast end (72 hours,
  inclusive). Use it for both the candidate query and the age check on any
  planning path, including metadata scans. Measure from the end of the
  stream. A failed attempt restarts the cooldown without extending this window.
- `context.library_videos()` streams dictionaries with `video_id`, `title`,
  `channel_id`, `upload_date`, `availability`, `is_playable`, `video_type`,
  `broadcast_status`,
  `broadcast_started_at`, `broadcast_ended_at`, and
  `broadcast_status_checked_at`, ordered by video ID. A `video_type` of
  `livestream` is durable identity; `broadcast_status` is the current observed
  lifecycle state (`upcoming`, `live`, `ended`, empty for confirmed
  non-broadcast, or null when unobserved/inconclusive). Plugins must keep their
  own domain state, such as live-chat capture and replay availability.
  In browser filters, broadcast status is nested beneath Livestreams and
  constrains only livestream rows; other video types pass through independently.
- `context.library_clips()` streams dictionaries with `clip_id`, `title`,
  `source_video_id`, `source_title`, `start_ms`, `end_ms`, and `availability`,
  ordered by clip ID.
- `context.latest_worker_outcomes(worker_id)` returns the most recent run per
  nonempty subject, including `outcome`, `status`, `finished_at`, `message` and
  `outcome_scope`. Pass `subject_ids` to limit the read to candidates.

With `worker_outcome_scopes_v1`, planned tasks may include `outcome_scope`
(an opaque string, up to 80 characters). YTL copies it to each run. For
independent variants of the same subject, include the variant in `task_id`
to scope queue deduplication without changing the visible `subject_id`. Call
`latest_worker_outcomes(worker_id, scope=...)` to filter before selecting
the latest result for each subject. `include_unscoped=True` also considers
preexisting unscoped history when the plugin knows it belongs to that scope.

Planning must return an iterable of task dictionaries. The host accepts at most
250,000 tasks from one plan. Each normalized task has:

- required `task_id`: stable identity within this plugin and process, truncated
  by the host to 500 characters;
- optional `subject_id`, defaulting to `task_id`, for logs and outcome history,
  truncated to 500 characters;
- optional `outcome_scope` as described above, empty by default;
- optional `video_id`, truncated to 500 characters, and `title`, truncated to
  2,000 characters, for common queue display;
- optional JSON-object `payload`, defaulting to `{}` when omitted, limited to
  64 KiB compact UTF-8 JSON. Non-object values (including `null`) and nonfinite
  numbers are invalid. The host checks at planning and again before execution;
- optional integer `priority`, clamped to -1000 through 1000. Lower values run
  first; equal priorities prefer the most recently updated row and then the
  higher queue ID.

YTL deduplicates queued work by
`plugin:{plugin_id}:{worker_id}:{task_id}`. Replanning updates the payload and
subject, retains an existing title unless it was empty, upgrades `manual`, and
keeps the lower/more urgent priority. Use a deterministic `task_id`; do not put
timestamps or random values in it unless repeat work really must coexist.

`run_worker(worker_id, task, runtime)` receives:

```python
{
    "queue_id": 123,
    "subject_id": "...",
    "video_id": "...",
    "title": "...",
    "payload": {},
    "outcome_scope": "",
}
```

`runtime.stop_requested()` is the cooperative cancellation signal. Check it
before remote work and between bounded phases. `runtime.log(level, message,
subject_id="")` writes to YTL's plugin log; customary levels are `debug`,
`info`, `warn`, and `error`. Messages are capped at 10,000 characters and
subject IDs at 500.

With the negotiated `youtube_ytdlp_v1` feature, a YouTube process may call:

```python
info = runtime.run_youtube_ytdlp(video_id, options, download=True)
```

The plugin supplies an 11-character video ID and artifact/output options. YTL
constructs the watch URL and injects a disposable copy of its configured
YouTube cookies, the configured proxy, request pacing, bounded retries,
timeouts, logging, and progress-hook cancellation. Plugins cannot override
those host-owned options. The configured cookie export is never passed to
yt-dlp directly and may not be modified by it. This is an architectural
ownership boundary rather than a security sandbox; plugins remain trusted
local Python packages.

Playlist extraction, the diagnostic probe and plugin calls use the same
per-call session. Determine whether a request supplied cookies from that
session, not a later check of the configured path. Keep retry budgets,
progress hooks and diagnostic logging with their respective callers.

Return a result object with an ID-shaped `outcome` and optional nonnegative
`processed`, `found`, `failed`, `skipped`, and `message` values. Defaults are
`outcome: complete` and `processed: 1`. A normal completion removes the queue
row and records the result. A stop request marks the run interrupted and keeps
the task queued. An exception is contained as `worker_error`, logged, and
removes the task; implement explicit retry planning if the domain requires it.
Persist terminal status, the host's terminal error log (if any) and queue
removal together. If that write rolls back, keep the task and, if storage
allows, mark the run interrupted. A retained job is neither counted as
completed nor selected again in the same dispatch. Plugin-owned side effects
are outside the transaction; keep work safe to retry. Counts must fit SQLite
signed integers. On startup, stale `running` plugin runs are marked `interrupted`. A stop
during `youtube_ytdlp_v1` raises the host cancellation signal, records the run
as interrupted, and retains the queue row for resumption rather than treating
the cancellation as a worker error.

YTL persists plugin operational data in `worker_queue`, `plugin_worker_runs`,
and `plugin_worker_log`. Admin status adds `queuedCount`, `runningCount`, and
`latestRun` to each process definition and offers plugin-specific log sources.
Domain payloads still belong entirely to the plugin.

### Lifecycle hooks

Additive host features for acquisition plugins:

- `youtube_next_session_v1` extends the authenticated watch session with the
  read-only `next` endpoint and optional `comment_id` highlight parameter when
  opening the watch session. The host still owns cookies, context, request
  pacing, proxy and response limits. An explicit `loggedOut: true` from
  browse, next or get_panel interrupts the worker, retains the same task
  and puts its library on the YouTube hold. Challenge evidence takes
  precedence and is not a cookie verdict. An unexpected response shape
  alone is not sign-out evidence.
  Send the exact UTF-8 body checked against 64 KiB. Bound raw watch, API
  and account responses to 16 MiB before decoding, in addition to checking
  the size of data exposed to plugins. A full-size read needs one extra
  byte to detect overflow; never return a truncated document.
- `my_activity_session_v1` exposes `context.my_activity_session()` as a context
  manager. `request_text(relative_path, fields=None)` supports bounded product
  pages and the Google batch RPC transport at a fixed origin. The plugin owns
  payload interpretation; host owns authentication and guarded cookie rotation.
- `worker_followup_v1` exposes `runtime.enqueue_process(worker_id, params)` for
  follow-up work belonging to the same plugin through normal planning.
- `video_discovery_v1` exposes `runtime.discover_videos([{video_id, title}])`.
  It adds observed identities only when missing and queues metadata; existing
  canonical rows and watch occurrences are unchanged. Limit each request to
  1,000 entries including duplicates. Snapshot the first title per validated
  ID during iteration. Do not run plugin code under the writer reservation.
  Check for existing videos and insert metadata jobs in the same transaction.

Processes opt into hooks by listing their IDs in `hooks`. The current host
events are:

- `library_initialize`: emitted when Admin Initialize plans the first library
  work.
- `library_update`: emitted for manual and scheduled Update planning.
- `recent_broadcast_retry`: emitted once after `library_update` in the same
  manual or scheduled Update transaction. This hook always uses
  `manual=False` and leaves existing queue rows untouched. Update starts
  dispatch once after commit. Neither startup nor an idle scheduler tick
  emits this hook. Use
  `context.recently_ended_videos(since=now - context.broadcast_retry_window, through=now)`
  for canonical ended streams that are still available and
  `latest_worker_outcomes(subject_ids=...)` to scope outcome reads. The plugin
  owns its negative results and cooldown. Only previously attempted missing
  items belong in this hook.
- `video_scan`: emitted when Admin resolves an individual video ID or direct
  video URL through the common add-target control, and after a metadata worker
  successfully saves video metadata. Channel targets and failed or unavailable
  video fetches do not emit it. The notification is intentionally idempotent;
  the Admin path can emit before the corresponding metadata worker emits again.
- `clip_scan`: emitted after a clip metadata worker has resolved and saved the
  clip's source video. It includes `clip_id` and `source_video_id`, each as a
  one-item list. A plugin should resolve canonical clip bounds through
  `context.library_clips()` rather than treating event parameters as metadata.

The planner receives `params["hook"]`, a boolean `params["manual"]`, and the
event parameters. The host also supplies `params["manual"]` for direct process
planning: explicit Admin actions are manual, while scheduled and automatic
planning is not. `video_scan` currently includes `video_id` as a list
containing the resolved ID. Hook plans
are wrapped in a savepoint: an exception rolls back that plugin's partial plan,
writes a `queue error` log, and allows core planning and other plugins to
continue. A hook should be an idempotent planning notification, not the work
itself.

### Admin enablement and operational behavior

Advanced Admin contains one **Plugins** panel. Every configured plugin remains
listed there even when disabled or unavailable. Each plugin row contains its
name, an **Enabled** switch, state/message, and any plugin-placement actions.
The panel is Advanced-only unless at least one loaded plugin declares a Basic
action. Video-placement actions appear in the existing Videos panel.

With `admin_select_settings_v1`, a plugin can declare single-value selects via
`admin_select_settings()`. Return objects with `id`, `label`, `value`,
`options` (a list of value/label objects), and an optional `description`.
Declare up to 12 settings, each with 1–256 options. Each option value must
be unique within the setting and contain 1–80 characters. Overlong values
must not become aliases for shorter options.
Advanced Admin posts JSON `{id, value}` to the plugin's `admin-settings`
route. The host validates the option, then calls
`save_admin_select_setting(id, value)`; the plugin persists and applies it
and returns the saved value. Saving does not dispatch any tasks.

The standard service coordinates enable/disable through
[`POST /api/admin/plugin-packages`](#plugin-distribution-and-management).
It rejects direct toggle requests with HTTP 409. Only a host without a
package coordinator uses the compatibility endpoint:

```text
POST /api/admin/plugins/{plugin_id}/enabled?enabled=0|1
```

It operates only on an existing configured plugin (404 if removed), leaves
unchanged settings alone, refuses changes while any worker is alive, saves
the current display name when known and requests a restart after the change.
Disabling does not delete the plugin's data, queue rows,
run history, or logs. Because the plugin entry point is not loaded while
disabled, its routes, assets, processes, filters, and projections are
unavailable until re-enabled.

### Scale, safety, and failure expectations

- Treat IDs, titles, filenames, and URLs as shell-hostile. Validate IDs in
  Python and use argument arrays or safe library APIs rather than interpolated
  shell commands.
- Bound every API page, ID batch, worker task, payload, and in-memory result.
  Do not return an entire large catalog when the browser only needs one page.
- Maintain constant-time or cached status counters. Admin polls status often.
- Preflight plans before yielding and make queue planning idempotent. A service
  stop, browser retry, or repeated lifecycle hook must not duplicate domain
  data.
- Store exact timestamps in UTC with `Z`. Present them through YTL's configured
  display timezone when using host UI.
- Keep plugin databases, config containing private paths or credentials,
  source captures, logs, and caches ignored in the plugin repository.
- Do not expose secrets in status payloads, queue payloads, log messages, API
  responses, browser code, or committed fixtures.
- Browser errors, API errors, missing plugin records, incompatible schemas, and
  unavailable domain data need explicit empty/error states. Do not fabricate
  YTL rows or erase last useful plugin data to make an error disappear.
- A plugin instance is shared across request and worker threads. Protect
  mutable caches, avoid connection reuse unless the database library permits
  it, and keep each operation's transaction ownership clear.

### Development and verification checklist

For an existing integration, audit the affected paths before writing code:

1. Compare the manifest, entry point, runtime capabilities, host features and
   browser registration. Identify existing native and plugin consumers of
   each responsibility using the [extension guide](#choosing-a-plugin-extension).
2. Trace a representative request from the UI or queue through the host,
   plugin, storage and response. Check what happens on retry, cancellation,
   partial failure and disablement. Look for duplicate selection, network,
   presentation and persistence logic, not just copied text.
3. For each overlap, choose the existing public service, propose a generic
   extension, or explain why the policy belongs in the plugin. A standalone
   CLI may need independent setup; its hosted path still uses host services.
4. Test the contract with an unrelated fake provider in core. Prove the real
   plugin's declarations, filters, counts, links and packaging in its own suite.
   Check that no plugin-specific behavior survives disablement. For releases
   verify the built wheel, not just the editable checkout.

For a new plugin, build incrementally. Apply the relevant verification steps
to changes to an existing one as well:

1. Create a separate repository and package with its own README, design notes,
   config example, tests, and ignored runtime data.
2. Define domain ownership and the stable join identifier before integration.
   Prefer a plugin-owned database and read-only projections into YTL.
3. Add the entry point and implement lifecycle/status with no browser or worker
   features. Install it editable into the YTL virtual environment.
4. Add the disabled YTL config entry, start YTL, and verify the plugin is listed
   without being imported. Enable it only after standalone startup/status tests
   pass.
5. Add bounded namespaced API routes and unit tests. Keep tests local-only; do
   not require real cookies, network calls, or personal databases.
6. Add browser assets behind explicit capabilities. Test fresh reload, search
   defaults, filter counts, pagination, all card layouts, virtual videos,
   detail loading, missing data, and plugin failure containment.
7. Add worker planning and execution last. Test deterministic deduplication,
   targeted and bulk plans, hook parameters, capacity, recent-outcome policy,
   cooperative stop, errors, logs, and restart recovery.
8. Run YTL's full `py_compile`, `unittest`, Ruff, browser-asset tests, and
   `git diff --check`, plus the plugin's independent suite.
9. Preserve queue state, restart YTL, smoke-test `/api/admin/status` and
   `/api/history/search?limit=1`, then perform live browser QA with the plugin
   enabled, disabled, and re-enabled.
10. Commit coherent changes separately in the YTL and plugin repositories.
    Never commit either project's runtime database or private configuration.

Start with `tests/test_plugins.py`, `tests/test_plugin_search_cards.py`,
`tests/test_plugin_collections.py`, `tests/test_server.py` and
`tests/js/browser-plugins.test.js`. Include failure and compatibility
fixtures, not just the requesting plugin's happy path.

## Data Sources

Source parsers provide evidence for one best-known current state:

- Current YouTube playlist web state: playlist membership, ordering, visible videos, hidden placeholders, playlist metadata, and scan status.
- YouTube live history web state: recent/history ordering, date-level labels, and account-specific thumbnail progress state.
- Takeout supplies exported watch times, playlist and subscription evidence
  and recovery input. It can seed membership and enrich existing dates; it
  does not replace newer confirmed membership merely because it was imported later.
  Takeout and My Activity store exact watch instants in UTC. Derive their
  calendar day with `local_date_for_utc_instant` in the library display
  timezone, including on timezone changes. Leave unknown times undated and
  keep date-only plays on their observed dates.
  Reserve the selected database writer before reading rows for reconciliation
  or date refresh. Admin resolves the current timezone after that wait. Join
  an existing transaction without committing it; never lock another library.
- My Activity supplies exact watch and subscription records. Reconcile matching
  live and exported events instead of counting the same occurrence twice.
  The reader validates record identity for page progress independently from
  event identity (kind, subject and exact timestamp). Use `activity_events`
  across pages: keep the last evidence per event and sort newest first, then
  by descending event ID. The CLI owns saved-page input and reporting; the
  account worker schedules metadata only for newly observed watches.
  Finish acquisition before reserving the library writer. The common source writer uses
  an exact ID first, then subject and instant for a reissued ID. Reject
  conflicts, retain the first collection time, and update observed text only
  when supplied. Keep the History and subscription projections distinct.
  Calculate overlap, update evidence and reconcile History in the same
  transaction; a missing canonical row can be new even for a known source.
  The unique occurrence indexes allow counting prior rows directly. For
  overlap count a source only on its first lookup in this batch, keyed by
  kind and resolved event ID. Both callers use the resulting gap flag:
  previous evidence existed but no incoming occurrence overlapped it.
- Opt-in YouTube Data API access supplies playlist dates and occurrence IDs.
  A broad subscription and playlist snapshot requires explicit collection.
  Subscription replacement is destructive: require an explicit list on each
  page, unique canonical channel IDs, consistent totals when provided and
  successful pagination. Only a complete empty list can clear all subscriptions.
  Validate the entire replacement set before the first write.
- Liked videos supplies positive like evidence during initialization and
  explicit Scan all. A replacing scan resets earlier likes before applying
  the identified set. It is not an ordinary stored playlist.
- Watch and channel pages supply current metadata. A watch page can provide
  a raw reaction but cannot identify an individual watch for completion.
- Archivarix supplies independent recovery, capture and media evidence.
- Optional providers own their source records. Use [group projections](#navigation-group-projections)
  for organization and [occurrences](#optional-history-occurrences) for playback,
  not direct access to another database.

## Storage Model

The database models the best-known current state of YouTube. Imports and scans replace superseded metadata rather than preserving revisions. When content becomes unavailable, the last known useful state is retained so removed content remains identifiable.

- `videos` owns video identity, metadata, availability, playability, reaction
  and fetch state. `clips` owns clip identity, bounds and source-video links.
  Clip ownership and owner identity are separate. A direct channel ID (also
  from a channel URL) supersedes earlier owner evidence. Preserve a known
  link on sparse refresh; never carry an old owner's name or artwork to a
  different channel. For a Clip marked mine without an owner ID, the
  library's playlist owner is a fallback only when the title is compatible.
  Resolve it once per batch. An inferred link cannot edit the channel.
- `channels` owns current channel metadata, subscription and status.
- `playlists` owns playlist metadata and change evidence. `groups` and
  `group_playlists` represent native organization, not plugin projections.
- `playlist_items` owns membership, position, dates and unavailable-slot
  evidence. `playlist_scans` records what a scan observed.
- `history_events` owns watch occurrences, precision, ordering and progress.
  `my_activity_watch_events` and `my_activity_subscription_events` retain
  source evidence for reconciliation, not a second editable library.
  Match date-only plays in YouTube ordinal order to unmatched exact watches
  for the same video and library-local date. Use newest exact timestamp
  first and event ID ascending to break ties. Each match consumes one
  candidate and transfers only that play's progress and observation time.
  Compare plays by instant, not by the spelling of the UTC suffix. A
  whole second ties that second with a zero fraction and precedes every
  positive fraction. Use the same precision in queue ordering, card
  summaries, SQL pagination and the combined result sort. Preserve source
  precision in returned timestamps and keep native feed ordinals authoritative.
  For Takeout versus My Activity, compare video and normalized UTC second.
  Preserve distinct source occurrences at their original precision. Never
  merge ambiguous groups or conflicting ordinal or export identities.
  Read candidate details in batches within the same write transaction.
- `video_recovery` owns Archivarix status, channel and capture evidence, media
  availability and the latest search outcome. It never owns YouTube state.
- Canonical `videos`, `clips`, `playlists`, and `channels` own their user-authored
  note. `tags` owns normalized reusable names, and the four entity-tag mapping
  tables attach tags without duplicating them. `entity_note_fts` indexes note
  text for full-text search; tags remain relational so suggestions and future
  tag operations do not depend on parsing display text.
- `save_entity_annotation` uses a savepoint for the note, full-text index,
  tag links and unused-tag cleanup. A standalone call commits the edit.
  Inside an active transaction, the caller decides when to commit or roll
  back. If the edit is the first write in a larger operation, explicitly
  begin the transaction as the annotation PUT handler does: entering
  `with conn:` alone does not start one.
- When deleting a playlist, keep a video if it has its own nonblank note
  **or** at least one tag. Either suffices, independently of a watch, like,
  dislike, source clip or other playlist membership. Delete the playlist's
  own note and tag links, and remove its tag names only if no entity still
  uses them. A missing playlist awaiting verification is not a deletion.
- `worker_queue` stores prioritized account, Clip, metadata, playlist, History,
  recovery, and plugin tasks. Queue events and worker-specific run/log tables
  provide operational history.

Use a null video ID and explicit unavailable state for unknown playlist slots.
Generate YouTube links from IDs and Wayback links from the ID and capture time.
Parsers may use source copies transiently to update canonical entities. Do not
retain metadata revisions or complete historical playlist snapshots.

Runtime settings live in `yt_library.config.json`, not in SQLite. An empty
display timezone is treated as UTC by the server until the browser detects
an IANA timezone and saves it through the settings endpoint.

### Source authority and derived state

Authority applies to a **field**, not to whichever request finished last.
An atomic write prevents a partial update; it cannot make an unrelated or
inconclusive source authoritative. Test both arrival orders and changes in
both directions.

Keep source decisions in `yt_library/library/`. Pass observations, current
values and any required timestamp in; do not open a database, fetch data or
choose a library there. For example, `merge_video` returns only the columns
owned by the source merge. The writer in `storage/entities.py` resolves references and
applies those values on the caller's connection without committing. The
caller owns the transaction, including related rows and any queue outcome.
For read-modify-write operations use `storage.begin_write` before reading
the values to merge. A title-only update must not undo a concurrent change
to reaction, channel status or other independent evidence. Reserve only the
target library and keep acquisition outside that transaction.

Both playlist writers share header normalization and persistence. A header
check can confirm a zero count, but cannot clear a missing-library marker
or replace memberships. Enumeration only replaces the stored count with a
positive count. Liked videos and ordinary scans share video ingestion, not
membership semantics: Liked videos deduplicate IDs for reactions, while
ordinary playlists retain occurrences and explicit hidden slots.
Only rows in the unavailable category offset an explicit hidden-video
notice. Apply that rule to the selected web or panel rows before either
writer sees them. Never infer extra slots from the header count.

| Observation | Write and read rule |
| --- | --- |
| YouTube availability | Use `video_availability_category()` and `video_availability_category_sql()` in `library/videos.py` (also available through `core.py`). Keep them equivalent. Return `availability_category` to consumers. Non-playable does not necessarily mean unavailable: members-only is distinct, as is accessible private content. |
| Watch and Clip source | Read the same primary badges and player evidence. Keep identity separate: neither a title nor a bare failure code establishes playability. Without a source video ID, a Clip page cannot update a previously linked video's availability. |
| Clip status | Confirm active from Clip attribution and source identity. Only an explicit Clip-specific removal or unavailability reason confirms loss. A timeout, bare shell, wrong Clip ID or generic video failure cannot mark the Clip unavailable. Matching Clip-only fields may refresh its title and offsets. The retained source link can schedule follow-ups, not authorize changes to the video. |
| Playlist state | Membership removal is not video unavailability. Count distinct unavailable video IDs and explicit unresolved slots using current collection classifications. Retained membership and `playlist_scans.unavailable_count` cannot decide current availability or automatic playlist recovery eligibility. |
| Recovery | A playlist recovery candidate needs an ID and canonical `unavailable` state. Apply terminal-result suppression separately. Preserve explicit manual, thumbnail and metadata-worker policies. `DELETED_*` and `NOT_FOUND` are Archivarix evidence, not YouTube verdicts. Recovery may fill missing identity under source-priority rules. |
| Archive media | A full `found` result sets `media_available` to 1 or 0 based on a nonblank URL. No authoritative check means preserve prior evidence or leave it null, including on errors, thumbnail-only work, playlist-title search hits and `not_found`. |
| Channel status | On a matching active channel observation, clear both status and reason. Explicit termination sets both. Propagate observation authority through fallback merging and write both together; an empty active status is not the same as an inconclusive response. Incidental video/playlist metadata must not clear it. |
| Video reaction | Store YouTube's `LIKE`, `DISLIKE` or `INDIFFERENT`. The last is explicit; a missing reaction in a metadata fetch preserves the previous value. |
| Dates | Distinguish source dates, first observation, check time, change time and storage bookkeeping. Use evidence at its actual precision. Do not present a metadata backfill as the first time a channel was seen. |

Derive current summaries from their owners. If a measured need justifies a
stored projection, specify the counting unit, update or invalidation path,
rebuild strategy and failure behavior. Test a source change **without** another
import or playlist scan. Compare the result, count, sort key, card, detail and
eligible action where applicable. Label historical counters as observations.

Recovery requests and retries finish before persistence. The worker saves
recovered identity, the independent recovery record and the queue outcome
in one transaction. On a write exception, roll it back before recording
the failed run; the queued job remains available for retry.

### Playlist membership and dates

Playlist and Clip discovery and web History share a checked feed reader. A repeated,
conflicting or unreadable continuation, a failed request or an unrecognized
page in a paginated response is not an end-of-feed signal. Stop before
reconciling a cancelled batch. Only a complete discovery can reconcile
missing playlists; an empty discovery cannot clear an existing library.
The CLI's custom discovery is additive. History can stop after the requested
occurrences, but a later batch must still reach its starting offset before
it can report the end of history. Clips may begin with an embedded page or
an authenticated browse request. Keep first-seen Clip order and only publish
ordinals and follow-up scans together after a complete read. Stop preserves
the pending job, including when requested during the final request.

Membership reconciliation preserves surviving SQLite rows. It matches stable
YouTube `set_video_id` occurrences first, then unambiguous video IDs or unchanged
duplicate positions. Never reuse a repeated occurrence ID or let position
or video matching overwrite a different explicit ID. An entirely new ID
when all old occurrences of that video are identified is a new membership.
Build a per-scan plan indexed by occurrence, position and video. Compare
positions once per video and identify moving rows once per plan, without
persisting the indexes. Position changes temporarily park moving rows within a
savepoint to avoid key collisions. An ambiguous duplicate change preserves the
prior membership and reports a scan error. Complete scans remove departed ordinary
members; incomplete scans retain unexposed rows without marking them unavailable.
Existing Takeout/unavailable retention remains separate from confirmed departures.
Both Takeout formats seed unscanned membership through reconciliation.
Any scan record makes the export date evidence only for current membership:
preserve order, repeated occurrences, retained rows and existing dates. Keep
the historical video identities independent. Skip tombstones. Only the
explicit extracted-folder command creates filename-derived playlist IDs.
Commit headers with members; ZIP imports participate in the caller's
transaction with History and subscriptions.

`playlist_items.first_seen_at` records only newly observed memberships after a
complete baseline. Existing undated members and initial baseline members remain
null. Reorders preserve it; a confirmed removal/re-add starts a new membership.
`added_at` is source-provided evidence, never synthesized from scans, uploads, or
playlist update dates. `added_at_source` is `youtube_api`, `music_web`, `takeout`,
or `unknown`. Migration preserves existing dates without guessing provenance.

Date enrichment is narrower than membership reconciliation. Account snapshots
insert new memberships undated, with unknown date source. These rows, existing
members, scans and scanned-playlist Takeout imports use `apply_added_dates` to
index only the selected playlist for the current batch. A supplied occurrence
must be unique in the batch. If present in the playlist it must identify one
row and agree with any supplied video ID. Only a missing or unrecognized
occurrence permits fallback to a video ID unique on both sides. Never
replace a different known occurrence. Retained rows count toward ambiguity.
Never break a tie by position when adding dates.

In [playlist jobs](yt_library/workers/playlists.py), discovery reconciles
membership and schedules verification and follow-up scans atomically.
Derive new-versus-existing work from the IDs inserted in that transaction.
Reserve the writer before reading mutable membership, owner or scan evidence.
An authenticated missing result is an observation, not a deletion decision:
choose retention from ownership after acquisition, in the save transaction.
Failed or unavailable scans retain the prior counts, membership completeness
and date checks unless the playlist is actually deleted.
Metadata-only refreshes acknowledge the job with the header observation.
Full scans commit membership, related jobs and diagnostics together. Enrich
missing dates after that commit, then acknowledge the queue row and advance
run counters in one transaction. Interrupted date collection can leave an
already saved scan queued for retry. Do not hold a SQLite write lock across
network requests.

The default-off Advanced setting `youtube_data_api_enabled` allows bounded,
paced playlistItems requests using configured OAuth files. Unresolved members
fall back to authenticated Music web `voteSortValue` evidence joined through
normal YouTube occurrence IDs, never Music's potentially substituted video ID.
Invalid/future dates, explicit voting-enabled responses, ambiguous identities,
and disagreements with existing dates are not adopted. Missing web rows never
alter membership. `api_date_checked_at` and `music_date_checked_at` independently
limit automatic retries to once per source per day, including zero-result and
failed attempts. A skipped source is logged with its name, retry time, and
remaining undated membership count; the other source can still be attempted.
Manual member scans bypass these cooldowns but still respect the API opt-in
and missing-date guards. Individual scans use the queue row's `manual` flag,
not the worker's `force` flag. Admin's Scan all playlists carries a
`date_collection_manual` payload flag through discovery and existing queue
entries, without changing which member videos receive metadata refreshes.
New memberships reset both timers; cancellation clears only the
interrupted source's timer. `date_checked_at` remains aggregate last-attempt
bookkeeping, not a cooldown gate. Schema 38 starts source timers empty rather
than guessing which source an older shared check used, preserving all existing
membership/date evidence. Header-only scans do not collect dates. Broad account API snapshots
remain explicit CLI work, not automatic token-presence-triggered Update work.

Admin's cookie-status row appends OAuth readiness when the API checkbox is
checked. The full and runtime status endpoints inspect the configured saved
grant locally, returning only fixed status/label/message fields and access-token
expiry. No token values, client secrets, raw parser errors, refresh requests or
YouTube requests are exposed or triggered. Ready means locally unexpired, not
remote validation; an expired refreshable token is distinguished from missing
credentials or required sign-in. Disabled API collection does not read the grant.
On an actual API request, validate the configured proxy before credential
refresh. Explicit authorization and refresh check for usable credentials
before replacing the saved file atomically. Report the failed step without
copying provider responses or token-parser details to the user.
Changing the checkbox immediately requests a settings save. The persisted
value controls runtime API use.

API playlist-item IDs currently encode `playlist_id.set_video_id` as base64url.
Fresh API/web comparisons matched every occurrence in 2026 Summer sets (22)
and WL2 (2,121). This is undocumented: accept only canonical base64url, the
requested playlist prefix, and a 16-character uppercase hexadecimal suffix,
preserving leading zeros. Unknown formats leave the occurrence ID blank without
discarding otherwise valid dates. API responses are staged in memory before
database matching; only the decoded occurrence ID is persisted, not the opaque
API wrapper. Enrichment requires a unique matching occurrence or unique video
on both sides; duplicate/conflicting identities and conflicting dates are
rejected. A missing occurrence ID can be filled even when an existing reliable
date and its provenance already exist, without replacing either. No additional
API requests or automatic collection trigger are introduced for IDs alone.

Playlist grid and detailed member cards display **Date added**, otherwise
**First seen**, otherwise no date line. Compact cards hide the line. Date-only
evidence stays date-only, and exact UTC values use the configured display timezone.
Playlist-member Recently added/Oldest added sorting uses that same preference,
with undated members last. Playlist-level Last updated sorting is unchanged.
Global search, History, channel lists, and standalone video details must not
present an arbitrary selected membership's date as a video-level fact. The UI
does not present membership observation as a video-level timestamp.

Discovery, header refresh and full scans use the same ownership rule. When
comparing two YouTube channel IDs, their exact match takes precedence over
display names. A name-only update keeps the stored ID for that comparison.
Use the normalized name as fallback when comparable IDs are not available,
including a handle versus a channel ID. No new owner evidence preserves
the existing classification. An absent owned playlist can be tombstoned;
an absent foreign one must first go through verification. A full scan uses
one ownership decision for that verification and its stored header.
Upgrading a pre-v20 library uses the same ID comparison after inferring the
dominant owner from the old rows. Takeout items remain explicit evidence
of an owned playlist for that migration.
These are library-local observations, not proof of the signed-in account.

Playlist observation time and playlist change time are distinct.
`playlist_scans.scanned_at` records when the current playlist surface was last
observed. A first successful scan establishes the comparison baseline, and a
failed or identical scan does not advance `playlists.last_changed_at`. Later
membership, order, collaborator, title, description, owner, visibility,
ownership, or reported-count differences confirmed by an authoritative scan
advance it at detection time. Authenticated library discovery is a hint source:
a missing reported count remains unknown, a differing reported count queues a
confirming member scan, and discovery alone never advances `last_changed_at`.
Exact playlist creation and item-added timestamps are stronger evidence and may
advance it directly. Migration backfill may also use retained worker-log count
changes, but never generic row `updated_at` or scan timestamps; absent evidence
remains `NULL`. Playlist Newest and Oldest search ordering uses this same
user-visible `last_changed_at` evidence, never a member upload date or scan
time. Unknown change dates sort after dated playlists in Newest order.

YouTube playlist update labels are a separate source rather than inputs to the
local change signature. Parse exact labels such as `Last updated on Mar 9,
2026` directly, and resolve relative labels such as `Updated today`, `Updated
yesterday`, or `Updated 4 days ago` against the observation date in the
configured display timezone. Store only `YYYY-MM-DD` in
`playlists.youtube_updated_date`; do not fabricate midnight or another timestamp
when YouTube provides date-level precision. Preserve a later parsed date across
larger account/direct-surface disagreements, but allow a relative label to
correct the stored value backward by one day. That narrow correction handles
YouTube continuing to say `Updated today` after local midnight and later aging
the same observation to `Updated yesterday` or another incremented relative
label. These corrections never advance `last_changed_at`. Keep the raw
presentation label transient. During
the source-evaluation period, show the normalized date separately as **YT Last
updated** on every playlist card and playlist detail page without changing the
primary **Last updated** value or playlist sorting.

Playlist queue entries may carry a `metadata_only` payload for an explicit
header-only refresh. That mode fetches and stores authenticated playlist header
metadata, records diagnostic progress, and removes its queue row without
enumerating membership, rewriting `playlist_items` or `playlist_scans`, or
enqueuing member metadata and placeholder-recovery work. It records the check in
`metadata_checked_at` and persistence bookkeeping in `updated_at`, but it never
advances `last_changed_at`: a header refresh alone has no comparable playlist
state observation that proves when a change occurred.

### Video disclosures and other observations

For nullable categorical features that use an empty string for observed
absence, `NULL` means unobserved and a named value means present. Do not
apply this encoding to fields with different contracts, such as reactions.
Numeric observations such as maximum video height are either `NULL` or the
measured value. Failed scans preserve prior observations.

YouTube's `howThisWasMadeSectionViewModel` is a container for distinct source
disclosures rather than proof of one category. Only its explicit **Made with
AI** header or canonical altered/generated sounds-or-visuals text sets
`videos.ai_disclosure`; **Auto-dubbed** remains an observed absence for that
facet instead of being conflated with creator-content disclosure. Independent
`videos.auto_dubbed` evidence comes from explicit `audioTrack.isAutoDubbed`, the
watch-page primary **Auto-dubbed** badge, or the corresponding **How this was
made** disclosure. It uses nullable boolean observations: unknown stays `NULL`,
a successful watch-page scan can observe absence, and failed scans preserve
prior values. Multiple audio tracks, a non-English title, captions, and generic
AI text do not establish auto dubbing. The shared native card decorator shows
**Auto-dubbed** when present, meaning generated tracks are available rather than
claiming which track the viewer is currently hearing.

## Worker Model

Long-running tasks use in-process workers with persistent queue rows, run
records and logs. The dispatcher reads the next eligible `worker_queue` row
by priority before each launch.

`serve` reserves its address before library migration or startup writes.
Windows must not reuse an active address. Validate the schema before
listening; do not dispatch requests until startup completes. A failed bind
must not clear a hold, interrupt an active job or reconfigure pacing.
Startup and shutdown failures still release the socket. Address ownership
does not protect a database opened on a different port: keep the storage
preflight and service controller checks.

Construct one `LibraryRuntime` per served library, after reconciling
interrupted runs in that database. Its settings store, account lookup,
plugin host, scheduler and dispatcher live together. HTTP actions, scheduled updates and retries
start that dispatcher with the same bound paths. The offline CLI owns only
its local dispatcher and joins it on exit; interrupting a CLI observer must
not stop a running service.

The dispatcher owns its exclusive playlist and History workers and its
parallel metadata, clip, recovery and plugin jobs. Account sync executes
inline. Admin reports those workers, not separately constructed stand-ins.
Stop requests cancellation from a snapshot without waiting for job exit.
The dispatch loop drains outstanding jobs before clearing its pools; a
stopping queue is still busy for starts, clear, rebuild and plugin changes.
Do not hold the worker-state lock across cancellation or joins. Service
shutdown stops scheduling, closes dispatch to new starts, waits for the
dispatcher to exit, then shuts down plugins.

`yt_library/worker_runs.py` owns the common persistence transitions for every
host run family. Workers provide only their validated family-specific fields;
the recorder applies running and terminal statuses, timestamps, progress
updates, atomic counters, and restart interruption while leaving commits and
rollbacks to the surrounding worker transaction. Fetching, queue disposition,
logs, retry policy, and error classification remain owned by each worker.

- Metadata tasks fetch channel pages directly when keyed by channel and watch pages directly when keyed by video. They never use YouTube's search interface as a metadata fallback.
- An HTTP 429 during queued work stops the current dispatch run and is logged. The interrupted job stays queued, and the next regular queue start can retry it. Cookie validity is tracked separately.
- A YouTube account cookie rejection, expiry, or explicit bot challenge places the entire worker queue on hold. The host records cookie rejections from its yt-dlp service and keeps the last successful check time. A bot challenge alone leaves the cookie verdict intact. Interrupted work stays queued. The hold survives scheduled updates and service restarts until the operator chooses **Start queue** in Admin (`POST /api/admin/queue/resume`). Automatic starts use `POST /api/admin/queue/start` and respect the hold.
- A refused queue start returns `blocked: true`, a `blocked_by` cause
  (`youtube`, `proxy` or `maintenance`) and a display message. An already
  running dispatcher is not blocked. Scheduled updates report the cause
  in `settings.updateSchedule.lastErrorKind` alongside `lastError`; planning
  failures use `update` unless the proxy failed. Keep the committed plan's
  counts and next run even when dispatch is blocked. A successful proxy
  retry clears only a proxy error; a YouTube hold requires explicit resume.
  Schedule results are in memory, distinct from persistent service holds.
- Playlist tasks normally start with yt-dlp and fall back to the web parser.
  Compare the exposed rows to the page header before replacing a fuller scan.
  For a foreign playlist, preserve the best nonzero visible set and log the
  discrepancy. A count gap alone never proves missing members unavailable.
  Compare authoritative results with the prior baseline to detect changes.
- Placeholder workers persist attempts and run-linked logs. Completed recovery
  suppresses repeated automatic handoffs after inconclusive YouTube checks.
  An exact video result can finish immediately. Only a completed Archivarix
  search without that video establishes `NOT_FOUND`. A missing search stream,
  error event or premature end is not negative evidence; retain the queued job.
  Compare archive channel IDs and YouTube channel IDs separately. Merge only
  nonblank updates for compatible identities. A video’s own channel fields
  precede a compatible resolution, then a caller-local cache. When a handle
  resolves on YouTube, use the returned ID for optional channel recovery.
  Errors preserve recovered evidence; explicit manual refresh remains available.
  Distinguish HTTP 429 from an Archivarix-specific daily quota block. Only
  the latter is eligible for the optional automatic retry after UTC rollover.
- History tasks support recent fetch and full verification modes, fetching YouTube history in batches and reconciling after each batch.

Use one dispatcher per library and a process-wide request pacer. In `delay`
mode an interval spaces that dispatcher's job launches. In `throttle` mode a shared randomized gate
paces outbound requests, including yt-dlp, instead. Reconfigure the shared
gate in place. Saving settings while throttled honors the outstanding wait;
the next request reserves its interval with the new range. Disabling throttle
releases waiters. The server applies its settings once after bootstrap;
CLI help, invalid commands and migrations do not reconfigure a running gate.
YouTube and Archivarix
retain independent concurrency caps. Priority changes affect future launches;
active jobs keep their inputs. Account, History and playlist work wait for
active jobs to finish when next in line; do not starve them by filling slots
with lower-priority jobs.

Initialize, Update, and Rebuild use one declarative library queue planner.
Initialize selects a full playlist scan including Liked videos, full History
verification, all Clip discovery, and due metadata without clearing pending
work. Update adds only playlist scans with an integrity signal (never scanned,
failed, or reported-count mismatch), recent History, new Clip and playlist
discovery, and never-fetched metadata. Scan age alone does not make a playlist
due; the explicit Scan all action is the force-refresh path. Update and Rebuild
do not poll Liked videos. Rebuild replaces the regenerable account, History,
metadata, and playlist plan rows, while preserving manual requests plus pending
Clip, Archivarix recovery, plugin, and future non-plan rows. It then applies the
due-work plan and does not start the dispatcher automatically. Plugins receive `library_initialize` and
`library_update` hooks; Rebuild preserves plugin rows because the host contract
does not define a generic rebuild hook.

Admin pages, snapshots and targeted reads use the same ordered queue rows.
Keep the full projection in `queue_queries.py`. An empty ID selection means
no rows; it does not request an unfiltered page. A dispatcher choosing its
next job needs the shared ordering, not the presentation joins.

Queue and log requests read each page or stream batch in a short SQLite
transaction. Finish the read before writing to the client or waiting.
Each connection owns its cursors. Queue clients start with a full reset,
snapshot chunks and a ready marker. Repeat that sequence if pruning has
removed events since the previous cursor. Log clients start at each
source's latest ID and load the current page separately. Both use the same
heartbeat and disconnect handling. Runtime shutdown signals only that
library’s streams; it does not change the queue.

Log levels are cumulative: Info, Warning, Error, Debug. In a compound label
an error wins over warning, warning over debug, and no recognized token
means info. The queue, clip and legacy placeholder prefixes in metadata logs
identify sources, not severities. The log reader classifies distinct stored
levels and binds the accepted set for both total and page eligibility. A
plugin source also requires the matching plugin ID.

Queue plans that select candidates and report before/after counts use
`storage.begin_write` before those reads. Join the caller's transaction when one
already exists. Commit the jobs and queue events before starting dispatch.
Admin actions use `LibraryHandler._transaction` for one database operation
and `_enqueue_and_start` for work that starts immediately. Send success and
start dispatch only after commit. Takeout needs separate run-start,
import and terminal writes so the error record survives an import rollback.
Starting metadata reuses pending work of the requested kind, including manual
jobs. Force changes candidate selection only when that scope is empty; it is
never an instruction to delete a pending job.

Workers should be visible and interruptible from `/admin`. Queue counts, previews, timing estimates, stop buttons, and incrementally polled logs are part of the design, not just debugging conveniences. A server restart interrupts active in-process workers, so unfinished metadata, playlist, history, and placeholder recovery runs are marked interrupted during startup.

Automatic broadcast metadata rechecks follow `broadcast_polling` in the runtime
config. Recently watched broadcasts (seven days) and newly live streams (less
than 24 hours) are checked hourly; live streams aged one to seven days are
checked every six hours and older streams daily. Upcoming broadcasts are
checked hourly within 24 hours of their scheduled start, otherwise every six
hours. Missing start evidence uses the hourly cadence. Stable per-video hashed
UTC hour slots distribute the slower checks across hourly Updates; a scan in
the current slot satisfies that slot, including a full history-triggered scan.
Missed slots remain due after downtime. Manual force-refreshes and metadata
queued by new watch occurrences bypass this automatic-selection policy.

Confirmed unavailable videos cannot expose `live` or `upcoming` in
canonical upserts or browser/plugin read projections. A known livestream with
unavailable, deleted, or removed YouTube status and a completed Archivarix
lookup is displayed as ended in browser cards and facets. Retained recovery evidence
still qualifies after a later transient failure. Without a completed lookup,
the lifecycle stays unknown. The inference never supplies an end timestamp,
and a later available observation may restore an active status. Plugin workers
continue to plan from the observed state. Public
upcoming premieres remain upcoming even when not yet playable. Transient or
authentication failures without availability evidence preserve the previous
state. Broadcast polling uses direct watch-page metadata checks.

## UI Goals

The UI should be a dense local operations tool rather than a marketing page.

- Keep primary views immediately useful: unscoped search, scoped category lists, occurrence History, detail views, and the admin dashboard.
- Prefer local playlist navigation; provide separate external links for opening YouTube. A single-video detail card's title and separate YouTube action use the canonical bare watch URL and open in a new tab, while cards rendered inside a specific playlist may retain that playlist context in the external link.
- Show channel avatars and creator links when normalized channel metadata exists.
- Show actionable availability, visibility, and Archivarix status while keeping internal source and reconciliation-match labels out of the user interface.
- Keep controls and queues foldable on admin sections so status cards and run badges remain visible.
- Use cached thumbnails and avatars when available, but tolerate missing media gracefully.

## Prior Art

Most similar projects are archive or download oriented:

- Tube Archivist ([site](https://www.tubearchivist.com/), [GitHub](https://github.com/tubearchivist/tubearchivist)): self-hosted YouTube media server for downloading, indexing, searching, and tracking watched/unwatched archived videos.
- Pinchflat ([GitHub](https://github.com/kieraneglin/pinchflat)): self-hosted YouTube media manager for periodically archiving channels and playlists.
- MeTube ([GitHub](https://github.com/alexta69/metube)): web UI for yt-dlp downloads, including playlists, channels, thumbnails, and queues.
- Kaset ([GitHub](https://github.com/sozercan/kaset), [YouTube architecture](https://github.com/sozercan/kaset/blob/main/docs/youtube.md)): native YouTube client with an authenticated `WEB` InnerTube implementation, strict response parsers, and captured fixtures. Use it alongside yt-dlp as a reference for discoverable YouTube API capabilities, request profiles, authentication, continuations, and renderer changes; it is not a runtime dependency or an authority on YT Library behavior.
- YouTube History Analyzer ([GitHub](https://github.com/positron48/youtube-history-analyzer)): Takeout/watch-history analytics and reports.
- youtube-playlists-tracker-app ([GitHub](https://github.com/devbret/youtube-playlists-tracker-app)): playlist collection and viewing-progress tracking, especially for playthrough-style playlists.

These overlap with pieces of this project, but none appear to target the same combination of account-library mirroring, unavailable-video reconciliation, Archivarix recovery, Takeout/live-history reconciliation, and local metadata browsing without making downloading the center of the workflow.

## Watch Progress Design

The live History feed can expose a percentage through
`thumbnailOverlayResumePlaybackRenderer.percentDurationWatched` or
`thumbnailOverlayProgressBarViewModel.startPercent`. Store it on the matched
`history_events` occurrence. A manual video fetch cannot assign completion.
`watchEndpoint.startTimeSeconds` is a resume hint, not a reliable substitute
for the percentage or proof of time watched.

History cards retain per-occurrence progress. Canonical watch summaries derive
the maximum observed progress over applicable watches, not a second writable
value on `videos`. Do not apply that maximum to each occurrence in analytics.
See [Insights metric rules](YTI_PLAN.md#metric-rules) for evidence coverage.

## Time And Data Principles

- Store every exact instant as ISO 8601 UTC with a trailing `Z`.
- Store date-only YouTube history as `watch_date` with `watched_at = NULL`; ordinal preserves relative feed order.
- Detect the browser IANA timezone only when no saved value exists. Admin may override it.
- Convert exact timestamps for display, but never timezone-shift a date-only observation.
- Apply [field-specific authority](#source-authority-and-derived-state).
  Preserve reliable identity on failure; an authoritative negative can still
  clear a previously positive observation.
- When a video becomes unavailable, update playability and availability while retaining its last useful identity.
- When evidence is uncertain, preserve that uncertainty in membership or match fields instead of inventing an identity or timestamp.

## Operational Principles

- Use host-managed credentials, general proxy and pacing. Do not rely on a
  live network request for local browsing when only optional data needs it.
- Be polite with remote services: batch, delay, expose limits, and make workers stoppable.
- Follow the [working agreement](AGENTS.md#working-agreement) for service
  lifecycle and verification. Data-only changes normally need no restart.
- Treat `schema.sql` as the canonical fresh-install schema and preserve supported
  existing databases through ordered migrations in `database.py`. Every schema
  change must update `SCHEMA_VERSION`, provide a data-preserving migration, and
  include both fresh-bootstrap and upgrade-path tests. Reserve the SQLite
  writer and recheck the version before changing an older database. Schema,
  data and migration records must commit or roll back together, including
  multi-statement SQL and trigger definitions. Use `_migration_script` inside
  that transaction; `executescript` can commit pending changes first. Prepare
  missing columns on older tables before loading the current indexes and
  triggers. Each upgrade step records its version after its own work; never
  stamp the target version during bootstrap. Check the final version before
  committing.
- Keep personal artifacts out of Git: cookies, Takeout zips, SQLite databases, logs, and cached images.
