"""Dashboard, statistics, live updates and metrics."""

from __future__ import annotations

import hmac
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable

from .. import openapi, workflow
from ..access import can, visible_rows
from ..http import ApiError, Request, Stream, Text, integer
from ..metrics import CONTENT_TYPE
from ..metrics import render as render_metrics
from .base import Area

if TYPE_CHECKING:
    from ..server import App


class Overview(Area):
    def __init__(self, app: App) -> None:
        super().__init__(app)
        self._streams, self._streams_lock = 0, threading.Lock()

    def register(self, r: Callable[..., None]) -> None:
        r("GET", "/healthz", lambda c: {"ok": True}, role="public")
        r("GET", "/metrics", self.metrics, role="public")
        r("GET", "/api/openapi.json", lambda c: openapi.build(self.app.routes), role="public")
        r("GET", "/api/stream", self.stream, role="viewer", scope="filtered")
        r("GET", "/api/dashboard", self.dashboard, role="viewer", scope="filtered")
        r("GET", "/api/workflow", lambda c: workflow.build(self.db, c.user), role="viewer", scope="filtered")
        r("GET", "/api/stats/feedback", self.feedback_stats, role="viewer", scope="filtered")
        r("GET", "/api/stats/trends", self.trends, role="viewer", scope="filtered")
        r("GET", "/api/stats/process", self.process_stats, role="viewer", scope="filtered")

    def metrics(self, c: Request) -> Text:
        # Disabled (404) unless a token is configured: the numbers and project slugs are not public.
        if not self.app.metrics_token:
            raise ApiError(404, "not found")
        supplied = c.headers.get("Authorization", "").removeprefix("Bearer ")
        if not hmac.compare_digest(supplied.encode(), self.app.metrics_token.encode()):
            raise ApiError(401, "metrics token required")
        return Text(render_metrics(self.db, self.app.webhook_counts, self.app.worker.timings if self.app.worker else None), CONTENT_TYPE)

    MAX_STREAMS = 64
    def stream(self, c: Request) -> Stream:
        with self._streams_lock:
            if self._streams >= self.MAX_STREAMS:
                raise ApiError(503, "too many live-update connections")
            self._streams += 1

        def release() -> None:
            with self._streams_lock:
                self._streams -= 1

        return Stream(self.db, self.app.closing, release)

    def dashboard(self, c: Request) -> dict[str, Any]:
        n = lambda sql, *a: self.db.q(sql, a)[0]["n"]  # noqa: E731
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 7 * 86400))
        seen = visible_rows(c)
        return {
            "projects": n(f"SELECT COUNT(*) n FROM projects WHERE {visible_rows(c, 'id')}"),
            "mine": n(f"SELECT COUNT(*) n FROM outbox WHERE status='pending' AND assignee=? AND {seen}", c.user["username"]),
            "outbox_pending": n(f"SELECT COUNT(*) n FROM outbox WHERE status='pending' AND {seen}"),
            "outbox_failed": n(f"SELECT COUNT(*) n FROM outbox WHERE status='failed' AND {seen}"),
            "jobs_queued": n(f"SELECT COUNT(*) n FROM jobs WHERE status IN ('queued','running') AND {seen}"),
            "jobs_failed": n(f"SELECT COUNT(*) n FROM jobs WHERE status='failed' AND {seen}"),
            "published_7d": n(f"SELECT COUNT(*) n FROM outbox WHERE status='published' AND COALESCE(NULLIF(published_at,''), decided_at) >= ? AND {seen}", since),
            "recent_events": self.db.q(
                "SELECT x.*, (SELECT slug FROM projects WHERE id = x.project_id) AS project_slug "
                f"FROM events x WHERE {seen} ORDER BY x.id DESC LIMIT 10"),
        }

    def trends(self, c: Request) -> dict[str, Any]:
        """Per UTC day for the last `days` (default 30, max 365): webhooks received, results produced, published, dropped, failed jobs."""
        days = integer(c.query.get("days"), 30, 1, 365)
        pid = integer(c.query["project_id"], 0) if c.query.get("project_id") else None
        today = datetime.now(timezone.utc).date()
        span = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
        series = {k: dict.fromkeys(span, 0) for k in ("events", "reviews", "triage", "published", "dropped", "jobs_failed")}
        queries = {
            "events": ("events", "received_at", ""), "reviews": ("outbox", "created_at", "kind='pr_review'"),
            "triage": ("outbox", "created_at", "kind='issue_triage'"), "published": ("outbox", "published_at", "status='published'"),
            "dropped": ("outbox", "decided_at", "status='dropped'"), "jobs_failed": ("jobs", "finished_at", "status='failed'")}
        for key, (table, col, cond) in queries.items():
            where = [f"substr({col},1,10) >= ?", visible_rows(c)] + ([cond] if cond else []) + (["project_id = ?"] if pid else [])
            for r in self.db.q(f"SELECT substr({col},1,10) AS day, COUNT(*) AS n FROM {table} WHERE {' AND '.join(where)} GROUP BY day",
                               [span[0], *([pid] if pid else [])]):
                if r["day"] in series[key]:
                    series[key][r["day"]] = r["n"]
        return {"days": span, "series": {k: [v[d] for d in span] for k, v in series.items()}}

    def process_stats(self, c: Request) -> dict[str, Any]:
        """Per project over the last `days`: hours from result to decision (median, 90th percentile), decision to publish, backlog age, SLA breaches."""
        days = integer(c.query.get("days"), 30, 1, 365)
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - days * 86400))
        now = datetime.now(timezone.utc)
        hrs = lambda a, b: (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 3600  # noqa: E731

        def pick(xs: list[float], q: float) -> float | None:
            return round(sorted(xs)[min(len(xs) - 1, int(q * len(xs)))], 2) if xs else None

        out = []
        for p in self.db.list_projects():
            if not can(c, p["id"], "viewer"):
                continue
            rows = self.db.q("SELECT created_at, decided_at, published_at, status, auto, json_extract(detail_json, '$.sla_alerted') AS alerted "
                             "FROM outbox WHERE project_id = ? AND created_at >= ?", (p["id"], since))
            made = [hrs(r["created_at"], r["decided_at"]) for r in rows if r["decided_at"] and not r["auto"]]
            publish = [hrs(r["decided_at"], r["published_at"]) for r in rows if r["decided_at"] and r["published_at"]]
            pending = [hrs(r["created_at"], now.isoformat()) for r in rows if r["status"] == "pending"]
            out.append({"project": p["slug"], "decided": len(made), "decision_p50": pick(made, 0.5), "decision_p90": pick(made, 0.9),
                        "publish_p50": pick(publish, 0.5), "pending": len(pending), "oldest_pending": round(max(pending), 2) if pending else None,
                        "sla_hours": p["policy"]["sla_hours"], "breaches": sum(1 for r in rows if r["alerted"])})
        return {"days": days, "projects": out}

    def feedback_stats(self, c: Request) -> dict[str, Any]:
        """How admins treat generated results: kept as-is, edited first, or dropped; per project and verdict."""
        def rows(by: str) -> list[dict[str, Any]]:
            return self.db.q(
                f"SELECT {by} AS key, COUNT(*) AS total, "
                "SUM(status IN ('approved','publishing','published','failed') AND auto = 0) AS approved, "
                "SUM(status = 'dropped') AS dropped, SUM(auto = 1) AS auto, "
                "SUM(edited = 1 AND status != 'dropped') AS edited, SUM(status = 'pending') AS pending "
                f"FROM outbox x WHERE {visible_rows(c)} GROUP BY {by} ORDER BY total DESC")
        return {"projects": [{**r, "project": (self.db.get_project(r["key"]) or {}).get("slug", "")} for r in rows("project_id")],
                "verdicts": rows("CASE WHEN verdict = '' THEN kind ELSE verdict END")}
