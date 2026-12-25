"""The job list."""

from __future__ import annotations

import json
from typing import Any, Callable

from .. import jobs, typestate
from ..http import ApiError, Request
from .base import Area


class Jobs(Area):
    def register(self, r: Callable[..., None]) -> None:
        r("GET", "/api/jobs", self.jobs_list, role="viewer", scope="filtered")
        r("GET", r"/api/jobs/(\d+)", self.job_detail, role="viewer", scope="jobs")
        r("POST", r"/api/jobs/(\d+)/retry", self.job_retry, role="admin", scope="jobs")
        r("POST", r"/api/jobs/(\d+)/cancel", self.job_cancel, role="admin", scope="jobs")
        r("POST", r"/api/jobs/(\d+)/priority", self.job_priority, role="admin", scope="jobs")
        r("POST", r"/api/jobs/(\d+)/run", self.job_run, role="admin", scope="jobs")

    def jobs_list(self, c: Request) -> dict[str, Any]:
        where, params = self.filters(c, search=("x.ref", "x.kind", "x.error"), status_groups={"active": ("queued", "running")})
        page = self.page("jobs", where, params, c,
                          "x.id, x.project_id, x.kind, x.ref, x.status, x.priority, x.attempts, x.error, x.created_at, x.started_at, "
                          "x.finished_at, (SELECT slug FROM projects WHERE id = x.project_id) AS project_slug", "x.id DESC")
        return page

    def job_detail(self, c: Request, jid: str) -> dict[str, Any]:
        job = self.db.one("SELECT j.*, (SELECT slug FROM projects WHERE id = j.project_id) AS project_slug "
                          "FROM jobs j WHERE id=?", (int(jid),))
        if not job:
            raise ApiError(404, "no such job")
        job["payload"] = json.loads(job.pop("payload_json"))
        job["outbox"] = self.db.q("SELECT id, kind, status, verdict FROM outbox WHERE job_id=? ORDER BY id", (job["id"],))
        job["logs"] = self.db.job_logs(job["id"])
        return job

    def _job(self, jid: str, state: type[jobs.S], refusal: str, act: Callable[[jobs.S], Any]) -> None:
        try:
            act(jobs.load(self.db, int(jid), state))
        except (typestate.NotFound, typestate.WrongState):
            raise ApiError(409, refusal) from None

    def job_retry(self, c: Request, jid: str) -> dict[str, Any]:
        self._job(jid, jobs.Retryable, "only failed or cancelled jobs can be retried", lambda j: j.retry())
        self.db.audit(c.user["username"], "job_retry", jid)
        return self.db.one("SELECT id, project_id, kind, ref, status, attempts, error, created_at, started_at, finished_at "
                           "FROM jobs WHERE id=?", (int(jid),)) or {}

    def job_cancel(self, c: Request, jid: str) -> dict[str, Any]:
        # shortcut: a running job cannot be interrupted (handlers are synchronous); cancel it before it starts
        self._job(jid, jobs.Queued, "only queued jobs can be cancelled", lambda j: j.cancel(c.user["username"]))
        self.db.audit(c.user["username"], "job_cancel", jid)
        return {"id": int(jid), "status": "cancelled"}

    def job_run(self, c: Request, jid: str) -> dict[str, Any]:
        if not self.app.worker:
            raise ApiError(409, "no worker available")
        if not self.app.worker.start_manual_job(int(jid)):
            raise ApiError(409, "job is not ready or another manual job is running")
        self.db.audit(c.user["username"], "job_run", jid)
        return {"id": int(jid), "started": True}

    def job_priority(self, c: Request, jid: str) -> dict[str, Any]:
        prio = c.json().get("priority")
        if isinstance(prio, bool) or not isinstance(prio, int) or not -100 <= prio <= 100:
            raise ApiError(400, "priority must be an integer between -100 and 100")
        self._job(jid, jobs.Queued, "only queued jobs can be reprioritised", lambda j: j.prioritise(prio))
        self.db.audit(c.user["username"], "job_priority", f"{jid} priority={prio}")
        return {"id": int(jid), "priority": prio}
