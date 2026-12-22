<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/lockup-dark.svg">
    <img src="docs/assets/lockup.svg" alt="cobwebs-doctor" width="480">
  </picture>
</p>

<p align="center">
  <a href="https://amakeny.github.io/cobwebs-doctor/"><img src="docs/assets/film_preview.webp" alt="Film: 168 threads, 27 stay tight and coloured, the rest hang slack and grey" width="720"></a><br>
  <sub>Every thread is one item from a real 30-day scan: 168 items, 27 used, 8 rare, 133 unused (103 of them from one framework in one project). Click to watch with sound.</sub>
</p>

Find the parts of your AI coding agent setup that are installed but never or rarely used, and track how much always-loaded context your setup costs over time.

`cobwebs-doctor` is a standalone, read-only Python CLI (standard library only, zero tokens, no network, no telemetry). It runs on Windows, macOS and Linux, outputs Markdown and JSON, and keeps local date-stamped snapshots of earlier reports (though a new scan still only reads usage from transcripts the agent has not yet cleaned up).

## Supported agents

| Agent | Status | Default root / override |
|---|---|---|
| `claude_code` | Stable | `~/.claude` (`CLAUDE_CONFIG_DIR`) |
| `opencode` | Stable | `$XDG_DATA_HOME/opencode` or `~/.local/share/opencode` (`OPENCODE_DATA_DIR`, `OPENCODE_CONFIG_DIR`) |
| `antigravity` | Stable | `~/.gemini/antigravity*`, `~/.config/antigravity`, T3 ACP homes (`ANTIGRAVITY_DATA_DIR`) |
| `codex` | Experimental | `~/.codex` (`CODEX_HOME`, single path) |
| `gemini_cli` | Experimental | `~/.gemini/tmp` (`GEMINI_DATA_DIR` or `GEMINI_CLI_HOME`) |

**Experimental adapters:** `codex` and `gemini_cli` are built from documented upstream formats (`openai/codex` and `google-gemini/gemini-cli`) and tested on synthetic fixtures only. They are labelled `(experimental)` in reports until verified against real transcripts. Reading Codex `.jsonl.zst` rollouts requires Python 3.14+ (`compression.zstd`); older Python versions skip `.jsonl.zst` with a warning.

Every agent root can also be overridden on the command line with `--root agent=PATH`.

## Install

Requires Python 3.10 or newer. No runtime dependencies.

```bash
pip install git+https://github.com/Amakeny/cobwebs-doctor.git
```

Or run straight from a checkout:

```bash
git clone https://github.com/Amakeny/cobwebs-doctor.git
cd cobwebs-doctor
python -m cobwebs_doctor --days 30
```

## Usage

```bash
# Scan all detected agents (Markdown to stdout)
cobwebs-doctor

# Last 30 days, write report.md and report.json, keep a snapshot
cobwebs-doctor scan --days 30 --out ./reports

# Select specific agents or override a root
cobwebs-doctor --agents claude_code,codex --root codex=/path/to/.codex

# Adjust rare-use and grace-period thresholds (0 disables grace period)
cobwebs-doctor --rare 3 --grace-days 14

# Skip writing a snapshot
cobwebs-doctor --no-snapshot

# Include file paths and project folders (home shown as ~)
cobwebs-doctor --show-paths

# Compare the two newest stored snapshots
cobwebs-doctor diff
```

Snapshots default to `%LOCALAPPDATA%\cobwebs-doctor` on Windows and `$XDG_DATA_HOME/cobwebs-doctor` (or `~/.local/share/cobwebs-doctor`) on Linux and macOS. Override with `--snapshot-dir DIR`.

Verdicts per enabled non-built-in item:

- `used`: at least `--rare` uses in the window (default 3).
- `rare`: 1 to `--rare - 1` uses in the window.
- `unused`: 0 uses and older than `--grace-days` (default 14).
- `new`: 0 uses, first seen within `--grace-days` (excluded from Cobwebs).
- `unknown`: the agent emits no usage signal for that kind (for example hooks); never called unused.

Built-in items (`scope == "builtin"`) appear in a separate `## Built-in` table and are excluded from Cobwebs, while still counted in `## Overhead`.

Exit code is `0` on success (even when cobwebs are found) and `2` on usage errors.

## Sample report

Generated solely from the synthetic fixtures under `tests/fixtures/` (run against each fixture home with `--agents claude_code,opencode,antigravity --grace-days 0`; note that running this flag set without `--root` scans your own setup):

```markdown
# cobwebs-doctor report

Generated 2026-01-31T00:00:00+00:00. Window: last 30 days. "rare" means 1 to 2 uses. Grace period disabled.

## Summary

| Agent | Sessions | Headless | Subagent runs | Items | Used | Rare | Unused | New | Unknown | Built-in | Disabled | Startup tokens (measured median) | Shared always-loaded (estimated) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| claude_code | 3 | 1 | 1 | 23 | 2 | 9 | 3 | 0 | 5 | 2 | 2 | 40,000 | 249 |
| opencode | 2 | 0 | 1 | 11 | 0 | 4 | 3 | 0 | 3 | 0 | 1 | 1,500 | 30 |
| antigravity | 2 | 0 | 1 | 11 | 0 | 3 | 3 | 0 | 3 | 1 | 1 | 1,000 | 37 |

## Cobwebs

| Agent | Kind | Name | Scope | Verdict | Uses | Always-loaded tokens (estimated) |
|---|---|---|---|---|---|---|
| claude_code | mcp_server | weather | user | rare | 1 | 100 |
| claude_code | mcp_server | Named_Mail | session | rare | 1 | 40 |
| claude_code | skill | anthropic-skills:docx | user | rare | 1 | 12 |
| claude_code | subagent | demo:critic | plugin | rare | 1 | 10 |
| claude_code | skill | demo:lint | plugin | rare | 1 | 9 |
| antigravity | skill | build | project | unused | 0 | 8 |
| antigravity | skill | tidy | plugin | unused | 0 | 8 |
| claude_code | skill | local | project | unused | 0 | 8 |
| opencode | skill | build | project | unused | 0 | 8 |
| ... | | | | | | |

## Built-in

Shipped with the tool rather than installed by the user; excluded from Cobwebs but still counted in Overhead.

| Agent | Kind | Name | Verdict | Uses | Always-loaded tokens (estimated) |
|---|---|---|---|---|---|
| claude_code | skill | shipped-skill | unused | 0 | 23 |
| antigravity | skill | guide | unused | 0 | 9 |
| claude_code | subagent | Builtin | unused | 0 | 9 |

## Overhead

"measured" is the input size of the first model turn of an interactive session, from the agent's own token counts. "estimated" is characters / 4 of each always-loaded item; it does not cover the system prompt or built-in tool definitions.

### claude_code

- Startup tokens (measured): median 40,000 over 1 sessions.
- Always loaded everywhere (estimated): 249 tokens.
- Project-scoped items, all projects added up (estimated): 22 tokens; a session loads only its own project's share.
```

## Privacy

- **Read-only intent:** never modifies agent configs or transcripts. SQLite databases are opened with `mode=ro` and `PRAGMA query_only = ON` (opening a live WAL database may still create a `-shm` sidecar).
- **What is parsed vs kept:** prompt and response text is never stored or written to a report. Transcript and config files (`~/.claude.json`, `settings.json`, `config.toml`, `opencode.json`, `mcp_config.json`) are parsed locally in memory, and instruction/memory files are read in full to measure size; only names, scopes, sizes, ids, timestamps, compaction markers and token counts are kept. To detect invocations where an agent lacks a dedicated tool record, OpenCode Code Mode `execute` source, Codex shell command arguments and Gemini `displayContent` are inspected in memory and discarded immediately.
- **What is never read:** credential tables in SQLite (`opencode.db` reads only `session_v2`, `session_message`, `session_part`), Codex `*.sqlite` state files, and secret files (`.env*`, `.secrets*`, `auth.json`, `*credentials*`, `*.credentials.json`, `*oauth-token*`, `*-tokens.json`, `google_accounts.json`, `token.json`).
- **What the default report hides:** file paths, project folder names (replaced with stable anonymous labels `project-1`, `project-2`, ...), non-conventional sub-folder names inside project `rules_file` paths (hashed to `dir-<hash>`), encoded project slugs, drive paths, UUIDs (hashed to `connector-<hash>`), nested skill folder prefixes, and home directories. Item names (skills, agents, MCP servers, rule file names, unmatched usage) appear as they are, so review a report before sharing it publicly.
- **`--show-paths`:** opts in to showing file paths and the project label legend, still rewriting the home directory to `~`.
- **Zero external calls:** no network requests, no LLM calls, no telemetry.

## How it compares

`cobwebs-doctor` fills a different slot from existing tools rather than replacing them. [ccusage](https://github.com/ccusage/ccusage) tracks token spend and estimated API costs across many coding CLIs, but does not inventory installed skills, subagents, commands, MCP servers or hooks, nor flag unused ones. [agnix](https://github.com/agent-sh/agnix) is a fast multi-agent static linter and LSP for config syntax and spec rules, but does not read session transcripts to see what is actually used at runtime. [claude-skill-audit](https://github.com/itsrahulap/claude-skill-audit) is the closest overlap: it covers Claude Code in more depth (context breakdown, token cost, its own history and baseline drift), as a plugin whose scripts also run in a terminal. `cobwebs-doctor` covers several agents with one inventory and one report.

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md) for how to add an adapter or run tests. Released under the [MIT License](LICENSE).
