# Career Radar

Local-first Python project for company discovery, job-posting collection, fit analysis, and SQLite storage.

## Quick start (macOS)

1. Open Terminal in this folder.
2. Check the project files and Git status.
3. Start Claude Code with `claude`.
4. Run `/doctor` and `/status` to verify setup.
5. Try `/clean-python-code`, `/lean-dev`, or `/sqlite-data-layer` as needed.

Project skills live in `.claude/skills/` and are discovered automatically by Claude Code. They do not require a separate marketplace install.

## Local personal files

- Copy `config/profile.example.json` to `config/profile.json`, then fill in your information. `config/profile.json` is ignored by Git.
- Copy `.env.example` to `.env` only when you are ready to add API credentials. `.env` is ignored by Git and Claude Code's project settings deny reading it.
- The SQLite database belongs in `data/` and is ignored by Git.

## GitHub

Create an empty GitHub repository named `career-radar` (public or private, as you prefer) and connect this folder to it. Anything you commit may be visible to others, so never commit personal data or secrets. Do not upload `.env`, your personal `config/profile.json`, or the local SQLite database.

## GitHub comment watcher (Claude bridge)

Watches **every plain Issue** of the repository for ChatGPT review requests and answers each one in the same Issue with Claude Code (`claude -p`, read-only tools). Pull-request conversation comments are ignored.

Protocol (shared with the Tampermonkey script; see `tests/fixtures/protocol_cases.json`):
- A request is a comment whose **first line is exactly** `[CR-CHATGPT-REVIEW]` (a leading BOM and CRLF are normalized; spaces, quotes, code blocks and mid-body mentions do not count).
- A reply starts with `[CR-CLAUDE-REVIEW]` and its **last non-empty line is exactly** `<!-- cr-bridge:reply-to=<request comment id> -->`.
- Only comments from the repo OWNER/MEMBER/COLLABORATOR are used. The markers are routing labels, not authentication: both tools post as the same account.

```bash
# 1. Dry-run (default): shows what exists. Writes nothing, no Claude, no posting.
.venv/bin/python -m career_radar.bridge.watcher --once

# 2. One time: create the repository baseline. Past requests are skipped unless listed.
.venv/bin/python -m career_radar.bridge.watcher --init-baseline [--include-past ID ...]

# 3. Answer new requests for real (Ctrl+C to stop). First try with --once.
.venv/bin/python -m career_radar.bridge.watcher --execute --once
.venv/bin/python -m career_radar.bridge.watcher --execute

# Helpers
.venv/bin/python -m career_radar.bridge.watcher --issue 5          # read-only view of one issue
.venv/bin/python -m career_radar.bridge.watcher --resume-issue 5   # allow 3 more automatic runs on issue 5
```

- Options: `--interval SECONDS` (default 30, minimum 5), `--once`, `--repo`, `--state-file`.
- **Limits** (automatic runs only): at most 3 Claude attempts per issue, 20 per KST day for the whole repository, and 1 per poll. The attempt is counted and saved *before* Claude starts, so a crash still uses it. Requests held back by a limit stay `pending`; only `--resume-issue N` (local CLI) lifts an issue limit. The daily limit resets on the next KST date.
- **State** (`~/.career-radar/bridge-state.json`, outside the repo, schema v2): a scan cursor plus a request queue (`pending`, `handled`, `failed`, `skipped`, `needs_attention`). The cursor and newly found requests are saved in one atomic write, and only after every page was read. Old per-issue (v1) entries are kept untouched; a copy is saved once as `bridge-state.json.v1.bak`, and their handled/failed ids are merged into the new queue by `--init-baseline`.
- Before answering, the issue thread is read again; a request that already has a reply is marked `handled` instead of being answered twice. Claude only sees comments of that issue.
- Dry-run (the default, also `--dry-run`) and `--issue` never change the state file. `--issue` cannot be combined with `--execute`.
- Only one watcher can run at a time, whatever `--state-file` it uses (global `flock` on `~/.career-radar/watcher.lock`, held for the whole run). A second one exits with code 3, including dry-runs. The lock is released automatically when the process ends.
- Logs go to the terminal (stderr). Redirect with `2>> bridge.log` if you want a file.
- A failed request (`failed`, `needs_attention`) is not retried automatically; edit its status in the state file to retry.
