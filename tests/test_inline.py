from __future__ import annotations

import urllib.error
from types import SimpleNamespace

from rrm.forges import create_forge_adapter
from rrm.web.inline import inline_comments, new_side_lines
from test_forges_rest import MockForge, adapter, mock  # noqa: F401

DIFF = """\
diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -10,4 +10,5 @@ def f():
 ctx
-old
+new1
+new2
 tail
diff --git a/gone.py b/gone.py
--- a/gone.py
+++ /dev/null
@@ -1,1 +0,0 @@
-x
"""


def finding(path: str, line: int | None, msg: str = "bad", suggestion: str = "") -> SimpleNamespace:
    return SimpleNamespace(finding_id=f"{path}:{line}", file_path=path, line=line, severity="high", message=msg, suggestion=suggestion)


def test_new_side_lines_follow_hunk_offsets() -> None:
    assert new_side_lines(DIFF) == {"a.py": {10, 11, 12, 13}}  # removed lines and deleted files have no new-side line


def test_only_findings_inside_the_diff_become_comments() -> None:
    got = inline_comments([finding("a.py", 11, suggestion="fix"), finding("a.py", 99), finding("a.py", None), finding("b.py", 11)], DIFF)
    assert [(c["path"], c["line"]) for c in got] == [("a.py", 11)] and "Suggestion: fix" in got[0]["body"]


COMMENTS = [{"path": "a.py", "line": 11, "body": "bad"}]


def test_github_sends_one_review_with_line_comments(mock: MockForge) -> None:  # noqa: F811
    mock.responses[("POST", "/api/v3/repos/acme/demo/pulls/7/reviews")] = {"id": 5}
    r = adapter("github", mock, "acme/demo").post_review_inline("7", "body", "request_changes", COMMENTS)
    assert r["inline"] == 1
    sent = mock.sent()[-1][2]
    assert sent["event"] == "REQUEST_CHANGES" and sent["comments"] == [{"path": "a.py", "line": 11, "side": "RIGHT", "body": "bad"}]


def test_github_rejection_falls_back_to_a_body_with_the_comments(mock: MockForge) -> None:  # noqa: F811
    mock.failures.append((422, {}))
    mock.responses[("POST", "/api/v3/repos/acme/demo/pulls/7/reviews")] = {"id": 6}
    r = adapter("github", mock, "acme/demo").post_review_inline("7", "body", "comment", COMMENTS)
    assert r["inline_fallback"] is True
    assert "`a.py:11`: bad" in mock.sent()[-1][2]["body"]


def test_gitlab_posts_a_discussion_per_comment_and_keeps_failures_in_the_note(mock: MockForge) -> None:  # noqa: F811
    base = "/api/v4/projects/acme%2Fdemo/merge_requests/7"
    mock.responses[("GET", f"{base}/versions")] = [{"base_commit_sha": "b", "head_commit_sha": "h", "start_commit_sha": "s"}]
    mock.responses[("POST", f"{base}/notes")] = {"id": 3}
    mock.responses[("POST", f"{base}/discussions")] = {"id": 4}
    r = adapter("gitlab", mock, "acme/demo").post_review_inline("7", "body", "comment", COMMENTS)
    assert r["inline"] == 1
    disc = next(j for m, p, j in mock.sent() if p.endswith("/discussions"))
    assert disc["position"]["new_line"] == 11 and disc["position"]["head_sha"] == "h"
    mock.responses.pop(("POST", f"{base}/discussions"))  # now every discussion is refused
    r = adapter("gitlab", mock, "acme/demo").post_review_inline("7", "body", "comment", COMMENTS)
    assert r["inline_failed"] == 1 and "`a.py:11`" in mock.sent()[-1][2]["body"]


def test_without_comments_or_a_token_the_plain_review_is_posted(mock: MockForge) -> None:  # noqa: F811
    mock.responses[("POST", "/api/v3/repos/acme/demo/pulls/7/reviews")] = {"id": 5}
    adapter("github", mock, "acme/demo").post_review_inline("7", "body", "comment", [])
    assert "comments" not in mock.sent()[-1][2]


def test_suggestion_fence_starts_its_own_line_on_a_line_comment_and_is_plain_code_in_the_body() -> None:
    from rrm.forges import format_review_markdown
    from rrm.models import ReviewFinding, ReviewRecord

    sugg = "use a constant ```suggestion\n    return 1\n```"
    body = inline_comments([finding("a.py", 11, suggestion=sugg)], DIFF)[0]["body"]
    assert "\n```suggestion\n    return 1\n```" in body  # a forge applies the fence only when it starts a line

    f = ReviewFinding(finding_id="f", submission_id="s", review_id="r", severity="high", category="style", pattern_key="k",
                      file_path="a.py", line=11, message="m", suggestion=sugg)
    rec = ReviewRecord(review_id="r", submission_id="s", created_at="t", mode="hybrid", model="m", verdict="comment", summary="s",
                       findings=[f])
    md = format_review_markdown(rec)
    assert "```" not in md and "`return 1`" in md  # the body cannot apply a suggestion, so it shows plain code
