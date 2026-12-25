"""Project settings, and what can be done with one project."""

from __future__ import annotations

import hashlib
import json
import shutil
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from ... import urlguard
from ...forges import BugzillaForgeAdapter, ForgeUnsupported
from ...storage.sync import StoreBundle
from ...topics import TopicClassifier
from .. import jobs, releasenotes
from ..access import can, is_admin, visible_rows, visible_teams
from ..backtest import backtest
from ..budget import cost as budget_cost
from ..budget import priced as budget_priced
from ..erase import erase_in_memory, erase_in_web
from ..http import ApiError, Request, Text, integer
from ..policy import DEFAULT_POLICY, normalize_policy
from ..projects import host_guarded, same_forge, validate_bugzilla_host
from ..tuning import tune
from ..worker import issue_adapter, issue_view, project_adapter, project_config
from .base import Area


def _bugzilla_products(adapter: BugzillaForgeAdapter) -> list[str]:
    try:
        validate_bugzilla_host(adapter.host)
    except ValueError as exc:
        raise ApiError(400, str(exc)) from None
    try:
        return adapter.bugzilla_products()
    except RuntimeError as exc:
        raise ApiError(502, str(exc)) from None


class Projects(Area):
    def register(self, r: Callable[..., None]) -> None:
        r("GET", "/api/projects", lambda c: {"items": [self.project_public(p, reveal=can(c, p["id"], "admin")) for p in self.db.list_projects() if can(c, p["id"], "viewer")]}, role="viewer", scope="filtered")
        r("POST", "/api/projects", self.project_create, role="admin")
        r("POST", "/api/bugzilla/products", self.bugzilla_products, role="admin", scope="body")
        r("POST", "/api/projects/import", self.project_import, role="admin")
        r("GET", r"/api/projects/(\d+)/export", self.project_export, role="viewer", scope="project")
        r("POST", r"/api/projects/(\d+)/erase", self.project_erase, role="admin", scope="project")
        r("POST", r"/api/projects/(\d+)/webhook", self.project_register_webhook, role="admin", scope="project")
        r("GET", r"/api/projects/(\d+)", self.project_get, role="viewer", scope="project")
        r("PUT", r"/api/projects/(\d+)", self.project_update, role="admin", scope="project")
        r("DELETE", r"/api/projects/(\d+)", self.project_delete, role="admin")
        r("POST", r"/api/projects/(\d+)/test", self.project_test, role="admin", scope="project")
        r("POST", r"/api/projects/(\d+)/sync", self.project_sync, role="admin", scope="project")
        r("POST", r"/api/projects/(\d+)/poll", self.project_poll, role="admin", scope="project")
        r("POST", r"/api/projects/(\d+)/enqueue", self.project_enqueue, role="admin", scope="project")
        r("GET", r"/api/projects/(\d+)/memory", self.project_memory, role="viewer", scope="project")
        r("GET", r"/api/projects/(\d+)/threshold", self.project_threshold, role="viewer", scope="project")
        r("GET", r"/api/projects/(\d+)/release-notes", self.project_release_notes, role="viewer", scope="project")
        r("POST", r"/api/projects/(\d+)/backtest", self.project_backtest, role="admin", scope="project")
        r("GET", r"/api/projects/(\d+)/usage", self.project_usage, role="viewer", scope="project")
        r("GET", "/api/policy/defaults", lambda c: DEFAULT_POLICY, role="viewer")

    def project_public(self, p: dict[str, Any], *, counts: bool = True, reveal: bool = True) -> dict[str, Any]:
        llm = p["llm"]
        out = {k: p[k] for k in ("id", "slug", "name", "forge", "repo", "host", "enabled", "bot_login",
                                 "webhook_secret", "policy", "created_at", "team_id")}
        tr = p.get("tracker")
        out["tracker"] = {**{k: tr[k] for k in ("forge", "repo", "host")}, "has_token": bool(tr["token"])} if tr else None
        if p["refs"]["webhook_secret"].startswith(("env:", "file:")):
            out["webhook_secret"] = p["refs"]["webhook_secret"]  # show the reference so saving the form keeps it
        if not reveal:
            out["webhook_secret"] = ""  # only admins may read it
        app = llm.get("github_app")
        out.update(has_token=bool(p["token"]),
                   github_app={"app_id": app["app_id"], "installation_id": app["installation_id"]} if app else None, webhook_path=f"/hooks/{p['slug']}",
                   llm={"provider": llm["provider"], "model": llm["model"], "base_url": llm["base_url"],
                        "has_api_key": bool(llm.get("api_key")), "base_url_locked": bool(llm["base_url"]) and not llm.get("guarded")})
        if counts:
            out["counts"] = self.db.project_counts(p["id"])
        return out

    def project_get(self, c: Request, pid: str) -> dict[str, Any]:
        out = self.project_public(self.project(pid), reveal=can(c, int(pid), "admin"))
        out["worker_running"] = self.app.worker is not None and any(t.is_alive() for t in self.app.worker._threads)
        return out

    def _write_project(self, c: Request, pid: int | None) -> dict[str, Any]:
        data = c.json()
        if not is_admin(c):
            old = self.project(str(pid))
            for slot, key in ((data, "token"), (data.get("tracker") or {}, "token"), (data.get("llm") or {}, "api_key"), (data, "webhook_secret")):
                v = str(slot.get(key, ""))
                # the settings form sends a stored webhook secret reference back unchanged
                if v.startswith(("env:", "file:")) and not (key == "webhook_secret" and v == old["refs"][key]):
                    raise ApiError(403, "only a global admin can set a server-side secret reference")
            self._check_new_address(data, old)
            if c.user["role"] == "member":
                self._check_member_reach(c, data, old)
        try:
            new_id = self.db.save_project(data, pid, restricted=not is_admin(c))
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        p = self.db.get_project(new_id)
        self.db.audit(c.user["username"], "project_update" if pid else "project_create", p["slug"])
        return self.project_public(p)

    def project_create(self, c: Request) -> dict[str, Any]:
        return self._write_project(c, None)

    def project_update(self, c: Request, pid: str) -> dict[str, Any]:
        self.project(pid)
        return self._write_project(c, int(pid))

    def project_delete(self, c: Request, pid: str) -> dict[str, Any]:
        p = self.project(pid)
        self.db.delete_project(p["id"])
        shutil.rmtree(self.app.root / "projects" / p["slug"], ignore_errors=True)
        self.db.audit(c.user["username"], "project_delete", p["slug"])
        return {"ok": True}

    def _check_new_address(self, data: dict[str, Any], old: dict[str, Any]) -> None:
        """A project admin who points the project at another server must bring the credentials for it: the stored ones,
        and those in this server's environment that an empty token falls back to, would be sent there."""
        def known(forge: Any, host: Any) -> bool:
            name = str(forge).lower()
            return any(same_forge(s, "forgejo" if name == "gitea" else name, str(host).strip()) for s in (old, old["tracker"]) if s)

        def given(slot: dict[str, Any], key: str) -> bool:
            return bool(str(slot.get(key) or "").strip())

        tracker, llm, app = data.get("tracker") or {}, data.get("llm") or {}, data.get("github_app")
        forge, host = data.get("forge", old["forge"]), data.get("host", old["host"])
        for h in (host, tracker.get("host")):
            self._check_public(h, old)
        if not known(forge, host) and not given(data, "token") or tracker.get("forge") and not known(tracker["forge"], tracker.get("host", "")) and not given(tracker, "token"):
            raise ApiError(403, "enter a token for the new server; only a global admin can change the server without one")
        # the app belongs to the project's own forge: an address the tracker already uses is new to it
        if old["llm"].get("github_app") and not same_forge(old, str(forge).lower(), str(host).strip()) and not (app == {} or app and given(app, "private_key")):
            raise ApiError(403, "enter the GitHub App private key again, or remove the app, to change the server")
        provider, url = (str(llm.get(k, old["llm"][k])).strip() for k in ("provider", "base_url"))
        preset = any((provider, url.rstrip("/")) == (p["llm"]["provider"], p["llm"]["base_url"].rstrip("/")) for p in self.db.list_presets())
        if url and not preset and (provider, url) != (old["llm"]["provider"], old["llm"]["base_url"]) and provider in ("openai", "anthropic") and not given(llm, "api_key"):
            raise ApiError(403, "enter an API key for the new model address; only a global admin can change it without one")

    def _check_public(self, host: Any, p: dict[str, Any]) -> None:
        """A project admin may not add a server on a private network; those the project already uses stay usable."""
        host = str(host or "").strip()
        if not host or host.rstrip("/") in [s["host"].rstrip("/") for s in (p, p["tracker"]) if s]:
            return
        try:
            urlguard.check(host if host.startswith(("http://", "https://")) else f"https://{host}", private=False)
        except ValueError as exc:
            raise ApiError(403, f"{exc}. Only a global admin can use this server address") from None

    def _check_member_reach(self, c: Request, data: dict[str, Any], old: dict[str, Any]) -> None:
        """Settings that name another project or a team must not lead a member out of the projects it sees."""
        try:
            slugs = set(normalize_policy(data.get("policy"))["cross_project_duplicates"])
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        slugs -= set(old["policy"]["cross_project_duplicates"])
        slugs -= {p["slug"] for p in self.db.q(f"SELECT slug FROM projects WHERE {visible_rows(c, 'id')}")}
        if slugs:
            raise ApiError(403, f"you have no access to the project(s) {', '.join(sorted(slugs))}")
        team = data.get("team_id")
        if team and team != old["team_id"] and team not in [t["id"] for t in visible_teams(c)]:
            raise ApiError(403, "you have no access to this team")

    def bugzilla_products(self, c: Request) -> dict[str, Any]:
        b = c.json()
        host, token = b.get("host", ""), b.get("token", "")
        pid, tracker = b.get("project_id"), b.get("tracker", False)
        if not isinstance(host, str) or not isinstance(token, str) or not isinstance(tracker, bool):
            raise ApiError(400, "expected a Bugzilla URL, an optional API key and a boolean tracker flag")
        host, token = host.strip(), token.strip()
        if token.startswith(("env:", "file:")):
            raise ApiError(400, "save the token reference before loading products")
        if pid is not None:
            if not isinstance(pid, int) or isinstance(pid, bool) or not 0 < pid < 2**63:
                raise ApiError(400, "project_id must be a positive integer")
            p = self.project(str(pid))
            if not is_admin(c):
                self._check_public(host, p)
            slot = p["tracker"] if tracker else p
            if not token and slot and same_forge(slot, "bugzilla", host):
                token = slot["token"]
        adapter = BugzillaForgeAdapter(host=host, token=token, use_cli=False)
        adapter.private = False if pid is not None and host_guarded(p, host, not is_admin(c)) else None
        return {"products": _bugzilla_products(adapter)}

    def project_test(self, c: Request, pid: str) -> dict[str, Any]:
        p = self.project(pid)
        tv = issue_view(p)
        try:
            if p["forge"] in ("gerrit", "azure") and not p["tracker"]:  # review-only forges: check the change/PR listing instead
                n = len(project_adapter(p).list_open_prs(1))
                return {"ok": True, "message": f"Connected to {p['forge']}:{p['repo']} ({n} sample open review fetched)"}
            if tv["forge"] == "bugzilla":
                bz = BugzillaForgeAdapter(host=tv["host"], repo=tv["repo"], token=tv["token"], use_cli=False)
                bz.private = False if tv["host_guarded"] else None
                if tv["repo"] not in _bugzilla_products(bz):
                    return {"ok": False, "message": f"Bugzilla product '{tv['repo']}' is not available. Choose a product from the server."}
                items = bz.fetch_issues(TopicClassifier(), state="open", limit=1)
            else:
                items = issue_adapter(p).fetch_issues(TopicClassifier(), state="open", limit=1)
        except ApiError as exc:
            return {"ok": False, "message": exc.message}
        except ForgeUnsupported as exc:  # reachable and authenticated; only the issue API is gone
            return {"ok": True, "message": f"Connected to {tv['forge']}:{tv['repo']}, but {exc}"}
        except Exception as exc:
            if tv["forge"] == "bugzilla":
                return {"ok": False, "message": "Could not read bugs from Bugzilla. Check the server URL and API key."}
            return {"ok": False, "message": f"{type(exc).__name__}: {exc}"}
        return {"ok": True, "message": f"Connected to {tv['forge']}:{tv['repo']} ({len(items)} sample issue fetched)"}

    def project_register_webhook(self, c: Request, pid: str) -> dict[str, Any]:
        """Create or update the forge-side webhook that points at this server (needs --public-url and a token)."""
        p = self.project(pid)
        if not self.app.public_url:
            raise ApiError(400, "start the server with --public-url so the forge knows where to deliver")
        tracker = bool(c.query.get("tracker")) and bool(p["tracker"])  # ?tracker=1: the issue forge's hook of a split project
        v = issue_view(p) if tracker else p
        if not (v["token"] or v["llm"].get("github_app")):
            raise ApiError(400, "the project has no forge token or GitHub App")
        try:
            res = project_adapter(v).register_webhook(f"{self.app.public_url}/hooks/{p['slug']}{'/issues' if tracker else ''}", p["webhook_secret"])
        except Exception as exc:  # report forge/permission problems to the admin verbatim
            raise ApiError(502, f"{type(exc).__name__}: {exc}") from None
        self.db.audit(c.user["username"], "webhook_register", f"{p['slug']} {'created' if res['created'] else 'updated'}")
        return res

    def project_sync(self, c: Request, pid: str) -> dict[str, Any]:
        p = self.project(pid)
        self.db.audit(c.user["username"], "project_sync", p["slug"])
        return {"job_id": jobs.enqueue(self.db, p["id"], "sync_issues")}

    def project_poll(self, c: Request, pid: str) -> dict[str, Any]:
        p = self.project(pid)
        self.db.audit(c.user["username"], "project_poll", p["slug"])
        return {"job_id": jobs.enqueue(self.db, p["id"], "poll_project")}

    def project_enqueue(self, c: Request, pid: str) -> dict[str, Any]:
        p, b = self.project(pid), c.json()
        kind, ref = str(b.get("kind", "")), str(b.get("ref", "")).strip().lstrip("#")
        if kind not in ("review_pr", "triage_issue") or not ref.isdigit():
            raise ApiError(400, "kind must be review_pr|triage_issue and ref a number")
        self.db.audit(c.user["username"], "enqueue", f"{p['slug']} {kind} #{ref}")
        return {"job_id": jobs.enqueue(self.db, p["id"], kind, ref)}

    def project_erase(self, c: Request, pid: str) -> dict[str, Any]:
        """{"identifier": login|name|email, "delete_content"?: bool}. Audited by hash, never by the identifier."""
        p, b = self.project(pid), c.json()
        ident = str(b.get("identifier", "")).strip()
        if len(ident) < 3:
            raise ApiError(400, "identifier must be at least 3 characters")
        with StoreBundle(project_config(self.app.root, p)) as bundle:
            memory = erase_in_memory(bundle, ident, bool(b.get("delete_content")))
        web = erase_in_web(self.db, p["id"], ident)
        self.db.audit(c.user["username"], "contributor_erase",
                      f"{p['slug']} sha256:{hashlib.sha256(ident.lower().encode()).hexdigest()[:12]}")
        return {"memory": memory, "web": web}

    EXPORT_FORMAT = "rrm-project/1"
    def project_export(self, c: Request, pid: str) -> Text:
        """Settings without credentials: no forge token, LLM key or webhook secret."""
        p = self.project(pid)
        doc = {"format": self.EXPORT_FORMAT, **{k: p[k] for k in ("slug", "name", "forge", "repo", "host", "bot_login", "enabled")},
               "llm": {k: p["llm"][k] for k in ("provider", "model", "base_url")}, "policy": p["policy"]}
        self.db.audit(c.user["username"], "project_export", p["slug"])
        return Text(json.dumps(doc, indent=2) + "\n", "application/json", f"{p['slug']}.rrm.json")

    def project_import(self, c: Request) -> dict[str, Any]:
        """{"settings": <exported document>, "project_id"?, "slug"?}: create a project from it, or with project_id
        replace that project's name, LLM choice, bot login and policy (its repo, forge and credentials stay)."""
        b = c.json()
        doc = b.get("settings")
        if not isinstance(doc, dict) or doc.get("format") != self.EXPORT_FORMAT:
            raise ApiError(400, f"settings must be an exported document with format {self.EXPORT_FORMAT!r}")
        if b.get("project_id") is not None:
            p = self.project(str(b["project_id"]))
            data = {k: doc[k] for k in ("name", "bot_login", "enabled", "llm", "policy") if k in doc}
            data["policy"] = {**DEFAULT_POLICY, **(data.get("policy") or {})}  # a document replaces, it does not merge
        else:
            data = {k: v for k, v in doc.items() if k != "format"}
            data["slug"] = b.get("slug") or doc.get("slug")
            p = None
        try:
            new_id = self.db.save_project(data, p["id"] if p else None)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        out = self.db.get_project(new_id)
        self.db.audit(c.user["username"], "project_import", f"{out['slug']} ({'updated' if p else 'created'})")
        return self.project_public(out)

    def project_usage(self, c: Request, pid: str) -> dict[str, Any]:
        p = self.project(pid)
        pol = p["policy"]
        history = self.db.q("SELECT day, calls, tokens_in, tokens_out FROM llm_usage WHERE project_id=? ORDER BY day DESC LIMIT 30", (p["id"],))
        models = self.db.usage_by_day(p["id"], history[-1]["day"]) if history else {}
        for row in history:
            row["cost"] = round(budget_cost(pol, row["tokens_in"], row["tokens_out"], models.get(row["day"], ())), 4)
        today = self.db.usage_today(p["id"])
        by_model = self.db.usage_by_day(p["id"], time.strftime("%Y-%m-%d", time.gmtime())).get(time.strftime("%Y-%m-%d", time.gmtime()), ())
        return {"today": {**today, "cost": round(budget_cost(pol, today["tokens_in"], today["tokens_out"], by_model), 4)},
                "limits": {k: pol[k] for k in ("daily_llm_calls", "daily_llm_tokens", "daily_llm_cost")},
                "priced": budget_priced(pol), "history": history}

    def project_threshold(self, c: Request, pid: str) -> dict[str, Any]:
        p = self.project(pid)
        rows = self.db.q("SELECT * FROM outbox WHERE project_id=? AND kind='issue_triage' AND status NOT IN ('pending') "
                         "ORDER BY id DESC LIMIT 2000", (p["id"],))
        return tune([self.db.outbox_row(r) for r in rows], p["policy"]["duplicate_threshold"])

    def project_release_notes(self, c: Request, pid: str) -> dict[str, Any]:
        p = self.project(pid)
        days = integer(c.query.get("days"), 14, 1, 365)
        since = (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()
        rows = self.db.q("SELECT * FROM outbox WHERE project_id=? AND kind='pr_review' AND status='published' AND published_at >= ? ORDER BY id DESC",
                         (p["id"], since))
        return {"days": days, **releasenotes.draft([self.db.outbox_row(r) for r in rows], f"{p['name']}: last {days} days")}

    def project_backtest(self, c: Request, pid: str) -> dict[str, Any]:
        """Body: {policy: {changed fields}, limit?}. Replays the project's latest results under the proposed policy."""
        p = self.project(pid)
        b = c.json()
        patch = b.get("policy")
        if not isinstance(patch, dict):
            raise ApiError(400, "policy must be an object with the fields to change")
        try:
            proposed = normalize_policy({**p["policy"], **patch})
        except ValueError as exc:
            raise ApiError(400, str(exc))
        rows = self.db.q("SELECT * FROM outbox WHERE project_id=? ORDER BY id DESC LIMIT ?", (p["id"], integer(b.get("limit"), 500, 1, 2000)))
        return backtest(proposed, [self.db.outbox_row(r) for r in rows])

    def project_memory(self, c: Request, pid: str) -> dict[str, Any]:
        p = self.project(pid)
        with StoreBundle(project_config(self.app.root, p)) as bundle:
            issues = bundle.forums.search(c.query.get("q", ""), limit=integer(c.query.get("limit"), 50, 1, 200))
            return {"stats": bundle.summary_stats(),
                    "issues": [{"id": i.external_id, "title": i.title, "status": i.status, "author": i.author,
                                "updated_at": i.updated_at, "url": i.url, "labels": i.labels} for i in issues],
                    "contributors": [{"name": x.display_name, "email": x.primary_email,
                                      "total_submissions": x.total_submissions, "total_findings": x.total_findings,
                                      "expertise": x.expertise_topics} for x in bundle.contributors.list_contributors()]}
