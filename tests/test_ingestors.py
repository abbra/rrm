"""Tests for Git, mailing list, forum/issue, and submission ingestors."""

from __future__ import annotations

import json
import mailbox
import subprocess
from email.message import EmailMessage
from pathlib import Path

from rrm.config import RRMConfig
from rrm.ingestors import (
    ingest_forum_source,
    ingest_git_repo,
    ingest_hyperkitty_json,
    ingest_maildir,
    ingest_mbox,
    parse_format_patch,
    parse_git_range_submission,
    parse_github_pr,
)
from rrm.storage import StoreBundle
from rrm.topics import TopicClassifier


def _init_sample_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Alice Dev"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "alice@example.com"], cwd=repo, check=True)

    (repo / "src" / "auth").mkdir(parents=True)
    (repo / "src" / "auth" / "login.py").write_text("def login(u):\n    return True\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "auth: initial login handler"], cwd=repo, check=True, capture_output=True)

    (repo / "src" / "auth" / "login.py").write_text(
        "def login(u):\n    try:\n        return bool(u)\n    except:\n        return False\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "auth: handle empty user in login"], cwd=repo, check=True, capture_output=True)


def test_git_and_range_ingestors(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_sample_git_repo(repo)
    cfg = RRMConfig(data_dir=tmp_path / "rrm", project_id="test")
    classifier = TopicClassifier()

    with StoreBundle(cfg) as bundle:
        n = ingest_git_repo(repo, bundle.git, classifier)
        assert n == 2
        commits = bundle.git.recent_commits(topic="auth")
        assert len(commits) == 2
        assert "src/auth/login.py" in commits[0].files

    sub = parse_git_range_submission(repo, "HEAD~1..HEAD", classifier)
    assert sub.source_kind == "git_range"
    assert "src/auth/login.py" in sub.files_changed
    assert sub.author_email == "alice@example.com"
    assert "except:" in sub.diff_text


def test_mailing_list_ingestors(tmp_path: Path) -> None:
    cfg = RRMConfig(data_dir=tmp_path / "rrm")
    classifier = TopicClassifier()

    # 1. mbox
    mbox_path = tmp_path / "dev.mbox"
    mb = mailbox.mbox(str(mbox_path))
    m = EmailMessage()
    m["From"] = "Bob <bob@example.com>"
    m["Subject"] = "[auth] Tighten session timeouts"
    m["Message-ID"] = "<m1@example.com>"
    m["Date"] = "Tue, 08 Dec 2026 10:00:00 +0000"
    m.set_content("Let us enforce 15 minute idle timeout.")
    mb.add(m)
    mb.flush()
    mb.close()

    # 2. Maildir
    md_path = tmp_path / "maildir"
    md = mailbox.Maildir(str(md_path), create=True)
    m2 = EmailMessage()
    m2["From"] = "Carol <carol@example.com>"
    m2["Subject"] = "Re: [auth] Tighten session timeouts"
    m2["Message-ID"] = "<m2@example.com>"
    m2["In-Reply-To"] = "<m1@example.com>"
    m2["Date"] = "Tue, 08 Dec 2026 11:00:00 +0000"
    m2.set_content("Agreed, also rotate refresh tokens.")
    md.add(m2)
    md.close()

    # 3. HyperKitty JSON
    hk_path = tmp_path / "hk.json"
    hk_path.write_text(
        json.dumps(
            {
                "results": [
                    {
                        "message_id": "<hk1@example.com>",
                        "mailinglist": "devel",
                        "subject": "[storage] SQLite WAL mode",
                        "sender": {"name": "Dave", "address": "dave@example.com"},
                        "date": "2026-12-09T08:00:00+00:00",
                        "content": "WAL improves concurrent readers.",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    with StoreBundle(cfg) as bundle:
        assert ingest_mbox(mbox_path, bundle.mailing_lists, classifier, list_name="dev") == 1
        assert ingest_maildir(md_path, bundle.mailing_lists, classifier, list_name="dev") == 1
        assert ingest_hyperkitty_json(hk_path, bundle.mailing_lists, classifier) == 1
        assert bundle.mailing_lists.count() == 3
        assert len(bundle.mailing_lists.search("refresh tokens")) == 1


def test_forum_and_submission_parsers(tmp_path: Path) -> None:
    cfg = RRMConfig(data_dir=tmp_path / "rrm")
    classifier = TopicClassifier()

    gh_issues = tmp_path / "gh_issues.json"
    gh_issues.write_text(
        json.dumps(
            [
                {
                    "number": 101,
                    "title": "Auth token leak in debug logs",
                    "state": "open",
                    "user": {"login": "sec-team"},
                    "labels": [{"name": "auth"}, {"name": "security"}],
                    "created_at": "2026-12-10T10:00:00+00:00",
                    "updated_at": "2026-12-10T12:00:00+00:00",
                    "body": "Avoid logging Authorization headers.",
                }
            ]
        ),
        encoding="utf-8",
    )
    discourse = tmp_path / "discourse.json"
    discourse.write_text(
        json.dumps(
            {
                "id": 77,
                "title": "Plugin API v2 proposal",
                "tags": ["api"],
                "created_at": "2026-12-11T10:00:00+00:00",
                "post_stream": {"posts": [{"id": 1, "username": "eve", "created_at": "2026-12-11T10:00:00+00:00", "raw": "Let's stabilize plugin hooks."}]},
            }
        ),
        encoding="utf-8",
    )
    pagure = tmp_path / "pagure.json"
    pagure.write_text(
        json.dumps(
            {
                "issues": [
                    {
                        "id": 55,
                        "title": "Kerberos ticket renewal",
                        "status": "Open",
                        "user": {"name": "frank"},
                        "tags": ["auth"],
                        "date_created": "2026-12-11T09:00:00+00:00",
                        "content": "Renewal fails after sleep.",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    bugzilla = tmp_path / "bz.json"
    bugzilla.write_text(
        json.dumps(
            {
                "bugs": [
                    {
                        "id": 9991,
                        "summary": "Memory leak in LDAP pool",
                        "status": "NEW",
                        "creator": "grace@example.com",
                        "component": "ldap",
                        "creation_time": "2026-12-12T08:00:00+00:00",
                        "description": "Connections stay open on timeout.",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    with StoreBundle(cfg) as bundle:
        assert ingest_forum_source("github", gh_issues, bundle.forums, classifier) == 1
        assert ingest_forum_source("discourse", discourse, bundle.forums, classifier) == 1
        assert ingest_forum_source("pagure", pagure, bundle.forums, classifier) == 1
        assert ingest_forum_source("bugzilla", bugzilla, bundle.forums, classifier) == 1
        assert bundle.forums.count() == 4

    # format-patch & GitHub PR JSON
    patch_file = tmp_path / "0001-fix.patch"
    patch_file.write_text(
        "From: Alice <alice@example.com>\n"
        "Date: Thu, 10 Dec 2026 10:00:00 +0000\n"
        "Subject: [PATCH] auth: fix token check\n\n"
        "Ensure token is non-empty.\n\n"
        "diff --git a/src/auth/token.py b/src/auth/token.py\n"
        "--- a/src/auth/token.py\n"
        "+++ b/src/auth/token.py\n"
        "@@ -1 +1 @@\n"
        "-return True\n"
        "+return bool(tok)\n",
        encoding="utf-8",
    )
    sub_patch = parse_format_patch(patch_file, classifier)
    assert sub_patch.author_email == "alice@example.com"
    assert sub_patch.files_changed == ["src/auth/token.py"]

    pr_file = tmp_path / "pr.json"
    pr_file.write_text(
        json.dumps(
            {
                "number": 12,
                "title": "Add token validation",
                "body": "Fixes #101",
                "user": {"login": "alice"},
                "diff": "diff --git a/src/auth/token.py b/src/auth/token.py\n+++ b/src/auth/token.py\n+x = 1\n",
            }
        ),
        encoding="utf-8",
    )
    sub_pr = parse_github_pr(pr_file, classifier)
    assert sub_pr.submission_id == "github-pr-12"
    assert "auth" in sub_pr.topics


def test_hyperkitty_single_object_json(tmp_path: Path) -> None:
    hk_path = tmp_path / "one.json"
    hk_path.write_text(
        json.dumps(
            {
                "message_id": "<hk-solo@example.com>",
                "mailinglist": "devel",
                "subject": "[storage] Single message export",
                "sender": {"name": "Dave", "address": "dave@example.com"},
                "date": "2026-12-09T08:00:00+00:00",
                "content": "No wrapping results array here.",
            }
        ),
        encoding="utf-8",
    )
    with StoreBundle(RRMConfig(data_dir=tmp_path / "rrm")) as bundle:
        assert ingest_hyperkitty_json(hk_path, bundle.mailing_lists, TopicClassifier()) == 1
        assert bundle.mailing_lists.count() == 1
