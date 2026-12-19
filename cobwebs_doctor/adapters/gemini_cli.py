"""Gemini CLI adapter (experimental).

Data root: ``GEMINI_DATA_DIR`` (direct override of ``tmp``), else
``$GEMINI_CLI_HOME/.gemini/tmp`` (Gemini CLI's own home override), else
``~/.gemini/tmp``. ``detect()`` requires the ``tmp`` directory (or the custom
root) to exist, so a ``~/.gemini`` folder that holds only Antigravity data is
not mistaken for Gemini CLI.

Documented transcript layout (verified against ``google-gemini/gemini-cli``
sources, not yet verified against real transcripts on the maintainer's
machine):
- ``<tmp>/<project_hash>/chats/*.json`` (full session objects)
- ``<tmp>/<project_hash>/chats/*.jsonl`` (event-sourced logs: metadata header,
  message records, ``$set`` / ``$rewindTo`` / ``$patch`` updates)
- ``session-*.json`` / ``session-*.jsonl`` directly under ``<tmp>``
Subagent chats live under ``chats/<parent_session_id>/`` or carry
``kind: "subagent"``.

From transcripts only ids, timestamps, tool names, custom slash commands from
``displayContent`` and token counts are kept. Prompt and response text are
never stored.
"""

from __future__ import annotations

import os
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Mapping, Sequence

from ..model import Item, SessionStat, UsageEvent
from .base import (
    Adapter,
    add_project,
    as_dict,
    claude_skill_fingerprints,
    file_sha256,
    file_size,
    hook_items,
    is_secret_path,
    iter_jsonl,
    markdown_item,
    mtime_since,
    normalize_mcp,
    parse_time,
    path_key,
    read_json,
    read_text,
    read_toml,
    register,
    rules_item,
    token_count,
)

SLASH_COMMAND = re.compile(r"^\s*/([\w:.-]+)(?:\s|$)")


def _command_from_display(display) -> str:
    """Return the leading slash command from ``displayContent`` only (never prompt ``content``)."""
    if isinstance(display, str):
        match = SLASH_COMMAND.match(display)
        return match.group(1) if match else ""
    if isinstance(display, list):
        for block in display:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                match = SLASH_COMMAND.match(block["text"])
                if match:
                    return match.group(1)
            elif isinstance(block, str):
                match = SLASH_COMMAND.match(block)
                if match:
                    return match.group(1)
    return ""


def _startup_tokens(tokens: dict) -> int:
    # In Gemini CLI TokensSummary, `cached` is a subset of `input`.
    return max(token_count(tokens.get("input")), token_count(tokens.get("cached")))


@dataclass
class _Scan:
    events: list[UsageEvent] = field(default_factory=list)
    stats: list[SessionStat] = field(default_factory=list)
    projects: dict[str, Path] = field(default_factory=dict)
    seen_calls: set[str] = field(default_factory=set)
    seen_sessions: set[str] = field(default_factory=set)


@register
class GeminiCliAdapter(Adapter):
    name = "gemini_cli"
    experimental = True
    env_var = "GEMINI_DATA_DIR"
    usage_kinds = frozenset({"skill", "command", "subagent", "mcp_server", "plugin"})

    def __init__(
        self,
        roots: Sequence[Path] | None = None,
        home: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.home = Path(home) if home else Path.home()
        self.env = os.environ if env is None else env
        if roots:
            self.roots = [Path(r).expanduser() for r in roots]
        else:
            override = self.env.get(self.env_var, "").strip()
            if override:
                self.roots = [Path(p.strip()).expanduser() for p in override.split(",") if p.strip()]
            else:
                self.roots = self.default_roots()
        self._warnings: Counter[str] = Counter()
        self._scan_since: datetime | None = None
        self._scan_result = _Scan()

    def _effective_home(self) -> Path:
        cli_home = self.env.get("GEMINI_CLI_HOME", "").strip()
        return Path(cli_home).expanduser() if cli_home else self.home

    def default_roots(self) -> list[Path]:
        return [self._effective_home() / ".gemini" / "tmp"]

    def _root_pairs(self) -> list[tuple[Path, Path]]:
        """Each root mapped to ``(tmp_dir, config_dir)`` without leaving ``.gemini``."""
        pairs: list[tuple[Path, Path]] = []
        default_gemini = self._effective_home() / ".gemini"
        for root in self.roots:
            if root.name == "tmp" and (
                path_key(root.parent) == path_key(default_gemini) or root.parent.name == ".gemini"
            ):
                pairs.append((root, root.parent))
            else:
                tmp_dir = root / "tmp" if (root / "tmp").is_dir() else root
                pairs.append((tmp_dir, root))
        return pairs

    def _known_servers_agents_commands(self) -> tuple[list[str], set[str], set[str]]:
        servers: set[str] = set()
        agents: set[str] = set()
        commands: set[str] = set()

        def add_commands(folder: Path) -> None:
            if folder.is_dir():
                for path in folder.rglob("*.toml"):
                    commands.add(":".join(path.relative_to(folder).with_suffix("").parts))

        for _tmp, config in self._root_pairs():
            settings = as_dict(read_json(config / "settings.json", self, comments=True))
            servers.update(str(k) for k in as_dict(settings.get("mcpServers")))
            if (config / "agents").is_dir():
                agents.update(p.stem for p in (config / "agents").glob("*.md") if not p.name.startswith("_"))
            add_commands(config / "commands")
            ext_root = config / "extensions"
            if ext_root.is_dir():
                for ext in sorted(p for p in ext_root.iterdir() if p.is_dir()):
                    manifest = as_dict(read_json(ext / "gemini-extension.json", self))
                    servers.update(str(k) for k in as_dict(manifest.get("mcpServers")))
                    if (ext / "agents").is_dir():
                        agents.update(p.stem for p in (ext / "agents").glob("*.md") if not p.name.startswith("_"))
                    add_commands(ext / "commands")
        return sorted(servers, key=len, reverse=True), agents, commands

    # --- transcripts ---------------------------------------------------------

    def usage(self, since: datetime) -> list[UsageEvent]:
        return self._scan(since).events

    def sessions(self, since: datetime) -> list[SessionStat]:
        return self._scan(since).stats

    def _chat_files(self, tmp_dir: Path) -> list[tuple[Path, bool, str]]:
        """Yield ``(path, is_subagent, project_dir)`` for Gemini CLI chat files."""
        found: list[tuple[Path, bool, str]] = []
        if not tmp_dir.is_dir():
            return found
        for entry in sorted(tmp_dir.iterdir()):
            if is_secret_path(entry):
                continue
            # Loose files under a root must be named session-*, never arbitrary JSON configs/tokens.
            if entry.is_file() and entry.suffix.lower() in (".json", ".jsonl") and entry.name.startswith("session-"):
                found.append((entry, False, ""))
            elif entry.is_dir():
                project_dir = ""
                marker = entry / ".project_root"
                if marker.is_file():
                    candidate = read_text(marker, self, limit=4096).strip()
                    if candidate:
                        project_dir = candidate
                chats = entry / "chats"
                if chats.is_dir():
                    for path in sorted(chats.rglob("*")):
                        if not path.is_file() or is_secret_path(path):
                            continue
                        if path.suffix.lower() not in (".json", ".jsonl"):
                            continue
                        rel_parts = path.relative_to(chats).parts
                        found.append((path, len(rel_parts) > 1, project_dir))
        # Prefer .jsonl over .json when both share a stem in the same directory.
        found.sort(key=lambda item: (item[0].parent.as_posix(), item[0].stem, 0 if item[0].suffix == ".jsonl" else 1))
        return found

    def _scan(self, since: datetime) -> _Scan:
        if self._scan_since == since:
            return self._scan_result
        scan = _Scan()
        servers, agents, commands = self._known_servers_agents_commands()
        for tmp_dir, _config in self._root_pairs():
            for path, nested_subagent, project_dir in self._chat_files(tmp_dir):
                if project_dir:
                    add_project(scan.projects, project_dir)
                    # M2: never touch UNC/network paths; only inspect local directories accepted by add_project.
                    if not project_dir.startswith(("\\\\", "//")) and path_key(Path(project_dir)) in scan.projects:
                        proj_cmds = Path(project_dir) / ".gemini" / "commands"
                        if proj_cmds.is_dir():
                            for cmd_path in proj_cmds.rglob("*.toml"):
                                commands.add(":".join(cmd_path.relative_to(proj_cmds).with_suffix("").parts))
                if not mtime_since(path, since):
                    continue
                if path.suffix.lower() == ".jsonl":
                    self._scan_jsonl(path, nested_subagent, project_dir, since, servers, agents, commands, scan)
                else:
                    self._scan_json(path, nested_subagent, project_dir, since, servers, agents, commands, scan)
        self._scan_since, self._scan_result = since, scan
        return scan

    def _process_message(
        self,
        message: dict,
        fallback_time: datetime | None,
        session_id: str,
        project_dir: str,
        since: datetime,
        servers: list[str],
        agents: set[str],
        commands: set[str],
        scan: _Scan,
        state: dict,
    ) -> None:
        when = parse_time(message.get("timestamp")) or fallback_time
        if when is None:
            return
        if when < since:
            state["started_before"] = True
            return
        msg_type = str(message.get("type") or message.get("role") or "").lower()
        state["start"] = when if state["start"] is None else min(state["start"], when)
        if msg_type == "user":
            # Custom slash commands record the typed command in displayContent, while content holds the expanded prompt.
            # Only match installed commands so a regular prompt like "/word @file" never leaks a word into unmatched usage.
            cmd = _command_from_display(message.get("displayContent"))
            if cmd and cmd in commands:
                scan.events.append(UsageEvent("command", cmd, when, session_id, project_dir))
            return
        if msg_type not in ("gemini", "model", "assistant"):
            return
        if not state["first_turn_seen"] and not state["is_subagent"]:
            tokens = as_dict(message.get("tokens"))
            total = _startup_tokens(tokens)
            if total > 0:
                state["first_turn_seen"] = True
                state["startup"] = None if state["started_before"] else total
        calls = message.get("toolCalls")
        for call in calls if isinstance(calls, list) else []:
            if isinstance(call, dict):
                self._record_tool_call(call, when, session_id, project_dir, servers, agents, scan)

    def _record_tool_call(
        self,
        call: dict,
        when: datetime,
        session_id: str,
        project_dir: str,
        servers: list[str],
        agents: set[str],
        scan: _Scan,
    ) -> None:
        call_id = call.get("id")
        if isinstance(call_id, str) and call_id:
            if call_id in scan.seen_calls:
                return
            scan.seen_calls.add(call_id)
        tool = call.get("name")
        if not isinstance(tool, str) or not tool:
            return
        args = as_dict(call.get("args"))
        for event_kind, name in self._classify(tool, args, servers, agents):
            scan.events.append(UsageEvent(event_kind, name, when, session_id, project_dir))

    @staticmethod
    def _classify(tool: str, args: dict, servers: list[str], agents: set[str]) -> list[tuple[str, str]]:
        if tool == "activate_skill":
            skill = args.get("name") or args.get("skill")
            return [("skill", str(skill))] if skill else []
        if tool in ("invoke_agent", "delegate_to_agent"):
            agent = args.get("agent_name") or args.get("name") or args.get("agent")
            return [("subagent", str(agent))] if agent else []
        if tool in agents:
            return [("subagent", tool)]
        if tool.startswith("mcp_"):
            rest = tool[4:]
            spellings = [(f, s) for s in servers for f in (s, normalize_mcp(s), re.sub(r"[^A-Za-z0-9]", "_", s))]
            spellings.sort(key=lambda pair: len(pair[0]), reverse=True)
            server = next((s for f, s in spellings if rest.startswith(f + "_")), rest.split("_", 1)[0])
            return [("mcp_server", server)] if server else []
        return []

    def _scan_json(
        self,
        path: Path,
        nested_subagent: bool,
        project_dir: str,
        since: datetime,
        servers: list[str],
        agents: set[str],
        commands: set[str],
        scan: _Scan,
    ) -> None:
        data = read_json(path, self)
        if not isinstance(data, dict):
            return
        session_id = str(data.get("sessionId") or path.stem)
        if session_id in scan.seen_sessions:
            return
        session_start = parse_time(data.get("startTime"))
        state = {
            "start": None,
            "startup": None,
            "first_turn_seen": False,
            "started_before": bool(session_start and session_start < since),
            "is_subagent": nested_subagent or data.get("kind") == "subagent",
        }
        messages = data.get("messages")
        for message in messages if isinstance(messages, list) else []:
            if isinstance(message, dict):
                self._process_message(
                    message, session_start, session_id, project_dir, since, servers, agents, commands, scan, state
                )
        if state["start"] is None:
            return
        scan.seen_sessions.add(session_id)
        scan.stats.append(
            SessionStat(
                session_id=session_id,
                start=state["start"],
                startup_tokens_measured=state["startup"],
                is_subagent=state["is_subagent"],
            )
        )

    def _scan_jsonl(
        self,
        path: Path,
        nested_subagent: bool,
        project_dir: str,
        since: datetime,
        servers: list[str],
        agents: set[str],
        commands: set[str],
        scan: _Scan,
    ) -> None:
        session_id = path.stem
        session_start: datetime | None = None
        state = {
            "start": None,
            "startup": None,
            "first_turn_seen": False,
            "started_before": False,
            "is_subagent": nested_subagent,
        }
        checked_id = False
        for record in iter_jsonl(path, self):
            if not checked_id and isinstance(record.get("sessionId"), str):
                checked_id = True
                session_id = record["sessionId"]
                if session_id in scan.seen_sessions:
                    return
                session_start = parse_time(record.get("startTime"))
                if session_start and session_start < since:
                    state["started_before"] = True
                if record.get("kind") == "subagent":
                    state["is_subagent"] = True
                continue
            # Upstream delta control lines ($set, $rewindTo, $patch) carry no new tool calls or startup usage.
            if any(key in record for key in ("$set", "$rewindTo", "$patch")):
                continue
            kind = record.get("type")
            if kind in ("user", "gemini", "model", "assistant"):
                self._process_message(
                    record, session_start, session_id, project_dir, since, servers, agents, commands, scan, state
                )
            elif kind == "add_message" and isinstance(record.get("message"), dict):
                self._process_message(
                    record["message"], session_start, session_id, project_dir, since, servers, agents, commands, scan, state
                )
            elif kind == "tool_call" and isinstance(record.get("toolCall"), dict):
                when = parse_time(record.get("timestamp")) or session_start
                if when and when >= since:
                    state["start"] = when if state["start"] is None else min(state["start"], when)
                    self._record_tool_call(record["toolCall"], when, session_id, project_dir, servers, agents, scan)
                elif when and when < since:
                    state["started_before"] = True
        if session_id in scan.seen_sessions or state["start"] is None:
            return
        scan.seen_sessions.add(session_id)
        scan.stats.append(
            SessionStat(
                session_id=session_id,
                start=state["start"],
                startup_tokens_measured=state["startup"],
                is_subagent=state["is_subagent"],
            )
        )

    # --- inventory -----------------------------------------------------------

    def _disabled_skills(self, settings: dict) -> set[str]:
        block = as_dict(settings.get("skills"))
        raw = block.get("disabled")
        return {str(v).lower() for v in raw} if isinstance(raw, list) else set()

    def _skills(
        self,
        folder: Path,
        scope: str,
        seen_paths: set[str],
        claude_paths: set[str],
        claude_digests: set[str],
        shared_hits: list[str],
        disabled: set[str],
        source: str = "",
    ) -> list[Item]:
        if not folder.is_dir():
            return []
        found: list[Item] = []
        for path in sorted(folder.glob("*/SKILL.md")):
            if path.parent.name.startswith(".") or is_secret_path(path):
                continue
            key = path_key(path)
            if key in seen_paths:
                continue
            seen_paths.add(key)
            if key in claude_paths or file_sha256(path) in claude_digests:
                shared_hits.append(path.parent.name)
            item = markdown_item("skill", path.parent.name, path, scope, self, source=source)
            item_keys = {item.name.lower(), *(alias.lower() for alias in item.aliases)}
            if item_keys & disabled:
                item.enabled = False
                item.always_loaded = False
                item.est_tokens = 0
            found.append(item)
        return found

    def _commands(self, folder: Path, scope: str, source: str = "") -> list[Item]:
        if not folder.is_dir():
            return []
        found: list[Item] = []
        for path in sorted(folder.rglob("*.toml")):
            read_toml(path, self)
            nested = path.relative_to(folder).with_suffix("").parts
            name = ":".join(nested)
            # Custom commands are expanded only when invoked by the user.
            found.append(
                Item(
                    kind="command",
                    name=name,
                    scope=scope,
                    source=source,
                    path=str(path),
                    always_loaded=False,
                    size_bytes=file_size(path),
                    est_tokens=0,
                )
            )
        return found

    def _agents(self, folder: Path, scope: str, source: str = "") -> list[Item]:
        if not folder.is_dir():
            return []
        return [
            markdown_item("subagent", path.stem, path, scope, self, source=source)
            for path in sorted(folder.glob("*.md"))
            if not path.name.startswith("_")
        ]

    def _mcp_from(self, container: dict, scope: str, source: str = "") -> list[Item]:
        found: list[Item] = []
        for name, entry in as_dict(container.get("mcpServers")).items():
            meta = as_dict(entry)
            enabled = not meta.get("disabled")
            found.append(
                Item(
                    kind="mcp_server",
                    name=str(name),
                    scope=scope,
                    source=source,
                    enabled=enabled,
                    always_loaded=enabled,
                    aliases=(normalize_mcp(str(name)),),
                )
            )
        return found

    def _extensions(
        self,
        folder: Path,
        seen_paths: set[str],
        seen_rules: set[str],
        claude_paths: set[str],
        claude_digests: set[str],
        shared_hits: list[str],
        disabled_skills: set[str],
    ) -> list[Item]:
        if not folder.is_dir():
            return []
        items: list[Item] = []
        for ext in sorted(p for p in folder.iterdir() if p.is_dir()):
            manifest_path = ext / "gemini-extension.json"
            if not manifest_path.is_file():
                continue
            manifest = as_dict(read_json(manifest_path, self))
            ext_name = str(manifest.get("name") or ext.name)
            items.append(
                Item(kind="plugin", name=ext_name, scope="user", source=ext_name, path=str(manifest_path))
            )
            items += self._skills(
                ext / "skills",
                "plugin",
                seen_paths,
                claude_paths,
                claude_digests,
                shared_hits,
                disabled_skills,
                source=ext_name,
            )
            items += self._commands(ext / "commands", "plugin", source=ext_name)
            items += self._agents(ext / "agents", "plugin", source=ext_name)
            items += self._mcp_from(manifest, "plugin", source=ext_name)
            hooks = as_dict(read_json(ext / "hooks" / "hooks.json", self))
            items += hook_items(hooks.get("hooks", hooks), "plugin", source=ext_name)
            ctx = manifest.get("contextFileName")
            if ctx is None:
                ctx_names = ["GEMINI.md"] if (ext / "GEMINI.md").is_file() else []
            else:
                ctx_names = [ctx] if isinstance(ctx, str) else ctx if isinstance(ctx, list) else []
            for entry in ctx_names:
                if isinstance(entry, str) and entry.strip():
                    target = (ext / entry.strip()).resolve()
                    try:
                        target.relative_to(ext.resolve())
                    except ValueError:
                        continue
                    for rule in rules_item(f"{ext_name}:{entry.strip()}", target, "plugin", self, seen_rules):
                        rule.source = ext_name
                        items.append(rule)
        return items

    def inventory(self) -> list[Item]:
        scan = self._scan_result
        items: list[Item] = []
        seen_paths: set[str] = set()
        seen_rules: set[str] = set()
        shared_hits: list[str] = []
        claude_paths, claude_digests = claude_skill_fingerprints(self.home, self.env)
        effective_home = self._effective_home()

        disabled_global: set[str] = set()
        for _tmp, config in self._root_pairs():
            settings = as_dict(read_json(config / "settings.json", self, comments=True))
            disabled = self._disabled_skills(settings)
            disabled_global |= disabled
            items += self._skills(
                config / "skills", "user", seen_paths, claude_paths, claude_digests, shared_hits, disabled
            )
            items += self._commands(config / "commands", "user")
            items += self._agents(config / "agents", "user")
            items += self._mcp_from(settings, "user")
            items += hook_items(settings.get("hooks"), "user")
            items += self._extensions(
                config / "extensions", seen_paths, seen_rules, claude_paths, claude_digests, shared_hits, disabled
            )
            items += rules_item("GEMINI.md", config / "GEMINI.md", "user", self, seen_rules)

        items += self._skills(
            effective_home / ".agents" / "skills",
            "user",
            seen_paths,
            claude_paths,
            claude_digests,
            shared_hits,
            disabled_global,
        )

        for project in scan.projects.values():
            own: list[Item] = []
            config = project / ".gemini"
            disabled_proj = set(disabled_global)
            if config.is_dir():
                settings = as_dict(read_json(config / "settings.json", self, comments=True))
                disabled_proj |= self._disabled_skills(settings)
                own += self._skills(
                    config / "skills", "project", seen_paths, claude_paths, claude_digests, shared_hits, disabled_proj
                )
                own += self._commands(config / "commands", "project")
                own += self._agents(config / "agents", "project")
                own += self._mcp_from(settings, "project")
                own += hook_items(settings.get("hooks"), "project")
            own += self._skills(
                project / ".agents" / "skills",
                "project",
                seen_paths,
                claude_paths,
                claude_digests,
                shared_hits,
                disabled_proj,
            )
            own += rules_item("GEMINI.md", project / "GEMINI.md", "project", self, seen_rules)
            for item in own:
                item.project = str(project)
            items += own

        if items:
            self.warn(
                "experimental adapter: built from documented Gemini CLI formats "
                "and tested on synthetic fixtures only"
            )
        if shared_hits:
            self.warn(
                f"{len(shared_hits)} skill(s) match a Claude Code skill file (same path or content); "
                "counted per agent so local usage and overhead stay accurate"
            )
        if any(i.kind == "mcp_server" for i in items):
            self.warn("MCP tool definitions are not sized: their token cost is not in the estimate")
        return items
