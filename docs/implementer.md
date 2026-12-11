# Issue #15 local implementer foundations

This document describes the independent foundations in PR #22. It does not claim that the full
Task Record v2 executor is enabled. PR-B / Issue #18 must be merged and its API integrated before
the final execution flow can be enabled.

## Safety and merge gates

- This PR is a Draft PR and must not be merged until Issue #18 / PR-B has been reviewed,
  verified, and merged first.
- The current implementation has no Task Record v2 adapter to PR-B. Approval intents and budget
  records are separate local stores until that integration is implemented.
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

The `scope` object is bound to the exact task, `owner/repo`, absolute Workspace, feature branch,
base branch and full base SHA, design/config digests, allow/protected paths, test argv, pinned
container image digest, test network policy (`none`), Claude network policy
(`host_unrestricted`), mount policy, allowed environment-variable **names**, allowed actions,
limits digest, and policy digest.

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
  "expires_at": "2026-12-12T04:00:00+09:00",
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
```

Workspace validation is read-only: it checks the resolved Git root, origin repository, current
branch, exact HEAD/base SHA and clean worktree. Approval intent creation runs the same validation
again immediately before prompting.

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

## Deferred integration

After PR-B merges:
1. Add the Task Record v2 adapter and v1 read-only compatibility.
2. Re-validate approval against PR-B's actual state/epoch execution API.
3. Connect journal execution IDs and budget snapshots to the PR-B task store.
4. Verify signer custody with Spike-3 and container isolation with Spike-1.
5. Add end-to-end integration tests.
6. Separately request first write-mode activation and explicit host-risk acceptance.

Until those items are complete, this PR is a tested foundation and CLI for inspection, workspace
verification, approval-intent capture, and recovery accounting, not an enabled autonomous writer.
