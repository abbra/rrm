// Requests for more information.
import { t } from './i18n.js';
import { shell, state } from './state.js';
import { askText, badge, btn, cbox, chips, dialog, emptyState, go, h, pageHead, qs, searchBox, sel, skippedText, table, toast, when } from './ui.js';
import { api } from './api.js';

const NEEDINFO_CLS = { waiting: 'info', 'reminder queued': 'warn', reminded: 'warn', 'close proposed': 'bad', 'reminder failed': 'bad', 'close failed': 'bad', closed: '' };
const NEEDINFO_STAGES = ['waiting', 'reminder queued', 'reminded', 'close proposed', 'reminder failed', 'close failed', 'closed'];
export async function viewNeedinfo(q) {
  const project = q.get('project') || '';
  const who = q.get('who') || '';
  const stage = q.get('stage') || '';
  const admin = state.session.role === 'admin';
  const manage = admin && q.get('manage') === '1';
  const [d, projects] = await Promise.all([api('GET', `/api/needinfo${qs({ project_id: project, who, stage })}`), api('GET', '/api/projects')]);
  const go2 = (o) => go('needinfo', { project, who, stage, manage: manage ? '1' : '', ...o });
  const chipsOf = Object.entries(d.counts).map(([k, n]) => `${n} ${t(k)}`);
  const filters = h('div', { class: 'filters' },
    h('label', null, 'Project', sel([['', 'All'], ...projects.items.map((p) => [p.id, p.name || p.slug])], project, { onchange: (e) => go2({ project: e.target.value }) })),
    h('label', null, 'State', sel([['', 'All'], ...NEEDINFO_STAGES.map((s) => [s, `${t(s)}${d.counts[s] ? ` (${d.counts[s]})` : ''}`])], stage, { onchange: (e) => go2({ stage: e.target.value }) })),
    searchBox(who, (v) => go2({ who: v }), 'Reporter'),
    manage && h('a', { class: 'btn small', href: `/api/needinfo/export${qs({ project_id: project, who, stage })}`, download: '' }, 'Export CSV'));
  const checks = [];
  const pick = (i) => {
    if (!['waiting', 'reminder queued', 'close proposed', 'reminded'].includes(i.stage)) return '';
    const c = cbox(false, { 'aria-label': t('Select {item}', { item: `#${i.ref}` }) });
    checks.push([c, i]);
    return c;
  };
  const allBox = cbox(false, { 'aria-label': 'Select all requests that can be acted on', onchange: () => checks.forEach(([c]) => { c.checked = allBox.checked; }) });
  const picked = (ok) => checks.filter(([c, i]) => c.checked && ok(i)).map(([, i]) => ({ project_id: i.project_id, ref: i.ref }));
  const close = btn('Close selected as incomplete', async () => {
    const items = picked((i) => ['waiting', 'reminded'].includes(i.stage));
    if (!items.length) throw new Error('Select at least one waiting or reminded request');
    if (!await dialog(t('Close {n} bug(s) as incomplete?', { n: items.length }), { body: 'The closing message is posted and the bugs are closed on Bugzilla.', ok: 'Close bugs', danger: true })) return;
    const r = await api('POST', '/api/needinfo/close', { items });
    toast(`${t('{n} close(s) approved for publishing', { n: r.queued })}${skippedText(r.skipped)}`, 'ok');
    await shell.route();
  }, 'small');
  const reassign = btn('Reassign selected…', async () => {
    const items = picked(() => true);
    if (!items.length) throw new Error('Select at least one request');
    const who = await askText(t('Reassign {n} request(s)', { n: items.length }), { label: 'Ask whom instead?', help: 'Bugzilla login (e-mail).', ok: 'Reassign' });
    if (!who) return;
    const r = await api('POST', '/api/needinfo/reassign', { items, who });
    toast(`${t('{n} reassigned', { n: r.reassigned })}${skippedText(r.skipped)}${r.errors.length ? t(', {n} refused: {error}', { n: r.errors.length, error: r.errors[0] }) : ''}`, r.errors.length ? 'error' : 'ok');
    await shell.route();
  }, 'small');
  const message = btn('Set reminder message…', async () => {
    const items = picked(() => true);
    if (!items.length) throw new Error('Select at least one request');
    const text = await askText(t('Reminder message for {n} bug(s)', { n: items.length }), { label: 'Reminder text', type: 'textarea', required: false, ok: 'Set message',
      help: '{days} is replaced by the days waited. Leave empty to use the project\'s message again.' });
    if (text === null) return;
    const r = await api('POST', '/api/needinfo/message', { items, message: text });
    toast(`${t('{n} updated', { n: r.updated })}${skippedText(r.skipped)}`, 'ok');
    await shell.route();
  }, 'small');
  const snooze = btn('Snooze selected…', async () => {
    const items = picked(() => true);
    if (!items.length) throw new Error('Select at least one request');
    const text = await askText(t('Snooze {n} request(s)', { n: items.length }), { label: 'Days', type: 'number', value: '7', attrs: { min: 0, max: 365, step: 1 }, ok: 'Snooze',
      help: 'Holds back the automatic reminder and close. 0 lifts a snooze.' });
    if (text === null) return;
    const days = Number(text);
    const r = await api('POST', '/api/needinfo/snooze', { items, days });
    toast(`${t(days ? '{n} snoozed' : '{n} woken', { n: r.updated })}${skippedText(r.skipped)}`, 'ok');
    await shell.route();
  }, 'small');
  const note = btn('Add audit note…', async () => {
    const items = picked(() => true);
    if (!items.length) throw new Error('Select at least one request');
    const text = await askText(t('Add a note to {n} bug(s)', { n: items.length }), { label: 'Note', type: 'textarea', help: 'Saved in the audit log, one entry per bug.', ok: 'Add note' });
    if (!text) return;
    const r = await api('POST', '/api/needinfo/note', { items, note: text });
    toast(`${t('{n} noted', { n: r.noted })}${skippedText(r.skipped)}`, 'ok');
  }, 'small');
  const notesBox = h('div');
  const showNotes = btn('Show audit notes', async () => {
    const items = picked(() => true);
    if (!items.length) throw new Error('Select at least one request');
    const r = await api('GET', `/api/needinfo/notes${qs({ items: items.map((i) => `${i.project_id}:${i.ref}`).join(',') })}`);
    notesBox.replaceChildren(h('section', { class: 'panel' }, h('h2', null, t('Audit notes ({n})', { n: r.total })),
      table(['When', 'Bug', 'By', 'Note'], r.items.map((n) => [when(n.at), `${n.project} #${n.ref}`, n.actor, n.note]), 'No notes for the selected requests.')));
  }, 'small');
  const exportNotes = btn('Export audit notes', async () => {
    const items = picked(() => true);
    if (!items.length) throw new Error('Select at least one request');
    const a = h('a', { href: `/api/needinfo/notes/export${qs({ items: items.map((i) => `${i.project_id}:${i.ref}`).join(',') })}`, download: '' });
    document.body.append(a);
    a.click();
    a.remove();
  }, 'small');
  const deleteNotes = btn('Delete audit notes', async () => {
    const items = picked(() => true);
    if (!items.length) throw new Error('Select at least one request');
    if (!await dialog(t('Delete the audit notes of {n} bug(s)?', { n: items.length }), { body: 'The removal itself stays in the audit log.', ok: 'Delete notes', danger: true })) return;
    const r = await api('POST', '/api/needinfo/notes/delete', { items });
    notesBox.replaceChildren();
    toast(t('{n} note(s) deleted', { n: r.deleted }), 'ok');
  }, 'small danger');
  const drop = btn('Drop pending reminders', async () => {
    const items = picked((i) => i.stage !== 'waiting');
    if (!items.length) throw new Error('Select at least one request with a pending reminder or close proposal');
    const r = await api('POST', '/api/needinfo/drop', { items });
    toast(`${t('{n} dropped', { n: r.dropped })}${skippedText(r.skipped)}`, 'ok');
    await shell.route();
  }, 'small');
  const remind = btn('Send reminder to selected', async () => {
    const items = picked((i) => i.stage === 'waiting');
    if (!items.length) throw new Error('Select at least one waiting request');
    const r = await api('POST', '/api/needinfo/remind', { items });
    toast(`${t('{n} reminder(s) approved for publishing', { n: r.queued })}${skippedText(r.skipped)}`, 'ok');
    await shell.route();
  }, 'small');
  return h('div', null,
    pageHead(manage ? 'Manage needinfo' : 'Needinfo', {
      back: manage && [`#/needinfo${qs({ project, who, stage })}`, 'Needinfo'],
      desc: 'Bugzilla bugs waiting for an answer from their reporter, oldest first. A request disappears when the reporter answers or the bug is closed.',
      actions: [admin && !manage && h('a', { class: 'btn', href: `#/needinfo${qs({ project, who, stage, manage: '1' })}` }, 'Manage needinfo')] }),
    filters,
    chipsOf.length > 0 && h('p', null, chips(chipsOf)),
    manage && h('div', null,
      h('p', null, h('label', null, allBox, 'Select all')),
      h('details', { class: 'panel' }, h('summary', null, 'Reminders and closure'), h('div', { class: 'row' }, remind, close, drop)),
      h('details', { class: 'panel' }, h('summary', null, 'Request settings'), h('div', { class: 'row' }, reassign, message, snooze)),
      h('details', { class: 'panel' }, h('summary', null, 'Audit notes'), h('div', { class: 'row' }, note, showNotes, exportNotes, deleteNotes))),
    notesBox,
    table([...(manage ? ['Select'] : []), 'Project', 'Bug', 'Reporter', 'Waiting', 'State', ''], d.items.map((i) => [
      ...(manage ? [pick(i)] : []),
      h('a', { href: `#/projects/${i.project_id}` }, i.project),
      i.url ? h('a', { href: i.url, target: '_blank', rel: 'noopener noreferrer' }, `#${i.ref} ${i.title}`) : `#${i.ref} ${i.title}`,
      i.who, t('{n} d', { n: i.days }),
      badge(i.stage, NEEDINFO_CLS[i.stage] ?? 'warn'),
      i.pending_followup_id || i.failed_followup_id ? h('a', { href: `#/queue?status=${i.pending_followup_id ? 'pending' : 'failed'}&project=${i.project_id}&item=${i.pending_followup_id || i.failed_followup_id}` }, 'Review') : i.snoozed_until ? t('snoozed until {date}', { date: i.snoozed_until.slice(0, 10) }) : i.reminds_in != null ? t('reminder in {n} d', { n: i.reminds_in }) : '',
    ]), emptyState('No open needinfo requests', project || who || stage ? 'No request matches these filters.' : 'Requests appear when rrm asks a Bugzilla reporter for missing information.',
      (project || who || stage) && h('a', { href: `#/needinfo${qs({ manage: manage ? '1' : '' })}` }, 'Reset filters'))),
    d.total > d.items.length && h('p', { class: 'muted' }, t('Showing the {n} oldest of {total}.', { n: d.items.length, total: d.total })));
}
