"""Line comments for a review: only findings that point at a line the diff shows can be attached to it."""

from __future__ import annotations

import re
from typing import Any, Iterable

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_FENCE_START = re.compile(r"(?<!\n)```suggestion")
_SEVERITY_MARK = {"critical": "🔴", "high": "🔴", "medium": "🟠", "low": "🟡", "info": "ℹ️"}


def new_side_lines(diff: str) -> dict[str, set[int]]:
    """New-file line numbers shown by the diff (added and context lines), per path."""
    out: dict[str, set[int]] = {}
    path, line = "", 0
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            path = raw[4:].strip()
            path = path[2:] if path.startswith("b/") else path
            path = "" if path == "/dev/null" else path
            out.setdefault(path, set()) if path else None
        elif raw.startswith("--- ") or raw.startswith("diff "):
            continue
        elif m := _HUNK.match(raw):
            line = int(m.group(1))
        elif path and line:
            if raw.startswith("-"):
                continue
            if raw.startswith("\\"):
                continue
            out[path].add(line)
            line += 1
    return out


def inline_comments(findings: Iterable[Any], diff: str) -> list[dict[str, Any]]:
    """One comment per finding that has a file and a line inside the diff; the rest stay in the review body."""
    visible = new_side_lines(diff)
    out = []
    for f in findings:
        if f.file_path and f.line and f.line in visible.get(f.file_path, ()):
            body = f"{_SEVERITY_MARK.get(str(f.severity).lower(), '')} **{f.severity}**: {f.message}".strip()
            if f.suggestion:
                body += "\n\nSuggestion: " + _FENCE_START.sub("\n```suggestion", f.suggestion)  # a forge applies a ```suggestion fence only at line start
            out.append({"finding_id": f.finding_id, "path": f.file_path, "line": int(f.line), "body": body})
    return out
