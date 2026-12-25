"""SCIM 2.0 (RFC 7643/7644) user provisioning, so an identity provider creates, updates and deactivates accounts.

Only accounts that SCIM created are visible to it; existing local, LDAP and OIDC accounts are never touched.
Provisioned accounts have no usable password and are adopted at the first OIDC/LDAP sign-in with the same user name.

# shortcut: Users only (no Groups; the role comes from `roles[0].value` or the default role), filter `userName eq "x"` only,
# PATCH supports replace/add of active, userName and roles. Add Groups if an IdP insists on them."""
from __future__ import annotations

import re
from typing import Any

from . import accounts
from .db import ACCOUNT_ROLES, WebDB

USER = "urn:ietf:params:scim:schemas:core:2.0:User"
LIST = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
ERROR = "urn:ietf:params:scim:api:messages:2.0:Error"
PATCH = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
CONFIG = "urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"
_FILTER = re.compile(r'^\s*userName\s+eq\s+"([^"]*)"\s*$', re.I)


class ScimError(Exception):
    def __init__(self, status: int, detail: str, scim_type: str = "") -> None:
        super().__init__(detail)
        self.status, self.detail, self.scim_type = status, detail, scim_type


def error_body(status: int, detail: str, scim_type: str = "") -> dict[str, Any]:
    body = {"schemas": [ERROR], "status": str(status), "detail": detail}
    return {**body, "scimType": scim_type} if scim_type else body


def render(u: dict[str, Any], base: str) -> dict[str, Any]:
    out = {"schemas": [USER], "id": str(u["id"]), "userName": u["username"], "active": bool(u["active"]),
           "roles": [{"value": u["role"], "primary": True}],
           "meta": {"resourceType": "User", "created": u["created_at"], "location": f"{base}/scim/v2/Users/{u['id']}"}}
    if u["external_id"]:
        out["externalId"] = u["external_id"]
    return out


def _role(body: dict[str, Any], default: str) -> str:
    roles = body.get("roles") or []
    value = (roles[0].get("value") if roles and isinstance(roles[0], dict) else None) or default
    if value not in ACCOUNT_ROLES:
        raise ScimError(400, f"role must be one of {', '.join(ACCOUNT_ROLES)}", "invalidValue")
    return value


def _active(value: Any) -> bool:
    if isinstance(value, str):
        return value.lower() == "true"
    return bool(value)


class Users:
    def __init__(self, db: WebDB, default_role: str = "member") -> None:
        self.db, self.default_role = db, default_role

    def _get(self, uid: str) -> dict[str, Any]:
        row = self.db.one("SELECT * FROM users WHERE id = ? AND provisioned = 1", (uid,)) if uid.isdigit() else None
        if not row:
            raise ScimError(404, "no such user")
        return row

    def get(self, uid: str, base: str) -> dict[str, Any]:
        return render(self._get(uid), base)

    def list(self, query: dict[str, str], base: str) -> dict[str, Any]:
        where, args = "provisioned = 1", ()
        if query.get("filter"):
            m = _FILTER.match(query["filter"])
            if not m:
                raise ScimError(400, 'only filter=userName eq "..." is supported', "invalidFilter")
            where, args = where + " AND username = ?", (m.group(1).lower(),)
        rows = self.db.q(f"SELECT * FROM users WHERE {where} ORDER BY id", args)
        start = max(1, int(query.get("startIndex", "1") or 1)) if str(query.get("startIndex", "1")).isdigit() else 1
        count = min(200, int(query["count"])) if str(query.get("count", "")).isdigit() else 100
        page = rows[start - 1:start - 1 + count]
        return {"schemas": [LIST], "totalResults": len(rows), "startIndex": start, "itemsPerPage": len(page),
                "Resources": [render(r, base) for r in page]}

    def create(self, body: dict[str, Any], base: str) -> dict[str, Any]:
        name = str(body.get("userName", "")).strip().lower()
        if not name or len(name) > 64:
            raise ScimError(400, "userName must be 1-64 characters", "invalidValue")
        role = _role(body, self.default_role)
        try:
            uid = accounts.provision(self.db, name, role, active=_active(body.get("active", True)), external_id=str(body.get("externalId", "")))
        except accounts.NameTaken as exc:
            raise ScimError(409, str(exc), "uniqueness") from None
        self.db.audit("scim", "scim_user_created", f"{name} ({role})")
        return render(self._get(str(uid)), base)

    def _apply(self, u: dict[str, Any], *, name: str | None, role: str | None, active: bool | None, external: str | None) -> None:
        """All changes of one request, or none of them."""
        try:
            with self.db.tx():
                account: accounts.Account = accounts.load(self.db, u["id"])
                if name is not None and name != u["username"]:
                    account = account.rename(name)
                if role is not None and role != u["role"]:
                    account = account.set_role(role)
                if external is not None:
                    account = account.set_external_id(external)
                if active is True and isinstance(account, accounts.Deactivated):
                    account.activate()
                    self.db.audit("scim", "scim_user_activated", u["username"])
                elif active is False and isinstance(account, accounts.Active):
                    account.deactivate()
                    self.db.audit("scim", "scim_user_deactivated", u["username"])
        except accounts.NameTaken as exc:
            raise ScimError(409, str(exc), "uniqueness") from None
        except ValueError as exc:
            raise ScimError(400, str(exc), "mutability") from None

    def replace(self, uid: str, body: dict[str, Any], base: str) -> dict[str, Any]:
        u = self._get(uid)
        self._apply(u, name=str(body.get("userName", u["username"])).strip().lower(), role=_role(body, u["role"]),
                    active=_active(body["active"]) if "active" in body else True, external=str(body.get("externalId", "")))
        return self.get(uid, base)

    def patch(self, uid: str, body: dict[str, Any], base: str) -> dict[str, Any]:
        u = self._get(uid)
        if PATCH not in (body.get("schemas") or []):
            raise ScimError(400, "not a PatchOp request", "invalidSyntax")
        change: dict[str, Any] = {}
        for op in body.get("Operations") or []:
            kind = str(op.get("op", "")).lower()
            path, value = str(op.get("path", "")), op.get("value")
            if kind not in ("replace", "add"):
                raise ScimError(400, "only replace and add are supported", "invalidSyntax")
            pairs = value.items() if not path and isinstance(value, dict) else [(path, value)]
            for k, v in pairs:
                if k in ("active", "userName", "externalId"):
                    change[k] = v
                elif k == "roles":
                    change[k] = v if isinstance(v, list) else [v]
                else:
                    raise ScimError(400, f"cannot modify {k!r}", "mutability")
        self._apply(u, name=str(change["userName"]).strip().lower() if "userName" in change else None,
                    role=_role(change, u["role"]) if "roles" in change else None,
                    active=_active(change["active"]) if "active" in change else None,
                    external=str(change["externalId"]) if "externalId" in change else None)
        return self.get(uid, base)

    def delete(self, uid: str) -> None:
        u = self._get(uid)
        try:
            accounts.load(self.db, u["id"]).delete()
        except ValueError as exc:
            raise ScimError(400, str(exc), "mutability") from None
        self.db.audit("scim", "scim_user_deleted", u["username"])


def service_provider_config() -> dict[str, Any]:
    return {"schemas": [CONFIG], "patch": {"supported": True}, "bulk": {"supported": False}, "filter": {"supported": True, "maxResults": 200},
            "changePassword": {"supported": False}, "sort": {"supported": False}, "etag": {"supported": False},
            "authenticationSchemes": [{"type": "oauthbearertoken", "name": "Bearer token", "description": "Static bearer token"}]}
