"""The life of a job, one class per state; every change of a stored job goes through these methods.

    queued --claim--> running --done--> done
      |  ^               |
      |  +---failed (attempts left), deferred, or the instance died
      |  |               |
      |  +----retry--- failed (no attempts left)
      |  |
      +--+-cancel/retry-- cancelled
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, TypeVar

from .db import WebDB, now_iso
from .typestate import NotFound, Row, Stored, WrongState

MAX_ATTEMPTS = 3


class Job(Stored):
    table, what = "jobs", "job"

    def _read(self) -> Row | None:
        row = super()._read()
        if row:
            row["payload"] = json.loads(row.pop("payload_json"))
        return row


class Queued(Job):
    status = "queued"

    def claim(self) -> Running:
        with self._current() as row:
            return Running(self.db, self._write(status="running", attempts=row["attempts"] + 1, started_at=now_iso(), owner=self.db.instance))

    def cancel(self, actor: str) -> Cancelled:
        with self._current():
            return Cancelled(self.db, self._write(status="cancelled", finished_at=now_iso(), error=f"cancelled by {actor}"))

    def prioritise(self, priority: int) -> Queued:
        with self._current():
            return Queued(self.db, self._write(priority=priority))


class Running(Job):
    """A claimed job. Only the run that claimed it can end it."""

    status = "running"

    def _end(self, **columns: Any) -> Row:
        # "queued" too: another instance may have taken us for dead and released the claim, but this is what happened
        with self._current("queued") as row:
            if (row["owner"], row["attempts"]) != (self.row["owner"], self.row["attempts"]):
                raise WrongState("job was given to another worker")
            return self._write(**columns)

    def done(self, note: str = "") -> Done:
        return Done(self.db, self._end(status="done", error=note, finished_at=now_iso()))

    def failed(self, error: str) -> Queued | Failed:
        """Try again a little later, or give up after MAX_ATTEMPTS."""
        n = self.row["attempts"]
        if n < MAX_ATTEMPTS:
            return self._again(error, 30 * n, n)
        return Failed(self.db, self._end(status="failed", error=error, finished_at=now_iso()))

    def deferred(self, reason: str, seconds: int) -> Queued:
        """Not a failure: wait, and do not use up an attempt."""
        return self._again(reason, seconds, self.row["attempts"] - 1)

    def _again(self, error: str, seconds: int, attempts: int) -> Queued:
        run_after = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).replace(microsecond=0).isoformat()
        return Queued(self.db, self._end(status="queued", error=error, run_after=run_after, attempts=attempts))


class Done(Job):
    status = "done"


class Retryable(Job):
    """Ended without a result."""

    def retry(self) -> Queued:
        with self._current():
            return Queued(self.db, self._write(status="queued", attempts=0, error="", run_after=now_iso(), finished_at=""))


class Failed(Retryable):
    status = "failed"


class Cancelled(Retryable):
    status = "cancelled"


STATES: dict[str, type[Job]] = {s.status: s for s in (Queued, Running, Done, Failed, Cancelled)}
S = TypeVar("S", bound=Job)


def load(db: WebDB, job_id: int, state: type[S]) -> S:
    """The job, which must be in `state` (or in one of the states below it)."""
    row = Job(db, {"id": job_id})._read()
    if not row:
        raise NotFound("job not found")
    job = STATES[row["status"]](db, row)
    if not isinstance(job, state):
        raise WrongState(f"job is {row['status']}")
    return job


def enqueue(db: WebDB, project_id: int, kind: str, ref: str = "", payload: Row | None = None) -> int:
    """Queue a job; an identical queued job (same project/kind/ref) is reused and its payload refreshed."""
    text = json.dumps(payload or {})
    with db.tx():
        dup = db.one("SELECT id FROM jobs WHERE project_id=? AND kind=? AND ref=? AND status='queued'", (project_id, kind, ref))
        if dup:
            db.x("UPDATE jobs SET payload_json=? WHERE id=?", (text, dup["id"]))
            return dup["id"]
        return db.x("INSERT INTO jobs(project_id, kind, ref, payload_json, run_after, created_at) VALUES (?,?,?,?,?,?)",
                    (project_id, kind, ref, text, now_iso(), now_iso())).lastrowid  # type: ignore[return-value]


def claim(db: WebDB, job_id: int | None = None) -> Running | None:
    """Take the next ready job (or this one, if it is ready); each job goes to exactly one instance."""
    while row := db.one("SELECT id FROM jobs WHERE status='queued' AND run_after <= ? AND (? IS NULL OR id=?) "
                        "ORDER BY priority DESC, id LIMIT 1", (now_iso(), job_id, job_id)):
        try:
            return load(db, row["id"], Queued).claim()
        except (NotFound, WrongState):
            continue  # another worker was faster
    return None


def redact(db: WebDB, job_id: int, mask: Callable[[str], str]) -> None:
    """Mask a person's data in the payload of a job of any state."""
    with db.tx():
        r = db.one("SELECT payload_json FROM jobs WHERE id=?", (job_id,))
        if r:
            db.x("UPDATE jobs SET payload_json=? WHERE id=?", (mask(r["payload_json"]), job_id))


def release_orphans(db: WebDB, alive: list[str]) -> int:
    """Jobs that a dead instance was running go back to the queue."""
    marks = ",".join("?" * len(alive))
    return db.x(f"UPDATE jobs SET status='queued' WHERE status='running' AND owner NOT IN ({marks})", alive).rowcount
