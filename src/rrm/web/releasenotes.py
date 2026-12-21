"""A release-notes draft from the pull requests whose reviews were published in a period.

# shortcut: "reviewed" stands in for "merged" (the forge's merge state is not tracked); the admin edits the draft before use."""

from __future__ import annotations

from typing import Any

OTHER = "Other changes"


def draft(items: list[dict[str, Any]], title: str = "") -> dict[str, Any]:
    """`items`: outbox rows (outbox_row form), newest first. One bullet per PR (its latest review), grouped by the item's first label."""
    seen: set[str] = set()
    groups: dict[str, list[str]] = {}
    for it in items:
        if it["kind"] != "pr_review" or it["target_ref"] in seen:
            continue
        seen.add(it["target_ref"])
        line = f"- {it['target_title'] or 'Pull request'} (#{it['target_ref']})"
        groups.setdefault(it["labels"][0] if it["labels"] else OTHER, []).append(line)
    order = sorted(groups, key=lambda g: (g == OTHER, g))
    md = (f"# {title}\n\n" if title else "") + "\n\n".join(f"## {g}\n" + "\n".join(reversed(groups[g])) for g in order)
    return {"count": len(seen), "markdown": md}
