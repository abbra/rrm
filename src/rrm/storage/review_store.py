"""SQLite store for change submissions, reviews, and findings (reviews.db)."""

from __future__ import annotations

import json
from typing import Any

from ..models import FINDING_STATUSES, ReviewFinding, ReviewRecord, Submission
from .base import SQLiteBaseStore, sanitize_fts_query, utc_now_iso


def _like_pattern(value: str) -> str:
    """Escape LIKE wildcards in a user-supplied substring filter."""
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped.lower()}%"


class ReviewStore(SQLiteBaseStore):
    db_type = "reviews"

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS submissions (
                submission_id TEXT PRIMARY KEY,
                source_kind TEXT NOT NULL,
                title TEXT NOT NULL,
                author_name TEXT NOT NULL,
                author_email TEXT NOT NULL,
                created_at TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                diff_text TEXT NOT NULL DEFAULT '',
                files_json TEXT NOT NULL DEFAULT '[]',
                topics_json TEXT NOT NULL DEFAULT '[]',
                url TEXT NOT NULL DEFAULT '',
                base_ref TEXT NOT NULL DEFAULT '',
                head_ref TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                origin_id TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS submission_topics (
                submission_id TEXT NOT NULL,
                topic TEXT NOT NULL,
                PRIMARY KEY (submission_id, topic),
                FOREIGN KEY (submission_id) REFERENCES submissions(submission_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS reviews (
                review_id TEXT PRIMARY KEY,
                submission_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                model TEXT NOT NULL,
                mode TEXT NOT NULL,
                summary TEXT NOT NULL,
                verdict TEXT NOT NULL,
                contributor_observations_json TEXT NOT NULL DEFAULT '[]',
                raw_response TEXT NOT NULL DEFAULT '',
                origin_id TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT '',
                FOREIGN KEY (submission_id) REFERENCES submissions(submission_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS findings (
                finding_id TEXT PRIMARY KEY,
                submission_id TEXT NOT NULL,
                review_id TEXT NOT NULL,
                severity TEXT NOT NULL,
                category TEXT NOT NULL,
                pattern_key TEXT NOT NULL,
                file_path TEXT NOT NULL DEFAULT '',
                line INTEGER,
                message TEXT NOT NULL,
                suggestion TEXT NOT NULL DEFAULT '',
                evidence_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'open',
                origin_id TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT '',
                FOREIGN KEY (submission_id) REFERENCES submissions(submission_id) ON DELETE CASCADE,
                FOREIGN KEY (review_id) REFERENCES reviews(review_id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_sub_author_email ON submissions(author_email);
            CREATE INDEX IF NOT EXISTS idx_sub_created_at ON submissions(created_at);
            CREATE INDEX IF NOT EXISTS idx_reviews_sub ON reviews(submission_id);
            CREATE INDEX IF NOT EXISTS idx_findings_sub ON findings(submission_id);
            CREATE INDEX IF NOT EXISTS idx_findings_pattern ON findings(pattern_key);
            CREATE INDEX IF NOT EXISTS idx_findings_file ON findings(file_path);

            CREATE VIRTUAL TABLE IF NOT EXISTS reviews_fts USING fts5(
                review_id UNINDEXED,
                submission_id UNINDEXED,
                title,
                summary,
                findings_text,
                files_text,
                topics_text
            );
            """
        )

    def upsert_submission(self, sub: Submission) -> None:
        now = utc_now_iso()
        origin = sub.origin_id or self.origin_id
        self.conn.execute(
            """
            INSERT INTO submissions(
                submission_id, source_kind, title, author_name, author_email,
                created_at, description, diff_text, files_json, topics_json,
                url, base_ref, head_ref, metadata_json, origin_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(submission_id) DO UPDATE SET
                title=excluded.title,
                author_name=excluded.author_name,
                author_email=excluded.author_email,
                description=excluded.description,
                diff_text=excluded.diff_text,
                files_json=excluded.files_json,
                topics_json=excluded.topics_json,
                url=excluded.url,
                base_ref=excluded.base_ref,
                head_ref=excluded.head_ref,
                metadata_json=excluded.metadata_json,
                origin_id=excluded.origin_id,
                updated_at=excluded.updated_at
            """,
            (
                sub.submission_id,
                sub.source_kind,
                sub.title,
                sub.author_name,
                sub.author_email.lower(),
                sub.created_at,
                sub.description,
                sub.diff_text,
                json.dumps(sub.files_changed),
                json.dumps(sub.topics),
                sub.url,
                sub.base_ref,
                sub.head_ref,
                json.dumps(sub.metadata),
                origin,
                now,
            ),
        )
        self.conn.execute("DELETE FROM submission_topics WHERE submission_id = ?", (sub.submission_id,))
        self.conn.executemany(
            "INSERT OR IGNORE INTO submission_topics(submission_id, topic) VALUES (?, ?)",
            [(sub.submission_id, t) for t in sub.topics],
        )
        self.touch_updated()
        self.conn.commit()

    def has_review_for_submission(self, submission_id: str) -> bool:
        """True when a review is already persisted for this submission (re-review guard)."""
        row = self.conn.execute(
            "SELECT 1 FROM reviews WHERE submission_id = ? LIMIT 1",
            (submission_id,),
        ).fetchone()
        return row is not None

    def save_review(self, sub: Submission, review: ReviewRecord) -> None:
        self.upsert_submission(sub)
        now = utc_now_iso()
        origin = review.origin_id or self.origin_id
        self.conn.execute(
            """
            INSERT INTO reviews(
                review_id, submission_id, created_at, model, mode, summary, verdict,
                contributor_observations_json, raw_response, origin_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(review_id) DO UPDATE SET
                model=excluded.model,
                mode=excluded.mode,
                summary=excluded.summary,
                verdict=excluded.verdict,
                contributor_observations_json=excluded.contributor_observations_json,
                raw_response=excluded.raw_response,
                origin_id=excluded.origin_id,
                updated_at=excluded.updated_at
            """,
            (
                review.review_id,
                review.submission_id,
                review.created_at,
                review.model,
                review.mode,
                review.summary,
                review.verdict,
                json.dumps(review.contributor_observations),
                review.raw_response,
                origin,
                now,
            ),
        )
        for f in review.findings:
            self.conn.execute(
                """
                INSERT INTO findings(
                    finding_id, submission_id, review_id, severity, category,
                    pattern_key, file_path, line, message, suggestion,
                    evidence_json, status, origin_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(finding_id) DO UPDATE SET
                    severity=excluded.severity,
                    category=excluded.category,
                    pattern_key=excluded.pattern_key,
                    file_path=excluded.file_path,
                    line=excluded.line,
                    message=excluded.message,
                    suggestion=excluded.suggestion,
                    evidence_json=excluded.evidence_json,
                    status=excluded.status,
                    origin_id=excluded.origin_id,
                    updated_at=excluded.updated_at
                """,
                (
                    f.finding_id,
                    f.submission_id,
                    f.review_id,
                    f.severity,
                    f.category,
                    f.pattern_key,
                    f.file_path,
                    f.line,
                    f.message,
                    f.suggestion,
                    json.dumps(f.evidence_refs),
                    f.status,
                    f.origin_id or origin,
                    now,
                ),
            )
        findings_text = "\n".join(
            f"{f.pattern_key} {f.category} {f.file_path} {f.message} {f.suggestion}"
            for f in review.findings
        )
        self.conn.execute("DELETE FROM reviews_fts WHERE review_id = ?", (review.review_id,))
        self.conn.execute(
            "INSERT INTO reviews_fts(review_id, submission_id, title, summary, findings_text, files_text, topics_text) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                review.review_id,
                sub.submission_id,
                sub.title,
                review.summary,
                findings_text,
                " ".join(sub.files_changed),
                " ".join(sub.topics),
            ),
        )
        self.touch_updated()
        self.conn.commit()

    def set_finding_status(self, finding_id: str, status: str) -> None:
        if status not in FINDING_STATUSES:
            raise ValueError(f"unknown finding status: {status}")
        self.conn.execute("UPDATE findings SET status = ? WHERE finding_id = ?", (status, finding_id))
        self.conn.commit()

    def count_reviews(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0])

    def count_findings(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM findings").fetchone()[0])

    def _findings_for_review(self, review_id: str) -> list[ReviewFinding]:
        rows = self.conn.execute(
            "SELECT * FROM findings WHERE review_id = ? ORDER BY severity, file_path",
            (review_id,),
        ).fetchall()
        return [
            ReviewFinding(
                finding_id=r["finding_id"],
                submission_id=r["submission_id"],
                review_id=r["review_id"],
                severity=r["severity"],
                category=r["category"],
                pattern_key=r["pattern_key"],
                file_path=r["file_path"],
                line=r["line"],
                message=r["message"],
                suggestion=r["suggestion"],
                evidence_refs=json.loads(r["evidence_json"]),
                status=r["status"],
                origin_id=r["origin_id"],
            )
            for r in rows
        ]

    def recent_reviews(
        self,
        *,
        since_iso: str = "",
        topic: str = "",
        author: str = "",
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT DISTINCT r.*, s.title AS submission_title, s.author_name, s.author_email, "
            "s.files_json, s.topics_json "
            "FROM reviews r JOIN submissions s ON s.submission_id = r.submission_id"
        )
        joins: list[str] = []
        where: list[str] = []
        params: list[Any] = []
        if topic:
            joins.append("JOIN submission_topics st ON st.submission_id = s.submission_id")
            where.append("st.topic = ?")
            params.append(topic.lower())
        if author:
            where.append("(LOWER(s.author_email) = ? OR LOWER(s.author_name) LIKE ? ESCAPE '\\')")
            params.extend([author.lower(), _like_pattern(author)])
        if since_iso:
            where.append("r.created_at >= ?")
            params.append(since_iso)
        if joins:
            sql += " " + " ".join(joins)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY r.created_at DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "review_id": r["review_id"],
                    "submission_id": r["submission_id"],
                    "submission_title": r["submission_title"],
                    "author_name": r["author_name"],
                    "author_email": r["author_email"],
                    "created_at": r["created_at"],
                    "model": r["model"],
                    "mode": r["mode"],
                    "verdict": r["verdict"],
                    "summary": r["summary"],
                    "files": json.loads(r["files_json"]),
                    "topics": json.loads(r["topics_json"]),
                    "findings": self._findings_for_review(r["review_id"]),
                }
            )
        return out

    def search(
        self,
        query: str,
        *,
        author: str = "",
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        fts_q = sanitize_fts_query(query)
        if not fts_q:
            return self.recent_reviews(author=author, limit=limit)
        sql = (
            "SELECT r.*, s.title AS submission_title, s.author_name, s.author_email, "
            "s.files_json, s.topics_json "
            "FROM reviews_fts f "
            "JOIN reviews r ON r.review_id = f.review_id "
            "JOIN submissions s ON s.submission_id = r.submission_id "
            "WHERE reviews_fts MATCH ? "
        )
        params: list[Any] = [fts_q]
        if author:
            sql += "AND (LOWER(s.author_email) = ? OR LOWER(s.author_name) LIKE ? ESCAPE '\\') "
            params.extend([author.lower(), _like_pattern(author)])
        sql += "ORDER BY bm25(reviews_fts), r.created_at DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "review_id": r["review_id"],
                    "submission_id": r["submission_id"],
                    "submission_title": r["submission_title"],
                    "author_name": r["author_name"],
                    "author_email": r["author_email"],
                    "created_at": r["created_at"],
                    "model": r["model"],
                    "mode": r["mode"],
                    "verdict": r["verdict"],
                    "summary": r["summary"],
                    "files": json.loads(r["files_json"]),
                    "topics": json.loads(r["topics_json"]),
                    "findings": self._findings_for_review(r["review_id"]),
                }
            )
        return out
