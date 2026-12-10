---
name: sqlite-data-layer
description: Design or modify Career Radar's SQLite schema, queries, migrations, repositories, and persistence tests.
---

# SQLite data layer standards

- Keep SQLite as the local source of truth; do not introduce a database server.
- Enable `PRAGMA foreign_keys = ON` for every connection.
- Use parameterized queries for every value; never concatenate external data into SQL.
- Use transactions for multi-step writes and roll back on failure.
- Define primary keys, foreign keys, NOT NULL constraints, and unique constraints from real domain rules.
- Add indexes for demonstrated query patterns, not speculatively.
- Store timestamps consistently as UTC ISO 8601.
- Preserve raw source facts separately from AI-generated evaluations. Record source URL, source name, and fetched timestamp.
- Make migrations explicit and versioned. Never silently drop or rewrite user data.
- Test duplicate detection, foreign-key behavior, rollback behavior, and migration from the previous schema.
- Keep database access separate from job parsing and AI analysis.
