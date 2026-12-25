"""The tables of the state database, and the steps that bring an older file up to date.

`PRAGMA user_version` holds the number of steps a file has had. To change a table, append a step to STEPS; a new file runs
all of them too. Never edit a step that was released: files that already had it do not run it again.
"""

from __future__ import annotations

import sqlite3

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

# Columns added before steps were numbered: any subset may be missing from a file at version 0.
_COLUMNS = (
    ("users", "role", "TEXT NOT NULL DEFAULT 'admin'"),  # before roles, everyone was an admin
    ("users", "totp_secret", "TEXT NOT NULL DEFAULT ''"),
    ("users", "totp_pending", "TEXT NOT NULL DEFAULT ''"),
    ("users", "totp_last", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "active", "INTEGER NOT NULL DEFAULT 1"),
    ("users", "provisioned", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "external_id", "TEXT NOT NULL DEFAULT ''"),
    ("users", "sso", "TEXT NOT NULL DEFAULT ''"),
    ("outbox", "edited", "INTEGER NOT NULL DEFAULT 0"),
    ("projects", "tracker_json", "TEXT NOT NULL DEFAULT ''"),
    ("projects", "host_guarded", "INTEGER NOT NULL DEFAULT 0"),
    ("projects", "team_id", "INTEGER"),
    ("outbox", "assignee", "TEXT NOT NULL DEFAULT ''"),
    ("channels", "secret", "TEXT NOT NULL DEFAULT ''"),
    ("events", "job_id", "INTEGER"),
    ("sessions", "ip", "TEXT NOT NULL DEFAULT ''"),
    ("sessions", "agent", "TEXT NOT NULL DEFAULT ''"),
    ("jobs", "owner", "TEXT NOT NULL DEFAULT ''"),  # no owner: treated as orphaned after a restart
    ("outbox", "owner", "TEXT NOT NULL DEFAULT ''"),
    ("jobs", "priority", "INTEGER NOT NULL DEFAULT 0"),
    ("deliveries", "headers_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("deliveries", "payload", "BLOB"),
)


def _first(conn: sqlite3.Connection) -> None:
    for statement in SCHEMA.split(";"):  # not executescript(), which would commit
        conn.execute(statement)
    for table, column, kind in _COLUMNS:
        if column not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")


def _passkey_algorithms(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE passkeys ADD COLUMN alg TEXT NOT NULL DEFAULT 'ES256'")
    conn.execute("ALTER TABLE passkeys ADD COLUMN pub TEXT NOT NULL DEFAULT ''")  # the ML-DSA key; x and y are the ES256 one


STEPS = (_first, _passkey_algorithms)


def upgrade(conn: sqlite3.Connection) -> None:
    """Run the steps this file has not had: all of them, or none if one fails."""
    def version() -> int:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])

    if version() >= len(STEPS):
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for step in STEPS[version():]:  # read again: another process may have upgraded the file while we waited
            step(conn)
        conn.execute(f"PRAGMA user_version = {len(STEPS)}")
