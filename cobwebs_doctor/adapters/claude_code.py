"""Claude Code adapter.

Data root: ``CLAUDE_CONFIG_DIR`` or ``~/.claude``. Transcripts are
``projects/<project>/<session>.jsonl`` plus
``projects/<project>/<session>/subagents/**.jsonl``.

From transcripts only names, ids, timestamps and token counts are kept. Message
text is looked at in one case: to tell whether a user record is a slash command.
Attachment records that describe the session setup (skill, agent and MCP
listings) are measured for size.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ..model import Item, SessionStat, UsageEvent
from .base import (
    ENCODED,
    MCP_APP_PREFIX,
    Adapter,
    add_project,
    as_dict,
    est_tokens,
    file_size,
    frontmatter,
    is_within,
    iter_jsonl,
    mtime_since,
    normalize_mcp,
    parse_time,
    path_key,
    read_json,
    read_text,
    register,
    token_count,
)

HEADLESS_ENTRYPOINTS = {"sdk-cli", "sdk-py", "sdk-ts"}
COMMAND_NAME = re.compile(r"<command-name>\s*/?([\w:.-]+)\s*</command-name>")
IMPORT = re.compile(r"(?<![\w@`])@([~\w./\\:-]+\.(?:md|mdc|txt))\b")
CODE = re.compile(r"```.*?```|~~~.*?~~~|`[^`\n]*`", re.S)
SCRIPT = re.compile(r"[^\s\"'/\\]+\.(?:py|sh|js|mjs|cjs|ts|ps1|cmd|bat|rb|vbs)\b", re.I)
MEMORY_LOADED_LINES = 200  # Claude Code loads only the head of MEMORY.md
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


@dataclass
class _Scan:
    """Everything one pass over the transcripts collects."""

    events: list[UsageEvent] = field(default_factory=list)
    stats: list[SessionStat] = field(default_factory=list)
    cwds: set[str] = field(default_factory=set)
    skill_lines: dict[str, tuple[datetime, int]] = field(default_factory=dict)
    agent_lines: dict[str, tuple[datetime, int]] = field(default_factory=dict)
    mcp_instructions: dict[str, tuple[datetime, int]] = field(default_factory=dict)
    mcp_tools: dict[str, dict[str, int]] = field(default_factory=dict)
    builtin_agents: set[str] = field(default_factory=set)
    latest_listing: tuple[datetime, tuple[str, ...]] | None = None
    seen_tool_ids: set[str] = field(default_factory=set)
    seen_messages: set[str] = field(default_factory=set)
    seen_records: set[str] = field(default_factory=set)


def _newer(table: dict, key: str, when: datetime, chars: int) -> None:
    if key not in table or table[key][0] <= when:
        table[key] = (when, chars)


def _listing_chars(content: str, names: list[str]) -> dict[str, int]:
    """Length of each entry in a ``- name: description`` listing."""
    wanted = set(names)
    sizes: dict[str, int] = {}
    current = None
    for line in content.split("\n"):
        if line.startswith("- "):
            label = line[2:].split(": ", 1)[0].strip()
            if label in wanted:
                current = label
                sizes[current] = len(line) + 1
                continue
        if current:
            sizes[current] += len(line) + 1
    return sizes


def _startup_tokens(usage: dict) -> int:
    keys = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    return sum(token_count(usage.get(key)) for key in keys)


@register
class ClaudeCodeAdapter(Adapter):
    name = "claude_code"
    env_var = "CLAUDE_CONFIG_DIR"
    usage_kinds = frozenset({"skill", "command", "subagent", "mcp_server", "plugin"})

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._scan_since: datetime | None = None
        self._scan_result = _Scan()

    def default_roots(self) -> list[Path]:
        return [self.home / ".claude"]

    # --- transcripts ---------------------------------------------------------

    def usage(self, since: datetime) -> list[UsageEvent]:
        return self._scan(since).events

    def sessions(self, since: datetime) -> list[SessionStat]:
        return self._scan(since).stats

    def _scan(self, since: datetime) -> _Scan:
        if self._scan_since == since:
            return self._scan_result
        scan = _Scan()
        for root in self.roots:
            base = root / "projects"
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*.jsonl")):
                if not mtime_since(path, since):
                    continue
                parts = path.relative_to(base).parts
                is_main = len(parts) == 2
                is_sub = "subagents" in parts and "tool-results" not in parts and path.name.startswith("agent-")
                if is_main or is_sub:  # other .jsonl files (tool results and the like) are not transcripts
                    self._scan_file(path, is_main, is_sub, since, scan)
        self._scan_since, self._scan_result = since, scan
        return scan

    def _scan_file(self, path: Path, is_main: bool, is_sub: bool, since: datetime, scan: _Scan) -> None:
        session_id = path.stem
        entrypoint = ""
        started_before = False
        first_turn_seen = False
        start = None
        startup = None
        compactions = 0
        for record in iter_jsonl(path, self):
            if not entrypoint and isinstance(record.get("entrypoint"), str):
                entrypoint = record["entrypoint"]
            when = parse_time(record.get("timestamp"))
            if when is None:
                continue
            if when < since:
                started_before = True
                continue
            kind = record.get("type")
            if kind in ("user", "assistant"):
                start = when if start is None else min(start, when)
                if isinstance(record.get("cwd"), str):
                    scan.cwds.add(record["cwd"])
            if kind == "system" and record.get("subtype") == "compact_boundary":
                if self._first_time(record, scan):
                    compactions += 1
            elif kind == "user" and not is_sub:
                self._command(record, when, session_id, scan)
            elif kind == "assistant":
                message = record.get("message")
                if not isinstance(message, dict):
                    continue
                message_id = message.get("id")
                usage = message.get("usage")
                main_turn = not is_sub and not record.get("isSidechain") and message.get("model") != "<synthetic>"
                if main_turn and not first_turn_seen and isinstance(usage, dict) and _startup_tokens(usage) > 0:
                    first_turn_seen = True
                    # A session that began before the window, or a copied history, has no usable first turn.
                    if not started_before and message_id not in scan.seen_messages:
                        startup = _startup_tokens(usage)
                if isinstance(message_id, str):
                    scan.seen_messages.add(message_id)
                self._tool_calls(message, when, session_id, str(record.get("cwd") or ""), scan)
            elif kind == "attachment" and not record.get("isSidechain"):
                interactive_main = is_main and entrypoint not in HEADLESS_ENTRYPOINTS
                self._listing(record.get("attachment"), when, interactive_main, scan)
        if start is None:
            return
        scan.stats.append(
            SessionStat(
                session_id=session_id,
                start=start,
                startup_tokens_measured=startup if is_main else None,
                compactions=compactions,
                is_subagent=is_sub,
                is_headless=entrypoint in HEADLESS_ENTRYPOINTS,
            )
        )

    @staticmethod
    def _first_time(record: dict, scan: _Scan) -> bool:
        """False for a record already seen in another file (resumed or forked history)."""
        uuid = record.get("uuid")
        if not isinstance(uuid, str):
            return True
        if uuid in scan.seen_records:
            return False
        scan.seen_records.add(uuid)
        return True

    def _command(self, record: dict, when: datetime, session_id: str, scan: _Scan) -> None:
        if record.get("isMeta") or record.get("isCompactSummary") or record.get("isSidechain"):
            return
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            blocks = [b for b in content if isinstance(b, dict)]
            if any(b.get("type") == "tool_result" for b in blocks):
                return
            content = " ".join(str(b.get("text", "")) for b in blocks if b.get("type") == "text")
        # Only a record that *is* a command counts, not one that merely quotes the tag.
        if not isinstance(content, str) or not content.lstrip().startswith("<command-"):
            return
        names = COMMAND_NAME.findall(content)
        if names and self._first_time(record, scan):
            folder = str(record.get("cwd") or "")
            scan.events.extend(UsageEvent("command", n, when, session_id, folder) for n in names)

    def _tool_calls(self, message: dict, when: datetime, session_id: str, folder: str, scan: _Scan) -> None:
        content = message.get("content")
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            call_id = block.get("id")
            if isinstance(call_id, str):
                if call_id in scan.seen_tool_ids:
                    continue
                scan.seen_tool_ids.add(call_id)
            tool = block.get("name")
            args = block.get("input") if isinstance(block.get("input"), dict) else {}
            if not isinstance(tool, str):
                continue
            event = None
            if tool == "Skill" and isinstance(args.get("skill"), str):
                event = ("skill", args["skill"].lstrip("/"))
            elif tool in ("Agent", "Task"):
                event = ("subagent", str(args.get("subagent_type") or "general-purpose"))
            elif tool.startswith("mcp__"):
                server = tool.split("__")[1]
                if server and not server.startswith(MCP_APP_PREFIX):
                    event = ("mcp_server", server)
            if event:
                scan.events.append(UsageEvent(event[0], event[1], when, session_id, folder))

    def _listing(self, data, when: datetime, interactive_main: bool, scan: _Scan) -> None:
        if not isinstance(data, dict):
            return

        def strings(key: str) -> list[str]:
            value = data.get(key)
            return [str(v) for v in value] if isinstance(value, list) else []

        kind = data.get("type")
        if kind == "skill_listing":
            names = strings("names")
            for name, chars in _listing_chars(str(data.get("content") or ""), names).items():
                _newer(scan.skill_lines, name, when, chars)
            if names and interactive_main and data.get("isInitial"):
                if scan.latest_listing is None or scan.latest_listing[0] <= when:
                    scan.latest_listing = (when, tuple(names))
        elif kind == "agent_listing_delta":
            for name, line in zip(strings("addedTypes"), strings("addedLines")):
                _newer(scan.agent_lines, name, when, len(line))
            scan.builtin_agents.update(strings("builtInTypes"))
        elif kind == "mcp_instructions_delta":
            for name, block in zip(strings("addedNames"), strings("addedBlocks")):
                if not name.startswith(MCP_APP_PREFIX):
                    _newer(scan.mcp_instructions, normalize_mcp(name), when, len(block))
        elif kind == "deferred_tools_delta":
            names = strings("addedNames")
            lines = strings("addedLines")
            if len(lines) != len(names):
                lines = names
            for tool, line in zip(names, lines):
                parts = tool.split("__")
                if len(parts) >= 3 and parts[0] == "mcp" and not parts[1].startswith(MCP_APP_PREFIX):
                    scan.mcp_tools.setdefault(parts[1], {})[tool] = len(line) + 1

    # --- inventory -----------------------------------------------------------

    def inventory(self) -> list[Item]:
        items: list[Item] = []
        mcp: list[Item] = []
        projects: dict[str, Path] = {}
        plugin_names: set[str] = set()
        for root in self.roots:
            settings = as_dict(read_json(root / "settings.json", self))
            state = self._state_file(root)
            off = {k for k, v in as_dict(settings.get("skillOverrides")).items() if v == "off"}

            items += self._skills(root / "skills", "user", "", off)
            items += self._skills(root / "skills" / "synced", "user", "anthropic-skills:", off, synced=True)
            items += self._agents(root / "agents", "user", "")
            items += self._commands(root / "commands", "user", "", off)
            items += self._hooks(settings.get("hooks"), "user", "")

            for name in as_dict(state.get("mcpServers")):
                mcp.append(self._mcp_item(name, "user"))
            for path, data in as_dict(state.get("projects")).items():
                add_project(projects, path)
                for name in as_dict(as_dict(data).get("mcpServers")):
                    mcp.append(self._mcp_item(name, "project"))

            found, plugin_mcp, installed = self._plugins(root, settings, off)
            items += found
            mcp += plugin_mcp
            plugin_names |= installed

        for cwd in sorted(self._scan_result.cwds):
            add_project(projects, cwd)

        rules: list[Item] = []
        seen_files: set[str] = set()
        for root in self.roots:
            user_files = [root / "CLAUDE.md", *self._markdown(root / "rules")]
            rules += self._rules(user_files, "user", root, seen_files)

        root_dirs = {path_key(r) for r in self.roots}
        for project in projects.values():
            own: list[Item] = []  # skills, agents, commands and hooks of this project
            files = [project / "CLAUDE.md", project / "CLAUDE.local.md"]
            config = project / ".claude"
            if config.is_dir() and path_key(config) not in root_dirs:
                settings = {}
                for filename in ("settings.json", "settings.local.json"):
                    data = as_dict(read_json(config / filename, self))
                    settings.update(as_dict(data.get("skillOverrides")))
                    own += self._hooks(data.get("hooks"), "project", "")
                off = {k for k, v in settings.items() if v == "off"}
                own += self._skills(config / "skills", "project", "", off)
                own += self._agents(config / "agents", "project", "")
                own += self._commands(config / "commands", "project", "", off)
                files += [config / "CLAUDE.md", *self._markdown(config / "rules")]
            for name in as_dict(as_dict(read_json(project / ".mcp.json", self)).get("mcpServers")):
                mcp.append(self._mcp_item(name, "project"))
            found_rules = self._rules(files, "project", project, seen_files)
            for item in own + found_rules:
                item.project = str(project)
            items += own
            rules += found_rules

        items += self._builtins(items, plugin_names)
        items += self._merge_mcp(mcp)
        items += rules
        items += self._memory(projects)
        return items

    def _state_file(self, root: Path) -> dict:
        """``.claude.json`` sits inside a custom root, or next to the default one."""
        path = root / ".claude.json"
        if not path.is_file() and path_key(root) == path_key(self.home / ".claude"):
            path = self.home / ".claude.json"
        return as_dict(read_json(path, self))

    def _markdown(self, folder: Path) -> list[Path]:
        return sorted(folder.rglob("*.md")) if folder.is_dir() else []

    def _listed_chars(self, table: dict, names: tuple[str, ...], fallback: str) -> int:
        for name in names:
            if name in table:
                return table[name][1]
        return len(fallback)

    def _skills(
        self, folder: Path, scope: str, prefix: str, off: set[str], source: str = "", synced: bool = False
    ) -> list[Item]:
        if not folder.is_dir():
            return []
        pattern = "*/*/SKILL.md" if synced else "*/SKILL.md"
        found = []
        for path in sorted(folder.glob(pattern)):
            if any(part.startswith(".") for part in path.relative_to(folder).parts):
                continue
            found.append(self._skill(path, prefix + path.parent.name, scope, source, off))
        return found

    def _skill(self, path: Path, name: str, scope: str, source: str, off: set[str]) -> Item:
        meta = frontmatter(path, self)
        short = name.split(":", 1)[-1]
        enabled = name not in off and not (name.startswith("anthropic-skills:") and short in off)
        manual = meta.get("disable-model-invocation", "").lower() == "true"
        listed = enabled and not manual
        aliases = []
        if meta.get("name") and meta["name"] != short:
            aliases.append(name[: -len(short)] + meta["name"])
        chars = self._listed_chars(
            self._scan_result.skill_lines, (name, *aliases), f"- {name}: {meta.get('description', '')}"
        )
        return Item(
            kind="skill",
            name=name,
            scope=scope,
            source=source,
            path=str(path),
            enabled=enabled,
            always_loaded=listed,
            size_bytes=file_size(path),
            est_tokens=est_tokens(chars) if listed else 0,
            aliases=tuple(aliases),
        )

    def _agents(self, folder: Path, scope: str, prefix: str, source: str = "") -> list[Item]:
        found = []
        for path in self._markdown(folder):
            meta = frontmatter(path, self)
            name = prefix + (meta.get("name") or path.stem)
            chars = self._listed_chars(
                self._scan_result.agent_lines, (name,), f"- {name}: {meta.get('description', '')}"
            )
            found.append(
                Item(
                    kind="subagent",
                    name=name,
                    scope=scope,
                    source=source,
                    path=str(path),
                    always_loaded=True,
                    size_bytes=file_size(path),
                    est_tokens=est_tokens(chars),
                )
            )
        return found

    def _commands(self, folder: Path, scope: str, prefix: str, off: set[str], source: str = "") -> list[Item]:
        found = []
        for path in self._markdown(folder):
            meta = frontmatter(path, self)
            nested = path.relative_to(folder).with_suffix("").parts
            name = prefix + ":".join(nested)
            aliases = (prefix + nested[-1],) if len(nested) > 1 else ()
            enabled = name not in off
            listed = enabled and meta.get("disable-model-invocation", "").lower() != "true"
            chars = self._listed_chars(
                self._scan_result.skill_lines, (name, *aliases), f"- {name}: {meta.get('description', '')}"
            )
            found.append(
                Item(
                    kind="command",
                    name=name,
                    scope=scope,
                    source=source,
                    path=str(path),
                    enabled=enabled,
                    always_loaded=listed,
                    size_bytes=file_size(path),
                    est_tokens=est_tokens(chars) if listed else 0,
                    aliases=aliases,
                )
            )
        return found

    def _hooks(self, hooks, scope: str, source: str) -> list[Item]:
        """One item per event, matcher and script. Command lines are not kept: they can hold secrets."""
        found = []
        for event, groups in as_dict(hooks).items():
            for group in groups if isinstance(groups, list) else []:
                if not isinstance(group, dict):
                    continue
                entries = group.get("hooks")
                for hook in entries if isinstance(entries, list) else []:
                    if not isinstance(hook, dict):
                        continue
                    scripts = SCRIPT.findall(str(hook.get("command") or ""))
                    label = scripts[-1] if scripts else str(hook.get("type") or "command")
                    matcher = str(group.get("matcher") or "*")
                    name = f"{event}[{matcher}] {label}"
                    if source:
                        name = f"{source}: {name}"
                    found.append(Item(kind="hook", name=name, scope=scope, source=source))
        return found

    def _mcp_item(self, name: str, scope: str, source: str = "") -> Item:
        if source:
            return Item(
                kind="mcp_server",
                name=f"plugin:{source}:{name}",
                scope=scope,
                source=source,
                aliases=(normalize_mcp(f"plugin_{source}_{name}"),),
            )
        return Item(kind="mcp_server", name=str(name), scope=scope, aliases=(normalize_mcp(str(name)),))

    def _merge_mcp(self, configured: list[Item]) -> list[Item]:
        """Deduplicate configured servers, add the ones only seen in sessions, size them."""
        scan = self._scan_result
        by_key: dict[str, Item] = {}
        for item in configured:
            by_key.setdefault(item.aliases[0], item)
        for server in sorted(set(scan.mcp_tools) | set(scan.mcp_instructions)):
            by_key.setdefault(server, Item(kind="mcp_server", name=server, scope="session", aliases=(server,)))
        for key, item in by_key.items():
            chars = sum(scan.mcp_tools.get(key, {}).values())
            chars += scan.mcp_instructions.get(key, (None, 0))[1]
            item.always_loaded = chars > 0
            item.est_tokens = est_tokens(chars)
        self._merge_connector_ids(by_key)
        return list(by_key.values())

    def _merge_connector_ids(self, by_key: dict[str, Item]) -> None:
        """Some clients name a connector by a UUID, others by a readable name.

        A UUID server whose tool names (nearly) equal those of a named server is
        the same connector: keep the named one and count the UUID's calls on it.
        """
        tools = {
            key: {t.split("__", 2)[2] for t in self._scan_result.mcp_tools.get(key, {})} for key in by_key
        }
        named = [key for key in by_key if not UUID.match(key) and len(tools[key]) >= 3]
        for key in [k for k in by_key if UUID.match(k) and len(tools[k]) >= 3]:
            score, twin = max(
                ((len(tools[key] & tools[n]) / len(tools[key] | tools[n]), n) for n in named), default=(0, "")
            )
            if score < 0.8:
                continue
            gone = by_key.pop(key)
            item = by_key[twin]
            item.aliases += (key,)
            item.est_tokens = max(item.est_tokens, gone.est_tokens)  # one client loads one of the two
            item.always_loaded = item.always_loaded or gone.always_loaded
            self.warn("merged a connector id into the named MCP server with the same tools")

    def _plugins(self, root: Path, settings: dict, off: set[str]) -> tuple[list[Item], list[Item], set[str]]:
        installed = as_dict(as_dict(read_json(root / "plugins" / "installed_plugins.json", self)).get("plugins"))
        enabled = as_dict(settings.get("enabledPlugins"))
        items: list[Item] = []
        mcp: list[Item] = []
        names: set[str] = set()
        for key, entries in installed.items():
            entry = entries[0] if isinstance(entries, list) and entries else entries
            if not isinstance(entry, dict) or not entry.get("installPath"):
                continue
            plugin = key.split("@", 1)[0]
            names.add(plugin)
            folder = Path(entry["installPath"])
            active = bool(enabled.get(key))
            items.append(
                Item(kind="plugin", name=key, scope="user", source=plugin, path=str(folder), enabled=active)
            )
            if not active:
                continue
            if not folder.is_dir():
                self.warn(f"plugin {plugin}: install folder is missing")
                continue
            manifest = as_dict(read_json(folder / ".claude-plugin" / "plugin.json", self))
            prefix = plugin + ":"

            for skill_dir in self._skill_dirs(folder, plugin, manifest):
                direct = skill_dir / "SKILL.md"
                if direct.is_file():
                    items.append(self._skill(direct, prefix + skill_dir.name, "plugin", plugin, off))
                else:
                    items += self._skills(skill_dir, "plugin", prefix, off, source=plugin)
            for sub in self._component_paths(folder, manifest.get("agents"), "agents"):
                items += self._agents(sub, "plugin", prefix, source=plugin)
            for sub in self._component_paths(folder, manifest.get("commands"), "commands"):
                items += self._commands(sub, "plugin", prefix, off, source=plugin)

            declared = manifest.get("mcpServers")
            configs = [read_json(folder / ".mcp.json", self)]
            if isinstance(declared, dict):
                configs.append(declared)
            elif isinstance(declared, str):
                configs.append(read_json(folder / declared, self))
            for config in configs:
                if isinstance(config, dict):
                    servers = config.get("mcpServers", config)
                    for name in servers if isinstance(servers, dict) else []:
                        mcp.append(self._mcp_item(name, "plugin", plugin))

            hooks = read_json(folder / "hooks" / "hooks.json", self)
            if isinstance(hooks, dict):
                items += self._hooks(hooks.get("hooks", hooks), "plugin", plugin)
            if isinstance(manifest.get("hooks"), dict):
                items += self._hooks(manifest["hooks"], "plugin", plugin)
        return items, mcp, names

    @staticmethod
    def _component_paths(folder: Path, declared, default: str) -> list[Path]:
        extra = [declared] if isinstance(declared, str) else declared if isinstance(declared, list) else []
        paths = [folder / default] + [folder / str(p) for p in extra]
        return list(dict.fromkeys(p for p in paths if p.is_dir()))

    def _skill_dirs(self, folder: Path, plugin: str, manifest: dict) -> list[Path]:
        # A repository that holds several plugins lists each one's skills in marketplace.json.
        market = as_dict(read_json(folder / ".claude-plugin" / "marketplace.json", self))
        entries = market.get("plugins")
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict) and entry.get("name") == plugin and isinstance(entry.get("skills"), list):
                    return [folder / str(s) for s in entry["skills"]]
        return self._component_paths(folder, manifest.get("skills"), "skills")

    def _builtins(self, items: list[Item], plugin_names: set[str]) -> list[Item]:
        """Skills and agents that ship with the application: listed in sessions, absent from disk."""
        scan = self._scan_result
        skills: set[str] = set()
        agents: set[str] = set()
        for item in items:
            if item.kind in ("skill", "command"):
                skills.update((item.name, *item.aliases))
            elif item.kind == "subagent":
                agents.add(item.name)
        found = []
        for name in scan.latest_listing[1] if scan.latest_listing else ():
            prefix = name.split(":", 1)[0] if ":" in name else ""
            if name in skills or prefix in plugin_names:
                continue
            found.append(
                Item(
                    kind="skill",
                    name=name,
                    scope="builtin",
                    always_loaded=True,
                    est_tokens=est_tokens(scan.skill_lines.get(name, (None, 0))[1]),
                )
            )
        for name in sorted(scan.builtin_agents - agents):
            found.append(
                Item(
                    kind="subagent",
                    name=name,
                    scope="builtin",
                    always_loaded=True,
                    est_tokens=est_tokens(scan.agent_lines.get(name, (None, 0))[1]),
                )
            )
        return found

    def _rules(self, files: list[Path], scope: str, base: Path, seen: set[str]) -> list[Item]:
        """Instruction files plus the files they pull in with ``@path``."""
        found = []
        queue = [(path, 0) for path in files]
        while queue:
            path, depth = queue.pop(0)
            if not path.is_file():
                continue
            text = read_text(path, self)
            if not text:
                continue
            # The same content reached twice (junction, worktree copy) is one item.
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if digest in seen or path_key(path) in seen:
                continue
            seen.update((digest, path_key(path)))
            try:
                relative = path.relative_to(base).as_posix()
            except ValueError:
                relative = path.name
            found.append(
                Item(
                    kind="rules_file",
                    name=relative,
                    scope=scope,
                    path=str(path),
                    always_loaded=True,
                    size_bytes=file_size(path),
                    est_tokens=est_tokens(len(text)),
                )
            )
            if depth >= 5:
                continue
            for target in IMPORT.findall(CODE.sub("", text)):
                if target.startswith("~"):
                    linked = self.home / target[1:].lstrip("/\\")
                else:
                    linked = path.parent / target
                if str(linked).startswith(("\\\\", "//")):
                    continue
                # An import must not be a way to make the tool read any file on the machine.
                if is_within(linked, base) or is_within(linked, self.home):
                    queue.append((linked, depth + 1))
                else:
                    self.warn("skipped an @import that points outside the project and the home folder")
        return found

    def _memory(self, projects: dict[str, Path]) -> list[Item]:
        def encode(path: str) -> str:
            return re.sub(r"[^A-Za-z0-9]", "-", path).lower()

        known = {encode(str(p)): str(p) for p in projects.values()}
        known.setdefault(encode(str(self.home)), str(self.home))
        found = []
        seen: set[str] = set()
        for root in self.roots:
            for path in sorted(root.glob("projects/*/memory/MEMORY.md")):
                key = path_key(path)
                if key in seen:
                    continue
                seen.add(key)
                folder = path.parent.parent.name
                head = "".join(read_text(path, self).splitlines(True)[:MEMORY_LOADED_LINES])
                found.append(
                    Item(
                        kind="memory_file",
                        name="MEMORY.md",
                        scope="project",
                        project=known.get(folder.lower()) or ENCODED + folder,
                        path=str(path),
                        always_loaded=True,
                        size_bytes=file_size(path),
                        est_tokens=est_tokens(len(head)),
                    )
                )
        return found
