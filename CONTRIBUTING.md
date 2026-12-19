# Contributing to cobwebs-doctor

Thank you for helping keep AI coding agent setups lean.

## Development setup

Requires Python 3.10 or newer. There are no runtime dependencies.

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows: .venv\Scripts\activate
python -m pip install -e .
python -B -m unittest discover -s tests
```

Before opening a pull request, run the test suite (ideally on both Python 3.10 and 3.14) and check for leaked secrets with `gitleaks git . --no-banner`.

## Adding an adapter

Adapters live under `cobwebs_doctor/adapters/<agent>.py`, inherit from `Adapter`, use `@register`, and are imported in `cobwebs_doctor/adapters/__init__.py`.

### Adapter contract

- `name`: short lowercase identifier (e.g. `codex`, `gemini_cli`).
- `env_var`: environment variable overriding the default data root.
- `experimental`: set to `True` until verified against real transcripts.
- `usage_kinds`: `frozenset` of kinds for which this agent emits reliable runtime usage signals. Kinds absent from `usage_kinds` are reported as `unknown`, never `unused`.
- `default_roots() -> list[Path]`: default discovery locations under `self.home`.
- `detect() -> bool`: return `True` only when that agent's real data directory exists (do not detect another agent's shared parent directory).
- `usage(since: datetime) -> list[UsageEvent]` and `sessions(since: datetime) -> list[SessionStat]`: called before `inventory()`.
- `inventory() -> list[Item]`: `kind` in `skill`, `subagent`, `command`, `mcp_server`, `hook`, `plugin`, `rules_file`, `memory_file`. Use `scope` in `user`, `project`, `plugin`, `builtin`, `session`.
- Tolerate missing directories, malformed lines and wrong config shapes. Report issues via `self.warn(...)`; never crash the scan.

### Read-only and secret rules

- Never modify any agent config or transcript file. Open SQLite databases with `open_sqlite_readonly()` (`mode=ro` URI plus `PRAGMA query_only = ON`) and never query credential/secret tables.
- Reuse the helpers in `cobwebs_doctor/adapters/base.py` (`read_text`, `read_json`, `read_toml`, `iter_jsonl`, `iter_jsonl_zst`, `is_secret_path`, `hook_items`). They enforce secret-path guards (`.env*`, `.secrets*`, `auth.json`, `*credentials*`, `*.credentials.json`, `*oauth-token*`, `*-tokens.json`, `google_accounts.json`, `token.json`).
- Never store prompt or response text, hook command lines or shell command arguments. If a format requires inspecting a message for a command or skill tag, anchor it at the start of the message and discard the text immediately.
- Do not read arbitrary parent folders of a custom `--root` override.

### Privacy and fixtures

- Every fixture under `tests/fixtures/` or generated in `tests/` must be **100% synthetic**. Never copy real transcripts, paths, user names, project names, emails or tokens into the repository.
- Add privacy assertions verifying that default reports hide project folder names, drive paths, encoded slugs, UUIDs and user names, and that `tree_digest()` of the fixture root is unchanged after scanning.
- Test against upstream record shapes and edge cases (deduplication, pre-window sessions, malformed lines, disabled items, secret files ignored).
- Standard library only: no third-party runtime dependencies. Use `tomllib` when available (Python 3.11+) and fall back cleanly on 3.10; gate `compression.zstd` behind Python 3.14+ with a warning on older versions.

## Style

- English everywhere (code, comments, docs, CLI output).
- Keep reports free of emoji.
- Use clear docstrings noting any format assumptions, especially for experimental adapters.
