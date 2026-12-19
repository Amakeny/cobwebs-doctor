import json

from cobwebs_doctor import core
from cobwebs_doctor.adapters.antigravity import AntigravityAdapter

from tests.support import NOW, SINCE, TempDirTest, tree_digest


class AntigravityTest(TempDirTest):
    def setUp(self) -> None:
        super().setUp()
        self.base = self.copy_fixture("antigravity")
        self.home = self.base / "home"
        token = self.home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        token.write_text("do-not-read", encoding="utf-8")

    def adapter(self) -> AntigravityAdapter:
        return AntigravityAdapter(home=self.home, env={})

    def scan(self):
        return core.scan([self.adapter()], days=30, rare=2, now=NOW).agents["antigravity"]

    def items(self, report, kind: str) -> dict:
        return {i.name: i for i in report.items if i.kind == kind}

    def test_detects_default_and_overridden_roots(self):
        self.assertTrue(self.adapter().detect())
        elsewhere = AntigravityAdapter(home=self.home, env={"ANTIGRAVITY_DATA_DIR": str(self.base / "none")})
        self.assertFalse(elsewhere.detect())

    def test_sessions(self):
        stats = {s.session_id: s for s in self.adapter().sessions(SINCE)}
        self.assertEqual(sorted(stats), ["conv-a", "conv-b", "conv-c"])
        self.assertEqual(stats["conv-a"].startup_tokens_measured, 1000)
        self.assertEqual(stats["conv-a"].compactions, 1)
        self.assertFalse(stats["conv-a"].is_subagent)
        self.assertTrue(stats["conv-b"].is_subagent)
        self.assertIsNone(stats["conv-c"].startup_tokens_measured)

    def test_inventory_and_usage(self):
        report = self.scan()
        skills = self.items(report, "skill")
        self.assertEqual(sorted(skills), ["build", "guide", "notes", "tidy"])
        self.assertEqual(skills["notes"].uses, 1)  # read in two pieces, one use
        self.assertEqual(skills["guide"].scope, "builtin")
        self.assertEqual(skills["tidy"].source, "pack")
        servers = self.items(report, "mcp_server")
        self.assertEqual(sorted(servers), ["browser", "off-server", "task_board", "unused-server"])
        self.assertEqual(servers["browser"].uses, 1)
        self.assertEqual(servers["task_board"].uses, 1)  # mcp_<server>_<tool>, underscore in the name
        self.assertEqual(servers["unused-server"].verdict, "unused")
        self.assertFalse(servers["off-server"].enabled)
        self.assertEqual(report.unmatched_usage, [{"kind": "subagent", "name": "helper", "uses": 1}])
        self.assertEqual(
            sorted(self.items(report, "rules_file")), ["GEMINI.md (~/.gemini)", "project-1/GEMINI.md"]
        )

    def test_uncertainties_are_reported(self):
        warnings = "\n".join(self.scan().warnings)
        for part in ("no JSONL log", "SKILL.md", "CHECKPOINT", "first record", "malformed transcript line"):
            self.assertIn(part, warnings)

    def test_no_secrets_or_prompts_and_nothing_written(self):
        before = tree_digest(self.base)
        text = json.dumps(core.Snapshot("x", 30, 3, {"antigravity": self.scan()}).to_dict())
        for marker in ("SYNTHETIC-PROMPT-MARKER", "do-not-read", "do-not-report-env"):
            self.assertNotIn(marker, text)
        self.assertEqual(tree_digest(self.base), before)
