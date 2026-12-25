// The audit log.
import { t } from './i18n.js';
import { LIMIT, shell, state } from './state.js';
import { btn, dialog, emptyState, go, h, pageHead, pager, qs, searchBox, table, toast, when } from './ui.js';
import { api } from './api.js';

export async function viewAudit(q, [page]) {
  const offset = +q.get('offset') || 0;
  const search = q.get('q') || '';
  const context = qs({ q: search, offset: offset || '' });
  if (page === 'maintenance') {
    if (state.session.role !== 'admin') return h('p', { class: 'error' }, 'Only administrators can run cleanup.');
    return h('div', null, pageHead('Retention cleanup', { back: [`#/audit${context}`, 'Audit log'] }),
      h('p', null, 'Delete finished data and audit entries older than their configured retention periods. Project retention overrides apply. This cannot be undone.'),
      btn('Run cleanup now', async () => {
        if (!await dialog('Run cleanup now?', { body: 'Finished data older than the retention settings is deleted. This cannot be undone.', ok: 'Delete old data', danger: true })) return;
        const { removed } = await api('POST', '/api/maintenance/cleanup');
        const parts = Object.entries(removed).filter(([, n]) => n).map(([k, n]) => `${n} ${k}`);
        toast(parts.length ? t('Removed {what}', { what: parts.join(', ') }) : 'Nothing to remove', 'ok');
        await shell.route();
      }, 'danger'));
  }
  const d = await api('GET', `/api/audit${qs({ q: search, limit: LIMIT, offset })}`);
  const text = (x) => (typeof x === 'string' ? x : JSON.stringify(x));
  const exportLink = (fmt) => h('a', { class: 'btn', href: `/api/audit/export${qs({ format: fmt, q: search })}`, download: '' }, t('Export {format}', { format: fmt.toUpperCase() }));
  return h('div', null, pageHead('Audit log', { desc: 'Who did what, newest first.', actions: [exportLink('csv'), exportLink('json'),
    h('a', { class: 'btn', href: `#/audit/maintenance${context}` }, 'Retention cleanup')] }),
    h('div', { class: 'filters' }, searchBox(search, (v) => go('audit', { q: v }))),
    table(['When', 'Actor', 'Action', 'Detail'], d.items.map((a) => [when(a.at), a.actor, a.action, h('span', { class: 'msg' }, text(a.detail ?? ''))]), search ? emptyState('No audit entries.', 'Nothing matches this search.', h('a', { href: '#/audit' }, 'Reset filters')) : 'No audit entries.'),
    pager(d.total, offset, (o) => go('audit', { q: search, offset: o })));
}
