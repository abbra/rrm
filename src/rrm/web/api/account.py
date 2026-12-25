"""What users manage for themselves: password, second factor, tokens, sessions and saved filters."""

from __future__ import annotations

import json
from typing import Any, Callable

from .. import accounts, totp
from ..db import now_iso
from ..http import ApiError, Request
from .auth import login_response, session_only
from .base import Area


class Account(Area):
    def register(self, r: Callable[..., None]) -> None:
        r("GET", "/api/me/filters", self.filter_list, role="member")
        r("POST", "/api/me/filters", self.filter_save, role="member")
        r("DELETE", r"/api/me/filters/(\d+)", self.filter_delete, role="member")
        r("GET", "/api/me/totp", self.totp_status, role="member")
        r("POST", "/api/me/totp/setup", self.totp_setup, role="member")
        r("POST", "/api/me/totp/enable", self.totp_enable, role="member")
        r("POST", "/api/me/totp/disable", self.totp_disable, role="member")
        r("POST", "/api/me/totp/recovery-codes", self.totp_recovery, role="member")
        r("GET", "/api/me/tokens", self.tokens_list, role="member")
        r("POST", "/api/me/tokens", self.token_create, role="member")
        r("GET", "/api/me/sessions", self.sessions_list, role="member")
        r("POST", "/api/me/sessions/revoke-others", self.sessions_revoke_others, role="member")
        r("DELETE", r"/api/me/sessions/(\d+)", self.session_revoke, role="member")
        r("DELETE", r"/api/me/tokens/(\d+)", self.token_delete, role="member")
        r("POST", "/api/password", self.password, role="member")

    def password(self, c: Request) -> dict[str, Any]:
        b = c.json()
        if not self.db.check_login(c.user["username"], str(b.get("current", ""))):
            raise ApiError(403, "current password is wrong")
        try:
            accounts.load(self.db, c.user["id"], accounts.Active).set_password(str(b.get("new", "")))
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "password_change")
        return login_response(self.app, c, c.user)  # set_password revoked all sessions, including this one

    def totp_status(self, c: Request) -> dict[str, Any]:
        session_only(c)
        return {"enabled": bool(c.user["totp_secret"]), "recovery_left": accounts.two_factor(self.db, c.user).recovery_left()}

    def totp_setup(self, c: Request) -> dict[str, Any]:
        session_only(c)
        factor = accounts.two_factor(self.db, c.user)
        if not isinstance(factor, accounts.Off):
            raise ApiError(409, "two-factor authentication is already enabled")
        _, secret = factor.begin()
        return {"secret": secret, "uri": totp.uri(secret, c.user["username"])}

    def totp_enable(self, c: Request) -> dict[str, Any]:
        session_only(c)
        factor = accounts.two_factor(self.db, c.user)
        codes = factor.finish(str(c.json().get("code", ""))) if isinstance(factor, accounts.Enrolling) else None
        if not codes:
            raise ApiError(400, "code does not match; check the authenticator and the clock")
        self.db.audit(c.user["username"], "totp_enable")
        return {"ok": True, "recovery_codes": codes}  # shown once

    def totp_recovery(self, c: Request) -> dict[str, Any]:
        session_only(c)
        factor = accounts.two_factor(self.db, c.user)
        if not isinstance(factor, accounts.On):
            raise ApiError(409, "two-factor authentication is not enabled")
        if not self.db.check_login(c.user["username"], str(c.json().get("password", ""))):
            raise ApiError(403, "password is wrong")
        codes = factor.new_recovery_codes()
        self.db.audit(c.user["username"], "recovery_codes_regenerated")
        return {"recovery_codes": codes}

    def totp_disable(self, c: Request) -> dict[str, Any]:
        session_only(c)
        if not self.db.check_login(c.user["username"], str(c.json().get("password", ""))):
            raise ApiError(403, "password is wrong")
        accounts.two_factor(self.db, c.user).disable()
        self.db.audit(c.user["username"], "totp_disable")
        return {"ok": True}

    def tokens_list(self, c: Request) -> dict[str, Any]:
        session_only(c)
        return {"items": self.db.list_api_tokens(c.user["id"])}

    def token_create(self, c: Request) -> dict[str, Any]:
        session_only(c)
        name = str(c.json().get("name", "")).strip()
        if not name:
            raise ApiError(400, "name is required")
        tid, token = self.db.create_api_token(c.user["id"], name)
        self.db.audit(c.user["username"], "token_create", name)
        return {"id": tid, "name": name, "token": token}  # shown once; only its hash is stored

    def token_delete(self, c: Request, tid: str) -> dict[str, Any]:
        session_only(c)
        if not self.db.delete_api_token(c.user["id"], int(tid)):
            raise ApiError(404, "token not found")
        self.db.audit(c.user["username"], "token_delete", tid)
        return {"ok": True}

    def sessions_list(self, c: Request) -> dict[str, Any]:
        session_only(c)
        return {"items": self.db.list_sessions(c.user["id"], c.cookie_token)}

    def sessions_revoke_others(self, c: Request) -> dict[str, Any]:
        session_only(c)
        n = self.db.revoke_other_sessions(c.user["id"], c.cookie_token)
        self.db.audit(c.user["username"], "sessions_revoke_others", str(n))
        return {"revoked": n}

    def session_revoke(self, c: Request, sid: str) -> dict[str, Any]:
        session_only(c)
        if not self.db.revoke_session(c.user["id"], int(sid)):
            raise ApiError(404, "session not found")
        self.db.audit(c.user["username"], "session_revoke", sid)
        return {"ok": True}

    FILTER_KEYS = ("status", "project", "q", "assignee", "recent")
    def filter_list(self, c: Request) -> dict[str, Any]:
        return {"items": [{"id": r["id"], "name": r["name"], "filter": json.loads(r["filter_json"])}
                          for r in self.db.q("SELECT id, name, filter_json FROM saved_filters WHERE user_id = ? ORDER BY name", (c.user["id"],))]}

    def filter_save(self, c: Request) -> dict[str, Any]:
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

    def filter_delete(self, c: Request, fid: str) -> dict[str, Any]:
        if not self.db.x("DELETE FROM saved_filters WHERE id = ? AND user_id = ?", (int(fid), c.user["id"])).rowcount:
            raise ApiError(404, "no such filter")
        return self.filter_list(c)
