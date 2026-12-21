"""Notification channels: tell people (Slack, email) when something needs their attention."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

from .. import urlguard
from . import mail

log = logging.getLogger("rrm.web.notify")

EVENTS = ("outbox_pending", "published", "publish_failed", "job_failed", "sla_breach", "escalated", "digest")
KINDS = ("slack", "email", "webhook", "jira", "linear")
TIMEOUT = 10
RETRY_DELAYS = (5.0, 30.0, 300.0)


def validate_target(kind: str, target: str) -> str:
    target = target.strip()
    if kind in ("slack", "webhook"):
        try:
            urlguard.check(target, resolve=False)
        except ValueError as exc:
            raise ValueError(f"a {'Slack channel needs an incoming-webhook URL' if kind == 'slack' else 'webhook channel needs a URL'} (https://...): {exc}") from None
    if kind == "jira":  # https://example.atlassian.net/PROJECTKEY
        m = re.fullmatch(r"(https://[^/\s]+)/([A-Za-z][A-Za-z0-9_]{1,19})", target)
        if not m:
            raise ValueError("a Jira channel target looks like https://example.atlassian.net/PROJECTKEY")
        urlguard.check(m.group(1), resolve=False)
    if kind == "linear" and not re.fullmatch(r"[\w-]{8,64}", target):
        raise ValueError("a Linear channel target is the team id")
    if kind == "email" and not all("@" in a and " " not in a for a in target.split(",")):
        raise ValueError("an email channel needs one or more comma-separated addresses")
    return target


def _post(url: str, body: bytes, headers: dict[str, str]) -> None:
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", **headers}, method="POST")
    with urlguard.urlopen(req, timeout=TIMEOUT):
        pass


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _send_webhook(ch: dict[str, Any], subject: str, text: str, data: dict[str, Any]) -> None:
    """Generic outbound webhook: JSON body signed like GitHub's (`X-RRM-Signature: sha256=<hmac>`)."""
    body = json.dumps({**data, "subject": subject, "text": text, "sent_at": int(time.time())}).encode()
    _post(ch["target"], body, {"X-RRM-Event": str(data.get("event", "")), "X-RRM-Delivery": uuid.uuid4().hex,
                               "X-RRM-Signature": sign(ch["secret"], body)})


def _send_slack(ch: dict[str, Any], subject: str, text: str, data: dict[str, Any]) -> None:
    url = ch["target"]
    body: dict[str, Any] = {"text": f"*{subject}*\n{text}"}
    if data.get("outbox_id") and os.environ.get("RRM_SLACK_SIGNING_SECRET"):  # buttons only work when we can verify the callback
        oid = str(data["outbox_id"])
        body["blocks"] = [
            {"type": "section", "text": {"type": "mrkdwn", "text": body["text"]}},
            {"type": "actions", "elements": [
                {"type": "button", "text": {"type": "plain_text", "text": "Approve"}, "style": "primary", "action_id": "approve", "value": oid},
                {"type": "button", "text": {"type": "plain_text", "text": "Drop"}, "style": "danger", "action_id": "drop", "value": oid}]}]
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urlguard.urlopen(req, timeout=TIMEOUT):
        pass


def _send_jira(ch: dict[str, Any], subject: str, text: str, data: dict[str, Any]) -> None:
    """Creates a Task. target `https://site/KEY`, secret `email:api-token` (Jira Cloud basic auth)."""
    base, key = ch["target"].rsplit("/", 1)
    fields = {"project": {"key": key}, "summary": subject[:250], "description": text[:30000], "issuetype": {"name": "Task"}}
    auth = base64.b64encode(ch["secret"].encode()).decode()
    _post(f"{base}/rest/api/2/issue", json.dumps({"fields": fields}).encode(), {"Authorization": f"Basic {auth}"})


def _send_linear(ch: dict[str, Any], subject: str, text: str, data: dict[str, Any]) -> None:
    """Creates an issue in the team (target = team id, secret = personal API key)."""
    q = "mutation($t: String!, $d: String!, $i: String!) { issueCreate(input: {teamId: $t, title: $i, description: $d}) { success } }"
    _post("https://api.linear.app/graphql", json.dumps({"query": q, "variables": {"t": ch["target"], "i": subject[:250], "d": text[:30000]}}).encode(),
          {"Authorization": ch["secret"]})


def _send_email(ch: dict[str, Any], subject: str, text: str, data: dict[str, Any]) -> None:
    mail.send([ch["target"]], subject, text)


SENDERS = {"slack": _send_slack, "email": _send_email, "webhook": _send_webhook, "jira": _send_jira, "linear": _send_linear}


class Notifier:
    """Delivers events to matching channels on a background thread so a slow endpoint never stalls the worker."""

    def __init__(self, db: Any) -> None:
        self.db = db
        self._q: queue.Queue[tuple[dict[str, Any], str, str, str, dict[str, Any], int]] = queue.Queue(maxsize=1000)
        self.delays = RETRY_DELAYS  # seconds before each retry; a failure after the last one is final
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def emit(self, event: str, project: dict[str, Any], subject: str, text: str, data: dict[str, Any] | None = None) -> None:
        payload = {"event": event, "project": project["slug"], **(data or {})}
        for ch in self.db.channels_for(event, project["id"]):
            try:
                self._q.put_nowait((ch, event, subject, text, payload, 0))
            except queue.Full:
                log.warning("notification queue full; dropping %s for channel %s", event, ch["name"])
        self._ensure_thread()

    def deliver(self, ch: dict[str, Any], event: str, subject: str, text: str, payload: dict[str, Any]) -> str:
        """Send once, now; returns "" on success or the error text (also stored on the channel)."""
        exc = self._attempt(ch, subject, text, payload)
        error = f"{type(exc).__name__}: {exc}"[:300] if exc else ""
        self.db.record_channel_result(ch["id"], error)
        return error

    @staticmethod
    def _attempt(ch: dict[str, Any], subject: str, text: str, payload: dict[str, Any]) -> Exception | None:
        try:
            SENDERS[ch["kind"]](ch, subject, text, payload)
        except Exception as exc:  # any failure is reported on the channel, never raised into the worker
            log.warning("notification to %s failed: %s", ch["name"], exc)
            return exc
        return None

    @staticmethod
    def _permanent(exc: Exception) -> bool:
        """A 4xx (other than 429/408) means the endpoint rejected us; retrying the same request will not help."""
        return isinstance(exc, urllib.error.HTTPError) and 400 <= exc.code < 500 and exc.code not in (408, 429)

    def _run_item(self, item: tuple[dict[str, Any], str, str, str, dict[str, Any]], attempt: int) -> None:
        exc = self._attempt(item[0], item[2], item[3], item[4])
        if exc and not self._permanent(exc) and attempt < len(self.delays):
            # re-queue later instead of sleeping, so one dead endpoint cannot stall the other channels
            timer = threading.Timer(self.delays[attempt], self._q.put, [(*item, attempt + 1)])
            timer.daemon = True
            timer.start()
            return
        self.db.record_channel_result(item[0]["id"], f"{type(exc).__name__}: {exc}"[:300] if exc else "")

    def flush(self) -> None:
        self._q.join()

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="rrm-notifier", daemon=True)
                self._thread.start()

    def _run(self) -> None:
        while True:
            *item, attempt = self._q.get()
            try:
                self._run_item(tuple(item), attempt)  # type: ignore[arg-type]
            finally:
                self._q.task_done()
