"""HTTP server: admin JSON API, webhook endpoint and static UI (stdlib only)."""

from __future__ import annotations

import hmac
import ipaddress
import ssl
import logging
import secrets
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
from .api.admin import Admin
from .http import ApiError, Handler, Request, Status
from .access import Route
from .db import WebDB
from . import scim
from .ldapauth import LDAP
from .oidc import OIDC
from .metrics import WebhookCounters
from .worker import Worker

log = logging.getLogger("rrm.web")


AREAS = (Overview, Auth, Account, Members, Projects, Outbox, Jobs, Needinfo, Webhooks, Admin)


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

    # ---- dashboard / lists ------------------------------------------------------------

    # ---- projects ---------------------------------------------------------------------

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
