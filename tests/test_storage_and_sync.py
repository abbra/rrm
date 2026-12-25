"""Tests for per-source SQLite stores, FTS5 search, and cross-deployment DB merging."""

from __future__ import annotations

from pathlib import Path

import pytest

from rrm.config import RRMConfig
from rrm.models import CommitRecord, ContributorNote, ForumItem, MailingListMessage
from rrm.storage import StoreBundle, inspect_database, merge_database


def test_independent_dbs_and_fts_search(tmp_path: Path) -> None:
    cfg = RRMConfig(data_dir=tmp_path / "node_a", project_id="demo", origin_id="node-a")
    cfg.save()

    with StoreBundle(cfg) as bundle:
        # Verify each source has its own SQLite file
        for fname in ("git.db", "mailing_lists.db", "forums.db", "reviews.db", "contributors.db", "trends.db"):
            assert (cfg.data_dir / fname).exists()

        bundle.git.upsert_many(
            [
                CommitRecord(
                    sha="aaa111",
                    author_name="Alice",
                    author_email="alice@example.com",
                    authored_at="2026-12-01T10:00:00+00:00",
                    subject="auth: enforce PKCE token verification",
                    body="Prevents downgrade attacks on OAuth callback.",
                    files=["src/auth/pkce.py", "tests/test_pkce.py"],
                    topics=["auth", "testing"],
                )
            ]
        )
        bundle.mailing_lists.upsert_many(
            [
                MailingListMessage(
                    message_id="<msg-1@example.com>",
                    list_name="dev",
                    subject="[RFC] Deprecate legacy session cookies",
                    sender_name="Bob",
                    sender_email="bob@example.com",
                    sent_at="2026-12-02T12:00:00+00:00",
                    body="We should migrate all auth endpoints to PKCE + short-lived tokens.",
                    topics=["auth"],
                )
            ]
        )
        bundle.forums.upsert_many(
            [
                ForumItem(
                    source_kind="discourse",
                    external_id="42",
                    title="OAuth PKCE rollout schedule",
                    author="carol",
                    status="open",
                    created_at="2026-12-03T09:00:00+00:00",
                    updated_at="2026-12-03T09:00:00+00:00",
                    body="Tracking remaining auth endpoints that need PKCE.",
                    topics=["auth"],
                )
            ]
        )

        # FTS5 queries including special characters should work cleanly
        assert len(bundle.git.search("src/auth/pkce.py PKCE")) == 1
        assert len(bundle.mailing_lists.search("legacy session cookies")) == 1
        assert len(bundle.forums.search("PKCE rollout")) == 1


def test_federated_merge_across_deployments(tmp_path: Path) -> None:
    cfg_a = RRMConfig(data_dir=tmp_path / "deploy_a", project_id="demo", origin_id="deploy-a")
    cfg_b = RRMConfig(data_dir=tmp_path / "deploy_b", project_id="demo", origin_id="deploy-b")

    with StoreBundle(cfg_a) as a:
        a.git.upsert_many(
            [
                CommitRecord(
                    sha="sha-a1",
                    author_name="Alice",
                    author_email="alice@example.com",
                    authored_at="2026-12-05T10:00:00+00:00",
                    subject="storage: add WAL checkpointing",
                    files=["src/storage/wal.py"],
                    topics=["storage"],
                )
            ]
        )
        cid = a.contributors.ensure_contributor(email="alice@example.com", name="Alice")
        a.contributors.upsert_note(
            ContributorNote(
                contributor_id=cid,
                pattern_key="missing-tests",
                category="testing",
                summary="Often forgets unit tests for edge cases",
                occurrences=2,
                severity="medium",
                topics=["storage"],
                evidence=[{"submission_id": "pr-1", "finding_id": "f-1"}],
            )
        )

    with StoreBundle(cfg_b) as b:
        cid_b = b.contributors.ensure_contributor(email="alice@example.com", name="Alice")
        b.contributors.upsert_note(
            ContributorNote(
                contributor_id=cid_b,
                pattern_key="missing-tests",
                category="testing",
                summary="Needs regression tests for bugfixes",
                occurrences=1,
                severity="high",
                topics=["auth"],
                evidence=[{"submission_id": "pr-2", "finding_id": "f-2"}],
            )
        )

        info = inspect_database(cfg_a.db_path("git"))
        assert info["meta"]["db_type"] == "git"
        assert info["counts"]["commits"] == 1

        res_git = merge_database(b, cfg_a.db_path("git"))
        assert res_git["merged_records"] == 1
        assert b.git.count() == 1

        res_contrib = merge_database(b, cfg_a.db_path("contributors"))
        assert res_contrib["merged_records"] == 1
        prof = b.contributors.get_profile("alice@example.com")
        assert prof is not None
        assert len(prof.notes) == 1
        note = prof.notes[0]
        assert note.occurrences >= 3
        assert note.severity == "high"
        assert set(note.topics) == {"auth", "storage"}
        assert len(note.evidence) == 2


def test_merge_preserves_contributor_stats(tmp_path: Path) -> None:
    cfg_a = RRMConfig(data_dir=tmp_path / "a", project_id="demo", origin_id="a")
    cfg_b = RRMConfig(data_dir=tmp_path / "b", project_id="demo", origin_id="b")
    with StoreBundle(cfg_a) as a:
        a.contributors.record_review_outcome(
            author_email="alice@example.com",
            author_name="Alice",
            submission_id="pr-1",
            topics=["storage"],
            findings=[],
        )
        a.contributors.conn.execute(
            "UPDATE contributors SET total_submissions = 3, total_findings = 6"
        )
        a.contributors.conn.commit()

    with StoreBundle(cfg_b) as b:
        b.contributors.ensure_contributor(email="alice@example.com", name="Alice")
        merge_database(b, cfg_a.db_path("contributors"))
        prof = b.contributors.get_profile("alice@example.com")
        assert prof is not None
        assert prof.total_submissions == 3
        assert prof.total_findings == 6
        assert "storage" in prof.expertise_topics


def test_fanout_search_includes_shared_dbs(tmp_path: Path) -> None:
    cfg_shared = RRMConfig(data_dir=tmp_path / "shared", project_id="demo", origin_id="shared")
    with StoreBundle(cfg_shared) as s:
        s.git.upsert_many(
            [
                CommitRecord(
                    sha="remote1",
                    author_name="Eve",
                    author_email="eve@example.com",
                    authored_at="2026-12-01T10:00:00+00:00",
                    subject="kerberos: renew tickets before expiry",
                    topics=["auth"],
                )
            ]
        )

    cfg = RRMConfig(
        data_dir=tmp_path / "local",
        project_id="demo",
        origin_id="local",
        shared_dbs={"git": [str(cfg_shared.db_path("git")), str(tmp_path / "missing.db")]},
    )
    with StoreBundle(cfg) as bundle:
        assert bundle.git.search("kerberos") == []
        hits = bundle.fanout_search("git", "kerberos")
        assert [h.sha for h in hits] == ["remote1"]


def test_statuses_are_limited_to_the_known_ones(tmp_path: Path) -> None:
    with StoreBundle(RRMConfig.load(tmp_path)) as bundle:
        for change in (lambda s: bundle.reviews.set_finding_status("f1", s), lambda s: bundle.contributors.set_note_status("c1", "p", s)):
            with pytest.raises(ValueError, match="unknown .* status: done"):
                change("done")
        bundle.reviews.set_finding_status("f1", "wontfix")
        assert bundle.contributors.set_note_status("c1", "p", "resolved") is False  # a known status, no such note
