"""Deterministic patch hygiene checks on commit messages and added lines; no model involved."""
from __future__ import annotations

import re
from typing import Any

from .incremental import file_diffs

SUBJECT_MAX = 72
_FIXUP = re.compile(r"^(fixup!|squash!|wip\b|wip:|\[wip\])", re.IGNORECASE)


def check_commits(commits: list[dict[str, str]], *, require_signoff: bool) -> list[str]:
    out: list[str] = []
    for c in commits:
        sha = c["sha"][:8] or "?"
        lines = c["message"].splitlines()
        subject = lines[0].strip() if lines else ""
        if not subject:
            out.append(f"{sha}: empty commit message")
            continue
        if len(subject) > SUBJECT_MAX:
            out.append(f"{sha}: subject is {len(subject)} characters (limit {SUBJECT_MAX})")
        if _FIXUP.match(subject):
            out.append(f"{sha}: fixup/WIP commit \"{subject[:40]}\" should be squashed before merging")
        if len(lines) > 1 and lines[1].strip():
            out.append(f"{sha}: no blank line between subject and body")
        if require_signoff and not re.search(r"^Signed-off-by: .+<.+>", c["message"], re.MULTILINE):
            out.append(f"{sha}: missing Signed-off-by")
    return out


def check_diff(diff: str) -> list[str]:
    out: list[str] = []
    for path, text in file_diffs(diff).items():
        ws = [l for l in text.splitlines() if l.startswith("+") and not l.startswith("+++") and re.search(r"[ \t]+$", l)]
        if ws:
            out.append(f"{path}: {len(ws)} added line(s) with trailing whitespace")
        if any(l.startswith("+") and re.match(r"^\+(<<<<<<<|>>>>>>>) ", l) for l in text.splitlines()):
            out.append(f"{path}: merge conflict marker added")
        if any(l.startswith("+\t") for l in text.splitlines()) and any(l.startswith("+ ") and l.startswith("+    ") for l in text.splitlines()):
            out.append(f"{path}: mixes tab and space indentation in added lines")
    return out


def note(problems: list[str]) -> str:
    return "\n\n**Patch hygiene**\n" + "\n".join(f"- {p}" for p in problems) if problems else ""


def ci_note(checks: list[dict[str, str]]) -> str:
    bad = [c["name"] for c in checks if c["state"] == "failure"]
    wait = [c["name"] for c in checks if c["state"] == "pending"]
    bits = ([f"failing: {', '.join(bad)}"] if bad else []) + ([f"pending: {', '.join(wait)}"] if wait else [])
    return "\n\n**CI** " + "; ".join(bits) if bits else ""


def linked_note(problems: list[str]) -> str:
    return "\n\n**Linked issues**\n" + "\n".join(f"- {p}" for p in problems) if problems else ""


def run(adapter: Any, ref: str, diff: str, policy: dict[str, Any]) -> list[str]:
    problems = check_diff(diff)
    try:
        problems = check_commits(adapter.fetch_commits(ref), require_signoff=policy["require_signoff"]) + problems
    except NotImplementedError:
        pass
    return problems
