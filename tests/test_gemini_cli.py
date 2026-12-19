"""Synthetic tests for the experimental Gemini CLI adapter."""

import contextlib
import io
import json
from pathlib import Path

from cobwebs_doctor import cli, core
from cobwebs_doctor.adapters.gemini_cli import GeminiCliAdapter

from tests.support import NOW, SINCE, TempDirTest, tree_digest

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
        write(self.gemini / "oauth_creds.json", '{"access_token": "do-not-read-oauth"}')
        write(self.gemini / "google_accounts.json", '{"active": "do-not-read-account"}')
        write(self.gemini / ".env", "GEMINI_API_KEY=do-not-read-env\n")

        # User rules, skills, shared skill, command, agent, settings (MCP + hooks)
        write(self.gemini / "GEMINI.md", "global gemini instructions\n")
        write(self.gemini / "skills" / "notes" / "SKILL.md", "---\ndescription: Takes notes.\n---\n")
        write(self.home / ".agents" / "skills" / "shared-skill" / "SKILL.md", "---\ndescription: Shared.\n---\n")
        write(self.home / ".claude" / "skills" / "shared-skill" / "SKILL.md", "---\ndescription: Shared.\n---\n")
        write(
            self.gemini / "commands" / "git" / "commit.toml",
            'description = "Commit helper"\nprompt = "SYNTHETIC-COMMAND-PROMPT"\n',
        )
        write(self.gemini / "agents" / "scout.md", "---\ndescription: Explores code.\n---\n")
        write(
            self.gemini / "settings.json",
            json.dumps(
                {
                    "mcpServers": {
                        "my-docs": {"command": "npx"},
                        "idle-srv": {"command": "npx"},
                        "off-srv": {"command": "npx", "disabled": True},
                    },
                    "hooks": {
                        "BeforeTool": [
                            {"matcher": "write", "hooks": [{"type": "command", "command": "node check.js do-not-report-hook"}]}
                        ]
                    },
                }
            ),
        )

        # Extension
        ext = self.gemini / "extensions" / "toolbox"
        write(
            ext / "gemini-extension.json",
            json.dumps({"name": "toolbox", "mcpServers": {"ext-db": {"command": "npx"}}}),
        )
        write(ext / "skills" / "lint" / "SKILL.md", "---\ndescription: Lints.\n---\n")

        # Project config
        write(self.project / "GEMINI.md", "project gemini instructions\n")
        write(self.project / ".gemini" / "skills" / "local" / "SKILL.md", "---\ndescription: Local.\n---\n")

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
                        {"type": "user", "timestamp": WHEN, "content": "/git:commit SYNTHETIC-PROMPT-MARKER"},
                        {
                            "type": "gemini",
                            "timestamp": WHEN,
                            "tokens": {"input": 1200, "cached": 800, "output": 40},
                            "toolCalls": [
                                {"id": "tc1", "name": "activate_skill", "args": {"name": "notes"}},
                                {"id": "tc2", "name": "mcp_my_docs_query", "args": {}},
                                {"id": "tc3", "name": "mcp_ext_db_read", "args": {}},
                                {"id": "tc4", "name": "delegate_to_agent", "args": {"agent_name": "scout"}},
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
        # Event-sourced JSONL session (wins over JSON with same stem)
        write(
            proj_chat / "chats" / "session-2.jsonl",
            "\n".join(
                [
                    json.dumps({"sessionId": "g-2", "startTime": WHEN, "kind": "main"}),
                    json.dumps(
                        {
                            "type": "add_message",
                            "message": {
                                "type": "gemini",
                                "timestamp": WHEN,
                                "tokens": {"input": 1800, "cached": 1000},
                                "toolCalls": [{"id": "tc5", "name": "activate_skill", "args": {"name": "lint"}}],
                            },
                        }
                    ),
                ]
            )
            + "\n{broken\n",
        )
        # Malformed JSON file sharing stem with session-2.jsonl should be ignored or only warn safely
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

    def test_detect_requires_tmp_dir(self):
        self.assertTrue(self.adapter().detect())
        # A ~/.gemini folder with only Antigravity must NOT detect as Gemini CLI
        only_ag = self.tmp / "ag-home"
        (only_ag / ".gemini" / "antigravity").mkdir(parents=True)
        self.assertFalse(GeminiCliAdapter(home=only_ag, env={}).detect())
        override = GeminiCliAdapter(home=only_ag, env={"GEMINI_DATA_DIR": str(self.tmp_dir)})
        self.assertTrue(override.detect())

    def test_custom_root_does_not_read_parent(self):
        parent = self.tmp / "exports"
        write(parent / "GEMINI.md", "parent rules\n")
        write(parent / "skills" / "stray" / "SKILL.md", "---\n---\n")
        custom = parent / "gemini-export"
        write(custom / "skills" / "own" / "SKILL.md", "---\n---\n")
        adapter = GeminiCliAdapter(roots=[custom], home=self.tmp / "empty-home", env={})
        self.assertEqual([i.name for i in adapter.inventory()], ["own"])

    def test_sessions_inventory_and_usage(self):
        report = core.scan([self.adapter()], days=30, rare=2, now=NOW).agents["gemini_cli"]
        self.assertTrue(report.experimental)
        self.assertEqual(report.sessions["interactive"], 3)  # g-1, g-2, g-old
        self.assertEqual(report.sessions["subagent"], 1)  # g-sub
        # cached is a subset of input: g-1 = 1200, g-2 = 1800 -> median 1500
        self.assertEqual(report.overhead["startup_tokens"], {"label": "measured", "median": 1500, "sessions": 2})

        by_kind = {}
        for item in report.items:
            by_kind.setdefault(item.kind, {})[item.name] = item

        self.assertEqual(by_kind["skill"]["notes"].uses, 1)
        self.assertEqual(by_kind["skill"]["lint"].uses, 1)
        self.assertEqual(by_kind["skill"]["lint"].source, "toolbox")
        self.assertIn("local", by_kind["skill"])
        self.assertIn("shared-skill", by_kind["skill"])
        self.assertEqual(by_kind["command"]["git:commit"].uses, 1)
        self.assertFalse(by_kind["command"]["git:commit"].always_loaded)
        self.assertEqual(by_kind["subagent"]["scout"].uses, 1)
        self.assertEqual(by_kind["mcp_server"]["my-docs"].uses, 1)
        self.assertEqual(by_kind["mcp_server"]["ext-db"].uses, 1)
        self.assertEqual(by_kind["mcp_server"]["idle-srv"].verdict, "unused")
        self.assertFalse(by_kind["mcp_server"]["off-srv"].enabled)
        self.assertEqual(by_kind["plugin"]["toolbox"].uses, 2)  # lint + ext-db
        self.assertEqual(by_kind["hook"]["BeforeTool[write] check.js"].verdict, "unknown")
        self.assertIn("GEMINI.md", by_kind["rules_file"])
        self.assertTrue(any(n.endswith("/GEMINI.md") for n in by_kind["rules_file"]))

        warnings = "\n".join(report.warnings)
        self.assertIn("experimental adapter", warnings)
        self.assertIn("match a Claude Code skill file", warnings)
        self.assertIn("malformed transcript line", warnings)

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
            "SYNTHETIC-PROMPT-MARKER",
            "SYNTHETIC-COMMAND-PROMPT",
            "do-not-read",
            "do-not-report-hook",
        ):
            self.assertNotIn(leak, combined)
        self.assertIn("project-", combined)
