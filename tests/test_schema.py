"""Upgrading the state database: every file ends with the same tables, and a step runs once or not at all."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from rrm.web import schema

FIXTURES = sorted((Path(__file__).parent / "fixtures").glob("web-*.sql"))


def shape(conn: sqlite3.Connection) -> dict[str, set[str]]:
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
    return {t: {r[1] for r in conn.execute(f"PRAGMA table_info({t})")} for t in tables}


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda p: p.stem)
def test_an_old_file_gets_the_tables_of_a_new_one(fixture: Path) -> None:
    old, new = sqlite3.connect(":memory:"), sqlite3.connect(":memory:")
    old.executescript(fixture.read_text())
    schema.upgrade(old)
    schema.upgrade(new)
    assert {t: shape(new)[t] - shape(old)[t] for t in shape(new)} == {t: set() for t in shape(new)}


def test_a_later_step_runs_once_and_a_failed_one_leaves_the_file_as_it_was(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = sqlite3.connect(tmp_path / "s.db")
    schema.upgrade(conn)

    def add(c: sqlite3.Connection) -> None:
        c.execute("ALTER TABLE teams ADD COLUMN colour TEXT")

    def fail(c: sqlite3.Connection) -> None:
        raise RuntimeError("no")

    monkeypatch.setattr(schema, "STEPS", (*schema.STEPS, add, fail))
    with pytest.raises(RuntimeError):
        schema.upgrade(conn)
    assert "colour" not in shape(conn)["teams"]
    monkeypatch.setattr(schema, "STEPS", schema.STEPS[:-1])
    schema.upgrade(conn)
    schema.upgrade(conn)  # a second run of `add` would fail: the column exists
    assert "colour" in shape(conn)["teams"]


def test_passkeys_from_before_ml_dsa_stay_es256() -> None:
    conn = sqlite3.connect(":memory:")
    schema._first(conn)
    conn.execute("INSERT INTO passkeys(user_id, cred_id, x, y, name, created_at) VALUES (1, 'c', 'aa', 'bb', 'laptop', '')")
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    schema.upgrade(conn)
    assert conn.execute("SELECT alg, x, y, pub FROM passkeys").fetchall() == [("ES256", "aa", "bb", "")]


def test_two_processes_may_open_an_old_file_at_once(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "s.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(FIXTURES[0].read_text())

    def start(_: int) -> None:
        conn = sqlite3.connect(path)
        schema.upgrade(conn)
        conn.close()

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(start, range(8)))
