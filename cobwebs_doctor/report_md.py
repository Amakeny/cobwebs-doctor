"""Render a snapshot dictionary as Markdown."""

from __future__ import annotations

TOP_ITEMS = 15
TOP_UNMATCHED = 10


def cell(value) -> str:
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def inline(value) -> str:
    """One line of running text."""
    return " ".join(str(value).split())


def table(header: list[str], rows: list[list]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(cell(v) for v in row) + " |" for row in rows]
    return lines


def number(value) -> str:
    return "n/a" if value is None else f"{value:,}"


def title(name: str, report: dict) -> str:
    return f"{name} (experimental)" if report.get("experimental") else name


def render(snapshot: dict, changes: dict | None = None) -> str:
    days = snapshot["window_days"]
    agents = snapshot["agents"]
    rare = snapshot["rare_threshold"]
    grace = snapshot.get("grace_days", 0)
    tiers = f"\"rare\" means 1 to {rare - 1} uses." if rare > 1 else "No \"rare\" tier: one use counts as used."
    grace_note = (
        f" Grace period: {grace} days (\"new\" items are excluded from Cobwebs)."
        if grace > 0
        else " Grace period disabled."
    )
    lines = [
        "# cobwebs-doctor report",
        "",
        f"Generated {snapshot['generated_at']}. Window: last {days} days. {tiers}{grace_note}",
        "",
        "## Summary",
        "",
    ]
    if not agents:
        lines += ["No supported agent data found.", ""]
        return "\n".join(lines)

    rows = []
    for name, report in agents.items():
        sessions, counts, load = report.get("sessions", {}), report.get("counts", {}), report.get("overhead", {})
        rows.append(
            [
                title(name, report),
                sessions.get("interactive", 0),
                sessions.get("headless", 0),
                sessions.get("subagent", 0),
                counts.get("total", 0),
                counts.get("used", 0),
                counts.get("rare", 0),
                counts.get("unused", 0),
                counts.get("new", 0),
                counts.get("unknown", 0),
                counts.get("builtin", 0),
                counts.get("disabled", 0),
                number(load.get("startup_tokens", {}).get("median")),
                number(load.get("always_loaded", {}).get("shared_tokens")),
            ]
        )
    lines += table(
        [
            "Agent",
            "Sessions",
            "Headless",
            "Subagent runs",
            "Items",
            "Used",
            "Rare",
            "Unused",
            "New",
            "Unknown",
            "Built-in",
            "Disabled",
            "Startup tokens (measured median)",
            "Shared always-loaded (estimated)",
        ],
        rows,
    )
    lines += [""]
    if snapshot.get("projects"):
        lines += ["## Projects", ""]
        lines += table(["Label", "Folder"], [[k, v] for k, v in snapshot["projects"].items()])
        lines += [""]
    lines += cobwebs(agents)
    lines += new_items(agents)
    lines += builtins(agents)
    lines += overhead(agents)
    lines += render_changes(changes)

    lines += ["## Warnings", ""]
    warnings = [f"- {name}: {inline(w)}" for name, report in agents.items() for w in report.get("warnings", [])]
    lines += warnings or ["None."]
    lines += [""]
    return "\n".join(lines)


def cobwebs(agents: dict) -> list[str]:
    found = [
        (name, item)
        for name, report in agents.items()
        for item in report.get("items", [])
        if item["enabled"] and item.get("scope") != "builtin" and item["verdict"] in ("unused", "rare")
    ]
    found.sort(key=lambda x: (-x[1]["est_tokens"], x[0], x[1]["kind"], x[1]["name"].lower()))
    lines = ["## Cobwebs", ""]
    if not found:
        return lines + ["No unused or rarely used items.", ""]
    with_paths = any(item.get("path") for _, item in found)
    header = ["Agent", "Kind", "Name", "Scope", "Verdict", "Uses", "Always-loaded tokens (estimated)"]
    rows = []
    for name, item in found:
        row = [name, item["kind"], item["name"], item["scope"], item["verdict"], item["uses"], item["est_tokens"]]
        if with_paths:
            row.append(item.get("path") or "")
        rows.append(row)
    return lines + table(header + (["Path"] if with_paths else []), rows) + [""]


def new_items(agents: dict) -> list[str]:
    found = [
        (name, item)
        for name, report in agents.items()
        for item in report.get("items", [])
        if item["enabled"] and item.get("scope") != "builtin" and item["verdict"] == "new"
    ]
    if not found:
        return []
    found.sort(key=lambda x: (-x[1]["est_tokens"], x[0], x[1]["kind"], x[1]["name"].lower()))
    with_paths = any(item.get("path") for _, item in found)
    header = ["Agent", "Kind", "Name", "Scope", "Always-loaded tokens (estimated)"]
    rows = []
    for name, item in found:
        row = [name, item["kind"], item["name"], item["scope"], item["est_tokens"]]
        if with_paths:
            row.append(item.get("path") or "")
        rows.append(row)
    return [
        "## New (grace period)",
        "",
        "Unused items first seen within the grace period are listed here instead of in Cobwebs.",
        "",
        *table(header + (["Path"] if with_paths else []), rows),
        "",
    ]


def builtins(agents: dict) -> list[str]:
    found = [
        (name, item)
        for name, report in agents.items()
        for item in report.get("items", [])
        if item["enabled"] and item.get("scope") == "builtin"
    ]
    if not found:
        return []
    found.sort(key=lambda x: (-x[1]["est_tokens"], x[0], x[1]["kind"], x[1]["name"].lower()))
    with_paths = any(item.get("path") for _, item in found)
    header = ["Agent", "Kind", "Name", "Verdict", "Uses", "Always-loaded tokens (estimated)"]
    rows = []
    for name, item in found:
        row = [name, item["kind"], item["name"], item["verdict"], item["uses"], item["est_tokens"]]
        if with_paths:
            row.append(item.get("path") or "")
        rows.append(row)
    return [
        "## Built-in",
        "",
        "Shipped with the tool rather than installed by the user; excluded from Cobwebs but still counted in Overhead.",
        "",
        *table(header + (["Path"] if with_paths else []), rows),
        "",
    ]


def overhead(agents: dict) -> list[str]:
    lines = ["## Overhead", ""]
    lines += [
        "\"measured\" is the input size of the first model turn of an interactive session, from the agent's own "
        "token counts. \"estimated\" is characters / 4 of each always-loaded item; it does not cover the system "
        "prompt or built-in tool definitions.",
        "",
    ]
    for name, report in agents.items():
        load = report.get("overhead", {})
        startup = load.get("startup_tokens", {})
        always = load.get("always_loaded", {})
        lines += [f"### {title(name, report)}", ""]
        if startup.get("median") is None:
            lines += ["- Startup tokens: not available.", ""]
        else:
            lines += [
                f"- Startup tokens (measured): median {number(startup['median'])} "
                f"over {startup.get('sessions', 0)} sessions."
            ]
        lines += [
            f"- Always loaded everywhere (estimated): {number(always.get('shared_tokens', 0))} tokens.",
            f"- Project-scoped items, all projects added up (estimated): {number(always.get('project_tokens', 0))} "
            "tokens; a session loads only its own project's share.",
            "",
        ]
        categories = always.get("categories", [])
        if categories:
            lines += table(
                ["Category", "Scope", "Items", "Tokens (estimated)"],
                [[c["category"], c["scope"], c["items"], number(c["tokens"])] for c in categories],
            )
            lines += [""]
        heavy = sorted(
            (i for i in report.get("items", []) if i["enabled"] and i["always_loaded"] and i["est_tokens"]),
            key=lambda i: (-i["est_tokens"], i["name"].lower()),
        )[:TOP_ITEMS]
        if heavy:
            lines += [f"Heaviest always-loaded items (top {len(heavy)}):", ""]
            lines += table(
                ["Name", "Kind", "Scope", "Verdict", "Tokens (estimated)"],
                [[i["name"], i["kind"], i["scope"], i["verdict"], number(i["est_tokens"])] for i in heavy],
            )
            lines += [""]
        lines += unmatched(report)
        blind = sorted({i["kind"] for i in report.get("items", []) if i["verdict"] == "unknown"})
        if blind:
            lines += [f"No usage signal (reported as \"unknown\", not as unused): {', '.join(blind)}.", ""]
    return lines


def unmatched(report: dict) -> list[str]:
    entries = report.get("unmatched_usage", [])
    if not entries:
        return []
    shown = entries[:TOP_UNMATCHED]
    title_line = f"Used, but not among this agent's installed items (top {len(shown)} of {len(entries)}):"
    rows = [[e["kind"], e["name"], e["uses"]] for e in shown]
    return [title_line, "", *table(["Kind", "Name", "Uses"], rows), ""]


def render_changes(changes: dict | None) -> list[str]:
    lines = ["## Changes since last snapshot", ""]
    if not changes:
        return lines + ["No earlier snapshot to compare with.", ""]
    before, after = changes["window_days"]
    lines += [f"Compared with the snapshot of {changes['from']}."]
    if before != after:
        lines += [f"The windows differ ({before} and {after} days), so verdict changes are not like for like."]
    lines += [""]
    for name, change in changes["agents"].items():
        lines += [f"### {name}", ""]
        if change.get("removed_agent"):
            lines += ["In the earlier snapshot, not in this run.", ""]
            continue
        if change.get("new_agent"):
            lines += ["Not in the earlier snapshot.", ""]
            continue
        entries = []
        for label, key in (("Startup tokens (measured)", "startup_tokens"),
                           ("Shared always-loaded tokens (estimated)", "shared_estimated_tokens")):
            old, new = change[key]
            if old != new:
                entries.append(f"- {label}: {number(old)} to {number(new)}")
        entries += [f"- Added {i['kind']} {i['name']}" for i in change["added"]]
        entries += [f"- Removed {i['kind']} {i['name']}" for i in change["removed"]]
        entries += [f"- {i['kind']} {i['name']}: {i['from']} to {i['to']}" for i in change["verdict_changes"]]
        lines += [inline(e) for e in entries] or ["No changes."]
        lines += [""]
    return lines
