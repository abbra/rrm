"""Replay a proposed policy over a project's past results (no model calls) to see what would have changed.

# shortcut: findings the current policy already filtered out are not stored, so only a stricter filter can be simulated;
# loosening min_severity or ignore_patterns shows no extra findings."""
from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

from .policy import effective_verdict, filter_findings, should_auto_publish

SAMPLE = 20


def replay(policy: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    d = item["detail"]
    if item["kind"] == "pr_review":
        found = [NS(**f) for f in d.get("findings") or []]
        kept = filter_findings(policy, found)
        verdict = effective_verdict(policy, "approve" if found and not kept else item["verdict"])
        return {"verdict": verdict, "findings": len(kept),
                "auto": should_auto_publish(policy, "pr_review", verdict=verdict, findings=len(kept), paths=d.get("paths") or [])}
    return {"verdict": item["verdict"], "findings": 0,
            "auto": should_auto_publish(policy, "issue_triage", confidence=item["confidence"], is_duplicate=bool(item["duplicate_of"]))}


def backtest(policy: dict[str, Any], items: list[dict[str, Any]]) -> dict[str, Any]:
    """`items`: decided or pending outbox rows (db.outbox_row form). Compares the proposed auto-publishing with what happened."""
    out = {"items": len(items), "auto_before": 0, "auto_after": 0, "newly_auto": 0, "no_longer_auto": 0,
           "newly_auto_but_dropped": 0, "verdict_changed": 0, "findings_removed": 0, "examples": []}
    for it in items:
        new = replay(policy, it)
        was_auto = bool(it["auto"])
        out["auto_before"] += was_auto
        out["auto_after"] += new["auto"]
        out["findings_removed"] += max(0, len(it["detail"].get("findings") or []) - new["findings"]) if it["kind"] == "pr_review" else 0
        changed = []
        if new["auto"] and not was_auto:
            out["newly_auto"] += 1
            if it["status"] == "dropped":
                out["newly_auto_but_dropped"] += 1  # admins rejected this one: the proposal would have published it
            changed.append("would auto-publish")
        elif was_auto and not new["auto"]:
            out["no_longer_auto"] += 1
            changed.append("would need approval")
        if it["kind"] == "pr_review" and new["verdict"] != it["verdict"]:
            out["verdict_changed"] += 1
            changed.append(f"verdict {it['verdict']} -> {new['verdict']}")
        if changed and len(out["examples"]) < SAMPLE:
            out["examples"].append({"id": it["id"], "ref": it["target_ref"], "title": it["target_title"], "status": it["status"],
                                    "change": "; ".join(changed)})
    return out
