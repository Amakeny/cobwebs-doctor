"""Command line entry point."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, core, report_md, snapshot
from .adapters import REGISTRY
from .labels import ProjectLabels


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cobwebs-doctor",
        description="Report which parts of your AI coding agent setup are installed but never or rarely used. "
        "Reads local files only: no network, no model calls.",
    )
    parser.add_argument("command", nargs="?", choices=("scan", "diff"), default="scan")
    parser.add_argument("--days", type=positive, default=30, help="usage window (default: 30)")
    parser.add_argument("--agents", help=f"comma separated, from: {', '.join(sorted(REGISTRY))} (default: all found)")
    parser.add_argument("--out", type=Path, help="write report.md / report.json here (default: print to stdout)")
    parser.add_argument(
        "--format",
        help="md, json or md,json (default: both). Without --out only one is printed: Markdown, unless json alone",
    )
    parser.add_argument("--rare", type=positive, default=3, help="uses needed to count as used (default: 3)")
    parser.add_argument(
        "--grace-days",
        type=non_negative,
        default=14,
        help="days before an unused item counts as a cobweb (default: 14, 0 disables)",
    )
    parser.add_argument("--root", action="append", default=[], metavar="AGENT=PATH", help="override a data root")
    history = parser.add_mutually_exclusive_group()
    history.add_argument("--snapshot-dir", type=Path, help="where the snapshot history lives")
    history.add_argument("--no-snapshot", action="store_true", help="do not record this run")
    parser.add_argument(
        "--show-paths", action="store_true", help="include file paths and project folders (home shown as ~)"
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def non_negative(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return value


UUID = re.compile(r"(?<![0-9a-f])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![0-9a-f])", re.I)
#: absolute paths: quoted ones up to the closing quote, bare ones up to the end of the text
QUOTED_PATH = re.compile(r"""(['"])(?:file:|[A-Za-z]:[\\/]|\\\\|/)(?:(?!\1).)*\1""")
BARE_PATH = re.compile(
    r"""(?:file:/+|(?<![A-Za-z0-9])[A-Za-z]:[\\/]|\\\\(?=\w)|(?<![\w.~<>:/\\-])/(?=[\w.@-]+/))[^'"<>|\n]*"""
)
#: paths under home name project folders too; item names keep "~/CLAUDE.md", other text does not
HOME_RELATIVE = re.compile(r"""~[\\/]+[^'"<>|\n]*""")
#: Claude Code's encoded project folder names, such as C--work-app or -home-me-app
SLUG = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]--[A-Za-z0-9][A-Za-z0-9._-]*"
    r"|(?<![\w.~-])-(?:home|Users|root|srv|opt|var|mnt|tmp|private|media|workspaces?)-[\w.-]+"
)
RELATIVE = re.compile(r"""(?<![\w.])\.\.?[\\/][^'"<>|\n]*""")


#: a folder prefix on a skill name, up to the colon
NESTED = re.compile(r"^[^:]*[\\/][^:]*:")
#: any folder prefix, for names that are not installed files
FOLDER = re.compile(r"^.*[\\/](?=[^\\/]+$)")


def home_pattern(home: Path) -> re.Pattern | None:
    """Every spelling of the home directory that can turn up in a file or message."""
    plain = str(home)
    if len(plain) <= 1:
        return None
    variants = {plain, home.as_posix(), plain.replace("\\", "\\\\"), re.sub(r"[^A-Za-z0-9]", "-", plain)}
    if home.is_absolute():
        variants.add(home.as_uri())
    joined = "|".join(re.escape(v) for v in sorted(variants, key=len, reverse=True))
    return re.compile(f"(?:{joined})(?![A-Za-z0-9_])", re.I)


def encoded_under_home(home: Path) -> re.Pattern | None:
    """An encoded folder name below home. It must be masked whole, before home becomes ``~``."""
    plain = str(home)
    if len(plain) <= 1:
        return None
    return re.compile(re.escape(re.sub(r"[^A-Za-z0-9]", "-", plain)) + r"-[A-Za-z0-9._-]+", re.I)


#: conventional sub-folders whose names are safe to show in rules_file names
CONVENTIONAL_RULE_DIRS = frozenset({".claude", ".codex", ".gemini", ".opencode", ".agent", ".agents", "rules"})


def _mask_rule_subfolders(name: str) -> str:
    """Hash non-conventional sub-folder names inside a rules_file name (e.g. project-1/client/brief.md)."""
    prefix = ""
    rest = name
    project_match = re.match(r"^(project-\d+/|~/)", rest)
    if project_match:
        prefix = project_match.group(1)
        rest = rest[len(prefix) :]
    elif ":" in rest:
        colon = rest.index(":") + 1
        prefix = rest[:colon]
        rest = rest[colon:]
    parts = re.split(r"[/\\]+", rest)
    if len(parts) <= 1:
        return name
    masked = [p if p.lower() in CONVENTIONAL_RULE_DIRS else _folder_hash(p) for p in parts[:-1]]
    return prefix + "/".join([*masked, parts[-1]])


def _folder_hash(match: re.Match | str) -> str:
    text = match if isinstance(match, str) else match.group(0)
    return "dir-" + hashlib.sha256(text.rstrip(":/\\").encode()).hexdigest()[:6]


def redact(data: dict, home: Path, show_paths: bool) -> dict:
    """Make the snapshot safe to share: home as ~, and no paths or account ids unless asked for."""
    pattern = home_pattern(home)
    below = encoded_under_home(home)

    def clean(text: str, is_name: bool = False) -> str:
        if not show_paths:  # whole paths and folder names first: replacing home would cut them in two
            text = QUOTED_PATH.sub("<path>", text)
            text = BARE_PATH.sub("<path>", text)
            if below:
                text = below.sub("<path>", text)
            text = SLUG.sub("<path>", text)
        if pattern:
            text = pattern.sub("~", text)
        text = UUID.sub(lambda m: "connector-" + hashlib.sha256(m.group(0).lower().encode()).hexdigest()[:6], text)
        if not show_paths and not is_name:
            text = HOME_RELATIVE.sub("<path>", text)
            text = RELATIVE.sub("<path>", text)
        return text

    def clean_name(kind: str, name: str, installed: bool) -> str:
        if not installed:  # a path is masked whole, before its last part could pass for a name
            name = clean(name)
        # Claude Code prefixes a skill found in a sub-folder of a project with that folder: apps/web:deploy
        if not show_paths and kind in ("skill", "command", "subagent"):
            name = NESTED.sub(lambda m: _folder_hash(m) + ":", name)
            if not installed:
                name = FOLDER.sub(lambda m: _folder_hash(m) + "/", name)
        elif not show_paths and kind == "rules_file":
            name = _mask_rule_subfolders(name)
        return clean(name, is_name=True)

    for report in data["agents"].values():
        report["warnings"] = [clean(w) for w in report["warnings"]]
        for entry in report.get("unmatched_usage", []):
            entry["name"] = clean_name(entry["kind"], entry["name"], installed=False)
        for item in report["items"]:
            on_disk = item.get("scope") not in ("builtin", "session")
            item["name"] = clean_name(item["kind"], item["name"], installed=on_disk)
            item["source"] = clean(item.get("source", ""))
            item["aliases"] = [clean(a) for a in item.get("aliases", []) if not UUID.search(a)]
            path = item.get("path")
            item["path"] = clean(path).replace("\\", "/") if show_paths and path else None
    folders = data.get("projects", {})
    data["projects"] = {k: clean(v, is_name=True).replace("\\", "/") for k, v in folders.items()} if show_paths else {}
    return data


def parse_roots(values: list[str], parser: argparse.ArgumentParser) -> dict[str, list[Path]]:
    roots: dict[str, list[Path]] = {}
    for value in values:
        agent, _, path = value.partition("=")
        if agent not in REGISTRY or not path:
            parser.error(f"--root expects AGENT=PATH with AGENT in {', '.join(sorted(REGISTRY))}: {value!r}")
        roots.setdefault(agent, []).append(Path(path))
    return roots


def main(argv: list[str] | None = None, now: datetime | None = None, home: Path | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args(argv)

    chosen = "md,json" if args.format is None else args.format
    formats = [f.strip() for f in chosen.split(",") if f.strip()]
    if not formats or set(formats) - {"md", "json"}:
        parser.error("--format takes md, json or md,json")
    folder = args.snapshot_dir or snapshot.default_dir()

    if args.command == "diff":
        return show_diff(folder)

    roots = parse_roots(args.root, parser)
    wanted = [a.strip() for a in args.agents.split(",") if a.strip()] if args.agents else []
    unknown = set(wanted) - set(REGISTRY)
    if unknown:
        parser.error(f"unknown agent: {', '.join(sorted(unknown))} (known: {', '.join(sorted(REGISTRY))})")

    home = home or Path.home()
    adapters = []
    for name in wanted or REGISTRY:
        adapter = REGISTRY[name](roots=roots.get(name), home=home)
        if adapter.detect():
            adapters.append(adapter)
        elif wanted or name in roots:
            print(f"warning: {name}: no data directory found, skipped", file=sys.stderr)

    labels = ProjectLabels(snapshot.load_labels(folder))
    run_now = now or datetime.now(timezone.utc)
    if args.grace_days > 0:
        first_seen, baselines, baseline_new = snapshot.history_index(folder, now=run_now)
    else:
        first_seen, baselines, baseline_new = {}, {}, set()

    def history_name(kind: str, name: str, scope: str) -> str:
        # Match redacted snapshot names (e.g. UUID connectors, nested skill folder prefixes).
        dummy = {
            "agents": {
                "_": {
                    "warnings": [],
                    "unmatched_usage": [],
                    "items": [{"kind": kind, "name": name, "scope": scope, "source": "", "aliases": [], "path": None}],
                }
            },
            "projects": {},
        }
        return redact(dummy, home, show_paths=False)["agents"]["_"]["items"][0]["name"]

    result = core.scan(
        adapters,
        days=args.days,
        rare=args.rare,
        now=run_now,
        labels=labels,
        grace_days=args.grace_days,
        first_seen=first_seen,
        baselines=baselines,
        history_name=history_name,
        baseline_new=baseline_new,
    )
    result.projects = dict(sorted(labels.folders.items()))
    data = redact(result.to_dict(), home, args.show_paths)

    previous = snapshot.latest_before(folder, data["generated_at"][:10])
    changes = core.diff(previous, data) if previous else None
    if not args.no_snapshot:
        try:
            snapshot.write(data, folder)
            snapshot.save_labels(folder, labels.known)
        except OSError as error:
            print(f"warning: snapshot not written: {error}", file=sys.stderr)

    markdown = report_md.render(data, changes)
    document = json.dumps(data, ensure_ascii=False, indent=1)
    if args.out:
        try:
            args.out.mkdir(parents=True, exist_ok=True)
            for fmt, text in (("md", markdown), ("json", document)):
                if fmt in formats:
                    target = args.out / f"report.{fmt}"
                    target.write_text(text, encoding="utf-8", newline="\n")
                    print(f"wrote {target}")
        except OSError as error:
            parser.error(f"cannot write to --out: {error}")
    else:
        if args.format is not None and len(set(formats)) > 1:
            print("warning: only Markdown is printed; use --out to get both formats", file=sys.stderr)
        print(markdown if "md" in formats else document)
    return 0


def show_diff(folder: Path) -> int:
    """Compare the two newest snapshots."""
    snapshots = [data for data in (snapshot.load(p) for p in snapshot.history(folder)[-2:]) if data]
    if len(snapshots) < 2:
        print("Need two snapshots to compare; run a scan on two different days first.")
        return 0
    print("\n".join(report_md.render_changes(core.diff(*snapshots))))
    return 0
