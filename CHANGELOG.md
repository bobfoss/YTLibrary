# Changelog

## 1.3.0

### Library isolation and reliability

YT Library 1.3.0 keeps requests, background jobs, credentials, and cached artwork tied to the library that started the work. It still runs one library per service. This release does not add profile selection.

### Before upgrading

- Back up your library database, configuration, and plugin data. **Check plugin paths before the first start.** If a plugin used an implicit location, [pin its existing JSON configuration](https://github.com/bobfoss/YTLibrary/blob/v1.3.0/README.md#pin-existing-plugin-data-before-upgrading). Unpinned plugins now default to `plugin-data/<plugin-id>/config.json` beside the library configuration. Old data is not moved or deleted, but a plugin can appear empty if it starts at a new location.
- **Breaking change for HTTP clients:** Read `service.libraryId` from `GET /api/admin/service/status`, verify the intended library, and send exactly one `X-YT-Library-Id` header on every POST, PUT, and DELETE. A missing, duplicate, or mismatched header returns HTTP 409. Verify the target before retrying. Ordinary read links still work.
- Restart the service and reload open browser tabs. On Windows, use `scripts\service.ps1 restart`. When upgrading from a service that could not identify its library, check the queue and any holds in Admin before choosing **Start queue**. Pending jobs stay in their original database.
- No new runtime dependencies, schema migration, or reimport are required from 1.2.0. The database remains at schema 40 and both plugin APIs remain at version 2. This is a core-only release.

### What changed

- Deleting a playlist keeps videos with notes or tags. Takeout ZIP and folder imports both preserve directly scanned playlist membership. Incomplete scans and conflicting duplicate entries no longer replace good membership evidence.
- History handles repeated visits and mixed timestamp precision more accurately. Search matches and highlights Unicode text consistently, and channel tab counts follow the same filters as their results.
- Clips retain zero-second start times, resolve by exact ID, and keep their own sort preferences. Cached thumbnails, including WebP, are served with the correct image type even on systems without a matching file registration.
- Queue recovery checks the library before resuming work. Failed sign-ins preserve affected jobs for retry, and Admin uses the same log filters for live updates and older pages.
- Interrupted database upgrades roll back together so they can be retried. Failed or incomplete account snapshots preserve existing subscriptions.
- Admin identifies development builds with the number of commits since the release tag and the short commit hash.

## 1.2.0

### Search and playback

- Search and channel results collect matching titles, descriptions, notes, tags, subtitles, comments and live chat on one card per playable. Open a matched conversation or transcript at the highlighted passage. Clips remain separate.
- Search channel names and IDs independently of titles. Filters appear beside their collections. Changing a video filter on a channel keeps you on that channel.
- Cards share thumbnails, channel identity, playback details, publication dates and copyable IDs. Timestamp links in notes open the corresponding playback position. History retains individual visits.
- With Music enabled, combined results label tracks with listening activity as Music. Watches and listens stay separate, with the latest activity first. Insights can display estimated viewing time and coverage.

### Channels and collection reliability

- Open channels on History, sort channels by subscription date, and filter by notification setting.
- Admin saves settings as they change and retains the last successful cookie check. Proxy address edits wait five seconds before validation.
- Queue processing stops on a YouTube cookie rejection, bot challenge or HTTP 429. Resolve the problem before restarting the queue. Recently ended broadcasts support scheduled checks for delayed captions and recorded chat.
- A failed optional search provider can report partial results without blocking unrelated searches.

### Upgrade and compatibility

- Back up the library database, plugin data and configuration before upgrading. Install the updated requirements, including yt-dlp 2026.11.23 or later, then restart YTL. Normal startup upgrades the database in place.
- Schema 39 stores last-valid cookie checks. Schema 40 distinguishes worker outcomes by scope. Neither change requires reimporting history.
- Python and browser plugin APIs remain at version 2. Newer plugin packages can require additional host features. Upgrade YTL before installing those packages. Existing plugins and their data remain independently managed.

## 1.1.0 — 2026-10-23

### Playlist membership and dates

- Reconcile playlist memberships in place, preserving dates through scans and
  reorders; protect ambiguous duplicate and incomplete observations.
- Add membership First seen, added-date provenance, and stable YouTube occurrence
  IDs. First seen is recorded only for new members after a complete baseline,
  without backfilling observation times onto existing undated members.
- Enrich missing added dates through optional API access, Music web evidence,
  and Takeout. The Advanced API option defaults off; broad account collection
  remains an explicit CLI action.
- Display Date added or First seen on playlist member cards and use that same
  date for chronological member sorting. Preserve date-only precision and keep
  membership dates out of unrelated video views and compact cards.
- Retain occurrence IDs from verified API playlist-item identifiers, with guarded
  matching that avoids transferring dates between ambiguous duplicate entries.
- Track independent 24-hour API and Music web date-collection cooldowns. Manual
  playlist-member scans bypass them; skips log the source and next eligible time.
  Cancellation clears only the interrupted source's timer. Header-only scans
  remain excluded from member-date collection.

### Search and plugin reliability

- Isolate optional plugin search failures so ordinary searches can return the
  available results. Clearly mark partial results and unknown facet counts,
  preserve error explanations and recovery controls, and avoid caching partial
  responses or showing stale cards after a blocked search.
- Keep explicit include/exclude filters strict when a required source is
  unavailable rather than silently broadening results.
- Support persisted plugin search options across matching, result hydration,
  URLs, pagination, and caches.
- Add a shared authenticated YouTube account-identity lookup for plugins. Cache
  invalidation follows cookie content/path and proxy changes, including changes
  during verification; failed lookups do not reuse stale identity.

### Interface and maintenance

- Link channel detail titles directly to YouTube while preserving internal
  navigation from channel list cards.
- Show OAuth readiness beside the cookie statuses when the API checkbox is
  selected, with access-token expiry in the configured display timezone.
  Cookie timestamps are labeled `checked:` and OAuth expiry is labeled
  `expires:`. Status polling is a local credential check, not live Google
  verification, and does not refresh tokens or make API requests. API setting
  changes still require Save.
- Update repository links and catalog refresh for the renamed GitHub repositories
  while retaining immutable plugin release URLs, artifact hashes, and package IDs.
- Document maintainer GitHub/OAuth access and scoped comment-discovery refreshes.

### Compatibility and upgrading

- Application version is **1.1.0**; Python and browser plugin APIs remain **2**.
- Database schema advances from **36 to 38**. Migrations add membership date,
  provenance, occurrence-identity, scan-completeness, and per-source cooldown
  bookkeeping while preserving existing memberships and dates. No rebuild or
  re-import is required. The version bump itself adds no further migration.
- Back up the configured database before upgrading and restart the service after
  updating. On Windows, use `scripts/service.ps1 restart` to preserve queue intent.
  Existing settings and plugin activation are retained; API collection remains
  opt-in and disabled by default for other installations.
- Maintainer-only date backfills, OAuth credentials, and runtime data are not
  distributed with this release. Plugin repositories are versioned separately.

## 1.0.0 — 2026-10-03

First versioned YT Library release, establishing the current application as the
1.0 baseline. Future browser URL changes preserve existing links or provide
redirects; retired pre-1.0 routes are not restored retroactively.

### Included in the baseline

- Local-first, paginated browsing and search across videos, clips, playlists,
  channels, and watch-history occurrences, with notes, tags, and history heatmaps.
- Persistent metadata/recovery queues, scheduled updates, adaptive live-stream
  refreshes, and source-faithful metadata decorators and playlist change dates.
- Optional, independently maintained plugins with versioned host APIs and
  Windows Advanced Admin installation, updates, activation, and code-only
  removal. Editable installations are protected and plugin data is retained.
- Serialized Windows service control, optional persistent service supervision,
  restart diagnostics, and preservation of queue intent.
- GPL-3.0-or-later licensing for YTL and the five published plugins.

### Version identification and compatibility

- `yt_library.__version__` is the canonical application version: `1.0.0`.
  `yt_library_manager.py --version`, browser/Admin headers, and the status
  API's `service.version` report it without deriving it from the database.
- Database schema remains **36**; Python and browser plugin APIs remain **2**.
  This version-label change requires no data migration or re-import.
- Restart the service after updating so the running UI/API reflects the new
  application version. Existing configuration and plugin activation are retained.
