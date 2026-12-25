// The settings of a project: which fields there are, how they are called, and the form for them.
import { t } from './i18n.js';
import { state } from './state.js';
import { btn, cbox, checkField, field, h, inp, parseList, sel, toast } from './ui.js';
import { api } from './api.js';

export const FORGES = ['github', 'gitlab', 'forgejo', 'bitbucket', 'bugzilla', 'gerrit', 'azure'];
export const PROVIDERS = ['heuristic', 'openai', 'anthropic', 'ollama'];
const VERDICTS = ['approve', 'comment', 'request_changes'];
// [path, type, label, help]; type: bool | int | float | list | text | verdicts | enum:a,b,c
// A third element marks a group that only matters with pull request reviews.
const POLICY_SECTIONS = [
  ['What to process', [
    ['review_prs', 'bool', 'Review pull requests', 'Run an LLM review when a pull/merge request is opened.'],
    ['review_on_update', 'bool', 'Re-review on update', 'Review again when new commits are pushed to an already reviewed PR.'],
    ['triage_issues', 'bool', 'Triage issues', 'Check new issues for duplicates and suggest labels.'],
    ['skip_draft_prs', 'bool', 'Skip draft PRs', 'Ignore draft / work-in-progress pull requests.'],
    ['ignore_authors', 'list', 'Ignore authors', 'Comma-separated logins whose PRs/issues are never processed (e.g. dependabot).'],
    ['ignore_labels', 'list', 'Ignore labels', 'Comma-separated labels; items carrying any of them are skipped.'],
    ['skip_paths', 'list', 'Skip PRs touching only these paths', 'Comma-separated globs, e.g. docs/*, *.md. The PR is not reviewed when every changed file matches.'],
  ]],
  ['Review context', [
    ['review_mode', 'enum:context,tools,hybrid', 'Review mode', 'context: memory is put in the prompt; tools: the model queries memory itself; hybrid: both.'],
    ['window_days', 'int', 'History window (days)', 'How far back to look in project memory for context.'],
    ['max_diff_bytes', 'int', 'Max diff size (bytes)', 'Larger diffs are truncated before being sent to the LLM.'],
    ['chunk_large_diffs', 'bool', 'Chunk large diffs', 'Review diffs bigger than one prompt file by file instead of truncating them.'],
    ['incremental_review', 'bool', 'Incremental re-review', 'After a push, review only the files whose diff changed since the last review and carry over earlier findings on the others. A `/rrm review` comment always reviews everything.'],
    ['repo_context', 'bool', 'Repository context', 'Also show the model the changed files as they are at the PR head, and likely test files (REST forges only; costs extra API requests and tokens).'],
    ['repo_context_bytes', 'int', 'Repository context size (characters)', 'Upper bound for the file text added to each review.'],
    ['ci_context', 'bool', 'CI context', 'Read the PR\'s CI results (REST forges): failing checks are given to the model and listed in the review, pending ones are noted.'],
  ], true],
  ['Findings and verdicts', [
    ['review_guidelines', 'text', 'Review guidelines', 'Project rules added to the reviewer prompt (house style, what to focus on). Up to 4000 characters.'],
    ['path_rules', 'text', 'Per-path rules', 'One rule per line, glob: guideline, e.g. docs/*: only check spelling. Added to the prompt when a changed file matches.'],
    ['min_severity', 'enum:info,low,medium,high,critical', 'Minimum severity', 'Findings below this are dropped.'],
    ['ignore_patterns', 'list', 'Ignored finding patterns', 'Comma-separated pattern keys (e.g. missing-tests) that are never reported.'],
    ['suppress_after_dismissals', 'int', 'Suppress dismissed patterns after', 'Leave a finding pattern out of new reviews once admins dismissed it in this many earlier reviews (0 = never). Restoring a finding lowers the count.'],
    ['allowed_verdicts', 'verdicts', 'Allowed verdicts', 'Verdicts the bot may post; any other verdict is downgraded to "comment".'],
    ['check_linked_issues', 'bool', 'Check linked issues', 'Flag "fixes #N" issues that are already closed or look unrelated to the PR (judged from the synced issues).'],
    ['require_linked_issue', 'bool', 'Require a linked issue', 'With the check on: flag PRs that link no issue.'],
    ['patch_hygiene', 'bool', 'Patch hygiene checks', 'Add a note about over-long, empty or fixup commit subjects, trailing whitespace and conflict markers (REST forges only for commits).'],
    ['require_signoff', 'bool', 'Require Signed-off-by', 'With patch hygiene: flag commits without a Signed-off-by trailer.'],
  ], true],
  ['Review comments', [
    ['inline_comments', 'bool', 'Inline comments', 'Attach findings to the changed lines (GitHub, GitLab, Forgejo, Bitbucket). Findings outside the diff stay in the review text.'],
    ['suggested_changes', 'bool', 'Suggested changes', 'Ask for one-click ```suggestion fixes on line comments (applied by GitHub and GitLab; Forgejo shows them as code).'],
    ['pr_memory', 'bool', 'PR memory notes', 'Mention issues the PR closes ("fixes #N") and similar earlier PRs in the review.'],
    ['review_commands', 'bool', '/rrm review command', 'A comment starting with /rrm review on a PR queues a fresh review (GitHub: members and collaborators only).'],
    ['track_replies', 'bool', 'Learn from author replies', 'A comment by the pull request author that says fixed or won\'t fix updates the review memory (GitHub and Forgejo).'],
    ['mail_reply_cc', 'list', 'Mail reply Cc', 'Addresses (e.g. the mailing list) that also receive the published review of a patch received by e-mail.'],
  ], true],
  ['Reviewers and labels', [
    ['suggest_reviewers', 'int', 'Suggest reviewers (max, 0 = off)', 'Name up to this many past contributors who worked on the same topics in the review.'],
    ['assign_reviewers', 'bool', 'Request suggested reviewers', 'When a review is published, ask the suggested reviewers (see above) to review the PR. GitHub, GitLab and Forgejo only; a refusal is recorded but does not fail the publish.'],
    ['pr_label_rules', 'list', 'PR label rules', 'Comma-separated rules label:glob|glob, e.g. area/docs:docs/*, area/auth:src/auth/*. A PR touching a matching file gets the label when its review is published (GitHub, GitLab, Forgejo).'],
  ], true],
  ['Publishing', [
    ['publish.pr_review', 'enum:manual,auto', 'PR reviews', 'manual: wait in the review queue for approval; auto: publish without approval.'],
    ['publish.issue_triage', 'enum:manual,auto', 'Issue triage', 'manual: wait in the review queue for approval; auto: publish without approval.'],
    ['auto_publish_verdicts', 'verdicts', 'Auto-publish verdicts', 'With PR reviews on auto, only these verdicts publish automatically; the rest wait for approval.'],
    ['auto_publish_min_confidence', 'float', 'Auto-publish min confidence (0–1)', 'Below this model confidence an item always waits for approval.'],
    ['manual_paths', 'list', 'Always require approval for paths', 'Comma-separated globs, e.g. security/*. A PR touching any of them is never auto-published.'],
    ['auto_close_min_confidence', 'float', 'Auto-close min confidence (0–1)', 'Duplicates that would also be closed need at least this confidence to publish automatically.'],
    ['digest', 'enum:off,daily,weekly', 'Digest', 'A summary of the queue, decisions, SLA breaches and LLM use, sent to channels subscribed to the digest event.'],
    ['approvals_required', 'int', 'Approvals required', 'Distinct approvers needed before a pending result is published (1-5). Editing the result clears the approvals given so far.'],
    ['close_approvals_required', 'int', 'Approvals to close an issue', 'The same for results that close an issue. Above 1, closing is never automatic.'],
    ['assign_to', 'list', 'Assign new results to', 'Usernames, one per line. Each new pending result goes to the one with the fewest pending items.'],
    ['escalate_to', 'list', 'Escalate to', 'Usernames, one per line. A result still pending after the time below goes to one of them (an escalated notification is raised).'],
    ['escalate_after_hours', 'int', 'Escalate after (hours)', '0: never.'],
    ['link_prs_to_issues', 'bool', 'Link related PRs on issues', 'A triaged issue gets a note naming reviewed pull requests that say they fix it or whose wording is close to it.'],
    ['sla_hours', 'int', 'Decision SLA (hours)', 'A result still pending after this long raises an sla_breach notification, once. 0: off.'],
    ['daily_llm_calls', 'optint', 'Daily LLM calls', 'Calls per UTC day; then reviews and triage wait until midnight. Blank: unlimited.'],
    ['daily_llm_cost', 'optmoney', 'Daily LLM spend limit', 'Checked before each call, from the prices above. Blank: unlimited.'],
    ['daily_llm_tokens', 'optint', 'Daily LLM tokens', 'Input plus output tokens per UTC day (as reported by the provider; checked before each call). Blank: unlimited.'],
    ['auto_publish_max_findings', 'optint', 'Auto-publish max findings', 'PR reviews with more findings than this wait for approval. Empty: no limit.'],
    ['dry_run', 'bool', 'Dry run', 'Never post to the forge, even when approved or on auto.'],
  ]],
  ['Issue triage', [
    ['duplicate_threshold', 'float', 'Duplicate threshold (0–1)', 'Minimum similarity for an existing issue to count as a duplicate.'],
    ['duplicate_action', 'enum:comment,comment_label,comment_close', 'Duplicate action', 'comment: reply only; comment_label: also add the duplicate label; comment_close: also close the issue.'],
    ['duplicate_label', 'text', 'Duplicate label', 'Label added when the action includes labelling.'],
    ['triage_labels', 'bool', 'Apply suggested labels', 'Apply topic labels suggested by triage.'],
    ['label_vocabulary', 'list', 'Label vocabulary', 'Comma-separated labels the model may suggest (e.g. bug, feature, docs). Empty: any.'],
    ['ask_missing_info', 'bool', 'Ask for missing information', 'Bug reports lacking version, steps or logs get a comment asking for them.'],
    ['needs_info_label', 'text', 'Needs-info label', 'Label added with that comment (empty for none).'],
    ['cross_project_duplicates', 'list', 'Also look for duplicates in projects', 'Project slugs whose issues count as candidates; matches appear as slug#N. Comma separated.'],
    ['labels_from_history', 'bool', 'Label from author history', "When the issue text matches no topic, label it with the author's top topics from contributor memory."],
    ['comment_on_non_duplicates', 'bool', 'Comment on non-duplicates', 'Also post a triage comment when no duplicate was found.'],
  ]],
  ['Polling and sync', [
    ['poll_minutes', 'int', 'Poll the forge every (minutes)', 'Each poll queues new issues for triage; the results wait in the review queue. Without the Bugzilla filters below, the first poll only records what is already open. Set 0 to rely on webhooks or manual jobs.'],
    ['triage_statuses', 'list', 'Bugzilla statuses to triage', 'Comma-separated, e.g. NEW, UNCONFIRMED. Empty: every open bug. Setting this or the owners below also triages the matching bugs that already exist.'],
    ['triage_assignees', 'list', 'Bugzilla owners that count as unassigned', 'Comma-separated logins, e.g. samba-qa@samba.org (the default owner of new bugs). Empty: any assignee.'],
    ['poll_batch', 'int', 'Triage at most per poll', 'Bounds model cost: a poll or "Poll now" queues this many issues; the rest wait for the next one.'],
    ['sync_hours', 'int', 'Auto-sync issues every (hours)', 'Refresh duplicate detection memory without creating triage results. 0: manual sync only.'],
  ]],
  ['Stale issues', [
    ['stale_days', 'int', 'Nudge after (days)', 'Open synced issues idle this long get a reminder in the review queue (checked hourly). 0 disables.'],
    ['stale_message', 'text', 'Reminder text', '{days} is replaced by the idle period.'],
    ['stale_close_days', 'int', 'Propose closing after (days)', 'Open issues idle this long are proposed for closing (only issues that were nudged; needs the nudge on). 0 disables.'],
    ['stale_close_message', 'text', 'Closing message', 'Posted when closing; {days} is replaced.'],
    ['spam_action', 'enum:off,label,close', 'Spam handling', 'Issues that look like spam (spam words, mostly links) get a queue item that labels, or labels and closes, them without a comment; never auto-published.'],
    ['spam_label', 'text', 'Spam label', 'Label for suspected spam.'],
    ['priority_rules', 'list', 'Priority rules', 'Comma-separated rules label:keyword|keyword, e.g. priority-high:crash|data loss, priority-low:typo. The first rule whose keyword appears in a new issue labels it.'],
    ['stale_label', 'text', 'Stale label', 'Added with the reminder; blank for none.'],
  ]],
  ['Retention', [
    ['retention_days', 'optint', 'Keep finished data (days)', 'Finished jobs, published/dropped queue items, events and deliveries older than this are deleted. Blank: server default; 0: keep forever.'],
  ]],
];
const getp = (o, path) => path.split('.').reduce((x, k) => x?.[k], o);
const setp = (o, path, v) => {
  const ks = path.split('.');
  const last = ks.pop();
  ks.reduce((x, k) => (x[k] ??= {}), o)[last] = v;
};

// Model options: shown on the Model step of the project editor instead of in a policy section.
export const MODEL_FIELDS = [
  ['second_model', 'line', 'Second-opinion model', 'Name of another model on the same provider. Each PR is reviewed twice; only findings both reviews report in the same file and category are kept, the verdict is the milder one, and a disagreement holds the item for manual review. Doubles LLM cost.'],
  ['lenses', 'list', 'Review lenses', 'Comma-separated: correctness, security, tests, api-compat, performance, maintainability, or the name of a skill installed on the server (--skills-dir). Each reviews the PR from its angle (one model run per lens, several at a time) and the results are merged. Empty: one general review.'],
  ['lens_models', 'lines', 'Lens models', 'One per line, lens: model. That lens runs on the named model (same provider and key as the project) instead of the project\'s; the lens must be in the list above.'],
  ['synthesis_model', 'line', 'Merge and summary model', 'Model for the merge and summary calls; empty: the project\'s model.'],
  ['lens_synthesis', 'bool', 'Merge and summarise lens results', 'With lenses: the model groups findings that describe the same defect and writes the summary and the order (two more calls). It cannot add, change or drop findings.'],
  ['lens_preflight', 'lines', 'Lens preflight scripts', 'One per line, skill: script [args]. The script of that skill runs before the lens reviews and its output is given to the model as fact. Slow scripts hold the review back.'],
  ['llm_price_in', 'money', 'Price per million input tokens', 'In your own currency unit; 0 = unpriced. Used to show spend and to enforce the daily cost limit.'],
  ['llm_price_out', 'money', 'Price per million output tokens', 'Same unit as the input price.'],
  ['llm_prices', 'lines', 'Prices of other models', 'One per line, model: input output (per million tokens). For lens, merge and second-opinion models that cost differently from the two prices above.'],
];

// "Start from a preset" and "Save as preset" for the Model step. c holds the provider/model/baseUrl controls.
export function presetBar(presets, c, editor) {
  const pick = sel([['', presets.length ? 'Start from a preset…' : 'No presets saved yet'], ...presets.map((p) => [p.name, p.name])], '');
  const note = h('p', { class: 'help' });
  pick.addEventListener('change', () => {
    const p = presets.find((x) => x.name === pick.value);
    note.textContent = p ? `${p.description ? `${p.description} ` : ''}${t('Fills the fields below; change anything before saving.')}` : '';
    if (!p) return;
    const changed = (el) => el.dispatchEvent(new Event('change', { bubbles: true }));
    c.provider.value = p.llm.provider; c.model.value = p.llm.model;
    editor.set(p.policy);
    changed(c.provider); changed(c.model);
    c.baseUrl.value = p.llm.base_url;  // last: changing the provider drops a locked address
    c.baseUrl.readOnly = state.session.role !== 'admin' && !!p.llm.base_url;
    changed(c.baseUrl);
  });
  const name = inp('text', '', { placeholder: 'Preset name', maxlength: 60 });
  const save = btn('Save as preset', async () => {
    if (!name.value.trim()) throw new Error('Name the preset first');
    const pol = editor.read();
    const saved = await api('POST', '/api/presets', { name: name.value.trim(), description: '', llm: { provider: c.provider.value, model: c.model.value.trim(), base_url: c.baseUrl.value.trim() },
      policy: Object.fromEntries(MODEL_FIELDS.map(([k]) => [k, pol[k]])) });
    const i = presets.findIndex((x) => x.id === saved.id);
    if (i >= 0) presets[i] = saved; else { presets.push(saved); pick.append(h('option', { value: saved.name }, saved.name)); }
    toast(t('Preset {name} saved (the API key is not part of it)', { name: saved.name }), 'ok');
  }, 'small');
  return h('div', { class: 'preset-bar' }, field('Preset', pick), note,
    h('div', { class: 'row' }, name, save));
}

// Bugzilla needinfo options: shown on their own wizard step instead of in a policy section.
const NEEDINFO_FIELDS = [
  ['needinfo_flag', 'bool', 'Bugzilla needinfo flag', 'Bugzilla only: also request the missing information through a needinfo flag on the reporter, so it shows in their dashboard. Bugzilla clears it when they comment.'],
  ['needinfo_remind_days', 'int', 'Needinfo reminder after (days)', 'Bugzilla: a reporter who has not answered the needinfo request after this many days gets a reminder in the review queue (checked hourly). Needs the needinfo flag. 0 disables.'],
  ['needinfo_remind_message', 'text', 'Reminder text', '{days} is replaced by the days since the request.'],
  ['needinfo_close_days', 'int', 'Needinfo close after (days)', 'Bugzilla: propose closing as INCOMPLETE this many days after the reminder was published, if still unanswered. 0 disables.'],
  ['needinfo_close_message', 'text', 'Needinfo closing message', '{days} is replaced by the days since the reminder.'],
];

export function policyEditor(policy) {
  const readers = [];
  const writers = {}; // path -> (value) => void, to fill a control from a preset
  const num = (el, label, int) => {
    const n = int ? parseInt(el.value, 10) : parseFloat(el.value);
    if (Number.isNaN(n)) throw new Error(t('{field}: enter a number', { field: t(label) }));
    return n;
  };
  const make = ([path, type, label, help]) => {
    const v = getp(policy, path);
    if (type === 'bool') {
      const c = cbox(v);
      readers.push([path, () => c.checked]);
      writers[path] = (x) => { c.checked = !!x; };
      return checkField(label, c, help);
    }
    if (type === 'verdicts') {
      const boxes = VERDICTS.map((x) => [x, cbox((v || []).includes(x))]);
      readers.push([path, () => boxes.filter(([, c]) => c.checked).map(([x]) => x)]);
      return h('fieldset', null, h('legend', null, label),
        h('div', { class: 'inline-checks' }, boxes.map(([x, c]) => checkField(x, c))), h('small', { class: 'help' }, help));
    }
    let c;
    if (type.startsWith('enum:')) {
      c = sel(type.slice(5).split(','), v);
      readers.push([path, () => c.value]);
      writers[path] = (x) => { c.value = x; };
    } else if (type === 'int' || type === 'float') {
      const int = type === 'int';
      c = inp('number', v, int ? { min: 0, step: 1 } : { min: 0, max: 1, step: 0.01 });
      readers.push([path, () => num(c, label, int)]);
      writers[path] = (x) => { c.value = x; };
    } else if (type === 'optint') {
      c = inp('number', v ?? '', { min: 0, step: 1, placeholder: 'server default' });
      readers.push([path, () => (c.value.trim() === '' ? null : num(c, label, true))]);
      writers[path] = (x) => { c.value = x ?? ''; };
    } else if (type === 'money') {
      c = inp('number', v, { min: 0, step: 0.01 });
      readers.push([path, () => num(c, label, false)]);
      writers[path] = (x) => { c.value = x; };
    } else if (type === 'optmoney') {
      c = inp('number', v ?? '', { min: 0, step: 0.01, placeholder: 'unlimited' });
      readers.push([path, () => (c.value.trim() === '' ? null : num(c, label, false))]);
      writers[path] = (x) => { c.value = x ?? ''; };
    } else if (type === 'text') {
      c = h('textarea', { rows: 5, maxlength: 4000 }, v || '');
      readers.push([path, () => c.value.trim()]);
      writers[path] = (x) => { c.value = x || ''; };
    } else if (type === 'lines') {
      c = h('textarea', { rows: 3, class: 'mono', spellcheck: 'false' }, (v || []).join('\n'));
      readers.push([path, () => c.value.split('\n').map((x) => x.trim()).filter(Boolean)]);
      writers[path] = (x) => { c.value = (x || []).join('\n'); };
    } else if (type === 'list') {
      c = inp('text', (v || []).join(', '));
      readers.push([path, () => parseList(c.value)]);
      writers[path] = (x) => { c.value = (x || []).join(', '); };
    } else {
      c = inp('text', v);
      readers.push([path, () => c.value.trim()]);
      writers[path] = (x) => { c.value = x || ''; };
    }
    return field(label, c, help);
  };
  const node = h('div');
  const prOnly = [];
  const bzOnly = [];
  let schedule;
  for (const [title, fields, prs] of POLICY_SECTIONS) {
    const controls = fields.map((spec) => {
      const field = make(spec);
      if (['review_prs', 'review_on_update', 'skip_draft_prs', 'publish.pr_review', 'auto_publish_verdicts',
        'skip_paths', 'manual_paths', 'link_prs_to_issues'].includes(spec[0])) prOnly.push(field);
      return field;
    });
    const group = h('details', { class: 'policy-section' }, h('summary', null, title), h('div', { class: 'fields' }, controls));
    if (title === 'Polling and sync') bzOnly.push(controls[1], controls[2]);
    if (prs) prOnly.push(group);
    if (title === 'Polling and sync') schedule = group;
    else node.append(group);
  }
  const needinfo = h('div', { class: 'fields' }, NEEDINFO_FIELDS.map(make));
  const model = h('div', { class: 'fields' }, MODEL_FIELDS.map(make));
  const read = () => {
    const out = structuredClone(policy);
    for (const [path, fn] of readers) setp(out, path, fn());
    return out;
  };
  const set = (values) => { for (const [k, x] of Object.entries(values)) writers[k]?.(x); };
  return { node, needinfo, model, read, set, schedule, prOnly, bzOnly };
}
