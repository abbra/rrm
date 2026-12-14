"""Tests for gh (GitHub), glab (GitLab), and fj (Forgejo) forge adapters and CLI integration."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from rrm.cli import main
from rrm.forges import create_forge_adapter
from rrm.models import ReviewFinding, ReviewRecord
from rrm.topics import TopicClassifier

SAMPLE_DIFF = """\
diff --git a/src/auth/login.py b/src/auth/login.py
--- a/src/auth/login.py
+++ b/src/auth/login.py
@@ -1 +1,4 @@
+def bad(x):
+    try:
+        return eval(x)
+    except:
+        return None
"""


def test_github_gh_adapter() -> None:
    classifier = TopicClassifier()
    calls: list[list[str]] = []

    def fake_run_cli(cmd: list[str], cwd=None) -> str:
        calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "view"]:
            return json.dumps(
                {
                    "number": 42,
                    "title": "auth: add login helper",
                    "body": "Refactors login",
                    "author": {"login": "alice"},
                    "url": "https://github.com/org/repo/pull/42",
                    "baseRefName": "main",
                    "headRefName": "feat/login",
                    "labels": [{"name": "auth"}],
                    "createdAt": "2026-12-10T10:00:00Z",
                }
            )
        if cmd[:3] == ["gh", "pr", "diff"]:
            return SAMPLE_DIFF
        if cmd[:3] == ["gh", "issue", "list"]:
            return json.dumps(
                [
                    {
                        "number": 7,
                        "title": "Harden login",
                        "body": "Avoid eval",
                        "author": {"login": "bob"},
                        "state": "OPEN",
                        "labels": [{"name": "security"}],
                        "createdAt": "2026-12-09T10:00:00Z",
                        "updatedAt": "2026-12-10T10:00:00Z",
                        "url": "https://github.com/org/repo/issues/7",
                        "comments": [],
                    }
                ]
            )
        if cmd[:3] == ["gh", "pr", "review"]:
            return "Reviewed"
        raise AssertionError(f"Unexpected cmd: {cmd}")

    with patch("rrm.forges.shutil.which", return_value="/usr/bin/gh"), patch("rrm.forges._run_cli", side_effect=fake_run_cli):
        adapter = create_forge_adapter("gh", repo="org/repo")
        sub = adapter.fetch_submission("42", classifier)
        assert sub.submission_id == "github-pr-42"
        assert sub.author_name == "alice"
        assert "src/auth/login.py" in sub.files_changed

        issues = adapter.fetch_issues(classifier)
        assert len(issues) == 1
        assert issues[0].source_kind == "github_issue"

        rec = ReviewRecord(
            review_id="rev-1",
            submission_id=sub.submission_id,
            created_at="2026-12-14T10:00:00Z",
            model="heuristic-v1",
            mode="hybrid",
            summary="Found unsafe eval.",
            verdict="request_changes",
            findings=[
                ReviewFinding(
                    finding_id="f1",
                    submission_id=sub.submission_id,
                    review_id="rev-1",
                    severity="critical",
                    category="security",
                    pattern_key="unsafe-eval-exec",
                    file_path="src/auth/login.py",
                    line=3,
                    message="Do not use eval.",
                )
            ],
        )
        posted = adapter.post_review("42", rec)
        assert posted["via"] == "gh"
        assert any(c[:3] == ["gh", "pr", "review"] and "--request-changes" in c for c in calls)


def test_gitlab_glab_adapter() -> None:
    classifier = TopicClassifier()
    calls: list[list[str]] = []

    def fake_run_cli(cmd: list[str], cwd=None) -> str:
        calls.append(cmd)
        if cmd[:3] == ["glab", "mr", "view"]:
            return json.dumps(
                {
                    "iid": 15,
                    "title": "auth: gitlab MR",
                    "description": "Adds login helper",
                    "author": {"username": "carol"},
                    "web_url": "https://gitlab.com/grp/proj/-/merge_requests/15",
                    "target_branch": "main",
                    "source_branch": "login",
                    "labels": ["auth"],
                    "created_at": "2026-12-10T10:00:00Z",
                }
            )
        if cmd[:3] == ["glab", "mr", "diff"]:
            assert "--raw" in cmd
            return SAMPLE_DIFF
        if cmd[:3] == ["glab", "issue", "list"]:
            return json.dumps(
                [
                    {
                        "iid": 3,
                        "title": "Auth bug",
                        "description": "Fix session check",
                        "author": {"username": "dave"},
                        "state": "opened",
                        "labels": ["auth"],
                        "created_at": "2026-12-08T10:00:00Z",
                        "updated_at": "2026-12-09T10:00:00Z",
                        "web_url": "https://gitlab.com/grp/proj/-/issues/3",
                    }
                ]
            )
        if cmd[:3] == ["glab", "mr", "note"]:
            return "Note created"
        raise AssertionError(f"Unexpected cmd: {cmd}")

    with patch("rrm.forges.shutil.which", return_value="/usr/bin/glab"), patch("rrm.forges._run_cli", side_effect=fake_run_cli):
        adapter = create_forge_adapter("glab", repo="grp/proj")
        sub = adapter.fetch_submission("15", classifier)
        assert sub.submission_id == "gitlab-mr-15"
        assert sub.source_kind == "gitlab_mr"
        assert sub.author_name == "carol"

        issues = adapter.fetch_issues(classifier)
        assert len(issues) == 1
        assert issues[0].source_kind == "gitlab_issue"

        rec = ReviewRecord(
            review_id="rev-2",
            submission_id=sub.submission_id,
            created_at="2026-12-14T10:00:00Z",
            model="heuristic-v1",
            mode="hybrid",
            summary="Looks risky.",
            verdict="comment",
        )
        posted = adapter.post_review("15", rec)
        assert posted["via"] == "glab"
        assert any(c[:3] == ["glab", "mr", "note"] for c in calls)


def test_forgejo_fj_adapter_and_cli(tmp_path: Path, capsys) -> None:
    calls: list[list[str]] = []

    def fake_run_cli(cmd: list[str], cwd=None) -> str:
        calls.append(cmd)
        if "pr" in cmd and "view" in cmd and cmd[-1] == "body":
            return "#99 auth: forgejo PR\nAuthor: @eve\n\nImproves auth login."
        if "pr" in cmd and "view" in cmd and cmd[-1] == "diff":
            return SAMPLE_DIFF
        if "pr" in cmd and "view" in cmd and cmd[-1] == "labels":
            return "auth\nsecurity\n"
        if "issue" in cmd and "search" in cmd:
            return "#11 Auth token expiry\n#12 Storage WAL tuning\n"
        if "pr" in cmd and "comment" in cmd:
            return "Comment posted"
        raise AssertionError(f"Unexpected cmd: {cmd}")

    data_dir = str(tmp_path / "rrm_fj")
    with patch("rrm.forges.shutil.which", return_value="/home/user/.cargo/bin/fj"), patch(
        "rrm.forges._run_cli", side_effect=fake_run_cli
    ):
        assert main(["--data-dir", data_dir, "ingest", "forge", "fj", "--state", "all"]) == 0
        ing_out = json.loads(capsys.readouterr().out)
        assert ing_out["forge"] == "forgejo"
        assert ing_out["ingested"] == 2

        assert (
            main(
                [
                    "--data-dir",
                    data_dir,
                    "review",
                    "--forge",
                    "fj",
                    "--pr-id",
                    "99",
                    "--provider",
                    "heuristic",
                    "--mode",
                    "hybrid",
                    "--post-comment",
                    "--json",
                ]
            )
            == 0
        )
        rev_out = json.loads(capsys.readouterr().out)
        assert rev_out["verdict"] == "request_changes"
        assert rev_out["posted"]["forge"] == "forgejo"
        assert rev_out["posted"]["via"] == "fj"


def test_split_forge_freeipa_codeberg_issues_github_prs(tmp_path: Path, capsys) -> None:
    """End-to-end test for FreeIPA-style split-forge: Codeberg (fj) issues + GitHub (gh) PRs."""
    data_dir = str(tmp_path / "freeipa_rrm")

    assert main(["--data-dir", data_dir, "init", "--project-id", "freeipa"]) == 0
    capsys.readouterr()

    # Configure split-forge roles once
    assert (
        main(
            [
                "--data-dir",
                data_dir,
                "config",
                "set-forge",
                "--role",
                "issues",
                "--forge",
                "fj",
                "--forge-host",
                "codeberg.org",
                "--forge-repo",
                "freeipa/freeipa",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        main(
            [
                "--data-dir",
                data_dir,
                "config",
                "set-forge",
                "--role",
                "prs",
                "--forge",
                "gh",
                "--forge-repo",
                "freeipa/freeipa",
            ]
        )
        == 0
    )
    capsys.readouterr()

    # Add contributor note under corporate email and link GitHub handle alias
    assert (
        main(
            [
                "--data-dir",
                data_dir,
                "contributors",
                "add-note",
                "--email",
                "alice@redhat.com",
                "--name",
                "Alice",
                "--pattern",
                "missing-ipatest",
                "--category",
                "testing",
                "--severity",
                "high",
                "--summary",
                "Remember to add ipatests coverage for Kerberos plugin changes.",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert main(["--data-dir", data_dir, "contributors", "add-alias", "alice@redhat.com", "github", "alice-gh"]) == 0
    capsys.readouterr()

    def fake_run_cli(cmd: list[str], cwd=None) -> str:
        # Codeberg issues via fj
        if cmd[0] == "fj" and "issue" in cmd and "search" in cmd:
            return "#9876 Kerberos PKINIT fails with FIPS mode enabled\n"
        # GitHub PR via gh referencing Codeberg issue #9876
        if cmd[:3] == ["gh", "pr", "view"]:
            return json.dumps(
                {
                    "number": 7500,
                    "title": "pkinit: use FIPS-compliant digest",
                    "body": "Fixes: https://codeberg.org/freeipa/freeipa/issues/9876",
                    "author": {"login": "alice-gh"},
                    "url": "https://github.com/freeipa/freeipa/pull/7500",
                    "baseRefName": "master",
                    "headRefName": "fix-pkinit-fips",
                    "labels": [{"name": "kerberos"}],
                    "createdAt": "2026-12-14T10:00:00Z",
                }
            )
        if cmd[:3] == ["gh", "pr", "diff"]:
            return SAMPLE_DIFF
        raise AssertionError(f"Unexpected cmd: {cmd}")

    with patch("rrm.forges.shutil.which", return_value="/usr/bin/fake"), patch(
        "rrm.forges._run_cli", side_effect=fake_run_cli
    ):
        # 1. Ingest issues without repeating forge flags (uses configured 'issues' -> fj)
        assert main(["--data-dir", data_dir, "ingest", "forge"]) == 0
        ing_out = json.loads(capsys.readouterr().out)
        assert ing_out["forge"] == "forgejo"
        assert ing_out["ingested"] == 1

        # 2. Generate context for GitHub PR #7500 without repeating --forge (uses configured 'prs' -> gh)
        assert main(["--data-dir", data_dir, "context", "--pr-id", "7500"]) == 0
        ctx_md = capsys.readouterr().out
        assert "Referenced Issues (Cross-Forge Lookup)" in ctx_md
        assert "forgejo_issue#9876" in ctx_md
        assert "Kerberos PKINIT fails with FIPS mode enabled" in ctx_md
        # Contributor note resolved via GitHub handle alias!
        assert "missing-ipatest" in ctx_md
        assert "ipatests coverage" in ctx_md

        # 3. Tool lookup for Codeberg issue by ID
        assert main(["--data-dir", data_dir, "tools", "call", "get_issue_by_id", "--args", '{"issue_id": "9876"}']) == 0
        tool_out = json.loads(capsys.readouterr().out)
        assert tool_out["ok"] is True
        assert tool_out["result"][0]["source_kind"] == "forgejo_issue"
        assert tool_out["result"][0]["external_id"] == "9876"
