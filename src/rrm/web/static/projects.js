// The list of projects and model presets.
import { t } from './i18n.js';
import { state } from './state.js';
import { askText, badge, btn, dialog, emptyState, field, h, importButton, inp, pageHead, sel, table, toast } from './ui.js';
import { api } from './api.js';
import { MODEL_FIELDS, policyEditor, PROVIDERS } from './policy.js';
import { viewProject } from './project.js';

export async function viewProjects(q, args) {
  const id = args[0];
  if (id === 'presets') return presetsPage();
  if (id === 'new' || /^\d+$/.test(id || '')) return viewProject(id, args[1]);
  const items = (await api('GET', '/api/projects')).items;
  const admin = state.session.role === 'admin';
  const none = emptyState('No projects yet.', admin ? 'A project connects a repository or bug tracker to rrm.' : 'An administrator can add one or give you access.',
    admin && h('a', { class: 'btn', href: '#/projects/new' }, 'New project'));
  if (id !== 'manage') return h('div', null,
    pageHead('Projects', { desc: 'Repositories and bug trackers rrm works on.',
      actions: [admin && h('a', { class: 'btn', href: '#/projects/manage' }, 'Manage projects')] }),
    table(['Name', 'Repository', 'Status', 'Awaiting review', 'Active jobs'], items.map((p) => [
      h('a', { href: `#/projects/${p.id}` }, p.name || p.slug),
      p.host ? `${p.host}: ${p.repo}` : p.repo,
      badge(p.enabled ? 'enabled' : 'disabled', p.enabled ? 'ok' : ''),
      p.counts?.outbox_pending ?? 0, p.counts?.jobs_queued ?? 0,
    ]), none));
  return h('div', null,
    pageHead('Manage projects', { back: ['#/projects', 'Projects'], actions: [
      h('a', { class: 'btn', href: '#/projects/presets' }, 'Model presets'),
      importButton('Import project…', async (settings) => {
        const slug = await askText('Import project', { label: 'Slug for the new project', value: settings.slug || '', ok: 'Import',
          help: 'Used in the webhook URL; 1-40 characters of a-z, 0-9 and "-". Cannot be changed later.' });
        if (!slug) return;
        const r = await api('POST', '/api/projects/import', { settings, slug });
        toast('Project created; add its forge token in project settings', 'ok');
        location.hash = `#/projects/${r.id}/settings`;
      }),
      h('a', { class: 'btn primary', href: '#/projects/new' }, 'New project')] }),
    table(['Name', 'Slug', 'Forge', 'Repository', 'Status', 'Token'], items.map((p) => [
      h('a', { href: `#/projects/${p.id}/settings` }, p.name || p.slug), p.slug, p.forge,
      p.host ? `${p.host}: ${p.repo}` : p.repo,
      badge(p.enabled ? 'enabled' : 'disabled', p.enabled ? 'ok' : ''),
      badge(p.has_token ? 'set' : 'missing', p.has_token ? 'ok' : 'warn'),
    ]), none));
}

// Reusable model setups: a project's Model step can start from one and save its own as one.
function presetsPage() {
  const out = h('div');
  const admin = state.session.role === 'admin';
  let defaults = {};
  const blank = { id: null, name: '', description: '', llm: { provider: 'heuristic', model: '', base_url: '' }, policy: {} };
  const editForm = (p) => {
    const pe = policyEditor({ ...defaults, ...p.policy });
    const c = { name: inp('text', p.name, { maxlength: 60 }), desc: inp('text', p.description, { maxlength: 200 }), provider: sel(PROVIDERS, p.llm.provider),
      model: inp('text', p.llm.model), baseUrl: inp('text', p.llm.base_url, { placeholder: 'provider default' }) };
    return h('div', { class: 'panel' }, h('h3', null, p.id ? t('Edit preset {name}', { name: p.name }) : 'New preset'),
      h('div', { class: 'fields' }, field('Name', c.name, p.id ? 'Renaming does not change projects that used the preset.' : ''), field('Description', c.desc),
        field('Provider', c.provider), field('Model', c.model), field('Base URL', c.baseUrl)),
      pe.model,
      h('div', { class: 'row' },
        btn('Save preset', async () => {
          const pol = pe.read();
          await api(p.id ? 'PUT' : 'POST', p.id ? `/api/presets/${p.id}` : '/api/presets', { name: c.name.value.trim(), description: c.desc.value.trim(),
            llm: { provider: c.provider.value, model: c.model.value.trim(), base_url: c.baseUrl.value.trim() }, policy: Object.fromEntries(MODEL_FIELDS.map(([k]) => [k, pol[k]])) });
          toast('Preset saved', 'ok');
          await paint();
        }, 'primary'),
        btn('Cancel', () => paint())));
  };
  const paint = async () => {
    if (admin) defaults = await api('GET', '/api/policy/defaults');
    const items = (await api('GET', '/api/presets')).items;
    out.replaceChildren(table(['Name', 'Model', 'Lenses', 'Description', ''], items.map((p) => [
      p.name, p.llm.provider + (p.llm.model ? ` (${p.llm.model})` : ''), p.policy.lenses?.join(', ') || '', p.description,
      admin && h('span', { class: 'row' }, btn('Edit', () => out.replaceChildren(editForm(p)), 'small'),
        btn('Delete', async () => { if (!await dialog(t('Delete preset "{name}"?', { name: p.name }), { body: 'Projects that used it keep their settings.', ok: 'Delete preset', danger: true })) return; await api('DELETE', `/api/presets/${p.id}`); toast('Preset deleted', 'ok'); await paint(); }, 'small danger')),
    ]), 'No presets yet. Save one from a project\'s Model step.'));
  };
  paint().catch(() => out.replaceChildren(h('p', { class: 'error' }, 'Could not load presets.')));
  const share = admin ? [
    h('a', { class: 'btn', href: '/api/presets/export', download: '' }, 'Export presets'),
    importButton('Import presets…', async (presets) => {
      const overwrite = await dialog('Import presets', { body: 'What should happen to presets that already have the same name?',
        ok: 'Replace existing', alt: { label: 'Keep existing', value: false } });
      if (overwrite === null) return;
      const r = await api('POST', '/api/presets/import', { presets, overwrite });
      toast(t('{created} added, {updated} replaced, {skipped} skipped', { created: r.created, updated: r.updated, skipped: r.skipped }), 'ok');
      await paint();
    }),
    btn('New preset', () => out.replaceChildren(editForm(blank)), 'primary')] : [];
  return h('div', null, pageHead('Model presets', { back: ['#/projects/manage', 'Manage projects'], actions: share,
    desc: 'Reusable model, lens and price setups. Applying one copies its values into the project; API keys are never part of a preset.' }), out);
}
