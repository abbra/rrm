"""Signing in and out: passwords, LDAP, OIDC, passkeys, and the first admin."""

from __future__ import annotations

import hmac
import json
import secrets
import threading
import time
from typing import TYPE_CHECKING, Any, Callable

from .. import accounts, webauthn
from ..db import now_iso
from ..http import COOKIE, ApiError, Redirect, Request
from ..ldapauth import LDAPDenied, LDAPError
from ..oidc import OIDC, STATE_TTL, OIDCError
from .base import Area

if TYPE_CHECKING:
    from ..server import App


LOGIN_WINDOW, LOGIN_MAX_FAILURES = 300, 10


def login_response(app: App, c: Request, user: dict[str, Any]) -> dict[str, Any]:
    """Start a session for a user who proved who they are."""
    token = c.db.new_session(user["id"], c.ip, c.headers.get("User-Agent", ""))
    flags = "; HttpOnly; SameSite=Strict; Path=/; Max-Age=604800" + ("; Secure" if app.secure_cookies else "")
    c.set_cookie = f"{COOKIE}={token}{flags}"
    return {"ok": True, "username": user["username"]}


def session_only(c: Request) -> None:
    if c.via_token:
        raise ApiError(403, "manage your account in the web UI, not with an API token")


class Auth(Area):
    def __init__(self, app: App) -> None:
        super().__init__(app)
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def register(self, r: Callable[..., None]) -> None:
        r("GET", "/api/session", self.session, role="public")
        r("POST", "/api/setup", self.setup, role="public")
        r("GET", "/api/oidc/login", self.oidc_login, role="public")
        r("GET", "/api/oidc/callback", self.oidc_callback, role="public")
        r("POST", "/api/login", self.login, role="public")
        r("POST", "/api/logout", self.logout, role="member")
        r("POST", "/api/passkey/login/begin", self.passkey_login_begin, role="public")
        r("POST", "/api/passkey/login/finish", self.passkey_login_finish, role="public")
        r("GET", "/api/me/passkeys", self.passkey_list, role="member")
        r("POST", "/api/me/passkeys/begin", self.passkey_begin, role="member")
        r("POST", "/api/me/passkeys/finish", self.passkey_finish, role="member")
        r("DELETE", r"/api/me/passkeys/(\d+)", self.passkey_delete, role="member")

    def _throttled(self, ip: str) -> bool:
        with self._lock:
            now = time.monotonic()
            recent = [t for t in self._failures.get(ip, []) if now - t < LOGIN_WINDOW]
            self._failures[ip] = recent
            return len(recent) >= LOGIN_MAX_FAILURES

    def _fail(self, ip: str) -> None:
        with self._lock:
            self._failures.setdefault(ip, []).append(time.monotonic())

    def session(self, c: Request) -> dict[str, Any]:
        c.user = self.db.session_user(c.cookie_token)  # public: it also tells the page that nobody is signed in
        return {"authenticated": bool(c.user), "setup_required": bool(self.app.setup_token),
                "username": c.user["username"] if c.user else "", "role": c.user["role"] if c.user else "", "public_url": self.app.public_url, "oidc": self.app.oidc is not None, "ldap": self.app.ldap is not None, "passkeys": bool(self.app.public_url),
                "memberships": self.db.member_roles(c.user["id"]) if c.user else {}}

    def setup(self, c: Request) -> dict[str, Any]:
        b = c.json()
        with self._lock:
            if not self.app.setup_token or not hmac.compare_digest(str(b.get("token", "")), self.app.setup_token):
                raise ApiError(403, "invalid or expired setup token")
            try:
                uid = accounts.create(self.db, str(b.get("username", "")), str(b.get("password", "")))
            except ValueError as exc:
                raise ApiError(400, str(exc)) from None
            self.app.setup_token = ""
        self.db.audit(b["username"], "setup", "first admin created")
        return login_response(self.app, c, {"id": uid, "username": b["username"].strip()})

    def login(self, c: Request) -> dict[str, Any]:
        b = c.json()
        name = str(b.get("username", "")).strip().lower()[:64]
        keys = (c.ip, f"user:{name}")  # per address and per account, so spreading guesses over many IPs does not help
        if any(self._throttled(k) for k in keys):
            raise ApiError(429, "too many failed logins; try again later")
        user = self.db.check_login(str(b.get("username", "")), str(b.get("password", "")))
        if not user and self.app.ldap:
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
            if not accounts.On(self.db, user).check(code):
                for k in keys:
                    self._fail(k)
                self.db.audit(user["username"], "login_failed", f"{c.ip} (bad 2FA code)")
                raise ApiError(401, "invalid authentication code")
        self.db.audit(user["username"], "login", c.ip)
        return login_response(self.app, c, user)

    def _ldap_login(self, c: Request, username: str, password: str) -> dict[str, Any] | None:
        """Directory sign-in for names that are not local password accounts (a local account is never taken over)."""
        local = self.db.one("SELECT sso, provisioned FROM users WHERE username = ?", (username.strip().lower(),))
        if local and not (str(local["sso"] or "").startswith("ldap|") or (local["provisioned"] and not local["sso"])):
            return None
        try:
            dn, groups = self.app.ldap.authenticate(username, password)  # type: ignore[union-attr]
            return accounts.sso(self.db, f"ldap|{dn.lower()}", username.strip().lower()[:64], self.app.ldap.role_for(groups), sync_role=bool(self.app.ldap.role_map))  # type: ignore[union-attr]
        except LDAPDenied:
            return None
        except (LDAPError, ValueError) as exc:
            self.db.audit(username.strip()[:64], "login_failed", f"{c.ip} (ldap: {exc})")
            return None

    def logout(self, c: Request) -> dict[str, Any]:
        self.db.end_session(c.cookie_token)
        c.set_cookie = f"{COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
        return {"ok": True}

    STATE_COOKIE = "rrm_oidc"
    def _oidc_redirect_uri(self) -> str:
        if not self.app.oidc or not self.app.public_url:
            raise ApiError(404, "single sign-on is not configured")
        return f"{self.app.public_url}/api/oidc/callback"

    def oidc_login(self, c: Request) -> Redirect:
        redirect_uri = self._oidc_redirect_uri()
        try:
            url, rec = self.app.oidc.authorize_url(redirect_uri)  # type: ignore[union-attr]
        except OIDCError as exc:
            raise ApiError(502, str(exc)) from None
        self.db.oidc_put(rec, STATE_TTL)
        # Lax: the browser returns from the identity provider through a cross-site redirect
        flags = f"; HttpOnly; SameSite=Lax; Path=/api/oidc; Max-Age={STATE_TTL}" + ("; Secure" if self.app.secure_cookies else "")
        return Redirect(url, [f"{self.STATE_COOKIE}={rec['state']}{flags}"])

    def oidc_callback(self, c: Request) -> Redirect:
        redirect_uri = self._oidc_redirect_uri()
        state = c.query.get("state", "")
        jar = {k.strip(): v for k, _, v in (p.partition("=") for p in c.headers.get("Cookie", "").split(";"))}
        rec = self.db.oidc_take(state) if state and hmac.compare_digest(jar.get(self.STATE_COOKIE, ""), state) else None
        if not rec or c.query.get("error") or not c.query.get("code"):
            self.db.audit("-", "login_failed", f"{c.ip} (single sign-on: {c.query.get('error') or 'bad state'})")
            raise ApiError(400, "single sign-on failed; start again from the sign-in page")
        try:
            claims = self.app.oidc.claims(c.query["code"], rec, redirect_uri)  # type: ignore[union-attr]
            user = accounts.sso(self.db, f"{self.app.oidc.issuer}|{claims['sub']}", OIDC.username(claims), self.app.oidc.role_for(claims),  # type: ignore[union-attr]
                                    sync_role=bool(self.app.oidc.role_claim))  # type: ignore[union-attr]
        except (OIDCError, ValueError) as exc:
            self.db.audit("-", "login_failed", f"{c.ip} (single sign-on: {exc})")
            raise ApiError(403, str(exc)) from None
        self.db.audit(user["username"], "login", f"{c.ip} (single sign-on)")
        login_response(self.app, c, user)
        clear = f"{self.STATE_COOKIE}=; HttpOnly; SameSite=Lax; Path=/api/oidc; Max-Age=0"
        return Redirect(self.app.public_url + "/", [c.set_cookie, clear])

    PASSKEY_TTL = 300
    def _rp(self) -> tuple[str, str]:
        try:
            return webauthn.rp_of(self.app.public_url)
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

    def passkey_login_begin(self, c: Request) -> dict[str, Any]:
        rp_id, _ = self._rp()
        if self._throttled(c.ip):
            raise ApiError(429, "too many failed logins; try again later")
        return {"challenge": self._challenge("login"), "rpId": rp_id, "timeout": 60000, "userVerification": "preferred", "allowCredentials": []}

    def passkey_login_finish(self, c: Request) -> dict[str, Any]:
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
            count = webauthn.verify_assertion(rp_id, origin, client["challenge"], webauthn.PublicKey(row["alg"], row["x"], row["y"], row["pub"]), row["sign_count"],
                                              b["clientDataJSON"], str(b.get("authenticatorData", "")), str(b.get("signature", "")))
        except (webauthn.WebAuthnError, ValueError, KeyError, AttributeError, ApiError) as exc:
            self._fail(c.ip)
            self.db.audit("-", "login_failed", f"{c.ip} (passkey: {getattr(exc, 'message', exc)})")
            raise ApiError(401, "passkey sign-in failed") from None
        self.db.x("UPDATE passkeys SET sign_count = ?, last_used_at = ? WHERE id = ?", (count, now_iso(), row["id"]))
        user = self.db.one("SELECT * FROM users WHERE id = ?", (row["user_id"],))
        self.db.audit(row["username"], "login", f"{c.ip} (passkey)")
        return login_response(self.app, c, user)  # type: ignore[arg-type]  # a passkey is already two factors: no TOTP prompt

    def passkey_list(self, c: Request) -> dict[str, Any]:
        session_only(c)
        return {"available": bool(self.app.public_url), "items": [{k: v for k, v in p.items() if k != "cred_id"} for p in self.db.passkeys(c.user["id"])]}

    def passkey_begin(self, c: Request) -> dict[str, Any]:
        session_only(c)
        rp_id, _ = self._rp()
        return {"challenge": self._challenge(f"reg:{c.user['id']}"), "rp": {"id": rp_id, "name": "rrm"},
                "user": {"id": webauthn.b64u(str(c.user["id"]).encode()), "name": c.user["username"], "displayName": c.user["username"]},
                "pubKeyCredParams": [{"type": "public-key", "alg": alg} for alg in webauthn.algorithms()], "timeout": 60000, "attestation": "none",
                "authenticatorSelection": {"residentKey": "required", "userVerification": "preferred"},
                "excludeCredentials": [{"type": "public-key", "id": p["cred_id"]} for p in self.db.passkeys(c.user["id"])]}

    def passkey_finish(self, c: Request) -> dict[str, Any]:
        session_only(c)
        b = c.json()
        rp_id, origin = self._rp()
        try:
            client = json.loads(webauthn.unb64u(str(b.get("clientDataJSON", ""))))
            self._take_challenge(str(client.get("challenge", "")), f"reg:{c.user['id']}")
            cred, key, count = webauthn.verify_registration(rp_id, origin, client["challenge"], b["clientDataJSON"], str(b.get("attestationObject", "")))
            self.db.passkey_add(c.user["id"], webauthn.b64u(cred), key, count, str(b.get("name", "")))
        except (webauthn.WebAuthnError, ValueError, KeyError, AttributeError) as exc:
            raise ApiError(400, f"passkey registration failed: {exc}") from None
        self.db.audit(c.user["username"], "passkey_add", str(b.get("name", ""))[:64])
        return {"ok": True}

    def passkey_delete(self, c: Request, pid: str) -> dict[str, Any]:
        session_only(c)
        if not self.db.passkey_delete(c.user["id"], int(pid)):
            raise ApiError(404, "no such passkey")
        self.db.audit(c.user["username"], "passkey_delete", pid)
        return {"ok": True}
