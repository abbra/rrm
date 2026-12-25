"""Bugzilla needinfo requests that are still waiting for the reporter, across all projects.

A request is a published triage result that set the flag. While it is open, a reminder and then a close can be queued:

    waiting --remind--> reminder queued --published--> reminded --propose_close--> close proposed
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from . import outbox
from .db import WebDB, now_iso
from .typestate import Row

FOLLOWUPS = ("needinfo_reminder", "needinfo_close")


def _days_since(ts: str) -> float:
    return (datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds() / 86400


def _remind_text(project: dict[str, Any], message: str, days: int) -> str:
    """The reminder text of one needinfo request: its own message when an admin set one, else the project's."""
    return (message or project["policy"]["needinfo_remind_message"]).replace("{days}", str(days))


class Request(outbox.Published):
    """An open request; once the flag is cleared every method raises `WrongState`."""

    status, what = "open", "needinfo request"

    @staticmethod
    def _state(row: Row) -> str:
        result = row["result"] or {}
        return "open" if row["status"] == "published" and row["detail"].get("needinfo") and result.get("needinfo") and not result.get("needinfo_cleared") else "cleared"

    @property
    def ref(self) -> str:
        return self.row["target_ref"]

    @property
    def who(self) -> str:
        return self.row["detail"]["needinfo"]

    @property
    def days(self) -> float:
        return _days_since(self.row["published_at"])

    @property
    def snoozed_until(self) -> str:
        until = self.row["detail"].get("snooze_until") or ""
        return until if until > datetime.now(timezone.utc).isoformat() else ""  # an elapsed snooze is no snooze

    def _followups(self) -> list[Row]:
        """Reminders and close proposals of this request, oldest first."""
        return self.db.q("SELECT id, verdict, status, published_at FROM outbox WHERE project_id=? AND kind='issue_triage' AND target_ref=? "
                         "AND verdict IN (?,?) AND json_extract(detail_json, '$.request')=? ORDER BY id",
                         (self.row["project_id"], self.ref, *FOLLOWUPS, self.id))

    def _queue(self, project: Row, actor: str, verdict: str, **content: Any) -> outbox.Pending:
        item = outbox.add(self.db, project["id"], None, "issue_triage", self.ref, title=self.row["target_title"], url=self.row["target_url"], verdict=verdict, **content)
        self.db.audit(actor, verdict, f"{project['slug']} #{self.ref}")
        return item

    def remind(self, project: Row, actor: str) -> outbox.Pending | None:
        """Queue a reminder; None when a reminder or a close is queued or was sent already."""
        with self._current() as row:
            if any(f["status"] != "dropped" for f in self._followups()):
                return None
            days = int(self.days)
            return self._queue(project, actor, "needinfo_reminder", body=_remind_text(project, row["detail"].get("remind_message", ""), days),
                               detail={"request": self.id, "summary": f"No answer to the needinfo request for {days} days"})

    def propose_close(self, project: Row, actor: str, days: float) -> outbox.Pending | None:
        """Queue a close after `days` days of silence; None when one is around or a reminder has not gone out yet."""
        with self._current():
            if any(f["status"] != "dropped" and (f["verdict"] == "needinfo_close" or f["status"] != "published") for f in self._followups()):
                return None
            return self._queue(project, actor, "needinfo_close", body=project["policy"]["needinfo_close_message"].replace("{days}", str(int(days))), close=True,
                               detail={"request": self.id, "resolution": "INCOMPLETE", "summary": f"No answer {int(days)} days after the reminder"})

    def follow_up(self, project: Row) -> outbox.Pending | None:
        """Take the step the project's schedule asks for, if any. A step an approver dropped is not proposed again."""
        remind_after, close_after = project["policy"]["needinfo_remind_days"], project["policy"]["needinfo_close_days"]
        with self._current() as row:
            if Request(self.db, row).snoozed_until:
                return None
            last = {f["verdict"]: f for f in self._followups()}
            reminder = last.get("needinfo_reminder")
            if not reminder:
                return self.remind(project, "worker") if remind_after and self.days >= remind_after else None
            if reminder["status"] == "published" and "needinfo_close" not in last and close_after:
                silent = _days_since(reminder["published_at"])
                return self.propose_close(project, "worker", silent) if silent >= close_after else None
            return None

    def snooze(self, days: int) -> None:
        """Hold back the scheduled reminder and close for `days` days (0 lifts it)."""
        self._annotate(snooze_until=(datetime.now(timezone.utc) + timedelta(days=days)).isoformat() if days else None)

    def set_message(self, project: Row, message: str) -> None:
        """Use `message` (empty: the project's) for the reminder, also in one that is still pending."""
        with self._current():
            self._annotate(remind_message=message or None)
            text = _remind_text(project, message, int(self.days))
            for f in self._followups():
                if f["verdict"] == "needinfo_reminder" and f["status"] == "pending":
                    outbox.load(self.db, f["id"], outbox.Pending).revise(lambda _: {"body": text})

    def reassigned(self, who: str) -> None:
        """The flag now asks `who`."""
        with self._current() as row:
            detail = row["detail"]
            self._annotate(needinfo=who, reassigned_from=[*detail.get("reassigned_from", []), detail["needinfo"]])

    def cleared(self) -> None:
        """The flag is gone; this ends the request."""
        with self._current() as row:
            self._write(result={**row["result"], "needinfo_cleared": now_iso()})


def open_requests(db: WebDB, project_id: int, ref: str = "") -> list[Request]:
    rows = db.q("SELECT * FROM outbox WHERE project_id=? AND kind='issue_triage' AND status='published' AND detail_json LIKE '%\"needinfo\"%' "
                "AND result_json NOT LIKE '%\"needinfo_cleared\"%'" + (" AND target_ref=?" if ref else "") + " ORDER BY id",
                (project_id, ref) if ref else (project_id,))
    return [Request(db, r) for r in map(db.outbox_row, rows) if Request._state(r) == Request.status]


def find(db: WebDB, project_id: int, ref: str) -> Request | None:
    return next(iter(open_requests(db, project_id, ref)), None)


def build(db: WebDB, project_id: int | None = None, who: str = "", state: str = "", limit: int = 500,
          visible: list[int] | None = None) -> dict[str, Any]:
    """Open requests, optionally of one project or reporter (substring); `counts` ignore the stage filter so it can be changed.
    `visible` limits the projects to those the user may see."""
    items: list[dict[str, Any]] = []
    for p in db.q("SELECT id FROM projects" + (" WHERE id=?" if project_id else "") + " ORDER BY name", (project_id,) if project_id else ()):
        if visible is not None and p["id"] not in visible:
            continue
        project = db.get_project(p["id"])
        reqs = open_requests(db, project["id"])
        if not reqs:
            continue
        follow = {}  # request outbox id -> latest reminder/close row
        for f in db.q("SELECT id, verdict, status, published_at, detail_json FROM outbox WHERE project_id=? AND kind='issue_triage' "
                      "AND verdict IN ('needinfo_reminder','needinfo_close') AND status != 'dropped' ORDER BY id", (project["id"],)):
            follow[json.loads(f["detail_json"] or "{}").get("request")] = f
        pol = project["policy"]
        for r in reqs:
            f = follow.get(r.id)
            stage = ("close proposed" if f["status"] == "pending" else "close failed" if f["status"] == "failed" else "closed") if f and f["verdict"] == "needinfo_close" \
                else ("reminder queued" if f["status"] == "pending" else "reminder failed" if f["status"] == "failed" else "reminded") if f else "waiting"
            days = int(r.days)
            if who and who.lower() not in r.who.lower():
                continue
            items.append({"snoozed_until": r.snoozed_until, "project_id": project["id"], "project": project["name"] or project["slug"], "ref": r.ref, "title": r.row["target_title"],
                          "url": r.row["target_url"], "who": r.who, "requested_at": r.row["published_at"], "days": days, "stage": stage,
                          "pending_followup_id": f["id"] if f and f["status"] == "pending" else None,
                          "failed_followup_id": f["id"] if f and f["status"] == "failed" else None,
                          "reminds_in": max(0, pol["needinfo_remind_days"] - days) if stage == "waiting" and pol["needinfo_remind_days"] else None,
                          "auto": bool(pol["needinfo_remind_days"] or pol["needinfo_close_days"])})
    counts: dict[str, int] = {}
    for i in items:
        counts[i["stage"]] = counts.get(i["stage"], 0) + 1
    items = sorted((i for i in items if not state or i["stage"] == state), key=lambda i: -i["days"])
    return {"items": items[:limit], "total": len(items), "counts": counts}
