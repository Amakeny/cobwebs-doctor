"""Tests for the separate built-in table and grace period (commit B + M3 fixes)."""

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
        recent = _touch_at(self.tmp / "builtin" / "SKILL.md", NOW - timedelta(days=1))
        items = [
            Item("skill", "shipped", "builtin", path=recent, always_loaded=True, est_tokens=40),
            Item("subagent", "shipped-agent", "builtin", always_loaded=True, est_tokens=30),
            Item("skill", "user-old", "user", always_loaded=True, est_tokens=20),
            Item("hook", "h", "user"),
        ]
        snap = core.scan([_DummyAdapter(items, home=self.tmp)], days=30, rare=3, now=NOW, grace_days=14)
        report = snap.agents["dummy"]
        # Built-in must stay "unused", never "new", even with a fresh mtime
        self.assertEqual(next(i for i in report.items if i.name == "shipped").verdict, "unused")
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


class GracePeriodTest(TempDirTest):
    def test_mtime_and_grace_days_zero(self):
        fresh = _touch_at(self.tmp / "fresh" / "SKILL.md", NOW - timedelta(days=3))
        old = _touch_at(self.tmp / "old" / "SKILL.md", NOW - timedelta(days=20))
        items = [
            Item("skill", "fresh", "user", path=fresh),
            Item("skill", "old", "user", path=old),
            Item("mcp_server", "no-path-srv", "user"),
        ]
        # Default grace_days must be 14
        snap = core.scan([_DummyAdapter(items, home=self.tmp)], days=30, rare=3, now=NOW)
        self.assertEqual(snap.grace_days, 14)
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

    def test_baseline_and_future_snapshots(self):
        history = self.tmp / "snaps"
        baseline_day = (NOW - timedelta(days=20)).date().isoformat()
        added_day = (NOW - timedelta(days=3)).date().isoformat()
        future_day = (NOW + timedelta(days=5)).date().isoformat()
        # Baseline snapshot (20 days ago)
        snapshot.write(
            {
                "schema_version": 1,
                "generated_at": f"{baseline_day}T10:00:00+00:00",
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
        # Later snapshot (3 days ago)
        snapshot.write(
            {
                "schema_version": 1,
                "generated_at": f"{added_day}T10:00:00+00:00",
                "window_days": 30,
                "rare_threshold": 3,
                "agents": {
                    "dummy": {
                        "items": [
                            {"kind": "mcp_server", "name": "old-srv", "project": "", "verdict": "unused"},
                            {"kind": "mcp_server", "name": "added-srv", "project": "", "verdict": "new"},
                        ]
                    }
                },
            },
            history,
        )
        # Future snapshot must be ignored
        snapshot.write(
            {
                "schema_version": 1,
                "generated_at": f"{future_day}T10:00:00+00:00",
                "window_days": 30,
                "rare_threshold": 3,
                "agents": {"dummy": {"items": [{"kind": "mcp_server", "name": "future-srv", "project": "", "verdict": "unused"}]}},
            },
            history,
        )
        (history / "snapshot-2026-01-25.json").write_text("bad json", encoding="utf-8")

        seen, baselines, baseline_new = snapshot.history_index(history, now=NOW)
        self.assertNotIn(("dummy", "mcp_server", "future-srv", ""), seen)
        # Earliest snapshot beats latest snapshot for old-srv
        self.assertEqual(seen[("dummy", "mcp_server", "old-srv", "")].date().isoformat(), baseline_day)

        edited = _touch_at(self.tmp / "edited" / "SKILL.md", NOW - timedelta(days=1))
        # G08: file with 20-day-old mtime beats a 3-day-old post-baseline snapshot
        old_mtime_file = _touch_at(self.tmp / "old-mtime" / "SKILL.md", NOW - timedelta(days=20))
        seen[("dummy", "skill", "old-mtime", "")] = NOW - timedelta(days=3)
        # G08: post-baseline snapshot 20 days ago beats a 1-day-old mtime
        recent_edit_post = _touch_at(self.tmp / "post-edited" / "SKILL.md", NOW - timedelta(days=1))
        seen[("dummy", "skill", "post-edited", "")] = NOW - timedelta(days=18)
        items = [
            Item("skill", "edited", "project", path=edited, project="project-1"),
            Item("skill", "old-mtime", "user", path=old_mtime_file),
            Item("skill", "post-edited", "user", path=recent_edit_post),
            Item("mcp_server", "old-srv", "user"),
            Item("mcp_server", "added-srv", "user"),
            Item("mcp_server", "brand-new-srv", "user"),
        ]
        core.assign_verdicts(
            items,
            frozenset({"skill", "mcp_server"}),
            rare=3,
            grace_days=14,
            now=NOW,
            agent="dummy",
            first_seen=seen,
            baselines=baselines,
            baseline_new=baseline_new,
        )
        self.assertEqual(
            {i.name: i.verdict for i in items},
            {
                "edited": "unused",  # in baseline, edited later
                "old-mtime": "unused",  # G08: old mtime beats recent post-baseline snapshot
                "post-edited": "unused",  # G08: older post-baseline snapshot beats recent mtime
                "old-srv": "unused",  # in baseline (not overridden by 3-day-old snapshot)
                "added-srv": "new",  # first appeared after baseline, 3 days ago
                "brand-new-srv": "new",  # absent from history while baseline exists
            },
        )

    def test_baseline_pre_mtime_and_same_day_rerun_and_edit_fresh_m1_m2_g04(self):
        # Covers G04 (pre-baseline mtime stays new), m1 (same-day rerun keeps first_run_at), m2 (edit keeps fresh skill new)
        root = self.tmp / "codex-m1m2"
        cfg = root / "config.toml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text('[mcp_servers.old_srv]\ncommand = "npx"\n', encoding="utf-8")
        fresh_skill = Path(_touch_at(root / "skills" / "fresh" / "SKILL.md", NOW - timedelta(days=2)))
        history = self.tmp / "hist-m1m2"

        def run(when) -> dict:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = cli.main(
                    ["--agents", "codex", "--root", f"codex={root}", "--snapshot-dir", str(history), "--format", "json"],
                    now=when,
                    home=self.tmp / "eh-m1m2",
                )
            self.assertEqual(code, 0)
            return {i["name"]: i["verdict"] for i in json.loads(out.getvalue())["agents"]["codex"]["items"]}

        # Run 1 (baseline): old_srv unused, fresh new
        r1 = run(NOW)
        self.assertEqual((r1["old_srv"], r1["fresh"]), ("unused", "new"))
        # Run 2 (same day, +5 min): add added_srv -> new, old_srv stays unused, fresh stays new (G04)
        cfg.write_text('[mcp_servers.old_srv]\ncommand = "npx"\n\n[mcp_servers.added_srv]\ncommand = "npx"\n', encoding="utf-8")
        r2 = run(NOW + timedelta(minutes=5))
        self.assertEqual((r2["old_srv"], r2["fresh"], r2["added_srv"]), ("unused", "new", "new"))
        # m2: editing fresh skill after baseline must keep it "new" until grace expires
        ts_after = (NOW + timedelta(days=1)).timestamp()
        os.utime(fresh_skill, (ts_after, ts_after))
        r3 = run(NOW + timedelta(days=2))
        self.assertEqual(r3["fresh"], "new")
        # m1: after 15 days from baseline, added_srv (added on run 2) expires to unused
        r4 = run(NOW + timedelta(days=15))
        self.assertEqual((r4["old_srv"], r4["fresh"], r4["added_srv"]), ("unused", "unused", "unused"))

    def test_first_run_at_preserved_and_used_by_history_index_m4(self):
        # M4: directly pins both halves of first_run_at (snapshot.write + snapshot.history_index)
        history = self.tmp / "hist-first-run"
        day = NOW.date().isoformat()
        t1 = NOW.isoformat(timespec="seconds")
        t2 = (NOW + timedelta(hours=3)).isoformat(timespec="seconds")
        snapshot.write(
            {"schema_version": 1, "generated_at": t1, "window_days": 30, "rare_threshold": 3, "agents": {"a": {"items": []}}},
            history,
        )
        path = snapshot.write(
            {"schema_version": 1, "generated_at": t2, "window_days": 30, "rare_threshold": 3, "agents": {"a": {"items": []}}},
            history,
        )
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["generated_at"], t2)
        self.assertEqual(saved["first_run_at"], t1)
        _seen, baselines, _bn = snapshot.history_index(history, now=NOW + timedelta(hours=4))
        self.assertEqual(baselines["a"], NOW)
        self.assertEqual(path.name, f"snapshot-{day}.json")

        # G04: pre-baseline file mtime stays "new" even when baseline_new is empty
        pre = _touch_at(self.tmp / "pre" / "SKILL.md", NOW - timedelta(days=2))
        item = Item("skill", "pre", "user", path=pre)
        core.assign_verdicts(
            [item],
            frozenset({"skill"}),
            rare=3,
            grace_days=14,
            now=NOW + timedelta(days=1),
            agent="a",
            first_seen={("a", "skill", "pre", ""): NOW},
            baselines={"a": NOW},
            baseline_new=set(),
        )
        self.assertEqual(item.verdict, "new")

    def test_redacted_uuid_server_matches_baseline_g09(self):
        # G09 / M2: a UUID-named MCP server is stored redacted as connector-<hash>
        uuid_srv = "00000000-0000-4000-8000-000000009999"
        root = self.tmp / "codex-uuid"
        cfg = root / "config.toml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(f'[mcp_servers."{uuid_srv}"]\ncommand = "npx"\n', encoding="utf-8")
        history = self.tmp / "hist-uuid"

        def run(when) -> dict:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = cli.main(
                    ["--agents", "codex", "--root", f"codex={root}", "--snapshot-dir", str(history), "--format", "json"],
                    now=when,
                    home=self.tmp / "eh-uuid",
                )
            self.assertEqual(code, 0)
            items = json.loads(out.getvalue())["agents"]["codex"]["items"]
            return {i["name"]: i["verdict"] for i in items}

        first = run(NOW)
        self.assertEqual(list(first.values()), ["unused"])
        self.assertTrue(next(iter(first)).startswith("connector-"))
        second = run(NOW + timedelta(days=1))
        self.assertEqual(list(second.values()), ["unused"])

    def test_multi_run_cli_grace_period_baseline_b4(self):
        # Directly reproduces B4: old path-less MCP server must stay "unused" on run 1, 2 and 3.
        root = self.tmp / "codex-home"
        cfg = root / "config.toml"
        write_text = '[mcp_servers.old_srv]\ncommand = "npx"\n'
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(write_text, encoding="utf-8")
        old_ts = (NOW - timedelta(days=120)).timestamp()
        os.utime(cfg, (old_ts, old_ts))

        history = self.tmp / "history"

        def run(when) -> dict:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = cli.main(
                    [
                        "--agents",
                        "codex",
                        "--root",
                        f"codex={root}",
                        "--snapshot-dir",
                        str(history),
                        "--format",
                        "json",
                    ],
                    now=when,
                    home=self.tmp / "empty-home",
                )
            self.assertEqual(code, 0)
            return {i["name"]: i["verdict"] for i in json.loads(out.getvalue())["agents"]["codex"]["items"]}

        # Run 1 (baseline): unused
        self.assertEqual(run(NOW)["old_srv"], "unused")
        # Run 2 (5 minutes later): MUST still be unused (B4!)
        self.assertEqual(run(NOW + timedelta(minutes=5))["old_srv"], "unused")
        # Add a second server after baseline exists
        cfg.write_text(write_text + '\n[mcp_servers.new_srv]\ncommand = "npx"\n', encoding="utf-8")
        # Run 3 (next day): old_srv still unused, new_srv immediately "new"
        day2 = run(NOW + timedelta(days=1))
        self.assertEqual(day2["old_srv"], "unused")
        self.assertEqual(day2["new_srv"], "new")
        # Run 4 (16 days later): new_srv expires to unused
        day17 = run(NOW + timedelta(days=16))
        self.assertEqual(day17["old_srv"], "unused")
        self.assertEqual(day17["new_srv"], "unused")

    def test_huge_grace_days_does_not_overflow_m3(self):
        old = _touch_at(self.tmp / "old" / "SKILL.md", NOW - timedelta(days=365))
        snap = core.scan(
            [_DummyAdapter([Item("skill", "old", "user", path=old)], home=self.tmp)],
            days=30,
            rare=3,
            now=NOW,
            grace_days=1_000_000_000,
        )
        self.assertEqual(snap.agents["dummy"].items[0].verdict, "new")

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
