"""OpenAPI 3.0 description generated from the route table, so it cannot drift from what the server serves.

Only what the routes themselves know is described: paths, methods, path parameters, authentication and the
least role. The notable request bodies are documented in docs/WEB_DEVELOPER_GUIDE.md.
"""

from __future__ import annotations

import re
from typing import Any, Callable

from .. import __version__

_GROUP = re.compile(r"\(([^)]*)\)")


def _param(segment_before: str, expr: str, taken: set[str]) -> tuple[str, dict[str, Any]]:
    name = (segment_before.rstrip("s") or "id") + ("_id" if expr == r"\d+" else "")
    while name in taken:
        name += "2"
    taken.add(name)
    if expr == r"\d+":
        return name, {"type": "integer"}
    if re.fullmatch(r"[\w|-]+", expr) and "|" in expr:
        return "action", {"type": "string", "enum": expr.split("|")}
    return name, {"type": "string"}


def build(routes: list[tuple[str, re.Pattern[str], Callable[..., Any], bool]],
          required_role: Callable[[str, str], str], *, title: str = "RRM web API") -> dict[str, Any]:
    paths: dict[str, dict[str, Any]] = {}
    for method, pattern, fn, auth in routes:
        raw = pattern.pattern[1:-1]  # strip ^ and $
        taken: set[str] = set()
        params: list[dict[str, Any]] = []

        def repl(m: re.Match[str]) -> str:
            before = raw[:m.start()].rstrip("/").rsplit("/", 1)[-1]
            name, schema = _param(before, m.group(1), taken)
            params.append({"name": name, "in": "path", "required": True, "schema": schema})
            return "{" + name + "}"

        path = _GROUP.sub(repl, raw).replace("\\", "")
        example = _GROUP.sub("1", raw).replace("\\", "") if params else path
        op: dict[str, Any] = {
            "summary": (getattr(fn, "__doc__", None) or "").strip().split("\n")[0] or getattr(fn, "__name__", "").replace("_", " ").strip("<>"),
            "responses": {"200": {"description": "OK"}, "default": {"description": "Error: {\"error\": message}"}},
        }
        if op["summary"] == "lambda":
            op["summary"] = ""
        if params:
            op["parameters"] = params
        if auth:
            op["security"] = [{"cookie": []}, {"bearer": []}]
        if path.startswith("/api/"):
            op["x-required-role"] = required_role(method, example) if auth else "none"
        paths.setdefault(path, {})[method.lower()] = op
    return {
        "openapi": "3.0.3",
        "info": {"title": title, "version": __version__,
                 "description": "Mutating /api calls with a session cookie need the header `X-Requested-With: rrm`; "
                                "API tokens (`Authorization: Bearer rrm_...`) do not."},
        "paths": dict(sorted(paths.items())),
        "components": {"securitySchemes": {
            "cookie": {"type": "apiKey", "in": "cookie", "name": "rrm_session"},
            "bearer": {"type": "http", "scheme": "bearer"}}},
    }
