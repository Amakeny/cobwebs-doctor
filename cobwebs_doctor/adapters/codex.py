"""OpenAI Codex CLI adapter (experimental).

Data root: ``CODEX_HOME`` (single path, not comma-separated), default
``~/.codex``.

Documented transcript layout (verified against ``openai/codex`` sources, not
yet verified against real transcripts on the maintainer's machine):
- ``<root>/sessions/**/rollout-*.jsonl`` (and ``.jsonl.zst`` on Python >= 3.14)
- ``<root>/archived_sessions/**/rollout-*.jsonl`` (and ``.jsonl.zst``)
When both plain ``.jsonl`` and ``.jsonl.zst`` exist for the same relative
rollout, plain ``.jsonl`` wins. When the same rollout exists in both
``sessions/`` and ``archived_sessions/``, ``sessions/`` wins.

SQLite state files in ``CODEX_HOME`` (``*.sqlite``) have no stable documented
transcript schema and are not read.

From transcripts only ids, timestamps, tool/namespace names, ``<skill><name>``
mentions, project ``cwd``, token counts and compaction markers are kept. Prompt
and response text are never stored.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Mapping, Sequence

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
    parse_time,
    path_key,
    read_json,
    read_text,
    read_toml,
    register,
    rules_item,
    token_count,
)

SKILL_PATH = re.compile(r"([^/\\]+)[/\\]+SKILL\.md\b", re.I)
SKILL_TAG = re.compile(r"<skill>\s*<name>\s*([\w:./-]+)\s*</name>", re.I)
READ_TOOLS = {"read_file", "view_file"}
SKILL_TOOLS = {"skill", "use_skill", "activate_skill"}
SUBAGENT_TOOLS = {"spawn_agent", "collaboration.spawn_agent", "invoke_agent"}
SHELL_TOOLS = {"shell", "shell_command", "exec_command", "exec"}
HEADLESS_ORIGINATORS = {"exec", "codex_exec"}
MAX_SKILL_DEPTH = 6


def normalize_codex_mcp(name: str) -> str:
    """Codex replaces every character outside ``[A-Za-z0-9_]`` (hyphens included) with ``_``."""
    return re.sub(r"[^A-Za-z0-9_]", "_", name)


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
    above = re.split(r"[/\\]+", value[: match.start()])
    above_lower = [part.lower() for part in above]
    if "skills" not in above_lower:
        return ""
    skill = match.group(1)
    # M1: qualify plugin cache paths as "<plugin>:<skill>" so implicit reads credit the right plugin.
    for idx in range(len(above_lower) - 3):
        if above_lower[idx : idx + 2] == ["plugins", "cache"] and idx + 3 < len(above):
            plugin = above[idx + 3]
            if plugin:
                return f"{plugin}:{skill}"
    return skill


def _skill_names_from_message(content) -> list[str]:
    """Extract only leading ``<skill><name>...</name>`` tags (never mid-prompt mentions)."""
    def extract(text: str) -> list[str]:
        stripped = text.lstrip()
        if not stripped.startswith("<skill>"):
            return []
        match = SKILL_TAG.match(stripped)
        return [match.group(1)] if match else []

    names: list[str] = []
    if isinstance(content, str):
        names.extend(extract(content))
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                names.extend(extract(block["text"]))
            elif isinstance(block, str):
                names.extend(extract(block))
    return names


def _iter_skill_files(folder: Path, max_depth: int = MAX_SKILL_DEPTH) -> list[Path]:
    """Find ``SKILL.md`` recursively up to ``max_depth``, skipping dot-directories.

    Directory names like ``manage-credentials`` or ``rotate-oauth-tokens`` are
    legitimate skill names: only ``.env*`` / ``.secrets*`` directories are skipped,
    while the full ``is_secret_path`` guard applies to the ``SKILL.md`` file itself.
    """
    if not folder.is_dir():
        return []
    found: list[Path] = []
    queue: list[tuple[Path, int]] = [(folder, 0)]
    while queue:
        current, depth = queue.pop(0)
        try:
            entries = sorted(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            low = entry.name.lower()
            if entry.name.startswith(".") or low.startswith((".env", ".secrets")):
                continue
            if entry.is_file() and entry.name == "SKILL.md" and depth >= 1 and not is_secret_path(entry):
                found.append(entry)
            elif entry.is_dir() and depth < max_depth:
                queue.append((entry, depth + 1))
    return sorted(found)


def _plugin_version_key(path: Path) -> tuple:
    """Sort key matching Codex: ``local`` wins, else highest semver (stable above prerelease)."""
    name = path.name
    if name == "local":
        return (2, (), 1, "", "")
    cleaned = name.lstrip("vV")
    core, sep, pre = cleaned.partition("-")
    parts = core.split(".")
    if parts and all(part.isdigit() for part in parts):
        is_stable = 0 if sep else 1
        return (1, tuple(int(part) for part in parts), is_stable, pre, name)
    return (0, (), 0, name, name)


@dataclass
class _Scan:
    events: list[UsageEvent] = field(default_factory=list)
    stats: list[SessionStat] = field(default_factory=list)
    projects: dict[str, Path] = field(default_factory=dict)
    seen_calls: set[str] = field(default_factory=set)
    transcripts_found: int = 0


@register
class CodexAdapter(Adapter):
    name = "codex"
    experimental = True
    env_var = "CODEX_HOME"
    usage_kinds = frozenset({"skill", "subagent", "mcp_server", "plugin"})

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
            # Codex treats CODEX_HOME as a single path (never comma-separated).
            override = self.env.get(self.env_var, "").strip()
            self.roots = [Path(override).expanduser()] if override else self.default_roots()
        from collections import Counter

        self._warnings = Counter()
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

    def _known_mcp_aliases(self) -> list[str]:
        aliases: set[str] = set()
        for root in self.roots:
            config = as_dict(read_toml(root / "config.toml", self))
            for name in as_dict(config.get("mcp_servers")):
                aliases.add(normalize_codex_mcp(str(name)))
            cache = root / "plugins" / "cache"
            if cache.is_dir():
                for marketplace in sorted(p for p in cache.iterdir() if p.is_dir()):
                    for plugin_dir in sorted(p for p in marketplace.iterdir() if p.is_dir()):
                        versions = sorted((p for p in plugin_dir.iterdir() if p.is_dir()), key=_plugin_version_key)
                        if not versions:
                            continue
                        install = versions[-1]
                        mcp_cfg = read_json(install / ".mcp.json", self)
                        if isinstance(mcp_cfg, dict):
                            servers = mcp_cfg["mcpServers"] if isinstance(mcp_cfg.get("mcpServers"), dict) else mcp_cfg
                            for name, val in servers.items():
                                if isinstance(val, dict):
                                    aliases.add(normalize_codex_mcp(str(name)))
                        manifest = as_dict(read_json(install / ".codex-plugin" / "plugin.json", self))
                        for name in as_dict(manifest.get("mcpServers")):
                            aliases.add(normalize_codex_mcp(str(name)))
        return sorted(aliases, key=len, reverse=True)

    def _scan(self, since: datetime) -> _Scan:
        if self._scan_since == since:
            return self._scan_result
        scan = _Scan()
        known_mcp = self._known_mcp_aliases()
        sqlite_present = False
        for root in self.roots:
            if any(root.glob("*.sqlite")):
                sqlite_present = True
            for path in self._rollout_files(root):
                scan.transcripts_found += 1
                if not mtime_since(path, since):
                    continue
                self._scan_file(path, since, scan, known_mcp)
        if not scan.transcripts_found and sqlite_present:
            self.warn("no sessions/ or archived_sessions/ transcripts found; Codex SQLite state files are not parsed")
        self._scan_since, self._scan_result = since, scan
        return scan

    def _scan_file(self, path: Path, since: datetime, scan: _Scan, known_mcp: list[str] | None = None) -> None:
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
            elif kind == "response_item":
                ptype = payload.get("type")
                if ptype == "message" and payload.get("role") == "user":
                    for skill_name in _skill_names_from_message(payload.get("content")):
                        scan.events.append(UsageEvent("skill", skill_name, when, session_id, cwd))
                elif ptype in ("function_call", "custom_tool_call"):
                    call_id = payload.get("call_id")
                    if isinstance(call_id, str) and call_id:
                        if call_id in scan.seen_calls:
                            continue
                        scan.seen_calls.add(call_id)
                    tool = payload.get("name")
                    if not isinstance(tool, str):
                        continue
                    namespace = payload.get("namespace") if isinstance(payload.get("namespace"), str) else ""
                    raw_args = (
                        payload.get("input")
                        if ptype == "custom_tool_call" and "input" in payload
                        else payload.get("arguments")
                    )
                    args = _parse_args(raw_args)
                    raw_text = raw_args if isinstance(raw_args, str) else ""
                    for event_kind, name in self._classify(tool, namespace, args, raw_text, known_mcp or ()):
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
    def _extract_mcp_server(raw: str, known_mcp: Sequence[str] = ()) -> str:
        """Extract the MCP server name from ``mcp__<server>...``, preserving ``__`` inside known names."""
        rest = raw[5:]
        if not rest:
            return ""
        for alias in known_mcp:
            if rest == alias or rest.startswith(alias + "__"):
                return alias
        return rest.split("__", 1)[0]

    @classmethod
    def _classify(
        cls, tool: str, namespace: str, args: dict, raw_text: str = "", known_mcp: Sequence[str] = ()
    ) -> list[tuple[str, str]]:
        if namespace.startswith("mcp__"):
            server = cls._extract_mcp_server(namespace, known_mcp)
            if server and not server.startswith(MCP_APP_PREFIX):
                return [("mcp_server", server)]
            return []
        if tool.startswith("mcp__"):
            server = cls._extract_mcp_server(tool, known_mcp)
            if server and not server.startswith(MCP_APP_PREFIX):
                return [("mcp_server", server)]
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
            command = args.get("cmd") or args.get("command") or raw_text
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
        source: str = "",
        prefix: str = "",
    ) -> list[Item]:
        found: list[Item] = []
        for path in _iter_skill_files(folder):
            key = path_key(path)
            if key in seen_paths:
                continue
            seen_paths.add(key)
            if scope != "builtin" and (key in claude_paths or file_sha256(path) in claude_digests):
                shared_hits.append(path.parent.name)
            item = markdown_item("skill", prefix + path.parent.name, path, scope, self, source=source)
            if prefix:
                # Re-prefix any frontmatter name alias so plugin skills stay qualified as plugin:skill.
                item.aliases = tuple(a if a.startswith(prefix) else prefix + a for a in item.aliases)
            found.append(item)
        return found

    def _agents(self, folder: Path, scope: str, source: str = "") -> list[Item]:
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
                    source=source,
                    path=str(path),
                    always_loaded=bool(description),
                    size_bytes=file_size(path),
                    est_tokens=est_tokens(len(f"- {name}: {description}")) if description else 0,
                )
            )
        return found

    @staticmethod
    def _agents_from_config(config: dict, scope: str) -> list[Item]:
        found: list[Item] = []
        for name, entry in as_dict(config.get("agents")).items():
            meta = as_dict(entry)
            if not meta:
                continue
            description = str(meta.get("description") or "")
            found.append(
                Item(
                    kind="subagent",
                    name=str(name),
                    scope=scope,
                    always_loaded=bool(description),
                    est_tokens=est_tokens(len(f"- {name}: {description}")) if description else 0,
                )
            )
        return found

    def _mcp_from(self, container: dict, scope: str, source: str = "", bare_map: bool = False) -> list[Item]:
        found: list[Item] = []
        if isinstance(container.get("mcp_servers"), dict):
            servers = container["mcp_servers"]
        elif isinstance(container.get("mcpServers"), dict):
            servers = container["mcpServers"]
        elif bare_map:
            servers = {k: v for k, v in container.items() if isinstance(v, dict)}
        else:
            servers = {}
        for name, entry in servers.items():
            meta = as_dict(entry)
            enabled = not meta.get("disabled") and meta.get("enabled", True) is not False
            found.append(
                Item(
                    kind="mcp_server",
                    name=str(name),
                    scope=scope,
                    source=source,
                    enabled=enabled,
                    always_loaded=enabled,
                    aliases=(normalize_codex_mcp(str(name)),),
                )
            )
        return found

    def _plugins_cache(
        self,
        root: Path,
        config: dict,
        seen_paths: set[str],
        claude_paths: set[str],
        claude_digests: set[str],
        shared_hits: list[str],
    ) -> list[Item]:
        """Installed Codex plugins live under ``$CODEX_HOME/plugins/cache/<marketplace>/<plugin>/<version>/``."""
        cache = root / "plugins" / "cache"
        if not cache.is_dir():
            return []
        states = as_dict(config.get("plugins"))
        items: list[Item] = []
        for marketplace in sorted(p for p in cache.iterdir() if p.is_dir()):
            for plugin_dir in sorted(p for p in marketplace.iterdir() if p.is_dir()):
                versions = sorted((p for p in plugin_dir.iterdir() if p.is_dir()), key=_plugin_version_key)
                if not versions:
                    continue
                key = f"{plugin_dir.name}@{marketplace.name}"
                # Upstream loads plugins listed in config.toml; unconfigured cache entries are not active.
                if key not in states:
                    continue
                install = versions[-1]
                cfg = as_dict(states.get(key))
                active = cfg.get("enabled", True) is not False
                manifest = as_dict(read_json(install / ".codex-plugin" / "plugin.json", self))
                plugin_name = str(manifest.get("name") or plugin_dir.name)
                items.append(
                    Item(
                        kind="plugin",
                        name=key,
                        scope="user",
                        source=plugin_name,
                        path=str(install),
                        enabled=active,
                    )
                )
                if not active:
                    continue
                items += self._skills(
                    install / "skills",
                    "plugin",
                    seen_paths,
                    claude_paths,
                    claude_digests,
                    shared_hits,
                    source=plugin_name,
                    prefix=plugin_name + ":",
                )
                items += self._agents(install / "agents", "plugin", source=plugin_name)
                mcp_cfg = read_json(install / ".mcp.json", self)
                if isinstance(mcp_cfg, dict):
                    items += self._mcp_from(mcp_cfg, "plugin", source=plugin_name, bare_map=True)
                if isinstance(manifest.get("mcpServers"), dict):
                    items += self._mcp_from(manifest, "plugin", source=plugin_name)
                hooks_cfg = as_dict(read_json(install / "hooks" / "hooks.json", self))
                items += hook_items(hooks_cfg.get("hooks", hooks_cfg), "plugin", source=plugin_name)
                if isinstance(manifest.get("hooks"), dict):
                    items += hook_items(manifest["hooks"], "plugin", source=plugin_name)
        return items

    def _rules(self, folder: Path, scope: str, seen_rules: set[str]) -> list[Item]:
        override = folder / "AGENTS.override.md"
        # An empty AGENTS.override.md must not hide AGENTS.md.
        if override.is_file() and read_text(override, self).strip():
            return rules_item(override.name, override, scope, self, seen_rules)
        return rules_item("AGENTS.md", folder / "AGENTS.md", scope, self, seen_rules)

    def inventory(self) -> list[Item]:
        scan = self._scan_result
        items: list[Item] = []
        seen_paths: set[str] = set()
        seen_rules: set[str] = set()
        shared_hits: list[str] = []
        claude_paths, claude_digests = claude_skill_fingerprints(self.home, self.env)

        # User-installed items come before built-ins so user overrides win.
        for root in self.roots:
            config = as_dict(read_toml(root / "config.toml", self))
            items += self._skills(root / "skills", "user", seen_paths, claude_paths, claude_digests, shared_hits)
            items += self._agents(root / "agents", "user")
            items += self._agents_from_config(config, "user")
            items += self._mcp_from(config, "user")
            hooks = as_dict(read_json(root / "hooks.json", self))
            items += hook_items(hooks.get("hooks", hooks), "user")
            items += self._plugins_cache(root, config, seen_paths, claude_paths, claude_digests, shared_hits)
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
                config = as_dict(read_toml(config_dir / "config.toml", self))
                own += self._skills(
                    config_dir / "skills", "project", seen_paths, claude_paths, claude_digests, shared_hits
                )
                own += self._agents(config_dir / "agents", "project")
                own += self._agents_from_config(config, "project")
                own += self._mcp_from(config, "project")
                hooks = as_dict(read_json(config_dir / "hooks.json", self))
                own += hook_items(hooks.get("hooks", hooks), "project")
            own += self._skills(
                project / ".agents" / "skills", "project", seen_paths, claude_paths, claude_digests, shared_hits
            )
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
        if any(i.kind == "skill" for i in items):
            self.warn("skill use is inferred from <skill> blocks and tool calls referencing SKILL.md; other skill mentions may not be seen")
        if any(i.kind == "mcp_server" for i in items):
            self.warn("MCP tool definitions are not sized: their token cost is not in the estimate")
        return items
