"""Users, notification channels, presets, the audit log and maintenance."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Callable

from .. import accounts
from ..access import is_admin
from ..db import ACCOUNT_ROLES
from ..http import ApiError, Request, Text, csv_text
from ..notify import EVENTS, KINDS, validate_target
from ..policy import normalize_preset
from .base import EXPORT_MAX, Area, matching


class Admin(Area):
    def register(self, r: Callable[..., None]) -> None:
        r("GET", "/api/presets", lambda c: {"items": self.db.list_presets() if c.user["role"] != "member" or "admin" in self.db.member_roles(c.user["id"]).values() else []}, role="viewer", scope="filtered")
        r("GET", "/api/presets/export", self.preset_export, role="viewer")
        r("POST", "/api/presets/import", self.preset_import, role="admin")
        r("POST", "/api/presets", lambda c: self.preset_save(c, None), role="admin")
        r("PUT", r"/api/presets/(\d+)", lambda c, pid: self.preset_save(c, int(pid)), role="admin")
        r("DELETE", r"/api/presets/(\d+)", self.preset_delete, role="admin")
        r("GET", "/api/channels", lambda c: {"items": [self._channel_public(x) for x in self.db.list_channels()],
                                             "events": list(EVENTS), "kinds": list(KINDS)}, role="admin")
        r("POST", "/api/channels", self.channel_save, role="admin")
        r("PUT", r"/api/channels/(\d+)", self.channel_save, role="admin")
        r("DELETE", r"/api/channels/(\d+)", self.channel_delete, role="admin")
        r("POST", r"/api/channels/(\d+)/test", self.channel_test, role="admin")
        r("GET", "/api/users", lambda c: {
            "items": self.db.q("SELECT id, username, role, created_at FROM users ORDER BY id") if is_admin(c) else [],
            "me": c.user["username"], "role": c.user["role"], "roles": list(ACCOUNT_ROLES)}, role="viewer", scope="filtered")
        r("PUT", r"/api/users/(\d+)", self.user_update, role="admin")
        r("POST", "/api/users", self.user_create, role="admin")
        r("DELETE", r"/api/users/(\d+)", self.user_delete, role="admin")
        r("GET", "/api/audit", self.audit_list, role="admin")
        r("GET", "/api/audit/export", self.audit_export, role="admin")
        r("GET", "/api/audit/feed", self.event_feed, role="admin")
        r("POST", "/api/maintenance/cleanup", self.cleanup_now, role="admin")

    def user_create(self, c: Request) -> dict[str, Any]:
        b = c.json()
        try:
            uid = accounts.create(self.db, str(b.get("username", "")), str(b.get("password", "")), str(b.get("role", "")))
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "user_create", f"{b['username']} ({b['role']})")
        return {"id": uid, "username": b["username"].strip()}

    def user_update(self, c: Request, uid: str) -> dict[str, Any]:
        role = str(c.json().get("role", ""))
        if int(uid) == c.user["id"]:
            raise ApiError(400, "you cannot change your own role")
        try:
            accounts.load(self.db, int(uid)).set_role(role)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "user_role", f"#{uid} -> {role}")
        return {"ok": True}

    def user_delete(self, c: Request, uid: str) -> dict[str, Any]:
        if int(uid) == c.user["id"]:
            raise ApiError(400, "you cannot delete your own account")
        try:
            accounts.load(self.db, int(uid)).delete()
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "user_delete", uid)
        return {"ok": True}

    @staticmethod
    def _channel_public(ch: dict[str, Any]) -> dict[str, Any]:
        t = ch["target"]  # a webhook URL is a credential: show only where it points
        hint = t if ch["kind"] == "email" else re.sub(r"^(https?://[^/]+).*$", r"\1/…", t)
        return {k: v for k, v in ch.items() if k not in ("target", "secret")} | {"target_hint": hint, "has_secret": bool(ch["secret"])}

    def channel_save(self, c: Request, cid: str = "") -> dict[str, Any]:
        b = c.json()
        old = self.db.get_channel(int(cid)) if cid else None
        if cid and not old:
            raise ApiError(404, "channel not found")
        old = old or {}
        name = str(b.get("name", old.get("name", ""))).strip()
        kind = str(b.get("kind", old.get("kind", "")))
        events = b.get("events", old.get("events", []))
        if not name or len(name) > 64:
            raise ApiError(400, "name is required (max 64 characters)")
        if kind not in KINDS:
            raise ApiError(400, f"kind must be one of {', '.join(KINDS)}")
        if not isinstance(events, list) or not events or any(e not in EVENTS for e in events):
            raise ApiError(400, f"events must be a non-empty list from: {', '.join(EVENTS)}")
        project_id = b.get("project_id", old.get("project_id"))
        if project_id is not None and not self.db.get_project(int(project_id)):
            raise ApiError(400, "unknown project")
        try:
            target = validate_target(kind, str(b.get("target") or old.get("target", "")))
            secret = str(b.get("secret") or old.get("secret", "")) if kind in ("webhook", "jira", "linear") else ""
            if kind == "webhook" and len(secret) < 16:
                raise ValueError("a webhook channel needs a signing secret of at least 16 characters")
            if kind == "jira" and ":" not in secret:
                raise ValueError("a Jira channel needs the secret email:api-token")
            if kind == "linear" and not secret:
                raise ValueError("a Linear channel needs the API key as secret")
            saved = self.db.save_channel({"name": name, "kind": kind, "target": target, "events": events, "secret": secret,
                                          "project_id": project_id, "enabled": bool(b.get("enabled", old.get("enabled", True)))},
                                         int(cid) if cid else None)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        except sqlite3.IntegrityError:
            raise ApiError(409, "a channel with this name already exists") from None
        self.db.audit(c.user["username"], "channel_save", f"{name} ({kind})")
        return self._channel_public(self.db.get_channel(saved))  # type: ignore[arg-type]

    def channel_delete(self, c: Request, cid: str) -> dict[str, Any]:
        if not self.db.delete_channel(int(cid)):
            raise ApiError(404, "channel not found")
        self.db.audit(c.user["username"], "channel_delete", cid)
        return {"ok": True}

    def channel_test(self, c: Request, cid: str) -> dict[str, Any]:
        ch = self.db.get_channel(int(cid))
        if not ch:
            raise ApiError(404, "channel not found")
        if not self.app.worker:
            raise ApiError(409, "no worker running")
        err = self.app.worker.notifier.deliver(ch, "test", "RRM test notification", f"Sent by {c.user['username']}.", {"event": "test"})
        return {"ok": not err, "error": err}

    PRESETS_FORMAT = "rrm-presets/1"
    PRESETS_IMPORT_MAX = 100
    def preset_export(self, c: Request) -> Text:
        presets = [{k: p[k] for k in ("name", "description", "llm", "policy")} for p in self.db.list_presets()]
        self.db.audit(c.user["username"], "preset_export", f"{len(presets)} presets")
        return Text(json.dumps({"format": self.PRESETS_FORMAT, "presets": presets}, indent=1), "application/json", "rrm-presets.json")

    def preset_import(self, c: Request) -> dict[str, Any]:
        """{"presets": <exported document>, "overwrite"?: bool}: all-or-nothing validation; a preset whose name exists is skipped
        unless overwrite is true."""
        b = c.json()
        doc = b.get("presets")
        if not isinstance(doc, dict) or doc.get("format") != self.PRESETS_FORMAT or not isinstance(doc.get("presets"), list):
            raise ApiError(400, f"presets must be an exported document with format {self.PRESETS_FORMAT!r}")
        if len(doc["presets"]) > self.PRESETS_IMPORT_MAX:
            raise ApiError(400, f"at most {self.PRESETS_IMPORT_MAX} presets per import")
        try:
            clean = [normalize_preset(p) for p in doc["presets"]]
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        have = {p["name"] for p in self.db.list_presets()}
        created = updated = skipped = 0
        for p in clean:
            if p["name"] in have and not b.get("overwrite"):
                skipped += 1
                continue
            self.db.save_preset(p)
            updated, created = (updated + 1, created) if p["name"] in have else (updated, created + 1)
            have.add(p["name"])
        self.db.audit(c.user["username"], "preset_import", f"{created} created, {updated} replaced, {skipped} skipped")
        return {"created": created, "updated": updated, "skipped": skipped}

    def preset_save(self, c: Request, pid: int | None) -> dict[str, Any]:
        old = next((p["name"] for p in self.db.list_presets() if p["id"] == pid), None)
        try:
            saved = self.db.save_preset(c.json(), pid)
        except LookupError:
            raise ApiError(404, "no such preset") from None
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        self.db.audit(c.user["username"], "preset_save", saved["name"] if old in (None, saved["name"]) else f"{old} -> {saved['name']}")
        return saved

    def preset_delete(self, c: Request, pid: str) -> dict[str, Any]:
        name = next((p["name"] for p in self.db.list_presets() if p["id"] == int(pid)), None)
        if name is None or not self.db.delete_preset(int(pid)):
            raise ApiError(404, "no such preset")
        self.db.audit(c.user["username"], "preset_delete", name)
        return {"ok": True}

    def audit_list(self, c: Request) -> dict[str, Any]:
        where, params = matching(c.query.get("q", ""), ("x.actor", "x.action", "x.detail"))
        return self.page("audit", where, params, c, "x.*", "x.id DESC")

    def audit_export(self, c: Request) -> Text:
        fmt = c.query.get("format", "csv")
        if fmt not in ("csv", "json"):
            raise ApiError(400, "format must be csv or json")
        where, params = matching(c.query.get("q", ""), ("x.actor", "x.action", "x.detail"))
        for key, op in (("since", ">="), ("until", "<")):  # ISO timestamps compare as text
            if c.query.get(key):
                where.append(f"x.at {op} ?")
                params.append(c.query[key])
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        rows = self.db.q(f"SELECT x.id, x.at, x.actor, x.action, x.detail FROM audit x{clause} ORDER BY x.id LIMIT ?",
                         [*params, EXPORT_MAX])
        self.db.audit(c.user["username"], "audit_export", f"{len(rows)} rows as {fmt}")
        if fmt == "json":
            return Text(json.dumps(rows, indent=1), "application/json", "audit.json")
        return csv_text(["id", "at", "actor", "action", "detail"], [list(r.values()) for r in rows], "audit.csv")

    def event_feed(self, c: Request) -> dict[str, Any]:
        """Cursor feed of the audit log for other systems: oldest first, resume with `next` as `after`."""
        try:
            after, limit = int(c.query.get("after", 0)), min(int(c.query.get("limit", 100)), 1000)
        except ValueError:
            raise ApiError(400, "after and limit must be numbers") from None
        where, params = ["x.id > ?"], [after]
        if c.query.get("action"):
            where.append("x.action = ?")
            params.append(c.query["action"])
        rows = self.db.q(f"SELECT x.id, x.at, x.actor, x.action, x.detail FROM audit x WHERE {' AND '.join(where)} ORDER BY x.id LIMIT ?",
                         [*params, max(limit, 1)])
        return {"items": rows, "next": rows[-1]["id"] if rows else after}

    def cleanup_now(self, c: Request) -> dict[str, Any]:
        if not self.app.worker:
            raise ApiError(409, "background worker is not running")
        counts = self.app.worker.cleanup()
        self.db.audit(c.user["username"], "cleanup_now", ", ".join(f"{k}={v}" for k, v in sorted(counts.items()) if v))
        return {"removed": counts}
