// Signing in, the first administrator, and invitations.
import { t } from './i18n.js';
import { drafts, main, nav, queueLink, shell, state, userbox } from './state.js';
import { btn, closeDialog, field, guard, h, inp } from './ui.js';
import { api } from './api.js';
import { stopLive } from './live.js';

export const inviteToken = () => location.hash.match(/^#\/invite\/([\w-]+)$/)?.[1];
export const INVITE_KEY = 'rrm-invite';  // the invitation to return to after signing in; survives the trip to a single sign-on page
const badInvite = () => [h('h1', null, 'This invitation does not work'),
  h('p', null, 'It is invalid, expired or already used. Ask the person who sent it for a new one.')];
function showInvite(token) {
  sessionStorage.removeItem(INVITE_KEY);
  const box = h('div', { class: 'panel login' }, h('p', { class: 'muted' }, 'Loading…'));
  const remember = () => sessionStorage.setItem(INVITE_KEY, token);
  const paint = (invite) => {
    const user = inp('text', '', { required: true, autocomplete: 'username', maxlength: '64' });
    const pass = inp('password', '', { required: true, autocomplete: 'new-password', minlength: '8' });
    box.replaceChildren(h('h1', null, 'Create your account'),
      h('p', null, t('You are invited to the project {project} as {role}.', { project: invite.project, role: invite.role })),
      h('form', { onsubmit: guard(async () => {
        await api('POST', '/api/invite/accept', { token, username: user.value.trim(), password: pass.value });
        state.session = await api('GET', '/api/session');
        history.replaceState(null, '', '#/projects');  // the used invitation does not stay in the address bar
        shell.showApp();
      }) }, field('Username', user), field('Password', pass, 'At least 8 characters.'),
      h('button', { type: 'submit', class: 'btn primary' }, 'Create account')),
      h('p', null, h('a', { href: '#/', onclick: remember }, 'Sign in with an existing account')),
      state.session.oidc ? h('p', null, h('a', { class: 'btn', href: '/api/oidc/login', onclick: remember }, 'Sign in with single sign-on')) : '');
    user.focus();
  };
  main.replaceChildren(box);
  api('POST', '/api/invite', { token }).then(paint).catch(() => box.replaceChildren(...badInvite(),
    h('p', null, h('a', { href: '#/' }, 'Sign in with an existing account'))));
}

// The same link opened by someone who is signed in: they confirm, so a link alone never changes an account.
export async function viewInvite(q, [token]) {
  let invite;
  try {
    invite = await api('POST', '/api/invite', { token });
  } catch {
    return h('div', { class: 'panel login' }, badInvite());
  }
  return h('div', { class: 'panel login' }, h('h1', null, 'Join a project'),
    h('p', null, t('You are invited to the project {project} as {role}.', { project: invite.project, role: invite.role })),
    h('p', { class: 'muted' }, t('Signed in as {user} ({role}).', { user: state.session.username, role: state.session.role })),
    btn('Join project', async () => {
      await api('POST', '/api/invite/join', { token });
      state.session = await api('GET', '/api/session');
      history.replaceState(null, '', '#/projects');
      shell.route();
    }, 'primary'));
}

export function showAuth() {
  ++state.token;
  closeDialog();
  drafts.clear();
  state.unsaved = null;
  state.queueKey = null;
  main.removeAttribute('aria-busy');
  delete queueLink.dataset.count;
  stopLive();
  state.refresh = null;
  nav.hidden = true;
  userbox.hidden = true;
  document.getElementById('usermenu').hidePopover();
  document.getElementById('menu').hidden = true;
  const setup = state.session.setup_required;
  if (!setup && inviteToken()) return showInvite(inviteToken());
  const user = inp('text', '', { required: true, autocomplete: 'username' });
  const pass = inp('password', '', { required: true, autocomplete: setup ? 'new-password' : 'current-password' });
  const token = inp('text', '', { required: true, autocomplete: 'off', spellcheck: 'false' });
  const code = inp('text', '', { autocomplete: 'one-time-code', inputmode: 'numeric', 'aria-label': 'Authentication code' });
  const codeField = field('Authentication code', code);
  codeField.hidden = true;
  const form = h('form', {
    class: 'panel login',
    onsubmit: guard(async () => {
      if (setup) await api('POST', '/api/setup', { token: token.value.trim(), username: user.value.trim(), password: pass.value });
      else {
        const r = await api('POST', '/api/login', { username: user.value.trim(), password: pass.value, code: code.value });
        if (r.totp_required) {
          codeField.hidden = false;
          code.focus();
          return;
        }
      }
      state.session = await api('GET', '/api/session');
      shell.showApp();
    }),
  },
  h('h1', null, setup ? 'Initial setup' : 'Sign in'),
  setup && h('p', { class: 'muted' }, 'Create the first administrator. The setup token is printed in the server log.'),
  setup && field('Setup token', token),
  !setup && state.session.ldap && h('p', { class: 'muted' }, 'Directory (LDAP) accounts sign in here with their directory password.'),
  field('Username', user),
  field('Password', pass),
  codeField,
  h('button', { type: 'submit', class: 'btn primary' }, setup ? 'Create administrator' : 'Sign in'));
  main.replaceChildren(form, ...[!setup && state.session.passkeys && window.PublicKeyCredential && h('p', null, btn('Sign in with a passkey', guard(passkeyLogin))),
    !setup && state.session.oidc && h('p', null, h('a', { class: 'btn', href: '/api/oidc/login' }, 'Sign in with single sign-on'))].filter(Boolean));
  user.focus();
}

export const b64u = {
  dec: (s) => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/')), (ch) => ch.charCodeAt(0)),
  enc: (buf) => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, ''),
};

// Runs a passkey request and says why it failed; a dialog the user closed needs no message.
export async function askPasskey(ask) {
  const started = Date.now();
  try {
    return await ask();
  } catch (e) {
    const byUser = Date.now() - started > 500;  // sooner than that the browser refused without asking
    if (e.name === 'NotAllowedError' && /certificate|TLS/i.test(e.message)) throw new Error(t('The browser does not allow passkeys here because it does not trust the TLS certificate of this site.'));
    if (e.name === 'SecurityError') throw new Error(t('The browser does not allow passkeys at this address. Open rrm at its public address.'));
    if (e.name === 'InvalidStateError') throw new Error(t('This device already holds a passkey for your account. To replace it, remove the old one first.'));
    if (e.name === 'NotSupportedError') throw new Error(t('Your browser or device supports none of the passkey algorithms this server accepts.'));
    if (e.name === 'AbortError' || (e.name === 'NotAllowedError' && byUser)) e.reported = true;
    throw e;
  }
}

async function passkeyLogin() {
  const o = await api('POST', '/api/passkey/login/begin');
  const cred = await askPasskey(() => navigator.credentials.get({ publicKey: { challenge: b64u.dec(o.challenge), rpId: o.rpId, timeout: o.timeout,
    userVerification: o.userVerification, allowCredentials: [] } }));
  const r = cred.response;
  await api('POST', '/api/passkey/login/finish', { id: cred.id, clientDataJSON: b64u.enc(r.clientDataJSON),
    authenticatorData: b64u.enc(r.authenticatorData), signature: b64u.enc(r.signature) });
  state.session = await api('GET', '/api/session');
  shell.showApp();
}
