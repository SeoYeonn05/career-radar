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

## Tampermonkey bridge (GitHub → ChatGPT)

`tools/tampermonkey/career_radar_bridge.user.js` (v0.2.0) watches the **whole repository** from one tab and forwards new Claude replies to the ChatGPT conversation you selected.

- Install/update the script in Tampermonkey, then keep **one** tab open at `https://github.com/SeoYeonn05/career-radar/issues` (no need to open individual issues). On ChatGPT, use the panel button to select the receiving conversation.
- Forwarded: comments from the repo OWNER/MEMBER/COLLABORATOR on **plain Issues** (never pull requests) whose **first line is exactly** `[CR-CLAUDE-REVIEW]`. Same protocol rules as the Python watcher; the shared cases are in `tests/fixtures/protocol_cases.json`.
- Polling: every 120 seconds by default (unauthenticated API: 60 requests/hour per IP). The interval stretches automatically when the remaining budget is low; 403/429 follow `Retry-After` or the reset time, other errors back off exponentially. No token is stored in the script. ETag/304 caching is not used.
- Update from v0.1.x: nothing to do by hand. The queue (`cr_bridge_queue_v1`), the selected conversation (`cr_bridge_target_path_v1`) and the old per-issue keys are kept. The first run creates `cr_bridge_state_v2`. Comments the old script already saw are not queued again; queued items whose issue number or comment id cannot be verified become `needs_attention` instead of being sent.
- The queue is no longer cut to 100 entries. Unsent, sending and needs-attention items are never removed; sent records are kept for 30 days.
- Tests: `node --test tools/tampermonkey/career_radar_bridge.test.js` (Node 20+, no dependencies; GitHub and storage are faked).
