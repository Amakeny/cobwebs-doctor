"""Synthetic tests for the experimental Codex CLI adapter."""

import contextlib
import io
import json
import sys
from pathlib import Path

from cobwebs_doctor import cli, core, report_md
from cobwebs_doctor.adapters.base import _parse_toml_minimal, is_secret_path, read_toml
from cobwebs_doctor.adapters.codex import CodexAdapter

from tests.support import NOW, TempDirTest, tree_digest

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


def fn_call(
    call_id: str,
    name: str,
    args: dict,
    kind: str = "function_call",
    namespace: str = "",
    timestamp: str = WHEN,
) -> dict:
    payload: dict = {"type": kind, "call_id": call_id, "name": name}
    if namespace:
        payload["namespace"] = namespace
    if kind == "custom_tool_call":
        payload["input"] = json.dumps(args)
        # Bogus arguments field ensures input (not arguments) is read (kills C04 / M1).
        payload["arguments"] = json.dumps({"wrong": "value"})
    else:
        payload["arguments"] = json.dumps(args)
    return {"timestamp": timestamp, "type": "response_item", "payload": payload}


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

        # Skills: user, nested (depth 2), built-in (.system), shared (~/.agents), project
        write(self.root / "skills" / "alpha" / "SKILL.md", "---\nname: alpha\ndescription: Alpha skill.\n---\n")
        write(self.root / "skills" / "group" / "nested-skill" / "SKILL.md", "---\ndescription: Nested.\n---\n")
        write(self.root / "skills" / "via-shell" / "SKILL.md", "---\ndescription: Shell read.\n---\n")
        write(self.root / "skills" / "explicit" / "SKILL.md", "---\ndescription: Explicit tool.\n---\n")
        write(self.root / "skills" / "mentioned" / "SKILL.md", "---\ndescription: Injected block.\n---\n")
        # m3: skill folder whose name looks like a secret file must still be inventoried
        write(self.root / "skills" / "manage-credentials" / "SKILL.md", "---\ndescription: Credential guide.\n---\n")
        write(self.root / "skills" / ".system" / "sys-tool" / "SKILL.md", "---\ndescription: Built-in.\n---\n")
        write(self.home / ".agents" / "skills" / "shared-skill" / "SKILL.md", "---\ndescription: Shared.\n---\n")
        write(self.home / ".claude" / "skills" / "shared-skill" / "SKILL.md", "---\ndescription: Shared.\n---\n")
        write(self.project / ".codex" / "skills" / "proj-skill" / "SKILL.md", "---\ndescription: Project skill.\n---\n")

        # Rules: non-empty AGENTS.override.md wins over AGENTS.md; empty override falls back to AGENTS.md
        write(self.root / "AGENTS.md", "global default ignored\n")
        write(self.root / "AGENTS.override.md", "global override instructions\n")
        write(self.project / "AGENTS.md", "project rules\n")
        write(self.project / "AGENTS.override.md", "   \n")

        # Custom subagents (TOML + config.toml [agents.*])
        write(self.root / "agents" / "reviewer.toml", 'name = "reviewer"\ndescription = "Reviews patches."\n')
        write(self.root / "agents" / "unused-agent.toml", 'description = "Never spawned."\n')

        # MCP servers (TOML with multi-line array, hyphenated name, dotted name, disabled, [plugins.*], [agents.*])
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

[mcp_servers.Some-Server]
command = "npx"

[mcp_servers.a--b]
command = "npx"

[mcp_servers."my.api"]
url = "https://example.invalid/mcp"

[mcp_servers.off_srv]
command = "disabled-cmd"
enabled = false

[agents.cfg-role]
description = "Role from config.toml."

[plugins."demo-pack@market"]
enabled = true

[plugins."other-pack@market"]
enabled = true

[plugins."sleeping-pack@market"]
enabled = false

[[skills.config]]
path = "x"
enabled = false
""",
        )

        # Installed plugins in $CODEX_HOME/plugins/cache/<marketplace>/<plugin>/<version>/
        # C08: 1.9.0 and 1.10.0 both present -> semver must pick 1.10.0 (not string-sorted 1.9.0)
        old_plug = self.root / "plugins" / "cache" / "market" / "demo-pack" / "1.9.0"
        write(old_plug / ".codex-plugin" / "plugin.json", json.dumps({"name": "demo-pack"}))
        write(old_plug / "skills" / "stale-v9" / "SKILL.md", "---\ndescription: Old.\n---\n")

        plug = self.root / "plugins" / "cache" / "market" / "demo-pack" / "1.10.0"
        write(plug / ".codex-plugin" / "plugin.json", json.dumps({"name": "demo-pack"}))
        write(plug / "skills" / "lint" / "SKILL.md", "---\nname: custom-lint\ndescription: Lint.\n---\n")
        write(plug / "agents" / "pack-agent.toml", 'name = "pack-agent"\ndescription = "Plugin agent."\n')
        write(plug / "hooks" / "hooks.json", json.dumps({"hooks": {"Stop": [{"matcher": "*", "hooks": [{"type": "command", "command": "python pack_stop.py"}]}]}}))
        # N3: bare server map in .mcp.json (no mcpServers wrapper)
        write(plug / ".mcp.json", json.dumps({"pack-db": {"command": "npx"}}))

        # N1: second plugin with a same-named skill "lint" must NOT collapse with demo-pack:lint
        other = self.root / "plugins" / "cache" / "market" / "other-pack" / "1.0.0"
        write(other / ".codex-plugin" / "plugin.json", json.dumps({"name": "other-pack"}))
        write(other / "skills" / "lint" / "SKILL.md", "---\ndescription: Other lint.\n---\n")

        # N3: cache folder with no [plugins.*] entry in config.toml must NOT be loaded
        unconf = self.root / "plugins" / "cache" / "market" / "unconfigured-pack" / "1.0.0"
        write(unconf / ".codex-plugin" / "plugin.json", json.dumps({"name": "unconfigured-pack"}))
        write(unconf / "skills" / "ghost-skill" / "SKILL.md", "---\ndescription: Ghost.\n---\n")

        sleeping = self.root / "plugins" / "cache" / "market" / "sleeping-pack" / "1.0.0"
        write(sleeping / ".codex-plugin" / "plugin.json", json.dumps({"name": "sleeping-pack"}))
        write(sleeping / "skills" / "sleep-skill" / "SKILL.md", "---\ndescription: Disabled.\n---\n")

        # Project-level .codex-plugin/plugin.json is plugin source, NOT an installed plugin
        write(self.project / ".codex-plugin" / "plugin.json", json.dumps({"name": "source-only"}))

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

        # Rollout transcripts
        day_dir = self.root / "sessions" / "2026" / "01" / "20"
        write(
            day_dir / "rollout-main.jsonl",
            jsonl(
                meta("s-main", str(self.project)),
                {
                    "timestamp": WHEN,
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": "<skill><name>mentioned</name></skill>\nBody mentioning <skill><name>doc-example</name></skill>",
                            },
                            # N2: ordinary question containing the literal tag mid-text must NOT leak or match
                            {
                                "type": "input_text",
                                "text": "Why did <skill><name>zzcodexleak</name></skill> fail? SYNTHETIC-PROMPT-MARKER",
                            },
                            # N1: qualified plugin skill mention
                            {
                                "type": "input_text",
                                "text": "<skill><name>other-pack:lint</name></skill>",
                            },
                            # M4: re-prefixed frontmatter alias on plugin skill
                            {
                                "type": "input_text",
                                "text": "<skill><name>demo-pack:custom-lint</name></skill>",
                            },
                        ],
                    },
                },
                token_event(1500, cached=1000),
                # B1 + m7: separate namespace + name, hyphenated, and double-underscore server names
                fn_call("c1", "search", {"q": "hello"}, namespace="mcp__docs"),
                fn_call("c1b", "fetch", {}, namespace="mcp__Some_Server"),
                fn_call("c1c", "ping", {}, namespace="mcp__a__b"),
                fn_call("c2", "list", {}, kind="custom_tool_call", namespace="mcp__my_api"),
                fn_call("c2b", "mcp__pack_db__query", {}),
                # C04: custom_tool_call reads `input`, NOT `arguments`
                fn_call("c4d", "shell", {"command": f"cat {self.root / 'skills' / 'via-shell' / 'SKILL.md'}"}, kind="custom_tool_call"),
                fn_call("c3", "spawn_agent", {"agent_type": "reviewer"}),
                fn_call("c4", "read_file", {"path": str(self.root / "skills" / "alpha" / "SKILL.md")}),
                fn_call("c4c", "use_skill", {"skill": "explicit"}),
                fn_call("c1", "search", {"q": "duplicate"}, namespace="mcp__docs"),  # dedup by call_id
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
        # Headless rollout detected via originator alone (source omitted)
        write(
            day_dir / "rollout-exec.jsonl",
            jsonl(
                meta("s-exec", str(self.project), originator="codex_exec"),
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

    def test_detect_and_env_override_single_path(self):
        self.assertTrue(self.adapter().detect())
        missing = CodexAdapter(home=self.home, env={"CODEX_HOME": str(self.tmp / "absent")})
        self.assertFalse(missing.detect())
        # CODEX_HOME with a comma must NOT be split into two roots
        comma_dir = self.tmp / "dir,with,comma"
        comma_dir.mkdir()
        single = CodexAdapter(home=self.tmp / "other", env={"CODEX_HOME": str(comma_dir)})
        self.assertEqual(single.roots, [comma_dir])

    def test_sessions_and_usage(self):
        report = core.scan([self.adapter()], days=30, rare=2, now=NOW).agents["codex"]
        self.assertTrue(report.experimental)
        self.assertEqual(report.sessions["interactive"], 2)  # s-main, s-old
        self.assertEqual(report.sessions["headless"], 1)  # s-exec via originator
        self.assertEqual(report.sessions["subagent"], 1)  # s-sub
        self.assertEqual(report.sessions["compactions"], 1)
        # cached_input_tokens is a subset of input_tokens: 1500, not 2500
        self.assertEqual(report.overhead["startup_tokens"], {"label": "measured", "median": 1500, "sessions": 1})

        by_kind: dict = {}
        for item in report.items:
            by_kind.setdefault(item.kind, {})[item.name] = item

        self.assertEqual(by_kind["skill"]["alpha"].uses, 1)
        self.assertEqual(by_kind["skill"]["via-shell"].uses, 1)
        self.assertEqual(by_kind["skill"]["explicit"].uses, 1)
        self.assertEqual(by_kind["skill"]["mentioned"].uses, 1)
        self.assertIn("nested-skill", by_kind["skill"])
        self.assertIn("manage-credentials", by_kind["skill"])  # m3
        self.assertEqual(by_kind["skill"]["sys-tool"].scope, "builtin")
        self.assertIn("proj-skill", by_kind["skill"])
        self.assertIn("shared-skill", by_kind["skill"])
        # N1: qualified plugin skills stay distinct and attribute to the right plugin
        self.assertEqual(by_kind["skill"]["demo-pack:lint"].uses, 1)  # M4: via prefixed frontmatter alias
        self.assertEqual(by_kind["skill"]["other-pack:lint"].uses, 1)
        self.assertNotIn("stale-v9", by_kind["skill"])  # C08: 1.10.0 beat 1.9.0
        self.assertNotIn("ghost-skill", by_kind["skill"])  # N3: unconfigured cache entry ignored
        self.assertNotIn("sleep-skill", by_kind["skill"])

        self.assertEqual(by_kind["subagent"]["reviewer"].uses, 2)
        self.assertEqual(by_kind["subagent"]["reviewer"].verdict, "used")
        self.assertEqual(by_kind["subagent"]["unused-agent"].verdict, "unused")
        self.assertIn("cfg-role", by_kind["subagent"])
        self.assertIn("pack-agent", by_kind["subagent"])  # C10: plugin agents

        # B1 + m7: namespaced, hyphenated, double-underscore and flat legacy calls all match
        self.assertEqual(by_kind["mcp_server"]["docs"].uses, 1)
        self.assertEqual(by_kind["mcp_server"]["Some-Server"].uses, 1)
        self.assertEqual(by_kind["mcp_server"]["a--b"].uses, 1)
        self.assertEqual(by_kind["mcp_server"]["my.api"].uses, 1)
        self.assertEqual(by_kind["mcp_server"]["pack-db"].uses, 1)  # N3: bare .mcp.json map
        self.assertTrue(by_kind["mcp_server"]["docs"].enabled)  # [[skills.config]] did not leak into docs
        self.assertFalse(by_kind["mcp_server"]["off_srv"].enabled)
        self.assertEqual(by_kind["mcp_server"]["off_srv"].uses, 0)

        # I2 + N1 + N3: plugins from cache/, NOT project source manifest or unconfigured cache
        self.assertIn("demo-pack@market", by_kind["plugin"])
        self.assertEqual(by_kind["plugin"]["demo-pack@market"].uses, 2)  # demo-pack:lint + pack-db
        self.assertEqual(by_kind["plugin"]["other-pack@market"].uses, 1)
        self.assertFalse(by_kind["plugin"]["sleeping-pack@market"].enabled)
        self.assertNotIn("unconfigured-pack@market", by_kind["plugin"])
        self.assertNotIn("source-only", by_kind["plugin"])

        self.assertEqual(by_kind["hook"]["PreToolUse[shell] guard.py"].verdict, "unknown")
        self.assertIn("demo-pack: Stop[*] pack_stop.py", by_kind["hook"])  # C09: plugin hooks
        self.assertIn("AGENTS.override.md", by_kind["rules_file"])
        # Empty project AGENTS.override.md must not hide project AGENTS.md
        self.assertTrue(any(n.endswith("/AGENTS.md") for n in by_kind["rules_file"]))

        # N2: neither mid-prompt tag nor doc-example inside skill body leaks into unmatched usage
        self.assertEqual(report.unmatched_usage, [])

        warnings = "\n".join(report.warnings)
        self.assertIn("experimental adapter", warnings)
        self.assertIn("match a Claude Code skill file", warnings)
        self.assertIn("<skill> blocks", warnings)
        self.assertIn("malformed transcript line", warnings)

    def test_injected_skill_warning_shown_even_with_zero_skill_calls(self):
        bare = self.tmp / "zero-calls"
        write(bare / "skills" / "one" / "SKILL.md", "---\ndescription: One.\n---\n")
        adapter = CodexAdapter(roots=[bare], home=self.tmp / "empty-home", env={})
        report = core.scan([adapter], days=30, rare=2, now=NOW).agents["codex"]
        self.assertTrue(any("<skill> blocks" in w for w in report.warnings))

    def test_zst_handling_and_plain_preference(self):
        day_dir = self.root / "sessions" / "2026" / "01" / "21"
        payload = jsonl(meta("s-zst", str(self.project)), token_event(777), fn_call("cz", "search", {}, namespace="mcp__docs"))
        zst_path = day_dir / "rollout-only.jsonl.zst"
        zst_path.parent.mkdir(parents=True, exist_ok=True)
        if sys.version_info >= (3, 14):
            from compression import zstd  # type: ignore[import-not-found]

            zst_path.write_bytes(zstd.compress(payload.encode("utf-8")))
            dup_plain = day_dir / "rollout-dup.jsonl"
            write(dup_plain, jsonl(meta("s-dup", str(self.project)), fn_call("cp", "ok", {}, namespace="mcp__docs")))
            dup_zst = day_dir / "rollout-dup.jsonl.zst"
            dup_zst.write_bytes(zstd.compress(jsonl(meta("s-dup", str(self.project)), fn_call("cz2", "mcp__off_srv__no", {})).encode("utf-8")))

            report = core.scan([self.adapter()], days=30, rare=2, now=NOW).agents["codex"]
            docs = next(i for i in report.items if i.kind == "mcp_server" and i.name == "docs")
            off = next(i for i in report.items if i.kind == "mcp_server" and i.name == "off_srv")
            self.assertEqual(docs.uses, 3)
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

    def test_plugin_implicit_shell_read_and_prerelease_sort(self):
        # M1: implicit shell read of a plugin cache SKILL.md credits the right plugin
        # M3: 1.0.0 stable beats 1.0.0-beta prerelease
        root = self.tmp / "plug-m1-m3"
        write(root / "config.toml", '[plugins."one@m"]\nenabled = true\n[plugins."two@m"]\nenabled = true\n')
        p1 = root / "plugins" / "cache" / "m" / "one" / "1.0.0-beta"
        p1_stable = root / "plugins" / "cache" / "m" / "one" / "1.0.0"
        p2 = root / "plugins" / "cache" / "m" / "two" / "1.0.0"
        write(p1 / "skills" / "beta-only" / "SKILL.md", "---\n---\n")
        write(p1_stable / "skills" / "lint" / "SKILL.md", "---\n---\n")
        write(p2 / "skills" / "lint" / "SKILL.md", "---\n---\n")
        target = p2 / "skills" / "lint" / "SKILL.md"
        write(
            root / "sessions" / "2026" / "01" / "20" / "rollout-m1.jsonl",
            jsonl(
                meta("s-m1", str(self.tmp)),
                fn_call("c-m1", "shell", {"command": f"cat {target}"}),
            ),
        )
        report = core.scan([CodexAdapter(roots=[root], home=self.tmp / "eh-m1", env={})], days=30, rare=2, now=NOW).agents["codex"]
        skills = {i.name: i for i in report.items if i.kind == "skill"}
        self.assertNotIn("one:beta-only", skills)  # M3: stable 1.0.0 beat 1.0.0-beta
        self.assertEqual(skills["one:lint"].uses, 0)
        self.assertEqual(skills["two:lint"].uses, 1)  # M1: implicit read credited to plugin "two"

    def test_plugin_local_version_beats_semver(self):
        root = self.tmp / "local-plug"
        write(root / "config.toml", '[plugins."p@m"]\nenabled = true\n')
        v2 = root / "plugins" / "cache" / "m" / "p" / "2.0.0"
        loc = root / "plugins" / "cache" / "m" / "p" / "local"
        write(v2 / "skills" / "from-v2" / "SKILL.md", "---\n---\n")
        write(loc / "skills" / "from-local" / "SKILL.md", "---\n---\n")
        report = core.scan([CodexAdapter(roots=[root], home=self.tmp / "eh", env={})], days=30, rare=2, now=NOW).agents["codex"]
        names = [i.name for i in report.items if i.kind == "skill"]
        self.assertIn("p:from-local", names)
        self.assertNotIn("p:from-v2", names)

    def test_minimal_toml_fallback_edge_cases(self):
        # I7 + T03: lone unbalanced "[" inside a quoted array string must NOT swallow later tables
        parsed = _parse_toml_minimal(
            '''
# header comment
name = "reviewer"
enabled = false
count = 42
[mcp_servers.docs]
command = "npx"
docs_inline = { command = "x", enabled = false }
bracket_in_str = [
  "[",
  "plain",
]
desc = """line 1 \\"""quoted\\"""
line 2"""
[[skills.config]]
enabled = false
[mcp_servers."my.server"]
enabled = true
'''
        )
        self.assertEqual(parsed["name"], "reviewer")
        self.assertIs(parsed["enabled"], False)
        self.assertEqual(parsed["count"], 42)
        self.assertNotIn("enabled", parsed["mcp_servers"]["docs"])  # [[skills.config]] skipped
        self.assertEqual(parsed["mcp_servers"]["docs"]["docs_inline"], {"command": "x", "enabled": False})
        self.assertIn("my.server", parsed["mcp_servers"])  # not swallowed by "[" in array
        self.assertIs(parsed["mcp_servers"]["my.server"]["enabled"], True)
        self.assertIn("line 2", parsed["mcp_servers"]["docs"]["desc"])

        bad = write(self.tmp / "bad.toml", "not valid toml without equals")
        adapter = self.adapter()
        self.assertIsNone(read_toml(bad, adapter))
        self.assertTrue(any("malformed TOML" in w for w in adapter.warnings))

    def test_secret_names_and_privacy_and_readonly(self):
        for name in (
            "auth.json",
            "credentials.json",
            "gemini-credentials.json",
            "my-credentials-bak.json",
            "oauth_creds.json",
            "mcp-oauth-tokens.json",
            "a2a-oauth-tokens.json",
            "google_accounts.json",
            "token.json",
            ".env.prod",
        ):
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
