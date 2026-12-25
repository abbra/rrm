"""Takes one approved outbox item to where it belongs: the forge, the issue tracker or the mail thread."""

from __future__ import annotations

import logging
from typing import Any, Callable

from ..forges import ForgeAdapter
from . import connect, mail, outbox
from .db import WebDB
from .notify import Notifier
from .typestate import NotFound, Row, WrongState

log = logging.getLogger("rrm.web.worker")


class _Steps:
    """Runs each step of an item once: a retry after a partial failure skips what is already out, so it never comments twice."""

    def __init__(self, result: Row | None) -> None:
        self.result: Row = {**(result or {}), "done": list((result or {}).get("done", []))}

    def once(self, name: str, act: Callable[[], Any], *, optional: bool = False) -> None:
        """An `optional` step may fail: the main step is out, and what the forge refuses here is not worth a retry loop."""
        if name in self.result["done"]:
            return
        try:
            self.result[name] = act()
        except Exception as exc:
            if not optional:
                raise
            self.result[f"{name}_error"] = f"{type(exc).__name__}: {exc}"
        self.result["done"].append(name)


def _mail(item: Row, policy: Row, steps: _Steps) -> None:
    m = item["detail"]["mail"]
    to = [m["from"], *policy["mail_reply_cc"]]
    subject = m["subject"] if m["subject"].lower().startswith("re:") else f"Re: {m['subject']}"

    def send() -> Row:
        mail.send(to, subject, item["body"], in_reply_to=m["message_id"])
        return {"to": to}

    steps.once("mail", send)


def _review(item: Row, policy: Row, steps: _Steps, adapter: ForgeAdapter) -> None:
    ref, detail = item["target_ref"], item["detail"]
    inline = [c for c in detail.get("inline", []) if c["finding_id"] not in detail.get("dismissed", [])]
    steps.once("review", lambda: adapter.post_review_inline(ref, item["body"], item["verdict"], inline) if inline
               else adapter.post_review_body(ref, item["body"], item["verdict"]))
    if item["labels"]:
        steps.once("labels", lambda: adapter.add_pr_labels(ref, item["labels"]), optional=True)
    who = [s["handle"] for s in detail.get("suggested_reviewers", [])]
    if policy["assign_reviewers"] and who:
        steps.once("reviewers", lambda: adapter.request_reviewers(ref, who), optional=True)


def _issue(item: Row, steps: _Steps, adapter: ForgeAdapter) -> None:
    ref, detail = item["target_ref"], item["detail"]
    if item["body"].strip():
        steps.once("comment", lambda: adapter.post_issue_comment(ref, item["body"]))
    if detail.get("needinfo"):
        steps.once("needinfo", lambda: adapter.request_info(ref, detail["needinfo"]), optional=True)
    if item["labels"]:
        steps.once("labels", lambda: adapter.add_issue_labels(ref, item["labels"]))
    if item["close"]:
        resolution = {"resolution": detail["resolution"]} if detail.get("resolution") else {}
        steps.once("close", lambda: adapter.close_issue(ref, duplicate_of=item["duplicate_of"], **resolution))


def publish(db: WebDB, notifier: Notifier, claimed: outbox.Publishing) -> None:
    item, steps = claimed.row, _Steps(claimed.row["result"])
    project = db.get_project(item["project_id"])
    try:
        if not project:
            raise RuntimeError("project deleted")
        if project["policy"]["dry_run"]:
            steps.result["dry_run"] = True
        elif item["kind"] != "pr_review":
            _issue(item, steps, connect.issue_adapter(project))
        elif item["detail"].get("mail"):
            _mail(item, project["policy"], steps)
        else:
            _review(item, project["policy"], steps, connect.project_adapter(project))
        claimed.published(steps.result)
        db.audit("worker", "publish", f"outbox {item['id']} -> {item['kind']} #{item['target_ref']}")
        notifier.emit("published", project, f"[{project['slug']}] published {item['kind'].replace('_', ' ')} #{item['target_ref']}",
                      item["target_url"], {"outbox_id": item["id"], "ref": item["target_ref"], "url": item["target_url"]})
    except Exception as exc:
        log.warning("publish of outbox %s failed: %s", item["id"], exc)
        try:
            claimed.failed(steps.result, f"{type(exc).__name__}: {exc}")
        except (NotFound, WrongState):
            return  # deleted with its project, or finished by another instance
        if project:
            notifier.emit("publish_failed", project, f"[{project['slug']}] publishing #{item['target_ref']} failed",
                          f"{type(exc).__name__}: {exc}", {"outbox_id": item["id"], "ref": item["target_ref"]})
