"""Adapter protocol, registry and the read-only helpers every adapter uses.

Call order: ``usage(since)`` and ``sessions(since)`` first, then ``inventory()``.
Adapters may use what they saw in the transcripts (for example which MCP servers
were connected) to complete the inventory.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Mapping, Sequence

from ..model import Item, SessionStat, UsageEvent

REGISTRY: dict[str, type["Adapter"]] = {}

MAX_TEXT_BYTES = 5_000_000
MCP_APP_PREFIX = "ccd_"  # tools internal to the desktop app, not user-installed


def register(cls: type["Adapter"]) -> type["Adapter"]:
    REGISTRY[cls.name] = cls
    return cls


class Adapter:
    name = ""
    experimental = False
    #: item kinds for which this agent leaves a usage signal
    usage_kinds: frozenset[str] = frozenset()
    #: environment variable that overrides the data root
    env_var = ""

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
            override = self.env.get(self.env_var, "") if self.env_var else ""
            parts = [p.strip() for p in override.split(",") if p.strip()]
            self.roots = [Path(p).expanduser() for p in parts] or self.default_roots()
        self._warnings: Counter[str] = Counter()

    def default_roots(self) -> list[Path]:
        return []

    def detect(self) -> bool:
        return any(root.is_dir() for root in self.roots)

    def inventory(self) -> list[Item]:
        raise NotImplementedError

    def usage(self, since: datetime) -> list[UsageEvent]:
        raise NotImplementedError

    def sessions(self, since: datetime) -> list[SessionStat]:
        raise NotImplementedError

    def warn(self, message: str) -> None:
        self._warnings[message] += 1

    @property
    def warnings(self) -> list[str]:
        return [m if n == 1 else f"{m} (x{n})" for m, n in self._warnings.items()]


# --- helpers ----------------------------------------------------------------


def _secret_name(path: Path) -> bool:
    if any(part.lower().startswith((".env", ".secrets")) for part in path.parts):
        return True
    name = path.name.lower()
    return (
        "credentials" in name
        or "oauth-tokens" in name
        or name.endswith((".credentials.json", "oauth-token", "oauth_creds.json", "oauth_token.json", "-tokens.json"))
        or name in {"auth.json", "credentials.json", "google_accounts.json", "token.json"}
    )


def is_secret_path(path: Path) -> bool:
    """True when the path, or what a link in it points to, looks like a secret store."""
    if _secret_name(path):
        return True
    try:
        return _secret_name(Path(os.path.realpath(path)))
    except (OSError, ValueError):
        return True


def read_text(path: Path, adapter: Adapter | None = None, limit: int = MAX_TEXT_BYTES) -> str:
    """Read a config file. Returns "" when missing, unreadable or secret."""
    if is_secret_path(path):
        return ""
    try:
        with open(path, "rb") as handle:
            return handle.read(limit).decode("utf-8", "replace").lstrip("\ufeff")
    except FileNotFoundError:
        return ""
    except OSError as error:
        if adapter:
            adapter.warn(f"cannot read {path.name}: {type(error).__name__}")
        return ""


def read_json(path: Path, adapter: Adapter | None = None, comments: bool = False):
    """Parse a JSON (or JSONC) file, or None."""
    text = read_text(path, adapter, limit=50_000_000)
    if not text.strip():
        return None
    if comments:
        text = strip_jsonc(text)
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        if adapter:
            adapter.warn(f"malformed JSON in {path.name}")
        return None


def as_dict(value) -> dict:
    """Config files are user-edited: anything that is not an object counts as empty."""
    return value if isinstance(value, dict) else {}


def strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments and trailing commas, leaving strings intact."""
    token = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/', re.S)
    text = token.sub(lambda m: m.group(0) if m.group(0).startswith('"') else "", text)
    trailing = re.compile(r'"(?:\\.|[^"\\])*"|,(?=\s*[}\]])', re.S)
    return trailing.sub(lambda m: m.group(0) if m.group(0).startswith('"') else "", text)


def _iter_jsonl_stream(handle, adapter: Adapter) -> Iterator[dict]:
    try:
        for line in handle:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                adapter.warn(f"{adapter.name}: skipped a malformed transcript line")
                continue
            if isinstance(record, dict):
                yield record
    except OSError as error:
        adapter.warn(f"error while reading a transcript: {type(error).__name__}")


def iter_jsonl(path: Path, adapter: Adapter) -> Iterator[dict]:
    """Yield the object records of a JSON Lines file, counting bad lines."""
    if is_secret_path(path):
        return
    try:
        handle = open(path, encoding="utf-8", errors="replace")
    except OSError as error:
        adapter.warn(f"cannot open a transcript: {type(error).__name__}")
        return
    with handle:
        yield from _iter_jsonl_stream(handle, adapter)


def iter_jsonl_zst(path: Path, adapter: Adapter) -> Iterator[dict]:
    """Yield the object records of a Zstandard-compressed JSONL file (Python >= 3.14)."""
    if is_secret_path(path):
        return
    try:
        from compression import zstd  # type: ignore[import-not-found]
    except ImportError:
        adapter.warn(f"{adapter.name}: skipped .jsonl.zst transcripts (compression.zstd requires Python 3.14+)")
        return
    try:
        with zstd.open(path, "rb") as raw:
            text = io.TextIOWrapper(raw, encoding="utf-8", errors="replace")
            yield from _iter_jsonl_stream(text, adapter)
    except Exception as error:  # ZstdError or OSError on corrupt/unreadable archives
        adapter.warn(f"cannot read a .jsonl.zst transcript: {type(error).__name__}")


def _strip_toml_comment(line: str) -> str:
    quote = None
    escaped = False
    for index, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if quote == '"' and ch == "\\":
            escaped = True
            continue
        if quote:
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch == "#":
            return line[:index]
    return line


def _split_toml_path(text: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    quote = None
    escaped = False
    for ch in text.strip():
        if escaped:
            current.append(ch)
            escaped = False
            continue
        if quote == '"' and ch == "\\":
            escaped = True
            continue
        if quote:
            if ch == quote:
                quote = None
            else:
                current.append(ch)
        elif ch in ('"', "'"):
            quote = ch
        elif ch == ".":
            part = "".join(current).strip()
            if part:
                parts.append(part)
            current = []
        else:
            current.append(ch)
    part = "".join(current).strip()
    if part:
        parts.append(part)
    return parts


def _split_top_level(text: str, sep: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    quote = None
    escaped = False
    depth = 0
    for ch in text:
        if escaped:
            current.append(ch)
            escaped = False
            continue
        if quote == '"' and ch == "\\":
            current.append(ch)
            escaped = True
            continue
        if quote:
            current.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
            current.append(ch)
        elif ch in "[{":
            depth += 1
            current.append(ch)
        elif ch in "]}":
            depth = max(0, depth - 1)
            current.append(ch)
        elif ch == sep and depth == 0:
            part = "".join(current).strip()
            if part:
                parts.append(part)
            current = []
        else:
            current.append(ch)
    part = "".join(current).strip()
    if part:
        parts.append(part)
    return parts


def _bracket_balance(text: str) -> int:
    """Net ``[`` minus ``]`` outside quoted strings."""
    quote = None
    escaped = False
    balance = 0
    for ch in text:
        if escaped:
            escaped = False
            continue
        if quote == '"' and ch == "\\":
            escaped = True
            continue
        if quote:
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch == "[":
            balance += 1
        elif ch == "]":
            balance -= 1
    return balance


def _has_unescaped_delim(text: str, delim: str, start: int = 0) -> bool:
    pos = start
    while pos <= len(text) - len(delim):
        idx = text.find(delim, pos)
        if idx == -1:
            return False
        if delim == '"""':
            slashes = 0
            k = idx - 1
            while k >= 0 and text[k] == "\\":
                slashes += 1
                k -= 1
            if slashes % 2 == 1:
                pos = idx + 1
                continue
        return True
    return False


def _parse_inline_table(raw: str) -> dict:
    inner = raw.strip()[1:-1].strip()
    result: dict = {}
    if not inner:
        return result
    for entry in _split_top_level(inner, ","):
        if "=" not in entry:
            raise ValueError("expected key = value in inline table")
        key_text, val_text = entry.split("=", 1)
        keys = _split_toml_path(key_text)
        target = result
        for key in keys[:-1]:
            node = target.get(key)
            if not isinstance(node, dict):
                node = {}
                target[key] = node
            target = node
        if keys:
            target[keys[-1]] = _parse_toml_scalar(val_text)
    return result


def _parse_toml_scalar(raw: str):
    value = raw.strip()
    if not value:
        return ""
    if value.startswith(('"""', "'''")):
        delim = value[:3]
        if len(value) >= 6 and value.endswith(delim) and _has_unescaped_delim(value, delim, len(value) - 3):
            inner = value[3:-3]
            if delim == '"""':
                inner = inner.replace(r'\"', '"').replace(r"\\", "\\")
            return inner
        return value[3:]
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            return json.loads(value)
        except ValueError:
            return value[1:-1]
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1]
    if value.startswith("{") and value.endswith("}"):
        return _parse_inline_table(value)
    low = value.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if re.fullmatch(r"[+-]?\d+", value.replace("_", "")):
        return int(value.replace("_", ""))
    return value


def _parse_toml_minimal(text: str) -> dict:
    """Small stdlib TOML fallback for Python 3.10 (tables, inline tables, strings, bools, ints).

    Array-of-tables (``[[...]]``) entries are skipped so their keys cannot leak
    into the preceding ``[table]``.
    """
    root: dict = {}
    table: dict | None = root
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        stripped = _strip_toml_comment(lines[index]).strip()
        index += 1
        if not stripped:
            continue
        if stripped.startswith("[[") and stripped.endswith("]]"):
            table = None  # skip [[array_of_tables]] body until next [table]
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            keys = _split_toml_path(stripped[1:-1])
            if not keys:
                continue
            table = root
            for key in keys:
                node = table.get(key)
                if not isinstance(node, dict):
                    node = {}
                    table[key] = node
                table = node
            continue
        if "=" not in stripped:
            raise ValueError("expected key = value")
        key_text, raw = stripped.split("=", 1)
        value_text = raw.strip()
        if value_text.startswith(('"""', "'''")):
            delim = value_text[:3]
            if not _has_unescaped_delim(value_text, delim, 3):
                chunks = [value_text]
                while index < len(lines):
                    nxt = lines[index]
                    index += 1
                    chunks.append(nxt)
                    if _has_unescaped_delim(nxt, delim):
                        break
                value_text = "\n".join(chunks)
        elif value_text.startswith("[") and _bracket_balance(value_text) > 0:
            depth = _bracket_balance(value_text)
            chunks = [value_text]
            while index < len(lines) and depth > 0:
                nxt = _strip_toml_comment(lines[index]).strip()
                index += 1
                depth += _bracket_balance(nxt)
                chunks.append(nxt)
            value_text = " ".join(chunks)
        if table is None:
            continue
        keys = _split_toml_path(key_text)
        if not keys:
            continue
        target = table
        for key in keys[:-1]:
            node = target.get(key)
            if not isinstance(node, dict):
                node = {}
                target[key] = node
            target = node
        target[keys[-1]] = _parse_toml_scalar(value_text)
    return root


def read_toml(path: Path, adapter: Adapter | None = None) -> dict | None:
    """Parse a TOML file using ``tomllib`` (3.11+) or a minimal 3.10 fallback."""
    text = read_text(path, adapter)
    if not text.strip():
        return None
    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        try:
            return _parse_toml_minimal(text)
        except ValueError:
            if adapter:
                adapter.warn(f"malformed TOML in {path.name}")
            return None
    try:
        return tomllib.loads(text)
    except ValueError:
        if adapter:
            adapter.warn(f"malformed TOML in {path.name}")
        return None


#: marks a project known only by an agent's encoded folder name, not by its path
ENCODED = "encoded:"


def is_within(path: Path, folder: Path) -> bool:
    """True when ``path``, with links resolved, lies in ``folder``."""
    inner, outer = path_key(path), path_key(folder)
    return inner == outer or inner.startswith(outer.rstrip("/\\") + os.sep)


def token_count(value) -> int:
    """A token count from a transcript; anything that is not a plain number is 0."""
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def env_flag(env: Mapping[str, str], name: str) -> bool:
    return env.get(name, "").strip().lower() not in ("", "0", "false", "no", "off")


def open_sqlite_readonly(path: Path) -> sqlite3.Connection:
    """Open a SQLite database so that nothing can be written to it.

    For a live database in WAL mode, SQLite may still need to create its
    ``-shm`` sidecar; in a folder without write access opening can then fail,
    which callers report as a warning.
    """
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    connection.execute("PRAGMA query_only = ON")
    return connection


def parse_time(value) -> datetime | None:
    """ISO 8601 string or Unix time (seconds or milliseconds) to aware UTC."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str) or not value:
        return None
    text = value.replace("Z", "+00:00")
    # Python 3.10 accepts exactly 3 or 6 fraction digits.
    text = re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), text, count=1)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def mtime_since(path: Path, since: datetime) -> bool:
    try:
        return path.stat().st_mtime >= since.timestamp()
    except OSError:
        return False


def file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def est_tokens(chars: int) -> int:
    return math.ceil(chars / 4) if chars > 0 else 0


def frontmatter(path: Path, adapter: Adapter | None = None) -> dict[str, str]:
    """Top-level keys of a YAML front matter block (enough for name/description)."""
    text = read_text(path, adapter, limit=16_000)
    match = re.match(r"---\r?\n(.*?)\r?\n---", text, re.S)
    if not match:
        return {}
    result: dict[str, str] = {}
    key = None
    for line in match.group(1).splitlines():
        if not line.strip():
            continue
        top = re.match(r"^([\w-]+):\s*(.*)$", line)
        if top:
            key, value = top.group(1), top.group(2).strip()
            result[key] = "" if value in (">", "|", ">-", "|-") else value.strip("\"'")
        elif key and line.startswith((" ", "\t")):
            result[key] = (result[key] + " " + line.strip()).strip()
    return result


def path_key(path: Path) -> str:
    return os.path.normcase(os.path.realpath(path))


def add_project(projects: dict[str, Path], raw) -> None:
    """Remember a project folder that an agent has worked in, if it still exists."""
    if not isinstance(raw, str) or raw.startswith(("\\\\", "//")):
        return  # a network share: checking it would touch the network
    path = Path(raw)
    try:
        if path.is_absolute() and path.is_dir():
            projects.setdefault(path_key(path), path)
    except (OSError, ValueError):
        return


def markdown_item(
    kind: str, name: str, path: Path, scope: str, adapter: Adapter, source: str = "", listed: bool = True
) -> Item:
    """A skill, agent or command file whose name and description are listed to the model."""
    meta = frontmatter(path, adapter)
    listed = listed and meta.get("disable-model-invocation", "").lower() != "true"
    aliases = (meta["name"],) if meta.get("name") and meta["name"] != name else ()
    return Item(
        kind=kind,
        name=name,
        scope=scope,
        source=source,
        path=str(path),
        always_loaded=listed,
        size_bytes=file_size(path),
        est_tokens=est_tokens(len(f"- {name}: {meta.get('description', '')}")) if listed else 0,
        aliases=aliases,
    )


def rules_item(name: str, path: Path, scope: str, adapter: Adapter, seen: set[str]) -> list[Item]:
    """An instruction file, once: the same content reached twice is skipped."""
    text = read_text(path, adapter) if path.is_file() else ""
    if not text or text in seen:
        return []
    seen.add(text)
    return [
        Item(
            kind="rules_file",
            name=name,
            scope=scope,
            path=str(path),
            always_loaded=True,
            size_bytes=file_size(path),
            est_tokens=est_tokens(len(text)),
        )
    ]


def normalize_mcp(name: str) -> str:
    """The form of a server name as it appears inside a tool name."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)


HOOK_SCRIPT = re.compile(r"[^\s\"'/\\]+\.(?:py|sh|js|mjs|cjs|ts|ps1|cmd|bat|rb|vbs)\b", re.I)


def hook_items(hooks, scope: str, source: str = "") -> list[Item]:
    """Extract hook items (event, matcher, script basename) without keeping command lines."""
    found: list[Item] = []
    for event, groups in as_dict(hooks).items():
        for group in groups if isinstance(groups, list) else []:
            if not isinstance(group, dict):
                continue
            entries = group.get("hooks")
            for hook in entries if isinstance(entries, list) else []:
                if not isinstance(hook, dict):
                    continue
                scripts = HOOK_SCRIPT.findall(str(hook.get("command") or ""))
                label = scripts[-1] if scripts else str(hook.get("type") or "command")
                matcher = str(group.get("matcher") or "*")
                name = f"{event}[{matcher}] {label}"
                if source:
                    name = f"{source}: {name}"
                found.append(Item(kind="hook", name=name, scope=scope, source=source))
    return found


def file_sha256(path: Path) -> str:
    """SHA-256 hex digest of a non-secret file, or '' when unreadable."""
    if is_secret_path(path):
        return ""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def claude_skill_fingerprints(home: Path, env: Mapping[str, str]) -> tuple[set[str], set[str]]:
    """Resolved paths and SHA-256 digests of Claude Code user skills (for dedup notices)."""
    roots = [home / ".claude"]
    override = env.get("CLAUDE_CONFIG_DIR", "")
    for part in (p.strip() for p in override.split(",") if p.strip()):
        roots.append(Path(part).expanduser())
    paths: set[str] = set()
    digests: set[str] = set()
    for root in roots:
        folder = root / "skills"
        if not folder.is_dir():
            continue
        for skill in folder.glob("*/SKILL.md"):
            if skill.parent.name.startswith(".") or is_secret_path(skill):
                continue
            paths.add(path_key(skill))
            digest = file_sha256(skill)
            if digest:
                digests.add(digest)
    return paths, digests
