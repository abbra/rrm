"""GitHub App credentials: short-lived installation tokens instead of a personal access token.

# shortcut: RS256 signing needs RSA, which the standard library lacks, so the JWT is signed by the `openssl` binary.
"""
from __future__ import annotations

import base64
import json
import subprocess
import tempfile
import threading
import time
import urllib.request
from typing import Any

from ..forges import GitHubForgeAdapter, _urlopen_retry

_cache: dict[tuple[str, str, str], tuple[str, float]] = {}
_lock = threading.Lock()


class AppError(RuntimeError):
    pass


def _b64(raw: bytes) -> bytes:
    return base64.urlsafe_b64encode(raw).rstrip(b"=")


def make_jwt(app_id: str, private_key: str, now: float | None = None) -> str:
    now = int(now or time.time())
    signing = (_b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()) + b"." +
               _b64(json.dumps({"iat": now - 60, "exp": now + 540, "iss": str(app_id)}).encode()))
    with tempfile.NamedTemporaryFile("w", suffix=".pem") as key:  # created 0600, removed on close
        key.write(private_key)
        key.flush()
        try:
            done = subprocess.run(["openssl", "dgst", "-sha256", "-sign", key.name], input=signing, capture_output=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AppError(f"cannot run openssl to sign the app token: {exc}") from None
    if done.returncode:
        raise AppError("openssl could not sign with the private key (is it a valid RSA PEM?)")
    return (signing + b"." + _b64(done.stdout)).decode()


def installation_token(project: dict[str, Any], now: float | None = None) -> str:
    """Cached until a minute before expiry; GitHub issues them for an hour."""
    app = project["llm"]["github_app"]
    key = (project["host"], app["app_id"], app["installation_id"])
    now = now or time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and hit[1] - 60 > now:
            return hit[0]
    api = GitHubForgeAdapter(host=project["host"], use_cli=False)._api_base()
    req = urllib.request.Request(
        f"{api}/app/installations/{app['installation_id']}/access_tokens", data=b"{}", method="POST",
        headers={"Authorization": f"Bearer {make_jwt(app['app_id'], app['private_key'], now)}",
                 "Accept": "application/vnd.github+json", "User-Agent": "rrm/0.1", "Content-Type": "application/json"})
    try:
        res = json.loads(_urlopen_retry(req, False if project["host_guarded"] else None))
    except Exception as exc:
        raise AppError(f"GitHub refused the app credentials: {exc}") from None
    expires = time.mktime(time.strptime(res["expires_at"], "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
    with _lock:
        _cache[key] = (res["token"], expires)
    return res["token"]
