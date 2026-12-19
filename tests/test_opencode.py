import json
import sqlite3
from unittest import mock

from cobwebs_doctor import core
from cobwebs_doctor.adapters import opencode
from cobwebs_doctor.adapters.base import open_sqlite_readonly

from tests.support import NOW, SINCE, TempDirTest, tree_digest

SCHEMA = """
CREATE TABLE session_v2 (id TEXT, parent_id TEXT, fork_session_id TEXT, time_created INTEGER, directory TEXT);
CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, seq INTEGER, time_created INTEGER, data TEXT);
CREATE TABLE session_part (message_id TEXT, session_id TEXT, ordinal INTEGER, type TEXT, call_id TEXT,
                           time_created INTEGER, data TEXT);
CREATE TABLE credential (value TEXT);
CREATE TABLE env_secret (value TEXT);
CREATE TABLE account (token TEXT);
"""


def build_database(path, rows: dict) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(SCHEMA)
    connection.executemany("INSERT INTO session_v2 VALUES (?,?,?,?,?)", rows["session_v2"])
    for *head, data in rows["session_message"]:
        connection.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?)", [*head, json.dumps(data)])
    for number, (message, session, call, when, data) in enumerate(rows["session_part"]):
        connection.execute(
            "INSERT INTO session_part VALUES (?,?,?,?,?,?,?)",
            (message, session, number, data["type"], call, when, json.dumps(data)),
        )
    connection.execute("INSERT INTO session_message VALUES ('bad','s1','assistant',9,?,'{broken')",
                       (rows["session_message"][1][4],))
    for table in ("credential", "env_secret", "account"):
        connection.execute(f"INSERT INTO {table} VALUES ('do-not-read')")
    connection.commit()
    connection.close()


class OpenCodeTest(TempDirTest):
    def setUp(self) -> None:
        super().setUp()
        self.base = self.copy_fixture("opencode")
        self.data = self.base / "data"
        self.data.mkdir()
        build_database(self.data / "opencode.db", json.loads((self.base / "rows.json").read_text(encoding="utf-8")))

    def adapter(self) -> opencode.OpenCodeAdapter:
        env = {"OPENCODE_CONFIG_DIR": str(self.base / "config")}
        return opencode.OpenCodeAdapter(roots=[self.data], home=self.base / "home", env=env)

    def scan(self):
        return core.scan([self.adapter()], days=30, rare=2, now=NOW).agents["opencode"]

    def items(self, report, kind: str) -> dict:
        return {i.name: i for i in report.items if i.kind == kind}

    def test_sessions(self):
        stats = {s.session_id: s for s in self.adapter().sessions(SINCE)}
        self.assertEqual(sorted(stats), ["s1", "s2", "s3"])
        self.assertEqual(stats["s1"].startup_tokens_measured, 1500)
        self.assertEqual(stats["s1"].compactions, 1)
        self.assertTrue(stats["s2"].is_subagent)
        self.assertIsNone(stats["s3"].startup_tokens_measured)  # a fork begins with copied history

    def test_inventory_and_usage(self):
        report = self.scan()
        skills = self.items(report, "skill")
        self.assertEqual(sorted(skills), ["build", "notes", "shared"])
        self.assertEqual(skills["notes"].uses, 2)  # the copy in the fork does not count
        self.assertEqual(skills["notes"].verdict, "used")
        self.assertEqual(skills["build"].verdict, "unused")
        self.assertEqual(self.items(report, "subagent")["critic"].uses, 1)
        servers = self.items(report, "mcp_server")
        self.assertEqual(servers["web search.server"].uses, 1)  # called as <server>_<tool>
        self.assertEqual(servers["mail"].uses, 1)  # called from Code Mode
        self.assertEqual(servers["idle-server"].verdict, "unused")
        self.assertFalse(servers["off-server"].enabled)
        self.assertEqual(self.items(report, "command")["ship"].verdict, "unknown")
        self.assertEqual(sorted(self.items(report, "rules_file")), ["AGENTS.md", "project-1/AGENTS.md"])
        self.assertTrue(any("slash commands" in w for w in report.warnings))

    def test_claude_skills_can_be_switched_off(self):
        env = {"OPENCODE_CONFIG_DIR": str(self.base / "config"), "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS": "1"}
        adapter = opencode.OpenCodeAdapter(roots=[self.data], home=self.base / "home", env=env)
        self.assertNotIn("shared", [i.name for i in adapter.inventory()])

    def test_only_the_session_tables_are_read(self):
        read = set()

        def recording(path):
            connection = open_sqlite_readonly(path)
            connection.set_authorizer(
                lambda action, table, *rest: (read.add(table) if action == sqlite3.SQLITE_READ else None)
                or sqlite3.SQLITE_OK
            )
            return connection

        before = tree_digest(self.base)
        with mock.patch.object(opencode, "open_sqlite_readonly", recording):
            report = self.scan()
        self.assertEqual(read - {"sqlite_master"}, {"session_v2", "session_message", "session_part"})
        text = json.dumps(core.Snapshot("x", 30, 3, {"opencode": report}).to_dict())
        for marker in ("SYNTHETIC-PROMPT-MARKER", "do-not-read", "do-not-report-env"):
            self.assertNotIn(marker, text)
        self.assertEqual(tree_digest(self.base), before)

    def test_the_database_is_opened_read_only(self):
        connection = open_sqlite_readonly(self.data / "opencode.db")
        self.addCleanup(connection.close)
        with self.assertRaises(sqlite3.OperationalError):
            connection.execute("DELETE FROM session_v2")

    def test_broken_database_warns(self):
        (self.data / "opencode.db").write_bytes(b"not a database" * 100)
        report = self.scan()
        self.assertTrue(any("cannot read opencode.db" in w for w in report.warnings), report.warnings)
        self.assertIn("notes", self.items(report, "skill"))
