# rrm web: developer guide

For people who install, operate, integrate with or change the rrm web app. How to use it in the browser is in the [user guide](WEB_USER_GUIDE.md). The review memory itself is described in [ARCHITECTURE.md](ARCHITECTURE.md).

**Contents**

| I want to… | Read |
|---|---|
| Understand the code | [Architecture](#architecture) |
| Change the code | [Develop](#develop) |
| Install it | [Run a server](#run-a-server), [Deploy](#deploy) |
| Keep it running | [Operate](#operate) |
| Connect sign-in | [Sign-in and provisioning](#sign-in-and-provisioning) |
| Call it from a program | [HTTP API](#http-api), [Command line](#command-line) |
| Send it data or receive events | [Integrations](#integrations) |
| Look up a setting | [Policy reference](#policy-reference) |
| Know how a feature decides | [How processing works](#how-processing-works) |
| Assess the risk | [Security](#security), [What has been tested](#what-has-been-tested) |

## Architecture

`rrm web serve` is one process, standard library only:

1. the web UI (`/`) and JSON API (`/api/*`),
2. webhook endpoints (`/hooks/<slug>`),
3. a background worker.

```
webhook or poll -> verify -> policy filter -> job queue -> worker (review / triage)
                -> outbox (pending) -> approve / edit / drop -> worker publishes -> forge
```

The *outbox* is what the UI calls the review queue. Nothing reaches a forge without an approval there, unless the project's policy allows auto-publishing.

**State** lives in `--data-dir`:

| Path | Content |
|---|---|
| `web.db` | Users, projects, jobs, events, outbox, audit log (SQLite, mode 0600) |
| `secret.key` | Key that encrypts the secrets in `web.db`, unless `$RRM_SECRET_KEY` is set |
| `projects/<slug>/` | One review memory per project |

**Where things are** in `src/rrm/web/`:

| Area | Files |
|---|---|
| Startup and HTTP | `serve.py`, `server.py` (the application and its areas), `api/` (routes and handlers, one module per area), `http.py` (requests, responses, dispatch), `access.py` (roles and project access), `openapi.py`, `trace.py` (request ids) |
| State | `db.py`, `schema.py`, `projects.py`, `connect.py` (a project's forge, tracker, model and memory), `typestate.py`, `outbox.py`, `jobs.py`, `secretbox.py`, `backup.py`, `rotate.py`, `erase.py` |
| Intake | `intake.py`, `webhooks.py`, `mail.py`, `sarif.py`, `replies.py` |
| Processing | `worker.py` (loop and schedule), `jobrun.py` (one run of a job), `review.py`, `issues.py` (the jobs), `triage.py`, `policy.py`, `budget.py`, `incremental.py`, `consensus.py`, `repoctx.py`, `hygiene.py`, `inline.py`, `routing.py`, `releasenotes.py` |
| Views over state | `workflow.py`, `followups.py`, `needinfo.py`, `metrics.py` |
| Accounts and sign-in | `accounts.py`, `oidc.py`, `jws.py` (token signatures), `ldapauth.py`, `scim.py`, `totp.py`, `webauthn.py`, `github_app.py` (forge credentials) |
| Outgoing | `publish.py` (approved items), `notify.py` |
| Evaluation | `tuning.py`, `backtest.py`, `evaluate.py`, `evalreview.py` |
| Command line | `client.py`, `provision.py` |
| UI | `static/`: `app.js` (frame and routes), one module per page (`overview.js`, `queue.js` and `item.js` (one item), `projects.js`, `newproject.js`, `project.js`, `needinfo.js`, `jobs.js`, `users.js`, `account.js`, `channels.js`, `audit.js`), and what they share: `ui.js` (DOM and tables), `forms.js` (wizards), `policy.js` (policy fields), `connect.js` (forge fields), `auth.js`, `live.js`, `api.js`, `state.js`, `i18n.js`, `style.css` |

## Develop

You need Python 3.11 or later. Browser tests also need Chrome or Chromium, and the syntax check needs Node.

### Try it with demo data

No forge or model is needed:

```sh
pip install -e . pytest ruff
python deploy/demo_seed.py /tmp/rrm-demo
RRM_ADMIN_PASSWORD='choose-a-password' rrm --data-dir /tmp/rrm-demo web serve --admin-user admin
```

Open <http://127.0.0.1:8080>. `deploy/demo_seed.py --more` adds long lists.

### Test

```sh
python -m pytest tests -q                                   # everything
python -m pytest tests/test_web.py tests/test_browser.py    # the web app
ruff check src tests deploy                                 # undefined and unused names; functions with too many branches
npx eslint@9 src/rrm/web/static                             # undefined and unused names in the browser code
```

- `tests/helpers.py` has what several test modules need: `Harness` starts a real server on a free port, `MockForge` answers like a forge. The fixtures are in `tests/conftest.py`.
- `tests/test_browser.py` drives headless Chrome over DevTools with a small standard-library client. It fails on any script or console error, including CSP violations, and is skipped without a browser.
- `tests/fixtures/route_access.txt` lists who may call each endpoint. After adding a route or changing its role, run `RRM_UPDATE_ACCESS=1 pytest tests/test_routes.py` and review the difference.
- `pytest tests/test_web.py -k webhook_burst` sends each signed delivery twice from 8 threads and checks that every PR gets one job and one result. `RRM_LOAD_N` sets the size. It checks correctness, not capacity.
- `deploy/smoke.sh` builds the container (`CONTAINERFILE` selects the file) and checks health, login, project creation, a signed webhook and `openssl`. It needs podman or docker and network access.
- `deploy/check_secrets.sh` looks for credentials in tracked files (`pip install detect-secrets==1.5.0`). Generate sample credentials, for example with `secrets.token_hex()`, instead of writing them down: public scanners report even harmless ones.

CI (`.github/workflows/test.yml`) runs the suite on Python 3.11–3.13, the syntax check, the credential check, and the smoke test for both Containerfiles.

### Change the UI

- No build step and no dependencies: plain ES2020 modules in `static/`. A new page is a module of its own plus a line in `ROUTES` (`app.js`).
- All data is attacker-controlled. Build DOM only with `h()`, never from HTML strings. No inline styles or scripts; the CSP forbids them.
- Every `.js` and `.css` file in `static/` is served to anyone, without signing in.
- Modules import in one direction: pages import helpers, and `app.js` imports pages. What a page needs from `app.js` goes through `shell` (`state.js`).
- Reuse `pageHead`, `table`, `dialog`, `emptyState`, `wizard` and `settingsForm`.
- Hiding a control is not authorization. The server must refuse the request.
- Keep existing URLs working.
- After changing a page shown in the docs, run `python deploy/docs_screenshots.py` to retake `docs/images`.

### Translate

Catalogues are in `static/i18n.js`, as `[English, translation]` pairs. A missing entry stays English.

- `h()` translates text, `placeholder`, `title` and `aria-label` by itself. Use `t('{n} selected', { n })` for values: one entry per whole sentence.
- `de`, `fr` and `es` must cover the same strings; a test checks this. For a new language, add a catalogue and a `LANGS` entry.
- Sentences the server composes for the UI are matched in the browser by `tServer()`.
- Server errors, default forge comments, the CLI, and configuration names (roles, verdicts, severities, `manual`/`auto`) stay English.
- The catalogues have not been reviewed by native speakers.

### Add a policy key or workflow

A policy key needs a line in `FIELDS` (`policy.py`: its default and what it accepts), a field in `static/policy.js` (`POLICY_SECTIONS` or `MODEL_FIELDS`), translations, and a line in the [policy reference](#policy-reference). New workflows must meet the checklist in [WORKFLOWS.md](WORKFLOWS.md).

## Run a server

```sh
rrm --data-dir /var/lib/rrm web serve --public-url https://rrm.example.org --secure-cookies
```

The server listens on `127.0.0.1:8080` and speaks plain HTTP. Put a TLS reverse proxy in front, or use `--tls-cert` and `--tls-key`.

On first start it prints a one-time **setup token** on stderr. Open the UI and create the first administrator with it. For unattended setups, use `--admin-user NAME` with `RRM_ADMIN_PASSWORD`; it only applies while there are no users.

### Options

`rrm web serve --help` lists all of them. The ones most servers need:

| Option | Purpose |
|---|---|
| `--public-url URL` | External address. Needed for webhook registration, single sign-on and passkeys |
| `--secure-cookies` | Set when browsers reach the server over HTTPS |
| `--tls-cert`, `--tls-key` | Serve HTTPS directly (TLS 1.2+); turns on secure cookies |
| `--trusted-proxy CIDR` | Repeatable. Take the client address from this proxy's `X-Forwarded-For`; otherwise the header is ignored |
| `--workers N` | Worker threads (default 1). `0` processes nothing except jobs started by hand |
| `--retention-days`, `--audit-retention-days` | See [Retention](#retention) |
| `--backup-dir` and related | See [Backup and restore](#backup-and-restore) |
| `--metrics-token` | Enables [`/metrics`](#monitoring) |
| `--log-format json` | One JSON object per log line |
| `--block-private-urls` | Refuse outgoing requests to private networks. Model addresses follow [their own rule](#security) |
| `--skills-dir` and related | See [Lenses and skills](#lenses-and-skills) |

### Environment variables

| Variable | Purpose |
|---|---|
| `RRM_ADMIN_PASSWORD` | Password for `--admin-user` |
| `RRM_SECRET_KEY` | Encryption key, instead of `secret.key` |
| `RRM_METRICS_TOKEN`, `RRM_SCIM_TOKEN` | Same as the options |
| `RRM_OIDC_CLIENT_SECRET` | OpenID Connect client secret |
| `RRM_SMTP_HOST` | Enables e-mail. Optional: `RRM_SMTP_PORT`, `RRM_SMTP_FROM`, `RRM_SMTP_USER`, `RRM_SMTP_PASSWORD`, `RRM_SMTP_SECURITY=starttls\|ssl\|none` |
| `RRM_SLACK_SIGNING_SECRET` | Enables [Slack buttons](#slack-buttons) |
| `RRM_TOKEN`, `RRM_URL` | API token and address for the command-line client |

### Reverse proxy

- Turn off response buffering for `/api/stream`. nginx honours the `X-Accel-Buffering: no` header the server sends.
- Pass `X-Request-Id` through if you want to correlate logs.
- Add `--trusted-proxy`, so the audit log and login throttling see real client addresses.

## Deploy

| Method | Files | Notes |
|---|---|---|
| systemd | `deploy/rrm-web.service` | Adjust the public URL |
| Compose | `deploy/compose.yaml` | Named volume, daily backups |
| Podman Quadlet | `deploy/quadlet/` | Rootless user service; steps are in `rrm.container` |
| Kubernetes | `deploy/k8s/rrm.yaml` | Edit image, host, `--public-url`, `--trusted-proxy` and the Secret first |
| Helm | `deploy/helm/rrm` | Same shape as the manifest |
| FreeIPA client | `deploy/freeipa/rrm-ipa-install` | [See below](#freeipa) |

### Containers

```sh
podman build --format docker -f deploy/Containerfile -t rrm-web .
podman run -d -p 8080:8080 -v rrmdata:/data -e RRM_ADMIN_PASSWORD=… rrm-web \
    rrm --data-dir /data web serve --host 0.0.0.0 --port 8080 --admin-user admin
```

With SELinux enforcing, add `:Z` to a bind-mounted directory. The image runs as a non-root user, has a health check, and stops cleanly on SIGTERM. The default command has no `--admin-user`; use the setup token then. `deploy/Containerfile.fedora` builds the same on Fedora (`--build-arg FEDORA=45`).

```sh
RRM_ADMIN_PASSWORD=… docker compose -f deploy/compose.yaml up -d

helm install rrm deploy/helm/rrm --set host=rrm.example.org \
    --set image=registry/rrm-web:1 --set adminPassword=…     # or --set existingSecret=<name>
```

On Kubernetes, keep one replica with the `Recreate` strategy and a block volume: the databases are SQLite files. Backups need a volume separate from `/data`.

### Several instances

Several processes on one host may share a data directory. Job claims are atomic. Work claimed by an instance that is silent for 30 s goes back to the queue. Maintenance and polling run on one instance per interval.

Webhook counters in `/metrics` and rate-limit counters are per process. Keep the data directory on a local file system: SQLite WAL does not work over NFS.

### FreeIPA

Run `deploy/freeipa/rrm-ipa-install` on an enrolled IPA **client**, not on an IPA server, with a valid `kinit admin`. Start with `--dry-run`. It:

- creates the groups `rrm-admins`, `rrm-approvers` and `rrm-viewers` (`--group-prefix` renames them, `--admin-user UID` adds administrators),
- creates the `HTTP/<fqdn>` service and gets a certificate from the IPA CA, renewed by certmonger (or use `--tls-cert`/`--tls-key`; `--skip-ipa` makes no IPA calls),
- creates the `rrm` user and, with `--source DIR`, installs rrm into `/opt/rrm`,
- writes `rrm-web.service` with HTTPS on `--port` (9443) and LDAP sign-in with roles from the three groups,
- writes `/etc/rrm/rrm.env` with a random password for the local emergency administrator `rrm-admin`, and enables the service (`--firewall` opens the port).

Running it again keeps what exists. `--root DIR` writes the files under another directory. It installs no packages and does not change IPA users. A forge outside the realm does not trust the IPA certificate: use a proxy with a public certificate, or polling.

## Operate

### Monitoring

`GET /healthz` answers without authentication.

`GET /metrics` (Prometheus text) is off until you set a token. Scrape it with `Authorization: Bearer <token>`.

| Metric | Labels |
|---|---|
| `rrm_projects`, `rrm_queue_depth`, `rrm_oldest_queued_job_age_seconds` | |
| `rrm_jobs`, `rrm_outbox_items` | `project`, `status` |
| `rrm_outbox_oldest_pending_age_seconds`, `rrm_outbox_sla_breached` | `project` |
| `rrm_llm_calls_today`, `rrm_llm_tokens_today`, `rrm_llm_cost_today` | `project` |
| `rrm_webhook_deliveries_total` | `project`, `outcome` |
| `rrm_job_duration_seconds_{count,sum}` | `project`, `kind`, `outcome` (`done`, `skipped`, `failed`) |
| `rrm_llm_call_duration_seconds_{count,sum}` | `project`, `outcome` (`ok`, `error`) |

The last three are kept in memory and restart at 0. Average latency is `rate(sum)/rate(count)`.

### Logs

Logs go to stderr. Every response has an `X-Request-Id`: the caller's value if it is 1–64 characters of `A-Za-z0-9._-`, otherwise a new one. The log shows it in brackets, or as `trace` in JSON. A job keeps the id of the webhook that caused it.

The UI shows up to 300 log lines per job, with tracebacks, under **Jobs & events**.

### Backup and restore

```sh
rrm --data-dir D web backup out.tar.gz          # safe while serving
rrm web verify-backup out.tar.gz
rrm --data-dir D web restore out.tar.gz         # stop the server first; --force overwrites
```

For scheduled backups use `--backup-dir DIR`, `--backup-hours` (24) and `--backup-keep` (7). The directory must be outside the data directory. `--backup-command 'rclone copy {file} remote:rrm'` copies each archive off-site; it runs without a shell. Successes and failures are in the audit log.

> [!WARNING]
> Archives are not encrypted and contain `secret.key`. Store them somewhere encrypted. If `$RRM_SECRET_KEY` is set, back that key up yourself. Without the key, the stored secrets cannot be recovered.

### Rotate the encryption key

Stop the server and run `rrm --data-dir D web rotate-key`. All stored secrets are re-encrypted in one transaction; an error changes nothing.

- With a key file, the old key is kept as `secret.key.prev`. Delete it once the server works.
- With `$RRM_SECRET_KEY`, the new key is printed. Set the variable to it before you start.

Older backups need the old key.

### Retention

An hourly run deletes finished jobs, published and dropped results, events and deliveries after `--retention-days` (90), and audit entries after `--audit-retention-days` (365). `0` keeps them forever. A project can override the first with `retention_days`.

Pending, approved and failed results and unfinished jobs are never deleted. Review memory is not affected. The newest 500 deliveries per project are kept. If an old event was deleted, a very late redelivery of it is processed again.

### Secrets from a vault

A forge token, webhook secret or LLM key can be a reference: `env:NAME` or `file:/path`. It is read on every use, so rotation needs no restart. This works with Kubernetes Secrets and with agents that write files. GitHub App keys and channel secrets cannot be references.

## Sign-in and provisioning

Roles are `member`, `viewer`, `approver` and `admin`; see [what they allow](WEB_USER_GUIDE.md#what-your-role-allows). An external sign-in never takes over an existing local account with the same name.

### OpenID Connect

```sh
RRM_OIDC_CLIENT_SECRET=… rrm --data-dir D web serve --public-url https://rrm.example.org \
    --oidc-issuer https://idp.example.org --oidc-client-id rrm \
    --oidc-role-claim groups --oidc-role-map rrm-admins=admin,devs=approver
```

Register `<public-url>/api/oidc/callback` as the redirect URI. The first sign-in creates a user named after the e-mail address, else `preferred_username`, else the subject.

- `--oidc-default-role` (member) applies without a role map or match. A member sees only projects they are added to or invited to; use `viewer` to let every user read all projects. LDAP and SCIM have the same option and default. With a map, the role is set again at every sign-in and the highest match wins.
- `--oidc-allowed-domain` limits the e-mail domain. Unverified addresses are refused.
- It uses the code flow with PKCE, `state` and `nonce`. The signature, issuer, audience, expiry and nonce of the ID token are checked.
- Accepted signatures: RS256/384/512, PS256/384/512, ES256/384/512, ES256K, Ed25519, Ed448 (also under the older name EdDSA) and ML-DSA-44/65/87 (`AKP` keys). Everything except RS* needs the `openssl` binary on the server, and ML-DSA needs OpenSSL 3.5 or later; both container images have it. Unsigned tokens and the shared-secret HS* algorithms are refused.
- The issuer must be `https://`, except on localhost.
- Two-factor prompts are left to the identity provider.

### LDAP

```sh
rrm --data-dir D web serve --ldap-url ldaps://ldap.example.org \
    --ldap-user-dn 'uid={user},ou=people,dc=example,dc=org' \
    --ldap-role-map 'cn=rrm-admins,ou=groups,dc=example,dc=org=admin;cn=devs,ou=groups,dc=example,dc=org=approver'
```

The server binds as the user and reads the entry's `memberOf`. Roles are set at each sign-in; `--ldap-default-role` applies without a match. Use `ldaps://`, or `ldap://` with `--ldap-starttls`; `--ldap-ca-file` names a private CA. Local accounts are tried first. Directory users skip rrm's two-factor prompt.

For FreeIPA the template is `uid={user},cn=users,cn=accounts,<basedn>`.

Limits: the DN comes from a template (no search), no referrals, no SASL.

### SCIM

With `--scim-token`, SCIM 2.0 is served at `<public-url>/scim/v2` (`Users`, `ServiceProviderConfig`). New accounts have no password; users sign in through OIDC or LDAP, which adopts the account by name. The role comes from `roles[0].value` or `--scim-default-role`.

`active: false` ends all sessions and refuses every sign-in at once. SCIM only sees accounts it created, and cannot remove the last administrator.

Limits: no Groups; the only filter is `userName eq "x"`; PATCH handles `active`, `userName`, `externalId` and `roles`.

### Passkeys

Passkeys need `--public-url`; its host name must match what the browser sees. They skip the two-factor prompt. 
New passkeys use the first of ML-DSA-65, ML-DSA-44, ML-DSA-87 and ES256 that the browser and the authenticator support. ML-DSA is offered only when the server's `openssl` can check it (3.5 or later; both container images have it), and signing in with such a passkey needs that `openssl` too. ES256 needs no `openssl`.

Chromium-based browsers can create ML-DSA passkeys with an authenticator that supports them. Firefox cannot yet, and falls back to ES256.

Limits: no attestation, no EdDSA or RS256.

## HTTP API

`GET /api/openapi.json` lists every path, its parameters and the least role (`x-required-role`). It is generated from the route table and has no body schemas; the notable bodies are below.

### Authentication

Create a token under **Account → API tokens**:

```sh
curl -H "Authorization: Bearer $RRM_TOKEN" https://rrm.example.org/api/outbox?status=pending
```

- A token has its owner's rights, including project roles. It cannot manage the account itself (`/api/me/*`).
- With a session cookie instead, every write needs the header `X-Requested-With: rrm`.
- `GET` needs viewer, `/api/outbox*` writes need approver, everything else needs admin. The audit log, channels and needinfo actions are for global admins, also for reading; the plain needinfo list is open to viewers.
- A project role lifts the global one for that project, except for creating and deleting projects.
- Everyone from viewer up can read all projects. A `member` reads only projects it has a role on: lists are filtered, and everything else is refused.
- Each route states its least `role` and its `scope` where it is registered (`SCOPES` in `access.py`: how a project role can stand in for the global one). Without a scope, project roles do not count. A list that spans projects uses `scope="filtered"` and must filter with `visible_rows()`, `visible()` or `can()`. `tests/fixtures/route_access.txt` shows who gets through; a new route has to be added there.

### Review queue

| Request | Body or query |
|---|---|
| `GET /api/outbox` | `status` (also `all`, `in_flight`), `project_id`, `assignee=me\|none\|<user>`, `q`, `recent=7d`, `limit`, `offset`, `counts=1` |
| `GET /api/outbox/<id>`, `…/diff`, `…/compare` | Detail; reviewed diff (first 300,000 characters); difference to the previous review |
| `PUT /api/outbox/<id>` | `{body, labels, close}`; clears earlier approvals |
| `POST /api/outbox/<id>/approve`, `/drop`, `/requeue` | `409` if you already voted, or `/requeue` on an item that has not failed. Changing an item (text, labels, closing, findings, duplicate) removes its votes |
| `POST /api/outbox/<id>/findings` | `{finding_id, dismissed}` or `{finding_id, message}` |
| `POST /api/outbox/<id>/duplicate` | `{duplicate_of}`; empty for none |
| `POST /api/outbox/<id>/assign` | `{assignee}`; empty to unassign |
| `POST /api/outbox/bulk` | `{ids, action: approve\|drop\|label, add}`; at most 200 |

### Projects

| Request | Body or notes |
|---|---|
| `POST /api/projects`, `PUT`/`DELETE /api/projects/<id>` | Secrets are never returned, only `has_token` and `has_api_key` |
| `POST …/<id>/enqueue` | `{kind: review_pr\|triage_issue, ref}` |
| `POST …/<id>/poll`, `/sync`, `/test`, `/webhook` | `/webhook?tracker=1` registers on the issue forge |
| `GET …/<id>/export`, `POST /api/projects/import` | `{settings, slug}` creates; `{settings, project_id}` replaces |
| `GET`/`PUT …/<id>/members`, `DELETE …/members/<user>` | Project roles |
| `GET`/`POST …/<id>/invites`, `DELETE …/invites/<n>` | `{role, max_uses: 1, days: 7}`; up to 1000 uses and 90 days. The token is returned once. Sign-up link: `<public-url>/#/invite/<token>` |
| `GET …/<id>/usage`, `/threshold`, `/memory`, `/release-notes?days=14` | |
| `POST …/<id>/backtest` | `{policy, limit}`; saves nothing |
| `POST …/<id>/erase` | `{identifier, delete_content}` |
| `POST …/<id>/redeliver-all`, `-range`, `-selected`, `-failed`, `-ignored` | `{dry_run: true}` only counts. Range takes `since` and `until`; selected takes `delivery_ids` |

Pull requests and issues can live on different forges: `forge`, `repo`, `host` and `token` describe the pull requests, `tracker: {forge, repo, host, token}` the issues. `tracker: null` puts them together again. `github_app: {app_id, installation_id, private_key}` replaces the token; `{}` removes it.

**Redelivery** replays stored payloads through the current policy, as new deliveries. `redeliver-all` and `redeliver-range` work in pages (`after`, `next_after`) and also repeat work already done; the others skip that and report `more`. A project accepts 1000 replays an hour (`capped: true`, or 429 for a single one). Rejected and duplicate deliveries, and payloads over 256 KiB, cannot be replayed.

### Other endpoints

| Request | Purpose |
|---|---|
| `GET /api/jobs`, `/api/jobs/<id>` | `status=active` means queued and running |
| `POST /api/jobs/<id>/retry`, `/cancel`, `/priority`, `/run` | Priority is -100 to 100, higher first |
| `GET /api/events`, `/api/deliveries` | Intake history |
| `GET /api/workflow` | Stages, rules and "needs you" |
| `GET /api/needinfo` | `project_id`, `who`, `stage`; at most 500 |
| `POST /api/needinfo/<action>` | `{items: [{project_id, ref}]}`, at most 200, plus: `reassign` `{who}`, `message` `{message}`, `snooze` `{days}`, `note` `{note}`. Also `remind`, `close`, `drop`, `notes/delete` |
| `GET /api/needinfo/notes?items=<project_id>:<ref>,…` | Audit notes; `/notes/export` and `/api/needinfo/export` return CSV |
| `POST /api/invite`, `/api/invite/accept` | No sign-in needed. `{token}` shows the project and role; `{token, username, password}` creates the account |
| `POST /api/invite/join` | `{token}` gives the signed-in account the project role. 409 if it already has that access; the invitation is then not used up. Not available to API tokens |
| `GET /api/stats/feedback`, `/trends?days=`, `/process?days=` | Analytics |
| `GET /api/audit/export?format=csv\|json` | `q`, `since`, `until`; at most 100,000 rows |
| `GET /api/audit/feed?after=<id>&limit=<n>` | Oldest first. Continue with `after=<next>` to read each entry once; `action` filters |
| `GET /api/policy/defaults` | The policy of a project created without one |
| `/api/presets`, `/api/teams`, `/api/channels`, `/api/users` | Administration. `POST /api/users` takes `{username, password, role}`; all three are required |

`GET /api/stream` sends server-sent events whenever the database changes. The page then loads its data again. A stream ends after an hour, and at most 64 are open at once.

## Command line

### Work with the queue

`rrm web queue [--status pending]`, `show ID`, `approve ID` and `drop ID` talk to a running server with `RRM_TOKEN` and `RRM_URL`. Roles and the approval quorum apply.

### Create projects for an organisation

```sh
export RRM_TOKEN=…  GITHUB_TOKEN=…
rrm web provision --forge github --org acme --include 'lib-*' --exclude lib-legacy          # shows the plan
rrm web provision --forge github --org acme --preset Careful --disabled --apply              # creates them
```

- Supports GitHub, GitLab, Forgejo and Bitbucket. Nothing changes without `--apply`. Existing projects are left alone, so you can run it again.
- Filters: `--include`, `--exclude`, `--topic` (GitHub, GitLab), `--visibility`, `--limit`. Archived repositories and forks are skipped unless you add `--archived` or `--forks`.
- `--preset`, `--policy-json`, `--bot-login` and `--slug-prefix` set how projects start. `--project-token-env` and `--llm-key-env` name environment variables that hold secrets.
- `--register-webhooks` also creates each webhook. It needs `--project-token-env` and the server's `--public-url`. Otherwise the report lists the setup steps.

### Measure quality

- `rrm web eval dataset.json [--threshold 0.6]` scores the built-in duplicate detector without a model. Format: `docs/examples/dup-eval.json`.
- `rrm web eval-review dataset.json [--provider … --model …]` reviews labelled diffs and reports recall, precision and verdict accuracy. Format: `docs/examples/review-eval.json`. A real defect outside the labels lowers the precision.

## Integrations

### Incoming webhooks

| Endpoint | Authentication |
|---|---|
| `POST /hooks/<slug>` | GitHub, Forgejo, Gitea, Bitbucket: HMAC-SHA256 signature. GitLab: secret token. Bugzilla, Gerrit: `X-Webhook-Token`. Azure DevOps: Basic password |
| `POST /hooks/<slug>/issues` | Issues of a project with a separate issue forge; same secret |
| `POST /hooks/<slug>/mail`, `/sarif?ref=<PR>` | `X-RRM-Signature: sha256=<HMAC-SHA256 of the body>` with the webhook secret |

Deliveries are de-duplicated by id. A project with two forges ignores the other kind of event on each endpoint. Setup steps per forge are in the [user guide](WEB_USER_GUIDE.md#connect-the-forge).

**Mail:** send a raw RFC 822 message, for example from procmail. A plain-text patch without `In-Reply-To` is reviewed; replies are ignored. Once approved, the review is mailed to the sender and `mail_reply_cc`. Each patch of a series is reviewed alone.

**SARIF:** upload a SARIF 2.1.0 report before the PR event or the next push. Up to 40 results on changed files go into the prompt. The latest report per PR is kept, with at most 500 results. An upload does not start a review.

### Outgoing notifications

Events: `outbox_pending`, `published`, `publish_failed`, `job_failed`, `sla_breach`, `escalated`, `digest`.

A `webhook` channel receives JSON (`event`, `project`, `subject`, `text`, ids and URLs, `sent_at`) with `X-RRM-Event`, `X-RRM-Delivery` and `X-RRM-Signature: sha256=<HMAC-SHA256 of the raw body>`. Verify the signature before you use the payload.

| Kind | Target | Secret |
|---|---|---|
| `slack` | Incoming-webhook URL | |
| `email` | Addresses, comma-separated | |
| `webhook` | URL | Signing secret, 16+ characters |
| `jira` | `https://site.atlassian.net/PROJECTKEY` | `email:api-token` |
| `linear` | Team id | API key |

Network errors, timeouts, 5xx, 408 and 429 are retried after 5 s, 30 s and 5 min; other 4xx answers are final. Retries are lost on a restart. Jira and Linear tickets are not synced back or de-duplicated.

### Slack buttons

With `RRM_SLACK_SIGNING_SECRET`, `outbox_pending` messages have **Approve** and **Drop** buttons. Set the app's Interactivity URL to `<public-url>/integrations/slack`. The Slack username must equal an rrm username that may approve in the project.

## How processing works

### Jobs and publishing

- A failed job is tried up to 3 times, with a growing delay.
- A newer result for the same PR or issue replaces undecided older ones. A push during a review discards that review when it finishes, and the new head is reviewed.
- Publishing is done in steps and can be resumed: a retry does not repeat completed steps.
- A refused label, reviewer request or needinfo flag does not fail the publish. It is recorded on the result (`labels_error`, `reviewers_error`, `needinfo_error`).
- REST calls honour the forge's rate-limit headers: up to 4 attempts, waiting at most 60 s each.
- Reminders, escalation, SLA, digests, syncs and cleanup run hourly, so their timing has that granularity.

### Pull request reviews

- **Large diffs:** `max_diff_bytes` caps the diff. With `chunk_large_diffs`, anything over 32,000 characters is reviewed in pieces split at file boundaries; findings are merged and the worst verdict wins.
- **Filters:** `min_severity`, `ignore_patterns` and learned suppression remove findings from the result, not from the review memory. If none is left, the verdict becomes `approve`, still subject to `allowed_verdicts`.
- **Line comments:** findings on lines the diff shows become line comments. If the forge refuses one, it moves into the review text. GitHub and Forgejo accept or refuse them all together. Gerrit falls back to a summary.
- **Incremental review:** per-file diff hashes decide what changed. Findings on unchanged files are carried over. The first review and `/rrm review` cover everything. A rebase can cause files to be reviewed again.
- **Compare:** a finding is the same if its pattern and file match, so moved lines do not count.
- **Repository context:** up to 8 changed files and their likely test files, at most 24 requests and `repo_context_bytes` characters. GitHub, GitLab and Forgejo only.
- **CI context:** GitHub check runs, GitLab pipelines, and Forgejo, Bitbucket and Azure statuses. If they cannot be read, the review continues without them.
- **Suggested reviewers:** ranked by shared topics in the contributor memory, then by number of submissions.
- **Author replies:** with `track_replies`, "fixed" or "won't fix" by the PR author marks all findings of the last published review. It is a keyword match, on GitHub and Forgejo only.

### Lenses and skills

Each entry in `lenses` is one model run per diff piece: `correctness`, `security`, `tests`, `api-compat`, `performance`, `maintainability`, or an installed skill. Up to `--lens-concurrency` (3) run at once. A failing lens fails the review, which is then retried.

Findings about the same spot are merged and the worst verdict wins. With `lens_synthesis`, two more calls group duplicates and write the summary; they cannot add, change or drop a finding. `lens_models` and `synthesis_model` choose other models of the same provider.

`second_model` reviews the PR a second time. Only findings that both report in the same file and category stay, and the milder verdict wins. Unconfirmed findings hold the result for a person.

**Skills** use the [taba](https://github.com/rjeffman/taba) layout, `<dir>/<name>/SKILL.md` and `scripts/`. Load them with `--skills-dir DIR` (repeatable). A skill named like a built-in lens replaces it.

- Each executable script becomes a model tool `run_<skill>_<script>` that reads one text argument on stdin. Limits: `--skill-timeout` (30 s), 16 KiB of output, 24 calls per lens.
- `lens_preflight` runs `skill: script [args]` first (`--preflight-timeout`, 600 s) and gives the output to the model as fact. A failure is reported in the output and does not stop the review.
- Scripts run in `--skills-cwd`, or in a temporary directory per review. They get `TABA_REVIEW_MODE`, `TABA_DIFF_FILE`, `TABA_DIFF_BASE`, `TABA_DIFF_HEAD`, `RRM_PROJECT`, `RRM_FORGE` and `RRM_REF`, but none of the server's own `RRM_*` variables. There is no checkout of the PR.
- A finding whose quoted evidence cannot be found is demoted to an info-level question.

> [!WARNING]
> Skill scripts run on the server with the server's rights. Install only skills you trust. Project administrators can only choose among installed skills.

### Issue triage

- Duplicates are searched in the project's synced issues, plus those of `cross_project_duplicates` (shown as `slug#N`). Any project administrator can name any other project there, which exposes its issue titles in comments.
- A model also writes a technical assessment from up to 16,000 characters of the issue and the candidate snippets, without source code. Such results are never published automatically, and are posted even when `comment_on_non_duplicates` is off. `heuristic` writes no assessment.
- `ask_missing_info` looks for a version, steps and error output with patterns, not a model.
- Spam detection is a heuristic: spam words, or three or more links with little text.
- Threshold tuning learns from decisions made by people: approved and corrected duplicates, dropped duplicates and approved non-duplicates. It needs 10 of them, including both kinds.

### Polling

`poll_minutes` lists open PRs and issues over REST, the newest 100 of each (200 for Bugzilla), and applies the same policy as a webhook. The first poll only records what is open, unless Bugzilla filters (`triage_statuses`, `triage_assignees`) are set. **Poll now** also queues open issues. Each poll queues at most `poll_batch` issues.

### Bugzilla

- `host` is the installation URL without `/rest`; `repo` is the exact product name; the token is an API key.
- Labels are written to the whiteboard as `[label]`. Keywords are read as labels but never written.
- Closing resolves as `DUPLICATE`, with `dupe_of` for a bug on the same server, otherwise as `INVALID`. Needinfo closing uses `INCOMPLETE`.
- With `needinfo_flag`, publishing the question also sets `needinfo?` on the reporter. rrm clears it when the reporter comments or the bug closes; it checks on webhooks and at every poll. Reminders and close proposals are queued once per request, and closing is proposed only after a reminder was published.

### Model use and budgets

- `heuristic` runs offline. `openai` (and compatible servers), `anthropic` and `ollama` are called over HTTP. Without an API key no authentication header is sent.
- `daily_llm_calls`, `daily_llm_tokens`, `daily_llm_cost` and the team quota are checked before each call, so one call can overshoot. Jobs over budget wait until midnight UTC and do not use up a retry.
- Cost is computed from reported tokens at the current prices, so changing a price changes past figures. There is no built-in price list.

## Policy reference

Stored per project as `policy`. Defaults and validation are in `src/rrm/web/policy.py`. Lists are JSON arrays. Path patterns use `fnmatch`, so `*` also matches `/`.

### What to process

| Key | Default | Meaning |
|---|---|---|
| `review_prs`, `triage_issues` | `true` | Kinds of work |
| `review_on_update` | `true` | Review again after a push |
| `skip_draft_prs` | `true` | Ignore drafts |
| `ignore_authors`, `ignore_labels` | `[]` | Never process these |
| `skip_paths` | `[]` | Do not review a PR if all its files match |
| `review_commands` | `true` | Accept `/rrm review` |
| `poll_minutes` | `0` | Polling interval, 1–1440; 0 is off |
| `poll_batch` | `10` | Issues queued per poll |
| `triage_statuses`, `triage_assignees` | `[]` | Bugzilla filters |
| `sync_hours` | `0` | Refresh the issue memory; 0 is manual |
| `retention_days` | `null` | `null`: server default; 0: keep forever |

### Publishing and decisions

| Key | Default | Meaning |
|---|---|---|
| `dry_run` | `false` | Never write to the forge |
| `publish.pr_review`, `publish.issue_triage` | `manual` | `manual` or `auto` |
| `auto_publish_verdicts` | `approve`, `comment` | PR reviews: verdicts that may publish by themselves |
| `auto_publish_max_findings` | `null` | PR reviews with more findings wait |
| `manual_paths` | `[]` | PRs touching these always wait |
| `auto_publish_min_confidence` | `0.9` | Duplicates below this wait |
| `auto_close_min_confidence` | `0.97` | Used instead with `comment_close` |
| `approvals_required` | `1` | Different approvers needed, 1–5 |
| `close_approvals_required` | `1` | The same for closing; the larger applies. Above 1, never automatic |
| `assign_to` | `[]` | New results go to the least-loaded user |
| `escalate_to`, `escalate_after_hours` | `[]`, `0` | Hand over undecided results, once |
| `sla_hours` | `0` | Raise `sla_breach` once; 0 is off |
| `digest` | `off` | `off`, `daily` or `weekly` |

### Pull requests

| Key | Default | Meaning |
|---|---|---|
| `review_mode` | `hybrid` | `context`, `tools` or `hybrid`; see [ARCHITECTURE.md](ARCHITECTURE.md) |
| `window_days` | `30` | How far back to look in the memory |
| `max_diff_bytes`, `chunk_large_diffs` | `200000`, `true` | Handling of large diffs |
| `allowed_verdicts` | `comment`, `request_changes` | Others are posted as `comment` |
| `review_guidelines` | empty | Prompt text, up to 4000 characters |
| `path_rules` | empty | One `glob: guideline` per line |
| `min_severity` | `info` | `info`, `low`, `medium`, `high`, `critical` |
| `ignore_patterns` | `[]` | Finding patterns never reported |
| `suppress_after_dismissals` | `0` | Hide a pattern dismissed in this many of the last 500 reviews |
| `inline_comments` | `true` | Post line comments |
| `suggested_changes` | `false` | One-click fixes on GitHub and GitLab |
| `incremental_review` | `false` | Review only changed files after a push |
| `repo_context`, `repo_context_bytes` | `false`, `24000` | Include changed files |
| `ci_context` | `false` | Include CI results |
| `patch_hygiene`, `require_signoff` | `false` | Commit message and whitespace notes |
| `check_linked_issues`, `require_linked_issue` | `false` | Check "fixes #N" |
| `pr_memory` | `true` | Mention closed issues and similar PRs |
| `suggest_reviewers`, `assign_reviewers` | `0`, `false` | Name up to 10 reviewers; also request them |
| `pr_label_rules` | `[]` | `label:glob\|glob` |
| `track_replies` | `false` | Learn from the author's replies |
| `mail_reply_cc` | `[]` | Copy recipients for mailed reviews |

### Issues

| Key | Default | Meaning |
|---|---|---|
| `duplicate_threshold` | `0.6` | Minimum similarity |
| `duplicate_action`, `duplicate_label` | `comment`, `duplicate` | `comment`, `comment_label` or `comment_close` |
| `cross_project_duplicates` | `[]` | Slugs of other projects |
| `triage_labels`, `label_vocabulary` | `false`, `[]` | Apply suggested labels; limit them |
| `labels_from_history` | `false` | Fall back to the author's usual topics |
| `priority_rules` | `[]` | `label:keyword\|keyword`; first match wins |
| `comment_on_non_duplicates` | `false` | Comment without a duplicate |
| `link_prs_to_issues` | `false` | Name related reviewed PRs |
| `spam_action`, `spam_label` | `off`, `spam` | `off`, `label` or `close` |
| `ask_missing_info`, `needs_info_label` | `false`, `needs-info` | Ask for missing details |
| `needinfo_flag` | `false` | Also set the Bugzilla flag |
| `needinfo_remind_days`, `needinfo_close_days` | `0` | Days until a reminder, then until closing; 0 is never |
| `needinfo_remind_message`, `needinfo_close_message` | text | `{days}` is replaced |
| `stale_days`, `stale_close_days` | `0` | Nudge, then propose closing; 0 is never |
| `stale_message`, `stale_close_message`, `stale_label` | text, text, `stale` | `{days}` is replaced |

### Model

| Key | Default | Meaning |
|---|---|---|
| `lenses`, `lens_models`, `lens_preflight` | `[]` | Lenses; `lens: model`; `skill: script [args]` |
| `lens_synthesis`, `synthesis_model` | `true`, empty | Merge and summarise lens results |
| `second_model` | empty | Second opinion |
| `llm_price_in`, `llm_price_out` | `0` | Price per million tokens |
| `llm_prices` | `[]` | `model: in out` for other models |
| `daily_llm_calls`, `daily_llm_tokens`, `daily_llm_cost` | `null` | Limits per UTC day |

## Security

**Access**

- Session cookies are HttpOnly and SameSite=Strict. Writes need the CSRF header or an API token.
- Ten failed sign-ins in five minutes lock the address and the account name.
- API tokens, invitations and recovery codes are stored only as hashes.
- Project administrators who are not global administrators cannot use `env:` or `file:` references, and must enter credentials when they change a forge or model address. Otherwise the server's own would be sent there.
- Invited accounts have the global role `member`, so a project administrator cannot give anyone access to other projects.
- Administrative actions are in the audit log.

**Secrets**

- Forge tokens, webhook secrets, LLM keys, channel secrets, TOTP secrets and GitHub App keys are encrypted in `web.db` with authenticated encryption. The API never returns tokens or keys. The webhook secret is shown to project administrators.
- Anyone who can read both `web.db` and the key can decrypt them, so protect the data directory.

**Untrusted input**

- The CSP is `default-src 'self'`, and the UI never renders data as HTML.
- Prompts mark diffs, descriptions and issues as untrusted. Phrases that try to steer the model hold the result for a person. This is a heuristic and can be avoided; approval by a person is the real protection.
- CSV exports neutralise spreadsheet formulas.

**Outgoing requests**

- Only `http(s)`, never link-local addresses, and every redirect is checked. `--block-private-urls` also refuses private networks.
- Model addresses set by a global administrator, in a project or a preset, may be on a private network, with or without `--block-private-urls`. The same goes for the server's own default address.
- A project administrator can use a preset's address but not edit it, and can otherwise enter only public model addresses. These are checked again at every request and redirect.
- A project administrator cannot add a forge or tracker on a private network. Addresses they enter are also checked at every request and redirect. Those a global administrator set follow `--block-private-urls`.
- A host name is looked up once and rrm connects to the address it checked, so a DNS answer that changes later (rebinding) has no effect. With `http_proxy` or `https_proxy` set, the proxy looks the name up again: let the proxy refuse private addresses. LDAP, SMTP and the backup command are not checked.

**Erasing a person** replaces them with `erased` in the project's memory, or deletes their content on request, and removes stored webhooks that mention them. The audit log keeps only a hash. Other projects, backups and published comments are not changed.

## What has been tested

| Area | State |
|---|---|
| Listing issues on GitHub, GitLab.com, Codeberg, Bitbucket Cloud | Checked against the real services, read-only |
| Posting, webhooks, provisioning, SMTP, models | Mock services only |
| Gerrit, Azure DevOps, Jira, Linear, Slack | Mock services only |
| LDAP | Fake directory in tests; FreeIPA sign-in on a real enrolled client |
| SCIM | Scripted clients only |
| Passkeys (ES256, ML-DSA) | Chrome with its virtual authenticator; no real security key |
| Containers | Fedora 45 with podman, SELinux permissive |
| Kubernetes manifest | Valid YAML; never applied to a cluster |
| Helm chart | Never rendered with Helm |
| FreeIPA installer | One client. Not tried: replicas, `--firewall`, certificate renewal, SELinux enforcing |
| Accessibility | Manual review of the markup, no audit |

Bitbucket Cloud has retired its issue API (HTTP 410). Its issue jobs are skipped, and **Test connection** says so.
