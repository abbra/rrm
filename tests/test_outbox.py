"""The outbox state machine: which steps are possible, and that approvals belong to one exact content."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from rrm.web import outbox
from rrm.web.db import WebDB

ONE = {"approvals_required": 1, "close_approvals_required": 1}
TWO = {"approvals_required": 2, "close_approvals_required": 1}


@pytest.fixture
def item(tmp_path: Path) -> outbox.Pending:
    db = WebDB(tmp_path / "web.db")
    pid = db.save_project({"slug": "demo", "forge": "github", "repo": "a/b"}, None)
    return outbox.add(db, pid, None, "issue_triage", "1", body="x", labels=["bug"], detail={"summary": "s"})


def failed(item: outbox.Pending, policy: dict[str, Any]) -> outbox.Failed:
    step: outbox.Item = item
    for who in ("ann", "bob")[:policy["approvals_required"]]:
        assert isinstance(step, outbox.Undecided)
        step = step.approve(who, policy)
    assert isinstance(step, outbox.Approved)
    return step.claim().failed({"done": ["comment"]}, "boom")


@pytest.mark.parametrize("change", [{"body": "y"}, {"labels": ["bug", "z"]}, {"close": True}, {"duplicate_of": "7"}, {"verdict": "duplicate"},
                                    {"detail": {"summary": "s", "dismissed": ["f1"]}}])
def test_any_change_of_the_content_voids_the_votes(item: outbox.Pending, change: dict[str, Any]) -> None:
    item.approve("ann", TWO)
    revised = item.revise(lambda _: change)
    assert "approvals" not in revised.row["detail"]
    assert isinstance(revised.approve("bob", TWO), outbox.Pending)  # bob alone is not enough


def test_saving_without_a_change_keeps_the_votes(item: outbox.Pending) -> None:
    item.approve("ann", TWO)
    item.revise(lambda row: {"body": row["body"]})
    assert isinstance(item.approve("bob", TWO), outbox.Approved)


def test_an_edit_that_lost_the_race_against_an_approval_is_refused(item: outbox.Pending) -> None:
    item.approve("ann", ONE)
    with pytest.raises(outbox.WrongState):
        item.revise(lambda _: {"body": "never approved"})
    assert item.db.get_outbox(item.id)["body"] == "x"  # type: ignore[index]


def test_an_unchanged_failed_item_is_retried_without_new_votes(item: outbox.Pending) -> None:
    assert isinstance(failed(item, TWO).approve("ann", TWO), outbox.Approved)


def test_a_failed_item_that_was_edited_needs_its_votes_again(item: outbox.Pending) -> None:
    edited = failed(item, TWO).revise(lambda _: {"body": "new"})
    after = edited.approve("ann", TWO)
    assert isinstance(after, outbox.Failed) and after.row["result"] == {"done": ["comment"]}  # done steps are not repeated later
    with pytest.raises(outbox.AlreadyVoted):
        after.approve("ann", TWO)
    assert isinstance(after.approve("bob", TWO), outbox.Approved)


def test_a_publication_is_recorded_even_when_its_claim_was_released(item: outbox.Pending) -> None:
    claim = item.approve_by_policy().claim()
    assert outbox.release_orphans(item.db, []) == 1
    claim.published({"done": []})  # else it would be posted twice
    assert outbox.claim_next(item.db) is None


@pytest.mark.parametrize("state", [outbox.Approved, outbox.Failed, outbox.Published])
def test_loading_checks_the_state(item: outbox.Pending, state: type[outbox.Item]) -> None:
    with pytest.raises(outbox.WrongState):
        outbox.load(item.db, item.id, state)
    with pytest.raises(outbox.NotFound):
        outbox.load(item.db, 999, state)


def test_notes_leave_votes_and_other_details_alone(item: outbox.Pending) -> None:
    item.approve("ann", TWO)
    item.escalate("eve")
    row = item.db.get_outbox(item.id)
    assert row and row["assignee"] == "eve" and row["detail"]["approvals"] == ["ann"] and row["detail"]["summary"] == "s"
