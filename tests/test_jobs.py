"""Rules of the job states that the API tests do not reach: who may end a job, and what is saved together."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from rrm.web import intake, jobs
from rrm.web.db import WebDB
from rrm.web.typestate import WrongState
from rrm.web.webhooks import WebhookEvent


def pair(tmp_path: Path) -> tuple[WebDB, WebDB, int]:
    a, b = WebDB(tmp_path / "web.db"), WebDB(tmp_path / "web.db")
    return a, b, a.save_project({"slug": "demo", "forge": "github", "repo": "a/b"}, None)


def claimed(db: WebDB) -> jobs.Running:
    run = jobs.claim(db)
    assert run
    return run


def test_a_late_result_does_not_end_the_run_of_another_instance(tmp_path: Path) -> None:
    a, b, pid = pair(tmp_path)
    jobs.enqueue(a, pid, "sync_issues")
    late = claimed(a)
    b.heartbeat()
    assert b.reap_orphans() == 1  # a has not beaten: taken for dead
    now = claimed(b)
    with pytest.raises(WrongState):
        late.failed("timeout")
    assert b.one("SELECT status, error, attempts FROM jobs") == {"status": "running", "error": "", "attempts": 2}
    now.done()


def test_a_late_result_counts_while_nobody_else_runs_the_job(tmp_path: Path) -> None:
    a, b, pid = pair(tmp_path)
    jobs.enqueue(a, pid, "sync_issues")
    late = claimed(a)
    b.heartbeat()
    b.reap_orphans()
    late.done("synced")
    assert jobs.claim(b) is None


def test_a_job_is_tried_three_times(tmp_path: Path) -> None:
    db, _, pid = pair(tmp_path)
    jid = jobs.enqueue(db, pid, "sync_issues")
    seen = []
    for _ in range(3):
        db.x("UPDATE jobs SET run_after=created_at")
        seen.append(type(claimed(db).failed("down")))
    assert seen == [jobs.Queued, jobs.Queued, jobs.Failed]
    jobs.load(db, jid, jobs.Retryable).retry()
    assert claimed(db).row["attempts"] == 1


def test_an_event_is_not_recorded_when_its_job_cannot_be(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db, _, pid = pair(tmp_path)
    ev = WebhookEvent("pull_request", "opened", "d1", ref="7", raw_event="pull_request")
    with monkeypatch.context() as m:
        m.setattr(jobs, "enqueue", lambda *a: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            intake._process(db, db.get_project(pid), ev)
    assert intake._process(db, db.get_project(pid), ev)["job_id"]  # the forge's next try is not a duplicate


def test_the_demo_data_can_be_made(tmp_path: Path) -> None:
    root = Path(__file__).parent.parent
    for more, says in ([], "seeded"), (["--more"], "added"):
        done = subprocess.run([sys.executable, str(root / "deploy" / "demo_seed.py"), str(tmp_path), *more], capture_output=True,
                              text=True, timeout=60, env={**os.environ, "PYTHONPATH": str(root / "src")})
        assert says in done.stdout + done.stderr, done.stderr
    db = WebDB(tmp_path / "web.db")
    assert {r["status"] for r in db.q("SELECT status FROM outbox")} == {"pending", "published", "dropped"}
