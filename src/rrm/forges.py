"""Unified forge adapters operating over `gh` (GitHub), `glab` (GitLab), and `fj` (Forgejo) CLIs
with REST API fallbacks.
"""

from __future__ import annotations

import base64
import difflib
import http.client
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

from . import urlguard
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .ingestors.submission_parser import extract_diff_files
from .models import ForumItem, ForumPost, ReviewRecord, Submission
from .topics import TopicClassifier


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


_RATE_LIMITED = re.compile(r"rate limit|too many requests|\b429\b|abuse detection", re.IGNORECASE)


def _run_cli(cmd: list[str], *, cwd: str | Path | None = None) -> str:
    """Run a forge CLI; a rate-limit rejection (it was not processed) is retried with backoff for any command."""
    for attempt in range(MAX_ATTEMPTS):
        try:
            return subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True, check=True).stdout
        except subprocess.CalledProcessError as err:
            delay = 2.0**attempt
            if attempt == MAX_ATTEMPTS - 1 or delay > MAX_WAIT or not _RATE_LIMITED.search(f"{err.stderr}{err.stdout}"):
                raise
            _sleep(delay)
    raise AssertionError("unreachable")


MAX_ATTEMPTS = 4
MAX_WAIT = 60.0  # seconds; longer waits fail fast so a worker thread is never parked for minutes
_sleep = time.sleep  # replaced in tests


def _retry_delay(err: urllib.error.HTTPError, method: str, attempt: int) -> float | None:
    """Seconds to wait before retrying, or None when the error is final.

    Rate-limit rejections (429, or 403 carrying a rate-limit signal) were not processed, so any method may
    retry. 502/503/504 may have been processed, so only GET retries them (a POST could double-post).
    """
    h = err.headers
    retry_after = h.get("Retry-After") if h else None
    remaining = (h.get("X-RateLimit-Remaining") or h.get("RateLimit-Remaining")) if h else None
    reset = (h.get("X-RateLimit-Reset") or h.get("RateLimit-Reset")) if h else None  # GitLab omits the X- prefix
    limited = err.code == 429 or (err.code == 403 and (retry_after is not None or remaining == "0"))
    if not limited and not (method == "GET" and err.code in (502, 503, 504)):
        return None
    delay = 2.0**attempt  # 1, 2, 4 ...
    try:
        if retry_after is not None:
            delay = float(retry_after)
        elif remaining == "0" and reset:
            delay = float(reset) - time.time()
    except ValueError:
        pass
    delay = max(delay, 0.0)
    return delay if delay <= MAX_WAIT else None


def _urlopen_retry(req: urllib.request.Request, private: bool | None = None) -> bytes:
    for attempt in range(MAX_ATTEMPTS):
        try:
            with urlguard.urlopen(req, timeout=30, private=private) as resp:
                return resp.read()
        except urllib.error.HTTPError as err:
            delay = _retry_delay(err, req.get_method(), attempt) if attempt < MAX_ATTEMPTS - 1 else None
            if delay is None:
                raise
            _sleep(delay)
    raise AssertionError("unreachable")


def _http_json(url: str, headers: dict[str, str], *, method: str = "GET", payload: dict[str, Any] | None = None,
               private: bool | None = None) -> Any:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    return json.loads(_urlopen_retry(req, private).decode("utf-8"))


def _http_paged(url_for_page: Any, headers: dict[str, str], limit: int, per_page: int, keep: Any = None,
                unwrap: str = "", private: bool | None = None) -> list[Any]:
    """Fetch page 1, 2, ... until `limit` kept items or a short page.

    `per_page` must not exceed the forge's own page-size cap, or a capped (short) page would end the listing early.
    `keep` filters items; the end-of-listing check still counts the raw page.
    """
    out: list[Any] = []
    page = 1
    while len(out) < limit:
        batch = _http_json(url_for_page(page), headers, private=private)
        if unwrap:
            batch = batch.get(unwrap) or []
        out.extend(i for i in batch if keep is None or keep(i))
        if len(batch) < per_page:
            break
        page += 1
    return out[:limit]


def _http_text(url: str, headers: dict[str, str], private: bool | None = None) -> str:
    req = urllib.request.Request(url, headers=headers, method="GET")
    return _urlopen_retry(req, private).decode("utf-8", errors="replace")


_SUGGESTION_FENCE = re.compile(r"```suggestion[^\n]*\n(.*?)```", re.S)


def format_review_markdown(record: ReviewRecord) -> str:
    """Format a ReviewRecord as a Markdown comment suitable for posting to a forge PR/MR."""
    lines = [
        f"### Request Review Memory (`{record.verdict.upper()}`)",
        "",
        record.summary,
    ]
    if record.findings:
        lines.append("")
        lines.append("#### Findings")
        for f in record.findings:
            loc = f"`{f.file_path}:{f.line}`" if f.line else (f"`{f.file_path}`" if f.file_path else "")
            loc_part = f" ({loc})" if loc else ""
            lines.append(f"- **[{f.severity.upper()}] `{f.pattern_key}`**{loc_part}: {f.message}")
            if f.suggestion:
                lines.append(f"  - *Suggestion*: {_SUGGESTION_FENCE.sub(lambda m: '`' + m.group(1).strip() + '`', f.suggestion)}")  # a one-click fence only works on a line comment
    lines.append("")
    lines.append(f"_Review ID: `{record.review_id}` | Model: `{record.model}` ({record.mode})_")
    return "\n".join(lines)


def _plain_suggestions(body: str) -> str:
    """Gerrit and Azure cannot apply ```suggestion blocks: show the replacement as an ordinary code block."""
    return _SUGGESTION_FENCE.sub(lambda m: f"Suggested replacement:\n```\n{m.group(1).rstrip()}\n```\n", body)


def _inline_fallback(comments: list[dict[str, Any]]) -> str:
    """Line comments the forge refused, folded into the review body so nothing is lost."""
    lines = "\n".join(f"- `{c['path']}:{c['line']}`: {c['body']}" for c in comments)
    return f"\n\n**Line comments** (could not be attached to the diff):\n{lines}"


class ForgeAdapter:
    """Base interface for GitHub (`gh`), GitLab (`glab`), and Forgejo (`fj`) integrations."""

    forge_name: str = "base"
    private: bool | None = None  # may requests reach private networks, see urlguard

    def __init__(
        self,
        *,
        repo: str = "",
        host: str = "",
        remote: str = "",
        cwd: str | Path | None = None,
        token: str = "",
        use_cli: bool = True,
    ) -> None:
        self.repo = repo
        self.host = host
        self.remote = remote
        self.cwd = Path(cwd) if cwd else None
        self.token = token
        self.use_cli = use_cli

    # Adapters make every request through these, so that `private` applies to it.
    def _json(self, url: str, headers: dict[str, str], **kw: Any) -> Any:
        return _http_json(url, headers, private=self.private, **kw)

    def _text(self, url: str, headers: dict[str, str]) -> str:
        return _http_text(url, headers, self.private)

    def _paged(self, url_for_page: Any, headers: dict[str, str], limit: int, per_page: int, **kw: Any) -> list[Any]:
        return _http_paged(url_for_page, headers, limit, per_page, private=self.private, **kw)

    def fetch_submission(self, pr_id: str, classifier: TopicClassifier) -> Submission:
        raise NotImplementedError

    def fetch_commits(self, pr_id: str) -> list[dict[str, str]]:
        """Commits of a pull/merge request over REST: `{sha, message}`, oldest first."""
        raise NotImplementedError

    def fetch_ci(self, pr_id: str) -> list[dict[str, str]]:
        """CI results for the PR's head over REST: `{name, state}` with state success|failure|pending."""
        raise NotImplementedError

    def fetch_file(self, pr_id: str, path: str) -> str | None:
        """Text of `path` at the PR's head commit over REST; None when it does not exist there (deleted, binary, too large)."""
        raise NotImplementedError

    def _file_text(self, url: str, headers: dict[str, str]) -> str | None:
        try:
            text = self._text(url, headers)
        except urllib.error.HTTPError as err:
            if err.code in (404, 410, 413):
                return None
            raise
        return None if "\0" in text else text

    def list_open_prs(self, limit: int = 100) -> list[dict[str, Any]]:
        """Open pull/merge requests over REST: `{ref, version (head commit), title, author, labels, draft}`."""
        raise NotImplementedError

    def fetch_issues(self, classifier: TopicClassifier, *, state: str = "all", limit: int = 50) -> list[ForumItem]:
        raise NotImplementedError

    @staticmethod
    def issue_item(it: dict[str, Any], classifier: TopicClassifier) -> ForumItem:
        """An issue as the forge's API returns it, in our form."""
        raise NotImplementedError

    def fetch_issue(self, issue_id: str, classifier: TopicClassifier) -> ForumItem:
        """One issue, over REST."""
        return self.issue_item(self._json(self._issue_api(issue_id), self._api_headers()), classifier)

    def post_review(self, pr_id: str, record: ReviewRecord) -> dict[str, Any]:
        return self.post_review_body(pr_id, format_review_markdown(record), record.verdict)

    def post_review_body(self, pr_id: str, body: str, verdict: str = "comment") -> dict[str, Any]:
        raise NotImplementedError

    def post_review_inline(self, pr_id: str, body: str, verdict: str, comments: list[dict[str, Any]]) -> dict[str, Any]:
        """Post a review with line comments (`path`, `line`, `body`). Forges without support get the plain review."""
        return self.post_review_body(pr_id, body, verdict)

    # Issue write operations (used by the web backend; REST only, token-authenticated).
    def post_issue_comment(self, issue_id: str, body: str) -> dict[str, Any]:
        raise NotImplementedError

    def add_issue_labels(self, issue_id: str, labels: list[str]) -> dict[str, Any]:
        raise NotImplementedError

    def add_pr_labels(self, pr_id: str, labels: list[str]) -> dict[str, Any]:
        raise ForgeUnsupported(f"{type(self).__name__} cannot label pull requests")

    def close_issue(self, issue_id: str, duplicate_of: str = "", resolution: str = "") -> dict[str, Any]:
        raise NotImplementedError

    def request_reviewers(self, pr_id: str, handles: list[str]) -> dict[str, Any]:
        raise ForgeUnsupported(f"{type(self).__name__} cannot request reviewers")

    def request_info(self, issue_id: str, who: str) -> dict[str, Any]:
        """Ask `who` for more information through the tracker's own mechanism (Bugzilla: a needinfo flag)."""
        raise ForgeUnsupported(f"{type(self).__name__} has no needinfo flag")

    def reassign_info(self, issue_id: str, old: str, new: str) -> dict[str, Any]:
        raise ForgeUnsupported(f"{type(self).__name__} has no needinfo flag")

    info_answered = clear_info = request_info

    # Webhook registration (REST only). Subclasses give the endpoint, the request body and the update verb.
    hook_update_method = "PATCH"

    def _hooks_api(self) -> str:
        raise NotImplementedError

    def _hook_body(self, url: str, secret: str) -> dict[str, Any]:
        raise NotImplementedError

    def register_webhook(self, url: str, secret: str) -> dict[str, Any]:
        """Create the repository webhook for `url`, or update the one already pointing there."""
        api, headers = self._hooks_api(), self._api_headers()  # type: ignore[attr-defined]
        listing = self._json(api, headers)
        hooks = listing.get("values", []) if isinstance(listing, dict) else listing
        found = next((h for h in hooks if ((h.get("config") or {}).get("url") or h.get("url")) == url), None)
        body = self._hook_body(url, secret)
        if found:
            hid = urllib.parse.quote(str(found.get("id") or found.get("uuid")), safe="")
            self._json(f"{api}/{hid}", headers, method=self.hook_update_method, payload=body)
            return {"forge": self.forge_name, "id": found.get("id") or found.get("uuid"), "created": False}
        made = self._json(api, headers, method="POST", payload=body)
        return {"forge": self.forge_name, "id": made.get("id") or made.get("uuid"), "created": True}


class GitHubForgeAdapter(ForgeAdapter):
    """Operates over `gh` CLI (preferred) or GitHub REST API."""

    forge_name = "github"

    def _has_cli(self) -> bool:
        return self.use_cli and shutil.which("gh") is not None

    def _repo_flags(self) -> list[str]:
        return ["--repo", self.repo] if self.repo else []

    def _api_headers(self) -> dict[str, str]:
        tok = self.token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN", "")
        h = {"User-Agent": "rrm/0.1", "Accept": "application/vnd.github+json"}
        if tok:
            h["Authorization"] = f"Bearer {tok}"
        return h

    def _api_base(self) -> str:
        if not self.host:
            return "https://api.github.com"
        if self.host.startswith(("http://", "https://")):
            return f"{self.host.rstrip('/')}/api/v3"
        return f"https://{self.host}/api/v3"

    def fetch_submission(self, pr_id: str, classifier: TopicClassifier) -> Submission:
        if self._has_cli():
            fields = "number,title,body,author,url,baseRefName,headRefName,labels,createdAt,files"
            meta_raw = _run_cli(
                ["gh", "pr", "view", str(pr_id), *self._repo_flags(), "--json", fields],
                cwd=self.cwd,
            )
            pr = json.loads(meta_raw)
            diff_text = _run_cli(["gh", "pr", "diff", str(pr_id), *self._repo_flags()], cwd=self.cwd)
            author = pr.get("author") or {}
            author_name = str(author.get("login") or author.get("name") or "unknown")
            author_email = str(author.get("email") or f"{author_name}@users.noreply.github.com")
            labels = [
                (lbl["name"] if isinstance(lbl, dict) else str(lbl))
                for lbl in (pr.get("labels") or [])
            ]
            files = extract_diff_files(diff_text) or [
                str(f.get("path")) for f in (pr.get("files") or []) if isinstance(f, dict) and f.get("path")
            ]
            title = str(pr.get("title") or f"PR #{pr_id}")
            description = str(pr.get("body") or "")
            topics = classifier.classify(paths=files, text=f"{title}\n{description}", labels=labels)
            return Submission(
                submission_id=f"github-pr-{pr.get('number', pr_id)}",
                source_kind="github_pr",
                title=title,
                author_name=author_name,
                author_email=author_email,
                created_at=str(pr.get("createdAt") or _now_iso()),
                diff_text=diff_text,
                description=description,
                files_changed=files,
                topics=topics,
                url=str(pr.get("url") or ""),
                base_ref=str(pr.get("baseRefName") or ""),
                head_ref=str(pr.get("headRefName") or ""),
                metadata={"forge": "github", "labels": labels, "number": pr.get("number", pr_id)},
            )

        if not self.repo:
            raise RuntimeError("`gh` CLI not available; pass --forge-repo owner/repo for GitHub REST fallback.")
        base_api = self._api_base()
        pr_url = f"{base_api}/repos/{self.repo}/pulls/{pr_id}"
        pr = self._json(pr_url, self._api_headers())
        diff_headers = dict(self._api_headers())
        diff_headers["Accept"] = "application/vnd.github.v3.diff"
        diff_text = self._text(pr_url, diff_headers)
        user = pr.get("user") or {}
        author_name = str(user.get("login") or "unknown")
        labels = [str(l["name"]) for l in (pr.get("labels") or []) if isinstance(l, dict)]
        files = extract_diff_files(diff_text)
        title = str(pr.get("title") or f"PR #{pr_id}")
        description = str(pr.get("body") or "")
        return Submission(
            submission_id=f"github-pr-{pr.get('number', pr_id)}",
            source_kind="github_pr",
            title=title,
            author_name=author_name,
            author_email=f"{author_name}@users.noreply.github.com",
            created_at=str(pr.get("created_at") or _now_iso()),
            diff_text=diff_text,
            description=description,
            files_changed=files,
            topics=classifier.classify(paths=files, text=f"{title}\n{description}", labels=labels),
            url=str(pr.get("html_url") or ""),
            base_ref=str((pr.get("base") or {}).get("ref") or ""),
            head_ref=str((pr.get("head") or {}).get("ref") or ""),
            metadata={"forge": "github", "labels": labels, "number": pr.get("number", pr_id)},
        )

    def fetch_commits(self, pr_id: str) -> list[dict[str, str]]:
        rows = self._paged(lambda n: f"{self._api_base()}/repos/{self.repo}/pulls/{pr_id}/commits?per_page=100&page={n}",
                           self._api_headers(), 1000, 100)
        return [{"sha": str(r.get("sha") or ""), "message": str((r.get("commit") or {}).get("message") or "")} for r in rows]

    def fetch_file(self, pr_id: str, path: str) -> str | None:
        sha = (self._json(f"{self._api_base()}/repos/{self.repo}/pulls/{pr_id}", self._api_headers()).get("head") or {}).get("sha")
        return self._file_text(f"{self._api_base()}/repos/{self.repo}/contents/{urllib.parse.quote(path)}?ref={sha}",
                               {**self._api_headers(), "Accept": "application/vnd.github.raw+json"})

    def fetch_ci(self, pr_id: str) -> list[dict[str, str]]:
        sha = (self._json(f"{self._api_base()}/repos/{self.repo}/pulls/{pr_id}", self._api_headers()).get("head") or {}).get("sha")
        runs = self._json(f"{self._api_base()}/repos/{self.repo}/commits/{sha}/check-runs?per_page=100", self._api_headers()).get("check_runs") or []
        def state(r: dict[str, Any]) -> str:
            if r.get("status") != "completed":
                return "pending"
            return "success" if r.get("conclusion") in ("success", "neutral", "skipped") else "failure"
        return [{"name": str(r.get("name") or ""), "state": state(r)} for r in runs]

    def list_open_prs(self, limit: int = 100) -> list[dict[str, Any]]:
        per_page = min(limit, 100)
        rows = self._paged(lambda n: f"{self._api_base()}/repos/{self.repo}/pulls?state=open&per_page={per_page}&page={n}",
                           self._api_headers(), limit, per_page)
        return [{"ref": str(r["number"]), "version": str((r.get("head") or {}).get("sha") or ""), "title": str(r.get("title") or ""),
                 "author": str((r.get("user") or {}).get("login") or ""), "draft": bool(r.get("draft")),
                 "labels": [str(l.get("name")) for l in r.get("labels") or []]} for r in rows]

    def fetch_issues(self, classifier: TopicClassifier, *, state: str = "all", limit: int = 50) -> list[ForumItem]:
        if self._has_cli():
            fields = "number,title,body,author,state,labels,createdAt,updatedAt,url,comments"
            raw = _run_cli(
                [
                    "gh",
                    "issue",
                    "list",
                    *self._repo_flags(),
                    "--state",
                    state,
                    "--limit",
                    str(limit),
                    "--json",
                    fields,
                ],
                cwd=self.cwd,
            )
            issues = json.loads(raw)
        else:
            if not self.repo:
                raise RuntimeError("`gh` CLI not available; pass --forge-repo owner/repo for GitHub REST fallback.")
            base_api = self._api_base()
            per_page = min(limit, 100)  # GitHub caps per_page at 100
            issues = self._paged(
                lambda n: f"{base_api}/repos/{self.repo}/issues?state={state}&per_page={per_page}&page={n}",
                self._api_headers(), limit, per_page,
                keep=lambda i: "pull_request" not in i,  # the issues endpoint also lists PRs
            )

        return [self.issue_item(it, classifier) for it in issues]

    @staticmethod
    def issue_item(it: dict[str, Any], classifier: TopicClassifier) -> ForumItem:
        labels = [
            (lbl["name"] if isinstance(lbl, dict) else str(lbl))
            for lbl in (it.get("labels") or [])
        ]
        author_obj = it.get("author") or it.get("user") or {}
        author = str(author_obj.get("login") or "" if isinstance(author_obj, dict) else author_obj)
        posts = [
            ForumPost(
                post_id=str(c.get("id", idx)),
                author=str((c.get("author") or {}).get("login") if isinstance(c.get("author"), dict) else ""),
                created_at=str(c.get("createdAt") or c.get("created_at") or ""),
                body=str(c.get("body") or ""),
            )
            # gh CLI gives a list; the REST API gives only a count (comments are not fetched in either case)
            for idx, c in enumerate(it["comments"] if isinstance(it.get("comments"), list) else [])
            if isinstance(c, dict)
        ]
        title = str(it.get("title") or "")
        body = str(it.get("body") or "")
        return ForumItem(
            source_kind="github_issue",
            external_id=str(it.get("number") or it.get("id")),
            title=title,
            author=author,
            status=str(it.get("state") or "open").lower(),
            created_at=str(it.get("createdAt") or it.get("created_at") or _now_iso()),
            updated_at=str(it.get("updatedAt") or it.get("updated_at") or it.get("createdAt") or _now_iso()),
            url=str(it.get("html_url") or it.get("url") or ""),  # over REST, `url` is the API address
            body=body,
            labels=labels,
            topics=classifier.classify(text="\n".join([title, body] + [p.body for p in posts]), labels=labels),
            posts=posts,
        )

    def post_review_body(self, pr_id: str, body: str, verdict: str = "comment") -> dict[str, Any]:
        if self._has_cli():
            verdict_flag = {
                "approve": "--approve",
                "request_changes": "--request-changes",
            }.get(verdict, "--comment")
            out = _run_cli(
                ["gh", "pr", "review", str(pr_id), *self._repo_flags(), verdict_flag, "--body", body],
                cwd=self.cwd,
            )
            return {"forge": "github", "via": "gh", "pr_id": pr_id, "output": out.strip()}
        if not self.repo:
            raise RuntimeError("`gh` CLI not available; pass --forge-repo owner/repo.")
        base_api = self._api_base()
        event = {"approve": "APPROVE", "request_changes": "REQUEST_CHANGES"}.get(verdict, "COMMENT")
        res = self._json(
            f"{base_api}/repos/{self.repo}/pulls/{pr_id}/reviews",
            self._api_headers(),
            method="POST",
            payload={"body": body, "event": event},
        )
        return {"forge": "github", "via": "rest", "pr_id": pr_id, "id": res.get("id")}

    def post_review_inline(self, pr_id: str, body: str, verdict: str, comments: list[dict[str, Any]]) -> dict[str, Any]:
        if not (comments and self.repo and self.token):
            return self.post_review_body(pr_id, body, verdict)
        event = {"approve": "APPROVE", "request_changes": "REQUEST_CHANGES"}.get(verdict, "COMMENT")
        payload = {"body": body, "event": event,
                   "comments": [{"path": c["path"], "line": c["line"], "side": "RIGHT", "body": c["body"]} for c in comments]}
        try:  # the review is atomic: one comment on a line GitHub rejects fails them all
            res = self._json(f"{self._api_base()}/repos/{self.repo}/pulls/{pr_id}/reviews", self._api_headers(),
                             method="POST", payload=payload)
        except urllib.error.HTTPError:
            return {**self.post_review_body(pr_id, body + _inline_fallback(comments), verdict), "inline_fallback": True}
        return {"forge": "github", "via": "rest", "pr_id": pr_id, "id": res.get("id"), "inline": len(comments)}

    def _issue_api(self, issue_id: str, suffix: str = "") -> str:
        base_api = self._api_base()
        return f"{base_api}/repos/{self.repo}/issues/{issue_id}{suffix}"

    def _hooks_api(self) -> str:
        return f"{self._api_base()}/repos/{self.repo}/hooks"

    def _hook_body(self, url: str, secret: str) -> dict[str, Any]:
        return {"name": "web", "active": True, "events": ["pull_request", "issues", "issue_comment"],
                "config": {"url": url, "content_type": "json", "secret": secret}}

    def post_issue_comment(self, issue_id: str, body: str) -> dict[str, Any]:
        res = self._json(self._issue_api(issue_id, "/comments"), self._api_headers(), method="POST", payload={"body": body})
        return {"forge": "github", "via": "rest", "issue_id": issue_id, "id": res.get("id")}

    def add_issue_labels(self, issue_id: str, labels: list[str]) -> dict[str, Any]:
        self._json(self._issue_api(issue_id, "/labels"), self._api_headers(), method="POST", payload={"labels": labels})
        return {"forge": "github", "via": "rest", "issue_id": issue_id, "labels": labels}

    add_pr_labels = add_issue_labels  # a GitHub pull request is an issue for labelling

    def request_reviewers(self, pr_id: str, handles: list[str]) -> dict[str, Any]:
        self._json(f"{self._api_base()}/repos/{self.repo}/pulls/{pr_id}/requested_reviewers", self._api_headers(),
                   method="POST", payload={"reviewers": handles})
        return {"forge": "github", "via": "rest", "reviewers": handles}

    def close_issue(self, issue_id: str, duplicate_of: str = "", resolution: str = "") -> dict[str, Any]:
        self._json(self._issue_api(issue_id), self._api_headers(), method="PATCH", payload={"state": "closed"})
        return {"forge": "github", "via": "rest", "issue_id": issue_id, "state": "closed"}


class GitLabForgeAdapter(ForgeAdapter):
    """Operates over `glab` CLI (preferred) or GitLab REST API v4."""

    forge_name = "gitlab"

    def _has_cli(self) -> bool:
        return self.use_cli and shutil.which("glab") is not None

    def _repo_flags(self) -> list[str]:
        return ["--repo", self.repo] if self.repo else []

    def _api_base(self) -> str:
        host = (self.host or os.environ.get("GITLAB_HOST") or "gitlab.com").strip()
        if host.startswith("http://") or host.startswith("https://"):
            return f"{host.rstrip('/')}/api/v4"
        return f"https://{host}/api/v4"

    def _api_headers(self) -> dict[str, str]:
        tok = self.token or os.environ.get("GITLAB_TOKEN") or os.environ.get("GLAB_TOKEN", "")
        h = {"User-Agent": "rrm/0.1", "Content-Type": "application/json"}
        if tok:
            h["PRIVATE-TOKEN"] = tok
        return h

    def _changes_to_diff(self, changes: list[dict[str, Any]]) -> str:
        chunks: list[str] = []
        for ch in changes:
            old_p = ch.get("old_path", "")
            new_p = ch.get("new_path", old_p)
            diff = ch.get("diff", "")
            chunks.append(f"diff --git a/{old_p} b/{new_p}\n--- a/{old_p}\n+++ b/{new_p}\n{diff}")
        return "\n".join(chunks)

    def fetch_submission(self, pr_id: str, classifier: TopicClassifier) -> Submission:
        if self._has_cli():
            mr = json.loads(
                _run_cli(["glab", "mr", "view", str(pr_id), *self._repo_flags(), "--output", "json"], cwd=self.cwd)
            )
            diff_text = _run_cli(["glab", "mr", "diff", str(pr_id), *self._repo_flags(), "--raw"], cwd=self.cwd)
        else:
            if not self.repo:
                raise RuntimeError("`glab` CLI not available; pass --forge-repo group/project for GitLab REST fallback.")
            proj = urllib.parse.quote(self.repo, safe="")
            mr = self._json(f"{self._api_base()}/projects/{proj}/merge_requests/{pr_id}/changes", self._api_headers())
            diff_text = self._changes_to_diff(mr.get("changes") or [])

        author = mr.get("author") or {}
        author_name = str(author.get("username") or author.get("name") or "unknown")
        author_email = str(author.get("email") or f"{author_name}@users.noreply.gitlab.local")
        labels = [str(l) for l in (mr.get("labels") or [])]
        files = extract_diff_files(diff_text)
        title = str(mr.get("title") or f"MR !{pr_id}")
        description = str(mr.get("description") or "")
        iid = mr.get("iid") or pr_id
        return Submission(
            submission_id=f"gitlab-mr-{iid}",
            source_kind="gitlab_mr",
            title=title,
            author_name=author_name,
            author_email=author_email,
            created_at=str(mr.get("created_at") or _now_iso()),
            diff_text=diff_text,
            description=description,
            files_changed=files,
            topics=classifier.classify(paths=files, text=f"{title}\n{description}", labels=labels),
            url=str(mr.get("web_url") or ""),
            base_ref=str(mr.get("target_branch") or ""),
            head_ref=str(mr.get("source_branch") or ""),
            metadata={"forge": "gitlab", "labels": labels, "iid": iid},
        )

    def fetch_commits(self, pr_id: str) -> list[dict[str, str]]:
        proj = urllib.parse.quote(self.repo, safe="")
        rows = self._paged(lambda n: f"{self._api_base()}/projects/{proj}/merge_requests/{pr_id}/commits?per_page=100&page={n}",
                           self._api_headers(), 1000, 100)
        return [{"sha": str(r.get("id") or ""), "message": str(r.get("message") or "")} for r in reversed(rows)]  # GitLab lists newest first

    def fetch_file(self, pr_id: str, path: str) -> str | None:
        proj = urllib.parse.quote(self.repo, safe="")
        sha = (self._json(f"{self._api_base()}/projects/{proj}/merge_requests/{pr_id}", self._api_headers()).get("diff_refs") or {}).get("head_sha")
        return self._file_text(f"{self._api_base()}/projects/{proj}/repository/files/{urllib.parse.quote(path, safe='')}/raw?ref={sha}", self._api_headers())

    def fetch_ci(self, pr_id: str) -> list[dict[str, str]]:
        proj = urllib.parse.quote(self.repo, safe="")
        rows = self._json(f"{self._api_base()}/projects/{proj}/merge_requests/{pr_id}/pipelines", self._api_headers())
        if not rows:
            return []
        st = str(rows[0].get("status") or "")  # newest pipeline
        return [{"name": "pipeline", "state": "success" if st in ("success", "skipped") else "failure" if st in ("failed", "canceled") else "pending"}]

    def list_open_prs(self, limit: int = 100) -> list[dict[str, Any]]:
        proj = urllib.parse.quote(self.repo, safe="")
        per_page = min(limit, 100)
        rows = self._paged(lambda n: f"{self._api_base()}/projects/{proj}/merge_requests?state=opened&per_page={per_page}&page={n}",
                           self._api_headers(), limit, per_page)
        return [{"ref": str(r["iid"]), "version": str(r.get("sha") or ""), "title": str(r.get("title") or ""),
                 "author": str((r.get("author") or {}).get("username") or ""), "draft": bool(r.get("draft") or r.get("work_in_progress")),
                 "labels": [str(l) for l in r.get("labels") or []]} for r in rows]

    def fetch_issues(self, classifier: TopicClassifier, *, state: str = "all", limit: int = 50) -> list[ForumItem]:
        if self._has_cli():
            per_page = min(limit, 100)  # GitLab caps per_page at 100
            cmd = ["glab", "issue", "list", *self._repo_flags(), "--per-page", str(per_page), "--output", "json"]
            if state == "all":
                cmd.append("--all")
            elif state == "closed":
                cmd.append("--closed")
            issues = []
            page = 1
            while len(issues) < limit:
                batch = json.loads(_run_cli([*cmd, "--page", str(page)], cwd=self.cwd))
                issues.extend(batch)
                if len(batch) < per_page:
                    break
                page += 1
            issues = issues[:limit]
        else:
            if not self.repo:
                raise RuntimeError("`glab` CLI not available; pass --forge-repo group/project for GitLab REST fallback.")
            proj = urllib.parse.quote(self.repo, safe="")
            per_page = min(limit, 100)  # GitLab caps per_page at 100
            issues = self._paged(
                lambda n: f"{self._api_base()}/projects/{proj}/issues?state={state}&per_page={per_page}&page={n}",
                self._api_headers(), limit, per_page,
            )

        return [self.issue_item(it, classifier) for it in issues]

    @staticmethod
    def issue_item(it: dict[str, Any], classifier: TopicClassifier) -> ForumItem:
        author = it.get("author") or {}
        labels = [str(l) for l in (it.get("labels") or [])]
        title = str(it.get("title") or "")
        body = str(it.get("description") or "")
        return ForumItem(
            source_kind="gitlab_issue",
            external_id=str(it.get("iid") or it.get("id")),
            title=title,
            author=str(author.get("username") or author.get("name") or ""),
            status=str(it.get("state") or "opened").lower(),
            created_at=str(it.get("created_at") or _now_iso()),
            updated_at=str(it.get("updated_at") or it.get("created_at") or _now_iso()),
            url=str(it.get("web_url") or ""),
            body=body,
            labels=labels,
            topics=classifier.classify(text=f"{title}\n{body}", labels=labels),
        )

    def post_review_body(self, pr_id: str, body: str, verdict: str = "comment") -> dict[str, Any]:
        if self._has_cli():
            out = _run_cli(
                ["glab", "mr", "note", str(pr_id), *self._repo_flags(), "--message", body],
                cwd=self.cwd,
            )
            return {"forge": "gitlab", "via": "glab", "pr_id": pr_id, "output": out.strip()}
        if not self.repo:
            raise RuntimeError("`glab` CLI not available; pass --forge-repo group/project.")
        proj = urllib.parse.quote(self.repo, safe="")
        res = self._json(
            f"{self._api_base()}/projects/{proj}/merge_requests/{pr_id}/notes",
            self._api_headers(),
            method="POST",
            payload={"body": body},
        )
        return {"forge": "gitlab", "via": "rest", "pr_id": pr_id, "id": res.get("id")}

    def post_review_inline(self, pr_id: str, body: str, verdict: str, comments: list[dict[str, Any]]) -> dict[str, Any]:
        if not (comments and self.repo and self.token):
            return self.post_review_body(pr_id, body, verdict)
        proj = urllib.parse.quote(self.repo, safe="")
        mr = f"{self._api_base()}/projects/{proj}/merge_requests/{pr_id}"
        try:
            versions = self._json(f"{mr}/versions", self._api_headers())
        except urllib.error.HTTPError:
            versions = []
        if not versions:
            return self.post_review_body(pr_id, body + _inline_fallback(comments), verdict)
        v, failed = versions[0], []
        for c in comments:  # discussions are independent, so one bad position loses only that comment
            pos = {"position_type": "text", "base_sha": v["base_commit_sha"], "head_sha": v["head_commit_sha"],
                   "start_sha": v["start_commit_sha"], "new_path": c["path"], "old_path": c["path"], "new_line": c["line"]}
            try:
                self._json(f"{mr}/discussions", self._api_headers(), method="POST", payload={"body": c["body"], "position": pos})
            except urllib.error.HTTPError:
                failed.append(c)
        res = self.post_review_body(pr_id, body + (_inline_fallback(failed) if failed else ""), verdict)
        return {**res, "inline": len(comments) - len(failed), "inline_failed": len(failed)}

    def _issue_api(self, issue_id: str, suffix: str = "") -> str:
        proj = urllib.parse.quote(self.repo, safe="")
        return f"{self._api_base()}/projects/{proj}/issues/{issue_id}{suffix}"

    hook_update_method = "PUT"

    def _hooks_api(self) -> str:
        return f"{self._api_base()}/projects/{urllib.parse.quote(self.repo, safe='')}/hooks"

    def _hook_body(self, url: str, secret: str) -> dict[str, Any]:
        return {"url": url, "token": secret, "merge_requests_events": True, "issues_events": True,
                "note_events": True, "enable_ssl_verification": True}

    def post_issue_comment(self, issue_id: str, body: str) -> dict[str, Any]:
        res = self._json(self._issue_api(issue_id, "/notes"), self._api_headers(), method="POST", payload={"body": body})
        return {"forge": "gitlab", "via": "rest", "issue_id": issue_id, "id": res.get("id")}

    def add_issue_labels(self, issue_id: str, labels: list[str]) -> dict[str, Any]:
        self._json(self._issue_api(issue_id), self._api_headers(), method="PUT", payload={"add_labels": ",".join(labels)})
        return {"forge": "gitlab", "via": "rest", "issue_id": issue_id, "labels": labels}

    def add_pr_labels(self, pr_id: str, labels: list[str]) -> dict[str, Any]:
        proj = urllib.parse.quote(self.repo, safe="")
        self._json(f"{self._api_base()}/projects/{proj}/merge_requests/{pr_id}", self._api_headers(), method="PUT", payload={"add_labels": ",".join(labels)})
        return {"forge": "gitlab", "via": "rest", "pr_id": pr_id, "labels": labels}

    def request_reviewers(self, pr_id: str, handles: list[str]) -> dict[str, Any]:
        proj = urllib.parse.quote(self.repo, safe="")
        ids = []
        for h in handles:  # GitLab wants numeric user ids
            found = self._json(f"{self._api_base()}/users?username={urllib.parse.quote(h)}", self._api_headers())
            if found:
                ids.append(found[0]["id"])
        if not ids:
            raise ForgeUnsupported("none of the suggested reviewers is a GitLab user")
        self._json(f"{self._api_base()}/projects/{proj}/merge_requests/{pr_id}", self._api_headers(), method="PUT", payload={"reviewer_ids": ids})
        return {"forge": "gitlab", "via": "rest", "reviewers": handles}

    def close_issue(self, issue_id: str, duplicate_of: str = "", resolution: str = "") -> dict[str, Any]:
        self._json(self._issue_api(issue_id), self._api_headers(), method="PUT", payload={"state_event": "close"})
        return {"forge": "gitlab", "via": "rest", "issue_id": issue_id, "state": "closed"}


class ForgejoForgeAdapter(ForgeAdapter):
    """Operates over `fj` (forgejo-cli) or Forgejo/Gitea REST API v1."""

    forge_name = "forgejo"

    def _has_cli(self) -> bool:
        return self.use_cli and shutil.which("fj") is not None

    def _fj_global_flags(self) -> list[str]:
        flags = ["--style", "minimal"]
        if self.host:
            flags.extend(["--host", self.host])
        if self.cwd:
            flags.extend(["--cwd", str(self.cwd)])
        return flags

    def _fj_pr_flags(self) -> list[str]:
        flags: list[str] = []
        if self.remote:
            flags.extend(["--remote", self.remote])
        return flags

    def _api_base(self) -> str:
        host = (self.host or os.environ.get("FORGEJO_HOST") or "codeberg.org").strip()
        if host.startswith("http://") or host.startswith("https://"):
            return f"{host.rstrip('/')}/api/v1"
        return f"https://{host}/api/v1"

    def _api_headers(self) -> dict[str, str]:
        tok = self.token or os.environ.get("FORGEJO_TOKEN") or os.environ.get("GITEA_TOKEN", "")
        h = {"User-Agent": "rrm/0.1", "Content-Type": "application/json"}
        if tok:
            h["Authorization"] = f"token {tok}"
        return h

    def _parse_fj_body(self, text: str, pr_id: str) -> tuple[str, str, str]:
        """Parse `fj --style minimal pr view <id> body` output into (title, author, description)."""
        lines = [ln.rstrip() for ln in text.splitlines()]
        title = f"PR #{pr_id}"
        author = "unknown"
        desc_lines: list[str] = []
        for idx, ln in enumerate(lines):
            stripped = ln.strip()
            if idx == 0 and stripped:
                # Often formatted like "#12 Title here" or "Title here (#12)"
                title = re.sub(r"^#\d+\s+", "", stripped).strip() or title
                continue
            m_author = re.match(r"^(?:Author|Opened by|Created by|By):\s*@?([^\s(]+)", stripped, re.IGNORECASE)
            if m_author:
                author = m_author.group(1).strip()
                continue
            desc_lines.append(ln)
        return title, author, "\n".join(desc_lines).strip()

    def fetch_submission(self, pr_id: str, classifier: TopicClassifier) -> Submission:
        # If REST repo + token/host explicitly given and CLI disabled, use REST API directly
        if self._has_cli() and not (self.repo and not self.cwd and not self.remote):
            # shortcut: `fj --style minimal` output carries no dates/URLs, so created_at
            # falls back to now and url/base_ref/head_ref stay empty; parse richer output
            # here if the CLI gains those fields.
            base = ["fj", *self._fj_global_flags(), "pr", *self._fj_pr_flags(), "view", str(pr_id)]
            body_out = _run_cli([*base, "body"], cwd=self.cwd)
            diff_text = _run_cli([*base, "diff"], cwd=self.cwd)
            try:
                labels_out = _run_cli([*base, "labels"], cwd=self.cwd)
                labels = [ln.strip("- •\t ") for ln in labels_out.splitlines() if ln.strip()]
            except subprocess.CalledProcessError:
                labels = []
            title, author_name, description = self._parse_fj_body(body_out, pr_id)
            files = extract_diff_files(diff_text)
            return Submission(
                submission_id=f"forgejo-pr-{pr_id}",
                source_kind="forgejo_pr",
                title=title,
                author_name=author_name,
                author_email=f"{author_name}@users.noreply.forgejo.local",
                created_at=_now_iso(),
                diff_text=diff_text,
                description=description,
                files_changed=files,
                topics=classifier.classify(paths=files, text=f"{title}\n{description}", labels=labels),
                metadata={"forge": "forgejo", "via": "fj", "labels": labels, "number": pr_id},
            )

        if not self.repo:
            raise RuntimeError("`fj` CLI not used/available; pass --forge-repo owner/repo for Forgejo REST API.")
        pr_url = f"{self._api_base()}/repos/{self.repo}/pulls/{pr_id}"
        pr = self._json(pr_url, self._api_headers())
        diff_url = str(pr.get("diff_url") or f"{pr_url}.diff")
        diff_text = self._text(diff_url, self._api_headers())
        user = pr.get("user") or {}
        author_name = str(user.get("login") or user.get("username") or "unknown")
        author_email = str(user.get("email") or f"{author_name}@users.noreply.forgejo.local")
        labels = [str(l["name"]) for l in (pr.get("labels") or []) if isinstance(l, dict)]
        files = extract_diff_files(diff_text)
        title = str(pr.get("title") or f"PR #{pr_id}")
        description = str(pr.get("body") or "")
        return Submission(
            submission_id=f"forgejo-pr-{pr.get('number', pr_id)}",
            source_kind="forgejo_pr",
            title=title,
            author_name=author_name,
            author_email=author_email,
            created_at=str(pr.get("created_at") or _now_iso()),
            diff_text=diff_text,
            description=description,
            files_changed=files,
            topics=classifier.classify(paths=files, text=f"{title}\n{description}", labels=labels),
            url=str(pr.get("html_url") or ""),
            base_ref=str((pr.get("base") or {}).get("ref") or ""),
            head_ref=str((pr.get("head") or {}).get("ref") or ""),
            metadata={"forge": "forgejo", "via": "rest", "labels": labels, "number": pr.get("number", pr_id)},
        )

    def fetch_commits(self, pr_id: str) -> list[dict[str, str]]:
        rows = self._paged(lambda n: f"{self._api_base()}/repos/{self.repo}/pulls/{pr_id}/commits?limit=50&page={n}",
                           self._api_headers(), 1000, 50)
        return [{"sha": str(r.get("sha") or ""), "message": str((r.get("commit") or {}).get("message") or "")} for r in rows]

    def fetch_file(self, pr_id: str, path: str) -> str | None:
        sha = (self._json(f"{self._api_base()}/repos/{self.repo}/pulls/{pr_id}", self._api_headers()).get("head") or {}).get("sha")
        return self._file_text(f"{self._api_base()}/repos/{self.repo}/raw/{urllib.parse.quote(path)}?ref={sha}", self._api_headers())

    def fetch_ci(self, pr_id: str) -> list[dict[str, str]]:
        sha = (self._json(f"{self._api_base()}/repos/{self.repo}/pulls/{pr_id}", self._api_headers()).get("head") or {}).get("sha")
        rows = self._json(f"{self._api_base()}/repos/{self.repo}/commits/{sha}/status", self._api_headers()).get("statuses") or []
        return [{"name": str(r.get("context") or ""),
                 "state": "success" if r.get("status") == "success" else "pending" if r.get("status") == "pending" else "failure"} for r in rows]

    def list_open_prs(self, limit: int = 100) -> list[dict[str, Any]]:
        per_page = min(limit, 50)
        rows = self._paged(lambda n: f"{self._api_base()}/repos/{self.repo}/pulls?state=open&limit={per_page}&page={n}",
                           self._api_headers(), limit, per_page)
        return [{"ref": str(r["number"]), "version": str((r.get("head") or {}).get("sha") or ""), "title": str(r.get("title") or ""),
                 "author": str((r.get("user") or {}).get("login") or ""), "draft": bool(r.get("draft")),
                 "labels": [str(l.get("name")) for l in r.get("labels") or []]} for r in rows]

    def fetch_issues(self, classifier: TopicClassifier, *, state: str = "all", limit: int = 50) -> list[ForumItem]:
        if self._has_cli() and not (self.token and self.repo):
            cmd = ["fj", *self._fj_global_flags(), "issue", "search", "--state", state]
            if self.repo:
                cmd.extend(["--repo", self.repo])
            if self.remote:
                cmd.extend(["--remote", self.remote])
            out = _run_cli(cmd, cwd=self.cwd)
            items: list[ForumItem] = []
            for ln in out.splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                m = re.match(r"^#?(\d+)\s+(.+)$", ln)
                if not m:
                    continue
                issue_id, title = m.group(1), m.group(2).strip()
                items.append(
                    ForumItem(
                        source_kind="forgejo_issue",
                        external_id=issue_id,
                        title=title,
                        author="",
                        status="open" if state == "open" else state,
                        created_at=_now_iso(),
                        updated_at=_now_iso(),
                        topics=classifier.classify(text=title),
                    )
                )
                if len(items) >= limit:
                    break
            return items

        if not self.repo:
            raise RuntimeError("Pass --forge-repo owner/repo for Forgejo REST issue ingestion.")
        per_page = min(limit, 50)  # Forgejo/Gitea default MAX_RESPONSE_ITEMS is 50
        issues = self._paged(
            lambda n: f"{self._api_base()}/repos/{self.repo}/issues?type=issues&state={state}&limit={per_page}&page={n}",
            self._api_headers(), limit, per_page,
        )
        return [self.issue_item(it, classifier) for it in issues]

    @staticmethod
    def issue_item(it: dict[str, Any], classifier: TopicClassifier) -> ForumItem:
        user = it.get("user") or {}
        labels = [str(l["name"]) for l in (it.get("labels") or []) if isinstance(l, dict)]
        title = str(it.get("title") or "")
        body = str(it.get("body") or "")
        return ForumItem(
            source_kind="forgejo_issue",
            external_id=str(it.get("number") or it.get("id")),
            title=title,
            author=str(user.get("login") or user.get("username") or ""),
            status=str(it.get("state") or "open").lower(),
            created_at=str(it.get("created_at") or _now_iso()),
            updated_at=str(it.get("updated_at") or it.get("created_at") or _now_iso()),
            url=str(it.get("html_url") or ""),
            body=body,
            labels=labels,
            topics=classifier.classify(text=f"{title}\n{body}", labels=labels),
        )

    def post_review_body(self, pr_id: str, body: str, verdict: str = "comment") -> dict[str, Any]:
        if self._has_cli() and not (self.token and self.repo):
            cmd = ["fj", *self._fj_global_flags(), "pr", *self._fj_pr_flags(), "comment", str(pr_id), body]
            out = _run_cli(cmd, cwd=self.cwd)
            return {"forge": "forgejo", "via": "fj", "pr_id": pr_id, "output": out.strip()}
        if not self.repo:
            raise RuntimeError("Pass --forge-repo owner/repo to post via Forgejo REST API.")
        res = self._json(
            f"{self._api_base()}/repos/{self.repo}/issues/{pr_id}/comments",
            self._api_headers(),
            method="POST",
            payload={"body": body},
        )
        return {"forge": "forgejo", "via": "rest", "pr_id": pr_id, "id": res.get("id")}

    def post_review_inline(self, pr_id: str, body: str, verdict: str, comments: list[dict[str, Any]]) -> dict[str, Any]:
        if not (comments and self.repo and self.token):
            return self.post_review_body(pr_id, body, verdict)
        event = {"approve": "APPROVED", "request_changes": "REQUEST_CHANGES"}.get(verdict, "COMMENT")
        payload = {"body": body, "event": event,
                   "comments": [{"path": c["path"], "new_position": c["line"], "body": c["body"]} for c in comments]}
        try:
            res = self._json(f"{self._api_base()}/repos/{self.repo}/pulls/{pr_id}/reviews", self._api_headers(),
                             method="POST", payload=payload)
        except urllib.error.HTTPError:
            return {**self.post_review_body(pr_id, body + _inline_fallback(comments), verdict), "inline_fallback": True}
        return {"forge": "forgejo", "via": "rest", "pr_id": pr_id, "id": res.get("id"), "inline": len(comments)}

    def _issue_api(self, issue_id: str, suffix: str = "") -> str:
        return f"{self._api_base()}/repos/{self.repo}/issues/{issue_id}{suffix}"

    def _hooks_api(self) -> str:
        return f"{self._api_base()}/repos/{self.repo}/hooks"

    def _hook_body(self, url: str, secret: str) -> dict[str, Any]:
        return {"type": "gitea", "active": True, "events": ["pull_request", "issues", "issue_comment"],
                "config": {"url": url, "content_type": "json", "secret": secret}}

    def post_issue_comment(self, issue_id: str, body: str) -> dict[str, Any]:
        res = self._json(self._issue_api(issue_id, "/comments"), self._api_headers(), method="POST", payload={"body": body})
        return {"forge": "forgejo", "via": "rest", "issue_id": issue_id, "id": res.get("id")}

    def add_issue_labels(self, issue_id: str, labels: list[str]) -> dict[str, Any]:
        self._json(self._issue_api(issue_id, "/labels"), self._api_headers(), method="POST", payload={"labels": labels})
        return {"forge": "forgejo", "via": "rest", "issue_id": issue_id, "labels": labels}

    add_pr_labels = add_issue_labels

    def request_reviewers(self, pr_id: str, handles: list[str]) -> dict[str, Any]:
        self._json(f"{self._api_base()}/repos/{self.repo}/pulls/{pr_id}/requested_reviewers", self._api_headers(),
                   method="POST", payload={"reviewers": handles})
        return {"forge": "forgejo", "via": "rest", "reviewers": handles}

    def close_issue(self, issue_id: str, duplicate_of: str = "", resolution: str = "") -> dict[str, Any]:
        self._json(self._issue_api(issue_id), self._api_headers(), method="PATCH", payload={"state": "closed"})
        return {"forge": "forgejo", "via": "rest", "issue_id": issue_id, "state": "closed"}


class ForgeUnsupported(RuntimeError):
    """The forge no longer offers this feature (permanent, so retrying is pointless)."""


def bitbucket_issues_gone(fn):
    """Bitbucket Cloud retired its issue-tracker API (HTTP 410, CHANGE-3071); say so instead of a bare HTTP error."""
    import functools  # noqa: PLC0415

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except urllib.error.HTTPError as err:
            if err.code != 410:
                raise
            raise ForgeUnsupported("Bitbucket Cloud has retired its issue API (CHANGE-3071); only pull requests are supported") from None
    return wrapper


class BitbucketForgeAdapter(ForgeAdapter):
    """Bitbucket Cloud REST API 2.0 (token-authenticated; no CLI)."""

    forge_name = "bitbucket"

    def _api_base(self) -> str:
        host = (self.host or "").strip()
        if host.startswith(("http://", "https://")):
            return f"{host.rstrip('/')}/2.0"
        return f"https://{host or 'api.bitbucket.org'}/2.0"

    def _api_headers(self) -> dict[str, str]:
        tok = self.token or os.environ.get("BITBUCKET_TOKEN", "")
        h = {"User-Agent": "rrm/0.1", "Content-Type": "application/json"}
        if tok:
            h["Authorization"] = f"Bearer {tok}"
        return h

    def _need_repo(self) -> None:
        if not self.repo:
            raise RuntimeError("Pass --forge-repo workspace/repo for the Bitbucket REST API.")

    def fetch_submission(self, pr_id: str, classifier: TopicClassifier) -> Submission:
        self._need_repo()
        pr_url = f"{self._api_base()}/repositories/{self.repo}/pullrequests/{pr_id}"
        pr = self._json(pr_url, self._api_headers())
        diff_text = self._text(f"{pr_url}/diff", self._api_headers())
        author = pr.get("author") or {}
        name = str(author.get("nickname") or author.get("display_name") or "unknown")
        files = extract_diff_files(diff_text)
        title, description = str(pr.get("title") or f"PR #{pr_id}"), str(pr.get("description") or "")
        return Submission(
            submission_id=f"bitbucket-pr-{pr.get('id', pr_id)}",
            source_kind="bitbucket_pr",
            title=title,
            author_name=name,
            author_email=f"{name}@users.noreply.bitbucket.local",
            created_at=str(pr.get("created_on") or _now_iso()),
            diff_text=diff_text,
            description=description,
            files_changed=files,
            topics=classifier.classify(paths=files, text=f"{title}\n{description}", labels=[]),
            url=str(((pr.get("links") or {}).get("html") or {}).get("href") or ""),
            base_ref=str(((pr.get("destination") or {}).get("branch") or {}).get("name") or ""),
            head_ref=str(((pr.get("source") or {}).get("branch") or {}).get("name") or ""),
            metadata={"forge": "bitbucket", "via": "rest", "labels": [], "number": pr.get("id", pr_id)},
        )

    def fetch_commits(self, pr_id: str) -> list[dict[str, str]]:
        self._need_repo()
        rows = self._paged(lambda n: f"{self._api_base()}/repositories/{self.repo}/pullrequests/{pr_id}/commits?pagelen=50&page={n}",
                           self._api_headers(), 1000, 50, unwrap="values")
        return [{"sha": str(r.get("hash") or ""), "message": str(r.get("message") or "")} for r in reversed(rows)]  # newest first

    def fetch_ci(self, pr_id: str) -> list[dict[str, str]]:
        self._need_repo()
        rows = self._paged(lambda n: f"{self._api_base()}/repositories/{self.repo}/pullrequests/{pr_id}/statuses?pagelen=50&page={n}",
                           self._api_headers(), 200, 50, unwrap="values")
        return [{"name": str(r.get("name") or r.get("key") or ""),
                 "state": "success" if r.get("state") == "SUCCESSFUL" else "pending" if r.get("state") == "INPROGRESS" else "failure"} for r in rows]

    def list_open_prs(self, limit: int = 100) -> list[dict[str, Any]]:
        self._need_repo()
        per_page = min(limit, 50)
        rows = self._paged(lambda n: f"{self._api_base()}/repositories/{self.repo}/pullrequests?state=OPEN&pagelen={per_page}&page={n}",
                           self._api_headers(), limit, per_page, unwrap="values")
        return [{"ref": str(r["id"]), "version": str(((r.get("source") or {}).get("commit") or {}).get("hash") or ""),
                 "title": str(r.get("title") or ""), "author": str((r.get("author") or {}).get("nickname") or ""),
                 "draft": bool(r.get("draft")), "labels": []} for r in rows]

    @bitbucket_issues_gone
    def fetch_issues(self, classifier: TopicClassifier, *, state: str = "all", limit: int = 50) -> list[ForumItem]:
        self._need_repo()
        per_page = min(limit, 100)
        q = {"open": "&q=" + urllib.parse.quote('state="new" OR state="open"'), "closed": "&q=" + urllib.parse.quote('state="resolved" OR state="closed"')}.get(state, "")
        # Bitbucket pages are {"values": [...], "next": url}; _http_paged only needs the list, so unwrap per page.
        raw = self._paged(
            lambda n: f"{self._api_base()}/repositories/{self.repo}/issues?pagelen={per_page}&page={n}{q}",
            self._api_headers(), limit, per_page, unwrap="values",
        )
        return [self.issue_item(it, classifier) for it in raw]

    fetch_issue = bitbucket_issues_gone(ForgeAdapter.fetch_issue)

    @staticmethod
    def issue_item(it: dict[str, Any], classifier: TopicClassifier) -> ForumItem:
        title, body = str(it.get("title") or ""), str((it.get("content") or {}).get("raw") or "")
        return ForumItem(
            source_kind="bitbucket_issue",
            external_id=str(it.get("id")),
            title=title,
            author=str((it.get("reporter") or {}).get("nickname") or ""),
            status="closed" if it.get("state") in ("resolved", "closed", "invalid", "duplicate", "wontfix") else "open",
            created_at=str(it.get("created_on") or _now_iso()),
            updated_at=str(it.get("updated_on") or it.get("created_on") or _now_iso()),
            url=str(((it.get("links") or {}).get("html") or {}).get("href") or ""),
            body=body,
            labels=[],
            topics=classifier.classify(text=f"{title}\n{body}"),
        )

    def post_review_body(self, pr_id: str, body: str, verdict: str = "comment") -> dict[str, Any]:
        self._need_repo()
        res = self._json(f"{self._api_base()}/repositories/{self.repo}/pullrequests/{pr_id}/comments",
                         self._api_headers(), method="POST", payload={"content": {"raw": body}})
        return {"forge": "bitbucket", "via": "rest", "pr_id": pr_id, "id": res.get("id")}

    def post_review_inline(self, pr_id: str, body: str, verdict: str, comments: list[dict[str, Any]]) -> dict[str, Any]:
        failed: list[dict[str, Any]] = []
        for c in comments:
            try:
                self._json(f"{self._api_base()}/repositories/{self.repo}/pullrequests/{pr_id}/comments", self._api_headers(),
                           method="POST", payload={"content": {"raw": c["body"]}, "inline": {"path": c["path"], "to": c["line"]}})
            except urllib.error.HTTPError:
                failed.append(c)
        res = self.post_review_body(pr_id, body + (_inline_fallback(failed) if failed else ""), verdict)
        return {**res, "inline": len(comments) - len(failed), "inline_failed": len(failed)}

    def _issue_api(self, issue_id: str, suffix: str = "") -> str:
        return f"{self._api_base()}/repositories/{self.repo}/issues/{issue_id}{suffix}"

    hook_update_method = "PUT"

    def _hooks_api(self) -> str:
        return f"{self._api_base()}/repositories/{self.repo}/hooks"

    def _hook_body(self, url: str, secret: str) -> dict[str, Any]:
        return {"description": "rrm", "url": url, "active": True, "secret": secret,
                "events": ["pullrequest:created", "pullrequest:updated", "pullrequest:fulfilled", "pullrequest:rejected",
                           "pullrequest:comment_created", "issue:created", "issue:updated"]}

    @bitbucket_issues_gone
    def post_issue_comment(self, issue_id: str, body: str) -> dict[str, Any]:
        res = self._json(self._issue_api(issue_id, "/comments"), self._api_headers(), method="POST",
                         payload={"content": {"raw": body}})
        return {"forge": "bitbucket", "via": "rest", "issue_id": issue_id, "id": res.get("id")}

    @bitbucket_issues_gone
    def add_issue_labels(self, issue_id: str, labels: list[str]) -> dict[str, Any]:
        # shortcut: Bitbucket issues have no free-form labels (only fixed kind/priority/component); labels are skipped.
        return {"forge": "bitbucket", "issue_id": issue_id, "skipped": "bitbucket issues have no labels", "labels": []}

    @bitbucket_issues_gone
    def close_issue(self, issue_id: str, duplicate_of: str = "", resolution: str = "") -> dict[str, Any]:
        self._json(self._issue_api(issue_id), self._api_headers(), method="PUT", payload={"state": "closed"})
        return {"forge": "bitbucket", "via": "rest", "issue_id": issue_id, "state": "closed"}


class BugzillaForgeAdapter(ForgeAdapter):
    """Bugzilla REST and JSON-RPC APIs (5.0+): bugs are issues. repo = product; host = base URL; token = API key.

    Issues only (no pull requests); labels are whiteboard tags."""

    forge_name = "bugzilla"
    _CLOSED = ("RESOLVED", "VERIFIED", "CLOSED")
    _FIELDS = "id,summary,status,resolution,creator,creation_time,last_change_time,keywords,whiteboard,product"

    _endpoint = ""
    _ROUTES = {
        "Bugzilla.parameters": ("GET", "parameters"),
        "Bugzilla.version": ("GET", "version"),
        "Product.get": ("GET", "product"),
        "Bug.search": ("GET", "bug"),
        "Bug.get": ("GET", "bug/{}"),
        "Bug.comments": ("GET", "bug/{}/comment"),
        "Bug.add_comment": ("POST", "bug/{}/comment"),
        "Bug.update": ("PUT", "bug/{}"),
    }

    def _base(self) -> str:
        url = urllib.parse.urlsplit(self.host)
        if url.scheme not in ("https", "http") or not url.hostname or url.username is not None or url.query or url.fragment:
            raise RuntimeError("Bugzilla needs the server URL without credentials, query or fragment (https://...)")
        return self.host.rstrip("/")

    def _send(self, endpoint: str, operation: str, issue_id: str = "", **params: Any) -> dict[str, Any]:
        method, route = self._ROUTES[operation]
        url = f"{self._base()}/{endpoint}"
        if endpoint == "jsonrpc.cgi":
            # Stock Bugzilla 5.x ignores the API-key header. JSON-RPC keeps the key out of URLs and access logs.
            if issue_id:
                if operation == "Bug.add_comment":
                    params["id"] = issue_id
                else:
                    params["ids"] = [issue_id, *params.get("ids", [])]
            if "include_fields" in params:
                params["include_fields"] = params["include_fields"].split(",")
            params["Bugzilla_api_key"] = self.token
            params = {"method": operation, "params": [params], "id": 1}
            method = "POST"
        else:
            url += "/" + route.format(urllib.parse.quote(str(issue_id), safe=""))
            if method == "GET" and params:
                url += "?" + urllib.parse.urlencode(params, doseq=True, quote_via=urllib.parse.quote)
        data = None if method == "GET" else json.dumps(params).encode()
        headers = {"User-Agent": "rrm/0.1", "Accept": "application/json", "Content-Type": "application/json"}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        if self.token and endpoint != "jsonrpc.cgi":
            req.add_unredirected_header("X-BUGZILLA-API-KEY", self.token)
        if method == "GET":
            raw = _urlopen_retry(req, self.private)
        else:
            with urlguard.urlopen(req, timeout=30, private=self.private) as resp:
                raw = resp.read()
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise RuntimeError("Invalid Bugzilla response")
        if result.get("error"):
            err = result["error"]
            code = err.get("code") if isinstance(err, dict) else result.get("code")
            if code == 306:
                raise RuntimeError("Bugzilla says the API key is invalid or revoked. Enter a new key, or clear it for public access.")
            raise RuntimeError("Bugzilla rejected the request. Check the API key and permissions.")
        if endpoint == "jsonrpc.cgi":
            result = result.get("result")
            if not isinstance(result, dict):
                raise RuntimeError("Invalid Bugzilla JSON-RPC response")
        return result

    def _discover(self, operation: str, issue_id: str = "", **params: Any) -> dict[str, Any]:
        endpoint = "rest"
        try:
            result = self._send(endpoint, operation, issue_id, **params)
        except urllib.error.HTTPError as err:
            if err.code != 404:
                raise
            endpoint = "rest.cgi"
            result = self._send(endpoint, operation, issue_id, **params)
        if self.token:
            # Only logged-in users see defaultpriority. Public products alone prove nothing about the key.
            if result.get("parameters") == {}:
                endpoint = "jsonrpc.cgi"
                result = self._send(endpoint, operation, issue_id, **params)
            if not isinstance(result.get("parameters"), dict) or "defaultpriority" not in result["parameters"]:
                raise RuntimeError("Bugzilla could not verify the API key")
        self._endpoint = endpoint
        return result

    def _call(self, operation: str, issue_id: str = "", **params: Any) -> dict[str, Any]:
        try:
            if not self._endpoint:
                # The first anonymous read doubles as discovery. Never probe with a write.
                if self.token:
                    self._discover("Bugzilla.parameters", include_fields="defaultpriority")
                elif self._ROUTES[operation][0] == "GET":
                    return self._discover(operation, issue_id, **params)
                else:
                    self._discover("Bugzilla.version")
            return self._send(self._endpoint, operation, issue_id, **params)
        except urllib.error.HTTPError as err:
            hint = " Check the API key and permissions." if err.code in (401, 403) else ""
            raise RuntimeError(f"Bugzilla returned HTTP {err.code}.{hint}") from None
        except (OSError, ValueError, http.client.HTTPException):
            raise RuntimeError("Cannot reach the Bugzilla API or read its response. Check the server URL.") from None

    def bugzilla_products(self) -> list[str]:
        products = self._call("Product.get", type="selectable", include_fields="name").get("products")
        if not isinstance(products, list) or not all(
            isinstance(p, dict) and isinstance(p.get("name"), str) and p["name"].strip() for p in products
        ):
            raise RuntimeError("Invalid Bugzilla product list")
        return sorted((p["name"] for p in products), key=str.casefold)

    @staticmethod
    def _tags(whiteboard: str) -> list[str]:
        return re.findall(r"\[([^\[\]]+)\]", whiteboard)

    def issue_item(self, bug: dict[str, Any], body: str, classifier: TopicClassifier) -> ForumItem:
        title = str(bug.get("summary") or "")
        labels = [str(k) for k in bug.get("keywords") or []] + self._tags(str(bug.get("whiteboard") or ""))
        closed = bool(bug.get("resolution")) or str(bug.get("status") or "").upper() in self._CLOSED
        return ForumItem(
            source_kind="bugzilla_issue", external_id=str(bug["id"]), title=title, author=str(bug.get("creator") or ""),
            status="closed" if closed else "open",
            created_at=str(bug.get("creation_time") or _now_iso()), updated_at=str(bug.get("last_change_time") or bug.get("creation_time") or _now_iso()),
            url=f"{self._base()}/show_bug.cgi?id={bug['id']}", body=body, labels=labels,
            topics=classifier.classify(text=f"{title}\n{body}", labels=labels),
        )

    def _items(self, bugs: list[dict[str, Any]], classifier: TopicClassifier) -> list[ForumItem]:
        # Bugzilla accepts additional ids alongside the first one in the REST path.
        ids = [str(b["id"]) for b in bugs]
        comments = self._call("Bug.comments", ids[0], ids=ids[1:], include_fields="text")["bugs"]
        items = []
        for bug, bug_id in zip(bugs, ids):
            rows = comments[bug_id]["comments"]
            items.append(self.issue_item(bug, str(rows[0].get("text") or "") if rows else "", classifier))
        return items

    def fetch_issue(self, issue_id: str, classifier: TopicClassifier) -> ForumItem:
        bugs = self._call("Bug.get", issue_id, include_fields=self._FIELDS)["bugs"]
        if not bugs:
            raise RuntimeError(f"bugzilla returned no bug {issue_id}")
        return self._items(bugs, classifier)[0]

    def fetch_issues(self, classifier: TopicClassifier, *, state: str = "all", limit: int = 50,
                     statuses: list[str] | None = None, assignees: list[str] | None = None) -> list[ForumItem]:
        filters: dict[str, Any] = {}
        if state in ("open", "closed"):
            filters["status"] = f"__{state}__"
        if statuses:
            filters["status"] = statuses
        if assignees:
            filters["assigned_to"] = assignees
        if self.repo:
            filters["product"] = self.repo
        items: list[ForumItem] = []
        while len(items) < limit:
            size = min(limit - len(items), 100)
            batch = self._call("Bug.search", include_fields=self._FIELDS, order="bug_id DESC", limit=size,
                               offset=len(items), **filters)["bugs"]
            if not batch:
                break
            if len(batch) > size:
                del batch[size:]
            items.extend(self._items(batch, classifier))
            if len(batch) < size:
                break
        return items

    def request_info(self, issue_id: str, who: str) -> dict[str, Any]:
        """Set `needinfo?` on `who`, unless that person already has an open request on the bug."""
        bugs = self._call("Bug.get", issue_id, include_fields="flags")["bugs"]
        if any(f.get("name") == "needinfo" and f.get("status") == "?" and f.get("requestee") == who for f in (bugs[0].get("flags") or [] if bugs else [])):
            return {"forge": "bugzilla", "issue_id": issue_id, "skipped": "needinfo already requested"}
        self._call("Bug.update", issue_id, flags=[{"name": "needinfo", "status": "?", "requestee": who, "new": True}])
        return {"forge": "bugzilla", "via": self._endpoint.removesuffix(".cgi"), "issue_id": issue_id, "needinfo": who}

    def reassign_info(self, issue_id: str, old: str, new: str) -> dict[str, Any]:
        """Move the open needinfo request of `old` to `new` in one update (no new flag when `new` already has one)."""
        bugs = self._call("Bug.get", issue_id, include_fields="flags")["bugs"]
        flags = [f for f in (bugs[0].get("flags") or [] if bugs else []) if f.get("name") == "needinfo" and f.get("status") == "?"]
        change = [{"id": f["id"], "status": "X"} for f in flags if f.get("requestee") == old]
        if not any(f.get("requestee") == new for f in flags):
            change.append({"name": "needinfo", "status": "?", "requestee": new, "new": True})
        if change:
            self._call("Bug.update", issue_id, flags=change)
        return {"forge": "bugzilla", "issue_id": issue_id, "needinfo": new, "from": old}

    def info_answered(self, issue_id: str, who: str, since: str) -> bool:
        """True when `who` commented on the bug after the ISO time `since`."""
        t0 = datetime.fromisoformat(since)
        comments = self._call("Bug.comments", issue_id)["bugs"][str(issue_id)]["comments"]
        return any(c.get("creator") == who and datetime.fromisoformat(str(c.get("creation_time") or "1970-01-01T00:00:00Z")) > t0 for c in comments)

    def clear_info(self, issue_id: str, who: str) -> dict[str, Any]:
        """Remove (status `X`) every open needinfo request addressed to `who`; Bugzilla may already have cleared it."""
        bugs = self._call("Bug.get", issue_id, include_fields="flags")["bugs"]
        ids = [f["id"] for f in (bugs[0].get("flags") or [] if bugs else []) if f.get("name") == "needinfo" and f.get("status") == "?" and f.get("requestee") == who]
        if ids:
            self._call("Bug.update", issue_id, flags=[{"id": i, "status": "X"} for i in ids])
        return {"forge": "bugzilla", "issue_id": issue_id, "cleared": len(ids)}

    def list_open_prs(self, limit: int = 100) -> list[dict[str, Any]]:
        return []  # no pull requests; lets polling cover the issues

    def fetch_submission(self, pr_id: str, classifier: TopicClassifier) -> Submission:
        raise ForgeUnsupported("bugzilla has no pull requests; it is supported for issue triage only")

    fetch_commits = fetch_ci = fetch_file = post_review_body = request_reviewers = add_pr_labels = fetch_submission  # type: ignore[assignment]

    def _hooks_api(self) -> str:
        raise ForgeUnsupported("Bugzilla webhooks are set up by an administrator; the settings page shows how")

    def post_issue_comment(self, issue_id: str, body: str) -> dict[str, Any]:
        res = self._call("Bug.add_comment", issue_id, comment=body)
        return {"forge": "bugzilla", "via": self._endpoint.removesuffix(".cgi"), "issue_id": issue_id, "id": res.get("id")}

    def add_issue_labels(self, issue_id: str, labels: list[str]) -> dict[str, Any]:
        bug = (self._call("Bug.get", issue_id, include_fields="whiteboard")["bugs"] or [{}])[0]
        board = str(bug.get("whiteboard") or "")
        new = [l for l in labels if l not in self._tags(board)]
        if new:
            tags = " ".join(f"[{label.replace('[', '').replace(']', '')}]" for label in new)
            board = (board + " " + tags).strip()
            self._call("Bug.update", issue_id, whiteboard=board)
        return {"forge": "bugzilla", "via": self._endpoint.removesuffix(".cgi"), "issue_id": issue_id, "labels": new}

    def close_issue(self, issue_id: str, duplicate_of: str = "", resolution: str = "") -> dict[str, Any]:
        dupe = duplicate_of.lstrip("#")
        body: dict[str, Any] = {"status": "RESOLVED", "resolution": "DUPLICATE", "dupe_of": int(dupe)} if dupe.isdigit() else {"status": "RESOLVED", "resolution": resolution or "INVALID"}  # e.g. INCOMPLETE: the reporter never answered
        self._call("Bug.update", issue_id, **body)
        return {"forge": "bugzilla", "via": self._endpoint.removesuffix(".cgi"), "issue_id": issue_id, "resolution": body["resolution"]}


class _ReviewOnlyAdapter(ForgeAdapter):
    """Forges whose issue tracker is out of scope (Gerrit has none; Azure DevOps uses work items)."""

    def fetch_issues(self, classifier: TopicClassifier, *, state: str = "all", limit: int = 50) -> list[ForumItem]:
        raise ForgeUnsupported(f"{self.forge_name} is supported for reviews only; there is no issue tracker to sync")

    def fetch_issue(self, issue_id: str, classifier: TopicClassifier) -> ForumItem:
        raise ForgeUnsupported(f"{self.forge_name} has no issues")

    def post_issue_comment(self, issue_id: str, body: str) -> dict[str, Any]:
        raise ForgeUnsupported(f"{self.forge_name} has no issues")

    add_issue_labels = close_issue = post_issue_comment

    def _hooks_api(self) -> str:
        raise ForgeUnsupported(f"create the {self.forge_name} webhook by hand; the settings page shows how")

    def _need_host(self) -> str:
        if not self.host.startswith(("http://", "https://")):
            raise RuntimeError(f"{self.forge_name} needs the server URL as the host (https://...)")
        return self.host.rstrip("/")


class GerritForgeAdapter(_ReviewOnlyAdapter):
    """Gerrit Code Review REST API. repo = project name; host = base URL; token = `user:HTTP-password`.

    # shortcut: no Code-Review vote is cast (the review is a change message), and CI results are not read."""

    forge_name = "gerrit"

    def _api_headers(self) -> dict[str, str]:
        tok = self.token or os.environ.get("GERRIT_TOKEN", "")
        h = {"User-Agent": "rrm/0.1", "Content-Type": "application/json"}
        if tok:
            h["Authorization"] = "Basic " + base64.b64encode(tok.encode()).decode()
        return h

    def _url(self, path: str) -> str:
        return f"{self._need_host()}{'/a' if self._api_headers().get('Authorization') else ''}/{path}"

    def _get(self, path: str) -> Any:
        text = self._text(self._url(path), self._api_headers())
        return json.loads(text.removeprefix(")]}'"))  # Gerrit prefixes JSON with an XSSI guard

    def _post(self, path: str, payload: dict[str, Any]) -> None:
        req = urllib.request.Request(self._url(path), data=json.dumps(payload).encode(), headers=self._api_headers(), method="POST")
        _urlopen_retry(req, self.private)  # the reply is XSSI-prefixed JSON we do not need

    def _change(self, pr_id: str) -> dict[str, Any]:
        q = urllib.parse.quote(self.repo, safe="")
        return self._get(f"changes/{q}~{int(pr_id)}?o=CURRENT_REVISION&o=CURRENT_COMMIT")

    def fetch_submission(self, pr_id: str, classifier: TopicClassifier) -> Submission:
        ch = self._change(pr_id)
        rev = ch["revisions"][ch["current_revision"]]
        patch = base64.b64decode(self._text(self._url(f"changes/{int(pr_id)}/revisions/current/patch"), self._api_headers())).decode("utf-8", "replace")
        diff_text = patch[patch.find("diff --git"):] if "diff --git" in patch else ""
        owner = ch.get("owner") or {}
        name = str(owner.get("username") or owner.get("name") or "unknown")
        files = extract_diff_files(diff_text)
        title = str(ch.get("subject") or f"Change {pr_id}")
        description = str((rev.get("commit") or {}).get("message") or "").partition("\n")[2].strip()
        return Submission(
            submission_id=f"gerrit-change-{ch.get('_number', pr_id)}", source_kind="gerrit_change", title=title, author_name=name,
            author_email=str(owner.get("email") or f"{name}@gerrit.local"), created_at=str(ch.get("created") or _now_iso()),
            diff_text=diff_text, description=description, files_changed=files,
            topics=classifier.classify(paths=files, text=f"{title}\n{description}", labels=[]),
            url=f"{self._need_host()}/c/{self.repo}/+/{ch.get('_number', pr_id)}", base_ref=str(ch.get("branch") or ""),
            metadata={"forge": "gerrit", "via": "rest", "labels": [], "number": ch.get("_number", pr_id)},
        )

    def fetch_commits(self, pr_id: str) -> list[dict[str, str]]:
        ch = self._change(pr_id)  # shortcut: a change has one commit (its current patch set)
        return [{"sha": ch["current_revision"], "message": str((ch["revisions"][ch["current_revision"]].get("commit") or {}).get("message") or "")}]

    def fetch_ci(self, pr_id: str) -> list[dict[str, str]]:
        raise ForgeUnsupported("Gerrit CI results are not read")

    def list_open_prs(self, limit: int = 100) -> list[dict[str, Any]]:
        q = urllib.parse.quote(f"status:open project:{self.repo}", safe=":")
        rows = self._get(f"changes/?q={q}&n={limit}&o=CURRENT_REVISION")
        return [{"ref": str(r["_number"]), "version": str(r.get("current_revision") or ""), "title": str(r.get("subject") or ""),
                 "author": str((r.get("owner") or {}).get("username") or ""), "draft": bool(r.get("work_in_progress")), "labels": []}
                for r in rows]

    def post_review_body(self, pr_id: str, body: str, verdict: str = "comment") -> dict[str, Any]:
        self._post(f"changes/{int(pr_id)}/revisions/current/review", {"message": body})
        return {"forge": "gerrit", "via": "rest", "pr_id": pr_id}

    def post_review_inline(self, pr_id: str, body: str, verdict: str, comments: list[dict[str, Any]]) -> dict[str, Any]:
        by_path: dict[str, list[dict[str, Any]]] = {}
        for c in comments:
            by_path.setdefault(c["path"], []).append({"line": c["line"], "message": _plain_suggestions(c["body"])})
        try:  # one bad path or line rejects the whole review: post the findings in the summary instead
            self._post(f"changes/{int(pr_id)}/revisions/current/review", {"message": body, "comments": by_path})
        except urllib.error.HTTPError as exc:
            if exc.code not in (400, 409, 422):
                raise
            return {**self.post_review_body(pr_id, body + _inline_fallback(comments), verdict), "inline": 0, "inline_failed": len(comments)}
        return {"forge": "gerrit", "via": "rest", "pr_id": pr_id, "inline": len(comments), "inline_failed": 0}


class AzureDevOpsForgeAdapter(_ReviewOnlyAdapter):
    """Azure DevOps Git REST 7.1. repo = project/repository; host = https://dev.azure.com/<organisation>; token = PAT.

    # shortcut: Azure has no unified-diff endpoint, so the diff is rebuilt from the file contents of text files
    # (at most 100 per PR), and issues (work items) are not supported."""

    forge_name = "azure"
    MAX_FILES = 100

    def _api_headers(self) -> dict[str, str]:
        tok = self.token or os.environ.get("AZURE_DEVOPS_TOKEN", "")
        h = {"User-Agent": "rrm/0.1", "Content-Type": "application/json"}
        if tok:
            h["Authorization"] = "Basic " + base64.b64encode(f":{tok}".encode()).decode()
        return h

    def _url(self, path: str) -> str:
        project, _, repo = self.repo.partition("/")
        sep = "&" if "?" in path else "?"
        return f"{self._need_host()}/{urllib.parse.quote(project)}/_apis/git/repositories/{urllib.parse.quote(repo)}/{path}{sep}api-version=7.1"

    def _file(self, path: str, commit: str) -> str:
        q = urllib.parse.urlencode({"path": path, "versionDescriptor.version": commit, "versionDescriptor.versionType": "commit", "$format": "text"})
        try:
            return self._text(self._url(f"items?{q}"), self._api_headers())
        except urllib.error.HTTPError as exc:
            if exc.code == 404:  # the file does not exist on that side
                return ""
            raise

    def _diff(self, pr: dict[str, Any], pr_id: str) -> str:
        its = self._json(self._url(f"pullRequests/{pr_id}/iterations"), self._api_headers()).get("value") or []
        if not its:
            return ""
        last = its[-1]
        base, head = (last.get("commonRefCommit") or {}).get("commitId", ""), (last.get("sourceRefCommit") or {}).get("commitId", "")
        changes = self._json(self._url(f"pullRequests/{pr_id}/iterations/{last['id']}/changes?$top={self.MAX_FILES}"), self._api_headers()).get("changeEntries") or []
        parts = []
        for ch in changes[: self.MAX_FILES]:
            item = ch.get("item") or {}
            path = str(item.get("path") or "")
            if not path or item.get("isFolder"):
                continue
            kind = str(ch.get("changeType") or "")
            old = "" if "add" in kind else self._file(path, base)
            new = "" if "delete" in kind else self._file(path, head)
            rel = path.lstrip("/")
            lines = list(difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                              "/dev/null" if not old else f"a/{rel}", "/dev/null" if not new else f"b/{rel}"))
            if lines:
                parts.append(f"diff --git a/{rel} b/{rel}\n" + "".join(l if l.endswith("\n") else l + "\n" for l in lines))
        return "".join(parts)

    def fetch_submission(self, pr_id: str, classifier: TopicClassifier) -> Submission:
        pr = self._json(self._url(f"pullRequests/{int(pr_id)}"), self._api_headers())
        diff_text = self._diff(pr, str(int(pr_id)))
        by = pr.get("createdBy") or {}
        name = str(by.get("uniqueName") or by.get("displayName") or "unknown")
        files = extract_diff_files(diff_text)
        title, description = str(pr.get("title") or f"PR #{pr_id}"), str(pr.get("description") or "")
        labels = [str(l.get("name")) for l in (pr.get("labels") or []) if isinstance(l, dict)]
        return Submission(
            submission_id=f"azure-pr-{pr.get('pullRequestId', pr_id)}", source_kind="azure_pr", title=title, author_name=name,
            author_email=name if "@" in name else f"{name}@azure.local", created_at=str(pr.get("creationDate") or _now_iso()),
            diff_text=diff_text, description=description, files_changed=files,
            topics=classifier.classify(paths=files, text=f"{title}\n{description}", labels=labels),
            url=f"{self._need_host()}/{self.repo.partition('/')[0]}/_git/{self.repo.partition('/')[2]}/pullrequest/{pr.get('pullRequestId', pr_id)}",
            base_ref=str(pr.get("targetRefName") or "").removeprefix("refs/heads/"),
            head_ref=str(pr.get("sourceRefName") or "").removeprefix("refs/heads/"),
            metadata={"forge": "azure", "via": "rest", "labels": labels, "number": pr.get("pullRequestId", pr_id)},
        )

    def fetch_commits(self, pr_id: str) -> list[dict[str, str]]:
        rows = self._json(self._url(f"pullRequests/{int(pr_id)}/commits"), self._api_headers()).get("value") or []
        return [{"sha": str(r.get("commitId") or ""), "message": str(r.get("comment") or "")} for r in reversed(rows)]  # newest first

    def fetch_ci(self, pr_id: str) -> list[dict[str, str]]:
        rows = self._json(self._url(f"pullRequests/{int(pr_id)}/statuses"), self._api_headers()).get("value") or []
        ok = {"succeeded": "success", "pending": "pending", "notSet": "pending"}
        return [{"name": str((r.get("context") or {}).get("name") or ""), "state": ok.get(str(r.get("state")), "failure")} for r in rows]

    def list_open_prs(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._json(self._url(f"pullrequests?searchCriteria.status=active&$top={limit}"), self._api_headers()).get("value") or []
        return [{"ref": str(r["pullRequestId"]), "version": str((r.get("lastMergeSourceCommit") or {}).get("commitId") or ""),
                 "title": str(r.get("title") or ""), "author": str((r.get("createdBy") or {}).get("uniqueName") or ""),
                 "draft": bool(r.get("isDraft")), "labels": [str(l.get("name")) for l in (r.get("labels") or [])]} for r in rows]

    def _thread(self, pr_id: str, content: str, context: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"comments": [{"parentCommentId": 0, "content": content, "commentType": 1}], "status": 1}
        if context:
            payload["threadContext"] = context
        return self._json(self._url(f"pullRequests/{int(pr_id)}/threads"), self._api_headers(), method="POST", payload=payload)

    def post_review_body(self, pr_id: str, body: str, verdict: str = "comment") -> dict[str, Any]:
        res = self._thread(pr_id, body)
        return {"forge": "azure", "via": "rest", "pr_id": pr_id, "id": res.get("id")}

    def post_review_inline(self, pr_id: str, body: str, verdict: str, comments: list[dict[str, Any]]) -> dict[str, Any]:
        failed: list[dict[str, Any]] = []
        for c in comments:
            pos = {"line": c["line"], "offset": 1}
            try:
                self._thread(pr_id, _plain_suggestions(c["body"]), {"filePath": "/" + c["path"].lstrip("/"), "rightFileStart": pos, "rightFileEnd": pos})
            except urllib.error.HTTPError:
                failed.append(c)
        res = self.post_review_body(pr_id, body + (_inline_fallback(failed) if failed else ""), verdict)
        return {**res, "inline": len(comments) - len(failed), "inline_failed": len(failed)}


def create_forge_adapter(
    forge: str,
    *,
    repo: str = "",
    host: str = "",
    remote: str = "",
    cwd: str | Path | None = None,
    token: str = "",
    use_cli: bool = True,
) -> ForgeAdapter:
    name = forge.strip().lower()
    if name in ("gh", "github"):
        return GitHubForgeAdapter(repo=repo, host=host, remote=remote, cwd=cwd, token=token, use_cli=use_cli)
    if name in ("glab", "gitlab"):
        return GitLabForgeAdapter(repo=repo, host=host, remote=remote, cwd=cwd, token=token, use_cli=use_cli)
    if name in ("fj", "forgejo", "gitea"):
        return ForgejoForgeAdapter(repo=repo, host=host, remote=remote, cwd=cwd, token=token, use_cli=use_cli)
    if name == "bitbucket":
        return BitbucketForgeAdapter(repo=repo, host=host, remote=remote, cwd=cwd, token=token, use_cli=use_cli)
    if name == "bugzilla":
        return BugzillaForgeAdapter(repo=repo, host=host, remote=remote, cwd=cwd, token=token, use_cli=use_cli)
    if name == "gerrit":
        return GerritForgeAdapter(repo=repo, host=host, remote=remote, cwd=cwd, token=token, use_cli=use_cli)
    if name in ("azure", "azuredevops"):
        return AzureDevOpsForgeAdapter(repo=repo, host=host, remote=remote, cwd=cwd, token=token, use_cli=use_cli)
    raise ValueError(f"Unsupported forge: {forge!r} (expected github|gh, gitlab|glab, forgejo|fj|gitea, bitbucket, bugzilla, gerrit, azure)")
