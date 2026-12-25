"""Webhook intake: authenticate, normalise, apply the project's policy, and enqueue jobs."""

from __future__ import annotations

import dataclasses
from typing import Any, Mapping

import hashlib

from . import jobs, mail, replies, trace
from .db import WebDB
from .webhooks import WebhookError, WebhookEvent, parse_event, verify_signature


def _skip_reason(project: dict[str, Any], ev: WebhookEvent) -> str:
    policy = project["policy"]
    if ev.author and (ev.author in policy["ignore_authors"] or ev.author == project["bot_login"].lower()):
        return f"author {ev.author} is ignored"
    hit = {l.lower() for l in ev.labels} & set(policy["ignore_labels"])
    if hit:
        return f"label {sorted(hit)[0]} is ignored"
    return ""


def _decide(project: dict[str, Any], ev: WebhookEvent) -> tuple[str, str, str]:
    """-> (status, reason, job_kind). job_kind '' means no job."""
    policy = project["policy"]
    repo = project["tracker"]["repo"] if ev.kind == "issue" and project.get("tracker") else project["repo"]
    if ev.repo and ev.repo.lower() != repo.lower():
        return "ignored", f"event is for another repository ({ev.repo})", ""
    if ev.kind == "ping":
        return "ignored", "ping", ""
    if ev.kind == "pull_request":
        if ev.action not in ("opened", "reopened", "updated"):
            return "ignored", f"pull request action {ev.action!r} does not trigger a review", ""
        if ev.action == "updated" and not policy["review_on_update"]:
            return "ignored", "review_on_update is off", ""
        if not policy["review_prs"]:
            return "ignored", "PR review is disabled", ""
        if ev.draft and policy["skip_draft_prs"]:
            return "ignored", "draft pull request", ""
        reason = _skip_reason(project, ev)
        return ("ignored", reason, "") if reason else ("queued", "", "review_pr")
    if ev.kind == "command":
        if not policy["review_commands"]:
            return "ignored", "/rrm commands are disabled", ""
        if not policy["review_prs"]:
            return "ignored", "PR review is disabled", ""
        reason = _skip_reason(project, ev)
        return ("ignored", reason, "") if reason else ("queued", "", "review_pr")
    if ev.kind == "reply":
        if not policy["track_replies"]:
            return "ignored", "track_replies is off", ""
        return ("queued", "", "comment_reply") if replies.classify(ev.extra["text"]) else ("ignored", "the comment says neither fixed nor won't fix", "")
    if ev.kind == "issue":
        if ev.action == "opened" and policy["triage_issues"] and not _skip_reason(project, ev):
            return "queued", "", "triage_issue"
        if ev.action in ("opened", "reopened", "edited", "closed"):
            return "queued", "memory update only", "ingest_issue"
        return "ignored", f"issue action {ev.action!r} is not handled", ""
    return "ignored", f"unsupported event {ev.raw_event or ev.kind!r}", ""


def _process(db: WebDB, project: dict[str, Any], ev: WebhookEvent) -> dict[str, Any]:
    with db.tx():  # an event without its job would be lost: the forge's next try is a duplicate
        return _record(db, project, ev)


def _record(db: WebDB, project: dict[str, Any], ev: WebhookEvent) -> dict[str, Any]:
    status, reason, job_kind = _decide(project, ev)
    if job_kind == "review_pr" and ev.kind == "command" and db.one(
            "SELECT 1 FROM jobs WHERE project_id=? AND kind='review_pr' AND ref=? AND status IN ('queued','running')",
            (project["id"], ev.ref)):
        status, reason, job_kind = "ignored", "a review of this PR is already queued", ""
    if not db.record_event(project["id"], ev.delivery_id, ev.kind, ev.action, ev.ref, status, reason):
        return {"status": "duplicate"}
    out: dict[str, Any] = {"status": status, "reason": reason}
    if job_kind:
        payload = {"issue": ev.issue} if ev.issue else {"full": True} if ev.kind == "command" else dict(ev.extra)
        if trace.current.get():
            payload["trace"] = trace.current.get()
        out["job_id"] = jobs.enqueue(db, project["id"], job_kind, ev.ref, payload)
        db.link_event_job(project["id"], ev.delivery_id, out["job_id"])
    return out


def handle_mail(db: WebDB, project: dict[str, Any], headers: Mapping[str, str], body: bytes) -> dict[str, Any]:
    """A patch mail (raw RFC 822 message, signed with X-RRM-Signature): queue a review when it carries a patch."""
    mail.verify(headers, body, project["webhook_secret"])
    if not project["enabled"]:
        return {"status": "ignored", "reason": "project disabled"}
    m = mail.parse_mail(body)
    ref = f"mail:{m['message_id'] or hashlib.sha256(body).hexdigest()[:24]}"
    ev = WebhookEvent("pull_request", "opened", ref, ref=ref, title=m["subject"], author=m["from"], raw_event="mail",
                      extra={"mail": m})
    if m["is_reply"] or not m["diff"]:
        db.record_event(project["id"], ref, "pull_request", "opened", ref, "ignored", "reply" if m["is_reply"] else "no patch in the message")
        return {"status": "ignored", "reason": "reply" if m["is_reply"] else "no patch in the message"}
    return _process(db, project, ev)


def _split(project: dict[str, Any], ev: WebhookEvent, from_tracker: bool) -> WebhookEvent | None:
    """In a split project each forge's deliveries carry only its own kind of event; the other kind is ignored."""
    if not project.get("tracker"):
        return ev
    return ev if (ev.kind == "issue") == from_tracker or ev.kind not in ("issue", "pull_request", "command") else None


def handle_webhook(db: WebDB, project: dict[str, Any], headers: Mapping[str, str], body: bytes, tracker: bool = False) -> dict[str, Any]:
    """Process one delivery (from the issue tracker's own forge when `tracker`). Raises WebhookError for unauthenticated or malformed requests."""
    forge = project["tracker"]["forge"] if tracker and project.get("tracker") else project["forge"]
    verify_signature(forge, headers, body, project["webhook_secret"])
    if not project["enabled"]:
        return {"status": "ignored", "reason": "project disabled"}
    ev = parse_event(forge, headers, body)
    if _split(project, ev, tracker) is None:
        reason = f"{ev.kind} events arrive from the {'PR' if tracker else 'issue'} forge in a split project"
        db.record_event(project["id"], ev.delivery_id, ev.kind, ev.action, ev.ref, "ignored", reason)
        return {"status": "ignored", "reason": reason}
    return _process(db, project, ev)


def replay_webhook(db: WebDB, project: dict[str, Any], headers: Mapping[str, str], body: bytes, replay_id: str) -> dict[str, Any]:
    """Re-run a stored, previously authenticated delivery through the *current* policy.

    No signature check (the admin triggered it) and a fresh delivery id, so it is not dropped as a duplicate."""
    forge = project["tracker"]["forge"] if headers.get("x-rrm-tracker") and project.get("tracker") else project["forge"]
    ev = dataclasses.replace(parse_event(forge, headers, body), delivery_id=replay_id)
    return _process(db, project, ev)


__all__ = ["WebhookError", "handle_mail", "handle_webhook", "replay_webhook"]
