"""Suggest a duplicate threshold from what admins did with earlier triage results."""

from __future__ import annotations

from typing import Any

MIN_SAMPLES = 10
STEPS = [round(0.3 + 0.05 * i, 2) for i in range(14)]  # 0.30 .. 0.95


def samples(rows: list[dict[str, Any]]) -> list[tuple[float, bool]]:
    """(score, was it really a duplicate?) for every human-decided triage item.

    Dropped duplicate flags are false positives; approved ones (possibly corrected by hand) are positives when they
    name an original and true negatives when they do not. Auto-published items carry no human verdict."""
    out = []
    for r in rows:
        if r["auto"]:
            continue
        cands = r["detail"].get("candidates") or []
        score = r["confidence"] or (cands[0]["similarity"] if cands else 0.0)
        if r["status"] == "dropped":
            if r["verdict"] == "duplicate":
                out.append((score, False))
        else:
            out.append((score, bool(r["duplicate_of"])))
    return out


def tune(rows: list[dict[str, Any]], current: float) -> dict[str, Any]:
    data = samples(rows)
    sweep = []
    for t in STEPS:
        tp = sum(1 for s, dup in data if dup and s >= t)
        fp = sum(1 for s, dup in data if not dup and s >= t)
        fn = sum(1 for s, dup in data if dup and s < t)
        p, r = (tp / (tp + fp) if tp + fp else 1.0), (tp / (tp + fn) if tp + fn else 1.0)
        sweep.append({"threshold": t, "precision": round(p, 3), "recall": round(r, 3),
                      "f1": round(2 * p * r / (p + r), 3) if p + r else 0.0})
    positives = sum(1 for _, d in data if d)
    enough = len(data) >= MIN_SAMPLES and 0 < positives < len(data)
    best = max(sweep, key=lambda x: (x["f1"], x["threshold"])) if enough else None
    return {"samples": len(data), "duplicates": positives, "current": current, "sweep": sweep,
            "suggested": best["threshold"] if best else None,
            "note": "" if enough else f"Needs at least {MIN_SAMPLES} reviewed triage results, with both duplicates and non-duplicates."}
