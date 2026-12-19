"""Tests for the separate built-in table and grace period (commit B)."""

import contextlib
import io
import json
import os
from datetime import timedelta
from pathlib import Path

from cobwebs_doctor import cli, core, report_md, snapshot
from cobwebs_doctor.adapters.base import Adapter
from cobwebs_doctor.model import Item

from tests.support import NOW, TempDirTest


class _DummyAdapter(Adapter):
    name = "dummy"
    usage_kinds = frozenset({"skill", "subagent", "mcp_server"})

    def __init__(self, items: list[Item], **kwargs) -> None:
        super().__init__(**kwargs)
        self._items = items

    def detect(self) -> bool:
        return True

    def inventory(self) -> list[Item]:
        return self._items

    def usage(self, since):
        return []

    def sessions(self, since):
        return []


def _touch_at(path: Path, when) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\n---\n", encoding="utf-8")
    ts = when.timestamp()
    os.utime(path, (ts, ts))
    return str(path)


class BuiltinTableTest(TempDirTest):
    def test_builtin_items_separated_from_cobwebs_but_kept_in_overhead(self):
        items = [
            Item("skill", "shipped", "builtin", always_loaded=True, est_tokens=40),
            Item("subagent", "shipped-agent", "builtin", always_loaded=True, est_tokens=30),
            Item("skill", "user-old", "user", always_loaded=True, est_tokens=20),
            Item("hook", "h", "user"),
        ]
        snap = core.scan([_DummyAdapter(items, home=self.tmp)], days=30, rare=3, now=NOW, grace_days=14)
        report = snap.agents["dummy"]
        self.assertEqual(report.counts["builtin"], 2)
        self.assertEqual(report.counts["unused"], 1)
        self.assertEqual(report.counts["unknown"], 1)
        self.assertEqual(
            report.counts["used"]
            + report.counts["rare"]
            + report.counts["unused"]
            + report.counts["new"]
            + report.counts["unknown"]
            + report.counts["builtin"]
            + report.counts["disabled"],
            report.counts["total"],
        )
        # Overhead still counts built-ins
        self.assertEqual(report.overhead["always_loaded"]["shared_tokens"], 90)

        md = report_md.render(snap.to_dict())
        cobwebs_part = md.split("## Cobwebs", 1)[1].split("## ", 1)[0]
        builtin_part = md.split("## Built-in", 1)[1].split("## ", 1)[0]
        self.assertIn("user-old", cobwebs_part)
        self.assertNotIn("shipped", cobwebs_part)
        self.assertIn("shipped", builtin_part)
        self.assertIn("shipped-agent", builtin_part)
        self.assertIn("Built-in", md)


class GracePeriodTest(TempDirTest):
    def test_mtime_and_grace_days_zero(self):
        fresh = _touch_at(self.tmp / "fresh" / "SKILL.md", NOW - timedelta(days=3))
        old = _touch_at(self.tmp / "old" / "SKILL.md", NOW - timedelta(days=20))
        items = [
            Item("skill", "fresh", "user", path=fresh),
            Item("skill", "old", "user", path=old),
            Item("mcp_server", "no-path-srv", "user"),
        ]
        snap = core.scan([_DummyAdapter(items, home=self.tmp)], days=30, rare=3, now=NOW, grace_days=14)
        verdicts = {i.name: i.verdict for i in snap.agents["dummy"].items}
        self.assertEqual(verdicts, {"fresh": "new", "old": "unused", "no-path-srv": "unused"})
        self.assertEqual(snap.agents["dummy"].counts["new"], 1)
        self.assertEqual(snap.agents["dummy"].counts["unused"], 2)

        md = report_md.render(snap.to_dict())
        cobwebs_part = md.split("## Cobwebs", 1)[1].split("## ", 1)[0]
        new_part = md.split("## New (grace period)", 1)[1].split("## ", 1)[0]
        self.assertNotIn("fresh", cobwebs_part)
        self.assertIn("fresh", new_part)
        self.assertIn("old", cobwebs_part)

        # grace_days=0 disables it completely
        snap_off = core.scan(
            [_DummyAdapter([Item("skill", "fresh", "user", path=fresh)], home=self.tmp)],
            days=30,
            rare=3,
            now=NOW,
            grace_days=0,
        )
        self.assertEqual(snap_off.agents["dummy"].items[0].verdict, "unused")
        self.assertIn("Grace period disabled.", report_md.render(snap_off.to_dict()))

    def test_snapshot_history_wins_when_older_than_mtime_and_covers_pathless_items(self):
        history = self.tmp / "snaps"
        old_day = (NOW - timedelta(days=20)).date().isoformat()
        recent_day = (NOW - timedelta(days=3)).date().isoformat()
        snapshot.write(
            {
                "schema_version": 1,
                "generated_at": f"{old_day}T10:00:00+00:00",
                "window_days": 30,
                "rare_threshold": 3,
                "agents": {
                    "dummy": {
                        "items": [
                            {"kind": "skill", "name": "project-1:edited", "project": "project-1", "verdict": "unused"},
                            {"kind": "mcp_server", "name": "old-srv", "project": "", "verdict": "unused"},
                        ]
                    }
                },
            },
            history,
        )
        snapshot.write(
            {
                "schema_version": 1,
                "generated_at": f"{recent_day}T10:00:00+00:00",
                "window_days": 30,
                "rare_threshold": 3,
                "agents": {"dummy": {"items": [{"kind": "mcp_server", "name": "new-srv", "project": "", "verdict": "new"}]}},
            },
            history,
        )
        (history / "snapshot-2026-01-25.json").write_text("bad json", encoding="utf-8")

        seen = snapshot.first_seen(history)
        edited = _touch_at(self.tmp / "edited" / "SKILL.md", NOW - timedelta(days=1))
        items = [
            Item("skill", "edited", "project", path=edited, project="project-1"),
            Item("mcp_server", "old-srv", "user"),
            Item("mcp_server", "new-srv", "user"),
        ]
        # Directly call assign_verdicts since project label is already set
        core.assign_verdicts(
            items,
            frozenset({"skill", "mcp_server"}),
            rare=3,
            grace_days=14,
            now=NOW,
            agent="dummy",
            first_seen=seen,
        )
        self.assertEqual({i.name: i.verdict for i in items}, {"edited": "unused", "old-srv": "unused", "new-srv": "new"})

    def test_cli_grace_days_flag_validation_and_diff(self):
        with self.assertRaises(SystemExit) as caught, contextlib.redirect_stderr(io.StringIO()):
            cli.main(["--grace-days", "-1", "--no-snapshot"], now=NOW, home=self.tmp)
        self.assertEqual(caught.exception.code, 2)

        root = self.copy_fixture("claude_code") / "root"
        out = self.tmp / "out"
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(
                ["--agents", "claude_code", "--root", f"claude_code={root}", "--grace-days", "0", "--out", str(out), "--no-snapshot"],
                now=NOW,
                home=self.tmp,
            )
        self.assertEqual(code, 0)
        data = json.loads((out / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(data["grace_days"], 0)
        self.assertEqual(data["agents"]["claude_code"]["counts"]["new"], 0)
        self.assertGreater(data["agents"]["claude_code"]["counts"]["builtin"], 0)

        old = {"agents": {"x": {"items": [{"kind": "skill", "name": "s", "verdict": "new"}]}}}
        new = {"agents": {"x": {"items": [{"kind": "skill", "name": "s", "verdict": "unused"}]}}}
        changes = core.diff(old, new)["agents"]["x"]["verdict_changes"]
        self.assertEqual(changes, [{"kind": "skill", "name": "s", "from": "new", "to": "unused"}])
