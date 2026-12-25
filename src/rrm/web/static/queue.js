// The review queue: the list, its filters and bulk decisions.
import { t } from './i18n.js';
import { drafts, LIMIT, queueLink, shell, state } from './state.js';
import { askText, badge, btn, cbox, dialog, emptyState, go, guard, h, inp, pager, parseList, qs, sel, statusBadge, toast, when } from './ui.js';
import { api } from './api.js';
import { canReview, outboxDetail, verdict } from './item.js';

function queueRow(item, checked, { onselect, onopen }) {
  return h('div', { class: 'queue-item', 'data-id': item.id },
    item.status === 'pending' && canReview(item) && cbox(checked, {
      value: item.id, onchange: onselect, 'aria-label': t('Select {item}', { item: `${item.project_slug} #${item.target_ref}` }) }),
    h('button', { type: 'button', onclick: () => onopen(item.id) },
      h('span', { class: 'queue-meta' }, `${item.project_slug} · ${item.kind === 'pr_review' ? 'PR' : 'Issue'} #${item.target_ref}`, when(item.created_at)),
      h('strong', null, item.target_title || `#${item.target_ref}`),
      h('span', { class: 'queue-meta' }, item.status !== 'pending' && statusBadge(item.status), item.verdict && verdict(item),
        item.approvals && badge(t('{n}/{need} approvals', { n: item.approvals[0], need: item.approvals[1] }), 'warn'),
        h('span', { class: 'end' }, item.assignee === state.session.username ? t('Mine') : item.assignee,
          item.findings != null && [item.assignee ? ' · ' : '', h('span', { class: 'finding-count' }, `${t('Findings')} ${item.findings}`)]),
        h('span', { class: 'draft-flag', hidden: !drafts.has(item.id) }, 'Unsaved changes'))));
}

// Whether the queue still shows what the server has.
const samePage = (shown, now) => now.total === shown.total && now.items.every((r, i) => {
  const old = shown.items[i];
  return old?.id === r.id && old.status === r.status && old.assignee === r.assignee && old.body === r.body &&
    old.findings === r.findings && old.approvals?.[0] === r.approvals?.[0] && old.close === r.close &&
    old.labels.join('\n') === r.labels.join('\n');
}) && Object.keys(now.counts).every((key) => now.counts[key] === shown.counts[key]);

function savedFilters(saved, filters) {
  return h('div', { class: 'row' },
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
        { onchange: (e) => go('queue', { ...filters, recent: e.target.value }) }))), savedFilters(saved, filters));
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
    list.replaceChildren(...d.items.map((item) => queueRow(item, checked.has(item.id), { onselect: selection, onopen: open })));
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
      updated.hidden = samePage(page, d);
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
