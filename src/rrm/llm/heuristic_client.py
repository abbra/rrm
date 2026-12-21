"""Deterministic offline heuristic reviewer for dry-runs, CI smoke checks, and tests."""

from __future__ import annotations

import json
import re
from typing import Any

from .base import LLMClient, LLMResponse, ToolCall


RULES = [
    (
        re.compile(r"^\+.*\bexcept\s*:\s*$", re.MULTILINE),
        "high",
        "correctness",
        "bare-except",
        "Bare `except:` catches SystemExit/KeyboardInterrupt and hides unexpected bugs.",
        "Catch a specific exception type (e.g., `except ValueError:`) instead of bare `except:`.",
    ),
    (
        re.compile(r"^\+.*\b(eval|exec)\s*\(", re.MULTILINE),
        "critical",
        "security",
        "unsafe-eval-exec",
        "Dynamic code execution (`eval`/`exec`) introduces severe code injection risk.",
        "Replace `eval`/`exec` with safe parsing (e.g., `ast.literal_eval` or explicit dispatch).",
    ),
    (
        re.compile(r"^\+.*shell\s*=\s*True", re.MULTILINE),
        "high",
        "security",
        "subprocess-shell-true",
        "`shell=True` in subprocess calls can enable command injection.",
        "Pass an argument list to `subprocess.run(..., shell=False)`.",
    ),
    (
        re.compile(
            r"^\+.*(f[\"'][^\"']*\b(SELECT|INSERT|UPDATE|DELETE)\b[^\"']*\{|\b(SELECT|INSERT|UPDATE|DELETE)\b.*f[\"'].*\{)",
            re.IGNORECASE | re.MULTILINE,
        ),
        "critical",
        "security",
        "sql-string-interpolation",
        "SQL query appears to use f-string interpolation instead of bound parameters.",
        "Use parameterized SQL queries (`?` placeholders) to prevent SQL injection.",
    ),
    (
        re.compile(r"^\+.*(password|secret|api_key|token)\s*=\s*[\"'][^\"']{6,}[\"']", re.IGNORECASE | re.MULTILINE),
        "high",
        "security",
        "hardcoded-secret",
        "Possible hardcoded credential or secret detected in added lines.",
        "Load secrets from environment variables or a secret manager.",
    ),
    (
        re.compile(r"^\+.*\b(TODO|FIXME|XXX)\b", re.MULTILINE),
        "low",
        "maintainability",
        "unresolved-todo",
        "Unresolved TODO/FIXME marker introduced in patch.",
        "Resolve before merging or link to a tracked issue ID.",
    ),
]


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)")


def _new_line_at(section: str, offset: int) -> int | None:
    """New-file line number of the diff line containing `offset`, or None before the first hunk or on a removed line."""
    line, pos = None, 0
    for raw in section.splitlines(keepends=True):
        end = pos + len(raw)
        if m := _HUNK.match(raw):
            line = int(m.group(1))
        elif line is not None and not raw.startswith(("---", "+++", "\\")):
            if pos <= offset < end:
                return None if raw.startswith("-") else line
            if not raw.startswith("-"):
                line += 1
        pos = end
    return None


class HeuristicClient(LLMClient):
    """Offline reviewer that also demonstrates tool-calling when tools are advertised."""

    def __init__(self, model: str = "heuristic-v1") -> None:
        self.model_name = model

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.1,
    ) -> LLMResponse:
        # If tools are available and we haven't called any yet, query contributor notes once
        has_tool_result = any(m.get("role") == "tool" for m in messages)
        if tools and not has_tool_result:
            user_text = "\n".join(str(m.get("content", "")) for m in messages if m.get("role") == "user")
            m_author = re.search(r"Author:\s*[^<\n]*<([^>\n]+)>", user_text)
            if m_author:
                return LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            call_id="heur-call-1",
                            name="get_contributor_notes",
                            arguments={"author": m_author.group(1).strip()},
                        )
                    ],
                )

        combined_user = "\n".join(str(m.get("content", "")) for m in messages if m.get("role") == "user")
        diff_marker = "```diff"
        idx = combined_user.find(diff_marker)
        diff_text = combined_user[idx + len(diff_marker) :] if idx != -1 else combined_user
        end_idx = diff_text.find("```")
        if end_idx != -1:
            diff_text = diff_text[:end_idx]

        # Extract touched files from diff
        files = re.findall(r"^\+\+\+ b/(.+)$", diff_text, re.MULTILINE)
        findings: list[dict[str, Any]] = []

        # Track file per hunk
        current_file = files[0] if files else ""
        file_sections: list[tuple[str, str]] = []
        chunks = re.split(r"(?=^diff --git )", diff_text, flags=re.MULTILINE)
        for ch in chunks:
            m_f = re.search(r"^\+\+\+ b/(.+)$", ch, re.MULTILINE)
            fpath = m_f.group(1).strip() if m_f else current_file
            file_sections.append((fpath, ch))

        for fpath, section in file_sections:
            for regex, sev, cat, pkey, msg, sugg in RULES:
                hit = regex.search(section)
                if hit:
                    findings.append(
                        {
                            "severity": sev,
                            "category": cat,
                            "pattern_key": pkey,
                            "file_path": fpath,
                            "line": _new_line_at(section, hit.start()),
                            "message": msg,
                            "suggestion": sugg,
                            "evidence_refs": [],
                        }
                    )

        # Check missing tests heuristic
        has_code = any(
            not f.startswith(("tests/", "test/", "docs/")) and not f.endswith((".md", ".rst", ".txt"))
            for f in files
        )
        has_tests = any("test" in f.lower() for f in files)
        if has_code and not has_tests:
            findings.append(
                {
                    "severity": "medium",
                    "category": "testing",
                    "pattern_key": "missing-tests",
                    "file_path": files[0] if files else "",
                    "line": None,
                    "message": "Production code was modified without accompanying test changes.",
                    "suggestion": "Add or update unit/integration tests covering the changed behavior.",
                    "evidence_refs": [],
                }
            )

        severities = {f["severity"] for f in findings}
        if severities & {"critical", "high"}:
            verdict = "request_changes"
        elif findings:
            verdict = "comment"
        else:
            verdict = "approve"

        summary = (
            f"Heuristic review found {len(findings)} issue(s) across {len(files)} file(s)."
            if findings
            else f"No heuristic issues detected across {len(files)} file(s)."
        )
        payload = {
            "verdict": verdict,
            "summary": summary,
            "findings": findings,
            "contributor_observations": [],
        }
        return LLMResponse(content=json.dumps(payload, indent=2))
