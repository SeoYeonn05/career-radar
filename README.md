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

Watches repository-wide Issue and pull-request conversation comments for ChatGPT review requests and answers each one in its original thread with Claude Code (`claude -p`, read-only tools). For a plain-Issue review hub such as Issue #26, a request may include an explicit pinned PR target block so Claude receives the PR metadata, complete diff and Actions runs while the answer stays on the Issue. This linked-Issue route is recommended when using the Relay Inbox, which intentionally relays Claude comments from plain Issues only.

Protocol (shared with the Tampermonkey script; see `tests/fixtures/protocol_cases.json`):
- A request is a comment whose **first line is exactly** `[CR-CHATGPT-REVIEW]` (a leading BOM and CRLF are normalized; spaces, quotes, code blocks and mid-body mentions do not count).
- A reply starts with `[CR-CLAUDE-REVIEW]` and its **last non-empty line is exactly** `<!-- cr-bridge:reply-to=<request comment id> -->`.
- Only comments from the repo OWNER/MEMBER/COLLABORATOR are used. The markers are routing labels, not authentication: both tools post as the same account.
- A plain-Issue request can pin one same-repository PR using the exact block below. The full HEAD and base SHA are mandatory. A mismatch or a moving PR leaves the request pending; Claude is never asked to review a different snapshot.

```text
<!-- cr-pr-review-target:v1 -->
repo: SeoYeonn05/career-radar
number: 22
head_sha: <40-character-head-sha>
base_sha: <40-character-base-sha>
<!-- /cr-pr-review-target -->
```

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
- Before answering, the host thread is read again; a request that already has a reply is marked `handled` instead of being answered twice. Claude sees trusted comments from that host thread and, when a pinned target block is present, the separate PR snapshot for the exact requested HEAD/base SHA.
- Dry-run (the default, also `--dry-run`) and `--issue` never change the state file. `--issue` cannot be combined with `--execute`.
- Only one watcher can run at a time, whatever `--state-file` it uses (global `flock` on `~/.career-radar/watcher.lock`, held for the whole run). A second one exits with code 3, including dry-runs. The lock is released automatically when the process ends.
- Logs go to the terminal (stderr). Redirect with `2>> bridge.log` if you want a file.
- A failed request (`failed`, `needs_attention`) is not retried automatically; edit its status in the state file to retry.

## Relay Inbox: Claude comment → ChatGPT (GitHub Actions + Tampermonkey)

A trusted Claude review comment (`[CR-CLAUDE-REVIEW]` as the first line, on a plain Issue) is copied by a GitHub Actions workflow into **one dedicated Inbox issue**. The Tampermonkey script watches **only that issue** and hands the copies to **one ChatGPT conversation that you select**. No GitHub tab, personal token, or local watcher process is needed for this path.

> **Warning:** the Inbox issue is automation-only. The original comment text is **duplicated verbatim into a public repository**. Do not put secrets or private data in Claude review comments. Comments with a recognisable credential pattern are not relayed.

### How it works

- `.github/workflows/relay-claude-comments.yml` runs on `issue_comment: created` only, with `GITHUB_TOKEN` and the permissions `contents: read` + `issues: write`. No PAT, no other service, no new dependency.
- `src/career_radar/bridge/relay_action.py` reads the event JSON **from a file** (the comment text is never put into a shell command). It relays only if the comment is on a plain Issue (not a PR), its first line is exactly `[CR-CLAUDE-REVIEW]`, the author association is `OWNER`/`MEMBER`/`COLLABORATOR`, it is not on the Inbox issue itself, and it is not a `[CR-CHATGPT-REVIEW]` request. Anything malformed or ambiguous is skipped (fail closed).
- Event ID = the original comment ID. A per-comment `concurrency` group serialises runs, and before posting the action looks for an existing copy of that comment **authored by `github-actions[bot]`**, so a re-run does not post twice.
- The Inbox copy format is defined in `src/career_radar/bridge/relay.py` and checked against the script by `tests/fixtures/relay_golden.json`.
- The Inbox is identified by that body line, not only by its number: a wrongly configured `RELAY_INBOX_ISSUE` fails with a configuration error before anything is read or posted. The script checks the same line when you press **Inbox 번호 설정** and on the first poll after every page load (even when a saved cursor exists) or Inbox-number change.
- The workflow reads the Inbox number from the repository variable `RELAY_INBOX_ISSUE`. If it is missing or invalid the run **fails with a clear error** (nothing is posted, nothing is dropped; fix the variable and re-run the failed run).

### Setup order

1. **Inbox issue**: Issue **#13** (“chore(bridge): Relay Inbox”) already exists. Keep it open; do not discuss anything there.
   **Add this exact line to the Issue #13 body** (the number alone is not trusted; both the workflow and the script refuse an issue whose body lacks it):
   ```
   <!-- cr-relay-inbox:v1 -->
   ```
2. **Repository variable** (a go-live step you do yourself): GitHub → repository **Settings → Secrets and variables → Actions → Variables → New repository variable**, name `RELAY_INBOX_ISSUE`, value `13`. CLI: `gh variable set RELAY_INBOX_ISSUE --body 13`.
3. **Merge this PR.** `issue_comment` workflows run only from the default branch, so the workflow cannot run before the merge.
4. **Install the script** `tools/tampermonkey/career_radar_bridge.user.js` in Tampermonkey (v0.3.0). It requests `GM_getValue/GM_setValue/GM_addValueChangeListener` (local settings and queue), `GM_xmlhttpRequest` + `@connect api.github.com` (read the Inbox issue, unauthenticated, ~30 requests/hour), and `GM_notification`. It runs only on `https://chatgpt.com/*`. If you still have an older version, disable it so two scripts do not run.
5. **Verify manually, in this order** (the script starts with auto-send **OFF**):
   1. Open the target ChatGPT conversation (it must already have a `/c/…` address). In the panel press **Inbox 번호 설정** and enter `13`, then **현재 대화를 수신 대상으로 지정**.
   2. Press **진단**: Inbox number, composer and send button should be “found”. Press **입력창 연결 테스트 (전송 안 함)**: it types one test line into an empty composer, reads it back, removes it, and never sends.
   3. Post one test Claude comment on a plain Issue. After the workflow finished, press **지금 확인**; the panel shows “전달 대기 1개”. Open **대기열 미리보기** to check original URL, author, time, issue number, comment ID and text. You can **건너뛰기** an item.
   4. Only then press **자동 전송 켜기**. One item is typed and sent; it is marked sent only if the composer emptied **and** the unique `delivery_token` appears in the conversation. Press **자동 전송 끄기** at any time (a not-yet-sent item goes back to the queue).
6. First run reads only Inbox copies from the last 7 days (queued, not sent while auto-send is OFF).

### Safety behaviour kept from earlier versions

Queue de-duplication by `issue:commentId`, claim/duplicate-send prevention, hold while the composer has a draft or ChatGPT is generating, `needs_attention` when delivery is uncertain (never retried automatically), skip/restore, and one monitor lease (manual **지금 확인** also needs the lease; in another tab it tells you to use the monitoring tab). Comments are trusted only when GitHub reports `github-actions[bot]` as the author, the comment is in the configured Inbox, and its metadata and body hash verify; a copy pasted by a person is rejected.

### Tests

```bash
python -m pytest tests/test_relay.py          # Actions logic, rendering/parsing, dedupe, workflow file checks
node --test tools/tampermonkey/career_radar_bridge.test.js   # queue, trust, Inbox monitor, delivery confirmation
```

**Not verifiable by these tests (미검증, check in the browser):** ChatGPT composer/send-button selectors, real text insertion, the unique-token confirmation on the live page, behaviour on a new chat that has no `/c/…` address yet, and the real workflow run (possible only after the merge, with the variable set).

## Local implementer foundations (Issue #15)

The Issue #15 implementation foundations and safety gates are documented in
[docs/implementer.md](docs/implementer.md). They include task-plan inspection, workspace
verification, execution budgets, approval-intent capture, nonce tracking, execution journaling,
and restricted Git orchestration.

The `career-radar-implementer execute` command remains disabled. A read-only adapter now binds
the v2 execution sidecar to the merged PR-B Task Store / Task Record approval epoch; the full
Task Record v2 lifecycle and action-specific execution eligibility remain unfinished. Signing-key custody,
macOS container isolation, host-risk acceptance, and first write-mode activation remain separate
gates. A local approval intent is an audit record, not a cryptographic signature or permission to
execute.
