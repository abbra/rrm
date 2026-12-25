// Notification channels.
import { t } from './i18n.js';
import { shell } from './state.js';
import { badge, btn, cbox, checkField, chips, dialog, emptyState, field, h, inp, pageHead, randHex, sel, table, toast, when } from './ui.js';
import { api } from './api.js';
import { addPanel, revealer, wizard } from './forms.js';

export async function viewChannels(q, [page]) {
  const manage = page === 'manage';
  const [d, projects] = await Promise.all([api('GET', '/api/channels'), manage ? api('GET', '/api/projects') : null]);
  const [add, adding] = manage ? addPanel('Add channel…', () => channelWizard(d, projects.items)) : [];
  return h('div', null,
    pageHead(manage ? 'Manage notification channels' : 'Notifications', { back: manage && ['#/channels', 'Notifications'],
      desc: 'Where rrm reports results, failures and deadlines.',
      actions: [manage ? add : h('a', { class: 'btn', href: '#/channels/manage' }, 'Manage notification channels')] }),
    adding,
    table(['Name', 'Kind', 'Target', 'Events', 'Last result', ...(manage ? [''] : [])], d.items.map((c) => [
      c.name + (c.enabled ? '' : t(' (off)')), c.kind, c.target_hint, chips(c.events),
      c.last_at ? [when(c.last_at), ' ', c.last_error ? badge(c.last_error, 'bad') : badge('ok', 'ok')] : 'never',
      ...(manage ? [h('span', null,
        btn('Test', async () => {
          const r = await api('POST', `/api/channels/${c.id}/test`);
          toast(r.ok ? 'Sent' : r.error, r.ok ? 'ok' : 'error');
          await shell.route();
        }, 'small'), ' ',
        btn('Delete', async () => {
          if (!await dialog(t('Delete channel "{name}"?', { name: c.name }), { body: 'It gets no further notifications.', ok: 'Delete channel', danger: true })) return;
          await api('DELETE', `/api/channels/${c.id}`);
          await shell.route();
        }, 'small danger'))] : []),
    ]), emptyState('No channels yet.', 'Send results and failures to Slack, e-mail, Jira, Linear or your own webhook.')));
}

const KIND_INFO = {
  slack: { about: 'Posts a message to a Slack channel.', target: 'Incoming-webhook URL', place: 'https://hooks.slack.com/services/…', help: 'Create one under Slack → Apps → Incoming Webhooks.' },
  email: { about: 'Sends an e-mail. The server needs RRM_SMTP_HOST (and optionally _PORT, _FROM, _USER, _PASSWORD, _SECURITY) set.', target: 'Address(es)', place: 'ops@example.org, lead@example.org', help: 'Comma separated.' },
  webhook: { about: 'Sends signed JSON to any URL, for your own tooling.', target: 'URL', place: 'https://example.org/rrm-hook', help: 'Each POST carries X-RRM-Signature: sha256=<hmac of the body>.',
    keyLabel: 'Signing secret', keyHelp: 'At least 16 characters; the receiver uses it to verify the signature.', gen: true },
  jira: { about: 'Opens a Jira task per event.', target: 'Project URL', place: 'https://example.atlassian.net/KEY', help: 'The site followed by the project key.',
    keyLabel: 'Email and API token', keyHelp: 'Written as email:api-token (Jira Cloud basic auth).' },
  linear: { about: 'Opens a Linear issue per event.', target: 'Team id', place: 'team id', help: 'The id of the team that receives the issues.',
    keyLabel: 'API key', keyHelp: 'A personal Linear API key.' },
};
const EVENT_INFO = {
  outbox_pending: 'A result waits for a decision', published: 'A result was posted to the forge', publish_failed: 'Posting a result failed',
  job_failed: 'A job failed', sla_breach: 'A result waited longer than its deadline', escalated: 'A result was handed to someone else', digest: 'The scheduled summary',
};
function channelWizard(d, projects) {
  const rv = revealer();
  const { when_ } = rv;
  let nameTouched = false;
  const kind = sel(d.kinds, d.kinds[0]);
  const about = h('p', { class: 'muted' });
  const targetLabel = h('label');
  const target = inp('text', '', { autocomplete: 'off' });
  const targetHelp = h('small', { class: 'help' });
  const secretLabel = h('label');
  const secret = inp('text', '', { autocomplete: 'off' });
  const secretHelp = h('small', { class: 'help' });
  const gen = btn('Generate', () => { secret.value = randHex(); secret.dispatchEvent(new Event('input', { bubbles: true })); }, 'small');
  const proj = sel([['', 'All projects'], ...projects.map((p) => [p.id, p.slug])], '');
  const events = d.events.map((e) => [e, cbox(e === 'outbox_pending')]);
  const name = inp('text', '', { maxlength: '60' });
  name.addEventListener('input', () => { nameTouched = true; });
  const info = () => KIND_INFO[kind.value] || {};
  const needsSecret = () => !!info().keyLabel;
  const secretOk = () => !needsSecret() || (kind.value === 'webhook' ? secret.value.length >= 16 : secret.value.trim().length > 0);
  const steps = [
    { title: 'Kind', ok: () => true, body: [field('Where should notifications go?', kind), about] },
    { title: 'Destination', ok: () => target.value.trim() && secretOk(), body: [
      h('div', { class: 'field' }, targetLabel, target, targetHelp),
      when_(needsSecret, h('div', { class: 'field' }, secretLabel, secret, secretHelp, when_(() => !!info().gen, h('div', null, gen))))] },
    { title: 'When', ok: () => name.value.trim() && events.some(([, cb]) => cb.checked), body: [
      field('Project', proj, 'Only events of this project, or of all projects.'),
      h('fieldset', null, h('legend', null, 'Notify when'), events.map(([e, cb]) => checkField(EVENT_INFO[e] || e, cb))),
      field('Name', name, 'Shown in the list of channels.')] },
  ];
  // the labels and hints follow the chosen kind
  const bind = (label, id) => { label.setAttribute('for', id); };
  target.id = 'ch-target'; secret.id = 'ch-secret'; bind(targetLabel, 'ch-target'); bind(secretLabel, 'ch-secret');
  return wizard(steps, rv, {
    createLabel: 'Add channel',
    onRefresh: () => {
      const i = info();
      about.textContent = t(i.about || '');
      targetLabel.textContent = t(i.target || 'Target');
      target.placeholder = t(i.place || '');
      targetHelp.textContent = t(i.help || '');
      secretLabel.textContent = t(i.keyLabel || '');
      secretHelp.textContent = t(i.keyHelp || '');
      if (!nameTouched) name.value = `${kind.value} · ${proj.value ? projects.find((p) => String(p.id) === proj.value)?.slug : t('all projects')}`;
    },
    submit: async () => {
      await api('POST', '/api/channels', {
        name: name.value.trim(), kind: kind.value, target: target.value, secret: needsSecret() ? secret.value : '',
        project_id: proj.value ? +proj.value : null, events: events.filter(([, cb]) => cb.checked).map(([e]) => e),
      });
      toast('Channel added', 'ok');
      await shell.route();
    },
  });
}
