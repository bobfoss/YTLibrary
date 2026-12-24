# YT Library Manager

Current version: **1.3.0**. See [CHANGELOG.md](CHANGELOG.md) for release notes.
Run `.\.venv\Scripts\python.exe yt_library_manager.py --version` to identify
your checkout; the browser header and service status API report the same version.
Admin also shows the commit count and short hash (for example, `v1.2.0 +117 43c4afe`)
when the service starts ahead of the matching local release tag. Hover over
the version for the full description. At the tag or without Git history,
Admin shows only the release version. Restart to pick up a new commit.
Starting with 1.0, changes to browser URLs preserve existing links or provide
redirects. Application, database schema, and plugin API versions are independent.

Licensed under the GNU General Public License, version 3 or (at your option)
any later version (`GPL-3.0-or-later`). See [LICENSE](LICENSE). Distributed
without any warranty; see the license for details. Third-party dependencies
retain their own licenses.

YT Library Manager is a local Python web app for browsing, enriching, and reconciling a personal YouTube library. It combines current playlist data, live YouTube history pulls, Takeout watch history, cached thumbnails, metadata and recovery fetches, and an admin dashboard into one local interface.

## Features

- Start in Search or narrow it to Videos, Playlists or Channels. A matching
  video can show multiple reasons for a match on one card.
- Unquoted words match the beginnings of words, in any order within one field.
  For example, `live str` matches “Streaming live” and “Live music stream”.
  It skips “Olive stream” because “live” starts inside “olive”.
- Put a phrase in double quotes to require consecutive whole words in order.
  `festival "live stream"` requires both parts in the same field, in either
  order. It matches a title like “Live stream from the festival”. Use
  `"stream"` to find that single word and skip “streaming”.
- **IDs** accepts a fragment anywhere in an identifier. Put the complete ID
  in double quotes to require an exact match.
- Use `festival -"live stream"` to exclude that phrase in any selected field.
  A title like “Festival live video stream” still qualifies.
- Exclude a prefix with a leading minus sign. For example, `festival -live -remix`
  searches for `festival` and drops results matching either exclusion in any
  selected field. Use `-remix` alone to browse everything else. The minus
  sign must touch the word. `- live` and `live-stream` stay literal. Type
  `\-example` to search for a literal leading minus, including in an ID.
- Browse playlist members, including unavailable entries retained as evidence.
- See the last known playlist change on playlist cards without treating a
  routine scan as a change.
- Add searchable notes and reusable tags to videos, clips, playlists, and channels.
  On video and track cards, click a note timestamp such as `12:36` or `1:02:03`
  to open YouTube at that point. Clip note timestamps count from the start of
  the clip when its source video and start time are known.
- Browse History by occurrence, including repeat watches, with a daily heatmap
  and filters independent of Search.
- Compare watches and Music listens on one timeline. Teal circles mark watches
  and amber diamonds mark listens on mixed cards. Hover over a group for dates
  and counts. Video and Music track details use the same all-time scale as
  detailed Search cards. Clip details show activity for the source video.
- Import YouTube Takeout history zip files without extracting them first.
- Collect exact YouTube watch and channel-subscription timestamps from Google My Activity directly into SQLite.
- Collect subscription, owned-playlist creation, and playlist-item-added timestamps through the YouTube Data API.
- Reconcile date-only live YouTube history observations with precise Takeout watch timestamps.
- Cache video thumbnails and creator channel avatars locally.
- Show YouTube's Auto-dubbed audio disclosure on video cards and details.
- Filter videos by YouTube reaction, including Likes, without maintaining a
  second copy of the Liked videos playlist.
- Monitor and control the persistent queue for playlist scans, metadata fetches, history verification, and unavailable-video recovery from the admin page.

## Project layout

Use `yt_library_manager.py` for commands. The browser loads navigation first,
then requests paged results and details as needed. Optional plugins are
installed separately and enabled explicitly. The library works without them.

- [Setup](#setup) and [optional plugins](#optional-plugins): local operation.
- [Contributor workflow](AGENTS.md): how to investigate, scope and verify a change.
- [Design guide](design.md#design-principles): ownership, shared behavior,
  [module map](design.md#system-shape) and plugin contracts.
- [Development state](DEVELOPMENT_STATE.md): current implementation and caveats.
- [TODO](TODO.md): outstanding work and deferred decisions.

Keep the generated `yt_library.config.json`, database, cookies, credentials,
Takeout exports, cached assets and logs local and uncommitted.

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Run the application from this environment. The application imports the
`yt_dlp` Python module, so a standalone `yt-dlp.exe` on `PATH` is not a
substitute for installing `requirements.txt` into the active interpreter.

For development, install the development requirements and run Ruff alongside
the standard test suite:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m ruff check .
```

Keep a Netscape-format YouTube cookie file in the project directory or pass its path with `--cookies`.
Authenticated yt-dlp calls use a temporary copy so yt-dlp cannot rewrite the
configured cookie export. Install Deno for yt-dlp's recommended JavaScript
challenge runtime; the `yt-dlp[default]` dependency includes the matching EJS
challenge scripts.

## Run Locally

```powershell
.\.venv\Scripts\python.exe yt_library_manager.py
```

For persistent background operation on Windows, use the checked-in service
utility:

```powershell
.\scripts\service.ps1 status
.\scripts\service.ps1 start
.\scripts\service.ps1 restart
.\scripts\service.ps1 stop
```

Keep the project venv in place for all controller commands, including status.
The controller reads the configured endpoint and library paths using the same
Python helpers as the application, without starting it.

The restart action preserves the worker queue's running state, launches the
project venv without a visible console window, redirects service output under
`.codex\service-logs`, verifies the replacement process, and records control
transitions in `.codex\service-logs\service-control.log`. Previous runs remain
available under `.codex\service-logs\archive`; retention is bounded to the most
recent 20 runs and 250 MiB, while always retaining the newest archived run.

Stop the service **before** changing the configured database or listener.
Automatic resume requires the same configuration file and database paths.
The controller refuses to operate on a listener reporting a different library.
An old listener without a library ID can still be stopped or replaced; neither
it nor an unbound saved flag authorizes starting the queue. After that upgrade,
check the library and any holds in Admin, then choose **Start queue** if
appropriate. The jobs remain in their original database.

**API clients:** Before writing, read `service.libraryId` from
`GET /api/admin/service/status` and confirm you are targeting the intended
library. Keep that value for the operation and send it in a single
`X-YT-Library-Id` header on every POST, PUT and DELETE. Older clients
without this header must be updated. A 409 with `X-YT-Library-Changed: 1`
means the request was refused before processing. Check the target again;
never replay a write automatically against a different library. Reload old
browser tabs after upgrading. Ordinary read links still work.

`status -Json` reports the configured `LibraryId`, whether a live listener
confirmed it (`LibraryVerified`), observed `QueueRunning`, and whether the
controller would preserve a run request (`QueueShouldRun`). A manual pause or
an ongoing stop takes priority over the last observed running flag; a blocked
proxy or interrupted restart can still have a pending request.

### Optional Windows auto-start service

The same controller can use Windows Service Control Manager for startup at
boot, persistence across interactive/RDP sessions, and crash recovery. The
Windows service is only the lifecycle host: `scripts\service.ps1` remains the
single operational interface and retains its queue handling, readiness checks,
cross-session lock, and contention feedback. In this mode, a controller restart
keeps the Windows service host running and asks it to replace the supervised app
process, then verifies the new PID and restores the prior queue intent.

Installation is opt-in and must be run once from an elevated PowerShell window:

```powershell
Set-Location "C:\path\to\YT Library"
.\scripts\windows-service.ps1 install
.\scripts\service.ps1 status
```

The installer prompts for the current Windows account's actual password. A
Windows Hello PIN is not an account password and will not work. It grants that
account **Log on as a service**, registers an automatic delayed-start service,
allows the same non-elevated user to query/start/stop it through the controller,
configures SCM crash recovery, preserves the queue's current run/stop intent,
and verifies the live API. The password is passed as a `PSCredential`; it is
not written to repository files, logs, or command-line arguments.

After installation, use the ordinary controller from any thread without an
elevated shell:

```powershell
.\scripts\service.ps1 status
.\scripts\service.ps1 restart
```

If the Windows account password changes, refresh the credential from an
elevated PowerShell window:

```powershell
.\scripts\windows-service.ps1 update-credential
```

To remove auto-start and return to the existing direct background mode, run:

```powershell
.\scripts\windows-service.ps1 uninstall
```

Uninstall restores direct mode and preserves whether the worker queue was
running. It intentionally leaves the **Log on as a service** right in place
because that account-level right may be used by another service. Status is
read-only and never needs elevation:

```powershell
.\scripts\windows-service.ps1 status
```

With no command, the app creates `yt_library.config.json` if needed, initializes
or migrates `yt_library.sqlite3`, and serves the local UI. Selected defaults
from the generated configuration:

```json
{
  "database": "yt_library.sqlite3",
  "youtube_cookies": "yt_cookies.txt",
  "my_activity_cookies": "my_activity_cookies.txt",
  "archivarix_cookies": "archivarix_cookies.txt",
  "youtube_oauth_client_secrets": "youtube_oauth_client_secret.json",
  "youtube_oauth_token": "youtube_oauth_token.json",
  "youtube_data_api_enabled": false,
  "thumbnail_dir": "thumbs",
  "archivarix_thumbnail_dir": "archivarix_thumbs",
  "video_thumbnail_dir": "video_thumbs",
  "takeout_dir": "takeout",
  "host": "127.0.0.1",
  "port": 8765,
  "display_timezone": "",
  "week_start": "sunday",
  "search_card_layout": "grid",
  "playlist_card_layout": "grid",
  "history_card_layout": "compact",
  "channel_playlist_card_layout": "grid",
  "channel_playlisted_video_card_layout": "grid",
  "channel_history_card_layout": "detailed",
  "sort_preferences": {},
  "search_filter_tree_expanded": [
    "kind:videos",
    "kind:playlists",
    "kind:channels"
  ],
  "update_frequency": "off",
  "update_hour_minute": 0,
  "update_time": "03:00",
  "use_proxy": false,
  "proxy": "",
  "dispatch_mode": "delay",
  "job_dispatch_delay_seconds": 5.0,
  "request_delay_min_seconds": 6.0,
  "request_delay_max_seconds": 10.0,
  "youtube_max_in_flight": 10,
  "archivarix_max_in_flight": 1,
  "archivarix_request_timeout_seconds": 15.0,
  "archivarix_stream_timeout_seconds": 30.0,
  "archivarix_retry_attempts": 3,
  "archivarix_retry_backoff_seconds": 2.0
}
```

Existing command-line options still work as one-off overrides, and `migrate`
remains available for explicit setup or upgrade runs.

Put `--config` before the command. Relative paths in that file are based
on its directory. Relative command-line overrides are based on the directory
where you invoke the CLI, including cookie and thumbnail paths saved with a
queued job. Overrides are not saved as preferences.

Thumbnail folders can live outside the installation. Set `thumbnail_dir`
for playlist covers, `video_thumbnail_dir` for videos and channel avatars,
and `archivarix_thumbnail_dir` for recovered images. The browser uses the
selected library's folders only. If you previously stored files in the
installation defaults, point the settings to those folders or copy the
images to the configured locations. An import with a different `--thumbs`
folder does not change where the service looks for images.

`scan-hidden` and `recover-missing-thumbnails` queue jobs in the selected
database. They use the running service only when it confirms the same
configuration file and database. If the listener refuses the connection,
the CLI runs just its selected jobs locally. An explicit `--db` different
from the configured database also selects local execution; use that only
for a separate database with no running dispatcher.

If the listener times out, is restarting, reports a different library or
cannot confirm its identity, the CLI stops without starting another worker.
Pending work stays queued. Check `--config`, host and port, and restart an
older service with the matching code before retrying.

`archivarix-thumbnails` is a separate manual search by playlist title.
It uses current unavailable counts, including explicit unidentified slots.
`--limit` selects the most affected playlists first (zero means all).
It may cache candidate images for videos outside the library but only saves
recovery evidence for existing videos. It neither queues a scan nor checks
whether archived video media is available.

Existing databases are supported through versioned migrations in
`yt_library/database.py`. Schema changes must preserve the fresh-install shape
in `schema.sql` and provide an upgrade path for supported prior versions.
Playlist cards show **Last updated** only when the database has defensible
change evidence: an exact playlist creation or item-added timestamp, a retained
historical count-change event, or a structural/metadata difference detected
after an authoritative baseline. First observations and identical rescans leave
the value unknown or unchanged; `playlist_scans.scanned_at` remains the separate
last-observed scan time. The playlist **Newest** and **Oldest** search sorts use
this same displayed value; playlists without change evidence sort after dated
playlists in **Newest** order. `playlists.youtube_updated_date` separately stores
YouTube's own displayed playlist-update date when the authenticated web surface
provides one. Relative labels such as `Updated today` are resolved in the
configured display timezone and stored as an ISO date without inventing a time.
If YouTube keeps a relative label after local midnight and later increments its
wording, the stored source date can correct backward by one day. The separate
**YT Last updated** value is temporarily shown on playlist cards and playlist
detail pages for comparison, but does not drive playlist ordering.

The default host binds only to the local loopback interface. To expose the app
through Tailscale without binding other interfaces, set `host` to the machine's
Tailscale IPv4 address.
If `display_timezone` is empty, the browser detects an IANA timezone on first
load and saves it to the config file.
`week_start` controls whether history heatmaps place Sunday or Monday in the
top row.
Card selectors save independent layouts for Search, playlist detail, History,
channel playlists, channel playlisted videos and channel history immediately
without changing the current URL.
Sort selectors save independent preferences for broad Search, scoped
categories and playlist-detail video lists in `sort_preferences`.
Playlist and channel groups with children have independent disclosure controls.
Collapsed branches persist in `navigation_group_tree_collapsed`; newly imported
groups remain expanded until the user collapses them.
The Admin **Update** action incrementally discovers new playlists, fetches recent
history, rescans playlists that are new, failed, or have a reported-count
mismatch, and enriches metadata that has never been fetched. Metadata requested
for new History events also refreshes reaction state. The expensive Liked videos
system-playlist scan is reserved for Initialize and the explicit **Scan all
playlists** action. Set `update_frequency` to `off`, `hourly` (at
`update_hour_minute`) or `daily` (at `update_time`) in the display timezone.
Older daily schedule settings are migrated when the configuration is loaded.

Each manual or scheduled **Update** also checks for missing captions and
recorded chat on recently ended streams when those plugins are enabled.
Both plugins can retry after six hours by default, within the same 72-hour
window from the end of the broadcast. The first Update after the cooldown
can queue the retry if the stream is still within that window. With scheduling
off, click **Update** to run this check. **Start queue** processes queued work.

Set `use_proxy` to `true` and `proxy` to a URL such as
`socks5h://127.0.0.1:1080` to route every outbound YouTube and Archivarix page,
API, stream, thumbnail, and yt-dlp request through a SOCKS5 proxy. Use a port
from 1 to 65535 and percent-encode special characters in credentials.
Use `socks5h` for proxy-side DNS resolution. The Admin Advanced panel has tabs for controls
and the YouTube, Google, and Archivarix cookie files. Cookie updates are
validated as Netscape exports and saved atomically; existing cookie values are
never sent back to the browser. Advanced header settings save automatically.
The proxy address appears under **Use proxy**. After five seconds without
typing, YTL validates the address and applies it if valid. An error above the
field leaves the last saved configuration in effect. Changing the active proxy
restarts the service so all network clients use the saved configuration.
`dispatch_mode` selects one of two queue policies. In `delay` mode,
`job_dispatch_delay_seconds` spaces every worker launch, regardless of worker
type. In `throttle` mode, jobs launch without that dispatch delay and every
direct YouTube, Archivarix, and yt-dlp request passes through one global
randomized request gate using `request_delay_min_seconds` and
`request_delay_max_seconds`.
The domain-based `youtube_max_in_flight` and `archivarix_max_in_flight` settings
still cap concurrent jobs. Lowering a cap does not stop active jobs; it prevents
new jobs from launching until the active count falls below the new limit.
The Admin worker queue exposes the two policies as stacked **Dispatch mode**
radio choices, along with both in-flight caps. Changes are saved to the config
file and update an active dispatcher and request pacer without restarting the
service.
YouTube authentication failures and bot challenges put the queue on hold.
Correct the problem and use **Start queue** to resume; scheduled Updates do not
release the hold. HTTP 429 stops the current run and retains interrupted work
for retry. Public-only yt-dlp clients are diagnostic, not a substitute for
authenticated metadata or reaction state.
Legacy per-site dispatch and jitter settings are migrated automatically: the
largest prior site delay becomes the global job delay, and the largest prior
minimum and maximum become the shared throttle range.

Open:

- `http://127.0.0.1:8765/` for the library browser.
- `http://127.0.0.1:8765/history` for watch history.
- `http://127.0.0.1:8765/admin` for worker controls and logs.

## Useful Commands

```powershell
$files = @("yt_library_manager.py") + (Get-ChildItem yt_library -Filter *.py | ForEach-Object { $_.FullName }) + (Get-ChildItem tests -Filter *.py | ForEach-Object { $_.FullName })
.\.venv\Scripts\python.exe -m py_compile @files
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe yt_library_manager.py migrate
.\.venv\Scripts\python.exe yt_library_manager.py import-history
.\.venv\Scripts\python.exe yt_library_manager.py collect-my-activity
.\.venv\Scripts\python.exe yt_library_manager.py authorize-youtube-data-api
.\.venv\Scripts\python.exe yt_library_manager.py collect-youtube-data-api
git diff --check
```

`import-history` reads all Takeout zips in the selected path, skips duplicate
watch events, imports playlists and subscriptions, then reconciles exact
Takeout times with live-history ordinals. New exact watches use the library
display timezone for their calendar day. Changing that timezone refreshes
dates for exact watches without shifting date-only plays. Reimporting an
existing watch skips it. The importer uses the latest archive with
a playlist index and skips unrecognized playlist filenames. If a ZIP is
damaged, replace it with a complete export and retry. Admin reports a failed
run; the incomplete import does not commit partial library data.

`import-takeout --takeout PATH` reads an extracted folder containing
`playlists/playlists.csv`. It can seed unmatched files with filename-derived
IDs. Both commands seed membership for playlists without a scan. After a
scan, the export can supply missing dates for unambiguous matches but cannot
replace the member list. A deleted playlist remains deleted.

### Personal activity and library dates

`collect-my-activity` reads the structured bootstrap data behind the signed-in
[YouTube My Activity page](https://myactivity.google.com/product/youtube). Unlike
the visible page, which rounds times to the minute, the bootstrap records include
an exact UTC timestamp. Google can expose multiple opaque tokenized records for
one occurrence, so the collector identifies a watch by video ID plus its exact
timestamp. The same stream includes timestamped `Subscribed to` events when
Google exposes them.

Export a separate Netscape-format cookie file that includes `google.com` cookies
to `my_activity_cookies.txt`, then run:

```powershell
python yt_library_manager.py collect-my-activity
```

The command writes normalized evidence directly to dedicated SQLite source
tables and projects watch events into canonical history and subscription events
onto channels. It stores a hashed exact-occurrence identity and is idempotent,
including when Google repeats the occurrence under different opaque tokens. By
default it fetches at most 25 pages and reports whether the collection overlaps
stored events. A non-overlapping run is preserved but logged as a possible
coverage gap.

For a bounded historical backfill, follow Google's structured continuation pages:

```powershell
python yt_library_manager.py collect-my-activity --max-pages 10
```

`--max-pages` includes the initial page. The command validates every continuation
response and rejects token loops and pages that make no progress. It reports
whether older activity is still available; increase the bound until it reports
that it reached the end.
Each invocation starts at the newest page, so progressively larger bounds refetch
and deduplicate the already-seen prefix. The collector keeps the stable exact
occurrence ID as source identity, replaces matching YouTube date-only occurrences
with the exact event
while retaining their ordinal and progress fields, and merges a matching Takeout
event by video ID and UTC second. This prevents a later Takeout import from
duplicating the same watch. Retain Takeout until the My Activity continuation
backfill reaches the end of the available history.

A saved signed-in page can be tested without a network request using
`--html path\to\my-activity.html --max-pages 1`; saved HTML supports only one page.

The YouTube Data API supplies the authoritative current subscription snapshot
and its subscription `publishedAt` dates, plus owned-playlist creation dates and
playlist-item-added dates. Enable YouTube Data API v3 in a Google Cloud project,
create an OAuth client for a desktop application, and save the downloaded client
file as `youtube_oauth_client_secret.json`. Then authorize the read-only grant:

```powershell
python yt_library_manager.py authorize-youtube-data-api
python yt_library_manager.py collect-youtube-data-api
```

The first command opens Google's OAuth consent flow and saves the refreshable
token locally. The second explicitly imports the broad account snapshot.
A complete empty subscription list clears subscriptions. If a page is missing
its list, has invalid or duplicate channels, or disagrees with a reported
total, collection stops without applying the snapshot. Retry the command.
Normal Update does not import this snapshot. To collect missing
playlist-member added dates automatically, enable **Use YouTube Data API for
playlist dates** in Advanced Admin. It saves automatically and defaults off.
Successful member
scans try the configured API grant when enabled, then authenticated Music web
evidence for unresolved dates. Missing/rejected credentials fall back safely;
no consent window opens during background work. Takeout's Playlist Video Creation
Timestamp also supplies added-date evidence. Existing reliable dates are preserved.
API collection also retains verified playlist occurrence IDs when the returned
identity matches an existing membership; it does not require extra API requests.
Automatic date attempts have separate 24-hour cooldowns for the API and Music
web, so enabling API access is not blocked by an earlier Music attempt. Manual
playlist-member scans bypass the cooldowns. Automatic skips are logged with the
source and next eligible time; header-only scans do not collect member dates.
When the API option is checked, Admin shows **OAuth** beside the cookie statuses.
This reports local credential readiness and access-token expiry (in parentheses),
not live Google verification. An expired access token with a refresh token shows
**refresh on next use**; status polling never refreshes credentials or calls the
API.

Grid and detailed playlist-member cards show **Date added**, or **First seen**
when only that is known.
First seen is recorded for new members after an established complete scan, not
backfilled onto every existing member. Neither date is fabricated for baseline
members. Member date sorts use the same displayed value, with unknowns last.

Channel date sorting uses the My Activity subscription date as the gold standard, then
the Data API subscription date, then a first watch observed directly in history.
Metadata and playlist backfills do not assign channel first-seen dates.
On the Channels page, **Recently subscribed** lists current subscriptions by
recorded subscription date, newest first. Undated subscriptions follow, then
other channels. Ties within each group sort by channel name.
Expand **Subscription → subscribed** to filter by YouTube's notification setting.
**Unknown notification setting** includes subscribed channels whose bell setting
has yet to be recorded. The **non-subscribed** checkbox is independent.

### Adaptive broadcast checks

Update rechecks recently watched broadcasts (within seven days) and newly live
streams hourly. Streams live for one to seven days are checked every six hours;
older streams daily. Upcoming broadcasts are checked every six hours until
within 24 hours of their scheduled start, then hourly. Slower checks are spread
across hourly Updates using stable per-video time slots. Manual Refresh and new
watch-history metadata jobs still run normally. These defaults can be overridden
through the `broadcast_polling` object in `yt_library.config.json`.

Unavailable videos no longer display as live or appear in active-live results.
They retain their identity and known timestamps, without an invented broadcast
end time. These checks use the existing direct-page fetches and require no API
key or OAuth setup.

## Testing

See [Testing guidelines](AGENTS.md#testing-guidelines) for the full commands.
The Python `unittest` suite includes browser JavaScript checks using Node.js.
Tests use local fixtures, never real cookies, network requests or personal data.
For browser changes also run the [full-document tests and JavaScript coverage gate](tests/README.md#browser-documents).

## Data Notes

Takeout remains the historical seed for exact watch times until a My Activity
continuation backfill reaches the end. My Activity is the prospective exact-time
source. Live YouTube history is useful for recent observations and ordering, but
it may only provide date-level data. Stored `time_precision` distinguishes
exact times from dates. History exposes `time_quality` without treating fetch
time as watch time. Watch progress belongs to an occurrence, not the video.

Recent history fetches use 200-entry batches and stop after two consecutive complete days have the same per-video occurrence counts as the prior YouTube observation. Full history verification retains 1,000-entry batches and scans to the end. A live watch occurrence is reused by video ID, local watch date, and occurrence number within that video/day group; `youtube_ordinal` records current display order and is not event identity.

The database stores canonical video metadata once in `videos`; playlist membership and history events link to that entity. User-authored notes attach to canonical videos, clips, playlists, and channels rather than individual watch occurrences. Tags are normalized once and linked to those entities through dedicated relationship tables. Note text is indexed with SQLite FTS5, while tag names use their normalized representation for search and suggestions. Metadata revisions are intentionally discarded, except that the last useful state is retained when a video becomes unavailable. Exact timestamps use ISO 8601 UTC. The configured display timezone lives in `yt_library.config.json`; the UI can update it from Admin.

If a playlist is deleted, its own note and tags go with it. A video with a
note or tag of its own stays searchable even if that was its last playlist
and you never watched it. Tags used elsewhere remain available.

## Optional plugins

The [release catalog](plugins/catalog.json) covers these plugins:
[YT Comments](https://github.com/bobfoss/YT-comments),
[YT Live Chat](https://github.com/bobfoss/YT-live-chat),
[YT PocketTube](https://github.com/bobfoss/YT-pockettube),
[YT Subtitles](https://github.com/bobfoss/YT-subtitles),
[YTLLM](https://github.com/bobfoss/YT-llm),
[YT Music](https://github.com/bobfoss/YT-music), and
[YT Insights](https://github.com/bobfoss/YT-insights).
YTL and its catalogued plugins use `GPL-3.0-or-later`. The plugin releases
provide verified wheels and source tarballs. On Windows, open **Admin → Advanced
→ Plugins → Install and manage plugins**. Choose **Install**, then **Enable**
when ready. Update, Disable, and Remove code are available for installed plugins.
PowerShell 7 and YTL's project `.venv` are required; install `requirements.txt`
after pulling changes. Other platforms retain manual pip installation.
If you installed YTL from the 1.2.0 tag, choose **Refresh catalog** to
see the new packages. Admin selects the newest compatible version for your host.

The controller downloads and checks packages while YTL remains online, pauses
workers, restarts into offline maintenance before any plugin is imported, checks
service/plugin health, and restores the queue's previous running intent. Admin
reconnects after restart and shows durable progress/errors. Rapid or overlapping
requests are rejected. **Refresh catalog** fetches the maintained GitHub catalog;
a failed refresh preserves the existing catalog. Only exact approved releases
are accepted, not arbitrary URLs or pip commands.

During the brief pause before restart, browsing stays available while the
server is online. If a save (including notes and tags) returns HTTP 409 for
maintenance, keep the edit and retry after restart. Queue stop and maintenance
recovery remain available. Manage packages and refresh the catalog from the
standard configured service. A different config, listener or service path
override makes the catalog read-only. If startup reports pending maintenance,
finish recovery with the standard service before retrying a custom launch.

Admin installs start disabled. Hosted plugins, including editable installs,
default to `plugin-data/<plugin-id>/config.json` next to the active YTL config.
Override the root with `plugin_data_directory`. Explicit plugin config paths
take precedence. [Pin earlier implicit paths before upgrading](#pin-existing-plugin-data-before-upgrading).
Removing code never deletes plugin configuration or databases;
reinstalling reuses them. Development/editable
checkouts display their source paths and are protected from Update and Remove.
Unlisted plugins remain manually managed.

Packages are trusted Python code running with YTL's permissions, not sandboxed
extensions. Existing dependency versions are pinned; conflicts fail rather than
silently changing core or another plugin. Update needs an approved prior wheel
for rollback. A failed package replacement can restore that wheel **before**
activation; startup failures do not roll back plugin databases or migrations.
Inspect the reported runtime error and disable a faulty plugin before retrying.

Operations and controller logs live in `.plugin-manager/<operation-id>/` and
are local-only. If a controller is interrupted, use **Reconnect maintenance
controller**. An interrupted apply is never blindly repeated: the next startup
disables the affected plugin and reports that manual inspection is needed.
`scripts/service.ps1 start` restores any pending service/queue recovery.
See [the architecture](design.md#plugin-distribution-and-management).

### Plugin packaging and installation preflight

For maintainer CI, release rehearsals, tags and catalog review, see
[Releasing YT Library and plugins](RELEASING.md). The Admin catalog is
independent of GitHub repository visibility.

Maintainer tools run from the YTL repository and require `requirements-dev.txt`.
They do not stop the service, change plugin activation, or replace installed
plugins. Start with the read-only inventory and catalog validation:

```powershell
.\.venv\Scripts\python.exe scripts/plugin_packages.py inventory
.\.venv\Scripts\python.exe scripts/plugin_packages.py catalog
```

The inventory identifies PEP 660 editable checkouts as protected **development**
installs. Unrecognized origins outside the active environment are protected too.
Versions come from installed distribution metadata; editable metadata can lag
the source's current version until explicitly reinstalled by its developer.

Build a release candidate from a clean, committed plugin checkout:

```powershell
.\.venv\Scripts\python.exe scripts/build_plugin_release.py "..\YT Comments" comments --destination ".codex\plugin-release-candidates\comments"
$wheel = Get-Item ".codex\plugin-release-candidates\comments\*.whl"
.\.venv\Scripts\python.exe scripts/smoke_plugin_wheel.py $wheel.FullName
```

The builder uses `git archive`, builds a source tarball and then a wheel from
that tarball, and produces `release.json` plus `catalog-candidate.json` with
the exact source commit, compatibility declarations, sizes, and SHA-256 hashes.
The version must be new. Existing output directories are never overwritten. These are **candidates**:
the generated GitHub release URLs do not exist until explicitly published.
Publish the exact tested files against a matching version tag/commit, verify
their downloaded hashes, and only then approve the release in the bundled
catalog. Publishing/tagging/pushing is not performed by these tools.

Inspection never imports plugin code. The separate smoke tool **does execute
the selected wheel**, so use it only for trusted maintainer-built artifacts.
It installs into a disposable target, imports the wheel rather than the editable
checkout, verifies assets and declarations, and tests startup/status with fresh
external configuration. It uses the maintainer environment's dependencies and
does not replace a clean-environment dependency-installation test.

For an approved catalog release, `scripts/plugin_packages.py prepare ID VERSION
--destination PATH` verifies the artifact, checks Python/API/host-feature
compatibility, and runs pip's wheel-only dependency dry run. It considers core
requirements and other installed plugins' extras, pins existing dependencies,
and refuses to replace development installs or accept an older/same version.
The configured outbound proxy applies. Maintainers may select a candidate via
`--catalog PATH --local-wheel PATH`; the local wheel must still match the
catalog's filename, size, hash, identity, and compatibility metadata.

Preparation writes a wheel and `plan.json` into a new directory, with the
environment snapshot and proposed dependencies. It does **not** install or
enable anything, create plugin data, download the remaining dependency wheels,
or guarantee that a later environment is unchanged. The Admin maintenance
controller adds dependency-wheel downloads, environment revalidation, coordinated
service replacement, offline installation, and activation verification. Its
implementation lives in `yt_library/plugin_installation.py`; the preparation
CLI remains intentionally non-mutating. Keep personal preparation outputs under
ignored `.codex/`.

YT Library discovers separately installed plugins through the
`yt_library.plugins` Python entry-point group, but loads only plugins explicitly
enabled in local configuration. Plugin API routes are namespaced below
`/api/plugins/{plugin_id}/`; discovery, startup, status, and request failures are
contained so the base application remains usable.
Configured plugin order is preserved when browser assets are loaded and when
multiple plugins contribute decorators to the same card slot. Native YT Library
decorators remain ahead of that ordered plugin contribution slot.

### Developing a plugin

Start with [choosing a plugin extension](design.md#choosing-a-plugin-extension).
Use the host's [browser services](design.md#browser-assets-and-browser-api-version-2),
[worker queue](design.md#host-owned-worker-queue) and
[lifecycle hooks](design.md#lifecycle-hooks). The contract explains which
actions trigger each hook, what the host supplies and how failures are isolated.

### Plugin filter integration

Declare options through `search.filters`; reuse the native tree, controls,
state, URL and preferences. Providers apply the supplied `filters` and report
stable counts for the full eligible set. For current video facts, request
`library_video_lookup_v1` and `library_video_filter_metadata_v1` and call
`context.library_videos(explicit_video_ids)`. Use the returned categories;
do not copy predicates, UI handlers or the library database.

See [Search, facets, cards, and virtual videos](design.md#search-facets-cards-and-virtual-videos)
for required declarations, Python integration and count semantics. If a
capability is missing, extend the shared contract with generic tests.

### Pin existing plugin data before upgrading

**Before the first start on this version**, check each entry under `plugins`
in the library's YTL config. If it already names a config file, leave it alone.
If it uses `true`, a missing `config` or a blank path, set `config` to the
existing plugin **JSON file**, not its database, to keep using the same data.
Keep its other settings. For example, a library using the old Comments
location would specify:

```json
{
  "plugins": {
    "comments": { "enabled": true, "config": "../YT Comments/yt_comments.config.json" }
  }
}
```

Relative paths start at the YTL config's directory; absolute paths also work.
These are the previous defaults to check, not locations YTL searches:

| Plugin | Earlier location without a configured path |
|---|---|
| Comments | `../YT Comments/yt_comments.config.json` relative to the YTL config |
| Live Chat | `yt_live_chat.config.json` beside the Python package (editable checkout root) |
| PocketTube | `yt_pockettube.config.json` in the old process working directory |
| Subtitles | `yt_subtitles.config.json` beside the Python package (editable checkout root) |
| YTLLM | No file by default. Create a plugin JSON file with `"database"` set to the absolute path of the old working directory's `yt_llm.sqlite3`, then pin that JSON file. |
| Music | `plugin-data/music/yt_music.config.json` relative to the YTL config |
| Insights | `plugin-data/data_mining/yt_data_mining.config.json` relative to the YTL config |

Without a pin, the next activation uses the library default. It does **not**
locate, copy or move old data. A plugin may appear empty or need its own
initialization or import. Check **Config** in Advanced Admin's package list
and verify familiar records before starting jobs. If the wrong location is
selected, stop the service, correct the path and start again.

Use separate config directories or distinct `plugin_data_directory` values
for different libraries. Check plugin-specific database, capture, download
and export paths too: explicit overrides can still point at shared files.
If the storage volume does not support hard links, create the plugin config
file yourself before first use. YTL uses a hard link to publish a new default
without overwriting another writer's file.

### Local activation examples

For YT Subtitles:

```json
{
  "plugins": {
    "subtitles": {
      "enabled": true,
      "config": "../YT Subtitles/yt_subtitles.config.json"
    }
  }
}
```

YT Subtitles owns its separate database schema. YT Library never writes that
database and joins plugin results to canonical videos only by video ID.
When the plugin is enabled and ready, it contributes a Subtitles option under
**Search in** and a subtitle-presence facet under Videos. Search-field state and
presence filtering are independent: transcript matches join title and
description matches by video ID without requiring the presence facet to narrow
the result set. Subtitle text remains on namespaced plugin routes; the host
receives only match IDs and read-only projections. Plugin-owned browser assets
are loaded from the generic `/plugins/<id>/assets/` namespace, and the core
templates contain only generic registration, search-field, video-facet,
search-provider, and detail-panel extension hooks.

The sibling YT PocketTube project is a backend-only plugin. A local activation
uses:

```json
{
  "plugins": {
    "pockettube": {
      "enabled": true,
      "config": "../YT PocketTube/yt_pockettube.config.json"
    }
  }
}
```

YT PocketTube owns its exports, database, import histories, and normalized group
catalogs. With the generic `playlist_groups` and `channel_groups` capabilities,
it contributes ordered playlist and subscription group hierarchies joined only
by canonical YouTube playlist or channel ID. YT Library namespaces the projected
keys, includes only canonical rows already in the library, and applies the
resulting ID sets through normal playlist or channel search. In each navigation
section, plugin-projected groups appear beneath a count-free parent named from
the plugin (for example, **PocketTube**); these parents and nested group branches
are independently collapsible, with collapsed node IDs saved in
`navigation_group_tree_collapsed`. It never writes the plugin database or
fabricates rows for unmatched references. No PocketTube-specific markup, schema,
or queries live in the core application.

## Security

Cookie files, Takeout archives, SQLite databases, cached thumbnails, and logs can contain personal data. Do not commit them.
