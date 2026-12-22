"""Reviewer lenses: several focused reviews of one change, merged into one result.

A lens is a built-in focus prompt or an installed skill (see skills.py; a skill named like a built-in lens replaces it).
Skill output may use taba's finding shape (title/problem/recommendation/evidence/confidence); `normalize` maps it onto ours.
A finding whose quoted evidence is not in anything the model was shown is demoted to a question, questions below
high confidence are dropped, and findings several lenses report about the same spot are merged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .skills import Skill

CATEGORIES = ("correctness", "security", "testing", "style", "performance", "maintainability", "docs", "architecture")
SEVERITIES = ("info", "low", "medium", "high", "critical")
MAX_FINDINGS_PER_LENS = 25
MAX_LENSES = 12

LENS_FOCUS = {
    "correctness": ("correctness", "Look only for logic errors, wrong or partial conditions, unhandled error paths, races and broken invariants."),
    "security": ("security", "Look only for security defects: injection, authentication and authorization gaps, unsafe parsing, secrets, resource exhaustion."),
    "tests": ("testing", "Look only at tests: behaviour the change adds or alters without a test, tests that cannot fail, flaky or order-dependent tests."),
    "api-compat": ("architecture", "Look only for compatibility breaks: public API, wire formats, schemas, configuration and upgrade paths."),
    "performance": ("performance", "Look only for performance problems: needless work or copies, N+1 access, unbounded growth, blocking calls on hot paths."),
    "maintainability": ("maintainability", "Look only at maintainability: duplication, unclear names, dead code, missing comments for non-obvious why."),
}


@dataclass
class Lens:
    id: str
    focus: str = ""  # built-in lens: appended to the standard reviewer prompt
    category: str = "correctness"  # category given to findings that do not carry a valid one
    skill: Skill | None = None
    preflight: list[str] = field(default_factory=list)  # entries "script [args]" of the skill


def resolve_lenses(names: list[str], skills: dict[str, Skill], preflight: list[str]) -> list[Lens]:
    """`preflight` entries are `skill: script [args]`."""
    pre: dict[str, list[str]] = {}
    for entry in preflight:
        skill, _, rest = entry.partition(":")
        pre.setdefault(skill.strip(), []).append(rest.strip())
    lenses = []
    for n in names:
        if n in skills:
            lenses.append(Lens(n, category=_guess_category(n), skill=skills[n], preflight=pre.pop(n, [])))
        elif n in LENS_FOCUS:
            lenses.append(Lens(n, focus=LENS_FOCUS[n][1], category=LENS_FOCUS[n][0]))
        else:
            raise ValueError(f"unknown review lens {n!r}: not a built-in lens ({', '.join(LENS_FOCUS)}) or an installed skill")
    if pre:
        raise ValueError(f"lens_preflight names skills that are not in lenses: {', '.join(pre)}")
    return lenses


def _guess_category(name: str) -> str:
    for key, (cat, _) in LENS_FOCUS.items():
        if key in name:
            return cat
    return "correctness"


def flat(text: str) -> str:
    return " ".join(text.split())


def _evidence_found(evidence: str, grounds: str) -> bool:
    lines = [flat(x) for x in evidence.splitlines() if x.strip()]
    return all(x in grounds for x in lines)


def normalize(raw: Any, lens: Lens, grounds: str) -> tuple[dict[str, Any], bool] | None:
    """One model finding -> (finding in our shape, is_question); None when it is dropped."""
    if not isinstance(raw, dict):
        return None
    title, problem = str(raw.get("title", "")).strip(), str(raw.get("problem") or raw.get("rationale") or "").strip()
    message = str(raw.get("message") or "") or ". ".join(x for x in (title, problem, str(raw.get("impact", "")).strip()) if x)
    if not message:
        return None
    sev = str(raw.get("severity", "medium")).lower()
    cat = str(raw.get("category", "")).lower()
    evidence = str(raw.get("evidence", ""))
    question = cat == "question"
    note = ""
    if evidence.strip() and not _evidence_found(evidence, grounds):
        question, note = True, " [demoted: the quoted evidence is not in the diff or the tool output]"
    if question and str(raw.get("confidence", "high")).lower() != "high":
        return None
    key = str(raw.get("pattern_key") or re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60] or "general-issue").lower()
    line = raw.get("line")
    refs = [str(e) for e in (raw.get("evidence_refs") or [])] + [f"lens:{lens.id}"]
    return ({
        "severity": "info" if question else (sev if sev in SEVERITIES else "medium"),
        "category": cat if cat in CATEGORIES else lens.category,
        "pattern_key": f"question-{key}"[:80] if question else key,
        "file_path": str(raw.get("file_path") or raw.get("file") or ""),
        "line": line if isinstance(line, int) and not isinstance(line, bool) else None,
        "message": ("Question: " if question else "") + message + note,
        "suggestion": str(raw.get("suggestion") or raw.get("recommendation") or ""),
        "evidence_refs": refs,
    }, question)


def lens_result(parsed: dict[str, Any], lens: Lens, grounds: str) -> dict[str, Any]:
    out = [normalize(f, lens, grounds) for f in (parsed.get("findings") or [])[:MAX_FINDINGS_PER_LENS]]
    kept = [f for f, _ in (o for o in out if o)]
    verdict = str(parsed.get("verdict", "")).lower()
    if verdict not in ("approve", "comment", "request_changes"):  # taba skills report no verdict
        real = [f for f, q in (o for o in out if o) if not q]
        verdict = "request_changes" if any(SEVERITIES.index(f["severity"]) >= 2 for f in real) else ("comment" if kept else "approve")
    summary = str(parsed.get("summary", "")).strip()
    return {"verdict": verdict, "summary": f"[{lens.id}] {summary}" if summary else "", "findings": kept,
            "contributor_observations": parsed.get("contributor_observations") or []}


def _words(f: dict[str, Any]) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", f["message"].lower()))


def _same_spot(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if a["file_path"] != b["file_path"]:
        return False
    near = a["line"] is None or b["line"] is None or abs(a["line"] - b["line"]) <= 3
    if not near:
        return False
    wa, wb = _words(a), _words(b)
    return a["pattern_key"] == b["pattern_key"] or len(wa & wb) / max(1, len(wa | wb)) >= 0.5


def merge_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Findings of different lenses about the same spot become one: the more severe wording, all lens references."""
    merged: list[dict[str, Any]] = []
    for f in findings:
        for i, m in enumerate(merged):
            if _same_spot(m, f):
                top = f if SEVERITIES.index(f["severity"]) > SEVERITIES.index(m["severity"]) else m
                merged[i] = {**top, "evidence_refs": list(dict.fromkeys(m["evidence_refs"] + f["evidence_refs"]))}
                break
        else:
            merged.append(f)
    return merged
