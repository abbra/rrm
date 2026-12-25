"""Who may call each endpoint, compared with the reviewed table in fixtures/route_access.txt.

A difference is either a mistake or a decision: to accept it, run with RRM_UPDATE_ACCESS=1 and review the diff of the table.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from helpers import Harness, issue_payload, login_as, make_project

TABLE = Path(__file__).parent / "fixtures" / "route_access.txt"
CALLERS = ("anonymous", "member", "project-viewer", "project-approver", "project-admin", "viewer", "approver", "admin")


def test_each_route_admits_exactly_the_callers_in_the_table(web: Harness) -> None:
    mine = make_project(web)
    foreign = web.req("POST", "/api/projects", {"slug": "other", "name": "Other", "forge": "github", "repo": "acme/other"})[1]
    for n, p in enumerate((mine, foreign), 1):  # so that id 1 belongs to the callers' project and id 2 does not
        web.hook(p, "issues", issue_payload(n, "Crash", "It crashes on start", "2026-01-01T00:00:00Z"), f"d{n}")
        web.db.add_outbox(p["id"], None, "issue_triage", str(n), body="x")
    cookies = {"anonymous": "", "admin": web.cookie}
    for name in CALLERS[1:-1]:
        login_as(web, name, "member" if name.startswith("project-") else name)
        cookies[name] = web.cookie
        if name.startswith("project-"):
            web.db.set_member(mine["id"], name, name.removeprefix("project-"))

    # the checks run for real; only what they protect is replaced
    web.app.routes[:] = [(m, pat, (lambda c, *a: {"reached": True}), *rest) for m, pat, _, *rest in web.app.routes]
    rows = []
    for method, pattern, *_ in web.app.routes:
        raw = pattern.pattern[1:-1]
        numbered = r"(\d+)" in raw
        for owner, own_id in (("", "1"), (" [other project]", "2")) if numbered and raw.startswith(("/api/projects", "/api/outbox", "/api/jobs")) else (("", "1"),):
            first = re.sub(r"\(\\d\+\)", own_id, raw)
            path = re.sub(r"\(([^)|]*)[^)]*\)", lambda m: "x" if "[" in m.group(1) else m.group(1), first)
            allowed = []
            for name in CALLERS:
                web.cookie = cookies[name]
                body = {"project_id": mine["id"]} if path == "/api/bugzilla/products" else {}
                status, _ = web.req(method, path, body if method != "GET" else None)
                assert status in (200, 401, 403), (method, path, name, status)
                if status == 200:
                    allowed.append(name)
            who = {len(CALLERS): "everyone", len(CALLERS) - 1: "signed in"}.get(len(allowed), " ".join(allowed))
            rows.append(f"{method} {raw}{owner}: {who}")
    text = "\n".join(sorted(rows)) + "\n"
    if os.environ.get("RRM_UPDATE_ACCESS"):
        TABLE.write_text(text)
    assert text == TABLE.read_text()
