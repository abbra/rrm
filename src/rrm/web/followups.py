"""What happens to results and issues nobody reacts to: escalation, SLA alerts, stale issues and needinfo requests.

The worker runs the scheduled parts; the API uses the same functions for one request at a time.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..storage.sync import StoreBundle
from . import connect, needinfo, outbox
from .db import WebDB
from .notify import Notifier
from .typestate import NotFound, WrongState

log = logging.getLogger("rrm.web.worker")


def _utc(ts: str) -> datetime:
    t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def escalate(db: WebDB, notifier: Notifier) -> int:
    """Hand each result still pending after the project's escalate_after_hours to its escalate_to list, once."""
    made = 0
    for project in db.list_projects():
        hours, to = project["policy"]["escalate_after_hours"], project["policy"]["escalate_to"]
        if not project["enabled"] or hours <= 0 or not to:
            continue
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - hours * 3600))
        try:
            for r in db.q("SELECT id, target_ref, target_title, target_url, assignee FROM outbox WHERE project_id=? AND status='pending' "
                               "AND created_at < ? AND json_extract(detail_json, '$.escalated') IS NULL LIMIT 100", (project["id"], cutoff)):
                who = outbox.least_loaded(db, [u for u in to if u != r["assignee"]] or to)
                try:
                    outbox.load(db, r["id"], outbox.Pending).escalate(who)
                except (NotFound, WrongState):
                    continue  # decided meanwhile
                db.audit("worker", "escalated", f"{project['slug']} #{r['target_ref']} -> {who or 'nobody'}")
                notifier.emit("escalated", project, f"[{project['slug']}] escalated to {who or 'nobody (no active user)'}",
                                   f"{r['target_title'] or r['target_ref']}\nPending more than {hours} h; was assigned to {r['assignee'] or 'nobody'}\n{r['target_url']}",
                                   {"outbox_id": r["id"], "ref": r["target_ref"], "url": r["target_url"]})
                made += 1
        except Exception:  # one broken project must not stop the others
            log.exception("escalation failed for %s", project["slug"])
    return made


def check_sla(db: WebDB, notifier: Notifier) -> int:
    """Raise `sla_breach` once for each result that has waited for a decision longer than the project's sla_hours."""
    made = 0
    for project in db.list_projects():
        hours = project["policy"]["sla_hours"]
        if not project["enabled"] or hours <= 0:
            continue
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - hours * 3600))
        try:
            for r in db.q("SELECT id, kind, target_ref, target_title, target_url, created_at FROM outbox WHERE project_id=? AND status='pending' "
                               "AND created_at < ? AND json_extract(detail_json, '$.sla_alerted') IS NULL LIMIT 100", (project["id"], cutoff)):
                try:
                    outbox.load(db, r["id"], outbox.Pending).sla_alerted()
                except (NotFound, WrongState):
                    continue  # decided meanwhile
                db.audit("worker", "sla_breach", f"{project['slug']} #{r['target_ref']}")
                notifier.emit("sla_breach", project, f"[{project['slug']}] waiting more than {hours} h for a decision",
                                   f"{r['target_title'] or r['target_ref']}\nQueued since {r['created_at']}\n{r['target_url']}",
                                   {"outbox_id": r["id"], "ref": r["target_ref"], "url": r["target_url"]})
                made += 1
        except Exception:  # one broken project must not stop the others
            log.exception("SLA check failed for %s", project["slug"])
    return made


def nudge_stale(db: WebDB, root: Path) -> int:
    """Queue a reminder for each open issue idle longer than the project's stale_days (never auto-published)."""
    made = 0
    for project in db.list_projects():
        days = project["policy"]["stale_days"]
        if not project["enabled"] or not project["policy"]["triage_issues"] or days <= 0:
            continue
        try:
            made += _nudge_project(db, root, project, days)
        except Exception:  # one broken project must not stop the others
            log.exception("stale scan failed for %s", project["slug"])
    return made


def _nudge_project(db: WebDB, root: Path, project: dict[str, Any], days: int) -> int:
    policy = project["policy"]
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - days * 86400))
    with StoreBundle(connect.project_config(root, project)) as bundle:
        rows = bundle.forums.conn.execute(
            "SELECT external_id, title, url FROM forum_items WHERE source_kind = ? AND status = 'open' "
            "AND updated_at < ? ORDER BY updated_at LIMIT 50", (f"{connect.issue_view(project)['forge']}_issue", cutoff)).fetchall()
    made = 0
    for r in rows:
        ref = str(r["external_id"])
        # one proposal per issue per idle period, whatever became of the last one
        if db.one("SELECT 1 FROM outbox WHERE project_id=? AND kind='issue_triage' AND verdict='stale' "
                       "AND target_ref=? AND created_at >= ?", (project["id"], ref, cutoff)):
            continue
        db.add_outbox(project["id"], None, "issue_triage", ref, title=r["title"], url=r["url"], verdict="stale",
                           body=policy["stale_message"].replace("{days}", str(days)),
                           labels=[policy["stale_label"]] if policy["stale_label"] else [],
                           detail={"summary": f"No activity for {days}+ days"})
        db.audit("worker", "stale_nudge", f"{project['slug']} #{ref}")
        made += 1
    return made


def close_stale(db: WebDB, root: Path) -> int:
    """Queue a close for each nudged open issue still idle after `stale_close_days` (never auto-published)."""
    made = 0
    for project in db.list_projects():
        days = project["policy"]["stale_close_days"]
        if not project["enabled"] or not project["policy"]["triage_issues"] or days <= 0:
            continue
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - days * 86400))
        try:
            with StoreBundle(connect.project_config(root, project)) as bundle:
                rows = bundle.forums.conn.execute(
                    "SELECT external_id, title, url FROM forum_items WHERE source_kind = ? AND status = 'open' "
                    "AND updated_at < ? ORDER BY updated_at LIMIT 50", (f"{connect.issue_view(project)['forge']}_issue", cutoff)).fetchall()
            for r in rows:
                ref = str(r["external_id"])
                nudged = db.one("SELECT 1 FROM outbox WHERE project_id=? AND kind='issue_triage' AND verdict='stale' "
                                     "AND target_ref=? AND status='published'", (project["id"], ref))
                if not nudged or db.one("SELECT 1 FROM outbox WHERE project_id=? AND kind='issue_triage' AND verdict='stale_close' "
                                             "AND target_ref=? AND created_at >= ?", (project["id"], ref, cutoff)):
                    continue
                db.add_outbox(project["id"], None, "issue_triage", ref, title=r["title"], url=r["url"], verdict="stale_close",
                                   body=project["policy"]["stale_close_message"].replace("{days}", str(days)), close=True,
                                   detail={"summary": f"No activity for {days}+ days after a reminder"})
                db.audit("worker", "stale_close", f"{project['slug']} #{ref}")
                made += 1
        except Exception:  # one broken project must not stop the others
            log.exception("stale close scan failed for %s", project["slug"])
    return made


def remind_needinfo(db: WebDB) -> int:
    """Queue a reminder (then a close) for needinfo requests the reporter has not answered. Never auto-published."""
    made = 0
    for project in db.list_projects():
        pol = project["policy"]
        if not project["enabled"] or not pol["needinfo_flag"] or not (pol["needinfo_remind_days"] or pol["needinfo_close_days"]):
            continue
        try:
            made += sum(r.follow_up(project) is not None for r in needinfo.open_requests(db, project["id"]))
        except Exception:  # one broken project must not stop the others
            log.exception("needinfo reminders failed for %s", project["slug"])
    return made


def release_needinfo(db: WebDB, project: dict[str, Any], item: Any) -> str:
    """Remove the needinfo flag we set once the reporter has commented or the bug is closed."""
    if not project["policy"]["needinfo_flag"]:
        return ""
    adapter, cleared = connect.issue_adapter(project), []
    for r in needinfo.open_requests(db, project["id"], item.external_id):
        if item.status != "closed" and not adapter.info_answered(item.external_id, r.who, r.row["published_at"]):
            continue
        adapter.clear_info(item.external_id, r.who)
        r.cleared()
        db.audit("worker", "needinfo_cleared", f"{project['slug']} #{item.external_id} ({'closed' if item.status == 'closed' else 'answered'})")
        cleared.append(item.external_id)
    return f"cleared needinfo on {item.external_id}" if cleared else ""


def retire(db: WebDB, project: dict[str, Any], item: Any) -> None:
    """Drop queued reminders the issue has outlived: a stale nudge once anyone is active or the issue closes,
    a needinfo reminder once the request is cleared or the issue closes."""
    closed, open_req = item.status == "closed", bool(needinfo.open_requests(db, project["id"], item.external_id))
    for r in db.q("SELECT id, verdict, created_at FROM outbox WHERE project_id=? AND kind='issue_triage' AND target_ref=? AND status='pending' "
                       "AND verdict IN ('stale','stale_close','needinfo_reminder','needinfo_close')", (project["id"], item.external_id)):
        if r["verdict"].startswith("stale"):
            done = closed or _utc(item.updated_at) >= _utc(r["created_at"])
        else:
            done = closed or not open_req
        if done:
            try:
                outbox.load(db, r["id"], outbox.Pending).drop("system (issue changed)")
            except (NotFound, WrongState):
                continue  # decided meanwhile
            db.audit("worker", "followup_retired", f"{project['slug']} #{item.external_id} ({r['verdict']})")
