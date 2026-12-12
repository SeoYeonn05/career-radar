# Issue #15 local implementer foundations

This document describes the Issue #15 implementer foundations and their current integration with
the merged PR-B / Issue #18 Task Store. It does not claim that the full Task Record v2 executor is
enabled. The current adapter reads and verifies PR-B records, checks PR-B's implementation
eligibility API, and binds v2 sidecar identifiers to the approval digest and epoch without granting
execution permission.

## Safety and merge gates

- Issue #18 / PR-B is merged. The Issue #15 adapter now reads the actual Task Store and checks
  Task Record integrity, approval digest, approval epoch, state, TTL, design/config digests, and
  allow/protected path snapshots.
- PR-B currently stores Task Record schema v1. The adapter treats those records as read-only:
  it does not migrate or rewrite them and never promotes an old record into an executable state.
- The v1 record's single review-round counter cannot represent the three independent v2 counters.
  A schema-v2 Task Record format and migration/re-approval path remain a merge blocker for the
  full autonomous executor.
- PR-B authorizes only the initial `implement` eligibility check. Other actions shown in the
  execution scope (tests, commit, push, Draft PR) remain explicitly un-authorized by that API.
- `career-radar-implementer execute` is intentionally disabled.
- Local TTY approval records are audit intents only. They are not cryptographic signatures and
  always serialize `execution_permitted: false`.
- Claude host execution has CLI authentication and network access. Tool restrictions are not OS
  isolation. The write adapter is disabled unless all explicit activation gates are provided.
- Container execution is disabled unless the macOS runtime isolation spike has been verified.
- The nonce ledger and execution journal are private local state. A journal hash chain is not a
  digital signature.
- Git operations belong to the orchestrator, never to Claude or the test container. No force push,
  main merge, deployment, or automatic OS login startup is provided.

## Install and inspect

Use Python 3.12 or newer:

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
career-radar-implementer --help
```

A Task Plan is a UTF-8 JSON file. It must contain exactly these top-level keys:

- `task_id`, `title`
- `scope`
- `limits`
- `expires_at` (timezone-aware ISO 8601, recommended four-hour TTL)
- `risk_notice`

The `scope` object is bound to the exact local task ID and numeric PR-B `task_record_id`, `owner/repo`, absolute Workspace, feature branch,
base branch and full base SHA, design/config digests, allow/protected paths, test argv, pinned
container image digest, test network policy (`none`), Claude network policy
(`host_unrestricted`), mount policy, allowed environment-variable **names**, allowed actions,
limits digest, and policy digest. The limits digest is SHA-256 over the canonical effective
`LimitsV2` policy (including defaulted fields), and the CLI rejects a plan whose separately
provided limits differ from that digest.

The scope's `allowed_actions` must include `implement` and `run_tests`. Optional Git actions
(`commit`, `push`, `open_pr`, `report_to_github`) must be explicitly included. Environment
variable values, tokens, and private keys must never be placed in a plan.

Example shape (replace the placeholder values with real verified digests and local paths):

```json
{
  "task_id": "15-example",
  "title": "Implement one approved task",
  "scope": {
    "task_id": "15-example",
    "task_record_id": 123456789,
    "repository": "SeoYeonn05/career-radar",
    "workspace": "/absolute/path/to/task-worktree",
    "branch": "cr/15-example",
    "base_branch": "main",
    "base_sha": "<full-git-sha>",
    "design_digest": "<sha256>",
    "config_digest": "<sha256>",
    "allow": ["src/**", "tests/**"],
    "protected": [".env", ".github/**", "data/**", "secrets/**"],
    "test_commands": [["python", "-m", "pytest", "-q"]],
    "container_image_digest": "sha256:<64-hex-digest>",
    "network_policy": "none",
    "claude_network_policy": "host_unrestricted",
    "mount_policy": ["workspace:readonly"],
    "allowed_env_names": ["HOME", "PATH", "LANG"],
    "allowed_actions": ["implement", "run_tests"],
    "limits_digest": "<sha256>",
    "policy_digest": "<sha256>"
  },
  "limits": {
    "max_calls_total": 9,
    "max_calls_per_kind": {
      "design": 3,
      "design_revision": 2,
      "implement": 1,
      "implementation_review": 2,
      "implementation_revision": 2,
      "repair": 3
    },
    "max_design_review_rounds": 2,
    "max_implementation_review_rounds": 2,
    "max_repair_attempts": 3,
    "max_elapsed_seconds": 2700,
    "max_call_budget_usd": 1.0,
    "block_on_unknown_cost": true,
    "estimated_cost_stop_usd": 5.0
  },
  "expires_at": "<generate a fresh timezone-aware timestamp about four hours from now>",
  "risk_notice": "Claude host process has CLI authentication and unrestricted network."
}
```

The plan is a frozen input candidate, not approval. The CLI validates exact fields and computes a
canonical scope digest.

```bash
career-radar-implementer inspect-plan /path/to/task-plan.json
career-radar-implementer workspace-check \
  --root "/absolute/path/to/task-worktree" \
  --repository "SeoYeonn05/career-radar" \
  --branch "cr/15-example" \
  --base-sha "<full-git-sha>"
career-radar-implementer dry-run /path/to/task-plan.json
career-radar-implementer task-inspect /path/to/task-plan.json \\
  --task-store "$HOME/.career-radar"
career-radar-implementer approve-intent /path/to/task-plan.json \
  --store-dir "$HOME/.career-radar/implementer" \
  --task-store "$HOME/.career-radar"
```

`task-inspect` is read-only. It loads the specified Task Record through PR-B's Task Store,
checks the current `implement` eligibility verdict, and prints an execution key derived from
the repository, Task Record ID, issue, approval digest, approval epoch and v2 scope digest. The
numeric Task Record ID is part of the approved scope digest and is shown in the local TTY prompt;
the CLI does not accept an independent replacement ID. That
key is stable across status transitions within the same approval epoch and changes when the
approval or scope changes. It can identify a later v2 budget/journal sidecar, but it is not itself
a permission token and the existing CLI does not automatically start execution from it.

Workspace validation is read-only: it checks the resolved Git root, origin repository, current
branch, exact HEAD/base SHA and clean worktree. Approval intent creation validates the Workspace and Task Record before the prompt, then rechecks
both after the user confirms. It aborts without consuming the nonce if the branch/HEAD/worktree or
Task Record status, approval epoch, approval digest, or derived execution key changed during the
prompt. New intent records persist that Task Record snapshot for later stale-state detection;
legacy local audit records remain readable. This still does not grant execution permission.

## Local TTY approval intent

```bash
career-radar-implementer approve-intent /path/to/task-plan.json \
  --store-dir "$HOME/.career-radar/implementer"
```

The TTY shows the design and scope digests, allowed and protected paths, test argv, container
image, network and mount policies, environment-variable names, action list, limits, expiry and
host Claude risk. Approval requires typing exactly `APPROVE <task_id>`.

This operation:
1. Verifies the exact clean Workspace.
2. Requests the explicit local TTY confirmation.
3. Consumes a globally unique nonce under a separate lock.
4. Writes a private approval-intent record atomically.

The record is deliberately marked `signer_status=pending_spike_3` and
`execution_permitted=false`. It does not authorize Claude writes.

## Budget status and crash reconciliation

```bash
career-radar-implementer budget-status 15-example \
  --store "$HOME/.career-radar/implementer/tasks"
```

The execution store persists a task's limits, separate review/repair counters, start/deadline,
call reservations, completed call outcomes and estimated costs. A call ID is reserved before an
external call starts. Results are idempotent: repeating the same outcome does not add cost twice;
a conflicting outcome is refused.

If the process stopped after reserving a call but before recording its result, the unresolved
call blocks new Claude calls. Do not blindly retry it. First inspect the task and, only when the
result truly cannot be recovered, use the TTY reconciliation command:

```bash
career-radar-implementer reconcile-unknown 15-example interrupted-call-id \
  --store "$HOME/.career-radar/implementer/tasks"
```

The exact phrase is `MARK UNKNOWN <task_id> <call_id>`. This records an unknown-cost outcome and
blocks later Claude calls under the current budget policy. A new task approval and budget are
required to continue.

## Test snapshot and container runner

The container runner accepts only a `TestSnapshot` produced from an exact approved file manifest.
It copies only listed regular files, rejects symlinks, credential/data paths and executable files,
checks the copied manifest digest, then mounts that read-only snapshot. It does not mount the
whole user Workspace.

The runtime remains disabled by default. Docker/Podman command construction and unit tests do
not prove macOS VM, bind-mount, network, HOME, key or credential isolation. The macOS spike must
verify those properties before setting `runtime_verified=true` in a controlled policy.

## Git orchestrator

The Git helper functions require a Task-bound action policy and exact Workspace identity:

- Commit stages only the literal changed-path allowlist, requires a clean index, and invokes
  fresh scope checks before and after staging.
- Push is a normal fast-forward push. It verifies the remote ref before and after publication.
- Draft PR creation first checks for an existing PR and reuses it only when the head SHA, base
  branch and Draft state all match.
- An unclear remote result is never blindly retried.

These are orchestrator helpers, not public autonomous entry points. No CLI code currently wires
them into a running Task Record v2 state machine.

## Remaining integration and activation gates

The PR-B read-only integration is in place, but it is not the final Task Record v2 lifecycle:

1. Introduce a Task Record schema-v2 document with separate design-review, implementation-review
   and repair counters. Keep schema-v1 records readable for inspection only; never infer or
   auto-promote v1 usage into v2 counters.
2. Add explicit create/re-approve flows for v2 tasks. Each new approval must bind the exact
   design/config/scope/policy, base SHA, expiry, nonce and Task Record approval epoch. No reused
   approval digest or nonce.
3. Connect every reserved/completed v2 Claude call and execution journal event to the
   approval-epoch-scoped execution key produced by `task-inspect`. Re-read the Task Store and
   revalidate state/epoch/eligibility before every action.
4. Add action-specific eligibility for tests, commit, push and Draft PR. A scope allow-list alone
   is not authorization; PR-B's current API deliberately returns
   `SEPARATE_APPROVAL_REQUIRED` for those actions.
5. Add end-to-end tests for v1 read-only compatibility, v2 task creation/re-approval, stale
   approval, epoch closure/reopening, changed base SHA/scope, unknown-cost interruption, and
   replayed nonce.
6. Verify signing-key custody with Spike-3 and macOS container isolation with Spike-1.
7. Separately request first write-mode activation and explicit host-risk acceptance before
   enabling Claude host writes. The container runner remains disabled until its macOS spike passes.

Until these items are complete, `execute`, Claude host writes and container test execution remain
disabled. The current CLI supports safe inspection, Workspace verification, non-executable local
approval-intent capture, budget accounting and crash reconciliation only.
