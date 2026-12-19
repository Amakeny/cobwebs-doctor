"""Render a snapshot dictionary as Markdown."""

from __future__ import annotations

TOP_ITEMS = 15


def cell(value) -> str:
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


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
    lines = [
        "# cobwebs-doctor report",
        "",
        f"Generated {snapshot['generated_at']}. Window: last {days} days. "
        f"\"rare\" means 1 to {snapshot['rare_threshold'] - 1} uses.",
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
                counts.get("unknown", 0),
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
            "Unknown",
            "Disabled",
            "Startup tokens (measured median)",
            "Shared always-loaded (estimated)",
        ],
        rows,
    )
    lines += [""]
    lines += cobwebs(agents)
    lines += overhead(agents)
    lines += render_changes(changes)

    lines += ["## Warnings", ""]
    warnings = [f"- {name}: {w}" for name, report in agents.items() for w in report.get("warnings", [])]
    lines += warnings or ["None."]
    lines += [""]
    return "\n".join(lines)


def cobwebs(agents: dict) -> list[str]:
    found = [
        (name, item)
        for name, report in agents.items()
        for item in report.get("items", [])
        if item["enabled"] and item["verdict"] in ("unused", "rare")
    ]
    found.sort(key=lambda x: (-x[1]["est_tokens"], x[0], x[1]["kind"], x[1]["name"].lower()))
    lines = ["## Cobwebs", ""]
    if not found:
        return lines + ["No unused or rarely used items.", ""]
    with_paths = any(item.get("path") for _, item in found)
    header = ["Agent", "Kind", "Name", "Scope", "Verdict", "Uses", "Tokens (estimated)"]
    rows = []
    for name, item in found:
        row = [name, item["kind"], item["name"], item["scope"], item["verdict"], item["uses"], item["est_tokens"]]
        if with_paths:
            row.append(item.get("path") or "")
        rows.append(row)
    return lines + table(header + (["Path"] if with_paths else []), rows) + [""]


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
        blind = sorted({i["kind"] for i in report.get("items", []) if i["verdict"] == "unknown"})
        if blind:
            lines += [f"No usage signal (reported as \"unknown\", not as unused): {', '.join(blind)}.", ""]
    return lines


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
        lines += entries or ["No changes."]
        lines += [""]
    return lines
