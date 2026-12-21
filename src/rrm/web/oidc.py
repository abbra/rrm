"""OpenID Connect sign-in (authorization code flow with PKCE), standard library only.

The ID token's signature is verified against the issuer's JWKS. # shortcut: only RS256 (the algorithm every
OpenID provider must support) is accepted; tokens signed with anything else are refused. Add ES256 if an issuer needs it.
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

from .. import urlguard

STATE_TTL = 600
ROLES = ("viewer", "approver", "admin")
# DER prefix of a SHA-256 DigestInfo (RFC 8017 section 9.2)
_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


class OIDCError(Exception):
    pass


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _int(b64: str) -> int:
    return int.from_bytes(base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)), "big")


def verify_rs256(jwk: dict[str, Any], signing_input: bytes, signature: bytes) -> bool:
    """RSASSA-PKCS1-v1_5 with SHA-256, checked with plain integer arithmetic."""
    if jwk.get("kty") != "RSA":
        return False
    n, e = _int(jwk["n"]), _int(jwk["e"])
    k = (n.bit_length() + 7) // 8
    if len(signature) != k or int.from_bytes(signature, "big") >= n or n.bit_length() < 1024:
        return False
    em = pow(int.from_bytes(signature, "big"), e, n).to_bytes(k, "big")
    tail = _SHA256_PREFIX + hashlib.sha256(signing_input).digest()
    return secrets.compare_digest(em, b"\x00\x01" + b"\xff" * (k - len(tail) - 3) + b"\x00" + tail)


def _fetch(url: str, data: dict[str, str] | None = None) -> dict[str, Any]:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode() if data else None,
                                 headers={"Accept": "application/json"})
    try:
        with urlguard.urlopen(req, timeout=15) as resp:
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
    role_claim: str = ""  # claim listing the user's groups, e.g. "groups"
    role_map: dict[str, str] | None = None  # group -> role; the highest match wins, else default_role
    _meta: dict[str, Any] | None = None
    _keys: list[dict[str, Any]] | None = None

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

    def _verify(self, token: str) -> dict[str, Any]:
        try:
            head_b64, body_b64, sig_b64 = token.split(".")
            header = json.loads(base64.urlsafe_b64decode(head_b64 + "=" * (-len(head_b64) % 4)))
            claims = json.loads(base64.urlsafe_b64decode(body_b64 + "=" * (-len(body_b64) % 4)))
            sig = base64.urlsafe_b64decode(sig_b64 + "=" * (-len(sig_b64) % 4))
        except Exception:
            raise OIDCError("the issuer returned no usable id_token") from None
        if header.get("alg") != "RS256":
            raise OIDCError(f"id_token algorithm {header.get('alg')!r} is not supported (RS256 only)")
        for refresh in (False, True):  # a rotated key shows up as an unknown kid: refetch once
            if self._keys is None or refresh:
                self._keys = self.fetch(self.meta()["jwks_uri"]).get("keys", [])
            keys = [k for k in self._keys if k.get("kid") == header.get("kid") or not header.get("kid")]
            if any(verify_rs256(k, f"{head_b64}.{body_b64}".encode(), sig) for k in keys):
                return claims
        raise OIDCError("id_token signature is invalid")

    def role_for(self, claims: dict[str, Any]) -> str:
        groups = claims.get(self.role_claim) if self.role_claim else None
        groups = [groups] if isinstance(groups, str) else (groups or [])
        mapped = [self.role_map[g] for g in groups if g in (self.role_map or {})]
        return max(mapped, key=ROLES.index) if mapped else self.default_role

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
        claims = self._verify(str(tok.get("id_token", "")))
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
