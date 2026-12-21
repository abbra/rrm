"""Patches sent by e-mail: a mail pipe posts each message to /hooks/<slug>/mail and the review is mailed back.

# shortcut: one review per message (a patch series is reviewed patch by patch) and plain-text patches only."""
from __future__ import annotations

import email
import hashlib
import hmac
import os
import re
import smtplib
from email import policy as email_policy
from email.message import EmailMessage
from email.utils import parseaddr
from typing import Any, Mapping

from .webhooks import WebhookError

TIMEOUT = 20
_DIFF = re.compile(r"^(diff --git |--- \S+\n\+\+\+ )", re.MULTILINE)


def verify(headers: Mapping[str, str], body: bytes, secret: str) -> None:
    supplied = {k.lower(): v for k, v in headers.items()}.get("x-rrm-signature", "")
    want = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(supplied.encode(), want.encode()):
        raise WebhookError("bad or missing X-RRM-Signature", 401)


def parse_mail(raw: bytes) -> dict[str, Any]:
    """Subject, sender, Message-ID, the text before the patch and the patch itself ('' when there is none)."""
    msg = email.message_from_bytes(raw, policy=email_policy.default)
    part = msg.get_body(preferencelist=("plain",))
    text = part.get_content() if part else ""
    m = _DIFF.search(text)
    name, addr = parseaddr(str(msg.get("From", "")))
    return {"subject": " ".join(str(msg.get("Subject", "")).split()), "from": addr.lower(), "name": name or addr,
            "message_id": str(msg.get("Message-ID", "")).strip().strip("<>"), "is_reply": bool(msg.get("In-Reply-To")),
            "description": (text[:m.start()] if m else text).strip(), "diff": text[m.start():] if m else ""}


def send(to: list[str], subject: str, text: str, *, in_reply_to: str = "") -> None:
    host = os.environ.get("RRM_SMTP_HOST", "")
    if not host:
        raise RuntimeError("RRM_SMTP_HOST is not set")
    security = os.environ.get("RRM_SMTP_SECURITY", "starttls")  # starttls | ssl | none
    port = int(os.environ.get("RRM_SMTP_PORT", "465" if security == "ssl" else "587"))
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = os.environ.get("RRM_SMTP_FROM", "rrm@localhost"), ", ".join(to), subject
    if in_reply_to:
        msg["In-Reply-To"] = msg["References"] = f"<{in_reply_to}>"
    msg.set_content(text)
    cls = smtplib.SMTP_SSL if security == "ssl" else smtplib.SMTP
    with cls(host, port, timeout=TIMEOUT) as smtp:
        if security == "starttls":
            smtp.starttls()
        if os.environ.get("RRM_SMTP_USER"):
            smtp.login(os.environ["RRM_SMTP_USER"], os.environ.get("RRM_SMTP_PASSWORD", ""))
        smtp.send_message(msg)
