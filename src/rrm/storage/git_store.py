"""SQLite store for Git commit history (git.db)."""

from __future__ import annotations

import json
from typing import Any

from ..models import CommitRecord
from .base import SQLiteBaseStore, sanitize_fts_query, utc_now_iso


class GitStore(SQLiteBaseStore):
    db_type = "git"

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS commits (
                sha TEXT PRIMARY KEY,
                author_name TEXT NOT NULL,
                author_email TEXT NOT NULL,
                authored_at TEXT NOT NULL,
                subject TEXT NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                files_json TEXT NOT NULL DEFAULT '[]',
                insertions INTEGER NOT NULL DEFAULT 0,
                deletions INTEGER NOT NULL DEFAULT 0,
                topics_json TEXT NOT NULL DEFAULT '[]',
                branch TEXT NOT NULL DEFAULT '',
                origin_id TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS commit_files (
                sha TEXT NOT NULL,
                file_path TEXT NOT NULL,
                PRIMARY KEY (sha, file_path),
                FOREIGN KEY (sha) REFERENCES commits(sha) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS commit_topics (
                sha TEXT NOT NULL,
                topic TEXT NOT NULL,
                PRIMARY KEY (sha, topic),
                FOREIGN KEY (sha) REFERENCES commits(sha) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_commits_authored_at ON commits(authored_at);
            CREATE INDEX IF NOT EXISTS idx_commits_author_email ON commits(author_email);
            CREATE INDEX IF NOT EXISTS idx_commit_files_path ON commit_files(file_path);
            CREATE INDEX IF NOT EXISTS idx_commit_topics_topic ON commit_topics(topic);

            CREATE VIRTUAL TABLE IF NOT EXISTS commits_fts USING fts5(
                sha UNINDEXED,
                subject,
                body,
                files_text,
                topics_text
            );
            """
        )

    def upsert_commit(self, commit: CommitRecord) -> None:
        now = utc_now_iso()
        origin = commit.origin_id or self.origin_id
        self.conn.execute(
            """
            INSERT INTO commits(
                sha, author_name, author_email, authored_at, subject, body,
                files_json, insertions, deletions, topics_json, branch, origin_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sha) DO UPDATE SET
                author_name=excluded.author_name,
                author_email=excluded.author_email,
                authored_at=excluded.authored_at,
                subject=excluded.subject,
                body=excluded.body,
                files_json=excluded.files_json,
                insertions=excluded.insertions,
                deletions=excluded.deletions,
                topics_json=excluded.topics_json,
                branch=excluded.branch,
                origin_id=excluded.origin_id,
                updated_at=excluded.updated_at
            """,
            (
                commit.sha,
                commit.author_name,
                commit.author_email.lower(),
                commit.authored_at,
                commit.subject,
                commit.body,
                json.dumps(commit.files),
                commit.insertions,
                commit.deletions,
                json.dumps(commit.topics),
                commit.branch,
                origin,
                now,
            ),
        )
        self.conn.execute("DELETE FROM commit_files WHERE sha = ?", (commit.sha,))
        self.conn.executemany(
            "INSERT OR IGNORE INTO commit_files(sha, file_path) VALUES (?, ?)",
            [(commit.sha, f) for f in commit.files],
        )
        self.conn.execute("DELETE FROM commit_topics WHERE sha = ?", (commit.sha,))
        self.conn.executemany(
            "INSERT OR IGNORE INTO commit_topics(sha, topic) VALUES (?, ?)",
            [(commit.sha, t) for t in commit.topics],
        )
        self.conn.execute("DELETE FROM commits_fts WHERE sha = ?", (commit.sha,))
        self.conn.execute(
            "INSERT INTO commits_fts(sha, subject, body, files_text, topics_text) VALUES (?, ?, ?, ?, ?)",
            (
                commit.sha,
                commit.subject,
                commit.body,
                " ".join(commit.files),
                " ".join(commit.topics),
            ),
        )

    def upsert_many(self, commits: list[CommitRecord]) -> int:
        for c in commits:
            self.upsert_commit(c)
        self.touch_updated()
        self.conn.commit()
        return len(commits)

    def _row_to_commit(self, row: Any) -> CommitRecord:
        return CommitRecord(
            sha=row["sha"],
            author_name=row["author_name"],
            author_email=row["author_email"],
            authored_at=row["authored_at"],
            subject=row["subject"],
            body=row["body"],
            files=json.loads(row["files_json"]),
            insertions=row["insertions"],
            deletions=row["deletions"],
            topics=json.loads(row["topics_json"]),
            branch=row["branch"],
            origin_id=row["origin_id"],
        )

    def count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM commits").fetchone()[0])

    def recent_commits(
        self,
        *,
        since_iso: str = "",
        topic: str = "",
        path_prefix: str = "",
        limit: int = 20,
    ) -> list[CommitRecord]:
        sql = "SELECT DISTINCT c.* FROM commits c"
        joins: list[str] = []
        where: list[str] = []
        params: list[Any] = []
        if topic:
            joins.append("JOIN commit_topics ct ON ct.sha = c.sha")
            where.append("ct.topic = ?")
            params.append(topic.lower())
        if path_prefix:
            joins.append("JOIN commit_files cf ON cf.sha = c.sha")
            where.append("cf.file_path LIKE ?")
            params.append(f"{path_prefix.lstrip('./')}%")
        if since_iso:
            where.append("c.authored_at >= ?")
            params.append(since_iso)
        if joins:
            sql += " " + " ".join(joins)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY c.authored_at DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(sql, params).fetchall()
        return [self._row_to_commit(r) for r in rows]

    def search(
        self,
        query: str,
        *,
        path_prefix: str = "",
        limit: int = 10,
    ) -> list[CommitRecord]:
        fts_q = sanitize_fts_query(query)
        if not fts_q:
            return self.recent_commits(path_prefix=path_prefix, limit=limit)
        sql = (
            "SELECT DISTINCT c.* FROM commits_fts f "
            "JOIN commits c ON c.sha = f.sha "
        )
        params: list[Any] = []
        if path_prefix:
            sql += "JOIN commit_files cf ON cf.sha = c.sha "
        sql += "WHERE commits_fts MATCH ? "
        params.append(fts_q)
        if path_prefix:
            sql += "AND cf.file_path LIKE ? "
            params.append(f"{path_prefix.lstrip('./')}%")
        sql += "ORDER BY bm25(commits_fts), c.authored_at DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(sql, params).fetchall()
        return [self._row_to_commit(r) for r in rows]

    def file_history(self, file_path: str, limit: int = 15) -> list[CommitRecord]:
        rows = self.conn.execute(
            """
            SELECT c.* FROM commits c
            JOIN commit_files cf ON cf.sha = c.sha
            WHERE cf.file_path = ?
            ORDER BY c.authored_at DESC
            LIMIT ?
            """,
            (file_path.lstrip("./"), limit),
        ).fetchall()
        return [self._row_to_commit(r) for r in rows]
