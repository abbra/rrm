"""A needinfo request: it exists only while the flag is set, and gets one reminder and one close at most."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from rrm.web import needinfo, outbox
from rrm.web.db import WebDB
from rrm.web.typestate import WrongState

ONE = {"approvals_required": 1, "close_approvals_required": 1}


@pytest.fixture
def project(tmp_path: Path) -> dict[str, Any]:
    db = WebDB(tmp_path / "web.db")
    pid = db.save_project({"slug": "bz", "forge": "bugzilla", "repo": "Fedora", "host": "https://bugzilla.example.org",
                           "policy": {"needinfo_flag": True, "needinfo_remind_days": 7, "needinfo_close_days": 5}}, None)
    item = publish(outbox.add(db, pid, None, "issue_triage", "5", body="Which version?", detail={"needinfo": "bob@example.org"}), {"needinfo": "set"})
    db.x("UPDATE outbox SET published_at=? WHERE id=?", ((datetime.now(timezone.utc) - timedelta(days=8)).isoformat(), item.id))
    return {**db.get_project(pid), "db": db}  # type: ignore[dict-item]


def publish(item: outbox.Item, result: dict[str, Any]) -> outbox.Published:
    assert isinstance(item, outbox.Pending)
    approved = item.approve("ann", ONE)
    assert isinstance(approved, outbox.Approved)
    return approved.claim().published(result)


def request(project: dict[str, Any]) -> needinfo.Request:
    found = needinfo.find(project["db"], project["id"], "5")
    assert found
    return found


def test_the_schedule_and_an_admin_cannot_both_queue_a_reminder(project: dict[str, Any]) -> None:
    by_worker, by_admin = request(project), request(project)  # both looked before either acted
    assert by_worker.follow_up(project) and by_admin.remind(project, "admin") is None
    assert by_worker.follow_up(project) is None
    assert by_admin.propose_close(project, "admin", 8) is None  # the reminder has not gone out yet


def test_no_reminder_is_scheduled_once_a_close_was_proposed(project: dict[str, Any]) -> None:
    assert request(project).propose_close(project, "admin", 8)
    assert request(project).follow_up(project) is None and request(project).remind(project, "admin") is None


def test_a_dropped_reminder_comes_back_only_by_hand(project: dict[str, Any]) -> None:
    reminder = request(project).follow_up(project)
    assert reminder
    reminder.drop("ann")
    assert request(project).follow_up(project) is None
    assert request(project).remind(project, "admin")


def test_nothing_can_be_done_with_a_request_that_was_cleared_meanwhile(project: dict[str, Any]) -> None:
    held = request(project)
    request(project).cleared()
    assert needinfo.find(project["db"], project["id"], "5") is None
    for step in (lambda: held.remind(project, "admin"), lambda: held.follow_up(project), lambda: held.snooze(3),
                 lambda: held.set_message(project, "x"), lambda: held.reassigned("eve"), held.cleared):
        with pytest.raises(WrongState, match="cleared"):
            step()


def test_a_reassigned_request_remembers_everybody_it_asked(project: dict[str, Any]) -> None:
    held = request(project)
    held.reassigned("eve")
    held.reassigned("joe")  # through the same, by now outdated, object
    assert request(project).who == "joe" and request(project).row["detail"]["reassigned_from"] == ["bob@example.org", "eve"]
