// One item of the review queue: what was found, the draft, and the decision.
import { t } from './i18n.js';
import { canManageProject, drafts, main, state } from './state.js';
import {
  askText, badge, btn, cbox, checkField, chips, dialog, field, h, inp, kindName, link, muted, parseList, pct, safeUrl, statusBadge, table, toast,
  VERDICT_CLS, when,
} from './ui.js';
import { api } from './api.js';

const SEV_CLS = { critical: 'bad', high: 'bad', error: 'bad', medium: 'warn', warning: 'warn', low: 'info', info: 'info' };

export function canReview(item) {
  return [state.session.role, state.session.memberships?.[item.project_id]].some((r) => r === 'approver' || r === 'admin');
}

export function verdict(item) {
  return badge(({ request_changes: 'Request changes', comment: 'Comment', approve: 'Approve' })[item.verdict] || item.verdict,
    VERDICT_CLS[item.verdict] || '');
}

// Pairs each diff line with the findings that point at it (new-file side, same rule as the server's inline comments).
function annotateDiff(diff, findings) {
  const want = new Map();
  for (const f of findings) if (f.file_path && f.line) {
    const k = `${f.file_path}:${f.line}`;
    want.set(k, [...(want.get(k) || []), f]);
  }
  let path = '';
  let line = 0;
  return diff.split('\n').map((text) => {
    let hits = [];
    if (text.startsWith('+++ ')) { path = text.slice(4).trim().replace(/^b\//, ''); line = 0; }
    else if (text.startsWith('--- ') || text.startsWith('diff ')) { /* header */ }
    else if (text.startsWith('@@')) { const m = /\+(\d+)/.exec(text); line = m ? +m[1] : 0; }
    else if (path && line && !text.startsWith('-') && !text.startsWith('\\')) { hits = want.get(`${path}:${line}`) || []; line += 1; }
    return { text, hits };
  });
}

function diffView(r, findings, actions, target) {
  const cls = (l) => (l.startsWith('+++') || l.startsWith('---') || l.startsWith('diff ') ? 'meta' : l.startsWith('@@') ? 'hunk'
    : l.startsWith('+') ? 'add' : l.startsWith('-') ? 'del' : '');
  let match;
  const rows = annotateDiff(r.diff, findings).flatMap(({ text, hits }) => [h('span', { class: cls(text) }, `${text}\n`),
    ...hits.map((f) => {
      const note = h('span', { class: `note ${String(f.severity).toLowerCase()}`, tabindex: '-1' },
        `${f.severity}: ${f.message} `, actions(f));
      if (f === target) match = note;
      return note;
    })]);
  if (target && !match) toast('Location not found in the stored diff.');
  if (match) requestAnimationFrame(() => { match.focus(); match.scrollIntoView({ block: 'center' }); });
  return h('div', null, h('pre', { class: 'diff', tabindex: '0', role: 'region', 'aria-label': 'Diff' }, rows),
    r.truncated && h('p', { class: 'muted' }, 'Diff truncated.'));
}

function findingsList(findings, actions = null) {
  return findings.map((f) => h('article', { class: 'finding' },
    h('div', { class: 'row' }, badge(f.severity || '?', SEV_CLS[String(f.severity).toLowerCase()] || ''), h('strong', null, f.pattern_key)),
    f.file_path && h('code', { class: 'muted' }, `${f.file_path}${f.line ? `:${f.line}` : ''}`),
    h('div', { class: 'msg' }, f.message, f.suggestion && h('div', { class: 'sugg' }, t('Suggestion: {text}', { text: f.suggestion }))),
    actions && h('div', { class: 'row' }, actions(f))));
}

function compareView(id) {
  const box = h('div');
  const d = h('details', null, h('summary', null, 'Compare with the previous review'), box);
  let loaded = false;
  d.addEventListener('toggle', async () => {
    if (!d.open || loaded) return;
    loaded = true;
    try {
      const c = await api('GET', `/api/outbox/${id}/compare`);
      if (!c.previous) { box.replaceChildren(h('p', { class: 'muted' }, 'This is the first review of this pull request.')); return; }
      const part = (title, items) => [h('h4', null, `${t(title)} (${items.length})`), items.length ? findingsList(items) : h('p', { class: 'muted' }, 'None.')];
      box.replaceChildren(h('p', { class: 'muted' }, t('Against review #{id} ({status}, {verdict}).', { id: c.previous.id, status: t(c.previous.status), verdict: c.previous.verdict || t('no verdict') })),
        ...part('New', c.new), ...part('Resolved', c.resolved), ...part('Still open', c.persisting));
    } catch (e) {
      box.replaceChildren(h('p', { class: 'muted' }, e.message));
    }
  });
  return d;
}

function candidatesTable(cands, mark) {
  return table(['ID', 'Title', 'Similarity', 'Status', 'URL', ...(mark ? [''] : [])], cands.map((c) => [
    c.external_id, c.title, typeof c.similarity === 'number' ? c.similarity.toFixed(2) : '', c.status,
    safeUrl(c.url) ? link(c.url, c.url) : c.url, ...(mark ? [mark(c)] : []),
  ]), 'No candidate duplicates.');
}

// The text, labels and close action that will be published. Unsaved changes are kept while the reader looks at other items.
function draftEditor(full, editable) {
  const { id } = full;
  const token = state.token;
  const kept = drafts.get(id);
  const body = h('textarea', { rows: 12, readonly: !editable, spellcheck: 'true' });
  body.value = kept?.body ?? full.body;
  const labels = inp('text', kept?.labels ?? full.labels.join(', '), { readonly: !editable });
  const close = full.kind === 'issue_triage' ? cbox(kept?.close ?? full.close, { disabled: !editable }) : null;
  const note = h('span', { class: 'muted', role: 'status' }, kept && 'Unsaved changes');
  const edits = () => {
    const e = {};
    if (body.value !== full.body) e.body = body.value;
    const l = parseList(labels.value);
    if (l.join('\n') !== (full.labels || []).join('\n')) e.labels = l;
    if (close && close.checked !== full.close) e.close = close.checked;
    return e;
  };
  const mark = () => {
    if (token !== state.token) return;
    const changes = edits();
    if (Object.keys(changes).length) drafts.set(id, { ...changes, labels: changes.labels ? labels.value : undefined });
    else drafts.delete(id);
    note.textContent = drafts.has(id) ? t('Unsaved changes') : '';
    const flag = main.querySelector(`.queue-item[data-id="${id}"] .draft-flag`);
    discard.hidden = !drafts.has(id);
    if (flag) flag.hidden = !drafts.has(id);
  };
  for (const input of [body, labels, close]) input?.addEventListener('input', mark);
  const save = async () => {
    const changes = edits();
    if (!Object.keys(changes).length) return;
    Object.assign(full, await api('PUT', `/api/outbox/${id}`, changes));
    mark();
  };
  const discard = btn('Discard local changes', async () => {
    if (!await dialog('Discard unsaved changes?', { body: 'The draft goes back to its last saved text.', ok: 'Discard changes', danger: true })) return;
    body.value = full.body;
    labels.value = full.labels.join(', ');
    if (close) close.checked = full.close;
    mark();
  }, 'small');
  discard.hidden = !kept;
  const panel = h('div', null,
    field('Body', body, editable ? 'Markdown posted to the forge when approved.' : 'Read-only'),
    field('Labels (comma-separated)', labels),
    close && checkField('Close issue', close, 'Close the issue when published.'), discard);
  return { panel, note, body, close, mark, save, kept: !!kept };
}

function historyPanel(full) {
  return h('div', null,
    h('p', null, 'Created', ' ', when(full.created_at)),
    full.decided_by && h('p', null, t('Decided by {user} ', { user: full.decided_by }), when(full.decided_at)),
    full.published_at && h('p', null, 'Published', ' ', when(full.published_at)),
    full.result && [h('h3', null, 'Result'), h('pre', null, JSON.stringify(full.result, null, 2))],
    full.kind === 'pr_review' && compareView(full.id));
}

// Why someone should look twice before publishing.
function warnings(full, item) {
  const { approvals = [], unconfirmed = [], injection = [] } = full.detail || {};
  return [
    item.approvals && h('p', { role: 'note' }, `${t('{n} of {need} approvals', { n: approvals.length, need: item.approvals[1] })} · ${approvals.join(', ')}`),
    unconfirmed.length > 0 && h('p', { class: 'injection', role: 'note' }, t('Held for review: the second model did not confirm {n} finding(s): {findings}', { n: unconfirmed.length, findings: unconfirmed.map((f) => f.message).join('; ') })),
    injection.length > 0 && h('p', { class: 'injection', role: 'note' }, t('Held for review: the submitted text looks like it tries to steer the model ({signs}). Check the review before publishing.', { signs: injection.join(', ') })),
    full.error && h('pre', { class: 'error' }, full.error)];
}

function triagePanel(full, editable, duplicate) {
  const d = full.detail || {};
  return [
    d.technical_review && h('section', null, h('h3', null, 'Technical assessment'),
      h('p', { class: 'review-summary' }, d.technical_review)),
    d.reasoning && h('details', null, h('summary', null, 'Reasoning'), h('p', { class: 'review-summary' }, d.reasoning)),
    h('h3', null, 'Candidate duplicates'),
    candidatesTable(d.candidates || [], editable && ((c) => btn(full.duplicate_of === c.external_id ? 'Chosen' : 'Mark as duplicate', duplicate(c.external_id)))),
    editable && full.duplicate_of && btn('Not a duplicate', duplicate('')),
    (d.suggested_labels || []).length > 0 && h('p', null, 'Suggested labels: ', chips(d.suggested_labels))];
}

export async function outboxDetail(item, controls, reload, initialTab) {
  const id = item.id;
  const path = `/api/outbox/${id}`;
  const full = await api('GET', path);
  const review = full.kind === 'pr_review';
  const editable = canReview(full) && ['pending', 'failed'].includes(full.status);
  const d = full.detail || {};
  const draft = draftEditor(full, editable);
  const history = historyPanel(full);
  // Do not allow another decision, edit or row change while a write is in flight.
  const write = (fn) => async () => {
    const queue = root.closest('.queue');
    if (!queue || queue.inert) return;
    queue.inert = true;
    try { await fn(); } finally { queue.inert = false; }
  };
  const evidence = review ? 'Findings' : 'Triage';
  const tabs = h('div', { class: 'tabs' });
  const content = h('div');
  let active;
  let diff;
  const findings = d.findings || [];
  const dismissed = new Set(d.dismissed);
  async function changeFinding(f, changes) {
    const result = await api('POST', `${path}/findings`, { finding_id: f.finding_id, ...changes });
    if (draft.body.value === full.body && result.body_regenerated) draft.body.value = result.body;
    else toast('Your text was preserved. Check the draft before publishing.');
    full.body = result.body;
    if (changes.message) f.message = changes.message;
    if (changes.dismissed === true) dismissed.add(f.finding_id);
    if (changes.dismissed === false) dismissed.delete(f.finding_id);
    item.findings = findings.length - dismissed.size;
    item.body = result.body;
    const count = root.closest('.queue')?.querySelector(`.queue-item[data-id="${id}"] .finding-count`);
    if (count) count.textContent = `${t('Findings')} ${item.findings}`;
    draft.mark();
    show(active);
  }
  function findingActions(f) {
    const off = dismissed.has(f.finding_id);
    const toggle = btn(off ? 'Restore' : 'Dismiss', write(() => changeFinding(f, { dismissed: !off })), 'small');
    toggle.setAttribute('aria-label', `${toggle.textContent} ${f.pattern_key}`);
    return [active !== 'Diff' && f.file_path && f.line && btn('View in diff', () => show('Diff', f), 'small'),
      off && badge('Dismissed', 'dismissed'), editable && toggle, editable && btn('Edit', write(async () => {
        const message = await askText('Edit finding', { label: 'Finding text', type: 'textarea', value: f.message, ok: 'Save' });
        if (message && message !== f.message) await changeFinding(f, { message });
      }), 'small')];
  }
  async function duplicate(value) {
    if (!await dialog(value ? t('Mark as duplicate of #{ref}?', { ref: value }) : 'Not a duplicate?', { body: 'This replaces the draft, the labels and the close action.', ok: 'Replace draft', danger: true })) return;
    await api('POST', `${path}/duplicate`, { duplicate_of: value });
    drafts.delete(id);
    await reload();
  }
  const names = [evidence, ...(review ? ['Diff'] : []), 'Draft', 'History'];
  for (const key of names) tabs.append(h('button', { type: 'button', onclick: () => show(key) }, key));
  async function show(name, target) {
    active = name;
    names.forEach((key, i) => tabs.children[i].setAttribute('aria-pressed', String(key === name)));
    if (review) tabs.firstChild.textContent = `${t('Findings')} ${findings.length - dismissed.size}`;
    if (name === 'Draft') content.replaceChildren(draft.panel);
    else if (name === 'History') content.replaceChildren(history);
    else if (name === 'Diff') {
      content.replaceChildren(muted('Loading…'));
      try {
        diff ??= api('GET', `${path}/diff`);
        const r = await diff;
        if (active === name) content.replaceChildren(diffView(r, findings, findingActions, target));
      } catch (e) {
        diff = null;
        if (active === name) content.replaceChildren(h('p', { class: 'error' }, e.message), btn('Retry', () => show(name)));
      }
    } else {
      content.replaceChildren(h('div', null, d.summary && h('p', { class: 'review-summary' }, d.summary),
        review ? (findings.length ? findingsList(findings, findingActions) : muted('No findings.'))
          : triagePanel(full, editable, (ref) => write(() => duplicate(ref)))));
    }
  }
  const assign = async (who) => {
    if (who === null) return;
    await api('POST', `${path}/assign`, { assignee: who });
    toast(who ? 'Assigned' : 'Unassigned', 'ok');
    await reload();
  };
  const retry = full.status === 'failed';
  const approve = retry ? 'Retry' : item.approvals || draft.close ? 'Approve' : 'Approve & publish';
  const decide = async (action) => {
    if (action === 'drop') {
      if (!await dialog(t('Drop {item}?', { item: `${full.project_slug} #${full.target_ref}` }), { body: 'Nothing is published. Unsaved changes are discarded.', ok: 'Drop', danger: true })) return;
    } else {
      if (!await dialog(`${t(approve)} ${full.project_slug} #${full.target_ref}?`, { ok: approve,
        body: [drafts.has(id) && 'Your unsaved changes are saved first.', draft.close?.checked && 'This will close the issue when published.'] })) return;
      await draft.save();
    }
    const result = await api('POST', `${path}/${action}`);
    drafts.delete(id);
    toast(result.status === 'pending' ? 'Vote recorded. Another approval is required.' : action === 'drop' ? 'Dropped' : 'Queued for publishing', 'ok');
    await reload();
  };
  const [back, prev, next] = controls;
  const root = h('article', { class: 'review' },
    h('div', { class: 'review-scroll' },
      h('header', null, back, h('span', { class: 'grow muted' }, `${full.project_slug} / ${kindName(full.kind)} #${full.target_ref}`), prev, next),
      h('h2', null, link(full.target_url, full.target_title || `#${full.target_ref}`)),
      h('div', { class: 'row' }, full.verdict && verdict(full), statusBadge(full.status), full.auto && badge('auto'),
        full.assignee && muted(`@${full.assignee}`), when(full.created_at), full.confidence != null && muted(t('confidence {n}', { n: pct(full.confidence) })),
        full.duplicate_of && badge(t('duplicate of #{ref}', { ref: full.duplicate_of }), 'warn'), chips(full.labels),
        h('span', { class: 'item-tools' },
          editable && full.assignee !== state.session.username && btn('Assign to me', write(() => assign(state.session.username)), 'small'),
          editable && btn('Assign to…', write(async () => assign(await askText('Assign review', { label: 'Username', value: full.assignee || '', help: 'Leave empty to unassign.', required: false, ok: 'Assign' }))), 'small'),
          canManageProject(full.project_id) && (review || full.kind === 'issue_triage') && btn('Re-review', async () => {
            await api('POST', `/api/projects/${full.project_id}/enqueue`, { kind: review ? 'review_pr' : 'triage_issue', ref: full.target_ref });
            toast('Review queued; the result will appear as a new item', 'ok');
          }, 'small'))),
      warnings(full, item),
      tabs, content),
    (editable || draft.kept) && h('footer', null,
      editable && btn('Drop', write(() => decide('drop')), 'danger'), h('span', { class: 'grow' }, draft.note),
      editable && btn('Save draft', write(async () => { await draft.save(); toast('Saved', 'ok'); await reload(); }), 'save-draft'),
      editable && btn(approve, write(() => decide(retry ? 'requeue' : 'approve')), 'primary')));
  show(initialTab || evidence);
  return root;
}
