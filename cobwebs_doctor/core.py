"""Join inventory with usage, total the overhead and compare snapshots."""

from __future__ import annotations

import statistics
from datetime import datetime, timedelta, timezone

from .adapters.base import Adapter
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


def scan(adapters: list[Adapter], days: int = 30, rare: int = 3, now: datetime | None = None) -> Snapshot:
    now = now or datetime.now(timezone.utc)
    snapshot = Snapshot(generated_at=now.isoformat(timespec="seconds"), window_days=days, rare_threshold=rare)
    for adapter in adapters:
        try:
            report = evaluate(adapter, now - timedelta(days=days), rare)
        except Exception as error:  # one broken agent must not take the report down
            adapter.warn(f"{adapter.name}: scan failed ({type(error).__name__}: {error})")
            report = AgentReport(agent=adapter.name, experimental=adapter.experimental, warnings=adapter.warnings)
        snapshot.agents[adapter.name] = report
    return snapshot


def evaluate(adapter: Adapter, since: datetime, rare: int) -> AgentReport:
    events = adapter.usage(since)
    stats = adapter.sessions(since)
    items = unique_items(adapter.inventory())
    unmatched = assign_usage(items, events)
    assign_verdicts(items, adapter.usage_kinds, rare)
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
    """Keep one item per (kind, name); files that merely share a label get a suffix."""
    result: list[Item] = []
    seen: dict[tuple[str, str], Item] = {}
    for item in items:
        key = (item.kind, item.name)
        if key in seen:
            if item.kind not in ("rules_file", "memory_file") or item.path == seen[key].path:
                continue
            number = 2
            while (item.kind, f"{item.name} #{number}") in seen:
                number += 1
            item.name = f"{item.name} #{number}"
            key = (item.kind, item.name)
        seen[key] = item
        result.append(item)
    return result


def assign_usage(items: list[Item], events: list[UsageEvent]) -> list[dict]:
    """Count events on items. Returns the usage that matches nothing installed."""
    exact: dict[tuple[str, str], Item] = {}
    alias: dict[tuple[str, str], Item] = {}
    short: dict[tuple[str, str], list[Item]] = {}
    for item in items:
        exact[(item.kind, item.name)] = item
        for name in item.aliases:
            alias.setdefault((item.kind, name), item)
        if item.kind in ("skill", "command") and ":" in item.name:
            short.setdefault((item.kind, item.name.rsplit(":", 1)[1]), []).append(item)

    def find(event: UsageEvent) -> Item | None:
        kinds = TARGETS.get(event.kind, (event.kind,))
        for table in (exact, alias):
            for kind in kinds:
                if (kind, event.name) in table:
                    return table[(kind, event.name)]
        matches = [item for kind in kinds for item in short.get((kind, event.name), [])]
        return matches[0] if len(matches) == 1 else None

    latest: dict[int, datetime] = {}
    unmatched: dict[tuple[str, str], int] = {}
    for event in events:
        item = find(event)
        if item is None:
            unmatched[(event.kind, event.name)] = unmatched.get((event.kind, event.name), 0) + 1
            continue
        item.uses += 1
        previous = latest.get(id(item))
        if previous is None or event.timestamp > previous:
            latest[id(item)] = event.timestamp
    for item in items:
        if id(item) in latest:
            item.last_used = latest[id(item)].isoformat(timespec="seconds")

    # A plugin is used as much as the things it ships.
    for plugin in (i for i in items if i.kind == "plugin"):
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


def diff(previous: dict, current: dict) -> dict:
    """What changed between two snapshot dictionaries, for the agents both contain."""
    result = {
        "from": previous.get("generated_at"),
        "to": current.get("generated_at"),
        "window_days": [previous.get("window_days"), current.get("window_days")],
        "agents": {},
    }
    before_agents = previous.get("agents", {})
    for name, report in current.get("agents", {}).items():
        if name not in before_agents:
            result["agents"][name] = {"new_agent": True}
            continue
        before = before_agents[name]
        old = {(i["kind"], i["name"]): i for i in before.get("items", [])}
        new = {(i["kind"], i["name"]): i for i in report.get("items", [])}

        def measured(r: dict):
            return r.get("overhead", {}).get("startup_tokens", {}).get("median")

        def estimated(r: dict):
            return r.get("overhead", {}).get("always_loaded", {}).get("shared_tokens")

        result["agents"][name] = {
            "added": [{"kind": k, "name": n} for k, n in sorted(new.keys() - old.keys())],
            "removed": [{"kind": k, "name": n} for k, n in sorted(old.keys() - new.keys())],
            "verdict_changes": [
                {"kind": k, "name": n, "from": old[(k, n)]["verdict"], "to": new[(k, n)]["verdict"]}
                for k, n in sorted(new.keys() & old.keys())
                if old[(k, n)]["verdict"] != new[(k, n)]["verdict"]
            ],
            "startup_tokens": [measured(before), measured(report)],
            "shared_estimated_tokens": [estimated(before), estimated(report)],
        }
    return result
