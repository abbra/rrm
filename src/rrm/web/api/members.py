"""Who works on a project: members, invitations and teams."""

from __future__ import annotations

from typing import Any, Callable
from urllib.parse import unquote

from .. import accounts
from ..access import visible_teams
from ..db import ROLES
from ..http import ApiError, Request
from .auth import login_response, session_only
from .base import Area


class Members(Area):
    def register(self, r: Callable[..., None]) -> None:
        r("GET", r"/api/projects/(\d+)/members", lambda c, pid: {"items": self.db.members(self.project(pid)["id"]), "roles": list(ROLES)}, role="viewer", scope="project")
        r("PUT", r"/api/projects/(\d+)/members", self.member_set, role="admin", scope="project")
        r("GET", r"/api/projects/(\d+)/invites", self.invite_list, role="admin", scope="project")
        r("POST", r"/api/projects/(\d+)/invites", self.invite_create, role="admin", scope="project")
        r("DELETE", r"/api/projects/(\d+)/invites/(\d+)", self.invite_revoke, role="admin", scope="project")
        r("POST", "/api/invite", self.invite_info, role="public")
        r("POST", "/api/invite/accept", self.invite_accept, role="public")
        r("POST", "/api/invite/join", self.invite_join, role="member")
        r("GET", "/api/teams", lambda c: {"items": visible_teams(c), "roles": list(ROLES)}, role="viewer", scope="filtered")
        r("POST", "/api/teams", lambda c: self._team_write(c, None), role="admin")
        r("PUT", r"/api/teams/(\d+)", lambda c, tid: self._team_write(c, int(tid)), role="admin")
        r("DELETE", r"/api/teams/(\d+)", self.team_delete, role="admin")
        r("PUT", r"/api/teams/(\d+)/members", self.team_member_set, role="admin")
        r("DELETE", r"/api/teams/(\d+)/members/([^/]+)", self.team_member_remove, role="admin")
        r("DELETE", r"/api/projects/(\d+)/members/([^/]+)", self.member_remove, role="admin", scope="project")

    def member_set(self, c: Request, pid: str) -> dict[str, Any]:
        p, b = self.project(pid), c.json()
        try:
            self.db.set_member(p["id"], str(b.get("username", "")), str(b.get("role", "")))
        except LookupError:
            raise ApiError(404, "no such user") from None
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "member_set", f"{p['slug']} {b['username']} {b['role']}")
        return {"items": self.db.members(p["id"])}

    def member_remove(self, c: Request, pid: str, username: str) -> dict[str, Any]:
        p = self.project(pid)
        if not self.db.remove_member(p["id"], unquote(username)):
            raise ApiError(404, "not a member")
        self.db.audit(c.user["username"], "member_remove", f"{p['slug']} {username}")
        return {"items": self.db.members(p["id"])}

    def invite_list(self, c: Request, pid: str) -> dict[str, Any]:
        return {"items": accounts.invites(self.db, self.project(pid)["id"]), "roles": list(ROLES)}

    def invite_create(self, c: Request, pid: str) -> dict[str, Any]:
        """{"role", "max_uses"?: 1, "days"?: 7}: a sign-up invitation for this project. The token is shown once."""
        p, b = self.project(pid), c.json()
        role, uses, days = b.get("role"), b.get("max_uses", 1), b.get("days", 7)
        try:
            token = accounts.create_invite(self.db, p["id"], c.user["id"], role, uses, days)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "invite_create", f"{p['slug']} {role} uses={uses} days={days}")
        return {"token": token, **self.invite_list(c, pid)}

    def invite_revoke(self, c: Request, pid: str, iid: str) -> dict[str, Any]:
        p = self.project(pid)
        if not accounts.revoke_invite(self.db, p["id"], int(iid)):
            raise ApiError(404, "no such invitation")
        self.db.audit(c.user["username"], "invite_revoke", f"{p['slug']} #{iid}")
        return self.invite_list(c, pid)

    def _audit_invite(self, c: Request, who: str, action: str, invite: dict[str, Any]) -> None:
        slug = self.project(str(invite["project_id"]))["slug"]
        self.db.audit(who, action, f"{slug} {invite['role']} #{invite['id']} from {invite['creator']} ({c.ip})")

    def invite_info(self, c: Request) -> dict[str, Any]:
        """{"token"}: the project and role an invitation gives. The token travels in the body, so it stays out of access logs."""
        invite = accounts.find_invite(self.db, str(c.json().get("token", ""))).row
        return {"project": invite["project"], "role": invite["role"]}

    def invite_accept(self, c: Request) -> dict[str, Any]:
        """{"token", "username", "password"}: create the account, give it the project role and sign it in."""
        b = c.json()
        invite = accounts.find_invite(self.db, str(b.get("token", "")))
        name = str(b.get("username", "")).strip()
        try:
            uid = invite.accept(name, str(b.get("password", "")))
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self._audit_invite(c, name, "invite_accept", invite.row)
        return login_response(self.app, c, {"id": uid, "username": name})

    def invite_join(self, c: Request) -> dict[str, Any]:
        """{"token"}: give the signed-in account the invitation's project role."""
        session_only(c)
        invite = accounts.find_invite(self.db, str(c.json().get("token", "")))
        try:
            invite.join(c.user["id"])
        except ValueError as exc:
            raise ApiError(409, str(exc)) from None
        self._audit_invite(c, c.user["username"], "invite_join", invite.row)
        return {"ok": True}

    def _team_write(self, c: Request, tid: int | None) -> dict[str, Any]:
        try:
            new_id = self.db.save_team(c.json(), tid)
        except LookupError:
            raise ApiError(404, "no such team") from None
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "team_update" if tid else "team_create", str(new_id))
        return next(t for t in self.db.list_teams() if t["id"] == new_id)

    def team_delete(self, c: Request, tid: str) -> dict[str, Any]:
        if not self.db.delete_team(int(tid)):
            raise ApiError(404, "no such team")
        self.db.audit(c.user["username"], "team_delete", tid)
        return {"ok": True}

    def team_member_set(self, c: Request, tid: str) -> dict[str, Any]:
        b = c.json()
        if not any(t["id"] == int(tid) for t in self.db.list_teams()):
            raise ApiError(404, "no such team")
        try:
            self.db.set_team_member(int(tid), str(b.get("username", "")), str(b.get("role", "")))
        except LookupError:
            raise ApiError(404, "no such user") from None
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "team_member_set", f"{tid} {b['username']} {b['role']}")
        return next(t for t in self.db.list_teams() if t["id"] == int(tid))

    def team_member_remove(self, c: Request, tid: str, username: str) -> dict[str, Any]:
        if not self.db.remove_team_member(int(tid), unquote(username)):
            raise ApiError(404, "not a member")
        self.db.audit(c.user["username"], "team_member_remove", f"{tid} {username}")
        return next(t for t in self.db.list_teams() if t["id"] == int(tid))
