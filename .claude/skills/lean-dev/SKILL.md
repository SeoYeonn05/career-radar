---
name: lean-dev
description: A token-conscious workflow for a bounded coding task. Invoke explicitly with /lean-dev when prioritizing efficient context and usage.
disable-model-invocation: true
---

# Lean development workflow

1. Restate the requested outcome in one sentence and identify the smallest relevant file set.
2. Inspect only the files needed. Search narrowly; do not dump the whole repository or large files.
3. If requirements are clear, implement directly. Ask at most one focused question only when a blocking decision cannot be inferred safely.
4. Do not spawn subagents or agent teams unless work is genuinely independent and the benefit exceeds the extra usage.
5. Do not browse or call MCP tools unless current external information or an integration is necessary.
6. Reuse existing dependencies and patterns. Do not add packages for trivial functionality.
7. Run the smallest relevant test or check once. If it fails, inspect the relevant failure and make a targeted fix.
8. Keep tool output short. For long logs, filter to the error and nearby lines.
9. At the end, report files changed, checks run, results, and next action compactly.
10. Never skip necessary security checks or tests solely to save usage.
