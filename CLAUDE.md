# Career Radar

## Goal
Build a local-first Python application that discovers relevant companies, collects permitted job postings, evaluates role fit, and stores results in SQLite. Notion is a later presentation/sync layer, not the primary database.

## Working rules
- Before editing, inspect the relevant files and current Git status. Do not scan the whole repository unless needed.
- Implement only the requested phase. Avoid speculative features, unnecessary abstractions, dependencies, and broad refactors.
- Prefer the Python standard library. Add a dependency only when it clearly reduces complexity or is required.
- Keep I/O separate from business logic. Use clear names, type hints on public functions, and explicit return types.
- Handle expected failures explicitly. Never use bare `except` or silently swallow errors.
- Keep configuration separate from code. Never hard-code API keys, credentials, or personal data.
- Never print, expose, commit, or copy secrets from `.env` or credential files.
- For external data, use official APIs or permitted public sources. Respect site terms, robots guidance, rate limits, and access controls. Do not bypass login walls, CAPTCHAs, anti-bot controls, or technical restrictions.
- Store source URL, source name, and collection timestamp for external records. Do not invent company or job facts.
- For SQLite, enable foreign keys, use parameterized SQL, transactions, uniqueness constraints, and versioned migrations when needed.
- Do not change existing interfaces or database schemas without explaining the impact and adding/updating tests.

## Verification
- Run the smallest relevant test set first.
- Add/update tests for behavior changes, especially deduplication, parsing, eligibility checks, and database writes.
- Report actual test output; never claim success without running the check.
- At completion, report files changed, behavior implemented, commands run, test results, and remaining risks.

## Interaction and cost control
- Work on one bounded milestone at a time.
- Read only relevant files; prefer targeted search over dumping directories or large files.
- Do not spawn subagents or parallel agents for routine single-file or sequential work.
- Do not install plugins, MCP servers, or packages unless the task needs them.
- Use Sonnet for normal implementation; reserve more capable models and high effort for difficult architecture or debugging.
- For a new unrelated task, start a fresh session with `/clear`. For a long task that must continue, use `/compact`.
- Never skip necessary security checks or tests to save usage.

## Safety
Ask before destructive operations, paid external services, going live, or sending data outside this machine. "Going live" means merging, deploying, or enabling automatic execution or external writes; it does not include the normal GitHub development workflow below.

### Autonomous once the user has approved the scope
After the user approves a scope of work, do these without asking again. They are the normal way to finish approved work:
- Code changes and tests within the approved scope.
- Creating a feature branch.
- Committing.
- Pushing the feature branch to the remote.
- Creating a pull request, or updating the existing PR for that work.

Never commit secrets, `.env`, `config/profile.json`, or the local SQLite database (see Working rules).

### Separate user approval required
- Merging a PR or anything into `main`, and committing directly to `main`.
- Deploying to a real service.
- Enabling real automatic execution or external-system writes (for example `--execute` for a watcher, posting comments, or sending data to external services).
- Using paid services.
- Any work outside the approved scope.
- Deleting data or other hard-to-reverse actions (including force-push and deleting branches or PRs).
