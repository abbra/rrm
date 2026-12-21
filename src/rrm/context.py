"""Long-term context pack builder for LLM pull-request reviews."""

from __future__ import annotations

import json
import re
from dataclasses import asdict
from typing import Any

from .models import Submission
from .storage.sync import StoreBundle
from .trends import TrendAnalyzer


ISSUE_URL_RE = re.compile(r"https?://[^\s)>]+/(?:issues|issue|bug)/(\d+)", re.IGNORECASE)
ISSUE_REF_RE = re.compile(
    r"(?:fixes|closes|resolves|related|refs?|issue|ticket|pagure|codeberg|gh|bz)\s*[:#]?\s*#?(\d{2,7})\b",
    re.IGNORECASE,
)
HASH_REF_RE = re.compile(r"(?<!\w)#(\d{2,7})\b")


def extract_referenced_issue_ids(text: str) -> list[str]:
    """Extract referenced issue/ticket IDs from PR title, description, or commit messages.

    Supports cross-forge URLs (e.g. https://codeberg.org/freeipa/freeipa/issues/9876),
    trailer lines (`Fixes: #9876`, `Resolves: https://...`), and bare `#9876` references.
    """
    seen: set[str] = set()
    ids: list[str] = []
    for regex in (ISSUE_URL_RE, ISSUE_REF_RE, HASH_REF_RE):
        for m in regex.finditer(text):
            val = m.group(1)
            if val not in seen:
                seen.add(val)
                ids.append(val)
    return ids


def _extract_search_query(sub: Submission) -> str:
    """Build a compact search query from submission title, topics, and changed filenames."""
    tokens: list[str] = []
    tokens.extend(sub.topics)
    tokens.extend(re.findall(r"[A-Za-z][A-Za-z0-9_]{2,}", sub.title)[:8])
    for fp in sub.files_changed[:6]:
        for seg in re.split(r"[/._-]", fp):
            if len(seg) >= 3 and seg.lower() not in ("src", "lib", "test", "tests", "py", "rs", "js", "ts"):
                tokens.append(seg)
    seen: set[str] = set()
    unique: list[str] = []
    for t in tokens:
        low = t.lower()
        if low not in seen:
            seen.add(low)
            unique.append(t)
    return " ".join(unique[:10])


class ContextBuilder:
    """Builds structured Markdown or JSON long-term review context packs."""

    def __init__(self, bundle: StoreBundle) -> None:
        self.bundle = bundle

    def build_dict(
        self,
        sub: Submission,
        *,
        window_days: int = 30,
        concise: bool = False,
        max_evidence_per_source: int = 5,
    ) -> dict[str, Any]:
        # Ensure trends exist (compute on demand if missing)
        proj_trend = self.bundle.trends.get_project_trend(window_days)
        if proj_trend is None and (
            self.bundle.git.count()
            or self.bundle.mailing_lists.count()
            or self.bundle.forums.count()
            or self.bundle.reviews.count_reviews()
        ):
            proj_trend, _ = TrendAnalyzer(self.bundle).compute_and_save(window_days=window_days)

        topic_trends = []
        for topic in sub.topics:
            tt = self.bundle.trends.get_topic_trend(topic, window_days)
            if tt is not None:
                topic_trends.append(asdict(tt))

        # Contributor profile & recurring notes
        contributor_ident = sub.author_email or sub.author_name
        profile = self.bundle.contributors.get_profile(contributor_ident)
        if profile is None and sub.author_name:
            profile = self.bundle.contributors.get_profile(sub.author_name)

        query = _extract_search_query(sub)
        limit = 2 if concise else max_evidence_per_source

        # Cross-forge issue reference resolution (e.g. GitHub PR referencing Codeberg/Forgejo issues),
        # fanned out across any extra shared forums.db paths from config.
        ref_ids = extract_referenced_issue_ids(f"{sub.title}\n{sub.description}")
        referenced_issues = self.bundle.fanout_by_id("forums", ref_ids) if ref_ids else []

        # Fan out across extra shared DBs configured per source type (config.shared_dbs).
        related_commits = self.bundle.fanout_search("git", query, limit=limit) if query else []
        related_ml = self.bundle.fanout_search("mailing_lists", query, limit=limit) if query else []
        related_forums = self.bundle.fanout_search("forums", query, limit=limit) if query else []
        related_reviews = self.bundle.fanout_search("reviews", query, limit=limit) if query else []

        file_histories: dict[str, list[dict[str, Any]]] = {}
        if not concise:
            for fp in sub.files_changed[:5]:
                hist = self.bundle.git.file_history(fp, limit=3)
                if hist:
                    file_histories[fp] = [
                        {
                            "sha": c.sha[:10],
                            "date": c.authored_at,
                            "author": c.author_name,
                            "subject": c.subject,
                        }
                        for c in hist
                    ]

        return {
            "project_id": self.bundle.config.project_id,
            "submission": {
                "submission_id": sub.submission_id,
                "title": sub.title,
                "author_name": sub.author_name,
                "author_email": sub.author_email,
                "files_changed": sub.files_changed,
                "topics": sub.topics,
                "url": sub.url,
            },
            "contributor_memory": asdict(profile) if profile else None,
            "referenced_issues": [
                {
                    "source": fi.source_kind,
                    "id": fi.external_id,
                    "status": fi.status,
                    "title": fi.title,
                    "url": fi.url,
                    "topics": fi.topics,
                    "body": fi.body[:500],
                    "posts_count": len(fi.posts),
                }
                for fi in referenced_issues
            ],
            "project_trend": asdict(proj_trend) if proj_trend else None,
            "topic_trends": topic_trends,
            "related_history": {
                "search_query": query,
                "git_commits": [
                    {
                        "sha": c.sha[:10],
                        "date": c.authored_at,
                        "author": c.author_name,
                        "subject": c.subject,
                        "files": c.files[:5],
                    }
                    for c in related_commits
                ],
                "mailing_list_messages": [
                    {
                        "list": m.list_name,
                        "date": m.sent_at,
                        "sender": m.sender_name,
                        "subject": m.subject,
                        "excerpt": m.body[:280],
                    }
                    for m in related_ml
                ],
                "forum_discussions": [
                    {
                        "source": fi.source_kind,
                        "id": fi.external_id,
                        "status": fi.status,
                        "date": fi.updated_at,
                        "title": fi.title,
                        "excerpt": fi.body[:280],
                    }
                    for fi in related_forums
                ],
                "past_reviews": [
                    {
                        "review_id": r["review_id"],
                        "submission_title": r["submission_title"],
                        "verdict": r["verdict"],
                        "summary": r["summary"],
                        "findings": [
                            {
                                "severity": f.severity,
                                "pattern_key": f.pattern_key,
                                "file_path": f.file_path,
                                "message": f.message,
                            }
                            for f in r["findings"][:4]
                        ],
                    }
                    for r in related_reviews
                ],
                "file_histories": file_histories,
            },
        }

    def build_markdown(
        self,
        sub: Submission,
        *,
        window_days: int = 30,
        concise: bool = False,
        max_chars: int = 16000,
    ) -> str:
        ctx = self.build_dict(sub, window_days=window_days, concise=concise)
        lines: list[str] = [
            f"# Project Review Memory Context ({ctx['project_id']})",
            "",
            "## Submission Metadata",
            f"- **ID**: `{sub.submission_id}`",
            f"- **Title**: {sub.title}",
            f"- **Author**: {sub.author_name} <{sub.author_email}>",
            f"- **Topics**: {', '.join(sub.topics)}",
            f"- **Files Changed ({len(sub.files_changed)})**: {', '.join(sub.files_changed[:12])}",
            "",
        ]

        # Contributor Memory
        cm = ctx["contributor_memory"]
        lines.append("## Contributor Focus Notes (from Previous Reviews)")
        if cm and cm.get("notes"):
            lines.append(
                f"Contributor **{cm['display_name']}** (`{cm['contributor_id']}`) — "
                f"{cm['total_submissions']} prior reviewed submissions, "
                f"expertise: {', '.join(cm.get('expertise_topics', [])) or 'n/a'}."
            )
            lines.append(
                "Check carefully for these recurring patterns from earlier reviews "
                "(verify objectively against the current diff; do not assume they occurred):"
            )
            for note in cm["notes"][:8]:
                lines.append(
                    f"- **[{note['severity'].upper()}] `{note['pattern_key']}`** "
                    f"({note['category']}, seen {note['occurrences']}x, last {note['last_seen'][:10]}): "
                    f"{note['summary']}"
                )
        else:
            lines.append("- No prior recurring review notes recorded for this contributor.")
        lines.append("")

        # Referenced Issues (cross-forge, e.g., Codeberg issues linked from a GitHub PR)
        if ctx["referenced_issues"]:
            lines.append("## Referenced Issues (Cross-Forge Lookup)")
            for ri in ctx["referenced_issues"]:
                body_excerpt = ri["body"].replace("\n", " ").strip()
                url_part = f" ({ri['url']})" if ri.get("url") else ""
                lines.append(
                    f"- **[{ri['source']}#{ri['id']} ({ri['status']})] {ri['title']}**{url_part}: {body_excerpt}"
                )
            lines.append("")

        # Per-topic trends
        if ctx["topic_trends"]:
            lines.append("## Per-Topic Trends (Touched Subsystems)")
            for tt in ctx["topic_trends"]:
                lines.append(f"### Topic: `{tt['topic']}` ({tt['window_days']}d window)")
                lines.append(f"- {tt['summary']}")
                if tt.get("recent_highlights"):
                    for h in tt["recent_highlights"][:4]:
                        lines.append(
                            f"  - [{h['source']}] {h['title']} ({str(h.get('date', ''))[:10]})"
                        )
            lines.append("")

        # General project trend
        pt = ctx["project_trend"]
        if pt:
            lines.append(f"## General Project Trend ({pt['window_days']}d)")
            lines.append(f"- {pt['summary']}")
            if pt.get("top_finding_categories"):
                cats = ", ".join(f"{c['category']}({c['count']})" for c in pt["top_finding_categories"][:5])
                lines.append(f"- Common review finding categories: {cats}")
            if pt.get("recent_discussions") and not concise:
                lines.append("- Recent project discussions:")
                for d in pt["recent_discussions"][:5]:
                    lines.append(f"  - [{d['source']}] {d['title']} ({str(d.get('date', ''))[:10]})")
            lines.append("")

        # Related historical evidence
        rel = ctx["related_history"]
        if not concise:
            if rel["mailing_list_messages"]:
                lines.append("## Related Mailing List Threads")
                for m in rel["mailing_list_messages"]:
                    excerpt = m["excerpt"].replace("\n", " ").strip()
                    lines.append(f"- **[{m['list']}] {m['subject']}** ({m['date'][:10]}, {m['sender']}): {excerpt}")
                lines.append("")
            if rel["forum_discussions"]:
                lines.append("## Related Forum & Issue Discussions")
                for fi in rel["forum_discussions"]:
                    excerpt = fi["excerpt"].replace("\n", " ").strip()
                    lines.append(
                        f"- **[{fi['source']}#{fi['id']} ({fi['status']})] {fi['title']}** "
                        f"({fi['date'][:10]}): {excerpt}"
                    )
                lines.append("")
            if rel["git_commits"]:
                lines.append("## Related Git History")
                for c in rel["git_commits"]:
                    lines.append(f"- `{c['sha']}` ({c['date'][:10]}, {c['author']}): {c['subject']}")
                lines.append("")
            if rel["past_reviews"]:
                lines.append("## Related Past Reviews")
                for r in rel["past_reviews"]:
                    lines.append(f"- **{r['submission_title']}** ({r['verdict']}): {r['summary']}")
                    for f in r["findings"][:3]:
                        lines.append(f"  - [{f['severity']}] `{f['pattern_key']}` ({f['file_path']}): {f['message']}")
                lines.append("")

        text = "\n".join(lines).strip() + "\n"
        if len(text) > max_chars:
            text = text[: max_chars - 40] + "\n\n...(context truncated to budget)...\n"
        return text

    def build_json(self, sub: Submission, *, window_days: int = 30, concise: bool = False) -> str:
        return json.dumps(self.build_dict(sub, window_days=window_days, concise=concise), indent=2)
