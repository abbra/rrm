"""HTTP server: admin JSON API, webhook endpoint and static UI (stdlib only)."""

from __future__ import annotations

import csv
import hmac
import io
import hashlib
import ipaddress
import ssl
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from .. import urlguard
from ..storage.sync import StoreBundle
from . import mail, needinfo, openapi, releasenotes, sarif, workflow
from ..forges import BugzillaForgeAdapter, ForgeUnsupported, format_review_markdown
from ..models import ReviewFinding, ReviewRecord
from ..topics import TopicClassifier
from . import totp, webauthn
from .budget import cost as budget_cost, priced as budget_priced
from .db import ACCOUNT_ROLES, OUTBOX_STATUSES, ROLES, WebDB, host_guarded, now_iso, same_forge, validate_bugzilla_host
from . import scim
from .ldapauth import LDAP, LDAPDenied, LDAPError
from .oidc import OIDC, OIDCError, STATE_TTL
from .intake import handle_mail, handle_webhook, replay_webhook
from .metrics import CONTENT_TYPE, WebhookCounters, render as render_metrics
from . import trace
from .webhooks import WebhookError, delivery_meta, replay_headers
from .notify import EVENTS, KINDS, validate_target
from .erase import erase_in_memory, erase_in_web
from .backtest import backtest
from .policy import DEFAULT_POLICY, normalize_policy, normalize_preset
from .triage import TriageResult, triage_comment
from .tuning import tune
from .worker import Worker, issue_adapter, issue_view, project_adapter, project_config

log = logging.getLogger("rrm.web")
STATIC_DIR = Path(__file__).parent / "static"
STATIC_FILES = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                "/style.css": ("style.css", "text/css; charset=utf-8"),
                "/i18n.js": ("i18n.js", "text/javascript; charset=utf-8")}
MAX_API_BODY = 1 << 20
BULK_REDELIVER_MAX = 200  # per request; the response says `more` when ignored deliveries remain
REPLAY_HOURLY_CAP = 1000  # replays per project per rolling hour; protects the queue from a runaway "redeliver all"
MAX_STORED_PAYLOAD = 256 << 10  # larger accepted deliveries are logged but cannot be redelivered
MAX_HOOK_BODY = 25 << 20  # GitHub caps webhook payloads at 25 MB
COOKIE = "rrm_session"
LOGIN_WINDOW, LOGIN_MAX_FAILURES = 300, 10


SCIM_TYPE = "application/scim+json"


class Redirect:
    def __init__(self, url: str, cookies: list[str] | None = None) -> None:
        self.url, self.cookies = url, cookies or []


def _csv_text(header: list[str], rows: list[list[Any]], filename: str) -> "Text":
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(header)
    for r in rows:  # a leading = + - @ would be run as a formula by spreadsheets
        w.writerow([f"'{v}" if isinstance(v, str) and v[:1] in "=+-@\t\r" else v for v in r])
    return Text(out.getvalue(), "text/csv; charset=utf-8", filename)


class Text:
    """Non-JSON response body; `filename` makes browsers download it."""

    def __init__(self, body: str, content_type: str, filename: str = "") -> None:
        self.body, self.content_type, self.filename = body.encode(), content_type, filename


class Stream:
    """Server-sent events: one `data: {}` per database change (the page then re-fetches), pings in between.

    Ends after `max_seconds` or at shutdown; EventSource reconnects and so re-authenticates.
    """

    def __init__(self, db: WebDB, closing: threading.Event, release: Callable[[], None], max_seconds: float = 3600.0) -> None:
        self.db, self.closing, self.release, self.max_seconds = db, closing, release, max_seconds

    def run(self, h: "Handler") -> None:
        try:
            h.send_response(200)
            for k, v in (("Content-Type", "text/event-stream"), ("Cache-Control", "no-store"), ("X-Accel-Buffering", "no"),
                         ("X-Content-Type-Options", "nosniff")):
                h.send_header(k, v)
            h.end_headers()
            h.close_connection = True
            h.wfile.write(b"retry: 3000\n\n")
            h.wfile.flush()
            seen, idle, end = self.db.wait_change(-1, 0), 0, time.monotonic() + self.max_seconds
            while not self.closing.is_set() and time.monotonic() < end:
                now = self.db.wait_change(seen, 1.0)
                idle = 0 if now != seen else idle + 1
                if now != seen or idle >= 15:
                    h.wfile.write(b"data: {}\n\n" if now != seen else b": ping\n\n")
                    h.wfile.flush()
                    idle = 0
                seen = now
        except sqlite3.ProgrammingError:  # shutdown closed the database while this stream was waiting for a change
            if not self.closing.is_set():
                raise
        finally:
            self.release()


def _search(text: str, columns: tuple[str, ...]) -> tuple[list[str], list[Any]]:
    """WHERE fragment matching `text` (case-insensitive substring) in any of `columns`."""
    text = text.strip()[:200]
    if not text or not columns:
        return [], []
    like = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    return ["(" + " OR ".join(f"{col} LIKE ? ESCAPE '\\'" for col in columns) + ")"], [like] * len(columns)


class ApiError(Exception):
    def __init__(self, status: int, message: str, scim_type: str = "") -> None:
        super().__init__(message)
        self.status, self.message, self.scim_type = status, message, scim_type


class Status:
    """A JSON result with a status other than 200 (None body: no content)."""

    def __init__(self, status: int, body: Any) -> None:
        self.status, self.body = status, body


def _int(value: str | None, default: int, lo: int = 0, hi: int = 1000) -> int:
    try:
        return max(lo, min(hi, int(value))) if value not in (None, "") else default
    except ValueError:
        raise ApiError(400, "expected an integer") from None


class App:
    def __init__(self, db: WebDB, root: Path, *, public_url: str = "", secure_cookies: bool = False,
                 worker: Worker | None = None, metrics_token: str = "", trusted_proxies: tuple[str, ...] = (),
                 oidc: OIDC | None = None, ldap: LDAP | None = None, scim_token: str = "", scim_default_role: str = "member") -> None:
        self.scim_token, self.scim = scim_token, scim.Users(db, scim_default_role)
        self.oidc = oidc
        self.ldap = ldap
        # X-Forwarded-For is honoured only when the TCP peer is inside one of these networks
        self.trusted_proxies = [ipaddress.ip_network(n, strict=False) for n in trusted_proxies]
        self.db, self.root, self.public_url = db, Path(root), public_url.rstrip("/")
        self.secure_cookies, self.worker = secure_cookies, worker
        self.metrics_token, self.webhook_counts = metrics_token, WebhookCounters()
        self.closing, self._streams, self._streams_lock = threading.Event(), 0, threading.Lock()
        self.setup_token = secrets.token_urlsafe(16) if db.user_count() == 0 else ""
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        self.routes: list[tuple[str, re.Pattern[str], Callable[..., Any], bool]] = []
        self._register()

    # ---- helpers --------------------------------------------------------------------
    def route(self, method: str, pattern: str, fn: Callable[..., Any], auth: bool = True) -> None:
        self.routes.append((method, re.compile(f"^{pattern}$"), fn, auth))

    def client_ip(self, peer: str, forwarded: str) -> str:
        """Peer address, or the right-most X-Forwarded-For entry that is not itself a trusted proxy."""
        def trusted(a: str) -> bool:
            try:
                return any(ipaddress.ip_address(a) in n for n in self.trusted_proxies)
            except ValueError:
                return False

        if not trusted(peer):
            return peer
        for hop in reversed([x.strip() for x in forwarded.split(",") if x.strip()]):
            if not trusted(hop):
                return hop
        return peer

    def _throttled(self, ip: str) -> bool:
        with self._lock:
            now = time.monotonic()
            recent = [t for t in self._failures.get(ip, []) if now - t < LOGIN_WINDOW]
            self._failures[ip] = recent
            return len(recent) >= LOGIN_MAX_FAILURES

    def _fail(self, ip: str) -> None:
        with self._lock:
            self._failures.setdefault(ip, []).append(time.monotonic())

    def project_public(self, p: dict[str, Any], *, counts: bool = True, reveal: bool = True) -> dict[str, Any]:
        llm = p["llm"]
        out = {k: p[k] for k in ("id", "slug", "name", "forge", "repo", "host", "enabled", "bot_login",
                                 "webhook_secret", "policy", "created_at", "team_id")}
        tr = p.get("tracker")
        out["tracker"] = {**{k: tr[k] for k in ("forge", "repo", "host")}, "has_token": bool(tr["token"])} if tr else None
        if p["refs"]["webhook_secret"].startswith(("env:", "file:")):
            out["webhook_secret"] = p["refs"]["webhook_secret"]  # show the reference so saving the form keeps it
        if not reveal:
            out["webhook_secret"] = ""  # only admins may read it
        app = llm.get("github_app")
        out.update(has_token=bool(p["token"]),
                   github_app={"app_id": app["app_id"], "installation_id": app["installation_id"]} if app else None, webhook_path=f"/hooks/{p['slug']}",
                   llm={"provider": llm["provider"], "model": llm["model"], "base_url": llm["base_url"],
                        "has_api_key": bool(llm.get("api_key")), "base_url_locked": bool(llm["base_url"]) and not llm.get("guarded")})
        if counts:
            out["counts"] = self.db.project_counts(p["id"])
        return out

    def _project(self, pid: str) -> dict[str, Any]:
        p = self.db.get_project(int(pid))
        if not p:
            raise ApiError(404, "project not found")
        return p

    def _outbox(self, oid: str) -> dict[str, Any]:
        item = self.db.get_outbox(int(oid))
        if not item:
            raise ApiError(404, "outbox item not found")
        return item

    def _outbox_public(self, item: dict[str, Any], with_detail: bool = False) -> dict[str, Any]:
        p = self.db.one("SELECT slug, name FROM projects WHERE id = ?", (item["project_id"],)) or {}
        out = {k: v for k, v in item.items() if k != "detail"}
        out.update(project_slug=p.get("slug", ""), project_name=p.get("name", ""))
        if with_detail:
            out["detail"] = item["detail"]
        return out

    # ---- routes ---------------------------------------------------------------------
    def _register(self) -> None:
        r = self.route
        r("GET", "/healthz", lambda c: {"ok": True}, auth=False)
        r("GET", "/metrics", self.metrics, auth=False)
        r("GET", "/api/openapi.json", lambda c: openapi.build(self.routes, required_role), auth=False)
        r("GET", "/api/stream", self.stream)
        r("GET", "/api/session", self.session, auth=False)
        r("POST", "/api/setup", self.setup, auth=False)
        for method, handler in (("GET", self.scim_list), ("POST", self.scim_create)):
            r(method, r"/scim/v2/Users", handler, auth=False)
        for method, handler in (("GET", self.scim_get), ("PUT", self.scim_replace), ("PATCH", self.scim_patch), ("DELETE", self.scim_delete)):
            r(method, r"/scim/v2/Users/([^/]+)", handler, auth=False)
        r("GET", r"/scim/v2/ServiceProviderConfig", lambda c: self._scim(c, lambda: scim.service_provider_config()), auth=False)
        r("GET", "/api/oidc/login", self.oidc_login, auth=False)
        r("GET", "/api/oidc/callback", self.oidc_callback, auth=False)
        r("POST", "/api/login", self.login, auth=False)
        r("POST", "/api/logout", self.logout)
        r("GET", "/api/dashboard", self.dashboard)
        r("GET", "/api/workflow", lambda c: workflow.build(self.db, c.user))
        r("GET", "/api/needinfo", self.needinfo_list)
        r("GET", "/api/needinfo/export", self.needinfo_export)
        r("POST", "/api/needinfo/remind", self.needinfo_remind)
        r("POST", "/api/needinfo/drop", self.needinfo_drop)
        r("POST", "/api/needinfo/close", self.needinfo_close)
        r("POST", "/api/needinfo/reassign", self.needinfo_reassign)
        r("POST", "/api/needinfo/message", self.needinfo_message)
        r("POST", "/api/needinfo/snooze", self.needinfo_snooze)
        r("POST", "/api/needinfo/note", self.needinfo_note)
        r("GET", "/api/needinfo/notes", self.needinfo_notes)
        r("GET", "/api/needinfo/notes/export", self.needinfo_notes_export)
        r("POST", "/api/needinfo/notes/delete", self.needinfo_notes_delete)
        r("GET", "/api/projects", lambda c: {"items": [self.project_public(p, reveal=self._can(c, p["id"], "admin")) for p in self.db.list_projects() if self._can(c, p["id"], "viewer")]})
        r("POST", "/api/projects", self.project_create)
        r("POST", "/api/bugzilla/products", self.bugzilla_products)
        r("POST", "/api/projects/import", self.project_import)
        r("GET", r"/api/projects/(\d+)/export", self.project_export)
        r("POST", r"/api/projects/(\d+)/erase", self.project_erase)
        r("POST", r"/api/projects/(\d+)/webhook", self.project_register_webhook)
        r("GET", r"/api/projects/(\d+)", self.project_get)
        r("PUT", r"/api/projects/(\d+)", self.project_update)
        r("DELETE", r"/api/projects/(\d+)", self.project_delete)
        r("POST", r"/api/projects/(\d+)/test", self.project_test)
        r("POST", r"/api/projects/(\d+)/sync", self.project_sync)
        r("POST", r"/api/projects/(\d+)/poll", self.project_poll)
        r("POST", r"/api/projects/(\d+)/enqueue", self.project_enqueue)
        r("POST", r"/api/projects/(\d+)/redeliver-selected", self.redeliver_selected)
        r("POST", r"/api/projects/(\d+)/redeliver-all", self.redeliver_all)
        r("POST", r"/api/projects/(\d+)/redeliver-range", self.redeliver_range)
        r("POST", r"/api/projects/(\d+)/redeliver-failed", self.redeliver_failed)
        r("POST", r"/api/projects/(\d+)/redeliver-ignored", self.redeliver_ignored)
        r("GET", r"/api/projects/(\d+)/memory", self.project_memory)
        r("GET", r"/api/projects/(\d+)/threshold", self.project_threshold)
        r("GET", r"/api/projects/(\d+)/release-notes", self.project_release_notes)
        r("POST", r"/api/projects/(\d+)/backtest", self.project_backtest)
        r("GET", r"/api/projects/(\d+)/usage", self.project_usage)
        r("GET", r"/api/projects/(\d+)/members", lambda c, pid: {"items": self.db.members(self._project(pid)["id"]), "roles": list(ROLES)})
        r("PUT", r"/api/projects/(\d+)/members", self.member_set)
        r("GET", r"/api/projects/(\d+)/invites", self.invite_list)
        r("POST", r"/api/projects/(\d+)/invites", self.invite_create)
        r("DELETE", r"/api/projects/(\d+)/invites/(\d+)", self.invite_revoke)
        r("POST", "/api/invite", self.invite_info, auth=False)
        r("POST", "/api/invite/accept", self.invite_accept, auth=False)
        r("POST", "/api/invite/join", self.invite_join)
        r("GET", "/api/presets", lambda c: {"items": self.db.list_presets() if c.user["role"] != "member" or "admin" in self.db.member_roles(c.user["id"]).values() else []})
        r("GET", "/api/presets/export", self.preset_export)
        r("POST", "/api/presets/import", self.preset_import)
        r("POST", "/api/presets", lambda c: self.preset_save(c, None))
        r("PUT", r"/api/presets/(\d+)", lambda c, pid: self.preset_save(c, int(pid)))
        r("DELETE", r"/api/presets/(\d+)", self.preset_delete)
        r("GET", "/api/teams", lambda c: {"items": self._teams(c), "roles": list(ROLES)})
        r("POST", "/api/teams", lambda c: self._team_write(c, None))
        r("PUT", r"/api/teams/(\d+)", lambda c, tid: self._team_write(c, int(tid)))
        r("DELETE", r"/api/teams/(\d+)", self.team_delete)
        r("PUT", r"/api/teams/(\d+)/members", self.team_member_set)
        r("DELETE", r"/api/teams/(\d+)/members/([^/]+)", self.team_member_remove)
        r("DELETE", r"/api/projects/(\d+)/members/([^/]+)", self.member_remove)
        r("GET", "/api/outbox", self.outbox_list)
        r("POST", "/api/outbox/bulk", self.outbox_bulk)
        r("GET", r"/api/outbox/(\d+)", lambda c, i: self._outbox_public(self._outbox(i), True))
        r("PUT", r"/api/outbox/(\d+)", self.outbox_edit)
        r("GET", r"/api/outbox/(\d+)/diff", self.outbox_diff)
        r("GET", r"/api/outbox/(\d+)/compare", self.outbox_compare)
        r("POST", r"/api/outbox/(\d+)/findings", self.outbox_finding)
        r("POST", r"/api/outbox/(\d+)/(approve|drop|requeue)", self.outbox_decide)
        r("POST", r"/api/outbox/(\d+)/duplicate", self.outbox_duplicate)
        r("POST", r"/api/outbox/(\d+)/assign", self.outbox_assign)
        r("GET", "/api/jobs", self.jobs_list)
        r("GET", r"/api/jobs/(\d+)", self.job_detail)
        r("POST", r"/api/jobs/(\d+)/retry", self.job_retry)
        r("POST", r"/api/jobs/(\d+)/cancel", self.job_cancel)
        r("POST", r"/api/jobs/(\d+)/priority", self.job_priority)
        r("POST", r"/api/jobs/(\d+)/run", self.job_run)
        r("GET", "/api/events", self.events_list)
        r("GET", "/api/deliveries", self.deliveries_list)
        r("POST", r"/api/deliveries/(\d+)/redeliver", self.redeliver)
        r("GET", "/api/stats/feedback", self.feedback_stats)
        r("GET", "/api/stats/trends", self.trends)
        r("GET", "/api/stats/process", self.process_stats)
        r("GET", "/api/channels", lambda c: {"items": [self._channel_public(x) for x in self.db.list_channels()],
                                             "events": list(EVENTS), "kinds": list(KINDS)})
        r("POST", "/api/channels", self.channel_save)
        r("PUT", r"/api/channels/(\d+)", self.channel_save)
        r("DELETE", r"/api/channels/(\d+)", self.channel_delete)
        r("POST", r"/api/channels/(\d+)/test", self.channel_test)
        r("GET", "/api/users", lambda c: {
            "items": self.db.q("SELECT id, username, role, created_at FROM users ORDER BY id") if _is_admin(c) else [],
            "me": c.user["username"], "role": c.user["role"], "roles": list(ACCOUNT_ROLES)})
        r("PUT", r"/api/users/(\d+)", self.user_update)
        r("GET", "/api/me/filters", self.filter_list)
        r("POST", "/api/me/filters", self.filter_save)
        r("DELETE", r"/api/me/filters/(\d+)", self.filter_delete)
        r("GET", "/api/me/passkeys", self.passkey_list)
        r("POST", "/api/me/passkeys/begin", self.passkey_begin)
        r("POST", "/api/me/passkeys/finish", self.passkey_finish)
        r("DELETE", r"/api/me/passkeys/(\d+)", self.passkey_delete)
        r("POST", "/api/passkey/login/begin", self.passkey_login_begin, auth=False)
        r("POST", "/api/passkey/login/finish", self.passkey_login_finish, auth=False)
        r("GET", "/api/me/totp", self.totp_status)
        r("POST", "/api/me/totp/setup", self.totp_setup)
        r("POST", "/api/me/totp/enable", self.totp_enable)
        r("POST", "/api/me/totp/disable", self.totp_disable)
        r("POST", "/api/me/totp/recovery-codes", self.totp_recovery)
        r("GET", "/api/me/tokens", self.tokens_list)
        r("POST", "/api/me/tokens", self.token_create)
        r("GET", "/api/me/sessions", self.sessions_list)
        r("POST", "/api/me/sessions/revoke-others", self.sessions_revoke_others)
        r("DELETE", r"/api/me/sessions/(\d+)", self.session_revoke)
        r("DELETE", r"/api/me/tokens/(\d+)", self.token_delete)
        r("POST", "/api/users", self.user_create)
        r("DELETE", r"/api/users/(\d+)", self.user_delete)
        r("POST", "/api/password", self.password)
        r("GET", "/api/audit", self.audit_list)
        r("GET", "/api/audit/export", self.audit_export)
        r("GET", "/api/audit/feed", self.event_feed)
        r("POST", "/api/maintenance/cleanup", self.cleanup_now)
        r("POST", r"/hooks/([a-z0-9-]+)", self.webhook, auth=False)
        r("POST", r"/hooks/([a-z0-9-]+)/issues", lambda c, slug: self.webhook(c, slug, tracker=True), auth=False)
        r("POST", r"/hooks/([a-z0-9-]+)/sarif", self.sarif_upload, auth=False)
        r("POST", "/integrations/slack", self.slack_action, auth=False)
        r("POST", r"/hooks/([a-z0-9-]+)/mail", lambda c, slug: self.webhook(c, slug, handle_mail), auth=False)

    MAX_STREAMS = 64

    def stream(self, c: "Request") -> Stream:
        with self._streams_lock:
            if self._streams >= self.MAX_STREAMS:
                raise ApiError(503, "too many live-update connections")
            self._streams += 1

        def release() -> None:
            with self._streams_lock:
                self._streams -= 1

        return Stream(self.db, self.closing, release)

    # ---- SCIM: provisioning by an identity provider, authenticated by one static bearer token ----
    def _scim(self, c: "Request", fn: Any) -> Any:
        supplied = c.headers.get("Authorization", "").removeprefix("Bearer ")
        if not self.scim_token:
            raise ApiError(404, "not found")
        if not hmac.compare_digest(supplied.encode(), self.scim_token.encode()):
            raise ApiError(401, "SCIM token required")
        try:
            return fn()
        except scim.ScimError as exc:
            raise ApiError(exc.status, exc.detail, exc.scim_type) from None

    @property
    def _base(self) -> str:
        return self.public_url

    def scim_list(self, c: "Request") -> Any:
        return self._scim(c, lambda: self.scim.list(c.query, self._base))

    def scim_create(self, c: "Request") -> Any:
        return self._scim(c, lambda: Status(201, self.scim.create(c.json(), self._base)))

    def scim_get(self, c: "Request", uid: str) -> Any:
        return self._scim(c, lambda: self.scim.get(uid, self._base))

    def scim_replace(self, c: "Request", uid: str) -> Any:
        return self._scim(c, lambda: self.scim.replace(uid, c.json(), self._base))

    def scim_patch(self, c: "Request", uid: str) -> Any:
        return self._scim(c, lambda: self.scim.patch(uid, c.json(), self._base))

    def scim_delete(self, c: "Request", uid: str) -> Any:
        return self._scim(c, lambda: (self.scim.delete(uid), Status(204, None))[1])

    def metrics(self, c: "Request") -> Text:
        # Disabled (404) unless a token is configured: the numbers and project slugs are not public.
        if not self.metrics_token:
            raise ApiError(404, "not found")
        supplied = c.headers.get("Authorization", "").removeprefix("Bearer ")
        if not hmac.compare_digest(supplied.encode(), self.metrics_token.encode()):
            raise ApiError(401, "metrics token required")
        return Text(render_metrics(self.db, self.webhook_counts, self.worker.timings if self.worker else None), CONTENT_TYPE)

    # ---- auth -----------------------------------------------------------------------
    def session(self, c: "Request") -> dict[str, Any]:
        return {"authenticated": bool(c.user), "setup_required": bool(self.setup_token),
                "username": c.user["username"] if c.user else "", "role": c.user["role"] if c.user else "", "public_url": self.public_url, "oidc": self.oidc is not None, "ldap": self.ldap is not None, "passkeys": bool(self.public_url),
                "memberships": self.db.member_roles(c.user["id"]) if c.user else {}}

    def _login_response(self, c: "Request", user: dict[str, Any]) -> dict[str, Any]:
        token = self.db.new_session(user["id"], c.ip, c.headers.get("User-Agent", ""))
        flags = "; HttpOnly; SameSite=Strict; Path=/; Max-Age=604800" + ("; Secure" if self.secure_cookies else "")
        c.set_cookie = f"{COOKIE}={token}{flags}"
        return {"ok": True, "username": user["username"]}

    STATE_COOKIE = "rrm_oidc"

    def _oidc_redirect_uri(self) -> str:
        if not self.oidc or not self.public_url:
            raise ApiError(404, "single sign-on is not configured")
        return f"{self.public_url}/api/oidc/callback"

    def oidc_login(self, c: "Request") -> Redirect:
        redirect_uri = self._oidc_redirect_uri()
        try:
            url, rec = self.oidc.authorize_url(redirect_uri)  # type: ignore[union-attr]
        except OIDCError as exc:
            raise ApiError(502, str(exc)) from None
        self.db.oidc_put(rec, STATE_TTL)
        # Lax: the browser returns from the identity provider through a cross-site redirect
        flags = f"; HttpOnly; SameSite=Lax; Path=/api/oidc; Max-Age={STATE_TTL}" + ("; Secure" if self.secure_cookies else "")
        return Redirect(url, [f"{self.STATE_COOKIE}={rec['state']}{flags}"])

    def oidc_callback(self, c: "Request") -> Redirect:
        redirect_uri = self._oidc_redirect_uri()
        state = c.query.get("state", "")
        jar = {k.strip(): v for k, _, v in (p.partition("=") for p in c.headers.get("Cookie", "").split(";"))}
        rec = self.db.oidc_take(state) if state and hmac.compare_digest(jar.get(self.STATE_COOKIE, ""), state) else None
        if not rec or c.query.get("error") or not c.query.get("code"):
            self.db.audit("-", "login_failed", f"{c.ip} (single sign-on: {c.query.get('error') or 'bad state'})")
            raise ApiError(400, "single sign-on failed; start again from the sign-in page")
        try:
            claims = self.oidc.claims(c.query["code"], rec, redirect_uri)  # type: ignore[union-attr]
            user = self.db.sso_user(f"{self.oidc.issuer}|{claims['sub']}", OIDC.username(claims), self.oidc.role_for(claims),  # type: ignore[union-attr]
                                    sync_role=bool(self.oidc.role_claim))  # type: ignore[union-attr]
        except (OIDCError, ValueError) as exc:
            self.db.audit("-", "login_failed", f"{c.ip} (single sign-on: {exc})")
            raise ApiError(403, str(exc)) from None
        self.db.audit(user["username"], "login", f"{c.ip} (single sign-on)")
        self._login_response(c, user)
        clear = f"{self.STATE_COOKIE}=; HttpOnly; SameSite=Lax; Path=/api/oidc; Max-Age=0"
        return Redirect(self.public_url + "/", [c.set_cookie, clear])

    def setup(self, c: "Request") -> dict[str, Any]:
        b = c.json()
        with self._lock:
            if not self.setup_token or not hmac.compare_digest(str(b.get("token", "")), self.setup_token):
                raise ApiError(403, "invalid or expired setup token")
            try:
                uid = self.db.create_user(str(b.get("username", "")), str(b.get("password", "")))
            except ValueError as exc:
                raise ApiError(400, str(exc)) from None
            self.setup_token = ""
        self.db.audit(b["username"], "setup", "first admin created")
        return self._login_response(c, {"id": uid, "username": b["username"].strip()})

    def login(self, c: "Request") -> dict[str, Any]:
        b = c.json()
        name = str(b.get("username", "")).strip().lower()[:64]
        keys = (c.ip, f"user:{name}")  # per address and per account, so spreading guesses over many IPs does not help
        if any(self._throttled(k) for k in keys):
            raise ApiError(429, "too many failed logins; try again later")
        user = self.db.check_login(str(b.get("username", "")), str(b.get("password", "")))
        if not user and self.ldap:
            user = self._ldap_login(c, str(b.get("username", "")), str(b.get("password", "")))
        if not user:
            for k in keys:
                self._fail(k)
            self.db.audit(str(b.get("username", ""))[:64], "login_failed", c.ip)
            raise ApiError(401, "invalid username or password")
        if user["totp_secret"] and not str(user["sso"] or "").startswith("ldap|"):  # the directory owns directory users' factors
            code = str(b.get("code", ""))
            if not code:
                return {"totp_required": True}  # password was right; ask for the second factor
            if not self.db.totp_check(user, code):
                for k in keys:
                    self._fail(k)
                self.db.audit(user["username"], "login_failed", f"{c.ip} (bad 2FA code)")
                raise ApiError(401, "invalid authentication code")
        self.db.audit(user["username"], "login", c.ip)
        return self._login_response(c, user)

    def _ldap_login(self, c: "Request", username: str, password: str) -> dict[str, Any] | None:
        """Directory sign-in for names that are not local password accounts (a local account is never taken over)."""
        local = self.db.one("SELECT sso, provisioned FROM users WHERE username = ?", (username.strip().lower(),))
        if local and not (str(local["sso"] or "").startswith("ldap|") or (local["provisioned"] and not local["sso"])):
            return None
        try:
            dn, groups = self.ldap.authenticate(username, password)  # type: ignore[union-attr]
            return self.db.sso_user(f"ldap|{dn.lower()}", username.strip().lower()[:64], self.ldap.role_for(groups), sync_role=bool(self.ldap.role_map))  # type: ignore[union-attr]
        except LDAPDenied:
            return None
        except (LDAPError, ValueError) as exc:
            self.db.audit(username.strip()[:64], "login_failed", f"{c.ip} (ldap: {exc})")
            return None

    # ---- own account: two-factor and API tokens (session only, never via a bearer token) ----
    def _session_only(self, c: "Request") -> None:
        if c.via_token:
            raise ApiError(403, "manage your account in the web UI, not with an API token")

    # ---- saved review-queue filters, private to the user ----
    FILTER_KEYS = ("status", "project", "q", "assignee", "recent")

    def filter_list(self, c: "Request") -> dict[str, Any]:
        return {"items": [{"id": r["id"], "name": r["name"], "filter": json.loads(r["filter_json"])}
                          for r in self.db.q("SELECT id, name, filter_json FROM saved_filters WHERE user_id = ? ORDER BY name", (c.user["id"],))]}

    def filter_save(self, c: "Request") -> dict[str, Any]:
        b = c.json()
        name = str(b.get("name", "")).strip()
        spec = b.get("filter")
        if not name or len(name) > 64:
            raise ApiError(400, "name must be 1-64 characters")
        if not isinstance(spec, dict) or any(k not in self.FILTER_KEYS or not isinstance(v, str) or len(v) > 200 for k, v in spec.items()):
            raise ApiError(400, f"filter must be an object with string values for {', '.join(self.FILTER_KEYS)}")
        if self.db.q("SELECT COUNT(*) n FROM saved_filters WHERE user_id = ?", (c.user["id"],))[0]["n"] >= 50 and \
                not self.db.one("SELECT 1 FROM saved_filters WHERE user_id = ? AND name = ?", (c.user["id"], name)):
            raise ApiError(400, "at most 50 saved filters")
        self.db.x("INSERT INTO saved_filters(user_id, name, filter_json, created_at) VALUES (?,?,?,?) "
                  "ON CONFLICT(user_id, name) DO UPDATE SET filter_json = excluded.filter_json", (c.user["id"], name, json.dumps(spec), now_iso()))
        return self.filter_list(c)

    def filter_delete(self, c: "Request", fid: str) -> dict[str, Any]:
        if not self.db.x("DELETE FROM saved_filters WHERE id = ? AND user_id = ?", (int(fid), c.user["id"])).rowcount:
            raise ApiError(404, "no such filter")
        return self.filter_list(c)

    PASSKEY_TTL = 300

    def _rp(self) -> tuple[str, str]:
        try:
            return webauthn.rp_of(self.public_url)
        except webauthn.WebAuthnError as exc:
            raise ApiError(404, str(exc)) from None

    def _challenge(self, purpose: str) -> str:
        challenge = webauthn.b64u(secrets.token_bytes(32))
        self.db.oidc_put({"state": challenge, "nonce": purpose, "verifier": ""}, self.PASSKEY_TTL)
        return challenge

    def _take_challenge(self, challenge: str, purpose: str) -> None:
        rec = self.db.oidc_take(challenge)
        if not rec or rec["nonce"] != purpose:
            raise ApiError(400, "the passkey challenge expired; try again")

    def passkey_list(self, c: "Request") -> dict[str, Any]:
        self._session_only(c)
        return {"available": bool(self.public_url), "items": [{k: v for k, v in p.items() if k != "cred_id"} for p in self.db.passkeys(c.user["id"])]}

    def passkey_begin(self, c: "Request") -> dict[str, Any]:
        self._session_only(c)
        rp_id, _ = self._rp()
        return {"challenge": self._challenge(f"reg:{c.user['id']}"), "rp": {"id": rp_id, "name": "rrm"},
                "user": {"id": webauthn.b64u(str(c.user["id"]).encode()), "name": c.user["username"], "displayName": c.user["username"]},
                "pubKeyCredParams": [{"type": "public-key", "alg": -7}], "timeout": 60000, "attestation": "none",
                "authenticatorSelection": {"residentKey": "required", "userVerification": "preferred"},
                "excludeCredentials": [{"type": "public-key", "id": p["cred_id"]} for p in self.db.passkeys(c.user["id"])]}

    def passkey_finish(self, c: "Request") -> dict[str, Any]:
        self._session_only(c)
        b = c.json()
        rp_id, origin = self._rp()
        try:
            client = json.loads(webauthn.unb64u(str(b.get("clientDataJSON", ""))))
            self._take_challenge(str(client.get("challenge", "")), f"reg:{c.user['id']}")
            cred, x, y, count = webauthn.verify_registration(rp_id, origin, client["challenge"], b["clientDataJSON"], str(b.get("attestationObject", "")))
            self.db.passkey_add(c.user["id"], webauthn.b64u(cred), x, y, count, str(b.get("name", "")))
        except (webauthn.WebAuthnError, ValueError, KeyError, AttributeError) as exc:
            raise ApiError(400, f"passkey registration failed: {exc}") from None
        self.db.audit(c.user["username"], "passkey_add", str(b.get("name", ""))[:64])
        return {"ok": True}

    def passkey_delete(self, c: "Request", pid: str) -> dict[str, Any]:
        self._session_only(c)
        if not self.db.passkey_delete(c.user["id"], int(pid)):
            raise ApiError(404, "no such passkey")
        self.db.audit(c.user["username"], "passkey_delete", pid)
        return {"ok": True}

    def passkey_login_begin(self, c: "Request") -> dict[str, Any]:
        rp_id, _ = self._rp()
        if self._throttled(c.ip):
            raise ApiError(429, "too many failed logins; try again later")
        return {"challenge": self._challenge("login"), "rpId": rp_id, "timeout": 60000, "userVerification": "preferred", "allowCredentials": []}

    def passkey_login_finish(self, c: "Request") -> dict[str, Any]:
        b = c.json()
        rp_id, origin = self._rp()
        if self._throttled(c.ip):
            raise ApiError(429, "too many failed logins; try again later")
        try:
            row = self.db.one("SELECT p.*, u.username FROM passkeys p JOIN users u ON u.id = p.user_id WHERE p.cred_id = ? AND u.active = 1",
                              (str(b.get("id", "")),))
            if not row:
                raise webauthn.WebAuthnError("unknown passkey")
            client = json.loads(webauthn.unb64u(str(b.get("clientDataJSON", ""))))
            self._take_challenge(str(client.get("challenge", "")), "login")
            count = webauthn.verify_assertion(rp_id, origin, client["challenge"], (int(row["x"], 16), int(row["y"], 16)), row["sign_count"],
                                              b["clientDataJSON"], str(b.get("authenticatorData", "")), str(b.get("signature", "")))
        except (webauthn.WebAuthnError, ValueError, KeyError, AttributeError, ApiError) as exc:
            self._fail(c.ip)
            self.db.audit("-", "login_failed", f"{c.ip} (passkey: {getattr(exc, 'message', exc)})")
            raise ApiError(401, "passkey sign-in failed") from None
        self.db.x("UPDATE passkeys SET sign_count = ?, last_used_at = ? WHERE id = ?", (count, now_iso(), row["id"]))
        user = self.db.one("SELECT * FROM users WHERE id = ?", (row["user_id"],))
        self.db.audit(row["username"], "login", f"{c.ip} (passkey)")
        return self._login_response(c, user)  # type: ignore[arg-type]  # a passkey is already two factors: no TOTP prompt

    def totp_status(self, c: "Request") -> dict[str, Any]:
        self._session_only(c)
        return {"enabled": bool(c.user["totp_secret"]), "recovery_left": self.db.recovery_left(c.user["id"])}

    def totp_setup(self, c: "Request") -> dict[str, Any]:
        self._session_only(c)
        if c.user["totp_secret"]:
            raise ApiError(409, "two-factor authentication is already enabled")
        secret = totp.new_secret()
        self.db.totp_begin(c.user["id"], secret)
        return {"secret": secret, "uri": totp.uri(secret, c.user["username"])}

    def totp_enable(self, c: "Request") -> dict[str, Any]:
        self._session_only(c)
        if not self.db.totp_finish(c.user["id"], str(c.json().get("code", ""))):
            raise ApiError(400, "code does not match; check the authenticator and the clock")
        self.db.audit(c.user["username"], "totp_enable")
        return {"ok": True, "recovery_codes": self.db.new_recovery_codes(c.user["id"])}  # shown once

    def totp_recovery(self, c: "Request") -> dict[str, Any]:
        self._session_only(c)
        if not c.user["totp_secret"]:
            raise ApiError(409, "two-factor authentication is not enabled")
        if not self.db.check_login(c.user["username"], str(c.json().get("password", ""))):
            raise ApiError(403, "password is wrong")
        self.db.audit(c.user["username"], "recovery_codes_regenerated")
        return {"recovery_codes": self.db.new_recovery_codes(c.user["id"])}

    def totp_disable(self, c: "Request") -> dict[str, Any]:
        self._session_only(c)
        if not self.db.check_login(c.user["username"], str(c.json().get("password", ""))):
            raise ApiError(403, "password is wrong")
        self.db.totp_disable(c.user["id"])
        self.db.audit(c.user["username"], "totp_disable")
        return {"ok": True}

    def tokens_list(self, c: "Request") -> dict[str, Any]:
        self._session_only(c)
        return {"items": self.db.list_api_tokens(c.user["id"])}

    def token_create(self, c: "Request") -> dict[str, Any]:
        self._session_only(c)
        name = str(c.json().get("name", "")).strip()
        if not name:
            raise ApiError(400, "name is required")
        tid, token = self.db.create_api_token(c.user["id"], name)
        self.db.audit(c.user["username"], "token_create", name)
        return {"id": tid, "name": name, "token": token}  # shown once; only its hash is stored

    def token_delete(self, c: "Request", tid: str) -> dict[str, Any]:
        self._session_only(c)
        if not self.db.delete_api_token(c.user["id"], int(tid)):
            raise ApiError(404, "token not found")
        self.db.audit(c.user["username"], "token_delete", tid)
        return {"ok": True}

    def sessions_list(self, c: "Request") -> dict[str, Any]:
        self._session_only(c)
        return {"items": self.db.list_sessions(c.user["id"], c.cookie_token)}

    def sessions_revoke_others(self, c: "Request") -> dict[str, Any]:
        self._session_only(c)
        n = self.db.revoke_other_sessions(c.user["id"], c.cookie_token)
        self.db.audit(c.user["username"], "sessions_revoke_others", str(n))
        return {"revoked": n}

    def session_revoke(self, c: "Request", sid: str) -> dict[str, Any]:
        self._session_only(c)
        if not self.db.revoke_session(c.user["id"], int(sid)):
            raise ApiError(404, "session not found")
        self.db.audit(c.user["username"], "session_revoke", sid)
        return {"ok": True}

    def logout(self, c: "Request") -> dict[str, Any]:
        self.db.end_session(c.cookie_token)
        c.set_cookie = f"{COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
        return {"ok": True}

    def user_create(self, c: "Request") -> dict[str, Any]:
        b = c.json()
        try:
            uid = self.db.create_user(str(b.get("username", "")), str(b.get("password", "")), str(b.get("role", "")))
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "user_create", f"{b['username']} ({b['role']})")
        return {"id": uid, "username": b["username"].strip()}

    def user_update(self, c: "Request", uid: str) -> dict[str, Any]:
        role = str(c.json().get("role", ""))
        if int(uid) == c.user["id"]:
            raise ApiError(400, "you cannot change your own role")
        try:
            self.db.set_role(int(uid), role)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "user_role", f"#{uid} -> {role}")
        return {"ok": True}

    def user_delete(self, c: "Request", uid: str) -> dict[str, Any]:
        if int(uid) == c.user["id"]:
            raise ApiError(400, "you cannot delete your own account")
        try:
            self.db.delete_user(int(uid))
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "user_delete", uid)
        return {"ok": True}

    def password(self, c: "Request") -> dict[str, Any]:
        b = c.json()
        if not self.db.check_login(c.user["username"], str(b.get("current", ""))):
            raise ApiError(403, "current password is wrong")
        try:
            self.db.set_password(c.user["id"], str(b.get("new", "")))
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "password_change")
        return self._login_response(c, c.user)  # set_password revoked all sessions, including this one

    # ---- dashboard / lists ------------------------------------------------------------
    @staticmethod
    def _channel_public(ch: dict[str, Any]) -> dict[str, Any]:
        t = ch["target"]  # a webhook URL is a credential: show only where it points
        hint = t if ch["kind"] == "email" else re.sub(r"^(https?://[^/]+).*$", r"\1/…", t)
        return {k: v for k, v in ch.items() if k not in ("target", "secret")} | {"target_hint": hint, "has_secret": bool(ch["secret"])}

    def channel_save(self, c: "Request", cid: str = "") -> dict[str, Any]:
        b = c.json()
        old = self.db.get_channel(int(cid)) if cid else None
        if cid and not old:
            raise ApiError(404, "channel not found")
        old = old or {}
        name = str(b.get("name", old.get("name", ""))).strip()
        kind = str(b.get("kind", old.get("kind", "")))
        events = b.get("events", old.get("events", []))
        if not name or len(name) > 64:
            raise ApiError(400, "name is required (max 64 characters)")
        if kind not in KINDS:
            raise ApiError(400, f"kind must be one of {', '.join(KINDS)}")
        if not isinstance(events, list) or not events or any(e not in EVENTS for e in events):
            raise ApiError(400, f"events must be a non-empty list from: {', '.join(EVENTS)}")
        project_id = b.get("project_id", old.get("project_id"))
        if project_id is not None and not self.db.get_project(int(project_id)):
            raise ApiError(400, "unknown project")
        try:
            target = validate_target(kind, str(b.get("target") or old.get("target", "")))
            secret = str(b.get("secret") or old.get("secret", "")) if kind in ("webhook", "jira", "linear") else ""
            if kind == "webhook" and len(secret) < 16:
                raise ValueError("a webhook channel needs a signing secret of at least 16 characters")
            if kind == "jira" and ":" not in secret:
                raise ValueError("a Jira channel needs the secret email:api-token")
            if kind == "linear" and not secret:
                raise ValueError("a Linear channel needs the API key as secret")
            saved = self.db.save_channel({"name": name, "kind": kind, "target": target, "events": events, "secret": secret,
                                          "project_id": project_id, "enabled": bool(b.get("enabled", old.get("enabled", True)))},
                                         int(cid) if cid else None)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        except sqlite3.IntegrityError:
            raise ApiError(409, "a channel with this name already exists") from None
        self.db.audit(c.user["username"], "channel_save", f"{name} ({kind})")
        return self._channel_public(self.db.get_channel(saved))  # type: ignore[arg-type]

    def channel_delete(self, c: "Request", cid: str) -> dict[str, Any]:
        if not self.db.delete_channel(int(cid)):
            raise ApiError(404, "channel not found")
        self.db.audit(c.user["username"], "channel_delete", cid)
        return {"ok": True}

    def channel_test(self, c: "Request", cid: str) -> dict[str, Any]:
        ch = self.db.get_channel(int(cid))
        if not ch:
            raise ApiError(404, "channel not found")
        if not self.worker:
            raise ApiError(409, "no worker running")
        err = self.worker.notifier.deliver(ch, "test", "RRM test notification", f"Sent by {c.user['username']}.", {"event": "test"})
        return {"ok": not err, "error": err}

    def trends(self, c: "Request") -> dict[str, Any]:
        """Per UTC day for the last `days` (default 30, max 365): webhooks received, results produced, published, dropped, failed jobs."""
        days = _int(c.query.get("days"), 30, 1, 365)
        pid = _int(c.query["project_id"], 0) if c.query.get("project_id") else None
        today = datetime.now(timezone.utc).date()
        span = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
        series = {k: dict.fromkeys(span, 0) for k in ("events", "reviews", "triage", "published", "dropped", "jobs_failed")}
        queries = {
            "events": ("events", "received_at", ""), "reviews": ("outbox", "created_at", "kind='pr_review'"),
            "triage": ("outbox", "created_at", "kind='issue_triage'"), "published": ("outbox", "published_at", "status='published'"),
            "dropped": ("outbox", "decided_at", "status='dropped'"), "jobs_failed": ("jobs", "finished_at", "status='failed'")}
        for key, (table, col, cond) in queries.items():
            where = [f"substr({col},1,10) >= ?", self._scope(c)] + ([cond] if cond else []) + (["project_id = ?"] if pid else [])
            for r in self.db.q(f"SELECT substr({col},1,10) AS day, COUNT(*) AS n FROM {table} WHERE {' AND '.join(where)} GROUP BY day",
                               [span[0], *([pid] if pid else [])]):
                if r["day"] in series[key]:
                    series[key][r["day"]] = r["n"]
        return {"days": span, "series": {k: [v[d] for d in span] for k, v in series.items()}}

    def process_stats(self, c: "Request") -> dict[str, Any]:
        """Per project over the last `days`: hours from result to decision (median, 90th percentile), decision to publish, backlog age, SLA breaches."""
        days = _int(c.query.get("days"), 30, 1, 365)
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - days * 86400))
        now = datetime.now(timezone.utc)
        hrs = lambda a, b: (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 3600  # noqa: E731

        def pick(xs: list[float], q: float) -> float | None:
            return round(sorted(xs)[min(len(xs) - 1, int(q * len(xs)))], 2) if xs else None

        out = []
        for p in self.db.list_projects():
            if not self._can(c, p["id"], "viewer"):
                continue
            rows = self.db.q("SELECT created_at, decided_at, published_at, status, auto, json_extract(detail_json, '$.sla_alerted') AS alerted "
                             "FROM outbox WHERE project_id = ? AND created_at >= ?", (p["id"], since))
            made = [hrs(r["created_at"], r["decided_at"]) for r in rows if r["decided_at"] and not r["auto"]]
            publish = [hrs(r["decided_at"], r["published_at"]) for r in rows if r["decided_at"] and r["published_at"]]
            pending = [hrs(r["created_at"], now.isoformat()) for r in rows if r["status"] == "pending"]
            out.append({"project": p["slug"], "decided": len(made), "decision_p50": pick(made, 0.5), "decision_p90": pick(made, 0.9),
                        "publish_p50": pick(publish, 0.5), "pending": len(pending), "oldest_pending": round(max(pending), 2) if pending else None,
                        "sla_hours": p["policy"]["sla_hours"], "breaches": sum(1 for r in rows if r["alerted"])})
        return {"days": days, "projects": out}

    def feedback_stats(self, c: "Request") -> dict[str, Any]:
        """How admins treat generated results: kept as-is, edited first, or dropped; per project and verdict."""
        def rows(by: str) -> list[dict[str, Any]]:
            return self.db.q(
                f"SELECT {by} AS key, COUNT(*) AS total, "
                "SUM(status IN ('approved','publishing','published','failed') AND auto = 0) AS approved, "
                "SUM(status = 'dropped') AS dropped, SUM(auto = 1) AS auto, "
                "SUM(edited = 1 AND status != 'dropped') AS edited, SUM(status = 'pending') AS pending "
                f"FROM outbox x WHERE {self._scope(c)} GROUP BY {by} ORDER BY total DESC")
        return {"projects": [{**r, "project": (self.db.get_project(r["key"]) or {}).get("slug", "")} for r in rows("project_id")],
                "verdicts": rows("CASE WHEN verdict = '' THEN kind ELSE verdict END")}

    def dashboard(self, c: "Request") -> dict[str, Any]:
        n = lambda sql, *a: self.db.q(sql, a)[0]["n"]  # noqa: E731
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 7 * 86400))
        seen = self._scope(c)
        return {
            "projects": n(f"SELECT COUNT(*) n FROM projects WHERE {self._scope(c, 'id')}"),
            "mine": n(f"SELECT COUNT(*) n FROM outbox WHERE status='pending' AND assignee=? AND {seen}", c.user["username"]),
            "outbox_pending": n(f"SELECT COUNT(*) n FROM outbox WHERE status='pending' AND {seen}"),
            "outbox_failed": n(f"SELECT COUNT(*) n FROM outbox WHERE status='failed' AND {seen}"),
            "jobs_queued": n(f"SELECT COUNT(*) n FROM jobs WHERE status IN ('queued','running') AND {seen}"),
            "jobs_failed": n(f"SELECT COUNT(*) n FROM jobs WHERE status='failed' AND {seen}"),
            "published_7d": n(f"SELECT COUNT(*) n FROM outbox WHERE status='published' AND COALESCE(NULLIF(published_at,''), decided_at) >= ? AND {seen}", since),
            "recent_events": self.db.q(
                "SELECT x.*, (SELECT slug FROM projects WHERE id = x.project_id) AS project_slug "
                f"FROM events x WHERE {seen} ORDER BY x.id DESC LIMIT 10"),
        }

    def _page(self, table: str, where: list[str], params: list[Any], c: "Request", select: str, order: str) -> dict[str, Any]:
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        limit, offset = _int(c.query.get("limit"), 25, 1, 200), _int(c.query.get("offset"), 0, 0, 10**9)
        total = self.db.q(f"SELECT COUNT(*) n FROM {table} x{clause}", params)[0]["n"]
        rows = self.db.q(f"SELECT {select} FROM {table} x{clause} ORDER BY {order} LIMIT ? OFFSET ?", [*params, limit, offset])
        return {"items": rows, "total": total}

    def _filters(self, c: "Request", status_ok: tuple[str, ...] = (), search: tuple[str, ...] = (),
                 status_groups: dict[str, tuple[str, ...]] | None = None) -> tuple[list[str], list[Any]]:
        where: list[str] = [self._scope(c)]
        params: list[Any] = []
        where_q, params_q = _search(c.query.get("q", ""), search)
        where += where_q
        params += params_q
        status = c.query.get("status", "")
        if status and status != "all":
            groups = status_groups or {}
            if status_ok and status not in status_ok and status not in groups:
                raise ApiError(400, f"status must be one of {', '.join((*status_ok, *groups))}, all")
            if status in groups:
                where.append(f"x.status IN ({', '.join('?' for _ in groups[status])})")
                params.extend(groups[status])
            else:
                where.append("x.status = ?")
                params.append(status)
        if c.query.get("project_id"):
            where.append("x.project_id = ?")
            params.append(_int(c.query["project_id"], 0))
        return where, params

    def events_list(self, c: "Request") -> dict[str, Any]:
        where, params = self._filters(c)
        return self._page("events", where, params, c,
                          "x.*, (SELECT slug FROM projects WHERE id = x.project_id) AS project_slug", "x.id DESC")

    def jobs_list(self, c: "Request") -> dict[str, Any]:
        where, params = self._filters(c, search=("x.ref", "x.kind", "x.error"), status_groups={"active": ("queued", "running")})
        page = self._page("jobs", where, params, c,
                          "x.id, x.project_id, x.kind, x.ref, x.status, x.priority, x.attempts, x.error, x.created_at, x.started_at, "
                          "x.finished_at, (SELECT slug FROM projects WHERE id = x.project_id) AS project_slug", "x.id DESC")
        return page

    def job_detail(self, c: "Request", jid: str) -> dict[str, Any]:
        job = self.db.one("SELECT j.*, (SELECT slug FROM projects WHERE id = j.project_id) AS project_slug "
                          "FROM jobs j WHERE id=?", (int(jid),))
        if not job:
            raise ApiError(404, "no such job")
        job["payload"] = json.loads(job.pop("payload_json"))
        job["outbox"] = self.db.q("SELECT id, kind, status, verdict FROM outbox WHERE job_id=? ORDER BY id", (job["id"],))
        job["logs"] = self.db.job_logs(job["id"])
        return job

    def job_retry(self, c: "Request", jid: str) -> dict[str, Any]:
        cur = self.db.x("UPDATE jobs SET status='queued', attempts=0, error='', run_after=?, finished_at='' "
                        "WHERE id=? AND status IN ('failed','cancelled')", (now_iso(), int(jid)))
        if not cur.rowcount:
            raise ApiError(409, "only failed or cancelled jobs can be retried")
        self.db.audit(c.user["username"], "job_retry", jid)
        return self.db.one("SELECT id, project_id, kind, ref, status, attempts, error, created_at, started_at, finished_at "
                           "FROM jobs WHERE id=?", (int(jid),)) or {}

    def job_cancel(self, c: "Request", jid: str) -> dict[str, Any]:
        # shortcut: a running job cannot be interrupted (handlers are synchronous); cancel it before it starts
        cur = self.db.x("UPDATE jobs SET status='cancelled', finished_at=?, error='cancelled by ' || ? "
                        "WHERE id=? AND status='queued'", (now_iso(), c.user["username"], int(jid)))
        if not cur.rowcount:
            raise ApiError(409, "only queued jobs can be cancelled")
        self.db.audit(c.user["username"], "job_cancel", jid)
        return {"id": int(jid), "status": "cancelled"}

    def job_run(self, c: "Request", jid: str) -> dict[str, Any]:
        if not self.worker:
            raise ApiError(409, "no worker available")
        if not self.worker.start_manual_job(int(jid)):
            raise ApiError(409, "job is not ready or another manual job is running")
        self.db.audit(c.user["username"], "job_run", jid)
        return {"id": int(jid), "started": True}

    def job_priority(self, c: "Request", jid: str) -> dict[str, Any]:
        prio = c.json().get("priority")
        if isinstance(prio, bool) or not isinstance(prio, int) or not -100 <= prio <= 100:
            raise ApiError(400, "priority must be an integer between -100 and 100")
        cur = self.db.x("UPDATE jobs SET priority=? WHERE id=? AND status='queued'", (prio, int(jid)))
        if not cur.rowcount:
            raise ApiError(409, "only queued jobs can be reprioritised")
        self.db.audit(c.user["username"], "job_priority", f"{jid} priority={prio}")
        return {"id": int(jid), "priority": prio}

    def audit_list(self, c: "Request") -> dict[str, Any]:
        where, params = _search(c.query.get("q", ""), ("x.actor", "x.action", "x.detail"))
        return self._page("audit", where, params, c, "x.*", "x.id DESC")

    def needinfo_list(self, c: "Request") -> dict[str, Any]:
        pid = c.query.get("project_id", "")
        if pid and not pid.isdigit():
            raise ApiError(400, "project_id must be a number")
        return needinfo.build(self.db, int(pid) if pid else None, c.query.get("who", "").strip(), c.query.get("stage", ""), visible=self._visible(c))

    def needinfo_remind(self, c: "Request") -> dict[str, Any]:
        """Queue and approve a reminder now for the selected open requests; publishing still goes through the worker (and dry run)."""
        items = c.json().get("items")
        if not isinstance(items, list) or not items or not all(isinstance(i, dict) and isinstance(i.get("project_id"), int) and isinstance(i.get("ref"), str) for i in items):
            raise ApiError(400, "items must be a non-empty list of {project_id, ref}")
        if not self.worker:
            raise ApiError(409, "background worker is not running")
        queued = skipped = 0
        for i in items[:200]:
            project = self.db.get_project(i["project_id"])
            oid = self.worker.remind_now(project, i["ref"], c.user["username"]) if project else None
            if oid is None:
                skipped += 1
                continue
            self._decide(c, oid, "approve")
            queued += 1
        return {"queued": queued, "skipped": skipped}

    def needinfo_close(self, c: "Request") -> dict[str, Any]:
        """Queue and approve a close proposal (resolution INCOMPLETE) now for the selected open requests."""
        items = c.json().get("items")
        if not isinstance(items, list) or not items or not all(isinstance(i, dict) and isinstance(i.get("project_id"), int) and isinstance(i.get("ref"), str) for i in items):
            raise ApiError(400, "items must be a non-empty list of {project_id, ref}")
        if not self.worker:
            raise ApiError(409, "background worker is not running")
        queued = skipped = 0
        for i in items[:200]:
            project = self.db.get_project(i["project_id"])
            oid = self.worker.close_now(project, i["ref"], c.user["username"]) if project else None
            if oid is None:
                skipped += 1
                continue
            self._decide(c, oid, "approve")
            queued += 1
        return {"queued": queued, "skipped": skipped}

    def needinfo_note(self, c: "Request") -> dict[str, Any]:
        """Write `note` to the audit log, once per selected open request."""
        b = c.json()
        items, note = b.get("items"), str(b.get("note", "")).strip()
        if not isinstance(items, list) or not items or not all(isinstance(i, dict) and isinstance(i.get("project_id"), int) and isinstance(i.get("ref"), str) for i in items):
            raise ApiError(400, "items must be a non-empty list of {project_id, ref}")
        if not note or len(note) > 1000:
            raise ApiError(400, "note must be 1 to 1000 characters")
        done = skipped = 0
        for i in items[:200]:
            project = self.db.get_project(i["project_id"])
            if project and needinfo.open_requests(self.db, project, i["ref"]):
                self.db.audit(c.user["username"], "needinfo_note", f"{project['slug']} #{i['ref']}: {note}")
                done += 1
            else:
                skipped += 1
        return {"noted": done, "skipped": skipped}

    def _needinfo_notes(self, c: "Request", limit: int) -> list[dict[str, Any]]:
        """Audit notes of the requests in `?items=<project_id>:<ref>,…` (at most 200), newest first."""
        refs = []
        for part in c.query.get("items", "").split(",")[:200]:
            pid, _, ref = part.partition(":")
            project = self.db.get_project(int(pid)) if pid.isdigit() and ref else None
            if not project:
                raise ApiError(400, "items must be a comma-separated list of <project_id>:<ref>")
            refs.append((project, ref))
        out: list[dict[str, Any]] = []
        for project, ref in refs:
            prefix = f"{project['slug']} #{ref}: "
            for a in self.db.q("SELECT at, actor, detail FROM audit WHERE action='needinfo_note' AND substr(detail, 1, ?)=? ORDER BY id DESC LIMIT ?", (len(prefix), prefix, limit)):
                out.append({"project_id": project["id"], "project": project["name"] or project["slug"], "ref": ref, "at": a["at"], "actor": a["actor"], "note": a["detail"][len(prefix):]})
        out.sort(key=lambda n: n["at"], reverse=True)
        return out

    def needinfo_notes(self, c: "Request") -> dict[str, Any]:
        out = self._needinfo_notes(c, 500)
        return {"items": out[:500], "total": len(out)}

    def needinfo_notes_export(self, c: "Request") -> Text:
        out = self._needinfo_notes(c, self.EXPORT_MAX)
        self.db.audit(c.user["username"], "needinfo_notes_export", f"{len(out)} rows")
        cols = ["project", "ref", "at", "actor", "note"]
        return _csv_text(cols, [[n[k] for k in cols] for n in out], "needinfo-notes.csv")

    def needinfo_notes_delete(self, c: "Request") -> dict[str, Any]:
        """Delete the audit notes of the selected requests; one `needinfo_notes_deleted` entry per request keeps who removed which text."""
        items = c.json().get("items")
        if not isinstance(items, list) or not items or not all(isinstance(i, dict) and isinstance(i.get("project_id"), int) and isinstance(i.get("ref"), str) for i in items):
            raise ApiError(400, "items must be a non-empty list of {project_id, ref}")
        deleted = 0
        for i in items[:200]:
            project = self.db.get_project(i["project_id"])
            if not project:
                continue
            prefix = f"{project['slug']} #{i['ref']}: "
            with self.db._lock:  # read and delete the same rows
                rows = self.db.q("SELECT id, detail FROM audit WHERE action='needinfo_note' AND substr(detail, 1, ?)=?", (len(prefix), prefix))
                for r in rows:
                    self.db.x("DELETE FROM audit WHERE id=?", (r["id"],))
            if rows:
                self.db.audit(c.user["username"], "needinfo_notes_deleted",
                              f"{prefix}{len(rows)} note(s) removed: " + " | ".join(r["detail"][len(prefix):] for r in rows)[:900])
                deleted += len(rows)
        return {"deleted": deleted}

    def needinfo_snooze(self, c: "Request") -> dict[str, Any]:
        """Hold back the scheduled reminder and close of the selected open requests for `days` days (0 lifts the snooze)."""
        b = c.json()
        items, days = b.get("items"), b.get("days")
        if not isinstance(items, list) or not items or not all(isinstance(i, dict) and isinstance(i.get("project_id"), int) and isinstance(i.get("ref"), str) for i in items):
            raise ApiError(400, "items must be a non-empty list of {project_id, ref}")
        if not isinstance(days, int) or isinstance(days, bool) or not 0 <= days <= 365:
            raise ApiError(400, "days must be a whole number from 0 to 365")
        if not self.worker:
            raise ApiError(409, "background worker is not running")
        done = skipped = 0
        for i in items[:200]:
            project = self.db.get_project(i["project_id"])
            ok = bool(project) and self.worker.snooze(project, i["ref"], days, c.user["username"])
            done += ok
            skipped += not ok
        return {"updated": done, "skipped": skipped}

    def needinfo_message(self, c: "Request") -> dict[str, Any]:
        """Set the reminder text of the selected open requests (empty `message` goes back to the project's)."""
        b = c.json()
        items, message = b.get("items"), b.get("message", "")
        if not isinstance(items, list) or not items or not all(isinstance(i, dict) and isinstance(i.get("project_id"), int) and isinstance(i.get("ref"), str) for i in items):
            raise ApiError(400, "items must be a non-empty list of {project_id, ref}")
        if not isinstance(message, str) or len(message) > 4000:
            raise ApiError(400, "message must be text of at most 4000 characters ({days} stands for the days waited)")
        if not self.worker:
            raise ApiError(409, "background worker is not running")
        done = skipped = 0
        for i in items[:200]:
            project = self.db.get_project(i["project_id"])
            ok = bool(project) and self.worker.set_remind_message(project, i["ref"], message.strip(), c.user["username"])
            done += ok
            skipped += not ok
        return {"updated": done, "skipped": skipped}

    def needinfo_reassign(self, c: "Request") -> dict[str, Any]:
        """Hand the needinfo flag of the selected open requests to another person (a Bugzilla login) on the tracker."""
        b = c.json()
        items, who = b.get("items"), str(b.get("who", "")).strip()
        if not isinstance(items, list) or not items or not all(isinstance(i, dict) and isinstance(i.get("project_id"), int) and isinstance(i.get("ref"), str) for i in items):
            raise ApiError(400, "items must be a non-empty list of {project_id, ref}")
        if not who or len(who) > 254 or any(ch.isspace() for ch in who):
            raise ApiError(400, "who must be the login of the new requestee (no spaces)")
        if not self.worker:
            raise ApiError(409, "background worker is not running")
        moved = skipped = 0
        errors: list[str] = []
        for i in items[:200]:
            project = self.db.get_project(i["project_id"])
            try:
                ok = bool(project) and self.worker.reassign_now(project, i["ref"], who, c.user["username"])
            except Exception as exc:  # the tracker refused (unknown login, no permission): report it, keep going
                errors.append(f"#{i['ref']}: {type(exc).__name__}: {exc}")
                continue
            moved += ok
            skipped += not ok
        return {"reassigned": moved, "skipped": skipped, "errors": errors[:10]}

    def needinfo_drop(self, c: "Request") -> dict[str, Any]:
        """Drop the pending reminders and close proposals of the selected requests (the request goes back to waiting)."""
        items = c.json().get("items")
        if not isinstance(items, list) or not items or not all(isinstance(i, dict) and isinstance(i.get("project_id"), int) and isinstance(i.get("ref"), str) for i in items):
            raise ApiError(400, "items must be a non-empty list of {project_id, ref}")
        dropped = skipped = 0
        for i in items[:200]:
            rows = self.db.q("SELECT id FROM outbox WHERE project_id=? AND kind='issue_triage' AND target_ref=? AND status='pending' "
                             "AND verdict IN ('needinfo_reminder','needinfo_close')", (i["project_id"], i["ref"]))
            for r in rows:
                try:
                    self.db.decide_outbox(r["id"], "dropped", c.user["username"])
                except (LookupError, ValueError):
                    continue  # decided meanwhile
                self.db.audit(c.user["username"], "outbox_drop", str(r["id"]))
                dropped += 1
            skipped += not rows
        return {"dropped": dropped, "skipped": skipped}

    def needinfo_export(self, c: "Request") -> Text:
        """The (filtered) open needinfo requests as CSV; reporter addresses are personal data, so admins only."""
        pid = c.query.get("project_id", "")
        if pid and not pid.isdigit():
            raise ApiError(400, "project_id must be a number")
        d = needinfo.build(self.db, int(pid) if pid else None, c.query.get("who", "").strip(), c.query.get("stage", ""), self.EXPORT_MAX)
        self.db.audit(c.user["username"], "needinfo_export", f"{len(d['items'])} rows")
        cols = ["project", "ref", "title", "url", "who", "requested_at", "days", "stage"]
        return _csv_text(cols, [[i[k] for k in cols] for i in d["items"]], "needinfo.csv")

    def event_feed(self, c: "Request") -> dict[str, Any]:
        """Cursor feed of the audit log for other systems: oldest first, resume with `next` as `after`."""
        try:
            after, limit = int(c.query.get("after", 0)), min(int(c.query.get("limit", 100)), 1000)
        except ValueError:
            raise ApiError(400, "after and limit must be numbers") from None
        where, params = ["x.id > ?"], [after]
        if c.query.get("action"):
            where.append("x.action = ?")
            params.append(c.query["action"])
        rows = self.db.q(f"SELECT x.id, x.at, x.actor, x.action, x.detail FROM audit x WHERE {' AND '.join(where)} ORDER BY x.id LIMIT ?",
                         [*params, max(limit, 1)])
        return {"items": rows, "next": rows[-1]["id"] if rows else after}

    EXPORT_MAX = 100_000

    def audit_export(self, c: "Request") -> Text:
        fmt = c.query.get("format", "csv")
        if fmt not in ("csv", "json"):
            raise ApiError(400, "format must be csv or json")
        where, params = _search(c.query.get("q", ""), ("x.actor", "x.action", "x.detail"))
        for key, op in (("since", ">="), ("until", "<")):  # ISO timestamps compare as text
            if c.query.get(key):
                where.append(f"x.at {op} ?")
                params.append(c.query[key])
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        rows = self.db.q(f"SELECT x.id, x.at, x.actor, x.action, x.detail FROM audit x{clause} ORDER BY x.id LIMIT ?",
                         [*params, self.EXPORT_MAX])
        self.db.audit(c.user["username"], "audit_export", f"{len(rows)} rows as {fmt}")
        if fmt == "json":
            return Text(json.dumps(rows, indent=1), "application/json", "audit.json")
        return _csv_text(["id", "at", "actor", "action", "detail"], [list(r.values()) for r in rows], "audit.csv")

    def cleanup_now(self, c: "Request") -> dict[str, Any]:
        if not self.worker:
            raise ApiError(409, "background worker is not running")
        counts = self.worker.cleanup()
        self.db.audit(c.user["username"], "cleanup_now", ", ".join(f"{k}={v}" for k, v in sorted(counts.items()) if v))
        return {"removed": counts}

    # ---- projects ---------------------------------------------------------------------
    def project_get(self, c: "Request", pid: str) -> dict[str, Any]:
        out = self.project_public(self._project(pid), reveal=self._can(c, int(pid), "admin"))
        out["worker_running"] = self.worker is not None and any(t.is_alive() for t in self.worker._threads)
        return out

    def _write_project(self, c: "Request", pid: int | None) -> dict[str, Any]:
        data = c.json()
        if not _is_admin(c):
            old = self._project(str(pid))
            for slot, key in ((data, "token"), (data.get("tracker") or {}, "token"), (data.get("llm") or {}, "api_key"), (data, "webhook_secret")):
                v = str(slot.get(key, ""))
                # the settings form sends a stored webhook secret reference back unchanged
                if v.startswith(("env:", "file:")) and not (key == "webhook_secret" and v == old["refs"][key]):
                    raise ApiError(403, "only a global admin can set a server-side secret reference")
            self._check_new_address(data, old)
            if c.user["role"] == "member":
                self._check_member_reach(c, data, old)
        try:
            new_id = self.db.save_project(data, pid, restricted=not _is_admin(c))
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        p = self.db.get_project(new_id)
        self.db.audit(c.user["username"], "project_update" if pid else "project_create", p["slug"])
        return self.project_public(p)

    def project_create(self, c: "Request") -> dict[str, Any]:
        return self._write_project(c, None)

    def project_register_webhook(self, c: "Request", pid: str) -> dict[str, Any]:
        """Create or update the forge-side webhook that points at this server (needs --public-url and a token)."""
        p = self._project(pid)
        if not self.public_url:
            raise ApiError(400, "start the server with --public-url so the forge knows where to deliver")
        tracker = bool(c.query.get("tracker")) and bool(p["tracker"])  # ?tracker=1: the issue forge's hook of a split project
        v = issue_view(p) if tracker else p
        if not (v["token"] or v["llm"].get("github_app")):
            raise ApiError(400, "the project has no forge token or GitHub App")
        try:
            res = project_adapter(v).register_webhook(f"{self.public_url}/hooks/{p['slug']}{'/issues' if tracker else ''}", p["webhook_secret"])
        except Exception as exc:  # report forge/permission problems to the admin verbatim
            raise ApiError(502, f"{type(exc).__name__}: {exc}") from None
        self.db.audit(c.user["username"], "webhook_register", f"{p['slug']} {'created' if res['created'] else 'updated'}")
        return res

    def project_erase(self, c: "Request", pid: str) -> dict[str, Any]:
        """{"identifier": login|name|email, "delete_content"?: bool}. Audited by hash, never by the identifier."""
        p, b = self._project(pid), c.json()
        ident = str(b.get("identifier", "")).strip()
        if len(ident) < 3:
            raise ApiError(400, "identifier must be at least 3 characters")
        with StoreBundle(project_config(self.root, p)) as bundle:
            memory = erase_in_memory(bundle, ident, bool(b.get("delete_content")))
        web = erase_in_web(self.db, p["id"], ident)
        self.db.audit(c.user["username"], "contributor_erase",
                      f"{p['slug']} sha256:{hashlib.sha256(ident.lower().encode()).hexdigest()[:12]}")
        return {"memory": memory, "web": web}

    EXPORT_FORMAT = "rrm-project/1"

    def project_export(self, c: "Request", pid: str) -> Text:
        """Settings without credentials: no forge token, LLM key or webhook secret."""
        p = self._project(pid)
        doc = {"format": self.EXPORT_FORMAT, **{k: p[k] for k in ("slug", "name", "forge", "repo", "host", "bot_login", "enabled")},
               "llm": {k: p["llm"][k] for k in ("provider", "model", "base_url")}, "policy": p["policy"]}
        self.db.audit(c.user["username"], "project_export", p["slug"])
        return Text(json.dumps(doc, indent=2) + "\n", "application/json", f"{p['slug']}.rrm.json")

    def project_import(self, c: "Request") -> dict[str, Any]:
        """{"settings": <exported document>, "project_id"?, "slug"?}: create a project from it, or with project_id
        replace that project's name, LLM choice, bot login and policy (its repo, forge and credentials stay)."""
        b = c.json()
        doc = b.get("settings")
        if not isinstance(doc, dict) or doc.get("format") != self.EXPORT_FORMAT:
            raise ApiError(400, f"settings must be an exported document with format {self.EXPORT_FORMAT!r}")
        if b.get("project_id") is not None:
            p = self._project(str(b["project_id"]))
            data = {k: doc[k] for k in ("name", "bot_login", "enabled", "llm", "policy") if k in doc}
            data["policy"] = {**DEFAULT_POLICY, **(data.get("policy") or {})}  # a document replaces, it does not merge
        else:
            data = {k: v for k, v in doc.items() if k != "format"}
            data["slug"] = b.get("slug") or doc.get("slug")
            p = None
        try:
            new_id = self.db.save_project(data, p["id"] if p else None)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        out = self.db.get_project(new_id)
        self.db.audit(c.user["username"], "project_import", f"{out['slug']} ({'updated' if p else 'created'})")
        return self.project_public(out)

    def _check_new_address(self, data: dict[str, Any], old: dict[str, Any]) -> None:
        """A project admin who points the project at another server must bring the credentials for it: the stored ones,
        and those in this server's environment that an empty token falls back to, would be sent there."""
        def known(forge: Any, host: Any) -> bool:
            name = str(forge).lower()
            return any(same_forge(s, "forgejo" if name == "gitea" else name, str(host).strip()) for s in (old, old["tracker"]) if s)

        def given(slot: dict[str, Any], key: str) -> bool:
            return bool(str(slot.get(key) or "").strip())

        tracker, llm, app = data.get("tracker") or {}, data.get("llm") or {}, data.get("github_app")
        forge, host = data.get("forge", old["forge"]), data.get("host", old["host"])
        for h in (host, tracker.get("host")):
            self._check_public(h, old)
        if not known(forge, host) and not given(data, "token") or tracker.get("forge") and not known(tracker["forge"], tracker.get("host", "")) and not given(tracker, "token"):
            raise ApiError(403, "enter a token for the new server; only a global admin can change the server without one")
        # the app belongs to the project's own forge: an address the tracker already uses is new to it
        if old["llm"].get("github_app") and not same_forge(old, str(forge).lower(), str(host).strip()) and not (app == {} or app and given(app, "private_key")):
            raise ApiError(403, "enter the GitHub App private key again, or remove the app, to change the server")
        provider, url = (str(llm.get(k, old["llm"][k])).strip() for k in ("provider", "base_url"))
        preset = any((provider, url.rstrip("/")) == (p["llm"]["provider"], p["llm"]["base_url"].rstrip("/")) for p in self.db.list_presets())
        if url and not preset and (provider, url) != (old["llm"]["provider"], old["llm"]["base_url"]) and provider in ("openai", "anthropic") and not given(llm, "api_key"):
            raise ApiError(403, "enter an API key for the new model address; only a global admin can change it without one")

    def _check_public(self, host: Any, p: dict[str, Any]) -> None:
        """A project admin may not add a server on a private network; those the project already uses stay usable."""
        host = str(host or "").strip()
        if not host or host.rstrip("/") in [s["host"].rstrip("/") for s in (p, p["tracker"]) if s]:
            return
        try:
            urlguard.check(host if host.startswith(("http://", "https://")) else f"https://{host}", private=False)
        except ValueError as exc:
            raise ApiError(403, f"{exc}. Only a global admin can use this server address") from None

    def _check_member_reach(self, c: "Request", data: dict[str, Any], old: dict[str, Any]) -> None:
        """Settings that name another project or a team must not lead a member out of the projects it sees."""
        try:
            slugs = set(normalize_policy(data.get("policy"))["cross_project_duplicates"])
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        slugs -= set(old["policy"]["cross_project_duplicates"])
        slugs -= {p["slug"] for p in self.db.q(f"SELECT slug FROM projects WHERE {self._scope(c, 'id')}")}
        if slugs:
            raise ApiError(403, f"you have no access to the project(s) {', '.join(sorted(slugs))}")
        team = data.get("team_id")
        if team and team != old["team_id"] and team not in [t["id"] for t in self._teams(c)]:
            raise ApiError(403, "you have no access to this team")

    def project_update(self, c: "Request", pid: str) -> dict[str, Any]:
        self._project(pid)
        return self._write_project(c, int(pid))

    def project_delete(self, c: "Request", pid: str) -> dict[str, Any]:
        p = self._project(pid)
        self.db.delete_project(p["id"])
        shutil.rmtree(self.root / "projects" / p["slug"], ignore_errors=True)
        self.db.audit(c.user["username"], "project_delete", p["slug"])
        return {"ok": True}

    def bugzilla_products(self, c: "Request") -> dict[str, Any]:
        b = c.json()
        host, token = b.get("host", ""), b.get("token", "")
        pid, tracker = b.get("project_id"), b.get("tracker", False)
        if not isinstance(host, str) or not isinstance(token, str) or not isinstance(tracker, bool):
            raise ApiError(400, "expected a Bugzilla URL, an optional API key and a boolean tracker flag")
        host, token = host.strip(), token.strip()
        if token.startswith(("env:", "file:")):
            raise ApiError(400, "save the token reference before loading products")
        if pid is not None:
            if not isinstance(pid, int) or isinstance(pid, bool) or not 0 < pid < 2**63:
                raise ApiError(400, "project_id must be a positive integer")
            p = self._project(str(pid))
            if not _is_admin(c):
                self._check_public(host, p)
            slot = p["tracker"] if tracker else p
            if not token and slot and same_forge(slot, "bugzilla", host):
                token = slot["token"]
        adapter = BugzillaForgeAdapter(host=host, token=token, use_cli=False)
        adapter.private = False if pid is not None and host_guarded(p, host, not _is_admin(c)) else None
        return {"products": _bugzilla_products(adapter)}

    def project_test(self, c: "Request", pid: str) -> dict[str, Any]:
        p = self._project(pid)
        tv = issue_view(p)
        try:
            if p["forge"] in ("gerrit", "azure") and not p["tracker"]:  # review-only forges: check the change/PR listing instead
                n = len(project_adapter(p).list_open_prs(1))
                return {"ok": True, "message": f"Connected to {p['forge']}:{p['repo']} ({n} sample open review fetched)"}
            if tv["forge"] == "bugzilla":
                bz = BugzillaForgeAdapter(host=tv["host"], repo=tv["repo"], token=tv["token"], use_cli=False)
                bz.private = False if tv["host_guarded"] else None
                if tv["repo"] not in _bugzilla_products(bz):
                    return {"ok": False, "message": f"Bugzilla product '{tv['repo']}' is not available. Choose a product from the server."}
                items = bz.fetch_issues(TopicClassifier(), state="open", limit=1)
            else:
                items = issue_adapter(p).fetch_issues(TopicClassifier(), state="open", limit=1)
        except ApiError as exc:
            return {"ok": False, "message": exc.message}
        except ForgeUnsupported as exc:  # reachable and authenticated; only the issue API is gone
            return {"ok": True, "message": f"Connected to {tv['forge']}:{tv['repo']}, but {exc}"}
        except Exception as exc:
            if tv["forge"] == "bugzilla":
                return {"ok": False, "message": "Could not read bugs from Bugzilla. Check the server URL and API key."}
            return {"ok": False, "message": f"{type(exc).__name__}: {exc}"}
        return {"ok": True, "message": f"Connected to {tv['forge']}:{tv['repo']} ({len(items)} sample issue fetched)"}

    def project_sync(self, c: "Request", pid: str) -> dict[str, Any]:
        p = self._project(pid)
        self.db.audit(c.user["username"], "project_sync", p["slug"])
        return {"job_id": self.db.enqueue_job(p["id"], "sync_issues")}

    def project_poll(self, c: "Request", pid: str) -> dict[str, Any]:
        p = self._project(pid)
        self.db.audit(c.user["username"], "project_poll", p["slug"])
        return {"job_id": self.db.enqueue_job(p["id"], "poll_project")}

    def project_enqueue(self, c: "Request", pid: str) -> dict[str, Any]:
        p, b = self._project(pid), c.json()
        kind, ref = str(b.get("kind", "")), str(b.get("ref", "")).strip().lstrip("#")
        if kind not in ("review_pr", "triage_issue") or not ref.isdigit():
            raise ApiError(400, "kind must be review_pr|triage_issue and ref a number")
        self.db.audit(c.user["username"], "enqueue", f"{p['slug']} {kind} #{ref}")
        return {"job_id": self.db.enqueue_job(p["id"], kind, ref)}

    def _can(self, c: "Request", project_id: int, role: str) -> bool:
        """The user's global role or their role on this project, whichever is higher, reaches `role`."""
        have = max(ACCOUNT_ROLES.index(c.user["role"]), ACCOUNT_ROLES.index(self.db.member_roles(c.user["id"]).get(project_id, "member")))
        return have >= ACCOUNT_ROLES.index(role)

    # Lists that span projects and filter by _visible(), _scope() or _can(). A member gets 403 from every other endpoint
    # outside its own projects, so a new list is closed to members until it filters and is added here.
    MEMBER_LISTS = frozenset(("/api/dashboard", "/api/workflow", "/api/needinfo", "/api/projects", "/api/outbox", "/api/jobs", "/api/events",
                              "/api/deliveries", "/api/stats/feedback", "/api/stats/trends", "/api/stats/process", "/api/stream",
                              "/api/users", "/api/teams", "/api/presets"))

    def _visible(self, c: "Request") -> list[int] | None:
        """Ids of the projects a member may see; None: no restriction."""
        return list(self.db.member_roles(c.user["id"])) if c.user["role"] == "member" else None

    def _scope(self, c: "Request", col: str = "project_id") -> str:
        """SQL condition keeping the rows of projects the user may see."""
        ids = self._visible(c)
        return "1" if ids is None else f"{col} IN ({','.join(map(str, ids))})"

    def _teams(self, c: "Request") -> list[dict[str, Any]]:
        """All teams; for a member only those owning a project it sees, without the names of their other projects."""
        teams, ids = self.db.list_teams(), self._visible(c)
        if ids is None:
            return teams
        slugs = {p["slug"] for p in self.db.q(f"SELECT slug FROM projects WHERE {self._scope(c, 'id')}")}
        return [{**t, "projects": seen} for t in teams if (seen := [s for s in t["projects"] if s in slugs])]

    def path_project(self, path: str) -> int | None:
        """Project a request path belongs to, for scoped roles."""
        m = re.match(r"/api/projects/(\d+)(?:/|$)", path)
        if m:
            return int(m.group(1))
        m = re.match(r"/api/(outbox|jobs)/(\d+)(?:/|$)", path)
        row = self.db.one(f"SELECT project_id FROM {m.group(1)} WHERE id = ?", (int(m.group(2)),)) if m else None
        return row["project_id"] if row else None

    PRESETS_FORMAT = "rrm-presets/1"
    PRESETS_IMPORT_MAX = 100

    def preset_export(self, c: "Request") -> Text:
        presets = [{k: p[k] for k in ("name", "description", "llm", "policy")} for p in self.db.list_presets()]
        self.db.audit(c.user["username"], "preset_export", f"{len(presets)} presets")
        return Text(json.dumps({"format": self.PRESETS_FORMAT, "presets": presets}, indent=1), "application/json", "rrm-presets.json")

    def preset_import(self, c: "Request") -> dict[str, Any]:
        """{"presets": <exported document>, "overwrite"?: bool}: all-or-nothing validation; a preset whose name exists is skipped
        unless overwrite is true."""
        b = c.json()
        doc = b.get("presets")
        if not isinstance(doc, dict) or doc.get("format") != self.PRESETS_FORMAT or not isinstance(doc.get("presets"), list):
            raise ApiError(400, f"presets must be an exported document with format {self.PRESETS_FORMAT!r}")
        if len(doc["presets"]) > self.PRESETS_IMPORT_MAX:
            raise ApiError(400, f"at most {self.PRESETS_IMPORT_MAX} presets per import")
        try:
            clean = [normalize_preset(p) for p in doc["presets"]]
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        have = {p["name"] for p in self.db.list_presets()}
        created = updated = skipped = 0
        for p in clean:
            if p["name"] in have and not b.get("overwrite"):
                skipped += 1
                continue
            self.db.save_preset(p)
            updated, created = (updated + 1, created) if p["name"] in have else (updated, created + 1)
            have.add(p["name"])
        self.db.audit(c.user["username"], "preset_import", f"{created} created, {updated} replaced, {skipped} skipped")
        return {"created": created, "updated": updated, "skipped": skipped}

    def preset_save(self, c: "Request", pid: int | None) -> dict[str, Any]:
        old = next((p["name"] for p in self.db.list_presets() if p["id"] == pid), None)
        try:
            saved = self.db.save_preset(c.json(), pid)
        except LookupError:
            raise ApiError(404, "no such preset") from None
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "preset_save", saved["name"] if old in (None, saved["name"]) else f"{old} -> {saved['name']}")
        return saved

    def preset_delete(self, c: "Request", pid: str) -> dict[str, Any]:
        name = next((p["name"] for p in self.db.list_presets() if p["id"] == int(pid)), None)
        if name is None or not self.db.delete_preset(int(pid)):
            raise ApiError(404, "no such preset")
        self.db.audit(c.user["username"], "preset_delete", name)
        return {"ok": True}

    def _team_write(self, c: "Request", tid: int | None) -> dict[str, Any]:
        try:
            new_id = self.db.save_team(c.json(), tid)
        except LookupError:
            raise ApiError(404, "no such team") from None
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "team_update" if tid else "team_create", str(new_id))
        return next(t for t in self.db.list_teams() if t["id"] == new_id)

    def team_delete(self, c: "Request", tid: str) -> dict[str, Any]:
        if not self.db.delete_team(int(tid)):
            raise ApiError(404, "no such team")
        self.db.audit(c.user["username"], "team_delete", tid)
        return {"ok": True}

    def team_member_set(self, c: "Request", tid: str) -> dict[str, Any]:
        b = c.json()
        if not any(t["id"] == int(tid) for t in self.db.list_teams()):
            raise ApiError(404, "no such team")
        try:
            self.db.set_team_member(int(tid), str(b.get("username", "")), str(b.get("role", "")))
        except LookupError:
            raise ApiError(404, "no such user") from None
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "team_member_set", f"{tid} {b['username']} {b['role']}")
        return next(t for t in self.db.list_teams() if t["id"] == int(tid))

    def team_member_remove(self, c: "Request", tid: str, username: str) -> dict[str, Any]:
        if not self.db.remove_team_member(int(tid), unquote(username)):
            raise ApiError(404, "not a member")
        self.db.audit(c.user["username"], "team_member_remove", f"{tid} {username}")
        return next(t for t in self.db.list_teams() if t["id"] == int(tid))

    def member_set(self, c: "Request", pid: str) -> dict[str, Any]:
        p, b = self._project(pid), c.json()
        try:
            self.db.set_member(p["id"], str(b.get("username", "")), str(b.get("role", "")))
        except LookupError:
            raise ApiError(404, "no such user") from None
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "member_set", f"{p['slug']} {b['username']} {b['role']}")
        return {"items": self.db.members(p["id"])}

    def member_remove(self, c: "Request", pid: str, username: str) -> dict[str, Any]:
        p = self._project(pid)
        if not self.db.remove_member(p["id"], unquote(username)):
            raise ApiError(404, "not a member")
        self.db.audit(c.user["username"], "member_remove", f"{p['slug']} {username}")
        return {"items": self.db.members(p["id"])}

    def invite_list(self, c: "Request", pid: str) -> dict[str, Any]:
        return {"items": self.db.invites(self._project(pid)["id"]), "roles": list(ROLES)}

    def invite_create(self, c: "Request", pid: str) -> dict[str, Any]:
        """{"role", "max_uses"?: 1, "days"?: 7}: a sign-up invitation for this project. The token is shown once."""
        p, b = self._project(pid), c.json()
        role, uses, days = b.get("role"), b.get("max_uses", 1), b.get("days", 7)
        try:
            token = self.db.create_invite(p["id"], c.user["id"], role, uses, days)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "invite_create", f"{p['slug']} {role} uses={uses} days={days}")
        return {"token": token, **self.invite_list(c, pid)}

    def invite_revoke(self, c: "Request", pid: str, iid: str) -> dict[str, Any]:
        p = self._project(pid)
        if not self.db.revoke_invite(p["id"], int(iid)):
            raise ApiError(404, "no such invitation")
        self.db.audit(c.user["username"], "invite_revoke", f"{p['slug']} #{iid}")
        return self.invite_list(c, pid)

    def _invite(self, c: "Request") -> dict[str, Any]:
        invite = self.db.invite(str(c.json().get("token", "")))
        if not invite:
            raise ApiError(404, "this invitation is invalid, expired or already used")
        return invite

    def invite_info(self, c: "Request") -> dict[str, Any]:
        """{"token"}: the project and role an invitation gives. The token travels in the body, so it stays out of access logs."""
        invite = self._invite(c)
        return {"project": invite["project"], "role": invite["role"]}

    def invite_accept(self, c: "Request") -> dict[str, Any]:
        """{"token", "username", "password"}: create the account, give it the project role and sign it in."""
        invite, b = self._invite(c), c.json()
        name = str(b.get("username", "")).strip()
        try:
            uid = self.db.accept_invite(invite, name, str(b.get("password", "")))
        except LookupError:
            raise ApiError(404, "this invitation is invalid, expired or already used") from None
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(name, "invite_accept", f"{self._project(str(invite['project_id']))['slug']} {invite['role']} #{invite['id']} from {invite['creator']} ({c.ip})")
        return self._login_response(c, {"id": uid, "username": name})

    def invite_join(self, c: "Request") -> dict[str, Any]:
        """{"token"}: give the signed-in account the invitation's project role."""
        self._session_only(c)
        invite = self._invite(c)
        try:
            self.db.join_invite(invite, c.user)
        except LookupError:
            raise ApiError(404, "this invitation is invalid, expired or already used") from None
        except ValueError as exc:
            raise ApiError(409, str(exc)) from None
        self.db.audit(c.user["username"], "invite_join", f"{self._project(str(invite['project_id']))['slug']} {invite['role']} #{invite['id']} from {invite['creator']} ({c.ip})")
        return {"ok": True}

    def scoped_ok(self, c: "Request", need: str) -> bool:
        """A project role can lift the global one, except for deleting a project and creating one."""
        if c.method == "DELETE" and re.fullmatch(r"/api/projects/\d+", c.path):
            return False
        if need == "viewer" and c.path in self.MEMBER_LISTS:
            return True
        if c.path == "/api/bugzilla/products":
            pid = c.json().get("project_id")
            return isinstance(pid, int) and not isinstance(pid, bool) and self._can(c, pid, need)
        if c.path == "/api/outbox/bulk":  # each item is checked in the handler
            return any(ROLES.index(r) >= ROLES.index(need) for r in self.db.member_roles(c.user["id"]).values())
        pid = self.path_project(c.path)
        return pid is not None and self._can(c, pid, need)

    def project_usage(self, c: "Request", pid: str) -> dict[str, Any]:
        p = self._project(pid)
        pol = p["policy"]
        history = self.db.q("SELECT day, calls, tokens_in, tokens_out FROM llm_usage WHERE project_id=? ORDER BY day DESC LIMIT 30", (p["id"],))
        models = self.db.usage_by_day(p["id"], history[-1]["day"]) if history else {}
        for row in history:
            row["cost"] = round(budget_cost(pol, row["tokens_in"], row["tokens_out"], models.get(row["day"], ())), 4)
        today = self.db.usage_today(p["id"])
        by_model = self.db.usage_by_day(p["id"], time.strftime("%Y-%m-%d", time.gmtime())).get(time.strftime("%Y-%m-%d", time.gmtime()), ())
        return {"today": {**today, "cost": round(budget_cost(pol, today["tokens_in"], today["tokens_out"], by_model), 4)},
                "limits": {k: pol[k] for k in ("daily_llm_calls", "daily_llm_tokens", "daily_llm_cost")},
                "priced": budget_priced(pol), "history": history}

    def project_threshold(self, c: "Request", pid: str) -> dict[str, Any]:
        p = self._project(pid)
        rows = self.db.q("SELECT * FROM outbox WHERE project_id=? AND kind='issue_triage' AND status NOT IN ('pending') "
                         "ORDER BY id DESC LIMIT 2000", (p["id"],))
        return tune([self.db.outbox_row(r) for r in rows], p["policy"]["duplicate_threshold"])

    def project_release_notes(self, c: "Request", pid: str) -> dict[str, Any]:
        p = self._project(pid)
        days = _int(c.query.get("days"), 14, 1, 365)
        since = (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()
        rows = self.db.q("SELECT * FROM outbox WHERE project_id=? AND kind='pr_review' AND status='published' AND published_at >= ? ORDER BY id DESC",
                         (p["id"], since))
        return {"days": days, **releasenotes.draft([self.db.outbox_row(r) for r in rows], f"{p['name']}: last {days} days")}

    def project_backtest(self, c: "Request", pid: str) -> dict[str, Any]:
        """Body: {policy: {changed fields}, limit?}. Replays the project's latest results under the proposed policy."""
        p = self._project(pid)
        b = c.json()
        patch = b.get("policy")
        if not isinstance(patch, dict):
            raise ApiError(400, "policy must be an object with the fields to change")
        try:
            proposed = normalize_policy({**p["policy"], **patch})
        except ValueError as exc:
            raise ApiError(400, str(exc))
        rows = self.db.q("SELECT * FROM outbox WHERE project_id=? ORDER BY id DESC LIMIT ?", (p["id"], _int(b.get("limit"), 500, 1, 2000)))
        return backtest(proposed, [self.db.outbox_row(r) for r in rows])

    def project_memory(self, c: "Request", pid: str) -> dict[str, Any]:
        p = self._project(pid)
        with StoreBundle(project_config(self.root, p)) as bundle:
            issues = bundle.forums.search(c.query.get("q", ""), limit=_int(c.query.get("limit"), 50, 1, 200))
            return {"stats": bundle.summary_stats(),
                    "issues": [{"id": i.external_id, "title": i.title, "status": i.status, "author": i.author,
                                "updated_at": i.updated_at, "url": i.url, "labels": i.labels} for i in issues],
                    "contributors": [{"name": x.display_name, "email": x.primary_email,
                                      "total_submissions": x.total_submissions, "total_findings": x.total_findings,
                                      "expertise": x.expertise_topics} for x in bundle.contributors.list_contributors()]}

    # ---- outbox -----------------------------------------------------------------------
    def outbox_list(self, c: "Request") -> dict[str, Any]:
        search = ("x.target_title", "x.target_ref", "x.body", "x.verdict")
        where, params = self._filters(c, OUTBOX_STATUSES, search, {"in_flight": ("approved", "publishing")})
        recent = c.query.get("recent", "")
        if recent not in ("", "7d"):
            raise ApiError(400, "recent must be 7d")
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 7 * 86400)) if recent else ""
        if since:
            where.append("COALESCE(NULLIF(x.published_at,''), x.decided_at) >= ?")
            params.append(since)
        who = c.query.get("assignee", "")
        if who:  # "me", "none" (unassigned) or a user name
            where.append("x.assignee = ?")
            params.append("" if who == "none" else c.user["username"] if who == "me" else who)
        if c.query.get("item"):  # open the page containing a linked review, even in a long queue
            newer = " AND ".join([*where, "x.id > ?"])
            item_id = _int(c.query["item"], 0, 1, 2**63 - 1)
            n = self.db.q(f"SELECT COUNT(*) n FROM outbox x WHERE {newer}", [*params, item_id])[0]["n"]
            limit = _int(c.query.get("limit"), 25, 1, 200)
            c.query["offset"] = str(n // limit * limit)
        page = self._page("outbox", where, params, c, "x.*", "x.id DESC")
        if c.query.get("item"):
            page["offset"] = int(c.query["offset"])
        if c.query.get("counts") == "1":
            # Quick views share the project, text search and date filter, but replace status and assignee.
            scope, args = _search(c.query.get("q", ""), search)
            scope.append(self._scope(c))
            if c.query.get("project_id"):
                scope.append("x.project_id = ?")
                args.append(_int(c.query["project_id"], 0))
            if since:
                scope.append("COALESCE(NULLIF(x.published_at,''), x.decided_at) >= ?")
                args.append(since)
            clause = " WHERE " + " AND ".join(scope)
            page["counts"] = self.db.q(
                "SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE status='pending') AS pending, "
                "COUNT(*) FILTER (WHERE status='pending' AND assignee=?) AS mine, "
                "COUNT(*) FILTER (WHERE status='failed') AS failed FROM outbox x" + clause, [c.user["username"], *args])[0]
        rows = [self.db.outbox_row(r) for r in page["items"]]
        policies: dict[int, dict[str, Any]] = {}
        page["items"] = []
        for r in rows:
            out = self._outbox_public(r)
            if r["kind"] == "pr_review":
                out["findings"] = len(r["detail"].get("findings", [])) - len(r["detail"].get("dismissed", []))
            if r["status"] == "pending":  # quorum progress, so the list shows "1 of 2" without opening the item
                if r["project_id"] not in policies:
                    policies[r["project_id"]] = self.db.get_project(r["project_id"])["policy"]
                pol = policies[r["project_id"]]
                need = max(pol["approvals_required"], pol["close_approvals_required"] if r["close"] else 1)
                if need > 1:
                    out["approvals"] = [len(r["detail"].get("approvals", [])), need]
            page["items"].append(out)
        return page

    DIFF_MAX = 300_000  # characters sent to the browser

    def outbox_compare(self, c: "Request", oid: str) -> dict[str, Any]:
        """Findings of this review against the previous review of the same pull request."""
        item = self._outbox(oid)
        if item["kind"] != "pr_review":
            raise ApiError(409, "only pull request reviews can be compared")
        prev = self.db.one("SELECT id FROM outbox WHERE project_id=? AND kind='pr_review' AND target_ref=? AND id<? ORDER BY id DESC LIMIT 1",
                           (item["project_id"], item["target_ref"], item["id"]))
        if not prev:
            return {"previous": None}
        before = self._outbox(prev["id"])
        # a line number moves between revisions, so a finding is identified by its pattern and file
        key = lambda f: (f.get("pattern_key", ""), f.get("file_path", ""))  # noqa: E731
        old = {key(f): f for f in before["detail"].get("findings", [])}
        new = {key(f): f for f in item["detail"].get("findings", [])}
        return {"previous": {k: before[k] for k in ("id", "status", "verdict", "created_at")},
                "new": [f for k, f in new.items() if k not in old],
                "resolved": [f for k, f in old.items() if k not in new],
                "persisting": [f for k, f in new.items() if k in old]}

    def outbox_diff(self, c: "Request", oid: str) -> dict[str, Any]:
        """The PR diff a review was written against, from the project's review memory."""
        item = self._outbox(oid)
        review_id = (item.get("detail") or {}).get("review_id")
        if item["kind"] != "pr_review" or not review_id:
            raise ApiError(404, "this item has no stored diff")
        with StoreBundle(project_config(self.root, self.db.get_project(item["project_id"]))) as bundle:  # type: ignore[arg-type]
            row = bundle.reviews.conn.execute(
                "SELECT s.diff_text FROM reviews r JOIN submissions s ON s.submission_id = r.submission_id WHERE r.review_id = ?",
                (review_id,)).fetchone()
        if not row:
            raise ApiError(404, "the diff is no longer in the review memory")
        diff = row["diff_text"]
        return {"diff": diff[:self.DIFF_MAX], "truncated": len(diff) > self.DIFF_MAX}

    def outbox_finding(self, c: "Request", oid: str) -> dict[str, Any]:
        """Dismiss (or restore) one finding of a pending review: it leaves the line comments and, if the text was not edited, the body."""
        item, b = self._outbox(oid), c.json()
        detail = dict(item["detail"] or {})
        fid = str(b.get("finding_id", ""))
        message = str(b["message"]).strip() if "message" in b else None
        dismissed = bool(b["dismissed"]) if "dismissed" in b else message is None
        if item["kind"] != "pr_review" or item["status"] not in ("pending", "failed"):
            raise ApiError(409, "only pending or failed PR reviews have dismissible findings")
        if fid not in {f["finding_id"] for f in detail.get("findings", [])}:
            raise ApiError(404, "no such finding in this review")
        if message is not None:
            if not message or len(message) > 4000:
                raise ApiError(400, "message must be 1-4000 characters")
            old = next(f["message"] for f in detail["findings"] if f["finding_id"] == fid)
            detail["findings"] = [{**f, "message": message} if f["finding_id"] == fid else f for f in detail["findings"]]
            detail["inline"] = [{**i, "body": i["body"].replace(old, message, 1)} if i["finding_id"] == fid else i for i in detail.get("inline", [])]
        gone = [x for x in detail.get("dismissed", []) if x != fid] + ([fid] if dismissed else [])
        if "dismissed" not in b and message is not None:
            gone = list(detail.get("dismissed", []))  # an edit alone leaves the dismissal state as it was
        detail["dismissed"] = gone
        regenerated = not item["edited"]
        body = item["body"]
        if regenerated:
            kept = [ReviewFinding(**f) for f in detail["findings"] if f["finding_id"] not in gone]
            body = format_review_markdown(ReviewRecord(
                review_id=detail["review_id"], submission_id="", created_at="", model=detail.get("model", ""), mode=detail.get("mode", ""),
                summary=detail.get("summary", ""), verdict=item["verdict"], findings=kept)) + detail.get("notes", "")
        self.db.x("UPDATE outbox SET body = ?, detail_json = ? WHERE id = ?", (body, json.dumps(detail), item["id"]))
        project = self.db.get_project(item["project_id"])
        if project and ("dismissed" in b or message is None):  # the memory learns which findings maintainers rejected
            with StoreBundle(project_config(self.root, project)) as bundle:
                bundle.reviews.set_finding_status(fid, "dismissed" if dismissed else "open")
        self.db.audit(c.user["username"], "finding_edit" if "dismissed" not in b and message is not None else "finding_dismiss" if dismissed else "finding_restore", f"{oid} {fid}")
        out = self._outbox_public(self._outbox(oid), with_detail=True)
        out["body_regenerated"] = regenerated
        return out

    def outbox_assign(self, c: "Request", oid: str) -> dict[str, Any]:
        """Give a pending item to a user (or to nobody with an empty name)."""
        item, who = self._outbox(oid), str(c.json().get("assignee", "")).strip()
        if item["status"] not in ("pending", "failed"):
            raise ApiError(409, f"item is {item['status']} and can no longer be assigned")
        if who and not self.db.one("SELECT 1 FROM users WHERE username=? AND active=1", (who,)):
            raise ApiError(404, "no such active user")
        self.db.x("UPDATE outbox SET assignee=? WHERE id=?", (who, item["id"]))
        self.db.audit(c.user["username"], "outbox_assign", f"{oid} -> {who or 'nobody'}")
        return self._outbox_public(self._outbox(oid))

    def outbox_edit(self, c: "Request", oid: str) -> dict[str, Any]:
        item, b = self._outbox(oid), c.json()
        if item["status"] not in ("pending", "failed"):
            raise ApiError(409, f"item is {item['status']} and can no longer be edited")
        body = str(b["body"]) if "body" in b else item["body"]
        labels = b["labels"] if "labels" in b else item["labels"]
        if not isinstance(labels, list) or not all(isinstance(x, str) for x in labels):
            raise ApiError(400, "labels must be a list of strings")
        close = bool(b["close"]) if "close" in b else item["close"]
        if item["kind"] == "pr_review" and not body.strip():
            raise ApiError(400, "review body cannot be empty")
        labels = [x.strip() for x in labels if x.strip()]
        changed = (body, labels, bool(close)) != (item["body"], item["labels"], bool(item["close"]))
        if changed:  # approvals were given to the text as it was
            self.db.x("UPDATE outbox SET detail_json = json_remove(detail_json, '$.approvals') WHERE id=?", (item["id"],))
        self.db.x("UPDATE outbox SET body=?, labels_json=?, close=?, edited = edited OR ? WHERE id=?",
                  (body, json.dumps(labels), int(close), int(changed), item["id"]))
        self.db.audit(c.user["username"], "outbox_edit", oid)
        return self._outbox_public(self._outbox(oid))

    def outbox_duplicate(self, c: "Request", oid: str) -> dict[str, Any]:
        """Correct a triage result: `duplicate_of` = one of the shown candidates, or "" for "not a duplicate"."""
        item, b = self._outbox(oid), c.json()
        if item["kind"] != "issue_triage" or item["status"] not in ("pending", "failed"):
            raise ApiError(409, "only pending or failed issue triage items can be corrected")
        dup = str(b.get("duplicate_of", "")).strip().lstrip("#")
        detail, policy = dict(item["detail"] or {}), self._project(str(item["project_id"]))["policy"]
        cands = detail.get("candidates") or []
        if dup and dup not in {x["external_id"] for x in cands}:
            raise ApiError(400, "duplicate_of must be one of the candidates")
        res = TriageResult(duplicate_of=dup, confidence=1.0, is_duplicate=bool(dup), candidates=cands,
                           summary=detail.get("summary", ""), technical_review=detail.get("technical_review", ""),
                           missing_info=detail.get("missing_info", []),
                           reasoning="Confirmed by a maintainer." if dup else "")
        labels = [x for x in item["labels"] if x != policy["duplicate_label"]]
        close = False
        if dup:
            body = triage_comment(res, next((x["title"] for x in cands if x["external_id"] == dup), ""))
            if policy["duplicate_action"] in ("comment_label", "comment_close"):
                labels.insert(0, policy["duplicate_label"])
            close = policy["duplicate_action"] == "comment_close"
        else:
            body = triage_comment(res, "") if policy["comment_on_non_duplicates"] or res.technical_review or res.missing_info else ""
        detail["manual"] = True
        self.db.x("UPDATE outbox SET duplicate_of=?, verdict=?, body=?, labels_json=?, close=?, detail_json=?, edited=1 WHERE id=?",
                  (dup, "duplicate" if dup else "ok", body, json.dumps(labels), int(close), json.dumps(detail), item["id"]))
        self.db.audit(c.user["username"], "outbox_duplicate", f"{oid} -> {dup or 'not a duplicate'}")
        return self._outbox_public(self._outbox(oid), True)

    def _decide(self, c: "Request", oid: int, action: str) -> dict[str, Any]:
        status = {"approve": "approved", "requeue": "approved", "drop": "dropped"}[action]
        if action == "approve":
            with self.db._lock:  # count the vote and decide atomically
                item = self._outbox(str(oid))
                policy = self.db.get_project(item["project_id"])["policy"]  # type: ignore[index]
                need = max(policy["approvals_required"], policy["close_approvals_required"] if item["close"] else 1)
                votes = list((item["detail"] or {}).get("approvals", []))
                if item["status"] == "pending" and need > 1:
                    if c.user["username"] in votes:
                        raise ApiError(409, f"you already approved this item ({len(votes)} of {need} approvals)")
                    votes.append(c.user["username"])
                    if len(votes) < need:
                        self.db.x("UPDATE outbox SET detail_json = json_set(detail_json, '$.approvals', json(?)) WHERE id=?", (json.dumps(votes), oid))
                        self.db.audit(c.user["username"], "outbox_approve_vote", f"{oid} {len(votes)}/{need}")
                        return self._outbox(str(oid))
                    self.db.x("UPDATE outbox SET detail_json = json_set(detail_json, '$.approvals', json(?)) WHERE id=?", (json.dumps(votes), oid))
        try:
            item = self.db.decide_outbox(oid, status, c.user["username"])
        except LookupError:
            raise ApiError(404, "outbox item not found") from None
        except ValueError as exc:
            raise ApiError(409, str(exc)) from None
        self.db.audit(c.user["username"], f"outbox_{action}", str(oid))
        return item

    def outbox_decide(self, c: "Request", oid: str, action: str) -> dict[str, Any]:
        return self._outbox_public(self._decide(c, int(oid), action))

    def outbox_bulk(self, c: "Request") -> dict[str, Any]:
        b = c.json()
        ids, action = b.get("ids"), b.get("action")
        if action not in ("approve", "drop", "label") or not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
            raise ApiError(400, "ids must be a list of integers and action approve|drop|label")
        add = b.get("add", [])
        if action == "label" and (not isinstance(add, list) or not add or not all(isinstance(x, str) and x.strip() for x in add)):
            raise ApiError(400, "label needs a non-empty list of labels in add")
        done = 0
        for i in ids[:200]:
            try:
                row = self.db.one("SELECT project_id FROM outbox WHERE id=?", (i,))
                if row and not self._can(c, row["project_id"], "approver"):
                    continue
                if action == "label":  # add labels to pending/failed items, keeping what is already there
                    item = self._outbox(str(i))
                    if item["status"] not in ("pending", "failed"):
                        continue
                    labels = item["labels"] + [x.strip() for x in add if x.strip() not in item["labels"]]
                    self.db.x("UPDATE outbox SET labels_json=?, edited = 1 WHERE id=?", (json.dumps(labels), i))
                    self.db.audit(c.user["username"], "outbox_label", str(i))
                else:
                    self._decide(c, i, action)
                done += 1
            except ApiError:
                continue  # already decided by someone else; report only what changed
        return {"updated": done}

    # ---- webhooks ---------------------------------------------------------------------
    def webhook(self, c: "Request", slug: str, handler: Any = handle_webhook, tracker: bool = False) -> dict[str, Any]:
        p = self.db.get_project_by_slug(slug)
        if not p:
            raise ApiError(404, "unknown project")
        event, delivery = delivery_meta(c.headers)
        size = _int(c.headers.get("Content-Length"), 0, 0, 10**12)
        try:
            body = c.body(MAX_HOOK_BODY)
            result = handler(self.db, p, c.headers, body, tracker=True) if tracker else handler(self.db, p, c.headers, body)
        except (WebhookError, ApiError) as exc:
            status, msg = exc.status, str(exc) if isinstance(exc, WebhookError) else exc.message
            log.warning("webhook for %s rejected: %s", slug, msg)
            self.db.log_delivery(p["id"], delivery, event, "rejected", status, msg, c.ip, size)
            self.webhook_counts.inc(slug, "rejected")
            raise ApiError(status, msg) from None
        keep = result["status"] in ("queued", "ignored") and len(body) <= MAX_STORED_PAYLOAD  # only authenticated ones
        self.db.log_delivery(p["id"], delivery, event, result["status"], 200, result.get("reason", ""), c.ip, size,
                             headers={**replay_headers(c.headers), **({"x-rrm-tracker": "1"} if tracker else {})} if keep else None,
                             payload=body if keep else None)
        self.webhook_counts.inc(slug, result["status"])
        return result

    def slack_action(self, c: "Request") -> dict[str, Any]:
        """Approve/Drop buttons on Slack messages. Slack signs the call; the Slack username must equal an rrm username."""
        key = os.environ.get("RRM_SLACK_SIGNING_SECRET", "")
        if not key:
            raise ApiError(404, "Slack interactivity is not configured")
        body = c.body(MAX_HOOK_BODY)
        ts = c.headers.get("X-Slack-Request-Timestamp", "")
        want = "v0=" + hmac.new(key.encode(), f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
        if not ts.isdigit() or abs(time.time() - int(ts)) > 300 or not hmac.compare_digest(want, c.headers.get("X-Slack-Signature", "")):
            raise ApiError(401, "bad Slack signature")
        try:
            payload = json.loads(parse_qs(body.decode())["payload"][0])
            act = payload["actions"][0]
            action, oid = act["action_id"], int(act["value"])
            who = payload["user"]["username"]
        except (KeyError, IndexError, ValueError, TypeError):
            raise ApiError(400, "unexpected Slack payload") from None
        if action not in ("approve", "drop"):
            raise ApiError(400, "unknown action")
        user = self.db.one("SELECT id, username, role FROM users WHERE username = ?", (who,))
        row = self.db.one("SELECT project_id FROM outbox WHERE id=?", (oid,))
        stub = type("SlackCall", (), {"user": user})()
        if not user or not row or not self._can(stub, row["project_id"], "approver"):  # type: ignore[arg-type]
            return {"response_type": "ephemeral", "replace_original": False, "text": f"{who} has no approver account in rrm."}
        try:
            self._decide(stub, oid, action)  # type: ignore[arg-type]
        except ApiError as exc:
            return {"response_type": "ephemeral", "replace_original": False, "text": str(exc)}
        return {"replace_original": True, "text": f"#{oid} {'approved' if action == 'approve' else 'dropped'} by {who}."}

    def sarif_upload(self, c: "Request", slug: str) -> dict[str, Any]:
        p = self.db.get_project_by_slug(slug)
        if not p:
            raise ApiError(404, "unknown project")
        body = c.body(MAX_HOOK_BODY)
        try:
            mail.verify(c.headers, body, p["webhook_secret"])
        except WebhookError as exc:
            raise ApiError(exc.status, str(exc)) from None
        ref = c.query.get("ref", "").strip()
        if not ref:
            raise ApiError(400, "query parameter ref (the PR number) is required")
        try:
            results = sarif.parse(body)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.x("INSERT INTO analysis(project_id, ref, results_json, received_at) VALUES(?,?,?,?) "
                  "ON CONFLICT(project_id, ref) DO UPDATE SET results_json=excluded.results_json, received_at=excluded.received_at",
                  (p["id"], ref, json.dumps(results), now_iso()))
        return {"stored": len(results)}

    def deliveries_list(self, c: "Request") -> dict[str, Any]:
        where, params = self._filters(c)
        outcome = c.query.get("outcome", "")
        if outcome and outcome != "all":
            where.append("x.outcome = ?")
            params.append(outcome)
        return self._page("deliveries", where, params, c,
                          "x.id, x.project_id, x.delivery_id, x.event, x.outcome, x.http_status, x.reason, x.ip, x.size, "
                          "x.received_at, x.payload IS NOT NULL AS has_payload, "
                          "(SELECT slug FROM projects WHERE id = x.project_id) AS project_slug", "x.id DESC")

    def redeliver(self, c: "Request", did: str) -> dict[str, Any]:
        d = self.db.get_delivery(int(did))
        if not d:
            raise ApiError(404, "delivery not found")
        if d["payload"] is None:
            raise ApiError(409, "payload was not stored for this delivery (rejected, duplicate or too large), so it cannot be redelivered")
        p = self.db.get_project(d["project_id"])
        if not p["enabled"]:
            raise ApiError(409, "project is disabled")
        if self._replay_budget(p) < 1:
            raise ApiError(429, f"replay limit reached ({REPLAY_HOURLY_CAP} per project per hour)")
        result = self._replay(c, p, d)
        self.db.audit(c.user["username"], "webhook_redeliver", f"{p['slug']} delivery #{d['id']} -> {result['status']}")
        return result

    def _replay_budget(self, p: dict[str, Any]) -> int:
        since = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0).isoformat()
        used = self.db.one("SELECT COUNT(*) AS n FROM deliveries WHERE project_id = ? AND received_at >= ? "
                           "AND delivery_id LIKE '%~replay-%'", (p["id"], since))["n"]
        return max(0, REPLAY_HOURLY_CAP - used)

    def _replay(self, c: "Request", p: dict[str, Any], d: dict[str, Any]) -> dict[str, Any]:
        replay_id = f"{d['delivery_id'].split('~replay-')[0]}~replay-{secrets.token_hex(3)}"
        try:
            result = replay_webhook(self.db, p, d["headers"], d["payload"], replay_id)
        except WebhookError as exc:
            raise ApiError(exc.status, f"stored payload no longer parses: {exc}") from None
        self.db.log_delivery(p["id"], replay_id, d["event"], result["status"], 200,
                             f"redelivered #{d['id']}" + (f": {result['reason']}" if result.get("reason") else ""),
                             c.ip, d["size"], headers=d["headers"], payload=d["payload"])
        self.webhook_counts.inc(p["slug"], result["status"])
        return result

    def redeliver_ignored(self, c: "Request", pid: str) -> dict[str, Any]:
        """Replay every ignored delivery of a project (oldest first) that was not already replayed into a job."""
        p = self._project(pid)
        if not p["enabled"]:
            raise ApiError(409, "project is disabled")
        rows = self.db.q(
            "SELECT id FROM deliveries x WHERE project_id = ? AND outcome = 'ignored' AND payload IS NOT NULL "
            "AND event != 'ping' AND reason NOT LIKE 'redelivered #%' AND NOT EXISTS ("
            " SELECT 1 FROM deliveries r WHERE r.project_id = x.project_id AND r.outcome = 'queued' "
            " AND (r.reason = 'redelivered #' || x.id OR r.reason LIKE 'redelivered #' || x.id || ':%')) "
            "ORDER BY id LIMIT ?", (p["id"], BULK_REDELIVER_MAX + 1))
        out = self._replay_many(c, p, [r["id"] for r in rows[:BULK_REDELIVER_MAX]], _dry(c))
        out["more"] = len(rows) > BULK_REDELIVER_MAX
        if out.get("dry_run"):
            return out
        self.db.audit(c.user["username"], "webhook_redeliver_ignored",
                      f"{p['slug']}: " + ", ".join(f"{k}={v}" for k, v in out.items()))
        return out

    def redeliver_failed(self, c: "Request", pid: str) -> dict[str, Any]:
        """Replay accepted deliveries whose job failed, unless a later replay already produced a job for them."""
        p = self._project(pid)
        if not p["enabled"]:
            raise ApiError(409, "project is disabled")
        rows = self.db.q(
            "SELECT x.id FROM deliveries x JOIN events e ON e.project_id = x.project_id AND e.delivery_id = x.delivery_id "
            "JOIN jobs j ON j.id = e.job_id "
            "WHERE x.project_id = ? AND x.outcome = 'queued' AND x.payload IS NOT NULL AND j.status = 'failed' "
            "AND NOT EXISTS (SELECT 1 FROM deliveries r WHERE r.project_id = x.project_id AND r.outcome = 'queued' "
            " AND (r.reason = 'redelivered #' || x.id OR r.reason LIKE 'redelivered #' || x.id || ':%')) "
            "ORDER BY x.id LIMIT ?", (p["id"], BULK_REDELIVER_MAX + 1))
        out = self._replay_many(c, p, [r["id"] for r in rows[:BULK_REDELIVER_MAX]], _dry(c))
        out["more"] = len(rows) > BULK_REDELIVER_MAX
        if out.get("dry_run"):
            return out
        self.db.audit(c.user["username"], "webhook_redeliver_failed",
                      f"{p['slug']}: " + ", ".join(f"{k}={v}" for k, v in out.items()))
        return out

    def redeliver_all(self, c: "Request", pid: str) -> dict[str, Any]:
        """Replay every original stored payload (not earlier replays), oldest first, one page per call.

        Pass the returned `next_after` as `after` to continue; it is absent on the last page."""
        return self._replay_originals(c, pid, "webhook_redeliver_all")

    def redeliver_range(self, c: "Request", pid: str) -> dict[str, Any]:
        """Like redeliver_all, limited to deliveries received in [since, until); at least one bound is required."""
        return self._replay_originals(c, pid, "webhook_redeliver_range", ranged=True)

    def _replay_originals(self, c: "Request", pid: str, action: str, ranged: bool = False) -> dict[str, Any]:
        p, b = self._project(pid), c.json()
        after = b.get("after", 0)
        if isinstance(after, bool) or not isinstance(after, int) or after < 0:
            raise ApiError(400, "after must be a non-negative integer")
        where, params = "", []
        if ranged:
            since, until = _bound(b.get("since"), "since", False), _bound(b.get("until"), "until", True)
            if not (since or until):
                raise ApiError(400, "give since and/or until (ISO date or datetime, UTC unless it has an offset)")
            if since and until and since >= until:
                raise ApiError(400, "since must be before until")
            for sql, v in (("AND received_at >= ?", since), ("AND received_at < ?", until)):
                if v:
                    where += " " + sql
                    params.append(v)
        if not p["enabled"]:
            raise ApiError(409, "project is disabled")
        rows = self.db.q(
            "SELECT id FROM deliveries WHERE project_id = ? AND id > ? AND payload IS NOT NULL "
            f"AND reason NOT LIKE 'redelivered #%'{where} ORDER BY id LIMIT ?",
            (p["id"], after, *params, BULK_REDELIVER_MAX + 1))
        page = [r["id"] for r in rows[:BULK_REDELIVER_MAX]]
        out = self._replay_many(c, p, page, bool(b.get("dry_run")))
        if len(rows) > BULK_REDELIVER_MAX and not out.get("capped"):
            out["next_after"] = page[-1]
        if out.get("dry_run"):
            return out
        detail = f"{p['slug']} after #{after}" + (f" [{b.get('since') or ''}, {b.get('until') or ''})" if ranged else "")
        self.db.audit(c.user["username"], action, f"{detail}: " + ", ".join(f"{k}={v}" for k, v in out.items()))
        return out

    def _replay_many(self, c: "Request", p: dict[str, Any], ids: list[int], dry: bool = False) -> dict[str, Any]:
        """Replay `ids`, or with `dry` only report them. Stops early (`capped`) at the hourly replay limit."""
        if dry:
            return {"dry_run": True, "would_replay": len(ids), "delivery_ids": ids}
        out: dict[str, Any] = {"replayed": 0, "queued": 0, "ignored": 0, "failed": 0}
        budget = self._replay_budget(p)
        if len(ids) > budget:
            ids, out["capped"] = ids[:budget], True
        for i in ids:
            d = self.db.get_delivery(i)
            try:
                status = self._replay(c, p, d)["status"]
            except ApiError:
                out["failed"] += 1
                continue
            out["replayed"] += 1
            out[status if status in ("queued", "ignored") else "ignored"] += 1
        return out

    def redeliver_selected(self, c: "Request", pid: str) -> dict[str, Any]:
        """Replay the chosen deliveries of one project; ids that are foreign or have no stored payload are skipped."""
        p = self._project(pid)
        ids = c.json().get("delivery_ids")
        if not isinstance(ids, list) or not ids or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
            raise ApiError(400, "delivery_ids must be a non-empty list of integers")
        if len(ids) > BULK_REDELIVER_MAX:
            raise ApiError(400, f"at most {BULK_REDELIVER_MAX} deliveries per request")
        if not p["enabled"]:
            raise ApiError(409, "project is disabled")
        ids = sorted(set(ids))  # oldest first, so jobs are queued in arrival order
        marks = ",".join("?" * len(ids))
        ok = [r["id"] for r in self.db.q(
            f"SELECT id FROM deliveries WHERE project_id = ? AND payload IS NOT NULL AND id IN ({marks}) ORDER BY id",
            (p["id"], *ids))]
        out = self._replay_many(c, p, ok, bool(c.json().get("dry_run")))
        out["skipped"] = len(ids) - len(ok)
        if out.get("dry_run"):
            return out
        self.db.audit(c.user["username"], "webhook_redeliver_selected",
                      f"{p['slug']}: " + ", ".join(f"{k}={v}" for k, v in out.items()))
        return out


def _bugzilla_products(adapter: BugzillaForgeAdapter) -> list[str]:
    try:
        validate_bugzilla_host(adapter.host)
    except ValueError as exc:
        raise ApiError(400, str(exc)) from None
    try:
        return adapter.bugzilla_products()
    except RuntimeError as exc:
        raise ApiError(502, str(exc)) from None


def _dry(c: "Request") -> bool:
    return bool(c.json().get("dry_run"))


def _bound(value: Any, name: str, end: bool) -> str:
    """ISO date/datetime -> the UTC string form stored in received_at; a date-only `until` includes that whole day."""
    if value in (None, ""):
        return ""
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        raise ApiError(400, f"{name} is not an ISO date or datetime") from None
    if end and len(str(value)) == 10:
        dt += timedelta(days=1)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _is_admin(c: "Request") -> bool:
    return c.user["role"] == "admin"


def required_role(method: str, path: str) -> str:
    """Least role allowed to call this endpoint: viewers read, approvers also decide on the outbox, admins do the rest."""
    if path in ("/api/session", "/api/password", "/api/logout", "/api/invite/join") or path.startswith("/api/me/"):
        return "member"  # everyone manages their own account
    if path.startswith(("/api/audit", "/api/channels", "/api/needinfo/export", "/api/needinfo/remind", "/api/needinfo/drop", "/api/needinfo/close", "/api/needinfo/reassign", "/api/needinfo/message", "/api/needinfo/snooze", "/api/needinfo/note")):
        return "admin"
    if re.fullmatch(r"/api/projects/\d+/invites", path):
        return "admin"
    if method in ("GET", "HEAD"):
        return "viewer"
    return "approver" if path.startswith("/api/outbox") else "admin"


class Request:
    def __init__(self, handler: "Handler") -> None:
        self.h = handler
        self.method = handler.command
        parsed = urlparse(handler.path)
        self.path = parsed.path
        self.query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        self.headers = handler.headers
        self.ip = handler.app.client_ip(handler.client_address[0], handler.headers.get("X-Forwarded-For", ""))
        self.user: dict[str, Any] | None = None
        self.set_cookie = ""
        self.via_token = False  # authenticated with an API token instead of a session cookie
        self._body: bytes | None = None
        cookie = handler.headers.get("Cookie", "")
        self.cookie_token = next((p.split("=", 1)[1] for p in (x.strip() for x in cookie.split(";"))
                                  if p.startswith(f"{COOKIE}=")), "")

    def body(self, limit: int = MAX_API_BODY) -> bytes:
        if self._body is None:
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise ApiError(400, "bad Content-Length") from None
            if n > limit:
                raise ApiError(413, "request body too large")
            self._body = self.h.rfile.read(n)
        return self._body

    def json(self) -> dict[str, Any]:
        try:
            data = json.loads(self.body() or b"{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "body must be valid JSON") from None
        if not isinstance(data, dict):
            raise ApiError(400, "body must be a JSON object")
        return data


class Handler(BaseHTTPRequestHandler):
    server_version = "rrm-web"
    app: App  # set on the subclass created by make_server

    def log_message(self, fmt: str, *args: Any) -> None:
        log.info("%s %s", self.address_string(), fmt % args)

    def _send(self, status: int, payload: bytes, ctype: str, extra: dict[str, Any] | None = None) -> None:
        self.send_response(status)
        self.send_header("X-Request-Id", trace.current.get())
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            for one in (v if isinstance(v, list) else [v]):
                self.send_header(k, one)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _json(self, status: int, obj: Any, cookie: str = "") -> None:
        self._send(status, json.dumps(obj).encode(), "application/json", {"Set-Cookie": cookie} if cookie else None)

    def _dispatch(self) -> None:
        trace.current.set(trace.accept(self.headers.get("X-Request-Id")))
        req = Request(self)
        try:
            if self.command in ("GET", "HEAD") and req.path in STATIC_FILES:
                name, ctype = STATIC_FILES[req.path]
                return self._send(200, (STATIC_DIR / name).read_bytes(), ctype)
            allowed_methods = set()
            for method, pat, fn, auth in self.app.routes:
                m = pat.match(req.path)
                if not m:
                    continue
                allowed_methods.add(method)
                if method != self.command:
                    continue
                bearer = req.headers.get("Authorization", "")
                if auth:
                    if bearer.startswith("Bearer rrm_"):
                        req.user, req.via_token = self.app.db.token_user(bearer[7:]), True
                    else:
                        req.user = self.app.db.session_user(req.cookie_token)
                    if not req.user:
                        raise ApiError(401, "authentication required")
                else:
                    req.user = self.app.db.session_user(req.cookie_token) if req.path == "/api/session" else None
                if req.user:
                    need = required_role(self.command, req.path)
                    if ACCOUNT_ROLES.index(req.user["role"]) < ACCOUNT_ROLES.index(need) and not self.app.scoped_ok(req, need):
                        raise ApiError(403, f"requires the {need} role")
                if self.command != "GET" and req.path.startswith("/api/") and req.headers.get("X-Requested-With") != "rrm" and not req.via_token:
                    raise ApiError(403, "missing X-Requested-With header")  # CSRF guard; SameSite=Strict is the first layer
                result = fn(req, *m.groups())
                if isinstance(result, Stream):
                    return result.run(self)
                if isinstance(result, Redirect):
                    return self._send(302, b"", "text/plain", {"Location": result.url, "Set-Cookie": result.cookies})
                if isinstance(result, Text):
                    extra = {"Content-Disposition": f'attachment; filename="{result.filename}"'} if result.filename else None
                    return self._send(200, result.body, result.content_type, extra)
                if isinstance(result, Status):
                    return self._send(result.status, json.dumps(result.body).encode() if result.body is not None else b"", SCIM_TYPE)
                if req.path.startswith("/scim/"):
                    return self._send(200, json.dumps(result).encode(), SCIM_TYPE)
                return self._json(200, result, req.set_cookie)
            if allowed_methods:
                raise ApiError(405, "method not allowed")
            raise ApiError(404, "not found")
        except ApiError as exc:
            if req.path.startswith("/scim/"):
                self._send(exc.status, json.dumps(scim.error_body(exc.status, exc.message, exc.scim_type)).encode(), SCIM_TYPE)
            else:
                self._json(exc.status, {"error": exc.message})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log.exception("unhandled error for %s %s", self.command, self.path)
            self._json(500, {"error": "internal server error"})

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _dispatch


def make_server(app: App, host: str = "127.0.0.1", port: int = 8080, *, tls: tuple[str, str] | None = None) -> ThreadingHTTPServer:
    """`tls` = (certfile, keyfile) serves HTTPS directly (TLS 1.2+); otherwise plain HTTP for use behind a proxy."""
    handler = type("BoundHandler", (Handler,), {"app": app})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    if tls:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(*tls)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    return srv


