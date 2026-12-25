"""The life of an outbox item, one class per state; every change of a stored item goes through these methods.

    pending --approve--> approved --claim--> publishing --published--> published
       |                    |  ^                 |
       +------drop----------+  +----approve--- failed   (failed can also be dropped)
       v
    dropped

A state only has the methods that are legal in it, so the type checker finds a wrong step. Each method reads the row
again inside its transaction and raises `WrongState` when somebody else moved the item since it was loaded.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, ClassVar, Iterator, TypeVar

from .db import WebDB, now_iso

Row = dict[str, Any]
CONTENT = ("body", "labels", "close", "duplicate_of", "verdict", "detail")  # what an approver reads and agrees to


class NotFound(LookupError):
    def __init__(self) -> None:
        super().__init__("outbox item not found")


class WrongState(ValueError):
    """The item is not in a state that allows this change."""


class AlreadyVoted(WrongState):
    pass


@dataclass(frozen=True)
class Item:
    db: WebDB
    row: Row
    status: ClassVar[str] = ""

    @property
    def id(self) -> int:
        return self.row["id"]

    @contextmanager
    def _current(self, *also: str) -> Iterator[Row]:
        """The row as it is now, locked until the block ends; the item must still be in this state (or in one of `also`)."""
        with self.db.tx():
            row = self.db.get_outbox(self.id)
            if not row:
                raise NotFound
            if row["status"] not in (self.status, *also):
                raise WrongState(f"item is {row['status']}, no longer {self.status}")
            yield row

    def _write(self, **columns: Any) -> Row:
        stored = {k + "_json" if k in ("labels", "detail", "result") else k:
                  json.dumps(v) if k in ("labels", "detail", "result") else v for k, v in columns.items()}
        self.db.x(f"UPDATE outbox SET {', '.join(f'{c}=?' for c in stored)} WHERE id=?", (*stored.values(), self.id))
        return self.db.get_outbox(self.id)  # type: ignore[return-value]

    def _annotate(self, **notes: Any) -> Row:
        """Set (or with None remove) facts in `detail` that are no part of the approved content."""
        with self._current() as row:
            detail = {k: v for k, v in row["detail"].items() if k not in notes}
            return self._write(detail={**detail, **{k: v for k, v in notes.items() if v is not None}})


class Droppable(Item):
    def drop(self, actor: str) -> Dropped:
        with self._current():
            return Dropped(self.db, self._write(status="dropped", decided_by=actor, decided_at=now_iso(), auto=0, error=""))


class Undecided(Droppable):
    """Pending or failed: waits for a person, who may also change it."""

    def approve(self, actor: str, policy: dict[str, Any]) -> Approved | Undecided:
        """Count this person's approval; `Approved` once there are enough of them.

        A failed item whose content is still what was approved needs no new votes to be tried again."""
        with self._current() as row:
            need, votes = votes_needed(row, policy), list(row["detail"].get("approvals", []))
            if not row["decided_by"] and need > 1:
                if actor in votes:
                    raise AlreadyVoted(f"you already approved this item ({len(votes)} of {need} approvals)")
                votes.append(actor)
                row = self._write(detail={**row["detail"], "approvals": votes})
                if len(votes) < need:
                    return type(self)(self.db, row)
            return self._approved(actor, auto=False)

    def _approved(self, actor: str, auto: bool) -> Approved:
        return Approved(self.db, self._write(status="approved", decided_by=actor, decided_at=now_iso(), auto=int(auto), error=""))

    def revise(self, change: Callable[[Row], Row], *, by_hand: bool = True) -> Undecided:
        """Replace the content with what `change(row)` returns (any of CONTENT). Approvals were given to the old content, so they go.

        `by_hand` marks the text as edited, which stops it from being generated again."""
        with self._current() as row:
            new = {**{k: row[k] for k in CONTENT}, **change(row)}
            if new == {k: row[k] for k in CONTENT}:
                return self
            new["detail"] = {k: v for k, v in new["detail"].items() if k != "approvals"}
            return type(self)(self.db, self._write(**new, edited=int(by_hand or row["edited"]), decided_by="", decided_at=""))

    def assign(self, who: str) -> Undecided:
        with self._current():
            return type(self)(self.db, self._write(assignee=who))


class Pending(Undecided):
    status = "pending"

    def approve_by_policy(self) -> Approved:
        with self._current():
            return self._approved("auto-policy", auto=True)

    def escalate(self, who: str) -> None:
        with self.db.tx():
            self._annotate(escalated=now_iso())
            self.assign(who)

    def sla_alerted(self) -> None:
        self._annotate(sla_alerted=now_iso())


class Failed(Undecided):
    status = "failed"


class Approved(Droppable):
    status = "approved"

    def claim(self) -> Publishing:
        with self._current():
            return Publishing(self.db, self._write(status="publishing", owner=self.db.instance))


class Publishing(Item):
    status = "publishing"

    # "approved" too: another instance may have taken us for dead and released the claim, but this is what happened
    def published(self, result: Row) -> Published:
        with self._current("approved"):
            return Published(self.db, self._write(status="published", published_at=now_iso(), result=result, error=""))

    def failed(self, result: Row, error: str) -> Failed:
        with self._current("approved"):
            return Failed(self.db, self._write(status="failed", result=result, error=error))


class Published(Item):
    status = "published"

    def annotate(self, **notes: Any) -> None:
        self._annotate(**notes)

    def needinfo_cleared(self) -> None:
        with self._current() as row:
            self._write(result={**row["result"], "needinfo_cleared": now_iso()})


class Dropped(Item):
    status = "dropped"


STATES: dict[str, type[Item]] = {s.status: s for s in (Pending, Failed, Approved, Publishing, Published, Dropped)}
S = TypeVar("S", bound=Item)


def votes_needed(row: Row, policy: dict[str, Any]) -> int:
    return max(policy["approvals_required"], policy["close_approvals_required"] if row["close"] else 1)


def load(db: WebDB, item_id: int, state: type[S]) -> S:
    """The item, which must be in `state` (or in one of the states below it)."""
    row = db.get_outbox(item_id)
    if not row:
        raise NotFound
    item = STATES[row["status"]](db, row)
    if not isinstance(item, state):
        raise WrongState(f"item is {row['status']} and can no longer be changed" if state is not Failed
                         else f"item is {row['status']}; only failed items can be requeued")
    return item


def add(db: WebDB, *args: Any, **kwargs: Any) -> Pending:
    """`WebDB.add_outbox`, as an item."""
    return Pending(db, db.get_outbox(db.add_outbox(*args, **kwargs)))  # type: ignore[arg-type]


def supersede(db: WebDB, project_id: int, kind: str, ref: str) -> None:
    """A newer result replaces the undecided ones for the same target."""
    with db.tx():
        for r in db.q("SELECT id FROM outbox WHERE project_id=? AND kind=? AND target_ref=? AND status='pending'", (project_id, kind, ref)):
            load(db, r["id"], Pending).drop("system (superseded)")


def claim_next(db: WebDB) -> Publishing | None:
    """Take the oldest approved item for publishing; each item goes to exactly one instance."""
    while row := db.one("SELECT id FROM outbox WHERE status='approved' ORDER BY id LIMIT 1"):
        try:
            return load(db, row["id"], Approved).claim()
        except (NotFound, WrongState):
            continue  # another instance was faster
    return None


def redact(db: WebDB, item_id: int, mask: Callable[[str], str]) -> None:
    """Mask a person's data in an item of any state; a decision already made stands."""
    with db.tx():
        r = db.one("SELECT target_title, body, detail_json FROM outbox WHERE id=?", (item_id,))
        if r:
            db.x("UPDATE outbox SET target_title=?, body=?, detail_json=? WHERE id=?", (*map(mask, r.values()), item_id))


def release_orphans(db: WebDB, alive: list[str]) -> int:
    """Items that a dead instance was publishing go back to approved."""
    marks = ",".join("?" * len(alive))
    return db.x(f"UPDATE outbox SET status='approved' WHERE status='publishing' AND owner NOT IN ({marks})", alive).rowcount
