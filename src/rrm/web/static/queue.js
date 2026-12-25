// The review queue and one item in it.
import { t } from './i18n.js';
import { drafts, LIMIT, main, queueLink, shell, state } from './state.js';
import {
  askText, badge, btn, cbox, checkField, chips, dialog, emptyState, field, go, guard, h, inp, kindName, link, muted, pager, parseList, pct, qs,
  safeUrl, sel, statusBadge, table, toast, VERDICT_CLS, when,
} from './ui.js';
import { api } from './api.js';

const SEV_CLS = { critical: 'bad', high: 'bad', error: 'bad', medium: 'warn', warning: 'warn', low: 'info', info: 'info' };

function canReview(item) {
  return [state.session.role, state.session.memberships?.[item.project_id]].some((r) => r === 'approver' || r === 'admin');
}

function verdict(item) {
  return badge(({ request_changes: 'Request changes', comment: 'Comment', approve: 'Approve' })[item.verdict] || item.verdict,
    VERDICT_CLS[item.verdict] || '');
}

export async function viewQueue(q) {
  const token = state.token;
  const status = q.get('status') || 'pending';
  const project = q.get('project') || '';
  let search = q.get('q') || '';
  const assignee = q.get('assignee') || '';
  const recent = q.get('recent') || '';
  const filters = { status, project, q: search, assignee, recent };
  let offset = +q.get('offset') || 0;
  let current = +q.get('item') || 0;
  const fetchPage = (item) => api('GET', `/api/outbox${qs({ status, project_id: project, q: search, assignee, recent, limit: LIMIT, offset, counts: 1, item })}`);
  const [projects, saved, initial] = await Promise.all([
    api('GET', '/api/projects').then((r) => r.items), api('GET', '/api/me/filters').then((r) => r.items), fetchPage(current || null),
  ]);
  if (token !== state.token) return;
  offset = initial.offset ?? offset;
  delete initial.offset;
  const list = h('div', { class: 'queue-list' });
  const reader = h('section', { class: 'reader', 'aria-label': 'Review' });
  const pg = h('div');
  const tabs = h('div', { class: 'tabs' });
  const selected = () => [...list.querySelectorAll('input:checked')].map((e) => +e.value);
  const all = cbox(false, { 'aria-label': 'Select all on page', onchange: () => {
    list.querySelectorAll('input').forEach((c) => { c.checked = all.checked; });
    selection();
  } });
  const count = h('strong');
  const addLabels = inp('text', '', { placeholder: 'Labels, comma separated', 'aria-label': 'Labels to add to selected items' });
  const bulk = (action) => async () => {
    const ids = selected();
    if (!ids.length) throw new Error('Select at least one pending item');
    if (ids.some((id) => drafts.has(id))) throw new Error('Save selected drafts before applying a bulk action.');
    const add = parseList(addLabels.value);
    if (action === 'label' && !add.length) throw new Error('Enter labels');
    if (action === 'approve' && !await dialog(t('Approve {n} item(s)?', { n: ids.length }), { body: 'They are published as soon as they have enough approvals.', ok: 'Approve' })) return;
    if (action === 'drop' && !await dialog(t('Drop {n} item(s)?', { n: ids.length }), { body: 'Nothing is published for them.', ok: 'Drop', danger: true })) return;
    const r = await api('POST', '/api/outbox/bulk', { ids, action, add });
    toast(t('{n} of {total} updated', { n: r.updated, total: ids.length }), 'ok');
    addLabels.value = '';
    list.querySelectorAll('input').forEach((c) => { c.checked = false; });
    await reload();
  };
  const actions = h('div', { class: 'row', hidden: true }, count,
    btn('Approve selected', bulk('approve'), 'primary small'), btn('Drop selected', bulk('drop'), 'danger small'),
    addLabels, btn('Add labels', bulk('label'), 'small'));
  function selection() {
    const n = selected().length;
    const total = list.querySelectorAll('input').length;
    all.hidden = !total;
    all.checked = n > 0 && n === total;
    all.indeterminate = n > 0 && n < total;
    actions.hidden = !n;
    count.textContent = t('{n} selected', { n });
  }
  const savedBar = h('div', { class: 'row' },
    saved.length > 0 && h('label', null, 'Saved filters', sel([['', 'Choose…'], ...saved.map((f) => [f.id, f.name])], '', {
      onchange: (e) => { const f = saved.find((x) => String(x.id) === e.target.value); if (f) go('queue', { status: 'pending', project: '', q: '', ...f.filter }); },
    })),
    btn('Save this filter', async () => {
      const name = await askText('Save this filter', { label: 'Name', ok: 'Save' });
      if (!name) return;
      await api('POST', '/api/me/filters', { name, filter: filters });
      toast('Filter saved', 'ok');
      await shell.route();
    }, 'small'),
    saved.length > 0 && sel([['', 'Delete a saved filter…'], ...saved.map((f) => [f.id, f.name])], '', {
      'aria-label': 'Delete a saved filter',
      onchange: guard(async (e) => { await api('DELETE', `/api/me/filters/${e.target.value}`); toast('Filter deleted', 'ok'); await shell.route(); }),
    }));
  let searchTimer;
  const searchInput = inp('search', search, { placeholder: 'Search reviews…', 'aria-label': 'Search reviews…',
    oninput: () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => applySearch().catch(() => {}), 250);
    } });
  async function applySearch() {
    clearTimeout(searchTimer);
    if (token !== state.token || search === searchInput.value.trim()) return;
    filters.q = search = searchInput.value.trim();
    offset = 0;
    locationFor(null);
    await reload();
  }
  const more = h('details', { open: !!recent || !['all', 'pending', 'failed'].includes(status) || !!assignee && !(status === 'pending' && assignee === 'me') },
    h('summary', null, 'Filters'),
    h('div', { class: 'row' },
      h('label', null, 'Status', sel(['pending', ['in_flight', 'Approved and publishing'], 'approved', 'publishing', 'published', 'dropped', 'failed', 'all'], status,
        { onchange: (e) => go('queue', { ...filters, status: e.target.value }) })),
      h('label', null, 'Assigned', sel([['', 'Anyone'], ['me', 'Me'], ['none', 'Unassigned']], assignee,
        { onchange: (e) => go('queue', { ...filters, assignee: e.target.value }) })),
      h('label', null, 'Decided or published', sel([['', 'Any time'], ['7d', 'Last 7 days']], recent,
        { onchange: (e) => go('queue', { ...filters, recent: e.target.value }) }))), savedBar);
  const updated = btn('Queue changed · Refresh', () => reload(), 'small');
  updated.hidden = true;
  const root = h('div', { class: current ? 'queue reading' : 'queue' }, h('h1', null, 'Review queue'),
    h('div', { class: 'workspace' },
      h('section', { class: 'inbox', 'aria-label': 'Review queue' },
        h('div', { class: 'queue-tools' },
          h('form', { role: 'search', onsubmit: guard(applySearch) }, searchInput),
          h('div', { class: 'row' }, all, sel([['', 'All projects'], ...projects.map((p) => [p.id, p.name || p.slug])], project,
            { class: 'project', 'aria-label': 'Project', onchange: (e) => go('queue', { ...filters, project: e.target.value }) }), more),
          actions, updated, tabs),
        list, pg, h('div', { class: 'keybar' }, 'J / K navigate · X select · Enter draft · / search')), reader));
  let page;
  let revision = 0;
  let request = 0;
  function locationFor(id) {
    if (token === state.token) history.replaceState(null, '', `#/queue${qs({ ...filters, offset: offset || null, item: id || null })}`);
  }
  function back() {
    root.classList.remove('reading');
    locationFor(null);
    list.querySelector('.current button')?.focus();
  }
  function move(step) {
    const i = page.items.findIndex((r) => r.id === current);
    const next = page.items[i + step];
    if (next) open(next.id);
  }
  async function open(id, reveal = true, tab = '') {
    const seq = ++revision;
    current = id;
    if (reveal) {
      root.classList.add('reading');
      locationFor(id);
    }
    for (const row of list.querySelectorAll('.queue-item')) {
      const active = +row.dataset.id === id;
      row.classList.toggle('current', active);
      row.querySelector('button').setAttribute('aria-pressed', String(active));
      if (active && reveal) requestAnimationFrame(() => row.scrollIntoView({ block: 'nearest' }));
    }
    const index = page.items.findIndex((r) => r.id === id);
    if (index < 0) {
      root.classList.remove('reading');
      reader.replaceChildren(h('p', { class: 'empty' }, 'Select a review to see its details.'));
      return;
    }
    const prev = btn('‹', () => move(-1), 'small');
    const next = btn('›', () => move(1), 'small');
    prev.disabled = index === 0;
    next.disabled = index === page.items.length - 1;
    prev.setAttribute('aria-label', t('Previous review'));
    next.setAttribute('aria-label', t('Next review'));
    const controls = [btn('List', back, 'back small'), prev, next];
    reader.replaceChildren(h('p', { class: 'empty' }, 'Loading…'));
    try {
      const detail = await outboxDetail(page.items[index], controls, reload, tab);
      if (seq === revision && token === state.token) reader.replaceChildren(detail);
    } catch (e) {
      if (seq === revision) reader.replaceChildren(btn('List', back, 'back'), h('p', { class: 'error' }, e.message), btn('Retry', () => open(id)));
    }
  }
  function paint(d, initialLoad = false) {
    const checked = new Set(selected());
    const previousScroll = list.scrollTop;
    const previousIndex = page?.items.findIndex((r) => r.id === current) ?? 0;
    page = d;
    updated.hidden = true;
    if (!search && !project && !recent) queueLink.dataset.count = d.counts.pending;
    const quick = [['Pending', 'pending', '', d.counts.pending], ['Mine', 'pending', 'me', d.counts.mine],
      ['Failed', 'failed', '', d.counts.failed], ['All', 'all', '', d.counts.total]];
    tabs.replaceChildren(...quick.map(([name, s, a, n]) => h('a', {
      href: `#/queue${qs({ ...filters, status: s, assignee: a })}`, 'aria-current': status === s && assignee === a ? 'page' : null,
    }, t(name), ` ${n}`)));
    list.replaceChildren(...d.items.map((item) => h('div', { class: 'queue-item', 'data-id': item.id },
      item.status === 'pending' && canReview(item) && cbox(checked.has(item.id), {
        value: item.id, onchange: selection, 'aria-label': t('Select {item}', { item: `${item.project_slug} #${item.target_ref}` }) }),
      h('button', { type: 'button', onclick: () => open(item.id) },
        h('span', { class: 'queue-meta' }, `${item.project_slug} · ${item.kind === 'pr_review' ? 'PR' : 'Issue'} #${item.target_ref}`, when(item.created_at)),
        h('strong', null, item.target_title || `#${item.target_ref}`),
        h('span', { class: 'queue-meta' }, item.status !== 'pending' && statusBadge(item.status), item.verdict && verdict(item),
          item.approvals && badge(t('{n}/{need} approvals', { n: item.approvals[0], need: item.approvals[1] }), 'warn'),
          h('span', { class: 'end' }, item.assignee === state.session.username ? t('Mine') : item.assignee,
            item.findings != null && [item.assignee ? ' · ' : '', h('span', { class: 'finding-count' }, `${t('Findings')} ${item.findings}`)]),
          h('span', { class: 'draft-flag', hidden: !drafts.has(item.id) }, 'Unsaved changes'))))));
    list.scrollTop = previousScroll;
    if (!d.items.length) {
      const plain = status === 'pending' && !project && !search && !assignee && !recent;
      list.append(plain ? emptyState('All caught up', 'New results appear here when they wait for a decision.')
        : emptyState('No matching reviews.', 'Nothing matches these filters.', h('a', { href: '#/queue' }, 'Reset filters')));
    }
    pg.replaceChildren();
    if (offset || d.total > LIMIT) pg.append(pager(d.total, offset, (o) => go('queue', { ...filters, offset: o })));
    selection();
    const found = d.items.some((r) => r.id === current);
    if (initialLoad && current && !found) {
      toast('That review is no longer in this view.');
      back();
    }
    const id = found ? current : d.items[Math.max(0, Math.min(previousIndex, d.items.length - 1))]?.id;
    if (!id) locationFor(null);
    open(id, !!id && root.classList.contains('reading'));
  }
  let loading = false;
  async function reload(background = false) {
    if (background && loading) return;
    const seq = ++request;
    loading = true;
    let d;
    try { d = await fetchPage(); } finally { if (seq === request) loading = false; }
    if (seq !== request || token !== state.token) return;
    if (background && current) {
      updated.hidden = d.total === page.total && d.items.every((r, i) => {
        const old = page.items[i];
        return old?.id === r.id && old.status === r.status && old.assignee === r.assignee && old.body === r.body &&
          old.findings === r.findings && old.approvals?.[0] === r.approvals?.[0] && old.close === r.close &&
          old.labels.join('\n') === r.labels.join('\n');
      }) && Object.keys(d.counts).every((key) => d.counts[key] === page.counts[key]);
      return;
    }
    if (!d.items.length && offset) { go('queue', { ...filters, offset: Math.max(0, offset - LIMIT) }); return; }
    paint(d);
  }
  state.refresh = async () => { if (!root.inert) await reload(true); };
  state.queueKey = (e) => {
    if (token !== state.token || root.inert || e.ctrlKey || e.metaKey || e.altKey || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName)) return;
    const box = list.querySelector('.current input');
    if (e.key === 'j' || e.key === 'k') move(e.key === 'j' ? 1 : -1);
    else if (e.key === 'x' && box) box.click();
    else if (e.key === '/') { back(); searchInput.focus(); }
    else if (e.key === 'Enter' && current && !/^(BUTTON|A|SUMMARY)$/.test(e.target.tagName)) open(current, true, 'Draft');
    else if (e.key === 'a' || e.key === 'd') actions.querySelector(e.key === 'a' ? '.primary' : '.danger').click();
    else return;
    e.preventDefault();
  };
  paint(initial, true);
  return root;
}

document.addEventListener('keydown', (e) => { if (!document.querySelector('dialog[open]')) state.queueKey?.(e); });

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

async function outboxDetail(item, controls, reload, initialTab) {
  const id = item.id;
  const path = `/api/outbox/${id}`;
  const full = await api('GET', path);
  const review = full.kind === 'pr_review';
  const editable = canReview(full) && ['pending', 'failed'].includes(full.status);
  const d = full.detail || {};
  const draft = drafts.get(id);
  const ta = h('textarea', { rows: 12, readonly: !editable, spellcheck: 'true' });
  ta.value = draft?.body ?? full.body;
  const lab = inp('text', draft?.labels ?? full.labels.join(', '), { readonly: !editable });
  const close = full.kind === 'issue_triage' ? cbox(draft?.close ?? full.close, { disabled: !editable }) : null;
  const dirty = h('span', { class: 'muted', role: 'status' });
  const token = state.token;

  const edits = () => {
    const e = {};
    if (ta.value !== full.body) e.body = ta.value;
    const l = parseList(lab.value);
    if (l.join('\n') !== (full.labels || []).join('\n')) e.labels = l;
    if (close && close.checked !== full.close) e.close = close.checked;
    return e;
  };
  const mark = () => {
    if (token !== state.token) return;
    const changes = edits();
    if (Object.keys(changes).length) drafts.set(id, { ...changes, labels: changes.labels ? lab.value : undefined });
    else drafts.delete(id);
    dirty.textContent = drafts.has(id) ? t('Unsaved changes') : '';
    const flag = main.querySelector(`.queue-item[data-id="${id}"] .draft-flag`);
    discard.hidden = !drafts.has(id);
    if (flag) flag.hidden = !drafts.has(id);
  };
  for (const input of [ta, lab, close]) input?.addEventListener('input', mark);
  const save = async () => {
    const changes = edits();
    if (!Object.keys(changes).length) return;
    Object.assign(full, await api('PUT', path, changes));
    mark();
  };
  // Do not allow another decision, edit or row change while a write is in flight.
  const write = (fn) => async () => {
    const queue = root.closest('.queue');
    if (!queue || queue.inert) return;
    queue.inert = true;
    try { await fn(); } finally { queue.inert = false; }
  };
  const discard = btn('Discard local changes', async () => {
    if (!await dialog('Discard unsaved changes?', { body: 'The draft goes back to its last saved text.', ok: 'Discard changes', danger: true })) return;
    ta.value = full.body;
    lab.value = full.labels.join(', ');
    if (close) close.checked = full.close;
    mark();
  }, 'small');
  discard.hidden = !draft;
  const draftPanel = h('div', null,
    field('Body', ta, editable ? 'Markdown posted to the forge when approved.' : 'Read-only'),
    field('Labels (comma-separated)', lab),
    close && checkField('Close issue', close, 'Close the issue when published.'), discard);
  const historyPanel = h('div', null,
    h('p', null, 'Created', ' ', when(full.created_at)),
    full.decided_by && h('p', null, t('Decided by {user} ', { user: full.decided_by }), when(full.decided_at)),
    full.published_at && h('p', null, 'Published', ' ', when(full.published_at)),
    full.result && [h('h3', null, 'Result'), h('pre', null, JSON.stringify(full.result, null, 2))],
    review && compareView(id));
  const evidence = review ? 'Findings' : 'Triage';
  const tabs = h('div', { class: 'tabs' });
  const content = h('div');
  let active;
  let diff;
  const findings = d.findings || [];
  const dismissed = new Set(d.dismissed);
  async function changeFinding(f, changes) {
    const result = await api('POST', `${path}/findings`, { finding_id: f.finding_id, ...changes });
    if (ta.value === full.body && result.body_regenerated) ta.value = result.body;
    else toast('Your text was preserved. Check the draft before publishing.');
    full.body = result.body;
    if (changes.message) f.message = changes.message;
    if (changes.dismissed === true) dismissed.add(f.finding_id);
    if (changes.dismissed === false) dismissed.delete(f.finding_id);
    item.findings = findings.length - dismissed.size;
    item.body = result.body;
    const count = root.closest('.queue')?.querySelector(`.queue-item[data-id="${id}"] .finding-count`);
    if (count) count.textContent = `${t('Findings')} ${item.findings}`;
    mark();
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
    if (name === 'Draft') content.replaceChildren(draftPanel);
    else if (name === 'History') content.replaceChildren(historyPanel);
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
        review ? (findings.length ? findingsList(findings, findingActions) : muted('No findings.')) : [
          d.technical_review && h('section', null, h('h3', null, 'Technical assessment'),
            h('p', { class: 'review-summary' }, d.technical_review)),
          d.reasoning && h('details', null, h('summary', null, 'Reasoning'), h('p', { class: 'review-summary' }, d.reasoning)),
          h('h3', null, 'Candidate duplicates'),
          candidatesTable(d.candidates || [], editable && ((c) => btn(full.duplicate_of === c.external_id ? 'Chosen' : 'Mark as duplicate', write(() => duplicate(c.external_id))))),
          editable && full.duplicate_of && btn('Not a duplicate', write(() => duplicate(''))),
          (d.suggested_labels || []).length > 0 && h('p', null, 'Suggested labels: ', chips(d.suggested_labels)),
        ]));
    }
  }
  const assign = async (who) => {
    if (who === null) return;
    await api('POST', `${path}/assign`, { assignee: who });
    toast(who ? 'Assigned' : 'Unassigned', 'ok');
    await reload();
  };
  const retry = full.status === 'failed';
  const approve = retry ? 'Retry' : item.approvals || close ? 'Approve' : 'Approve & publish';
  const decide = async (action) => {
    if (action === 'drop') {
      if (!await dialog(t('Drop {item}?', { item: `${full.project_slug} #${full.target_ref}` }), { body: 'Nothing is published. Unsaved changes are discarded.', ok: 'Drop', danger: true })) return;
    } else {
      if (!await dialog(`${t(approve)} ${full.project_slug} #${full.target_ref}?`, { ok: approve,
        body: [drafts.has(id) && 'Your unsaved changes are saved first.', close?.checked && 'This will close the issue when published.'] })) return;
      await save();
    }
    const result = await api('POST', `${path}/${action}`);
    drafts.delete(id);
    toast(result.status === 'pending' ? 'Vote recorded. Another approval is required.' : action === 'drop' ? 'Dropped' : 'Queued for publishing', 'ok');
    await reload();
  };
  const [back, prev, next] = controls;
  const admin = state.session.role === 'admin' || state.session.memberships?.[full.project_id] === 'admin';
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
          admin && (review || full.kind === 'issue_triage') && btn('Re-review', async () => {
            await api('POST', `/api/projects/${full.project_id}/enqueue`, { kind: review ? 'review_pr' : 'triage_issue', ref: full.target_ref });
            toast('Review queued; the result will appear as a new item', 'ok');
          }, 'small'))),
      item.approvals && h('p', { role: 'note' }, `${t('{n} of {need} approvals', { n: (d.approvals || []).length, need: item.approvals[1] })} · ${(d.approvals || []).join(', ')}`),
      (d.unconfirmed || []).length > 0 && h('p', { class: 'injection', role: 'note' }, t('Held for review: the second model did not confirm {n} finding(s): {findings}', { n: d.unconfirmed.length, findings: d.unconfirmed.map((f) => f.message).join('; ') })),
      (d.injection || []).length > 0 && h('p', { class: 'injection', role: 'note' }, t('Held for review: the submitted text looks like it tries to steer the model ({signs}). Check the review before publishing.', { signs: d.injection.join(', ') })),
      full.error && h('pre', { class: 'error' }, full.error),
      tabs, content),
    (editable || draft) && h('footer', null,
      editable && btn('Drop', write(() => decide('drop')), 'danger'), h('span', { class: 'grow' }, dirty),
      editable && btn('Save draft', write(async () => { await save(); toast('Saved', 'ok'); await reload(); }), 'save-draft'),
      editable && btn(approve, write(() => decide(retry ? 'requeue' : 'approve')), 'primary')));
  if (draft) dirty.textContent = t('Unsaved changes');
  show(initialTab || evidence);
  return root;
}
