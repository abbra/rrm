"""SQLite store for mailing list archives (mailing_lists.db)."""

from __future__ import annotations

import json
from typing import Any

from ..models import MailingListMessage
from .base import SQLiteBaseStore, sanitize_fts_query, utc_now_iso


class MailingListStore(SQLiteBaseStore):
    db_type = "mailing_lists"

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS messages (
                message_id TEXT PRIMARY KEY,
                list_name TEXT NOT NULL,
                subject TEXT NOT NULL,
                sender_name TEXT NOT NULL,
                sender_email TEXT NOT NULL,
                sent_at TEXT NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                in_reply_to TEXT NOT NULL DEFAULT '',
                thread_id TEXT NOT NULL DEFAULT '',
                references_json TEXT NOT NULL DEFAULT '[]',
                topics_json TEXT NOT NULL DEFAULT '[]',
                origin_id TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS message_topics (
                message_id TEXT NOT NULL,
                topic TEXT NOT NULL,
                PRIMARY KEY (message_id, topic),
                FOREIGN KEY (message_id) REFERENCES messages(message_id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_ml_sent_at ON messages(sent_at);
            CREATE INDEX IF NOT EXISTS idx_ml_list_name ON messages(list_name);
            CREATE INDEX IF NOT EXISTS idx_ml_thread_id ON messages(thread_id);
            CREATE INDEX IF NOT EXISTS idx_ml_topics_topic ON message_topics(topic);

            CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                message_id UNINDEXED,
                list_name,
                subject,
                body,
                topics_text
            );
            """
        )

    def upsert_message(self, msg: MailingListMessage) -> None:
        now = utc_now_iso()
        origin = msg.origin_id or self.origin_id
        thread_id = msg.thread_id or msg.in_reply_to or msg.message_id
        self.conn.execute(
            """
            INSERT INTO messages(
                message_id, list_name, subject, sender_name, sender_email, sent_at,
                body, in_reply_to, thread_id, references_json, topics_json, origin_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                list_name=excluded.list_name,
                subject=excluded.subject,
                sender_name=excluded.sender_name,
                sender_email=excluded.sender_email,
                sent_at=excluded.sent_at,
                body=excluded.body,
                in_reply_to=excluded.in_reply_to,
                thread_id=excluded.thread_id,
                references_json=excluded.references_json,
                topics_json=excluded.topics_json,
                origin_id=excluded.origin_id,
                updated_at=excluded.updated_at
            """,
            (
                msg.message_id,
                msg.list_name,
                msg.subject,
                msg.sender_name,
                msg.sender_email.lower(),
                msg.sent_at,
                msg.body,
                msg.in_reply_to,
                thread_id,
                json.dumps(msg.references),
                json.dumps(msg.topics),
                origin,
                now,
            ),
        )
        self.conn.execute("DELETE FROM message_topics WHERE message_id = ?", (msg.message_id,))
        self.conn.executemany(
            "INSERT OR IGNORE INTO message_topics(message_id, topic) VALUES (?, ?)",
            [(msg.message_id, t) for t in msg.topics],
        )
        self.conn.execute("DELETE FROM messages_fts WHERE message_id = ?", (msg.message_id,))
        self.conn.execute(
            "INSERT INTO messages_fts(message_id, list_name, subject, body, topics_text) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                msg.message_id,
                msg.list_name,
                msg.subject,
                msg.body,
                " ".join(msg.topics),
            ),
        )

    def upsert_many(self, messages: list[MailingListMessage]) -> int:
        for m in messages:
            self.upsert_message(m)
        self.touch_updated()
        self.conn.commit()
        return len(messages)

    def _row_to_msg(self, row: Any) -> MailingListMessage:
        return MailingListMessage(
            message_id=row["message_id"],
            list_name=row["list_name"],
            subject=row["subject"],
            sender_name=row["sender_name"],
            sender_email=row["sender_email"],
            sent_at=row["sent_at"],
            body=row["body"],
            in_reply_to=row["in_reply_to"],
            thread_id=row["thread_id"],
            references=json.loads(row["references_json"]),
            topics=json.loads(row["topics_json"]),
            origin_id=row["origin_id"],
        )

    def count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])

    def recent_messages(
        self,
        *,
        since_iso: str = "",
        topic: str = "",
        list_name: str = "",
        limit: int = 20,
    ) -> list[MailingListMessage]:
        sql = "SELECT DISTINCT m.* FROM messages m"
        joins: list[str] = []
        where: list[str] = []
        params: list[Any] = []
        if topic:
            joins.append("JOIN message_topics mt ON mt.message_id = m.message_id")
            where.append("mt.topic = ?")
            params.append(topic.lower())
        if list_name:
            where.append("m.list_name = ?")
            params.append(list_name)
        if since_iso:
            where.append("m.sent_at >= ?")
            params.append(since_iso)
        if joins:
            sql += " " + " ".join(joins)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY m.sent_at DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(sql, params).fetchall()
        return [self._row_to_msg(r) for r in rows]

    def search(
        self,
        query: str,
        *,
        list_name: str = "",
        limit: int = 10,
    ) -> list[MailingListMessage]:
        fts_q = sanitize_fts_query(query)
        if not fts_q:
            return self.recent_messages(list_name=list_name, limit=limit)
        sql = (
            "SELECT m.* FROM messages_fts f "
            "JOIN messages m ON m.message_id = f.message_id "
            "WHERE messages_fts MATCH ? "
        )
        params: list[Any] = [fts_q]
        if list_name:
            sql += "AND m.list_name = ? "
            params.append(list_name)
        sql += "ORDER BY bm25(messages_fts), m.sent_at DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(sql, params).fetchall()
        return [self._row_to_msg(r) for r in rows]
