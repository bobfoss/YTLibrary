"""Local and CI release checks. No subcommand writes to Git or GitHub."""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile

from packaging.version import Version

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.build_plugin_release import build_release
from scripts.smoke_plugin_wheel import smoke_wheel
from yt_library import plugin_packages as packages
from yt_library.plugin_installation import Installer
from yt_library.plugins import PLUGIN_API_VERSION, PLUGIN_HOST_FEATURES

ROOT = packages.ROOT
HOST = "bobfoss/YTLibrary"


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, encoding="utf-8").strip()


def clean_commit(root: Path) -> str:
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root.resolve():
        raise ValueError("Select the repository root")
    if git(root, "status", "--porcelain"):
        raise ValueError(f"Commit or isolate changes in {root} first")
    return git(root, "rev-parse", "HEAD")


def _version_source(root: Path) -> tuple[str, str, Path]:
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8")).get("project")
    if project:
        (plugin_id, factory), = project["entry-points"][packages.ENTRY_GROUP].items()
        package = factory.partition(":")[0].split(".")[0]
    else:
        plugin_id, package = "", "yt_library"
    module = root / package / "__init__.py"
    tree = ast.parse(module.read_text(encoding="utf-8"))
    version, = [ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets)]
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) or version != str(Version(version)):
        raise ValueError("Expected a stable major.minor.patch version")
    if project:
        if version != project["version"]:
            raise ValueError("Package and pyproject.toml versions differ")
    elif f"Current version: **{version}**" not in (root / "README.md").read_text(encoding="utf-8"):
        raise ValueError("README and application versions differ")
    return plugin_id, version, module


def version_info(root: Path) -> tuple[str, str]:
    plugin_id, version, _ = _version_source(root)
    return plugin_id, version


def release_notes(root: Path, version: str) -> str:
    sections = re.split(r"(?m)^## ", (root / "CHANGELOG.md").read_text(encoding="utf-8"))[1:]
    if not sections or not re.match(rf"{re.escape(version)}(?:\s|$)", sections[0]):
        raise ValueError(f"The newest changelog entry must describe {version}")
    notes = sections[0].partition("\n")[2].strip()
    if not notes:
        raise ValueError("Missing release notes")
    return notes + "\n"


def set_version(root: Path, version: str, notes: str) -> None:
    """Explicit local preparation only. Never used by CI or the dry run."""
    clean_commit(root)
    plugin_id, old, module = _version_source(root)
    if (not re.fullmatch(r"\d+\.\d+\.\d+", version) or version != str(Version(version))
            or Version(version) < Version(old) or not notes.strip()):
        raise ValueError("Choose a stable non-decreasing version and supply edited notes")
    changes = {}
    if plugin_id:
        metadata = root / "pyproject.toml"
        field = f'version = "{old}"'
    else:
        metadata, field = root / "README.md", f"Current version: **{old}**"
    for path, marker in [(metadata, field), (module, f'__version__ = "{old}"')]:
        content = path.read_text(encoding="utf-8")
        if content.count(marker) != 1:
            raise ValueError(f"Expected exactly one version marker in {path}")
        changes[path] = content.replace(marker, marker.replace(old, version))
    changelog = root / "CHANGELOG.md"
    previous = changelog.read_text(encoding="utf-8") if changelog.exists() else "# Changelog\n"
    if not previous.startswith("# Changelog\n") or re.search(rf"(?m)^## {re.escape(version)}(?:\s|$)", previous):
        raise ValueError("Unexpected changelog format or duplicate version")
    entry = f"# Changelog\n\n## {version}\n\n{notes.strip()}\n"
    changes[changelog] = entry + ("\n" + previous.split("\n", 1)[1].lstrip() if previous.strip() != "# Changelog" else "")
    for path, content in changes.items():
        path.write_text(content, encoding="utf-8", newline="\n")


def validate_tag(root: Path, version: str, tag: str, commit: str) -> None:
    expected = "v" + version
    existing = git(root, "tag", "--list", expected)
    if tag:
        if tag != expected or not existing or git(root, "rev-parse", f"refs/tags/{tag}^{{commit}}") != commit:
            raise ValueError("Release tag must match the version and checked-out commit")
        subprocess.run(["git", "merge-base", "--is-ancestor", commit, "origin/main"], cwd=root, check=True)
    elif existing:
        raise ValueError(f"{expected} already exists. Never move a release tag")
    for old in git(root, "tag", "--list", "v*").splitlines():
        if re.fullmatch(r"v\d+\.\d+\.\d+", old) and Version(old) > Version(version):
            raise ValueError(f"Version is older than {old}")


def checks(root: Path, plugin: bool) -> None:
    # Line-oriented Git output quotes Unicode paths and strip() loses leading spaces.
    tracked = subprocess.check_output(["git", "ls-files", "-z", "--", "*.py", "*.js"], cwd=root, encoding="utf-8")
    files = tracked.removesuffix("\0").split("\0")
    env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONUTF8="1")
    python = sys.executable
    node = env.get("YT_LIBRARY_NODE") or "node"

    def run(*args: str) -> None:
        subprocess.run(args, cwd=root, check=True, env=env)

    run(python, "-m", "py_compile", "--", *(f for f in files if f.endswith(".py")))
    run(python, "-m", "ruff", "check", ".")
    run("git", "diff", "--check")
    run("git", "show", "--check", "--format=", "HEAD")
    run(node, "--version")
    for name in files:
        if name.endswith(".js") and not name.startswith("tests/"):
            run(node, "--check", "--", name)
    run(python, "-m", "unittest", "discover", "-s", "tests", "-v")
    # YTL includes its Node suite in unittest discovery.
    scripts = [name for name in files if name.endswith(".test.js")]
    if plugin and scripts:
        run(node, "--test", "--", *scripts)


def prepare(root: Path, repository: str, destination: Path | None, tag: str = "") -> None:
    commit = clean_commit(root)
    plugin_id, version = version_info(root)
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository) or (not plugin_id and repository != HOST):
        raise ValueError("Expected the GitHub owner/repository for this checkout")
    if (git(root, "remote", "get-url", "origin").lower().removesuffix(".git")
            not in (f"https://github.com/{repository}".lower(), f"git@github.com:{repository}".lower())):
        raise ValueError("Expected the selected repository's GitHub origin")
    if destination:
        if destination.exists():
            raise ValueError("Use a fresh candidate directory")
        validate_tag(root, version, tag, commit)
        notes = release_notes(root, version)
    elif tag:
        raise ValueError("Tag verification requires a candidate destination")
    checks(root, bool(plugin_id))
    with tempfile.TemporaryDirectory(prefix="ytl-check-") as tmp:
        output = Path(tmp) / "candidate"
        output.mkdir()
        if plugin_id:
            dist = output / "dist"
            record = build_release(root, packages.CATALOG, plugin_id, dist,
                                   repository_url=f"https://github.com/{repository}", test_only=not destination)
            errors = packages.compatibility_errors(record, plugin_api=PLUGIN_API_VERSION,
                                                   browser_api=2, features=PLUGIN_HOST_FEATURES)
            if errors:
                raise ValueError(", ".join(errors))
            wheel, = dist.glob("*.whl")
            smoke_wheel(wheel)
            if destination:
                (dist / "catalog-candidate.json").rename(output / "catalog-candidate.json")
        else:
            packages.validate_catalog(packages.read_json(packages.CATALOG))
        if clean_commit(root) != commit:
            raise ValueError("HEAD changed during verification")
        if destination:
            (output / "notes.md").write_text(notes, encoding="utf-8")
            packages.write_json(output / "candidate.json", {
                "repository": repository, "version": version, "commit": commit,
                "tag": "v" + version, "plugin_id": plugin_id,
            })
            shutil.copytree(output, destination)
    print(f"Verified {repository} v{version} at {commit}")


def verify_candidate(directory: Path, *, published: bool) -> dict:
    candidate = packages.read_json(directory / "candidate.json")
    catalog = packages.validate_catalog(packages.read_json(directory / "catalog-candidate.json"))
    plugin, = catalog["plugins"]
    record, = plugin["releases"]
    repo = candidate["repository"]
    if (candidate["plugin_id"] != plugin["id"] or plugin["repository_url"].casefold() != f"https://github.com/{repo}".casefold()
            or any(record[key] != candidate[key] for key in ("version", "tag", "commit"))):
        raise ValueError("Candidate identity differs from the release record")
    dist = directory / "dist"
    if published:
        sha = subprocess.check_output(["gh", "api", f"repos/{repo}/commits/{record['tag']}", "--jq", ".sha"],
                                      text=True).strip()
        if sha != record["commit"]:
            raise ValueError("Published tag points to another commit")
        from yt_library.config import configured_proxy
        config_path = ROOT / "yt_library.config.json"
        proxy = configured_proxy(packages.read_json(config_path)) if config_path.exists() else ""
    with tempfile.TemporaryDirectory() as temporary:
        files = Path(temporary) if published else dist
        if published:
            # Compare remote bytes with the reviewed CI record, never trust remote checksums alone.
            subprocess.run(["gh", "release", "download", record["tag"], "--repo", repo, "--dir", temporary,
                            "--pattern", "release.json"], check=True)
            for kind in ("wheel", "source"):
                artifact = record[kind]
                packages.download_wheel(artifact, files / artifact["filename"], proxy=proxy)
        if packages.read_json(files / "release.json") != record:
            raise ValueError("Release metadata differs from the reviewed candidate")
        packages.verify_release_wheel(files / record["wheel"]["filename"], plugin, record)
        packages.verify_artifact(files / record["source"]["filename"], record["source"])
    return plugin


def selections(catalog: dict, revision: str) -> dict:
    """Run the selected host's actual Admin resolver with disposable catalog state."""
    sha = git(ROOT, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}")
    archive = subprocess.check_output(["git", "archive", "--format=zip", sha,
                                       "yt_library", "plugins/catalog.json"], cwd=ROOT)
    with tempfile.TemporaryDirectory(prefix="ytl-host-") as tmp:
        with zipfile.ZipFile(io.BytesIO(archive)) as source:
            source.extractall(tmp)
        cache = Path(tmp) / ".plugin-manager"
        cache.mkdir()
        packages.write_json(cache / "catalog.json", catalog)
        probe = """
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from yt_library import __version__
from yt_library.plugin_installation import Installer
plugins = Installer(Path.cwd()).view({}, [])['plugins']
print(json.dumps({'version': __version__, 'commit': sys.argv[1],
    'selected': {p['id']: (p['latest'] or {}).get('version') for p in plugins}}))
"""
        return json.loads(subprocess.check_output([sys.executable, "-I", "-B", "-c", probe, sha], cwd=tmp))


def review_catalog(directories: list[Path], destination: Path, *, published: bool, previous: str) -> None:
    clean_commit(ROOT)
    if destination.exists() or destination.resolve() == packages.CATALOG.resolve():
        raise ValueError("Review output must be a new file outside the active catalog")
    additions = [verify_candidate(path, published=published) for path in directories]
    merged = Installer(ROOT).catalog({"schema_version": 1, "plugins": additions})
    current = selections(merged, "HEAD")
    older = selections(merged, previous)
    baseline = selections(packages.read_json(packages.CATALOG), previous)
    print(json.dumps([current, older], indent=2))
    for plugin in additions:
        if current["selected"].get(plugin["id"]) != plugin["releases"][0]["version"]:
            raise ValueError(f"Current host did not select {plugin['id']} candidate")
    for key, value in baseline["selected"].items():
        if value and not older["selected"].get(key):
            raise ValueError(f"Lost previous host support for {key}")
    packages.write_json(destination, merged)
    print(f"{'Verified published' if published else 'Unpublished preview'} catalog: {destination}")


def caller(revision: str) -> str:
    return f"""name: Verify plugin and stage releases
on:
  push:
    branches: ['**']
    tags: ['v*']
  pull_request:
permissions:
  contents: read
jobs:
  plugin:
    permissions:
      contents: write
    uses: {HOST}/.github/workflows/release.yml@{revision}
    with:
      host: {revision}
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("caller", help="Print the plugin workflow pinned to this clean YTL commit")
    for name in ("check", "prepare"):
        sub = commands.add_parser(name)
        sub.add_argument("repository", help="GitHub owner/repository")
        sub.add_argument("--root", type=Path, default=ROOT)
        if name == "prepare":
            sub.add_argument("--out", type=Path, required=True)
            sub.add_argument("--tag", default="", help="Only for an already pushed version tag")
    catalog = commands.add_parser("catalog")
    catalog.add_argument("directories", type=Path, nargs="+")
    catalog.add_argument("--out", type=Path, required=True)
    catalog.add_argument("--previous", required=True, help="Trusted previous YTL release tag or commit")
    catalog.add_argument("--published", action="store_true", help="Verify published tags and re-download all assets")
    notes = commands.add_parser("notes", help="Draft notes from commit subjects for editing")
    notes.add_argument("--root", type=Path, default=ROOT)
    notes.add_argument("--since", help="Previous tag or exact release commit")
    bump = commands.add_parser("set-version", help="Edit local version and changelog together")
    bump.add_argument("version")
    bump.add_argument("--root", type=Path, default=ROOT)
    bump.add_argument("--notes", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "caller":
        print(caller(clean_commit(ROOT)), end="")
    elif args.command == "catalog":
        review_catalog(args.directories, args.out, published=args.published, previous=args.previous)
    elif args.command == "set-version":
        set_version(args.root, args.version, args.notes.read_text(encoding="utf-8"))
    elif args.command == "notes":
        revision = f"{args.since}..HEAD" if args.since else "HEAD"
        print(git(args.root, "log", "--format=- %s", "--end-of-options", revision, "--"))
    else:
        prepare(args.root.resolve(), args.repository, getattr(args, "out", None), getattr(args, "tag", ""))


if __name__ == "__main__":
    main()
