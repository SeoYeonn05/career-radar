## Issue #15 local implementer foundations

The independent implementer foundations are in [docs/implementer.md](docs/implementer.md).
They provide task-plan inspection, workspace verification, budget and journal storage, approval
intent capture, crash reconciliation, disabled-by-default container/Claude adapters, and
orchestrator-only Git helpers.

**Important:** the CLI's `execute` command remains disabled. Task Record v2 integration depends
on Issue #18 / PR-B being merged first; macOS container isolation and signing-key custody also
require separate verification. Do not merge PR #22 until PR-B has been reviewed, tested and merged.
