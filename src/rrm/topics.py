"""Topic / subsystem classification for commits, discussions, and submissions."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from .config import TopicRule

TAG_PREFIX_RE = re.compile(r"\[([a-zA-Z0-9_./-]{2,32})\]")
COLON_PREFIX_RE = re.compile(r"^([a-zA-Z0-9_./-]{2,32})\s*:")

GENERIC_DIRS = {
    "src",
    "lib",
    "pkg",
    "internal",
    "app",
    "packages",
    "modules",
    "cmd",
    "include",
}

IGNORED_TOPICS = {
    "re",
    "fwd",
    "fw",
    "patch",
    "rfc",
    "wip",
    "fix",
    "feat",
    "chore",
    "refactor",
    "test",
    "tests",
    "merge",
    "revert",
    "v1",
    "v2",
    "v3",
    "0/1",
    "1/1",
}


def normalize_topic(raw: str) -> str:
    cleaned = raw.strip().lower().strip("[]():,")
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", cleaned).strip("-")
    if not cleaned or cleaned in IGNORED_TOPICS or cleaned.isdigit():
        return ""
    if re.fullmatch(r"v\d+", cleaned) or re.fullmatch(r"\d+/\d+", cleaned):
        return ""
    return cleaned


class TopicClassifier:
    """Assigns normalized topic labels from explicit rules and heuristics."""

    def __init__(self, rules: list[TopicRule] | None = None) -> None:
        self.rules = rules or []

    def classify(  # noqa: C901  one step after the other, no shared state
        self,
        *,
        paths: list[str] | None = None,
        text: str = "",
        labels: list[str] | None = None,
    ) -> list[str]:
        found: set[str] = set()
        paths = paths or []
        labels = labels or []
        text_lower = text.lower()

        # 1. Explicit rules
        for rule in self.rules:
            matched = False
            for prefix in rule.path_prefixes:
                norm_prefix = prefix.lstrip("./")
                if any(p.lstrip("./").startswith(norm_prefix) for p in paths):
                    matched = True
                    break
            if not matched and rule.keywords:
                for kw in rule.keywords:
                    if re.search(rf"\b{re.escape(kw.lower())}\b", text_lower):
                        matched = True
                        break
            if matched:
                t = normalize_topic(rule.topic)
                if t:
                    found.add(t)

        # 2. Explicit labels (from issues/forums)
        for lbl in labels:
            t = normalize_topic(lbl)
            if t:
                found.add(t)

        # 3. Path-based subsystem inference
        for p in paths:
            parts = [part for part in PurePosixPath(p.lstrip("./")).parts if part not in ("", ".")]
            if not parts:
                continue
            if len(parts) == 1:
                # Top-level file
                stem = PurePosixPath(parts[0]).stem
                if parts[0].lower().endswith((".md", ".rst")):
                    found.add("docs")
                elif stem.lower() in ("dockerfile", "makefile", "pyproject", "cargo", "package"):
                    found.add("build")
                continue
            first = parts[0].lower()
            if first in GENERIC_DIRS and len(parts) >= 3:
                candidate = parts[1]
            elif first in GENERIC_DIRS and len(parts) == 2:
                candidate = PurePosixPath(parts[1]).stem
            elif first in ("tests", "test"):
                found.add("testing")
                candidate = parts[1] if len(parts) >= 3 else ""
            else:
                candidate = first
            t = normalize_topic(candidate)
            if t:
                found.add(t)

        # 4. Subject / text tag inference ([subsystem] or subsystem:)
        first_line = text.splitlines()[0].strip() if text else ""
        if first_line:
            for match in TAG_PREFIX_RE.findall(first_line):
                for part in re.split(r"[\s,]+", match):
                    t = normalize_topic(part)
                    if t:
                        found.add(t)
            m = COLON_PREFIX_RE.match(first_line)
            if m:
                prefix = m.group(1)
                # handle conventional commits like feat(auth):
                paren = re.search(r"\(([^)]+)\)", first_line.split(":", 1)[0])
                if paren:
                    t = normalize_topic(paren.group(1))
                    if t:
                        found.add(t)
                else:
                    t = normalize_topic(prefix)
                    if t:
                        found.add(t)

        if not found:
            found.add("general")
        return sorted(found)
