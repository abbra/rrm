"""Issues that wait for an answer from their reporter."""

from __future__ import annotations

from typing import Any, Callable

from .. import connect, needinfo, outbox, typestate
from ..access import visible
from ..http import ApiError, Request, Text, csv_text
from .base import EXPORT_MAX, Area
from .outbox import decide


class Needinfo(Area):
    def register(self, r: Callable[..., None]) -> None:
        r("GET", "/api/needinfo", self.needinfo_list, role="viewer", scope="filtered")
        r("GET", "/api/needinfo/export", self.needinfo_export, role="admin")
        r("POST", "/api/needinfo/remind", self.needinfo_remind, role="admin")
        r("POST", "/api/needinfo/drop", self.needinfo_drop, role="admin")
        r("POST", "/api/needinfo/close", self.needinfo_close, role="admin")
        r("POST", "/api/needinfo/reassign", self.needinfo_reassign, role="admin")
        r("POST", "/api/needinfo/message", self.needinfo_message, role="admin")
        r("POST", "/api/needinfo/snooze", self.needinfo_snooze, role="admin")
        r("POST", "/api/needinfo/note", self.needinfo_note, role="admin")
        r("GET", "/api/needinfo/notes", self.needinfo_notes, role="admin")
        r("GET", "/api/needinfo/notes/export", self.needinfo_notes_export, role="admin")
        r("POST", "/api/needinfo/notes/delete", self.needinfo_notes_delete, role="admin")

    def needinfo_list(self, c: Request) -> dict[str, Any]:
        pid = c.query.get("project_id", "")
        if pid and not pid.isdigit():
            raise ApiError(400, "project_id must be a number")
        return needinfo.build(self.db, int(pid) if pid else None, c.query.get("who", "").strip(), c.query.get("stage", ""), visible=visible(c))

    @staticmethod
    def _items(b: dict[str, Any]) -> list[dict[str, Any]]:
        """The requests the caller selected, at most 200."""
        items = b.get("items")
        if not isinstance(items, list) or not items or not all(isinstance(i, dict) and isinstance(i.get("project_id"), int) and isinstance(i.get("ref"), str) for i in items):
            raise ApiError(400, "items must be a non-empty list of {project_id, ref}")
        return items[:200]

    def _each(self, items: list[dict[str, Any]], act: Callable[[dict[str, Any], needinfo.Request], Any]) -> tuple[int, int]:
        """Run `act(project, request)` for each selected request that is open; how many it did something for, and how many not."""
        done = 0
        for i in items:
            project = self.db.get_project(i["project_id"])
            request = needinfo.find(self.db, project["id"], i["ref"]) if project else None
            if not project or not request:
                continue
            try:
                done += act(project, request) is not False
            except (typestate.NotFound, typestate.WrongState):
                continue  # answered or cleared meanwhile
        return done, len(items) - done

    def _needs_worker(self) -> None:
        if not self.app.worker:
            raise ApiError(409, "background worker is not running")

    def _follow_up(self, c: Request, queue: Callable[[dict[str, Any], needinfo.Request], outbox.Pending | None]) -> dict[str, Any]:
        """Queue a follow-up for the selected requests and approve it as the caller."""
        items = self._items(c.json())
        self._needs_worker()

        def act(project: dict[str, Any], request: needinfo.Request) -> bool:
            item = queue(project, request)
            if item:
                decide(c, item.id, "approve")
            return item is not None

        queued, skipped = self._each(items, act)
        return {"queued": queued, "skipped": skipped}

    def needinfo_remind(self, c: Request) -> dict[str, Any]:
        """Queue and approve a reminder now for the selected open requests; publishing still goes through the worker (and dry run)."""
        return self._follow_up(c, lambda project, request: request.remind(project, c.user["username"]))

    def needinfo_close(self, c: Request) -> dict[str, Any]:
        """Queue and approve a close proposal (resolution INCOMPLETE) now for the selected open requests."""
        return self._follow_up(c, lambda project, request: request.propose_close(project, c.user["username"], request.days))

    def needinfo_drop(self, c: Request) -> dict[str, Any]:
        """Drop the pending reminders and close proposals of the selected requests (the request goes back to waiting)."""
        items = self._items(c.json())
        dropped = skipped = 0
        for i in items:
            rows = self.db.q("SELECT id FROM outbox WHERE project_id=? AND kind='issue_triage' AND target_ref=? AND status='pending' "
                             "AND verdict IN ('needinfo_reminder','needinfo_close')", (i["project_id"], i["ref"]))
            for r in rows:
                try:
                    outbox.load(self.db, r["id"], outbox.Pending).drop(c.user["username"])
                except (typestate.NotFound, typestate.WrongState):
                    continue  # decided meanwhile
                self.db.audit(c.user["username"], "outbox_drop", str(r["id"]))
                dropped += 1
            skipped += not rows
        return {"dropped": dropped, "skipped": skipped}

    def needinfo_note(self, c: Request) -> dict[str, Any]:
        """Write `note` to the audit log, once per selected open request."""
        b = c.json()
        items, note = self._items(b), str(b.get("note", "")).strip()
        if not note or len(note) > 1000:
            raise ApiError(400, "note must be 1 to 1000 characters")
        done, skipped = self._each(items, lambda project, r: self.db.audit(c.user["username"], "needinfo_note", f"{project['slug']} #{r.ref}: {note}"))
        return {"noted": done, "skipped": skipped}

    def _needinfo_notes(self, c: Request, limit: int) -> list[dict[str, Any]]:
        """Audit notes of the requests in `?items=<project_id>:<ref>,…` (at most 200), newest first."""
        refs = []
        for part in c.query.get("items", "").split(",")[:200]:
            pid, _, ref = part.partition(":")
            project = self.db.get_project(int(pid)) if pid.isdigit() and ref else None
            if not project:
                raise ApiError(400, "items must be a comma-separated list of <project_id>:<ref>")
            refs.append((project, ref))
        out: list[dict[str, Any]] = []
        for project, ref in refs:
            prefix = f"{project['slug']} #{ref}: "
            for a in self.db.q("SELECT at, actor, detail FROM audit WHERE action='needinfo_note' AND substr(detail, 1, ?)=? ORDER BY id DESC LIMIT ?", (len(prefix), prefix, limit)):
                out.append({"project_id": project["id"], "project": project["name"] or project["slug"], "ref": ref, "at": a["at"], "actor": a["actor"], "note": a["detail"][len(prefix):]})
        out.sort(key=lambda n: n["at"], reverse=True)
        return out

    def needinfo_notes(self, c: Request) -> dict[str, Any]:
        out = self._needinfo_notes(c, 500)
        return {"items": out[:500], "total": len(out)}

    def needinfo_notes_export(self, c: Request) -> Text:
        out = self._needinfo_notes(c, EXPORT_MAX)
        self.db.audit(c.user["username"], "needinfo_notes_export", f"{len(out)} rows")
        cols = ["project", "ref", "at", "actor", "note"]
        return csv_text(cols, [[n[k] for k in cols] for n in out], "needinfo-notes.csv")

    def needinfo_notes_delete(self, c: Request) -> dict[str, Any]:
        """Delete the audit notes of the selected requests; one `needinfo_notes_deleted` entry per request keeps who removed which text."""
        items = self._items(c.json())
        deleted = 0
        for i in items:
            project = self.db.get_project(i["project_id"])
            if not project:
                continue
            prefix = f"{project['slug']} #{i['ref']}: "
            with self.db.tx():  # read and delete the same rows
                rows = self.db.q("SELECT id, detail FROM audit WHERE action='needinfo_note' AND substr(detail, 1, ?)=?", (len(prefix), prefix))
                for r in rows:
                    self.db.x("DELETE FROM audit WHERE id=?", (r["id"],))
            if rows:
                self.db.audit(c.user["username"], "needinfo_notes_deleted",
                              f"{prefix}{len(rows)} note(s) removed: " + " | ".join(r["detail"][len(prefix):] for r in rows)[:900])
                deleted += len(rows)
        return {"deleted": deleted}

    def needinfo_snooze(self, c: Request) -> dict[str, Any]:
        """Hold back the scheduled reminder and close of the selected open requests for `days` days (0 lifts the snooze)."""
        b = c.json()
        items, days = self._items(b), b.get("days")
        if not isinstance(days, int) or isinstance(days, bool) or not 0 <= days <= 365:
            raise ApiError(400, "days must be a whole number from 0 to 365")
        self._needs_worker()

        def act(project: dict[str, Any], request: needinfo.Request) -> None:
            request.snooze(days)
            self.db.audit(c.user["username"], "needinfo_snooze", f"{project['slug']} #{request.ref} {days}d")

        done, skipped = self._each(items, act)
        return {"updated": done, "skipped": skipped}

    def needinfo_message(self, c: Request) -> dict[str, Any]:
        """Set the reminder text of the selected open requests (empty `message` goes back to the project's)."""
        b = c.json()
        items, message = self._items(b), b.get("message", "")
        if not isinstance(message, str) or len(message) > 4000:
            raise ApiError(400, "message must be text of at most 4000 characters ({days} stands for the days waited)")
        self._needs_worker()

        def act(project: dict[str, Any], request: needinfo.Request) -> None:
            request.set_message(project, message.strip())
            self.db.audit(c.user["username"], "needinfo_message", f"{project['slug']} #{request.ref}")

        done, skipped = self._each(items, act)
        return {"updated": done, "skipped": skipped}

    def needinfo_reassign(self, c: Request) -> dict[str, Any]:
        """Hand the needinfo flag of the selected open requests to another person (a Bugzilla login) on the tracker."""
        b = c.json()
        items, who = self._items(b), str(b.get("who", "")).strip()
        if not who or len(who) > 254 or any(ch.isspace() for ch in who):
            raise ApiError(400, "who must be the login of the new requestee (no spaces)")
        self._needs_worker()
        errors: list[str] = []

        def act(project: dict[str, Any], request: needinfo.Request) -> bool:
            if request.who == who:
                return False
            try:
                connect.issue_adapter(project).reassign_info(request.ref, request.who, who)
            except Exception as exc:  # the tracker refused (unknown login, no permission): report it, keep going
                errors.append(f"#{request.ref}: {type(exc).__name__}: {exc}")
                return False
            request.reassigned(who)
            self.db.audit(c.user["username"], "needinfo_reassign", f"{project['slug']} #{request.ref} {request.who} -> {who}")
            return True

        moved, rest = self._each(items, act)
        return {"reassigned": moved, "skipped": rest - len(errors), "errors": errors[:10]}

    def needinfo_export(self, c: Request) -> Text:
        """The (filtered) open needinfo requests as CSV; reporter addresses are personal data, so admins only."""
        pid = c.query.get("project_id", "")
        if pid and not pid.isdigit():
            raise ApiError(400, "project_id must be a number")
        d = needinfo.build(self.db, int(pid) if pid else None, c.query.get("who", "").strip(), c.query.get("stage", ""), EXPORT_MAX)
        self.db.audit(c.user["username"], "needinfo_export", f"{len(d['items'])} rows")
        cols = ["project", "ref", "title", "url", "who", "requested_at", "days", "stage"]
        return csv_text(cols, [[i[k] for k in cols] for i in d["items"]], "needinfo.csv")
