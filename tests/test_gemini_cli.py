"""Synthetic tests for the experimental Gemini CLI adapter."""

import contextlib
import io
import json
from pathlib import Path

from cobwebs_doctor import cli, core
from cobwebs_doctor.adapters.gemini_cli import GeminiCliAdapter

from tests.support import NOW, TempDirTest, tree_digest

WHEN = "2026-01-20T10:00:00Z"
OLD = "2025-11-01T10:00:00Z"


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


class GeminiCliTest(TempDirTest):
    def setUp(self) -> None:
        super().setUp()
        self.home = self.tmp / "home"
        self.gemini = self.home / ".gemini"
        self.tmp_dir = self.gemini / "tmp"
        self.project = self.tmp / "orca-gemini-app"
        self.project.mkdir(parents=True)
        self.tmp_dir.mkdir(parents=True)

        # Secret files that must never be read
        for name in (
            "oauth_creds.json",
            "google_accounts.json",
            "mcp-oauth-tokens.json",
            "a2a-oauth-tokens.json",
            "gemini-credentials.json",
        ):
            write(self.gemini / name, '{"token": "do-not-read-secret"}')
        write(self.gemini / ".env", "GEMINI_API_KEY=do-not-read-env\n")

        # User rules, skills, shared skill, disabled skill, command, agent (+ _ignored agent), JSONC settings
        write(self.gemini / "GEMINI.md", "global gemini instructions\n")
        write(self.gemini / "skills" / "notes" / "SKILL.md", "---\ndescription: Takes notes.\n---\n")
        # m5: disabled by frontmatter name, case-insensitively
        write(self.gemini / "skills" / "muted-dir" / "SKILL.md", "---\nname: MutedSkill\ndescription: Disabled.\n---\n")
        write(self.home / ".agents" / "skills" / "shared-skill" / "SKILL.md", "---\ndescription: Shared.\n---\n")
        write(self.home / ".claude" / "skills" / "shared-skill" / "SKILL.md", "---\ndescription: Shared.\n---\n")
        write(
            self.gemini / "commands" / "git" / "commit.toml",
            'description = "Commit helper"\nprompt = "SYNTHETIC-COMMAND-PROMPT"\n',
        )
        write(self.gemini / "agents" / "scout.md", "---\ndescription: Explores code.\n---\n")
        write(self.gemini / "agents" / "_template.md", "---\ndescription: Ignored.\n---\n")
        # I3: commented JSONC settings.json
        write(
            self.gemini / "settings.json",
            """{
  // comment must not break parsing
  "skills": { "disabled": ["mutedskill"] },
  "mcpServers": {
    "my-docs": { "command": "npx" },
    "idle-srv": { "command": "npx" },
    "off-srv": { "command": "npx", "disabled": true },
  },
  "hooks": {
    "BeforeTool": [
      { "matcher": "write", "hooks": [{ "type": "command", "command": "node check.js do-not-report-hook" }] }
    ]
  }
}""",
        )

        # Extension with skill, command, MCP, hook and contextFileName (+ E10 traversal attempt)
        write(self.gemini / "extensions" / "outside.md", "must-not-read-outside\n")
        ext = self.gemini / "extensions" / "toolbox"
        write(
            ext / "gemini-extension.json",
            json.dumps(
                {
                    "name": "toolbox",
                    "mcpServers": {"ext-db": {"command": "npx"}},
                    "contextFileName": ["EXT.md", "../outside.md"],
                }
            ),
        )
        write(ext / "EXT.md", "extension context rules\n")
        # m5: extension without contextFileName defaults to GEMINI.md
        ext_default = self.gemini / "extensions" / "default-ctx"
        write(ext_default / "gemini-extension.json", json.dumps({"name": "default-ctx"}))
        write(ext_default / "GEMINI.md", "default extension context\n")
        write(ext / "skills" / "lint" / "SKILL.md", "---\ndescription: Lints.\n---\n")
        write(
            ext / "hooks" / "hooks.json",
            json.dumps({"hooks": {"AfterTool": [{"matcher": "*", "hooks": [{"type": "command", "command": "python ext_hook.py"}]}]}}),
        )

        # Project config (including project command)
        write(self.project / "GEMINI.md", "project gemini instructions\n")
        write(self.project / ".gemini" / "skills" / "local" / "SKILL.md", "---\ndescription: Local.\n---\n")
        write(self.project / ".gemini" / "commands" / "proj-cmd.toml", 'description = "Project command"\n')

        # Chats: project hash dir with .project_root
        proj_chat = self.tmp_dir / "hash123"
        write(proj_chat / ".project_root", str(self.project))
        write(
            proj_chat / "chats" / "session-1.json",
            json.dumps(
                {
                    "sessionId": "g-1",
                    "startTime": WHEN,
                    "kind": "main",
                    "messages": [
                        # B3 + I6 + E05: upstream writes displayContent as a list of parts
                        {
                            "type": "user",
                            "timestamp": WHEN,
                            "displayContent": [{"text": "/git:commit"}],
                            "content": "Expanded prompt body SYNTHETIC-PROMPT-MARKER",
                        },
                        # m4: prompt starting with /word + @file (not an installed command) must not leak
                        {
                            "type": "user",
                            "timestamp": WHEN,
                            "displayContent": [{"text": "/zzpromptfile @src/app.py"}],
                            "content": "expanded",
                        },
                        # Ordinary prompt starting with /word must NOT leak into unmatched_usage
                        {
                            "type": "user",
                            "timestamp": WHEN,
                            "content": "/zzprivateword is broken in prod",
                        },
                        {
                            "type": "gemini",
                            "timestamp": WHEN,
                            "tokens": {"input": 1200, "cached": 800, "output": 40},
                            "toolCalls": [
                                {"id": "tc1", "name": "activate_skill", "args": {"name": "notes"}},
                                {"id": "tc2", "name": "mcp_my_docs_query", "args": {}},
                                {"id": "tc3", "name": "mcp_ext_db_read", "args": {}},
                                # B2: upstream subagent tool is invoke_agent
                                {"id": "tc4", "name": "invoke_agent", "args": {"agent_name": "scout"}},
                                {"id": "tc1", "name": "activate_skill", "args": {"name": "notes"}},  # dup
                            ],
                        },
                    ],
                }
            ),
        )
        # Nested subagent chat
        write(
            proj_chat / "chats" / "g-1" / "sub.json",
            json.dumps(
                {
                    "sessionId": "g-sub",
                    "startTime": WHEN,
                    "messages": [
                        {"type": "gemini", "timestamp": WHEN, "tokens": {"input": 500}, "toolCalls": []},
                    ],
                }
            ),
        )
        # I8: Upstream JSONL format (metadata header, direct message record, $set/$rewindTo ignored)
        write(
            proj_chat / "chats" / "session-2.jsonl",
            "\n".join(
                [
                    json.dumps({"sessionId": "g-2", "startTime": WHEN, "kind": "main"}),
                    # E13: $set record carrying message-like fields must be skipped
                    json.dumps({"$set": {"lastUpdated": WHEN}, "type": "gemini", "timestamp": WHEN, "tokens": {"input": 77777}}),
                    json.dumps({"$rewindTo": "msg-0"}),
                    json.dumps(
                        {
                            "type": "gemini",
                            "timestamp": WHEN,
                            "tokens": {"input": 1800, "cached": 1000},
                            "toolCalls": [{"id": "tc5", "name": "activate_skill", "args": {"name": "lint"}}],
                        }
                    ),
                ]
            )
            + "\n{broken\n",
        )
        # Same stem .json must lose to .jsonl (if .json won, startup would be 99999)
        write(
            proj_chat / "chats" / "session-2.json",
            json.dumps(
                {
                    "sessionId": "g-2",
                    "startTime": WHEN,
                    "messages": [{"type": "gemini", "timestamp": WHEN, "tokens": {"input": 99999}}],
                }
            ),
        )
        write(
            proj_chat / "chats" / "session-old.json",
            json.dumps(
                {
                    "sessionId": "g-old",
                    "startTime": OLD,
                    "messages": [{"type": "gemini", "timestamp": WHEN, "tokens": {"input": 9999}}],
                }
            ),
        )

    def adapter(self) -> GeminiCliAdapter:
        return GeminiCliAdapter(home=self.home, env={})

    def test_detect_requires_tmp_dir_and_honours_gemini_cli_home(self):
        self.assertTrue(self.adapter().detect())
        # A ~/.gemini folder with only Antigravity must NOT detect as Gemini CLI
        only_ag = self.tmp / "ag-home"
        (only_ag / ".gemini" / "antigravity").mkdir(parents=True)
        self.assertFalse(GeminiCliAdapter(home=only_ag, env={}).detect())
        # I4: GEMINI_CLI_HOME replaces home
        via_cli_home = GeminiCliAdapter(home=only_ag, env={"GEMINI_CLI_HOME": str(self.home)})
        self.assertTrue(via_cli_home.detect())
        self.assertEqual(via_cli_home.roots, [self.tmp_dir])
        override = GeminiCliAdapter(home=only_ag, env={"GEMINI_DATA_DIR": str(self.tmp_dir)})
        self.assertTrue(override.detect())

    def test_custom_root_does_not_read_parent_or_oauth_tokens(self):
        parent = self.tmp / "exports"
        write(parent / "GEMINI.md", "parent rules\n")
        write(parent / "skills" / "stray" / "SKILL.md", "---\n---\n")
        custom = parent / "gemini-export"
        write(custom / "skills" / "own" / "SKILL.md", "---\n---\n")
        # I5: oauth tokens & arbitrary non-session JSON under custom root must never be opened
        write(custom / "mcp-oauth-tokens.json", "{broken-not-opened")
        write(custom / "a2a-oauth-tokens.json", "{broken-not-opened")
        write(custom / "random.json", "{broken-not-opened")
        adapter = GeminiCliAdapter(roots=[custom], home=self.tmp / "empty-home", env={})
        report = core.scan([adapter], days=30, rare=2, now=NOW).agents["gemini_cli"]
        self.assertEqual([i.name for i in report.items], ["own"])
        self.assertFalse(any("malformed JSON" in w for w in report.warnings), report.warnings)

    def test_unc_project_root_is_not_touched(self):
        # M2: .project_root pointing at a UNC/network share must be skipped without calling is_dir()
        unc_home = self.tmp / "unc-home"
        proj_chat = unc_home / ".gemini" / "tmp" / "hash-unc"
        write(proj_chat / ".project_root", r"\\invalid.example\share\repo")
        write(proj_chat / "chats" / "session-u.json", json.dumps({"sessionId": "gu", "startTime": WHEN, "messages": []}))
        from unittest import mock

        orig_is_dir = Path.is_dir

        def guard(self_path: Path) -> bool:
            if str(self_path).startswith(("\\\\", "//")):
                raise AssertionError(f"touched network path: {self_path}")
            return orig_is_dir(self_path)

        with mock.patch.object(Path, "is_dir", guard):
            adapter = GeminiCliAdapter(home=unc_home, env={})
            core.scan([adapter], days=30, rare=2, now=NOW)

    def test_sessions_inventory_and_usage(self):
        report = core.scan([self.adapter()], days=30, rare=2, now=NOW).agents["gemini_cli"]
        self.assertTrue(report.experimental)
        self.assertEqual(report.sessions["interactive"], 3)  # g-1, g-2, g-old
        self.assertEqual(report.sessions["subagent"], 1)  # g-sub
        # cached is a subset of input: g-1 = 1200, g-2 = 1800 (.jsonl beat .json) -> median 1500
        self.assertEqual(report.overhead["startup_tokens"], {"label": "measured", "median": 1500, "sessions": 2})

        by_kind: dict = {}
        for item in report.items:
            by_kind.setdefault(item.kind, {})[item.name] = item

        self.assertEqual(by_kind["skill"]["notes"].uses, 1)
        self.assertEqual(by_kind["skill"]["lint"].uses, 1)
        self.assertEqual(by_kind["skill"]["lint"].source, "toolbox")
        self.assertFalse(by_kind["skill"]["muted-dir"].enabled)  # m5: frontmatter + case-insensitive
        self.assertIn("local", by_kind["skill"])
        self.assertIn("shared-skill", by_kind["skill"])
        # B3: custom command matched from list-shaped displayContent (E05)
        self.assertEqual(by_kind["command"]["git:commit"].uses, 1)
        self.assertFalse(by_kind["command"]["git:commit"].always_loaded)
        self.assertIn("proj-cmd", by_kind["command"])
        # B2: invoke_agent matched scout; _template ignored
        self.assertEqual(by_kind["subagent"]["scout"].uses, 1)
        self.assertNotIn("_template", by_kind["subagent"])
        # I3: JSONC settings.json parsed all MCP servers and hooks
        self.assertEqual(by_kind["mcp_server"]["my-docs"].uses, 1)
        self.assertEqual(by_kind["mcp_server"]["ext-db"].uses, 1)
        self.assertEqual(by_kind["mcp_server"]["idle-srv"].verdict, "unused")
        self.assertFalse(by_kind["mcp_server"]["off-srv"].enabled)
        self.assertEqual(by_kind["plugin"]["toolbox"].uses, 2)  # lint + ext-db
        self.assertEqual(by_kind["hook"]["BeforeTool[write] check.js"].verdict, "unknown")
        self.assertIn("toolbox: AfterTool[*] ext_hook.py", by_kind["hook"])
        self.assertIn("GEMINI.md", by_kind["rules_file"])
        self.assertIn("toolbox:EXT.md", by_kind["rules_file"])
        self.assertIn("default-ctx:GEMINI.md", by_kind["rules_file"])  # m5
        self.assertNotIn("toolbox:../outside.md", by_kind["rules_file"])  # E10
        self.assertTrue(any(n.endswith("/GEMINI.md") for n in by_kind["rules_file"]))

        warnings = "\n".join(report.warnings)
        self.assertIn("experimental adapter", warnings)
        self.assertIn("match a Claude Code skill file", warnings)
        self.assertIn("malformed transcript line", warnings)
        # I6: /zzprivateword must NOT appear in unmatched_usage
        self.assertEqual(report.unmatched_usage, [])

    def test_privacy_and_readonly(self):
        before = tree_digest(self.gemini)
        out = self.tmp / "out"
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(
                ["--agents", "gemini_cli", "--root", f"gemini_cli={self.tmp_dir}", "--out", str(out), "--no-snapshot"],
                now=NOW,
                home=self.home,
            )
        self.assertEqual(code, 0)
        self.assertEqual(tree_digest(self.gemini), before)
        combined = (out / "report.md").read_text(encoding="utf-8") + (out / "report.json").read_text(encoding="utf-8")
        self.assertIn("gemini_cli (experimental)", combined)
        for leak in (
            "orca-gemini-app",
            "zzprivateword",
            "SYNTHETIC-PROMPT-MARKER",
            "SYNTHETIC-COMMAND-PROMPT",
            "do-not-read",
            "do-not-report-hook",
        ):
            self.assertNotIn(leak, combined)
        self.assertIn("project-", combined)
