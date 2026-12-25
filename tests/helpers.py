"""Stand-ins and requests that several test modules share; the fixtures built on them are in conftest.py."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from rrm.forges import create_forge_adapter
from rrm.ingestors import parse_diff_submission
from rrm.topics import TopicClassifier
from rrm.web import accounts, jobs
from rrm.web.db import WebDB
from rrm.web.server import App, make_server
from rrm.web.worker import Worker

BAD_DIFF = """\
diff --git a/src/auth/session.py b/src/auth/session.py
--- a/src/auth/session.py
+++ b/src/auth/session.py
@@ -1,2 +1,7 @@
 def load_session(raw):
+    try:
+        return eval(raw)
+    except:
+        return None
"""


def end_job(db: WebDB, job_id: int, error: str = "") -> None:
    """Run a queued job to its end; with `error` it fails for good."""
    db.x("UPDATE jobs SET attempts=? WHERE id=?", (jobs.MAX_ATTEMPTS - 1, job_id))
    run = jobs.claim(db, job_id)
    assert run
    if error:
        run.failed(error)
    else:
        run.done()


class FakeAdapter:
    """Records forge writes instead of calling a forge."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.fail_labels = False
        self.inline: list[dict[str, Any]] = []

    diff_text = BAD_DIFF
    commits: list[dict[str, str]] = []
    ci: list[dict[str, str]] = []
    description = ""

    def fetch_ci(self, pr_id: str) -> list[dict[str, str]]:
        return self.ci

    files: dict[str, str] = {}

    def fetch_file(self, pr_id: str, path: str) -> str | None:
        return self.files.get(path)

    def fetch_commits(self, pr_id: str) -> list[dict[str, str]]:
        return self.commits

    def fetch_submission(self, pr_id: str, classifier: TopicClassifier):
        return parse_diff_submission(self.diff_text, classifier, title="auth: loader", author_name="alice",
                                     author_email="alice@example.com", description=self.description, submission_id=f"github-pr-{pr_id}")

    reviewers_error: str | None = None

    def request_reviewers(self, pr_id, handles):
        if self.reviewers_error:
            raise RuntimeError(self.reviewers_error)
        self.calls.append(("reviewers", (pr_id, handles)))
        return {"ok": 1}

    def post_review_body(self, pr_id, body, verdict="comment"):
        self.calls.append(("review", (pr_id, verdict, body)))
        return {"id": 1}

    def post_review_inline(self, pr_id, body, verdict, comments):
        self.inline = comments
        return self.post_review_body(pr_id, body, verdict)

    def post_issue_comment(self, issue_id, body):
        self.calls.append(("comment", (issue_id, body)))
        return {"id": 2}

    def add_issue_labels(self, issue_id, labels):
        if self.fail_labels:
            raise RuntimeError("labels API down")
        self.calls.append(("labels", (issue_id, labels)))
        return {}

    def add_pr_labels(self, pr_id, labels):
        self.calls.append(("pr_labels", (pr_id, labels)))
        return {}

    def close_issue(self, issue_id, duplicate_of=""):
        self.calls.append(("close", issue_id))
        return {}

    open_prs: list[dict[str, Any]] = []
    open_issues: list[Any] = []

    def list_open_prs(self, limit=100):
        return self.open_prs

    def fetch_issues(self, classifier, *, state="all", limit=50, **filters):
        self.issue_filters = filters
        return self.open_issues


class Harness:
    def __init__(self, tmp: Path) -> None:
        self.db = WebDB(tmp / "web.db")
        self.worker = Worker(self.db, tmp)
        self.app = App(self.db, tmp, worker=self.worker)
        self.srv = make_server(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.cookie = ""
        self.password = secrets.token_urlsafe(24)
        self.metrics_token = secrets.token_urlsafe(24)

    def req(self, method: str, path: str, body: Any = None, *, headers: dict[str, str] | None = None, raw: bytes | None = None,
            csrf: bool = True) -> tuple[int, dict[str, Any]]:
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        h = dict(headers or {})
        if csrf:
            h["X-Requested-With"] = "rrm"
        if self.cookie:
            h["Cookie"] = self.cookie
        r = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            resp = urllib.request.urlopen(r)
        except urllib.error.HTTPError as e:
            resp = e
        sc = resp.headers.get("Set-Cookie")
        if sc and "Max-Age=0" not in sc:
            self.cookie = sc.split(";")[0]
        return resp.status, json.loads(resp.read() or b"{}")

    def login(self) -> None:
        accounts.create(self.db, "admin", self.password)
        assert self.req("POST", "/api/login", {"username": "admin", "password": self.password})[0] == 200

    def hook(self, project: dict[str, Any], event: str, payload: dict[str, Any], delivery: str, *, secret: str | None = None):
        body = json.dumps(payload).encode()
        sig = hmac.new((secret or project["webhook_secret"]).encode(), body, hashlib.sha256).hexdigest()
        return self.req("POST", f"/hooks/{project['slug']}", raw=body, csrf=False, headers={
            "X-GitHub-Event": event, "X-GitHub-Delivery": delivery, "X-Hub-Signature-256": f"sha256={sig}"})

    def drain(self) -> None:
        while self.worker.run_once():
            pass

    def close(self) -> None:
        self.app.closing.set()
        self.srv.shutdown()
        self.db.close()


def make_project(web: Harness, **policy: Any) -> dict[str, Any]:
    status, p = web.req("POST", "/api/projects", {"slug": "demo", "name": "Demo", "forge": "github",
                                                   "repo": "acme/demo", "policy": policy})
    assert status == 200, p
    return p


def issue_payload(number: int, title: str, body: str, created: str) -> dict[str, Any]:
    return {"action": "opened", "issue": {"number": number, "title": title, "body": body, "state": "open",
                                          "user": {"login": "reporter"}, "labels": [], "created_at": created,
                                          "updated_at": created, "html_url": f"https://example.test/issues/{number}"}}


def pr_payload(number: int = 7, action: str = "opened") -> dict[str, Any]:
    return {"action": action, "number": number, "pull_request": {"number": number, "title": "auth: loader",
                                                                  "user": {"login": "alice"}, "labels": [], "draft": False}}


def login_as(web: Harness, name: str, role: str) -> None:
    accounts.create(web.db, name, web.password, role)
    web.cookie = ""
    assert web.req("POST", "/api/login", {"username": name, "password": web.password})[0] == 200


class FakeIdP:
    """Stands in for the issuer's HTTP endpoints; the id_token carries whatever `claims` says."""

    N = 161708982178154697622425428083507621534793510112826859546686236328749724089351055348336399247317518261327702899296231557490530290346310707494034880891575001223456025614978993331973914989067252356635142857411044874826313642354774275638314699530238534066108151185682089097931424828383773122127908224646488548061  # a throw-away 1024-bit test key
    D = 76767167455433555891006605711797749686291647262313948673520334843829614048062774219104354080634490869988365238001500773862785577509718460282808386320684203530730616256824159896412409549559775029365971960017922445292576862585392392211927923364176198872736009219752990996652147900267851849414193023661149917665
    jwks_calls = 0

    def __init__(self) -> None:
        self.claims: dict[str, Any] = {}
        self.token_requests: list[dict[str, str]] = []
        self.header: dict[str, Any] = {"alg": "RS256", "kid": "k1"}
        self.tamper = False

    def sign(self) -> str:
        b = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).decode().rstrip("=")  # noqa: E731
        signing = f"{b(self.header)}.{b(self.claims)}".encode()
        k = (self.N.bit_length() + 7) // 8
        tail = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(signing).digest()
        em = b"\x00\x01" + b"\xff" * (k - len(tail) - 3) + b"\x00" + tail
        sig = pow(int.from_bytes(em, "big"), self.D, self.N).to_bytes(k, "big")
        if self.tamper:
            sig = bytes([sig[0] ^ 1]) + sig[1:]
        return f"{signing.decode()}.{base64.urlsafe_b64encode(sig).decode().rstrip('=')}"

    def __call__(self, url: str, data: dict[str, str] | None = None) -> dict[str, Any]:
        if url.endswith("/.well-known/openid-configuration"):
            return {"issuer": "https://idp.example", "authorization_endpoint": "https://idp.example/auth",
                    "token_endpoint": "https://idp.example/token", "jwks_uri": "https://idp.example/jwks"}
        if url == "https://idp.example/jwks":
            self.jwks_calls += 1
            return {"keys": [{"kty": "RSA", "kid": "k1", "n": base64.urlsafe_b64encode(self.N.to_bytes(128, "big")).decode().rstrip("="), "e": "AQAB"}]}
        assert url == "https://idp.example/token" and data
        self.token_requests.append(data)
        return {"id_token": self.sign()}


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


def adapter(forge: str, mock: MockForge, repo: str):
    return create_forge_adapter(forge, repo=repo, host=mock.url, token=mock.token, use_cli=False)
