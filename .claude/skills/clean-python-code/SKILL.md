---
name: clean-python-code
description: Apply pragmatic clean-code standards when creating, editing, reviewing, or refactoring Python in Career Radar. Use for implementation and cleanup tasks; avoid broad rewrites.
---

# Pragmatic clean Python

1. Make the smallest change that solves the stated requirement. Do not refactor unrelated code.
2. Prefer simple control flow, early returns, descriptive names, and cohesive functions. Extract helpers only when they remove real duplication or clarify a concept.
3. Avoid premature abstractions, generic frameworks, unnecessary classes, and clever one-liners.
4. Use type hints for public functions and dataclasses or Pydantic only when validation or structure justifies them.
5. Separate I/O from business logic. Keep network calls, parsing, analysis, and persistence independently testable.
6. Validate external input at boundaries. Handle timeouts, rate limits, malformed responses, missing fields, and database errors explicitly.
7. Use parameterized SQL, transactions, stable identifiers, and explicit uniqueness rules. Never interpolate external values into SQL.
8. Avoid hidden global state. Pass configuration and dependencies explicitly when practical.
9. Add tests for changed behavior and important edge cases.
10. Inspect the diff for dead code, duplicated logic, unnecessary dependencies, secret leakage, and out-of-scope changes.

## Output
State the design choice briefly, implement the change, run focused checks, and report meaningful results and known limitations.
