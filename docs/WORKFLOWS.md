# Workflow requirements

A *workflow* is anything rrm does over time on a tracked item: it reacts to an event, queues a result for a person, publishes it, and later follows up (the needinfo request, stale nudges, duplicate closing, approvals, escalation). A one-off setting is not a workflow.

A new workflow is **done** only when every applicable row of the checklist below is met. Do not ship it in slices ("backend now, UI later"); the Bugzilla needinfo series needed six follow-up commits because these rows were treated one by one.

## When this applies

Treat a change as a workflow if any answer is yes:

- It creates `outbox` rows (something a person approves, edits or drops).
- It acts later on a timer, poll or follow-up event, not only on the triggering event.
- It has states an admin may want to see ("waiting", "reminded", "failed").
- It writes to a forge that may fail.

Otherwise it is a plain policy option: policy key, policy-editor field, docs, one test.

## The lifecycle

Every workflow defines each stage, even if a stage is "not applicable" (say so in the docs).

| Stage | Requirement |
|---|---|
| **Trigger** | Which event starts it (webhook action, poll, schedule). Poll and webhook must both work; polling is the fallback when a forge has no webhooks. Idempotent: the same event twice makes one item. |
| **Queue** | Result goes to `outbox` with a `verdict` naming the workflow step, a human `summary` in `detail`, and a link back to its origin (`detail.request` or similar). Nothing is published without a person unless the project's `publish` mode is `auto` and the confidence rule allows it. |
| **Decide** | Reuses approve / edit / drop, assignment, SLA, escalation and approval quorum. Never a second approval mechanism. A dropped item is not re-queued. |
| **Publish** | One adapter method per forge action; unsupported forges raise `ForgeUnsupported`. A secondary action failing (for example a flag after a comment) is recorded in the result and does not fail the publish. |
| **Follow-up** | Reminders, closes and clean-ups are queued as new outbox items, once per request, never auto-published. Terminal states are explicit: answered, closed, dropped, failed. |
| **Clear** | The workflow ends when the cause ends (the reporter answers, the item closes), detected by webhook *and* polling. The state it set on the forge is undone only if rrm set it. |
| **Failure** | Errors are recorded on the item (`*_error` in `result`), audited, and visible in the dashboard. One broken project never stops the others (`try/except` per project in scans, with `log.exception`). |

## Checklist

Each row names where it lives. Tick all that apply; state in the commit message which do not and why.

### 1. Policy
- [ ] Keys in `FIELDS` (`src/rrm/web/policy.py`), each with its default and check, and a comment on the unit and the meaning of `0` or empty. Default is **off**.
- [ ] A rule that involves two keys goes at the end of `normalize_policy`.
- [ ] Field entries in `static/policy.js` (`POLICY_SECTIONS`); the browser reads the defaults from the server. Fields are `[key, type, label, help]`; help says the unit and what `0` does.
- [ ] Old rows keep working: `db._project_row` merges `DEFAULT_POLICY` under stored policies. New tables and columns are a step appended to `STEPS` in `schema.py`.

### 2. Backend
- [ ] Adapter methods on `ForgeAdapter` with an unsupported default, implemented per forge that supports it (`src/rrm/forges.py`).
- [ ] The work in a module of its own that takes `db` and the project (for example `followups.py`); a new kind of job is a function that takes a `JobRun`, with a line in `HANDLERS` (`worker.py`). The server calls the same functions, never a worker method.
- [ ] A state of its own is a class with only the steps that are legal in it (`typestate.py`, as in `needinfo.py`); nothing else writes the status.
- [ ] Scheduled scans hang off `_maybe_cleanup`, run on the maintenance lease, and are idempotent.
- [ ] Split projects (`tracker`): use `issue_view` / `issue_adapter` for issue-side work.
- [ ] Audit entries for every automatic state change (`db.audit`), notification events where a person should know.
- [ ] Retention: only terminal rows are deleted; the workflow's open rows are never cleaned up.

### 3. API
- [ ] Read endpoint for the dashboard (`GET /api/<workflow>`), registered in the module of its area in `api/`, with its `role` and, if project roles count, its `scope` (`access.py`). Mutations need the CSRF header and a role of approver or admin.
- [ ] Listed in the OpenAPI document if the existing endpoints in that area are.
- [ ] Bounded responses (cap, with a `total`).

### 4. Web UI
- [ ] **New-project wizard** (`projectWizard` in `newproject.js`): a step only if the workflow needs more than one answer; otherwise a field in an existing step. A step that does not apply to the chosen forge uses `skip()`. Defaults must be safe and are written into the created policy only when the step applies.
- [ ] **Edit wizard** (`viewProject` in `project.js`): the same options, same wording, in free mode. Each option lives in exactly one place; never duplicate it in the policy sections.
- [ ] **Dashboard view**: when the workflow has states of its own beyond the queue (waiting, reminded), a module of its own with a route in `ROUTES` (`app.js`), a sidebar link in `index.html`, a table via `table()` (so it stacks on phones) with project, item, who, age and **state**, linking to the queue for items that need action. Empty state sentence included.
- [ ] A workflow whose only states are queue states (a pending, approved or dropped item: stale nudges, escalation, approval quorum) needs no page of its own: the Workflow page and the queue list must show them (a badge for quorum progress, "escalated", "overdue"), and the audit log must record each automatic step.
- [ ] No inline styles, no `innerHTML` with data; new classes in `style.css`.
- [ ] The **Workflow page** (`workflow.py`) shows the new queue states in its stage counts and "Needs you" list. A new `verdict` that needs a human must appear there.
- [ ] Strings: English only unless the string is in an existing translated surface; if it is, add `de`, `fr`, `es`.

### 5. Documentation
- [ ] `docs/WEB_USER_GUIDE.md`: what the workflow does for the user, its states and what clears it, in the words shown on screen.
- [ ] `docs/WEB_DEVELOPER_GUIDE.md`: the policy keys with units and defaults, the API, and the limits (`# shortcut:` in code, a sentence in docs).
- [ ] Anything unverified against a real service is said to be mock-tested.

### 6. Tests
One scenario test per workflow walking the whole lifecycle, plus:
- [ ] Trigger by webhook and by polling.
- [ ] Each timed step with aged timestamps (set `published_at` back; never sleep).
- [ ] Idempotence: running the scan twice queues once; a dropped follow-up is not re-queued.
- [ ] Clear on answer and on close.
- [ ] Failure of the secondary action does not fail the publish.
- [ ] Dashboard API states at each stage.
- [ ] Browser test: the wizard step appears only for the forges it applies to, and the created project has the expected policy; the edit wizard has the same step.
- [ ] Full suite green before the final commit.

### 7. Commits
- [ ] Code and docs in one commit, tests in a second, `git commit -s`, focused. UI-only follow-ups (wizard, dashboard) may be separate commits **inside the same change set**, but all land before the workflow is called done.

## Review gate

A pull request or change set for a workflow must answer, in its description:

1. Which stages of the lifecycle exist, and which are n/a?
2. What state can the item be in, and where is each state visible?
3. What ends it, and what happens if the ending event is missed?
4. What happens on every forge that does not support it?
5. Which rows of the checklist are not met, and why?

## Reference implementation

The Bugzilla needinfo workflow meets this list: policy `needinfo_*`, adapter `request_info` / `info_answered` / `clear_info`, worker `remind_needinfo`, `needinfo.py` and `GET /api/needinfo`, wizard and edit-wizard **Needinfo** steps, the `#/needinfo` dashboard, and the tests `test_bugzilla_needinfo_*` and `test_bugzilla_unanswered_needinfo_*`.

## Status of the older workflows

Checked against this list; gaps found and fixed in the same change set.

| Workflow | Gap found | Fix |
|---|---|---|
| Stale nudges and close | Queued reminders stayed pending after the issue got activity or closed | `_retire_followups` drops them (also for needinfo reminders); audit `followup_retired` |
| Stale nudges and close | Not asked in the new-project wizard; no audit entries | Wizard fields; audit `stale_nudge`, `stale_close` |
| Escalation | One failing project stopped the scan for the rest; no audit entry; not in the wizard | Per-project `try/except`, audit `escalated`, wizard fields |
| SLA alert | Same isolation gap, no audit entry | Same fix, audit `sla_breach` |
| Approval quorum | Progress only visible inside an item; closing quorum not in the wizard | "N of M approvals" badge in the queue list; wizard field |
| Needinfo reminders | No audit entries | `needinfo_reminder`, `needinfo_close` |

Not changed: a stale reminder is also retired by `triage_issue` supersession as before; retiring runs on `ingest_issue` jobs only, so an issue that is closed without a webhook or poll keeps its reminder until the next sync.
