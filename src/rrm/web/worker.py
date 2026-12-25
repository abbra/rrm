"""Background worker: the loop that claims jobs and approved items, and the work that runs on a schedule."""

from __future__ import annotations

import logging
import threading
import time
import traceback
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from ..forges import ForgeUnsupported
from ..topics import TopicClassifier
from . import backup, budget, connect, followups, issues, jobs, needinfo, outbox, publish, review, trace
from .budget import BudgetExceeded
from .db import WebDB
from .intake import _process
from .jobrun import JobRun, JobSkipped
from .metrics import Timings
from .notify import Notifier
from .typestate import NotFound, WrongState
from .webhooks import WebhookEvent

log = logging.getLogger("rrm.web.worker")


class _JobLogHandler(logging.Handler):
    """Copies `rrm.*` log records emitted on a worker thread into that thread's current job's log."""

    def __init__(self, db: WebDB) -> None:
        super().__init__(logging.INFO)
        self.db, self.local = db, threading.local()

    def emit(self, record: logging.LogRecord) -> None:
        job_id = getattr(self.local, "job_id", None)
        if job_id is None:
            return
        try:
            msg = record.getMessage()
            if record.exc_info:
                msg += "\n" + "".join(traceback.format_exception(*record.exc_info))
            self.db.add_job_log(job_id, record.levelname, msg)
        except Exception:  # noqa: BLE001  (a log line must never fail the job)
            self.handleError(record)


HANDLERS: dict[str, Callable[[JobRun], str]] = {  # each returns the note to keep with the job
    "review_pr": review.review_pr, "comment_reply": review.comment_reply,
    "triage_issue": issues.triage, "ingest_issue": issues.ingest_issue, "sync_issues": issues.sync_issues,
    "poll_project": lambda run: f"queued {run.worker.poll_project(run.project, manual=True)} for review",
}


class Worker:
    BEAT = 10.0  # heartbeat and orphan check interval (seconds); the db treats 30s of silence as dead

    def __init__(self, db: WebDB, root: Path, *, poll_interval: float = 2.0, retention_days: int = 0,
                 audit_retention_days: int = 0, cleanup_interval: float = 3600.0,
                 backup_dir: str = "", backup_hours: float = 24.0, backup_keep: int = 7, backup_command: str = "",
                 skills_dirs: tuple[str, ...] = (), skills_cwd: str = "", skill_timeout: int = 30, preflight_timeout: int = 600, lens_concurrency: int = 3) -> None:
        self.db, self.root, self.poll_interval = db, Path(root), poll_interval
        self.skills_dirs, self.skills_cwd = skills_dirs, skills_cwd
        self.skill_timeout, self.preflight_timeout, self.lens_concurrency = skill_timeout, preflight_timeout, lens_concurrency
        self.retention_days, self.audit_retention_days = retention_days, audit_retention_days
        self.cleanup_interval, self._next_cleanup = cleanup_interval, 0.0
        self._next_poll: dict[int, float] = {}
        self.backup_dir, self.backup_hours, self.backup_keep = backup_dir, backup_hours, backup_keep
        self.backup_command = backup_command
        self._cleanup_lock = threading.Lock()
        self._next_beat = 0.0
        self.notifier = Notifier(db)
        self.timings = Timings()
        self._job_log = _JobLogHandler(db)
        rrm_log = logging.getLogger("rrm")
        rrm_log.addHandler(self._job_log)
        if not rrm_log.level or rrm_log.level > logging.INFO:
            rrm_log.setLevel(logging.INFO)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._manual_lock = threading.Lock()
        self._manual_thread: threading.Thread | None = None

    # ---- lifecycle ------------------------------------------------------------------
    def start(self, threads: int = 1) -> None:
        self.db.heartbeat()
        self.db.reap_orphans()
        for i in range(threads):
            t = threading.Thread(target=self._loop, name=f"rrm-worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=5)
        if self._manual_thread:
            self._manual_thread.join()
        self.db.leave()

    def cleanup(self) -> dict[str, int]:
        """Apply the retention policy once; audits only when something was deleted."""
        counts = self.db.purge(self.retention_days, self.audit_retention_days)
        removed = {k: v for k, v in counts.items() if v and k != "sessions"}
        if removed:
            log.info("retention cleanup removed %s", removed)
            self.db.audit("system", "retention_cleanup", ", ".join(f"{k}={v}" for k, v in sorted(removed.items())))
        return counts

    def scheduled_backup(self) -> None:
        if not self.backup_dir:
            return
        try:
            out = backup.scheduled(self.root, self.backup_dir, every_hours=self.backup_hours, keep=self.backup_keep)
        except Exception as exc:  # a failing backup must be loud but must not stop the worker
            log.exception("scheduled backup failed")
            self.db.audit("system", "backup_failed", f"{type(exc).__name__}: {exc}")
            return
        if out:
            log.info("wrote backup %s", out)
            self.db.audit("system", "backup", out.name)
            if self.backup_command:
                try:
                    backup.upload(out, self.backup_command)
                    self.db.audit("system", "backup_upload", out.name)
                except Exception as exc:  # the local copy exists; report the failed off-site copy loudly
                    log.exception("backup upload failed")
                    self.db.audit("system", "backup_upload_failed", f"{out.name}: {type(exc).__name__}: {exc}")

    def schedule_syncs(self) -> int:
        """Queue sync_issues for projects whose last sync (any outcome) is older than their sync_hours."""
        made = 0
        for project in self.db.list_projects():
            hours = project["policy"]["sync_hours"]
            if not project["enabled"] or not project["policy"]["triage_issues"] or hours <= 0:
                continue
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).replace(microsecond=0).isoformat()
            if self.db.one("SELECT 1 FROM jobs WHERE project_id=? AND kind='sync_issues' AND "
                           "(status IN ('queued','running') OR created_at > ?)", (project["id"], cutoff)):
                continue
            jobs.enqueue(self.db, project["id"], "sync_issues")
            made += 1
        return made

    def poll_due(self) -> int:
        """Poll every project whose `poll_minutes` have passed (checked on each loop turn; cheap when nothing is due)."""
        made = 0
        now = time.monotonic()
        for project in self.db.list_projects():
            minutes = project["policy"]["poll_minutes"]
            if not project["enabled"] or minutes <= 0 or now < self._next_poll.get(project["id"], 0.0):
                continue
            self._next_poll[project["id"]] = now + minutes * 60
            if not self.db.lease(f"poll:{project['id']}", minutes * 60 * 0.9):
                continue  # another instance sharing this data directory polls it
            try:
                made += self.poll_project(project)
            except Exception as exc:  # a forge outage must not stop the others
                log.warning("poll failed for %s: %s", project["slug"], exc)
                self.db.audit("system", "poll_failed", f"{project['slug']}: {exc}"[:300])
        return made

    def poll_project(self, project: dict[str, Any], *, manual: bool = False) -> int:
        """List open PRs and issues and feed anything new through the same policy as a webhook.

        The first automatic poll of a project only records what is already open (no jobs), so enabling polling never floods the queue.
        A manual poll ("Poll now") also queues already-open issues, at most `poll_batch` of them.
        A PR is re-reviewed when its head commit changes; one a webhook already handled is baselined, not reviewed twice."""
        policy, adapter, pid = project["policy"], connect.project_adapter(project), project["id"]
        first = not self.db.one("SELECT 1 FROM events WHERE project_id=? AND delivery_id LIKE 'poll:%'", (pid,))
        made = 0

        def feed(ev: WebhookEvent, baseline: bool) -> None:
            nonlocal made
            if baseline:
                self.db.record_event(pid, ev.delivery_id, ev.kind, ev.action, ev.ref, "ignored", "poll baseline")
            elif _process(self.db, project, ev).get("job_id"):
                made += 1

        if policy["review_prs"]:
            try:
                prs = adapter.list_open_prs()
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise
                # A repository with pull requests turned off answers 404 here; its issues must still be polled.
                log.warning("project %s: no pull requests at %s (HTTP 404); polling issues only", project["slug"], project["repo"])
                prs = []
            for pr in prs:
                polled = self.db.one("SELECT 1 FROM events WHERE project_id=? AND delivery_id LIKE ? ", (pid, f"poll:pr:{pr['ref']}:%"))
                if polled and self.db.one("SELECT 1 FROM events WHERE project_id=? AND delivery_id=?", (pid, f"poll:pr:{pr['ref']}:{pr['version']}")):
                    continue
                handled = bool(self.db.one("SELECT 1 FROM events WHERE project_id=? AND kind='pull_request' AND ref=?", (pid, pr["ref"])))
                ev = WebhookEvent("pull_request", "updated" if polled else "opened", f"poll:pr:{pr['ref']}:{pr['version']}", ref=pr["ref"],
                                  title=pr["title"], author=pr["author"].lower(), labels=pr["labels"], draft=pr["draft"], raw_event="poll")
                feed(ev, first or (handled and not polled))
        if policy["triage_issues"]:
            bz = connect.issue_view(project)["forge"] == "bugzilla"
            kw = {"statuses": policy["triage_statuses"], "assignees": policy["triage_assignees"]} if bz else {}
            # Choosing statuses or assignees, or polling by hand, asks for the existing issues to be triaged, so they are not baselined.
            baseline = first and not manual and not any(kw.values())
            # shortcut: only the newest 200 matching issues are looked at per poll; narrow the filter if the backlog is larger.
            limit, batch = (200 if any(kw.values()) else 100), policy["poll_batch"]
            for it in connect.issue_adapter(project).fetch_issues(TopicClassifier(connect.project_config(self.root, project).topic_rules), state="open", limit=limit, **kw):
                if self.db.one("SELECT 1 FROM events WHERE project_id=? AND kind='issue' AND ref=?", (pid, it.external_id)):
                    continue
                if not baseline and batch <= 0:
                    break
                ev = WebhookEvent("issue", "opened", f"poll:issue:{it.external_id}", ref=it.external_id, title=it.title, author=it.author.lower(),
                                  labels=list(it.labels), raw_event="poll", issue={
                                      "external_id": it.external_id, "title": it.title, "author": it.author, "status": "open",
                                      "created_at": it.created_at, "updated_at": it.updated_at, "url": it.url, "body": it.body, "labels": list(it.labels)})
                before = made
                feed(ev, baseline)
                batch -= made - before
        if policy["needinfo_flag"]:  # webhooks may be missing (Bugzilla has none built in): look again at every open request
            for r in needinfo.open_requests(self.db, pid):
                jobs.enqueue(self.db, pid, "ingest_issue", r.ref)
        if first:  # a project with nothing open still gets its baseline marker
            self.db.record_event(pid, "poll:start", "other", "other", "", "ignored", "polling started")
        return made

    def send_digests(self) -> int:
        """Send each project's daily or weekly summary once its period has passed since the last one."""
        sent = 0
        for project in self.db.list_projects():
            mode = project["policy"]["digest"]
            if not project["enabled"] or mode == "off":
                continue
            days = 1 if mode == "daily" else 7
            now = datetime.now(timezone.utc)
            last = self.db.one("SELECT MAX(at) AS at FROM audit WHERE action='digest' AND detail=?", (project["slug"],))["at"]  # type: ignore[index]
            if last and datetime.fromisoformat(last) > now - timedelta(days=days) + timedelta(minutes=5):
                continue  # the 5 minutes absorb the maintenance interval so a daily digest does not drift later each day
            text = self._digest_text(project, days, now)
            self.notifier.emit("digest", project, f"[{project['slug']}] {mode} digest", text, {"days": days})
            self.db.audit("system", "digest", project["slug"])
            sent += 1
        return sent

    def _digest_text(self, project: dict[str, Any], days: int, now: datetime) -> str:
        pid, since = project["id"], (now - timedelta(days=days)).replace(microsecond=0).isoformat()
        count = lambda where, *a: self.db.one(f"SELECT COUNT(*) AS n FROM outbox WHERE project_id=? AND {where}", (pid, *a))["n"]  # noqa: E731
        oldest = self.db.one("SELECT MIN(created_at) AS at FROM outbox WHERE project_id=? AND status='pending'", (pid,))["at"]  # type: ignore[index]
        use = self.db.one("SELECT COALESCE(SUM(calls),0) AS calls, COALESCE(SUM(tokens_in),0) AS i, COALESCE(SUM(tokens_out),0) AS o FROM llm_usage "
                          "WHERE project_id=? AND day >= ?", (pid, since[:10]))
        failed = self.db.one("SELECT COUNT(*) AS n FROM jobs WHERE project_id=? AND status='failed' AND finished_at >= ?", (pid, since))["n"]  # type: ignore[index]
        lines = [f"Last {days} day(s) for {project['name'] or project['slug']}:",
                 f"- waiting for a decision: {count('status=?', 'pending')}" + (f" (oldest since {oldest})" if oldest else ""),
                 f"- published: {count('status=? AND published_at >= ?', 'published', since)}",
                 f"- dropped: {count('status=? AND decided_at >= ?', 'dropped', since)}",
                 f"- SLA breaches raised: {count('json_extract(detail_json, ?) >= ?', '$.sla_alerted', since)}",
                 f"- failed jobs: {failed}",
                 f"- LLM: {use['calls']} calls, {use['i']} tokens in, {use['o']} tokens out"
                 + (f", about {budget.cost(project['policy'], use['i'], use['o'], [m for d in self.db.usage_by_day(pid, since[:10]).values() for m in d]):.2f}" if budget.priced(project["policy"]) else "")]
        return "\n".join(lines)

    def _maybe_cleanup(self) -> None:
        # Any worker thread may run it; the lock makes sure only one does per interval.
        if time.monotonic() < self._next_cleanup or not self._cleanup_lock.acquire(blocking=False):
            return
        try:
            if time.monotonic() >= self._next_cleanup:
                self._next_cleanup = time.monotonic() + self.cleanup_interval
                if not self.db.lease("maintenance", self.cleanup_interval * 0.9):
                    return  # another instance sharing this data directory does it this round
                self.cleanup()
                followups.nudge_stale(self.db, self.root)
                followups.close_stale(self.db, self.root)
                followups.remind_needinfo(self.db)
                followups.check_sla(self.db, self.notifier)
                followups.escalate(self.db, self.notifier)
                self.send_digests()
                self.schedule_syncs()
                self.scheduled_backup()
        finally:
            self._cleanup_lock.release()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                if time.monotonic() >= self._next_beat:
                    self._next_beat = time.monotonic() + self.BEAT
                    self.db.heartbeat()
                    self.db.reap_orphans()
                self._maybe_cleanup()
                self.poll_due()
                if self.run_once():
                    continue
            except Exception:  # keep the thread alive; the failing item has already been recorded
                log.exception("worker iteration failed")
            self._stop.wait(self.poll_interval)

    def start_manual_job(self, job_id: int) -> bool:
        """Run one selected ready job without polling or publishing other work."""
        with self._manual_lock:
            if self._manual_thread and self._manual_thread.is_alive():
                return False
            self.db.heartbeat()
            job = jobs.claim(self.db, job_id)
            if not job:
                return False

            def run() -> None:
                task = threading.Thread(target=self._run_job, args=(job,), daemon=True)
                task.start()
                while task.is_alive():
                    task.join(timeout=self.BEAT)
                    if task.is_alive():
                        self.db.heartbeat()

            self._manual_thread = threading.Thread(target=run, name="rrm-manual-job", daemon=True)
            self._manual_thread.start()
            return True

    def run_once(self) -> bool:
        """Publish one approved item, else run one job. True when something was processed."""
        item = outbox.claim_next(self.db)
        if item:
            publish.publish(self.db, self.notifier, item)
            return True
        job = jobs.claim(self.db)
        if job:
            self._run_job(job)
            return True
        return False

    # ---- jobs -----------------------------------------------------------------------

    def _run_job(self, run: jobs.Running) -> None:
        job = run.row
        project = self.db.get_project(job["project_id"])
        t0 = time.monotonic()
        self._job_log.local.job_id = job["id"]
        trace.current.set((job["payload"] or {}).get("trace") or trace.new())  # the webhook's request id when there is one
        log.info("started %s %s (attempt %s)", job["kind"], job["ref"], job["attempts"])
        handler = HANDLERS.get(job["kind"])
        try:
            if not project or not handler:
                raise JobSkipped("project deleted or unknown job kind")
            outcome, text = "done", handler(JobRun(self, project, job))
        except BudgetExceeded as exc:  # not a failure: wait for the budget to reset
            outcome, text, retry_in = "deferred", str(exc), exc.retry_in
        except (JobSkipped, ForgeUnsupported) as exc:
            outcome, text = "skipped", str(exc)
        except Exception as exc:
            outcome, text = "failed", f"{type(exc).__name__}: {exc}"
            # Adapters raise RuntimeError with a user-facing message (bad key, unreachable host); a trace only helps for real bugs.
            log.warning("job %s (%s) failed: %s", job["id"], job["kind"], exc, exc_info=not isinstance(exc, RuntimeError))
        try:
            ended = run.failed(text) if outcome == "failed" else run.deferred(text, retry_in) if outcome == "deferred" else run.done(text)
            if isinstance(ended, jobs.Failed) and project:
                self.notifier.emit("job_failed", project, f"[{project['slug']}] {job['kind']} {job['ref']} failed",
                                   text, {"job_id": job["id"], "ref": job["ref"]})
        except (NotFound, WrongState) as exc:  # its project was deleted, or another instance took us for dead and runs it now
            log.warning("result of job %s not recorded: %s", job["id"], exc)
        finally:
            took = time.monotonic() - t0
            log.info("finished: %s in %.2fs", outcome, took)
            self._job_log.local.job_id = None
            if project:
                self.timings.job(project["slug"], job["kind"], outcome, took)
