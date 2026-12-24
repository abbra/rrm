# rrm web: admin UI and webhook backend

`rrm web serve` runs three things in one process (stdlib only, no extra dependencies):

1. an admin web UI (`/`) and JSON API (`/api/*`),
2. webhook endpoints (`/hooks/<project-slug>`) for GitHub, GitLab, Forgejo/Gitea, Bitbucket Cloud and Bugzilla (issues only),
3. a background worker that reviews PRs and triages issues, then queues the results in an **outbox**.

Nothing is posted to a forge until an administrator approves it, unless the project policy explicitly allows auto-publishing.

## Run

```sh
rrm --data-dir /var/lib/rrm web serve --port 8080 --public-url https://rrm.example.org --secure-cookies
```

On first start with no users, the server prints a one-time **setup token** on stderr; open the UI and create the first admin with it.
For unattended deployments use `--admin-user NAME` with `RRM_ADMIN_PASSWORD` in the environment.
State lives in `--data-dir`: `web.db` (users, projects, queue, audit; mode 0600; forge tokens, webhook secrets and LLM keys are encrypted, see below) and `projects/<slug>/` (one rrm memory per project).
Containers and systemd: see `deploy/`.
Listen on 127.0.0.1 and put a TLS reverse proxy in front; the server speaks plain HTTP.

## Tracking a project

*Projects → Manage projects → New project*: forge, repo, API token (needs read on PRs/issues and write for comments/labels), optional LLM (default is the offline heuristic reviewer), and a policy.
Open a project for its status, release notes and memory. Project administrators can also start jobs under **Run now**, and get two more tabs: **Settings** for configuration and **Administration** for roles, diagnostics and administrative actions. Manage reusable model presets from **Projects → Manage projects → Model presets**.
Then add a webhook on the forge pointing to `<public-url>/hooks/<slug>` with the shown secret (GitHub/Forgejo: content type JSON, events *Pull requests* and *Issues*; GitLab: *Merge request* and *Issue* events, secret token). Deliveries are authenticated by HMAC-SHA256 (GitLab: token compare) and de-duplicated by delivery id.
*Sync* queues an import of existing issues so that duplicate detection has history.

`GET /healthz` answers without authentication (the Containerfile's `HEALTHCHECK` uses it). *Jobs & events → Deliveries* lists every webhook HTTP delivery per project, including rejected ones (bad signature, malformed or oversized body) and redeliveries, with outcome, HTTP status, reason and source IP. Payloads are not stored; the newest 500 per project are kept.

`GET /metrics` (Prometheus text format) is **off** unless you set `--metrics-token` or `RRM_METRICS_TOKEN`; scrapers must send `Authorization: Bearer <token>`. It exports `rrm_projects`, `rrm_queue_depth`, `rrm_oldest_queued_job_age_seconds`, `rrm_jobs{project,status}`, `rrm_outbox_items{project,status}` (gauges read from the database) and `rrm_webhook_deliveries_total{project,outcome}` (a counter kept in memory, so it restarts at 0 with the process). In-memory counters also report `rrm_job_duration_seconds_{count,sum}{project,kind,outcome}` (outcome `done|skipped|failed`, each attempt counts) and `rrm_llm_call_duration_seconds_{count,sum}{project,outcome}` (`ok|error`); average latency is `rate(sum)/rate(count)`.

## TLS and proxies

`--tls-cert/--tls-key` serve HTTPS directly (TLS 1.2+, Secure cookies on). Behind a reverse proxy instead, pass `--trusted-proxy 10.0.0.0/8` (repeatable): `X-Forwarded-For` is then used, right to left past trusted hops, as the client address in the audit log, delivery log and login throttling. Without it the header is ignored, so it cannot be spoofed.

## Secrets at rest

Forge tokens, webhook secrets and LLM API keys are stored as `enc1:` values (HMAC-SHA256 keystream + encrypt-then-MAC, stdlib only). The key is `$RRM_SECRET_KEY` if set, else `<data-dir>/secret.key` (created 0600 on first start). Keep the key apart from backups of `web.db`, and do not lose it: without it the stored secrets are unrecoverable. Databases written by older versions are encrypted in place on the next start. Wrong keys fail loudly instead of returning garbage.

## Redeliver

*Jobs & events → Manage jobs & deliveries → Deliveries* lets global admins redeliver accepted (queued or ignored) deliveries individually. Project admins can select deliveries from their own projects for bulk replay. Replay re-runs the stored payload through the project's *current* policy, e.g. after enabling PR review, without waiting for the forge to resend. It is logged as a new delivery (`<id>~replay-xxxxxx`) and audited. Tick rows and press **Redeliver selected** to replay just those (up to 200 per project per click; one request per project when rows from several projects are ticked). The project administration page's **Redeliver ignored webhooks** replays all of a project's ignored deliveries at once (oldest first, up to 200 per click; pings, earlier replays, and deliveries already replayed into a job are skipped). **Redeliver ALL webhooks** replays every stored original payload (not earlier replays) in pages of 200, driven by the UI via `after`/`next_after`; unlike the other bulk actions it does not skip anything already replayed, so use it deliberately. **Redeliver range** (project administration, two date fields) does the same for deliveries received within `since` (inclusive) and `until` (exclusive for a datetime, the whole day for a plain date), UTC unless an offset is given; at least one bound is required. **Redeliver failed webhooks** does the same for deliveries whose job ended `failed` (a new job is created; the old failed one stays for reference; deliveries recorded before this feature are not linked to jobs, so they are not found). Rejected and duplicate deliveries are never replayable, because their bodies were not authenticated. Payloads over 256 KiB are not kept. Stored payloads and the forge's event headers (never signatures or tokens) live in `web.db` and are purged with the delivery log.

## Retention

An hourly cleanup in the worker deletes finished data older than `--retention-days` (default 90): finished and failed jobs, published and dropped outbox items, events and webhook deliveries. Audit entries go after `--audit-retention-days` (default 365). `0` keeps that class forever. Pending, approved and failed outbox items and queued or running jobs are never deleted, and expired sessions are removed on each run. Deleting an old event means a redelivery of that very old webhook would be processed again. A cleanup that removed rows leaves a `retention_cleanup` audit entry. Per-project memory under `projects/<slug>/` is not affected.

A project can override the age for its own events, deliveries, jobs and queue items with `policy.retention_days` (blank = server default, `0` = keep forever); audit retention stays global. *Audit log → Retention cleanup → Run cleanup now* applies the current settings immediately.

## Flow

```
webhook -> verify -> policy filter -> job queue -> worker (review / triage)
        -> outbox (pending) -> admin: edit / approve / drop -> worker publishes -> forge
```

* PR review: posted as a PR review with the verdict (approve / comment / request changes), restricted by `allowed_verdicts`; a verdict outside the list is downgraded to `comment`.
* Issue triage: finds likely duplicates in the project's issue memory and suggests topic labels. An LLM also drafts a technical assessment with hypotheses, investigation steps and tests, even when there are no duplicate candidates. It uses the issue text (up to 16,000 characters) and candidate snippets, not a source-code checkout or reproduced behavior; maintainers must verify its claims. The assessment appears in **Triage** and the editable comment draft. It requires human approval even when issue auto-publishing is enabled, and is included for non-duplicates even when `comment_on_non_duplicates` is off. The offline heuristic does not generate an assessment and retains the existing comment and auto-publish policies. Approved results can publish comments and labels and optionally close the issue (`duplicate_action`).
* A newer result for the same PR/issue supersedes older pending items. Publishing is resumable: after a partial failure, *Retry* does not repeat completed steps.

## Policy (per project)

| Key | Meaning |
|---|---|
| `review_prs`, `review_on_update`, `skip_draft_prs`, `triage_issues` | what is processed |
| `ignore_authors`, `ignore_labels` | never processed |
| `review_mode`, `window_days`, `max_diff_bytes` | review depth |
| `publish.pr_review`, `publish.issue_triage` | `manual` (default) or `auto` |
| `auto_publish_verdicts`, `auto_publish_min_confidence` | auto-publish only for these verdicts / confidence |
| `skip_paths`, `manual_paths` | globs (`fnmatch`, so `*` crosses `/`): a PR whose files all match `skip_paths` is not reviewed; one touching any `manual_paths` file is never auto-published |
| `auto_close_min_confidence` (0.97) | with `duplicate_action: comment_close`, auto-publishing needs this confidence instead |
| `auto_publish_max_findings` | PR reviews with more findings than this are never auto-published (empty: no limit) |
| `allowed_verdicts` | verdicts the bot may submit |
| `duplicate_threshold`, `duplicate_action`, `duplicate_label` | duplicate handling (`comment`, `comment_label`, `comment_close`) |
| `triage_labels`, `comment_on_non_duplicates` | extra triage output; LLM technical-assessment drafts are created for non-duplicates regardless of `comment_on_non_duplicates` |
| `stale_days`, `stale_message`, `stale_label` | hourly, queue a (never auto-published) reminder for open synced issues idle that long; one per issue per idle period. Issues only: PRs are not stored in project memory |
| `labels_from_history` | when an issue matches no topic, add `topic:<x>` labels for the author's top two topics in contributor memory |
| `dry_run` | do everything except write to the forge |
| `retention_days` | per-project cleanup age (null = server default, 0 = keep) |

## Security notes

* Sessions: HttpOnly, SameSite=Strict cookie; mutating API calls require `X-Requested-With: rrm`; login failures are rate limited per IP.
* CSP `default-src 'self'`; the UI never renders data as HTML.
* Forge tokens and LLM keys never leave the server (API returns only `has_token` / `has_api_key`). They are stored unencrypted in `web.db`; protect the data directory.
* All admin actions are written to the audit log.

## Roles, two-factor and API tokens

- **Roles**: `viewer` (read-only; webhook secrets hidden), `approver` (also approve/drop/edit outbox items), `admin` (everything, incl. users, projects, audit log). Pre-existing users become admins. The last admin cannot be demoted or deleted.
- **Login lockout**: 10 failures in 5 minutes lock the client address *and* the account name (HTTP 429).
- **TOTP**: enable under Account → Two-factor authentication (RFC 6238, any authenticator app). Secrets are sealed like other secrets; each code works once.
- **API tokens**: create under Account → API tokens, send `Authorization: Bearer rrm_…`. Tokens carry the owner's role, skip the CSRF header, and cannot manage 2FA or tokens. Only a hash is stored.

## Backup and restore

`rrm --data-dir D web backup out.tar.gz` snapshots `web.db`, `secret.key` and all project memory (SQLite online backup, safe while serving; refuses to overwrite). The archive holds the encryption key and is created 0600. `rrm --data-dir D web restore out.tar.gz [--force]` unpacks it; stop the server first.

## Review feedback stats

The dashboard shows, per project and verdict, how many generated results were kept, edited before publishing, dropped, auto-published or are still pending (`GET /api/stats/feedback`). Edits are only counted for items edited after this feature was added.

## Correcting duplicate decisions

On a pending issue-triage item, "Mark as duplicate" picks another candidate as the original and "Not a duplicate" clears the decision; body, duplicate label and close flag are regenerated from the project policy (`POST /api/outbox/<id>/duplicate`). Corrections count as edits in the feedback stats.

## Notification channels

Admins view channel status under **Notifications** and add Slack (incoming-webhook URL) or email channels under **Manage notification channels**, optionally per project, for these events: `outbox_pending` (result waiting for approval), `published`, `publish_failed`, `job_failed` (after the last retry). Delivery runs on a background thread, outcomes show on the channel, and the target is stored sealed and never returned by the API. Email needs `RRM_SMTP_HOST` in the server environment (optional `RRM_SMTP_PORT`, `RRM_SMTP_FROM`, `RRM_SMTP_USER`, `RRM_SMTP_PASSWORD`, `RRM_SMTP_SECURITY=starttls|ssl|none`). Events are not retried; use **Test** to check a channel.

### Outbound webhooks

A channel of kind `webhook` POSTs JSON (`event`, `project`, `subject`, `text`, ids/urls, `sent_at`) to your URL for the subscribed events. Each request carries `X-RRM-Event`, `X-RRM-Delivery` and `X-RRM-Signature: sha256=<HMAC-SHA256 of the raw body with the channel secret>`; verify it before trusting the payload. A signing secret (16+ characters) is mandatory and is never returned by the API. There are no retries.

### Bitbucket and Gitea

Projects may use forge `bitbucket` (Bitbucket Cloud REST 2.0; token is a repository/workspace access token sent as a Bearer token; webhook secret is verified via `X-Hub-Signature`; events `pullrequest:created|updated|fulfilled|rejected` and `issue:created|updated`). Bitbucket issues have no labels, so label actions are skipped when publishing. Forge `gitea` is accepted and stored as `forgejo` (same API and webhook format).

### Bugzilla

Choose **bugzilla** as the **Project** forge for issue triage; Bugzilla has no pull requests, so choose another forge on **Pull requests** if code reviews should come from there.

1. **Bugzilla server URL** (`host`): enter the installation URL, for example `https://bugzilla.samba.org`. Do not append `/rest`, `/rest.cgi` or a bug link.
2. **Bugzilla API key** (`token`): create a key under Bugzilla → Preferences → API Keys. Public products may be visible anonymously. Publishing requires an account allowed to comment and edit bugs. Leave the key blank to retain it on the same server; changing the forge or server requires entering a new key.
3. **Test connection & load products** reads the product list without saving or publishing. Choose the exact **Bugzilla product** (`repo`), e.g. `Samba 4.1 and newer`, not the RRM project slug. You can also enter the name manually.
4. Save the project. On the project page, under **Run now → Triage one bug**, enter a bug number and choose **Run** to process one existing report. **Sync issues** imports up to 200 bugs for duplicate detection; it does not create review queue items. Follow the job link to check progress. Manually queued jobs run with a background worker (`--workers 1`), or can be started individually with **Run now** in **Jobs & events → Manage jobs & deliveries** even when automatic processing is disabled.

Publishing a triage result adds a comment; labels are written to the bug's *whiteboard* as `[label]` tags (keywords are read as labels but not written, because Bugzilla only accepts predefined ones); closing resolves the bug as `DUPLICATE` (with `dupe_of` when the duplicate is a bug of this server) or else `INVALID`.

Bugzilla has no built-in webhooks. To triage bugs automatically, enable the project and set **Behaviour → Polling and sync** (`poll_minutes`, e.g. 30). Each poll queues matching bugs for triage; the results wait in the review queue, where you approve, edit or drop them (turn on `dry_run` to publish nothing). Choose which bugs match with `triage_statuses` (e.g. `NEW, UNCONFIRMED`) and `triage_assignees` (the logins that mean "unassigned", usually a component's default owner such as `samba-qa@samba.org`). With either set, bugs that already exist are triaged too, `poll_batch` (default 10) per poll, newest first, so a large backlog is worked through gradually; only the newest 200 matching bugs are considered per poll. With neither set, the first poll only records existing open bugs and later polls triage new ones. **Actions → Poll now** runs one poll immediately, even while the project is disabled. Alternatively, have an administrator point a webhook for `bug.create` and `bug.modify` at `/hooks/<slug>` with the webhook secret in the header `X-Webhook-Token`. Payloads for another product are ignored.

### Split projects (PRs and issues on different forges)

The **Project** step names where the project lives: its issues are read, triaged and answered there. On **Pull requests**, choose *In the same place as the project* (the default) or *On another forge*, for example the project and its issues on Codeberg and the pull requests on GitHub. The API stores this as `forge`/`repo`/`token` (where **pull requests** live) plus `tracker` (`{"forge", "repo", "host", "token"}`, where **issues** live); the form fills both. Moving the project between the two slots keeps its token as long as the forge and server stay the same. The tracker has its own credentials (a GitHub App applies to the PR forge only), and `tracker: null` puts issues back on the project's own forge.

Webhooks: PR events keep going to `/hooks/<slug>`; the issue forge delivers to `/hooks/<slug>/issues` (same secret, verified and parsed as the tracker's forge). In a split project each endpoint ignores the other kind of event, so a forge that sends both cannot queue work against the wrong forge. "Register webhook on issue forge" (`POST /api/projects/<id>/webhook?tracker=1`) creates the hook on the tracker. Polling, "Sync issues", stale nudges, duplicate detection and publishing of issue results all use the tracker; review results are still published on the PR forge. Issues from the two forges share the project's review memory, so numbers are only unique within the tracker.

### Forge rate limits

REST calls honour `Retry-After` and the reset headers (`X-RateLimit-Reset`, GitLab's `RateLimit-Reset`) and retry up to 4 attempts, never waiting longer than 60 s. The `gh`/`glab`/`fj` CLI paths retry on rate-limit/429 stderr with exponential backoff; `glab issue list` now pages past 100 items (`gh` paginates itself; `fj issue search` is not paged).

### Logs

Logs go to stderr. `--log-format json` emits one JSON object per line (`ts`, `level`, `logger`, `msg`, and `exc` for tracebacks) including the per-request access lines.

Every HTTP response carries `X-Request-Id`: the caller's value when it is 1-64 characters of `A-Za-z0-9._-`, else a generated one. Text log lines show it in brackets and JSON lines as `trace`. A webhook's id is stored in the job it queues, so the job's log lines (reviews, publishing of the queued job's steps excluded) carry the id of the delivery that caused them. Forward `X-Request-Id` from your proxy to correlate across systems.

### Job log

**Jobs → #id** opens a job's log: start/finish lines with duration, fetch and LLM-call lines, and the traceback of a failure (all attempts, newest last; at most 300 lines per job, kept as long as the job), plus the job's payload and the queue items it produced. `GET /api/jobs/<id>` returns the same.

### Search and audit export

The review queue, Jobs tab and Audit log have a Search box (case-insensitive substring; `%` and `_` are literal): queue items match title, ref, body and verdict; jobs match ref, kind and error; audit entries match actor, action and detail. Admins can download the audit log from the Audit page or `GET /api/audit/export?format=csv|json[&q=][&since=<ISO>][&until=<ISO>]` (up to 100000 rows, newest last). CSV cells that start with `= + - @` are prefixed with `'` so spreadsheets do not execute them. Every export is itself audited.

### Live updates

The UI opens `GET /api/stream` (server-sent events, any logged-in role). Every database write wakes it; the page then silently re-fetches the Dashboard, review queue or Jobs/Events list (not Deliveries, not while a form control has focus). Pings every 15 s keep proxies from closing it; it ends after an hour (the browser reconnects and re-authenticates) and at most 64 streams are served at once. Behind a reverse proxy, disable response buffering for `/api/stream` (`X-Accel-Buffering: no` is sent for nginx). The 15 s polling remains as a fallback.

### Theme, small screens, accessibility

The user menu (your name at the foot of the sidebar, or your initial at the top right on small screens) holds the account link, **Theme** (same as system, light or dark), **Language** and **Sign out**. Theme and language are remembered per browser. Below 900 px the navigation collapses behind a **Menu** button (`aria-expanded`). After each navigation focus moves to the page content so screen readers announce it; a skip link, visible focus rings and `aria-current` on the active link are always present.

### Redelivery preview and replay cap

Every bulk redeliver endpoint (`redeliver-all|range|selected|failed|ignored`) accepts `"dry_run": true` and then only returns `{dry_run, would_replay, delivery_ids}`; nothing is replayed or audited. The UI asks this first and shows the count in its confirmation. A project accepts at most 1000 replays per rolling hour: bulk calls stop early with `capped: true`, a single redeliver returns 429.

### Container image

`podman build --format docker -f deploy/Containerfile -t rrm-web .` then e.g. `podman run -d -p 8080:8080 -v rrmdata:/data -e RRM_ADMIN_PASSWORD=… rrm-web rrm --data-dir /data web serve --host 0.0.0.0 --port 8080 --admin-user admin` (the default CMD omits `--admin-user`; create the first admin in the browser instead if you prefer). The image runs as a non-root user, reports `healthy` through `/healthz`, and stops cleanly on SIGTERM. `/data` holds the databases and `secret.key`; back both up together (`web backup`).

**Fedora and Quadlet.** `deploy/Containerfile.fedora` builds the same image on `registry.fedoraproject.org/fedora` (`--build-arg FEDORA=45`; Python and OpenSSL from the distribution, the app in a venv). `deploy/quadlet/` holds a podman Quadlet unit (`rrm.container`, plus `rrm-data.volume` for `/data`) that runs it as a rootless systemd user service: read-only root, no capabilities, published on `127.0.0.1:8080`, the volume relabelled with `:Z` for SELinux, its own health check, and the first admin's password from a podman secret. The install steps are in the header of `rrm.container`: build the image as `localhost/rrm-web`, create the `rrm-admin-password` secret, copy the two files to `~/.config/containers/systemd/`, then `systemctl --user daemon-reload && systemctl --user start rrm`. It was run this way on Fedora 45 (podman 6.2); SELinux was permissive there, so `:Z` has not been tried under enforcing mode.

### Checked against real forges

Read-only, unauthenticated issue listing through the REST adapters was run against GitHub (`cli/cli`), GitLab.com (`gitlab-org/gitlab-runner`), Codeberg/Forgejo (`forgejo/forgejo`) and Bitbucket Cloud. This found that GitHub's REST API returns `comments` as a count (fixed). Bitbucket Cloud answers its issue-tracker API with `CHANGE-3071 - Functionality has been deprecated` (HTTP 410): pull-request review is unaffected, but issue triage/sync on Bitbucket projects is reported as `ForgeUnsupported` ("Bitbucket Cloud has retired its issue API"): such jobs are skipped without retries, and **Test connection** says so while still reporting the connection as OK. Posting, webhooks, 2FA, SMTP and LLM calls were not exercised against live services.

### Evaluating duplicate detection

`rrm web eval dataset.json [--threshold 0.6]` scores the built-in heuristic detector on labelled issues and prints precision, recall and F1 for a sweep of thresholds, marking the best F1 and your configured value (see `docs/examples/dup-eval.json` for the format). It does not call an LLM, so it measures the lexical fallback and the candidate list the LLM sees, not the LLM's own judgment. Build a dataset from your own tracker: pick issues you know are duplicates (and some you know are not) and record the original.

### Pushes during a review

If a new push arrives while a PR review is running (or retrying), the older review is discarded when it finishes ("superseded by a newer push") and the queued job reviews the new head. Undecided queue items for the same PR are replaced as before.

### Reviewer suggestions

`suggest_reviewers: N` (0 = off, max 10) appends up to N past contributors to a PR review comment, ranked by overlap between their expertise topics (from the project's contributor memory) and the PR's topics, then by submission count. The PR author and `ignore_authors` are skipped; contributors with no shared topic are never named. The handle is their forge login alias when known, otherwise their stored display name.

### PR memory

With `pr_memory` (default on) a PR review comment also lists the issues the PR says it closes (`fixes #N`, `closes #N`, `resolves #N`) and up to three earlier PRs of the project whose title and description are at least `duplicate_threshold` similar (same lexical measure as issue duplicates). Both lists are also stored in the queue item's detail.

### Job control

In **Jobs & events → Manage jobs & deliveries**, admins can cancel a *queued* job (status `cancelled`; a running job cannot be interrupted and finishes normally), move a queued job to the front with "Run next" (`POST /api/jobs/<id>/priority`, integer -100..100, higher runs first, default 0), or start one ready queued job immediately with **Run now** (`POST /api/jobs/<id>/run`). **Run now** works even with `--workers 0`, without polling or processing other queued jobs or approved publications. Only one manual job runs at a time per server; jobs waiting for a retry delay cannot be started early. Admins can also retry failed or cancelled jobs. Project admins can manage their own projects' jobs. These actions are audited. Running a job may contact configured forges and model providers.

### Scheduled issue sync

`sync_hours: N` queues a `sync_issues` job for the project when its last one (any outcome) is older than N hours. The check runs on the hourly maintenance tick, so the effective granularity is one hour. 0 (default) keeps sync manual.

### Rotating the secret key

Stop the server, then `rrm --data-dir D web rotate-key`. It generates a new key and re-encrypts every stored secret (project tokens, webhook secrets, LLM keys, channel targets/secrets, TOTP secrets) in one transaction; a value that does not authenticate under the current key aborts the run with nothing changed. With a key file, `secret.key` is replaced and the old key kept as `secret.key.prev` (delete it once the server works). With `$RRM_SECRET_KEY` the new key is printed and you must set the variable to it before starting. API tokens and sessions are hashes and unaffected. Backups taken before a rotation need the old key.

### Scheduled backups

`--backup-dir DIR` makes the hourly maintenance tick write `rrm-backup-<UTC timestamp>.tar.gz` (same content as `web backup`) when the newest one is older than `--backup-hours` (24), keeping the newest `--backup-keep` (7). The directory must be outside `--data-dir`; it is created 0700 and the archives hold `secret.key`. Each run, and each failure, is in the audit log. For an off-site copy give `--backup-command`, run after each new archive with `{file}` replaced by its path and no shell (for example `rclone copy {file} remote:rrm` or `aws s3 cp {file} s3://bucket/`); success and failure are audited (`backup_upload`, `backup_upload_failed`). The archive is not encrypted: choose an encrypted destination. `rrm web verify-backup FILE` checks an archive (safe members, `web.db`, SQLite integrity of every database) and `web restore` runs the same check before it writes anything.

### Notification retries

A failed delivery (network error, timeout, 5xx, 429/408) is retried after 5 s, 30 s and 5 min without blocking other channels; a 4xx rejection is final. The channel's last result shows only the final outcome. Retries live in memory, so a restart drops pending ones. "Send test" is a single attempt.

### OpenAPI

`GET /api/openapi.json` (no login) returns an OpenAPI 3.0 description generated from the server's route table: every path and method, path parameters, whether a session cookie or API token is required, and the least role (`x-required-role`). Request and response bodies are not schematised; they are described in this document.

### Sessions

Account → Signed-in sessions lists your sessions (start time, address, browser, expiry). You can sign out any one of them or all others; you cannot touch other users' sessions. These endpoints (`/api/me/sessions`) are session-only like the rest of `/api/me`, and ending sessions is audited.

### Recovery codes

Enabling two-factor shows ten single-use recovery codes once (`xxxxxx-xxxxxx`). At login a recovery code goes in the same "code" field as an authenticator code and is consumed; failures count towards the same lockout. "New recovery codes" (password required) replaces the whole set; disabling two-factor deletes it. Only hashes are stored.

### Diff in the queue

A PR review item has a **Diff** tab showing the diff the review was written against (from the project's review memory, first 300,000 characters), coloured by added/removed lines. It is loaded on demand from `GET /api/outbox/<id>/diff`.

### Queue shortcuts and bulk labels

![Overview: counts of assigned, waiting and failed results above the "Needs you" list](images/overview.png)

**Overview** shows assigned, pending and failed results. Select a row under **Needs you** to open that review directly. Expand **Activity & analytics** for trends, process metrics, webhook history and feedback. Its active-jobs and seven-day published counts link to the corresponding filtered lists; published results use decision time when publication time is absent.

![Review queue: the inbox on the left, the selected review with its findings on the right](images/review-findings.png)

The **Review queue** shows the inbox beside the selected review. On phones, tap a review to open it and **List** to go back. Choose **View in diff** to jump to a finding, **Draft** to edit the outgoing message, or **History** to compare earlier reviews. Unsaved changes stay in this tab while you move between reviews; **Save draft** writes them to the server. When the queue changes in the background, refresh from the inbox without losing the selection or draft.

`j`/`k` move between items, `x` selects, `Enter` opens the draft, `/` focuses search, and `a`/`d` approve/drop the selection after confirmation. Shortcuts are ignored while typing in a field. "Add labels" appends labels to every selected pending item (marking them edited); bulk actions are capped at 200 items.

### Browser test

`tests/test_browser.py` starts headless Chrome (skipped if `google-chrome`/`chromium` is missing), signs in with a harness session, opens every page plus a review's details and diff, uses the queue shortcuts, and fails on any uncaught script error or console error (including CSP violations). It speaks the DevTools protocol over a small stdlib WebSocket client, so it needs no extra packages.

`python deploy/docs_screenshots.py` retakes the pictures in `docs/images` with the same browser client, from a temporary `deploy/demo_seed.py` database. Run it after changing a page shown there.

### Compose and CI

`deploy/k8s/rrm.yaml` is a Kubernetes starting point: namespace, Secret, two PVCs (data and backups), a single-replica Deployment (`Recreate`, non-root, read-only root filesystem, `/healthz` probes), Service and Ingress. Edit the image, host name, `--public-url`, `--trusted-proxy` and the Secret before applying. It stays at one replica because the databases are SQLite files that need a block volume; the manifest was validated as YAML and the container flags were exercised with podman (`--read-only`, all capabilities dropped), but it was not applied to a cluster. The backup directory must be a separate volume from `/data` (the server refuses one inside it).

`deploy/compose.yaml` builds the image and runs it with a named volume, daily backups (7 kept) and the first admin taken from `$RRM_ADMIN_PASSWORD`: `RRM_ADMIN_PASSWORD=… docker compose -f deploy/compose.yaml up -d`. `.github/workflows/test.yml` runs the suite on Python 3.11–3.13 plus a syntax check of `app.js`.

## Inline review comments

With `inline_comments` on (default), findings that name a file and a line the diff shows are published as line comments: GitHub and Forgejo get one review with all comments, GitLab one discussion per comment (positioned from the MR's latest version), Bitbucket one inline comment each. The review text still lists every finding. If a forge refuses a comment, it is added to the review text under "Line comments" instead of being lost (GitHub/Forgejo reviews are atomic, so one refusal moves them all). The built-in heuristic reviewer now reports the line of its match. The CLI/`gh`-only path (no token) posts the plain review. Comments are stored in the queue item's `detail.inline` so you can see what will be sent.

## Review rules and large diffs

Per project: `review_guidelines` (up to 4000 characters, added to the reviewer prompt), `ignore_patterns` (finding pattern keys never reported), `min_severity` (drop findings below it). If every finding is dropped, the verdict becomes `approve` (still subject to `allowed_verdicts`). Dropped findings are filtered from the queued review and its line comments, but remain in the project's review memory.

`chunk_large_diffs` (default on): a diff longer than one prompt (32,000 characters) is reviewed in pieces split at file boundaries (an oversized single file is cut at line breaks); findings are merged and the worst verdict wins. Previously the tail of a large diff was silently truncated. `max_diff_bytes` still caps the total.

## Dismissing findings

On a pending or failed PR review, each finding has Dismiss/Restore. A dismissed finding is removed from the line comments and, unless you edited the text yourself, from the review body (which is regenerated; summary, memory and reviewer notes are kept). If you edited the text it is left as is and the UI says so. The finding is also marked `dismissed` in the project's review memory. API: `POST /api/outbox/<id>/findings {"finding_id", "dismissed": true|false}`.

## Re-review on request

A comment whose first line is `/rrm review` on a pull/merge request queues a fresh review (GitHub, GitLab, Forgejo/Gitea, Bitbucket; subscribe the webhook to comment events). On GitHub only owners, members and collaborators are honoured; other forges trust the signed delivery. A review already queued or running for that PR absorbs the command. Disable per project with `review_commands`.

In the queue, global and project admins can use **Re-review** on a PR or issue item to queue a fresh review or triage job. Its result appears as a new queue item; a newer result supersedes pending results of the same kind for the same target.

## Triage labels and missing information

- `label_vocabulary`: when set, labels suggested by the model must come from this list (matched case-insensitively; others are dropped, and the prompt names the list).
- `ask_missing_info`: bug-like issues (bug/crash/error wording or a `bug` label) are checked for a version, steps to reproduce and error output, with plain pattern checks that need no LLM. If something is missing, the triage comment asks for it and `needs_info_label` is added. Complete reports and non-bugs are left alone. With `needinfo_flag` and a Bugzilla tracker, publishing that comment also sets a `needinfo?` flag on the reporter (skipped if they already have one open; a flag Bugzilla refuses is recorded as `needinfo_error` and does not fail the publish). rrm also removes it (flag status `X`) when the reporter has commented since the request was published or the bug is closed. That check runs whenever the bug's webhook (`bug.modify`, `comment.create`) arrives, and at every poll for requests still open, so it works without webhooks if `poll_minutes` is set. The queue item records `needinfo_cleared`. It only touches needinfo flags addressed to the reporter we asked.

The new-project wizard shows a **Needinfo** step for Bugzilla projects that triage issues (other forges skip it); it asks whether to request missing information, set the flag, and the reminder/close delays (7 days each by default). The edit wizard has the same step (Bugzilla projects, or a project whose issue forge is Bugzilla); the options are no longer in the Issue triage policy section.

Reminders: with `needinfo_remind_days` set, a request still open after that many days gets a reminder comment queued for approval (`verdict` `needinfo_reminder`, text `needinfo_remind_message`). With `needinfo_close_days` set, a request still open that many days after its reminder was *published* gets a close proposal (`needinfo_close`, text `needinfo_close_message`) that resolves the bug as `INCOMPLETE`. Both are checked hourly, need `needinfo_flag`, are never auto-published, and are queued once per request (a dropped reminder is not re-queued, and no close is proposed until a reminder was actually published).

## Duplicate threshold tuning

Project administration sweeps thresholds 0.30–0.95 against what admins did with earlier triage results: approved duplicates (including hand-corrected ones) are positives, dropped duplicate flags are false positives, approved non-duplicates are negatives; auto-published items are ignored. With at least 10 such results containing both kinds, the best-F1 threshold (highest on ties) is suggested and can be applied in one click. `GET /api/projects/<id>/threshold`.

## Running several instances

Several server processes may share one data directory (for example behind a load balancer). Claims are atomic across processes; each instance heartbeats every 10 s, and work claimed by an instance silent for 30 s is returned to the queue (a clean shutdown releases its claims at once). Retention, backups, issue syncs and stale nudges run on one instance per interval (a lease). Per-process state is not shared: the `/metrics` webhook counters, the in-memory live-update stream (writes by other instances are noticed when a stream wakes up, within its poll interval) and the rate-limit counters. Keep the data directory on a local filesystem: SQLite WAL does not work over NFS.

## LLM usage budget

Every LLM call is counted per project and UTC day (calls, and input/output tokens when the provider reports them: OpenAI-style, Anthropic and Ollama). `daily_llm_calls` and `daily_llm_tokens` cap a day; the check runs before each call, so one call can overshoot a token cap. A job that hits the cap is requeued for just after midnight UTC without using up a retry attempt, and its note says why. Project administration shows today's usage and 30 days of history (`GET /api/projects/<id>/usage`); `/metrics` has `rrm_llm_calls_today` and `rrm_llm_tokens_today`. Heuristic (no-LLM) projects count calls only.

## Project roles

Besides the global role, a user can hold a role on one project (project administration, "Project roles"; `GET/PUT /api/projects/<id>/members`, `DELETE /api/projects/<id>/members/<user>`). The higher of the two applies on that project: a global viewer who is `approver` there can approve and drop its queue items and use bulk actions on them; `admin` there can edit its policy, credentials, members, sync and redeliver, and sees its webhook secret. Reading stays global, and creating or deleting projects, users, channels and the audit log stay global-admin. API tokens carry the same scoped rights as their owner.

## Policy import and export

Project administration → "Export settings" downloads `<slug>.rrm.json` (`GET /api/projects/<id>/export`): name, forge, repo, host, bot login, LLM provider/model/URL and the full policy. The forge token, LLM key and webhook secret are never included. "Import settings…" in project administration replaces that project's name, LLM choice, bot login and policy with the file (absent policy keys return to their defaults; repo, forge and credentials stay). "Import project…" under **Manage projects** creates a new project from a file under a new slug; add its token afterwards. API: `POST /api/projects/import {settings, slug}` or `{settings, project_id}`. Admin only; both are audited.

## Deleting a project and erasing a person

**Delete** (project administration, type the slug to confirm) removes the project, its jobs, queue, events, stored webhook deliveries and its whole memory folder (`projects/<slug>/`). Backups already taken keep their copy.

**Erase a person** (project administration → "Erase a person…", `POST /api/projects/<id>/erase {identifier, delete_content?}`) takes a login, name or e-mail address (case-insensitive, exact, at least 3 characters). In the project's memory it removes the matching contributor profiles, aliases and notes, and replaces the author on pull requests, issues, commits and mailing-list messages with `erased` (their mentions inside issue threads are redacted too). With `delete_content` those rows are deleted instead. In the web database it deletes stored webhook deliveries that mention them and redacts them from queued reviews and job payloads. The audit log records only a hash of the identifier. Other projects, backups and anything already published on the forge are untouched.

## Registering the webhook on the forge

Project administration → "Register webhook on forge" (`POST /api/projects/<id>/webhook`) creates the repository webhook pointing at `<public-url>/hooks/<slug>` with the project's secret and the events rrm handles (pull requests, issues, comments), or updates the one that already points there. It needs the server's `--public-url` and a forge token with webhook-admin rights (GitHub: `admin:repo_hook`; GitLab: `api` with Maintainer; Forgejo: repository write+admin; Bitbucket: webhook scope). A forge refusal is shown verbatim.

## Provisioning projects from an organisation

`rrm web provision` creates one project per repository of a GitHub or Forgejo organisation, a GitLab group (subgroups included) or a Bitbucket workspace, and prints what an admin has to set up on the forge. It talks to the running server with an admin API token (`$RRM_TOKEN`, server `$RRM_URL`, like `web queue`) and **only shows the plan unless you add `--apply`**.

```
export RRM_TOKEN=...            # Account → API tokens
export GITHUB_TOKEN=...         # may list the organisation (private repositories need it)
rrm web provision --forge github --org acme --include 'lib-*' --exclude 'lib-legacy' --topic python
rrm web provision --forge gitlab --org infra --host https://gitlab.example.org --preset Careful --disabled --apply
```

- **Filters:** `--include` / `--exclude` (globs on the name below the organisation, repeatable, case-insensitive), `--topic` (GitHub, GitLab), `--visibility public|private`, `--limit N`. Archived repositories and forks are skipped unless `--archived` / `--forks`. Listing is capped at 5000 repositories.
- **What each project starts with:** `--preset NAME` (a model preset of the server: LLM choice and policy), then `--policy-json FILE` over it, `--llm-key-env VAR`, `--project-token-env VAR` (forge token stored sealed on every project), `--bot-login`, `--slug-prefix`, and `--disabled` to create them switched off until the forge side is ready. Secrets are read from the environment and never printed.
- **Slugs** come from the path below the organisation (`a-z`, `0-9`, `-`, at most 40 characters, numbered when taken). Repositories that already have a project (same forge, repository and host) are listed as `exists` and left alone, so the command can be run again when the organisation grows.
- **`--register-webhooks`** also creates the webhook of every new project (it needs `--project-token-env` with a token that may administer hooks, and the server's `--public-url`). A failure is reported per project and does not stop the others; the exit text counts them.
- **The report** ends with the forge-side setup for the chosen forge: the bot account and its access, the token scopes, the webhook (URL `<public-url>/hooks/<slug>`, events, secret), the server's `--public-url`, and what is optional. Every project has its own webhook secret, so organisation-wide webhooks do not fit; register per project (page button or `--register-webhooks`).

The permission lists follow the forges' documentation and the calls rrm makes; they were not checked against live forges, and listing and creating were tested against a mock forge only.

## Running with FreeIPA

`deploy/freeipa/rrm-ipa-install` sets rrm up on a FreeIPA **client**, a host enrolled with `ipa-client-install` (do not run it on an IPA server) with a valid `kinit admin`. It reads realm, base DN and the `server` entry from `/etc/ipa/default.conf` and then:

- creates the IPA groups `rrm-admins`, `rrm-approvers`, `rrm-viewers` (`--group-prefix` changes the names; `--admin-user UID`, repeatable, adds members to the first);
- creates the service `HTTP/<fqdn>` and asks the IPA CA, through certmonger (`ipa-getcert`), for the web server's certificate; certmonger renews it and restarts `rrm-web` (`--tls-cert/--tls-key` use your own instead; `--skip-ipa` makes no IPA calls at all);
- creates the `rrm` user, optionally installs rrm from a source tree into `/opt/rrm` (`--source DIR`), and writes `/etc/systemd/system/rrm-web.service` with HTTPS on `--port` (9443), `--public-url`, and LDAP sign-in: `ldaps://<ipa server>`, user DN `uid={user},cn=users,cn=accounts,<basedn>`, CA `/etc/ipa/ca.crt`, and a role map from the three groups (users in none of them sign in as viewers);
- writes `/etc/rrm/rrm.env` (mode 0600) with a random password for a local break-glass admin `rrm-admin`, created on first start, and enables the service (`--firewall` also opens the port).

`--dry-run` prints every command and file instead; `--root DIR` puts the files under DIR. Running it again keeps what exists (groups, service, certificate, the password).

Limits: it installs no packages, and it does not create or change IPA users. The certificate is signed by the realm's CA, so a forge outside the realm will not trust the webhook endpoint; put a proxy with a public certificate in front, or use polling. The tests run it against fake `ipa`/`ipa-getcert`/`systemctl` and check that `rrm web serve` parses the generated command line; it was also run on an enrolled client (Fedora 45 containers from ci-freeipa, master and client separate): the service started with a certificate from the IPA CA, IPA users signed in over LDAP, and `rrm-admins` membership gave admin and no group gave viewer. A rerun changed nothing. Not tried: replicas, `--firewall`, certificate renewal, `rrm-approvers` on a client, SELinux enforcing.

## Single sign-on (OpenID Connect)

```
RRM_OIDC_CLIENT_SECRET=... rrm --data-dir D web serve --public-url https://rrm.example.org \
    --oidc-issuer https://idp.example.org --oidc-client-id rrm [--oidc-default-role viewer] [--oidc-allowed-domain example.org]
```

Register `<public-url>/api/oidc/callback` as the redirect URI at the identity provider. The sign-in page then shows "Sign in with single sign-on". It uses the authorization-code flow with PKCE, a one-use `state` kept in the database and bound to the browser by a cookie, and a `nonce`. The ID token's RS256 signature is verified against the issuer's JWKS (keys are cached and refetched once on an unknown `kid`; other algorithms, including `none`, are refused), and its issuer, audience, expiry and nonce are checked, and an unverified e-mail address is refused. The first sign-in creates a user named after the e-mail (else `preferred_username`, else the subject) with `--oidc-default-role`; change roles on the Users page. An existing local user with the same name is never taken over (sign-in is refused). With `--oidc-role-claim groups --oidc-role-map rrm-admins=admin,devs=approver` the role comes from the token's group claim at every sign-in (highest match wins, no match gives the default role), so demotion at the issuer takes effect at the next login. Two-factor prompts are left to the identity provider; password login stays available for local users.

The ID token's signature is not verified: it arrives straight from the issuer's token endpoint over TLS, which OpenID Connect Core allows instead. The issuer must be `https://` (plain http only for localhost).

## GitHub App credentials

Instead of a personal access token, a GitHub project can use a GitHub App: project page → "GitHub App" (App ID, Installation ID, private key PEM), or `github_app: {app_id, installation_id, private_key}` in the project API (`{}` removes it; an empty `private_key` keeps the stored one). rrm signs a short-lived JWT with the key and exchanges it for an installation token (valid an hour, cached and renewed a minute before it expires), so the bot acts as `<app>[bot]` with only the permissions the app was given. The app takes precedence over a stored token. The key is encrypted like other secrets, never returned by the API and never part of a settings export. Signing uses the `openssl` binary, which must be on the server's `PATH`.

## Comparing reviews

When a pull request is reviewed again (new commits, `/rrm review`, re-review), the queue item's "Compare with the previous review" (`GET /api/outbox/<id>/compare`) lists the findings that are new, resolved and still open against the previous review of the same pull request. A finding is identified by its pattern and file, so moved lines do not count as changes.

## Dashboard trends

The dashboard shows daily bars for the last 30 days: webhook events, reviews, triage results, published, dropped and failed jobs. `GET /api/stats/trends?days=<1-365>&project_id=<id>` returns the same series (one value per UTC day, oldest first).

## Localisation

The UI picks its language from the browser (`en`, `de`, `fr`, `es`) and the "Language" selector in the user menu, which stores the choice in the browser. Translations live in `src/rrm/web/static/i18n.js`, keyed by the English text: an untranslated string stays English, so a catalogue can grow gradually. To add a language, add a catalogue and a `LANGS` entry. A sentence with values in it is one entry with `{name}` placeholders, for example `{n} selected`. The whole interface is translated, including help texts, dialogs and the rules on the Workflow page. Server error messages, default comment texts posted to the forge, the CLI, and names used in the configuration (roles, verdicts, severities, modes such as `manual` and `auto`) stay English. All catalogues cover the same strings (checked by a test) but have not been reviewed by native speakers.

## Polling mode

For a server the forge cannot reach (no public webhook URL), set the policy `poll_minutes` (1–1440; project page → "Poll the forge every"). The worker then lists open pull requests (and issues, when triage is on) on that schedule and runs anything new through the same policy as a webhook: a new PR is reviewed, a PR whose head commit changed is re-reviewed (if `review_on_update`), a new issue is triaged. Polling is REST only and honours the forge rate-limit backoff. The first poll of a project only records what is already open, so switching it on never floods the queue; a PR a webhook already handled is baselined rather than reviewed twice. Polls appear in the events log as `poll` events with ids like `poll:pr:<ref>:<sha>`. Only the newest 100 open PRs and 100 open issues are considered. Failures are audited as `poll_failed`. Several instances sharing a data directory poll once (lease).

## Container smoke test

`deploy/smoke.sh` builds `deploy/Containerfile` (or the file named in `CONTAINERFILE`, e.g. `deploy/Containerfile.fedora`) with podman or docker, starts it, and checks `/healthz`, the admin login, project creation, a signed webhook and that `openssl` (needed for GitHub App signing) is in the image. It needs a container runtime and network for the base image, so it is not part of the pytest suite. When podman's Quadlet generator is installed it also checks that `deploy/quadlet/` generates `rrm.service`. The GitHub workflow runs it for both Containerfiles on an Ubuntu runner (its podman has no Quadlet generator at that path, so the Quadlet check is skipped there; Fedora is covered by the Fedora base image only).

## Incremental re-review

With the policy `incremental_review` on, a re-review after a push compares each file's diff with the one the last review recorded (`file_hashes` in the queue item). Only files whose diff changed go to the model; findings on unchanged files are carried over (and keep the verdict from becoming `approve`), and the summary says so. A push that changes nothing is skipped ("no file changed since the last review"). The first review of a PR, and every `/rrm review` comment, cover the whole diff. A rebase onto a moved base alters the diffs of otherwise untouched files, so those are reviewed again, which costs more but is never wrong.

## Patch hygiene

Policy `patch_hygiene` adds a "Patch hygiene" note to the review (and `hygiene` to the queue item's detail) without using the model: commit subjects over 72 characters, empty messages, `fixup!`/`squash!`/WIP subjects, a missing blank line before the body, and, in the diff, added lines with trailing whitespace, conflict markers and mixed tab/space indentation. With `require_signoff`, commits without a `Signed-off-by:` trailer are flagged too. Commit data comes from the forge REST API (GitHub, GitLab, Forgejo/Gitea, Bitbucket); where it is unavailable only the diff checks run. Notes never change the verdict. With incremental review the diff checks cover the whole PR.

## CI context

Policy `ci_context` reads the PR's CI results from the forge REST API (GitHub check runs, Forgejo/Gitea commit statuses, the newest GitLab pipeline, Bitbucket statuses). Failing check names are added to the model's guidelines, and the review gets a "CI failing: …; pending: …" line. The results are also kept in the queue item (`ci`). If the status API fails the review goes ahead without them.

## Linked-issue check

Policy `check_linked_issues` judges the issues a PR says it closes ("fixes #12") against the project's synced issues: one that is already closed, or whose wording shares almost nothing with the PR's title and description, is listed under "Linked issues" in the review. `require_linked_issue` also flags a PR that links none. Issues that were never synced are not judged.

## Suppression from feedback

Policy `suppress_after_dismissals` (0 = off) learns from dismissed findings: once admins have dismissed a finding pattern (`pattern_key`) in that many earlier PR reviews of the project (the latest 500 are examined), new reviews leave it out and say so. The patterns are recorded in the queue item as `suppressed_patterns`. Restoring a dismissed finding lowers the count again, and `ignore_patterns` still works as a fixed list.

## Policy backtest

`POST /api/projects/<id>/backtest` with `{"policy": {fields to change}, "limit": 500}` replays the project's latest queue items under the changed policy (merged over the current one and validated; nothing is saved, no model is called) and reports how many would have been auto-published before and after, how many of the newly auto-published items admins had dropped, changed verdicts and removed findings, plus up to 20 examples. Project administration has a "Policy backtest" panel for it. Findings the current policy already filtered out are not stored, so only a stricter filter can be simulated.

## Cross-project duplicates

Policy `cross_project_duplicates` lists project slugs whose synced issues are also searched for duplicates of a new issue. Matches from another project are named `slug#N` (for example "duplicate of other#12") in the candidates, the comment and the queue item's `duplicate_of`; unknown slugs and the project itself are ignored, and an unreadable store is skipped with a warning. Any admin of a project can name any other project here, so it exposes titles of those issues in comments: list only projects that are public anyway. With `comment_close`, a cross-project duplicate closes the issue the same way a local one does.

## Reviewer assignment

With `suggest_reviewers` above 0 and `assign_reviewers` on, publishing a PR review also asks the suggested reviewers to review (GitHub and Forgejo `requested_reviewers`; GitLab after looking up user ids). It is one step of the publish, so a retry never asks twice. A refusal (not a collaborator, unknown user, Bitbucket) is recorded as `reviewers_error` on the queue item and does not fail the publish. Suggested handles come from contributor aliases, so they are forge logins only when the project's history recorded them.

## Spam, priority and stale close

- `spam_action` (`off`, `label`, `close`): a new issue with spam vocabulary, or three or more links and little text, is not duplicate-checked. It gets a silent queue item (verdict `spam`) that applies `spam_label` and, with `close`, closes the issue. These items are never auto-published, so an admin always confirms. It is a heuristic with no model behind it; expect false positives on link-heavy reports.
- `priority_rules`: entries `label:keyword|keyword`, for example `priority-high:crash|data loss`. The first rule whose keyword occurs in the title or body adds its label to the triage result.
- `stale_close_days`: an open issue that was nudged (stale reminder published) and is still idle after this many days gets a close proposal (verdict `stale_close`, message `stale_close_message`). Never auto-published; once per idle period. A queued reminder or close proposal is dropped (`decided_by` "system (issue changed)", audit `followup_retired`) when the issue gets activity or closes; needinfo reminders are dropped when the issue closes or the request is cleared. The new-project wizard asks for the stale and escalation settings; the audit log records `stale_nudge`, `stale_close`, `needinfo_reminder`, `needinfo_close`, `escalated` and `sla_breach`.

## Patches by e-mail

`POST /hooks/<slug>/mail` takes a raw RFC 822 message (for example from a procmail or `mailman` pipe) signed with the project's webhook secret: header `X-RRM-Signature: sha256=<hmac-sha256 of the body>`. A message with a plain-text patch and no `In-Reply-To` queues a PR review keyed by its Message-ID; replies and mails without a patch are logged as ignored.

The review goes through the normal queue and policy. On approval it is sent (it is not posted to a forge) as a reply to the sender, with `mail_reply_cc` (for example the list) in copy. It uses the `RRM_SMTP_*` settings of the e-mail channels. Incremental review and CI context do not apply; hygiene checks run on the diff only. Each message is reviewed alone, so a patch series gets one review per patch, and only plain-text bodies are read.

## Gerrit and Azure DevOps

Both forges are review-only: issue sync and triage are not available (sync jobs are skipped; "Test connection" lists open reviews instead). Reviews are posted as comments; no vote or approval is cast. Webhook registration is manual (the project page shows the steps).

| | Gerrit | Azure DevOps |
|---|---|---|
| `repo` | project name (must contain a `/`) | `project/repository` |
| `host` | Gerrit base URL | `https://dev.azure.com/<organisation>` |
| token | `user:HTTP-password` | personal access token |
| webhook auth | header `X-Webhook-Token` = webhook secret (the webhooks plugin cannot sign, so add it in a proxy) | Basic auth, password = webhook secret |
| events | `patchset-created`, `change-merged`, `change-abandoned`, `comment-added` | PR created, updated, commented on |

Events for other repositories of the same Gerrit/Azure instance are ignored. Azure has no unified-diff endpoint, so the diff is rebuilt from file contents (at most 100 files per PR); a Gerrit change is reviewed at its current patch set. CI context reads Azure PR statuses; Gerrit CI is not read.

## LDAP sign-in

`--ldap-url ldaps://ldap.example.org --ldap-user-dn 'uid={user},ou=people,dc=example,dc=org'` lets directory users sign in on the normal form. The server binds as the user (simple bind; a login name is DN-escaped and an empty password is refused) and reads that entry's `memberOf`. `--ldap-role-map 'cn=rrm-admins,ou=groups,dc=example,dc=org=admin;cn=devs,...=approver'` (`;`-separated, highest match wins, re-evaluated at each sign-in) and `--ldap-default-role` decide the role. First sign-in creates the account. Local password accounts are tried first and never taken over: a name that exists locally is not sent to the directory. Directory users skip the local 2FA prompt. Use `ldaps://`, or `ldap://` with `--ldap-starttls` (`--ldap-ca-file` for a private CA); plain `ldap://` logs a warning because passwords travel in clear. Limits: the DN comes from a template (no search-then-bind), no referrals, no SASL; tested against a fake directory only, not a real server.

## SCIM provisioning

`--scim-token T` (or `$RRM_SCIM_TOKEN`; off without it) serves SCIM 2.0 at `<public-url>/scim/v2` (`Users`, `ServiceProviderConfig`), authenticated by that bearer token. Point Okta, Entra ID or Keycloak's SCIM connector at it. POST creates an account with no usable password and the role from `roles[0].value` (viewer, approver or admin) or `--scim-default-role`; the user then signs in through OIDC or LDAP, which adopts the provisioned account by user name. `active: false` (PUT or PATCH) deactivates at once: sessions are deleted and sessions, API tokens, password and single sign-on logins are refused. DELETE removes the account. SCIM sees only accounts it created; local, LDAP and OIDC accounts return 404, and the last admin cannot be deactivated or deleted. Limits: Users only (no Groups; map groups to roles in OIDC/LDAP instead), filter `userName eq "x"` only, PATCH handles `active`, `userName`, `externalId` and `roles`. Tested with a scripted client, not a real IdP.

## Passkeys

With `--public-url` set (the host name becomes the WebAuthn relying-party id and must match what the browser sees), each user can add passkeys under Security and then use "Sign in with a passkey" on the login page, usernameless (discoverable credentials). A passkey login skips the 2FA code; the password stays valid. Challenges are single-use and expire after 5 minutes; origin, RP id, user presence, the signature and the authenticator's sign counter are checked (a counter that does not advance is rejected as a cloned key); failed attempts count towards the login throttle. Deactivated accounts cannot use passkeys. Limits: ES256 (P-256) credentials only, which platform authenticators and FIDO keys provide; attestation is not requested or checked. Verified with a scripted authenticator in the tests; not exercised with a real browser or security key.

## Model presets

A preset is a named, reusable model setup: provider, model and base URL, plus the model-related policy: `second_model`, `lenses`, `lens_models`, `synthesis_model`, `lens_synthesis`, `lens_preflight` and the prices (`llm_price_in`, `llm_price_out`, `llm_prices`). On a project's Model step (new-project wizard and project page) "Start from a preset…" fills those fields, which you can still change before saving, and "Save as preset" stores the current fields under a name (the same name replaces the preset). The Projects page lists the presets, and admins can create ("New preset"), edit (including renaming) and delete them. A rename may not take another preset's name; renaming or editing does not change projects that used the preset.

Admins can share presets between servers with "Export presets" (a JSON file, format `rrm-presets/1`: names, descriptions, LLM choice and policy; no keys, no ids) and "Import presets…" on the Projects page. An import is checked as a whole: one invalid preset rejects the file. Presets whose name already exists are skipped, or replaced if you confirm the overwrite prompt (`overwrite: true`); at most 100 per file.

Applying a preset copies its values: later edits or deletion of the preset do not touch projects that used it. A preset never holds an API key (each project has its own) and sets nothing else of the policy. Everyone can read presets; only admins save and delete them (`GET/POST /api/presets`, `PUT/DELETE /api/presets/<id>`, `GET /api/presets/export`, `POST /api/presets/import`; saves and deletes are in the audit log).

OpenAI and Anthropic clients send an API key if configured (including through the provider's environment variable); otherwise they send no authentication header. The model endpoint may still require authentication and reject an unauthenticated request.

## LLM cost

Set `llm_price_in` and `llm_price_out` (price per million tokens, in whatever currency you use) in the project policy and the usage panel shows spend per day, `/metrics` exposes `rrm_llm_cost_today`, and `daily_llm_cost` caps the day's spend: past it, jobs wait until midnight UTC exactly like the call and token budgets. Cost is computed from the tokens the provider reports, at the prices current when you look (changing a price re-prices history); there is no currency conversion or provider price list.

`llm_prices` (`model: price_in price_out` per line) prices other models on their own, such as the ones in `lens_models`, `synthesis_model` and `second_model`; a model without an entry costs the two default prices. Tokens are recorded per model from the day this was added; earlier usage is priced at the default prices.

## Process metrics and SLA

The dashboard's "Review process" table shows, per project over 30 days, the median and 90th-percentile hours from a result being queued to an admin's decision (auto-published items are excluded), the median hours from decision to publication, the backlog and its oldest item, and SLA breaches (`GET /api/stats/process?days=N`). Set `sla_hours` in the policy and every result still pending after that long raises one `sla_breach` notification (subscribe a channel to the event; it is checked with the other maintenance work, roughly every cleanup interval). `/metrics` adds `rrm_outbox_oldest_pending_age_seconds` and `rrm_outbox_sla_breached` per project for alerting. The SLA clock is wall time: no business-hours calendar.

## Saved queue filters

In **Review queue → Filters**, "Save this filter" stores the current status, project, assignee and search under a name; the "Saved filters" menu applies one and the second menu deletes one. Filters are private to the signed-in user (`GET/POST /api/me/filters`, `DELETE /api/me/filters/<id>`; saving a name again replaces it; 50 per user).

## Browser notifications

Under Security, "Desktop notification…" asks the browser for permission and, once granted, shows a notification when the pending count rises while the tab is in the background (clicking it opens the queue). It rides on the live update stream, so it works only while the page is open in some tab; there is no push service. The setting is stored per browser (localStorage). Not covered by automated tests (browsers refuse the permission prompt in headless mode); `app.js` loads and renders in the existing browser test.

## Findings inline on the diff

In a PR review's detail the **Diff** tab shows each finding as a note directly under the line it points at (new-file side; the same lines that inline forge comments can target). Findings without a file or line, or outside the diff, appear only in the **Findings** tab. Rendering is client-side from the stored findings and diff.

![Diff tab: each finding is shown under the line it is about, with Dismiss and Edit](images/review-diff.png)

## Accessibility

Keyboard: skip link, focus moves to the page heading area on navigation, visible focus rings, queue shortcuts (j/k/x/Enter/a/d); the diff is a focusable scrollable region; findings' Dismiss/Restore buttons and row checkboxes carry descriptive names; errors are announced as alerts, other toasts politely; `prefers-reduced-motion` disables animation; light/dark themes follow the system. This was a manual review of the markup, not an audit with assistive technology or an automated checker.

## Outbound request and prompt-injection safeguards

**URLs.** Forge, webhook/Slack, OIDC and GitHub App requests all go through `rrm.urlguard`: only `http(s)`, never link-local or unspecified addresses (cloud metadata at 169.254.169.254), and every redirect is re-checked. `--block-private-urls` additionally refuses loopback and private networks; leave it off if your forge or IdP lives on one. Limits: the hostname is resolved once by the guard and again by the HTTP client, so DNS rebinding is not covered (use an egress firewall for a hard guarantee), and LDAP/SMTP/backup-command targets are not HTTP and are not guarded.

**Prompts.** The review and triage prompts tell the model that diffs, descriptions and issues are untrusted data, and the diff is wrapped in a code fence longer than any backtick run inside it. A set of tripwires (`ignore previous instructions`, role overrides, verdict steering, chat-template markers; added diff lines, titles, descriptions, issue text) marks the result "held": it is never auto-published and the queue shows a warning. These are heuristics; a determined attacker can phrase around them, which is why the model's output only ever becomes a queued, human-approvable result.

## Load check

`pytest tests/test_web.py -k webhook_burst` sends a burst of signed deliveries (each twice) from 8 threads against a real server and asserts that every PR got exactly one job and one result. `RRM_LOAD_N=1500` ran in about 17 s here (fake forge and heuristic reviewer, so this measures intake, queueing and the database, not LLM latency). It is a correctness check under concurrency, not a capacity plan; multi-process SQLite sharing is covered by `tests/test_multi_instance.py`.

## Repository context

With the policy switch `repo_context`, the review prompt also carries the changed files as they are at the PR head and, when they exist, conventional test files (`test_x.py`, `x_test.go`, `x.test.ts`, `x.spec.ts`, `tests/test_x.py`), up to `repo_context_bytes` characters (default 24 000), at most 8 changed files and 24 requests per review. Supported over REST on GitHub, GitLab and Forgejo/Gitea; other forges and mail submissions review the diff only. Unreadable, missing or binary files are skipped. The text is marked as untrusted in the prompt. Callers of changed functions are not searched for: only the files named in the diff and their likely tests.

## Per-path review rules

`path_rules` holds one rule per line, `glob: guideline` (for example `src/auth/*: check session fixation`). A rule's text is added to the reviewer prompt, after the project-wide guidelines, when at least one changed file matches its glob. Globs use `fnmatch`, so `*` also crosses `/`. Lines without a glob and a text are rejected when the policy is saved.

## Static-analysis results

CI can upload a SARIF 2.1.0 report for a pull request: `POST /hooks/<slug>/sarif?ref=<PR number>` with the report as the body and the header `X-RRM-Signature: sha256=<HMAC-SHA256 of the body with the project's webhook secret>` (the same scheme as mail ingestion). The latest upload per PR is kept (at most 500 results). When the PR is reviewed, results on its changed files (up to 40) are added to the prompt as tool output that may contain false positives. Upload before the PR event or before pushing the next commit: a review already done is not redone by an upload.

## Suggested changes

With the policy switch `suggested_changes`, the reviewer is asked to end a finding's suggestion with a ```` ```suggestion ```` block when the fix replaces exactly the line the finding points at. On line comments the block starts its own line, so GitHub and GitLab show an "apply suggestion" button; Forgejo shows plain code. In the review body (where nothing can be applied) the block is shown as inline code. The model's replacement is not checked against the file: an admin sees it in the queue before publishing, and it only applies if the author clicks it.

## Review evaluation

`rrm web eval-review dataset.json [--provider heuristic|openai|anthropic|ollama --model M --api-key K --guidelines "..."]` reviews labelled diffs and reports recall (expected findings met), precision (findings that met an expectation) and verdict accuracy, per case and overall. Run it before and after changing guidelines or the model to compare. The format is in `rrm.web.evalreview`; `docs/examples/review-eval.json` is a two-case sample. Matching is by file and keyword, so it measures whether known problems are caught, not whether other findings are wrong: a real defect outside the labels counts against precision.

## Second opinion

Setting the policy `second_model` (another model name on the project's provider and key) reviews each PR twice. A finding is kept only when the second review reports one in the same file and category; the verdict is the milder of the two; findings the second model did not confirm are listed in the item's detail and the item is never auto-published. Costs twice the LLM calls (the budget counts both). The first review is the one stored in the review memory; the second is not persisted.

### Review lenses and skills

Policy `lenses` lists angles to review a PR from: the built-in `correctness`, `security`, `tests`, `api-compat`, `performance`, `maintainability`, or the name of a **skill** installed on the server. Each lens is one model run (with `chunk_large_diffs`, per diff piece); up to `--lens-concurrency` (default 3) lenses of a PR run at the same time, and a lens that fails fails the review (the job is retried). The results are merged: the worst verdict wins, and findings of different lenses about the same file and spot (within 3 lines, same pattern or similar wording) become one, listing the lenses in its evidence refs (`lens:security`). With `lens_synthesis` (default on) two more model calls follow, as in taba: *deduplication* (the model groups findings that describe the same defect in the same file; the most severe wording of a group survives) and *synthesis* (the model writes the summary and orders the findings). Neither can write, add, change or drop a finding: the model only names finding ids, an invalid reply gets one repair round, and a pass that still fails leaves the findings as they were (the reason is kept in the stored raw response). Unlike taba, deduplication runs first so the summary covers each defect once, and findings of an earlier review of the same PR are not part of it. Policy `lens_models` (`lens: model` per entry) runs single lenses on another model of the project's provider and key, and `synthesis_model` does the same for the deduplication and synthesis calls; everything else uses the project's model. Empty `lenses` (default): one general review. The `second_model` review stays a single general pass.

Skills use the layout of [taba](https://github.com/rjeffman/taba), so kits such as [ipa-review-kit](https://github.com/rjeffman/ipa-review-kit) work unchanged: `<dir>/<name>/SKILL.md` (frontmatter `name` equal to the directory, `description`; the body replaces the lens prompt) and `<dir>/<name>/scripts/`. A skill named like a built-in lens replaces it. Start the server with `rrm web --skills-dir DIR` (repeatable).

- Every **executable** script becomes a model tool `run_<skill>_<script>` with one text argument (stdin). 30 s per call (`--skill-timeout`), output capped at 16 KiB, 24 calls per lens run; after that the model gets one last round without tools.
- Policy `lens_preflight` entries `skill: script [args]` run before the lens's first model round (`sh script`, `--preflight-timeout`, default 600 s); the output is given to the model as fact and cannot be re-run. A failing or timed-out script is not fatal; its output says so.
- Scripts run in `--skills-cwd` (default: a temporary directory per review) with `TABA_REVIEW_MODE`, `TABA_DIFF_FILE` (the diff), `TABA_DIFF_BASE`, `TABA_DIFF_HEAD`, and `RRM_PROJECT`, `RRM_FORGE`, `RRM_REF`. The server's own `RRM_*` variables are not passed on.
- Skills may answer in taba's finding shape (`title`, `problem`, `evidence`, `recommendation`, `confidence`, `category`); `question` findings need high confidence. A finding whose quoted `evidence` is not in the diff, the repository context, the preflight output or a tool result is demoted to an info-level question.

:::warning Skills are trusted code
Skill scripts run on the server host with the server's rights. Only installers of the server choose what is in `--skills-dir`; a project admin can only select among those skills by name. The diff, descriptions and quoted logs reach scripts only as data (stdin, the diff file). rrm has no checkout of the PR: a script that needs the PR head fetches it itself from `TABA_DIFF_HEAD`, `RRM_PROJECT` and `RRM_FORGE`.
:::

## Pull request labels

`pr_label_rules` (`label:glob|glob`, for example `area/docs:docs/*|*.md`) labels a PR with every rule that matches at least one changed file, when its review is published. Supported on GitHub, GitLab and Forgejo; a forge that refuses the label does not fail the publish (the reason is stored as `labels_error` on the result). Issues keep their separate model-suggested labels (`triage_labels`, constrained by `label_vocabulary`, plus `priority_rules`). Labels are not created for you: the forge must already know them (GitHub creates unknown ones, GitLab does too, Forgejo requires them to exist).

## Release-notes draft

`GET /api/projects/<id>/release-notes?days=14` (also a panel on the project page) lists the pull requests whose reviews were published in the period as a Markdown draft, one bullet each (latest review per PR), grouped under the item's first label (see `pr_label_rules`) and "Other changes". No model is involved, so nothing is invented. "Reviewed" stands in for "merged": the forge's merge state is not tracked, so a PR reviewed but never merged appears too. Edit the draft before use.

## Issue-to-PR links

With `link_prs_to_issues`, a triaged issue gets a "Related pull requests" note (up to three) naming PRs this project has reviewed that say they close it ("fixes #N" in the title or description; listed first and marked) or whose wording is at least `duplicate_threshold` close to it. It is part of the issue comment, so it is also posted when nothing else would be said; the matches are in the item's detail as `related_prs`. Only PRs already in the review memory are searched. The other direction (a PR naming the issues it closes) is the existing "Closes" note.

## Approving on the diff

Under a pending PR review, each finding note in the Diff view has **Drop** (same as Dismiss in the table) and **Edit** (rewrites the finding text). An edit updates the review body (unless you edited it by hand) and the line comment that will be posted; the dismissal state is unchanged and the edit is audited as `finding_edit`. `POST /api/outbox/<id>/findings` takes `{"finding_id", "message"}` for an edit. The findings table is not refreshed after a Drop/Edit made on the diff; reopen the item to see it.

## Comment threads

With `track_replies` (off by default), a comment by the pull request's own author on GitHub or Forgejo that says it is fixed ("fixed", "done", "addressed", "resolved") or will not be ("won't fix", "by design", "intentional", "not a bug", "false positive") marks the findings of the project's last published review of that PR as `fixed` or `wontfix` in the review memory (dismissed findings are left alone). "Not fixed yet" and similar are ignored, as is anything else; other people's comments never count. This is a keyword match over the whole comment and applies to the review as a whole, not to one finding; replies to individual inline comments are not followed. The change is audited as `reply_fixed` / `reply_wontfix`.

## Assignment and escalation

`assign_to` (usernames) gives each new pending result to the listed active user with the fewest pending items (ties: first listed); unknown or deactivated names are skipped. Anyone with the approver role can reassign a pending or failed item from its details ("Assign to me" / "Assign to…", `POST /api/outbox/<id>/assign {"assignee": "name"}`, empty to unassign; audited as `outbox_assign`). The queue filters on **Assigned** (`assignee=me|none|<user>`). Assignment is routing only: it does not restrict who may approve.

`escalate_to` and `escalate_after_hours` hand an item still pending after that long to the least-loaded user of `escalate_to` and raise one `escalated` notification (a new channel event) for it; this runs with the other maintenance work, so it is checked roughly every cleanup interval. Each item escalates once. The queue list shows quorum progress ("1 of 2 approvals") on pending items. The wizard asks for approvals, closing approvals, escalation and the SLA. Not covered: CODEOWNERS-aware routing, on-call calendars, out-of-office handling.

## Approval quorum

`approvals_required` (1–5, default 1) is the number of distinct approvers a pending result needs. Each Approve (single or bulk) is a vote, recorded in the item's detail and audited as `outbox_approve_vote`; the same person cannot vote twice (409), and the last vote publishes. Editing the body, labels or close flag clears the votes. `close_approvals_required` raises the number for results that close an issue (four-eyes) — the larger of the two applies — and above 1 such results are never auto-published. Drop needs one person; "requeue" of a failed item and auto-published items skip the quorum. Roles still apply: only approvers and admins can vote.

## Scheduled digests

`digest` = `daily` or `weekly` (default `off`) sends the project's summary through every channel subscribed to the `digest` event: items waiting (and the oldest), published and dropped in the period, SLA breaches raised, failed jobs, and LLM calls, tokens and cost (cost only when prices are set). It is produced by the maintenance pass, so it goes out within one cleanup interval of becoming due; the time of the last digest is the `digest` audit entry for the project, so audit retention shorter than the period would resend it. One digest per project, not combined across projects; no fixed hour of day.

## Teams and quotas

Admins create teams under **Users & teams → Teams** (`/api/teams`). A project joins a team through its **Team** field. Team members hold their team role on every project of the team (the higher of project role and team role wins). Two quotas, `0` meaning unlimited:

- `max_projects`: a project cannot be created in or moved to a team that has used it up.
- `daily_llm_tokens`: tokens (in + out) across all the team's projects per UTC day. Once used up, jobs are deferred until midnight like the per-project budget.

Deleting a team keeps its projects, without a team.

## Event log API

`GET /api/audit/feed?after=<id>&limit=<n≤1000>&action=<name>` (admin role or API token) returns the audit log oldest-first as `{"items": [...], "next": <id>}`. Poll with `after=<next>` to consume it exactly once. Signing is not applied to responses; use TLS and the token, or the HMAC-signed outbound `channels` for push.

## Secrets from a vault

The forge token, webhook secret and LLM API key may be references instead of values: `env:NAME` (environment variable) or `file:/path` (file contents, trimmed). References are resolved on every read, so rotating the value behind them needs no save or restart. This covers Kubernetes Secrets (env or mounted), and Vault or AWS Secrets Manager through an agent/sidecar that writes a file. There is no built-in Vault or AWS API client. The GitHub App private key and channel secrets stay stored values.

## Helm chart

`deploy/helm/rrm`: `helm install rrm deploy/helm/rrm --set host=rrm.example.org --set image=registry/rrm-web:1 --set adminPassword=...` (or `--set existingSecret=<name>`). Same shape as `deploy/k8s/rrm.yaml`: one replica, `Recreate`, two PVCs, Ingress. The chart has not been rendered with Helm here (not installed); only a test checks that its templates use defined values.

## Slack buttons

With `RRM_SLACK_SIGNING_SECRET` set (the Slack app's signing secret), `outbox_pending` messages to Slack channels carry **Approve** and **Drop** buttons. Set the app's Interactivity request URL to `<public-url>/integrations/slack`. Requests are verified by signature and timestamp (5 minutes). The Slack username must equal an rrm username with at least the approver role on the project; quorum rules apply. Not tested against a real Slack workspace.

## Jira and Linear

Channel kinds `jira` and `linear` create a ticket for every event the channel subscribes to (typically `escalated`, `sla_breach`, `job_failed`). Jira: target `https://site.atlassian.net/PROJECTKEY`, secret `email:api-token` (Jira Cloud, REST v2, issue type Task). Linear: target is the team id, secret the API key. One-way: tickets are not synced back, and nothing prevents duplicates when an event repeats. Not tested against live Jira or Linear.

## Command-line client

`rrm web queue [--status pending]`, `rrm web show ID`, `rrm web approve ID`, `rrm web drop ID` talk to a running server with an API token (`--token` or `$RRM_TOKEN`, create it under Account → API tokens; `--url` or `$RRM_URL`). Role rules and approval quorum apply as for the UI.

## Gerrit and Azure line comments

Both already posted line comments. Now `suggestion` blocks (which they cannot apply) are shown as a plain "Suggested replacement" code block, and Gerrit, which rejects the whole review when one path or line is not in the change, retries as a summary-only review with the line comments folded in.

## Workflow page

Administrators can open **Manage needinfo** to select requests and access reminder, request and audit actions; the project, reporter and state filters carry over.

`#/needinfo` (API: `GET /api/needinfo`) lists every Bugzilla needinfo request across projects that is still waiting for the reporter, oldest first: bug, reporter, days waiting and state (`waiting`, `reminder queued`, `reminded`, `close proposed`, plus `reminder failed`/`close failed`/`closed`). Pending or failed reminders and close proposals link directly to their review queue item (`pending_followup_id` or `failed_followup_id` in the API). A request leaves the list when the reporter answers or the bug is closed (up to the next hourly check or webhook). At most the 500 oldest are shown. Filters: project, reporter (substring) and state (`?project_id=`, `?who=`, `?stage=`); the state counts ignore the state filter so it can be switched. `GET /api/needinfo/export` (admins only; same filters) downloads the matching requests as `needinfo.csv` (project, ref, title, url, who, requested_at, days, stage), neutralises spreadsheet formulas like the audit export, and is audited as `needinfo_export`. Admins can tick waiting requests and "Send reminder to selected" (`POST /api/needinfo/remind`, `{items: [{project_id, ref}]}`, at most 200): a reminder (the project's `needinfo_remind_message`) is queued and approved by the admin at once, so it publishes on the worker's next pass (still honouring dry run and the approvals quorum), whatever the reminder schedule says. Requests that already have a reminder or close proposal, or are no longer open, are skipped. Audited as `needinfo_reminder` with the admin as actor. "Close selected as incomplete" (`POST /api/needinfo/close`, same body) queues a close proposal (message `needinfo_close_message`, resolution `INCOMPLETE`) and approves it at once, regardless of the schedule and of whether a reminder was sent; requests with a close already queued, sent or failed, or a reminder still pending or failed, are skipped (drop it first). Audited as `needinfo_close`. "Show audit notes" (`GET /api/needinfo/notes?items=<project_id>:<ref>,…`, admin only, at most 200 requests) lists the notes written for the selected requests, newest first (at most 500), in a panel above the table; it also finds notes of requests that have since closed when asked for through the API. "Export audit notes" (`GET /api/needinfo/notes/export?items=…`, admin only, same selection as "Show audit notes") downloads them as `needinfo-notes.csv` (project, ref, at, actor, note; spreadsheet formulas neutralised; up to 100,000 rows) and is itself audited as `needinfo_notes_export`. "Delete audit notes" (`POST /api/needinfo/notes/delete`, `{items}`, admin only) removes the `needinfo_note` entries of the selected requests. The audit log is otherwise append-only, so each request with deleted notes gets a `needinfo_notes_deleted` entry naming the admin, the count and the removed texts (first 900 characters), and the notes can still be found there. Only notes are removable: no other audit entry. "Add audit note…" (`POST /api/needinfo/note`, `{items, note}`, 1–1000 characters) writes the note to the audit log, one `needinfo_note` entry per selected open request (`<project> #<bug>: <note>`), so the reason for a snooze, drop or reassign can be kept; "Show audit notes" lists them. "Snooze selected…" (`POST /api/needinfo/snooze`, `{items, days}`, 0–365) holds back the *scheduled* reminder and close of the selected requests until that many days from now (0 lifts it); the dashboard shows "snoozed until". Reminders already queued stay, and "Send reminder" / "Close selected" still work: the snooze only stops the schedule. Audited as `needinfo_snooze`. "Set reminder message…" (`POST /api/needinfo/message`, `{items, message}`, at most 4000 characters, `{days}` allowed) gives the selected requests their own reminder text instead of `needinfo_remind_message`, used by the schedule and by "Send reminder"; a reminder still pending is rewritten (and marked edited), one already sent is not. An empty message goes back to the project's. Requests that are no longer open are skipped. Audited as `needinfo_message`. "Reassign selected…" (`POST /api/needinfo/reassign`, `{items, who}`) moves the open needinfo flag of the selected requests from the reporter to another Bugzilla login: the old flag is cleared and a new one set in one update, the request then belongs to the new person (answers and the bug closing are checked against them) and keeps its original date and any queued follow-up. Done immediately, not queued; a login Bugzilla refuses is reported in `errors` while the others go ahead. Requests already addressed to that person are skipped. Audited as `needinfo_reassign`. "Drop pending reminders" (`POST /api/needinfo/drop`, same body) drops the selected requests' pending reminders and close proposals (decided by the admin, audited as `outbox_drop`); the request returns to *waiting* and the schedule does not queue the same reminder again, but "Send reminder" can.

`#/workflow` (API: `GET /api/workflow`) shows, per project, the path a result takes: analysing, awaiting a decision, publishing, published. Each stage links to a project-filtered queue or job list and lists the project's own rules in plain sentences (who decides, approvals needed, assignment, escalation, SLA, dry run). The rules are read from the policy; there is no separate workflow definition to keep in sync. The analysing stage includes queued and running jobs (`GET /api/jobs?status=active`); publishing includes approved and publishing results (`GET /api/outbox?status=in_flight`). The published and dropped links use the queue's last-seven-days filter (`GET /api/outbox?recent=7d`), based on publication time or, if absent, decision time.

![Workflow page: a project's results in the stages analysing, awaiting a decision, publishing and published, with its rules below](images/workflow.png)

"Needs you" lists, most urgent first, results assigned to you, escalated, overdue against the SLA, waiting for your approval, unassigned ones you may pick up (approvers and admins), and failed publications. It shows the 50 most urgent.

## New project wizard

![New project wizard at its third step, "What it does"](images/new-project.png)

`#/projects/new` is a five-step wizard (project, pull requests, what it does, model, connect), with a needinfo step before the model for Bugzilla. Each step shows only what the earlier answers make relevant: the host only for self-hosted forges, name and slug (filled from the repository) once a repository is named, the GitHub App fields after choosing an app, a confidence threshold for automatic publishing, or assignment, approvals and SLA when people decide, model, URL and key only for a real provider. The last step summarises the choices and shows the webhook URL, secret and the forge's setup instructions. All other options are in project settings, where existing projects are edited.

## Adding users and channels

Both open from an "Add user…" / "Add channel…" button (the latter under **Notifications → Manage notification channels**) and use the same step-by-step form as the project wizard. Users: account (the password field appears once there is a username; "Generate" makes one), then access (role with a one-line description; an optional team and team role, hidden for admins). Channels: kind, then a destination whose labels and hints follow the kind (the signing secret or API token only for webhook, Jira and Linear), then which project and events, in plain words, and a name suggested from the choices.

## Teams and editing projects

![Project settings: sections at the side, the Behaviour rules folded, and the save bar below](images/project-settings.png)

Project settings list their sections at the side; **Save** stays visible, tells you when there are unsaved changes, and names the section that needs attention when something is missing. They warn before discarding unsaved changes when navigating away, signing out, or leaving the page.

"Add team…" is a two-step form: name (quota and token budget appear only after ticking "Set limits"), then optional members with a role each. An existing project opens on **Project** with every applicable step reachable at once and Save always available. Fields appear only when they apply (host for self-hosted forges, GitHub App fields on request, model fields for a real provider).

On an existing team, "Members…" opens a checklist of users with a role each; saving adds, changes or removes only the differences.

On phones (under 640px) every table turns into one card per row, with the column names as labels, so buttons never scroll out of view.
