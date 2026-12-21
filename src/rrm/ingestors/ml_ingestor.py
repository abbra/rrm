"""Mailing list ingestors (mbox, Maildir, HyperKitty/Mailman JSON)."""

from __future__ import annotations

import email.header
import email.utils
import hashlib
import json
import mailbox
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
from typing import Any

from ..models import MailingListMessage
from ..storage.ml_store import MailingListStore
from ..topics import TopicClassifier


def _decode_header(value: str | None) -> str:
    if not value:
        return ""
    parts = email.header.decode_header(value)
    decoded: list[str] = []
    for chunk, charset in parts:
        if isinstance(chunk, bytes):
            decoded.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            decoded.append(chunk)
    return "".join(decoded).strip()


def _extract_body(msg: Message) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if ctype == "text/plain" and "attachment" not in disp.lower():
                payload = part.get_payload(decode=True)
                if payload is not None:
                    charset = part.get_content_charset() or "utf-8"
                    return payload.decode(charset, errors="replace").strip()
        return ""
    payload = msg.get_payload(decode=True)
    if payload is None:
        return str(msg.get_payload() or "").strip()
    charset = msg.get_content_charset() or "utf-8"
    return payload.decode(charset, errors="replace").strip()


def _parse_date(date_hdr: str | None) -> str:
    if not date_hdr:
        return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    try:
        dt = email.utils.parsedate_to_datetime(date_hdr)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    except (TypeError, ValueError):
        return date_hdr.strip()


def _email_to_record(
    msg: Message,
    list_name: str,
    classifier: TopicClassifier,
    origin_id: str,
) -> MailingListMessage:
    subject = _decode_header(msg.get("Subject")) or "(no subject)"
    sender_name, sender_email = email.utils.parseaddr(_decode_header(msg.get("From")))
    sent_at = _parse_date(msg.get("Date"))
    body = _extract_body(msg)
    msg_id = (msg.get("Message-ID") or "").strip()
    if not msg_id:
        digest = hashlib.sha256(f"{list_name}|{subject}|{sender_email}|{sent_at}|{body[:200]}".encode()).hexdigest()[:16]
        msg_id = f"<synthetic-{digest}@rrm.local>"
    in_reply_to = (msg.get("In-Reply-To") or "").strip()
    refs_raw = (msg.get("References") or "").strip()
    refs = [r.strip() for r in refs_raw.split() if r.strip()]
    thread_id = refs[0] if refs else (in_reply_to or msg_id)
    topics = classifier.classify(text=f"{subject}\n{body}")
    return MailingListMessage(
        message_id=msg_id,
        list_name=list_name,
        subject=subject,
        sender_name=sender_name or sender_email,
        sender_email=sender_email,
        sent_at=sent_at,
        body=body,
        in_reply_to=in_reply_to,
        thread_id=thread_id,
        references=refs,
        topics=topics,
        origin_id=origin_id,
    )


def ingest_mbox(
    mbox_path: str | Path,
    store: MailingListStore,
    classifier: TopicClassifier,
    *,
    list_name: str = "",
) -> int:
    path = Path(mbox_path)
    lname = list_name or path.stem
    box = mailbox.mbox(str(path))
    records: list[MailingListMessage] = []
    try:
        for msg in box:
            records.append(_email_to_record(msg, lname, classifier, store.origin_id))
    finally:
        box.close()
    return store.upsert_many(records)


def ingest_maildir(
    maildir_path: str | Path,
    store: MailingListStore,
    classifier: TopicClassifier,
    *,
    list_name: str = "",
) -> int:
    path = Path(maildir_path)
    lname = list_name or path.name
    box = mailbox.Maildir(str(path), create=False)
    records: list[MailingListMessage] = []
    try:
        for msg in box:
            records.append(_email_to_record(msg, lname, classifier, store.origin_id))
    finally:
        box.close()
    return store.upsert_many(records)


def ingest_hyperkitty_json(
    json_path: str | Path,
    store: MailingListStore,
    classifier: TopicClassifier,
    *,
    list_name: str = "",
) -> int:
    """Ingest a HyperKitty / Mailman JSON export (list of email dicts or {'results': [...]})."""
    path = Path(json_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        items: list[dict[str, Any]] = raw.get("results") or [raw]
    else:
        items = raw
    lname = list_name or path.stem
    records: list[MailingListMessage] = []
    for item in items:
        subject = str(item.get("subject", "(no subject)")).strip()
        body = str(item.get("content") or item.get("body") or "").strip()
        sender = item.get("sender") or {}
        if isinstance(sender, dict):
            sender_name = str(sender.get("name") or item.get("sender_name") or "")
            sender_email = str(sender.get("address") or item.get("sender_email") or "")
        else:
            sender_name, sender_email = email.utils.parseaddr(str(sender))
        sent_at = str(item.get("date") or item.get("sent_at") or "")
        msg_id = str(item.get("message_id") or item.get("message_id_hash") or "").strip()
        if not msg_id:
            digest = hashlib.sha256(f"{lname}|{subject}|{sent_at}".encode()).hexdigest()[:16]
            msg_id = f"<hk-{digest}@rrm.local>"
        in_reply_to = str(item.get("in_reply_to") or "").strip()
        thread_id = str(item.get("thread") or item.get("thread_id") or in_reply_to or msg_id)
        topics = classifier.classify(text=f"{subject}\n{body}")
        records.append(
            MailingListMessage(
                message_id=msg_id,
                list_name=str(item.get("mailinglist") or lname),
                subject=subject,
                sender_name=sender_name or sender_email,
                sender_email=sender_email,
                sent_at=sent_at,
                body=body,
                in_reply_to=in_reply_to,
                thread_id=thread_id,
                references=list(item.get("references") or []),
                topics=topics,
                origin_id=store.origin_id,
            )
        )
    return store.upsert_many(records)
