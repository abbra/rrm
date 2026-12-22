"""Reviewer suggestions from contributor history: who has worked on the topics a PR touches."""

from __future__ import annotations

import re
from typing import Any
from types import SimpleNamespace as NS

from ..models import Submission
from ..storage.sync import StoreBundle
from .triage import similarity

# A forge login is the best handle to @-mention; fall back to the display name the contributor was stored under.
_LOGIN_ALIASES = ("github", "gitlab", "forgejo", "bitbucket", "bugzilla", "gerrit", "azure")


def suggest_reviewers(bundle: StoreBundle, sub: Submission, *, exclude: list[str], limit: int) -> list[dict[str, object]]:
    """Top `limit` contributors by overlap between their expertise topics and the PR's, then by experience.

    Contributors with no overlap are never suggested; the PR author and `exclude` (lower-case) are skipped."""
    topics = set(sub.topics) - {"general"}
    if not topics or limit < 1:
        return []
    skip = {sub.author_name.lower(), *exclude}
    ranked = []
    for prof in bundle.contributors.list_contributors():
        shared = sorted(topics & set(prof.expertise_topics))
        handle = next((v for t, v in prof.aliases if t in _LOGIN_ALIASES), prof.display_name)
        if shared and not {handle.lower(), prof.display_name.lower()} & skip:
            ranked.append((len(shared), prof.total_submissions, handle, shared))
    ranked.sort(key=lambda r: (-r[0], -r[1], r[2]))
    return [{"handle": h, "topics": t, "submissions": n} for _, n, h, t in ranked[:limit]]


def reviewers_note(suggestions: list[dict[str, object]]) -> str:
    if not suggestions:
        return ""
    who = ", ".join(f"@{s['handle']} ({', '.join(s['topics'])})" for s in suggestions)  # type: ignore[arg-type]
    return f"\n\n**Suggested reviewers** (from past work on the same topics): {who}"


_LINK = re.compile(r"\b(?:fix(?:e[sd])?|close[sd]?|resolve[sd]?)\s*:?\s+#(\d+)", re.I)


def linked_issues(sub: Submission) -> list[str]:
    """Issue numbers the PR says it closes ("fixes #12"), in order of first mention."""
    return list(dict.fromkeys(_LINK.findall(f"{sub.title}\n{sub.description}")))


def similar_prs(bundle: StoreBundle, sub: Submission, *, threshold: float, limit: int = 3) -> list[dict[str, object]]:
    """Earlier PRs of this project whose title and description resemble this one (same lexical measure as issues)."""
    me = NS(title=sub.title, body=sub.description)
    rows = bundle.reviews.conn.execute(
        "SELECT submission_id, title, description, url FROM submissions WHERE submission_id != ? AND source_kind = ?",
        (sub.submission_id, sub.source_kind)).fetchall()
    scored = [(similarity(me, NS(title=r["title"], body=r["description"])), r) for r in rows]  # type: ignore[arg-type]
    scored = sorted((x for x in scored if x[0] >= threshold), key=lambda x: -x[0])[:limit]
    return [{"id": r["submission_id"], "title": r["title"], "url": r["url"], "score": s} for s, r in scored]


def prs_for_issue(bundle: StoreBundle, issue: Any, *, threshold: float, limit: int = 3) -> list[dict[str, object]]:
    """PRs reviewed in this project that say they close the issue ("fixes #N"; listed first) or resemble it in wording."""
    me = NS(title=issue.title, body=issue.body)
    out = []
    for r in bundle.reviews.conn.execute("SELECT submission_id, title, description, url FROM submissions").fetchall():
        explicit = str(issue.external_id) in re.findall(_LINK, f"{r['title']}\n{r['description']}")
        score = 1.0 if explicit else similarity(me, NS(title=r["title"], body=r["description"]))  # type: ignore[arg-type]
        if score >= threshold:
            number = re.search(r"(\d+)$", r["submission_id"])
            out.append({"ref": number.group(1) if number else "", "title": r["title"], "url": r["url"], "explicit": explicit, "score": round(score, 3)})
    return sorted(out, key=lambda x: -x["score"])[:limit]  # type: ignore[operator]


def issue_prs_note(prs: list[dict[str, object]]) -> str:
    if not prs:
        return ""
    return "\n\n**Related pull requests**: " + ", ".join(
        (f"[#{p['ref']} {p['title']}]({p['url']})" if p["url"] else f"#{p['ref']} {p['title']}") + (" (says it fixes this)" if p["explicit"] else "") for p in prs)


def check_linked_issues(bundle: StoreBundle, sub: Submission, issues: list[str], *, required: bool) -> list[str]:
    """Problems with the issues a PR claims to close, judged from the synced issues: already closed, or unrelated in wording.
    # shortcut: an issue that was never synced is not judged; unrelated = lexical overlap under 0.04."""
    if not issues:
        return ["the PR does not link an issue (\"fixes #N\")"] if required else []
    me = NS(title=sub.title, body=sub.description)
    out = []
    for n in issues:
        row = bundle.forums.conn.execute("SELECT title, body, status FROM forum_items WHERE external_id=? AND source_kind LIKE '%\\_issue' ESCAPE '\\'", (n,)).fetchone()
        if not row:
            continue
        if row["status"].lower() not in ("open", "opened", "reopened"):
            out.append(f"#{n} is already {row['status'].lower()}")
        elif similarity(me, NS(title=row["title"], body=row["body"])) < 0.04:  # type: ignore[arg-type]
            out.append(f"#{n} (\"{row['title'][:60]}\") looks unrelated to this PR's title and description")
    return out


def memory_note(issues: list[str], prs: list[dict[str, object]]) -> str:
    parts = []
    if issues:
        parts.append("**Closes**: " + ", ".join(f"#{n}" for n in issues))
    if prs:
        parts.append("**Possibly related earlier PRs**: " + ", ".join(
            f"[{p['title']}]({p['url']})" if p["url"] else str(p["title"]) for p in prs))
    return "\n\n" + "\n\n".join(parts) if parts else ""
