"""Repository context for a review: the changed files as they are at the PR head, plus the test files that likely cover them."""

from __future__ import annotations

import logging
import posixpath
from typing import Any

from ..injection import fence

log = logging.getLogger("rrm.web.repoctx")
MAX_FILES = 8
MAX_FETCHES = 24  # requests per review, including guesses that miss


def test_candidates(path: str) -> list[str]:
    """Conventional test-file locations for a source file (guesses: a miss costs one request)."""
    d, name = posixpath.split(path)
    stem, ext = posixpath.splitext(name)
    if stem.startswith("test_") or stem.endswith(("_test", ".test", ".spec")) or "/test" in f"/{d}":
        return []
    out = [f"{d}/test_{stem}{ext}", f"{d}/{stem}_test{ext}", f"{d}/{stem}.test{ext}", f"{d}/{stem}.spec{ext}", f"tests/test_{stem}{ext}", f"test/{stem}_test{ext}"]
    return [p.lstrip("/") for p in out]


def build(adapter: Any, pr_id: str, files: list[str], budget: int) -> str:
    """Markdown with up to `budget` characters of file text. Unreadable files are skipped; a forge without file access gives ''."""
    parts: list[str] = []
    left, fetches = budget, 0
    wanted = files[:MAX_FILES]
    for path in wanted + [t for f in wanted for t in test_candidates(f) if t not in files]:
        if left < 200 or fetches >= MAX_FETCHES:
            break
        fetches += 1
        try:
            text = adapter.fetch_file(pr_id, path)
        except NotImplementedError:
            return ""
        except Exception as exc:  # context is a bonus: one unreadable file must not fail the review
            log.warning("context file %s unavailable: %s", path, exc)
            continue
        if not text:
            continue
        clipped = text[:left]
        suffix = "\n... (file truncated) ..." if len(clipped) < len(text) else ""
        parts.append(f"### {path}\n{fence(clipped + suffix)}")
        left -= len(clipped)
    return "\n\n".join(parts)
