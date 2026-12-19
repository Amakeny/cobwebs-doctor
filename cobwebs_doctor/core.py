"""Join inventory with usage, total the overhead and compare snapshots."""

from __future__ import annotations

import os
import statistics
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Callable

from .adapters.base import Adapter, path_key
from .labels import ProjectLabels
from .model import VERDICTS, AgentReport, Item, Snapshot, UsageEvent

CATEGORIES = {
    "rules_file": "rules files",
    "memory_file": "memory index",
    "skill": "skill listing",
    "command": "command listing",
    "subagent": "subagent listing",
    "mcp_server": "MCP tools and instructions",
}
#: which item kinds a usage event may refer to, in order of preference
TARGETS = {
    "skill": ("skill", "command"),
    "command": ("command", "skill"),
    "subagent": ("subagent",),
    "mcp_server": ("mcp_server",),
}
COMPONENT_KINDS = ("skill", "command", "subagent", "mcp_server")
#: kinds that exist separately in each project that defines them
PER_PROJECT = ("skill", "command", "subagent", "hook", "rules_file", "memory_file")
FILE_KINDS = ("rules_file", "memory_file")
#: kinds where a project's item does not hide behind a user one of the same name (both hooks run)
NEVER_HIDDEN = (*FILE_KINDS, "hook")


def scan(
    adapters: list[Adapter],
    days: int = 30,
    rare: int = 3,
    now: datetime | None = None,
    labels: ProjectLabels | None = None,
) -> Snapshot:
    labels = labels or ProjectLabels()
    now = now or datetime.now(timezone.utc)
    snapshot = Snapshot(generated_at=now.isoformat(timespec="seconds"), window_days=days, rare_threshold=rare)
    for adapter in adapters:
        try:
            report = evaluate(adapter, now - timedelta(days=days), rare, labels)
        except Exception as error:  # one broken agent must not take the report down
            adapter.warn(f"{adapter.name}: scan failed ({type(error).__name__}: {error})")
            report = AgentReport(agent=adapter.name, experimental=adapter.experimental, warnings=adapter.warnings)
        snapshot.agents[adapter.name] = report
    return snapshot


def evaluate(adapter: Adapter, since: datetime, rare: int, labels: ProjectLabels | None = None) -> AgentReport:
    labels = labels or ProjectLabels()
    events = adapter.usage(since)
    stats = adapter.sessions(since)
    items = unique_items(adapter.inventory())
    unmatched = assign_usage(items, events, adapter.warn)
    assign_verdicts(items, adapter.usage_kinds, rare)
    apply_labels(items, labels.assign((i.project for i in items if i.project), adapter.home))
    items.sort(key=lambda i: (i.kind, i.name.lower()))

    counts = {verdict: sum(1 for i in items if i.verdict == verdict and i.enabled) for verdict in VERDICTS}
    counts["disabled"] = sum(1 for i in items if not i.enabled)
    counts["total"] = len(items)

    interactive = [s for s in stats if not s.is_subagent and not s.is_headless]
    startup = [s.startup_tokens_measured for s in interactive if s.startup_tokens_measured]
    sessions = {
        "interactive": len(interactive),
        "headless": sum(1 for s in stats if s.is_headless and not s.is_subagent),
        "subagent": sum(1 for s in stats if s.is_subagent),
        "compactions": sum(s.compactions for s in stats),
    }
    return AgentReport(
        agent=adapter.name,
        experimental=adapter.experimental,
        sessions=sessions,
        overhead=overhead(items, startup),
        counts=counts,
        items=items,
        unmatched_usage=unmatched,
        warnings=adapter.warnings,
    )


def unique_items(items: list[Item]) -> list[Item]:
    """One item per (kind, name), or per project for the kinds each project has its own copy of.

    A user-level or plugin skill, command or agent hides a project one of the same name.
    """
    shared = {(i.kind, i.name) for i in items if not i.project}
    result: list[Item] = []
    seen: dict[tuple[str, str, str], Item] = {}
    for item in items:
        if item.project and item.kind not in NEVER_HIDDEN and (item.kind, item.name) in shared:
            continue
        project = item.project if item.kind in PER_PROJECT else ""
        key = (item.kind, item.name, project)
        if key in seen:
            if item.kind not in FILE_KINDS or item.path == seen[key].path:
                continue
            number = 2
            while (item.kind, f"{item.name} #{number}", project) in seen:
                number += 1
            item.name = f"{item.name} #{number}"
            key = (item.kind, item.name, project)
        seen[key] = item
        result.append(item)
    return result


def apply_labels(items: list[Item], labels: dict[str, str]) -> None:
    """Put the anonymous project label into names that need it, and drop the folder itself."""
    copies: dict[tuple[str, str], int] = {}
    for item in items:
        copies[(item.kind, item.name)] = copies.get((item.kind, item.name), 0) + 1
    for item in items:
        if not item.project:
            continue
        label = labels[item.project]
        if item.kind in FILE_KINDS:
            item.name = f"{label}/{item.name}"
        elif copies[(item.kind, item.name)] > 1:
            item.name = f"{label}:{item.name}"
        item.project = label


@lru_cache(maxsize=4096)
def _folder_key(folder: str) -> str:
    return path_key(Path(folder))


def _in_project(items: list[Item], folder: str) -> list[Item]:
    """The items of the closest project that contains ``folder``."""
    if not folder:
        return []
    where = _folder_key(folder)
    inside = []
    for item in items:
        if item.project:
            key = _folder_key(item.project)
            if where == key or where.startswith(key.rstrip("/\\") + os.sep):  # a drive root ends in a separator
                inside.append((len(key), item))
    longest = max((length for length, _ in inside), default=0)
    return [i for length, i in inside if length == longest]


def assign_usage(items: list[Item], events: list[UsageEvent], warn: Callable[[str], None] | None = None) -> list[dict]:
    """Count events on items. Returns the usage that matches nothing installed."""
    exact: dict[tuple[str, str], list[Item]] = {}
    alias: dict[tuple[str, str], list[Item]] = {}
    short: dict[tuple[str, str], list[Item]] = {}
    for item in items:
        exact.setdefault((item.kind, item.name), []).append(item)
        for name in item.aliases:
            alias.setdefault((item.kind, name), []).append(item)
        if item.kind in ("skill", "command") and ":" in item.name:
            short.setdefault((item.kind, item.name.rsplit(":", 1)[1]), []).append(item)

    def find(event: UsageEvent) -> list[Item]:
        kinds = TARGETS.get(event.kind, (event.kind,))
        for table in (exact, alias):
            for kind in kinds:
                found = table.get((kind, event.name))
                if found:
                    return found
        matches = [item for kind in kinds for item in short.get((kind, event.name), [])]
        return matches if len({item.name for item in matches}) == 1 else []

    latest: dict[int, datetime] = {}
    unmatched: dict[tuple[str, str], int] = {}
    for event in events:
        found = find(event)
        if not found:
            unmatched[(event.kind, event.name)] = unmatched.get((event.kind, event.name), 0) + 1
            continue
        if len(found) > 1:
            own = _in_project(found, event.project)
            if own:
                found = own[:1]
            elif all(i.project for i in found) and len({i.name for i in found}) == 1:
                if warn:
                    warn("a use of a name that several projects define could not be placed; it counts for each")
            else:
                found = found[:1]
        for item in found:
            item.uses += 1
            previous = latest.get(id(item))
            if previous is None or event.timestamp > previous:
                latest[id(item)] = event.timestamp
    for item in items:
        if id(item) in latest:
            item.last_used = latest[id(item)].isoformat(timespec="seconds")

    # A plugin is used as much as the things it ships.
    for plugin in (i for i in items if i.kind == "plugin" and i.source):
        parts = [i for i in items if i.source == plugin.source and i.kind in COMPONENT_KINDS]
        plugin.uses = sum(i.uses for i in parts)
        plugin.last_used = max((i.last_used for i in parts if i.last_used), default=None)

    return [
        {"kind": kind, "name": name, "uses": uses}
        for (kind, name), uses in sorted(unmatched.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


def assign_verdicts(items: list[Item], usage_kinds: frozenset[str], rare: int) -> None:
    trackable_plugins = {i.source for i in items if i.kind in COMPONENT_KINDS and i.source and i.enabled}
    for item in items:
        blind = item.kind not in usage_kinds
        if item.kind == "plugin" and item.enabled and item.source not in trackable_plugins:
            blind = True  # hooks only: nothing to observe
        if blind:
            item.verdict = "unknown"
        elif item.uses == 0:
            item.verdict = "unused"
        elif item.uses < rare:
            item.verdict = "rare"
        else:
            item.verdict = "used"


def overhead(items: list[Item], startup: list[int]) -> dict:
    """Measured first-turn size, plus an estimate of what each always-loaded item adds to it."""
    totals: dict[tuple[str, str], list[int]] = {}
    for item in items:
        if not (item.enabled and item.always_loaded and item.kind in CATEGORIES):
            continue
        group = "project" if item.scope == "project" else "shared"
        bucket = totals.setdefault((group, CATEGORIES[item.kind]), [0, 0])
        bucket[0] += item.est_tokens
        bucket[1] += 1
    return {
        "startup_tokens": {
            "label": "measured",
            "median": int(statistics.median(startup)) if startup else None,
            "sessions": len(startup),
        },
        "always_loaded": {
            "label": "estimated",
            "shared_tokens": sum(t for (group, _), (t, _n) in totals.items() if group == "shared"),
            "project_tokens": sum(t for (group, _), (t, _n) in totals.items() if group == "project"),
            "categories": [
                {"scope": group, "category": category, "tokens": tokens, "items": count}
                for (group, category), (tokens, count) in sorted(totals.items(), key=lambda kv: -kv[1][0])
            ],
        },
    }


def _by_identity(report: dict) -> dict[tuple[str, str, str], dict]:
    """Items keyed so that gaining a ``project-N:`` prefix is not a change.

    A project's item is prefixed only while another project has one of the same name.
    """
    found = {}
    for item in report.get("items", []):
        project = item.get("project", "")
        name = item["name"].removeprefix(f"{project}:") if project else item["name"]
        found[(item["kind"], name, project)] = item
    return found


def diff(previous: dict, current: dict) -> dict:
    """What changed between two snapshot dictionaries, for the agents both contain."""
    result = {
        "from": previous.get("generated_at"),
        "to": current.get("generated_at"),
        "window_days": [previous.get("window_days"), current.get("window_days")],
        "agents": {},
    }
    before_agents = previous.get("agents", {})
    for name in sorted(before_agents.keys() - current.get("agents", {}).keys()):
        result["agents"][name] = {"removed_agent": True}
    for name, report in current.get("agents", {}).items():
        if name not in before_agents:
            result["agents"][name] = {"new_agent": True}
            continue
        before = before_agents[name]
        old, new = _by_identity(before), _by_identity(report)

        def measured(r: dict):
            return r.get("overhead", {}).get("startup_tokens", {}).get("median")

        def estimated(r: dict):
            return r.get("overhead", {}).get("always_loaded", {}).get("shared_tokens")

        result["agents"][name] = {
            "added": [{"kind": new[k]["kind"], "name": new[k]["name"]} for k in sorted(new.keys() - old.keys())],
            "removed": [{"kind": old[k]["kind"], "name": old[k]["name"]} for k in sorted(old.keys() - new.keys())],
            "verdict_changes": [
                {"kind": new[k]["kind"], "name": new[k]["name"], "from": old[k]["verdict"], "to": new[k]["verdict"]}
                for k in sorted(new.keys() & old.keys())
                if old[k]["verdict"] != new[k]["verdict"]
            ],
            "startup_tokens": [measured(before), measured(report)],
            "shared_estimated_tokens": [estimated(before), estimated(report)],
        }
    return result
