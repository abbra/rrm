"""What forges, mail, CI and Slack send in, and replaying it."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import parse_qs

from .. import mail, sarif, typestate
from ..access import can
from ..db import now_iso
from ..http import ApiError, Request, integer
from ..intake import handle_mail, handle_webhook, replay_webhook
from ..webhooks import WebhookError, delivery_meta, replay_headers
from .base import Area
from .outbox import decide

log = logging.getLogger("rrm.web")
BULK_REDELIVER_MAX = 200  # per request; the response says `more` when ignored deliveries remain
REPLAY_HOURLY_CAP = 1000  # replays per project per rolling hour; protects the queue from a runaway "redeliver all"
MAX_STORED_PAYLOAD = 256 << 10  # larger accepted deliveries are logged but cannot be redelivered
MAX_HOOK_BODY = 25 << 20  # GitHub caps webhook payloads at 25 MB


def _dry(c: Request) -> bool:
    return bool(c.json().get("dry_run"))


def _bound(value: Any, name: str, end: bool) -> str:
    """ISO date/datetime -> the UTC string form stored in received_at; a date-only `until` includes that whole day."""
    if value in (None, ""):
        return ""
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        raise ApiError(400, f"{name} is not an ISO date or datetime") from None
    if end and len(str(value)) == 10:
        dt += timedelta(days=1)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


class Webhooks(Area):
    def register(self, r: Callable[..., None]) -> None:
        r("POST", r"/api/projects/(\d+)/redeliver-selected", self.redeliver_selected, role="admin", scope="project")
        r("POST", r"/api/projects/(\d+)/redeliver-all", self.redeliver_all, role="admin", scope="project")
        r("POST", r"/api/projects/(\d+)/redeliver-range", self.redeliver_range, role="admin", scope="project")
        r("POST", r"/api/projects/(\d+)/redeliver-failed", self.redeliver_failed, role="admin", scope="project")
        r("POST", r"/api/projects/(\d+)/redeliver-ignored", self.redeliver_ignored, role="admin", scope="project")
        r("GET", "/api/events", self.events_list, role="viewer", scope="filtered")
        r("GET", "/api/deliveries", self.deliveries_list, role="viewer", scope="filtered")
        r("POST", r"/api/deliveries/(\d+)/redeliver", self.redeliver, role="admin")
        r("POST", r"/hooks/([a-z0-9-]+)", self.webhook, role="public")
        r("POST", r"/hooks/([a-z0-9-]+)/issues", lambda c, slug: self.webhook(c, slug, tracker=True), role="public")
        r("POST", r"/hooks/([a-z0-9-]+)/sarif", self.sarif_upload, role="public")
        r("POST", "/integrations/slack", self.slack_action, role="public")
        r("POST", r"/hooks/([a-z0-9-]+)/mail", lambda c, slug: self.webhook(c, slug, handle_mail), role="public")

    def webhook(self, c: Request, slug: str, handler: Any = handle_webhook, tracker: bool = False) -> dict[str, Any]:
        p = self.db.get_project_by_slug(slug)
        if not p:
            raise ApiError(404, "unknown project")
        event, delivery = delivery_meta(c.headers)
        size = integer(c.headers.get("Content-Length"), 0, 0, 10**12)
        try:
            body = c.body(MAX_HOOK_BODY)
            result = handler(self.db, p, c.headers, body, tracker=True) if tracker else handler(self.db, p, c.headers, body)
        except (WebhookError, ApiError) as exc:
            status, msg = exc.status, str(exc) if isinstance(exc, WebhookError) else exc.message
            log.warning("webhook for %s rejected: %s", slug, msg)
            self.db.log_delivery(p["id"], delivery, event, "rejected", status, msg, c.ip, size)
            self.app.webhook_counts.inc(slug, "rejected")
            raise ApiError(status, msg) from None
        keep = result["status"] in ("queued", "ignored") and len(body) <= MAX_STORED_PAYLOAD  # only authenticated ones
        self.db.log_delivery(p["id"], delivery, event, result["status"], 200, result.get("reason", ""), c.ip, size,
                             headers={**replay_headers(c.headers), **({"x-rrm-tracker": "1"} if tracker else {})} if keep else None,
                             payload=body if keep else None)
        self.app.webhook_counts.inc(slug, result["status"])
        return result

    def slack_action(self, c: Request) -> dict[str, Any]:
        """Approve/Drop buttons on Slack messages. Slack signs the call; the Slack username must equal an rrm username."""
        key = os.environ.get("RRM_SLACK_SIGNING_SECRET", "")
        if not key:
            raise ApiError(404, "Slack interactivity is not configured")
        body = c.body(MAX_HOOK_BODY)
        ts = c.headers.get("X-Slack-Request-Timestamp", "")
        want = "v0=" + hmac.new(key.encode(), f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
        if not ts.isdigit() or abs(time.time() - int(ts)) > 300 or not hmac.compare_digest(want, c.headers.get("X-Slack-Signature", "")):
            raise ApiError(401, "bad Slack signature")
        try:
            payload = json.loads(parse_qs(body.decode())["payload"][0])
            act = payload["actions"][0]
            action, oid = act["action_id"], int(act["value"])
            who = payload["user"]["username"]
        except (KeyError, IndexError, ValueError, TypeError):
            raise ApiError(400, "unexpected Slack payload") from None
        if action not in ("approve", "drop"):
            raise ApiError(400, "unknown action")
        user = self.db.one("SELECT id, username, role FROM users WHERE username = ?", (who,))
        row = self.db.one("SELECT project_id FROM outbox WHERE id=?", (oid,))
        c.user = user
        if not user or not row or not can(c, row["project_id"], "approver"):
            return {"response_type": "ephemeral", "replace_original": False, "text": f"{who} has no approver account in rrm."}
        try:
            decide(c, oid, action)
        except (ApiError, typestate.NotFound, typestate.WrongState) as exc:
            return {"response_type": "ephemeral", "replace_original": False, "text": str(exc)}
        return {"replace_original": True, "text": f"#{oid} {'approved' if action == 'approve' else 'dropped'} by {who}."}

    def sarif_upload(self, c: Request, slug: str) -> dict[str, Any]:
        p = self.db.get_project_by_slug(slug)
        if not p:
            raise ApiError(404, "unknown project")
        body = c.body(MAX_HOOK_BODY)
        try:
            mail.verify(c.headers, body, p["webhook_secret"])
        except WebhookError as exc:
            raise ApiError(exc.status, str(exc)) from None
        ref = c.query.get("ref", "").strip()
        if not ref:
            raise ApiError(400, "query parameter ref (the PR number) is required")
        try:
            results = sarif.parse(body)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.x("INSERT INTO analysis(project_id, ref, results_json, received_at) VALUES(?,?,?,?) "
                  "ON CONFLICT(project_id, ref) DO UPDATE SET results_json=excluded.results_json, received_at=excluded.received_at",
                  (p["id"], ref, json.dumps(results), now_iso()))
        return {"stored": len(results)}

    def events_list(self, c: Request) -> dict[str, Any]:
        where, params = self.filters(c)
        return self.page("events", where, params, c,
                          "x.*, (SELECT slug FROM projects WHERE id = x.project_id) AS project_slug", "x.id DESC")

    def deliveries_list(self, c: Request) -> dict[str, Any]:
        where, params = self.filters(c)
        outcome = c.query.get("outcome", "")
        if outcome and outcome != "all":
            where.append("x.outcome = ?")
            params.append(outcome)
        return self.page("deliveries", where, params, c,
                          "x.id, x.project_id, x.delivery_id, x.event, x.outcome, x.http_status, x.reason, x.ip, x.size, "
                          "x.received_at, x.payload IS NOT NULL AS has_payload, "
                          "(SELECT slug FROM projects WHERE id = x.project_id) AS project_slug", "x.id DESC")

    def redeliver(self, c: Request, did: str) -> dict[str, Any]:
        d = self.db.get_delivery(int(did))
        if not d:
            raise ApiError(404, "delivery not found")
        if d["payload"] is None:
            raise ApiError(409, "payload was not stored for this delivery (rejected, duplicate or too large), so it cannot be redelivered")
        p = self.db.get_project(d["project_id"])
        if not p["enabled"]:
            raise ApiError(409, "project is disabled")
        if self._replay_budget(p) < 1:
            raise ApiError(429, f"replay limit reached ({REPLAY_HOURLY_CAP} per project per hour)")
        result = self._replay(c, p, d)
        self.db.audit(c.user["username"], "webhook_redeliver", f"{p['slug']} delivery #{d['id']} -> {result['status']}")
        return result

    def _replay_budget(self, p: dict[str, Any]) -> int:
        since = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0).isoformat()
        used = self.db.one("SELECT COUNT(*) AS n FROM deliveries WHERE project_id = ? AND received_at >= ? "
                           "AND delivery_id LIKE '%~replay-%'", (p["id"], since))["n"]
        return max(0, REPLAY_HOURLY_CAP - used)

    def _replay(self, c: Request, p: dict[str, Any], d: dict[str, Any]) -> dict[str, Any]:
        replay_id = f"{d['delivery_id'].split('~replay-')[0]}~replay-{secrets.token_hex(3)}"
        try:
            result = replay_webhook(self.db, p, d["headers"], d["payload"], replay_id)
        except WebhookError as exc:
            raise ApiError(exc.status, f"stored payload no longer parses: {exc}") from None
        self.db.log_delivery(p["id"], replay_id, d["event"], result["status"], 200,
                             f"redelivered #{d['id']}" + (f": {result['reason']}" if result.get("reason") else ""),
                             c.ip, d["size"], headers=d["headers"], payload=d["payload"])
        self.app.webhook_counts.inc(p["slug"], result["status"])
        return result

    def _replay_many(self, c: Request, p: dict[str, Any], ids: list[int], dry: bool = False) -> dict[str, Any]:
        """Replay `ids`, or with `dry` only report them. Stops early (`capped`) at the hourly replay limit."""
        if dry:
            return {"dry_run": True, "would_replay": len(ids), "delivery_ids": ids}
        out: dict[str, Any] = {"replayed": 0, "queued": 0, "ignored": 0, "failed": 0}
        budget = self._replay_budget(p)
        if len(ids) > budget:
            ids, out["capped"] = ids[:budget], True
        for i in ids:
            d = self.db.get_delivery(i)
            try:
                status = self._replay(c, p, d)["status"]
            except ApiError:
                out["failed"] += 1
                continue
            out["replayed"] += 1
            out[status if status in ("queued", "ignored") else "ignored"] += 1
        return out

    def _replay_originals(self, c: Request, pid: str, action: str, ranged: bool = False) -> dict[str, Any]:
        p, b = self.project(pid), c.json()
        after = b.get("after", 0)
        if isinstance(after, bool) or not isinstance(after, int) or after < 0:
            raise ApiError(400, "after must be a non-negative integer")
        where, params = "", []
        if ranged:
            since, until = _bound(b.get("since"), "since", False), _bound(b.get("until"), "until", True)
            if not (since or until):
                raise ApiError(400, "give since and/or until (ISO date or datetime, UTC unless it has an offset)")
            if since and until and since >= until:
                raise ApiError(400, "since must be before until")
            for sql, v in (("AND received_at >= ?", since), ("AND received_at < ?", until)):
                if v:
                    where += " " + sql
                    params.append(v)
        if not p["enabled"]:
            raise ApiError(409, "project is disabled")
        rows = self.db.q(
            "SELECT id FROM deliveries WHERE project_id = ? AND id > ? AND payload IS NOT NULL "
            f"AND reason NOT LIKE 'redelivered #%'{where} ORDER BY id LIMIT ?",
            (p["id"], after, *params, BULK_REDELIVER_MAX + 1))
        page = [r["id"] for r in rows[:BULK_REDELIVER_MAX]]
        out = self._replay_many(c, p, page, bool(b.get("dry_run")))
        if len(rows) > BULK_REDELIVER_MAX and not out.get("capped"):
            out["next_after"] = page[-1]
        if out.get("dry_run"):
            return out
        detail = f"{p['slug']} after #{after}" + (f" [{b.get('since') or ''}, {b.get('until') or ''})" if ranged else "")
        self.db.audit(c.user["username"], action, f"{detail}: " + ", ".join(f"{k}={v}" for k, v in out.items()))
        return out

    def redeliver_ignored(self, c: Request, pid: str) -> dict[str, Any]:
        """Replay every ignored delivery of a project (oldest first) that was not already replayed into a job."""
        p = self.project(pid)
        if not p["enabled"]:
            raise ApiError(409, "project is disabled")
        rows = self.db.q(
            "SELECT id FROM deliveries x WHERE project_id = ? AND outcome = 'ignored' AND payload IS NOT NULL "
            "AND event != 'ping' AND reason NOT LIKE 'redelivered #%' AND NOT EXISTS ("
            " SELECT 1 FROM deliveries r WHERE r.project_id = x.project_id AND r.outcome = 'queued' "
            " AND (r.reason = 'redelivered #' || x.id OR r.reason LIKE 'redelivered #' || x.id || ':%')) "
            "ORDER BY id LIMIT ?", (p["id"], BULK_REDELIVER_MAX + 1))
        out = self._replay_many(c, p, [r["id"] for r in rows[:BULK_REDELIVER_MAX]], _dry(c))
        out["more"] = len(rows) > BULK_REDELIVER_MAX
        if out.get("dry_run"):
            return out
        self.db.audit(c.user["username"], "webhook_redeliver_ignored",
                      f"{p['slug']}: " + ", ".join(f"{k}={v}" for k, v in out.items()))
        return out

    def redeliver_failed(self, c: Request, pid: str) -> dict[str, Any]:
        """Replay accepted deliveries whose job failed, unless a later replay already produced a job for them."""
        p = self.project(pid)
        if not p["enabled"]:
            raise ApiError(409, "project is disabled")
        rows = self.db.q(
            "SELECT x.id FROM deliveries x JOIN events e ON e.project_id = x.project_id AND e.delivery_id = x.delivery_id "
            "JOIN jobs j ON j.id = e.job_id "
            "WHERE x.project_id = ? AND x.outcome = 'queued' AND x.payload IS NOT NULL AND j.status = 'failed' "
            "AND NOT EXISTS (SELECT 1 FROM deliveries r WHERE r.project_id = x.project_id AND r.outcome = 'queued' "
            " AND (r.reason = 'redelivered #' || x.id OR r.reason LIKE 'redelivered #' || x.id || ':%')) "
            "ORDER BY x.id LIMIT ?", (p["id"], BULK_REDELIVER_MAX + 1))
        out = self._replay_many(c, p, [r["id"] for r in rows[:BULK_REDELIVER_MAX]], _dry(c))
        out["more"] = len(rows) > BULK_REDELIVER_MAX
        if out.get("dry_run"):
            return out
        self.db.audit(c.user["username"], "webhook_redeliver_failed",
                      f"{p['slug']}: " + ", ".join(f"{k}={v}" for k, v in out.items()))
        return out

    def redeliver_all(self, c: Request, pid: str) -> dict[str, Any]:
        """Replay every original stored payload (not earlier replays), oldest first, one page per call.

        Pass the returned `next_after` as `after` to continue; it is absent on the last page."""
        return self._replay_originals(c, pid, "webhook_redeliver_all")

    def redeliver_range(self, c: Request, pid: str) -> dict[str, Any]:
        """Like redeliver_all, limited to deliveries received in [since, until); at least one bound is required."""
        return self._replay_originals(c, pid, "webhook_redeliver_range", ranged=True)

    def redeliver_selected(self, c: Request, pid: str) -> dict[str, Any]:
        """Replay the chosen deliveries of one project; ids that are foreign or have no stored payload are skipped."""
        p = self.project(pid)
        ids = c.json().get("delivery_ids")
        if not isinstance(ids, list) or not ids or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
            raise ApiError(400, "delivery_ids must be a non-empty list of integers")
        if len(ids) > BULK_REDELIVER_MAX:
            raise ApiError(400, f"at most {BULK_REDELIVER_MAX} deliveries per request")
        if not p["enabled"]:
            raise ApiError(409, "project is disabled")
        ids = sorted(set(ids))  # oldest first, so jobs are queued in arrival order
        marks = ",".join("?" * len(ids))
        ok = [r["id"] for r in self.db.q(
            f"SELECT id FROM deliveries WHERE project_id = ? AND payload IS NOT NULL AND id IN ({marks}) ORDER BY id",
            (p["id"], *ids))]
        out = self._replay_many(c, p, ok, bool(c.json().get("dry_run")))
        out["skipped"] = len(ids) - len(ok)
        if out.get("dry_run"):
            return out
        self.db.audit(c.user["username"], "webhook_redeliver_selected",
                      f"{p['slug']}: " + ", ".join(f"{k}={v}" for k, v in out.items()))
        return out
