"""The running build is a startup observation, not the package version."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from yt_library import __version__
from yt_library.application.version import AdminVersion


class AdminVersionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tag = f"v{__version__}"

    @unittest.skipUnless(shutil.which("git"), "No local Git executable")
    def test_only_commits_after_the_matching_release_count(self) -> None:
        def git(*args: str) -> str:
            return subprocess.check_output(
                ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "-c", "commit.gpgSign=false", "-c", "tag.gpgSign=false", *args],
                # On Windows, restoring a patched environment can drop empty Git values from native inheritance.
                cwd=self.root, env=os.environ.copy(), timeout=10, text=True,
            ).strip()

        git("init", "-q")
        git("commit", "-q", "--allow-empty", "-m", "Release")
        git("tag", "v0.0.0")
        self.assertEqual(AdminVersion.from_checkout(self.root), AdminVersion())
        git("tag", self.tag)
        self.assertEqual(AdminVersion.from_checkout(self.root), AdminVersion(self.tag, ""))
        git("commit", "-q", "--allow-empty", "-m", "First")
        git("tag", "unrelated")
        first = AdminVersion.from_checkout(self.root)
        self.assertEqual(first.label, f"{self.tag} +1 {git('rev-parse', '--short=7', 'HEAD')}")
        self.assertEqual(first.title, f"1 commit ahead of {self.tag}")
        git("commit", "-q", "--allow-empty", "-m", "Second")
        second = AdminVersion.from_checkout(self.root)
        self.assertEqual(second.label, f"{self.tag} +2 {git('rev-parse', '--short=7', 'HEAD')}")
        self.assertEqual(second.title, f"2 commits ahead of {self.tag}")

    def test_optional_git_cannot_break_startup_or_supply_arbitrary_html(self) -> None:
        with patch("yt_library.application.version.subprocess.run") as run:
            self.assertEqual(AdminVersion.from_checkout(self.root), AdminVersion())
            run.assert_not_called()
            (self.root / ".git").touch()  # A linked worktree uses a file.
            for failure in (FileNotFoundError(), subprocess.TimeoutExpired("git", 2),
                            subprocess.CalledProcessError(128, "git")):
                with self.subTest(failure=failure):
                    run.side_effect = failure
                    self.assertEqual(AdminVersion.from_checkout(self.root), AdminVersion())
            run.side_effect = None
            for output in ("", "v0.0.0-10-gabcdef0", f"{self.tag}-1-g<script>", f"{self.tag}-0-gabc1234"):
                with self.subTest(output=output):
                    run.return_value.stdout = output
                    self.assertEqual(AdminVersion.from_checkout(self.root), AdminVersion())
            run.return_value.stdout = f"{self.tag}-117-gabc12345\n"
            self.assertEqual(AdminVersion.from_checkout(self.root).label, f"{self.tag} +117 abc12345")
