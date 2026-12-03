"""SQLite schema and read models. Repository owns all persistence operations."""

import sqlite3
from pathlib import Path

MIGRATIONS = sorted((Path(__file__).parent / "migrations").glob("*.sql"))


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > len(MIGRATIONS):
        conn.close()
        raise ValueError(f"Unsupported database schema {version}")
    for migration in MIGRATIONS[version:]:
        conn.executescript(migration.read_text())
    return conn
