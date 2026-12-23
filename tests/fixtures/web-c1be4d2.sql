BEGIN TRANSACTION;
CREATE TABLE audit (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');
CREATE TABLE events (
    id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    delivery_id TEXT NOT NULL, kind TEXT NOT NULL, action TEXT NOT NULL DEFAULT '', ref TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', received_at TEXT NOT NULL,
    UNIQUE(project_id, delivery_id));
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '', payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
    run_after TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT '');
INSERT INTO "jobs" VALUES(1,1,'pr_review','7','{}','queued',0,'','2026-12-21T22:09:11+00:00','2026-12-21T22:09:11+00:00','','');
CREATE TABLE outbox (
    id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    job_id INTEGER, kind TEXT NOT NULL, target_ref TEXT NOT NULL, target_title TEXT NOT NULL DEFAULT '',
    target_url TEXT NOT NULL DEFAULT '', verdict TEXT NOT NULL DEFAULT '', confidence REAL,
    body TEXT NOT NULL, labels_json TEXT NOT NULL DEFAULT '[]', close INTEGER NOT NULL DEFAULT 0,
    duplicate_of TEXT NOT NULL DEFAULT '', detail_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending', auto INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
    decided_by TEXT NOT NULL DEFAULT '', decided_at TEXT NOT NULL DEFAULT '', published_at TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT 'null', error TEXT NOT NULL DEFAULT '');
INSERT INTO "outbox" VALUES(1,1,NULL,'pr_review','7','T','','comment',NULL,'b','[]',0,'','{"findings": []}','pending',0,'2026-12-21T22:09:11+00:00','','','','null','');
CREATE TABLE projects (
    id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL, forge TEXT NOT NULL,
    repo TEXT NOT NULL, host TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1,
    bot_login TEXT NOT NULL DEFAULT '', token TEXT NOT NULL DEFAULT '', webhook_secret TEXT NOT NULL,
    llm_json TEXT NOT NULL, policy_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
INSERT INTO "projects" VALUES(1,'old','Old','github','acme/old','',1,'',lower(hex(randomblob(16))),lower(hex(randomblob(16))),'{"provider": "heuristic", "model": "", "base_url": "", "api_key": ""}','{"review_prs": true, "review_on_update": true, "triage_issues": true, "review_mode": "hybrid", "window_days": 30, "max_diff_bytes": 200000, "skip_draft_prs": true, "ignore_authors": [], "ignore_labels": [], "publish": {"pr_review": "manual", "issue_triage": "manual"}, "allowed_verdicts": ["comment", "request_changes"], "auto_publish_verdicts": ["approve", "comment"], "duplicate_threshold": 0.6, "auto_publish_min_confidence": 0.9, "duplicate_action": "comment", "duplicate_label": "duplicate", "triage_labels": false, "comment_on_non_duplicates": false, "dry_run": false}','2026-12-21T22:09:11+00:00','2026-12-21T22:09:11+00:00');
CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE TABLE users (
    id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, pw_hash TEXT NOT NULL, created_at TEXT NOT NULL);
INSERT INTO "users" VALUES(1,'alice','scrypt$f0171247bec5acaaba06ec577187776c$7e6b4bffe146fbe8b1b5cbd3f1878b4a11f7ea4217b9645c0ded09f548679669922e6bff75ba0739ee72257134ff61bc3537472e4a88c231bc7fa9581fcc3e1b','2026-12-21T22:09:11+00:00');
CREATE INDEX idx_jobs_status ON jobs(status, run_after);
CREATE INDEX idx_outbox_status ON outbox(status, id);
COMMIT;