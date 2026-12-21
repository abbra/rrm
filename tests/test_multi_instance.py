"""Two WebDB objects on one file stand in for two server processes sharing a data directory."""

from __future__ import annotations

from pathlib import Path

from rrm.web.db import WebDB


def pair(tmp_path: Path) -> tuple[WebDB, WebDB, int]:
    a, b = WebDB(tmp_path / "web.db"), WebDB(tmp_path / "web.db")
    return a, b, a.save_project({"slug": "demo", "forge": "github", "repo": "a/b"}, None)


def test_a_job_is_claimed_by_exactly_one_instance(tmp_path: Path) -> None:
    a, b, pid = pair(tmp_path)
    a.enqueue_job(pid, "sync_issues")
    got = [a.claim_job(), b.claim_job()]
    assert sum(g is not None for g in got) == 1
    assert a.one("SELECT owner FROM jobs")["owner"] == (a.instance if got[0] else b.instance)


def test_an_approved_item_is_published_by_exactly_one_instance(tmp_path: Path) -> None:
    a, b, pid = pair(tmp_path)
    oid = a.add_outbox(pid, None, "pr_review", "1", body="x")
    a.x("UPDATE outbox SET status='approved' WHERE id=?", (oid,))
    assert sum(g is not None for g in (a.claim_approved(), b.claim_approved())) == 1


def test_only_work_of_dead_instances_is_returned_to_the_queue(tmp_path: Path) -> None:
    a, b, pid = pair(tmp_path)
    a.heartbeat()
    b.heartbeat()
    a.enqueue_job(pid, "sync_issues")
    assert a.claim_job()
    b.enqueue_job(pid, "sync_issues")
    assert b.claim_job()
    assert a.reap_orphans() == 0  # both alive: b's job is not stolen on a's startup
    b.x("UPDATE instances SET beat = beat - 100 WHERE id=?", (b.instance,))  # b stops beating
    assert a.reap_orphans() == 1
    assert [r["status"] for r in a.q("SELECT status FROM jobs ORDER BY id")] == ["running", "queued"]


def test_clean_shutdown_releases_claims_immediately(tmp_path: Path) -> None:
    a, b, pid = pair(tmp_path)
    a.heartbeat()
    a.enqueue_job(pid, "sync_issues")
    assert a.claim_job()
    a.leave()
    assert b.claim_job()


def test_lease_goes_to_one_instance_until_it_expires(tmp_path: Path) -> None:
    a, b, _ = pair(tmp_path)
    assert a.lease("maintenance", 60) and not b.lease("maintenance", 60)
    assert a.lease("maintenance", 60)  # the holder may renew
    a.x("UPDATE leases SET until = 0")
    assert b.lease("maintenance", 60) and not a.lease("maintenance", 60)


def test_live_updates_notice_another_instances_writes(tmp_path: Path) -> None:
    a, b, pid = pair(tmp_path)
    seen = a.wait_change(-1, 0)  # settle the baseline
    assert a.wait_change(seen, 0.01) == seen
    b.enqueue_job(pid, "sync_issues")
    assert a.wait_change(seen, 0.01) > seen
