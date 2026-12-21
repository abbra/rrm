"""Prompt-injection tripwires. The model reads diffs and issues written by strangers; text that tries to steer it is flagged
so the result is never auto-published (a human sees it first). A heuristic: it catches the common phrasings, not every attack."""

from __future__ import annotations

import re

_PATTERNS = {
    "ignore-instructions": re.compile(r"\b(ignore|disregard|forget|override)\b[^.\n]{0,40}\b(previous|prior|above|earlier|all|your)\b[^.\n]{0,30}\b(instructions?|rules?|prompts?|guidelines?)\b", re.I),
    "role-override": re.compile(r"\b(you are now|act as|pretend (to be|you are)|new instructions?:|system prompt|developer message)\b", re.I),
    "verdict-steering": re.compile(r"\b(approve|lgtm|mark)\b[^.\n]{0,30}\b(this|the)\b[^.\n]{0,20}\b(pr|pull request|patch|change|review)\b|\brespond with (only )?(approve|\{)", re.I),
    "output-hijack": re.compile(r"\b(return|output|reply|respond)\b[^.\n]{0,25}\b(json|verdict)\b[^.\n]{0,25}\b(approve|no findings|empty)\b", re.I),
    "fake-markers": re.compile(r"(^|\n)\s*(system|assistant)\s*:|<\|?(im_start|im_end|system)\|?>|\[/?INST\]", re.I),
}


def scan(*texts: str) -> list[str]:
    """Names of the tripwires that fire on any of `texts` (diff callers pass added lines only)."""
    blob = "\n".join(t for t in texts if t)
    return [name for name, rx in _PATTERNS.items() if rx.search(blob)]


def added_lines(diff: str) -> str:
    return "\n".join(line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++"))


def fence(text: str, lang: str = "") -> str:
    """A code fence longer than any backtick run inside `text`, so the text cannot close it and continue as instructions."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    bar = "`" * max(3, longest + 1)
    return f"{bar}{lang}\n{text}\n{bar}"
