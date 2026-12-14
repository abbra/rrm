"""Project-wide and per-topic trend analyzer aggregating all source SQLite stores."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from .models import ProjectTrend, TopicTrend
from .storage.base import utc_now_iso
from .storage.sync import StoreBundle


def _since_iso(window_days: int) -> str:
    if window_days <= 0:
        return ""
    dt = datetime.now(timezone.utc) - timedelta(days=window_days)
    return dt.replace(microsecond=0).isoformat()


class TrendAnalyzer:
    """Computes general project trends & per-topic trends across git, ML, forums, and reviews."""

    def __init__(self, bundle: StoreBundle) -> None:
        self.bundle = bundle

    def compute_and_save(self, window_days: int = 30) -> tuple[ProjectTrend, list[TopicTrend]]:
        since = _since_iso(window_days)
        now = utc_now_iso()

        commits = self.bundle.git.recent_commits(since_iso=since, limit=2000)
        messages = self.bundle.mailing_lists.recent_messages(since_iso=since, limit=2000)
        forum_items = self.bundle.forums.recent_items(since_iso=since, limit=2000)
        reviews = self.bundle.reviews.recent_reviews(since_iso=since, limit=1000)

        # Collect all topics seen across sources
        topic_commits: dict[str, list[Any]] = {}
        topic_msgs: dict[str, list[Any]] = {}
        topic_forums: dict[str, list[Any]] = {}
        topic_reviews: dict[str, list[dict[str, Any]]] = {}

        for c in commits:
            for t in c.topics or ["general"]:
                topic_commits.setdefault(t, []).append(c)
        for m in messages:
            for t in m.topics or ["general"]:
                topic_msgs.setdefault(t, []).append(m)
        for f in forum_items:
            for t in f.topics or ["general"]:
                topic_forums.setdefault(t, []).append(f)
        for r in reviews:
            for t in r.get("topics") or ["general"]:
                topic_reviews.setdefault(t, []).append(r)

        all_topics = sorted(
            set(topic_commits) | set(topic_msgs) | set(topic_forums) | set(topic_reviews)
        )

        topic_trends: list[TopicTrend] = []
        for topic in all_topics:
            t_commits = topic_commits.get(topic, [])
            t_msgs = topic_msgs.get(topic, [])
            t_forums = topic_forums.get(topic, [])
            t_revs = topic_reviews.get(topic, [])

            file_counter: Counter[str] = Counter()
            contrib_counter: Counter[str] = Counter()
            pattern_counter: Counter[str] = Counter()
            finding_count = 0

            for c in t_commits:
                for fp in c.files:
                    file_counter[fp] += 1
                contrib_counter[c.author_email or c.author_name] += 1

            for r in t_revs:
                for f in r["findings"]:
                    finding_count += 1
                    if f.pattern_key:
                        pattern_counter[f.pattern_key] += 1

            highlights: list[dict[str, Any]] = []
            for m in t_msgs[:3]:
                highlights.append(
                    {
                        "source": "mailing_list",
                        "title": m.subject,
                        "date": m.sent_at,
                        "ref": m.message_id,
                    }
                )
            for fi in t_forums[:3]:
                highlights.append(
                    {
                        "source": fi.source_kind,
                        "title": fi.title,
                        "date": fi.updated_at,
                        "ref": f"{fi.source_kind}#{fi.external_id}",
                        "status": fi.status,
                    }
                )
            for c in t_commits[:3]:
                highlights.append(
                    {
                        "source": "git",
                        "title": c.subject,
                        "date": c.authored_at,
                        "ref": c.sha[:10],
                    }
                )

            hot_files = [fp for fp, _ in file_counter.most_common(6)]
            top_contribs = [c for c, _ in contrib_counter.most_common(5)]
            common_patterns = [
                {"pattern_key": k, "count": v} for k, v in pattern_counter.most_common(5)
            ]

            summary_parts = [
                f"Topic '{topic}' ({window_days}d): {len(t_commits)} commits, "
                f"{len(t_msgs)} ML msgs, {len(t_forums)} forum/issue items, "
                f"{len(t_revs)} reviews ({finding_count} findings)."
            ]
            if hot_files:
                summary_parts.append(f"Hot files: {', '.join(hot_files[:3])}.")
            if common_patterns:
                pats = ", ".join(f"{p['pattern_key']}({p['count']})" for p in common_patterns[:3])
                summary_parts.append(f"Recurring review patterns: {pats}.")

            tt = TopicTrend(
                topic=topic,
                window_days=window_days,
                computed_at=now,
                commit_count=len(t_commits),
                ml_message_count=len(t_msgs),
                forum_item_count=len(t_forums),
                review_count=len(t_revs),
                finding_count=finding_count,
                hot_files=hot_files,
                top_contributors=top_contribs,
                common_finding_patterns=common_patterns,
                recent_highlights=highlights,
                summary=" ".join(summary_parts),
                origin_id=self.bundle.config.origin_id,
            )
            self.bundle.trends.save_topic_trend(tt)
            topic_trends.append(tt)

        # Project-level summary
        active_topics = sorted(
            [
                {
                    "topic": tt.topic,
                    "activity_score": tt.commit_count
                    + tt.ml_message_count
                    + tt.forum_item_count
                    + tt.review_count,
                    "commits": tt.commit_count,
                    "ml_messages": tt.ml_message_count,
                    "forum_items": tt.forum_item_count,
                    "reviews": tt.review_count,
                }
                for tt in topic_trends
            ],
            key=lambda x: x["activity_score"],
            reverse=True,
        )[:10]

        cat_counter: Counter[str] = Counter()
        for r in reviews:
            for f in r["findings"]:
                cat_counter[f.category] += 1
        top_categories = [
            {"category": k, "count": v} for k, v in cat_counter.most_common(6)
        ]

        recent_discussions: list[dict[str, Any]] = []
        for m in messages[:5]:
            recent_discussions.append(
                {
                    "source": f"ml:{m.list_name}",
                    "title": m.subject,
                    "date": m.sent_at,
                    "topics": m.topics,
                }
            )
        for fi in forum_items[:5]:
            recent_discussions.append(
                {
                    "source": fi.source_kind,
                    "title": fi.title,
                    "date": fi.updated_at,
                    "status": fi.status,
                    "topics": fi.topics,
                }
            )
        recent_discussions.sort(key=lambda x: x.get("date", ""), reverse=True)

        top_topic_names = ", ".join(t["topic"] for t in active_topics[:5]) or "none"
        proj_summary = (
            f"Project activity ({window_days}d): {len(commits)} commits, "
            f"{len(messages)} mailing list messages, {len(forum_items)} forum/issue items, "
            f"{len(reviews)} reviews. Most active topics: {top_topic_names}."
        )
        project_trend = ProjectTrend(
            window_days=window_days,
            computed_at=now,
            total_commits=len(commits),
            total_ml_messages=len(messages),
            total_forum_items=len(forum_items),
            total_reviews=len(reviews),
            active_topics=active_topics,
            top_finding_categories=top_categories,
            recent_discussions=recent_discussions[:8],
            summary=proj_summary,
            origin_id=self.bundle.config.origin_id,
        )
        self.bundle.trends.save_project_trend(project_trend)
        return project_trend, topic_trends
