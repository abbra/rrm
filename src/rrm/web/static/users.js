// Users and teams.
import { t } from './i18n.js';
import { shell } from './state.js';
import { badge, btn, cbox, checkField, dialog, emptyState, field, guard, h, inp, pageHead, randHex, sel, table, toast, when } from './ui.js';
import { api } from './api.js';
import { viewAccount } from './account.js';
import { addPanel, revealer, wizard } from './forms.js';

function teamWizard(roles, users) {
  const rv = revealer();
  const { when_ } = rv;
  const num = (el) => parseInt(el.value || '0', 10);
  const name = inp('text', '', { maxlength: '60' });
  const limited = cbox(false);
  const maxP = inp('number', '0', { min: '0' });
  const tok = inp('number', '0', { min: '0' });
  const rows = users.items.map((u) => ({ u, on: cbox(false), role: sel(roles, 'approver', { 'aria-label': t('Role of {user}', { user: u.username }) }) }));
  const steps = [
    { title: 'Team', ok: () => name.value.trim(), body: [
      field('Team name', name),
      when_(() => name.value.trim() !== '', checkField('Set limits', limited, 'Cap the number of projects or the LLM tokens per day for the whole team.')),
      when_(() => limited.checked, h('div', { class: 'fields' },
        field('Project quota', maxP, '0 means unlimited'), field('Daily token budget', tok, '0 means unlimited')))] },
    { title: 'Members', ok: () => true, body: [
      h('p', { class: 'muted' }, 'Optional. Members get their role on all of the team\'s projects.'),
      ...rows.map((r) => h('div', { class: 'row member-pick' }, checkField(r.u.username, r.on), when_(() => r.on.checked, r.role)))] },
  ];
  return wizard(steps, rv, {
    createLabel: 'Add team',
    submit: async () => {
      const t = await api('POST', '/api/teams', { name: name.value.trim(), max_projects: limited.checked ? num(maxP) : 0, daily_llm_tokens: limited.checked ? num(tok) : 0 });
      for (const r of rows.filter((x) => x.on.checked)) await api('PUT', `/api/teams/${t.id}/members`, { username: r.u.username, role: r.role.value });
      toast('Team added', 'ok');
      await shell.route();
    },
  });
}

// Edit who is in an existing team: tick users, pick roles; saving applies only the differences.
function teamMembersForm(team, roles, users, close) {
  const have = new Map(team.members.map((m) => [m.username, m.role]));
  const rows = users.map((u) => ({ u, was: have.get(u.username), on: cbox(have.has(u.username)), role: sel(roles, have.get(u.username) || 'approver', { 'aria-label': t('Role of {user}', { user: u.username }) }) }));
  const paint = () => rows.forEach((r) => { r.role.hidden = !r.on.checked; });
  const form = h('form', { class: 'panel nested', onsubmit: guard(async () => {
    let changed = 0;
    for (const r of rows) {
      if (r.on.checked && r.was !== r.role.value) await api('PUT', `/api/teams/${team.id}/members`, { username: r.u.username, role: r.role.value });
      else if (!r.on.checked && r.was) await api('DELETE', `/api/teams/${team.id}/members/${encodeURIComponent(r.u.username)}`);
      else continue;
      changed += 1;
    }
    toast(changed ? 'Members updated' : 'No changes', 'ok');
    await shell.route();
  }) }, h('h3', null, t('Members of {team}', { team: team.name })),
  ...rows.map((r) => h('div', { class: 'row member-pick' }, checkField(r.u.username, r.on), r.role)),
  h('div', { class: 'row' }, h('button', { type: 'submit', class: 'btn primary' }, 'Save members'), btn('Cancel', close)));
  form.addEventListener('change', paint);
  paint();
  return form;
}

const usersHead = (page, add) => pageHead('Users & teams', { actions: [add], tabs: [['#/users', 'Users', page !== 'teams'], ['#/users/teams', 'Teams', page === 'teams']] });

async function viewTeams(users) {
  const d = await api('GET', '/api/teams');
  const editor = h('div');
  const [add, adding] = addPanel('Add team…', () => teamWizard(d.roles, users));
  return h('div', null, usersHead('teams', add), adding,
    h('p', { class: 'muted' }, 'A team owns projects (set on the project) and gives its members a role on all of them. Quotas: number of projects and LLM tokens per day across the team.'),
    table(['Team', 'Projects', 'Quota', 'Daily tokens', 'Members', ''], d.items.map((team) => [
      team.name, team.projects.join(', '), team.max_projects || '∞', team.daily_llm_tokens || '∞',
      team.members.map((m) => `${m.username} (${m.role})`).join(', '),
      h('div', { class: 'row' },
        btn('Members…', () => {
          editor.replaceChildren(teamMembersForm(team, d.roles, users.items, () => editor.replaceChildren()));
          editor.scrollIntoView?.({ block: 'nearest' });
        }, 'small'),
        btn('Delete', async () => {
          if (!await dialog(t('Delete team "{name}"?', { name: team.name }), { body: 'Its projects stay, without a team. Its members lose the role the team gave them.', ok: 'Delete team', danger: true })) return;
          await api('DELETE', `/api/teams/${team.id}`);
          await shell.route();
        }, 'danger small'))]), emptyState('No teams.', 'Add one to give several people the same role on a group of projects.')),
    editor);
}

const ROLE_INFO = {
  member: 'Sees only the projects they have a role on.',
  viewer: 'Can look at everything but change nothing.',
  approver: 'Can also approve, drop and edit results in the review queue.',
  admin: 'Can do everything, including projects, users and notifications.',
};
function userWizard(roles, teams) {
  const rv = revealer();
  const { when_ } = rv;
  const user = inp('text', '', { autocomplete: 'off', maxlength: '64' });
  const pass = inp('password', '', { autocomplete: 'new-password' });
  const role = sel(roles, 'member');
  const team = sel([['', 'No team'], ...teams.map((t) => [t.id, t.name])], '');
  const teamRole = sel(roles.filter((r) => r !== 'member'), 'viewer');
  const hint = h('small', { class: 'help' });
  const roleInfo = h('p', { class: 'muted' });
  const steps = [
    { title: 'Account', ok: () => user.value.trim() && pass.value.length >= 8, body: [
      field('Username', user),
      when_(() => user.value.trim().length > 0, h('div', null, field('Password', pass, 'At least 8 characters.'),
        btn('Generate', () => { pass.type = 'text'; pass.value = randHex().slice(0, 16); pass.dispatchEvent(new Event('input', { bubbles: true })); }, 'small'), hint))] },
    { title: 'Access', ok: () => true, body: [
      field('Role', role), roleInfo,
      teams.length > 0 && when_(() => role.value !== 'admin', h('div', null,
        field('Team', team, 'Optional. Gives a role on all of the team\'s projects.'),
        when_(() => team.value !== '', field('Role in the team', teamRole, 'The higher of this and the account role applies on the team\'s projects.'))))] },
  ];
  return wizard(steps, rv, {
    createLabel: 'Add user',
    onRefresh: () => {
      hint.textContent = pass.value && pass.value.length < 8 ? t('{n} more characters', { n: 8 - pass.value.length }) : '';
      roleInfo.textContent = t(ROLE_INFO[role.value] || '');
    },
    submit: async () => {
      const name = user.value.trim();
      await api('POST', '/api/users', { username: name, password: pass.value, role: role.value });
      if (team.value && role.value !== 'admin') await api('PUT', `/api/teams/${team.value}/members`, { username: name, role: teamRole.value });
      toast('User added', 'ok');
      await shell.route();
    },
  });
}

export async function viewUsers(q, [page]) {
  const d = await api('GET', '/api/users');
  if (d.role !== 'admin') return viewAccount();
  if (page === 'teams') return viewTeams(d);
  const teams = (await api('GET', '/api/teams')).items;
  const [add, adding] = addPanel('Add user…', () => userWizard(d.roles, teams));
  return h('div', null, usersHead('users', add), adding,
    table(['Username', 'Role', 'Created', ''], d.items.map((u) => [
      [u.username, u.username === d.me && [' ', badge('you', 'info')]],
      u.username === d.me ? u.role : sel(d.roles, u.role, { 'aria-label': t('Role of {user}', { user: u.username }), onchange: guard(async (e) => {
        await api('PUT', `/api/users/${u.id}`, { role: e.target.value });
        toast('Role updated', 'ok');
        await shell.route();
      }) }),
      when(u.created_at),
      btn('Delete', async () => {
        if (!await dialog(t('Delete user "{name}"?', { name: u.username }), { body: 'They are signed out and can no longer use rrm.', ok: 'Delete user', danger: true })) return;
        await api('DELETE', `/api/users/${u.id}`);
        toast('User deleted', 'ok');
        await shell.route();
      }, 'small danger'),
    ])));
}
