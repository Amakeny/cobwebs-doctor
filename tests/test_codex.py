"""Synthetic tests for the experimental Codex CLI adapter."""

import contextlib
import io
import json
import sys
from pathlib import Path

from cobwebs_doctor import cli, core, report_md
from cobwebs_doctor.adapters.base import _parse_toml_minimal, is_secret_path
from cobwebs_doctor.adapters.codex import CodexAdapter

from tests.support import NOW, SINCE, TempDirTest, tree_digest

WHEN = "2026-01-20T10:00:00Z"
OLD = "2025-11-01T10:00:00Z"


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def jsonl(*records: dict) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


def meta(sid: str, cwd: str, timestamp: str = WHEN, source=None, originator: str = "codex_cli_rs") -> dict:
    payload = {"id": sid, "timestamp": timestamp, "cwd": cwd, "originator": originator}
    if source is not None:
        payload["source"] = source
    return {"timestamp": timestamp, "type": "session_meta", "payload": payload}


def token_event(inp: int, cached: int = 0, timestamp: str = WHEN) -> dict:
    return {
        "timestamp": timestamp,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {
                "last_token_usage": {
                    "input_tokens": inp,
                    "cached_input_tokens": cached,
                    "output_tokens": 20,
                }
            },
        },
    }


def fn_call(call_id: str, name: str, args: dict, kind: str = "function_call", timestamp: str = WHEN) -> dict:
    return {
        "timestamp": timestamp,
        "type": "response_item",
        "payload": {"type": kind, "call_id": call_id, "name": name, "arguments": json.dumps(args)},
    }


class CodexTest(TempDirTest):
    def setUp(self) -> None:
        super().setUp()
        self.home = self.tmp / "home"
        self.root = self.home / ".codex"
        self.project = self.tmp / "zebra-codex-app"
        self.project.mkdir(parents=True)
        self.root.mkdir(parents=True)

        # Secret files that must never be read
        write(self.root / "auth.json", '{"token": "do-not-read-secret"}')
        write(self.root / ".env", "API_KEY=do-not-read-env\n")

        # Skills: user, built-in (.system), shared (~/.agents), project
        write(self.root / "skills" / "alpha" / "SKILL.md", "---\nname: alpha\ndescription: Alpha skill.\n---\n")
        write(self.root / "skills" / ".system" / "sys-tool" / "SKILL.md", "---\ndescription: Built-in.\n---\n")
        write(self.home / ".agents" / "skills" / "shared-skill" / "SKILL.md", "---\ndescription: Shared.\n---\n")
        write(self.home / ".claude" / "skills" / "shared-skill" / "SKILL.md", "---\ndescription: Shared.\n---\n")
        write(self.project / ".codex" / "skills" / "proj-skill" / "SKILL.md", "---\ndescription: Project skill.\n---\n")

        # Rules: AGENTS.override.md wins over AGENTS.md
        write(self.root / "AGENTS.md", "global default ignored\n")
        write(self.root / "AGENTS.override.md", "global override instructions\n")
        write(self.project / "AGENTS.md", "project rules\n")

        # Custom subagents (TOML)
        write(self.root / "agents" / "reviewer.toml", 'name = "reviewer"\ndescription = "Reviews patches."\n')
        write(self.root / "agents" / "unused-agent.toml", 'description = "Never spawned."\n')

        # MCP servers (TOML with multi-line array + disabled + dotted name)
        write(
            self.root / "config.toml",
            """
# comment
[mcp_servers.docs]
command = "npx"
args = [
  "-y",
  "docs-mcp",
]

[mcp_servers."my.api"]
url = "https://example.invalid/mcp"

[mcp_servers.off_srv]
command = "disabled-cmd"
enabled = false
""",
        )

        # Hooks (command line must not leak)
        write(
            self.root / "hooks.json",
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {"matcher": "shell", "hooks": [{"type": "command", "command": "python guard.py do-not-report-hook"}]}
                        ]
                    }
                }
            ),
        )

        # Plugin manifest
        write(self.project / ".codex-plugin" / "plugin.json", json.dumps({"name": "demo-pack"}))

        # Rollout transcripts
        day_dir = self.root / "sessions" / "2026" / "01" / "20"
        write(
            day_dir / "rollout-main.jsonl",
            jsonl(
                meta("s-main", str(self.project)),
                {"timestamp": WHEN, "type": "response_item", "payload": {"type": "message", "role": "user", "content": "SYNTHETIC-PROMPT-MARKER"}},
                token_event(1500, cached=1000),
                fn_call("c1", "mcp__docs__search", {"q": "hello"}),
                fn_call("c2", "mcp__my_api__list", {}, kind="custom_tool_call"),
                fn_call("c3", "spawn_agent", {"agent_type": "reviewer"}),
                fn_call("c4", "read_file", {"path": str(self.root / "skills" / "alpha" / "SKILL.md")}),
                fn_call("c1", "mcp__docs__search", {"q": "duplicate"}),  # dedup by call_id
                {"timestamp": WHEN, "type": "compacted", "payload": {}},
            )
            + "{not json\n",
        )
        # Duplicate in archived_sessions must lose to sessions/
        write(
            self.root / "archived_sessions" / "2026" / "01" / "20" / "rollout-main.jsonl",
            jsonl(
                meta("s-main", str(self.project)),
                fn_call("c-arch", "mcp__off_srv__ping", {}),
            ),
        )
        # Subagent rollout
        write(
            day_dir / "rollout-sub.jsonl",
            jsonl(
                meta("s-sub", str(self.project), source={"subagent": {"thread_spawn": {"parent_thread_id": "s-main"}}}),
                token_event(900),
                fn_call("c5", "spawn_agent", {"agent_type": "reviewer"}),
            ),
        )
        # Headless rollout
        write(
            day_dir / "rollout-exec.jsonl",
            jsonl(
                meta("s-exec", str(self.project), source="exec", originator="codex_exec"),
                token_event(2200),
            ),
        )
        # Pre-window rollout (no startup measurement)
        write(
            day_dir / "rollout-old.jsonl",
            jsonl(
                meta("s-old", str(self.project), timestamp=OLD),
                token_event(5000, timestamp=WHEN),
            ),
        )

    def adapter(self) -> CodexAdapter:
        return CodexAdapter(home=self.home, env={})

    def test_detect_and_env_override(self):
        self.assertTrue(self.adapter().detect())
        missing = CodexAdapter(home=self.home, env={"CODEX_HOME": str(self.tmp / "absent")})
        self.assertFalse(missing.detect())
        override = CodexAdapter(home=self.tmp / "other", env={"CODEX_HOME": str(self.root)})
        self.assertEqual(override.roots, [self.root])

    def test_sessions_and_usage(self):
        report = core.scan([self.adapter()], days=30, rare=2, now=NOW).agents["codex"]
        self.assertTrue(report.experimental)
        self.assertEqual(report.sessions["interactive"], 2)  # s-main, s-old
        self.assertEqual(report.sessions["headless"], 1)  # s-exec
        self.assertEqual(report.sessions["subagent"], 1)  # s-sub
        self.assertEqual(report.sessions["compactions"], 1)
        # cached_input_tokens is a subset of input_tokens: 1500, not 2500
        self.assertEqual(report.overhead["startup_tokens"], {"label": "measured", "median": 1500, "sessions": 1})

        by_kind = {}
        for item in report.items:
            by_kind.setdefault(item.kind, {})[item.name] = item

        self.assertEqual(by_kind["skill"]["alpha"].uses, 1)
        self.assertEqual(by_kind["skill"]["sys-tool"].scope, "builtin")
        self.assertIn("proj-skill", by_kind["skill"])
        self.assertIn("shared-skill", by_kind["skill"])
        self.assertEqual(by_kind["subagent"]["reviewer"].uses, 2)
        self.assertEqual(by_kind["subagent"]["reviewer"].verdict, "used")
        self.assertEqual(by_kind["subagent"]["unused-agent"].verdict, "unused")
        self.assertEqual(by_kind["mcp_server"]["docs"].uses, 1)
        self.assertEqual(by_kind["mcp_server"]["my.api"].uses, 1)
        self.assertFalse(by_kind["mcp_server"]["off_srv"].enabled)
        self.assertEqual(by_kind["mcp_server"]["off_srv"].uses, 0)  # archived copy lost to sessions/
        self.assertEqual(by_kind["hook"]["PreToolUse[shell] guard.py"].verdict, "unknown")
        self.assertIn("AGENTS.override.md", by_kind["rules_file"])
        self.assertNotIn("AGENTS.md", by_kind["rules_file"])
        self.assertIn("demo-pack", by_kind["plugin"])

        warnings = "\n".join(report.warnings)
        self.assertIn("experimental adapter", warnings)
        self.assertIn("match a Claude Code skill file", warnings)
        self.assertIn("malformed transcript line", warnings)

    def test_zst_handling_and_plain_preference(self):
        day_dir = self.root / "sessions" / "2026" / "01" / "21"
        payload = jsonl(meta("s-zst", str(self.project)), token_event(777), fn_call("cz", "mcp__docs__ping", {}))
        zst_path = day_dir / "rollout-only.jsonl.zst"
        zst_path.parent.mkdir(parents=True, exist_ok=True)
        if sys.version_info >= (3, 14):
            from compression import zstd  # type: ignore[import-not-found]

            zst_path.write_bytes(zstd.compress(payload.encode("utf-8")))
            # Both plain and .zst for same rollout: plain wins
            dup_plain = day_dir / "rollout-dup.jsonl"
            write(dup_plain, jsonl(meta("s-dup", str(self.project)), fn_call("cp", "mcp__docs__ok", {})))
            dup_zst = day_dir / "rollout-dup.jsonl.zst"
            dup_zst.write_bytes(zstd.compress(jsonl(meta("s-dup", str(self.project)), fn_call("cz2", "mcp__off_srv__no", {})).encode("utf-8")))

            report = core.scan([self.adapter()], days=30, rare=2, now=NOW).agents["codex"]
            docs = next(i for i in report.items if i.kind == "mcp_server" and i.name == "docs")
            off = next(i for i in report.items if i.kind == "mcp_server" and i.name == "off_srv")
            self.assertEqual(docs.uses, 3)  # main + only.zst + dup.jsonl
            self.assertEqual(off.uses, 0)
        else:
            zst_path.write_bytes(b"not-a-real-zst")
            report = core.scan([self.adapter()], days=30, rare=2, now=NOW).agents["codex"]
            self.assertTrue(any("compression.zstd" in w for w in report.warnings))

    def test_sqlite_without_sessions_warns_only(self):
        bare = self.tmp / "bare-codex"
        write(bare / "state_5.sqlite", "not-opened")
        write(bare / "skills" / ".system" / "helper" / "SKILL.md", "---\ndescription: Built-in.\n---\n")
        adapter = CodexAdapter(roots=[bare], home=self.tmp / "empty-home", env={})
        report = core.scan([adapter], days=30, rare=2, now=NOW).agents["codex"]
        self.assertTrue(any("SQLite state files are not parsed" in w for w in report.warnings))
        self.assertEqual([i.name for i in report.items], ["helper"])

    def test_minimal_toml_fallback_parser(self):
        parsed = _parse_toml_minimal(
            '''
# header comment
name = "reviewer"
enabled = false
count = 42
[mcp_servers."my.server"]
args = [
  "a",
  "b",
]
desc = """line 1
line 2"""
'''
        )
        self.assertEqual(parsed["name"], "reviewer")
        self.assertIs(parsed["enabled"], False)
        self.assertEqual(parsed["count"], 42)
        self.assertIn("my.server", parsed["mcp_servers"])
        self.assertEqual(parsed["mcp_servers"]["my.server"]["desc"], "line 1\nline 2")

    def test_secret_names_and_privacy_and_readonly(self):
        for name in ("auth.json", "credentials.json", "oauth_creds.json", "google_accounts.json", ".env.prod"):
            self.assertTrue(is_secret_path(self.tmp / name), name)

        before = tree_digest(self.root)
        out = self.tmp / "out"
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(
                ["--agents", "codex", "--root", f"codex={self.root}", "--out", str(out), "--no-snapshot"],
                now=NOW,
                home=self.home,
            )
        self.assertEqual(code, 0)
        self.assertEqual(tree_digest(self.root), before)
        combined = (out / "report.md").read_text(encoding="utf-8") + (out / "report.json").read_text(encoding="utf-8")
        self.assertIn("codex (experimental)", combined)
        for leak in ("zebra-codex-app", "SYNTHETIC-PROMPT-MARKER", "do-not-read", "do-not-report-hook"):
            self.assertNotIn(leak, combined)
        self.assertIn("project-", combined)
        self.assertIn("## Summary", report_md.render(json.loads((out / "report.json").read_text(encoding="utf-8"))))
