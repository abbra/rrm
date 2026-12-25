"""The review queue."""

from __future__ import annotations

import time
from typing import Any, Callable

from ...forges import format_review_markdown
from ...models import ReviewFinding, ReviewRecord
from ...storage.sync import StoreBundle
from .. import outbox, typestate
from ..access import can, visible_rows
from ..db import OUTBOX_STATUSES
from ..http import ApiError, Request, integer
from ..triage import TriageResult, triage_comment
from ..worker import project_config
from .base import Area, matching


def decide(c: Request, oid: int, action: str) -> dict[str, Any]:
    """Approve, requeue or drop one item for the signed-in user."""
    actor = c.user["username"]
    if action == "drop":
        dropped = outbox.load(c.db, oid, outbox.Droppable).drop(actor)
        c.db.audit(actor, "outbox_drop", str(oid))
        return dropped.row
    item = outbox.load(c.db, oid, outbox.Failed if action == "requeue" else outbox.Undecided)
    policy = c.db.get_project(item.row["project_id"])["policy"]
    after = item.approve(actor, policy)
    if isinstance(after, outbox.Approved):
        c.db.audit(actor, f"outbox_{action}", str(oid))
    else:
        c.db.audit(actor, "outbox_approve_vote", f"{oid} {len(after.row['detail']['approvals'])}/{outbox.votes_needed(after.row, policy)}")
    return after.row


class Outbox(Area):
    def register(self, r: Callable[..., None]) -> None:
        r("GET", "/api/outbox", self.outbox_list, role="viewer", scope="filtered")
        r("POST", "/api/outbox/bulk", self.outbox_bulk, role="approver", scope="any")
        r("GET", r"/api/outbox/(\d+)", lambda c, i: self._outbox_public(self._outbox(i), True), role="viewer", scope="outbox")
        r("PUT", r"/api/outbox/(\d+)", self.outbox_edit, role="approver", scope="outbox")
        r("GET", r"/api/outbox/(\d+)/diff", self.outbox_diff, role="viewer", scope="outbox")
        r("GET", r"/api/outbox/(\d+)/compare", self.outbox_compare, role="viewer", scope="outbox")
        r("POST", r"/api/outbox/(\d+)/findings", self.outbox_finding, role="approver", scope="outbox")
        r("POST", r"/api/outbox/(\d+)/(approve|drop|requeue)", self.outbox_decide, role="approver", scope="outbox")
        r("POST", r"/api/outbox/(\d+)/duplicate", self.outbox_duplicate, role="approver", scope="outbox")
        r("POST", r"/api/outbox/(\d+)/assign", self.outbox_assign, role="approver", scope="outbox")

    def _outbox(self, oid: str) -> dict[str, Any]:
        item = self.db.get_outbox(int(oid))
        if not item:
            raise ApiError(404, "outbox item not found")
        return item

    def _outbox_public(self, item: dict[str, Any], with_detail: bool = False) -> dict[str, Any]:
        p = self.db.one("SELECT slug, name FROM projects WHERE id = ?", (item["project_id"],)) or {}
        out = {k: v for k, v in item.items() if k != "detail"}
        out.update(project_slug=p.get("slug", ""), project_name=p.get("name", ""))
        if with_detail:
            out["detail"] = item["detail"]
        return out

    def outbox_list(self, c: Request) -> dict[str, Any]:
        search = ("x.target_title", "x.target_ref", "x.body", "x.verdict")
        where, params = self.filters(c, OUTBOX_STATUSES, search, {"in_flight": ("approved", "publishing")})
        recent = c.query.get("recent", "")
        if recent not in ("", "7d"):
            raise ApiError(400, "recent must be 7d")
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 7 * 86400)) if recent else ""
        if since:
            where.append("COALESCE(NULLIF(x.published_at,''), x.decided_at) >= ?")
            params.append(since)
        who = c.query.get("assignee", "")
        if who:  # "me", "none" (unassigned) or a user name
            where.append("x.assignee = ?")
            params.append("" if who == "none" else c.user["username"] if who == "me" else who)
        if c.query.get("item"):  # open the page containing a linked review, even in a long queue
            newer = " AND ".join([*where, "x.id > ?"])
            item_id = integer(c.query["item"], 0, 1, 2**63 - 1)
            n = self.db.q(f"SELECT COUNT(*) n FROM outbox x WHERE {newer}", [*params, item_id])[0]["n"]
            limit = integer(c.query.get("limit"), 25, 1, 200)
            c.query["offset"] = str(n // limit * limit)
        page = self.page("outbox", where, params, c, "x.*", "x.id DESC")
        if c.query.get("item"):
            page["offset"] = int(c.query["offset"])
        if c.query.get("counts") == "1":
            # Quick views share the project, text search and date filter, but replace status and assignee.
            scope, args = matching(c.query.get("q", ""), search)
            scope.append(visible_rows(c))
            if c.query.get("project_id"):
                scope.append("x.project_id = ?")
                args.append(integer(c.query["project_id"], 0))
            if since:
                scope.append("COALESCE(NULLIF(x.published_at,''), x.decided_at) >= ?")
                args.append(since)
            clause = " WHERE " + " AND ".join(scope)
            page["counts"] = self.db.q(
                "SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE status='pending') AS pending, "
                "COUNT(*) FILTER (WHERE status='pending' AND assignee=?) AS mine, "
                "COUNT(*) FILTER (WHERE status='failed') AS failed FROM outbox x" + clause, [c.user["username"], *args])[0]
        rows = [self.db.outbox_row(r) for r in page["items"]]
        policies: dict[int, dict[str, Any]] = {}
        page["items"] = []
        for r in rows:
            out = self._outbox_public(r)
            if r["kind"] == "pr_review":
                out["findings"] = len(r["detail"].get("findings", [])) - len(r["detail"].get("dismissed", []))
            if r["status"] == "pending" or r["status"] == "failed" and not r["decided_by"]:  # quorum progress, so the list shows "1 of 2" without opening the item
                if r["project_id"] not in policies:
                    policies[r["project_id"]] = self.db.get_project(r["project_id"])["policy"]
                need = outbox.votes_needed(r, policies[r["project_id"]])
                if need > 1:
                    out["approvals"] = [len(r["detail"].get("approvals", [])), need]
            page["items"].append(out)
        return page

    DIFF_MAX = 300_000  # characters sent to the browser
    def outbox_compare(self, c: Request, oid: str) -> dict[str, Any]:
        """Findings of this review against the previous review of the same pull request."""
        item = self._outbox(oid)
        if item["kind"] != "pr_review":
            raise ApiError(409, "only pull request reviews can be compared")
        prev = self.db.one("SELECT id FROM outbox WHERE project_id=? AND kind='pr_review' AND target_ref=? AND id<? ORDER BY id DESC LIMIT 1",
                           (item["project_id"], item["target_ref"], item["id"]))
        if not prev:
            return {"previous": None}
        before = self._outbox(prev["id"])
        # a line number moves between revisions, so a finding is identified by its pattern and file
        key = lambda f: (f.get("pattern_key", ""), f.get("file_path", ""))  # noqa: E731
        old = {key(f): f for f in before["detail"].get("findings", [])}
        new = {key(f): f for f in item["detail"].get("findings", [])}
        return {"previous": {k: before[k] for k in ("id", "status", "verdict", "created_at")},
                "new": [f for k, f in new.items() if k not in old],
                "resolved": [f for k, f in old.items() if k not in new],
                "persisting": [f for k, f in new.items() if k in old]}

    def outbox_diff(self, c: Request, oid: str) -> dict[str, Any]:
        """The PR diff a review was written against, from the project's review memory."""
        item = self._outbox(oid)
        review_id = (item.get("detail") or {}).get("review_id")
        if item["kind"] != "pr_review" or not review_id:
            raise ApiError(404, "this item has no stored diff")
        with StoreBundle(project_config(self.app.root, self.db.get_project(item["project_id"]))) as bundle:  # type: ignore[arg-type]
            row = bundle.reviews.conn.execute(
                "SELECT s.diff_text FROM reviews r JOIN submissions s ON s.submission_id = r.submission_id WHERE r.review_id = ?",
                (review_id,)).fetchone()
        if not row:
            raise ApiError(404, "the diff is no longer in the review memory")
        diff = row["diff_text"]
        return {"diff": diff[:self.DIFF_MAX], "truncated": len(diff) > self.DIFF_MAX}

    def outbox_finding(self, c: Request, oid: str) -> dict[str, Any]:
        """Dismiss (or restore) one finding of a pending review: it leaves the line comments and, if the text was not edited, the body."""
        item, b = outbox.load(self.db, int(oid), outbox.Undecided), c.json()
        fid = str(b.get("finding_id", ""))
        message = str(b["message"]).strip() if "message" in b else None
        dismissed = bool(b["dismissed"]) if "dismissed" in b else message is None
        only_text = "dismissed" not in b and message is not None  # an edit alone leaves the dismissal state as it was
        if item.row["kind"] != "pr_review":
            raise ApiError(409, "only PR reviews have dismissible findings")
        if message is not None and not 0 < len(message) <= 4000:
            raise ApiError(400, "message must be 1-4000 characters")

        def change(row: dict[str, Any]) -> dict[str, Any]:
            detail = dict(row["detail"])
            old = next((f["message"] for f in detail.get("findings", []) if f["finding_id"] == fid), None)
            if old is None:
                raise ApiError(404, "no such finding in this review")
            if message is not None:
                detail["findings"] = [{**f, "message": message} if f["finding_id"] == fid else f for f in detail["findings"]]
                detail["inline"] = [{**i, "body": i["body"].replace(old, message, 1)} if i["finding_id"] == fid else i for i in detail.get("inline", [])]
            if not only_text:
                detail["dismissed"] = [x for x in detail.get("dismissed", []) if x != fid] + ([fid] if dismissed else [])
            if row["edited"]:
                return {"detail": detail}
            kept = [ReviewFinding(**f) for f in detail["findings"] if f["finding_id"] not in detail.get("dismissed", [])]
            return {"detail": detail, "body": format_review_markdown(ReviewRecord(
                review_id=detail["review_id"], submission_id="", created_at="", model=detail.get("model", ""), mode=detail.get("mode", ""),
                summary=detail.get("summary", ""), verdict=row["verdict"], findings=kept)) + detail.get("notes", "")}

        item = item.revise(change, by_hand=False)
        project = self.db.get_project(item.row["project_id"])
        if project and not only_text:  # the memory learns which findings maintainers rejected
            with StoreBundle(project_config(self.app.root, project)) as bundle:
                bundle.reviews.set_finding_status(fid, "dismissed" if dismissed else "open")
        self.db.audit(c.user["username"], "finding_edit" if only_text else "finding_dismiss" if dismissed else "finding_restore", f"{oid} {fid}")
        out = self._outbox_public(item.row, with_detail=True)
        out["body_regenerated"] = not item.row["edited"]
        return out

    def outbox_assign(self, c: Request, oid: str) -> dict[str, Any]:
        """Give a pending item to a user (or to nobody with an empty name)."""
        item, who = outbox.load(self.db, int(oid), outbox.Undecided), str(c.json().get("assignee", "")).strip()
        if who and not self.db.one("SELECT 1 FROM users WHERE username=? AND active=1", (who,)):
            raise ApiError(404, "no such active user")
        item = item.assign(who)
        self.db.audit(c.user["username"], "outbox_assign", f"{oid} -> {who or 'nobody'}")
        return self._outbox_public(item.row)

    def outbox_edit(self, c: Request, oid: str) -> dict[str, Any]:
        b = c.json()

        def change(row: dict[str, Any]) -> dict[str, Any]:
            new = {"body": str(b["body"]) if "body" in b else row["body"], "labels": b.get("labels", row["labels"]), "close": bool(b.get("close", row["close"]))}
            if not isinstance(new["labels"], list) or not all(isinstance(x, str) for x in new["labels"]):
                raise ApiError(400, "labels must be a list of strings")
            if row["kind"] == "pr_review" and not new["body"].strip():
                raise ApiError(400, "review body cannot be empty")
            return {**new, "labels": [x.strip() for x in new["labels"] if x.strip()]}

        item = outbox.load(self.db, int(oid), outbox.Undecided).revise(change)
        self.db.audit(c.user["username"], "outbox_edit", oid)
        return self._outbox_public(item.row)

    def outbox_duplicate(self, c: Request, oid: str) -> dict[str, Any]:
        """Correct a triage result: `duplicate_of` = one of the shown candidates, or "" for "not a duplicate"."""
        item, b = outbox.load(self.db, int(oid), outbox.Undecided), c.json()
        if item.row["kind"] != "issue_triage":
            raise ApiError(409, "only issue triage items can be corrected")
        dup, policy = str(b.get("duplicate_of", "")).strip().lstrip("#"), self.project(str(item.row["project_id"]))["policy"]

        def change(row: dict[str, Any]) -> dict[str, Any]:
            detail = row["detail"]
            cands = detail.get("candidates") or []
            if dup and dup not in {x["external_id"] for x in cands}:
                raise ApiError(400, "duplicate_of must be one of the candidates")
            res = TriageResult(duplicate_of=dup, confidence=1.0, is_duplicate=bool(dup), candidates=cands,
                               summary=detail.get("summary", ""), technical_review=detail.get("technical_review", ""),
                               missing_info=detail.get("missing_info", []),
                               reasoning="Confirmed by a maintainer." if dup else "")
            labels = [x for x in row["labels"] if x != policy["duplicate_label"]]
            if dup:
                body = triage_comment(res, next((x["title"] for x in cands if x["external_id"] == dup), ""))
                if policy["duplicate_action"] in ("comment_label", "comment_close"):
                    labels.insert(0, policy["duplicate_label"])
            else:
                body = triage_comment(res, "") if policy["comment_on_non_duplicates"] or res.technical_review or res.missing_info else ""
            return {"duplicate_of": dup, "verdict": "duplicate" if dup else "ok", "body": body, "labels": labels,
                    "close": bool(dup) and policy["duplicate_action"] == "comment_close", "detail": {**detail, "manual": True}}

        item = item.revise(change)
        self.db.audit(c.user["username"], "outbox_duplicate", f"{oid} -> {dup or 'not a duplicate'}")
        return self._outbox_public(item.row, True)

    def outbox_decide(self, c: Request, oid: str, action: str) -> dict[str, Any]:
        return self._outbox_public(decide(c, int(oid), action))

    def outbox_bulk(self, c: Request) -> dict[str, Any]:
        b = c.json()
        ids, action = b.get("ids"), b.get("action")
        if action not in ("approve", "drop", "label") or not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
            raise ApiError(400, "ids must be a list of integers and action approve|drop|label")
        add = b.get("add", [])
        if action == "label" and (not isinstance(add, list) or not add or not all(isinstance(x, str) and x.strip() for x in add)):
            raise ApiError(400, "label needs a non-empty list of labels in add")
        done = 0
        for i in ids[:200]:
            try:
                row = self.db.one("SELECT project_id FROM outbox WHERE id=?", (i,))
                if row and not can(c, row["project_id"], "approver"):
                    continue
                if action == "label":  # add labels to pending/failed items, keeping what is already there
                    outbox.load(self.db, i, outbox.Undecided).revise(
                        lambda item: {"labels": item["labels"] + [x.strip() for x in add if x.strip() not in item["labels"]]})
                    self.db.audit(c.user["username"], "outbox_label", str(i))
                else:
                    decide(c, i, action)
                done += 1
            except (ApiError, typestate.NotFound, typestate.WrongState):
                continue  # already decided by someone else; report only what changed
        return {"updated": done}
