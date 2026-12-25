"""SQLite state for the web app: users, sessions, projects, events, jobs, outbox, audit log."""

from __future__ import annotations

import re
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import urlsplit

from .. import urlguard
from .policy import DEFAULT_POLICY, normalize_policy, normalize_preset
from .secretbox import SecretBox

SESSION_TTL = timedelta(days=7)
SLUG_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789-")
FORGES = ("github", "gitlab", "forgejo", "bitbucket", "bugzilla", "gerrit", "azure")
OUTBOX_STATUSES = ("pending", "approved", "publishing", "published", "dropped", "failed")
DELIVERY_KEEP = 500
MAX_ATTEMPTS = 3
ROLES = ('viewer', 'approver', 'admin')  # ascending privilege
ACCOUNT_ROLES = ('member', *ROLES)  # an account's own role; a member sees only the projects it has a role on


def same_forge(slot: dict[str, Any], forge: str, host: str) -> bool:
    """A stored token belongs to one forge and base URL, including any installation path."""
    return slot["forge"] == forge and slot["host"].rstrip("/") == host.rstrip("/")


def host_guarded(project: dict[str, Any] | None, host: str, restricted: bool) -> bool:
    """Whether requests to a forge host must stay on public addresses: a host the project uses keeps its rule, a new one gets
    it from who enters it (`restricted`: a project admin)."""
    known = []
    if project:
        known.append((project["host"], bool(project["host_guarded"])))
        if tracker := project["tracker"]:
            known.append((tracker["host"], bool(tracker.get("guarded"))))
    rules = [guarded for h, guarded in known if h.rstrip("/") == host.rstrip("/")]
    return all(rules) if rules else restricted and bool(host)


def validate_bugzilla_host(host: str) -> None:
    try:
        urlguard.check(host, resolve=False)
        parts = urlsplit(host)
        if not host.startswith(("http://", "https://")) or parts.username is not None or re.search(r"[\s?#]", host):
            raise ValueError
    except ValueError:
        raise ValueError("enter the Bugzilla server URL without credentials or a query (https://bugzilla.example.org)") from None


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, pw_hash TEXT NOT NULL, created_at TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'admin', totp_secret TEXT NOT NULL DEFAULT '', totp_pending TEXT NOT NULL DEFAULT '',
    totp_last INTEGER NOT NULL DEFAULT 0, sso TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1, provisioned INTEGER NOT NULL DEFAULT 0, external_id TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS analysis (
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE, ref TEXT NOT NULL, results_json TEXT NOT NULL,
    received_at TEXT NOT NULL, PRIMARY KEY(project_id, ref));
CREATE TABLE IF NOT EXISTS saved_filters (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, name TEXT NOT NULL,
    filter_json TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(user_id, name));
CREATE TABLE IF NOT EXISTS passkeys (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, cred_id TEXT NOT NULL UNIQUE,
    x TEXT NOT NULL, y TEXT NOT NULL, sign_count INTEGER NOT NULL DEFAULT 0, name TEXT NOT NULL,
    created_at TEXT NOT NULL, last_used_at TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS oidc_states (state TEXT PRIMARY KEY, nonce TEXT NOT NULL, verifier TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS api_tokens (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, last_used_at TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL, expires_at TEXT NOT NULL, ip TEXT NOT NULL DEFAULT '', agent TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS recovery_codes (
    code_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL, forge TEXT NOT NULL,
    repo TEXT NOT NULL, host TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1,
    bot_login TEXT NOT NULL DEFAULT '', token TEXT NOT NULL DEFAULT '', webhook_secret TEXT NOT NULL,
    llm_json TEXT NOT NULL, policy_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    tracker_json TEXT NOT NULL DEFAULT '', host_guarded INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    delivery_id TEXT NOT NULL, kind TEXT NOT NULL, action TEXT NOT NULL DEFAULT '', ref TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', received_at TEXT NOT NULL,
    job_id INTEGER, UNIQUE(project_id, delivery_id));
CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    delivery_id TEXT NOT NULL DEFAULT '', event TEXT NOT NULL DEFAULT '', outcome TEXT NOT NULL,
    http_status INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '', ip TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0, received_at TEXT NOT NULL,
    headers_json TEXT NOT NULL DEFAULT '{}', payload BLOB);
CREATE INDEX IF NOT EXISTS idx_deliveries_project ON deliveries(project_id, id);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '', payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 0,
    run_after TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, run_after);
CREATE TABLE IF NOT EXISTS job_logs (
    id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    ts TEXT NOT NULL, level TEXT NOT NULL, msg TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_job_logs_job ON job_logs(job_id);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    job_id INTEGER, kind TEXT NOT NULL, target_ref TEXT NOT NULL, target_title TEXT NOT NULL DEFAULT '',
    target_url TEXT NOT NULL DEFAULT '', verdict TEXT NOT NULL DEFAULT '', confidence REAL,
    body TEXT NOT NULL, labels_json TEXT NOT NULL DEFAULT '[]', close INTEGER NOT NULL DEFAULT 0,
    duplicate_of TEXT NOT NULL DEFAULT '', detail_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending', auto INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
    decided_by TEXT NOT NULL DEFAULT '', decided_at TEXT NOT NULL DEFAULT '', published_at TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT 'null', error TEXT NOT NULL DEFAULT '', edited INTEGER NOT NULL DEFAULT 0,
    assignee TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox(status, id);
CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, target TEXT NOT NULL,
    events_json TEXT NOT NULL, project_id INTEGER REFERENCES projects(id) ON DELETE CASCADE,
    enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, secret TEXT NOT NULL DEFAULT '',
    last_at TEXT NOT NULL DEFAULT '', last_error TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS llm_usage (
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE, day TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0, tokens_in INTEGER NOT NULL DEFAULT 0, tokens_out INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project_id, day));
CREATE TABLE IF NOT EXISTS llm_model_usage (
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE, day TEXT NOT NULL, model TEXT NOT NULL,
    tokens_in INTEGER NOT NULL DEFAULT 0, tokens_out INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project_id, day, model));
CREATE TABLE IF NOT EXISTS model_presets (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, description TEXT NOT NULL DEFAULT '', config_json TEXT NOT NULL,
    updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS project_members (
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, role TEXT NOT NULL,
    PRIMARY KEY (project_id, user_id));
CREATE TABLE IF NOT EXISTS invites (
    id INTEGER PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    created_by INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, role TEXT NOT NULL,
    max_uses INTEGER NOT NULL, uses INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS teams (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, max_projects INTEGER NOT NULL DEFAULT 0,
    daily_llm_tokens INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS team_members (
    team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, role TEXT NOT NULL,
    PRIMARY KEY (team_id, user_id));
CREATE TABLE IF NOT EXISTS instances (id TEXT PRIMARY KEY, beat REAL NOT NULL);
CREATE TABLE IF NOT EXISTS leases (name TEXT PRIMARY KEY, owner TEXT NOT NULL, until REAL NOT NULL);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt_hex, dk_hex = stored.split("$")
        dk = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1)
    except ValueError:
        return False
    return hmac.compare_digest(dk.hex(), dk_hex)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class WebDB:
    """Thread-safe wrapper around one SQLite connection (serialised by a lock)."""

    def __init__(self, path: str | Path, box: SecretBox | None = None) -> None:
        self.box = box  # encrypts forge tokens, webhook secrets and LLM keys at rest; None stores them in clear text
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not self.path.exists()
        self.instance = secrets.token_hex(6)
        self._lock, self._in_tx = threading.RLock(), False
        self._changed, self._version, self._data_version = threading.Condition(), 0, -1
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        if fresh:  # the file stores forge tokens and API keys in clear text
            os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        if "role" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(users)")}:  # pre-roles DBs: everyone was admin
            self.conn.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'admin'")
        if "totp_secret" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(users)")}:
            for col, typ in (("totp_secret", "TEXT NOT NULL DEFAULT ''"), ("totp_pending", "TEXT NOT NULL DEFAULT ''"),
                             ("totp_last", "INTEGER NOT NULL DEFAULT 0")):
                self.conn.execute(f"ALTER TABLE users ADD COLUMN {col} {typ}")
        for col, typ in (('active', 'INTEGER NOT NULL DEFAULT 1'), ('provisioned', 'INTEGER NOT NULL DEFAULT 0'), ('external_id', "TEXT NOT NULL DEFAULT ''")):
            if col not in {r["name"] for r in self.conn.execute("PRAGMA table_info(users)")}:
                self.conn.execute(f"ALTER TABLE users ADD COLUMN {col} {typ}")
        if "sso" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(users)")}:
            self.conn.execute("ALTER TABLE users ADD COLUMN sso TEXT NOT NULL DEFAULT ''")
        if "edited" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(outbox)")}:
            self.conn.execute("ALTER TABLE outbox ADD COLUMN edited INTEGER NOT NULL DEFAULT 0")
        if "tracker_json" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(projects)")}:  # pre-split-project DBs
            self.conn.execute("ALTER TABLE projects ADD COLUMN tracker_json TEXT NOT NULL DEFAULT ''")
        if "host_guarded" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(projects)")}:
            self.conn.execute("ALTER TABLE projects ADD COLUMN host_guarded INTEGER NOT NULL DEFAULT 0")
        if "team_id" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(projects)")}:
            self.conn.execute("ALTER TABLE projects ADD COLUMN team_id INTEGER")
        if "assignee" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(outbox)")}:
            self.conn.execute("ALTER TABLE outbox ADD COLUMN assignee TEXT NOT NULL DEFAULT ''")
        if "secret" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(channels)")}:
            self.conn.execute("ALTER TABLE channels ADD COLUMN secret TEXT NOT NULL DEFAULT ''")
        if "job_id" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(events)")}:  # pre-redeliver-failed DBs
            self.conn.execute("ALTER TABLE events ADD COLUMN job_id INTEGER")
        if "ip" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(sessions)")}:
            self.conn.execute("ALTER TABLE sessions ADD COLUMN ip TEXT NOT NULL DEFAULT ''")
            self.conn.execute("ALTER TABLE sessions ADD COLUMN agent TEXT NOT NULL DEFAULT ''")
        for table in ("jobs", "outbox"):  # pre-multi-instance DBs: no owner, treated as orphaned after a restart
            if "owner" not in {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN owner TEXT NOT NULL DEFAULT ''")
        if "priority" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(jobs)")}:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
        if "payload" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(deliveries)")}:  # pre-redeliver DBs
            self.conn.execute("ALTER TABLE deliveries ADD COLUMN headers_json TEXT NOT NULL DEFAULT '{}'")
            self.conn.execute("ALTER TABLE deliveries ADD COLUMN payload BLOB")
        self.conn.commit()
        if box:
            self._encrypt_legacy()

    def _seal(self, v: str) -> str:
        return self.box.seal(v) if self.box else v

    def _open(self, v: str) -> str:
        return self.box.open(v) if self.box else v

    @staticmethod
    def resolve_ref(v: str) -> str:
        """`env:NAME` and `file:/path` stand for a secret managed elsewhere (k8s Secret, Vault agent, AWS secrets sidecar)."""
        if v.startswith("env:"):
            return os.environ.get(v[4:], "")
        if v.startswith("file:"):
            try:
                return Path(v[5:]).read_text().strip()
            except OSError:
                return ""
        return v

    def _encrypt_legacy(self) -> None:
        """Re-save every project so values written before encryption was enabled are sealed (idempotent)."""
        for r in self.q("SELECT id, token, webhook_secret, llm_json FROM projects"):
            llm = json.loads(r["llm_json"])
            pem = (llm.get("github_app") or {}).get("private_key", "")
            if any(v and not v.startswith("enc1:") for v in (r["token"], r["webhook_secret"], llm.get("api_key", ""), pem)):
                llm["api_key"] = self._seal(llm.get("api_key", ""))
                if llm.get("github_app") and not llm["github_app"]["private_key"].startswith("enc1:"):
                    llm["github_app"]["private_key"] = self._seal(llm["github_app"]["private_key"])
                self.x("UPDATE projects SET token=?, webhook_secret=?, llm_json=? WHERE id=?",
                       (self._seal(r["token"]), self._seal(r["webhook_secret"]), json.dumps(llm), r["id"]))

    def rotate_key(self, new: SecretBox) -> int:
        """Re-seal every stored secret under `new` in one transaction; returns the number of values rewritten.

        All-or-nothing: a value that does not authenticate under the current key aborts and changes nothing."""
        n = 0
        with self._lock:
            with self.tx():
                for r in self.conn.execute("SELECT id, token, webhook_secret, llm_json FROM projects").fetchall():
                    llm = json.loads(r["llm_json"])
                    llm["api_key"] = new.seal(self._open(llm.get("api_key", "")))
                    if llm.get("github_app"):
                        llm["github_app"]["private_key"] = new.seal(self._open(llm["github_app"]["private_key"]))
                        n += 1
                    n += sum(1 for v in (r["token"], r["webhook_secret"], llm["api_key"]) if v)
                    self.conn.execute("UPDATE projects SET token=?, webhook_secret=?, llm_json=? WHERE id=?", (
                        new.seal(self._open(r["token"])), new.seal(self._open(r["webhook_secret"])), json.dumps(llm), r["id"]))
                for r in self.conn.execute("SELECT id, target, secret FROM channels").fetchall():
                    n += 1 + bool(r["secret"])
                    self.conn.execute("UPDATE channels SET target=?, secret=? WHERE id=?",
                                      (new.seal(self._open(r["target"])), new.seal(self._open(r["secret"])), r["id"]))
                for r in self.conn.execute("SELECT id, totp_secret, totp_pending FROM users").fetchall():
                    n += bool(r["totp_secret"]) + bool(r["totp_pending"])
                    self.conn.execute("UPDATE users SET totp_secret=?, totp_pending=? WHERE id=?", (
                        new.seal(self._open(r["totp_secret"])), new.seal(self._open(r["totp_pending"])), r["id"]))
            self.box = new
        return n

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def q(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, tuple(params)).fetchall()]

    def one(self, sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
        rows = self.q(sql, params)
        return rows[0] if rows else None

    def x(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        """Run one write: its own transaction, or part of the surrounding `tx()`."""
        with self.tx():
            return self.conn.execute(sql, tuple(params))

    @contextmanager
    def tx(self, *, quiet: bool = False) -> Iterator[None]:
        """All writes inside commit together or not at all; other threads and other instances wait.

        A nested `tx()` joins the outer one. Keep network calls out: the whole database is locked for writing meanwhile."""
        with self._lock:
            if self._in_tx:
                yield
                return
            self.conn.execute("BEGIN IMMEDIATE")
            self._in_tx, before = True, self.conn.total_changes
            try:
                yield
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                raise
            finally:
                self._in_tx = False
            changed = self.conn.total_changes != before
        if changed and not quiet:  # wakes live-update streams; job log lines deliberately do not
            with self._changed:
                self._version += 1
                self._changed.notify_all()

    def wait_change(self, seen: int, timeout: float) -> int:
        """Block up to `timeout` s until some write happened after version `seen`; returns the current version."""
        with self._changed:
            if self._version == seen:
                self._changed.wait(timeout)
        with self._lock:  # data_version moves only when *another* connection (instance) committed
            dv = self.conn.execute("PRAGMA data_version").fetchone()[0]
        with self._changed:
            if dv != self._data_version:
                self._data_version, self._version = dv, self._version + 1
            return self._version

    # ---- audit -------------------------------------------------------------------
    def audit(self, actor: str, action: str, detail: str = "") -> None:
        self.x("INSERT INTO audit(at, actor, action, detail) VALUES (?,?,?,?)", (now_iso(), actor, action, detail))

    # ---- users & sessions --------------------------------------------------------
    def user_count(self) -> int:
        return self.q("SELECT COUNT(*) AS n FROM users")[0]["n"]

    def create_user(self, username: str, password: str, role: str = "admin") -> int:
        username = username.strip()
        if role not in ACCOUNT_ROLES:
            raise ValueError(f"role must be one of {', '.join(ACCOUNT_ROLES)}")
        if not username or len(username) > 64:
            raise ValueError("username must be 1-64 characters")
        if len(password) < 8:
            raise ValueError("password must be at least 8 characters")
        try:
            return self.x("INSERT INTO users(username, pw_hash, created_at, role) VALUES (?,?,?,?)",
                          (username, hash_password(password), now_iso(), role)).lastrowid
        except sqlite3.IntegrityError:
            raise ValueError(f"user {username!r} already exists") from None

    def oidc_put(self, rec: dict[str, str], ttl: float) -> None:
        self.x("DELETE FROM oidc_states WHERE expires < ?", (time.time(),))
        self.x("INSERT INTO oidc_states(state, nonce, verifier, expires) VALUES (?,?,?,?)",
               (rec["state"], rec["nonce"], rec["verifier"], time.time() + ttl))

    def oidc_take(self, state: str) -> dict[str, str] | None:
        """One use only, and only while unexpired."""
        row = self.one("SELECT * FROM oidc_states WHERE state = ? AND expires >= ?", (state, time.time()))
        if row and self.x("DELETE FROM oidc_states WHERE state = ?", (state,)).rowcount:
            return {"state": state, "nonce": row["nonce"], "verifier": row["verifier"]}
        return None

    # ---- passkeys (the challenge store is shared with OIDC: state = challenge, nonce = what it is for) ----
    def passkeys(self, user_id: int) -> list[dict[str, Any]]:
        return self.q("SELECT id, cred_id, name, created_at, last_used_at FROM passkeys WHERE user_id = ? ORDER BY id", (user_id,))

    def passkey_add(self, user_id: int, cred_id: str, x: int, y: int, count: int, name: str) -> None:
        try:
            self.x("INSERT INTO passkeys(user_id, cred_id, x, y, sign_count, name, created_at) VALUES (?,?,?,?,?,?,?)",
                   (user_id, cred_id, f"{x:x}", f"{y:x}", count, name.strip()[:64] or "passkey", now_iso()))
        except sqlite3.IntegrityError:
            raise ValueError("this passkey is already registered") from None

    def passkey_delete(self, user_id: int, passkey_id: int) -> bool:
        return bool(self.x("DELETE FROM passkeys WHERE id = ? AND user_id = ?", (passkey_id, user_id)).rowcount)

    def sso_user(self, subject: str, username: str, role: str, sync_role: bool = False) -> dict[str, Any]:
        """The account linked to this issuer|subject, created on first sign-in. A local account is never taken over.
        With `sync_role` the issuer's group mapping decides the role at every sign-in."""
        u = self.one("SELECT * FROM users WHERE sso = ?", (subject,))
        if not u:  # an account that SCIM provisioned ahead of the first sign-in
            u = self.one("SELECT * FROM users WHERE username = ? AND provisioned = 1 AND sso = ''", (username,))
            if u:
                self.x("UPDATE users SET sso = ? WHERE id = ?", (subject, u["id"]))
        if u:
            if not u["active"]:
                raise ValueError("this account is deactivated")
            if sync_role and u["role"] != role:
                self.x("UPDATE users SET role = ? WHERE id = ?", (role, u["id"]))
                u = self.one("SELECT * FROM users WHERE id = ?", (u["id"],))
            return u
        if self.one("SELECT id FROM users WHERE username = ?", (username,)):
            raise ValueError(f"a local user named {username!r} already exists; ask an administrator")
        uid = self.create_user(username, secrets.token_urlsafe(32), role)  # password login is unusable
        self.x("UPDATE users SET sso = ? WHERE id = ?", (subject, uid))
        return self.one("SELECT * FROM users WHERE id = ?", (uid,))  # type: ignore[return-value]

    def check_login(self, username: str, password: str) -> dict[str, Any] | None:
        row = self.one("SELECT * FROM users WHERE username = ?", (username.strip(),))
        # Verify against a dummy hash for unknown users so timing does not reveal existence.
        ok = verify_password(password, row["pw_hash"] if row else "scrypt$00$00")
        return row if row and ok and row["active"] else None

    def set_password(self, user_id: int, password: str) -> None:
        if len(password) < 8:
            raise ValueError("password must be at least 8 characters")
        self.x("UPDATE users SET pw_hash = ? WHERE id = ?", (hash_password(password), user_id))
        self.x("DELETE FROM sessions WHERE user_id = ?", (user_id,))

    def _last_admin(self, user_id: int) -> bool:
        u = self.one("SELECT role FROM users WHERE id = ?", (user_id,))
        return bool(u) and u["role"] == "admin" and self.q("SELECT COUNT(*) n FROM users WHERE role='admin'")[0]["n"] <= 1

    def delete_user(self, user_id: int) -> None:
        if self.user_count() <= 1:
            raise ValueError("cannot delete the last user")
        if self._last_admin(user_id):
            raise ValueError("cannot delete the last admin")
        self.x("DELETE FROM users WHERE id = ?", (user_id,))

    def set_role(self, user_id: int, role: str) -> None:
        if role not in ACCOUNT_ROLES:
            raise ValueError(f"role must be one of {', '.join(ACCOUNT_ROLES)}")
        if role != "admin" and self._last_admin(user_id):
            raise ValueError("cannot demote the last admin")
        self.x("UPDATE users SET role = ? WHERE id = ?", (role, user_id))

    def new_session(self, user_id: int, ip: str = "", agent: str = "") -> str:
        token = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        self.x("DELETE FROM sessions WHERE expires_at < ?", (now.isoformat(),))
        self.x("INSERT INTO sessions(token_hash, user_id, created_at, expires_at, ip, agent) VALUES (?,?,?,?,?,?)",
               (_token_hash(token), user_id, now.isoformat(), (now + SESSION_TTL).isoformat(), ip, agent[:200]))
        return token

    def session_user(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        return self.one(
            "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash = ? AND s.expires_at > ? AND u.active = 1",
            (_token_hash(token), datetime.now(timezone.utc).isoformat()),
        )

    # ---- notification channels ----------------------------------------------------
    def _channel_row(self, r: dict[str, Any]) -> dict[str, Any]:
        r["target"], r["secret"] = self._open(r["target"]), self._open(r["secret"])
        r["events"] = json.loads(r.pop("events_json"))
        r["enabled"] = bool(r["enabled"])
        return r

    def list_channels(self) -> list[dict[str, Any]]:
        return [self._channel_row(r) for r in self.q("SELECT * FROM channels ORDER BY name")]

    def get_channel(self, channel_id: int) -> dict[str, Any] | None:
        r = self.one("SELECT * FROM channels WHERE id = ?", (channel_id,))
        return self._channel_row(r) if r else None

    def channels_for(self, event: str, project_id: int) -> list[dict[str, Any]]:
        return [c for c in (self._channel_row(r) for r in self.q(
            "SELECT * FROM channels WHERE enabled = 1 AND (project_id IS NULL OR project_id = ?)", (project_id,)))
            if event in c["events"]]

    def save_channel(self, data: dict[str, Any], channel_id: int | None = None) -> int:
        row = (data["name"], data["kind"], self._seal(data["target"]), json.dumps(data["events"]),
               data["project_id"], int(data["enabled"]), self._seal(data["secret"]))
        if channel_id is None:
            return self.x("INSERT INTO channels(name, kind, target, events_json, project_id, enabled, secret, created_at) "
                          "VALUES (?,?,?,?,?,?,?,?)", (*row, now_iso())).lastrowid  # type: ignore[return-value]
        self.x("UPDATE channels SET name=?, kind=?, target=?, events_json=?, project_id=?, enabled=?, secret=? WHERE id=?",
               (*row, channel_id))
        return channel_id

    def delete_channel(self, channel_id: int) -> bool:
        return self.x("DELETE FROM channels WHERE id = ?", (channel_id,)).rowcount > 0

    def record_channel_result(self, channel_id: int, error: str) -> None:
        self.x("UPDATE channels SET last_at = ?, last_error = ? WHERE id = ?", (now_iso(), error, channel_id))

    # ---- two-factor ----------------------------------------------------------------
    def totp_secret(self, user: dict[str, Any]) -> str:
        return self._open(user["totp_secret"])

    def totp_begin(self, user_id: int, secret: str) -> None:
        self.x("UPDATE users SET totp_pending = ? WHERE id = ?", (self._seal(secret), user_id))

    def totp_finish(self, user_id: int, code: str) -> bool:
        """Activate the pending secret if `code` proves the authenticator has it."""
        from . import totp  # noqa: PLC0415

        u = self.one("SELECT totp_pending FROM users WHERE id = ?", (user_id,))
        if not u or not u["totp_pending"]:
            return False
        secret = self._open(u["totp_pending"])
        step = totp.verify(secret, code)
        if step is None:
            return False
        self.x("UPDATE users SET totp_secret = ?, totp_pending = '', totp_last = ? WHERE id = ?",
               (self._seal(secret), step, user_id))
        return True

    RECOVERY_CODES = 10

    @staticmethod
    def _recovery_hash(code: str) -> str:
        return _token_hash(code.strip().lower().replace("-", "").replace(" ", ""))  # high entropy, so a plain hash is enough

    def new_recovery_codes(self, user_id: int) -> list[str]:
        """Replace the user's single-use recovery codes; the plain codes are returned once and never stored."""
        codes = [f"{secrets.token_hex(3)}-{secrets.token_hex(3)}" for _ in range(self.RECOVERY_CODES)]
        with self.tx():
            self.conn.execute("DELETE FROM recovery_codes WHERE user_id = ?", (user_id,))
            self.conn.executemany("INSERT INTO recovery_codes(code_hash, user_id) VALUES (?,?)",
                                  [(self._recovery_hash(c), user_id) for c in codes])
        return codes

    def recovery_left(self, user_id: int) -> int:
        return self.one("SELECT COUNT(*) n FROM recovery_codes WHERE user_id = ?", (user_id,))["n"]

    def use_recovery_code(self, user_id: int, code: str) -> bool:
        return self.x("DELETE FROM recovery_codes WHERE user_id = ? AND code_hash = ?",
                      (user_id, self._recovery_hash(code))).rowcount > 0

    def totp_check(self, user: dict[str, Any], code: str) -> bool:
        """Verify a login code and burn its time step so it cannot be replayed."""
        from . import totp  # noqa: PLC0415

        if not re.fullmatch(r"\s*\d{3}\s?\d{3}\s*", code):  # not shaped like an authenticator code: try a recovery code
            return self.use_recovery_code(user["id"], code)
        with self.tx():
            last = self.one("SELECT totp_last FROM users WHERE id = ?", (user["id"],))["totp_last"]
            step = totp.verify(self.totp_secret(user), code, last)
            if step is None:
                return False
            self.x("UPDATE users SET totp_last = ? WHERE id = ?", (step, user["id"]))
            return True

    def totp_disable(self, user_id: int) -> None:
        self.x("DELETE FROM recovery_codes WHERE user_id = ?", (user_id,))
        self.x("UPDATE users SET totp_secret = '', totp_pending = '', totp_last = 0 WHERE id = ?", (user_id,))

    # ---- API tokens ----------------------------------------------------------------
    def create_api_token(self, user_id: int, name: str) -> tuple[int, str]:
        token = "rrm_" + secrets.token_urlsafe(32)
        tid = self.x("INSERT INTO api_tokens(user_id, name, token_hash, created_at) VALUES (?,?,?,?)",
                     (user_id, name[:64], _token_hash(token), now_iso())).lastrowid
        return tid, token  # type: ignore[return-value]

    def list_api_tokens(self, user_id: int) -> list[dict[str, Any]]:
        return self.q("SELECT id, name, created_at, last_used_at FROM api_tokens WHERE user_id = ? ORDER BY id", (user_id,))

    def delete_api_token(self, user_id: int, token_id: int) -> bool:
        return self.x("DELETE FROM api_tokens WHERE id = ? AND user_id = ?", (token_id, user_id)).rowcount > 0

    def token_user(self, token: str) -> dict[str, Any] | None:
        row = self.one("SELECT u.*, t.id AS token_id FROM api_tokens t JOIN users u ON u.id = t.user_id WHERE t.token_hash = ? AND u.active = 1",
                       (_token_hash(token),))
        if row:
            self.x("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (now_iso(), row["token_id"]))
        return row

    def list_sessions(self, user_id: int, current_token: str) -> list[dict[str, Any]]:
        cur = _token_hash(current_token)
        rows = self.q("SELECT rowid AS id, token_hash, created_at, expires_at, ip, agent FROM sessions "
                      "WHERE user_id = ? AND expires_at > ? ORDER BY rowid DESC", (user_id, now_iso()))
        for r in rows:
            r["current"] = r.pop("token_hash") == cur
        return rows

    def revoke_session(self, user_id: int, session_id: int) -> bool:
        return self.x("DELETE FROM sessions WHERE rowid = ? AND user_id = ?", (session_id, user_id)).rowcount > 0

    def revoke_other_sessions(self, user_id: int, current_token: str) -> int:
        return self.x("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", (user_id, _token_hash(current_token))).rowcount

    def end_session(self, token: str) -> None:
        self.x("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))

    # ---- projects ----------------------------------------------------------------
    def _project_row(self, r: dict[str, Any]) -> dict[str, Any]:
        r["enabled"] = bool(r["enabled"])
        r["token"], r["webhook_secret"] = self._open(r["token"]), self._open(r["webhook_secret"])
        r["llm"] = json.loads(r.pop("llm_json"))
        r["llm"]["api_key"] = self._open(r["llm"].get("api_key", ""))
        r["refs"] = {"token": r["token"], "webhook_secret": r["webhook_secret"], "api_key": r["llm"]["api_key"]}  # as stored
        r["token"], r["webhook_secret"] = self.resolve_ref(r["token"]), self.resolve_ref(r["webhook_secret"])
        r["llm"]["api_key"] = self.resolve_ref(r["llm"]["api_key"])
        if r["llm"].get("github_app"):
            r["llm"]["github_app"]["private_key"] = self._open(r["llm"]["github_app"]["private_key"])
        r["policy"] = {**DEFAULT_POLICY, **json.loads(r.pop("policy_json"))}  # projects saved before a policy key existed
        tr = json.loads(r.pop("tracker_json") or "null")  # issues live on another forge than the PRs
        if tr:
            tr["ref"] = self._open(tr["token"])
            tr["token"] = self.resolve_ref(tr["ref"])
        r["tracker"] = tr
        return r

    def get_project(self, project_id: int) -> dict[str, Any] | None:
        r = self.one("SELECT * FROM projects WHERE id = ?", (project_id,))
        return self._project_row(r) if r else None

    def get_project_by_slug(self, slug: str) -> dict[str, Any] | None:
        r = self.one("SELECT * FROM projects WHERE slug = ?", (slug,))
        return self._project_row(r) if r else None

    def list_projects(self) -> list[dict[str, Any]]:
        return [self._project_row(r) for r in self.q("SELECT * FROM projects ORDER BY name")]

    def project_counts(self, project_id: int) -> dict[str, int]:
        return {
            "outbox_pending": self.q("SELECT COUNT(*) n FROM outbox WHERE project_id=? AND status='pending'", (project_id,))[0]["n"],
            "jobs_queued": self.q("SELECT COUNT(*) n FROM jobs WHERE project_id=? AND status='queued'", (project_id,))[0]["n"],
        }

    def save_project(self, data: dict[str, Any], project_id: int | None = None, *, restricted: bool = False) -> int:
        """Empty tokens keep the stored values only on the same forge and server. `restricted`: saved by a project admin, who may
        only add public forge addresses, and point the model at a public address or at one from a preset."""
        existing = self.get_project(project_id) if project_id else None
        if project_id and not existing:
            raise LookupError("project not found")
        slug = str(data.get("slug", existing["slug"] if existing else "")).strip().lower()
        if existing and slug != existing["slug"]:
            raise ValueError("slug cannot be changed")
        if not slug or len(slug) > 40 or not set(slug) <= SLUG_CHARS or slug.startswith("-"):
            raise ValueError("slug must be 1-40 chars of a-z, 0-9, '-'")
        name = str(data.get("name") or slug).strip()
        forge = str(data.get("forge", existing["forge"] if existing else "")).lower()
        forge = "forgejo" if forge == "gitea" else forge  # same API and webhooks
        if forge not in FORGES:
            raise ValueError(f"forge must be one of {', '.join(FORGES)}")
        repo = str(data.get("repo", existing["repo"] if existing else "") or "").strip()
        host = str(data.get("host", existing["host"] if existing else "")).strip()
        if forge == "bugzilla":
            validate_bugzilla_host(host)
            if not repo:
                raise ValueError("Bugzilla needs a product name")
        else:
            repo = repo.strip("/")
            if "/" not in repo:
                raise ValueError("repo must look like owner/name (or group/project)")
        tracker = existing["tracker"] if existing else None
        if tracker:
            tracker["token"] = tracker.pop("ref")  # re-seal the reference, not its resolved value
        old_tracker = dict(tracker) if tracker else None
        if "tracker" in data:
            t = data["tracker"] or {}
            if not t.get("forge"):
                tracker = None  # null or empty: issues are on the project's own forge again
            else:
                tf = str(t["forge"]).lower()
                tf = "forgejo" if tf == "gitea" else tf
                trepo, thost = str(t.get("repo") or "").strip(), str(t.get("host", "")).strip()
                if tf not in FORGES:
                    raise ValueError(f"tracker.forge must be one of {', '.join(FORGES)}")
                if tf == "bugzilla":
                    validate_bugzilla_host(thost)
                    if not trepo:
                        raise ValueError("a Bugzilla tracker needs a product name")
                else:
                    trepo = trepo.strip("/")
                    if "/" not in trepo:
                        raise ValueError("tracker.repo must look like owner/name (or group/project)")
                # Moving the project's home between the two slots (issues and pull requests on different forges) keeps its token.
                keep = (tracker["token"] if tracker and same_forge(tracker, tf, thost)
                        else existing["refs"]["token"] if existing and same_forge(existing, tf, thost) else "")
                tracker = {"forge": tf, "repo": trepo, "host": thost, "token": str(t.get("token") or "") or keep,
                           "guarded": host_guarded(existing, thost, restricted)}
        llm_in = data.get("llm") or {}
        llm = {**existing["llm"], "api_key": existing["refs"]["api_key"]} if existing else {"provider": "heuristic", "model": "", "base_url": "", "api_key": ""}
        for k in ("provider", "model", "base_url"):
            if k in llm_in:
                llm[k] = str(llm_in[k]).strip()
        if llm_in.get("api_key"):
            llm["api_key"] = str(llm_in["api_key"])
        if "github_app" in data:  # {} removes it; an empty private_key keeps the stored one
            app_in = data["github_app"] or {}
            if not app_in:
                llm.pop("github_app", None)
            else:
                keep = llm.get("github_app") or {}
                app = {"app_id": str(app_in.get("app_id", keep.get("app_id", ""))).strip(),
                       "installation_id": str(app_in.get("installation_id", keep.get("installation_id", ""))).strip(),
                       "private_key": str(app_in.get("private_key") or keep.get("private_key", "")).strip()}
                if forge != "github":
                    raise ValueError("GitHub App credentials only work with the github forge")
                if not (app["app_id"].isdigit() and app["installation_id"].isdigit()):
                    raise ValueError("github_app.app_id and installation_id must be numbers")
                if not app["private_key"].startswith("-----BEGIN"):
                    raise ValueError("github_app.private_key must be the app's PEM private key")
                llm["github_app"] = app
        if llm["provider"] not in ("heuristic", "openai", "anthropic", "ollama"):
            raise ValueError("llm.provider must be heuristic|openai|anthropic|ollama")
        def address(x: dict[str, Any]) -> tuple[str, str]:
            return x["provider"], x["base_url"].rstrip("/")
        if any(address(p["llm"]) == address(llm) for p in self.list_presets()):
            llm["guarded"] = False
        elif not existing or address(llm) != address(existing["llm"]):
            old = existing["llm"] if existing else {}
            if restricted and llm["base_url"] and old.get("base_url") and not old.get("guarded") and old["provider"] == llm["provider"]:
                raise ValueError("the model address was set by a global admin and cannot be edited; choose a model preset or another provider")
            if restricted and llm["base_url"] and llm["provider"] != "heuristic":
                try:
                    urlguard.check(llm["base_url"], private=False)
                except ValueError as exc:
                    raise ValueError(f"model address: {exc}. Choose a model preset, or ask a global admin to set it") from None
            llm["guarded"] = restricted and bool(llm["base_url"])  # checked again at every request: DNS answers change
        policy = normalize_policy(data["policy"] if "policy" in data else (existing["policy"] if existing else None))
        token = str(data.get("token") or "") or (existing["refs"]["token"] if existing and same_forge(existing, forge, host)
                                                 else old_tracker["token"] if old_tracker and same_forge(old_tracker, forge, host) else "")
        secret = str(data.get("webhook_secret") or "") or (existing["refs"]["webhook_secret"] if existing else secrets.token_hex(16))
        if len(secret) < 8:
            raise ValueError("webhook_secret must be at least 8 characters")
        enabled = bool(data.get("enabled", existing["enabled"] if existing else True))
        bot = str(data.get("bot_login", existing["bot_login"] if existing else "")).strip()
        now = now_iso()
        token, secret = self._seal(token), self._seal(secret)
        tracker_json = json.dumps({**tracker, "token": self._seal(tracker["token"])}) if tracker else ""
        llm = {**llm, "api_key": self._seal(llm.get("api_key", ""))}
        if llm.get("github_app"):
            llm["github_app"] = {**llm["github_app"], "private_key": self._seal(llm["github_app"]["private_key"])}
        team_id = existing["team_id"] if existing else None
        if "team_id" in data:
            team_id = data["team_id"] or None
            if team_id is not None:
                team = self.one("SELECT max_projects FROM teams WHERE id=?", (team_id,)) if isinstance(team_id, int) else None
                if not team:
                    raise ValueError("no such team")
                have = self.one("SELECT COUNT(*) AS n FROM projects WHERE team_id=? AND id IS NOT ?", (team_id, project_id))["n"]  # type: ignore[index]
                if (not existing or existing["team_id"] != team_id) and team["max_projects"] and have >= team["max_projects"]:
                    raise ValueError(f"the team's quota of {team['max_projects']} projects is used up")
        try:
            if existing:
                self.x(
                    "UPDATE projects SET team_id=?, name=?, forge=?, repo=?, host=?, enabled=?, bot_login=?, token=?, "
                    "webhook_secret=?, llm_json=?, policy_json=?, tracker_json=?, host_guarded=?, updated_at=? WHERE id=?",
                    (team_id, name, forge, repo, host, int(enabled), bot, token, secret, json.dumps(llm), json.dumps(policy), tracker_json,
                     int(host_guarded(existing, host, restricted)), now, project_id),
                )
                return project_id  # type: ignore[return-value]
            return self.x(
                "INSERT INTO projects(team_id, slug, name, forge, repo, host, enabled, bot_login, token, webhook_secret, "
                "llm_json, policy_json, tracker_json, host_guarded, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (team_id, slug, name, forge, repo, host, int(enabled), bot, token, secret, json.dumps(llm), json.dumps(policy), tracker_json,
                 int(host_guarded(None, host, restricted)), now, now),
            ).lastrowid  # type: ignore[return-value]
        except sqlite3.IntegrityError:
            raise ValueError(f"project slug {slug!r} already exists") from None

    def delete_project(self, project_id: int) -> None:
        self.x("DELETE FROM projects WHERE id = ?", (project_id,))

    # ---- events ------------------------------------------------------------------
    def record_event(self, project_id: int, delivery_id: str, kind: str, action: str, ref: str,
                     status: str, reason: str = "") -> bool:
        """Insert a webhook event; False when this delivery was already seen (replay/redelivery)."""
        try:
            self.x(
                "INSERT INTO events(project_id, delivery_id, kind, action, ref, status, reason, received_at) VALUES (?,?,?,?,?,?,?,?)",
                (project_id, delivery_id, kind, action, ref, status, reason, now_iso()),
            )
            return True
        except sqlite3.IntegrityError:
            return False

    def link_event_job(self, project_id: int, delivery_id: str, job_id: int) -> None:
        self.x("UPDATE events SET job_id=? WHERE project_id=? AND delivery_id=?", (job_id, project_id, delivery_id))

    def log_delivery(self, project_id: int, delivery_id: str, event: str, outcome: str, http_status: int,
                     reason: str, ip: str, size: int, *, headers: dict[str, str] | None = None,
                     payload: bytes | None = None) -> int:
        """Record one webhook HTTP delivery (also rejected ones); keeps the newest DELIVERY_KEEP per project.

        `payload`/`headers` are kept only for deliveries the caller trusts enough to replay (see redeliver)."""
        row_id = self.x(
            "INSERT INTO deliveries(project_id, delivery_id, event, outcome, http_status, reason, ip, size, received_at, "
            "headers_json, payload) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (project_id, delivery_id[:128], event[:64], outcome, http_status, reason[:500], ip, size, now_iso(),
             json.dumps(headers or {}), payload)).lastrowid
        self.x("DELETE FROM deliveries WHERE project_id=? AND id <= "
               "(SELECT id FROM deliveries WHERE project_id=? ORDER BY id DESC LIMIT 1 OFFSET ?)",
               (project_id, project_id, DELIVERY_KEEP))
        return row_id  # type: ignore[return-value]

    def get_delivery(self, delivery_row_id: int) -> dict[str, Any] | None:
        row = self.one("SELECT * FROM deliveries WHERE id = ?", (delivery_row_id,))
        if row:
            row["headers"] = json.loads(row.pop("headers_json"))
        return row

    # ---- retention -----------------------------------------------------------------
    def purge(self, retention_days: int, audit_retention_days: int) -> dict[str, int]:
        """Delete finished data older than the given ages (0 keeps that class forever); returns row counts.

        `retention_days` is the server default; a project's policy.retention_days overrides it (0 = keep).
        Only terminal rows go: finished jobs, published/dropped outbox items, events, deliveries, and
        expired sessions. Pending/approved/failed outbox items and queued/running jobs are never touched.
        The audit log is global, so only the server-level audit age applies to it.
        """
        def cutoff(days: int) -> str:
            return (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()

        n = {"events": 0, "deliveries": 0, "jobs": 0, "outbox": 0}
        for p in self.list_projects():
            days = p["policy"]["retention_days"]
            days = retention_days if days is None else days
            if days <= 0:
                continue
            c, pid = cutoff(days), p["id"]
            n["events"] += self.x("DELETE FROM events WHERE project_id=? AND received_at < ?", (pid, c)).rowcount
            n["deliveries"] += self.x("DELETE FROM deliveries WHERE project_id=? AND received_at < ?", (pid, c)).rowcount
            n["jobs"] += self.x("DELETE FROM jobs WHERE project_id=? AND status IN ('done','failed','cancelled') "
                                "AND finished_at != '' AND finished_at < ?", (pid, c)).rowcount
            n["outbox"] += self.x(
                "DELETE FROM outbox WHERE project_id=? AND ((status='published' AND published_at < ?) "
                "OR (status='dropped' AND decided_at < ?))", (pid, c, c)).rowcount
        if audit_retention_days > 0:
            n["audit"] = self.x("DELETE FROM audit WHERE at < ?", (cutoff(audit_retention_days),)).rowcount
        n["sessions"] = self.x("DELETE FROM sessions WHERE expires_at < ?", (now_iso(),)).rowcount
        return n

    # ---- jobs --------------------------------------------------------------------
    def enqueue_job(self, project_id: int, kind: str, ref: str = "", payload: dict[str, Any] | None = None) -> int:
        """Queue a job; an identical queued job (same project/kind/ref) is reused and its payload refreshed."""
        with self._lock:
            dup = self.one("SELECT id FROM jobs WHERE project_id=? AND kind=? AND ref=? AND status='queued'",
                           (project_id, kind, ref))
            if dup:
                self.x("UPDATE jobs SET payload_json=? WHERE id=?", (json.dumps(payload or {}), dup["id"]))
                return dup["id"]
            return self.x(
                "INSERT INTO jobs(project_id, kind, ref, payload_json, run_after, created_at) VALUES (?,?,?,?,?,?)",
                (project_id, kind, ref, json.dumps(payload or {}), now_iso(), now_iso()),
            ).lastrowid  # type: ignore[return-value]

    def claim_job(self, job_id: int | None = None) -> dict[str, Any] | None:
        # The status guard in the UPDATE makes the claim atomic across processes sharing the file, not just threads.
        while True:
            row = self.one("SELECT * FROM jobs WHERE status='queued' AND run_after <= ? AND (? IS NULL OR id=?) "
                           "ORDER BY priority DESC, id LIMIT 1", (now_iso(), job_id, job_id))
            if not row:
                return None
            if self.x("UPDATE jobs SET status='running', attempts=attempts+1, started_at=?, owner=? WHERE id=? AND status='queued'",
                      (now_iso(), self.instance, row["id"])).rowcount:
                row["payload"] = json.loads(row.pop("payload_json"))
                row["attempts"] += 1
                return row

    def finish_job(self, job_id: int, error: str = "", *, retry_in: int | None = None) -> None:
        if error and retry_in is not None:
            run_after = (datetime.now(timezone.utc) + timedelta(seconds=retry_in)).replace(microsecond=0).isoformat()
            self.x("UPDATE jobs SET status='queued', error=?, run_after=? WHERE id=?", (error, run_after, job_id))
        else:
            self.x("UPDATE jobs SET status=?, error=?, finished_at=? WHERE id=?",
                   ("failed" if error else "done", error, now_iso(), job_id))

    JOB_LOG_LINES = 300  # per job (all attempts); later lines are dropped
    JOB_LOG_CHARS = 4000

    def add_job_log(self, job_id: int, level: str, msg: str) -> None:
        with self.tx(quiet=True):
            if self.conn.execute("SELECT COUNT(*) FROM job_logs WHERE job_id=?", (job_id,)).fetchone()[0] < self.JOB_LOG_LINES:
                self.conn.execute("INSERT INTO job_logs(job_id, ts, level, msg) VALUES (?,?,?,?)",
                                  (job_id, now_iso(), level, msg[: self.JOB_LOG_CHARS]))

    def job_logs(self, job_id: int) -> list[dict[str, Any]]:
        return self.q("SELECT ts, level, msg FROM job_logs WHERE job_id=? ORDER BY id", (job_id,))


    # ---- outbox ------------------------------------------------------------------
    @staticmethod
    def outbox_row(r: dict[str, Any]) -> dict[str, Any]:
        r["labels"] = json.loads(r.pop("labels_json"))
        r["close"] = bool(r["close"])
        r["auto"] = bool(r["auto"])
        r["result"] = json.loads(r.pop("result_json"))
        r["detail"] = json.loads(r.pop("detail_json"))
        return r

    def add_outbox(self, project_id: int, job_id: int | None, kind: str, target_ref: str, *, title: str = "",
                   url: str = "", verdict: str = "", confidence: float | None = None, body: str,
                   labels: list[str] | None = None, close: bool = False, duplicate_of: str = "",
                   detail: dict[str, Any] | None = None) -> int:
        return self.x(
            "INSERT INTO outbox(project_id, job_id, kind, target_ref, target_title, target_url, verdict, confidence, "
            "body, labels_json, close, duplicate_of, detail_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (project_id, job_id, kind, target_ref, title, url, verdict, confidence, body, json.dumps(labels or []),
             int(close), duplicate_of, json.dumps(detail or {}), now_iso()),
        ).lastrowid  # type: ignore[return-value]

    def get_outbox(self, item_id: int) -> dict[str, Any] | None:
        r = self.one("SELECT * FROM outbox WHERE id = ?", (item_id,))
        return self.outbox_row(r) if r else None

    def decide_outbox(self, item_id: int, new_status: str, actor: str, *, auto: bool = False) -> dict[str, Any]:
        """pending|failed -> approved|dropped. Atomic so two admins cannot both publish the same item."""
        allowed = ("pending", "failed") if new_status == "approved" else ("pending", "failed", "approved")
        with self._lock:
            cur = self.x(
                f"UPDATE outbox SET status=?, decided_by=?, decided_at=?, auto=?, error='' "
                f"WHERE id=? AND status IN ({','.join('?' for _ in allowed)})",
                (new_status, actor, now_iso(), int(auto), item_id, *allowed),
            )
            if cur.rowcount == 0:
                item = self.get_outbox(item_id)
                if not item:
                    raise LookupError("outbox item not found")
                raise ValueError(f"item is {item['status']}; cannot set {new_status}")
        return self.get_outbox(item_id)  # type: ignore[return-value]

    def claim_approved(self) -> dict[str, Any] | None:
        while True:
            row = self.one("SELECT id FROM outbox WHERE status='approved' ORDER BY id LIMIT 1")
            if not row:
                return None
            if self.x("UPDATE outbox SET status='publishing', owner=? WHERE id=? AND status='approved'",
                      (self.instance, row["id"])).rowcount:
                return self.get_outbox(row["id"])

    def finish_outbox(self, item_id: int, *, result: Any, error: str = "") -> None:
        if error:
            self.x("UPDATE outbox SET status='failed', error=?, result_json=? WHERE id=?",
                   (error, json.dumps(result), item_id))
        else:
            self.x("UPDATE outbox SET status='published', published_at=?, result_json=?, error='' WHERE id=?",
                   (now_iso(), json.dumps(result), item_id))

    # ---- per-project roles -------------------------------------------------------------
    def members(self, project_id: int) -> list[dict[str, Any]]:
        return self.q("SELECT u.username, m.role FROM project_members m JOIN users u ON u.id = m.user_id "
                      "WHERE m.project_id = ? ORDER BY u.username", (project_id,))

    def member_roles(self, user_id: int) -> dict[int, str]:
        """Role per project: the project's own member role or the user's role in its team, whichever is higher."""
        out: dict[int, str] = {}
        for r in self.q("SELECT project_id, role FROM project_members WHERE user_id=? UNION ALL "
                        "SELECT p.id, t.role FROM team_members t JOIN projects p ON p.team_id = t.team_id WHERE t.user_id=?", (user_id, user_id)):
            if r["project_id"] not in out or ROLES.index(r["role"]) > ROLES.index(out[r["project_id"]]):
                out[r["project_id"]] = r["role"]
        return out

    # ---- model presets -----------------------------------------------------------------
    def list_presets(self) -> list[dict[str, Any]]:
        out = []
        for r in self.q("SELECT id, name, description, config_json, updated_at FROM model_presets ORDER BY name"):
            out.append({**{k: r[k] for k in ("id", "name", "description", "updated_at")}, **json.loads(r["config_json"])})
        return out

    def save_preset(self, raw: Any, preset_id: int | None = None) -> dict[str, Any]:
        """Create the preset, or replace the one with the same name; with `preset_id`, change that preset (a rename must not take
        another preset's name). Raises LookupError for an unknown id."""
        p = normalize_preset(raw)
        if preset_id is not None:
            try:
                n = self.x("UPDATE model_presets SET name=?, description=?, config_json=?, updated_at=? WHERE id=?",
                           (p["name"], p["description"], json.dumps({"llm": p["llm"], "policy": p["policy"]}), now_iso(), preset_id)).rowcount
            except sqlite3.IntegrityError:
                raise ValueError(f"a preset named {p['name']!r} already exists") from None
            if not n:
                raise LookupError("no such preset")
            return next(x for x in self.list_presets() if x["id"] == preset_id)
        self.x("INSERT INTO model_presets(name, description, config_json, updated_at) VALUES (?,?,?,?) "
               "ON CONFLICT(name) DO UPDATE SET description=excluded.description, config_json=excluded.config_json, updated_at=excluded.updated_at",
               (p["name"], p["description"], json.dumps({"llm": p["llm"], "policy": p["policy"]}), now_iso()))
        return next(x for x in self.list_presets() if x["name"] == p["name"])

    def delete_preset(self, preset_id: int) -> bool:
        return bool(self.x("DELETE FROM model_presets WHERE id=?", (preset_id,)).rowcount)

    # ---- teams -------------------------------------------------------------------------
    def list_teams(self) -> list[dict[str, Any]]:
        teams = self.q("SELECT * FROM teams ORDER BY name")
        for t in teams:
            t["members"] = self.q("SELECT u.username, m.role FROM team_members m JOIN users u ON u.id = m.user_id WHERE m.team_id=? ORDER BY u.username", (t["id"],))
            t["projects"] = [r["slug"] for r in self.q("SELECT slug FROM projects WHERE team_id=? ORDER BY slug", (t["id"],))]
        return teams

    def save_team(self, data: dict[str, Any], team_id: int | None = None) -> int:
        name = str(data.get("name", "")).strip()
        if not name or len(name) > 60:
            raise ValueError("name must be 1-60 characters")
        vals = []
        for k in ("max_projects", "daily_llm_tokens"):
            v = data.get(k, 0)
            if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 10**12:
                raise ValueError(f"{k} must be a whole number, 0 for no limit")
            vals.append(v)
        try:
            if team_id is None:
                return self.x("INSERT INTO teams(name, max_projects, daily_llm_tokens) VALUES (?,?,?)", (name, *vals)).lastrowid  # type: ignore[return-value]
            if not self.x("UPDATE teams SET name=?, max_projects=?, daily_llm_tokens=? WHERE id=?", (name, *vals, team_id)).rowcount:
                raise LookupError("no such team")
            return team_id
        except sqlite3.IntegrityError:
            raise ValueError(f"team {name!r} already exists") from None

    def delete_team(self, team_id: int) -> bool:
        self.x("UPDATE projects SET team_id=NULL WHERE team_id=?", (team_id,))
        return bool(self.x("DELETE FROM teams WHERE id=?", (team_id,)).rowcount)

    def set_team_member(self, team_id: int, username: str, role: str) -> None:
        if role not in ROLES:
            raise ValueError(f"role must be one of {', '.join(ROLES)}")
        u = self.one("SELECT id FROM users WHERE username = ?", (username.strip(),))
        if not u:
            raise LookupError("no such user")
        self.x("INSERT INTO team_members(team_id, user_id, role) VALUES (?,?,?) "
               "ON CONFLICT(team_id, user_id) DO UPDATE SET role=excluded.role", (team_id, u["id"], role))

    def remove_team_member(self, team_id: int, username: str) -> bool:
        return bool(self.x("DELETE FROM team_members WHERE team_id=? AND user_id=(SELECT id FROM users WHERE username=?)", (team_id, username)).rowcount)

    def team_tokens_today(self, team_id: int) -> int:
        r = self.one("SELECT COALESCE(SUM(u.tokens_in + u.tokens_out), 0) AS n FROM llm_usage u JOIN projects p ON p.id = u.project_id "
                     "WHERE p.team_id=? AND u.day=?", (team_id, time.strftime("%Y-%m-%d", time.gmtime())))
        return int(r["n"])  # type: ignore[index]

    def set_member(self, project_id: int, username: str, role: str) -> None:
        if role not in ROLES:
            raise ValueError(f"role must be one of {', '.join(ROLES)}")
        u = self.one("SELECT id FROM users WHERE username = ?", (username.strip(),))
        if not u:
            raise LookupError("no such user")
        self.x("INSERT INTO project_members(project_id, user_id, role) VALUES (?,?,?) "
               "ON CONFLICT(project_id, user_id) DO UPDATE SET role=excluded.role", (project_id, u["id"], role))

    def remove_member(self, project_id: int, username: str) -> bool:
        return bool(self.x("DELETE FROM project_members WHERE project_id=? AND user_id=(SELECT id FROM users WHERE username=?)",
                           (project_id, username)).rowcount)

    # ---- invites -----------------------------------------------------------------------
    def create_invite(self, project_id: int, created_by: int, role: str, max_uses: int, days: int) -> str:
        """The token of a new sign-up invitation; only its hash is stored."""
        if role not in ROLES:
            raise ValueError(f"role must be one of {', '.join(ROLES)}")
        for name, v, top in (("max_uses", max_uses, 1000), ("days", days, 90)):
            if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= top:
                raise ValueError(f"{name} must be a whole number from 1 to {top}")
        token = secrets.token_urlsafe(32)
        self.x("DELETE FROM invites WHERE uses >= max_uses OR expires_at <= ?", (now_iso(),))
        expires = (datetime.now(timezone.utc) + timedelta(days=days)).replace(microsecond=0).isoformat()
        self.x("INSERT INTO invites(token_hash, project_id, created_by, role, max_uses, created_at, expires_at) VALUES (?,?,?,?,?,?,?)",
               (_token_hash(token), project_id, created_by, role, max_uses, now_iso(), expires))
        return token

    def _invites(self, where: str, value: Any) -> list[dict[str, Any]]:
        """Invitations that still work: unexpired, uses left, and their creator still administers the project."""
        rows = self.q("SELECT i.id, i.project_id, i.role, i.max_uses, i.uses, i.created_at, i.expires_at, i.created_by, u.username AS creator, "
                      "u.role AS creator_role, p.name AS project FROM invites i JOIN users u ON u.id = i.created_by JOIN projects p ON p.id = i.project_id "
                      f"WHERE {where} = ? AND i.uses < i.max_uses AND i.expires_at > ? AND u.active = 1 ORDER BY i.id", (value, now_iso()))
        return [r for r in rows if "admin" in (r["creator_role"], self.member_roles(r["created_by"]).get(r["project_id"]))]

    def invites(self, project_id: int) -> list[dict[str, Any]]:
        return [{k: r[k] for k in ("id", "role", "max_uses", "uses", "created_at", "expires_at", "creator")} for r in self._invites("i.project_id", project_id)]

    def invite(self, token: str) -> dict[str, Any] | None:
        return next(iter(self._invites("i.token_hash", _token_hash(token))), None)

    def revoke_invite(self, project_id: int, invite_id: int) -> bool:
        return bool(self.x("DELETE FROM invites WHERE id = ? AND project_id = ?", (invite_id, project_id)).rowcount)

    def _use_invite(self, invite: dict[str, Any]) -> None:
        """Count one use inside the caller's transaction."""
        if not self.conn.execute("UPDATE invites SET uses = uses + 1 WHERE id = ? AND uses < max_uses AND expires_at > ?",
                                 (invite["id"], now_iso())).rowcount:
            raise LookupError("invitation used up")

    def join_invite(self, invite: dict[str, Any], user: dict[str, Any]) -> None:
        """Give an existing account the invitation's project role. An invitation that would add nothing is not used up."""
        with self.tx():
            have = max((user["role"], self.member_roles(user["id"]).get(invite["project_id"], "member")), key=ACCOUNT_ROLES.index)
            if ACCOUNT_ROLES.index(have) >= ACCOUNT_ROLES.index(invite["role"]):
                raise ValueError("you already have this access to the project")
            self._use_invite(invite)
            self.conn.execute("INSERT INTO project_members(project_id, user_id, role) VALUES (?,?,?) "
                              "ON CONFLICT(project_id, user_id) DO UPDATE SET role=excluded.role", (invite["project_id"], user["id"], invite["role"]))

    def accept_invite(self, invite: dict[str, Any], username: str, password: str) -> int:
        """Create a member account with the invitation's project role. Use count, account and role are saved together or not at all."""
        username = username.strip()
        # Chosen by an outsider and shown next to approvals and in the audit log: no look-alikes and no names rrm itself uses there.
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,63}", username) or username.lower() in ("system", "worker", "webhook", "scim"):
            raise ValueError("username must be 1-64 letters, digits or . _ @ + -, start with a letter or digit, and not be a reserved name")
        if len(password) < 8:
            raise ValueError("password must be at least 8 characters")
        pw_hash = hash_password(password)
        with self.tx():
            self._use_invite(invite)
            if self.conn.execute("SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (username,)).fetchone():
                raise ValueError(f"user {username!r} already exists")
            uid = self.conn.execute("INSERT INTO users(username, pw_hash, created_at, role) VALUES (?,?,?,'member')",
                                    (username, pw_hash, now_iso())).lastrowid
            self.conn.execute("INSERT INTO project_members(project_id, user_id, role) VALUES (?,?,?)", (invite["project_id"], uid, invite["role"]))
        return uid  # type: ignore[return-value]

    # ---- LLM usage ---------------------------------------------------------------------
    def usage_add(self, project_id: int, tokens_in: int, tokens_out: int, model: str = "") -> None:
        day = time.strftime("%Y-%m-%d", time.gmtime())
        self.x("INSERT INTO llm_model_usage(project_id, day, model, tokens_in, tokens_out) VALUES (?,?,?,?,?) "
               "ON CONFLICT(project_id, day, model) DO UPDATE SET tokens_in=tokens_in+excluded.tokens_in, "
               "tokens_out=tokens_out+excluded.tokens_out", (project_id, day, model, tokens_in, tokens_out))
        self.x("INSERT INTO llm_usage(project_id, day, calls, tokens_in, tokens_out) VALUES (?,?,1,?,?) "
               "ON CONFLICT(project_id, day) DO UPDATE SET calls=calls+1, tokens_in=tokens_in+excluded.tokens_in, "
               "tokens_out=tokens_out+excluded.tokens_out", (project_id, time.strftime("%Y-%m-%d", time.gmtime()), tokens_in, tokens_out))

    def usage_by_day(self, project_id: int, since: str) -> dict[str, list[tuple[str, int, int]]]:
        """day -> (model, tokens in, tokens out) rows from `since` (YYYY-MM-DD) on."""
        out: dict[str, list[tuple[str, int, int]]] = {}
        for r in self.q("SELECT day, model, tokens_in, tokens_out FROM llm_model_usage WHERE project_id=? AND day>=?", (project_id, since)):
            out.setdefault(r["day"], []).append((r["model"], r["tokens_in"], r["tokens_out"]))
        return out

    def usage_today(self, project_id: int) -> dict[str, int]:
        r = self.one("SELECT calls, tokens_in, tokens_out FROM llm_usage WHERE project_id=? AND day=?",
                     (project_id, time.strftime("%Y-%m-%d", time.gmtime())))
        return r or {"calls": 0, "tokens_in": 0, "tokens_out": 0}

    # ---- several instances on one data directory ---------------------------------------
    INSTANCE_TTL = 30.0  # an instance that has not beaten for this long is considered dead

    def heartbeat(self) -> None:
        now = time.time()
        self.x("INSERT INTO instances(id, beat) VALUES (?,?) ON CONFLICT(id) DO UPDATE SET beat=excluded.beat", (self.instance, now))
        self.x("DELETE FROM instances WHERE beat < ?", (now - 86400,))

    def leave(self) -> None:
        """Clean shutdown: give the instance's claims back at once instead of after the TTL."""
        self.x("DELETE FROM instances WHERE id=?", (self.instance,))
        self.reap_orphans()

    def reap_orphans(self) -> int:
        """Return jobs and publications claimed by dead (or unknown) instances to the queue."""
        alive = "SELECT id FROM instances WHERE beat >= ?"
        cutoff = time.time() - self.INSTANCE_TTL
        a = self.x(f"UPDATE jobs SET status='queued' WHERE status='running' AND owner NOT IN ({alive})", (cutoff,)).rowcount
        b = self.x(f"UPDATE outbox SET status='approved' WHERE status='publishing' AND owner NOT IN ({alive})", (cutoff,)).rowcount
        return a + b

    def lease(self, name: str, ttl: float) -> bool:
        """Scheduled work that must not run on two instances at once: free, expired, or already ours."""
        now = time.time()
        self.x("INSERT OR IGNORE INTO leases(name, owner, until) VALUES (?, '', 0)", (name,))
        return bool(self.x("UPDATE leases SET owner=?, until=? WHERE name=? AND (until < ? OR owner=?)",
                           (self.instance, now + ttl, name, now, self.instance)).rowcount)
