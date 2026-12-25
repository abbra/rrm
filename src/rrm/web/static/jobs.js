// Jobs and events.
import { t } from './i18n.js';
import { canManageProject, LIMIT, shell, state } from './state.js';
import {
  btn, cbox, dialog, emptyState, eventRows, go, h, kindName, pageHead, pager, qs, searchBox, sel, skippedText, statusBadge, table, toast, when,
} from './ui.js';
import { api } from './api.js';

export async function viewJob(q, [id]) {
  const j = await api('GET', `/api/jobs/${encodeURIComponent(id || '')}`);
  return h('div', null,
    pageHead(`${kindName(j.kind)}${j.ref ? ` #${j.ref}` : ''}`, { back: ['#/jobs', 'Jobs & events'],
      desc: [statusBadge(j.status), t(' Job #{id} · {project} · attempts {n} · created ', { id: j.id, project: j.project_slug, n: j.attempts }), when(j.created_at),
        j.finished_at ? [' · finished ', when(j.finished_at)] : ''] }),
    j.error && h('p', { class: 'error' }, j.error),
    j.outbox.length > 0 && h('p', null, 'Results: ', j.outbox.map((o) => h('a', { href: `#/queue?status=all&item=${o.id}` }, `#${o.id} ${kindName(o.kind)} (${t(o.status)}) `))),
    h('h2', null, 'Log'),
    j.logs.length ? h('pre', { class: 'joblog' }, j.logs.map((l) => `${l.ts} ${l.level.padEnd(7)} ${l.msg}`).join('\n'))
      : h('p', { class: 'muted' }, 'No log lines were recorded for this job.'),
    h('h2', null, 'Payload'),
    h('pre', { class: 'joblog' }, JSON.stringify(j.payload, null, 2)));
}

export async function viewJobs(q) {
  const canManage = state.session.role === 'admin' || Object.values(state.session.memberships || {}).includes('admin');
  const manage = canManage && q.get('manage') === '1';
  const tab = ['events', 'deliveries'].includes(q.get('tab')) ? q.get('tab') : 'jobs';
  const status = tab === 'jobs' ? q.get('status') || '' : '';
  const outcome = tab === 'deliveries' ? q.get('outcome') || '' : '';
  const project = q.get('project') || '';
  const search = tab === 'jobs' ? q.get('q') || '' : '';
  const offset = +q.get('offset') || 0;
  const projects = (await api('GET', '/api/projects')).items;
  const psel = sel([['', 'All projects'], ...projects.map((p) => [p.id, p.name || p.slug])], project,
    { onchange: (e) => go('jobs', { tab, status, outcome, project: e.target.value, q: search, manage: manage ? '1' : '' }) });
  const d = await api('GET', `/api/${tab}${qs({ status, outcome, project_id: project, q: search, limit: LIMIT, offset })}`);
  const canSelect = manage && tab === 'deliveries' && d.items.some((x) => x.has_payload && canManageProject(x.project_id));
  const nextPage = (o) => go('jobs', { tab, status, outcome, project, q: search, offset: o, manage: manage ? '1' : '' });
  const allBox = cbox(false, {
    'aria-label': 'Select all replayable deliveries on page',
    onchange: () => root.querySelectorAll('input.sel').forEach((c) => { c.checked = allBox.checked; }),
  });
  const redeliverSelected = btn('Redeliver selected', async () => {
    const byProject = new Map();
    root.querySelectorAll('input.sel:checked').forEach((c) => {
      byProject.set(c.dataset.project, [...(byProject.get(c.dataset.project) || []), +c.dataset.id]);
    });
    if (!byProject.size) throw new Error('Select at least one delivery');
    if (!await dialog(t('Redeliver {n} webhook(s)?', { n: [...byProject.values()].flat().length }), { body: 'They run again through their projects\' current policies.', ok: 'Redeliver' })) return;
    let queued = 0;
    let ignored = 0;
    let skipped = 0;
    for (const [pid, delivery_ids] of byProject) {
      const r = await api('POST', `/api/projects/${pid}/redeliver-selected`, { delivery_ids });
      queued += r.queued;
      ignored += r.ignored;
      skipped += r.skipped + r.failed;
    }
    toast(t('{queued} queued, {ignored} still ignored', { queued, ignored }) + skippedText(skipped), 'ok');
    await shell.route();
  }, 'small');

  const content = tab === 'jobs'
    ? table(['ID', 'Project', 'Kind', 'Ref', 'Status', 'Attempts', 'Error', 'Created', 'Finished', ...(manage ? [''] : [])], d.items.map((j) => [
      h('a', { href: `#/job/${j.id}` }, `#${j.id}`), j.project_slug, kindName(j.kind), j.ref, statusBadge(j.status), j.attempts,
      h('span', { title: j.error }, (j.error || '').slice(0, 80)), when(j.created_at), when(j.finished_at),
      ...(manage ? [canManageProject(j.project_id) && h('span', null,
        (j.status === 'failed' || j.status === 'cancelled') && btn('Retry', async () => {
          await api('POST', `/api/jobs/${j.id}/retry`);
          toast(t('Job #{id} requeued', { id: j.id }), 'ok');
          await shell.route();
        }, 'small'),
        j.status === 'queued' && btn(j.priority > 0 ? 'Normal' : 'Run next', async () => {
          await api('POST', `/api/jobs/${j.id}/priority`, { priority: j.priority > 0 ? 0 : 10 });
          await shell.route();
        }, 'small'),
        j.status === 'queued' && btn('Run now', async () => {
          await api('POST', `/api/jobs/${j.id}/run`);
          toast(t('Job #{id} started', { id: j.id }), 'ok');
          await shell.route();
        }, 'small'),
        j.status === 'queued' && btn('Cancel', async () => {
          await api('POST', `/api/jobs/${j.id}/cancel`);
          toast(t('Job #{id} cancelled', { id: j.id }), 'ok');
          await shell.route();
        }, 'small'))] : []),
    ]), emptyState('No jobs.', status || project || search ? 'No job matches these filters.' : 'A job is created for each webhook, poll and manual run.',
      (status || project || search) && h('a', { href: `#/jobs${qs({ manage: manage ? '1' : '' })}` }, 'Reset filters')))
    : tab === 'events' ? eventRows(d.items, true)
    : table([...(canSelect ? ['Select'] : []), 'Received', 'Project', 'Event', 'Outcome', 'HTTP', 'Reason', 'Delivery', 'From', 'Bytes', ...(manage && state.session.role === 'admin' ? [''] : [])], d.items.map((x) => [
      ...(canSelect ? [x.has_payload && canManageProject(x.project_id) ? cbox(false, { class: 'sel', 'aria-label': t('Select delivery {id}', { id: x.id }), 'data-id': x.id, 'data-project': x.project_id }) : ''] : []),
      when(x.received_at), x.project_slug, x.event, statusBadge(x.outcome), x.http_status, x.reason,
      h('code', null, x.delivery_id), x.ip, x.size,
      ...(manage && state.session.role === 'admin' ? [x.has_payload ? btn('Redeliver', async () => {
        if (!await dialog('Redeliver this webhook?', { body: t('It runs again through the current policy of {project}.', { project: x.project_slug }), ok: 'Redeliver' })) return;
        const r = await api('POST', `/api/deliveries/${x.id}/redeliver`);
        toast(t('Redelivered: {result}', { result: `${t(r.status)}${r.reason ? ` (${r.reason})` : ''}` }), 'ok');
        await shell.route();
      }, 'small') : ''] : []),
    ]), 'No webhook deliveries yet. Add the webhook on the forge, then use its "redeliver" or ping button.');

  const other = (m) => `#/jobs${qs({ tab: tab === 'jobs' ? '' : tab, status, outcome, project, q: search, offset: offset || '', manage: m })}`;
  const root = h('div', null,
    pageHead(manage ? 'Manage jobs & deliveries' : 'Jobs & events', {
      back: manage && [other(''), 'Jobs & events'],
      desc: { jobs: 'What rrm is doing and has done.', events: 'What the forges reported.', deliveries: 'Every webhook request received, with its outcome.' }[tab],
      actions: [canManage && !manage && h('a', { class: 'btn', href: other('1') }, 'Manage jobs & deliveries')],
      tabs: [['', 'Jobs'], ['events', 'Events'], ['deliveries', 'Deliveries']].map(([key, label]) =>
        [`#/jobs${qs({ tab: key, project, manage: manage ? '1' : '' })}`, label, tab === (key || 'jobs')]) }),
    h('div', { class: 'filters' },
      tab === 'jobs' && h('label', null, 'Status', sel([['', 'All'], ['active', 'Queued and running'], 'queued', 'running', 'done', 'failed', 'cancelled'], status,
        { onchange: (e) => go('jobs', { tab, status: e.target.value, project, q: search, manage: manage ? '1' : '' }) })),
      tab === 'deliveries' && h('label', null, 'Outcome', sel([['', 'All'], 'queued', 'ignored', 'duplicate', 'rejected'], outcome,
        { onchange: (e) => go('jobs', { tab, outcome: e.target.value, project, manage: manage ? '1' : '' }) })),
      h('label', null, 'Project', psel),
      tab === 'jobs' && searchBox(search, (v) => go('jobs', { tab, status, project, q: v, manage: manage ? '1' : '' })),
      canSelect && h('label', null, allBox, 'Select all on page'),
      canSelect && redeliverSelected),
    content, pager(d.total, offset, nextPage));
  if (tab !== 'deliveries') state.refresh = () => shell.route(true);  // deliveries have a selection that a re-render would lose
  return root;
}
