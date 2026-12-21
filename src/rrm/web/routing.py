"""Reviewer suggestions from contributor history: who has worked on the topics a PR touches."""

from __future__ import annotations

from ..models import Submission
from ..storage.sync import StoreBundle

# A forge login is the best handle to @-mention; fall back to the display name the contributor was stored under.
_LOGIN_ALIASES = ("github", "gitlab", "forgejo", "bitbucket")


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
