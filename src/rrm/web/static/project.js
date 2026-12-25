// One project: its settings, members and maintenance.
import { t, tServer } from './i18n.js';
import { canManageProject, shell, state } from './state.js';
import {
  askText, badge, btn, cbox, checkField, chips, copy, dialog, field, fold, guard, h, importButton, inp, kindName, pageHead, randHex, sel, table,
  toast, when,
} from './ui.js';
import { api } from './api.js';
import { forgeFields, HOWTO, prPlace } from './connect.js';
import { revealer, settingsForm } from './forms.js';
import { projectWizard } from './newproject.js';
import { FORGES, policyEditor, presetBar, PROVIDERS } from './policy.js';

// Follows next_after until the server has replayed every page; returns the summed counters.
async function pagedReplay(url, body = {}) {
  const total = { replayed: 0, queued: 0, ignored: 0, failed: 0 };
  let after = 0;
  while (after != null) {
    const r = await api('POST', url, { ...body, after });
    for (const k of Object.keys(total)) total[k] += r[k];
    after = r.next_after ?? null;
  }
  return total;
}
const failedText = (n) => (n ? t(', {n} failed', { n }) : '');
const summarizeReplay = (r) => t('Replayed {n}: {queued} queued, {ignored} ignored', { n: r.replayed, queued: r.queued, ignored: r.ignored }) + failedText(r.failed);

export async function viewProject(id, page) {
  const token = state.token;
  if (id === 'new') {
    const teams = (await api('GET', '/api/teams')).items;
    const presets = (await api('GET', '/api/presets')).items;
    return projectWizard(teams, presets, await api('GET', '/api/policy/defaults'));
  }
  const p = await api('GET', `/api/projects/${id}`);
  const admin = canManageProject(p.id);
  const at = p.tracker || p;
  const head = pageHead(p.name || p.slug, {
    back: ['#/projects', 'Projects'],
    desc: [`${at.forge} · ${at.repo}`, p.tracker && ` · ${t('pull requests on')} ${p.forge}: ${p.repo}`, !p.enabled && [' ', badge('disabled', 'warn')]],
    tabs: admin ? [['', 'Overview'], ['/settings', 'Settings'], ['/administration', 'Administration']].map(([path, label]) =>
      [`#/projects/${p.id}${path}`, label, path === (['settings', 'administration'].includes(page) ? `/${page}` : '')]) : [],
  });
  if (page !== 'settings' && page !== 'administration') {
    const stat = (label, n, href) => h('a', { class: 'stat', href }, h('span', { class: 'num' }, n), h('span', { class: 'lbl' }, label));
    const root = h('div', null, head,
      h('div', { class: 'stats' },
        stat('Awaiting review', p.counts.outbox_pending, `#/queue?status=pending&project=${p.id}`),
        stat('Active jobs', p.counts.jobs_queued, `#/jobs?status=active&project=${p.id}`)),
      !p.worker_running && h('p', { class: 'injection' }, 'No local background worker is running. Jobs wait unless another worker processes them or an admin starts them with Run now in Manage jobs & deliveries.'),
      admin && projectActions(p));
    if (p.forge !== 'bugzilla') root.append(fold('Release notes draft', () => releaseNotes(p.id)));
    root.append(fold('Review memory', () => memory(p.id)));
    return root;
  }
  if (!admin) return h('div', null, head, h('p', null, 'You do not have permission to manage this project.'));
  if (page === 'administration') {
    const del = btn('Delete project', async () => {
      if (!await askText('Delete project', { body: 'This permanently deletes the project, its queue, history and review memory.',
        label: t('Type "{name}" to confirm', { name: p.slug }), valid: (v) => v === p.slug, attrs: { autocomplete: 'off' }, ok: 'Delete project', danger: true })) return;
      await api('DELETE', `/api/projects/${p.id}`);
      toast('Project deleted', 'ok');
      location.hash = '#/projects';
    }, 'danger');
    return h('div', null, head, membersPanel(p.id), invitesPanel(p.id), usagePanel(p.id), projectMaintenance(p), thresholdPanel(p.id), backtestPanel(p.id),
      h('section', { class: 'panel danger-zone' }, h('h2', null, 'Danger zone'),
        h('p', { class: 'muted' }, 'These actions cannot be undone.'),
        h('div', { class: 'row' }, erasePerson(p), state.session.role === 'admin' && del)));
  }
  const teams = (await api('GET', '/api/teams')).items;
  const presets = (await api('GET', '/api/presets')).items;
  const base = (state.session.public_url || location.origin).replace(/\/+$/, '');
  const policy = policyEditor(p.policy);
  const home = p.tracker || p;  // issues live here; pull requests too unless the project has a tracker

  const c = {
    slug: inp('text', p.slug, { required: true, readonly: true, autocomplete: 'off' }),
    name: inp('text', p.name, { required: true }),
    forge: sel(FORGES, home.forge),
    repo: inp('text', home.repo, { required: true, placeholder: 'owner/name or group/project' }),
    host: inp('text', home.host, { placeholder: 'git.example.org (blank for the public host)' }),
    enabled: cbox(p.enabled),
    bot: inp('text', p.bot_login),
    team: sel([['', 'No team'], ...teams.map((t) => [t.id, t.name])], p.team_id || ''),
    token: inp('password', '', { autocomplete: 'new-password', placeholder: home.has_token ? 'token set — leave empty to keep' : 'forge access token' }),
    secret: inp('text', p.webhook_secret, { readonly: true, class: 'mono' }),
    provider: sel(PROVIDERS, p.llm?.provider),
    model: inp('text', p.llm?.model),
    baseUrl: inp('text', p.llm?.base_url, { placeholder: 'provider default' }),
    appId: inp('text', p.github_app?.app_id, { inputmode: 'numeric' }),
    installId: inp('text', p.github_app?.installation_id, { inputmode: 'numeric' }),
    appKey: h('textarea', { rows: 4, class: 'mono', autocomplete: 'off', spellcheck: 'false',
      placeholder: p.github_app ? 'key set — leave empty to keep' : 'Contents of the .pem file' }),
    apiKey: inp('password', '', { autocomplete: 'new-password', placeholder: p.llm?.has_api_key ? 'key set — leave empty to keep' : 'API key (if required)' }),
  };
  const urlOut = h('code');
  const issueUrl = h('code');
  const howto = h('ol');
  c.useApp = cbox(!!p.github_app);
  const rv = revealer();
  const { when_ } = rv;
  const llm = () => c.provider.value !== 'heuristic';
  c.baseUrl.readOnly = state.session.role !== 'admin' && !!p.llm?.base_url_locked;
  c.provider.addEventListener('change', () => { if (c.baseUrl.readOnly) { c.baseUrl.value = ''; c.baseUrl.readOnly = false; } });
  const source = forgeFields(c, p, !!p.tracker);
  const prs = prPlace(p, c, c.useApp, when_);
  policy.schedule.open = source.bugzilla();

  const collect = () => {
    const { own, tracker } = prs.stored(c.token.value.trim());
    const body = {
      slug: c.slug.value.trim(), name: c.name.value.trim(), forge: own.forge, repo: own.repo,
      host: own.host, enabled: c.enabled.checked, bot_login: c.bot.value.trim(), tracker,
      webhook_secret: c.secret.value, team_id: c.team.value ? +c.team.value : null,
      llm: { provider: c.provider.value, model: c.model.value.trim(), base_url: c.baseUrl.value.trim() },
      policy: policy.read(),
    };
    if (!prs.possible()) body.policy.review_prs = false;
    if (own.token) body.token = own.token;
    if (prs.app()) {
      body.github_app = { app_id: c.appId.value.trim(), installation_id: c.installId.value.trim(), private_key: c.appKey.value.trim() };
    } else if (p.github_app) body.github_app = {};  // unticked: remove the app
    if (c.apiKey.value) body.llm.api_key = c.apiKey.value;
    return body;
  };

  const steps = [
    { title: 'Project', ok: () => c.name.value.trim() && source.valid(), body: [
      h('div', { class: 'fields' }, field('Name', c.name), field('Slug', c.slug, 'Immutable.')),
      h('p', { class: 'muted' }, 'Where does the project live? This is where its issues are read and triaged. Pull requests have their own section.'),
      field('Forge', c.forge), source.node,
      teams.length > 0 && field('Team', c.team, 'The team\'s members get their team role on this project; its project quota and daily token budget apply.'),
      field('Bot login', c.bot, 'Account the bot posts as; its own activity is ignored.'),
      checkField('Enabled', c.enabled, 'Required for automatic polling, scheduled sync and webhooks. Manual jobs still run when disabled.'),
      policy.schedule] },
    { title: 'Pull requests', ok: () => prs.valid() && (!prs.app() || (c.appId.value.trim() && c.installId.value.trim() && (p.github_app || c.appKey.value.trim()))), body: [
      prs.node,
      when_(prs.app, h('div', { class: 'fields' },
        field('App ID', c.appId), field('Installation ID', c.installId),
        field(p.github_app ? 'Private key (set)' : 'Private key', c.appKey, 'PEM of the app. Installation tokens are minted and renewed automatically; needs the openssl binary on the server.')))] },
    { title: 'Behaviour', ok: () => true, body: [h('p', { class: 'muted' }, 'Open a section to change its rules.'), policy.node] },
    { title: 'Needinfo', skip: () => c.forge.value !== 'bugzilla', ok: () => true, body: [
      h('p', { class: 'muted' }, 'Asking reporters for missing information is switched on under Behaviour, Issue triage. These options apply to the Bugzilla needinfo flag it can set.'),
      policy.needinfo] },
    { title: 'Model', ok: () => true, body: [
      field('Provider', c.provider, 'heuristic needs no model or key.'),
      when_(llm, h('div', { class: 'fields' },
        field('Model', c.model), field('Base URL', c.baseUrl, 'Override for self-hosted endpoints (e.g. Ollama).'),
        when_(() => c.baseUrl.readOnly, h('p', { class: 'help' }, 'Set by a server administrator. To use another address, choose a preset or change the provider.')),
        when_(() => c.provider.value !== 'ollama', field(p.llm?.has_api_key ? 'API key (set)' : 'API key', c.apiKey)))),
      presetBar(presets, c, policy),
      h('h4', null, 'Lenses, second opinion and prices'),
      h('p', { class: 'muted' }, 'Optional. Split a review into lenses, give lenses their own models, and price the models you use.'),
      policy.model] },
    { title: 'Webhook', ok: () => c.secret.value.length >= 8, body: [
      h('p', null, 'URL: ', urlOut, ' ', btn('Copy', () => copy(urlOut.textContent), 'small')),
      when_(() => prs.other(), h('p', null, 'Issue forge URL: ', issueUrl, ' ', btn('Copy', () => copy(issueUrl.textContent), 'small'),
        h('span', { class: 'help' }, ' Deliver issue events here; pull request events go to the URL above. Same secret. Save first so this takes effect.'))),
      field('Webhook secret', c.secret, 'Takes effect on Save; update the secret in the forge as well.'),
      h('div', { class: 'row' },
        btn('Copy secret', () => copy(c.secret.value), 'small'),
        btn('Regenerate', () => { c.secret.value = randHex(); c.secret.dispatchEvent(new Event('input', { bubbles: true })); toast('New secret generated; Save to apply', 'info'); }, 'small')),
      h('p', { class: 'help' }, 'Setup in the forge:'), howto] },
  ];
  let initial;
  const values = () => JSON.stringify([...form.querySelectorAll('input, select, textarea')].map((el) =>
    el.type === 'checkbox' || el.type === 'radio' ? el.checked : el.value));
  const form = settingsForm(steps, rv, {
    dirty: () => initial !== undefined && values() !== initial,
    onRefresh: () => {
      for (const el of policy.prOnly) el.hidden = !prs.possible();
      for (const el of policy.bzOnly) el.hidden = !source.bugzilla();
      urlOut.textContent = `${base}${p.webhook_path || `/hooks/${c.slug.value}`}`;
      issueUrl.textContent = `${urlOut.textContent}/issues`;
      howto.replaceChildren(...HOWTO[prs.forge()].map((l) => h('li', null, l)));
      c.token.closest('.field').hidden = !source.bugzilla() && prs.app() && !prs.other();
      prs.c.token.closest('.field').hidden = prs.app();
    },
    submit: async () => {
      await api('PUT', `/api/projects/${p.id}`, collect());
      if (token === state.token) {
        state.unsaved = null;
        toast('Project saved', 'ok');
        await shell.route();
      }
    },
  });
  initial = values();
  if (token === state.token) {
    state.unsaved = () => values() !== initial;
    state.unsavedAt = window.navigation?.currentEntry?.index;
  }
  return h('div', null, head, form);
}

const projectPath = (p, s) => `/api/projects/${p.id}/${s}`;

// Everyday: look for work now, or run one item.
function projectActions(p) {
  const bugzilla = p.forge === 'bugzilla';
  const tracker = (p.tracker || p).forge;
  const kind = sel((bugzilla ? ['triage_issue'] : ['review_pr', 'triage_issue']).map((k) => [k, kindName(k)]), bugzilla ? 'triage_issue' : 'review_pr', { 'aria-label': 'What to run' });
  const ref = inp('text', '', { required: true, inputmode: 'numeric', pattern: '\\d+', 'aria-label': bugzilla ? 'Bug number' : 'PR / issue number', placeholder: bugzilla ? 'Bug number' : 'PR / issue number' });
  const result = h('div', { role: 'status' });
  const queued = (id) => result.replaceChildren(h('a', { href: `#/job/${id}` }, t('Job #{id} queued · View progress', { id })));
  const start = (label, path) => btn(label, async () => queued((await api('POST', projectPath(p, path))).job_id));
  return h('section', { class: 'panel' }, h('h2', null, 'Run now', p.policy.dry_run && [' ', badge('Dry run', 'warn')]),
    h('div', { class: 'tool' }, h('div', null, h('strong', null, 'Look for new work'),
      h('p', { class: 'help' }, tracker === 'bugzilla' ? 'Queues the bugs that match your statuses and owners. Results wait in the review queue.'
        : 'Queues open issues for triage, up to the per-poll limit, including ones that were open before. Results wait in the review queue.')),
    start('Poll now', 'poll')),
    h('form', { class: 'tool', onsubmit: guard(async (e) => {
      const r = await api('POST', projectPath(p, 'enqueue'), { kind: kind.value, ref: ref.value.trim() });
      queued(r.job_id);
      e.target.reset();
    }) }, h('div', null, h('strong', null, bugzilla ? 'Triage one bug' : 'Run one item'),
      h('p', { class: 'help' }, bugzilla ? 'Triage a bug by its number.' : 'Review a pull request or triage an issue by its number.')),
    h('div', { class: 'row' }, !bugzilla && kind, ref, h('button', { type: 'submit', class: 'btn' }, 'Run'))),
    h('div', { class: 'tool' }, h('div', null, h('strong', null, 'Update duplicate detection'),
      h('p', { class: 'help' }, tracker === 'bugzilla' ? 'Reads up to 200 bugs into the review memory. Nothing is triaged.' : 'Reads issues into the review memory. Nothing is triaged.')),
    start('Sync issues', 'sync')),
    result);
}

function erasePerson(p) {
  return btn('Erase a person…', async () => {
    const who = inp('text', '', { autocomplete: 'off' });
    const content = cbox(false);
    const answer = await dialog('Erase a person', {
      body: [field('Login, name or e-mail address', who, 'Removed from the memory, history and queue of this project.'),
        checkField('Also delete what they wrote', content, 'Pull requests, issues, commits and messages. Otherwise these stay with the author removed.')],
      valid: () => who.value.trim() !== '', value: () => ({ identifier: who.value.trim(), delete_content: content.checked }), ok: 'Erase', danger: true });
    if (!answer) return;
    const r = await api('POST', projectPath(p, 'erase'), answer);
    toast(t('Erased: {what}', { what: Object.entries({ ...r.memory, ...r.web }).filter(([, v]) => v).map(([k, v]) => `${v} ${k}`).join(', ') || t('nothing found') }), 'ok');
  }, 'danger');
}

function projectMaintenance(p) {
  const since = inp('date', '', { 'aria-label': 'Received from (UTC, inclusive)' });
  const until = inp('date', '', { 'aria-label': 'Received until (UTC, inclusive)' });
  const bugzilla = p.forge === 'bugzilla';
  const path = (s) => projectPath(p, s);
  const tool = (title, help, ...controls) => h('div', { class: 'tool' }, h('div', null, h('strong', null, title), h('p', { class: 'help' }, help)), h('div', { class: 'row' }, controls));
  const redeliver = (label, url, what, still) => btn(label, async () => {
    if (!await confirmReplay(path(url), what)) return;
    const r = await api('POST', path(url));
    toast(t(still ? 'Replayed {n}: {queued} queued, {ignored} still ignored' : 'Replayed {n}: {queued} queued, {ignored} ignored', { n: r.replayed, queued: r.queued, ignored: r.ignored }) +
      (r.capped ? t('; hourly replay limit reached') : '') + failedText(r.failed) + (r.more ? t('; more remain, run again') : ''), 'ok');
  });
  return h('div', null, h('section', { class: 'panel' }, h('h2', null, 'Connection'),
    tool('Forge connection', 'Checks the saved server, repository and credentials.', btn('Test connection', async () => {
      const r = await api('POST', path('test'));
      toast(r.message || (r.ok ? 'OK' : 'Failed'), r.ok ? 'ok' : 'error');
    })),
    (!bugzilla || (p.tracker && p.tracker.forge !== 'bugzilla')) && tool('Webhook', 'Creates the webhook on the forge, or updates the existing one.',
      !bugzilla && btn('Register webhook on forge', async () => {
        const r = await api('POST', path('webhook'));
        toast(r.created ? 'Webhook created on the forge' : 'Existing webhook updated', 'ok');
      }),
      p.tracker && p.tracker.forge !== 'bugzilla' && btn('Register webhook on issue forge', async () => {
        const r = await api('POST', path('webhook?tracker=1'));
        toast(r.created ? 'Webhook created on the issue forge' : 'Existing webhook updated', 'ok');
      })),
    tool('Settings file', 'Policy, model choice and name; never credentials.',
      h('a', { class: 'btn', href: path('export'), download: '' }, 'Export settings'),
      state.session.role === 'admin' && importButton('Import settings…', async (settings) => {
        if (!await dialog('Replace project settings?', { body: 'The file replaces this project\'s policy, model choice and name. Its repository and credentials stay.', ok: 'Replace settings', danger: true })) return;
        await api('POST', '/api/projects/import', { settings, project_id: p.id });
        toast('Settings imported', 'ok');
        await shell.route();
      }))),
  h('section', { class: 'panel' }, h('h2', null, 'Redeliver webhooks'),
    h('p', { class: 'muted' }, 'Run stored webhook deliveries again through the current policy. You see how many before anything runs.'),
    tool('Failed or ignored', 'Deliveries whose job failed, or that the policy ignored at the time.',
      redeliver('Redeliver failed webhooks', 'redeliver-failed', 'Every delivery whose job failed runs again as a new job.', 'now'),
      redeliver('Redeliver ignored webhooks', 'redeliver-ignored', 'All ignored deliveries of this project run through its current policy.', 'still')),
    h('form', { class: 'tool', onsubmit: guard(async () => {
      if (!since.value && !until.value) throw new Error('Pick a start and/or end date');
      const range = { since: since.value, until: until.value };
      if (!await confirmReplay(path('redeliver-range'), t('All deliveries received {from} to {to} (UTC) run again.', { from: since.value || '…', to: until.value || '…' }), range)) return;
      toast(summarizeReplay(await pagedReplay(path('redeliver-range'), range)), 'ok');
    }) }, h('div', null, h('strong', null, 'By date'), h('p', { class: 'help' }, 'Received in this period (UTC, inclusive).')),
    h('div', { class: 'row' }, since, '–', until, h('button', { type: 'submit', class: 'btn' }, 'Redeliver range'))),
    tool('Everything', 'Can queue many reviews and triage runs.', btn('Redeliver ALL webhooks', async () => {
      if (!await confirmReplay(path('redeliver-all'), 'EVERY stored delivery of this project runs again. This can queue many reviews and triage runs.')) return;
      toast(summarizeReplay(await pagedReplay(path('redeliver-all'))), 'ok');
    }, 'danger'))));
}

// Ask the server what a bulk replay would touch (dry run) before the admin confirms it.
async function confirmReplay(path, what, body = {}) {
  const d = await api('POST', path, { ...body, dry_run: true });
  if (!d.would_replay) { toast('Nothing to redeliver.', 'ok'); return false; }
  const more = d.more || d.next_after ? t(' (first batch; the rest follows in further batches)') : '';
  return dialog('Redeliver webhooks?', { body: [what, t(d.would_replay === 1 ? 'This would replay 1 delivery{more}.' : 'This would replay {n} deliveries{more}.', { n: d.would_replay, more })], ok: 'Redeliver' });
}

function membersPanel(id) {
  const out = h('div');
  const paint = async () => {
    const m = await api('GET', `/api/projects/${id}/members`);
    const user = inp('text', '', { placeholder: 'username', 'aria-label': 'Username' });
    const role = sel(m.roles, 'approver', { 'aria-label': 'Project role' });
    out.replaceChildren(
      h('p', { class: 'muted' }, 'A project role lifts a user on this project only (it never lowers their global role).'),
      table(['User', 'Role', ''], m.items.map((x) => [x.username, x.role, btn('Remove', async () => {
        await api('DELETE', `/api/projects/${id}/members/${encodeURIComponent(x.username)}`);
        await paint();
      }, 'danger small')]), 'No project-specific roles.'),
      h('div', { class: 'row' }, user, role, btn('Set role', async () => {
        await api('PUT', `/api/projects/${id}/members`, { username: user.value.trim(), role: role.value });
        await paint();
      }, 'small')));
  };
  paint().catch(() => out.replaceChildren(h('p', { class: 'error' }, 'Could not load members.')));
  return h('section', { class: 'panel' }, h('h2', null, 'Project roles'), out);
}

function invitesPanel(id) {
  const out = h('div');
  const link = h('div');
  const paint = (m) => {
    const role = sel(m.roles, 'viewer');
    const uses = inp('number', 1, { min: '1', max: '1000', required: true });
    const days = sel([[1, '1 day'], [7, '7 days'], [30, '30 days'], [90, '90 days']], 7);
    out.replaceChildren(
      table(['Role', 'Used', 'Created by', 'Expires', ''], m.items.map((x) => [x.role, `${x.uses} / ${x.max_uses}`, h('span', null, document.createTextNode(x.creator)), when(x.expires_at),
        btn('Revoke', async () => {
          if (!await dialog('Revoke this invitation?', { body: 'Its link stops working. People who already used it keep their access.', ok: 'Revoke invitation', danger: true })) return;
          paint(await api('DELETE', `/api/projects/${id}/invites/${x.id}`));
          link.replaceChildren();
        }, 'danger small')]), 'No open invitations.'),
      h('form', { class: 'form-row', onsubmit: guard(async () => {
        const r = await api('POST', `/api/projects/${id}/invites`, { role: role.value, max_uses: Number(uses.value), days: Number(days.value) });
        const url = `${(state.session.public_url || location.origin).replace(/\/+$/, '')}/#/invite/${r.token}`;
        paint(r);
        link.replaceChildren(h('p', null, 'Send this link to the people you invite; it is not shown again:'),
          h('p', null, h('code', null, url), ' ', btn('Copy', () => copy(url), 'small')));
      }) }, field('Project role', role), field('Number of people', uses), field('Valid for', days),
      h('div', { class: 'field submit' }, h('button', { type: 'submit', class: 'btn' }, 'Create invitation'))));
  };
  api('GET', `/api/projects/${id}/invites`).then(paint).catch(() => out.replaceChildren(h('p', { class: 'error' }, 'Could not load invitations.')));
  return h('section', { class: 'panel' }, h('h2', null, 'Invitations'),
    h('p', { class: 'muted' }, 'Anyone with the link can join this project with this role. An account created from the link sees only the projects it has a role on.'), out, link);
}

function usagePanel(id) {
  const out = h('div');
  const paint = async () => {
    const u = await api('GET', `/api/projects/${id}/usage`);
    const lim = (v) => (v == null ? '∞' : v);
    out.replaceChildren(
      h('p', null, t('Today: {calls} / {maxCalls} calls, {tokens} / {maxTokens} tokens', { calls: u.today.calls, maxCalls: lim(u.limits.daily_llm_calls), tokens: u.today.tokens_in + u.today.tokens_out, maxTokens: lim(u.limits.daily_llm_tokens) }) +
        (u.priced ? t(', cost {cost} / {maxCost}.', { cost: u.today.cost, maxCost: lim(u.limits.daily_llm_cost) }) : '.')),
      table(['Day (UTC)', 'Calls', 'Tokens in', 'Tokens out'].concat(u.priced ? ['Cost'] : []), u.history.map((x) => [x.day, x.calls, x.tokens_in, x.tokens_out].concat(u.priced ? [x.cost] : [])), 'No LLM calls yet.'));
  };
  paint().catch(() => out.replaceChildren(h('p', { class: 'error' }, 'Could not load usage.')));
  return h('section', { class: 'panel' },
    h('div', { class: 'row' }, h('h2', { class: 'grow' }, 'LLM usage'), btn('Refresh', paint, 'small')), out);
}

function thresholdPanel(id) {
  const out = h('div');
  const paint = async () => {
    const r = await api('GET', `/api/projects/${id}/threshold`);
    out.replaceChildren(
      h('p', { class: 'muted' }, t('{n} reviewed triage results ({duplicates} duplicates). Current threshold: {current}.', { n: r.samples, duplicates: r.duplicates, current: r.current })),
      r.note && h('p', null, tServer(r.note)),
      r.suggested != null && h('div', { class: 'row' },
        h('span', { class: 'grow' }, t('Suggested threshold: {n}', { n: r.suggested })),
        r.suggested !== r.current && btn('Apply', async () => {
          await api('PUT', `/api/projects/${id}`, { policy: { duplicate_threshold: r.suggested } });
          toast('Threshold updated', 'ok');
          await paint();
        }, 'primary small')),
      table(['Threshold', 'Precision', 'Recall', 'F1'], r.samples ? r.sweep.map((x) => [x.threshold, x.precision, x.recall, x.f1]) : [], 'No data yet.'));
  };
  paint().catch(() => out.replaceChildren(h('p', { class: 'error' }, 'Could not load tuning data.')));
  return h('section', { class: 'panel' },
    h('div', { class: 'row' }, h('h2', { class: 'grow' }, 'Duplicate threshold tuning'), btn('Refresh', paint, 'small')), out);
}

function releaseNotes(id) {
  const days = inp('number', '14', { min: '1', max: '365', 'aria-label': 'Days' });
  const out = h('textarea', { rows: '10', readonly: '', 'aria-label': 'Release notes draft' });
  const run = guard(async () => {
    const r = await api('GET', `/api/projects/${id}/release-notes?days=${encodeURIComponent(days.value || '14')}`);
    out.value = r.count ? r.markdown : '';
    toast(r.count ? t('{n} pull request(s)', { n: r.count }) : 'No published pull-request reviews in that period', r.count ? 'ok' : 'info');
  });
  return h('div', null,
    h('p', { class: 'muted' }, 'Pull requests whose reviews were published in the period, grouped by their first label. "Reviewed" stands in for "merged"; edit before use.'),
    h('div', { class: 'row' }, h('label', null, 'Days ', days), btn('Create draft', run), btn('Copy', () => copy(out.value))), out);
}

function backtestPanel(id) {
  const out = h('div');
  const patch = h('textarea', { rows: '3', placeholder: '{"min_severity": "high", "auto_publish_verdicts": ["approve"]}' });
  const run = async () => {
    let policy;
    try { policy = JSON.parse(patch.value || '{}'); } catch { toast('The policy change must be valid JSON', 'error'); return; }
    const r = await api('POST', `/api/projects/${id}/backtest`, { policy });
    out.replaceChildren(
      h('p', null, t('{items} results replayed. Auto-published: {auto_before} before, {auto_after} after ({newly_auto} new, {no_longer_auto} fewer); {newly_auto_but_dropped} of the new ones were dropped by admins; verdicts changed: {verdict_changed}; findings removed: {findings_removed}.', r)),
      table(['#', 'Target', 'Was', 'Would change'], r.examples.map((x) => [x.id, x.title || x.ref, x.status, x.change]), 'Nothing would change.'));
  };
  return h('section', { class: 'panel' }, h('h2', null, 'Policy backtest'),
    h('p', { class: 'muted' }, 'Replay past results under changed policy fields (JSON) without calling the model. Only stricter filtering can be simulated.'),
    patch, h('div', { class: 'row' }, btn('Replay', run)), out);
}

function memory(id) {
  const out = h('div');
  const q = h('input', { type: 'search', placeholder: 'Search synced issues', 'aria-label': 'Search synced issues' });
  q.addEventListener('keydown', (e) => { if (e.key === 'Enter') paint().catch(() => {}); });
  const paint = async () => {
    const m = await api('GET', `/api/projects/${id}/memory?q=${encodeURIComponent(q.value.trim())}`);
    const dbs = Object.entries(m.stats?.databases || {});
    out.replaceChildren(
      table(['Database', 'Counts'], dbs.map(([name, counts]) => [name,
        Object.entries(counts || {}).map(([k, v]) => `${k}: ${v}`).join(' · ') || '—']), 'No memory databases.'),
      h('h3', null, 'Synced issues'),
      h('div', { class: 'row' }, q, btn('Search', paint, 'small')),
      table(['#', 'Title', 'Status', 'Author', 'Updated'], (m.issues || []).map((x) => [
        x.url ? h('a', { href: x.url, target: '_blank', rel: 'noopener noreferrer' }, x.id) : x.id,
        x.title, x.status, x.author, when(x.updated_at)]), 'No issues synced yet.'),
      h('h3', null, 'Contributors'),
      table(['Name', 'Email', 'Submissions', 'Findings', 'Expertise'], (m.contributors || []).map((x) => [
        x.name, x.email, x.total_submissions, x.total_findings, chips(x.expertise)]), 'No contributors recorded.'));
  };
  paint().catch(() => out.replaceChildren(h('p', { class: 'error' }, 'Could not load memory.')));
  return out;
}
