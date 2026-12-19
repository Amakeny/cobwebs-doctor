"""Adapter protocol, registry and the read-only helpers every adapter uses.

Call order: ``usage(since)`` and ``sessions(since)`` first, then ``inventory()``.
Adapters may use what they saw in the transcripts (for example which MCP servers
were connected) to complete the inventory.
"""

from __future__ import annotations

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
    return name.endswith((".credentials.json", "oauth-token")) or name in {"auth.json", "credentials.json"}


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
