"""Display the running checkout in Admin without changing the release version."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess

from .. import __version__


@dataclass(frozen=True, slots=True)
class AdminVersion:
    label: str = f"v{__version__}"
    title: str = ""

    @classmethod
    def from_checkout(cls, root: Path) -> AdminVersion:
        """Only count commits since this release's own reachable tag."""
        tag = f"v{__version__}"
        if not (root / ".git").exists():
            return cls()
        try:
            result = subprocess.run(
                ["git", "--git-dir=.git", "describe", "--tags", "--long", "--abbrev=7", "--match", tag, "HEAD"],
                cwd=root, check=True, timeout=2, capture_output=True, encoding="ascii", errors="replace",
                env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"},
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            return cls()
        match = re.fullmatch(rf"{re.escape(tag)}-([1-9][0-9]*)-g([0-9a-f]{{7,64}})", result.stdout.strip())
        if not match:
            return cls()
        count, commit = match.groups()
        unit = "commit" if count == "1" else "commits"
        return cls(f"{tag} +{count} {commit}", f"{count} {unit} ahead of {tag}")
