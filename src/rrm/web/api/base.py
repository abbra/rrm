"""What the areas share: finding a project, and paged lists that show only what the user may see."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

from ..access import visible_rows
from ..http import ApiError, Request, integer

if TYPE_CHECKING:
    from ..server import App

EXPORT_MAX = 100_000


def matching(text: str, columns: tuple[str, ...]) -> tuple[list[str], list[Any]]:
    """WHERE fragment matching `text` (case-insensitive substring) in any of `columns`."""
    text = text.strip()[:200]
    if not text or not columns:
        return [], []
    like = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    return ["(" + " OR ".join(f"{col} LIKE ? ESCAPE '\\'" for col in columns) + ")"], [like] * len(columns)


class Area:
    def __init__(self, app: App) -> None:
        self.app, self.db = app, app.db

    def register(self, r: Callable[..., None]) -> None:
        """Add this area's routes with `r`, which is App.route."""
        raise NotImplementedError

    def project(self, pid: str) -> dict[str, Any]:
        p = self.db.get_project(int(pid))
        if not p:
            raise ApiError(404, "project not found")
        return p

    def page(self, table: str, where: list[str], params: list[Any], c: Request, select: str, order: str) -> dict[str, Any]:
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        limit, offset = integer(c.query.get("limit"), 25, 1, 200), integer(c.query.get("offset"), 0, 0, 10**9)
        total = self.db.q(f"SELECT COUNT(*) n FROM {table} x{clause}", params)[0]["n"]
        rows = self.db.q(f"SELECT {select} FROM {table} x{clause} ORDER BY {order} LIMIT ? OFFSET ?", [*params, limit, offset])
        return {"items": rows, "total": total}

    def filters(self, c: Request, status_ok: tuple[str, ...] = (), search: tuple[str, ...] = (),
                 status_groups: dict[str, tuple[str, ...]] | None = None) -> tuple[list[str], list[Any]]:
        where: list[str] = [visible_rows(c)]
        params: list[Any] = []
        where_q, params_q = matching(c.query.get("q", ""), search)
        where += where_q
        params += params_q
        status = c.query.get("status", "")
        if status and status != "all":
            groups = status_groups or {}
            if status_ok and status not in status_ok and status not in groups:
                raise ApiError(400, f"status must be one of {', '.join((*status_ok, *groups))}, all")
            if status in groups:
                where.append(f"x.status IN ({', '.join('?' for _ in groups[status])})")
                params.extend(groups[status])
            else:
                where.append("x.status = ?")
                params.append(status)
        if c.query.get("project_id"):
            where.append("x.project_id = ?")
            params.append(integer(c.query["project_id"], 0))
        return where, params
