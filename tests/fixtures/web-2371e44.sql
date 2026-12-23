BEGIN TRANSACTION;
CREATE TABLE api_tokens (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, last_used_at TEXT NOT NULL DEFAULT '');
CREATE TABLE audit (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');
CREATE TABLE channels (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, target TEXT NOT NULL,
    events_json TEXT NOT NULL, project_id INTEGER REFERENCES projects(id) ON DELETE CASCADE,
    enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, secret TEXT NOT NULL DEFAULT '',
    last_at TEXT NOT NULL DEFAULT '', last_error TEXT NOT NULL DEFAULT '');
CREATE TABLE deliveries (
    id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    delivery_id TEXT NOT NULL DEFAULT '', event TEXT NOT NULL DEFAULT '', outcome TEXT NOT NULL,
    http_status INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '', ip TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0, received_at TEXT NOT NULL,
    headers_json TEXT NOT NULL DEFAULT '{}', payload BLOB);
CREATE TABLE events (
    id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    delivery_id TEXT NOT NULL, kind TEXT NOT NULL, action TEXT NOT NULL DEFAULT '', ref TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', received_at TEXT NOT NULL,
    job_id INTEGER, UNIQUE(project_id, delivery_id));
CREATE TABLE instances (id TEXT PRIMARY KEY, beat REAL NOT NULL);
CREATE TABLE job_logs (
    id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    ts TEXT NOT NULL, level TEXT NOT NULL, msg TEXT NOT NULL);
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '', payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 0,
    run_after TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT '', owner TEXT NOT NULL DEFAULT '');
INSERT INTO "jobs" VALUES(1,1,'pr_review','7','{}','queued',0,'',0,'2026-12-21T22:09:04+00:00','2026-12-21T22:09:04+00:00','','','');
CREATE TABLE leases (name TEXT PRIMARY KEY, owner TEXT NOT NULL, until REAL NOT NULL);
CREATE TABLE llm_usage (
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE, day TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0, tokens_in INTEGER NOT NULL DEFAULT 0, tokens_out INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project_id, day));
CREATE TABLE oidc_states (state TEXT PRIMARY KEY, nonce TEXT NOT NULL, verifier TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE outbox (
    id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    job_id INTEGER, kind TEXT NOT NULL, target_ref TEXT NOT NULL, target_title TEXT NOT NULL DEFAULT '',
    target_url TEXT NOT NULL DEFAULT '', verdict TEXT NOT NULL DEFAULT '', confidence REAL,
    body TEXT NOT NULL, labels_json TEXT NOT NULL DEFAULT '[]', close INTEGER NOT NULL DEFAULT 0,
    duplicate_of TEXT NOT NULL DEFAULT '', detail_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending', auto INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
    decided_by TEXT NOT NULL DEFAULT '', decided_at TEXT NOT NULL DEFAULT '', published_at TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT 'null', error TEXT NOT NULL DEFAULT '', edited INTEGER NOT NULL DEFAULT 0, owner TEXT NOT NULL DEFAULT '');
INSERT INTO "outbox" VALUES(1,1,NULL,'pr_review','7','T','','comment',NULL,'b','[]',0,'','{"findings": []}','pending',0,'2026-12-21T22:09:04+00:00','','','','null','',0,'');
CREATE TABLE project_members (
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, role TEXT NOT NULL,
    PRIMARY KEY (project_id, user_id));
CREATE TABLE projects (
    id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL, forge TEXT NOT NULL,
    repo TEXT NOT NULL, host TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1,
    bot_login TEXT NOT NULL DEFAULT '', token TEXT NOT NULL DEFAULT '', webhook_secret TEXT NOT NULL,
    llm_json TEXT NOT NULL, policy_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
INSERT INTO "projects" VALUES(1,'old','Old','github','acme/old','',1,'',lower(hex(randomblob(16))),lower(hex(randomblob(16))),'{"provider": "heuristic", "model": "", "base_url": "", "api_key": ""}','{"review_prs": true, "review_on_update": true, "triage_issues": true, "review_mode": "hybrid", "window_days": 30, "max_diff_bytes": 200000, "skip_draft_prs": true, "ignore_authors": [], "ignore_labels": [], "suggest_reviewers": 0, "review_guidelines": "", "ignore_patterns": [], "min_severity": "info", "chunk_large_diffs": true, "review_commands": true, "inline_comments": true, "pr_memory": true, "skip_paths": [], "manual_paths": [], "publish": {"pr_review": "manual", "issue_triage": "manual"}, "allowed_verdicts": ["comment", "request_changes"], "auto_publish_verdicts": ["approve", "comment"], "duplicate_threshold": 0.6, "auto_publish_min_confidence": 0.9, "auto_close_min_confidence": 0.97, "daily_llm_calls": null, "daily_llm_tokens": null, "auto_publish_max_findings": null, "duplicate_action": "comment", "duplicate_label": "duplicate", "triage_labels": false, "label_vocabulary": [], "ask_missing_info": false, "needs_info_label": "needs-info", "labels_from_history": false, "comment_on_non_duplicates": false, "dry_run": false, "sync_hours": 0, "stale_days": 0, "stale_message": "This issue has had no activity for {days} days. Is it still relevant? If so, please add an update; otherwise it may be closed.", "stale_label": "stale", "retention_days": null}','2026-12-21T22:09:04+00:00','2026-12-21T22:09:04+00:00');
CREATE TABLE recovery_codes (
    code_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE);
CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL, expires_at TEXT NOT NULL, ip TEXT NOT NULL DEFAULT '', agent TEXT NOT NULL DEFAULT '');
CREATE TABLE users (
    id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, pw_hash TEXT NOT NULL, created_at TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'admin', totp_secret TEXT NOT NULL DEFAULT '', totp_pending TEXT NOT NULL DEFAULT '',
    totp_last INTEGER NOT NULL DEFAULT 0, sso TEXT NOT NULL DEFAULT '');
INSERT INTO "users" VALUES(1,'alice','scrypt$31e9df5e31b3952bdb5e2f6842064ba9$dd3231fb15f87a789b46507fa2ef29fe9e67ae8bf24a019a6fb83a2f7870c36db72a3f2841b2bb16bd93a255f3f920d12cd6343b6c3b41270733fc572595ef73','2026-12-21T22:09:04+00:00','admin','','',0,'');
CREATE INDEX idx_deliveries_project ON deliveries(project_id, id);
CREATE INDEX idx_jobs_status ON jobs(status, run_after);
CREATE INDEX idx_job_logs_job ON job_logs(job_id);
CREATE INDEX idx_outbox_status ON outbox(status, id);
COMMIT;