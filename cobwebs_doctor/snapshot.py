"""Persistent snapshot history: one JSON file per run date."""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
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
    """Write today's snapshot, replacing an earlier run of the same day.

    Preserves the earliest ``first_run_at`` timestamp recorded on that day so
    same-day reruns on install day do not shift the grace-period baseline.
    """
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"snapshot-{snapshot['generated_at'][:10]}.json"
    existing = load(path) if path.is_file() else None
    if existing:
        first_run = existing.get("first_run_at") or existing.get("generated_at")
        if isinstance(first_run, str):
            snapshot = {**snapshot, "first_run_at": first_run}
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


def history_index(
    folder: Path, now: datetime | None = None
) -> tuple[dict[tuple[str, str, str, str], datetime], dict[str, datetime], set[tuple[str, str, str, str]]]:
    """Return ``(first_seen, baselines, baseline_new)`` from snapshots up to ``now``.

    ``first_seen`` maps ``(agent, kind, base_name, project)`` to the earliest
    snapshot timestamp containing that item. ``baselines`` maps each ``agent``
    to its earliest snapshot timestamp, so path-less items already present when
    history began are not mislabelled ``new`` on subsequent runs.
    ``baseline_new`` records items that were already labelled ``new`` in that
    baseline snapshot so editing them later does not end their grace period early.
    """
    earliest: dict[tuple[str, str, str, str], datetime] = {}
    baselines: dict[str, datetime] = {}
    baseline_new: set[tuple[str, str, str, str]] = set()
    for path in history(folder):
        data = load(path)
        if not data:
            continue
        raw_time = data.get("first_run_at") or data.get("generated_at")
        if not isinstance(raw_time, str):
            continue
        try:
            when = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
        except ValueError:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if now is not None and when > now:
            continue
        for agent, report in data.get("agents", {}).items():
            is_baseline = agent not in baselines or when < baselines[agent]
            if is_baseline:
                baselines[agent] = when
                baseline_new = {k for k in baseline_new if k[0] != agent}
            for item in report.get("items", []):
                project = str(item.get("project") or "")
                raw_name = str(item.get("name") or "")
                base_name = raw_name.removeprefix(f"{project}:") if project else raw_name
                key = (agent, str(item.get("kind") or ""), base_name, project)
                if key not in earliest or when < earliest[key]:
                    earliest[key] = when
                if when == baselines[agent] and item.get("verdict") == "new":
                    baseline_new.add(key)
    return earliest, baselines, baseline_new


def first_seen(folder: Path, now: datetime | None = None) -> dict[tuple[str, str, str, str], datetime]:
    """Earliest snapshot timestamp per ``(agent, kind, base_name, project)``."""
    return history_index(folder, now=now)[0]


def latest_before(folder: Path, date: str) -> dict | None:
    """The newest readable snapshot from an earlier day than ``date`` (YYYY-MM-DD)."""
    for path in reversed(history(folder)):
        if FILENAME.match(path.name).group(1) < date:
            data = load(path)
            if data:
                return data
    return None
