"""OpenAI Codex CLI adapter (experimental).

Data root: ``CODEX_HOME``, default ``~/.codex``.

Documented transcript layout (not yet verified against real transcripts on the
maintainer's machine):
- ``<root>/sessions/**/rollout-*.jsonl`` (and ``.jsonl.zst`` on Python >= 3.14)
- ``<root>/archived_sessions/**/rollout-*.jsonl`` (and ``.jsonl.zst``)
When both plain ``.jsonl`` and ``.jsonl.zst`` exist for the same relative
rollout, plain ``.jsonl`` wins. When the same rollout exists in both
``sessions/`` and ``archived_sessions/``, ``sessions/`` wins.

SQLite state files in ``CODEX_HOME`` (``*.sqlite``) have no stable documented
transcript schema and are not read.

From transcripts only ids, timestamps, tool names, project ``cwd``, token counts
and compaction markers are kept. Prompt and response text are never stored.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ..model import Item, SessionStat, UsageEvent
from .base import (
    MCP_APP_PREFIX,
    Adapter,
    add_project,
    as_dict,
    claude_skill_fingerprints,
    est_tokens,
    file_sha256,
    file_size,
    hook_items,
    is_secret_path,
    iter_jsonl,
    iter_jsonl_zst,
    markdown_item,
    mtime_since,
    normalize_mcp,
    parse_time,
    path_key,
    read_json,
    read_toml,
    register,
    rules_item,
    token_count,
)

SKILL_PATH = re.compile(r"([^/\\]+)[/\\]+SKILL\.md\b", re.I)
READ_TOOLS = {"read_file", "view_file"}
SKILL_TOOLS = {"skill", "use_skill", "activate_skill"}
SUBAGENT_TOOLS = {"spawn_agent", "collaboration.spawn_agent", "invoke_agent"}
SHELL_TOOLS = {"shell", "shell_command", "exec_command", "exec"}
HEADLESS_ORIGINATORS = {"exec", "codex_exec"}


def _parse_args(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            decoded = json.loads(raw)
        except ValueError:
            return {}
        return decoded if isinstance(decoded, dict) else {}
    return {}


def _skill_from_path(value) -> str:
    if not isinstance(value, str) or not value:
        return ""
    match = SKILL_PATH.search(value)
    if not match:
        return ""
    above = re.split(r"[/\\]+", value[: match.start()].lower())
    return match.group(1) if "skills" in above else ""


@dataclass
class _Scan:
    events: list[UsageEvent] = field(default_factory=list)
    stats: list[SessionStat] = field(default_factory=list)
    projects: dict[str, Path] = field(default_factory=dict)
    seen_calls: set[str] = field(default_factory=set)
    transcripts_found: int = 0
    skill_from_tool: bool = False


@register
class CodexAdapter(Adapter):
    name = "codex"
    experimental = True
    env_var = "CODEX_HOME"
    usage_kinds = frozenset({"skill", "subagent", "mcp_server"})

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._scan_since: datetime | None = None
        self._scan_result = _Scan()

    def default_roots(self) -> list[Path]:
        return [self.home / ".codex"]

    def _rollout_files(self, root: Path) -> list[Path]:
        """Collect rollout transcripts with sessions/ > archived_sessions/ and .jsonl > .jsonl.zst."""
        chosen: dict[str, tuple[int, int, Path]] = {}
        sources = (
            (0, root / "sessions"),
            (1, root / "archived_sessions"),
        )
        for folder_rank, base in sources:
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*")):
                if not path.is_file() or is_secret_path(path):
                    continue
                name = path.name.lower()
                if name.endswith(".jsonl.zst"):
                    format_rank = 1
                    rel = path.relative_to(base).as_posix()[:-4]  # strip .zst
                elif name.endswith(".jsonl"):
                    format_rank = 0
                    rel = path.relative_to(base).as_posix()
                else:
                    continue
                rank = (folder_rank, format_rank, path)
                if rel not in chosen or rank[:2] < chosen[rel][:2]:
                    chosen[rel] = rank
        return [entry[2] for _, entry in sorted(chosen.items())]

    # --- transcripts ---------------------------------------------------------

    def usage(self, since: datetime) -> list[UsageEvent]:
        return self._scan(since).events

    def sessions(self, since: datetime) -> list[SessionStat]:
        return self._scan(since).stats

    def _scan(self, since: datetime) -> _Scan:
        if self._scan_since == since:
            return self._scan_result
        scan = _Scan()
        sqlite_present = False
        for root in self.roots:
            if any(root.glob("*.sqlite")):
                sqlite_present = True
            for path in self._rollout_files(root):
                scan.transcripts_found += 1
                if not mtime_since(path, since):
                    continue
                self._scan_file(path, since, scan)
        if not scan.transcripts_found and sqlite_present:
            self.warn("no sessions/ or archived_sessions/ transcripts found; Codex SQLite state files are not parsed")
        self._scan_since, self._scan_result = since, scan
        return scan

    def _scan_file(self, path: Path, since: datetime, scan: _Scan) -> None:
        records = iter_jsonl_zst(path, self) if path.name.lower().endswith(".jsonl.zst") else iter_jsonl(path, self)
        session_id = path.stem[:-6] if path.name.lower().endswith(".jsonl.zst") else path.stem
        cwd = ""
        is_subagent = False
        is_headless = False
        started_before = False
        start: datetime | None = None
        startup: int | None = None
        first_tokens_seen = False
        compactions = 0

        for record in records:
            when = parse_time(record.get("timestamp"))
            kind = record.get("type")
            payload = as_dict(record.get("payload"))

            if kind == "session_meta":
                if isinstance(payload.get("id"), str) and payload["id"]:
                    session_id = payload["id"]
                meta_time = parse_time(payload.get("timestamp")) or when
                if meta_time and meta_time < since:
                    started_before = True
                if isinstance(payload.get("cwd"), str):
                    cwd = payload["cwd"]
                    add_project(scan.projects, cwd)
                source = payload.get("source")
                originator = str(payload.get("originator") or "").lower()
                if isinstance(source, dict) and "subagent" in source:
                    is_subagent = True
                if source == "exec" or originator in HEADLESS_ORIGINATORS:
                    is_headless = True
                continue

            if kind == "turn_context":
                if isinstance(payload.get("cwd"), str):
                    cwd = payload["cwd"]
                    add_project(scan.projects, cwd)
                continue

            if when is None:
                continue
            if when < since:
                started_before = True
                continue

            if kind in ("response_item", "event_msg", "compacted"):
                start = when if start is None else min(start, when)

            if kind == "compacted":
                compactions += 1
            elif kind == "event_msg" and payload.get("type") == "token_count":
                if not first_tokens_seen and not is_subagent:
                    info = as_dict(payload.get("info"))
                    usage = as_dict(info.get("last_token_usage")) or as_dict(info.get("total_token_usage"))
                    # In OpenAI Responses API usage, cached_input_tokens is a subset of input_tokens.
                    total = max(token_count(usage.get("input_tokens")), token_count(usage.get("cached_input_tokens")))
                    if total > 0:
                        first_tokens_seen = True
                        startup = None if started_before else total
            elif kind == "response_item" and payload.get("type") in ("function_call", "custom_tool_call"):
                call_id = payload.get("call_id")
                if isinstance(call_id, str) and call_id:
                    if call_id in scan.seen_calls:
                        continue
                    scan.seen_calls.add(call_id)
                tool = payload.get("name")
                if not isinstance(tool, str):
                    continue
                args = _parse_args(payload.get("arguments"))
                for event_kind, name in self._classify(tool, args):
                    if event_kind == "skill":
                        scan.skill_from_tool = True
                    scan.events.append(UsageEvent(event_kind, name, when, session_id, cwd))

        if start is None:
            return
        scan.stats.append(
            SessionStat(
                session_id=session_id,
                start=start,
                startup_tokens_measured=startup,
                compactions=compactions,
                is_subagent=is_subagent,
                is_headless=is_headless,
            )
        )

    @staticmethod
    def _classify(tool: str, args: dict) -> list[tuple[str, str]]:
        if tool.startswith("mcp__"):
            parts = tool.split("__")
            if len(parts) >= 2 and parts[1] and not parts[1].startswith(MCP_APP_PREFIX):
                return [("mcp_server", parts[1])]
            return []
        if tool in SUBAGENT_TOOLS:
            role = args.get("agent_type") or args.get("role") or args.get("agent") or args.get("name")
            return [("subagent", str(role))] if role else []
        if tool in SKILL_TOOLS:
            skill = args.get("skill") or args.get("name") or args.get("id")
            return [("skill", str(skill).lstrip("/"))] if skill else []
        if tool in READ_TOOLS:
            skill = _skill_from_path(args.get("path") or args.get("Path") or args.get("AbsolutePath"))
            return [("skill", skill)] if skill else []
        if tool in SHELL_TOOLS:
            command = args.get("cmd") or args.get("command") or ""
            skill = _skill_from_path(" ".join(command) if isinstance(command, list) else command)
            return [("skill", skill)] if skill else []
        return []

    # --- inventory -----------------------------------------------------------

    def _skills(
        self,
        folder: Path,
        scope: str,
        seen_paths: set[str],
        claude_paths: set[str],
        claude_digests: set[str],
        shared_hits: list[str],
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
            if scope != "builtin" and (key in claude_paths or file_sha256(path) in claude_digests):
                shared_hits.append(path.parent.name)
            found.append(markdown_item("skill", path.parent.name, path, scope, self))
        return found

    def _agents(self, folder: Path, scope: str) -> list[Item]:
        if not folder.is_dir():
            return []
        found: list[Item] = []
        for path in sorted(folder.glob("*.toml")):
            data = as_dict(read_toml(path, self))
            name = str(data.get("name") or path.stem)
            description = str(data.get("description") or "")
            found.append(
                Item(
                    kind="subagent",
                    name=name,
                    scope=scope,
                    path=str(path),
                    always_loaded=bool(description),
                    size_bytes=file_size(path),
                    est_tokens=est_tokens(len(f"- {name}: {description}")) if description else 0,
                )
            )
        return found

    def _mcp_from(self, config: dict, scope: str) -> list[Item]:
        found: list[Item] = []
        for name, entry in as_dict(config.get("mcp_servers")).items():
            meta = as_dict(entry)
            enabled = not meta.get("disabled") and meta.get("enabled", True) is not False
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

    def _plugin_manifest(self, folder: Path, scope: str) -> list[Item]:
        manifest = read_json(folder / ".codex-plugin" / "plugin.json", self)
        if not isinstance(manifest, dict):
            return []
        name = str(manifest.get("name") or folder.name)
        return [Item(kind="plugin", name=name, scope=scope, source=name, path=str(folder / ".codex-plugin" / "plugin.json"))]

    def _rules(self, folder: Path, scope: str, seen_rules: set[str]) -> list[Item]:
        override = folder / "AGENTS.override.md"
        target = override if override.is_file() else folder / "AGENTS.md"
        return rules_item(target.name, target, scope, self, seen_rules)

    def inventory(self) -> list[Item]:
        scan = self._scan_result
        items: list[Item] = []
        seen_paths: set[str] = set()
        seen_rules: set[str] = set()
        shared_hits: list[str] = []
        claude_paths, claude_digests = claude_skill_fingerprints(self.home, self.env)

        # User-installed items come before built-ins so user overrides win.
        for root in self.roots:
            items += self._skills(root / "skills", "user", seen_paths, claude_paths, claude_digests, shared_hits)
            items += self._agents(root / "agents", "user")
            config = as_dict(read_toml(root / "config.toml", self))
            items += self._mcp_from(config, "user")
            hooks = as_dict(read_json(root / "hooks.json", self))
            items += hook_items(hooks.get("hooks", hooks), "user")
            items += self._plugin_manifest(root, "user")
            items += self._rules(root, "user", seen_rules)

        items += self._skills(self.home / ".agents" / "skills", "user", seen_paths, claude_paths, claude_digests, shared_hits)

        for root in self.roots:
            items += self._skills(
                root / "skills" / ".system", "builtin", seen_paths, claude_paths, claude_digests, shared_hits
            )

        for project in scan.projects.values():
            own: list[Item] = []
            config_dir = project / ".codex"
            if config_dir.is_dir():
                own += self._skills(
                    config_dir / "skills", "project", seen_paths, claude_paths, claude_digests, shared_hits
                )
                own += self._agents(config_dir / "agents", "project")
                config = as_dict(read_toml(config_dir / "config.toml", self))
                own += self._mcp_from(config, "project")
                hooks = as_dict(read_json(config_dir / "hooks.json", self))
                own += hook_items(hooks.get("hooks", hooks), "project")
            own += self._skills(
                project / ".agents" / "skills", "project", seen_paths, claude_paths, claude_digests, shared_hits
            )
            own += self._plugin_manifest(project, "project")
            own += self._rules(project, "project", seen_rules)
            for item in own:
                item.project = str(project)
            items += own

        if items:
            self.warn(
                "experimental adapter: built from documented Codex rollout/config formats "
                "and tested on synthetic fixtures only"
            )
        if shared_hits:
            self.warn(
                f"{len(shared_hits)} skill(s) match a Claude Code skill file (same path or content); "
                "counted per agent so local usage and overhead stay accurate"
            )
        if scan.skill_from_tool:
            self.warn("skill use is inferred from tool calls referencing SKILL.md; injected skills are not seen")
        if any(i.kind == "mcp_server" for i in items):
            self.warn("MCP tool definitions are not sized: their token cost is not in the estimate")
        return items
