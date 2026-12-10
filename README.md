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

Create an empty **private** GitHub repository named `career-radar`, then connect this folder as its local repository. Do not upload `.env`, your personal `config/profile.json`, or the local SQLite database.
