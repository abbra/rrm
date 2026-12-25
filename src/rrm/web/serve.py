"""`rrm web serve`: wire DB, worker and HTTP server together."""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
from datetime import datetime, timezone
from pathlib import Path

from .. import urlguard
from . import accounts, trace
from .db import WebDB
from .ldapauth import LDAP, parse_role_map
from .oidc import OIDC
from .secretbox import load_box
from .server import App, make_server
from .worker import Worker


class JsonFormatter(logging.Formatter):
    """One JSON object per line (ts, level, logger, msg, and exc when present) for log shippers."""

    def format(self, record: logging.LogRecord) -> str:
        out = {"ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
               "level": record.levelname, "logger": record.name, "msg": record.getMessage()}
        if getattr(record, "trace_id", "-") != "-":
            out["trace"] = record.trace_id
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out)


def configure_logging(fmt: str) -> None:
    handler = logging.StreamHandler()
    handler.addFilter(trace.Filter())
    handler.setFormatter(JsonFormatter() if fmt == "json"
                         else logging.Formatter("%(asctime)s %(name)s %(levelname)s [%(trace_id)s] %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


def serve(data_dir: str | Path, *, host: str, port: int, public_url: str = "", workers: int = 1,
          secure_cookies: bool = False, admin_user: str = "", metrics_token: str = "", retention_days: int = 90, audit_retention_days: int = 365,
          tls_cert: str = "", tls_key: str = "", trusted_proxies: tuple[str, ...] = (), log_format: str = "text",
          backup_dir: str = "", backup_hours: float = 24.0, backup_keep: int = 7, backup_command: str = "", skills_dirs: tuple[str, ...] = (), skills_cwd: str = "", skill_timeout: int = 30, preflight_timeout: int = 600, lens_concurrency: int = 3, oidc_issuer: str = "", oidc_client_id: str = "",
          oidc_default_role: str = "member", oidc_allowed_domain: str = "", oidc_role_claim: str = "",
          oidc_role_map: str = "", ldap_url: str = "", ldap_user_dn: str = "", ldap_starttls: bool = False,
          ldap_default_role: str = "member", ldap_role_map: str = "", ldap_ca_file: str = "",
          scim_token: str = "", scim_default_role: str = "member", block_private_urls: bool = False) -> int:
    if bool(tls_cert) != bool(tls_key):
        raise SystemExit("--tls-cert and --tls-key must be given together")
    configure_logging(log_format)
    urlguard.configure(block_private=block_private_urls)
    ldap = None
    if ldap_url:
        try:
            ldap = LDAP(ldap_url, ldap_user_dn, ldap_starttls, ldap_default_role,
                        parse_role_map(ldap_role_map), ldap_ca_file)
        except ValueError as exc:
            raise SystemExit(f"--ldap-*: {exc}") from None
        if ldap_url.startswith("ldap://") and not ldap_starttls:
            logging.getLogger("rrm.web").warning("LDAP passwords are sent unencrypted; use ldaps:// or --ldap-starttls")
    oidc = None
    if oidc_issuer:
        secret = os.environ.get("RRM_OIDC_CLIENT_SECRET", "")
        if not (oidc_client_id and secret and public_url):
            raise SystemExit("--oidc-issuer needs --oidc-client-id, $RRM_OIDC_CLIENT_SECRET and --public-url")
        role_map = dict(p.split("=", 1) for p in oidc_role_map.split(",") if p)
        if any(r not in ("viewer", "approver", "admin") for r in role_map.values()):
            raise SystemExit("--oidc-role-map roles must be viewer, approver or admin")
        oidc = OIDC(oidc_issuer, oidc_client_id, secret, oidc_default_role, oidc_allowed_domain,
                    role_claim=oidc_role_claim, role_map=role_map)
    root = Path(data_dir)
    db = WebDB(root / "web.db", load_box(root))
    password = os.environ.get("RRM_ADMIN_PASSWORD", "")
    if admin_user and password and db.user_count() == 0:
        accounts.create(db, admin_user, password)
        logging.getLogger("rrm.web").info("created admin user %r from --admin-user/RRM_ADMIN_PASSWORD", admin_user)
    worker = Worker(db, root, retention_days=retention_days, audit_retention_days=audit_retention_days,
                    backup_dir=backup_dir, backup_hours=backup_hours, backup_keep=backup_keep, backup_command=backup_command,
                    skills_dirs=skills_dirs, skills_cwd=skills_cwd, skill_timeout=skill_timeout, preflight_timeout=preflight_timeout, lens_concurrency=lens_concurrency)
    app = App(db, root, public_url=public_url, secure_cookies=secure_cookies or bool(tls_cert), worker=worker,
              trusted_proxies=trusted_proxies, oidc=oidc, ldap=ldap, scim_default_role=scim_default_role,
              scim_token=scim_token or os.environ.get("RRM_SCIM_TOKEN", ""),
              metrics_token=metrics_token or os.environ.get("RRM_METRICS_TOKEN", ""))
    server = make_server(app, host, port, tls=(tls_cert, tls_key) if tls_cert else None)
    worker.start(workers)
    if app.setup_token:
        print(f"rrm web: no users yet. Open the UI and use setup token: {app.setup_token}", file=sys.stderr, flush=True)
    scheme = "https" if tls_cert else "http"
    print(f"rrm web: listening on {scheme}://{host}:{server.server_address[1]} (state in {root})", file=sys.stderr, flush=True)
    # As a container's PID 1 SIGTERM has no default action, so turn it into the same clean shutdown as Ctrl-C.
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.closing.set()
        server.server_close()
        worker.stop()
        db.close()
    return 0
