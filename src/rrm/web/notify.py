"""Notification channels: tell people (Slack, email) when something needs their attention."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import queue
import smtplib
import threading
import time
import urllib.error
import urllib.request
import uuid
from email.message import EmailMessage
from typing import Any

log = logging.getLogger("rrm.web.notify")

EVENTS = ("outbox_pending", "published", "publish_failed", "job_failed")
KINDS = ("slack", "email", "webhook")
TIMEOUT = 10
RETRY_DELAYS = (5.0, 30.0, 300.0)


def validate_target(kind: str, target: str) -> str:
    target = target.strip()
    if kind in ("slack", "webhook") and not target.startswith(("https://", "http://")):
        raise ValueError("a Slack channel needs an incoming-webhook URL (https://...)" if kind == "slack" else "a webhook channel needs a URL (https://...)")
    if kind == "email" and not all("@" in a and " " not in a for a in target.split(",")):
        raise ValueError("an email channel needs one or more comma-separated addresses")
    return target


def _post(url: str, body: bytes, headers: dict[str, str]) -> None:
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", **headers}, method="POST")
    with urllib.request.urlopen(req, timeout=TIMEOUT):  # noqa: S310 (admin-configured URL)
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
    req = urllib.request.Request(url, data=json.dumps({"text": f"*{subject}*\n{text}"}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=TIMEOUT):  # noqa: S310 (admin-configured URL)
        pass


def _send_email(ch: dict[str, Any], subject: str, text: str, data: dict[str, Any]) -> None:
    host = os.environ.get("RRM_SMTP_HOST", "")
    if not host:
        raise RuntimeError("RRM_SMTP_HOST is not set")
    sender = os.environ.get("RRM_SMTP_FROM", "rrm@localhost")
    security = os.environ.get("RRM_SMTP_SECURITY", "starttls")  # starttls | ssl | none
    port = int(os.environ.get("RRM_SMTP_PORT", "465" if security == "ssl" else "587"))
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, ch["target"], subject
    msg.set_content(text)
    cls = smtplib.SMTP_SSL if security == "ssl" else smtplib.SMTP
    with cls(host, port, timeout=TIMEOUT) as smtp:
        if security == "starttls":
            smtp.starttls()
        if os.environ.get("RRM_SMTP_USER"):
            smtp.login(os.environ["RRM_SMTP_USER"], os.environ.get("RRM_SMTP_PASSWORD", ""))
        smtp.send_message(msg)


SENDERS = {"slack": _send_slack, "email": _send_email, "webhook": _send_webhook}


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
