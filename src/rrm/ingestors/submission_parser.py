"""Parsers for change submissions: unified diff, git format-patch, git range, GitHub PR."""

from __future__ import annotations

import email
import email.utils
import hashlib
import json
import re
import subprocess
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from ..models import Submission
from ..topics import TopicClassifier

DIFF_FILE_RE = re.compile(r"^\+\+\+ b/(.+)$", re.MULTILINE)
DIFF_GIT_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$", re.MULTILINE)


def extract_diff_files(diff_text: str) -> list[str]:
    files: list[str] = []
    seen: set[str] = set()
    for m in DIFF_GIT_RE.finditer(diff_text):
        path = m.group(2).strip()
        if path not in seen and path != "/dev/null":
            seen.add(path)
            files.append(path)
    if not files:
        for m in DIFF_FILE_RE.finditer(diff_text):
            path = m.group(1).strip()
            if path not in seen and path != "/dev/null":
                seen.add(path)
                files.append(path)
    return files


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _make_submission_id(prefix: str, seed: str) -> str:
    h = hashlib.sha256(seed.encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"{prefix}-{h}"


def parse_diff_submission(
    diff_text: str,
    classifier: TopicClassifier,
    *,
    title: str = "",
    author_name: str = "unknown",
    author_email: str = "",
    description: str = "",
    submission_id: str = "",
    source_kind: str = "diff",
) -> Submission:
    files = extract_diff_files(diff_text)
    inferred_title = title or (f"Changes to {', '.join(files[:3])}" if files else "Untitled diff")
    topics = classifier.classify(paths=files, text=f"{inferred_title}\n{description}")
    sub_id = submission_id or _make_submission_id("diff", f"{inferred_title}|{author_email}|{diff_text[:4000]}")
    return Submission(
        submission_id=sub_id,
        source_kind=source_kind,
        title=inferred_title,
        author_name=author_name,
        author_email=author_email,
        created_at=_now_iso(),
        diff_text=diff_text,
        description=description,
        files_changed=files,
        topics=topics,
    )


def parse_format_patch(patch_path: str | Path, classifier: TopicClassifier) -> Submission:
    raw = Path(patch_path).read_text(encoding="utf-8", errors="replace")
    msg = email.message_from_string(raw)
    subject = str(msg.get("Subject") or Path(patch_path).stem).strip()
    author_name, author_email = email.utils.parseaddr(str(msg.get("From") or ""))
    date_hdr = msg.get("Date")
    if date_hdr:
        try:
            dt = email.utils.parsedate_to_datetime(date_hdr)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            created_at = dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()
        except (TypeError, ValueError):
            created_at = _now_iso()
    else:
        created_at = _now_iso()

    body = msg.get_payload(decode=False)
    if not isinstance(body, str):
        body = raw
    # Split commit message description from diff
    diff_idx = body.find("\ndiff --git ")
    if diff_idx != -1:
        description = body[:diff_idx].strip()
        diff_text = body[diff_idx + 1 :]
    else:
        sep_idx = body.find("\n---\n")
        description = body[:sep_idx].strip() if sep_idx != -1 else ""
        diff_text = body[sep_idx + 5 :] if sep_idx != -1 else body

    files = extract_diff_files(diff_text)
    topics = classifier.classify(paths=files, text=f"{subject}\n{description}")
    sub_id = _make_submission_id("patch", f"{subject}|{author_email}|{diff_text[:4000]}")
    return Submission(
        submission_id=sub_id,
        source_kind="format_patch",
        title=subject,
        author_name=author_name or author_email or "unknown",
        author_email=author_email,
        created_at=created_at,
        diff_text=diff_text,
        description=description,
        files_changed=files,
        topics=topics,
    )


def parse_git_range_submission(
    repo_path: str | Path,
    rev_range: str,
    classifier: TopicClassifier,
    *,
    title: str = "",
) -> Submission:
    repo = Path(repo_path).resolve()
    diff_proc = subprocess.run(
        ["git", "-C", str(repo), "diff", rev_range],
        capture_output=True,
        text=True,
        check=True,
    )
    log_proc = subprocess.run(
        ["git", "-C", str(repo), "log", rev_range, "--format=%an%x1f%ae%x1f%s%x1f%b%x1e"],
        capture_output=True,
        text=True,
        check=True,
    )
    author_name = "unknown"
    author_email = ""
    subjects: list[str] = []
    bodies: list[str] = []
    for entry in log_proc.stdout.split("\x1e"):
        entry = entry.strip()
        if not entry:
            continue
        parts = entry.split("\x1f")
        if len(parts) >= 3:
            if author_name == "unknown":
                author_name = parts[0].strip()
                author_email = parts[1].strip()
            subjects.append(parts[2].strip())
            if len(parts) >= 4 and parts[3].strip():
                bodies.append(parts[3].strip())

    sub_title = title or (subjects[0] if subjects else f"Git range {rev_range}")
    description = "\n\n".join(subjects + bodies)
    base_ref, _, head_ref = rev_range.partition("..")
    sub = parse_diff_submission(
        diff_proc.stdout,
        classifier,
        title=sub_title,
        author_name=author_name,
        author_email=author_email,
        description=description,
        source_kind="git_range",
    )
    sub.base_ref = base_ref
    sub.head_ref = head_ref
    return sub


def parse_github_pr(
    pr_json_or_url: str | Path,
    classifier: TopicClassifier,
    *,
    diff_text: str = "",
    token: str = "",
) -> Submission:
    s = str(pr_json_or_url)
    headers = {"User-Agent": "rrm/0.1", "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    if s.startswith("http://") or s.startswith("https://"):
        req = urllib.request.Request(s, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            pr = json.loads(resp.read().decode("utf-8"))
        if not diff_text:
            diff_headers = dict(headers)
            diff_headers["Accept"] = "application/vnd.github.v3.diff"
            dreq = urllib.request.Request(s, headers=diff_headers)
            with urllib.request.urlopen(dreq, timeout=30) as dresp:
                diff_text = dresp.read().decode("utf-8", errors="replace")
    else:
        pr = json.loads(Path(s).read_text(encoding="utf-8"))
        if not diff_text:
            diff_text = str(pr.get("diff") or "")

    user = pr.get("user") or {}
    author_name = str(user.get("login") or pr.get("author_name") or "unknown")
    author_email = str(pr.get("author_email") or user.get("email") or f"{author_name}@users.noreply.github.com")
    title = str(pr.get("title") or f"PR #{pr.get('number', '')}")
    description = str(pr.get("body") or "")
    files = extract_diff_files(diff_text) or [
        str(f.get("filename")) for f in (pr.get("files") or []) if isinstance(f, dict) and f.get("filename")
    ]
    labels = [
        (lbl["name"] if isinstance(lbl, dict) else str(lbl))
        for lbl in (pr.get("labels") or [])
    ]
    topics = classifier.classify(paths=files, text=f"{title}\n{description}", labels=labels)
    number = pr.get("number") or pr.get("id") or "pr"
    sub_id = f"github-pr-{number}"
    return Submission(
        submission_id=sub_id,
        source_kind="github_pr",
        title=title,
        author_name=author_name,
        author_email=author_email,
        created_at=str(pr.get("created_at") or _now_iso()),
        diff_text=diff_text,
        description=description,
        files_changed=files,
        topics=topics,
        url=str(pr.get("html_url") or pr.get("url") or ""),
        base_ref=str((pr.get("base") or {}).get("ref") or ""),
        head_ref=str((pr.get("head") or {}).get("ref") or ""),
        metadata={"labels": labels, "number": number},
    )
