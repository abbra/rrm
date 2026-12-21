"""`rrm web serve`: wire DB, worker and HTTP server together."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from .db import WebDB
from .secretbox import load_box
from .server import App, make_server
from .worker import Worker


def serve(data_dir: str | Path, *, host: str, port: int, public_url: str = "", workers: int = 1,
          secure_cookies: bool = False, admin_user: str = "", metrics_token: str = "", retention_days: int = 90, audit_retention_days: int = 365,
          tls_cert: str = "", tls_key: str = "", trusted_proxies: tuple[str, ...] = ()) -> int:
    if bool(tls_cert) != bool(tls_key):
        raise SystemExit("--tls-cert and --tls-key must be given together")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    root = Path(data_dir)
    db = WebDB(root / "web.db", load_box(root))
    password = os.environ.get("RRM_ADMIN_PASSWORD", "")
    if admin_user and password and db.user_count() == 0:
        db.create_user(admin_user, password)
        logging.getLogger("rrm.web").info("created admin user %r from --admin-user/RRM_ADMIN_PASSWORD", admin_user)
    worker = Worker(db, root, retention_days=retention_days, audit_retention_days=audit_retention_days)
    app = App(db, root, public_url=public_url, secure_cookies=secure_cookies or bool(tls_cert), worker=worker,
              trusted_proxies=trusted_proxies,
              metrics_token=metrics_token or os.environ.get("RRM_METRICS_TOKEN", ""))
    server = make_server(app, host, port, tls=(tls_cert, tls_key) if tls_cert else None)
    worker.start(workers)
    if app.setup_token:
        print(f"rrm web: no users yet. Open the UI and use setup token: {app.setup_token}", file=sys.stderr, flush=True)
    print(f"rrm web: listening on http{"s" if tls_cert else ""}://{host}:{server.server_address[1]} (state in {root})", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        worker.stop()
        db.close()
    return 0
