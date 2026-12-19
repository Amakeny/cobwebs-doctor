import json
import re

from cobwebs_doctor import core
from cobwebs_doctor.adapters.claude_code import ClaudeCodeAdapter

from tests.support import NOW, SINCE, TempDirTest, tree_digest

UUID = "00000000-0000-4000-8000-000000000001"


class ClaudeCodeTest(TempDirTest):
    def setUp(self) -> None:
        super().setUp()
        self.base = self.copy_fixture("claude_code")
        self.root = self.base / "root"
        # A file that must never be read, although the rules import it.
        (self.root / ".secrets.md").write_text("do-not-read\n" * 50, encoding="utf-8")

    def adapter(self) -> ClaudeCodeAdapter:
        return ClaudeCodeAdapter(roots=[self.root], home=self.tmp, env={})

    def scan(self, rare: int = 2):
        snapshot = core.scan([self.adapter()], days=30, rare=rare, now=NOW)
        return snapshot.agents["claude_code"]

    def items(self, report, kind: str) -> dict:
        return {i.name: i for i in report.items if i.kind == kind}

    def test_skill_inventory(self):
        skills = self.items(self.scan(), "skill")
        self.assertEqual(
            sorted(skills),
            ["alpha", "anthropic-skills:docx", "beta", "demo:lint", "gamma", "local", "shipped-skill"],
        )
        self.assertEqual(skills["shipped-skill"].scope, "builtin")
        self.assertEqual(skills["local"].scope, "project")
        self.assertEqual(skills["demo:lint"].scope, "plugin")
        self.assertFalse(skills["gamma"].enabled)
        self.assertEqual(skills["gamma"].est_tokens, 0)
        self.assertFalse(skills["beta"].always_loaded)  # manual only: not in the listing
        self.assertGreater(skills["alpha"].est_tokens, 0)

    def test_other_inventory(self):
        report = self.scan()
        self.assertEqual(
            sorted(self.items(report, "subagent")), ["Builtin", "demo:critic", "helper"]
        )
        self.assertEqual(sorted(self.items(report, "command")), ["report"])
        self.assertEqual(sorted(self.items(report, "plugin")), ["demo@market", "sleeping@market"])
        self.assertEqual(list(self.items(report, "hook")), ["PreToolUse[Bash] guard.py"])
        self.assertEqual(
            sorted(self.items(report, "mcp_server")),
            ["Named_Mail", "never-called", "plugin:demo:db", "projectdb", "weather"],
        )

    def test_skill_usage_counts_once_and_ignores_quotes(self):
        skills = self.items(self.scan(), "skill")
        self.assertEqual(skills["alpha"].uses, 3)  # two tool calls, one slash command, copies ignored
        self.assertEqual(skills["alpha"].verdict, "used")
        self.assertEqual(skills["demo:lint"].uses, 1)
        self.assertEqual(skills["demo:lint"].verdict, "rare")
        self.assertEqual(skills["anthropic-skills:docx"].uses, 1)  # typed as /docx
        self.assertEqual(skills["beta"].uses, 0)  # only quoted, in a tool result or in a meta record
        self.assertEqual(skills["beta"].verdict, "unused")

    def test_agents_commands_mcp_and_plugins(self):
        report = self.scan()
        agents = self.items(report, "subagent")
        self.assertEqual(agents["helper"].uses, 1)
        self.assertEqual(agents["demo:critic"].uses, 1)  # called from inside a subagent
        self.assertEqual(self.items(report, "command")["report"].uses, 1)
        servers = self.items(report, "mcp_server")
        self.assertEqual(servers["weather"].uses, 1)
        self.assertEqual(servers["plugin:demo:db"].uses, 1)
        self.assertEqual(servers["projectdb"].uses, 1)
        self.assertEqual(servers["never-called"].verdict, "unused")
        self.assertEqual(servers["Named_Mail"].uses, 1)  # the call used the connector's UUID
        self.assertIn(UUID, servers["Named_Mail"].aliases)
        self.assertGreaterEqual(servers["weather"].est_tokens, 100)
        plugins = self.items(report, "plugin")
        self.assertEqual(plugins["demo@market"].uses, 3)
        self.assertFalse(plugins["sleeping@market"].enabled)
        self.assertEqual(self.items(report, "hook")["PreToolUse[Bash] guard.py"].verdict, "unknown")
        unmatched = {(u["kind"], u["name"]) for u in report.unmatched_usage}
        self.assertIn(("command", "compact"), unmatched)
        self.assertIn(("subagent", "general-purpose"), unmatched)

    def test_rules_and_memory(self):
        report = self.scan()
        rules = self.items(report, "rules_file")
        names = sorted(re.sub(r"^project-\d+/", "project-N/", name) for name in rules)
        self.assertEqual(names, ["CLAUDE.md", "RULES.md", "project-N/CLAUDE.md"])
        self.assertEqual(rules["CLAUDE.md"].verdict, "unknown")
        memory = self.items(report, "memory_file")
        self.assertEqual(len(memory), 1)
        self.assertGreater(next(iter(memory.values())).est_tokens, 0)

    def test_sessions_and_startup_tokens(self):
        adapter = self.adapter()
        stats = {s.session_id: s for s in adapter.sessions(SINCE)}
        self.assertEqual(sorted(stats), ["agent-a1", "s1", "s2", "s3", "s4"])
        self.assertEqual(stats["s1"].startup_tokens_measured, 40000)  # not the sidechain or synthetic turn
        self.assertIsNone(stats["s2"].startup_tokens_measured)  # its first turn is copied history
        self.assertIsNone(stats["s3"].startup_tokens_measured)  # began before the window
        self.assertTrue(stats["s4"].is_headless)
        self.assertTrue(stats["agent-a1"].is_subagent)
        self.assertEqual(sum(s.compactions for s in stats.values()), 1)

    def test_overhead_is_labelled(self):
        report = self.scan()
        self.assertEqual(report.overhead["startup_tokens"], {"label": "measured", "median": 40000, "sessions": 1})
        estimated = report.overhead["always_loaded"]
        self.assertEqual(estimated["label"], "estimated")
        self.assertGreater(estimated["shared_tokens"], 0)
        self.assertGreater(estimated["project_tokens"], 0)
        self.assertEqual(report.sessions["interactive"], 3)
        self.assertEqual(report.sessions["headless"], 1)

    def test_bad_lines_warn_and_do_not_crash(self):
        self.assertTrue(any("malformed transcript line" in w for w in self.scan().warnings))

    def test_no_secrets_or_prompts_and_nothing_written(self):
        before = tree_digest(self.base)
        report = self.scan()
        text = json.dumps(core.Snapshot("x", 30, 3, {"claude_code": report}).to_dict())
        for marker in ("SYNTHETIC-PROMPT-MARKER", "do-not-report-hook", "do-not-report-env", "do-not-read"):
            self.assertNotIn(marker, text)
        self.assertNotIn(".secrets.md", [i.name for i in report.items])
        self.assertEqual(tree_digest(self.base), before)

    def test_config_of_the_wrong_shape_is_tolerated(self):
        for name in ("settings.json", ".claude.json", "plugins/installed_plugins.json"):
            (self.root / name).write_text('{"skillOverrides": [1], "hooks": 3, "mcpServers": 4, "plugins": []}')
        report = self.scan()
        self.assertFalse(any("scan failed" in w for w in report.warnings), report.warnings)
        self.assertIn("alpha", self.items(report, "skill"))

    def test_missing_root_is_not_detected(self):
        adapter = ClaudeCodeAdapter(roots=[self.tmp / "nowhere"], home=self.tmp, env={})
        self.assertFalse(adapter.detect())
        self.assertEqual(adapter.sessions(SINCE), [])
        self.assertEqual(adapter.inventory(), [])

    def test_env_override(self):
        adapter = ClaudeCodeAdapter(home=self.tmp, env={"CLAUDE_CONFIG_DIR": str(self.root)})
        self.assertEqual(adapter.roots, [self.root])
        self.assertEqual(ClaudeCodeAdapter(home=self.tmp, env={}).roots, [self.tmp / ".claude"])
