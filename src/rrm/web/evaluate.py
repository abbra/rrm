"""Offline evaluation of the heuristic duplicate detector against labelled issues.

Dataset (JSON): {"issues": [{"id","title","body","created_at"}...],
                 "labels": {"<issue id>": "<id of the original>" | null}}
An issue is predicted a duplicate of its most similar *earlier* issue when that similarity reaches the threshold.
Only issues listed in "labels" are scored; the others serve as candidates only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..models import ForumItem
from .triage import similarity

SWEEP = (0.3, 0.4, 0.5, 0.6, 0.7, 0.8)


def _item(i: dict[str, Any]) -> ForumItem:
    created = str(i.get("created_at") or "1970-01-01T00:00:00+00:00")
    return ForumItem(source_kind="eval", external_id=str(i["id"]), title=i.get("title", ""), author="", status="open",
                     created_at=created, updated_at=created, body=i.get("body", ""))


def best_matches(data: dict[str, Any]) -> list[tuple[str, str, float, str | None]]:
    """(issue id, best earlier candidate id or "", its similarity, labelled original or None) per labelled issue."""
    items = {str(i["id"]): _item(i) for i in data["issues"]}
    out = []
    for iid, truth in data["labels"].items():
        item = items[str(iid)]
        scored = [(similarity(item, c), c.external_id) for c in items.values()
                  if c.external_id != item.external_id and c.created_at <= item.created_at]
        score, cand = max(scored, default=(0.0, ""))
        out.append((str(iid), cand, score, None if truth is None else str(truth)))
    return out


def evaluate(data: dict[str, Any], threshold: float) -> dict[str, Any]:
    """Precision/recall of "flag as duplicate": a flag is correct only if it names the labelled original."""
    tp = fp = fn = tn = 0
    for _iid, cand, score, truth in best_matches(data):
        flagged = score >= threshold and bool(cand)
        if truth is None:
            fp, tn = fp + flagged, tn + (not flagged)
        elif flagged and cand == truth:
            tp += 1
        else:
            fn += 1
            fp += flagged  # flagged the wrong original: a wrong flag as well as a miss
    precision = tp / (tp + fp) if tp + fp else 1.0
    recall = tp / (tp + fn) if tp + fn else 1.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {"threshold": threshold, "tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "precision": round(precision, 3), "recall": round(recall, 3), "f1": round(f1, 3)}


def run(path: str, threshold: float) -> str:
    data = json.loads(Path(path).read_text())
    rows = [evaluate(data, t) for t in sorted({*SWEEP, threshold})]
    best = max(rows, key=lambda r: (r["f1"], r["threshold"]))
    lines = [f"{len(data['labels'])} labelled issues, {len(data['issues'])} candidates", "threshold  precision  recall  f1"]
    lines += [f"{r['threshold']:>9}  {r['precision']:>9}  {r['recall']:>6}  {r['f1']:>5}" + ("  <- configured" if r["threshold"] == threshold else "")
              + ("  <- best f1" if r is best else "") for r in rows]
    return "\n".join(lines)
