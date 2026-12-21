# Repository Guidelines

Start every development chat with `git status --short --branch`. Read this
file, [TODO.md](TODO.md), [DEVELOPMENT_STATE.md](DEVELOPMENT_STATE.md), and
the [design principles](design.md#design-principles) before proposing changes.
Read the relevant contract and tests before editing. Check for local
`AGENTS.md` and `ENVIRONMENT.md` in each repository, including this one.

## How to approach a change

**Treat the reported example as the starting point for investigation, not
necessarily the boundary of the fix.** Do not make the user enumerate every
affected view. Investigate broadly; change only what the request warrants.

1. **Verify the report.** Follow the actual path from input to result. For a
   UI symptom, compare rendered behavior with the API payload and underlying
   records or a local fixture. Check the current checkout, not just an earlier
   explanation. State any uncertainty you cannot resolve.
2. **Find equivalent paths.** Look across core and affected plugins for the
   same responsibility, including other layouts, scoped views, manual and
   automatic jobs, and failure paths. Compare state, side effects, caching,
   ordering and error handling, not just similar text. Look for fixes that
   reached one path but missed another.
3. **Identify the owner and the exceptions.** State what should be shared and
   what must stay different. For example, Search and History share card
   rendering, but only History repeats every watch. A request about Live Chat
   checkboxes calls for checking the recursive filter tree, not writing a
   second handler that imitates it.
4. **Respect scope before editing.** A fix in a shared owner can legitimately
   reach several views. Discuss material expansion first, such as a different
   product policy, breaking API, unrelated plugin rewrite or live data repair.
   If asked for analysis or a proposal, report findings and stop.
5. **Fix the owner.** If the issue is local, keep the fix local. Otherwise
   reuse or extend the shared implementation and route equivalent callers
   through it. Keep intentional differences in data, declarations or
   small adapters. Before removing old code, check read and write paths,
   API and template consumers, tests, supported migrations and local operations.
   Avoid speculative frameworks and flags that hide two implementations
   behind one name.
6. **Prove convergence.** For significant changes add regressions through each
   formerly independent entry point, including intentional differences. Test
   the relevant transitions (failure, retry, cancellation, stale response,
   reload). For host changes use a generic fake provider, including absent or
   failing cases; never make core tests depend on installed plugins. Report
   the shared path changed, exceptions preserved and any verification gaps.

## Shared design rules

- **Own state at the right lifetime.** Pass the dependencies a component
  actually uses. Keep mutable library, account, job and request state out of
  process globals. Bind each operation to its original library; document
  deliberate process-wide resources such as a shared traffic limit.
- **One owner per fact.** Use current canonical data for current state, not
  scan counters or cached copies. Distinguish unknown from confirmed absence;
  allow authoritative observations to clear obsolete values. Keep source
  evidence and operational logs distinct from current classifications.
- **One implementation per shared behavior.** Use the common card builders,
  playback rows, highlighting, filter tree, preferences, loading and pagination.
  Extend the shared filter path for native and plugin options; do not fork it
  unless explicitly instructed. Reuse established decorator typography, size
  and spacing; vary glyphs and colors only to convey meaning.
- **One result model per context.** Search groups matching playables before
  sorting and paging; History preserves occurrences. Use the same eligibility
  rules for counts and rows, keeping facet counts stable as options toggle.
  Preserve controls, heatmaps and results while loading; reject stale work.
- **Generic host, optional plugins.** Check the
  [reuse guide](design.md#choosing-a-plugin-extension) first. Core owns shared
  services and presentation; plugins own domain policy, data and contributions.
  Use bounded, versioned contracts, not private imports, cross-database reads,
  plugin-specific core branches or duplicate queues and credential handling.
- **Prefer the simplest supported design.** Batch lookups and hydrate visible
  rows. Justify new persistence, caching or background work with a concrete
  need; define freshness, failure and recovery behavior. Preserve public
  browser links from 1.0 onward or provide redirects.

## Working Agreement

- For structural work read [CODE_REVIEW.md](CODE_REVIEW.md) and the
  [refactoring checks](tests/README.md) first. Use a separate branch, worktree,
  environment and synthetic data. Do not operate on the live installation
  from the refactor checkout. Verify isolated service targeting before any
  runtime QA; if it cannot be established, stop and report that gap.
- Trace and test workflows before moving code. Separate architectural changes
  from significant behavior changes unless inseparable; explain any exception.
  Record tentative findings in the review, accepted work in TODO.
- For implementation requests, carry the work through verification, live QA
  where applicable, and commit. Follow explicit limits on scope or actions.
- Preserve unrelated tracked and untracked work, isolate intended hunks when
  staging, and never commit personal runtime data.
- Commit every coherent change after it passes verification unless asked not to.
  Use a substantive commit body. Push only when explicitly requested.
- Before runtime changes, record the configured listener, PID, queue intent,
  count and any hold with `scripts\service.ps1 status`. Verify readiness on
  the configured host and port, check queue preservation after a restart and
  report the new PID.
- Use `scripts\service.ps1` for Windows service status, start, restart, and stop
  operations. Its comment-based help is the source of truth for process and
  queue handling; do not assemble an ad hoc replacement, call SCM directly, or
  use the Admin restart endpoint. The script serializes mutating calls from
  concurrent chats and across Windows sessions. If the opt-in SCM service is
  installed, it supplies auto-start and process supervision while this script
  still owns queue intent, contention reporting, readiness, and verification;
  the script asks the persistent host to replace its child for a restart.
- Restart after server, worker, served HTML/JS, schema/bootstrap, or source
  config changes. Database-only updates normally do not require a restart.
- Run the full local checks below for code changes. UI and settings changes also
  require browser QA, including reload persistence and rapid-input behavior.
- Keep runtime settings and user preferences in `yt_library.config.json`, apply
  them live where designed, and provide migrations for schema changes.
- Store exact timestamps in UTC and present them in the configured display
  timezone. When discussing the user's data, convert times to Pacific unless
  the configured timezone says otherwise.
- Search is the default landing view. Keep History's daily heatmap, detail
  views and Admin. Use Videos, Playlists, Channels order where applicable.
- Watch completion belongs to history occurrences; manual metadata scans do not
  assign it. Leave missing titles blank, and derive channel `first_seen_at` from
  the earliest applicable library evidence rather than the metadata-fetch date.
- Fetch YouTube metadata by direct ID or URL, not search fallback. Continuously
  validate configured authentication during long runs. A configured proxy is
  general and applies to all outbound services.
- Preserve useful playlist and video identity on failures. Keep unavailable,
  members-only, unlisted, private, removed, and unknown states distinct when
  evidence supports the distinction; do not invent missing rows or metadata.

## Where to make changes

- [design.md](design.md#system-shape) maps implementation owners and defines
  the architecture and plugin contract. Update it with changes to those rules.
- [README.md](README.md) owns setup and user-facing operation.
  [DEVELOPMENT_STATE.md](DEVELOPMENT_STATE.md) is the concise handoff, not
  another specification. [TODO.md](TODO.md) owns unfinished and deferred work.
  Keep affected documents aligned in the same change. Write durable rules and
  examples, not a transcript of how a bug was discovered.
- Preserve `yt_library_manager.py` as the compatibility CLI shim. Prefer Python
  in the owning module. Keep browser interaction in `yt_library/templates/`
  and local regression coverage in `tests/`.
- `requirements.txt` lists Python dependencies, including `yt-dlp`.
- `yt_library.sqlite3`, cookie files, thumbnail folders, and Takeout zip exports are local runtime data and should not be committed.
- Put rollback copies, pre-repair SQLite snapshots, retired databases, and
  backup cookie files in `backups/`; do not leave backups in the repository
  root or commit them. Keep only active configured databases and cookies at
  their configured paths.
- Common generated asset folders include `thumbs/`, `video_thumbs/`, and `archivarix_thumbs/`.

## Build, Test, and Development Commands

Use the repository root as the working directory. These are setup and CLI
examples, not a startup sequence. Use the service controller for the running
installation. Do not run migrations or imports as diagnostic checks.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\scripts\service.ps1 status
.\.venv\Scripts\python.exe yt_library_manager.py migrate
.\.venv\Scripts\python.exe yt_library_manager.py import-history
```

- Run the service from `.venv`; a standalone `yt-dlp.exe` on `PATH` does not
  provide the `yt_dlp` Python module imported by the application.
- Run the [verification commands](#testing-guidelines) below for changes.
- The Python virtual environment does not provide Node.js, and bare `node` is
  not on this machine's PowerShell `PATH`. Run browser JavaScript checks with
  `C:\Users\michael.keenan\.cache\codex-runtimes\codex-primary-runtime\dependencies\node\bin\node.exe`.
- With no command, `yt_library_manager.py` creates `yt_library.config.json` if needed, initializes or migrates the configured database, and serves the local browser/admin UI.
- `migrate` initializes or upgrades the configured schema from the migration path in `yt_library/database.py`.
- `serve` starts the local browser/admin UI and initializes or migrates the configured database before listening.
- `import-history` imports Takeout watch history zips from the selected path and rebuilds reconciliation.

This repo is normally operated from PowerShell. Avoid Bash-only syntax such as `python - <<'PY'` here-docs. Prefer PowerShell-safe forms like `python -c "..."`, checked-in or temporary helper scripts when warranted, or explicit PowerShell here-strings piped intentionally. This project does not use `ENVIRONMENT.md`.

## Operational Notes

Treat video IDs, titles, and URLs as shell-hostile strings. YouTube IDs can start with `-`, and titles or copied values can contain leading spaces. When passing a dash-leading value to argparse, use the equals form so it cannot be parsed as an option:

```powershell
.\.venv\Scripts\python.exe yt_library_manager.py recover-missing-thumbnails --video-id=-R3PbSzyD9I
```

For ad hoc Python probes in PowerShell, avoid Bash here-doc syntax and prefer piping a PowerShell here-string into the bundled Python. When printing web/API payloads, force UTF-8 output to avoid Windows console encoding failures:

```powershell
$code = @'
import sys
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
'@
$code | & "C:\Users\michael.keenan\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe" -B -
```

For service process troubleshooting, use `scripts\service.ps1 status` and read
`.codex\service-logs\service-control.log` plus the current run's
`service.stdout.log` and `service.stderr.log`. These are stable paths: the
controller log is bounded and rolling, while completed stream logs and their
run manifests move to the bounded `.codex\service-logs\archive` directory. The
SCM host also writes `service-host.log`. Keep service-operation fixes in that
utility so future chats share one verified procedure. Install, credential
refresh, and removal are handled by elevated `scripts\windows-service.ps1`;
ordinary lifecycle operations still go through `scripts\service.ps1`.

SQLite can be held open by long-running ad hoc probes. If schema initialization or imports fail with `database is locked`, inspect local `python.exe`/`pwsh.exe` processes for stale diagnostic scripts before changing application code. Stop only the stale probe, not the active server, unless a server restart is needed.

The unified dispatcher reads the next task from the persistent `worker_queue` before each launch. Priority changes and newly queued tasks can affect later dispatches during the same run, while already running tasks keep their original inputs. A server restart interrupts active in-process workers.

YouTube creator avatars may appear in newer watch-page data under `avatarViewModel.image.sources`, not only older `videoOwnerRenderer` or `channelThumbnailWithLinkRenderer` thumbnail shapes. Keep the channel avatar extractor broad enough to handle both.

### YouTube Data API Access

The maintainer confirmed YouTube Data API v3 access is available for this
project on 2026-10-03. Reuse the existing Python integration in
`yt_library/youtube_data_api.py`, which requests the `youtube.readonly` OAuth
scope. It currently collects the account's subscriptions and their timestamps,
owned playlists and creation dates, and playlist items and added dates.

OAuth file locations come from `youtube_oauth_client_secrets` and
`youtube_oauth_token` in `yt_library.config.json`; their defaults are
`youtube_oauth_client_secret.json` and `youtube_oauth_token.json`. API access is
separate from the authenticated YouTube/My Activity cookie sessions. Verify
the configured local credential files and current grant before relying on API
access in a task; availability of project access does not establish that this
checkout is authorized. Keep client secrets and tokens local and out of logs,
chat output, and commits. Use the configured proxy for API requests.

The existing local reference grant is stored separately from those runtime
defaults:

- OAuth desktop client: `.codex/reference/youtube_oauth_client_secret.json`
- Saved access/refresh token: `.codex/reference/youtube_oauth_token.json`

Both files are Git-ignored. Do not expose their contents. Runtime playlist-date
enrichment is gated by `youtube_data_api_enabled`, default false, using the
configured OAuth paths. The maintainer explicitly authorized enabling this for
the local instance on 2026-10-23. Other installations remain opt-in; credential
presence alone never enables it. Do not move credentials or enable broad account
imports or API live-status polling as a side effect. Update's API use is now
playlist-date-only; the broad account snapshot remains an explicit CLI command.

For explicitly requested read-only API probes, pass the reference paths to
`build_youtube_data_service(client_secrets_path, token_path, proxy_url)` in
`yt_library/youtube_data_api.py`, using `configured_proxy(config)`. The existing
loader refreshes an expired access token when a refresh token is available and
saves the refreshed credentials back to the supplied token file. Reuse this
grant instead of opening a new consent flow routinely; if refresh is rejected,
report that reauthorization is needed. Keep checks bounded and do not print
credentials or raw authentication failures that might contain sensitive data.

The existing CLI commands authorize the local read-only grant and collect an
account snapshot into the library, respectively. Both accept `--client-secrets`
and `--token` overrides. The collection command writes library data and is not
an authentication-only check; do not run it just to test the reference token:

```powershell
.\.venv\Scripts\python.exe yt_library_manager.py authorize-youtube-data-api
.\.venv\Scripts\python.exe yt_library_manager.py collect-youtube-data-api
```

### GitHub CLI And API Access

This development machine has authenticated GitHub CLI/API access as `bobfoss`
(verified 2026-10-03), including administrative access to YTL and the plugin
repositories. Use `C:\Program Files\GitHub CLI\gh.exe` for repository inspection,
GitHub API requests, and explicitly authorized publishing/administration. This
is maintainer tooling, not an application dependency or end-user setup step.
Recheck the active account and target repository permissions before relying on
this access; do not print, copy, or commit authentication tokens.

```powershell
& "C:\Program Files\GitHub CLI\gh.exe" api user --jq .login
& "C:\Program Files\GitHub CLI\gh.exe" api repos/bobfoss/YTLibrary --jq '{full_name, permissions}'
```

The canonical repositories are `bobfoss/YTLibrary`, `bobfoss/YT-comments`,
`bobfoss/YT-live-chat`, `bobfoss/YT-pockettube`, `bobfoss/YT-subtitles`, and
`bobfoss/YT-llm`, plus `bobfoss/YT-music` and `bobfoss/YT-insights` (local folder
`YT Data Mining`). See [RELEASING.md](RELEASING.md) before release work.
Local origins use these names. Python distribution names and
plugin IDs have not changed. Existing immutable plugin catalog release URLs
retain their working lowercase spelling for cache compatibility; do not rewrite
published release records or artifact bytes just to change repository casing.
Authentication supplies capability, not authorization: push only when requested,
and keep releases and repository-setting changes within the user's request.

### Current YouTube Playlist UI

YouTube's current playlist page uses `pageHeaderRenderer.content.pageHeaderViewModel.metadata.contentMetadataViewModel.metadataRows` for header facts. The row can contain `Playlist`, the visibility label, the authoritative displayed count (for example `150 videos`), and the view count. Do not rely only on older `playlistHeaderRenderer` fields; parse this newer shape when refreshing playlist metadata or validating scan completeness.

Playlist pages may contain login-related strings such as `ServiceLogin` even when the provided cookie is accepted and the private playlist header is visible. Treat parsed header metadata as authoritative: if title, visibility, and video count are present, do not classify the page as signed out just because login markers are also present. Use login markers to explain failures only when the header count is missing.

The initial playlist page commonly exposes only the first 100 `playlistVideoRenderer` entries. Its continuation surface is currently fragile: the generic JSON continuation request can be treated as logged out, while the authenticated `youtubei` request may return only a logged-in response shell with no playlist entries. Adding click-tracking context alone did not resolve that behavior. Treat the displayed header count as the completeness guard and reject an extractor result that is short of it rather than replacing a fuller existing scan.

`yt-dlp` is useful but can return a different or transient playlist membership/count from the web page. It has returned a short partial list in one scan and a fuller list later for the same playlist. Compare its row count to the live page header before saving; preserve the prior raw scan on a short result. Keep the source/count evidence in worker logs so discrepancies are diagnosable.

For playlists owned by others, YouTube can report a larger displayed header count than the rows exposed to the current account. Do not synthesize unavailable rows from that count gap alone. Save the best nonzero visible row set, keep the displayed header count as reported playlist metadata, and log the exposed/reported mismatch. Only create no-ID unavailable placeholder rows when YouTube explicitly exposes an unavailable row or hidden-video notice.

## Coding Style & Naming Conventions

Prefer Python implementations and put changes in the module that owns the behavior. Use 4-space indentation, type hints for new helper functions, and descriptive snake_case names. Keep comments rare and useful. Follow existing patterns for SQLite helpers, worker classes, API route handling, and template edits.

## Testing Guidelines

The formal test suite uses Python's standard `unittest` runner. For each change, at minimum run:

```powershell
$files = @("yt_library_manager.py") + (Get-ChildItem yt_library, scripts, tests -Recurse -File -Filter *.py | ForEach-Object { $_.FullName })
.\.venv\Scripts\python.exe -m py_compile @files
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m ruff check .
git diff --check
```

Current tests cover pure helpers, Takeout watch-history parsing, fresh temporary SQLite schema bootstrap, server and worker behavior, static template DOM contracts, browser JavaScript syntax and behavior, browser bootstrap/list/detail read models, and omni/history search read models. Keep tests local-only: do not require real cookies, network access, personal Takeout zips, or the live `yt_library.sqlite3`.

For refactoring run the [coverage gate](tests/README.md#coverage-contract)
before and after each move. Aim for full coverage; require at least 95% each
of statements and branches in the affected units and behavioral evidence for
every critical transition. Keep the repository floors rising toward the same
goal. Do not omit difficult modules, suppress branches or count Python results
as browser coverage. Review any exceptions before proceeding.

For schema, import, or worker changes, also verify a fresh temporary database initializes from `schema.sql` and every supported prior schema upgrades in place without data loss. Treat failures against supported older schemas as migration bugs; do not require a rebuild or re-import as a workaround. Smoke test `/api/admin/status` and `/api/history/search?limit=1`.

For UI changes, exercise the reported case and representative sibling views
in a browser, including rapid changes, reload persistence and console errors.
For browser state, assets and handlers run the [full-document tests](tests/README.md#browser-documents)
alongside unittest; its built-in Node wrapper does not include the DOM suite.
For docs-only work, check links and examples against the current contract;
no service restart or live-data change is needed.

## Data Modeling Notes

Follow the [storage model](design.md#storage-model) and
[observation rules](design.md#source-authority-and-derived-state). In particular:

- Use `video_availability_category()` and its SQL counterpart for current
  availability. Never substitute `not is_playable`, retained membership,
  a scan-time count or an Archivarix result. Distinguish an unavailable slot,
  a Takeout candidate, a confirmed Takeout restoration and an Archivarix badge.
  Do not force an ambiguous match.
- Preserve raw YouTube reactions (`LIKE`, `DISLIKE`, `INDIFFERENT`). Missing
  reaction evidence on a metadata fetch is not an explicit removal of a like.
- Store exact instants as ISO 8601 UTC with `Z`. Keep date-only watches as
  dates with ordinal order. Generate stable URLs from IDs and capture times.

## Commit & Pull Request Guidelines

Git history uses concise, imperative commit subjects such as `Clean up history storage schema` and `Import Takeout history from zip archives`. Every commit should also include a substantive body covering behavior changes, relevant schema or operational impact, and verification performed. Keep commits focused and avoid staging personal data artifacts. Pull requests should summarize behavior changes, schema changes, verification commands, and UI impact. Include screenshots for visible UI changes.

## Security & Configuration Tips

Cookie files, Takeout zips, SQLite databases, cached thumbnails, and logs can contain personal data. Treat them as local-only runtime state. Prefer passing cookies via explicit file paths, and never paste cookie values into commits, logs, or PR descriptions.
