"""Data model shared by the adapters, the core and the reports."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime

SCHEMA_VERSION = 1

KINDS = (
    "skill",
    "subagent",
    "command",
    "mcp_server",
    "hook",
    "plugin",
    "rules_file",
    "memory_file",
)

VERDICTS = ("used", "rare", "unused", "new", "unknown")


@dataclass
class Item:
    """One installed thing.

    ``size_bytes`` is the size of the file(s) on disk. ``est_tokens`` is the
    estimated cost (characters / 4) of the part that is loaded into every
    session: 0 when the item is not always loaded.
    """

    kind: str
    name: str
    scope: str  # user | project | plugin | builtin | session
    path: str | None = None
    always_loaded: bool = False
    size_bytes: int = 0
    est_tokens: int = 0
    enabled: bool = True
    source: str = ""  # plugin name, when the item ships in a plugin
    aliases: tuple[str, ...] = ()  # other names that transcripts use for this item
    #: folder of the project the item belongs to; replaced by an anonymous label before output
    project: str = ""
    uses: int = 0
    last_used: str | None = None
    verdict: str = "unknown"


@dataclass
class UsageEvent:
    kind: str
    name: str
    timestamp: datetime
    session_id: str
    project: str = ""  # folder the session ran in, when the agent records it


@dataclass
class SessionStat:
    session_id: str
    start: datetime
    startup_tokens_measured: int | None = None
    compactions: int = 0
    is_subagent: bool = False
    is_headless: bool = False


@dataclass
class AgentReport:
    agent: str
    experimental: bool = False
    sessions: dict = field(default_factory=dict)
    overhead: dict = field(default_factory=dict)
    counts: dict = field(default_factory=dict)
    items: list[Item] = field(default_factory=list)
    unmatched_usage: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class Snapshot:
    generated_at: str
    window_days: int
    rare_threshold: int
    grace_days: int = 14
    agents: dict[str, AgentReport] = field(default_factory=dict)
    projects: dict[str, str] = field(default_factory=dict)  # label to folder, only with --show-paths
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict:
        data = asdict(self)
        for report in data["agents"].values():
            for item in report["items"]:
                item["aliases"] = list(item["aliases"])
        return data
