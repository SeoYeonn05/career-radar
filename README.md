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

Polls an issue for `[CR-CHATGPT-REVIEW]` comments and answers them with Claude Code (`claude -p`, read-only tools). Default target: `SeoYeonn05/career-radar` Issue #1.

```bash
# 1. Dry-run (default): detects comments only. No Claude run, no GitHub post.
.venv/bin/python -m career_radar.bridge.watcher --once

# 2. After checking the dry-run output, run for real (Ctrl+C to stop).
.venv/bin/python -m career_radar.bridge.watcher --execute
```

- Options: `--interval SECONDS` (default 30, minimum 5), `--once`, `--repo`, `--issue`, `--state-file`.
- The first run only records a baseline; existing comments are never answered retroactively. State lives in `~/.career-radar/bridge-state.json` (outside the repo).
- Only one watcher can run at a time, whatever `--state-file`, repo or issue it uses (global `flock` on `~/.career-radar/watcher.lock`, held for the whole run including `--once`). A second one exits with code 3. The lock is released automatically when the process ends, even after a crash.
- Logs go to the terminal (stderr). Redirect with `2>> bridge.log` if you want a file.
- Only comments from the repo owner/members/collaborators are processed (the repo is public). A comment that fails is recorded in `failed_ids` and not retried; remove the id from the state file to retry.
