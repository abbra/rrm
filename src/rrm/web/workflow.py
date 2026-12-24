"""What each project does with an incoming event, how much sits at each stage, and what a given user has to act on."""
from __future__ import annotations

import json
import time
from typing import Any

from .db import ACCOUNT_ROLES, WebDB


def _iso_ago(hours: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - hours * 3600))


def rules(policy: dict[str, Any]) -> dict[str, list[str]]:
    """The project's policy in plain sentences, grouped by stage; a read-only view, the policy stays the definition."""
    intake = [k for k, on in (("pull requests are reviewed", policy["review_prs"]), ("issues are triaged", policy["triage_issues"])) if on]
    if policy["skip_draft_prs"]:
        intake.append("draft PRs are skipped")
    decide = []
    for kind, label in (("pr_review", "reviews"), ("issue_triage", "triage results")):
        mode = policy["publish"].get(kind, "manual")
        decide.append(f"{label}: {'a person decides' if mode == 'manual' else 'published automatically when confident' if mode == 'auto' else 'automatic when confident, else a person decides'}")
    if policy["approvals_required"] > 1:
        decide.append(f"{policy['approvals_required']} different approvers needed")
    if policy["close_approvals_required"] > 1:
        decide.append(f"closing an issue needs {policy['close_approvals_required']} approvers")
    if policy["assign_to"]:
        decide.append("assigned to " + ", ".join(policy["assign_to"]))
    if policy["escalate_after_hours"] and policy["escalate_to"]:
        decide.append(f"escalated to {', '.join(policy['escalate_to'])} after {policy['escalate_after_hours']} h")
    if policy["sla_hours"]:
        decide.append(f"SLA {policy['sla_hours']} h")
    publish = ["dry run: nothing reaches the forge"] if policy["dry_run"] else ["posted to the forge"]
    return {"intake": intake or ["nothing is processed"], "decide": decide, "publish": publish}


def build(db: WebDB, user: dict[str, Any]) -> dict[str, Any]:
    since = _iso_ago(7 * 24)
    memberships = db.member_roles(user["id"])
    projects: list[dict[str, Any]] = []
    needs: list[dict[str, Any]] = []
    for p in db.q("SELECT id FROM projects ORDER BY name"):
        if user["role"] == "member" and p["id"] not in memberships:
            continue
        proj = db.get_project(p["id"])
        policy = proj["policy"]
        pid = proj["id"]
        jobs = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM jobs WHERE project_id=? GROUP BY status", (pid,))}
        box = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM outbox WHERE project_id=? GROUP BY status", (pid,))}
        recent = {r["status"]: r["n"] for r in db.q(
            "SELECT status, COUNT(*) n FROM outbox WHERE project_id=? AND status IN ('published','dropped') AND COALESCE(NULLIF(published_at,''), decided_at) >= ? GROUP BY status",
            (pid, since))}
        # the role this user has here decides whether unassigned work is theirs to pick up
        can_decide = max(ACCOUNT_ROLES.index(user["role"]), ACCOUNT_ROLES.index(memberships.get(pid, "member"))) >= ACCOUNT_ROLES.index("approver")
        late = _iso_ago(policy["sla_hours"]) if policy["sla_hours"] else ""
        pend = {"mine": 0, "unassigned": 0, "others": 0, "overdue": 0, "escalated": 0}
        for o in db.q("SELECT id, kind, target_ref, target_title, status, assignee, created_at, detail_json, close FROM outbox "
                      "WHERE project_id=? AND status IN ('pending','failed') ORDER BY id LIMIT 500", (pid,)):
            detail = json.loads(o["detail_json"] or "{}")
            why, rank = [], 9
            if o["status"] == "failed":
                if can_decide:
                    why, rank = ["publishing failed"], 1
            else:
                mine = o["assignee"] == user["username"]
                pend["mine" if mine else "unassigned" if not o["assignee"] else "others"] += 1
                votes = detail.get("approvals", [])
                need = max(policy["approvals_required"], policy["close_approvals_required"] if o["close"] else 1)
                overdue = bool(late) and o["created_at"] < late
                pend["overdue"] += overdue
                pend["escalated"] += "escalated" in detail
                if mine or (not o["assignee"] and can_decide):
                    why.append("assigned to you" if mine else "unassigned")
                    rank = 5 if mine else 6
                    if "escalated" in detail:
                        why.append("escalated"); rank = 2
                    if overdue:
                        why.append("overdue"); rank = min(rank, 3)
                    if votes and need > len(votes) and user["username"] not in votes:
                        why.append(f"{len(votes)} of {need} approvals"); rank = min(rank, 4)
            if why:
                needs.append({"id": o["id"], "project_id": pid, "project": proj["slug"], "kind": o["kind"], "title": o["target_title"] or o["target_ref"],
                              "created_at": o["created_at"], "why": why, "rank": rank})
        projects.append({
            "id": pid, "slug": proj["slug"], "name": proj["name"], "enabled": bool(proj["enabled"]),
            "stages": [
                {"key": "analysing", "label": "Analysing", "count": jobs.get("queued", 0) + jobs.get("running", 0),
                 "href": f"#/jobs?status=active&project={pid}", "rules": rules(policy)["intake"]},
                {"key": "decide", "label": "Awaiting a decision", "count": box.get("pending", 0), "href": f"#/queue?status=pending&project={pid}",
                 "rules": rules(policy)["decide"], "split": pend},
                {"key": "publish", "label": "Publishing", "count": box.get("approved", 0) + box.get("publishing", 0), "href": f"#/queue?status=in_flight&project={pid}",
                 "rules": rules(policy)["publish"]},
                {"key": "done", "label": "Published (7 days)", "count": recent.get("published", 0), "href": f"#/queue?status=published&project={pid}&recent=7d", "rules": []},
            ],
            "dropped": recent.get("dropped", 0),
            "failed": {"jobs": jobs.get("failed", 0), "outbox": box.get("failed", 0)},
        })
    needs.sort(key=lambda n: (n["rank"], n["created_at"]))
    return {"projects": projects, "needs": needs[:50], "needs_total": len(needs)}
