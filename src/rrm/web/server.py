"""HTTP server: admin JSON API, webhook endpoint and static UI (stdlib only)."""

from __future__ import annotations

import hmac
import ipaddress
import ssl
import json
import logging
import re
import secrets
import sqlite3
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from .api.overview import Overview
from .api.auth import Auth
from .api.account import Account
from .api.members import Members
from .api.projects import Projects
from .api.outbox import Outbox
from .api.jobs import Jobs
from .api.needinfo import Needinfo
from .api.webhooks import Webhooks
from .http import ApiError, Handler, Request, Status, Text, csv_text, integer
from .access import Route, is_admin
from . import accounts
from .db import ACCOUNT_ROLES, WebDB
from . import scim
from .ldapauth import LDAP
from .oidc import OIDC
from .metrics import WebhookCounters
from .notify import EVENTS, KINDS, validate_target
from .policy import normalize_preset
from .worker import Worker

log = logging.getLogger("rrm.web")


def _search(text: str, columns: tuple[str, ...]) -> tuple[list[str], list[Any]]:
    """WHERE fragment matching `text` (case-insensitive substring) in any of `columns`."""
    text = text.strip()[:200]
    if not text or not columns:
        return [], []
    like = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    return ["(" + " OR ".join(f"{col} LIKE ? ESCAPE '\\'" for col in columns) + ")"], [like] * len(columns)


AREAS = (Overview, Auth, Account, Members, Projects, Outbox, Jobs, Needinfo, Webhooks)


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
        self.closing = threading.Event()
        self.setup_token = secrets.token_urlsafe(16) if db.user_count() == 0 else ""
        self.routes: list[Route] = []
        self._register()
        for area in AREAS:
            area(self).register(self.route)

    # ---- helpers --------------------------------------------------------------------
    def route(self, method: str, pattern: str, fn: Callable[..., Any], *, role: str, scope: str = "global") -> None:
        self.routes.append(Route.of(method, pattern, fn, role, scope))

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

    # ---- routes ---------------------------------------------------------------------
    def _register(self) -> None:
        r = self.route
        for method, handler in (("GET", self.scim_list), ("POST", self.scim_create)):
            r(method, r"/scim/v2/Users", handler, role="public")
        for method, handler in (("GET", self.scim_get), ("PUT", self.scim_replace), ("PATCH", self.scim_patch), ("DELETE", self.scim_delete)):
            r(method, r"/scim/v2/Users/([^/]+)", handler, role="public")
        r("GET", r"/scim/v2/ServiceProviderConfig", lambda c: self._scim(c, lambda: scim.service_provider_config()), role="public")
        r("GET", "/api/presets", lambda c: {"items": self.db.list_presets() if c.user["role"] != "member" or "admin" in self.db.member_roles(c.user["id"]).values() else []}, role="viewer", scope="filtered")
        r("GET", "/api/presets/export", self.preset_export, role="viewer")
        r("POST", "/api/presets/import", self.preset_import, role="admin")
        r("POST", "/api/presets", lambda c: self.preset_save(c, None), role="admin")
        r("PUT", r"/api/presets/(\d+)", lambda c, pid: self.preset_save(c, int(pid)), role="admin")
        r("DELETE", r"/api/presets/(\d+)", self.preset_delete, role="admin")
        r("GET", "/api/channels", lambda c: {"items": [self._channel_public(x) for x in self.db.list_channels()],
                                             "events": list(EVENTS), "kinds": list(KINDS)}, role="admin")
        r("POST", "/api/channels", self.channel_save, role="admin")
        r("PUT", r"/api/channels/(\d+)", self.channel_save, role="admin")
        r("DELETE", r"/api/channels/(\d+)", self.channel_delete, role="admin")
        r("POST", r"/api/channels/(\d+)/test", self.channel_test, role="admin")
        r("GET", "/api/users", lambda c: {
            "items": self.db.q("SELECT id, username, role, created_at FROM users ORDER BY id") if is_admin(c) else [],
            "me": c.user["username"], "role": c.user["role"], "roles": list(ACCOUNT_ROLES)}, role="viewer", scope="filtered")
        r("PUT", r"/api/users/(\d+)", self.user_update, role="admin")
        r("POST", "/api/users", self.user_create, role="admin")
        r("DELETE", r"/api/users/(\d+)", self.user_delete, role="admin")
        r("GET", "/api/audit", self.audit_list, role="admin")
        r("GET", "/api/audit/export", self.audit_export, role="admin")
        r("GET", "/api/audit/feed", self.event_feed, role="admin")
        r("POST", "/api/maintenance/cleanup", self.cleanup_now, role="admin")

    # ---- SCIM: provisioning by an identity provider, authenticated by one static bearer token ----
    def _scim(self, c: Request, fn: Any) -> Any:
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

    def scim_list(self, c: Request) -> Any:
        return self._scim(c, lambda: self.scim.list(c.query, self._base))

    def scim_create(self, c: Request) -> Any:
        return self._scim(c, lambda: Status(201, self.scim.create(c.json(), self._base)))

    def scim_get(self, c: Request, uid: str) -> Any:
        return self._scim(c, lambda: self.scim.get(uid, self._base))

    def scim_replace(self, c: Request, uid: str) -> Any:
        return self._scim(c, lambda: self.scim.replace(uid, c.json(), self._base))

    def scim_patch(self, c: Request, uid: str) -> Any:
        return self._scim(c, lambda: self.scim.patch(uid, c.json(), self._base))

    def scim_delete(self, c: Request, uid: str) -> Any:
        return self._scim(c, lambda: (self.scim.delete(uid), Status(204, None))[1])

    # ---- auth -----------------------------------------------------------------------

    # ---- own account: two-factor and API tokens (session only, never via a bearer token) ----

    # ---- saved review-queue filters, private to the user ----

    def user_create(self, c: Request) -> dict[str, Any]:
        b = c.json()
        try:
            uid = accounts.create(self.db, str(b.get("username", "")), str(b.get("password", "")), str(b.get("role", "")))
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "user_create", f"{b['username']} ({b['role']})")
        return {"id": uid, "username": b["username"].strip()}

    def user_update(self, c: Request, uid: str) -> dict[str, Any]:
        role = str(c.json().get("role", ""))
        if int(uid) == c.user["id"]:
            raise ApiError(400, "you cannot change your own role")
        try:
            accounts.load(self.db, int(uid)).set_role(role)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "user_role", f"#{uid} -> {role}")
        return {"ok": True}

    def user_delete(self, c: Request, uid: str) -> dict[str, Any]:
        if int(uid) == c.user["id"]:
            raise ApiError(400, "you cannot delete your own account")
        try:
            accounts.load(self.db, int(uid)).delete()
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "user_delete", uid)
        return {"ok": True}

    # ---- dashboard / lists ------------------------------------------------------------
    @staticmethod
    def _channel_public(ch: dict[str, Any]) -> dict[str, Any]:
        t = ch["target"]  # a webhook URL is a credential: show only where it points
        hint = t if ch["kind"] == "email" else re.sub(r"^(https?://[^/]+).*$", r"\1/…", t)
        return {k: v for k, v in ch.items() if k not in ("target", "secret")} | {"target_hint": hint, "has_secret": bool(ch["secret"])}

    def channel_save(self, c: Request, cid: str = "") -> dict[str, Any]:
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

    def channel_delete(self, c: Request, cid: str) -> dict[str, Any]:
        if not self.db.delete_channel(int(cid)):
            raise ApiError(404, "channel not found")
        self.db.audit(c.user["username"], "channel_delete", cid)
        return {"ok": True}

    def channel_test(self, c: Request, cid: str) -> dict[str, Any]:
        ch = self.db.get_channel(int(cid))
        if not ch:
            raise ApiError(404, "channel not found")
        if not self.worker:
            raise ApiError(409, "no worker running")
        err = self.worker.notifier.deliver(ch, "test", "RRM test notification", f"Sent by {c.user['username']}.", {"event": "test"})
        return {"ok": not err, "error": err}

    def _page(self, table: str, where: list[str], params: list[Any], c: Request, select: str, order: str) -> dict[str, Any]:
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        limit, offset = integer(c.query.get("limit"), 25, 1, 200), integer(c.query.get("offset"), 0, 0, 10**9)
        total = self.db.q(f"SELECT COUNT(*) n FROM {table} x{clause}", params)[0]["n"]
        rows = self.db.q(f"SELECT {select} FROM {table} x{clause} ORDER BY {order} LIMIT ? OFFSET ?", [*params, limit, offset])
        return {"items": rows, "total": total}

    def audit_list(self, c: Request) -> dict[str, Any]:
        where, params = _search(c.query.get("q", ""), ("x.actor", "x.action", "x.detail"))
        return self._page("audit", where, params, c, "x.*", "x.id DESC")

    def event_feed(self, c: Request) -> dict[str, Any]:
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

    def audit_export(self, c: Request) -> Text:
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
        return csv_text(["id", "at", "actor", "action", "detail"], [list(r.values()) for r in rows], "audit.csv")

    def cleanup_now(self, c: Request) -> dict[str, Any]:
        if not self.worker:
            raise ApiError(409, "background worker is not running")
        counts = self.worker.cleanup()
        self.db.audit(c.user["username"], "cleanup_now", ", ".join(f"{k}={v}" for k, v in sorted(counts.items()) if v))
        return {"removed": counts}

    # ---- projects ---------------------------------------------------------------------

    PRESETS_FORMAT = "rrm-presets/1"
    PRESETS_IMPORT_MAX = 100

    def preset_export(self, c: Request) -> Text:
        presets = [{k: p[k] for k in ("name", "description", "llm", "policy")} for p in self.db.list_presets()]
        self.db.audit(c.user["username"], "preset_export", f"{len(presets)} presets")
        return Text(json.dumps({"format": self.PRESETS_FORMAT, "presets": presets}, indent=1), "application/json", "rrm-presets.json")

    def preset_import(self, c: Request) -> dict[str, Any]:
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

    def preset_save(self, c: Request, pid: int | None) -> dict[str, Any]:
        old = next((p["name"] for p in self.db.list_presets() if p["id"] == pid), None)
        try:
            saved = self.db.save_preset(c.json(), pid)
        except LookupError:
            raise ApiError(404, "no such preset") from None
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "preset_save", saved["name"] if old in (None, saved["name"]) else f"{old} -> {saved['name']}")
        return saved

    def preset_delete(self, c: Request, pid: str) -> dict[str, Any]:
        name = next((p["name"] for p in self.db.list_presets() if p["id"] == int(pid)), None)
        if name is None or not self.db.delete_preset(int(pid)):
            raise ApiError(404, "no such preset")
        self.db.audit(c.user["username"], "preset_delete", name)
        return {"ok": True}

    # ---- outbox -----------------------------------------------------------------------

    # ---- webhooks ---------------------------------------------------------------------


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
