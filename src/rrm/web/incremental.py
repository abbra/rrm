"""Incremental re-review: after a push only the files whose diff changed are reviewed again.

# shortcut: "changed" means the file's diff text differs from the last review's. A push that rebases onto a moved base
# changes the diff of untouched files too and so reviews them again, which is safe, only more work."""
from __future__ import annotations

import hashlib
import re
from typing import Any


def file_diffs(diff: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in re.split(r"(?=^diff --git )", diff, flags=re.MULTILINE):
        m = re.match(r"diff --git a/(.+?) b/(.+)", part)
        if m:
            out[m.group(2).strip()] = part
    return out


def file_hashes(diff: str) -> dict[str, str]:
    return {p: hashlib.sha256(t.encode()).hexdigest()[:16] for p, t in file_diffs(diff).items()}


def plan(previous: dict[str, Any] | None, diff: str) -> tuple[list[str], list[dict[str, Any]]] | None:
    """-> (changed paths, findings carried over from unchanged files), or None when a full review is needed
    (no previous review that recorded its file hashes, or the diff is not split per file)."""
    old = (previous or {}).get("file_hashes")
    new = file_hashes(diff)
    if not old or not new:
        return None
    changed = [p for p, h in new.items() if old.get(p) != h]
    carried = [f for f in previous["findings"] if f.get("file_path") in new and f["file_path"] not in changed]  # type: ignore[index]
    return changed, carried


def only(diff: str, paths: list[str]) -> str:
    parts = file_diffs(diff)
    return "".join(parts[p] for p in paths if p in parts)
