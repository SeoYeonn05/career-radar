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

This project's repository, `SeoYeonn05/career-radar`, is currently **public**: everything you commit or push is visible to everyone, and anyone can comment on its issues. (If you fork it elsewhere you may choose public or private.) Never commit personal data or secrets. Do not upload `.env`, your personal `config/profile.json`, or the local SQLite database.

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

## Tampermonkey bridge (GitHub → ChatGPT)

`tools/tampermonkey/career_radar_bridge.user.js` (v0.2.0) watches the **whole repository** from one tab and forwards new Claude replies to the ChatGPT conversation you selected.

- Install/update the script in Tampermonkey, then keep **one** tab open at `https://github.com/SeoYeonn05/career-radar/issues` (no need to open individual issues). On ChatGPT, use the panel button to select the receiving conversation.
- Forwarded: comments from the repo OWNER/MEMBER/COLLABORATOR on **plain Issues** (never pull requests) whose **first line is exactly** `[CR-CLAUDE-REVIEW]`. Same protocol rules as the Python watcher; the shared cases are in `tests/fixtures/protocol_cases.json`.
- Polling: every 120 seconds by default (unauthenticated API: 60 requests/hour per IP). The interval stretches automatically when the remaining budget is low; 403/429 follow `Retry-After` or the reset time, other errors back off exponentially. No token is stored in the script. ETag/304 caching is not used.
- **Two tabs, two writers.** The GitHub tab only writes the *inbox* (`cr_bridge_inbox_v2`: new comments), the ChatGPT tab only writes the *outbox* (`cr_bridge_outbox_v2`: delivery status per comment). The queue you see is the two joined; a comment with no outbox record is "queued". Because no key has two writers, one tab can no longer overwrite the other's changes. Before sending, the receiver claims the item in the outbox, so two receivers cannot send the same comment; a claim that is still "sending" after 10 minutes becomes `needs_attention` and is never re-sent automatically.
- Update from v0.1.x: nothing to do by hand. The old queue (`cr_bridge_queue_v1`) and the per-issue keys are only read and never changed or deleted; the selected conversation (`cr_bridge_target_path_v1`) keeps its key. The GitHub tab copies the old items' content into the inbox, and the ChatGPT tab carries their delivery status into the outbox (each side runs once, safely repeatable, in either order). Old items whose issue number or comment id cannot be verified are shown as `needs_attention` and never sent. Comments the old script already saw are not queued again. The panel's counts and the choice of the next item to send use one status function: the outbox record wins, otherwise the old queue's status, otherwise `queued`. So an item the old queue already marked `sent` is counted as sent even before migration or when no conversation is selected; the counts are read-only.
- **Queue preview (read-only):** the ChatGPT panel has a "대기열 미리보기" button. It lists every item, oldest first, with issue number, comment author, comment date, a link to the GitHub comment and the real delivery status (inbox joined with outbox; old v0.1.x items that are not migrated yet are included). The comment body can be expanded or collapsed. It only reads storage: it never changes the queue, delivery status or the selected conversation, and never claims or sends anything.
- **Manual skip / restore:** in the preview, a `queued` item (also a not-yet-migrated v0.1.x one) has a "건너뛰기" button (with a confirmation); a skipped item has "대기열로 복구". A click writes only a `skipped` record (time and reason) to the outbox, or removes that record. Inbox, old queue and GitHub comments are never changed. Skipped items are not sent, are counted separately ("건너뜀") and are never skipped automatically.
- Nothing undelivered is ever deleted (no 100-item limit); delivered records are removed after 30 days.
- Tests: `node --test tools/tampermonkey/career_radar_bridge.test.js` (Node 20+, no dependencies; GitHub and storage are faked).
