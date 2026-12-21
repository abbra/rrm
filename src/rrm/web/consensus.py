"""Second opinion: keep only the findings two independent reviews agree on, and take the milder verdict."""

from __future__ import annotations

from typing import Any

RANK = {"approve": 0, "comment": 1, "request_changes": 2}


def agree(a: Any, b: Any) -> bool:
    """Two findings are the same issue when they are in the same file with the same category (pattern keys are model-chosen, so not compared)."""
    return a.file_path == b.file_path and a.category == b.category


def confirm(primary: Any, secondary: Any) -> tuple[list[Any], list[Any], str]:
    """(findings of `primary` that `secondary` also has, the ones it does not, the milder of the two verdicts)."""
    kept = [f for f in primary.findings if any(agree(f, g) for g in secondary.findings)]
    dropped = [f for f in primary.findings if f not in kept]
    verdict = min((primary.verdict, secondary.verdict), key=lambda v: RANK.get(v, 1))
    return kept, dropped, verdict
