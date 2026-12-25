"""HTTP server: admin JSON API, webhook endpoint and static UI (stdlib only)."""

from __future__ import annotations

import ipaddress
import secrets
import ssl
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from . import scim
from .access import Route
from .api.account import Account
from .api.admin import Admin
from .api.auth import Auth
from .api.jobs import Jobs
from .api.members import Members
from .api.needinfo import Needinfo
from .api.outbox import Outbox
from .api.overview import Overview
from .api.projects import Projects
from .api.scim import Scim
from .api.webhooks import Webhooks
from .db import WebDB
from .http import Handler
from .ldapauth import LDAP
from .metrics import WebhookCounters
from .oidc import OIDC
from .worker import Worker

AREAS = (Overview, Auth, Account, Members, Projects, Outbox, Jobs, Needinfo, Webhooks, Admin, Scim)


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
        for area in AREAS:
            area(self).register(self.route)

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
