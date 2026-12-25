// The signed-in user's own page.
import { t } from './i18n.js';
import { shell } from './state.js';
import { askText, badge, btn, copy, dialog, field, guard, h, inp, pageHead, table, toast, when } from './ui.js';
import { api } from './api.js';
import { askPasskey, b64u } from './auth.js';
import { notifyToggle } from './live.js';

export async function viewAccount() {
  const d = await api('GET', '/api/users');
  const cur = inp('password', '', { required: true, autocomplete: 'current-password' });
  const next = inp('password', '', { required: true, autocomplete: 'new-password' });
  const [security, ...rest] = await securityPanels();
  return h('div', { class: 'narrow' }, pageHead('Account', { desc: t('Signed in as {user} ({role}).', { user: d.me, role: d.role }) }),
    h('section', { class: 'panel' }, h('h2', null, 'Preferences'), notifyToggle()),
    security,
    h('form', {
      class: 'panel',
      onsubmit: guard(async (e) => {
        await api('POST', '/api/password', { current: cur.value, new: next.value });
        toast('Password changed', 'ok');
        e.target.reset();
      }),
    }, h('h2', null, 'Change your password'), h('div', { class: 'fields' }, field('Current password', cur), field('New password', next)),
    h('button', { type: 'submit', class: 'btn' }, 'Change password')), rest);
}

async function passkeyAdd(name) {
  const o = await api('POST', '/api/me/passkeys/begin');
  const cred = await askPasskey(() => navigator.credentials.create({ publicKey: { ...o, challenge: b64u.dec(o.challenge),
    user: { ...o.user, id: b64u.dec(o.user.id) }, excludeCredentials: o.excludeCredentials.map((e) => ({ ...e, id: b64u.dec(e.id) })) } }));
  await api('POST', '/api/me/passkeys/finish', { name, clientDataJSON: b64u.enc(cred.response.clientDataJSON),
    attestationObject: b64u.enc(cred.response.attestationObject) });
}

// The account page's cards: [security, passkeys?, tokens, sessions].
async function securityPanels() {
  const [tf, tk, ss, pk] = await Promise.all([api('GET', '/api/me/totp'), api('GET', '/api/me/tokens'), api('GET', '/api/me/sessions'), api('GET', '/api/me/passkeys')]);
  const parts = [h('h2', null, 'Two-factor authentication')];
  const cards = [];
  const holder = h('div');
  const showCodes = (codes) => holder.replaceChildren(h('p', null, 'Keep these recovery codes somewhere safe. Each works once if you lose your authenticator; they are not shown again:'),
    h('pre', { class: 'joblog' }, codes.join('\n')));
  if (tf.enabled) {
    const askPassword = (title, rest) => askText(title, { label: 'Password', type: 'password', attrs: { autocomplete: 'current-password' }, ...rest });
    parts.push(h('p', null, 'Two-factor authentication is ', badge('on', 'ok'), t(' · {n} recovery codes left', { n: tf.recovery_left })), h('div', { class: 'row' },
      btn('New recovery codes', async () => {
        const password = await askPassword('New recovery codes', { body: 'The old codes stop working.', ok: 'Create codes' });
        if (!password) return;
        const r = await api('POST', '/api/me/totp/recovery-codes', { password });
        showCodes(r.recovery_codes);
      }),
      btn('Disable two-factor', async () => {
        const password = await askPassword('Disable two-factor', { body: 'Signing in will only need your password.', ok: 'Disable two-factor', danger: true });
        if (!password) return;
        await api('POST', '/api/me/totp/disable', { password });
        toast('Two-factor disabled', 'ok');
        await shell.route();
      }, 'danger')));
  } else {
    parts.push(h('p', { class: 'muted' }, 'Ask for a code from an authenticator app at every sign-in.'), btn('Set up two-factor', async () => {
      const t = await api('POST', '/api/me/totp/setup');
      const code = inp('text', '', { inputmode: 'numeric', autocomplete: 'one-time-code' });
      holder.replaceChildren(h('p', null, 'Add this key to your authenticator app, then enter the code it shows:'),
        h('code', null, t.secret), h('p', { class: 'muted' }, t.uri), field('Code', code),
        btn('Enable', async () => {
          const r = await api('POST', '/api/me/totp/enable', { code: code.value });
          toast('Two-factor enabled', 'ok');
          showCodes(r.recovery_codes);
        }, 'primary'));
    }));
  }
  parts.push(holder);
  cards.push(parts);
  if (pk.available && window.PublicKeyCredential) {
    const pname = inp('text', '', { placeholder: 'e.g. laptop' });
    cards.push([h('h2', null, 'Passkeys'), h('p', { class: 'muted' }, 'Sign in without a password; a passkey replaces the two-factor code.'),
      table(['Name', 'Algorithm', 'Added', 'Last used', ''], pk.items.map((p) => [p.name, p.alg, when(p.created_at), p.last_used_at ? when(p.last_used_at) : 'never',
        btn('Remove', async () => {
          if (!await dialog(t('Remove passkey "{name}"?', { name: p.name }), { body: 'It can no longer be used to sign in.', ok: 'Remove passkey', danger: true })) return;
          await api('DELETE', `/api/me/passkeys/${p.id}`);
          await shell.route();
        }, 'danger small')]), 'No passkeys yet.'),
      h('div', { class: 'form-row' }, field('Name', pname), h('div', { class: 'field submit' },
        btn('Add a passkey', async () => { await passkeyAdd(pname.value); toast('Passkey added', 'ok'); await shell.route(); })))]);
  }
  const name = inp('text', '', { required: true, placeholder: 'token name' });
  const secret = h('div');
  const list = h('div');
  const paintTokens = (items) => list.replaceChildren(table(['Name', 'Created', 'Last used', ''], items.map((x) => [x.name, when(x.created_at), x.last_used_at ? when(x.last_used_at) : 'never',
    btn('Revoke', async () => {
      if (!await dialog(t('Revoke token "{name}"?', { name: x.name }), { body: 'Programs that use it lose access at once.', ok: 'Revoke token', danger: true })) return;
      await api('DELETE', `/api/me/tokens/${x.id}`);
      await shell.route();
    }, 'danger small')]), 'No API tokens yet.'));
  paintTokens(tk.items);
  cards.push([h('h2', null, 'API tokens'),
    h('p', { class: 'muted' }, 'Send as "Authorization: Bearer <token>". A token has your role.'),
    h('form', { class: 'form-row', onsubmit: guard(async (e) => {
      const r = await api('POST', '/api/me/tokens', { name: name.value });
      e.target.reset();
      secret.replaceChildren(h('p', null, 'Copy this token now; it is not shown again:'), h('p', null, h('code', null, r.token), ' ', btn('Copy', () => copy(r.token), 'small')));
      toast('Token created', 'ok');
      paintTokens((await api('GET', '/api/me/tokens')).items);
    }) }, field('New token', name), h('div', { class: 'field submit' }, h('button', { type: 'submit', class: 'btn' }, 'Create token'))),
    secret, list]);
  cards.push([h('h2', null, 'Signed-in sessions'),
    table(['Started', 'Address', 'Browser', 'Expires', ''], ss.items.map((s) => [when(s.created_at), s.ip, h('span', { title: s.agent }, s.agent.slice(0, 60)), when(s.expires_at),
      s.current ? badge('this one', 'ok') : btn('Sign out', async () => {
        await api('DELETE', `/api/me/sessions/${s.id}`);
        await shell.route();
      }, 'small')])),
    ss.items.length > 1 && btn('Sign out all other sessions', async () => {
      const r = await api('POST', '/api/me/sessions/revoke-others');
      toast(t('{n} session(s) ended', { n: r.revoked }), 'ok');
      await shell.route();
    }, 'danger')]);
  return cards.map((x) => h('section', { class: 'panel' }, x));
}
