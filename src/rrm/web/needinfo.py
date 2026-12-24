"""Bugzilla needinfo requests that are still waiting for the reporter, across all projects."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from .db import WebDB


def open_requests(db: WebDB, project: dict[str, Any], ref: str = "") -> list[dict[str, Any]]:
    """Published triage results whose needinfo request has not been cleared yet."""
    rows = db.q("SELECT id, target_ref, detail_json, result_json, published_at FROM outbox WHERE project_id=? AND kind='issue_triage' "
                "AND status='published' AND detail_json LIKE '%\"needinfo\"%'" + (" AND target_ref=?" if ref else ""),
                (project["id"], ref) if ref else (project["id"],))
    out = []
    for r in rows:
        res, who = json.loads(r["result_json"] or "null") or {}, json.loads(r["detail_json"] or "{}").get("needinfo")
        if who and res.get("needinfo") and not res.get("needinfo_cleared"):
            out.append({**r, "result": res, "who": who})
    return out


def build(db: WebDB, project_id: int | None = None, who: str = "", state: str = "", limit: int = 500,
          visible: list[int] | None = None) -> dict[str, Any]:
    """Open requests, optionally of one project or reporter (substring); `counts` ignore the stage filter so it can be changed.
    `visible` limits the projects to those the user may see."""
    now = datetime.now(timezone.utc)
    items: list[dict[str, Any]] = []
    for p in db.q("SELECT id FROM projects" + (" WHERE id=?" if project_id else "") + " ORDER BY name", (project_id,) if project_id else ()):
        if visible is not None and p["id"] not in visible:
            continue
        project = db.get_project(p["id"])
        reqs = open_requests(db, project)
        if not reqs:
            continue
        follow = {}  # request outbox id -> latest reminder/close row
        for f in db.q("SELECT id, verdict, status, published_at, detail_json FROM outbox WHERE project_id=? AND kind='issue_triage' "
                      "AND verdict IN ('needinfo_reminder','needinfo_close') AND status != 'dropped' ORDER BY id", (project["id"],)):
            follow[json.loads(f["detail_json"] or "{}").get("request")] = f
        pol = project["policy"]
        for r in reqs:
            meta = db.one("SELECT target_title, target_url FROM outbox WHERE id=?", (r["id"],)) or {}
            f = follow.get(r["id"])
            stage = ("close proposed" if f["status"] == "pending" else "close failed" if f["status"] == "failed" else "closed") if f and f["verdict"] == "needinfo_close" \
                else ("reminder queued" if f["status"] == "pending" else "reminder failed" if f["status"] == "failed" else "reminded") if f else "waiting"
            days = (now - datetime.fromisoformat(r["published_at"])).total_seconds() / 86400
            if who and who.lower() not in r["who"].lower():
                continue
            until = (json.loads(r["detail_json"] or "{}").get("snooze_until") or "")
            until = until if until > now.isoformat() else ""  # an elapsed snooze is no snooze
            items.append({"snoozed_until": until, "project_id": project["id"], "project": project["name"] or project["slug"], "ref": r["target_ref"], "title": meta.get("target_title", ""),
                          "url": meta.get("target_url", ""), "who": r["who"], "requested_at": r["published_at"], "days": int(days), "stage": stage,
                          "pending_followup_id": f["id"] if f and f["status"] == "pending" else None,
                          "failed_followup_id": f["id"] if f and f["status"] == "failed" else None,
                          "reminds_in": max(0, pol["needinfo_remind_days"] - int(days)) if stage == "waiting" and pol["needinfo_remind_days"] else None,
                          "auto": bool(pol["needinfo_remind_days"] or pol["needinfo_close_days"])})
    counts: dict[str, int] = {}
    for i in items:
        counts[i["stage"]] = counts.get(i["stage"], 0) + 1
    items = sorted((i for i in items if not state or i["stage"] == state), key=lambda i: -i["days"])
    return {"items": items[:limit], "total": len(items), "counts": counts}
