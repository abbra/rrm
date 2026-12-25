"""Who may call an endpoint and which projects they see.

A user has one global role, and may have a higher one on single projects. A `member` has no global access at all: only
their own account and the projects they were added to.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Callable, NamedTuple

from .db import ACCOUNT_ROLES

if TYPE_CHECKING:
    from .http import Request

# How a role on a project can stand in for the global one:
SCOPES = (
    "global",  # not at all
    "project", "outbox", "jobs",  # the first number in the path is the id of a project, or of a row that belongs to one
    "body",  # `project_id` in the JSON body names the project
    "any",  # a role on any project is enough; the handler checks each item with can()
    "filtered",  # open to every user; the handler returns only rows of the projects they see
)


class Route(NamedTuple):
    method: str
    pattern: re.Pattern[str]
    fn: Callable[..., Any]
    role: str  # the least role, or "public": no sign-in
    scope: str

    @classmethod
    def of(cls, method: str, pattern: str, fn: Callable[..., Any], role: str, scope: str) -> Route:
        if role not in ("public", *ACCOUNT_ROLES) or scope not in SCOPES:
            raise ValueError(f"{method} {pattern}: unknown role or scope")
        return cls(method, re.compile(f"^{pattern}$"), fn, role, scope)


def _reaches(have: str, need: str) -> bool:
    return ACCOUNT_ROLES.index(have) >= ACCOUNT_ROLES.index(need)


def admits(c: Request, route: Route, args: tuple[str, ...]) -> bool:
    """Whether the signed-in user may call `route`; `args` are the groups of its path."""
    if _reaches(c.user["role"], route.role) or route.scope == "filtered":
        return True
    if route.scope == "global":
        return False
    if route.scope == "any":
        return any(_reaches(r, route.role) for r in c.db.member_roles(c.user["id"]).values())
    if route.scope == "body":
        pid = c.json().get("project_id")
        return type(pid) is int and can(c, pid, route.role)
    if route.scope == "project":
        return can(c, int(args[0]), route.role)
    row = c.db.one(f"SELECT project_id FROM {route.scope} WHERE id = ?", (int(args[0]),))
    return bool(row) and can(c, row["project_id"], route.role)


def is_admin(c: Request) -> bool:
    return c.user["role"] == "admin"


def can(c: Request, project_id: int, role: str) -> bool:
    """The user's global role or their role on this project, whichever is higher, reaches `role`."""
    return _reaches(c.user["role"], role) or _reaches(c.db.member_roles(c.user["id"]).get(project_id, "member"), role)


def visible(c: Request) -> list[int] | None:
    """Ids of the projects a member may see; None: no restriction."""
    return list(c.db.member_roles(c.user["id"])) if c.user["role"] == "member" else None


def visible_rows(c: Request, col: str = "project_id") -> str:
    """SQL condition keeping the rows of projects the user may see."""
    ids = visible(c)
    return "1" if ids is None else f"{col} IN ({','.join(map(str, ids))})"


def visible_teams(c: Request) -> list[dict[str, Any]]:
    """All teams; for a member only those owning a project it sees, without the names of their other projects."""
    teams, ids = c.db.list_teams(), visible(c)
    if ids is None:
        return teams
    slugs = {p["slug"] for p in c.db.q(f"SELECT slug FROM projects WHERE {visible_rows(c, 'id')}")}
    return [{**t, "projects": seen} for t in teams if (seen := [s for s in t["projects"] if s in slugs])]
