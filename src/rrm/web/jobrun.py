"""One run of a job: what its handler works with, and how it puts a result in the outbox."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from . import connect, outbox
from .metrics import TimedLLM

if TYPE_CHECKING:
    from .worker import Worker


class JobSkipped(Exception):
    """Job finished without producing output; the message is kept as a note."""


class JobRun:
    def __init__(self, worker: Worker, project: dict[str, Any], job: dict[str, Any]) -> None:
        self.worker, self.db, self.root = worker, worker.db, worker.root
        self.project, self.policy, self.job, self.ref = project, project["policy"], job, job["ref"]

    def llm(self, model: str = "") -> TimedLLM:
        return TimedLLM(connect.project_llm(self.project, model), self.worker.timings, self.project["slug"], (self.db, self.project))

    def superseded(self) -> bool:
        """A newer job for the same target is waiting, i.e. a push arrived while this one ran (or was retrying)."""
        return bool(self.db.one("SELECT 1 FROM jobs WHERE project_id=? AND kind=? AND ref=? AND status='queued' AND id>?",
                                (self.project["id"], self.job["kind"], self.ref, self.job["id"])))

    def queue(self, kind: str, *, auto: bool, title: str, url: str, verdict: str = "", close: bool = False, **content: Any) -> None:
        """Put the result in the outbox, in place of older undecided ones for the same target."""
        project, ref = self.project, self.ref
        auto = auto and not (close and self.policy["close_approvals_required"] > 1)
        with self.db.tx():
            outbox.supersede(self.db, project["id"], kind, ref)
            item = outbox.add(self.db, project["id"], self.job["id"], kind, ref, title=title, url=url, verdict=verdict, close=close, **content)
            who = "" if auto else outbox.least_loaded(self.db, self.policy["assign_to"])
            if auto:
                item.approve_by_policy()
            elif who:
                item.assign(who)
        if not auto:
            if who:
                title = f"{title or ref} (assigned to {who})"
            self.worker.notifier.emit("outbox_pending", project, f"[{project['slug']}] {kind.replace('_', ' ')} waiting for approval",
                                      f"{title or ref}\nVerdict: {verdict or '-'}\n{url}", {"outbox_id": item.id, "ref": ref, "url": url})
