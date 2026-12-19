"""Persistent snapshot history: one JSON file per run date."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Mapping

from .model import SCHEMA_VERSION

FILENAME = re.compile(r"^snapshot-(\d{4}-\d{2}-\d{2})\.json$")


def default_dir(env: Mapping[str, str] | None = None, platform: str | None = None) -> Path:
    env = os.environ if env is None else env
    platform = platform or sys.platform
    if platform == "win32":
        base = env.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    else:
        base = env.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "cobwebs-doctor"


def write(snapshot: dict, folder: Path) -> Path:
    """Write today's snapshot, replacing an earlier run of the same day."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"snapshot-{snapshot['generated_at'][:10]}.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(snapshot, ensure_ascii=False, indent=1), encoding="utf-8")
    temporary.replace(path)
    return path


def history(folder: Path) -> list[Path]:
    """Snapshot files, oldest first."""
    if not folder.is_dir():
        return []
    return sorted((p for p in folder.iterdir() if FILENAME.match(p.name)), key=lambda p: p.name)


def load(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        return None
    return data


def load_labels(folder: Path) -> dict:
    """The project label mapping (path hash to label) of earlier runs."""
    try:
        data = json.loads((folder / "projects.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_labels(folder: Path, labels: dict) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "projects.json").write_text(json.dumps(labels, indent=1), encoding="utf-8")


def latest_before(folder: Path, date: str) -> dict | None:
    """The newest readable snapshot from an earlier day than ``date`` (YYYY-MM-DD)."""
    for path in reversed(history(folder)):
        if FILENAME.match(path.name).group(1) < date:
            data = load(path)
            if data:
                return data
    return None
