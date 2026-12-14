"""SQLite store for forums and issue trackers (forums.db)."""

from __future__ import annotations

import json
from typing import Any

from ..models import ForumItem, ForumPost
from .base import SQLiteBaseStore, sanitize_fts_query, utc_now_iso


class ForumStore(SQLiteBaseStore):
    db_type = "forums"

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS forum_items (
                item_key TEXT PRIMARY KEY,
                source_kind TEXT NOT NULL,
                external_id TEXT NOT NULL,
                title TEXT NOT NULL,
                author TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                url TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL DEFAULT '',
                labels_json TEXT NOT NULL DEFAULT '[]',
                topics_json TEXT NOT NULL DEFAULT '[]',
                posts_json TEXT NOT NULL DEFAULT '[]',
                origin_id TEXT NOT NULL DEFAULT '',
                synced_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS forum_topics (
                item_key TEXT NOT NULL,
                topic TEXT NOT NULL,
                PRIMARY KEY (item_key, topic),
                FOREIGN KEY (item_key) REFERENCES forum_items(item_key) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_forum_source ON forum_items(source_kind);
            CREATE INDEX IF NOT EXISTS idx_forum_updated ON forum_items(updated_at);
            CREATE INDEX IF NOT EXISTS idx_forum_topics_topic ON forum_topics(topic);

            CREATE VIRTUAL TABLE IF NOT EXISTS forum_fts USING fts5(
                item_key UNINDEXED,
                source_kind,
                title,
                body,
                posts_text,
                topics_text
            );
            """
        )

    @staticmethod
    def make_key(source_kind: str, external_id: str) -> str:
        return f"{source_kind}:{external_id}"

    def upsert_item(self, item: ForumItem) -> None:
        now = utc_now_iso()
        origin = item.origin_id or self.origin_id
        key = self.make_key(item.source_kind, item.external_id)
        posts_payload = [
            {
                "post_id": p.post_id,
                "author": p.author,
                "created_at": p.created_at,
                "body": p.body,
            }
            for p in item.posts
        ]
        posts_text = "\n".join(p.body for p in item.posts)
        self.conn.execute(
            """
            INSERT INTO forum_items(
                item_key, source_kind, external_id, title, author, status,
                created_at, updated_at, url, body, labels_json, topics_json,
                posts_json, origin_id, synced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_key) DO UPDATE SET
                title=excluded.title,
                author=excluded.author,
                status=excluded.status,
                created_at=excluded.created_at,
                updated_at=excluded.updated_at,
                url=excluded.url,
                body=excluded.body,
                labels_json=excluded.labels_json,
                topics_json=excluded.topics_json,
                posts_json=excluded.posts_json,
                origin_id=excluded.origin_id,
                synced_at=excluded.synced_at
            """,
            (
                key,
                item.source_kind,
                item.external_id,
                item.title,
                item.author,
                item.status,
                item.created_at,
                item.updated_at,
                item.url,
                item.body,
                json.dumps(item.labels),
                json.dumps(item.topics),
                json.dumps(posts_payload),
                origin,
                now,
            ),
        )
        self.conn.execute("DELETE FROM forum_topics WHERE item_key = ?", (key,))
        self.conn.executemany(
            "INSERT OR IGNORE INTO forum_topics(item_key, topic) VALUES (?, ?)",
            [(key, t) for t in item.topics],
        )
        self.conn.execute("DELETE FROM forum_fts WHERE item_key = ?", (key,))
        self.conn.execute(
            "INSERT INTO forum_fts(item_key, source_kind, title, body, posts_text, topics_text) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                key,
                item.source_kind,
                item.title,
                item.body,
                posts_text,
                " ".join(item.topics),
            ),
        )

    def upsert_many(self, items: list[ForumItem]) -> int:
        for item in items:
            self.upsert_item(item)
        self.touch_updated()
        self.conn.commit()
        return len(items)

    def _row_to_item(self, row: Any) -> ForumItem:
        posts = [
            ForumPost(
                post_id=str(p.get("post_id", "")),
                author=str(p.get("author", "")),
                created_at=str(p.get("created_at", "")),
                body=str(p.get("body", "")),
            )
            for p in json.loads(row["posts_json"])
        ]
        return ForumItem(
            source_kind=row["source_kind"],
            external_id=row["external_id"],
            title=row["title"],
            author=row["author"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            url=row["url"],
            body=row["body"],
            labels=json.loads(row["labels_json"]),
            topics=json.loads(row["topics_json"]),
            posts=posts,
            origin_id=row["origin_id"],
        )

    def count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM forum_items").fetchone()[0])

    def recent_items(
        self,
        *,
        since_iso: str = "",
        topic: str = "",
        source_kind: str = "",
        limit: int = 20,
    ) -> list[ForumItem]:
        sql = "SELECT DISTINCT f.* FROM forum_items f"
        joins: list[str] = []
        where: list[str] = []
        params: list[Any] = []
        if topic:
            joins.append("JOIN forum_topics ft ON ft.item_key = f.item_key")
            where.append("ft.topic = ?")
            params.append(topic.lower())
        if source_kind:
            where.append("f.source_kind = ?")
            params.append(source_kind)
        if since_iso:
            where.append("f.updated_at >= ?")
            params.append(since_iso)
        if joins:
            sql += " " + " ".join(joins)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY f.updated_at DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(sql, params).fetchall()
        return [self._row_to_item(r) for r in rows]

    def get_by_external_ids(
        self,
        external_ids: list[str],
        *,
        source_kind: str = "",
    ) -> list[ForumItem]:
        """Directly look up forum/issue items by external ID (for cross-forge issue references)."""
        clean_ids = [str(i).strip().lstrip("#") for i in external_ids if str(i).strip()]
        if not clean_ids:
            return []
        placeholders = ",".join("?" for _ in clean_ids)
        sql = f"SELECT * FROM forum_items WHERE external_id IN ({placeholders})"
        params: list[Any] = list(clean_ids)
        if source_kind:
            sql += " AND source_kind = ?"
            params.append(source_kind)
        sql += " ORDER BY updated_at DESC"
        rows = self.conn.execute(sql, params).fetchall()
        return [self._row_to_item(r) for r in rows]

    def search(
        self,
        query: str,
        *,
        source_kind: str = "",
        limit: int = 10,
    ) -> list[ForumItem]:
        fts_q = sanitize_fts_query(query)
        if not fts_q:
            return self.recent_items(source_kind=source_kind, limit=limit)
        sql = (
            "SELECT i.* FROM forum_fts f "
            "JOIN forum_items i ON i.item_key = f.item_key "
            "WHERE forum_fts MATCH ? "
        )
        params: list[Any] = [fts_q]
        if source_kind:
            sql += "AND i.source_kind = ? "
            params.append(source_kind)
        sql += "ORDER BY bm25(forum_fts), i.updated_at DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(sql, params).fetchall()
        return [self._row_to_item(r) for r in rows]
