"""Base SQLite store with WAL, FTS5 helpers, and metadata provenance."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


SCHEMA_VERSION = "1"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def sanitize_fts_query(query: str) -> str:
    """Turn arbitrary user/code query text into a safe FTS5 MATCH expression."""
    tokens = re.findall(r"[A-Za-z0-9_]+", query)
    if not tokens:
        return ""
    # Deduplicate preserving order, cap at 12 terms to keep queries fast
    seen: set[str] = set()
    unique: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if low not in seen and len(low) >= 2:
            seen.add(low)
            unique.append(tok)
        if len(unique) >= 12:
            break
    if not unique:
        unique = tokens[:4]
    return " OR ".join(f'"{t}"' for t in unique)


class SQLiteBaseStore:
    db_type: str = "base"

    def __init__(
        self,
        path: str | Path,
        *,
        project_id: str = "default",
        origin_id: str = "local",
        read_only: bool = False,
    ) -> None:
        self.path = Path(path)
        self.project_id = project_id
        self.origin_id = origin_id
        self.read_only = read_only
        if not read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(str(self.path))
        else:
            self.conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        self.conn.row_factory = sqlite3.Row
        if not read_only:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self._init_meta()
            self._init_schema()
            self.conn.commit()

    def _init_meta(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        defaults = {
            "schema_version": SCHEMA_VERSION,
            "db_type": self.db_type,
            "project_id": self.project_id,
            "origin_id": self.origin_id,
            "updated_at": utc_now_iso(),
        }
        for k, v in defaults.items():
            self.conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)",
                (k, v),
            )

    def _init_schema(self) -> None:
        raise NotImplementedError

    def touch_updated(self) -> None:
        if not self.read_only:
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES ('updated_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (utc_now_iso(),),
            )

    def get_meta(self) -> dict[str, str]:
        rows = self.conn.execute("SELECT key, value FROM meta").fetchall()
        return {r["key"]: r["value"] for r in rows}

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> SQLiteBaseStore:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
