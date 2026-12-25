// Setting up a new project.
import { t } from './i18n.js';
import { state } from './state.js';
import { btn, cbox, checkField, copy, field, h, inp, pageHead, parseList, randHex, sel, toast } from './ui.js';
import { api } from './api.js';
import { forgeFields, HOWTO, prPlace } from './connect.js';
import { revealer, wizard } from './forms.js';
import { FORGES, MODEL_FIELDS, policyEditor, presetBar, PROVIDERS } from './policy.js';

// A new project is set up step by step: each step shows only what its earlier answers make relevant.
export function projectWizard(teams, presets, defaults) {
  const base = (state.session.public_url || location.origin).replace(/\/+$/, '');
  const secret = randHex();
  let slugTouched = false;
  let nameTouched = false;
  const c = {
    forge: sel(FORGES, 'github'),
    repo: inp('text', '', { placeholder: 'owner/name or group/project', autocomplete: 'off' }),
    slug: inp('text', '', { autocomplete: 'off', maxlength: '40' }),
    name: inp('text', ''),
    host: inp('text', '', { placeholder: 'git.example.org' }),
    token: inp('password', '', { autocomplete: 'new-password', placeholder: 'forge access token' }),
    useApp: cbox(false),
    appId: inp('text', '', { inputmode: 'numeric' }),
    installId: inp('text', '', { inputmode: 'numeric' }),
    appKey: h('textarea', { rows: 4, class: 'mono', autocomplete: 'off', spellcheck: 'false', placeholder: 'Contents of the .pem file' }),
    reviewPrs: cbox(true), triage: cbox(true),
    askInfo: cbox(true), needinfo: cbox(true),
    remindDays: inp('number', '7', { min: '0', max: '3650' }), closeDays: inp('number', '7', { min: '0', max: '3650' }),
    mode: sel([['manual', 'A person approves every result'], ['auto', 'Publish confident results automatically']], 'manual'),
    minConf: inp('number', defaults.auto_publish_min_confidence, { min: '0', max: '1', step: '0.05' }),
    assign: inp('text', '', { placeholder: 'ann, bob' }),
    approvals: inp('number', defaults.approvals_required, { min: '1', max: '5' }),
    closeApprovals: inp('number', defaults.close_approvals_required, { min: '1', max: '5' }),
    escalateTo: inp('text', '', { placeholder: 'eve' }), escalateAfter: inp('number', defaults.escalate_after_hours, { min: '0' }),
    staleDays: inp('number', defaults.stale_days, { min: '0' }), staleCloseDays: inp('number', defaults.stale_close_days, { min: '0' }),
    sla: inp('number', defaults.sla_hours, { min: '0' }),
    provider: sel(PROVIDERS, 'heuristic'),
    model: inp('text', ''),
    baseUrl: inp('text', '', { placeholder: 'provider default' }),
    apiKey: inp('password', '', { autocomplete: 'new-password', placeholder: 'API key (if required)' }),
    team: sel([['', 'No team'], ...teams.map((t) => [t.id, t.name])], ''),
  };
  const lensOpts = policyEditor(defaults);
  c.slug.addEventListener('input', () => { slugTouched = true; });
  c.name.addEventListener('input', () => { nameTouched = true; });
  const slugOf = (repo) => (repo.split('/').filter(Boolean).pop() || '').toLowerCase().replace(/[^a-z0-9-]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 40);

  const rv = revealer();
  const { when_ } = rv;
  const hasRepo = () => c.repo.value.trim().length > 0;
  const source = forgeFields(c);
  const prs = prPlace(null, c, c.useApp, when_);
  const poll = inp('number', 0, { min: 0, max: 1440 });
  const states = inp('text', 'NEW, UNCONFIRMED', { placeholder: 'NEW, UNCONFIRMED' });
  const owners = inp('text', '', { placeholder: 'samba-qa@samba.org' });
  const syncReview = () => { c.reviewPrs.checked = prs.possible(); };
  c.forge.addEventListener('change', syncReview);
  prs.c.mode.addEventListener('change', syncReview);
  const urlOut = h('code');
  const issueUrl = h('code');
  const howto = h('ol');
  const summary = h('dl', { class: 'summary' });

  const steps = [
    { title: 'Project', ok: () => source.valid() && c.slug.value.trim() && c.name.value.trim(), body: [
      h('p', { class: 'muted' }, 'Where does the project live? This is where its issues are read and triaged. Pull requests are set in the next step.'),
      field('Forge', c.forge), source.node,
      when_(() => hasRepo(), h('div', { class: 'fields' },
        field('Name', c.name), field('Slug', c.slug, 'Used in the webhook URL; 1-40 characters of a-z, 0-9 and "-". Cannot be changed later.')))] },
    { title: 'Pull requests', ok: () => prs.valid() && (!prs.app() || (c.appId.value.trim() && c.installId.value.trim() && c.appKey.value.trim())), body: [
      prs.node,
      when_(prs.app, h('div', { class: 'fields' },
        field('App ID', c.appId), field('Installation ID', c.installId),
        field('Private key', c.appKey, 'PEM of the app. Installation tokens are minted and renewed automatically; needs the openssl binary on the server.')))] },
    { title: 'What it does', ok: () => c.reviewPrs.checked || c.triage.checked, body: [
      when_(prs.possible, checkField('Review pull requests', c.reviewPrs)),
      checkField('Triage issues (labels and duplicates)', c.triage),
      when_(source.bugzilla, field('Poll Bugzilla every (minutes)', poll,
        'Bugzilla has no built-in webhooks. Use 30 to check twice an hour or 0 for manual jobs. Matching bugs are triaged into the review queue; you decide there what to publish.')),
      when_(source.bugzilla, field('Bug statuses to triage', states, 'Comma-separated. Bugs in other statuses are left alone.')),
      when_(source.bugzilla, field('Owners that count as unassigned', owners,
        "Comma-separated Bugzilla logins, usually the component's default owner. Blank: bugs with any owner are triaged.")),
      when_(() => c.reviewPrs.checked || c.triage.checked, field('Who decides', c.mode,
        'Results that are not published automatically wait in the review queue. You can set this per kind of result later.')),
      when_(() => (c.reviewPrs.checked || c.triage.checked) && c.mode.value === 'auto', field('Minimum confidence', c.minConf, 'Less certain results wait in the queue for a person (0 to 1).')),
      when_(() => c.triage.checked, h('div', { class: 'fields' },
        field('Remind about idle issues after (days)', c.staleDays, 'An open issue with no activity this long gets a reminder in the review queue. 0: never.'),
        when_(() => +c.staleDays.value > 0, field('Propose closing after (days)', c.staleCloseDays, 'Idle issues that were reminded are proposed for closing. 0: never.')))),
      when_(() => (c.reviewPrs.checked || c.triage.checked) && c.mode.value === 'manual', h('div', { class: 'fields' },
        field('Assign new results to', c.assign, 'Usernames, comma separated; the one with the fewest pending items gets the next. Blank: nobody.'),
        field('Approvals needed', c.approvals, 'Different approvers needed before a result is published.'),
        when_(() => c.triage.checked, field('Approvals to close an issue', c.closeApprovals, 'The same for results that close an issue. Above 1, closing is never automatic.')),
        field('Escalate to', c.escalateTo, 'Usernames, comma separated. A result still pending after the time below goes to one of them.'),
        when_(() => parseList(c.escalateTo.value).length > 0, field('Escalate after (hours)', c.escalateAfter, '0: never.')),
        field('Answer within (hours)', c.sla, '0: no deadline. Late results are flagged and notified.')))] },
    { title: 'Needinfo', skip: () => !(c.forge.value === 'bugzilla' && c.triage.checked), ok: () => true, body: [
      h('p', { class: 'muted' }, 'Bug reports that lack a version, steps or logs can be answered with a request for them.'),
      checkField('Ask reporters for missing information', c.askInfo, 'Adds a comment listing what is missing.'),
      when_(() => c.askInfo.checked, checkField('Also set the Bugzilla needinfo flag on the reporter', c.needinfo,
        'The request shows in their Bugzilla dashboard. rrm removes the flag when they answer or the bug is closed.')),
      when_(() => c.askInfo.checked && c.needinfo.checked, h('div', { class: 'fields' },
        field('Remind after (days)', c.remindDays, 'A reminder is queued for approval when the reporter has not answered. 0: never.'),
        field('Propose closing after (days)', c.closeDays, 'Days after the reminder was published; the bug is resolved as INCOMPLETE once an approver agrees. 0: never.')))] },
    { title: 'Model', ok: () => true, body: [
      h('p', { class: 'muted' }, 'Which model writes the reviews?'),
      presetBar(presets, c, lensOpts),
      field('Provider', c.provider, 'heuristic needs no model or key and gives simple, rule-based results.'),
      when_(() => c.provider.value !== 'heuristic', h('div', { class: 'fields' },
        field('Model', c.model), field('Base URL', c.baseUrl, 'Override for self-hosted endpoints (e.g. Ollama).'),
        when_(() => c.provider.value !== 'ollama', field('API key', c.apiKey)))),
      h('details', { class: 'policy-section' }, h('summary', null, 'Lenses, second opinion and prices (optional)'), lensOpts.model)] },
    { title: 'Connect', ok: () => true, body: [
      when_(prs.possible, h('p', { class: 'muted' }, 'Check the choices, then create the project and add the webhook in the forge.')),
      when_(() => !prs.possible(), h('p', null, 'After creation, enter an existing bug number under Run now to triage it. No webhook is needed.')),
      summary,
      teams.length > 0 && field('Team', c.team, 'The team\'s members get their team role on this project; its quotas apply.'),
      when_(prs.possible,
        h('p', null, 'Webhook URL: ', urlOut, ' ', btn('Copy', () => copy(urlOut.textContent), 'small')),
        when_(() => prs.other() && !source.bugzilla(), h('p', null, 'Issue forge URL: ', issueUrl, ' ', btn('Copy', () => copy(issueUrl.textContent), 'small'),
          h('span', { class: 'help' }, ' Deliver issue events here; pull request events go to the URL above.'))),
        h('p', null, 'Webhook secret: ', h('code', null, secret), ' ', btn('Copy', () => copy(secret), 'small')),
        h('p', { class: 'help' }, 'Setup in the forge (after the project is created):'), howto)] },
  ];

  const needinfoOn = () => c.forge.value === 'bugzilla' && c.triage.checked && c.askInfo.checked;
  const row = (k, v) => [h('dt', null, k), h('dd', null, v)];
  const paintSummary = () => {
    const decides = c.mode.value === 'auto' ? t('automatic from {n} confidence', { n: c.minConf.value }) : t('a person approves');
    const handles = [c.reviewPrs.checked && 'pull requests', c.triage.checked && 'issues'].filter(Boolean).map((x) => t(x)).join(t(' and '));
    summary.replaceChildren(
      ...row(source.bugzilla() ? 'Bugzilla product' : 'Project (issues)', `${c.forge.value}: ${c.host.value.trim() ? `${c.host.value.trim()} ` : ''}${c.repo.value.trim()}`),
      ...row('Pull requests', prs.other() ? `${prs.c.forge.value}: ${prs.c.host.value.trim() ? `${prs.c.host.value.trim()} ` : ''}${prs.c.repo.value.trim()}`
        : prs.possible() ? 'same place as the project' : 'none (Bugzilla)'),
      ...(source.bugzilla() ? row('Polling', +poll.value ? t('Every {n} minutes', { n: poll.value }) : 'Off · manual jobs only') : []),
      ...row('Handles', `${handles || t('nothing')}; ${decides}`),
      ...(needinfoOn() ? row('Needinfo', c.needinfo.checked ? t('flag, remind after {remind} d, close {close} d after the reminder', { remind: +c.remindDays.value || 0, close: +c.closeDays.value || 0 }) : 'comment only') : []),
      ...row('Model', c.provider.value + (c.model.value.trim() ? ` (${c.model.value.trim()})` : '')),
      ...row('Credentials', source.bugzilla() ? (c.token.value ? 'Bugzilla API key entered' : 'Public access only')
        : prs.app() ? 'GitHub App' : c.token.value || prs.c.token.value ? 'token entered' : 'no token yet (add it on the project page)'));
    urlOut.textContent = `${base}/hooks/${c.slug.value.trim()}`;
    issueUrl.textContent = `${urlOut.textContent}/issues`;
    howto.replaceChildren(...HOWTO[prs.forge()].map((l) => h('li', null, l)));
  };

  const collect = () => {
    const mode = c.mode.value;
    const { own, tracker } = prs.stored(c.token.value.trim());
    const body = {
      slug: c.slug.value.trim(), name: c.name.value.trim(), forge: own.forge, repo: own.repo,
      host: own.host, enabled: true, webhook_secret: secret, team_id: c.team.value ? +c.team.value : null, tracker,
      llm: { provider: c.provider.value, model: c.model.value.trim(), base_url: c.baseUrl.value.trim() },
      policy: { ...Object.fromEntries(MODEL_FIELDS.map(([k]) => [k, lensOpts.read()[k]])), review_prs: c.reviewPrs.checked && prs.possible(), triage_issues: c.triage.checked,
        poll_minutes: source.bugzilla() ? +poll.value : 0,
        ...(source.bugzilla() ? { triage_statuses: parseList(states.value), triage_assignees: parseList(owners.value) } : {}),
        publish: { pr_review: mode, issue_triage: mode }, auto_publish_min_confidence: +c.minConf.value,
        assign_to: parseList(c.assign.value), approvals_required: +c.approvals.value || 1, sla_hours: +c.sla.value || 0,
        close_approvals_required: c.triage.checked ? +c.closeApprovals.value || 1 : 1,
        ...(parseList(c.escalateTo.value).length ? { escalate_to: parseList(c.escalateTo.value), escalate_after_hours: +c.escalateAfter.value || 0 } : {}),
        stale_days: c.triage.checked ? +c.staleDays.value || 0 : 0, stale_close_days: c.triage.checked && +c.staleDays.value > 0 ? +c.staleCloseDays.value || 0 : 0,
        ...(needinfoOn() ? { ask_missing_info: true, needinfo_flag: c.needinfo.checked,
          needinfo_remind_days: c.needinfo.checked ? +c.remindDays.value || 0 : 0, needinfo_close_days: c.needinfo.checked ? +c.closeDays.value || 0 : 0 } : {}) },
    };
    if (own.token && !prs.app()) body.token = own.token;
    if (prs.app()) body.github_app = { app_id: c.appId.value.trim(), installation_id: c.installId.value.trim(), private_key: c.appKey.value.trim() };
    if (c.apiKey.value) body.llm.api_key = c.apiKey.value;
    return body;
  };

  const form = wizard(steps, rv, {
    createLabel: 'Create project',
    onRefresh: (cur) => {
      c.token.closest('.field').hidden = !source.bugzilla() && (!hasRepo() || (prs.app() && !prs.other()));
      prs.c.token.closest('.field').hidden = prs.app();
      if (!nameTouched) c.name.value = source.bugzilla() ? c.repo.value : slugOf(c.repo.value);
      if (!slugTouched) c.slug.value = slugOf(c.repo.value);
      if (cur === steps.length - 1) paintSummary();
    },
    submit: async () => {
      const saved = await api('POST', '/api/projects', collect());
      toast('Project created', 'ok');
      location.hash = `#/projects/${saved.id}`;
    },
  });
  return h('div', null, pageHead('New project', { back: ['#/projects/manage', 'Manage projects'] }), form,
    h('p', { class: 'muted' }, 'Every other option (paths, labels, notifications, limits and more) is in project settings once it exists.'));
}
