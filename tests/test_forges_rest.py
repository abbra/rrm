"""Forge REST adapters against a local mock server: URLs, methods, auth headers and payloads."""

from __future__ import annotations

import json
import secrets
import threading
import urllib.parse
from urllib.parse import parse_qs, urlparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from rrm.forges import create_forge_adapter
from rrm.topics import TopicClassifier

DIFF = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1,2 @@\n x = 1\n+y = 2\n"


class MockForge:
    """Records every request; replies from a path->body table (JSON, or text for the diff)."""

    def __init__(self) -> None:
        self.token = secrets.token_urlsafe(24)
        self.requests: list[dict[str, Any]] = []
        self.responses: dict[tuple[str, str], Any] = {
            ("GET", "/rest/parameters"): {"parameters": {"defaultpriority": "P3"}},
        }
        self.failures: list[tuple[int, dict[str, str]]] = []  # consumed first, one per request
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def _serve(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                outer.requests.append({"method": self.command, "path": self.path, "headers": dict(self.headers),
                                       "json": json.loads(raw) if raw else None})
                if outer.failures:
                    code, hdrs = outer.failures.pop(0)
                    self.send_response(code)
                    for k, v in hdrs.items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                key = (self.command, self.path.split("?")[0])
                if key not in outer.responses:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = outer.responses[key]
                if callable(body):  # dynamic reply computed from the query string
                    body = body(parse_qs(urlparse(self.path).query))
                data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_PATCH = _serve

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def sent(self) -> list[tuple[str, str, Any]]:
        return [(r["method"], r["path"], r["json"]) for r in self.requests]


@pytest.fixture
def mock():
    m = MockForge()
    yield m
    m.srv.shutdown()


def adapter(forge: str, mock: MockForge, repo: str):
    return create_forge_adapter(forge, repo=repo, host=mock.url, token=mock.token, use_cli=False)


def test_github_pr_and_issue_operations_end_to_end(mock: MockForge) -> None:
    pr = {"number": 7, "title": "Fix loader", "body": "desc", "user": {"login": "alice"}, "labels": [{"name": "bug"}],
          "created_at": "2026-01-01T00:00:00Z", "html_url": "http://x/pull/7", "base": {"ref": "main"}, "head": {"ref": "fix"}}
    mock.responses.update({
        ("GET", "/api/v3/repos/acme/demo/pulls/7"): pr,
        ("GET", "/api/v3/repos/acme/demo/issues"): [
            {"number": 1, "title": "Crash", "body": "b", "state": "open", "user": {"login": "bob"}, "labels": [{"name": "bug"}],
             "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-02T00:00:00Z", "html_url": "http://x/issues/1"},
            {"number": 7, "title": "a PR listed as issue", "pull_request": {}, "labels": []}],
        ("POST", "/api/v3/repos/acme/demo/pulls/7/reviews"): {"id": 11},
        ("POST", "/api/v3/repos/acme/demo/issues/1/comments"): {"id": 22},
        ("POST", "/api/v3/repos/acme/demo/issues/1/labels"): [{"name": "duplicate"}],
        ("PATCH", "/api/v3/repos/acme/demo/issues/1"): {"state": "closed"},
    })
    gh = adapter("github", mock, "acme/demo")
    clf = TopicClassifier()

    sub = gh.fetch_submission("7", clf)
    assert (sub.submission_id, sub.author_name, sub.base_ref) == ("github-pr-7", "alice", "main")
    # the diff is requested with the diff media type on the same URL
    diff_req = [r for r in mock.requests if r["path"] == "/api/v3/repos/acme/demo/pulls/7"][-1]
    assert diff_req["headers"]["Accept"] == "application/vnd.github.v3.diff"

    issues = gh.fetch_issues(clf, state="open", limit=5)
    assert [i.external_id for i in issues] == ["1"]  # PRs are filtered out of the issue list
    assert mock.requests[-1]["path"] == "/api/v3/repos/acme/demo/issues?state=open&per_page=5&page=1"

    mock.requests.clear()
    assert gh.post_review_body("7", "LGTM?", "request_changes")["id"] == 11
    assert gh.post_issue_comment("1", "dup of #3")["id"] == 22
    gh.add_issue_labels("1", ["duplicate", "topic:auth"])
    gh.close_issue("1")
    assert mock.sent() == [
        ("POST", "/api/v3/repos/acme/demo/pulls/7/reviews", {"body": "LGTM?", "event": "REQUEST_CHANGES"}),
        ("POST", "/api/v3/repos/acme/demo/issues/1/comments", {"body": "dup of #3"}),
        ("POST", "/api/v3/repos/acme/demo/issues/1/labels", {"labels": ["duplicate", "topic:auth"]}),
        ("PATCH", "/api/v3/repos/acme/demo/issues/1", {"state": "closed"}),
    ]
    assert all(r["headers"]["Authorization"] == f"Bearer {mock.token}" for r in mock.requests)


@pytest.mark.parametrize("verdict,event", [("approve", "APPROVE"), ("comment", "COMMENT"), ("request_changes", "REQUEST_CHANGES")])
def test_github_review_verdict_maps_to_event(mock: MockForge, verdict: str, event: str) -> None:
    mock.responses[("POST", "/api/v3/repos/o/r/pulls/1/reviews")] = {"id": 1}
    adapter("github", mock, "o/r").post_review_body("1", "x", verdict)
    assert mock.requests[-1]["json"]["event"] == event


def test_github_http_error_surfaces(mock: MockForge) -> None:
    import urllib.error

    with pytest.raises(urllib.error.HTTPError) as exc:
        adapter("github", mock, "o/r").close_issue("404")  # mock has no such route
    assert exc.value.code == 404


def test_gitlab_issue_operations(mock: MockForge) -> None:
    base = "/api/v4/projects/grp%2Fproj/issues/5"
    mock.responses.update({("POST", base + "/notes"): {"id": 9}, ("PUT", base): {}})
    gl = adapter("gitlab", mock, "grp/proj")
    assert gl.post_issue_comment("5", "hello")["id"] == 9
    gl.add_issue_labels("5", ["a", "b"])
    gl.close_issue("5")
    assert mock.sent() == [("POST", base + "/notes", {"body": "hello"}),
                           ("PUT", base, {"add_labels": "a,b"}),
                           ("PUT", base, {"state_event": "close"})]
    assert mock.requests[0]["headers"]["Private-Token"] == mock.token


def test_forgejo_issue_operations(mock: MockForge) -> None:
    base = "/api/v1/repos/o/r/issues/3"
    mock.responses.update({("POST", base + "/comments"): {"id": 4}, ("POST", base + "/labels"): [], ("PATCH", base): {}})
    fj = adapter("forgejo", mock, "o/r")
    assert fj.post_issue_comment("3", "hi")["id"] == 4
    fj.add_issue_labels("3", ["x"])
    fj.close_issue("3")
    assert [(m, p) for m, p, _ in mock.sent()] == [("POST", base + "/comments"), ("POST", base + "/labels"), ("PATCH", base)]
    assert mock.requests[-1]["json"] == {"state": "closed"}


def test_github_issue_listing_paginates_and_respects_limit(mock: MockForge) -> None:
    def issue(n: int, pr: bool = False) -> dict[str, Any]:
        d: dict[str, Any] = {"number": n, "title": f"t{n}", "state": "open", "user": {"login": "u"}, "labels": [],
             "comments": 2}  # the real REST API returns a count, not a list
        return {**d, "pull_request": {}} if pr else d

    # page 1 is full (2 issues + 1 PR = per_page 3), page 2 is short and ends the listing
    pages = {"1": [issue(1), issue(2), issue(100, pr=True)], "2": [issue(3)]}
    mock.responses[("GET", "/api/v3/repos/o/r/issues")] = lambda query: pages.get(query.get("page", ["1"])[0], [])
    gh = adapter("github", mock, "o/r")
    assert [i.external_id for i in gh.fetch_issues(TopicClassifier(), state="open", limit=3)] == ["1", "2", "3"]
    assert [r["path"].split("?")[1] for r in mock.requests] == ["state=open&per_page=3&page=1", "state=open&per_page=3&page=2"]

    mock.requests.clear()  # limit reached on page 1: no second request
    assert [i.external_id for i in gh.fetch_issues(TopicClassifier(), state="open", limit=2)] == ["1", "2"]
    assert len(mock.requests) == 1


def _paged_issues(mock: MockForge, route: str, cap: int, total: int, per_key: str) -> None:
    """Serve `total` issues; the server clamps the requested page size to `cap`, like real forges."""
    def reply(query: dict[str, list[str]]) -> list[dict[str, Any]]:
        size = min(int(query[per_key][0]), cap)
        start = (int(query["page"][0]) - 1) * size
        return [{"number": n, "iid": n, "title": f"t{n}", "state": "open", "user": {"login": "u"}, "labels": []}
                for n in range(start + 1, min(start + size, total) + 1)]
    mock.responses[("GET", route)] = reply


def test_gitlab_issue_listing_paginates(mock: MockForge) -> None:
    _paged_issues(mock, "/api/v4/projects/g%2Fp/issues", cap=100, total=230, per_key="per_page")
    got = adapter("gitlab", mock, "g/p").fetch_issues(TopicClassifier(), state="all", limit=150)
    assert [i.external_id for i in got] == [str(n) for n in range(1, 151)]
    assert [r["path"].split("?")[1] for r in mock.requests] == [
        "state=all&per_page=100&page=1", "state=all&per_page=100&page=2"]


def test_forgejo_issue_listing_paginates_with_server_page_cap(mock: MockForge) -> None:
    _paged_issues(mock, "/api/v1/repos/o/r/issues", cap=50, total=120, per_key="limit")
    got = adapter("forgejo", mock, "o/r").fetch_issues(TopicClassifier(), state="open", limit=500)
    assert len(got) == 120 and got[-1].external_id == "120"  # ends on the short third page
    assert len(mock.requests) == 3 and "limit=50&page=3" in mock.requests[-1]["path"]


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    from rrm import forges

    recorded: list[float] = []
    monkeypatch.setattr(forges, "_sleep", recorded.append)
    return recorded


def test_rate_limited_get_honours_retry_after_then_succeeds(mock: MockForge, sleeps: list[float]) -> None:
    mock.responses[("GET", "/api/v3/repos/o/r/issues")] = []
    mock.failures = [(429, {"Retry-After": "7"}), (429, {})]
    assert adapter("github", mock, "o/r").fetch_issues(TopicClassifier(), state="open", limit=5) == []
    assert sleeps == [7.0, 2.0]  # Retry-After wins; without it, exponential backoff (2**attempt)
    assert len(mock.requests) == 3


def test_github_secondary_limit_403_waits_for_reset(mock: MockForge, sleeps: list[float]) -> None:
    import time

    mock.responses[("POST", "/api/v3/repos/o/r/issues/1/comments")] = {"id": 3}
    mock.failures = [(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time()) + 20)})]
    assert adapter("github", mock, "o/r").post_issue_comment("1", "x")["id"] == 3
    assert 18 <= sleeps[0] <= 20
    assert [r["method"] for r in mock.requests] == ["POST", "POST"]  # a rate-limited POST was not processed: safe to resend


def test_plain_403_and_4xx_are_not_retried(mock: MockForge, sleeps: list[float]) -> None:
    import urllib.error

    for code in (403, 401, 404):
        mock.requests.clear()
        mock.failures = [(code, {})]
        with pytest.raises(urllib.error.HTTPError) as exc:
            adapter("github", mock, "o/r").close_issue("1")
        assert exc.value.code == code and len(mock.requests) == 1
    assert sleeps == []


def test_server_errors_retry_get_but_never_post(mock: MockForge, sleeps: list[float]) -> None:
    import urllib.error

    mock.responses[("GET", "/api/v4/projects/g%2Fp/issues")] = []
    mock.failures = [(503, {})]
    adapter("gitlab", mock, "g/p").fetch_issues(TopicClassifier(), limit=5)
    assert sleeps == [1.0]

    mock.requests.clear()
    mock.failures = [(503, {})]
    with pytest.raises(urllib.error.HTTPError):  # may have been processed; resending could double-post
        adapter("gitlab", mock, "g/p").post_issue_comment("1", "x")
    assert len(mock.requests) == 1


def test_gives_up_after_max_attempts_and_on_long_waits(mock: MockForge, sleeps: list[float]) -> None:
    import urllib.error

    mock.failures = [(429, {})] * 10
    with pytest.raises(urllib.error.HTTPError) as exc:
        adapter("forgejo", mock, "o/r").close_issue("1")
    assert exc.value.code == 429 and len(mock.requests) == 4 and sleeps == [1.0, 2.0, 4.0]

    mock.requests.clear()
    sleeps.clear()
    mock.failures = [(429, {"Retry-After": "3600"})]  # an hour: fail fast instead of parking the worker
    with pytest.raises(urllib.error.HTTPError):
        adapter("forgejo", mock, "o/r").close_issue("1")
    assert len(mock.requests) == 1 and sleeps == []


def test_bitbucket_pr_issue_operations(mock: MockForge) -> None:
    base = "/2.0/repositories/w/r"
    mock.responses.update({
        ("GET", f"{base}/pullrequests/3"): {"id": 3, "title": "Fix", "description": "d", "author": {"nickname": "amy"},
                                            "created_on": "2026-01-01T00:00:00Z", "source": {"branch": {"name": "fix"}},
                                            "destination": {"branch": {"name": "main"}},
                                            "links": {"html": {"href": "http://x/pr/3"}}},
        ("GET", f"{base}/pullrequests/3/diff"): DIFF,
        ("POST", f"{base}/pullrequests/3/comments"): {"id": 9},
        ("POST", f"{base}/issues/1/comments"): {"id": 10},
        ("PUT", f"{base}/issues/1"): {},
        ("GET", f"{base}/issues"): lambda q: {"values": [
            {"id": n, "title": f"t{n}", "state": "resolved" if n == 2 else "new", "content": {"raw": "b"},
             "reporter": {"nickname": "bob"}} for n in range(1, 4)]},
    })
    bb = adapter("bitbucket", mock, "w/r")
    sub = bb.fetch_submission("3", TopicClassifier())
    assert (sub.author_name, sub.base_ref, sub.head_ref, sub.files_changed) == ("amy", "main", "fix", ["a.py"])
    assert bb.post_review_body("3", "hi")["id"] == 9
    bb.post_issue_comment("1", "c")
    assert bb.add_issue_labels("1", ["x"])["skipped"]
    bb.close_issue("1")
    got = bb.fetch_issues(TopicClassifier(), limit=50)
    assert [(i.external_id, i.status) for i in got] == [("1", "open"), ("2", "closed"), ("3", "open")]
    sent = mock.sent()
    assert ("POST", f"{base}/pullrequests/3/comments", {"content": {"raw": "hi"}}) in sent
    assert ("PUT", f"{base}/issues/1", {"state": "closed"}) in sent
    assert mock.requests[0]["headers"]["Authorization"] == f"Bearer {mock.token}"


def test_gitlab_ratelimit_reset_header_without_x_prefix(mock: MockForge, sleeps: list[float]) -> None:
    import time

    mock.responses[("GET", "/api/v4/projects/g%2Fp/issues")] = []
    mock.failures = [(403, {"RateLimit-Remaining": "0", "RateLimit-Reset": str(int(time.time()) + 9)})]
    adapter("gitlab", mock, "g/p").fetch_issues(TopicClassifier(), state="open", limit=5)
    assert len(sleeps) == 1 and 7 <= sleeps[0] <= 9


def _fake_cli(monkeypatch: pytest.MonkeyPatch, replies: list[Any], calls: list[list[str]]) -> None:
    import subprocess

    from rrm import forges

    def run(cmd: list[str], **kw: Any) -> Any:
        calls.append(cmd)
        r = replies.pop(0)
        if isinstance(r, str) and r.startswith("ERR:"):
            raise subprocess.CalledProcessError(1, cmd, output="", stderr=r[4:])
        return subprocess.CompletedProcess(cmd, 0, stdout=r, stderr="")

    monkeypatch.setattr(forges.subprocess, "run", run)
    monkeypatch.setattr(forges.shutil, "which", lambda name: "/bin/" + name)


def test_cli_retries_rate_limits_but_not_other_errors(monkeypatch: pytest.MonkeyPatch, sleeps: list[float]) -> None:
    import subprocess

    from rrm.forges import _run_cli

    calls: list[list[str]] = []
    _fake_cli(monkeypatch, ["ERR:HTTP 429: API rate limit exceeded", "ERR:too many requests", "ok"], calls)
    assert _run_cli(["gh", "x"]) == "ok" and sleeps == [1.0, 2.0] and len(calls) == 3
    _fake_cli(monkeypatch, ["ERR:HTTP 404: Not Found", "ok"], calls := [])
    with pytest.raises(subprocess.CalledProcessError):
        _run_cli(["gh", "x"])
    assert len(calls) == 1


def test_glab_cli_issue_listing_paginates(monkeypatch: pytest.MonkeyPatch) -> None:
    page = lambda a, b: json.dumps([{"iid": n, "title": f"t{n}", "state": "opened", "labels": [], "author": {"username": "u"}}
                                    for n in range(a, b)])
    calls: list[list[str]] = []
    _fake_cli(monkeypatch, [page(1, 101), page(101, 131)], calls)
    got = create_forge_adapter("gitlab", repo="g/p").fetch_issues(TopicClassifier(), state="open", limit=500)
    assert len(got) == 130
    assert [c[c.index("--page") + 1] for c in calls] == ["1", "2"] and "100" in calls[0]


def test_bitbucket_retired_issue_api_is_a_clear_permanent_error(mock: MockForge) -> None:
    from rrm.forges import ForgeUnsupported

    bb = adapter("bitbucket", mock, "w/r")
    for call in (lambda: bb.fetch_issues(TopicClassifier()), lambda: bb.post_issue_comment("1", "x"), lambda: bb.close_issue("1")):
        mock.failures.append((410, {}))
        with pytest.raises(ForgeUnsupported, match="retired its issue API"):
            call()
    mock.failures.append((500, {}))  # other errors are not rewritten (and would be retried by the job runner)
    with pytest.raises(Exception) as err:
        bb.fetch_issues(TopicClassifier())
    assert not isinstance(err.value, ForgeUnsupported)


@pytest.mark.parametrize("forge,repo,update", [("github", "acme/demo", "PATCH"), ("forgejo", "acme/demo", "PATCH"),
                                               ("gitlab", "acme/demo", "PUT"), ("bitbucket", "acme/demo", "PUT")])
def test_register_webhook_creates_then_updates_in_place(mock: MockForge, forge: str, repo: str, update: str) -> None:
    from urllib.parse import urlparse
    secret, new_secret = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    a = adapter(forge, mock, repo)
    path = urlparse(a._hooks_api()).path
    hook = {"url": "https://rrm.example/hooks/demo", "config": {"url": "https://rrm.example/hooks/demo"}}
    hook.update({"uuid": "{u-1}"} if forge == "bitbucket" else {"id": 5})
    empty = {"values": []} if forge == "bitbucket" else []
    mock.responses[("GET", path)] = empty
    mock.responses[("POST", path)] = hook
    res = a.register_webhook("https://rrm.example/hooks/demo", secret)
    assert res["created"] is True
    method, _, body = mock.sent()[-1]
    assert method == "POST"
    assert secret in json.dumps(body) and "https://rrm.example/hooks/demo" in json.dumps(body)
    # an existing hook for the same URL is updated, not duplicated
    hid = "%7Bu-1%7D" if forge == "bitbucket" else "5"
    mock.responses[("GET", path)] = {"values": [hook]} if forge == "bitbucket" else [hook]
    mock.responses[(update, f"{path}/{hid}")] = {}
    mock.requests.clear()
    assert a.register_webhook("https://rrm.example/hooks/demo", new_secret)[ "created"] is False
    assert [m for m, _, _ in mock.sent()] == ["GET", update]
    assert new_secret in json.dumps(mock.sent()[-1][2])


def test_every_forge_lists_open_prs_with_the_head_commit(mock: MockForge) -> None:
    gh = {"number": 3, "title": "t", "user": {"login": "al"}, "draft": True, "labels": [{"name": "x"}], "head": {"sha": "abc"}}
    mock.responses.update({
        ("GET", "/api/v3/repos/o/r/pulls"): [gh],
        ("GET", "/api/v1/repos/o/r/pulls"): [gh],
        ("GET", "/api/v4/projects/o%2Fr/merge_requests"): [{"iid": 3, "title": "t", "author": {"username": "al"}, "work_in_progress": True,
                                                            "labels": ["x"], "sha": "abc"}],
        ("GET", "/2.0/repositories/o/r/pullrequests"): {"values": [{"id": 3, "title": "t", "author": {"nickname": "al"},
                                                                     "source": {"commit": {"hash": "abc"}}}]}})
    want = {"ref": "3", "version": "abc", "title": "t", "author": "al"}
    for forge in ("github", "forgejo", "gitlab", "bitbucket"):
        [pr] = adapter(forge, mock, "o/r").list_open_prs()
        assert {k: pr[k] for k in want} == want, forge
        assert pr["draft"] is (forge != "bitbucket"), forge


def test_every_forge_lists_pr_commits_oldest_first(mock: MockForge) -> None:
    gh = [{"sha": "s1", "commit": {"message": "one"}}, {"sha": "s2", "commit": {"message": "two"}}]
    mock.responses.update({
        ("GET", "/api/v3/repos/o/r/pulls/3/commits"): gh,
        ("GET", "/api/v1/repos/o/r/pulls/3/commits"): gh,
        ("GET", "/api/v4/projects/o%2Fr/merge_requests/3/commits"): [{"id": "s2", "message": "two"}, {"id": "s1", "message": "one"}],
        ("GET", "/2.0/repositories/o/r/pullrequests/3/commits"): {"values": [{"hash": "s2", "message": "two"}, {"hash": "s1", "message": "one"}]}})
    for forge in ("github", "forgejo", "gitlab", "bitbucket"):
        assert adapter(forge, mock, "o/r").fetch_commits("3") == [{"sha": "s1", "message": "one"}, {"sha": "s2", "message": "two"}], forge


def test_every_forge_reports_ci_state(mock: MockForge) -> None:
    pr = {"head": {"sha": "abc"}}
    mock.responses.update({
        ("GET", "/api/v3/repos/o/r/pulls/3"): pr,
        ("GET", "/api/v3/repos/o/r/commits/abc/check-runs"): {"check_runs": [
            {"name": "a", "status": "completed", "conclusion": "failure"}, {"name": "b", "status": "queued"},
            {"name": "c", "status": "completed", "conclusion": "success"}]},
        ("GET", "/api/v1/repos/o/r/pulls/3"): pr,
        ("GET", "/api/v1/repos/o/r/commits/abc/status"): {"statuses": [
            {"context": "a", "status": "failure"}, {"context": "b", "status": "pending"}, {"context": "c", "status": "success"}]},
        ("GET", "/api/v4/projects/o%2Fr/merge_requests/3/pipelines"): [{"status": "failed"}, {"status": "success"}],
        ("GET", "/2.0/repositories/o/r/pullrequests/3/statuses"): {"values": [
            {"name": "a", "state": "FAILED"}, {"name": "b", "state": "INPROGRESS"}, {"name": "c", "state": "SUCCESSFUL"}]}})
    want = [("a", "failure"), ("b", "pending"), ("c", "success")]
    for forge in ("github", "forgejo", "bitbucket"):
        assert [(c["name"], c["state"]) for c in adapter(forge, mock, "o/r").fetch_ci("3")] == want, forge
    assert adapter("gitlab", mock, "o/r").fetch_ci("3") == [{"name": "pipeline", "state": "failure"}]


def test_reviewers_are_requested_on_github_gitlab_and_forgejo(mock: MockForge) -> None:
    mock.responses.update({
        ("POST", "/api/v3/repos/o/r/pulls/3/requested_reviewers"): {}, ("POST", "/api/v1/repos/o/r/pulls/3/requested_reviewers"): {},
        ("GET", "/api/v4/users"): [{"id": 77}], ("PUT", "/api/v4/projects/o%2Fr/merge_requests/3"): {}})
    for forge in ("github", "forgejo", "gitlab"):
        assert adapter(forge, mock, "o/r").request_reviewers("3", ["bob"])["reviewers"] == ["bob"]
    assert {"reviewers": ["bob"]} in [s[2] for s in mock.sent()]
    assert {"reviewer_ids": [77]} in [s[2] for s in mock.sent()]
    from rrm.forges import ForgeUnsupported
    with pytest.raises(ForgeUnsupported):
        adapter("bitbucket", mock, "o/r").request_reviewers("3", ["bob"])


def test_gerrit_change_review_roundtrip(mock: MockForge) -> None:
    import base64

    patch = "From abc\nSubject: [PATCH] Fix loader\n\n---\n" + DIFF
    mock.responses.update({
        ("GET", "/a/changes/acme%2Fdemo~5"): ")]}'\n" + json.dumps({
            "_number": 5, "subject": "Fix loader", "owner": {"username": "alice", "email": "a@x"}, "branch": "main",
            "current_revision": "r1", "created": "2026-01-01", "revisions": {"r1": {"commit": {"message": "Fix loader\n\nlong text"}}}}),
        ("GET", "/a/changes/5/revisions/current/patch"): base64.b64encode(patch.encode()).decode(),
        ("GET", "/a/changes/"): ")]}'\n" + json.dumps([{"_number": 5, "subject": "Fix loader", "current_revision": "r1", "owner": {"username": "alice"}}]),
        ("POST", "/a/changes/5/revisions/current/review"): ")]}'\n{}",
    })
    g = create_forge_adapter("gerrit", repo="acme/demo", host=mock.url, token=f"alice:{mock.token}", use_cli=False)
    sub = g.fetch_submission("5", TopicClassifier())
    assert (sub.author_name, sub.files_changed, sub.description, sub.base_ref) == ("alice", ["a.py"], "long text", "main")
    assert mock.requests[0]["headers"]["Authorization"].startswith("Basic ")
    assert g.list_open_prs()[0] == {"ref": "5", "version": "r1", "title": "Fix loader", "author": "alice", "draft": False, "labels": []}
    assert "status%3Aopen" in mock.requests[-1]["path"] or "status:open" in mock.requests[-1]["path"]
    g.post_review_inline("5", "summary", "comment", [{"path": "a.py", "line": 2, "body": "nit"}])
    assert mock.sent()[-1] == ("POST", "/a/changes/5/revisions/current/review",
                               {"message": "summary", "comments": {"a.py": [{"line": 2, "message": "nit"}]}})
    from rrm.forges import ForgeUnsupported

    with pytest.raises(ForgeUnsupported):
        g.fetch_issues(TopicClassifier())


def test_azure_devops_pr_diff_is_rebuilt_from_file_contents(mock: MockForge) -> None:
    base = "/acme/demo/_apis/git/repositories/repo"
    mock.responses.update({
        ("GET", f"{base}/pullRequests/9"): {"pullRequestId": 9, "title": "Fix", "description": "d", "createdBy": {"uniqueName": "al@x"},
                                            "sourceRefName": "refs/heads/fix", "targetRefName": "refs/heads/main"},
        ("GET", f"{base}/pullRequests/9/iterations"): {"value": [{"id": 1, "commonRefCommit": {"commitId": "B"}, "sourceRefCommit": {"commitId": "H"}}]},
        ("GET", f"{base}/pullRequests/9/iterations/1/changes"): {"changeEntries": [
            {"changeType": "edit", "item": {"path": "/src/a.py"}}, {"changeType": "add", "item": {"path": "/new.py"}}]},
        ("GET", f"{base}/items"): lambda q: {("/src/a.py", "B"): "x = 1\n", ("/src/a.py", "H"): "x = 1\ny = 2\n",
                                              ("/new.py", "H"): "z = 3\n"}[(q["path"][0], q["versionDescriptor.version"][0])],
        ("POST", f"{base}/pullRequests/9/threads"): {"id": 4},
    })
    a = create_forge_adapter("azure", repo="demo/repo", host=mock.url + "/acme", token=mock.token, use_cli=False)
    sub = a.fetch_submission("9", TopicClassifier())
    assert sub.files_changed == ["src/a.py", "new.py"] and "+y = 2" in sub.diff_text and "--- /dev/null" in sub.diff_text
    assert (sub.author_name, sub.base_ref, sub.head_ref) == ("al@x", "main", "fix")
    assert mock.requests[0]["headers"]["Authorization"].startswith("Basic ")
    assert "api-version=7.1" in mock.requests[0]["path"]
    mock.requests.clear()
    a.post_review_inline("9", "summary", "comment", [{"path": "src/a.py", "line": 2, "body": "nit"}])
    inline = mock.sent()[0][2]
    assert inline["threadContext"]["filePath"] == "/src/a.py" and inline["threadContext"]["rightFileStart"]["line"] == 2


def test_file_text_at_the_pr_head_on_github_gitlab_and_forgejo(mock: MockForge) -> None:
    mock.responses.update({
        ("GET", "/api/v3/repos/o/r/pulls/3"): {"head": {"sha": "abc"}}, ("GET", "/api/v3/repos/o/r/contents/src/a.py"): "gh text\n",
        ("GET", "/api/v1/repos/o/r/pulls/3"): {"head": {"sha": "abc"}}, ("GET", "/api/v1/repos/o/r/raw/src/a.py"): "fj text\n",
        ("GET", "/api/v4/projects/o%2Fr/merge_requests/3"): {"diff_refs": {"head_sha": "abc"}},
        ("GET", "/api/v4/projects/o%2Fr/repository/files/src%2Fa.py/raw"): "gl text\n"})
    for forge, text in (("github", "gh text\n"), ("forgejo", "fj text\n"), ("gitlab", "gl text\n")):
        a = adapter(forge, mock, "o/r")
        assert a.fetch_file("3", "src/a.py") == text, forge
        assert a.fetch_file("3", "src/missing.py") is None, forge  # 404: deleted or never existed
    assert any(r["path"].endswith("ref=abc") for r in mock.requests)  # asked for the head commit, not the default branch
    mock.responses[("GET", "/api/v3/repos/o/r/contents/bin.dat")] = "a\0b"
    assert adapter("github", mock, "o/r").fetch_file("3", "bin.dat") is None  # binary


def test_pull_requests_are_labelled_on_github_gitlab_and_forgejo_but_not_bitbucket(mock: MockForge) -> None:
    from rrm.forges import ForgeUnsupported

    mock.responses.update({("POST", "/api/v3/repos/o/r/issues/3/labels"): [], ("POST", "/api/v1/repos/o/r/issues/3/labels"): [],
                           ("PUT", "/api/v4/projects/o%2Fr/merge_requests/3"): {}})
    for forge in ("github", "forgejo", "gitlab"):
        assert adapter(forge, mock, "o/r").add_pr_labels("3", ["a", "b"])["labels"] == ["a", "b"]
    assert {"labels": ["a", "b"]} in [s[2] for s in mock.sent()] and {"add_labels": "a,b"} in [s[2] for s in mock.sent()]
    with pytest.raises(ForgeUnsupported):
        adapter("bitbucket", mock, "o/r").add_pr_labels("3", ["a"])


def test_gerrit_and_azure_show_suggestions_as_plain_code_and_gerrit_falls_back_when_a_line_is_refused(mock: MockForge) -> None:
    fence = {"path": "a.py", "line": 2, "body": "use this\n```suggestion\ny = 3\n```\n"}
    mock.responses[("POST", "/a/changes/5/revisions/current/review")] = ")]}'\n{}"
    g = create_forge_adapter("gerrit", repo="acme/demo", host=mock.url, token=f"alice:{mock.token}", use_cli=False)
    g.post_review_inline("5", "summary", "comment", [fence])
    msg = mock.sent()[-1][2]["comments"]["a.py"][0]["message"]
    assert "```suggestion" not in msg and "Suggested replacement:\n```\ny = 3\n```" in msg
    mock.requests.clear()
    mock.failures.append((400, {}))  # the refused review: a line outside the change
    res = g.post_review_inline("5", "summary", "comment", [fence])
    assert res["inline_failed"] == 1 and "Line comments" in mock.sent()[-1][2]["message"]
    base = "/acme/demo/_apis/git/repositories/repo"
    mock.responses[("POST", f"{base}/pullRequests/9/threads")] = {"id": 4}
    mock.requests.clear()
    a = create_forge_adapter("azure", repo="demo/repo", host=mock.url + "/acme", token=mock.token, use_cli=False)
    a.post_review_inline("9", "summary", "comment", [fence])
    assert "```suggestion" not in mock.sent()[0][2]["comments"][0]["content"]


def test_configured_bugzilla_cli_uses_environment_key_even_without_cli_tools(mock: MockForge, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from rrm.cli import main
    from rrm.config import ForgeEndpoint, RRMConfig

    monkeypatch.setenv("BUGZILLA_API_KEY", mock.token)
    cfg = RRMConfig(data_dir=tmp_path, forges={"issues": ForgeEndpoint("bugzilla", repo="Samba", host=mock.url, use_cli=False)})
    cfg.save()
    mock.responses["GET", "/rest/bug"] = {"bugs": []}
    assert main(["--data-dir", str(tmp_path), "ingest", "forge"]) == 0
    assert mock.requests[-1]["headers"]["X-Bugzilla-Api-Key"] == mock.token


def test_bugzilla_fetch_issues_filters_by_status_and_owner(mock: MockForge) -> None:
    mock.responses["GET", "/rest/bug"] = {"bugs": []}
    bz = create_forge_adapter("bugzilla", repo="Samba 4.1 and newer", host=mock.url, use_cli=False)
    bz.fetch_issues(TopicClassifier(), state="open", limit=5, statuses=["NEW", "UNCONFIRMED"], assignees=["qa@example.org"])
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(mock.requests[-1]["path"]).query)
    assert query["status"] == ["NEW", "UNCONFIRMED"] and query["assigned_to"] == ["qa@example.org"]
    assert query["product"] == ["Samba 4.1 and newer"]


def test_bugzilla_anonymous_discovery_reuses_cgi_without_server_key(mock: MockForge, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUGZILLA_API_KEY", mock.token)
    product = "Samba 4.1 and newer"
    mock.responses.update({
        ("GET", "/bz/rest.cgi/product"): {"products": [{"name": "TDB"}, {"name": product}]},
        ("GET", "/bz/rest.cgi/bug"): {"bugs": [{"id": 42, "summary": "Example"}]},
        ("GET", "/bz/rest.cgi/bug/42/comment"): {"bugs": {"42": {"comments": []}}},
    })
    bz = create_forge_adapter("bugzilla", repo=product, host=mock.url + "/bz/", use_cli=False)
    assert bz.bugzilla_products() == [product, "TDB"]
    assert bz.fetch_issues(TopicClassifier(), state="closed", limit=1)[0].url == mock.url + "/bz/show_bug.cgi?id=42"
    first, second, listing, comments = mock.requests
    assert first["path"] == "/bz/rest/product?type=selectable&include_fields=name"
    assert second["path"] == "/bz/rest.cgi/product?type=selectable&include_fields=name"
    assert listing["path"].startswith("/bz/rest.cgi/bug?") and "status=__closed__" in listing["path"]
    assert comments["path"].startswith("/bz/rest.cgi/bug/42/comment?")
    assert mock.token not in str(mock.requests)


def test_bugzilla_detects_cgi_before_writes_and_never_replays_them(mock: MockForge) -> None:
    del mock.responses["GET", "/rest/parameters"]
    mock.responses.update({
        ("GET", "/rest.cgi/parameters"): {"parameters": {"defaultpriority": "P3"}},
        ("PUT", "/rest.cgi/bug/3"): {"bugs": []},
        ("GET", "/rest.cgi/bug/3"): {"bugs": [{"id": 3, "flags": []}]},
    })
    bz = adapter("bugzilla", mock, "Samba")
    bz.close_issue("3")
    bz.request_info("3", "user@example.org")
    with pytest.raises(RuntimeError, match="404"):
        bz.post_issue_comment("3", "not replayed")
    assert [(r["method"], r["path"].split("?")[0]) for r in mock.requests] == [
        ("GET", "/rest/parameters"), ("GET", "/rest.cgi/parameters"), ("PUT", "/rest.cgi/bug/3"),
        ("GET", "/rest.cgi/bug/3"), ("PUT", "/rest.cgi/bug/3"), ("POST", "/rest.cgi/bug/3/comment"),
    ]
    assert all(r["headers"]["X-Bugzilla-Api-Key"] == mock.token for r in mock.requests)


def test_bugzilla_write_first_probes_once_and_never_retries_rate_limited_comments(mock: MockForge, sleeps: list[float]) -> None:
    mock.responses["GET", "/rest/version"] = {"version": "5.2"}
    mock.responses["POST", "/rest/bug/3/comment"] = {"id": 14}
    bz = create_forge_adapter("bugzilla", host=mock.url, use_cli=False)
    assert bz.post_issue_comment("3", "hello")["id"] == 14
    mock.failures.append((429, {}))
    with pytest.raises(RuntimeError, match="429"):
        bz.post_issue_comment("3", "do not retry")
    assert [r["path"] for r in mock.requests] == ["/rest/version", "/rest/bug/3/comment", "/rest/bug/3/comment"]
    assert sleeps == []


def test_bugzilla_ignored_key_header_uses_authenticated_rpc_without_url_secrets(mock: MockForge) -> None:
    mock.responses["GET", "/rest/parameters"] = {"parameters": {}}
    replies = iter([
        {"parameters": {"defaultpriority": "P3"}}, {"products": [{"name": "Samba"}]},
        {"bugs": [{"id": 5}, {"id": 7}]}, {"bugs": {"5": {"comments": []}, "7": {"comments": [{"text": "Body"}]}}},
        {"id": 99}, {"bugs": []},
    ])
    mock.responses["POST", "/jsonrpc.cgi"] = lambda q: {"result": next(replies), "error": None}
    bz = adapter("bugzilla", mock, "Samba")
    assert bz.bugzilla_products() == ["Samba"]
    assert [i.body for i in bz.fetch_issues(TopicClassifier(), limit=2)] == ["", "Body"]
    assert bz.post_issue_comment("7", "Reply")["id"] == 99
    bz.close_issue("7")
    assert all(mock.token not in r["path"] for r in mock.requests)
    calls = [r["json"] for r in mock.requests[1:]]
    assert [c["method"] for c in calls] == [
        "Bugzilla.parameters", "Product.get", "Bug.search", "Bug.comments", "Bug.add_comment", "Bug.update",
    ]
    assert all(c["params"][0]["Bugzilla_api_key"] == mock.token for c in calls)
    assert calls[3]["params"][0]["ids"] == ["5", "7"]
    assert calls[4]["params"][0]["id"] == "7" and calls[4]["params"][0]["comment"] == "Reply"
    assert calls[5]["params"][0]["ids"] == ["7"]


def test_bugzilla_does_not_accept_anonymous_or_echo_failed_key(mock: MockForge) -> None:
    mock.responses["GET", "/rest/parameters"] = {"parameters": {}}
    mock.responses["GET", "/rest/product"] = {"products": [{"name": "Public"}]}
    for response in ({"error": {"message": mock.token}}, {"result": {"parameters": {}}}):
        mock.responses["POST", "/jsonrpc.cgi"] = response
        with pytest.raises(RuntimeError, match="API key") as err:
            adapter("bugzilla", mock, "").bugzilla_products()
        assert mock.token not in str(err.value)
    assert not any("/product" in r["path"] for r in mock.requests)


def test_bugzilla_does_not_forward_key_on_redirect(mock: MockForge) -> None:
    mock.failures.append((302, {"Location": mock.url + "/other"}))
    with pytest.raises(RuntimeError):
        adapter("bugzilla", mock, "").bugzilla_products()
    assert mock.requests[1]["path"] == "/other" and "X-Bugzilla-Api-Key" not in mock.requests[1]["headers"]


def test_bugzilla_lists_reads_comments_labels_and_closes_bugs(mock: MockForge) -> None:
    bug = {"id": 5, "summary": "Crash on start", "status": "NEW", "resolution": "", "creator": "bob@example.org", "keywords": ["regression"],
           "whiteboard": "[old]", "creation_time": "2026-01-01T00:00:00Z", "last_change_time": "2026-01-02T00:00:00Z"}
    mock.responses.update({
        ("GET", "/rest/bug"): lambda q: {"bugs": [bug, {**bug, "id": 6, "status": "RESOLVED", "resolution": "FIXED"}]},
        ("GET", "/rest/bug/5"): {"bugs": [bug]},
        ("GET", "/rest/bug/5/comment"): {"bugs": {"5": {"comments": [{"count": 0, "text": "It crashes."}, {"count": 1, "text": "me too"}]},
                                                 "6": {"comments": [{"text": "Second bug."}]}}},
        ("POST", "/rest/bug/5/comment"): {"id": 77},
        ("PUT", "/rest/bug/5"): {"bugs": []},
    })
    bz = create_forge_adapter("bugzilla", repo="Red Hat Linux", host=mock.url, token=mock.token, use_cli=False)
    got = bz.fetch_issues(TopicClassifier(), state="open", limit=10)
    assert [(i.external_id, i.status, i.body) for i in got] == [("5", "open", "It crashes."), ("6", "closed", "Second bug.")]
    assert got[0].labels == ["regression", "old"] and got[0].source_kind == "bugzilla_issue"
    assert got[0].url == f"{mock.url}/show_bug.cgi?id=5"
    probe, listing, comments = mock.requests
    assert probe["path"] == "/rest/parameters?include_fields=defaultpriority"
    assert comments["path"] == "/rest/bug/5/comment?ids=6&include_fields=text"
    assert "product=Red%20Hat%20Linux" in listing["path"] and "status=__open__" in listing["path"]
    assert listing["headers"]["X-Bugzilla-Api-Key"] == mock.token
    assert bz.fetch_issue("5", TopicClassifier()).title == "Crash on start"

    mock.requests.clear()
    assert bz.post_issue_comment("5", "looks like #3")["id"] == 77
    assert bz.add_issue_labels("5", ["old", "topic:auth"])["labels"] == ["topic:auth"]  # a tag already there is not repeated
    bz.close_issue("5", duplicate_of="#3")
    bz.close_issue("5", duplicate_of="other-project#9")  # not a bug of this server
    assert [(m, p.split("?")[0], b) for m, p, b in mock.sent() if m != "GET"] == [
        ("POST", "/rest/bug/5/comment", {"comment": "looks like #3"}),
        ("PUT", "/rest/bug/5", {"whiteboard": "[old] [topic:auth]"}),
        ("PUT", "/rest/bug/5", {"status": "RESOLVED", "resolution": "DUPLICATE", "dupe_of": 3}),
        ("PUT", "/rest/bug/5", {"status": "RESOLVED", "resolution": "INVALID"}),
    ]
    with pytest.raises(Exception, match="no pull requests"):
        bz.fetch_submission("1", TopicClassifier())
    assert bz.list_open_prs() == []
