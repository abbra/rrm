"""Webhook authentication and normalisation for GitHub, GitLab and Forgejo/Gitea deliveries."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import hmac
import json
from dataclasses import dataclass, field
from typing import Any, Mapping


class WebhookError(Exception):
    """Delivery rejected (bad signature, malformed body)."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class WebhookEvent:
    kind: str  # pull_request | issue | command | ping | other
    action: str  # opened | updated | reopened | closed | edited | other
    delivery_id: str
    ref: str = ""
    title: str = ""
    author: str = ""
    labels: list[str] = field(default_factory=list)
    draft: bool = False
    issue: dict[str, Any] = field(default_factory=dict)  # normalised issue fields, kind == issue
    raw_event: str = ""
    repo: str = ""  # repository the event is about, when the forge delivers events for several
    extra: dict[str, Any] = field(default_factory=dict)  # copied into the job payload


def _hmac_hex(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify_signature(forge: str, headers: Mapping[str, str], body: bytes, secret: str) -> None:
    """Raise WebhookError(401) unless the delivery is authentic for `secret`."""
    h = {k.lower(): v for k, v in headers.items()}
    if forge in ("gitlab", "gerrit", "azure", "bugzilla"):
        supplied = h.get("x-gitlab-token") or h.get("x-webhook-token") or ""
        if not supplied and h.get("authorization", "").lower().startswith("basic "):  # Azure service hooks: any user name, secret as password
            try:
                supplied = base64.b64decode(h["authorization"][6:]).decode().partition(":")[2]
            except ValueError:
                supplied = ""
        ok = hmac.compare_digest(supplied.encode(), secret.encode())
    else:
        # GitHub sends "sha256=<hex>"; Forgejo/Gitea send bare hex (and also the GitHub-style header).
        supplied = (h.get("x-hub-signature-256") or h.get("x-hub-signature") or h.get("x-forgejo-signature") or h.get("x-gitea-signature") or "")
        supplied = supplied.removeprefix("sha256=")
        ok = hmac.compare_digest(supplied.encode(), _hmac_hex(secret, body).encode())
    if not ok:
        raise WebhookError("invalid webhook signature", 401)


def _labels(objs: Any, key: str) -> list[str]:
    return [str(o[key]) for o in (objs or []) if isinstance(o, dict) and o.get(key)]


_PR_ACTIONS = {"opened": "opened", "reopened": "reopened", "synchronize": "updated", "synchronized": "updated",
               "ready_for_review": "updated", "closed": "closed", "edited": "edited"}
_ISSUE_ACTIONS = {"opened": "opened", "reopened": "reopened", "edited": "edited", "closed": "closed"}


def delivery_meta(headers: Mapping[str, str]) -> tuple[str, str]:
    """(event name, delivery id) from forge headers, best effort; used to log deliveries that fail verification."""
    h = {k.lower(): v for k, v in headers.items()}
    event = (h.get("x-github-event") or h.get("x-forgejo-event") or h.get("x-gitea-event") or h.get("x-gitlab-event")
             or h.get("x-event-key") or "")
    delivery = (h.get("x-github-delivery") or h.get("x-forgejo-delivery") or h.get("x-gitea-delivery")
                or h.get("x-gitlab-event-uuid") or h.get("x-request-uuid") or "")
    return event, delivery


_FORGE_HEADER_PREFIXES = ("x-github-", "x-forgejo-", "x-gitea-", "x-gitlab-", "x-event-key", "x-request-uuid")
_AUTH_HEADERS = ("x-hub-signature", "x-hub-signature-256", "x-gitea-signature", "x-forgejo-signature", "x-gitlab-token")


def replay_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """The forge event headers needed to re-parse a stored body; credentials and signatures are dropped."""
    return {k.lower(): v for k, v in headers.items()
            if k.lower().startswith(_FORGE_HEADER_PREFIXES) and k.lower() not in _AUTH_HEADERS}


def parse_event(forge: str, headers: Mapping[str, str], body: bytes) -> WebhookEvent:
    """Normalise a verified delivery. Unsupported event types become kind='other' (ignored upstream)."""
    h = {k.lower(): v for k, v in headers.items()}
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise WebhookError("body is not valid JSON") from None
    if not isinstance(data, dict):
        raise WebhookError("body must be a JSON object")
    if forge == "gitlab":
        return _parse_gitlab(h, data, body)
    if forge == "bitbucket":
        return _parse_bitbucket(h, data, body)
    if forge == "bugzilla":
        return _parse_bugzilla(data, body)
    if forge == "gerrit":
        return _parse_gerrit(data, body)
    if forge == "azure":
        return _parse_azure(data, body)
    return _parse_github_like(forge, h, data, body)


def _parse_github_like(forge: str, h: dict[str, str], data: dict[str, Any], body: bytes) -> WebhookEvent:
    event = h.get("x-github-event") or h.get("x-forgejo-event") or h.get("x-gitea-event") or ""
    delivery = (h.get("x-github-delivery") or h.get("x-forgejo-delivery") or h.get("x-gitea-delivery")
                or hashlib.sha256(body).hexdigest())
    if event == "ping":
        return WebhookEvent("ping", "other", delivery, raw_event=event)
    action = str(data.get("action", ""))
    if event == "pull_request":
        pr = data.get("pull_request") or {}
        return WebhookEvent(
            "pull_request", _PR_ACTIONS.get(action, "other"), delivery, ref=str(data.get("number") or pr.get("number") or ""),
            title=str(pr.get("title") or ""), author=str((pr.get("user") or {}).get("login") or "").lower(),
            labels=_labels(pr.get("labels"), "name"), draft=bool(pr.get("draft")), raw_event=event,
        )
    if event == "issues":
        it = data.get("issue") or {}
        if it.get("pull_request"):
            return WebhookEvent("other", "other", delivery, raw_event=event)
        return WebhookEvent(
            "issue", _ISSUE_ACTIONS.get(action, "other"), delivery, ref=str(it.get("number") or ""),
            title=str(it.get("title") or ""), author=str((it.get("user") or {}).get("login") or "").lower(),
            labels=_labels(it.get("labels"), "name"), raw_event=event,
            issue={
                "external_id": str(it.get("number") or ""), "title": str(it.get("title") or ""),
                "author": str((it.get("user") or {}).get("login") or ""), "status": str(it.get("state") or "open").lower(),
                "created_at": str(it.get("created_at") or ""), "updated_at": str(it.get("updated_at") or ""),
                "url": str(it.get("html_url") or ""), "body": str(it.get("body") or ""),
                "labels": _labels(it.get("labels"), "name"),
            },
        )
    if event == "issue_comment" and action == "created" and (data.get("issue") or {}).get("pull_request"):
        c = data.get("comment") or {}
        ref, who = str((data.get("issue") or {}).get("number") or ""), str((c.get("user") or {}).get("login") or "")
        if forge in ("github", "forgejo") and who and who == str((data.get("issue") or {}).get("user", {}).get("login") or "") \
                and not str(c.get("body") or "").lstrip().startswith(COMMAND):
            return WebhookEvent("reply", "created", delivery, ref=ref, author=who.lower(), raw_event=event,
                                extra={"text": str(c.get("body") or "")[:2000]})  # the PR's own author needs no association check
        # GitHub tells us whether the commenter belongs to the repo; Forgejo does not, so it is trusted as signed
        if forge == "github" and c.get("author_association") not in ("OWNER", "MEMBER", "COLLABORATOR"):
            return WebhookEvent("other", "other", delivery, raw_event=event)
        return _command(delivery, ref, c.get("body"), who, event)
    return WebhookEvent("other", "other", delivery, raw_event=event)


COMMAND = "/rrm"


def _command(delivery: str, ref: str, text: Any, author: str, raw_event: str) -> WebhookEvent:
    """A comment whose first line is `/rrm review` asks for a fresh review of the PR."""
    first = str(text or "").strip().splitlines()[:1]
    if ref and first and first[0].split()[:2] == [COMMAND, "review"]:
        return WebhookEvent("command", "review", delivery, ref=ref, author=author.lower(), raw_event=raw_event)
    return WebhookEvent("other", "other", delivery, raw_event=raw_event)


def _parse_gerrit(data: dict[str, Any], body: bytes) -> WebhookEvent:
    """Gerrit stream events as sent by the webhooks plugin."""
    delivery = hashlib.sha256(body).hexdigest()
    kind, ch = str(data.get("type", "")), data.get("change") or {}
    ref, repo = str(ch.get("number") or ""), str(ch.get("project") or "")
    author = str((data.get("uploader") or data.get("author") or ch.get("owner") or {}).get("username") or "").lower()
    common = dict(ref=ref, title=str(ch.get("subject") or ""), author=author, raw_event=kind, repo=repo)
    if kind == "patchset-created":
        first = int((data.get("patchSet") or {}).get("number") or 1) == 1
        return WebhookEvent("pull_request", "opened" if first else "updated", delivery, draft=bool(ch.get("wip")), **common)
    if kind in ("change-merged", "change-abandoned"):
        return WebhookEvent("pull_request", "closed", delivery, **common)
    if kind == "comment-added":
        ev = _command(delivery, ref, data.get("comment"), author, kind)
        return dataclasses.replace(ev, repo=repo) if ev.kind == "command" else ev
    return WebhookEvent("other", "other", delivery, raw_event=kind)


def _parse_bugzilla(data: dict[str, Any], body: bytes) -> WebhookEvent:
    """Bugzilla webhook payloads: `{"event": {"action": create|modify|comment, ...}, "bug": {...}}`. The body is fetched over REST."""
    def name(v: Any) -> str:
        return str(v.get("name") or v.get("login") or "") if isinstance(v, dict) else str(v or "")

    delivery = hashlib.sha256(body).hexdigest()
    action, bug = str((data.get("event") or {}).get("action") or ""), data.get("bug") or {}
    if action not in ("create", "modify", "comment") or not bug.get("id"):  # a comment is a modification for our purposes
        return WebhookEvent("other", "other", delivery, raw_event=action)
    closed = bool(name(bug.get("resolution"))) or name(bug.get("status")).upper() in ("RESOLVED", "VERIFIED", "CLOSED")
    return WebhookEvent("issue", "closed" if closed else "opened" if action == "create" else "edited", delivery, ref=str(bug["id"]),
                        title=str(bug.get("summary") or ""), author=name(bug.get("creator")).lower(), raw_event=f"bug.{action}",
                        repo=name(bug.get("product")))


def _parse_azure(data: dict[str, Any], body: bytes) -> WebhookEvent:
    """Azure DevOps service hook (Web Hooks) payloads."""
    delivery = str(data.get("id") or hashlib.sha256(body).hexdigest())
    kind, res = str(data.get("eventType", "")), data.get("resource") or {}
    pr = res.get("pullRequest") or res
    repo = ((pr.get("repository") or {}).get("project") or {}).get("name", "") + "/" + str((pr.get("repository") or {}).get("name") or "")
    author = str((pr.get("createdBy") or {}).get("uniqueName") or "").lower()
    common = dict(ref=str(pr.get("pullRequestId") or ""), title=str(pr.get("title") or ""), author=author, raw_event=kind,
                  draft=bool(pr.get("isDraft")), repo=repo)
    if kind == "git.pullrequest.created":
        return WebhookEvent("pull_request", "opened", delivery, **common)
    if kind == "git.pullrequest.updated":
        done = str(pr.get("status") or "") in ("completed", "abandoned")
        return WebhookEvent("pull_request", "closed" if done else "updated", delivery, **common)
    if kind == "ms.vss-code.git-pullrequest-comment-event":
        c = res.get("comment") or {}
        ev = _command(delivery, common["ref"], c.get("content"), str((c.get("author") or {}).get("uniqueName") or ""), kind)
        return dataclasses.replace(ev, repo=repo) if ev.kind == "command" else ev
    return WebhookEvent("other", "other", delivery, raw_event=kind)


def _parse_gitlab(h: dict[str, str], data: dict[str, Any], body: bytes) -> WebhookEvent:
    delivery = h.get("x-gitlab-event-uuid") or hashlib.sha256(body).hexdigest()
    kind = data.get("object_kind", "")
    attrs = data.get("object_attributes") or {}
    action = str(attrs.get("action", ""))
    labels = _labels(data.get("labels") or attrs.get("labels"), "title")
    author = str((data.get("user") or {}).get("username") or "").lower()
    if kind == "merge_request":
        if action == "update":  # GitLab fires `update` for any edit; only a new head commit is a new revision
            action = "updated" if attrs.get("oldrev") else "edited"
        mapped = {"open": "opened", "reopen": "reopened", "close": "closed", "merge": "closed"}.get(action, action)
        return WebhookEvent(
            "pull_request", mapped if mapped in ("opened", "reopened", "updated", "closed", "edited") else "other", delivery,
            ref=str(attrs.get("iid") or ""), title=str(attrs.get("title") or ""), author=author, labels=labels,
            draft=bool(attrs.get("draft") or attrs.get("work_in_progress")), raw_event="Merge Request Hook",
        )
    if kind == "issue":
        mapped = {"open": "opened", "reopen": "reopened", "close": "closed", "update": "edited"}.get(action, "other")
        return WebhookEvent(
            "issue", mapped, delivery, ref=str(attrs.get("iid") or ""), title=str(attrs.get("title") or ""),
            author=author, labels=labels, raw_event="Issue Hook",
            issue={
                "external_id": str(attrs.get("iid") or ""), "title": str(attrs.get("title") or ""), "author": author,
                "status": "closed" if attrs.get("state") == "closed" else "open",
                "created_at": str(attrs.get("created_at") or ""), "updated_at": str(attrs.get("updated_at") or ""),
                "url": str(attrs.get("url") or ""), "body": str(attrs.get("description") or ""), "labels": labels,
            },
        )
    if kind == "note" and attrs.get("noteable_type") == "MergeRequest" and attrs.get("action", "create") == "create":
        return _command(delivery, str((data.get("merge_request") or {}).get("iid") or ""), attrs.get("note"), author, "Note Hook")
    return WebhookEvent("other", "other", delivery, raw_event=str(kind))


_BB_PR = {"pullrequest:created": "opened", "pullrequest:updated": "updated", "pullrequest:fulfilled": "closed",
          "pullrequest:rejected": "closed"}
_BB_ISSUE = {"issue:created": "opened", "issue:updated": "edited"}


def _parse_bitbucket(h: dict[str, str], data: dict[str, Any], body: bytes) -> WebhookEvent:
    event = h.get("x-event-key", "")
    delivery = h.get("x-request-uuid") or hashlib.sha256(body).hexdigest()
    pr, it = data.get("pullrequest") or {}, data.get("issue") or {}
    if event in _BB_PR:
        return WebhookEvent(
            "pull_request", _BB_PR[event], delivery, ref=str(pr.get("id") or ""), title=str(pr.get("title") or ""),
            author=str((pr.get("author") or {}).get("nickname") or "").lower(), draft=bool(pr.get("draft")), raw_event=event,
        )
    if event in _BB_ISSUE:
        author = str((it.get("reporter") or {}).get("nickname") or "")
        closed = it.get("state") in ("resolved", "closed", "invalid", "duplicate", "wontfix")
        return WebhookEvent(
            "issue", "closed" if closed else _BB_ISSUE[event], delivery, ref=str(it.get("id") or ""),
            title=str(it.get("title") or ""), author=author.lower(), raw_event=event,
            issue={
                "external_id": str(it.get("id") or ""), "title": str(it.get("title") or ""), "author": author,
                "status": "closed" if closed else "open", "created_at": str(it.get("created_on") or ""),
                "updated_at": str(it.get("updated_on") or ""),
                "url": str(((it.get("links") or {}).get("html") or {}).get("href") or ""),
                "body": str((it.get("content") or {}).get("raw") or ""), "labels": [],
            },
        )
    if event == "pullrequest:comment_created":
        c = data.get("comment") or {}
        return _command(delivery, str(pr.get("id") or ""), (c.get("content") or {}).get("raw"),
                        str((c.get("user") or {}).get("nickname") or ""), event)
    return WebhookEvent("other", "other", delivery, raw_event=event)
