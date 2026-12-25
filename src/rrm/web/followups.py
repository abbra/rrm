"""What happens to results and issues nobody reacts to: escalation, SLA alerts, stale issues and needinfo requests.

The worker runs the scheduled parts; the API uses the same functions for one request at a time.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..storage.sync import StoreBundle
from . import connect, needinfo as needinfo_mod, outbox
from .db import WebDB
from .notify import Notifier
from .typestate import NotFound, WrongState

log = logging.getLogger("rrm.web.worker")


def _utc(ts: str) -> datetime:
    t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _remind_text(project: dict[str, Any], message: str, days: int) -> str:
    """The reminder text of one needinfo request: its own message when an admin set one, else the project's."""
    return (message or project["policy"]["needinfo_remind_message"]).replace("{days}", str(days))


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
            made += _remind_project(db, project)
        except Exception:  # one broken project must not stop the others
            log.exception("needinfo reminders failed for %s", project["slug"])
    return made


def _remind_project(db: WebDB, project: dict[str, Any]) -> int:
    pol, pid, made, now = project["policy"], project["id"], 0, datetime.now(timezone.utc)
    age = lambda ts: (now - datetime.fromisoformat(ts)).total_seconds() / 86400  # noqa: E731
    for r in needinfo_mod.open_requests(db, project):
        if (json.loads(r["detail_json"] or "{}").get("snooze_until") or "") > now.isoformat():
            continue  # an admin snoozed the automatic reminder and close
        sent = lambda verdict: db.one(  # noqa: E731
            "SELECT published_at, status FROM outbox WHERE project_id=? AND kind='issue_triage' AND verdict=? AND target_ref=? "
            "AND json_extract(detail_json, '$.request')=? ORDER BY id DESC", (pid, verdict, r["target_ref"], r["id"]))
        meta = db.one("SELECT target_title, target_url FROM outbox WHERE id=?", (r["id"],))
        reminder, closing = sent("needinfo_reminder"), sent("needinfo_close")
        if not reminder and pol["needinfo_remind_days"] and age(r["published_at"]) >= pol["needinfo_remind_days"]:
            _queue_reminder(db, project, r, meta, "worker")
            made += 1
        elif reminder and reminder["status"] == "published" and not closing and pol["needinfo_close_days"] \
                and age(reminder["published_at"]) >= pol["needinfo_close_days"]:
            _queue_close(db, project, r, meta, "worker", age(reminder["published_at"]))
            made += 1
    return made


def _queue_reminder(db: WebDB, project: dict[str, Any], r: dict[str, Any], meta: dict[str, Any], actor: str) -> int:
    days = int((datetime.now(timezone.utc) - datetime.fromisoformat(r["published_at"])).total_seconds() / 86400)
    oid = db.add_outbox(project["id"], None, "issue_triage", r["target_ref"], title=meta["target_title"], url=meta["target_url"], verdict="needinfo_reminder",
                             body=_remind_text(project, json.loads(r["detail_json"] or "{}").get("remind_message", ""), days), detail={"request": r["id"], "summary": f"No answer to the needinfo request for {days} days"})
    db.audit(actor, "needinfo_reminder", f"{project['slug']} #{r['target_ref']}")
    return oid


def _queue_close(db: WebDB, project: dict[str, Any], r: dict[str, Any], meta: dict[str, Any], actor: str, days: float) -> int:
    days = int(days)
    oid = db.add_outbox(project["id"], None, "issue_triage", r["target_ref"], title=meta["target_title"], url=meta["target_url"], verdict="needinfo_close",
                             body=project["policy"]["needinfo_close_message"].replace("{days}", str(days)), close=True,
                             detail={"request": r["id"], "resolution": "INCOMPLETE", "summary": f"No answer {days} days after the reminder"})
    db.audit(actor, "needinfo_close", f"{project['slug']} #{r['target_ref']}")
    return oid


def remind_now(db: WebDB, project: dict[str, Any], ref: str, actor: str) -> int | None:
    """Queue a reminder for one open request regardless of the schedule; None when it has one pending or sent already."""
    for r in needinfo_mod.open_requests(db, project, ref):
        if db.one("SELECT 1 FROM outbox WHERE project_id=? AND kind='issue_triage' AND target_ref=? AND status != 'dropped' "
                       "AND verdict IN ('needinfo_reminder','needinfo_close') AND json_extract(detail_json, '$.request')=?", (project["id"], ref, r["id"])):
            return None
        return _queue_reminder(db, project, r, db.one("SELECT target_title, target_url FROM outbox WHERE id=?", (r["id"],)), actor)
    return None


def close_now(db: WebDB, project: dict[str, Any], ref: str, actor: str) -> int | None:
    """Queue a close proposal for one open request regardless of the schedule; None when a close or an unpublished reminder is still around."""
    for r in needinfo_mod.open_requests(db, project, ref):
        if db.one("SELECT 1 FROM outbox WHERE project_id=? AND kind='issue_triage' AND target_ref=? AND status != 'dropped' "
                       "AND json_extract(detail_json, '$.request')=? AND (verdict='needinfo_close' OR (verdict='needinfo_reminder' AND status != 'published'))",
                       (project["id"], ref, r["id"])):
            return None
        return _queue_close(db, project, r, db.one("SELECT target_title, target_url FROM outbox WHERE id=?", (r["id"],)), actor,
                                 (datetime.now(timezone.utc) - datetime.fromisoformat(r["published_at"])).total_seconds() / 86400)
    return None


def snooze(db: WebDB, project: dict[str, Any], ref: str, days: int, actor: str) -> bool:
    """Hold back the automatic reminder and close of one open request for `days` days (0 lifts it)."""
    for r in needinfo_mod.open_requests(db, project, ref):
        until = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat() if days else None
        outbox.load(db, r["id"], outbox.Published).annotate(snooze_until=until)
        db.audit(actor, "needinfo_snooze", f"{project['slug']} #{ref} {days}d")
        return True
    return False


def set_remind_message(db: WebDB, project: dict[str, Any], ref: str, message: str, actor: str) -> bool:
    """Use `message` (empty: the project's) for the reminder of one open request, also in a reminder that is still pending."""
    for r in needinfo_mod.open_requests(db, project, ref):
        days = int((datetime.now(timezone.utc) - datetime.fromisoformat(r["published_at"])).total_seconds() / 86400)
        text = _remind_text(project, message, days)
        with db.tx():
            outbox.load(db, r["id"], outbox.Published).annotate(remind_message=message or None)
            for queued in db.q("SELECT id FROM outbox WHERE project_id=? AND kind='issue_triage' AND target_ref=? AND status='pending' "
                                    "AND verdict='needinfo_reminder' AND json_extract(detail_json, '$.request')=?", (project["id"], ref, r["id"])):
                outbox.load(db, queued["id"], outbox.Pending).revise(lambda _: {"body": text})
        db.audit(actor, "needinfo_message", f"{project['slug']} #{ref}")
        return True
    return False


def reassign_now(db: WebDB, project: dict[str, Any], ref: str, who: str, actor: str) -> bool:
    """Move the open needinfo flag of one bug to `who` and remember it as the requestee; False when there is no such request or it is already theirs."""
    for r in needinfo_mod.open_requests(db, project, ref):
        if r["who"] == who:
            return False
        connect.issue_adapter(project).reassign_info(ref, r["who"], who)
        detail = json.loads(r["detail_json"] or "{}")
        outbox.load(db, r["id"], outbox.Published).annotate(needinfo=who, reassigned_from=[*detail.get("reassigned_from", []), r["who"]])
        db.audit(actor, "needinfo_reassign", f"{project['slug']} #{ref} {r['who']} -> {who}")
        return True
    return False


def release_needinfo(db: WebDB, project: dict[str, Any], item: Any) -> str:
    """Remove the needinfo flag we set once the reporter has commented or the bug is closed."""
    if not project["policy"]["needinfo_flag"]:
        return ""
    adapter, cleared = connect.issue_adapter(project), []
    for r in needinfo_mod.open_requests(db, project, item.external_id):
        if item.status != "closed" and not adapter.info_answered(item.external_id, r["who"], r["published_at"]):
            continue
        adapter.clear_info(item.external_id, r["who"])
        outbox.load(db, r["id"], outbox.Published).needinfo_cleared()
        db.audit("worker", "needinfo_cleared", f"{project['slug']} #{item.external_id} ({'closed' if item.status == 'closed' else 'answered'})")
        cleared.append(item.external_id)
    return f"cleared needinfo on {item.external_id}" if cleared else ""


def retire(db: WebDB, project: dict[str, Any], item: Any) -> None:
    """Drop queued reminders the issue has outlived: a stale nudge once anyone is active or the issue closes,
    a needinfo reminder once the request is cleared or the issue closes."""
    closed, open_req = item.status == "closed", bool(needinfo_mod.open_requests(db, project, item.external_id))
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
