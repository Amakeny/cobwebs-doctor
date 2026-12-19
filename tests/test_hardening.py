"""Privacy and correctness edge cases. Every fixture is synthetic."""

import contextlib
import io
import json
import os
import re
from pathlib import Path
from unittest import mock

from cobwebs_doctor import cli, core, report_md
from cobwebs_doctor.adapters import opencode
from cobwebs_doctor.adapters.antigravity import AntigravityAdapter
from cobwebs_doctor.adapters.base import is_secret_path
from cobwebs_doctor.adapters.claude_code import ClaudeCodeAdapter, _startup_tokens
from cobwebs_doctor.model import Item, SessionStat, UsageEvent

from tests.support import NOW, SINCE, TempDirTest
from tests.test_opencode import build_database

#: a project folder name that appears nowhere else
NAME = "zebraquartz-client"
#: an encoded project folder that no known project maps to
UNMAPPED = "C--clients-walrusmarble"
UUID = "00000000-0000-4000-8000-00000000abcd"
WHEN = "2026-01-20T10:00:00Z"


def write(path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def assistant(*tools, cwd: str = "", usage=None) -> str:
    content = [{"type": "tool_use", "id": f"t{i}-{cwd}-{name}", "name": name, "input": data}
               for i, (name, data) in enumerate(tools)]
    message = {"id": f"m-{cwd}", "content": content, "usage": usage or {"input_tokens": 10}}
    return json.dumps({"type": "assistant", "timestamp": WHEN, "cwd": cwd, "message": message}) + "\n"


class ReportPrivacyTest(TempDirTest):
    def run_cli(self, agent: str, home, extra: list, env: dict) -> str:
        out = self.tmp / f"out-{agent}-{len(extra)}"
        arguments = ["--agents", agent, "--out", str(out), "--snapshot-dir", str(self.tmp / "snapshots"), *extra]
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(arguments, now=NOW, home=home), 0)
        return (out / "report.md").read_text(encoding="utf-8") + (out / "report.json").read_text(encoding="utf-8")

    def check(self, agent: str, home, extra=(), env=None, hidden=()) -> None:
        default = self.run_cli(agent, home, list(extra), env or {})
        for text in (NAME, *hidden, str(self.tmp), self.tmp.as_posix(), str(self.tmp).replace("\\", "\\\\")):
            self.assertNotIn(text.lower(), default.lower(), f"{agent}: {text}")
        self.assertIn("project-", default)
        # The same data does contain the names, so the check above means something.
        self.assertIn(NAME, self.run_cli(agent, home, [*extra, "--show-paths"], env or {}))

    def test_claude_code(self):
        base = self.copy_fixture("claude_code", project=NAME)
        root = base / "root"
        write(root / "projects" / UNMAPPED / "memory" / "MEMORY.md", "remember\n")
        write(root / "projects" / "demo-project" / "s9.jsonl",
              assistant(("Skill", {"skill": f"{NAME}/web:deploy"}), cwd=str(base / NAME)))
        self.check("claude_code", self.tmp, ["--root", f"claude_code={root}"], hidden=("walrusmarble",))

    def test_opencode(self):
        base = self.copy_fixture("opencode", project=NAME)
        data = base / "data"
        data.mkdir()
        build_database(data / "opencode.db", json.loads((base / "rows.json").read_text(encoding="utf-8")))
        self.check("opencode", base / "home", ["--root", f"opencode={data}"],
                   env={"OPENCODE_CONFIG_DIR": str(base / "config")})

    def test_antigravity(self):
        base = self.copy_fixture("antigravity", project=NAME)
        self.check("antigravity", base / "home")

    def test_labels_are_stable_between_runs(self):
        base = self.copy_fixture("antigravity", project=NAME)
        first = self.run_cli("antigravity", base / "home", [], {})
        mapping = json.loads((self.tmp / "snapshots" / "projects.json").read_text(encoding="utf-8"))
        self.assertEqual(list(mapping.values()), ["project-1"])
        self.assertNotIn(NAME, json.dumps(mapping))
        self.assertIn("project-1/GEMINI.md", first)

    def test_redaction_of_every_free_text_field(self):
        home = self.tmp / "person"
        data = {
            "agents": {
                "x": {
                    "warnings": [
                        r"could not read D:\clients\walrus\f.json",
                        "failed: '/srv/walrus folder/x'",
                        "failed: " + str(home / "a").replace("\\", "\\\\"),
                        "see " + (home / "b").as_uri(),
                    ],
                    "unmatched_usage": [
                        {"kind": "skill", "name": str(home / "walrus"), "uses": 1},
                        {"kind": "skill", "name": "walrus/web:deploy", "uses": 1},
                        {"kind": "mcp_server", "name": UUID, "uses": 1},
                    ],
                    "items": [{"kind": "mcp_server", "name": UUID, "source": r"E:\walrus", "path": "/walrus/x",
                               "aliases": [UUID, "/srv/walrus/y"]}],
                }
            },
            "projects": {"project-1": "/srv/walrus"},
        }
        text = json.dumps(cli.redact(data, home, show_paths=False))
        for secret in ("walrus", "person", UUID):
            self.assertNotIn(secret, text)
        self.assertIn("connector-", text)

    def test_unmatched_usage_is_in_the_markdown(self):
        report = {"items": [], "unmatched_usage": [{"kind": "skill", "name": "stray", "uses": 4}]}
        snapshot = {"generated_at": WHEN, "window_days": 30, "rare_threshold": 1, "agents": {"x": report}}
        text = report_md.render(snapshot, None)
        self.assertIn("| skill | stray | 4 |", text)
        self.assertNotIn("1 to 0", text)


    def redacted(self, home, names: list) -> str:
        data = {"agents": {"x": {
            "warnings": list(names),
            "unmatched_usage": [{"kind": "skill", "name": n, "uses": 1} for n in names],
            "items": [{"kind": "skill", "name": n, "scope": "builtin", "source": n} for n in names],
        }}}
        return json.dumps(cli.redact(data, home, show_paths=False))

    def test_encoded_folder_under_home(self):
        home = self.tmp / "person"
        slug = re.sub(r"[^A-Za-z0-9]", "-", str(home)) + "-walrusclient-app"
        self.assertNotIn("walrus", self.redacted(home, [slug, slug.lower(), f"seen {slug} there"]).lower())
        self.assertNotIn("walrus", self.redacted(home, ["-home-person-walrusclient-app", "-srv-walrus"]))

    def test_relative_paths_and_slash_names(self):
        data = {"agents": {"x": {
            "warnings": ["error at ../walrus/file.json", r"see .\walrus\x"],
            "unmatched_usage": [{"kind": "skill", "name": n, "uses": 1}
                                for n in ("walrus/deploy", "../walrus/x", r"~\walrus")],
            "items": [{"kind": "skill", "name": "walrus/lint", "scope": "session"}],
        }}}
        text = json.dumps(cli.redact(data, self.tmp / "person", show_paths=False))
        self.assertNotIn("walrus", text)
        self.assertIn("/deploy", text)
        self.assertIn("/lint", text)

    def test_plugin_urls_keep_only_the_name(self):
        for entry in ("https://user:pw@example.invalid/walrusorg/tool.git", "git+ssh://example.invalid/walrusorg/tool"):
            self.assertEqual(opencode.plugin_name(entry), "tool")
        self.assertEqual(opencode.plugin_name("@scope/tool@1.0.0"), "@scope/tool@1.0.0")

    def test_rule_subfolder_names_are_hashed(self):
        data = {
            "agents": {
                "x": {
                    "warnings": [],
                    "unmatched_usage": [],
                    "items": [
                        {"kind": "rules_file", "name": "project-1/zzclientname/zzbrief.md", "scope": "project", "source": "", "aliases": [], "path": None},
                        {"kind": "rules_file", "name": "project-1/.claude/rules/style.md", "scope": "project", "source": "", "aliases": [], "path": None},
                        {"kind": "rules_file", "name": "project-1/CLAUDE.md", "scope": "project", "source": "", "aliases": [], "path": None},
                    ],
                }
            },
            "projects": {},
        }
        masked = [i["name"] for i in cli.redact(data, self.tmp / "person", show_paths=False)["agents"]["x"]["items"]]
        self.assertNotIn("zzclientname", masked[0])
        self.assertTrue(masked[0].startswith("project-1/dir-") and masked[0].endswith("/zzbrief.md"))
        self.assertEqual(masked[1], "project-1/.claude/rules/style.md")
        self.assertEqual(masked[2], "project-1/CLAUDE.md")


class SecretPathTest(TempDirTest):
    def test_every_component_counts(self):
        for name in (".secrets/notes.md", ".env.d/key.txt", "a/.Secrets-old/b/c.md"):
            self.assertTrue(is_secret_path(self.tmp / name), name)
        self.assertFalse(is_secret_path(self.tmp / "docs" / "secrets-policy.md"))

    def test_link_to_a_secret_folder(self):
        write(self.tmp / ".secrets" / "key.md", "do-not-read")
        link = self.tmp / "innocent.md"
        try:
            link.symlink_to(self.tmp / ".secrets" / "key.md")
        except OSError:
            self.skipTest("symlinks need a privilege on this system")
        self.assertTrue(is_secret_path(link))

    def test_imports_stay_in_bounds(self):
        root = self.tmp / "root"
        write(self.tmp / "outside.md", "x" * 4000)
        write(root / ".secrets" / "key.md", "x" * 4000)
        write(root / "near.md", "near\n")
        write(root / "CLAUDE.md", "@../outside.md\n@.secrets/key.md\n@near.md\n")
        adapter = ClaudeCodeAdapter(roots=[root], home=self.tmp / "home", env={})
        names = [i.name for i in adapter.inventory() if i.kind == "rules_file"]
        self.assertEqual(sorted(names), ["CLAUDE.md", "near.md"])
        self.assertTrue(any("@import" in w for w in adapter.warnings))


class AttributionTest(TempDirTest):
    def test_plugin_without_a_source_gets_nothing(self):
        items = [Item("plugin", "p", "user"), Item("skill", "s", "user")]
        core.assign_usage(items, [UsageEvent("skill", "s", NOW, "x")])
        self.assertEqual([i.uses for i in items], [0, 1])

    def test_only_session_files_are_transcripts(self):
        root = self.tmp / "root"
        project = root / "projects" / "p"
        write(project / "s.jsonl", assistant(("Skill", {"skill": "real"})))
        write(project / "s" / "tool-results" / "out.jsonl", assistant(("Skill", {"skill": "ghost"}), cwd="g"))
        write(project / "s" / "subagents" / "tool-results" / "agent-x.jsonl",
              assistant(("Skill", {"skill": "ghost-sub"}), cwd="h"))
        write(project / "s" / "subagents" / "extra.jsonl", assistant(("Skill", {"skill": "ghost-extra"}), cwd="i"))
        write(project / "s" / "subagents" / "workflows" / "wf" / "agent-a.jsonl",
              assistant(("Skill", {"skill": "nested"}), cwd="j"))
        adapter = ClaudeCodeAdapter(roots=[root], home=self.tmp, env={})
        self.assertEqual(sorted(e.name for e in adapter.usage(SINCE)), ["nested", "real"])

    def test_same_skill_name_in_two_projects(self):
        root = self.tmp / "root"
        for name, description in (("one", "short"), ("two", "a much longer description " * 5)):
            write(self.tmp / name / ".claude" / "skills" / "deploy" / "SKILL.md",
                  f"---\ndescription: {description}\n---\n")
        write(root / "projects" / "p" / "s.jsonl",
              assistant(("Skill", {"skill": "deploy"}), cwd=str(self.tmp / "two" / "src")))
        state = {"projects": {(self.tmp / n).as_posix(): {} for n in ("one", "two")}}
        write(root / ".claude.json", json.dumps(state))
        adapter = ClaudeCodeAdapter(roots=[root], home=self.tmp / "home", env={})
        report = core.scan([adapter], days=30, rare=2, now=NOW).agents["claude_code"]
        skills = [i for i in report.items if i.kind == "skill"]
        self.assertEqual(len(skills), 2)
        self.assertEqual(len({i.name for i in skills}), 2)
        self.assertTrue(all(i.name.endswith(":deploy") for i in skills))
        self.assertEqual(sorted((i.uses, i.est_tokens > 20) for i in skills), [(0, False), (1, True)])

    def test_booleans_are_not_token_counts(self):
        self.assertEqual(_startup_tokens({"input_tokens": True, "cache_read_input_tokens": 3}), 3)

    def test_booleans_are_not_antigravity_tokens(self):
        record = {"type": "PLANNER_RESPONSE", "created_at": WHEN, "input_tokens": True, "cache_read_tokens": 5}
        write(self.tmp / "antigravity" / "brain" / "c" / ".system_generated" / "logs" / "transcript.jsonl",
              json.dumps(record) + "\n")
        adapter = AntigravityAdapter(roots=[self.tmp / "antigravity"], home=self.tmp, env={})
        stats: list[SessionStat] = adapter.sessions(SINCE)
        self.assertEqual([s.startup_tokens_measured for s in stats], [5])

    def test_only_antigravity_roots_share_the_gemini_folder(self):
        gemini = self.tmp / ".gemini"
        roots = [gemini / "antigravity-cli", gemini / "my-export"]
        adapter = AntigravityAdapter(roots=roots, home=self.tmp, env={})
        self.assertEqual([home for _root, home in adapter._homes()], [gemini, None])

    def test_project_at_a_drive_root(self):
        top = Path(self.tmp.anchor)
        items = [Item("skill", "s", "project", project=str(top)), Item("skill", "s", "project", project="")]
        core.assign_usage(items, [UsageEvent("skill", "s", NOW, "x", str(top / "somewhere"))])
        self.assertEqual([i.uses for i in items], [1, 0])

    def test_same_hook_in_two_projects_and_for_the_user(self):
        hooks = [Item("hook", "Stop[*] x.py", "user")]
        hooks += [Item("hook", "Stop[*] x.py", "project", project=p) for p in ("/a", "/b", "/b")]
        kept = core.unique_items(hooks)
        self.assertEqual([i.project for i in kept], ["", "/a", "/b"])
        core.apply_labels(kept, {"/a": "project-1", "/b": "project-2"})
        self.assertEqual(
            [i.name for i in kept], ["Stop[*] x.py", "project-1:Stop[*] x.py", "project-2:Stop[*] x.py"]
        )

    def test_a_new_prefix_is_not_a_change(self):
        def snapshot(*items):
            return {"agents": {"x": {"items": [
                {"kind": "skill", "name": n, "project": p, "verdict": "unused"} for n, p in items]}}}

        change = core.diff(
            snapshot(("deploy", "project-1")),
            snapshot(("project-1:deploy", "project-1"), ("project-2:deploy", "project-2")),
        )["agents"]["x"]
        self.assertEqual(change["added"], [{"kind": "skill", "name": "project-2:deploy"}])
        self.assertEqual(change["removed"], [])

    def test_antigravity_server_spelling(self):
        for server in ("my-server", "my.server"):
            found = AntigravityAdapter._classify("mcp_my_server_list", {}, [server])
            self.assertEqual(found, [("mcp_server", server)])

    def test_antigravity_skill_needs_a_skills_folder(self):
        def classify(path: str):
            return AntigravityAdapter._classify("view_file", {"AbsolutePath": path}, [])

        self.assertEqual(classify("/a/skills/notes/SKILL.md"), [("skill", "notes")])
        self.assertEqual(classify("/a/repo/docs/SKILL.md"), [])

    def test_antigravity_custom_root_does_not_read_its_parent(self):
        write(self.tmp / "exports" / "GEMINI.md", "parent\n")
        write(self.tmp / "exports" / "skills" / "stray" / "SKILL.md", "---\n---\n")
        write(self.tmp / "exports" / "config" / "mcp_config.json", '{"mcpServers": {"stray": {}}}')
        root = self.tmp / "exports" / "data"
        write(root / "skills" / "own" / "SKILL.md", "---\n---\n")
        adapter = AntigravityAdapter(roots=[root], home=self.tmp / "home", env={})
        self.assertEqual([i.name for i in adapter.inventory()], ["own"])


class OpenCodeEdgeTest(TempDirTest):
    def adapter(self, rows: dict, env=None, servers=("web",), folder: str = ".") -> opencode.OpenCodeAdapter:
        base = self.tmp / folder
        config = base / "config"
        write(config / "opencode.json", json.dumps({"mcp": {name: {} for name in servers}}))
        data = base / "data"
        data.mkdir()
        build_database(data / "opencode.db", rows)
        env = {"OPENCODE_CONFIG_DIR": str(config), **(env or {})}
        return opencode.OpenCodeAdapter(roots=[data], home=base / "home", env=env)

    @staticmethod
    def rows(unit: int, *parts) -> dict:
        now = int(NOW.timestamp()) - 86400
        old = now - 90 * 86400
        return {
            "session_v2": [["s1", None, None, now * unit, ""]],
            "session_message": [
                ["m0", "s1", "assistant", 0, old * unit, {}],
                ["m1", "s1", "assistant", 1, now * unit, {"tokens": {"input": 7}}],
            ],
            "session_part": [
                ["m1", "s1", f"c{i}", now * unit, {"type": "tool", "name": name, "state": {"input": data}}]
                for i, (name, data) in enumerate(parts)
            ],
        }

    def test_times_in_seconds_or_milliseconds(self):
        for unit in (1, 1000):
            with self.subTest(unit=unit):
                adapter = self.adapter(self.rows(unit, ("web_query", {})), folder=str(unit))
                self.assertEqual([e.name for e in adapter.usage(SINCE)], ["web"])
                self.assertEqual(adapter.sessions(SINCE)[0].startup_tokens_measured, 7)

    def test_builtin_tools_are_not_mcp_calls(self):
        adapter = self.adapter(self.rows(1000, ("web_fetch", {}), ("web_search", {})))
        self.assertEqual(adapter.usage(SINCE), [])

    def test_code_mode_keeps_names_only(self):
        code = """
            // tools.commented.x()
            const note = "tools.quoted.x() at http://example.invalid"
            await tools.web.fetch(); await tools["mail-box"].send("secret-sentence")
        """
        self.assertEqual(opencode.code_names(code), ("mail-box", "web"))
        adapter = self.adapter(self.rows(1000, ("execute", {"code": code})), servers=("web", "quoted"))
        self.assertEqual([e.name for e in adapter.usage(SINCE)], ["web"])
        self.assertNotIn("secret-sentence", repr(adapter._scan_result))

    def test_code_mode_dotted_server_names(self):
        code = 'await tools["my.server"].x(); const t = `got ${await tools.web.get({q: 1})} of ${tools.n}`'
        adapter = self.adapter(self.rows(1000, ("execute", {"code": code})), servers=("my.server", "web"))
        self.assertEqual(sorted(e.name for e in adapter.usage(SINCE)), ["my_server", "web"])
        report = core.scan([adapter], days=30, rare=2, now=NOW).agents["opencode"]
        self.assertEqual({i.name: i.uses for i in report.items}, {"my.server": 1, "web": 1})

    def test_booleans_are_not_opencode_tokens(self):
        rows = self.rows(1000)
        rows["session_message"][1][5] = {"tokens": {"input": True, "cache": {"read": 4}}}
        # SQLite hands JSON true back as 1, so the type has to be checked in SQL
        self.assertEqual(self.adapter(rows).sessions(SINCE)[0].startup_tokens_measured, 4)

    def test_a_broken_config_warns_once(self):
        adapter = self.adapter(self.rows(1000))
        write(self.tmp / "config" / "opencode.json", "{broken")
        adapter.usage(SINCE)
        adapter.inventory()
        self.assertEqual([w for w in adapter.warnings if "malformed JSON" in w and "(x" in w], [])
        self.assertTrue(any("malformed JSON" in w for w in adapter.warnings))

    def test_disable_flags_understand_zero(self):
        write(self.tmp / "home" / ".claude" / "skills" / "borrowed" / "SKILL.md", "---\n---\n")
        adapter = self.adapter(self.rows(1000), env={"OPENCODE_DISABLE_CLAUDE_CODE": "0"})
        self.assertIn("borrowed", [i.name for i in adapter.inventory()])
        adapter.env = {**adapter.env, "OPENCODE_DISABLE_CLAUDE_CODE": "1"}
        self.assertNotIn("borrowed", [i.name for i in adapter.inventory()])


class CliEdgeTest(TempDirTest):
    def run_cli(self, *extra) -> str:
        arguments = ["--agents", "claude_code", "--root", f"claude_code={self.tmp}",
                     "--snapshot-dir", str(self.tmp / "s"), *extra]
        errors = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors):
            cli.main(arguments, now=NOW, home=self.tmp)
        return errors.getvalue()

    def test_warns_only_when_both_formats_are_asked_for(self):
        (self.tmp / "projects").mkdir()
        self.assertNotIn("Markdown", self.run_cli())
        self.assertIn("only Markdown is printed", self.run_cli("--format", "md,json"))

    def test_diff_reports_a_removed_agent(self):
        before = {"agents": {"gone": {"items": []}}}
        changes = core.diff(before, {"agents": {}})
        self.assertEqual(changes["agents"]["gone"], {"removed_agent": True})
        self.assertIn("not in this run", "\n".join(report_md.render_changes(changes)))

    def test_warnings_stay_on_one_line(self):
        snapshot = {"generated_at": WHEN, "window_days": 30, "rare_threshold": 3,
                    "agents": {"x": {"items": [], "warnings": ["first\n# not a heading"]}}}
        self.assertIn("- x: first # not a heading", report_md.render(snapshot, None))
