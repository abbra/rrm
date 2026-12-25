"""Background worker: runs review/triage jobs into the outbox and publishes approved outbox items."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import dataclasses
import logging
import threading
import time
import traceback
import urllib.error
from pathlib import Path
from typing import Any

from ..config import RRMConfig
from ..forges import BitbucketForgeAdapter, ForgeAdapter, ForgeUnsupported, bitbucket_issues_gone, create_forge_adapter, format_review_markdown
from ..llm import create_llm_client
import json
from ..ingestors.submission_parser import extract_diff_files
from ..models import ForumItem, ReviewFinding, Submission
from ..lenses import resolve_lenses
from ..reviewer import ReviewEngine
from ..skills import ScriptRun, load_skills
from ..storage.sync import StoreBundle
from ..topics import TopicClassifier
from . import backup, consensus, repoctx, replies, sarif
from . import needinfo as needinfo_mod

from .db import MAX_ATTEMPTS, WebDB, now_iso
from .metrics import TimedLLM, Timings
from .notify import Notifier
from .inline import inline_comments
from .routing import check_linked_issues, issue_prs_note, linked_issues, prs_for_issue, memory_note, reviewers_note, similar_prs, suggest_reviewers
from .. import injection
from .policy import dismissed_patterns, effective_verdict, filter_findings, matches_any, path_guidelines, pr_labels, should_auto_publish
from . import budget
from .budget import BudgetExceeded
from .github_app import installation_token
from .triage import issue_to_forum_item, looks_like_spam, priority_label, triage_comment, triage_issue
from . import hygiene, incremental, mail, trace
from .intake import _process
from .webhooks import WebhookEvent

SUGGESTION_RULE = ("When the fix is to replace exactly the one line a finding points at (`line`), end that finding's `suggestion` with a fenced block "
                   "```suggestion\n<the complete new text of that line, same indentation>\n``` and use it only then.")

log = logging.getLogger("rrm.web.worker")


def _utc(ts: str) -> datetime:
    t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _remind_text(project: dict[str, Any], request: dict[str, Any], days: int) -> str:
    """The reminder text of one needinfo request: its own message when an admin set one, else the project's."""
    msg = json.loads(request["detail_json"] or "{}").get("remind_message") or project["policy"]["needinfo_remind_message"]
    return msg.replace("{days}", str(days))


class JobSkipped(Exception):
    """Job finished without producing output; the message is kept as a note."""


def project_config(root: Path, project: dict[str, Any]) -> RRMConfig:
    cfg = RRMConfig.load(root / "projects" / project["slug"])
    cfg.project_id = project["slug"]
    if not cfg.config_path.exists():
        cfg.origin_id = f"web-{project['slug']}"
        cfg.save()
    return cfg


_FINDING_FIELDS = {f.name for f in dataclasses.fields(ReviewFinding)}


def project_adapter(project: dict[str, Any]) -> ForgeAdapter:
    # shortcut: REST only (use_cli=False) so the server never depends on gh/glab/fj login state.
    token = installation_token(project) if project["llm"].get("github_app") else project["token"]
    adapter = create_forge_adapter(project["forge"], repo=project["repo"], host=project["host"], token=token, use_cli=False)
    adapter.private = False if project["host_guarded"] else None
    return adapter


def issue_view(project: dict[str, Any]) -> dict[str, Any]:
    """The project as seen by its issue tracker: itself, or (split projects) a copy pointing at the tracker's forge."""
    tr = project.get("tracker")
    if not tr:
        return project
    return {**project, "forge": tr["forge"], "repo": tr["repo"], "host": tr["host"], "token": tr["token"], "host_guarded": bool(tr.get("guarded")),
            "llm": {**project["llm"], "github_app": None}}  # an installation token belongs to the PR forge


def issue_adapter(project: dict[str, Any]) -> ForgeAdapter:
    return project_adapter(issue_view(project))


def project_llm(project: dict[str, Any], model: str = ""):
    llm = project["llm"]
    return create_llm_client(llm["provider"], model=model or llm["model"], api_key=llm["api_key"], base_url=llm["base_url"],
                             private=not llm.get("guarded"))


def fetch_issue_item(adapter: ForgeAdapter, project: dict[str, Any], ref: str, classifier: TopicClassifier) -> ForumItem:
    """Fetch one issue over REST and normalise it (used for manually enqueued triage jobs)."""
    if project["forge"] == "bugzilla":
        return adapter.fetch_issue(ref, classifier)  # type: ignore[attr-defined]
    fetch = adapter._json if project["forge"] != "bitbucket" else bitbucket_issues_gone(adapter._json)  # type: ignore[attr-defined]
    raw = fetch(adapter._issue_api(ref), adapter._api_headers())  # type: ignore[attr-defined]
    if project["forge"] == "bitbucket":
        return BitbucketForgeAdapter.issue_item(raw, classifier)
    if project["forge"] == "gitlab":
        labels = [str(l) for l in raw.get("labels") or []]
        author, body, url, number = (raw.get("author") or {}).get("username", ""), raw.get("description") or "", raw.get("web_url", ""), raw.get("iid")
        state = "closed" if raw.get("state") == "closed" else "open"
    else:
        labels = [str(l["name"]) for l in raw.get("labels") or [] if isinstance(l, dict)]
        author, body, url, number = (raw.get("user") or {}).get("login", ""), raw.get("body") or "", raw.get("html_url", ""), raw.get("number")
        state = str(raw.get("state") or "open").lower()
    issue = {
        "external_id": str(number or ref), "title": str(raw.get("title") or ""), "author": str(author), "status": state,
        "created_at": str(raw.get("created_at") or ""), "updated_at": str(raw.get("updated_at") or ""),
        "url": str(url), "body": str(body), "labels": labels,
    }
    return issue_to_forum_item(project["forge"], issue, classifier.classify(text=f"{issue['title']}\n{body}", labels=labels))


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
            self.db.enqueue_job(project["id"], "sync_issues")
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
        policy, adapter, pid = project["policy"], project_adapter(project), project["id"]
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
            bz = issue_view(project)["forge"] == "bugzilla"
            kw = {"statuses": policy["triage_statuses"], "assignees": policy["triage_assignees"]} if bz else {}
            # Choosing statuses or assignees, or polling by hand, asks for the existing issues to be triaged, so they are not baselined.
            baseline = first and not manual and not any(kw.values())
            # shortcut: only the newest 200 matching issues are looked at per poll; narrow the filter if the backlog is larger.
            limit, batch = (200 if any(kw.values()) else 100), policy["poll_batch"]
            for it in issue_adapter(project).fetch_issues(TopicClassifier(project_config(self.root, project).topic_rules), state="open", limit=limit, **kw):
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
            for r in needinfo_mod.open_requests(self.db, project):
                self.db.enqueue_job(pid, "ingest_issue", r["target_ref"])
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

    def _least_loaded(self, users: list[str]) -> str:
        """The listed user with the fewest pending items; ties go to the first listed. Unknown or inactive users are skipped."""
        load = {u: self.db.one("SELECT COUNT(*) AS n FROM outbox WHERE assignee=? AND status='pending'", (u,))["n"]  # type: ignore[index]
                for u in users if self.db.one("SELECT 1 FROM users WHERE username=? AND active=1", (u,))}
        return min(load, key=lambda u: load[u]) if load else ""

    def escalate(self) -> int:
        """Hand each result still pending after the project's escalate_after_hours to its escalate_to list, once."""
        made = 0
        for project in self.db.list_projects():
            hours, to = project["policy"]["escalate_after_hours"], project["policy"]["escalate_to"]
            if not project["enabled"] or hours <= 0 or not to:
                continue
            cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - hours * 3600))
            try:
                for r in self.db.q("SELECT id, target_ref, target_title, target_url, assignee FROM outbox WHERE project_id=? AND status='pending' "
                                   "AND created_at < ? AND json_extract(detail_json, '$.escalated') IS NULL LIMIT 100", (project["id"], cutoff)):
                    who = self._least_loaded([u for u in to if u != r["assignee"]] or to)
                    self.db.x("UPDATE outbox SET assignee=?, detail_json = json_set(detail_json, '$.escalated', ?) WHERE id=?", (who, now_iso(), r["id"]))
                    self.db.audit("worker", "escalated", f"{project['slug']} #{r['target_ref']} -> {who or 'nobody'}")
                    self.notifier.emit("escalated", project, f"[{project['slug']}] escalated to {who or 'nobody (no active user)'}",
                                       f"{r['target_title'] or r['target_ref']}\nPending more than {hours} h; was assigned to {r['assignee'] or 'nobody'}\n{r['target_url']}",
                                       {"outbox_id": r["id"], "ref": r["target_ref"], "url": r["target_url"]})
                    made += 1
            except Exception:  # one broken project must not stop the others
                log.exception("escalation failed for %s", project["slug"])
        return made

    def check_sla(self) -> int:
        """Raise `sla_breach` once for each result that has waited for a decision longer than the project's sla_hours."""
        made = 0
        for project in self.db.list_projects():
            hours = project["policy"]["sla_hours"]
            if not project["enabled"] or hours <= 0:
                continue
            cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - hours * 3600))
            try:
                for r in self.db.q("SELECT id, kind, target_ref, target_title, target_url, created_at FROM outbox WHERE project_id=? AND status='pending' "
                                   "AND created_at < ? AND json_extract(detail_json, '$.sla_alerted') IS NULL LIMIT 100", (project["id"], cutoff)):
                    self.db.x("UPDATE outbox SET detail_json = json_set(detail_json, '$.sla_alerted', ?) WHERE id=?", (now_iso(), r["id"]))
                    self.db.audit("worker", "sla_breach", f"{project['slug']} #{r['target_ref']}")
                    self.notifier.emit("sla_breach", project, f"[{project['slug']}] waiting more than {hours} h for a decision",
                                       f"{r['target_title'] or r['target_ref']}\nQueued since {r['created_at']}\n{r['target_url']}",
                                       {"outbox_id": r["id"], "ref": r["target_ref"], "url": r["target_url"]})
                    made += 1
            except Exception:  # one broken project must not stop the others
                log.exception("SLA check failed for %s", project["slug"])
        return made

    def nudge_stale(self) -> int:
        """Queue a reminder for each open issue idle longer than the project's stale_days (never auto-published)."""
        made = 0
        for project in self.db.list_projects():
            days = project["policy"]["stale_days"]
            if not project["enabled"] or not project["policy"]["triage_issues"] or days <= 0:
                continue
            try:
                made += self._nudge_project(project, days)
            except Exception:  # one broken project must not stop the others
                log.exception("stale scan failed for %s", project["slug"])
        return made

    def _nudge_project(self, project: dict[str, Any], days: int) -> int:
        policy = project["policy"]
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - days * 86400))
        with StoreBundle(project_config(self.root, project)) as bundle:
            rows = bundle.forums.conn.execute(
                "SELECT external_id, title, url FROM forum_items WHERE source_kind = ? AND status = 'open' "
                "AND updated_at < ? ORDER BY updated_at LIMIT 50", (f"{issue_view(project)['forge']}_issue", cutoff)).fetchall()
        made = 0
        for r in rows:
            ref = str(r["external_id"])
            # one proposal per issue per idle period, whatever became of the last one
            if self.db.one("SELECT 1 FROM outbox WHERE project_id=? AND kind='issue_triage' AND verdict='stale' "
                           "AND target_ref=? AND created_at >= ?", (project["id"], ref, cutoff)):
                continue
            self.db.add_outbox(project["id"], None, "issue_triage", ref, title=r["title"], url=r["url"], verdict="stale",
                               body=policy["stale_message"].replace("{days}", str(days)),
                               labels=[policy["stale_label"]] if policy["stale_label"] else [],
                               detail={"summary": f"No activity for {days}+ days"})
            self.db.audit("worker", "stale_nudge", f"{project['slug']} #{ref}")
            made += 1
        return made

    def close_stale(self) -> int:
        """Queue a close for each nudged open issue still idle after `stale_close_days` (never auto-published)."""
        made = 0
        for project in self.db.list_projects():
            days = project["policy"]["stale_close_days"]
            if not project["enabled"] or not project["policy"]["triage_issues"] or days <= 0:
                continue
            cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - days * 86400))
            try:
                with StoreBundle(project_config(self.root, project)) as bundle:
                    rows = bundle.forums.conn.execute(
                        "SELECT external_id, title, url FROM forum_items WHERE source_kind = ? AND status = 'open' "
                        "AND updated_at < ? ORDER BY updated_at LIMIT 50", (f"{issue_view(project)['forge']}_issue", cutoff)).fetchall()
                for r in rows:
                    ref = str(r["external_id"])
                    nudged = self.db.one("SELECT 1 FROM outbox WHERE project_id=? AND kind='issue_triage' AND verdict='stale' "
                                         "AND target_ref=? AND status='published'", (project["id"], ref))
                    if not nudged or self.db.one("SELECT 1 FROM outbox WHERE project_id=? AND kind='issue_triage' AND verdict='stale_close' "
                                                 "AND target_ref=? AND created_at >= ?", (project["id"], ref, cutoff)):
                        continue
                    self.db.add_outbox(project["id"], None, "issue_triage", ref, title=r["title"], url=r["url"], verdict="stale_close",
                                       body=project["policy"]["stale_close_message"].replace("{days}", str(days)), close=True,
                                       detail={"summary": f"No activity for {days}+ days after a reminder"})
                    self.db.audit("worker", "stale_close", f"{project['slug']} #{ref}")
                    made += 1
            except Exception:  # one broken project must not stop the others
                log.exception("stale close scan failed for %s", project["slug"])
        return made

    def remind_needinfo(self) -> int:
        """Queue a reminder (then a close) for needinfo requests the reporter has not answered. Never auto-published."""
        made = 0
        for project in self.db.list_projects():
            pol = project["policy"]
            if not project["enabled"] or not pol["needinfo_flag"] or not (pol["needinfo_remind_days"] or pol["needinfo_close_days"]):
                continue
            try:
                made += self._remind_project(project)
            except Exception:  # one broken project must not stop the others
                log.exception("needinfo reminders failed for %s", project["slug"])
        return made

    def _queue_reminder(self, project: dict[str, Any], r: dict[str, Any], meta: dict[str, Any], actor: str) -> int:
        days = int((datetime.now(timezone.utc) - datetime.fromisoformat(r["published_at"])).total_seconds() / 86400)
        oid = self.db.add_outbox(project["id"], None, "issue_triage", r["target_ref"], title=meta["target_title"], url=meta["target_url"], verdict="needinfo_reminder",
                                 body=_remind_text(project, r, days), detail={"request": r["id"], "summary": f"No answer to the needinfo request for {days} days"})
        self.db.audit(actor, "needinfo_reminder", f"{project['slug']} #{r['target_ref']}")
        return oid

    def _queue_close(self, project: dict[str, Any], r: dict[str, Any], meta: dict[str, Any], actor: str, days: float) -> int:
        days = int(days)
        oid = self.db.add_outbox(project["id"], None, "issue_triage", r["target_ref"], title=meta["target_title"], url=meta["target_url"], verdict="needinfo_close",
                                 body=project["policy"]["needinfo_close_message"].replace("{days}", str(days)), close=True,
                                 detail={"request": r["id"], "resolution": "INCOMPLETE", "summary": f"No answer {days} days after the reminder"})
        self.db.audit(actor, "needinfo_close", f"{project['slug']} #{r['target_ref']}")
        return oid

    def snooze(self, project: dict[str, Any], ref: str, days: int, actor: str) -> bool:
        """Hold back the automatic reminder and close of one open request for `days` days (0 lifts it)."""
        for r in needinfo_mod.open_requests(self.db, project, ref):
            detail = json.loads(r["detail_json"] or "{}")
            if days:
                detail["snooze_until"] = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
            else:
                detail.pop("snooze_until", None)
            self.db.x("UPDATE outbox SET detail_json=? WHERE id=?", (json.dumps(detail), r["id"]))
            self.db.audit(actor, "needinfo_snooze", f"{project['slug']} #{ref} {days}d")
            return True
        return False

    def set_remind_message(self, project: dict[str, Any], ref: str, message: str, actor: str) -> bool:
        """Use `message` (empty: the project's) for the reminder of one open request, also in a reminder that is still pending."""
        for r in needinfo_mod.open_requests(self.db, project, ref):
            detail = json.loads(r["detail_json"] or "{}")
            if message:
                detail["remind_message"] = message
            else:
                detail.pop("remind_message", None)
            self.db.x("UPDATE outbox SET detail_json=? WHERE id=?", (json.dumps(detail), r["id"]))
            days = int((datetime.now(timezone.utc) - datetime.fromisoformat(r["published_at"])).total_seconds() / 86400)
            self.db.x("UPDATE outbox SET body=?, edited=1 WHERE project_id=? AND kind='issue_triage' AND target_ref=? AND status='pending' AND verdict='needinfo_reminder' "
                      "AND json_extract(detail_json, '$.request')=?", (_remind_text(project, {**r, "detail_json": json.dumps(detail)}, days), project["id"], ref, r["id"]))
            self.db.audit(actor, "needinfo_message", f"{project['slug']} #{ref}")
            return True
        return False

    def reassign_now(self, project: dict[str, Any], ref: str, who: str, actor: str) -> bool:
        """Move the open needinfo flag of one bug to `who` and remember it as the requestee; False when there is no such request or it is already theirs."""
        for r in needinfo_mod.open_requests(self.db, project, ref):
            if r["who"] == who:
                return False
            issue_adapter(project).reassign_info(ref, r["who"], who)
            detail = json.loads(r["detail_json"] or "{}")
            detail["needinfo"], detail["reassigned_from"] = who, [*detail.get("reassigned_from", []), r["who"]]
            self.db.x("UPDATE outbox SET detail_json=? WHERE id=?", (json.dumps(detail), r["id"]))
            self.db.audit(actor, "needinfo_reassign", f"{project['slug']} #{ref} {r['who']} -> {who}")
            return True
        return False

    def close_now(self, project: dict[str, Any], ref: str, actor: str) -> int | None:
        """Queue a close proposal for one open request regardless of the schedule; None when a close or an unpublished reminder is still around."""
        for r in needinfo_mod.open_requests(self.db, project, ref):
            if self.db.one("SELECT 1 FROM outbox WHERE project_id=? AND kind='issue_triage' AND target_ref=? AND status != 'dropped' "
                           "AND json_extract(detail_json, '$.request')=? AND (verdict='needinfo_close' OR (verdict='needinfo_reminder' AND status != 'published'))",
                           (project["id"], ref, r["id"])):
                return None
            return self._queue_close(project, r, self.db.one("SELECT target_title, target_url FROM outbox WHERE id=?", (r["id"],)), actor,
                                     (datetime.now(timezone.utc) - datetime.fromisoformat(r["published_at"])).total_seconds() / 86400)
        return None

    def remind_now(self, project: dict[str, Any], ref: str, actor: str) -> int | None:
        """Queue a reminder for one open request regardless of the schedule; None when it has one pending or sent already."""
        for r in needinfo_mod.open_requests(self.db, project, ref):
            if self.db.one("SELECT 1 FROM outbox WHERE project_id=? AND kind='issue_triage' AND target_ref=? AND status != 'dropped' "
                           "AND verdict IN ('needinfo_reminder','needinfo_close') AND json_extract(detail_json, '$.request')=?", (project["id"], ref, r["id"])):
                return None
            return self._queue_reminder(project, r, self.db.one("SELECT target_title, target_url FROM outbox WHERE id=?", (r["id"],)), actor)
        return None

    def _remind_project(self, project: dict[str, Any]) -> int:
        pol, pid, made, now = project["policy"], project["id"], 0, datetime.now(timezone.utc)
        age = lambda ts: (now - datetime.fromisoformat(ts)).total_seconds() / 86400  # noqa: E731
        for r in needinfo_mod.open_requests(self.db, project):
            if (json.loads(r["detail_json"] or "{}").get("snooze_until") or "") > now.isoformat():
                continue  # an admin snoozed the automatic reminder and close
            sent = lambda verdict: self.db.one(  # noqa: E731
                "SELECT published_at, status FROM outbox WHERE project_id=? AND kind='issue_triage' AND verdict=? AND target_ref=? "
                "AND json_extract(detail_json, '$.request')=? ORDER BY id DESC", (pid, verdict, r["target_ref"], r["id"]))
            meta = self.db.one("SELECT target_title, target_url FROM outbox WHERE id=?", (r["id"],))
            reminder, closing = sent("needinfo_reminder"), sent("needinfo_close")
            if not reminder and pol["needinfo_remind_days"] and age(r["published_at"]) >= pol["needinfo_remind_days"]:
                self._queue_reminder(project, r, meta, "worker")
                made += 1
            elif reminder and reminder["status"] == "published" and not closing and pol["needinfo_close_days"] \
                    and age(reminder["published_at"]) >= pol["needinfo_close_days"]:
                self._queue_close(project, r, meta, "worker", age(reminder["published_at"]))
                made += 1
        return made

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
                self.nudge_stale()
                self.close_stale()
                self.remind_needinfo()
                self.check_sla()
                self.escalate()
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
            job = self.db.claim_job(job_id)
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
        item = self.db.claim_approved()
        if item:
            self._publish(item)
            return True
        job = self.db.claim_job()
        if job:
            self._run_job(job)
            return True
        return False

    # ---- jobs -----------------------------------------------------------------------
    def _llm(self, project: dict[str, Any], model: str = "") -> TimedLLM:
        return TimedLLM(project_llm(project, model), self.timings, project["slug"], (self.db, project))

    def _run_job(self, job: dict[str, Any]) -> None:
        project = self.db.get_project(job["project_id"])
        t0, outcome = time.monotonic(), "done"
        self._job_log.local.job_id = job["id"]
        trace.current.set((job["payload"] or {}).get("trace") or trace.new())  # the webhook's request id when there is one
        log.info("started %s %s (attempt %s)", job["kind"], job["ref"], job["attempts"])
        handler = {"review_pr": self._review_pr, "triage_issue": self._triage_issue,
                   "ingest_issue": self._ingest_issue, "comment_reply": self._comment_reply, "sync_issues": self._sync_issues,
                   "poll_project": self._poll_project}.get(job["kind"])
        try:
            if not project or not handler:
                raise JobSkipped("project deleted or unknown job kind")
            note = handler(project, job)
            self.db.finish_job(job["id"])
            if note:
                self.db.x("UPDATE jobs SET error=? WHERE id=?", (note, job["id"]))
        except BudgetExceeded as exc:  # not a failure: wait for the budget to reset and do not use up an attempt
            outcome = "deferred"
            self.db.finish_job(job["id"], str(exc), retry_in=exc.retry_in)
            self.db.x("UPDATE jobs SET attempts = attempts - 1 WHERE id=?", (job["id"],))
        except (JobSkipped, ForgeUnsupported) as exc:
            outcome = "skipped"
            self.db.finish_job(job["id"])
            self.db.x("UPDATE jobs SET error=? WHERE id=?", (str(exc), job["id"]))
        except Exception as exc:
            outcome = "failed"
            # Adapters raise RuntimeError with a user-facing message (bad key, unreachable host); a trace only helps for real bugs.
            log.warning("job %s (%s) failed: %s", job["id"], job["kind"], exc, exc_info=not isinstance(exc, RuntimeError))
            retry = 30 * job["attempts"] if job["attempts"] < MAX_ATTEMPTS else None
            self.db.finish_job(job["id"], f"{type(exc).__name__}: {exc}", retry_in=retry)
            if retry is None and project:
                self.notifier.emit("job_failed", project, f"[{project['slug']}] {job['kind']} {job['ref']} failed",
                                   f"{type(exc).__name__}: {exc}", {"job_id": job["id"], "ref": job["ref"]})
        finally:
            took = time.monotonic() - t0
            log.info("finished: %s in %.2fs", outcome, took)
            self._job_log.local.job_id = None
            if project:
                self.timings.job(project["slug"], job["kind"], outcome, took)

    def _queue(self, project: dict[str, Any], job: dict[str, Any], kind: str, ref: str, *, verdict: str = "",
               confidence: float | None = None, body: str, title: str, url: str, labels: list[str] | None = None,
               close: bool = False, duplicate_of: str = "", detail: dict[str, Any], auto: bool) -> int:
        # A newer result replaces older undecided ones for the same target.
        self.db.x("UPDATE outbox SET status='dropped', decided_by='system (superseded)', decided_at=? "
                  "WHERE project_id=? AND kind=? AND target_ref=? AND status='pending'", (now_iso(), project["id"], kind, ref))
        item_id = self.db.add_outbox(project["id"], job["id"], kind, ref, title=title, url=url, verdict=verdict,
                                     confidence=confidence, body=body, labels=labels, close=close,
                                     duplicate_of=duplicate_of, detail=detail)
        if auto and not (close and project["policy"]["close_approvals_required"] > 1):
            self.db.decide_outbox(item_id, "approved", "auto-policy", auto=True)
        else:
            who = self._least_loaded(project["policy"]["assign_to"])
            if who:
                self.db.x("UPDATE outbox SET assignee=? WHERE id=?", (who, item_id))
                title = f"{title or ref} (assigned to {who})"
            self.notifier.emit("outbox_pending", project, f"[{project['slug']}] {kind.replace('_', ' ')} waiting for approval",
                               f"{title or ref}\nVerdict: {verdict or '-'}\n{url}", {"outbox_id": item_id, "ref": ref, "url": url})
        return item_id

    def _superseded(self, job: dict[str, Any]) -> bool:
        """A newer job for the same target is waiting, i.e. a push arrived while this one ran (or was retrying)."""
        return bool(self.db.one("SELECT 1 FROM jobs WHERE project_id=? AND kind=? AND ref=? AND status='queued' AND id>?",
                                (job["project_id"], job["kind"], job["ref"], job["id"])))

    def _review_pr(self, project: dict[str, Any], job: dict[str, Any]) -> str:
        policy = project["policy"]
        if self._superseded(job):
            raise JobSkipped("superseded by a newer push")
        cfg = project_config(self.root, project)
        classifier = TopicClassifier(cfg.topic_rules)
        mail_in = job["payload"].get("mail")
        if mail_in:
            files = extract_diff_files(mail_in["diff"])
            text = f"{mail_in['subject']}\n{mail_in['description']}"
            submission = Submission(submission_id=job["ref"], source_kind="mail_patch", title=mail_in["subject"],
                                    author_name=mail_in["name"], author_email=mail_in["from"], created_at=now_iso(),
                                    diff_text=mail_in["diff"], description=mail_in["description"], files_changed=files,
                                    topics=classifier.classify(paths=files, text=text, labels=[]))
        else:
            submission = project_adapter(project).fetch_submission(job["ref"], classifier)
        log.info("fetched PR %s: %r, %d files, %d diff bytes", job["ref"], submission.title,
                 len(submission.files_changed), len(submission.diff_text))
        if len(submission.diff_text.encode()) > policy["max_diff_bytes"]:
            raise JobSkipped(f"diff larger than max_diff_bytes ({policy['max_diff_bytes']})")
        files = list(submission.files_changed)
        carried: list[dict[str, Any]] = []
        full_diff = submission.diff_text
        file_hashes = incremental.file_hashes(submission.diff_text)
        if policy["incremental_review"] and not job["payload"].get("full") and not mail_in:
            prev = self.db.one("SELECT detail_json FROM outbox WHERE project_id=? AND kind='pr_review' AND target_ref=? "
                               "AND status IN ('pending','approved','published') ORDER BY id DESC LIMIT 1", (project["id"], job["ref"]))
            plan = incremental.plan(json.loads(prev["detail_json"]) if prev else None, submission.diff_text)
            if plan:
                changed, carried = plan
                if not changed:
                    raise JobSkipped("no file changed since the last review")
                submission = dataclasses.replace(submission, diff_text=incremental.only(submission.diff_text, changed),
                                                 files_changed=[f for f in files if f in changed])
        if files and policy["skip_paths"] and all(matches_any(f, policy["skip_paths"]) for f in files):
            raise JobSkipped("every changed file matches policy.skip_paths")
        ci: list[dict[str, str]] = []
        guidelines = policy["review_guidelines"]
        analysis = self.db.one("SELECT results_json FROM analysis WHERE project_id = ? AND ref = ?", (project["id"], job["ref"]))
        found = sarif.prompt_text(json.loads(analysis["results_json"]), files) if analysis else ""
        if found:
            guidelines = (guidelines + "\n\n" if guidelines else "") + found
        if policy["suggested_changes"]:
            guidelines = (guidelines + "\n\n" if guidelines else "") + SUGGESTION_RULE
        scoped = path_guidelines(policy["path_rules"], files)
        if scoped:
            guidelines = (guidelines + "\n\n" if guidelines else "") + scoped
        if policy["ci_context"] and not mail_in:
            try:
                ci = project_adapter(project).fetch_ci(job["ref"])
            except (NotImplementedError, ForgeUnsupported):
                pass
            except Exception as exc:  # CI is extra context; a flaky status API must not fail the review
                log.warning("CI results for %s unavailable: %s", job["ref"], exc)
            failing = [c["name"] for c in ci if c["state"] == "failure"]
            if failing:
                guidelines = (guidelines + "\n\n" if guidelines else "") + "These CI checks fail on this PR: " + ", ".join(failing) + ". Take that into account."
        context = repoctx.build(project_adapter(project), job["ref"], files, policy["repo_context_bytes"]) if policy["repo_context"] and not mail_in else ""
        lenses = resolve_lenses(policy["lenses"], load_skills(list(self.skills_dirs)), policy["lens_preflight"]) if policy["lenses"] else None
        run = ScriptRun(self.skills_cwd, {"TABA_REVIEW_MODE": "pull-request", "TABA_DIFF_BASE": submission.base_ref, "TABA_DIFF_HEAD": submission.head_ref,
                                          "RRM_PROJECT": project["slug"], "RRM_FORGE": project["forge"], "RRM_REF": str(job["ref"])},
                        self.skill_timeout, self.preflight_timeout)
        with StoreBundle(cfg) as bundle:
            record = ReviewEngine(bundle, self._llm(project)).review(
                submission, mode=policy["review_mode"], window_days=policy["window_days"],
                guidelines=guidelines, chunk=policy["chunk_large_diffs"], context=context, lenses=lenses, run=run,
                lens_clients={e.split(":", 1)[0]: self._llm(project, e.split(":", 1)[1].strip()) for e in policy["lens_models"]},
                synthesis_client=self._llm(project, policy["synthesis_model"]) if policy["synthesis_model"] else None,
                concurrency=self.lens_concurrency, synthesis=policy["lens_synthesis"],
                thread_init=lambda: setattr(self._job_log.local, "job_id", job["id"]))
            unconfirmed: list[ReviewFinding] = []
            if policy["second_model"]:
                second = ReviewEngine(bundle, self._llm(project, policy["second_model"])).review(
                    submission, mode=policy["review_mode"], window_days=policy["window_days"], persist=False,
                    guidelines=guidelines, chunk=policy["chunk_large_diffs"], context=context)
                confirmed, unconfirmed, agreed = consensus.confirm(record, second)
                record = dataclasses.replace(record, findings=confirmed, verdict=agreed)
            suggested = (suggest_reviewers(bundle, submission, exclude=policy["ignore_authors"], limit=policy["suggest_reviewers"])
                         if policy["suggest_reviewers"] else [])
            issues = linked_issues(submission) if policy["pr_memory"] or policy["check_linked_issues"] else []
            link_problems = (check_linked_issues(bundle, submission, issues, required=policy["require_linked_issue"])
                             if policy["check_linked_issues"] else [])
            related = similar_prs(bundle, submission, threshold=policy["duplicate_threshold"]) if policy["pr_memory"] else []
        if self._superseded(job):  # the review is of an outdated head; the queued job will redo it
            raise JobSkipped("superseded by a newer push while reviewing")
        kept = filter_findings(policy, record.findings)
        muted: dict[str, int] = {}
        if policy["suppress_after_dismissals"]:
            past = [json.loads(r["detail_json"]) for r in self.db.q(
                "SELECT detail_json FROM outbox WHERE project_id=? AND kind='pr_review' AND detail_json LIKE '%\"dismissed\": [\"%' "
                "ORDER BY id DESC LIMIT 500", (project["id"],))]
            muted = dismissed_patterns(past, policy["suppress_after_dismissals"])
            kept = [f for f in kept if f.pattern_key not in muted]
        verdict = effective_verdict(policy, "approve" if record.findings and not kept else record.verdict)  # all of them were ignorable
        summary = record.summary
        if carried:
            kept = kept + [ReviewFinding(**{k: v for k, v in f.items() if k in _FINDING_FIELDS}) for f in carried]
            rank = {"approve": 0, "comment": 1, "request_changes": 2}
            verdict = effective_verdict(policy, max((verdict, "comment"), key=lambda v: rank.get(v, 1)))  # open findings keep it from approving
            summary = f"Incremental review of {len(submission.files_changed)} changed file(s); {len(carried)} earlier finding(s) on unchanged files carried over. {summary}"
        elif len(submission.files_changed) < len(files):
            summary = f"Incremental review of {len(submission.files_changed)} changed file(s). {summary}"
        record = dataclasses.replace(record, verdict=verdict, findings=kept, summary=summary)
        problems = ((hygiene.check_diff(full_diff) if mail_in else hygiene.run(project_adapter(project), job["ref"], full_diff, policy))
                    if policy["patch_hygiene"] else [])
        tripwires = injection.scan(submission.title, submission.description, injection.added_lines(submission.diff_text))
        notes = (memory_note(issues, related) + reviewers_note(suggested) + hygiene.note(problems) + hygiene.ci_note(ci) + hygiene.linked_note(link_problems)
                 + (f"\n\n_Left out because admins keep dismissing them: {', '.join(sorted(muted))}._" if muted else ""))
        self._queue(
            project, job, "pr_review", job["ref"], verdict=verdict, body=format_review_markdown(record) + notes, labels=pr_labels(policy["pr_label_rules"], files),
            title=submission.title, url=submission.url,
            detail={"review_id": record.review_id, "summary": record.summary, "file_hashes": file_hashes, "carried_over": len(carried),
                    "findings": [dataclasses.asdict(f) for f in record.findings], "inline": inline_comments(record.findings, submission.diff_text) if policy["inline_comments"] else [],
                    "model": record.model, "mode": record.mode, "notes": notes, "dismissed": [],
                    "mail": {k: mail_in[k] for k in ("from", "subject", "message_id")} if mail_in else None, "hygiene": problems, "ci": ci, "suppressed_patterns": muted, "unconfirmed": [dataclasses.asdict(f) for f in unconfirmed], "paths": files, "linked_problems": link_problems, "suggested_reviewers": suggested, "linked_issues": issues, "similar_prs": related, "injection": tripwires},
            auto=should_auto_publish(policy, "pr_review", verdict=verdict, findings=len(record.findings), paths=files) and not tripwires and not unconfirmed,
        )
        return ""

    def _ingest_issue(self, project: dict[str, Any], job: dict[str, Any]) -> str:
        cfg = project_config(self.root, project)
        item = self._issue_from_job(project, job, TopicClassifier(cfg.topic_rules))
        with StoreBundle(cfg) as bundle:
            bundle.forums.upsert_many([item])
        out = self._release_needinfo(project, item)
        self._retire_followups(project, item)
        return out

    def _retire_followups(self, project: dict[str, Any], item: Any) -> None:
        """Drop queued reminders the issue has outlived: a stale nudge once anyone is active or the issue closes,
        a needinfo reminder once the request is cleared or the issue closes."""
        closed, open_req = item.status == "closed", bool(needinfo_mod.open_requests(self.db, project, item.external_id))
        for r in self.db.q("SELECT id, verdict, created_at FROM outbox WHERE project_id=? AND kind='issue_triage' AND target_ref=? AND status='pending' "
                           "AND verdict IN ('stale','stale_close','needinfo_reminder','needinfo_close')", (project["id"], item.external_id)):
            if r["verdict"].startswith("stale"):
                done = closed or _utc(item.updated_at) >= _utc(r["created_at"])
            else:
                done = closed or not open_req
            if done:
                self.db.x("UPDATE outbox SET status='dropped', decided_by='system (issue changed)', decided_at=? WHERE id=?", (now_iso(), r["id"]))
                self.db.audit("worker", "followup_retired", f"{project['slug']} #{item.external_id} ({r['verdict']})")

    def _release_needinfo(self, project: dict[str, Any], item: Any) -> str:
        """Remove the needinfo flag we set once the reporter has commented or the bug is closed."""
        if not project["policy"]["needinfo_flag"]:
            return ""
        adapter, cleared = issue_adapter(project), []
        for r in needinfo_mod.open_requests(self.db, project, item.external_id):
            if item.status != "closed" and not adapter.info_answered(item.external_id, r["who"], r["published_at"]):
                continue
            adapter.clear_info(item.external_id, r["who"])
            self.db.x("UPDATE outbox SET result_json=? WHERE id=?", (json.dumps({**r["result"], "needinfo_cleared": now_iso()}), r["id"]))
            self.db.audit("worker", "needinfo_cleared", f"{project['slug']} #{item.external_id} ({'closed' if item.status == 'closed' else 'answered'})")
            cleared.append(item.external_id)
        return f"cleared needinfo on {item.external_id}" if cleared else ""

    def _issue_from_job(self, project: dict[str, Any], job: dict[str, Any], classifier: TopicClassifier) -> ForumItem:
        issue = job["payload"].get("issue")
        if issue:
            topics = classifier.classify(text=f"{issue['title']}\n{issue['body']}", labels=issue["labels"])
            return issue_to_forum_item(issue_view(project)["forge"], issue, topics)
        return fetch_issue_item(issue_adapter(project), issue_view(project), job["ref"], classifier)

    @staticmethod
    def _history_labels(bundle: StoreBundle, item: Any) -> list[str]:
        """Topic labels from the author's track record, only when the issue's own text matched no topic."""
        if set(item.topics) - {"general"}:  # "general" is the classifier's no-match fallback
            return []
        profile = bundle.contributors.get_profile(item.author)
        return [f"topic:{t}" for t in (profile.expertise_topics[:2] if profile else [])]

    def _other_projects_issues(self, project: dict[str, Any], item: ForumItem) -> list[ForumItem]:
        """Similar issues of the projects named in policy.cross_project_duplicates, with ids rewritten to `slug#N`."""
        out: list[ForumItem] = []
        for slug in project["policy"]["cross_project_duplicates"]:
            other = self.db.one("SELECT id FROM projects WHERE slug=?", (slug,))
            if not other or other["id"] == project["id"]:
                continue
            try:
                with StoreBundle(project_config(self.root, self.db.get_project(other["id"]))) as b:
                    found = b.fanout_search("forums", f"{item.title} {item.body[:500]}", limit=10)
            except Exception as exc:  # another project's store must not stop this triage
                log.warning("cross-project search in %s failed: %s", slug, exc)
                continue
            out += [dataclasses.replace(f, external_id=f"{slug}#{f.external_id}") for f in found if f.source_kind.endswith("_issue")]
        return out

    def _triage_issue(self, project: dict[str, Any], job: dict[str, Any]) -> str:
        policy = project["policy"]
        cfg = project_config(self.root, project)
        item = self._issue_from_job(project, job, TopicClassifier(cfg.topic_rules))
        if item.status == "closed":
            raise JobSkipped("issue already closed")
        why_spam = looks_like_spam(item) if policy["spam_action"] != "off" else ""
        if why_spam:
            close = policy["spam_action"] == "close"
            self._queue(project, job, "issue_triage", job["ref"], verdict="spam", body="", title=item.title, url=item.url,
                        labels=[policy["spam_label"]], close=close, detail={"summary": f"Looks like spam: {why_spam}"}, auto=False)
            return ""
        with StoreBundle(cfg) as bundle:
            res = triage_issue(bundle, self._llm(project), item, threshold=policy["duplicate_threshold"],
                               use_topic_labels=policy["triage_labels"], vocabulary=policy["label_vocabulary"],
                               check_missing=policy["ask_missing_info"], extra=self._other_projects_issues(project, item))
            bundle.forums.upsert_many([item])  # remember it only after matching so it cannot match itself
            history = self._history_labels(bundle, item) if policy["labels_from_history"] else []
            related_prs = prs_for_issue(bundle, item, threshold=policy["duplicate_threshold"]) if policy["link_prs_to_issues"] else []
        pr_note = issue_prs_note(related_prs)
        dup_title = next((c["title"] for c in res.candidates if c["external_id"] == res.duplicate_of), "")
        labels: list[str] = list(res.suggested_labels) if policy["triage_labels"] else []
        labels += [x for x in history if x not in labels]
        prio = priority_label(policy["priority_rules"], item)
        if prio and prio not in labels:
            labels.append(prio)
        tripwires = injection.scan(item.title, item.body)
        close = needinfo = False
        if res.is_duplicate:
            body = triage_comment(res, dup_title) + pr_note
            if policy["duplicate_action"] in ("comment_label", "comment_close"):
                labels.insert(0, policy["duplicate_label"])
            close = policy["duplicate_action"] == "comment_close"
        elif policy["comment_on_non_duplicates"] or res.missing_info or res.technical_review:
            body = triage_comment(res, "") + pr_note
            if res.missing_info and policy["needs_info_label"]:
                labels.append(policy["needs_info_label"])
            needinfo = bool(res.missing_info and policy["needinfo_flag"] and issue_view(project)["forge"] == "bugzilla" and item.author)
        elif labels or pr_note:
            body = pr_note.strip()
        else:
            raise JobSkipped("no duplicate found and no labels to apply")
        self._queue(
            project, job, "issue_triage", job["ref"], verdict="duplicate" if res.is_duplicate else "ok",
            confidence=res.confidence, body=body, title=item.title, url=item.url, labels=labels, close=close,
            duplicate_of=res.duplicate_of if res.is_duplicate else "",
            detail={"summary": res.summary, "reasoning": res.reasoning, "technical_review": res.technical_review, "candidates": res.candidates,
                    "suggested_labels": res.suggested_labels, "missing_info": res.missing_info, "injection": tripwires, "related_prs": related_prs,
                    **({"needinfo": item.author} if needinfo else {})},
            auto=should_auto_publish(policy, "issue_triage", confidence=res.confidence, is_duplicate=res.is_duplicate)
                 and not tripwires and not res.technical_review,
        )
        return ""

    def _comment_reply(self, project: dict[str, Any], job: dict[str, Any]) -> str:
        """The PR author said "fixed" or "won't fix": mark the findings of the last published review in the memory."""
        outcome = replies.classify((job["payload"] or {}).get("text", ""))
        last = self.db.one("SELECT detail_json FROM outbox WHERE project_id=? AND kind='pr_review' AND target_ref=? AND status='published' ORDER BY id DESC LIMIT 1",
                           (project["id"], job["ref"]))
        if not outcome or not last:
            raise JobSkipped("no published review of this PR to attach the reply to")
        detail = json.loads(last["detail_json"] or "{}")
        ids = [f["finding_id"] for f in detail.get("findings", []) if f["finding_id"] not in detail.get("dismissed", [])]
        with StoreBundle(project_config(self.root, project)) as bundle:
            for fid in ids:
                bundle.reviews.set_finding_status(fid, outcome)
        self.db.audit("webhook", f"reply_{outcome}", f"{project['slug']} #{job['ref']} {len(ids)} findings")
        return ""

    def _poll_project(self, project: dict[str, Any], job: dict[str, Any]) -> str:
        return f"queued {self.poll_project(project, manual=True)} for review"

    def _sync_issues(self, project: dict[str, Any], job: dict[str, Any]) -> str:
        cfg = project_config(self.root, project)
        items = issue_adapter(project).fetch_issues(TopicClassifier(cfg.topic_rules), state="all", limit=200)
        with StoreBundle(cfg) as bundle:
            n = bundle.forums.upsert_many(items)
        return f"synced {n} issues into memory only; use Poll now to queue open ones for review"

    # ---- publishing -----------------------------------------------------------------
    def _publish(self, item: dict[str, Any]) -> None:
        project = self.db.get_project(item["project_id"])
        result: dict[str, Any] = dict(item["result"] or {})
        done: list[str] = list(result.get("done", []))
        try:
            if not project:
                raise RuntimeError("project deleted")
            if project["policy"]["dry_run"]:
                result["dry_run"] = True
            elif item["kind"] == "pr_review" and (item["detail"] or {}).get("mail"):
                m = item["detail"]["mail"]
                if "mail" not in done:
                    subj = m["subject"] if m["subject"].lower().startswith("re:") else f"Re: {m['subject']}"
                    mail.send([m["from"], *project["policy"]["mail_reply_cc"]], subj, item["body"], in_reply_to=m["message_id"])
                    result["mail"] = {"to": [m["from"], *project["policy"]["mail_reply_cc"]]}
                    done.append("mail")
            else:
                adapter = project_adapter(project) if item["kind"] == "pr_review" else issue_adapter(project)
                ref = item["target_ref"]
                if item["kind"] == "pr_review":
                    if "review" not in done:
                        inline = [c for c in (item["detail"] or {}).get("inline", []) if c["finding_id"] not in (item["detail"] or {}).get("dismissed", [])]
                        if inline:
                            result["review"] = adapter.post_review_inline(ref, item["body"], item["verdict"], inline)
                        else:
                            result["review"] = adapter.post_review_body(ref, item["body"], item["verdict"])
                        done.append("review")
                    if item["labels"] and "labels" not in done:
                        try:
                            result["labels"] = adapter.add_pr_labels(ref, item["labels"])
                        except Exception as exc:  # the review is out; a label the forge refuses is not worth a retry loop
                            result["labels_error"] = f"{type(exc).__name__}: {exc}"
                        done.append("labels")
                    who = [s["handle"] for s in (item["detail"] or {}).get("suggested_reviewers", [])]
                    if project["policy"]["assign_reviewers"] and who and "reviewers" not in done:
                        try:
                            result["reviewers"] = adapter.request_reviewers(ref, who)
                        except Exception as exc:  # the review is out; an unassignable user is not worth a retry loop
                            result["reviewers_error"] = f"{type(exc).__name__}: {exc}"
                        done.append("reviewers")
                else:  # each step is recorded so a retry after a partial failure never double-comments
                    if item["body"].strip() and "comment" not in done:
                        result["comment"] = adapter.post_issue_comment(ref, item["body"])
                        done.append("comment")
                    who = (item["detail"] or {}).get("needinfo")
                    if who and "needinfo" not in done:
                        try:
                            result["needinfo"] = adapter.request_info(ref, who)
                        except Exception as exc:  # the comment already asks; a flag the tracker refuses is not worth a retry loop
                            result["needinfo_error"] = f"{type(exc).__name__}: {exc}"
                        done.append("needinfo")
                    if item["labels"] and "labels" not in done:
                        result["labels"] = adapter.add_issue_labels(ref, item["labels"])
                        done.append("labels")
                    if item["close"] and "close" not in done:
                        res_kw = {"resolution": item["detail"]["resolution"]} if (item["detail"] or {}).get("resolution") else {}
                        result["close"] = adapter.close_issue(ref, duplicate_of=item["duplicate_of"], **res_kw)
                        done.append("close")
            result["done"] = done
            self.db.finish_outbox(item["id"], result=result)
            self.db.audit("worker", "publish", f"outbox {item['id']} -> {item['kind']} #{item['target_ref']}")
            if project:
                self.notifier.emit("published", project, f"[{project['slug']}] published {item['kind'].replace('_', ' ')} #{item['target_ref']}",
                                   item["target_url"], {"outbox_id": item["id"], "ref": item["target_ref"], "url": item["target_url"]})
        except Exception as exc:
            log.warning("publish of outbox %s failed: %s", item["id"], exc)
            result["done"] = done
            self.db.finish_outbox(item["id"], result=result, error=f"{type(exc).__name__}: {exc}")
            if project:
                self.notifier.emit("publish_failed", project, f"[{project['slug']}] publishing #{item['target_ref']} failed",
                                   f"{type(exc).__name__}: {exc}", {"outbox_id": item["id"], "ref": item["target_ref"]})
