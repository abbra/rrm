"""`WebDB.tx()`: several writes are one unit, for threads and for other processes on the same file."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from rrm.web import jobs
from rrm.web.db import WebDB


@pytest.fixture
def db(tmp_path: Path) -> WebDB:
    return WebDB(tmp_path / "web.db")


def actions(db: WebDB) -> list[str]:
    return [r["action"] for r in db.q("SELECT action FROM audit ORDER BY id")]


def test_an_error_undoes_every_write_including_nested_ones(db: WebDB) -> None:
    with pytest.raises(RuntimeError), db.tx():
        db.audit("a", "one")
        with db.tx():
            db.audit("a", "two")
        raise RuntimeError
    assert actions(db) == []
    db.audit("a", "three")  # and the connection is usable afterwards
    assert actions(db) == ["three"]


def test_a_failed_statement_leaves_no_transaction_open(db: WebDB, tmp_path: Path) -> None:
    db.x("INSERT INTO leases(name, owner, until) VALUES ('a', '', 0)")
    with pytest.raises(sqlite3.IntegrityError):
        db.x("INSERT INTO leases(name, owner, until) VALUES ('a', '', 0)")
    WebDB(tmp_path / "web.db").audit("other", "write")  # would time out on a held lock
    assert actions(db) == ["write"]


def test_a_job_log_line_does_not_commit_the_surrounding_transaction(db: WebDB) -> None:
    pid = db.save_project({"slug": "demo", "forge": "github", "repo": "a/b"}, None)
    job = jobs.enqueue(db, pid, "sync_issues")
    with pytest.raises(RuntimeError), db.tx():
        db.audit("a", "undone")
        db.add_job_log(job, "info", "line")
        raise RuntimeError
    assert "undone" not in actions(db)


def test_read_and_write_are_atomic_across_connections(db: WebDB, tmp_path: Path) -> None:
    db.x("INSERT INTO leases(name, owner, until) VALUES ('n', '', 0)")

    def bump(conn: WebDB) -> None:
        for _ in range(50):
            with conn.tx():
                n = conn.one("SELECT until FROM leases WHERE name='n'")["until"]
                conn.x("UPDATE leases SET until=? WHERE name='n'", (n + 1,))

    threads = [threading.Thread(target=bump, args=(c,)) for c in (db, WebDB(tmp_path / "web.db"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert db.one("SELECT until FROM leases WHERE name='n'")["until"] == 100


def test_waiting_pages_wake_once_per_transaction_and_not_for_reads(db: WebDB) -> None:
    seen = db.wait_change(-1, 0)
    with db.tx():
        db.q("SELECT 1")
    assert db.wait_change(seen, 0) == seen
    with db.tx():
        db.audit("a", "one")
        db.audit("a", "two")
    assert db.wait_change(seen, 0) == seen + 1
