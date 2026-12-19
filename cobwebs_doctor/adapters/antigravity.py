"""Antigravity adapter (CLI, desktop app and ACP servers).

Data roots: ``ANTIGRAVITY_DATA_DIR``, else ``~/.gemini/antigravity*``,
``~/.config/antigravity`` and the ACP homes that T3 Code creates. Transcripts
are ``brain/<conversation>/.system_generated/logs/transcript.jsonl``.

The logs have no dedicated skill tool: a skill is counted when a ``SKILL.md``
under a ``skills`` folder is read. Only ``transcript.jsonl`` is read;
``transcript_full.jsonl`` repeats the same records with their content. The
protobuf conversation databases are not parsed.

Shared settings next to a data root (``config/``, ``skills/``, ``GEMINI.md``)
are read only when that folder is inside ``~/.gemini`` or T3 Code's Antigravity
homes, so that a custom ``--root`` does not pull in its parent folder.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

from ..model import Item, SessionStat, UsageEvent
from .base import (
    Adapter,
    add_project,
    as_dict,
    est_tokens,
    file_size,
    is_within,
    iter_jsonl,
    markdown_item,
    mtime_since,
    normalize_mcp,
    parse_time,
    read_json,
    register,
    rules_item,
    token_count,
)

LOG = ".system_generated/logs/transcript.jsonl"
SKILL_PATH = re.compile(r"([^/\\]+)[/\\]+SKILL\.md$", re.I)
READ_TOOLS = {"read_file", "view_file"}


def _text(value) -> str:
    """Tool arguments are often stored as JSON-encoded strings."""
    if not isinstance(value, str):
        return ""
    if len(value) > 1 and value[0] == '"' and value[-1] == '"':
        try:
            decoded = json.loads(value)
        except ValueError:
            return value[1:-1]
        return decoded if isinstance(decoded, str) else value
    return value


@dataclass
class _Scan:
    events: list[UsageEvent] = field(default_factory=list)
    stats: list[SessionStat] = field(default_factory=list)


@register
class AntigravityAdapter(Adapter):
    name = "antigravity"
    env_var = "ANTIGRAVITY_DATA_DIR"
    usage_kinds = frozenset({"skill", "subagent", "mcp_server"})

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._scan_since: datetime | None = None
        self._scan_result = _Scan()

    def default_roots(self) -> list[Path]:
        gemini = self.home / ".gemini"
        found = [p for p in sorted(gemini.glob("antigravity*")) if p.is_dir()]
        found.append(self.home / ".config" / "antigravity")
        found += sorted(self.home.glob(".t3/userdata/providers/antigravity/*/antigravity-acp"))
        return found

    def detect(self) -> bool:
        return any((root / "brain").is_dir() or (root / "conversations").is_dir() for root in self.roots)

    def _homes(self) -> list[tuple[Path, Path | None]]:
        """Each data root with the folder of shared settings next to it, if that may be read."""
        allowed = (self.home / ".gemini", self.home / ".t3" / "userdata" / "providers" / "antigravity")

        def shared(root: Path) -> Path | None:
            if not root.name.lower().startswith("antigravity"):
                return None
            return root.parent if any(is_within(root.parent, folder) for folder in allowed) else None

        return [(root, shared(root)) for root in self.roots]

    def _servers(self) -> dict[str, list[tuple[str, int]]]:
        """Server name to (tool name, schema size), from the tool folders an agent run leaves behind."""
        servers: dict[str, list[tuple[str, int]]] = {}
        for root in self.roots:
            folder = root / "mcp"
            if folder.is_dir():
                for server in sorted(p for p in folder.iterdir() if p.is_dir()):
                    tools = servers.setdefault(server.name, [])
                    known = {t for t, _ in tools}
                    tools += [(f.stem, file_size(f)) for f in sorted(server.glob("*.json")) if f.stem not in known]
        return servers

    def _configured_servers(self) -> dict[str, bool]:
        """Server name to enabled flag, from the mcp_config.json files (names only)."""
        found: dict[str, bool] = {}
        for root, home in self._homes():
            shared = [home / "config" / "mcp_config.json"] if home else []
            for path in (root / "mcp_config.json", *shared):
                for name, entry in as_dict(as_dict(read_json(path, self)).get("mcpServers")).items():
                    found[str(name)] = not as_dict(entry).get("disabled")
        return found

    # --- transcripts ---------------------------------------------------------

    def usage(self, since: datetime) -> list[UsageEvent]:
        return self._scan(since).events

    def sessions(self, since: datetime) -> list[SessionStat]:
        return self._scan(since).stats

    def _scan(self, since: datetime) -> _Scan:
        if self._scan_since == since:
            return self._scan_result
        scan = _Scan()
        servers = sorted(set(self._servers()) | set(self._configured_servers()), key=len, reverse=True)
        seen: set[str] = set()
        unlogged = 0
        for root in self.roots:
            for database in sorted((root / "conversations").glob("*.db")):
                if mtime_since(database, since) and not (root / "brain" / database.stem / LOG).is_file():
                    unlogged += 1
            for path in sorted((root / "brain").glob("*/" + LOG)):
                conversation = path.relative_to(root / "brain").parts[0]
                if conversation in seen or not mtime_since(path, since):
                    continue
                seen.add(conversation)
                self._scan_log(path, conversation, since, servers, scan)
        if unlogged:
            self.warn(f"{unlogged} conversations have no JSONL log and are not counted")
        if any(s.is_subagent for s in scan.stats):
            self.warn("subagent conversations are recognised by their first record not being user input")
        if any(s.compactions for s in scan.stats):
            self.warn("CHECKPOINT records are counted as compactions")
        self._scan_since, self._scan_result = since, scan
        return scan

    def _scan_log(self, path: Path, conversation: str, since: datetime, servers: list[str], scan: _Scan) -> None:
        opening = None
        started_before = False
        start = None
        startup = None
        first_turn_seen = False
        compactions = 0
        skills_read: set[str] = set()
        for record in iter_jsonl(path, self):
            kind = record.get("type")
            opening = opening or kind
            when = parse_time(record.get("created_at"))
            if when is None:
                continue
            if when < since:
                started_before = True
                continue
            start = when if start is None else min(start, when)
            if kind == "CHECKPOINT":
                compactions += 1
            if kind != "PLANNER_RESPONSE":
                continue
            if not first_turn_seen:
                total = sum(token_count(record.get(k)) for k in ("input_tokens", "cache_read_tokens"))
                if total:
                    first_turn_seen = True
                    startup = None if started_before else total
            calls = record.get("tool_calls")
            for call in calls if isinstance(calls, list) else []:
                if not isinstance(call, dict) or not isinstance(call.get("name"), str):
                    continue
                for event_kind, name in self._classify(call["name"], as_dict(call.get("args")), servers):
                    if event_kind == "skill":
                        if name in skills_read:  # a long skill is read in several pieces
                            continue
                        skills_read.add(name)
                    scan.events.append(UsageEvent(event_kind, name, when, conversation))
        if start is None:
            return
        scan.stats.append(
            SessionStat(
                session_id=conversation,
                start=start,
                startup_tokens_measured=startup,
                compactions=compactions,
                is_subagent=opening != "USER_INPUT",
            )
        )

    @staticmethod
    def _classify(tool: str, args: dict, servers: list[str]) -> list[tuple[str, str]]:
        if tool == "call_mcp_tool":
            server = _text(args.get("ServerName"))
            return [("mcp_server", server)] if server else []
        if tool.startswith("mcp_"):
            rest = tool[4:]
            # The tool name may spell "my-server" as "my_server"; report the configured name.
            spellings = [(f, s) for s in servers for f in (s, normalize_mcp(s), re.sub(r"[^A-Za-z0-9]", "_", s))]
            spellings.sort(key=lambda pair: len(pair[0]), reverse=True)
            server = next((s for f, s in spellings if rest.startswith(f + "_")), rest.split("_", 1)[0])
            return [("mcp_server", server)] if server else []
        if tool == "invoke_subagent":
            agent = _text(args.get("TypeName"))
            return [("subagent", agent)] if agent else []
        if tool in READ_TOOLS:
            path = _text(args.get("Path") or args.get("AbsolutePath"))
            match = SKILL_PATH.search(path)
            above = re.split(r"[/\\]+", path[: match.start()].lower()) if match else []
            return [("skill", match.group(1))] if "skills" in above else []
        return []

    # --- inventory -----------------------------------------------------------

    def _skills(self, folder: Path, scope: str, source: str = "") -> list[Item]:
        if not folder.is_dir():
            return []
        return [
            markdown_item("skill", path.parent.name, path, scope, self, source=source)
            for path in sorted(folder.glob("*/SKILL.md"))
            if not path.parent.name.startswith(".")
        ]

    def _label(self, folder: Path) -> str:
        """Which home a file belongs to, without spelling out the path."""
        try:
            first = folder.relative_to(self.home).parts[0]
        except (ValueError, IndexError):
            return "other home"
        return f"~/{first}"

    def _projects(self) -> dict[str, Path]:
        projects: dict[str, Path] = {}
        for _root, home in self._homes():
            for record in sorted((home / "config" / "projects").glob("*.json")) if home else []:
                resources = as_dict(as_dict(read_json(record, self)).get("projectResources")).get("resources")
                for resource in resources if isinstance(resources, list) else []:
                    uri = as_dict(resource).get("folderUri")
                    if isinstance(uri, str) and uri.startswith("file:///"):
                        add_project(projects, url2pathname(urlparse(uri).path))
        return projects

    def inventory(self) -> list[Item]:
        items: list[Item] = []
        plugins: list[Item] = []
        seen_rules: set[str] = set()
        # The user's own items come first, so they win over a built-in of the same name.
        items += self._skills(self.home / ".agents" / "skills", "user")
        for root, home in self._homes():
            items += self._skills(root / "skills", "user")
            if not home:
                continue
            for folder in (home / "skills", home / "config" / "skills"):
                items += self._skills(folder, "user")
            installed = home / "config" / "plugins"
            for plugin in sorted(p for p in installed.iterdir() if p.is_dir()) if installed.is_dir() else []:
                plugins.append(Item(kind="plugin", name=plugin.name, scope="user", source=plugin.name,
                                    path=str(plugin)))
                items += self._skills(plugin / "skills", "plugin", plugin.name)
            items += rules_item(f"GEMINI.md ({self._label(home)})", home / "GEMINI.md", "user", self, seen_rules)
        for root in self.roots:
            items += self._skills(root / "builtin" / "skills", "builtin")
            shipped = root / "builtin" / "plugins"
            for plugin in sorted(shipped.glob("*/skills")) if shipped.is_dir() else []:
                items += self._skills(plugin, "builtin")
        for project in self._projects().values():
            own: list[Item] = []
            for folder in (project / ".agents" / "skills", project / ".agent" / "skills"):
                own += self._skills(folder, "project")
            for name in ("GEMINI.md", "AGENTS.md"):
                own += rules_item(name, project / name, "project", self, seen_rules)
            for item in own:
                item.project = str(project)
            items += own

        servers = self._servers()
        configured = self._configured_servers()
        for name in sorted(set(servers) | set(configured)):
            tools = servers.get(name, [])
            enabled = configured.get(name, True)
            listed = enabled and bool(tools)
            items.append(
                Item(
                    kind="mcp_server",
                    name=name,
                    scope="user" if name in configured else "session",
                    enabled=enabled,
                    always_loaded=listed,
                    size_bytes=sum(size for _, size in tools),
                    est_tokens=est_tokens(sum(len(name) + len(tool) + 2 for tool, _ in tools)) if listed else 0,
                    aliases=(normalize_mcp(name),),
                )
            )
        if any(i.kind == "skill" for i in items):
            self.warn("skill use is inferred from reads of SKILL.md; a skill injected without a read is not seen")
        if sum(i.kind == "rules_file" and i.scope == "user" for i in items) > 1:
            self.warn("several homes have a GEMINI.md: a session loads only its own, the shared total adds them up")
        if servers:
            self.warn("MCP token estimates cover tool names only, not tool definitions")
        return items + plugins
