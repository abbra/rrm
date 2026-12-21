"""OpenID Connect sign-in (authorization code flow with PKCE), standard library only.

# shortcut: the ID token's signature is not checked. It is received straight from the issuer's token endpoint over
# TLS, which OpenID Connect Core 3.1.3.7 (step 6) accepts in place of checking the signature; issuer, audience,
# expiry and nonce are still verified. Upgrade if tokens ever arrive by another path.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlparse

STATE_TTL = 600


class OIDCError(Exception):
    pass


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _fetch(url: str, data: dict[str, str] | None = None) -> dict[str, Any]:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode() if data else None,
                                 headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read())
    except Exception as exc:
        raise OIDCError(f"{type(exc).__name__}: {exc}") from None


@dataclass
class OIDC:
    issuer: str
    client_id: str
    client_secret: str
    default_role: str = "viewer"
    allowed_domain: str = ""
    fetch: Callable[..., dict[str, Any]] = _fetch
    _meta: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        self.issuer = self.issuer.rstrip("/")
        host = urlparse(self.issuer).hostname or ""
        if not self.issuer.startswith("https://") and host not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError("the OIDC issuer must be an https:// URL")

    def meta(self) -> dict[str, Any]:
        if self._meta is None:
            m = self.fetch(f"{self.issuer}/.well-known/openid-configuration")
            if str(m.get("issuer", "")).rstrip("/") != self.issuer:
                raise OIDCError("the discovery document names a different issuer")
            self._meta = m
        return self._meta

    def authorize_url(self, redirect_uri: str) -> tuple[str, dict[str, str]]:
        """The IdP URL plus the state record (state, nonce, verifier) to keep until the callback."""
        rec = {"state": secrets.token_urlsafe(24), "nonce": secrets.token_urlsafe(24), "verifier": secrets.token_urlsafe(48)}
        q = urllib.parse.urlencode({
            "response_type": "code", "client_id": self.client_id, "redirect_uri": redirect_uri, "scope": "openid email profile",
            "state": rec["state"], "nonce": rec["nonce"], "code_challenge_method": "S256",
            "code_challenge": _b64(hashlib.sha256(rec["verifier"].encode()).digest())})
        return f"{self.meta()['authorization_endpoint']}?{q}", rec

    def claims(self, code: str, rec: dict[str, str], redirect_uri: str) -> dict[str, Any]:
        tok = self.fetch(self.meta()["token_endpoint"], {
            "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri, "client_id": self.client_id,
            "client_secret": self.client_secret, "code_verifier": rec["verifier"]})
        try:
            claims = json.loads(base64.urlsafe_b64decode(tok["id_token"].split(".")[1] + "=="))
        except Exception:
            raise OIDCError("the issuer returned no usable id_token") from None
        aud = claims.get("aud")
        aud = aud if isinstance(aud, list) else [aud]
        if str(claims.get("iss", "")).rstrip("/") != self.issuer:
            raise OIDCError("id_token issuer mismatch")
        if self.client_id not in aud or (len(aud) > 1 and claims.get("azp") != self.client_id):
            raise OIDCError("id_token audience mismatch")
        if float(claims.get("exp", 0)) < time.time():
            raise OIDCError("id_token expired")
        if not secrets.compare_digest(str(claims.get("nonce", "")), rec["nonce"]):
            raise OIDCError("id_token nonce mismatch")
        if not claims.get("sub"):
            raise OIDCError("id_token has no subject")
        email = str(claims.get("email", "")).lower()
        if email and claims.get("email_verified") is False:
            raise OIDCError("the e-mail address is not verified at the issuer")
        if self.allowed_domain and not email.endswith("@" + self.allowed_domain.lower()):
            raise OIDCError(f"only {self.allowed_domain} accounts may sign in")
        return claims

    @staticmethod
    def username(claims: dict[str, Any]) -> str:
        return str(claims.get("email") or claims.get("preferred_username") or claims["sub"]).lower()[:64]
