"""SQLite store for general project & per-topic trend snapshots (trends.db)."""

from __future__ import annotations

import json
from typing import Any

from ..models import ProjectTrend, TopicTrend
from .base import SQLiteBaseStore, sanitize_fts_query, utc_now_iso


class TrendStore(SQLiteBaseStore):
    db_type = "trends"

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS project_trends (
                window_days INTEGER PRIMARY KEY,
                computed_at TEXT NOT NULL,
                total_commits INTEGER NOT NULL DEFAULT 0,
                total_ml_messages INTEGER NOT NULL DEFAULT 0,
                total_forum_items INTEGER NOT NULL DEFAULT 0,
                total_reviews INTEGER NOT NULL DEFAULT 0,
                active_topics_json TEXT NOT NULL DEFAULT '[]',
                top_finding_categories_json TEXT NOT NULL DEFAULT '[]',
                recent_discussions_json TEXT NOT NULL DEFAULT '[]',
                summary TEXT NOT NULL DEFAULT '',
                origin_id TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS topic_trends (
                topic TEXT NOT NULL,
                window_days INTEGER NOT NULL,
                computed_at TEXT NOT NULL,
                commit_count INTEGER NOT NULL DEFAULT 0,
                ml_message_count INTEGER NOT NULL DEFAULT 0,
                forum_item_count INTEGER NOT NULL DEFAULT 0,
                review_count INTEGER NOT NULL DEFAULT 0,
                finding_count INTEGER NOT NULL DEFAULT 0,
                hot_files_json TEXT NOT NULL DEFAULT '[]',
                top_contributors_json TEXT NOT NULL DEFAULT '[]',
                common_finding_patterns_json TEXT NOT NULL DEFAULT '[]',
                recent_highlights_json TEXT NOT NULL DEFAULT '[]',
                summary TEXT NOT NULL DEFAULT '',
                origin_id TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (topic, window_days)
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS trends_fts USING fts5(
                topic UNINDEXED,
                window_days UNINDEXED,
                summary,
                hot_files_text,
                highlights_text
            );
            """
        )

    def save_project_trend(self, trend: ProjectTrend) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO project_trends(
                window_days, computed_at, total_commits, total_ml_messages,
                total_forum_items, total_reviews, active_topics_json,
                top_finding_categories_json, recent_discussions_json,
                summary, origin_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(window_days) DO UPDATE SET
                computed_at=excluded.computed_at,
                total_commits=excluded.total_commits,
                total_ml_messages=excluded.total_ml_messages,
                total_forum_items=excluded.total_forum_items,
                total_reviews=excluded.total_reviews,
                active_topics_json=excluded.active_topics_json,
                top_finding_categories_json=excluded.top_finding_categories_json,
                recent_discussions_json=excluded.recent_discussions_json,
                summary=excluded.summary,
                origin_id=excluded.origin_id,
                updated_at=excluded.updated_at
            """,
            (
                trend.window_days,
                trend.computed_at,
                trend.total_commits,
                trend.total_ml_messages,
                trend.total_forum_items,
                trend.total_reviews,
                json.dumps(trend.active_topics),
                json.dumps(trend.top_finding_categories),
                json.dumps(trend.recent_discussions),
                trend.summary,
                trend.origin_id or self.origin_id,
                now,
            ),
        )
        self.touch_updated()
        self.conn.commit()

    def save_topic_trend(self, trend: TopicTrend) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO topic_trends(
                topic, window_days, computed_at, commit_count, ml_message_count,
                forum_item_count, review_count, finding_count, hot_files_json,
                top_contributors_json, common_finding_patterns_json,
                recent_highlights_json, summary, origin_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(topic, window_days) DO UPDATE SET
                computed_at=excluded.computed_at,
                commit_count=excluded.commit_count,
                ml_message_count=excluded.ml_message_count,
                forum_item_count=excluded.forum_item_count,
                review_count=excluded.review_count,
                finding_count=excluded.finding_count,
                hot_files_json=excluded.hot_files_json,
                top_contributors_json=excluded.top_contributors_json,
                common_finding_patterns_json=excluded.common_finding_patterns_json,
                recent_highlights_json=excluded.recent_highlights_json,
                summary=excluded.summary,
                origin_id=excluded.origin_id,
                updated_at=excluded.updated_at
            """,
            (
                trend.topic,
                trend.window_days,
                trend.computed_at,
                trend.commit_count,
                trend.ml_message_count,
                trend.forum_item_count,
                trend.review_count,
                trend.finding_count,
                json.dumps(trend.hot_files),
                json.dumps(trend.top_contributors),
                json.dumps(trend.common_finding_patterns),
                json.dumps(trend.recent_highlights),
                trend.summary,
                trend.origin_id or self.origin_id,
                now,
            ),
        )
        self.conn.execute(
            "DELETE FROM trends_fts WHERE topic = ? AND window_days = ?",
            (trend.topic, str(trend.window_days)),
        )
        highlights_text = " ".join(str(h.get("title", "")) for h in trend.recent_highlights)
        self.conn.execute(
            "INSERT INTO trends_fts(topic, window_days, summary, hot_files_text, highlights_text) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                trend.topic,
                str(trend.window_days),
                trend.summary,
                " ".join(trend.hot_files),
                highlights_text,
            ),
        )
        self.touch_updated()
        self.conn.commit()

    def get_project_trend(self, window_days: int = 30) -> ProjectTrend | None:
        row = self.conn.execute(
            "SELECT * FROM project_trends WHERE window_days = ?",
            (window_days,),
        ).fetchone()
        if not row:
            return None
        return ProjectTrend(
            window_days=row["window_days"],
            computed_at=row["computed_at"],
            total_commits=row["total_commits"],
            total_ml_messages=row["total_ml_messages"],
            total_forum_items=row["total_forum_items"],
            total_reviews=row["total_reviews"],
            active_topics=json.loads(row["active_topics_json"]),
            top_finding_categories=json.loads(row["top_finding_categories_json"]),
            recent_discussions=json.loads(row["recent_discussions_json"]),
            summary=row["summary"],
            origin_id=row["origin_id"],
        )

    def _row_to_topic_trend(self, row: Any) -> TopicTrend:
        return TopicTrend(
            topic=row["topic"],
            window_days=row["window_days"],
            computed_at=row["computed_at"],
            commit_count=row["commit_count"],
            ml_message_count=row["ml_message_count"],
            forum_item_count=row["forum_item_count"],
            review_count=row["review_count"],
            finding_count=row["finding_count"],
            hot_files=json.loads(row["hot_files_json"]),
            top_contributors=json.loads(row["top_contributors_json"]),
            common_finding_patterns=json.loads(row["common_finding_patterns_json"]),
            recent_highlights=json.loads(row["recent_highlights_json"]),
            summary=row["summary"],
            origin_id=row["origin_id"],
        )

    def get_topic_trend(self, topic: str, window_days: int = 30) -> TopicTrend | None:
        row = self.conn.execute(
            "SELECT * FROM topic_trends WHERE topic = ? AND window_days = ?",
            (topic.lower(), window_days),
        ).fetchone()
        return self._row_to_topic_trend(row) if row else None

    def list_topic_trends(self, window_days: int = 30, limit: int = 20) -> list[TopicTrend]:
        rows = self.conn.execute(
            """
            SELECT * FROM topic_trends
            WHERE window_days = ?
            ORDER BY (commit_count + ml_message_count + forum_item_count + review_count) DESC
            LIMIT ?
            """,
            (window_days, limit),
        ).fetchall()
        return [self._row_to_topic_trend(r) for r in rows]

    def search_topics(self, query: str, window_days: int = 30, limit: int = 5) -> list[TopicTrend]:
        fts_q = sanitize_fts_query(query)
        if not fts_q:
            return self.list_topic_trends(window_days=window_days, limit=limit)
        rows = self.conn.execute(
            """
            SELECT t.* FROM trends_fts f
            JOIN topic_trends t ON t.topic = f.topic AND CAST(t.window_days AS TEXT) = f.window_days
            WHERE trends_fts MATCH ? AND t.window_days = ?
            ORDER BY bm25(trends_fts)
            LIMIT ?
            """,
            (fts_q, window_days, limit),
        ).fetchall()
        return [self._row_to_topic_trend(r) for r in rows]
