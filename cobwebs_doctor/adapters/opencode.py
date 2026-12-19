"""OpenCode adapter (the v2 SQLite layout).

Data root: ``OPENCODE_DATA_DIR``, else ``$XDG_DATA_HOME/opencode`` or
``~/.local/share/opencode``. Config: ``OPENCODE_CONFIG_DIR``, else
``$XDG_CONFIG_HOME/opencode`` or ``~/.config/opencode``.

Only the ``session_v2``, ``session_message`` and ``session_part`` tables are
queried, read-only, for names, ids, times and token counts (``json_extract``).
The one other value read is the source of a Code Mode ``execute`` call: it is
searched for server names on the spot and not kept. The same database files hold
credential tables, which are never touched.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ..model import Item, SessionStat, UsageEvent
from .base import (
    Adapter,
    add_project,
    as_dict,
    env_flag,
    file_size,
    markdown_item,
    normalize_mcp,
    open_sqlite_readonly,
    parse_time,
    read_json,
    register,
    rules_item,
    token_count,
)

#: a JSON value out of a ``data`` column, NULL when the column is not valid JSON
VALUE = "CASE WHEN json_valid(data) THEN json_extract(data, '{}') END"

#: rows from the window on; times are milliseconds, seconds or (rarely) text, which Python checks
SINCE_SQL = (
    "CASE WHEN typeof(time_created) = 'text' THEN 1 "
    "WHEN time_created > 100000000000 THEN time_created >= :ms ELSE time_created >= :s END"
)
SESSION_SQL = "SELECT id, parent_id, fork_session_id, time_created, directory FROM session_v2"
ORIGINALS_SQL = (
    "SELECT session_id, seq, time_created FROM session_message WHERE session_id IN "
    f"(SELECT fork_session_id FROM session_v2 WHERE fork_session_id IS NOT NULL) AND {SINCE_SQL}"
)
#: a JSON number only: json_extract would hand ``true`` back as 1
NUMBER = "CASE WHEN json_valid(data) THEN CASE WHEN json_type(data, '{0}') IN ('integer', 'real') " \
    "THEN json_extract(data, '{0}') END END"
MESSAGE_SQL = (
    "SELECT id, session_id, type, seq, time_created, "
    f"{NUMBER.format('$.tokens.input')}, {NUMBER.format('$.tokens.cache.read')}, "
    f"{NUMBER.format('$.tokens.cache.write')}, "
    f"CASE WHEN type = 'compaction' THEN {VALUE.format('$.status')} END "
    f"FROM session_message WHERE {SINCE_SQL} ORDER BY time_created, session_id, seq"
)
PART_SQL = (
    "SELECT message_id, session_id, call_id, time_created, "
    f"{VALUE.format('$.name')}, {VALUE.format('$.state.input.id')}, {VALUE.format('$.state.input.name')}, "
    f"{VALUE.format('$.state.input.agent')}, {VALUE.format('$.state.input.subagent_type')}, "
    f"CASE WHEN {VALUE.format('$.name')} = 'execute' THEN {VALUE.format('$.state.input.code')} END "
    f"FROM session_part WHERE type = 'tool' AND {SINCE_SQL}"
)
#: tools that ship with OpenCode; their names must not be read as "<server>_<tool>"
BUILTIN_TOOLS = frozenset(
    "read write edit patch apply_patch shell bash grep glob list webfetch web_fetch websearch web_search codesearch "
    "todowrite todoread task subagent skill question execute lsp plan_enter plan_exit invalid".split()
)
#: ``tools.name`` or ``tools["name"]`` in Code Mode source. Comments and strings are
#: matched too, so that a mention inside them is not counted.
CODE_TOKEN = re.compile(
    r"""\btools\s*\??\.\s*([A-Za-z_$][\w$-]*)
      | \btools\s*\[\s*(["'`])([\w.-]+)\2\s*\]
      | //[^\n]* | /\*.*?\*/
      | "(?:\\.|[^"\\\n])*" | '(?:\\.|[^'\\\n])*' | (`(?:\\.|[^`\\])*`)
    """,
    re.X | re.S,
)


def _interpolations(template: str):
    """The code inside each ``${...}`` of a template literal."""
    for opening in re.finditer(r"\$\{", template):
        depth, end = 1, opening.end()
        while end < len(template) and depth:
            depth += {"{": 1, "}": -1}.get(template[end], 0)
            end += 1
        yield template[opening.end() : end - 1]


def code_names(code: str) -> tuple[str, ...]:
    """The names that Code Mode source takes from ``tools``."""
    found: set[str] = set()
    for match in CODE_TOKEN.finditer(code):
        if match.group(4):
            for inner in _interpolations(match.group(4)):
                found.update(code_names(inner))
        elif match.group(1) or match.group(3):
            found.add(match.group(1) or match.group(3))
    return tuple(sorted(found))


def plugin_name(entry: str) -> str:
    """A config entry may be a path or a URL; keep only what names the plugin."""
    if re.match(r"(\.|/|~|file:|[A-Za-z]:|\\)|[\w+.-]+://", entry):
        last = re.split(r"[/\\]+", entry.rstrip("/\\"))[-1]
        return re.sub(r"\.(js|ts|mjs|git)$", "", last) or "local plugin"
    return entry


@dataclass
class _Call:
    tool: str
    target: str  # skill or agent name for those tools
    code_names: tuple[str, ...]  # what a Code Mode call takes from ``tools``
    when: datetime
    session_id: str
    directory: str


@dataclass
class _Scan:
    calls: list[_Call] = field(default_factory=list)
    stats: list[SessionStat] = field(default_factory=list)
    projects: dict[str, Path] = field(default_factory=dict)
    forks: int = 0


@register
class OpenCodeAdapter(Adapter):
    name = "opencode"
    env_var = "OPENCODE_DATA_DIR"
    # Slash commands are stored as their expanded text, so they leave no usage signal.
    usage_kinds = frozenset({"skill", "subagent", "mcp_server"})

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._scan_since: datetime | None = None
        self._scan_result = _Scan()
        self._configs: dict[Path, list[dict]] = {}

    def default_roots(self) -> list[Path]:
        base = self.env.get("XDG_DATA_HOME")
        return [(Path(base) if base else self.home / ".local" / "share") / "opencode"]

    @property
    def config_dir(self) -> Path:
        if self.env.get("OPENCODE_CONFIG_DIR"):
            return Path(self.env["OPENCODE_CONFIG_DIR"])
        base = self.env.get("XDG_CONFIG_HOME")
        return (Path(base) if base else self.home / ".config") / "opencode"

    def _databases(self) -> list[Path]:
        found: list[Path] = []
        for root in self.roots:
            found += sorted(root.glob("opencode.db")) + sorted(root.glob("opencode-*.db"))
        return found

    # --- transcripts ---------------------------------------------------------

    def _scan(self, since: datetime) -> _Scan:
        if self._scan_since == since:
            return self._scan_result
        scan = _Scan()
        databases = self._databases()
        if not databases and any((root / "storage").is_dir() for root in self.roots):
            self.warn("only the old JSON storage layout was found; it is not read")
        seen_sessions: set[str] = set()
        seen_calls: set[str] = set()
        for path in databases:
            try:
                connection = open_sqlite_readonly(path)
                try:
                    self._scan_database(connection, since, scan, seen_sessions, seen_calls)
                finally:
                    connection.close()
            except sqlite3.Error as error:
                self.warn(f"cannot read {path.name}: {error}")
        self._scan_since, self._scan_result = since, scan
        return scan

    def _scan_database(self, connection, since, scan: _Scan, seen_sessions: set, seen_calls: set) -> None:
        sessions = {row[0]: row for row in connection.execute(SESSION_SQL) if row[0] not in seen_sessions}
        seen_sessions.update(sessions)
        window = {"s": since.timestamp(), "ms": since.timestamp() * 1000}

        # A fork starts with copies of its parent's messages (same sequence number and time).
        originals: dict[str, set] = {}
        for session_id, seq, created in connection.execute(ORIGINALS_SQL, window):
            originals.setdefault(session_id, set()).add((seq, created))

        copied: set[str] = set()
        active: dict[str, dict] = {}
        for row in connection.execute(MESSAGE_SQL, window):
            message_id, session_id, kind, seq, created, tokens_in, cache_read, cache_write, status = row
            session = sessions.get(session_id)
            if session is None:
                continue
            fork = session[2]
            if fork and (seq, created) in originals.get(fork, ()):
                copied.add(message_id)
                continue
            when = parse_time(created)
            if when is None or when < since or kind not in ("user", "assistant", "compaction"):
                continue
            state = active.setdefault(session_id, {"start": when, "startup": None, "compactions": 0})
            if kind == "compaction" and status != "failed":
                state["compactions"] += 1
            elif kind == "assistant" and state["startup"] is None:
                total = sum(token_count(v) for v in (tokens_in, cache_read, cache_write))
                state["startup"] = total or None

        for session_id, state in active.items():
            _id, parent, fork, created, directory = sessions[session_id]
            add_project(scan.projects, directory)
            began = parse_time(created)
            fresh = not fork and began is not None and began >= since
            scan.forks += 1 if fork else 0
            scan.stats.append(
                SessionStat(
                    session_id=session_id,
                    start=state["start"],
                    startup_tokens_measured=state["startup"] if fresh else None,
                    compactions=state["compactions"],
                    is_subagent=parent is not None,
                )
            )

        for row in connection.execute(PART_SQL, window):
            message_id, session_id, call_id, created, tool, skill_id, skill_name, agent, agent_type, code = row
            when = parse_time(created)
            if message_id in copied or session_id not in sessions or when is None or when < since:
                continue
            if not isinstance(tool, str):
                continue
            if call_id:
                if call_id in seen_calls:
                    continue
                seen_calls.add(call_id)
            target = ""
            if tool == "skill":
                target = skill_id or skill_name or ""
            elif tool in ("subagent", "task"):
                target = agent or agent_type or ""
            directory = str(sessions[session_id][4] or "")
            scan.calls.append(_Call(tool, str(target), code_names(str(code or "")), when, session_id, directory))

    def sessions(self, since: datetime) -> list[SessionStat]:
        return self._scan(since).stats

    def usage(self, since: datetime) -> list[UsageEvent]:
        scan = self._scan(since)
        configured = {i.name for i in self._inventory_mcp(scan.projects)}
        servers = sorted({normalize_mcp(name) for name in configured}, key=len, reverse=True)
        # Code Mode can spell a server either way: tools["my.server"] or tools.my_server
        spellings = {s: s for s in servers} | {name: normalize_mcp(name) for name in configured}
        events: list[UsageEvent] = []
        code_mode = prefix_matched = False
        for call in scan.calls:
            found: list[tuple[str, str]] = []
            if call.tool == "skill" and call.target:
                found.append(("skill", call.target))
            elif call.tool in ("subagent", "task") and call.target:
                found.append(("subagent", call.target))
            elif call.tool == "execute":
                code_mode = True
                named = {spellings[n] for n in call.code_names if n in spellings}
                found += [("mcp_server", server) for server in sorted(named)]
            elif call.tool not in BUILTIN_TOOLS:
                # An MCP tool is called "<server>_<tool>".
                server = next((s for s in servers if call.tool.startswith(s + "_")), None)
                if server:
                    prefix_matched = True
                    found.append(("mcp_server", server))
            events += [UsageEvent(kind, name, call.when, call.session_id, call.directory) for kind, name in found]
        if prefix_matched:
            self.warn("MCP calls are matched by tool name prefix; a plugin tool with the same prefix counts too")
        if code_mode and servers:
            self.warn("MCP calls made through Code Mode are read from the code and may be incomplete")
        if scan.forks:
            self.warn("forked sessions: copied history is skipped by matching sequence number and time")
        return events

    # --- inventory -----------------------------------------------------------

    def _config_files(self, folder: Path) -> list[dict]:
        if folder in self._configs:
            return self._configs[folder]
        found = self._configs[folder] = []
        for name in ("opencode.json", "opencode.jsonc"):
            data = read_json(folder / name, self, comments=True)
            if isinstance(data, dict):
                found.append(data)
        return found

    def _mcp_from(self, config: dict, scope: str) -> list[Item]:
        block = as_dict(config.get("mcp"))
        servers = block["servers"] if isinstance(block.get("servers"), dict) else block
        found = []
        for name, entry in servers.items():
            if not isinstance(entry, dict):
                continue
            enabled = not entry.get("disabled") and entry.get("enabled", True) is not False
            found.append(
                Item(
                    kind="mcp_server",
                    name=str(name),
                    scope=scope,
                    enabled=enabled,
                    always_loaded=enabled,
                    aliases=(normalize_mcp(str(name)),),
                )
            )
        return found

    def _inventory_mcp(self, projects: dict[str, Path]) -> list[Item]:
        found: list[Item] = []
        for config in self._config_files(self.config_dir):
            found += self._mcp_from(config, "user")
        for project in projects.values():
            for config in self._config_files(project) + self._config_files(project / ".opencode"):
                found += self._mcp_from(config, "project")
        return found

    def _skills(self, folder: Path, scope: str) -> list[Item]:
        if not folder.is_dir():
            return []
        return [
            markdown_item("skill", path.parent.name, path, scope, self)
            for path in sorted(folder.rglob("SKILL.md"))
            if not any(part.startswith(".") for part in path.relative_to(folder).parts)
        ]

    def _markdown_tree(self, folder: Path, kind: str, scope: str) -> list[Item]:
        if not folder.is_dir():
            return []
        return [
            markdown_item(
                kind, path.relative_to(folder).with_suffix("").as_posix(), path, scope, self,
                listed=kind != "command",
            )
            for path in sorted(folder.rglob("*.md"))
        ]

    def _config_folder(self, folder: Path, scope: str) -> list[Item]:
        items: list[Item] = []
        for name in ("skill", "skills"):
            items += self._skills(folder / name, scope)
        for name in ("agent", "agents", "mode", "modes"):
            items += self._markdown_tree(folder / name, "subagent", scope)
        for name in ("command", "commands"):
            items += self._markdown_tree(folder / name, "command", scope)
        for name in ("plugin", "plugins"):
            for path in sorted((folder / name).glob("*")) if (folder / name).is_dir() else []:
                if path.suffix in (".js", ".ts"):
                    items.append(
                        Item(kind="plugin", name=path.stem, scope=scope, path=str(path), size_bytes=file_size(path))
                    )
        return items

    def _declared(self, config: dict, scope: str) -> list[Item]:
        """Agents, commands and plugins written directly into the config file."""
        items: list[Item] = []
        for keys, kind in ((("agent", "agents"), "subagent"), (("command", "commands"), "command")):
            for key in keys:
                items += [Item(kind=kind, name=str(n), scope=scope) for n in as_dict(config.get(key))]
        for key in ("plugin", "plugins"):
            entries = config.get(key)
            if isinstance(entries, list):
                items += [Item(kind="plugin", name=plugin_name(e), scope=scope) for e in entries if isinstance(e, str)]
        return items

    def inventory(self) -> list[Item]:
        scan = self._scan_result
        claude_off = env_flag(self.env, "OPENCODE_DISABLE_CLAUDE_CODE")
        skills_off = claude_off or env_flag(self.env, "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS")
        rules_off = claude_off or env_flag(self.env, "OPENCODE_DISABLE_CLAUDE_CODE_PROMPT")
        seen_rules: set[str] = set()

        items = self._config_folder(self.config_dir, "user")
        for config in self._config_files(self.config_dir):
            items += self._declared(config, "user")
        items += self._skills(self.home / ".agents" / "skills", "user")
        if not skills_off:  # OpenCode also loads Claude Code skills from the home directory
            items += self._skills(self.home / ".claude" / "skills", "user")

        global_rules = self.config_dir / "AGENTS.md"
        if not global_rules.is_file() and not rules_off:
            global_rules = self.home / ".claude" / "CLAUDE.md"
        items += rules_item(global_rules.name, global_rules, "user", self, seen_rules)

        for project in scan.projects.values():
            own = self._config_folder(project / ".opencode", "project")
            for config in self._config_files(project) + self._config_files(project / ".opencode"):
                own += self._declared(config, "project")
            own += self._skills(project / ".agents" / "skills", "project")
            if not skills_off:
                own += self._skills(project / ".claude" / "skills", "project")
            rules = project / "AGENTS.md"
            if not rules.is_file() and not rules_off:
                rules = project / "CLAUDE.md"
            own += rules_item(rules.name, rules, "project", self, seen_rules)
            for item in own:
                item.project = str(project)
            items += own

        servers = self._inventory_mcp(scan.projects)
        items += servers
        self._note_uncertainty(items, scan)
        return items

    def _note_uncertainty(self, items: list[Item], scan: _Scan) -> None:
        kinds = {i.kind for i in items}
        tools = {c.tool for c in scan.calls}
        unseen = [
            label
            for label, kind, names in (
                ("skill", "skill", {"skill"}),
                ("subagent", "subagent", {"subagent", "task"}),
            )
            if kind in kinds and not tools & names
        ]
        if unseen and scan.stats:
            self.warn(
                f"no {' or '.join(unseen)} call found in these sessions; detection relies on the tool names "
                "of OpenCode 2.x and is not confirmed by this data"
            )
        if "command" in kinds:
            self.warn("slash commands leave no marker in the session tables: commands are \"unknown\"")
        if "mcp_server" in kinds:
            self.warn("MCP tool definitions are not sized: their token cost is not in the estimate")
