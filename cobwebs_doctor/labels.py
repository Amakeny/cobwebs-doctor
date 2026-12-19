"""Anonymous, stable names for project folders.

Reports must be safe to share, so a project is called ``project-1``,
``project-2`` and so on. The snapshot directory remembers which number a folder
got (keyed by a hash of its path), so a label means the same folder across runs.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Iterable

from .adapters.base import ENCODED, path_key

LABEL = re.compile(r"^project-(\d+)$")


class ProjectLabels:
    def __init__(self, known: dict[str, str] | None = None) -> None:
        self.known = {k: v for k, v in (known or {}).items() if isinstance(v, str) and LABEL.match(v)}
        self.folders: dict[str, str] = {}  # label to folder, filled as labels are used

    @staticmethod
    def _digest(project: str) -> str:
        key = project if project.startswith(ENCODED) else path_key(Path(project))
        return hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:16]

    def assign(self, projects: Iterable[str], home: Path) -> dict[str, str]:
        """Map each project folder to its label. The home folder is ``~``."""
        result: dict[str, str] = {}
        pending = []
        home_key = path_key(home)
        for project in set(projects):
            if not project.startswith(ENCODED) and path_key(Path(project)) == home_key:
                result[project] = "~"
            else:
                pending.append((self._digest(project), project))
        for digest, project in sorted(pending):
            label = self.known.get(digest)
            if label is None:
                used = [int(LABEL.match(v).group(1)) for v in self.known.values()]
                label = f"project-{max(used, default=0) + 1}"
                self.known[digest] = label
            result[project] = label
            self.folders[label] = project.removeprefix(ENCODED)
        return result
