"""Reading the PR author's reply to a published review: "won't fix" or "fixed"."""

from __future__ import annotations

import re

_NOT_YET = re.compile(r"\b(?:not|n't|isn't|never)\s+(?:yet\s+)?(?:fixed|done|addressed|resolved)\b", re.I)
_WONTFIX = re.compile(r"\b(?:won'?t\s+fix|will\s+not\s+fix|wontfix|by\s+design|intentional(?:ly)?|works\s+as\s+(?:intended|designed)|"
                      r"not\s+a\s+(?:bug|problem|issue)|false\s+positive)\b", re.I)
_FIXED = re.compile(r"\b(?:fixed|done|addressed|resolved|pushed\s+a\s+fix)\b", re.I)


def classify(text: str) -> str:
    """'wontfix', 'fixed' or '' when the comment says neither.
    # shortcut: keyword match over the whole comment, no sentence parsing; it covers a whole review, not one finding."""
    if _NOT_YET.search(text):
        return ""
    if _WONTFIX.search(text):
        return "wontfix"
    return "fixed" if _FIXED.search(text) else ""
