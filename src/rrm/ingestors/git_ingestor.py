"""Git repository history ingestor."""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path

from ..models import CommitRecord
from ..storage.git_store import GitStore
from ..topics import TopicClassifier

RECORD_SEP = "\x1e"
FIELD_SEP = "\x1f"


def _normalize_iso(date_str: str) -> str:
    try:
        dt = datetime.fromisoformat(date_str.strip())
        return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    except ValueError:
        return date_str.strip()


def ingest_git_repo(
    repo_path: str | Path,
    store: GitStore,
    classifier: TopicClassifier,
    *,
    rev_range: str = "HEAD",
    since: str = "",
    max_count: int = 500,
    branch: str = "",
) -> int:
    """Ingest commits from a local Git repository into GitStore."""
    repo = Path(repo_path).resolve()
    fmt = f"{RECORD_SEP}%H{FIELD_SEP}%an{FIELD_SEP}%ae{FIELD_SEP}%aI{FIELD_SEP}%s{FIELD_SEP}%b{FIELD_SEP}"
    cmd = ["git", "-C", str(repo), "log", rev_range, f"--format={fmt}", "--numstat"]
    if since:
        cmd.append(f"--since={since}")
    if max_count > 0:
        cmd.append(f"--max-count={max_count}")

    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    raw = proc.stdout
    commits: list[CommitRecord] = []

    for chunk in raw.split(RECORD_SEP):
        chunk = chunk.strip("\n")
        if not chunk:
            continue
        parts = chunk.split(FIELD_SEP)
        if len(parts) < 7:
            continue
        sha, author_name, author_email, authored_at, subject, body, numstat_block = (
            parts[0].strip(),
            parts[1].strip(),
            parts[2].strip(),
            _normalize_iso(parts[3]),
            parts[4].strip(),
            parts[5].strip(),
            parts[6],
        )
        files: list[str] = []
        insertions = 0
        deletions = 0
        for line in numstat_block.splitlines():
            line = line.strip()
            if not line or "\t" not in line:
                continue
            cols = line.split("\t")
            if len(cols) >= 3:
                ins_s, del_s, fpath = cols[0], cols[1], cols[-1]
                if ins_s.isdigit():
                    insertions += int(ins_s)
                if del_s.isdigit():
                    deletions += int(del_s)
                files.append(fpath)

        topics = classifier.classify(paths=files, text=f"{subject}\n{body}")
        commits.append(
            CommitRecord(
                sha=sha,
                author_name=author_name,
                author_email=author_email,
                authored_at=authored_at,
                subject=subject,
                body=body,
                files=files,
                insertions=insertions,
                deletions=deletions,
                topics=topics,
                branch=branch or rev_range,
                origin_id=store.origin_id,
            )
        )

    return store.upsert_many(commits)
