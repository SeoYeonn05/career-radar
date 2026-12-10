"""SQLite connection setup.

`connect()` opens a connection; the caller owns closing it (for example with
`contextlib.closing`). Other functions in this package take a connection as a
parameter, so tests can inject an in-memory one.
"""

import sqlite3
from pathlib import Path

# connection.py -> database -> career_radar -> src -> project root
PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "career_radar.db"
DEFAULT_TIMEOUT_SECONDS = 5.0
MEMORY = ":memory:"


def connect(
    path: str | Path = DEFAULT_DB_PATH,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> sqlite3.Connection:
    """Open a connection with foreign keys on and Row results.

    The connection is in autocommit mode (`isolation_level=None`), so
    transactions are always explicit `BEGIN` ... `COMMIT`/`ROLLBACK`; Python
    never opens or commits one implicitly, even around DDL.
    """
    if str(path) != MEMORY:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=timeout, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn
