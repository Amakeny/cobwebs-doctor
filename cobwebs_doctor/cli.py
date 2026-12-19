"""Command line entry point."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

from . import __version__, core, report_md, snapshot
from .adapters import REGISTRY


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
    parser.add_argument("--format", default="md,json", help="md, json or both (default: md,json)")
    parser.add_argument("--rare", type=positive, default=3, help="uses needed to count as used (default: 3)")
    parser.add_argument("--root", action="append", default=[], metavar="AGENT=PATH", help="override a data root")
    history = parser.add_mutually_exclusive_group()
    history.add_argument("--snapshot-dir", type=Path, help="where the snapshot history lives")
    history.add_argument("--no-snapshot", action="store_true", help="do not record this run")
    parser.add_argument("--show-paths", action="store_true", help="include file paths (home shown as ~)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def redact(data: dict, home: Path, show_paths: bool) -> dict:
    """Show the home directory as ~ everywhere, and drop paths unless asked for."""
    variants = {str(home), home.as_posix()}
    pattern = re.compile("|".join(re.escape(v) for v in sorted(variants, key=len, reverse=True)) + r"(?![\w.-])", re.I)

    def clean(text: str) -> str:
        return pattern.sub("~", text) if len(str(home)) > 1 else text

    for report in data["agents"].values():
        report["warnings"] = [clean(w) for w in report["warnings"]]
        for item in report["items"]:
            item["name"] = clean(item["name"])
            item["path"] = clean(item["path"]).replace("\\", "/") if show_paths and item["path"] else None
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

    formats = [f.strip() for f in args.format.split(",") if f.strip()]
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

    data = core.scan(adapters, days=args.days, rare=args.rare, now=now).to_dict()
    data = redact(data, home, args.show_paths)

    previous = snapshot.latest_before(folder, data["generated_at"][:10])
    changes = core.diff(previous, data) if previous else None
    if not args.no_snapshot:
        try:
            snapshot.write(data, folder)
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
