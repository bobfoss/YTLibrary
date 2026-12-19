# Releasing YT Library and plugins

The [shared workflow](.github/workflows/release.yml) and
[Python commands](scripts/release.py) live in YTL. The default checks and
local rehearsal have no GitHub write step. Keep the active service checkout on
its normal branch during preparation. Use clean, trusted release worktrees and
a disposable Python 3.12 environment with `requirements-dev.txt`, the tested
plugin's declared dependencies and Node 24. The scripts execute project code.

## Prepare and review locally

Use the release checkout's Python. The examples assume PowerShell in YTL with
Comments in a sibling directory. Use a new output directory per run. Keep
reports and builds outside tracked source. The initial 1.1.0 baseline is
`f45d6b4820c131c385fd555e5a71625537cb1fd3`. It lacks a tag. If backfilling
that tag, verify the historical commit and keep it separate from a new release.

```powershell
$py = '.\.venv\Scripts\python.exe'
$previous = 'f45d6b4820c131c385fd555e5a71625537cb1fd3'
& $py scripts/release.py notes --since $previous
& $py scripts/release.py notes --root '../YT Comments' --since v0.1.0
```

Edit the draft subjects into user-facing notes per project. Cover changes,
dependencies, compatibility, configuration, migration and recovery steps.
For a first plugin release, omit `--since`. The optional **set-version** command
edits version files and prepends those notes to the changelog. It requires a
clean tree. Use the existing source version if it is still unpublished and has
no changelog entry. Review the diff, run the checks and commit locally.
The application, database schema, plugin package, Python API and browser API
are versioned independently.

```powershell
& $py scripts/release.py set-version 1.2.0 --notes .codex/ytl-notes.md
& $py scripts/release.py set-version 0.2.0 --root '../YT Comments' --notes .codex/comments-notes.md
```

From the committed candidate, run the same checks used in CI. Use **check**
for ordinary development, including unchanged packages. Use **prepare** for
each proposed release. It checks the version, tag availability, notes, tests,
build and smoke results. A source-only YTL release needs no wheel.

```powershell
& $py scripts/release.py prepare bobfoss/YTLibrary --out .codex/rehearsal/core
& $py scripts/release.py prepare bobfoss/YT-comments --root '../YT Comments' --out .codex/rehearsal/comments
& $py scripts/release.py catalog .codex/rehearsal/comments --previous $previous --out .codex/rehearsal/preview.json
```

Pass all candidate plugin directories together to **catalog**. It verifies
identities, sizes, hashes and wheel metadata, merges the proposals with the
bundled catalog using the Admin installer, and exercises both the old and new
host's selection code against disposable copies. Only pass trusted host refs.
Review which versions each host would offer. Inspect the generated notes and
changes. Keep the unpublished preview out of the bundled catalog.

## Connect a plugin

Run `scripts/release.py caller` with Python in a clean YTL checkout. Save its
output as UTF-8 in the plugin's `.github/workflows/release.yml`. Both pins
must reference the same YTL commit. Push the reviewed YTL revision before
the callers. Refresh the pins when changing host requirements or release
tooling. A plugin awaiting its first catalog entry supplies `[tool.ytl]`
with a display `name` in `pyproject.toml`. The package, entry point,
description and GitHub repository supply the rest. Preserve legacy repository
URL spelling in established records.

## Stage and publish only after approval

1. Push reviewed commits to the canonical repositories. Branch pushes and PRs
   run tests and build disposable plugin wheels. Verify the hosted runs.
2. After explicit approval, tag the exact reviewed commit on main with its
   stable `vMAJOR.MINOR.PATCH` and push that tag. The workflow checks the tag
   and version, reruns verification and uploads a candidate bundle. A separate
   job with repository-local write access stages a **draft** from those same
   files. A repeated run must never replace existing release assets. Inspect
   any existing draft before retrying. A tag alone is publicly visible.
3. Review the release notes, commit and artifacts. Keep the tested CI bundle
   with its candidate JSON for the catalog review. Publish the draft manually
   only with approval. The draft contains the wheel, source tarball and
   `release.json` for a plugin. Use the exact CI bundle for verification.
   Local rehearsals can differ in archive timestamps and hashes.
4. After publication, rerun **catalog** with `--published` against the downloaded
   CI candidate directories and a fresh output path. Use authenticated GitHub
   CLI access. The tool checks tag commits, downloads the published metadata
   and both assets and compares them with the reviewed records. Verify YTL's
   published source tag and notes directly. Stop on any discrepancy.
5. Review the verified catalog diff separately. Preserve all prior releases,
   hashes and URLs. Only after approval, submit the verified catalog as a
   separate YTL change. Existing clients can refresh from main immediately.

Keep approved releases and their assets available indefinitely for compatible
hosts and code rollback. CI bundles expire after 30 days. Save review evidence
before expiry. Back up plugin data before migrations, since installing an older
wheel cannot undo a database upgrade.
