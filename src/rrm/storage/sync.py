"""Store bundle and federated SQLite database merge/sync utilities."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from ..config import RRMConfig
from ..models import (
    CommitRecord,
    ContributorNote,
    ForumItem,
    ForumPost,
    MailingListMessage,
    ProjectTrend,
    ReviewFinding,
    ReviewRecord,
    Submission,
    TopicTrend,
)
from .base import SQLiteBaseStore, utc_now_iso
from .contrib_store import ContributorStore
from .forum_store import ForumStore
from .git_store import GitStore
from .ml_store import MailingListStore
from .review_store import ReviewStore
from .trend_store import TrendStore


class StoreBundle:
    """Opens and manages all independent per-source SQLite stores for a deployment."""

    def __init__(self, config: RRMConfig) -> None:
        self.config = config
        kwargs = {"project_id": config.project_id, "origin_id": config.origin_id}
        self.git = GitStore(config.db_path("git"), **kwargs)
        self.mailing_lists = MailingListStore(config.db_path("mailing_lists"), **kwargs)
        self.forums = ForumStore(config.db_path("forums"), **kwargs)
        self.reviews = ReviewStore(config.db_path("reviews"), **kwargs)
        self.contributors = ContributorStore(config.db_path("contributors"), **kwargs)
        self.trends = TrendStore(config.db_path("trends"), **kwargs)

    def close(self) -> None:
        for store in (
            self.git,
            self.mailing_lists,
            self.forums,
            self.reviews,
            self.contributors,
            self.trends,
        ):
            store.close()

    def __enter__(self) -> StoreBundle:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _open_fanout(self, db_type: str) -> list[SQLiteBaseStore]:
        """Open read-only stores for every extra shared DB path configured for db_type."""
        stores: list[SQLiteBaseStore] = []
        for path in self.config.extra_db_paths(db_type):
            store_cls = {
                "git": GitStore,
                "mailing_lists": MailingListStore,
                "forums": ForumStore,
                "reviews": ReviewStore,
                "contributors": ContributorStore,
                "trends": TrendStore,
            }[db_type]
            stores.append(
                store_cls(
                    path,
                    project_id=self.config.project_id,
                    origin_id=self.config.origin_id,
                    read_only=True,
                )
            )
        return stores

    def fanout_search(
        self,
        db_type: str,
        query: str,
        *,
        limit: int = 8,
        **filters: Any,
    ) -> list[Any]:
        """Search the local store plus every configured extra DB for db_type (fan-out).

        Results from extra DBs are appended after local ones; each store's own
        limit applies, so a fan-out can return up to len(stores) * limit records.
        """
        local = getattr(self, db_type)
        results = list(local.search(query, limit=limit, **filters))
        for store in self._open_fanout(db_type):
            try:
                results.extend(store.search(query, limit=limit, **filters))
            finally:
                store.close()
        return results

    def fanout_by_id(
        self,
        db_type: str,
        external_ids: list[str],
        *,
        source_kind: str = "",
    ) -> list[Any]:
        """Look up records by external ID across the local store and extra shared DBs."""
        local = getattr(self, db_type)
        results = list(local.get_by_external_ids(external_ids, source_kind=source_kind))
        for store in self._open_fanout(db_type):
            try:
                results.extend(store.get_by_external_ids(external_ids, source_kind=source_kind))
            finally:
                store.close()
        return results

    def summary_stats(self) -> dict[str, Any]:
        return {
            "data_dir": str(self.config.data_dir),
            "project_id": self.config.project_id,
            "origin_id": self.config.origin_id,
            "databases": {
                "git": {"path": str(self.git.path), "commits": self.git.count()},
                "mailing_lists": {"path": str(self.mailing_lists.path), "messages": self.mailing_lists.count()},
                "forums": {"path": str(self.forums.path), "items": self.forums.count()},
                "reviews": {
                    "path": str(self.reviews.path),
                    "reviews": self.reviews.count_reviews(),
                    "findings": self.reviews.count_findings(),
                },
                "contributors": {
                    "path": str(self.contributors.path),
                    "contributors": len(self.contributors.list_contributors()),
                },
                "trends": {
                    "path": str(self.trends.path),
                    "topic_trends_30d": len(self.trends.list_topic_trends(30, limit=1000)),
                },
            },
        }


def inspect_database(db_path: str | Path) -> dict[str, Any]:
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta").fetchall()}
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '%_fts%'"
            ).fetchall()
        ]
        counts = {}
        for t in tables:
            try:
                counts[t] = int(conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0])
            except sqlite3.Error:
                pass
        return {"path": str(path), "meta": meta, "counts": counts}
    finally:
        conn.close()


def merge_database(bundle: StoreBundle, source_db_path: str | Path) -> dict[str, Any]:
    """Merge an external per-source SQLite DB into the matching local store in `bundle`.

    This enables independent deployments to share git.db, mailing_lists.db, forums.db,
    reviews.db, contributors.db, or trends.db cleanly and idempotently.
    """
    info = inspect_database(source_db_path)
    db_type = info["meta"].get("db_type")
    if not db_type:
        raise ValueError(f"Cannot determine db_type from meta table in {source_db_path}")

    src = sqlite3.connect(f"file:{source_db_path}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    merged_count = 0
    try:
        if db_type == "git":
            rows = src.execute("SELECT * FROM commits").fetchall()
            commits = [
                CommitRecord(
                    sha=r["sha"],
                    author_name=r["author_name"],
                    author_email=r["author_email"],
                    authored_at=r["authored_at"],
                    subject=r["subject"],
                    body=r["body"],
                    files=json.loads(r["files_json"]),
                    insertions=r["insertions"],
                    deletions=r["deletions"],
                    topics=json.loads(r["topics_json"]),
                    branch=r["branch"],
                    origin_id=r["origin_id"],
                )
                for r in rows
            ]
            merged_count = bundle.git.upsert_many(commits)

        elif db_type == "mailing_lists":
            rows = src.execute("SELECT * FROM messages").fetchall()
            msgs = [
                MailingListMessage(
                    message_id=r["message_id"],
                    list_name=r["list_name"],
                    subject=r["subject"],
                    sender_name=r["sender_name"],
                    sender_email=r["sender_email"],
                    sent_at=r["sent_at"],
                    body=r["body"],
                    in_reply_to=r["in_reply_to"],
                    thread_id=r["thread_id"],
                    references=json.loads(r["references_json"]),
                    topics=json.loads(r["topics_json"]),
                    origin_id=r["origin_id"],
                )
                for r in rows
            ]
            merged_count = bundle.mailing_lists.upsert_many(msgs)

        elif db_type == "forums":
            rows = src.execute("SELECT * FROM forum_items").fetchall()
            items = [
                ForumItem(
                    source_kind=r["source_kind"],
                    external_id=r["external_id"],
                    title=r["title"],
                    author=r["author"],
                    status=r["status"],
                    created_at=r["created_at"],
                    updated_at=r["updated_at"],
                    url=r["url"],
                    body=r["body"],
                    labels=json.loads(r["labels_json"]),
                    topics=json.loads(r["topics_json"]),
                    posts=[
                        ForumPost(
                            post_id=str(p.get("post_id", "")),
                            author=str(p.get("author", "")),
                            created_at=str(p.get("created_at", "")),
                            body=str(p.get("body", "")),
                        )
                        for p in json.loads(r["posts_json"])
                    ],
                    origin_id=r["origin_id"],
                )
                for r in rows
            ]
            merged_count = bundle.forums.upsert_many(items)

        elif db_type == "reviews":
            sub_map: dict[str, Submission] = {}
            for r in src.execute("SELECT * FROM submissions").fetchall():
                sub = Submission(
                    submission_id=r["submission_id"],
                    source_kind=r["source_kind"],
                    title=r["title"],
                    author_name=r["author_name"],
                    author_email=r["author_email"],
                    created_at=r["created_at"],
                    diff_text=r["diff_text"],
                    description=r["description"],
                    files_changed=json.loads(r["files_json"]),
                    topics=json.loads(r["topics_json"]),
                    url=r["url"],
                    base_ref=r["base_ref"],
                    head_ref=r["head_ref"],
                    metadata=json.loads(r["metadata_json"]),
                    origin_id=r["origin_id"],
                )
                sub_map[sub.submission_id] = sub
                bundle.reviews.upsert_submission(sub)
            for rr in src.execute("SELECT * FROM reviews").fetchall():
                f_rows = src.execute(
                    "SELECT * FROM findings WHERE review_id = ?", (rr["review_id"],)
                ).fetchall()
                findings = [
                    ReviewFinding(
                        finding_id=f["finding_id"],
                        submission_id=f["submission_id"],
                        review_id=f["review_id"],
                        severity=f["severity"],
                        category=f["category"],
                        pattern_key=f["pattern_key"],
                        file_path=f["file_path"],
                        line=f["line"],
                        message=f["message"],
                        suggestion=f["suggestion"],
                        evidence_refs=json.loads(f["evidence_json"]),
                        status=f["status"],
                        origin_id=f["origin_id"],
                    )
                    for f in f_rows
                ]
                review = ReviewRecord(
                    review_id=rr["review_id"],
                    submission_id=rr["submission_id"],
                    created_at=rr["created_at"],
                    model=rr["model"],
                    mode=rr["mode"],
                    summary=rr["summary"],
                    verdict=rr["verdict"],
                    findings=findings,
                    contributor_observations=json.loads(rr["contributor_observations_json"]),
                    raw_response=rr["raw_response"],
                    origin_id=rr["origin_id"],
                )
                bundle.reviews.save_review(sub_map[rr["submission_id"]], review)
                merged_count += 1

        elif db_type == "contributors":
            for c in src.execute("SELECT * FROM contributors").fetchall():
                aliases = [
                    (a["alias_type"], a["alias_value"])
                    for a in src.execute(
                        "SELECT alias_type, alias_value FROM contributor_aliases WHERE contributor_id = ?",
                        (c["contributor_id"],),
                    ).fetchall()
                ]
                cid = bundle.contributors.ensure_contributor(
                    contributor_id=c["contributor_id"],
                    email=c["primary_email"],
                    name=c["display_name"],
                    extra_aliases=aliases,
                )
                # Carry over the source's stats: notes merge below, but totals and
                # expertise live on the contributor row and must survive the merge.
                local_row = bundle.contributors.conn.execute(
                    "SELECT expertise_topics_json, total_submissions, total_findings "
                    "FROM contributors WHERE contributor_id = ?",
                    (cid,),
                ).fetchone()
                local_topics = set(json.loads(local_row["expertise_topics_json"])) if local_row else set()
                merged_topics = sorted(local_topics | set(json.loads(c["expertise_topics_json"])))
                bundle.contributors.conn.execute(
                    """
                    UPDATE contributors SET
                        expertise_topics_json = ?,
                        total_submissions = MAX(total_submissions, ?),
                        total_findings = MAX(total_findings, ?),
                        updated_at = ?
                    WHERE contributor_id = ?
                    """,
                    (
                        json.dumps(merged_topics),
                        int(c["total_submissions"]),
                        int(c["total_findings"]),
                        utc_now_iso(),
                        cid,
                    ),
                )
                bundle.contributors.conn.commit()
            for n in src.execute("SELECT * FROM contributor_notes").fetchall():
                bundle.contributors.upsert_note(
                    ContributorNote(
                        contributor_id=n["contributor_id"],
                        pattern_key=n["pattern_key"],
                        category=n["category"],
                        summary=n["summary"],
                        occurrences=n["occurrences"],
                        severity=n["severity"],
                        status=n["status"],
                        first_seen=n["first_seen"],
                        last_seen=n["last_seen"],
                        topics=json.loads(n["topics_json"]),
                        evidence=json.loads(n["evidence_json"]),
                        origin_id=n["origin_id"],
                    )
                )
                merged_count += 1

        elif db_type == "trends":
            for pt in src.execute("SELECT * FROM project_trends").fetchall():
                bundle.trends.save_project_trend(
                    ProjectTrend(
                        window_days=pt["window_days"],
                        computed_at=pt["computed_at"],
                        total_commits=pt["total_commits"],
                        total_ml_messages=pt["total_ml_messages"],
                        total_forum_items=pt["total_forum_items"],
                        total_reviews=pt["total_reviews"],
                        active_topics=json.loads(pt["active_topics_json"]),
                        top_finding_categories=json.loads(pt["top_finding_categories_json"]),
                        recent_discussions=json.loads(pt["recent_discussions_json"]),
                        summary=pt["summary"],
                        origin_id=pt["origin_id"],
                    )
                )
                merged_count += 1
            for tt in src.execute("SELECT * FROM topic_trends").fetchall():
                bundle.trends.save_topic_trend(
                    TopicTrend(
                        topic=tt["topic"],
                        window_days=tt["window_days"],
                        computed_at=tt["computed_at"],
                        commit_count=tt["commit_count"],
                        ml_message_count=tt["ml_message_count"],
                        forum_item_count=tt["forum_item_count"],
                        review_count=tt["review_count"],
                        finding_count=tt["finding_count"],
                        hot_files=json.loads(tt["hot_files_json"]),
                        top_contributors=json.loads(tt["top_contributors_json"]),
                        common_finding_patterns=json.loads(tt["common_finding_patterns_json"]),
                        recent_highlights=json.loads(tt["recent_highlights_json"]),
                        summary=tt["summary"],
                        origin_id=tt["origin_id"],
                    )
                )
                merged_count += 1
        else:
            raise ValueError(f"Unsupported db_type for merge: {db_type!r}")
    finally:
        src.close()

    return {
        "db_type": db_type,
        "source_path": str(source_db_path),
        "source_origin": info["meta"].get("origin_id", ""),
        "merged_records": merged_count,
    }
