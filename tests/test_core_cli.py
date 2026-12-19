import contextlib
import io
import json
from datetime import timedelta

from cobwebs_doctor import cli, core, report_md, snapshot
from cobwebs_doctor.adapters.base import is_secret_path, parse_time, strip_jsonc
from cobwebs_doctor.model import Item, UsageEvent

from tests.support import NOW, TempDirTest


def fake_snapshot(day: str, items: list, median: int = 100) -> dict:
    return {
        "schema_version": 1,
        "generated_at": f"{day}T10:00:00+00:00",
        "window_days": 30,
        "rare_threshold": 3,
        "agents": {
            "claude_code": {
                "items": items,
                "overhead": {"startup_tokens": {"median": median}, "always_loaded": {"shared_tokens": 5}},
            }
        },
    }


def entry(name: str, verdict: str) -> dict:
    return {"kind": "skill", "name": name, "verdict": verdict}


class CoreTest(TempDirTest):
    def test_verdict_thresholds(self):
        items = [Item("skill", n, "user") for n in ("none", "once", "many")] + [Item("hook", "h", "user")]
        events = [UsageEvent("skill", "once", NOW, "s")] + [UsageEvent("skill", "many", NOW, "s")] * 3
        core.assign_usage(items, events)
        core.assign_verdicts(items, frozenset({"skill"}), rare=3)
        self.assertEqual([i.verdict for i in items], ["unused", "rare", "used", "unknown"])

    def test_short_name_only_matches_when_unique(self):
        items = [Item("skill", "a:run", "plugin"), Item("skill", "b:run", "plugin")]
        unmatched = core.assign_usage(items, [UsageEvent("command", "run", NOW, "s")])
        self.assertEqual(unmatched, [{"kind": "command", "name": "run", "uses": 1}])

    def test_same_label_rules_files_stay_separate(self):
        items = core.unique_items(
            [
                Item("rules_file", "app/CLAUDE.md", "project", path="/a"),
                Item("rules_file", "app/CLAUDE.md", "project", path="/b"),
                Item("skill", "x", "user"),
                Item("skill", "x", "project"),
            ]
        )
        self.assertEqual([i.name for i in items], ["app/CLAUDE.md", "app/CLAUDE.md #2", "x"])

    def test_diff(self):
        old = fake_snapshot("2026-01-01", [entry("kept", "unused"), entry("gone", "used")], median=100)
        new = fake_snapshot("2026-01-08", [entry("kept", "used"), entry("fresh", "unused")], median=120)
        change = core.diff(old, new)["agents"]["claude_code"]
        self.assertEqual(change["added"], [{"kind": "skill", "name": "fresh"}])
        self.assertEqual(change["removed"], [{"kind": "skill", "name": "gone"}])
        self.assertEqual(change["verdict_changes"], [{"kind": "skill", "name": "kept", "from": "unused", "to": "used"}])
        self.assertEqual(change["startup_tokens"], [100, 120])
        rendered = "\n".join(report_md.render_changes(core.diff(old, new)))
        self.assertIn("Added skill fresh", rendered)

    def test_snapshot_history(self):
        folder = self.tmp / "history"
        for day in ("2026-01-01", "2026-01-08"):
            snapshot.write(fake_snapshot(day, []), folder)
        (folder / "snapshot-2026-01-09.json").write_text("not json", encoding="utf-8")
        (folder / "notes.txt").write_text("x", encoding="utf-8")
        self.assertEqual(len(snapshot.history(folder)), 3)
        self.assertEqual(snapshot.latest_before(folder, "2026-01-10")["generated_at"][:10], "2026-01-08")
        self.assertEqual(snapshot.latest_before(folder, "2026-01-08")["generated_at"][:10], "2026-01-01")
        self.assertIsNone(snapshot.latest_before(folder, "2026-01-01"))

    def test_default_snapshot_dir(self):
        self.assertEqual(snapshot.default_dir({"LOCALAPPDATA": "L"}, "win32").parts, ("L", "cobwebs-doctor"))
        self.assertEqual(snapshot.default_dir({"XDG_DATA_HOME": "X"}, "linux").parts, ("X", "cobwebs-doctor"))

    def test_helpers(self):
        self.assertEqual(parse_time("2026-01-01T00:00:00.1234567Z").microsecond, 123456)
        self.assertEqual(parse_time(1767225600000), parse_time("2026-01-01T00:00:00Z"))
        self.assertIsNone(parse_time("soon"))
        self.assertEqual(json.loads(strip_jsonc('{"a": "//x,}", /* c */ "b": [1,], // d\n}')), {"a": "//x,}", "b": [1]})
        for name in (".env", ".env.local", ".secrets.json", "x.credentials.json", "auth.json"):
            self.assertTrue(is_secret_path(self.tmp / name), name)


class CliTest(TempDirTest):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.copy_fixture("claude_code") / "root"
        self.history = self.tmp / "history"

    def run_cli(self, *extra, now=NOW):
        argv = ["--agents", "claude_code", "--root", f"claude_code={self.root}", *extra]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv, now=now, home=self.tmp)
        return code, out.getvalue(), err.getvalue()

    def test_reports_and_snapshot(self):
        out = self.tmp / "out"
        code, _, _ = self.run_cli("--out", str(out), "--snapshot-dir", str(self.history))
        self.assertEqual(code, 0)
        markdown = (out / "report.md").read_text(encoding="utf-8")
        for heading in ("## Summary", "## Cobwebs", "## Overhead", "## Changes since last snapshot", "## Warnings"):
            self.assertIn(heading, markdown)
        data = json.loads((out / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], 1)
        self.assertTrue(all(i["path"] is None for i in data["agents"]["claude_code"]["items"]))
        self.assertEqual([p.name for p in snapshot.history(self.history)], ["snapshot-2026-01-31.json"])

        code, text, _ = self.run_cli("--snapshot-dir", str(self.history), now=NOW + timedelta(days=1))
        self.assertIn("Compared with the snapshot of 2026-01-31", text)
        code, text, _ = self.run_cli("diff", "--snapshot-dir", str(self.history))
        self.assertEqual(code, 0)
        self.assertIn("## Changes since last snapshot", text)

    def test_show_paths_hides_the_home_directory(self):
        code, text, _ = self.run_cli("--no-snapshot", "--show-paths", "--format", "json")
        items = json.loads(text)["agents"]["claude_code"]["items"]
        paths = [i["path"] for i in items if i["path"]]
        self.assertTrue(paths)
        self.assertTrue(all(p.startswith("~/") for p in paths), paths)
        self.assertNotIn(self.tmp.as_posix(), text)
        self.assertFalse(self.history.exists())

    def test_usage_errors_exit_2(self):
        for argv in (["--days", "0"], ["--agents", "nope"], ["--root", "bad"], ["--format", "xml"]):
            with self.assertRaises(SystemExit) as caught, contextlib.redirect_stderr(io.StringIO()):
                cli.main(argv + ["--no-snapshot"], now=NOW, home=self.tmp)
            self.assertEqual(caught.exception.code, 2, argv)
