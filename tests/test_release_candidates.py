"""Offline release rehearsal: real archives, no pip, GitHub or active config."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from scripts import build_plugin_release as builder, release
from tests.package_fixture import WheelFixture
from yt_library import plugin_packages as packages


REPO = "example/yt-example"
URL = f"https://github.com/{REPO}"
COMMIT = "c" * 40
PROJECT = """[build-system]
requires = ["example-backend"]
[project]
name = "yt-example"
description = "A disposable plugin"
version = "1.2.3"
[project.entry-points."yt_library.plugins"]
example = "yt_example:create"
[tool.ytl]
name = "Example"
"""
EMPTY = {"schema_version": 1, "plugins": []}


def archive(files: dict[str, str]) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as root:
        for name, data in files.items():
            root.writestr(name, data)
    return stream.getvalue()


class CandidateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "project"
        self.repo.mkdir()
        self.files = {"pyproject.toml": PROJECT, "yt_example/__init__.py": '__version__ = "1.2.3"\n',
                      "CHANGELOG.md": "# Changelog\n\n## 1.2.3\n\nCandidate notes.\n"}
        for name, content in self.files.items():
            path = self.repo / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(content, encoding="utf-8")
        self.catalog = self.root / "plugins/catalog.json"
        self.out = self.root / "candidate"
        self.catalog.parent.mkdir()
        packages.write_json(self.catalog, EMPTY)
        for module in (packages, builder, release):
            self.enterContext(patch.object(module, "ROOT", self.root))
        self.enterContext(patch.object(packages, "CATALOG", self.catalog))
        self.fixture = WheelFixture(self.root)
        self.members = ["LICENSE", "yt_example/ytl-plugin.json"]
        self.git = self.enterContext(patch.object(subprocess, "check_output", side_effect=self.git_output))
        self.run = self.enterContext(patch.object(subprocess, "run", side_effect=self.backend))
        self.smoke = self.enterContext(patch.object(release, "smoke_wheel"))
        self.check = self.enterContext(patch.object(release, "checks"))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(sys, "path", list(sys.path)))

    def git_output(self, cmd, *, cwd, **kwargs):
        self.assertEqual(cwd, self.repo)
        self.assertEqual(cmd[0], "git")
        if cmd[1] == "archive":
            self.assertEqual(cmd[2:], ["--format=zip", COMMIT])
            return archive(self.files)
        outputs = {"rev-parse": str(self.repo) if cmd[-1] == "--show-toplevel" else COMMIT,
                   "status": "", "tag": "", "remote": URL + ".git"}
        return outputs[cmd[1]] if kwargs else outputs[cmd[1]].encode()

    def backend(self, cmd, *, check, env=None) -> None:
        self.assertTrue(check)
        if cmd[2] == "pip":
            self.assertIn("download", cmd)
            return
        self.assertEqual(cmd[:4], [sys.executable, "-m", "build", "--outdir"])
        output, source = map(Path, cmd[4:])
        self.assertEqual((source / "pyproject.toml").read_text(), PROJECT)
        self.assertNotEqual(source, self.repo)
        output.mkdir()
        shutil.copy2(self.fixture.wheel, output)
        with tarfile.open(output / "yt_example-1.2.3.tar.gz", "w:gz") as tar:
            for name in self.members:
                tar.addfile(tarfile.TarInfo("yt_example-1.2.3/" + name))

    def build(self, *, test_only: bool = False) -> dict:
        return builder.build_release(self.repo, self.catalog, "example", self.out,
                                     repository_url=URL, test_only=test_only)

    def test_prepare_verifies_both_artifacts_and_rejects_changed_metadata_or_bytes(self) -> None:
        release.prepare(self.repo, REPO, self.out)
        self.check.assert_called_once_with(self.repo, True)
        self.smoke.assert_called_once()
        self.assertFalse(self.smoke.call_args.args[0].exists())
        self.assertEqual((self.out / "notes.md").read_text(), "Candidate notes.\n")
        info = self.out / "candidate.json"
        manifest = packages.read_json(info)
        self.assertEqual(manifest, {"version": "1.2.3", "tag": "v1.2.3", "repository": REPO,
                                    "commit": COMMIT, "plugin_id": "example"})
        plugin = release.verify_candidate(self.out, published=False)
        self.assertEqual(plugin["name"], "Example")
        record, = plugin["releases"]
        self.assertEqual(record["wheel"]["sha256"], self.fixture.release["wheel"]["sha256"])
        self.assertEqual(packages.read_json(self.catalog), EMPTY)
        for kind in ("wheel", "source"):
            artifact = self.out / "dist" / record[kind]["filename"]
            original = artifact.read_bytes()
            artifact.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
            with self.assertRaisesRegex(packages.PackageError, "SHA-256"):
                release.verify_candidate(self.out, published=False)
            artifact.write_bytes(original)
        for key in ("plugin_id", "repository", "commit", "tag", "version"):
            packages.write_json(info, {**manifest, key: "other"})
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "identity differs"):
                release.verify_candidate(self.out, published=True)

    def test_published_review_downloads_both_into_disposable_directory(self) -> None:
        release.prepare(self.repo, REPO, self.out)
        dist = self.out / "dist"
        record = packages.read_json(dist / "release.json")
        self.git.side_effect = None
        self.git.return_value = COMMIT + "\n"

        def download(cmd, *, check):
            self.assertTrue(check)
            self.assertEqual(cmd[:6], ["gh", "release", "download", "v1.2.3", "--repo", REPO])
            self.assertEqual(cmd[-2:], ["--pattern", "release.json"])
            shutil.copy2(dist / "release.json", cmd[cmd.index("--dir") + 1])

        self.run.side_effect = download
        for proxy in ("", "socks5://localhost:8080"):
            if proxy:
                packages.write_json(self.root / "yt_library.config.json", {"proxy": proxy})
            with patch.object(packages, "download_wheel") as fetch:
                fetch.side_effect = lambda item, path, **kw: shutil.copy2(dist / item["filename"], path)
                self.assertEqual(release.verify_candidate(self.out, published=True)["releases"], [record])
                self.assertEqual(fetch.call_count, 2)
                for call, kind in zip(fetch.call_args_list, ("wheel", "source")):
                    self.assertEqual(call.args[0], record[kind])
                    self.assertEqual(call.kwargs, {"proxy": proxy})
                    self.assertNotEqual(call.args[1].parent, dist)
                    self.assertFalse(call.args[1].exists())

    def test_approved_build_only_allows_check_and_uses_isolated_proxy_wheelhouse(self) -> None:
        packages.write_json(self.catalog, self.fixture.catalog)
        with self.assertRaisesRegex(ValueError, "Already approved"):
            self.build()
        proxy = "socks5://localhost:8080"
        packages.write_json(self.root / "yt_library.config.json", {"proxy": proxy})
        with patch.dict(os.environ, {"PIP_PROXY": "unused"}):
            details = self.build(test_only=True)
        fetch, build = self.run.call_args_list
        args = fetch.args[0]
        self.assertEqual(args[args.index("--proxy") + 1], proxy)
        self.assertIn("example-backend", args)
        env = build.kwargs["env"]
        self.assertEqual(env["PIP_NO_INDEX"], "1")
        self.assertEqual(env["PIP_FIND_LINKS"], args[args.index("--dest") + 1])
        self.assertNotIn("PIP_PROXY", env)
        self.assertFalse(Path(env["PIP_FIND_LINKS"]).exists())
        self.assertEqual(list(self.out.iterdir()), [self.out / self.fixture.wheel.name])
        self.assertEqual(details["sha256"], packages.sha256(self.out / self.fixture.wheel.name))

    def test_no_build_for_dirty_checkout_existing_output_or_unexpected_source(self) -> None:
        with patch.object(subprocess, "check_output", return_value=b" M README.md"):
            with self.assertRaisesRegex(ValueError, "isolate"):
                self.build()
        self.out.mkdir()
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.build()
        self.out = self.root / "new"
        for name, error in [("app.sqlite3", "Private"), ("a/cookies.txt", "Private"),
                            ("../app", "Unsafe"), ("drive:name", "Unsafe")]:
            with patch.dict(self.files, {name: "dummy"}), self.assertRaisesRegex(ValueError, error):
                self.build()
        for field, value in [("distribution", "yt-other"), ("repository_url", URL + "-other")]:
            plugin = {**self.fixture.plugin, "releases": [], field: value}
            packages.write_json(self.catalog, {"schema_version": 1, "plugins": [plugin]})
            with self.assertRaisesRegex(ValueError, "differs"):
                self.build()
        self.run.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_incomplete_sdist_or_different_wheel_is_rejected(self) -> None:
        for member in ("LICENSE", "ytl-plugin.json"):
            self.members = [member]
            with self.assertRaisesRegex(ValueError, "Source distribution"):
                self.build()
        self.fixture = WheelFixture(self.root, "1.2.4")
        with self.assertRaisesRegex(ValueError, "wheel identity"):
            self.build(test_only=True)
        self.assertFalse(self.out.exists())

    def test_prepare_rejects_failed_preconditions_and_changed_head(self) -> None:
        for repo, dest, tag, reason in [
            ("wrong", None, "", "owner/repository"), ("example/other", None, "", "origin"),
            (REPO, self.repo, "", "fresh"), (REPO, None, "v1.2.3", "destination"),
        ]:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                release.prepare(self.repo, repo, dest, tag)
        self.check.assert_not_called()
        self.run.assert_not_called()
        with patch.object(release, "clean_commit", side_effect=[COMMIT, "d" * 40]):
            with self.assertRaisesRegex(ValueError, "HEAD changed"):
                release.prepare(self.repo, REPO, self.out)
        self.assertFalse(self.out.exists())

    def test_check_runs_smoke_without_writing_and_rejects_incompatible_plugin(self) -> None:
        release.prepare(self.repo, REPO, None)
        self.smoke.assert_called_once()
        self.assertFalse(self.out.exists())
        self.fixture.manifest["plugin_api_version"] = 999
        self.fixture.files["yt_example/ytl-plugin.json"] = json.dumps(self.fixture.manifest).encode()
        self.fixture.write_wheel()
        with self.assertRaisesRegex(ValueError, "plugin API"):
            release.prepare(self.repo, REPO, self.out)
        self.smoke.assert_called_once()
        self.assertFalse(self.out.exists())

    def test_check_and_prepare_both_reject_the_wrong_distribution(self) -> None:
        self.fixture.wheel = self.root / "yt_other-1.2.3-py3-none-any.whl"
        self.fixture.files = {
            name.replace("yt_example-1.2.3.dist-info", "yt_other-1.2.3.dist-info"):
                data.replace(b"Name: yt-example", b"Name: yt-other")
            for name, data in self.fixture.files.items()
        }
        self.fixture.write_wheel()
        self.assertEqual(packages.inspect_wheel(self.fixture.wheel)["distribution"], "yt-other")
        for target in (None, self.out):
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "wheel identity"):
                release.prepare(self.repo, REPO, target)
        self.smoke.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_builder_entry_point_preserves_existing_catalog_url_case(self) -> None:
        plugin = dict(self.fixture.plugin, repository_url="https://github.com/Example/YT-Example",
                      releases=[])
        packages.write_json(self.catalog, {"schema_version": 1, "plugins": [plugin]})
        argv = [builder.__file__, str(self.repo), "example", "--catalog", str(self.catalog),
                "--destination", str(self.out)]
        with patch.object(sys, "argv", argv), self.assertRaises(SystemExit) as result:
            runpy.run_path(builder.__file__, run_name="__main__")
        self.assertEqual(result.exception.code, 0)
        record = json.loads(self.output.getvalue())
        self.assertEqual(record, packages.read_json(self.out / "release.json"))
        self.assertEqual(record["release_url"], plugin["repository_url"] + "/releases/tag/v1.2.3")

    def test_host_preparation_writes_notes_and_identity_only(self) -> None:
        (self.repo / "pyproject.toml").write_text("[tool.ruff]\n")
        (self.repo / "yt_example").rename(self.repo / "yt_library")
        (self.repo / "README.md").write_text("Current version: **1.2.3**\n")
        with patch.object(release, "git", side_effect=[
            str(self.repo), "", COMMIT, f"git@github.com:{release.HOST}.git", "", "", str(self.repo), "", COMMIT,
        ]):
            release.prepare(self.repo, release.HOST, self.out)
        self.check.assert_called_once_with(self.repo, False)
        self.run.assert_not_called()
        self.smoke.assert_not_called()
        self.assertEqual({p.name for p in self.out.iterdir()}, {"notes.md", "candidate.json"})
        self.assertEqual(packages.read_json(self.out / "candidate.json")["plugin_id"], "")

    def test_cli_only_writes_edited_notes_when_explicitly_requested(self) -> None:
        notes = self.root / "notes.md"
        notes.write_text("Test change.", encoding="utf-8")
        for command in ("check", "prepare"):
            argv = [release.__file__, command, REPO, "--root", str(self.repo)]
            if command == "prepare":
                argv += ["--tag", "v1.2.3", "--out", str(self.out)]
            with patch.object(sys, "argv", argv), patch.object(release, "prepare") as prepare:
                release.main()
                prepare.assert_called_once_with(self.repo, REPO, self.out if command == "prepare" else None,
                                                "v1.2.3" if command == "prepare" else "")
        with patch.object(sys, "argv", ["release", "catalog", "a", "b", "--previous", "v1", "--out", "x", "--published"]):
            with patch.object(release, "review_catalog") as review:
                release.main()
                review.assert_called_once_with([Path("a"), Path("b")], Path("x"), published=True, previous="v1")
        with patch.object(sys, "argv", ["release", "caller"]), patch.object(release, "clean_commit", return_value=COMMIT):
            release.main()
        self.assertEqual(self.output.getvalue(), release.caller(COMMIT))
        with patch.object(sys, "argv", ["release", "set-version", "1.2.4", "--root", str(self.repo), "--notes", str(notes)]):
            release.main()
        self.assertEqual(release.release_notes(self.repo, "1.2.4"), "Test change.\n")
        self.assertEqual(release.version_info(self.repo), ("example", "1.2.4"))
        self.assertFalse(self.out.exists())

    def test_notes_script_uses_only_requested_commit_range(self) -> None:
        self.git.side_effect = None
        self.git.return_value = "- First change\n"
        for args, revision in [([], "HEAD"), (["--since", "v1"], "v1..HEAD")]:
            with patch.object(sys, "argv", [release.__file__, "notes", "--root", str(self.repo), *args]):
                runpy.run_path(release.__file__, run_name="__main__")
            self.git.assert_called_with(["git", "log", "--format=- %s", "--end-of-options", revision, "--"],
                                        cwd=self.repo, encoding="utf-8")
        self.assertEqual(self.output.getvalue(), "- First change\n" * 2)


class ReleaseCommands(unittest.TestCase):
    def test_check_uses_tracked_files_and_only_runs_extra_node_suite_for_plugins(self) -> None:
        root = Path("fixture")
        names = [" run.py", "src/été.js", "tests/js.test.js", "tests/cases.py", "lib/été.py"]
        with patch.object(subprocess, "check_output", return_value="\0".join(names) + "\0") as tracked, \
                patch.dict(os.environ, {"YT_LIBRARY_NODE": "fixture-node"}):
            for plugin in (False, True):
                with self.subTest(plugin=plugin), patch.object(subprocess, "run") as run:
                    release.checks(root, plugin)
                    tracked.assert_called_with(["git", "ls-files", "-z", "--", "*.py", "*.js"], cwd=root,
                                               encoding="utf-8")
                    commands = [call.args[0] for call in run.call_args_list]
                    self.assertEqual(commands[0], (sys.executable, "-m", "py_compile", "--", " run.py", "tests/cases.py", "lib/été.py"))
                    self.assertIn((sys.executable, "-m", "ruff", "check", "."), commands)
                    self.assertIn(("git", "diff", "--check"), commands)
                    self.assertIn(("git", "show", "--check", "--format=", "HEAD"), commands)
                    self.assertIn((sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"), commands)
                    js = [command[1:] for command in commands if command[0] == "fixture-node"]
                    self.assertEqual(js, [("--version",), ("--check", "--", "src/été.js")] +
                                     ([("--test", "--", "tests/js.test.js")] if plugin else []))
                    for call in run.call_args_list:
                        self.assertTrue(call.kwargs["check"])
                        self.assertEqual(call.kwargs["cwd"], root)
                        self.assertEqual(call.kwargs["env"]["PYTHONPATH"], str(release.ROOT))

    def test_ancestor_repository_is_not_a_clean_project_root(self) -> None:
        with patch.object(release, "git", return_value=str(release.ROOT)):
            with self.assertRaisesRegex(ValueError, "repository root"):
                release.clean_commit(release.ROOT / "scripts")

    def test_disposable_host_actually_selects_compatible_candidate_without_touching_the_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = WheelFixture(Path(tmp))
            bundle = {"plugins/catalog.json": json.dumps(EMPTY),
                      "yt_library/schema.sql": (packages.ROOT / "yt_library/schema.sql").read_text(encoding="utf-8")}
            for path in (packages.ROOT / "yt_library").rglob("*.py"):
                bundle[path.relative_to(packages.ROOT).as_posix()] = path.read_text(encoding="utf-8")
            source = archive(bundle)
            probe = subprocess.check_output

            def checkout(cmd, *, cwd):
                if cmd[0] == "git":
                    self.assertEqual(cmd, ["git", "archive", "--format=zip", COMMIT, "yt_library", "plugins/catalog.json"])
                    return source
                self.assertEqual(cmd[:4], [sys.executable, "-I", "-B", "-c"])
                self.assertNotEqual(cwd, packages.ROOT)
                self.assertEqual(packages.read_json(Path(cwd) / "plugins/catalog.json"), EMPTY)
                return probe(cmd, cwd=cwd)

            with patch.object(release, "git", return_value=COMMIT) as resolve, \
                    patch.object(subprocess, "check_output", side_effect=checkout):
                view = release.selections(fixture.catalog, "v0.1.0")
            resolve.assert_called_once_with(release.ROOT, "rev-parse", "--verify", "--end-of-options", "v0.1.0^{commit}")
            self.assertEqual(view["selected"], {"example": "1.2.3"})
            self.assertEqual(view["commit"], COMMIT)
