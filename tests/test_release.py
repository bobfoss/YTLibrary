from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import release
from scripts.smoke_plugin_wheel import PROBE
from yt_library import plugin_packages as packages


class ReleaseChecks(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.metadata = self.root / "pyproject.toml"
        self.metadata.write_text('[project]\nversion = "0.1.0"\n'
                                 '[project.entry-points."yt_library.plugins"]\nexample = "example.plugin:create"\n')
        (self.root / "example").mkdir()
        (self.root / "example/__init__.py").write_text('__version__ = "0.1.0"\n')
        self.changelog = self.root / "CHANGELOG.md"

    def test_bump_plugin_and_core_preserves_historical_notes(self):
        with patch.object(release, "clean_commit"):
            release.set_version(self.root, "0.1.0", "First release.")
            release.set_version(self.root, "0.2.0", "New capability.")
            self.assertEqual(release.version_info(self.root), ("example", "0.2.0"))
            self.assertEqual(release.release_notes(self.root, "0.2.0"), "New capability.\n")
            with self.assertRaises(ValueError):
                release.set_version(self.root, "0.2.0", "Overwrite.")
            self.assertIn("First release.", self.changelog.read_text())
            self.metadata.write_text("[tool.ruff]\n")
            (self.root / "example").rename(self.root / "yt_library")
            (self.root / "README.md").write_text("Current version: **0.2.0**\n")
            release.set_version(self.root, "1.0.0", "Upgrade instructions.")
            self.assertEqual(release.version_info(self.root), ("", "1.0.0"))

    def test_reject_drift_missing_notes_and_dirty_worktree(self):
        self.changelog.write_text("# Changelog\n\n## 0.1.0\n")
        for version in ("0.2.0", "0.1.0"):
            with self.assertRaises(ValueError):
                release.release_notes(self.root, version)
        (self.root / "example/__init__.py").write_text('__version__ = "0.1.1"\n')
        with self.assertRaises(ValueError):
            release.version_info(self.root)
        with patch.object(release, "git", side_effect=[str(self.root), " M README.md"]):
            with self.assertRaisesRegex(ValueError, "isolate"):
                release.clean_commit(self.root)

    def test_root_factory_check_and_version_update_agree(self):
        self.metadata.write_text(self.metadata.read_text().replace("example.plugin:create", "example:create"))
        self.assertEqual(release.version_info(self.root), ("example", "0.1.0"))
        with patch.object(release, "clean_commit"):
            release.set_version(self.root, "1.0.0", "Ship it.")
        self.assertEqual(release.version_info(self.root), ("example", "1.0.0"))
        self.assertIn('example = "example:create"', self.metadata.read_text())
        self.assertEqual(release.release_notes(self.root, "1.0.0"), "Ship it.\n")

    def test_invalid_version_or_marker_does_not_edit_any_files(self):
        original = self.metadata.read_bytes()
        module = self.root / "example/__init__.py"
        with patch.object(release, "clean_commit"):
            for version, notes in [("0.0.9", "Older"), ("v1", "Bad"), ("0.01.2", "Noncanonical"), ("1.0.0", " ")]:
                with self.subTest(version=version), self.assertRaisesRegex(ValueError, "non-decreasing"):
                    release.set_version(self.root, version, notes)
            module.write_text("__version__ = '0.1.0'\n")
            with self.assertRaisesRegex(ValueError, "exactly one version marker"):
                release.set_version(self.root, "1.0.0", "Edited")
        self.assertEqual(self.metadata.read_bytes(), original)
        self.assertFalse(self.changelog.exists())
        module.write_text('__version__ = "1.0rc1"\n')
        with self.assertRaisesRegex(ValueError, "stable"):
            release.version_info(self.root)
        module.write_text('__version__ = "1.0.0"\n')
        module.parent.rename(self.root / "yt_library")
        self.metadata.write_text("[tool.ruff]\n")
        (self.root / "README.md").write_text("Current version: **0.9.0**\n")
        with self.assertRaisesRegex(ValueError, "README"):
            release.version_info(self.root)

    def test_later_release_tag_blocks_old_version_even_if_requested_tag_is_unused(self):
        with patch.object(release, "git", side_effect=["", "other\nv0.1.0\nv1.10.0"]):
            with self.assertRaisesRegex(ValueError, "older than v1.10.0"):
                release.validate_tag(self.root, "1.9.1", "", "a" * 40)

    def test_never_reuse_move_or_implicitly_create_tags(self):
        with patch.object(release, "git", return_value="v1.0.0"):
            for tag in ("", "v1.1.0", "v1.0.0"):
                with self.assertRaises(ValueError):
                    release.validate_tag(self.root, "1.0.0", tag, "a" * 40)
        with patch.object(release, "git", return_value=""):
            with self.assertRaises(ValueError):
                release.validate_tag(self.root, "1.0.0", "v1.0.0", "a" * 40)
        with patch.object(release, "git", side_effect=["v1.0.0", "a" * 40, "v1.0.0"]), \
                patch.object(release.subprocess, "run") as run:
            release.validate_tag(self.root, "1.0.0", "v1.0.0", "a" * 40)
            run.assert_called_once_with(["git", "merge-base", "--is-ancestor", "a" * 40, "origin/main"],
                                        cwd=self.root, check=True)

    def test_review_fails_closed_before_writing_or_fetching(self):
        with self.assertRaisesRegex(ValueError, "new file"):
            with patch.object(release, "clean_commit"):
                release.review_catalog([], self.metadata, published=False, previous="HEAD")
        catalog = packages.read_json(packages.CATALOG)
        plugin = catalog["plugins"][0]
        record = plugin["releases"][0]
        plugin["releases"] = [record]
        repo = plugin["repository_url"].split("github.com/")[1]
        candidate = {"plugin_id": plugin["id"], "repository": repo,
                     **{k: record[k] for k in ("tag", "commit", "version")}}
        (self.root / "candidate.json").write_text(json.dumps(candidate))
        packages.write_json(self.root / "catalog-candidate.json", {"schema_version": 1, "plugins": [plugin]})
        with patch.object(release.subprocess, "check_output", return_value="b" * 40), \
                patch.object(release.subprocess, "run") as download:
            with self.assertRaisesRegex(ValueError, "another commit"):
                release.verify_candidate(self.root, published=True)
            download.assert_not_called()
        with patch.object(release.subprocess, "check_output") as gh:
            (self.root / "dist").mkdir()
            (self.root / "dist/release.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "metadata"):
                release.verify_candidate(self.root, published=False)
            gh.assert_not_called()

    def test_rehearsal_retains_previous_records_and_requires_current_selection(self):
        fixture = packages.read_json(packages.CATALOG)["plugins"][0]
        plugin = dict(fixture, releases=fixture["releases"][:1])
        previous = {"selected": {plugin["id"]: plugin["releases"][0]["version"]}}
        unsupported = {"selected": {}}
        dest = self.root / "preview.json"
        with patch.object(release, "clean_commit"), patch.object(release, "verify_candidate", return_value=plugin):
            for selection in [(unsupported, previous, previous), (previous, unsupported, previous)]:
                with patch.object(release, "selections", side_effect=selection), self.assertRaises(ValueError):
                    release.review_catalog([self.root], dest, published=False, previous="HEAD")
                self.assertFalse(dest.exists())
            with patch.object(release, "selections", return_value=previous):
                release.review_catalog([self.root], dest, published=False, previous="HEAD")
            self.assertEqual(packages.read_json(dest), packages.read_json(packages.CATALOG))

    def test_caller_pins_workflow_and_host_to_same_revision(self):
        caller = release.caller("b" * 40)
        self.assertEqual(caller.count("b" * 40), 2)
        self.assertNotIn("secrets: inherit", caller)

    def test_installed_provider_receives_real_host_context_without_credentials(self):
        dist = self.root / "example-0.1.0.dist-info"
        dist.mkdir()
        (dist / "METADATA").write_text("Name: example\nVersion: 0.1.0\nLicense-Expression: GPL-3.0-or-later\n")
        (dist / "entry_points.txt").write_text("[yt_library.plugins]\nexample = example.plugin:Example\n")
        package = self.root / "example"
        (package / "ytl-plugin.json").write_text(json.dumps({
            "id": "example", "config_template": {}, "plugin_api_version": 2, "browser_api_version": None,
            "required_host_features": ["youtube_account_identity_v1"],
        }))
        (package / "plugin.py").write_text("""
class Example:
    plugin_id = "example"
    plugin_version = "0.1.0"
    plugin_api_version = 2
    required_host_features = {"youtube_account_identity_v1"}
    def start(self, context):
        self.identity = context.youtube_account_identity
        self.marker = context.resolve_path("shutdown.txt")
    def status(self):
        return {"state": "ready"}
    def shutdown(self):
        self.marker.write_text("done")
""")
        with tempfile.TemporaryDirectory() as data:
            subprocess.run([sys.executable, "-I", "-B", "-c", PROBE, self.root, data, packages.ROOT],
                           cwd=data, check=True, capture_output=True)
            self.assertEqual((Path(data) / "shutdown.txt").read_text(), "done")
