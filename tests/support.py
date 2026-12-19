"""Shared test helpers. Every fixture is synthetic."""

from __future__ import annotations

import hashlib
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 1, 31, tzinfo=timezone.utc)
SINCE = NOW - timedelta(days=30)


def tree_digest(folder: Path) -> str:
    """Fingerprint of every file name and content, to prove nothing was changed."""
    digest = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        digest.update(path.relative_to(folder).as_posix().encode())
        if path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()


class TempDirTest(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory(prefix="cobwebs-test-")
        self.addCleanup(holder.cleanup)
        self.tmp = Path(holder.name).resolve()

    def copy_fixture(self, name: str, project: str = "project") -> Path:
        """Copy a fixture tree and fill in the paths that must be absolute."""
        target = self.tmp / name
        shutil.copytree(FIXTURES / name, target)
        if project != "project":
            (target / "project").rename(target / project)
        replacements = {
            "__ROOT__": (target / "root").as_posix(),
            "__PROJECT__": (target / project).as_posix(),
            "__PROJECT_URI__": (target / project).as_uri(),
        }
        for path in target.rglob("*"):
            if path.is_file() and path.suffix in (".json", ".jsonl"):
                text = path.read_text(encoding="utf-8")
                for marker, value in replacements.items():
                    text = text.replace(marker, value)
                path.write_text(text, encoding="utf-8", newline="\n")
        return target
