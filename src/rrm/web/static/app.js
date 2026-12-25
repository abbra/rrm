// Admin UI for rrm.web. Vanilla ES2020, no build step. All data is attacker-controlled:
// DOM is built only via h() (createElement / setAttribute / text nodes); no HTML string parsing.
import { LANGS, currentLang, setLang, t, tServer, translatePage } from './i18n.js';

const LIMIT = 25;
const state = { session: { authenticated: false }, refresh: null };
const drafts = new Map();
let projectSettingsChanged = null;
let projectSettingsHistoryIndex;
let restoringSettingsLocation = false;
const queueLink = document.querySelector('#nav [data-r="queue"]');
window.addEventListener('beforeunload', (e) => {
  if (drafts.size || projectSettingsChanged?.()) { e.preventDefault(); e.returnValue = true; }
});
let renderToken = 0;
let uid = 0;
const main = document.getElementById('main');
const nav = document.getElementById('nav');
const userbox = document.getElementById('userbox');

// ---------------------------------------------------------------- DOM helpers
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? '' : (k === 'placeholder' || k === 'title' || k === 'aria-label') ? t(v) : v);
  }
  const verbatim = tag === 'textarea' || tag === 'code' || tag === 'pre';  // data, never interface text
  for (const kid of kids.flat(Infinity)) if (kid != null && kid !== false) el.append(verbatim ? kid : t(kid));
  return el;
}

const safeUrl = (u) => (/^https?:\/\//i.test(u || '') ? u : null);
const link = (url, text) => {
  const u = safeUrl(url);
  return u ? h('a', { href: u, target: '_blank', rel: 'noopener noreferrer' }, text) : text;
};

function toast(msg, kind = 'info') {
  const el = h('div', { class: `toast ${kind}`, role: kind === 'error' ? 'alert' : null }, h('span', null, msg),
    h('button', { type: 'button', class: 'close', 'aria-label': 'Dismiss', onclick: () => el.remove() }, '×'));
  document.getElementById('toasts').append(el);
  setTimeout(() => el.remove(), kind === 'error' ? 9000 : 4500);
}

// Wraps an event handler: no default action, disables the pressed button while running,
// and toasts non-API errors (API errors are already toasted by api()).
const guard = (fn) => async (e) => {
  e.preventDefault();
  const btn = e.submitter || (e.currentTarget instanceof HTMLButtonElement ? e.currentTarget : null);
  const focused = btn && document.activeElement === btn;
  if (btn) btn.disabled = true;
  try {
    await fn(e);
  } catch (err) {
    if (!err.reported) toast(err.message, 'error');
  } finally {
    if (btn) btn.disabled = false;
    // a disabled button loses the focus, also while a dialog it opened is showing
    if (focused && btn.isConnected && document.activeElement === document.body) btn.focus();
  }
};

// In-app confirm/prompt on the native <dialog>: focus stays inside and Esc cancels.
// Resolves to value() of the confirmed dialog, or null when it was cancelled.
function dialog(title, { body = [], ok = 'Continue', danger = false, valid = () => true, value = () => true, alt } = {}) {
  return new Promise((resolve) => {
    let result = null;
    const finish = (v) => { result = v; box.close(); };
    const submit = h('button', { type: 'submit', class: `btn ${danger ? 'danger solid' : 'primary'}`, autofocus: !danger }, ok);
    const refresh = () => { submit.disabled = !valid(); };
    const box = h('dialog', { class: 'dialog', 'aria-labelledby': 'dialog-title', onclose: () => { box.remove(); resolve(result); } },
      h('form', { oninput: refresh, onchange: refresh, onsubmit: (e) => { e.preventDefault(); if (valid()) finish(value()); } },
        h('h2', { id: 'dialog-title' }, title),
        [body].flat().filter(Boolean).map((x) => (typeof x === 'string' ? h('p', null, x) : x)),
        h('div', { class: 'row end' },
          h('button', { type: 'button', class: 'btn', onclick: () => box.close() }, 'Cancel'),
          alt && h('button', { type: 'button', class: 'btn', onclick: () => finish(alt.value) }, alt.label),
          submit)));
    refresh();
    document.body.append(box);
    box.showModal();
    box.querySelector('input, textarea, select')?.focus();
  });
}
// One text field; resolves to the trimmed text ('' when left empty) or null when cancelled.
function askText(title, { label, value = '', help, type = 'text', attrs, required = true, body = [], valid = () => true, ...rest }) {
  const c = type === 'textarea' ? h('textarea', { rows: 4, ...attrs }, value) : inp(type, value, attrs);
  const text = () => (type === 'password' ? c.value : c.value.trim());
  return dialog(title, { ...rest, body: [body, field(label, c, help)].flat(), value: text,
    valid: () => (!required || text() !== '') && c.checkValidity() && valid(text()) });
}
const closeDialog = () => document.querySelector('dialog[open]')?.close();

const btn = (text, onclick, cls = '') => h('button', { type: 'button', class: `btn ${cls}`.trim(), onclick: guard(onclick) }, text);
const badge = (text, cls = '') => h('span', { class: `badge ${cls}`.trim() }, text);
const chips = (arr) => (arr || []).map((x) => h('span', { class: 'chip' }, document.createTextNode(x)));  // labels are data: not translated
const skippedText = (n) => (n ? t(', {n} skipped', { n }) : '');
const muted = (t) => h('span', { class: 'muted' }, t);

const STATUS_CLS = {
  pending: 'warn', approved: 'info', published: 'ok', dropped: '', failed: 'bad',
  queued: 'info', running: 'warn', done: 'ok', cancelled: '', ignored: '', rejected: 'bad',
};
const statusBadge = (s) => badge(s, STATUS_CLS[s] || '');
const KIND_NAMES = {
  review_pr: 'Review pull request', triage_issue: 'Triage issue', sync_issues: 'Sync issues', poll_project: 'Poll for new work',
  ingest_issue: 'Remember issue', comment_reply: 'Reply to comment', pr_review: 'Pull request review', issue_triage: 'Issue triage',
};
const kindName = (k) => t(KIND_NAMES[k] || k);

// The same top of page everywhere. back: [href, label]; tabs: [[href, label, current], ...]
const pageHead = (title, { desc, back, actions = [], tabs = [] } = {}) => h('header', { class: 'page-head' },
  back && h('a', { class: 'back', href: back[0] }, back[1]),
  h('div', { class: 'title' }, h('div', { class: 'grow' }, h('h1', null, title), desc && h('p', { class: 'muted' }, desc)),
    actions.some(Boolean) && h('div', { class: 'row' }, actions)),
  tabs.length > 0 && h('div', { class: 'tabs' }, tabs.map(([href, label, current]) => h('a', { href, 'aria-current': current ? 'page' : null }, label))));
// Why a list is empty, and what to do about it.
const emptyState = (title, help, action) => h('div', { class: 'empty' }, h('strong', null, title), help && h('p', { class: 'muted' }, help), action);
// A folded panel whose content is only built (and loaded) when it is first opened.
const fold = (title, make) => {
  const el = h('details', { class: 'panel fold', ontoggle: () => { if (el.open && el.children.length === 1) el.append(make()); } }, h('summary', null, title));
  return el;
};

const relativeTime = new Intl.RelativeTimeFormat(currentLang(), { style: currentLang() === 'en' ? 'narrow' : 'short' });
function when(iso) {
  if (!iso) return muted('—');
  const at = Date.parse(/[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso.replace(' ', 'T')}Z`);
  if (Number.isNaN(at)) return String(iso);
  const s = Math.round((Date.now() - at) / 1000);
  const a = Math.abs(s);
  const [n, u] = a < 60 ? [a, 'second'] : a < 3600 ? [Math.floor(a / 60), 'minute'] : a < 86400 ? [Math.floor(a / 3600), 'hour'] : [Math.floor(a / 86400), 'day'];
  return h('time', { datetime: iso, title: iso }, a < 10 ? 'just now' : relativeTime.format(s < 0 ? n : -n, u));
}

// On narrow screens each row becomes a card with the column names as labels (CSS, .stack); a header that is not
// plain text (a select-all checkbox) keeps the table scrolling sideways instead, so that control stays reachable.
function table(head, rows, empty = 'Nothing to show.') {
  if (!rows.length) return typeof empty === 'string' ? emptyState(empty) : empty;
  const stack = head.every((x) => typeof x === 'string');
  return h('div', { class: stack ? 'table-wrap stack' : 'table-wrap' }, h('table', null,
    h('thead', null, h('tr', null, head.map((x) => h('th', { scope: 'col' }, x)))),
    h('tbody', null, rows.map((r) => {
      const tr = h('tr', null, r.map((c, i) => {
        const td = h('td', stack ? { 'data-label': t(head[i]) } : null, c);
        if (stack && !td.textContent.trim() && !td.querySelector('button, a, input, select, img, svg')) td.dataset.empty = '';
        if (stack && (td.textContent.length > 26 || td.querySelector('button, input, select'))) td.dataset.wide = '';  // long text and controls take the full card width
        return td;
      }));
      if (stack) {  // short cells sit two to a line; one left without a partner takes the whole line
        let lone = null;
        for (const td of tr.children) {
          if (td.hasAttribute('data-empty')) continue;
          if (td.hasAttribute('data-wide')) { lone?.setAttribute('data-wide', ''); lone = null; } else if (lone) lone = null; else lone = td;
        }
        lone?.setAttribute('data-wide', '');
      }
      return tr;
    }))));
}

function pager(total, offset, go) {
  const end = Math.min(offset + LIMIT, total);
  return h('div', { class: 'pager' },
    h('button', { type: 'button', class: 'btn small', disabled: offset <= 0, onclick: () => go(Math.max(0, offset - LIMIT)) }, '← Prev'),
    h('span', null, total ? t('{from}–{to} of {total}', { from: offset + 1, to: end, total }) : '0 results'),
    h('button', { type: 'button', class: 'btn small', disabled: end >= total, onclick: () => go(offset + LIMIT) }, 'Next →'));
}

const sel = (opts, value, attrs) => h('select', attrs, opts.map((o) => {
  const [v, l] = Array.isArray(o) ? o : [o, o];
  return h('option', { value: v, selected: String(v) === String(value) }, l);
}));

// Form field helpers: wire label/help to the control for accessibility.
function ctlIds(ctl, help) {
  const id = ctl.id || (ctl.id = `c${++uid}`);
  let hel = null;
  if (help) {
    hel = h('small', { class: 'help', id: `${id}-h` }, help);
    ctl.setAttribute('aria-describedby', `${id}-h`);
  }
  return [id, hel];
}
const field = (label, ctl, help) => {
  const [id, hel] = ctlIds(ctl, help);
  return h('div', { class: 'field' }, h('label', { for: id }, label), ctl, hel);
};
const checkField = (label, ctl, help) => {
  const [id, hel] = ctlIds(ctl, help);
  return h('div', { class: 'field check' }, ctl, h('label', { for: id }, label), hel);
};
const inp = (type, value, extra) => h('input', { type, value: value ?? '', ...extra });
const cbox = (checked, extra) => h('input', { type: 'checkbox', checked: !!checked, ...extra });
const parseList = (s) => s.split(',').map((x) => x.trim()).filter(Boolean);
const randHex = () => [...crypto.getRandomValues(new Uint8Array(16))].map((b) => b.toString(16).padStart(2, '0')).join('');

async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast('Copied', 'ok');
  } catch {
    toast('Copy failed; select the text and copy manually', 'error');
  }
}

// ---------------------------------------------------------------- API
async function api(method, path, body) {
  const opts = { method, credentials: 'same-origin', headers: { Accept: 'application/json' } };
  if (method !== 'GET') {
    opts.headers['X-Requested-With'] = 'rrm';
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body ?? {});
  }
  let res;
  try {
    res = await fetch(path, opts);
  } catch (e) {
    toast(t('Network error: {error}', { error: e.message }), 'error');
    throw Object.assign(e, { reported: true });
  }
  let data = null;
  try { data = await res.json(); } catch { /* empty or non-JSON body */ }
  const fail = (msg) => Object.assign(new Error(msg), { reported: true });
  if (res.status === 401 && !/^\/api\/(login|setup)/.test(path)) {
    state.session = { ...state.session, authenticated: false };
    showAuth();
    throw fail('Not authenticated');
  }
  if (!res.ok) {
    const msg = data?.error || `HTTP ${res.status}`;
    toast(msg, 'error');
    throw fail(msg);
  }
  return data;
}

const searchBox = (value, submit, label = 'Search') => h('label', null, label, inp('search', value, {
  placeholder: 'text…', 'aria-label': label,
  onkeydown: (e) => { if (e.key === 'Enter') submit(e.target.value.trim()); },
}));
const qs = (o) => {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(o)) if (v !== '' && v != null) q.set(k, v);
  const s = q.toString();
  return s ? `?${s}` : '';
};
const go = (route, params) => {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params || {})) if (v) q.set(k, v);
  const s = q.toString();
  location.hash = `#/${route}${s ? `?${s}` : ''}`;
};

// ---------------------------------------------------------------- shell: auth + router
const inviteToken = () => location.hash.match(/^#\/invite\/([\w-]+)$/)?.[1];
const INVITE_KEY = 'rrm-invite';  // the invitation to return to after signing in; survives the trip to a single sign-on page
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
        showApp();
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
async function viewInvite(q, [token]) {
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
      route();
    }, 'primary'));
}

function showAuth() {
  ++renderToken;
  closeDialog();
  drafts.clear();
  projectSettingsChanged = null;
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
      showApp();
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

// Desktop notifications: only when the user turned them on, permission was granted and the tab is in the background.
const notifyOn = () => localStorage.getItem('rrm-notify') === '1' && window.Notification && Notification.permission === 'granted';
let lastPending = null;
async function notifyPending() {
  if (!notifyOn() || !document.hidden) return;
  const n = (await api('GET', '/api/dashboard')).outbox_pending;
  if (lastPending !== null && n > lastPending) {
    const note = new Notification('rrm', { body: t('{n} new result(s) waiting for approval', { n: n - lastPending }), tag: 'rrm-pending' });
    note.onclick = () => { window.focus(); location.hash = '#/queue?status=pending'; note.close(); };
  }
  lastPending = n;
}
function notifyToggle() {
  if (!window.Notification) return h('p', { class: 'muted' }, 'This browser does not support desktop notifications.');
  const box = cbox(notifyOn(), {
    onchange: guard(async () => {
      if (box.checked && Notification.permission !== 'granted' && (await Notification.requestPermission()) !== 'granted') {
        box.checked = false;
        throw new Error('Notifications are blocked for this site in the browser settings');
      }
      localStorage.setItem('rrm-notify', box.checked ? '1' : '0');
      lastPending = box.checked ? (await api('GET', '/api/dashboard')).outbox_pending : null;
    }),
  });
  return h('p', null, h('label', null, box, ' Desktop notification when new results wait for approval and this tab is in the background'));
}

// Nothing changes under an open dialog: its answer is about what is on the page.
function refreshPage() {
  if (!document.hidden && !document.querySelector('dialog[open]')) state.refresh?.().catch(() => {});
}

let live = null;
function startLive() {
  if (live || !window.EventSource) return;
  let timer = 0;
  live = new EventSource('/api/stream');
  // a burst of changes (one job touches several rows) triggers a single re-render
  // never re-render under someone who is typing or has a form control focused (e.g. editing a draft)
  const busy = () => main.contains(document.activeElement) && /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName);
  live.onmessage = () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      notifyPending().catch(() => {});
      if (state.queueKey || !busy()) refreshPage();
    }, 500);
  };
}
function stopLive() { live?.close(); live = null; }

function showApp() {
  startLive();
  document.getElementById('menu').hidden = false;
  nav.hidden = false;
  userbox.hidden = false;
  document.getElementById('who').textContent = state.session.username;
  document.getElementById('role').textContent = t(state.session.role);
  document.getElementById('avatar').textContent = [...state.session.username][0].toUpperCase();
  const admin = state.session.role === 'admin';
  nav.querySelector('[data-r="audit"]').hidden = !admin;
  nav.querySelector('[data-r="channels"]').hidden = !admin;
  nav.querySelector('[data-r="users"]').hidden = !admin;
  const invite = sessionStorage.getItem(INVITE_KEY);
  sessionStorage.removeItem(INVITE_KEY);
  if (invite) location.hash = `#/invite/${invite}`;
  else if (location.hash.length > 2) route();
  else location.hash = '#/dashboard';
}

const ROUTES = { dashboard: viewDashboard, workflow: viewWorkflow, needinfo: viewNeedinfo, queue: viewQueue, projects: viewProjects, jobs: viewJobs, job: viewJob, users: viewUsers, account: viewAccount, audit: viewAudit, channels: viewChannels, invite: viewInvite };

async function route(silent = false) {
  if (!state.session.authenticated) {
    if (!silent && (inviteToken() || !main.querySelector('form.login'))) showAuth();  // an invitation link was opened or left
    return;
  }
  closeDialog();
  if (!silent) document.getElementById('usermenu').hidePopover();
  const [path, query = ''] = location.hash.replace(/^#\/?/, '').split('?');
  const [name = 'dashboard', ...args] = path.split('/').filter(Boolean);
  const key = Object.hasOwn(ROUTES, name) ? name : 'dashboard';
  const token = ++renderToken;
  state.refresh = null;
  state.queueKey = null;
  for (const a of nav.querySelectorAll('a')) {
    if (a.dataset.r === (key === 'job' ? 'jobs' : key)) a.setAttribute('aria-current', 'page');
    else a.removeAttribute('aria-current');
  }
  if (key === 'account') document.getElementById('account').setAttribute('aria-current', 'page');
  else document.getElementById('account').removeAttribute('aria-current');
  main.setAttribute('aria-busy', 'true');
  try {
    const node = await ROUTES[key](new URLSearchParams(query), args);
    if (token !== renderToken) return;
    main.replaceChildren(node);
    const named = key === 'account' ? document.getElementById('account') : key === 'invite' ? node.querySelector('h1') : nav.querySelector(`[data-r="${key === 'job' ? 'jobs' : key}"]`);
    document.title = `${named.textContent} · RRM`;
    if (!silent) main.focus({ preventScroll: true });  // screen readers announce the new page
  } catch (e) {
    if (token === renderToken) main.replaceChildren(h('p', { class: 'error' }, t('Failed to load: {error}', { error: e.message })));
  } finally {
    if (token === renderToken) main.removeAttribute('aria-busy');
  }
}

// ---------------------------------------------------------------- needinfo
const NEEDINFO_CLS = { waiting: 'info', 'reminder queued': 'warn', reminded: 'warn', 'close proposed': 'bad', 'reminder failed': 'bad', 'close failed': 'bad', closed: '' };
const NEEDINFO_STAGES = ['waiting', 'reminder queued', 'reminded', 'close proposed', 'reminder failed', 'close failed', 'closed'];
async function viewNeedinfo(q) {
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
    await route();
  }, 'small');
  const reassign = btn('Reassign selected…', async () => {
    const items = picked(() => true);
    if (!items.length) throw new Error('Select at least one request');
    const who = await askText(t('Reassign {n} request(s)', { n: items.length }), { label: 'Ask whom instead?', help: 'Bugzilla login (e-mail).', ok: 'Reassign' });
    if (!who) return;
    const r = await api('POST', '/api/needinfo/reassign', { items, who });
    toast(`${t('{n} reassigned', { n: r.reassigned })}${skippedText(r.skipped)}${r.errors.length ? t(', {n} refused: {error}', { n: r.errors.length, error: r.errors[0] }) : ''}`, r.errors.length ? 'error' : 'ok');
    await route();
  }, 'small');
  const message = btn('Set reminder message…', async () => {
    const items = picked(() => true);
    if (!items.length) throw new Error('Select at least one request');
    const text = await askText(t('Reminder message for {n} bug(s)', { n: items.length }), { label: 'Reminder text', type: 'textarea', required: false, ok: 'Set message',
      help: '{days} is replaced by the days waited. Leave empty to use the project\'s message again.' });
    if (text === null) return;
    const r = await api('POST', '/api/needinfo/message', { items, message: text });
    toast(`${t('{n} updated', { n: r.updated })}${skippedText(r.skipped)}`, 'ok');
    await route();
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
    await route();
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
    await route();
  }, 'small');
  const remind = btn('Send reminder to selected', async () => {
    const items = picked((i) => i.stage === 'waiting');
    if (!items.length) throw new Error('Select at least one waiting request');
    const r = await api('POST', '/api/needinfo/remind', { items });
    toast(`${t('{n} reminder(s) approved for publishing', { n: r.queued })}${skippedText(r.skipped)}`, 'ok');
    await route();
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

// ---------------------------------------------------------------- workflow
const WHY_CLS = { overdue: 'bad', escalated: 'bad', 'publishing failed': 'bad', 'assigned to you': 'info' };
async function viewWorkflow() {
  const d = await api('GET', '/api/workflow');
  const stage = (st, last) => {
    const sp = st.split;
    const parts = sp ? [[sp.mine, 'yours'], [sp.unassigned, 'unassigned'], [sp.others, 'with others'], [sp.escalated, 'escalated'], [sp.overdue, 'overdue']].filter(([n]) => n) : [];
    return h('div', { class: 'stage-wrap' },
      h('a', { class: `stage s-${st.key}${st.count ? ' active' : ''}`, href: st.href },
        h('span', { class: 'lbl' }, st.label), h('span', { class: 'num' }, st.count),
        parts.length > 0 && h('span', { class: 'split' }, ...parts.map(([n, l]) => h('span', { class: `chip${l === 'overdue' || l === 'escalated' ? ' hot' : l === 'yours' ? ' mine' : ''}` }, `${n} ${t(l)}`)))),
      h('ul', { class: 'rules' }, ...st.rules.map((r) => h('li', null, tServer(r)))),
      !last && h('span', { class: 'arrow', 'aria-hidden': 'true' }, '→'));
  };
  return h('div', null, pageHead('Workflow', { desc: 'How work moves through each project, from arrival to publishing.' }),
    ...d.projects.map((p) => h('section', { class: `panel flow${p.enabled ? '' : ' off'}` },
      h('h2', null, h('a', { href: `#/projects/${p.id}` }, p.name || p.slug), !p.enabled && badge('disabled', '')),
      h('div', { class: 'pipeline' }, ...p.stages.map((st, i) => stage(st, i === p.stages.length - 1))),
      h('p', { class: 'side' },
        h('a', { href: `#/queue?status=dropped&project=${p.id}&recent=7d` }, t('{n} dropped (7 days)', { n: p.dropped })),
        p.failed.jobs > 0 && h('a', { class: 'bad', href: `#/jobs?status=failed&project=${p.id}` }, t('{n} failed jobs', { n: p.failed.jobs })),
        p.failed.outbox > 0 && h('a', { class: 'bad', href: `#/queue?status=failed&project=${p.id}` }, t('{n} failed to publish', { n: p.failed.outbox }))))),
    d.projects.length === 0 && emptyState('No projects yet.', 'Each project shows its stages here.', h('a', { href: '#/projects' }, 'Projects')));
}

// ---------------------------------------------------------------- dashboard
function needsPanel(d) {
  return h('section', { class: 'panel attention' },
    h('h2', null, `${t('Needs you')} (${d.needs_total})`),
    d.needs.length ? h('div', { class: 'needs' }, d.needs.map((n) => h('a', {
      class: 'need', href: `#/queue?status=${n.why.includes('publishing failed') ? 'failed' : 'pending'}&project=${n.project_id}&item=${n.id}`,
    }, h('span', { class: 'what' }, n.title),
    h('span', { class: 'who' }, `${n.project} · ${kindName(n.kind)}`),
    h('span', { class: 'why' }, n.why.filter((w) => w !== 'unassigned').map((w) => badge(tServer(w), WHY_CLS[w] || 'warn')), when(n.created_at)))))
      : emptyState('Nothing needs you right now.', 'New results appear here when they wait for a decision.'),
    d.needs_total > d.needs.length && h('a', { href: '#/queue' }, 'Show all in the review queue'));
}

const eventRows = (items, full) => table(
  full ? ['Received', 'Project', 'Kind', 'Action', 'Ref', 'Status', 'Reason', 'Delivery'] : ['Received', 'Project', 'Event', 'Ref', 'Status', 'Reason'],
  items.map((e) => (full
    ? [when(e.received_at), e.project_slug, e.kind, e.action, e.ref, statusBadge(e.status), e.reason, h('code', null, e.delivery_id)]
    : [when(e.received_at), e.project_slug, `${e.kind} ${e.action}`.trim(), e.ref, statusBadge(e.status), e.reason])),
  'No webhook events yet.');

const TRENDS = [['events', 'Webhook events'], ['reviews', 'Reviews'], ['triage', 'Triage results'],
  ['published', 'Published'], ['dropped', 'Dropped'], ['jobs_failed', 'Failed jobs']];

function trendChart(label, days, values) {
  const max = Math.max(1, ...values);
  const total = values.reduce((a, b) => a + b, 0);
  return h('figure', { class: 'trend' }, h('figcaption', null, `${label}: `, h('strong', null, total)),
    h('div', { class: 'bars' }, ...values.map((v, i) => {
      const bar = h('span', { class: 'bar', title: `${days[i]}: ${v}` });
      bar.style.height = `${Math.round((v / max) * 100)}%`;  // CSSOM: the CSP forbids style attributes
      return bar;
    })));
}

async function viewDashboard() {
  const overview = h('div');
  const body = h('div');
  const analytics = h('details', { class: 'panel analytics' }, h('summary', null, 'Activity & analytics'), body);
  const stat = (n, label, href, bad) => h('a', { class: `stat${bad && n > 0 ? ' attn' : ''}`, href },
    h('span', { class: 'num' }, n), h('span', { class: 'lbl' }, label));
  let dashboard;
  const paintAnalytics = async () => {
    const d = dashboard;
    const [fb, tr, pr] = await Promise.all([api('GET', '/api/stats/feedback'), api('GET', '/api/stats/trends?days=30'), api('GET', '/api/stats/process?days=30')]);
    if (dashboard !== d) return;
    const hours = (x) => (x == null ? '-' : x < 1 ? `${Math.round(x * 60)} min` : x < 48 ? `${x.toFixed(1)} h` : t('{n} d', { n: (x / 24).toFixed(1) }));
    const rate = (n, of) => (of ? pct(n / of) : '-');
    body.replaceChildren(
      h('div', { class: 'stats' },
        stat(d.projects, 'Projects', '#/projects'),
        stat(d.jobs_queued, 'Queued and running', '#/jobs?status=active'),
        stat(d.jobs_failed, 'Failed jobs', '#/jobs?status=failed', true),
        stat(d.published_7d, 'Published (7 days)', '#/queue?status=published&recent=7d')),
      h('h2', null, 'Last 30 days'),
      h('div', { class: 'trends' }, ...TRENDS.map(([k, label]) => trendChart(label, tr.days, tr.series[k]))),
      h('h2', null, 'Review process (30 days)'),
      table(['Project', 'Decided', 'Median time to decision', '90th percentile', 'Median decision to publish', 'Pending', 'Oldest pending', 'SLA breaches'],
        pr.projects.map((r) => [r.project, r.decided, hours(r.decision_p50), hours(r.decision_p90), hours(r.publish_p50), r.pending, hours(r.oldest_pending), r.sla_hours ? r.breaches : 'no SLA']), 'No results yet.'),
      h('h2', null, 'Recent webhook events'),
      eventRows(d.recent_events || [], false),
      h('h2', null, 'How results are treated'),
      table(['Project', 'Results', 'Kept', 'Edited first', 'Dropped', 'Auto', 'Pending'],
        fb.projects.map((r) => [r.project, r.total, r.approved, `${r.edited} (${rate(r.edited, r.approved + r.dropped + r.auto)})`,
          `${r.dropped} (${rate(r.dropped, r.approved + r.dropped + r.auto)})`, r.auto, r.pending]), 'No results yet.'),
      table(['Verdict / kind', 'Results', 'Kept', 'Dropped'], fb.verdicts.map((r) => [r.key, r.total, r.approved, r.dropped])));
  };
  const paint = async () => {
    const [d, flow] = await Promise.all([api('GET', '/api/dashboard'), api('GET', '/api/workflow')]);
    dashboard = d;
    if (token === renderToken) queueLink.dataset.count = d.outbox_pending;
    overview.replaceChildren(h('div', { class: 'stats' },
      stat(d.mine, 'Assigned to you', '#/queue?assignee=me'),
      stat(d.outbox_pending, 'Awaiting approval', '#/queue'),
      stat(d.outbox_failed, 'Publishing failures', '#/queue?status=failed', true)), needsPanel(flow));
    if (analytics.open) await paintAnalytics();
  };
  analytics.addEventListener('toggle', () => {
    if (analytics.open) paintAnalytics().catch((e) => body.replaceChildren(h('p', { class: 'error' }, e.message)));
  });
  const token = renderToken;
  await paint();
  if (token === renderToken) state.refresh = paint;
  return h('div', { class: 'overview' }, pageHead('Overview'), overview, analytics);
}

// ---------------------------------------------------------------- review queue
const VERDICT_CLS = { approve: 'ok', comment: 'info', request_changes: 'bad' };
const SEV_CLS = { critical: 'bad', high: 'bad', error: 'bad', medium: 'warn', warning: 'warn', low: 'info', info: 'info' };
const pct = (x) => `${Math.round(x * 100)}%`;

function canReview(item) {
  return [state.session.role, state.session.memberships?.[item.project_id]].some((r) => r === 'approver' || r === 'admin');
}

const canManageProject = (id) => state.session.role === 'admin' || state.session.memberships?.[id] === 'admin';

function verdict(item) {
  return badge(({ request_changes: 'Request changes', comment: 'Comment', approve: 'Approve' })[item.verdict] || item.verdict,
    VERDICT_CLS[item.verdict] || '');
}

async function viewQueue(q) {
  const token = renderToken;
  const status = q.get('status') || 'pending';
  const project = q.get('project') || '';
  let search = q.get('q') || '';
  const assignee = q.get('assignee') || '';
  const recent = q.get('recent') || '';
  const filters = { status, project, q: search, assignee, recent };
  let offset = +q.get('offset') || 0;
  let current = +q.get('item') || 0;
  const fetchPage = (item) => api('GET', `/api/outbox${qs({ status, project_id: project, q: search, assignee, recent, limit: LIMIT, offset, counts: 1, item })}`);
  const [projects, saved, initial] = await Promise.all([
    api('GET', '/api/projects').then((r) => r.items), api('GET', '/api/me/filters').then((r) => r.items), fetchPage(current || null),
  ]);
  if (token !== renderToken) return;
  offset = initial.offset ?? offset;
  delete initial.offset;
  const list = h('div', { class: 'queue-list' });
  const reader = h('section', { class: 'reader', 'aria-label': 'Review' });
  const pg = h('div');
  const tabs = h('div', { class: 'tabs' });
  const selected = () => [...list.querySelectorAll('input:checked')].map((e) => +e.value);
  const all = cbox(false, { 'aria-label': 'Select all on page', onchange: () => {
    list.querySelectorAll('input').forEach((c) => { c.checked = all.checked; });
    selection();
  } });
  const count = h('strong');
  const addLabels = inp('text', '', { placeholder: 'Labels, comma separated', 'aria-label': 'Labels to add to selected items' });
  const bulk = (action) => async () => {
    const ids = selected();
    if (!ids.length) throw new Error('Select at least one pending item');
    if (ids.some((id) => drafts.has(id))) throw new Error('Save selected drafts before applying a bulk action.');
    const add = parseList(addLabels.value);
    if (action === 'label' && !add.length) throw new Error('Enter labels');
    if (action === 'approve' && !await dialog(t('Approve {n} item(s)?', { n: ids.length }), { body: 'They are published as soon as they have enough approvals.', ok: 'Approve' })) return;
    if (action === 'drop' && !await dialog(t('Drop {n} item(s)?', { n: ids.length }), { body: 'Nothing is published for them.', ok: 'Drop', danger: true })) return;
    const r = await api('POST', '/api/outbox/bulk', { ids, action, add });
    toast(t('{n} of {total} updated', { n: r.updated, total: ids.length }), 'ok');
    addLabels.value = '';
    list.querySelectorAll('input').forEach((c) => { c.checked = false; });
    await reload();
  };
  const actions = h('div', { class: 'row', hidden: true }, count,
    btn('Approve selected', bulk('approve'), 'primary small'), btn('Drop selected', bulk('drop'), 'danger small'),
    addLabels, btn('Add labels', bulk('label'), 'small'));
  function selection() {
    const n = selected().length;
    const total = list.querySelectorAll('input').length;
    all.hidden = !total;
    all.checked = n > 0 && n === total;
    all.indeterminate = n > 0 && n < total;
    actions.hidden = !n;
    count.textContent = t('{n} selected', { n });
  }
  const savedBar = h('div', { class: 'row' },
    saved.length > 0 && h('label', null, 'Saved filters', sel([['', 'Choose…'], ...saved.map((f) => [f.id, f.name])], '', {
      onchange: (e) => { const f = saved.find((x) => String(x.id) === e.target.value); if (f) go('queue', { status: 'pending', project: '', q: '', ...f.filter }); },
    })),
    btn('Save this filter', async () => {
      const name = await askText('Save this filter', { label: 'Name', ok: 'Save' });
      if (!name) return;
      await api('POST', '/api/me/filters', { name, filter: filters });
      toast('Filter saved', 'ok');
      await route();
    }, 'small'),
    saved.length > 0 && sel([['', 'Delete a saved filter…'], ...saved.map((f) => [f.id, f.name])], '', {
      'aria-label': 'Delete a saved filter',
      onchange: guard(async (e) => { await api('DELETE', `/api/me/filters/${e.target.value}`); toast('Filter deleted', 'ok'); await route(); }),
    }));
  let searchTimer;
  const searchInput = inp('search', search, { placeholder: 'Search reviews…', 'aria-label': 'Search reviews…',
    oninput: () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => applySearch().catch(() => {}), 250);
    } });
  async function applySearch() {
    clearTimeout(searchTimer);
    if (token !== renderToken || search === searchInput.value.trim()) return;
    filters.q = search = searchInput.value.trim();
    offset = 0;
    locationFor(null);
    await reload();
  }
  const more = h('details', { open: !!recent || !['all', 'pending', 'failed'].includes(status) || !!assignee && !(status === 'pending' && assignee === 'me') },
    h('summary', null, 'Filters'),
    h('div', { class: 'row' },
      h('label', null, 'Status', sel(['pending', ['in_flight', 'Approved and publishing'], 'approved', 'publishing', 'published', 'dropped', 'failed', 'all'], status,
        { onchange: (e) => go('queue', { ...filters, status: e.target.value }) })),
      h('label', null, 'Assigned', sel([['', 'Anyone'], ['me', 'Me'], ['none', 'Unassigned']], assignee,
        { onchange: (e) => go('queue', { ...filters, assignee: e.target.value }) })),
      h('label', null, 'Decided or published', sel([['', 'Any time'], ['7d', 'Last 7 days']], recent,
        { onchange: (e) => go('queue', { ...filters, recent: e.target.value }) }))), savedBar);
  const updated = btn('Queue changed · Refresh', () => reload(), 'small');
  updated.hidden = true;
  const root = h('div', { class: current ? 'queue reading' : 'queue' }, h('h1', null, 'Review queue'),
    h('div', { class: 'workspace' },
      h('section', { class: 'inbox', 'aria-label': 'Review queue' },
        h('div', { class: 'queue-tools' },
          h('form', { role: 'search', onsubmit: guard(applySearch) }, searchInput),
          h('div', { class: 'row' }, all, sel([['', 'All projects'], ...projects.map((p) => [p.id, p.name || p.slug])], project,
            { class: 'project', 'aria-label': 'Project', onchange: (e) => go('queue', { ...filters, project: e.target.value }) }), more),
          actions, updated, tabs),
        list, pg, h('div', { class: 'keybar' }, 'J / K navigate · X select · Enter draft · / search')), reader));
  let page;
  let revision = 0;
  let request = 0;
  function locationFor(id) {
    if (token === renderToken) history.replaceState(null, '', `#/queue${qs({ ...filters, offset: offset || null, item: id || null })}`);
  }
  function back() {
    root.classList.remove('reading');
    locationFor(null);
    list.querySelector('.current button')?.focus();
  }
  function move(step) {
    const i = page.items.findIndex((r) => r.id === current);
    const next = page.items[i + step];
    if (next) open(next.id);
  }
  async function open(id, reveal = true, tab = '') {
    const seq = ++revision;
    current = id;
    if (reveal) {
      root.classList.add('reading');
      locationFor(id);
    }
    for (const row of list.querySelectorAll('.queue-item')) {
      const active = +row.dataset.id === id;
      row.classList.toggle('current', active);
      row.querySelector('button').setAttribute('aria-pressed', String(active));
      if (active && reveal) requestAnimationFrame(() => row.scrollIntoView({ block: 'nearest' }));
    }
    const index = page.items.findIndex((r) => r.id === id);
    if (index < 0) {
      root.classList.remove('reading');
      reader.replaceChildren(h('p', { class: 'empty' }, 'Select a review to see its details.'));
      return;
    }
    const prev = btn('‹', () => move(-1), 'small');
    const next = btn('›', () => move(1), 'small');
    prev.disabled = index === 0;
    next.disabled = index === page.items.length - 1;
    prev.setAttribute('aria-label', t('Previous review'));
    next.setAttribute('aria-label', t('Next review'));
    const controls = [btn('List', back, 'back small'), prev, next];
    reader.replaceChildren(h('p', { class: 'empty' }, 'Loading…'));
    try {
      const detail = await outboxDetail(page.items[index], controls, reload, tab);
      if (seq === revision && token === renderToken) reader.replaceChildren(detail);
    } catch (e) {
      if (seq === revision) reader.replaceChildren(btn('List', back, 'back'), h('p', { class: 'error' }, e.message), btn('Retry', () => open(id)));
    }
  }
  function paint(d, initialLoad = false) {
    const checked = new Set(selected());
    const previousScroll = list.scrollTop;
    const previousIndex = page?.items.findIndex((r) => r.id === current) ?? 0;
    page = d;
    updated.hidden = true;
    if (!search && !project && !recent) queueLink.dataset.count = d.counts.pending;
    const quick = [['Pending', 'pending', '', d.counts.pending], ['Mine', 'pending', 'me', d.counts.mine],
      ['Failed', 'failed', '', d.counts.failed], ['All', 'all', '', d.counts.total]];
    tabs.replaceChildren(...quick.map(([name, s, a, n]) => h('a', {
      href: `#/queue${qs({ ...filters, status: s, assignee: a })}`, 'aria-current': status === s && assignee === a ? 'page' : null,
    }, t(name), ` ${n}`)));
    list.replaceChildren(...d.items.map((item) => h('div', { class: 'queue-item', 'data-id': item.id },
      item.status === 'pending' && canReview(item) && cbox(checked.has(item.id), {
        value: item.id, onchange: selection, 'aria-label': t('Select {item}', { item: `${item.project_slug} #${item.target_ref}` }) }),
      h('button', { type: 'button', onclick: () => open(item.id) },
        h('span', { class: 'queue-meta' }, `${item.project_slug} · ${item.kind === 'pr_review' ? 'PR' : 'Issue'} #${item.target_ref}`, when(item.created_at)),
        h('strong', null, item.target_title || `#${item.target_ref}`),
        h('span', { class: 'queue-meta' }, item.status !== 'pending' && statusBadge(item.status), item.verdict && verdict(item),
          item.approvals && badge(t('{n}/{need} approvals', { n: item.approvals[0], need: item.approvals[1] }), 'warn'),
          h('span', { class: 'end' }, item.assignee === state.session.username ? t('Mine') : item.assignee,
            item.findings != null && [item.assignee ? ' · ' : '', h('span', { class: 'finding-count' }, `${t('Findings')} ${item.findings}`)]),
          h('span', { class: 'draft-flag', hidden: !drafts.has(item.id) }, 'Unsaved changes'))))));
    list.scrollTop = previousScroll;
    if (!d.items.length) {
      const plain = status === 'pending' && !project && !search && !assignee && !recent;
      list.append(plain ? emptyState('All caught up', 'New results appear here when they wait for a decision.')
        : emptyState('No matching reviews.', 'Nothing matches these filters.', h('a', { href: '#/queue' }, 'Reset filters')));
    }
    pg.replaceChildren();
    if (offset || d.total > LIMIT) pg.append(pager(d.total, offset, (o) => go('queue', { ...filters, offset: o })));
    selection();
    const found = d.items.some((r) => r.id === current);
    if (initialLoad && current && !found) {
      toast('That review is no longer in this view.');
      back();
    }
    const id = found ? current : d.items[Math.max(0, Math.min(previousIndex, d.items.length - 1))]?.id;
    if (!id) locationFor(null);
    open(id, !!id && root.classList.contains('reading'));
  }
  let loading = false;
  async function reload(background = false) {
    if (background && loading) return;
    const seq = ++request;
    loading = true;
    let d;
    try { d = await fetchPage(); } finally { if (seq === request) loading = false; }
    if (seq !== request || token !== renderToken) return;
    if (background && current) {
      updated.hidden = d.total === page.total && d.items.every((r, i) => {
        const old = page.items[i];
        return old?.id === r.id && old.status === r.status && old.assignee === r.assignee && old.body === r.body &&
          old.findings === r.findings && old.approvals?.[0] === r.approvals?.[0] && old.close === r.close &&
          old.labels.join('\n') === r.labels.join('\n');
      }) && Object.keys(d.counts).every((key) => d.counts[key] === page.counts[key]);
      return;
    }
    if (!d.items.length && offset) { go('queue', { ...filters, offset: Math.max(0, offset - LIMIT) }); return; }
    paint(d);
  }
  state.refresh = async () => { if (!root.inert) await reload(true); };
  state.queueKey = (e) => {
    if (token !== renderToken || root.inert || e.ctrlKey || e.metaKey || e.altKey || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName)) return;
    const box = list.querySelector('.current input');
    if (e.key === 'j' || e.key === 'k') move(e.key === 'j' ? 1 : -1);
    else if (e.key === 'x' && box) box.click();
    else if (e.key === '/') { back(); searchInput.focus(); }
    else if (e.key === 'Enter' && current && !/^(BUTTON|A|SUMMARY)$/.test(e.target.tagName)) open(current, true, 'Draft');
    else if (e.key === 'a' || e.key === 'd') actions.querySelector(e.key === 'a' ? '.primary' : '.danger').click();
    else return;
    e.preventDefault();
  };
  paint(initial, true);
  return root;
}

document.addEventListener('keydown', (e) => { if (!document.querySelector('dialog[open]')) state.queueKey?.(e); });

// Pairs each diff line with the findings that point at it (new-file side, same rule as the server's inline comments).
function annotateDiff(diff, findings) {
  const want = new Map();
  for (const f of findings) if (f.file_path && f.line) {
    const k = `${f.file_path}:${f.line}`;
    want.set(k, [...(want.get(k) || []), f]);
  }
  let path = '';
  let line = 0;
  return diff.split('\n').map((text) => {
    let hits = [];
    if (text.startsWith('+++ ')) { path = text.slice(4).trim().replace(/^b\//, ''); line = 0; }
    else if (text.startsWith('--- ') || text.startsWith('diff ')) { /* header */ }
    else if (text.startsWith('@@')) { const m = /\+(\d+)/.exec(text); line = m ? +m[1] : 0; }
    else if (path && line && !text.startsWith('-') && !text.startsWith('\\')) { hits = want.get(`${path}:${line}`) || []; line += 1; }
    return { text, hits };
  });
}

function diffView(r, findings, actions, target) {
  const cls = (l) => (l.startsWith('+++') || l.startsWith('---') || l.startsWith('diff ') ? 'meta' : l.startsWith('@@') ? 'hunk'
    : l.startsWith('+') ? 'add' : l.startsWith('-') ? 'del' : '');
  let match;
  const rows = annotateDiff(r.diff, findings).flatMap(({ text, hits }) => [h('span', { class: cls(text) }, `${text}\n`),
    ...hits.map((f) => {
      const note = h('span', { class: `note ${String(f.severity).toLowerCase()}`, tabindex: '-1' },
        `${f.severity}: ${f.message} `, actions(f));
      if (f === target) match = note;
      return note;
    })]);
  if (target && !match) toast('Location not found in the stored diff.');
  if (match) requestAnimationFrame(() => { match.focus(); match.scrollIntoView({ block: 'center' }); });
  return h('div', null, h('pre', { class: 'diff', tabindex: '0', role: 'region', 'aria-label': 'Diff' }, rows),
    r.truncated && h('p', { class: 'muted' }, 'Diff truncated.'));
}

function findingsList(findings, actions = null) {
  return findings.map((f) => h('article', { class: 'finding' },
    h('div', { class: 'row' }, badge(f.severity || '?', SEV_CLS[String(f.severity).toLowerCase()] || ''), h('strong', null, f.pattern_key)),
    f.file_path && h('code', { class: 'muted' }, `${f.file_path}${f.line ? `:${f.line}` : ''}`),
    h('div', { class: 'msg' }, f.message, f.suggestion && h('div', { class: 'sugg' }, t('Suggestion: {text}', { text: f.suggestion }))),
    actions && h('div', { class: 'row' }, actions(f))));
}

function compareView(id) {
  const box = h('div');
  const d = h('details', null, h('summary', null, 'Compare with the previous review'), box);
  let loaded = false;
  d.addEventListener('toggle', async () => {
    if (!d.open || loaded) return;
    loaded = true;
    try {
      const c = await api('GET', `/api/outbox/${id}/compare`);
      if (!c.previous) { box.replaceChildren(h('p', { class: 'muted' }, 'This is the first review of this pull request.')); return; }
      const part = (title, items) => [h('h4', null, `${t(title)} (${items.length})`), items.length ? findingsList(items) : h('p', { class: 'muted' }, 'None.')];
      box.replaceChildren(h('p', { class: 'muted' }, t('Against review #{id} ({status}, {verdict}).', { id: c.previous.id, status: t(c.previous.status), verdict: c.previous.verdict || t('no verdict') })),
        ...part('New', c.new), ...part('Resolved', c.resolved), ...part('Still open', c.persisting));
    } catch (e) {
      box.replaceChildren(h('p', { class: 'muted' }, e.message));
    }
  });
  return d;
}

function candidatesTable(cands, mark) {
  return table(['ID', 'Title', 'Similarity', 'Status', 'URL', ...(mark ? [''] : [])], cands.map((c) => [
    c.external_id, c.title, typeof c.similarity === 'number' ? c.similarity.toFixed(2) : '', c.status,
    safeUrl(c.url) ? link(c.url, c.url) : c.url, ...(mark ? [mark(c)] : []),
  ]), 'No candidate duplicates.');
}

async function outboxDetail(item, controls, reload, initialTab) {
  const id = item.id;
  const path = `/api/outbox/${id}`;
  const full = await api('GET', path);
  const review = full.kind === 'pr_review';
  const editable = canReview(full) && ['pending', 'failed'].includes(full.status);
  const d = full.detail || {};
  const draft = drafts.get(id);
  const ta = h('textarea', { rows: 12, readonly: !editable, spellcheck: 'true' });
  ta.value = draft?.body ?? full.body;
  const lab = inp('text', draft?.labels ?? full.labels.join(', '), { readonly: !editable });
  const close = full.kind === 'issue_triage' ? cbox(draft?.close ?? full.close, { disabled: !editable }) : null;
  const dirty = h('span', { class: 'muted', role: 'status' });
  const token = renderToken;

  const edits = () => {
    const e = {};
    if (ta.value !== full.body) e.body = ta.value;
    const l = parseList(lab.value);
    if (l.join('\n') !== (full.labels || []).join('\n')) e.labels = l;
    if (close && close.checked !== full.close) e.close = close.checked;
    return e;
  };
  const mark = () => {
    if (token !== renderToken) return;
    const changes = edits();
    if (Object.keys(changes).length) drafts.set(id, { ...changes, labels: changes.labels ? lab.value : undefined });
    else drafts.delete(id);
    dirty.textContent = drafts.has(id) ? t('Unsaved changes') : '';
    const flag = main.querySelector(`.queue-item[data-id="${id}"] .draft-flag`);
    discard.hidden = !drafts.has(id);
    if (flag) flag.hidden = !drafts.has(id);
  };
  for (const input of [ta, lab, close]) input?.addEventListener('input', mark);
  const save = async () => {
    const changes = edits();
    if (!Object.keys(changes).length) return;
    Object.assign(full, await api('PUT', path, changes));
    mark();
  };
  // Do not allow another decision, edit or row change while a write is in flight.
  const write = (fn) => async () => {
    const queue = root.closest('.queue');
    if (!queue || queue.inert) return;
    queue.inert = true;
    try { await fn(); } finally { queue.inert = false; }
  };
  const discard = btn('Discard local changes', async () => {
    if (!await dialog('Discard unsaved changes?', { body: 'The draft goes back to its last saved text.', ok: 'Discard changes', danger: true })) return;
    ta.value = full.body;
    lab.value = full.labels.join(', ');
    if (close) close.checked = full.close;
    mark();
  }, 'small');
  discard.hidden = !draft;
  const draftPanel = h('div', null,
    field('Body', ta, editable ? 'Markdown posted to the forge when approved.' : 'Read-only'),
    field('Labels (comma-separated)', lab),
    close && checkField('Close issue', close, 'Close the issue when published.'), discard);
  const historyPanel = h('div', null,
    h('p', null, 'Created', ' ', when(full.created_at)),
    full.decided_by && h('p', null, t('Decided by {user} ', { user: full.decided_by }), when(full.decided_at)),
    full.published_at && h('p', null, 'Published', ' ', when(full.published_at)),
    full.result && [h('h3', null, 'Result'), h('pre', null, JSON.stringify(full.result, null, 2))],
    review && compareView(id));
  const evidence = review ? 'Findings' : 'Triage';
  const tabs = h('div', { class: 'tabs' });
  const content = h('div');
  let active;
  let diff;
  const findings = d.findings || [];
  const dismissed = new Set(d.dismissed);
  async function changeFinding(f, changes) {
    const result = await api('POST', `${path}/findings`, { finding_id: f.finding_id, ...changes });
    if (ta.value === full.body && result.body_regenerated) ta.value = result.body;
    else toast('Your text was preserved. Check the draft before publishing.');
    full.body = result.body;
    if (changes.message) f.message = changes.message;
    if (changes.dismissed === true) dismissed.add(f.finding_id);
    if (changes.dismissed === false) dismissed.delete(f.finding_id);
    item.findings = findings.length - dismissed.size;
    item.body = result.body;
    const count = root.closest('.queue')?.querySelector(`.queue-item[data-id="${id}"] .finding-count`);
    if (count) count.textContent = `${t('Findings')} ${item.findings}`;
    mark();
    show(active);
  }
  function findingActions(f) {
    const off = dismissed.has(f.finding_id);
    const toggle = btn(off ? 'Restore' : 'Dismiss', write(() => changeFinding(f, { dismissed: !off })), 'small');
    toggle.setAttribute('aria-label', `${toggle.textContent} ${f.pattern_key}`);
    return [active !== 'Diff' && f.file_path && f.line && btn('View in diff', () => show('Diff', f), 'small'),
      off && badge('Dismissed', 'dismissed'), editable && toggle, editable && btn('Edit', write(async () => {
        const message = await askText('Edit finding', { label: 'Finding text', type: 'textarea', value: f.message, ok: 'Save' });
        if (message && message !== f.message) await changeFinding(f, { message });
      }), 'small')];
  }
  async function duplicate(value) {
    if (!await dialog(value ? t('Mark as duplicate of #{ref}?', { ref: value }) : 'Not a duplicate?', { body: 'This replaces the draft, the labels and the close action.', ok: 'Replace draft', danger: true })) return;
    await api('POST', `${path}/duplicate`, { duplicate_of: value });
    drafts.delete(id);
    await reload();
  }
  const names = [evidence, ...(review ? ['Diff'] : []), 'Draft', 'History'];
  for (const key of names) tabs.append(h('button', { type: 'button', onclick: () => show(key) }, key));
  async function show(name, target) {
    active = name;
    names.forEach((key, i) => tabs.children[i].setAttribute('aria-pressed', String(key === name)));
    if (review) tabs.firstChild.textContent = `${t('Findings')} ${findings.length - dismissed.size}`;
    if (name === 'Draft') content.replaceChildren(draftPanel);
    else if (name === 'History') content.replaceChildren(historyPanel);
    else if (name === 'Diff') {
      content.replaceChildren(muted('Loading…'));
      try {
        diff ??= api('GET', `${path}/diff`);
        const r = await diff;
        if (active === name) content.replaceChildren(diffView(r, findings, findingActions, target));
      } catch (e) {
        diff = null;
        if (active === name) content.replaceChildren(h('p', { class: 'error' }, e.message), btn('Retry', () => show(name)));
      }
    } else {
      content.replaceChildren(h('div', null, d.summary && h('p', { class: 'review-summary' }, d.summary),
        review ? (findings.length ? findingsList(findings, findingActions) : muted('No findings.')) : [
          d.technical_review && h('section', null, h('h3', null, 'Technical assessment'),
            h('p', { class: 'review-summary' }, d.technical_review)),
          d.reasoning && h('details', null, h('summary', null, 'Reasoning'), h('p', { class: 'review-summary' }, d.reasoning)),
          h('h3', null, 'Candidate duplicates'),
          candidatesTable(d.candidates || [], editable && ((c) => btn(full.duplicate_of === c.external_id ? 'Chosen' : 'Mark as duplicate', write(() => duplicate(c.external_id))))),
          editable && full.duplicate_of && btn('Not a duplicate', write(() => duplicate(''))),
          (d.suggested_labels || []).length > 0 && h('p', null, 'Suggested labels: ', chips(d.suggested_labels)),
        ]));
    }
  }
  const assign = async (who) => {
    if (who === null) return;
    await api('POST', `${path}/assign`, { assignee: who });
    toast(who ? 'Assigned' : 'Unassigned', 'ok');
    await reload();
  };
  const retry = full.status === 'failed';
  const approve = retry ? 'Retry' : item.approvals || close ? 'Approve' : 'Approve & publish';
  const decide = async (action) => {
    if (action === 'drop') {
      if (!await dialog(t('Drop {item}?', { item: `${full.project_slug} #${full.target_ref}` }), { body: 'Nothing is published. Unsaved changes are discarded.', ok: 'Drop', danger: true })) return;
    } else {
      if (!await dialog(`${t(approve)} ${full.project_slug} #${full.target_ref}?`, { ok: approve,
        body: [drafts.has(id) && 'Your unsaved changes are saved first.', close?.checked && 'This will close the issue when published.'] })) return;
      await save();
    }
    const result = await api('POST', `${path}/${action}`);
    drafts.delete(id);
    toast(result.status === 'pending' ? 'Vote recorded. Another approval is required.' : action === 'drop' ? 'Dropped' : 'Queued for publishing', 'ok');
    await reload();
  };
  const [back, prev, next] = controls;
  const admin = state.session.role === 'admin' || state.session.memberships?.[full.project_id] === 'admin';
  const root = h('article', { class: 'review' },
    h('div', { class: 'review-scroll' },
      h('header', null, back, h('span', { class: 'grow muted' }, `${full.project_slug} / ${kindName(full.kind)} #${full.target_ref}`), prev, next),
      h('h2', null, link(full.target_url, full.target_title || `#${full.target_ref}`)),
      h('div', { class: 'row' }, full.verdict && verdict(full), statusBadge(full.status), full.auto && badge('auto'),
        full.assignee && muted(`@${full.assignee}`), when(full.created_at), full.confidence != null && muted(t('confidence {n}', { n: pct(full.confidence) })),
        full.duplicate_of && badge(t('duplicate of #{ref}', { ref: full.duplicate_of }), 'warn'), chips(full.labels),
        h('span', { class: 'item-tools' },
          editable && full.assignee !== state.session.username && btn('Assign to me', write(() => assign(state.session.username)), 'small'),
          editable && btn('Assign to…', write(async () => assign(await askText('Assign review', { label: 'Username', value: full.assignee || '', help: 'Leave empty to unassign.', required: false, ok: 'Assign' }))), 'small'),
          admin && (review || full.kind === 'issue_triage') && btn('Re-review', async () => {
            await api('POST', `/api/projects/${full.project_id}/enqueue`, { kind: review ? 'review_pr' : 'triage_issue', ref: full.target_ref });
            toast('Review queued; the result will appear as a new item', 'ok');
          }, 'small'))),
      item.approvals && h('p', { role: 'note' }, `${t('{n} of {need} approvals', { n: (d.approvals || []).length, need: item.approvals[1] })} · ${(d.approvals || []).join(', ')}`),
      (d.unconfirmed || []).length > 0 && h('p', { class: 'injection', role: 'note' }, t('Held for review: the second model did not confirm {n} finding(s): {findings}', { n: d.unconfirmed.length, findings: d.unconfirmed.map((f) => f.message).join('; ') })),
      (d.injection || []).length > 0 && h('p', { class: 'injection', role: 'note' }, t('Held for review: the submitted text looks like it tries to steer the model ({signs}). Check the review before publishing.', { signs: d.injection.join(', ') })),
      full.error && h('pre', { class: 'error' }, full.error),
      tabs, content),
    (editable || draft) && h('footer', null,
      editable && btn('Drop', write(() => decide('drop')), 'danger'), h('span', { class: 'grow' }, dirty),
      editable && btn('Save draft', write(async () => { await save(); toast('Saved', 'ok'); await reload(); }), 'save-draft'),
      editable && btn(approve, write(() => decide(retry ? 'requeue' : 'approve')), 'primary')));
  if (draft) dirty.textContent = t('Unsaved changes');
  show(initialTab || evidence);
  return root;
}

// ---------------------------------------------------------------- projects
const FORGES = ['github', 'gitlab', 'forgejo', 'bitbucket', 'bugzilla', 'gerrit', 'azure'];
const PROVIDERS = ['heuristic', 'openai', 'anthropic', 'ollama'];
const VERDICTS = ['approve', 'comment', 'request_changes'];
const DEFAULT_POLICY = {
  review_prs: true, review_on_update: true, triage_issues: true,
  review_mode: 'context', window_days: 90, max_diff_bytes: 200000, skip_draft_prs: true,
  ignore_authors: [], ignore_labels: [],
  publish: { pr_review: 'manual', issue_triage: 'manual' },
  allowed_verdicts: [...VERDICTS], auto_publish_verdicts: ['approve'],
  duplicate_threshold: 0.85, auto_publish_min_confidence: 0.8, auto_close_min_confidence: 0.97, skip_paths: [], manual_paths: [], suggest_reviewers: 0, pr_memory: true, mail_reply_cc: [], assign_reviewers: false, cross_project_duplicates: [], suppress_after_dismissals: 0, check_linked_issues: false, require_linked_issue: false, ci_context: false, patch_hygiene: false, require_signoff: false, incremental_review: false, inline_comments: true, review_commands: true, review_guidelines: '', path_rules: '', ignore_patterns: [], min_severity: 'info', chunk_large_diffs: true, auto_publish_max_findings: null, daily_llm_calls: null, daily_llm_tokens: null, sla_hours: 0, repo_context: false, suggested_changes: false, second_model: '', lenses: [], lens_models: [], llm_prices: [], synthesis_model: '', lens_synthesis: true, lens_preflight: [], pr_label_rules: [], link_prs_to_issues: false, track_replies: false, digest: 'off', approvals_required: 1, close_approvals_required: 1, assign_to: [], escalate_to: [], escalate_after_hours: 0, repo_context_bytes: 24000, llm_price_in: 0, llm_price_out: 0, daily_llm_cost: null,
  duplicate_action: 'comment', duplicate_label: 'duplicate',
  triage_labels: true, label_vocabulary: [], ask_missing_info: false, needs_info_label: 'needs-info', needinfo_flag: false, labels_from_history: false, comment_on_non_duplicates: false, dry_run: false,
  poll_minutes: 0, sync_hours: 0, triage_statuses: [], triage_assignees: [], poll_batch: 10, stale_days: 0, stale_message: 'This issue has had no activity for {days} days. Is it still relevant?', stale_label: 'stale', needinfo_remind_days: 0, needinfo_remind_message: 'We are still waiting for the information requested above ({days} days so far).', needinfo_close_days: 0, needinfo_close_message: 'Closing as incomplete: the requested information was not provided within {days} days of the reminder.', stale_close_days: 0, stale_close_message: 'Closing this issue after {days} days without activity. Feel free to reopen it if it is still relevant.', spam_action: 'off', spam_label: 'spam', priority_rules: [],
  retention_days: null,
};
// [path, type, label, help]; type: bool | int | float | list | text | verdicts | enum:a,b,c
// A third element marks a group that only matters with pull request reviews.
const POLICY_SECTIONS = [
  ['What to process', [
    ['review_prs', 'bool', 'Review pull requests', 'Run an LLM review when a pull/merge request is opened.'],
    ['review_on_update', 'bool', 'Re-review on update', 'Review again when new commits are pushed to an already reviewed PR.'],
    ['triage_issues', 'bool', 'Triage issues', 'Check new issues for duplicates and suggest labels.'],
    ['skip_draft_prs', 'bool', 'Skip draft PRs', 'Ignore draft / work-in-progress pull requests.'],
    ['ignore_authors', 'list', 'Ignore authors', 'Comma-separated logins whose PRs/issues are never processed (e.g. dependabot).'],
    ['ignore_labels', 'list', 'Ignore labels', 'Comma-separated labels; items carrying any of them are skipped.'],
    ['skip_paths', 'list', 'Skip PRs touching only these paths', 'Comma-separated globs, e.g. docs/*, *.md. The PR is not reviewed when every changed file matches.'],
  ]],
  ['Review context', [
    ['review_mode', 'enum:context,tools,hybrid', 'Review mode', 'context: memory is put in the prompt; tools: the model queries memory itself; hybrid: both.'],
    ['window_days', 'int', 'History window (days)', 'How far back to look in project memory for context.'],
    ['max_diff_bytes', 'int', 'Max diff size (bytes)', 'Larger diffs are truncated before being sent to the LLM.'],
    ['chunk_large_diffs', 'bool', 'Chunk large diffs', 'Review diffs bigger than one prompt file by file instead of truncating them.'],
    ['incremental_review', 'bool', 'Incremental re-review', 'After a push, review only the files whose diff changed since the last review and carry over earlier findings on the others. A `/rrm review` comment always reviews everything.'],
    ['repo_context', 'bool', 'Repository context', 'Also show the model the changed files as they are at the PR head, and likely test files (REST forges only; costs extra API requests and tokens).'],
    ['repo_context_bytes', 'int', 'Repository context size (characters)', 'Upper bound for the file text added to each review.'],
    ['ci_context', 'bool', 'CI context', 'Read the PR\'s CI results (REST forges): failing checks are given to the model and listed in the review, pending ones are noted.'],
  ], true],
  ['Findings and verdicts', [
    ['review_guidelines', 'text', 'Review guidelines', 'Project rules added to the reviewer prompt (house style, what to focus on). Up to 4000 characters.'],
    ['path_rules', 'text', 'Per-path rules', 'One rule per line, glob: guideline, e.g. docs/*: only check spelling. Added to the prompt when a changed file matches.'],
    ['min_severity', 'enum:info,low,medium,high,critical', 'Minimum severity', 'Findings below this are dropped.'],
    ['ignore_patterns', 'list', 'Ignored finding patterns', 'Comma-separated pattern keys (e.g. missing-tests) that are never reported.'],
    ['suppress_after_dismissals', 'int', 'Suppress dismissed patterns after', 'Leave a finding pattern out of new reviews once admins dismissed it in this many earlier reviews (0 = never). Restoring a finding lowers the count.'],
    ['allowed_verdicts', 'verdicts', 'Allowed verdicts', 'Verdicts the bot may post; any other verdict is downgraded to "comment".'],
    ['check_linked_issues', 'bool', 'Check linked issues', 'Flag "fixes #N" issues that are already closed or look unrelated to the PR (judged from the synced issues).'],
    ['require_linked_issue', 'bool', 'Require a linked issue', 'With the check on: flag PRs that link no issue.'],
    ['patch_hygiene', 'bool', 'Patch hygiene checks', 'Add a note about over-long, empty or fixup commit subjects, trailing whitespace and conflict markers (REST forges only for commits).'],
    ['require_signoff', 'bool', 'Require Signed-off-by', 'With patch hygiene: flag commits without a Signed-off-by trailer.'],
  ], true],
  ['Review comments', [
    ['inline_comments', 'bool', 'Inline comments', 'Attach findings to the changed lines (GitHub, GitLab, Forgejo, Bitbucket). Findings outside the diff stay in the review text.'],
    ['suggested_changes', 'bool', 'Suggested changes', 'Ask for one-click ```suggestion fixes on line comments (applied by GitHub and GitLab; Forgejo shows them as code).'],
    ['pr_memory', 'bool', 'PR memory notes', 'Mention issues the PR closes ("fixes #N") and similar earlier PRs in the review.'],
    ['review_commands', 'bool', '/rrm review command', 'A comment starting with /rrm review on a PR queues a fresh review (GitHub: members and collaborators only).'],
    ['track_replies', 'bool', 'Learn from author replies', 'A comment by the pull request author that says fixed or won\'t fix updates the review memory (GitHub and Forgejo).'],
    ['mail_reply_cc', 'list', 'Mail reply Cc', 'Addresses (e.g. the mailing list) that also receive the published review of a patch received by e-mail.'],
  ], true],
  ['Reviewers and labels', [
    ['suggest_reviewers', 'int', 'Suggest reviewers (max, 0 = off)', 'Name up to this many past contributors who worked on the same topics in the review.'],
    ['assign_reviewers', 'bool', 'Request suggested reviewers', 'When a review is published, ask the suggested reviewers (see above) to review the PR. GitHub, GitLab and Forgejo only; a refusal is recorded but does not fail the publish.'],
    ['pr_label_rules', 'list', 'PR label rules', 'Comma-separated rules label:glob|glob, e.g. area/docs:docs/*, area/auth:src/auth/*. A PR touching a matching file gets the label when its review is published (GitHub, GitLab, Forgejo).'],
  ], true],
  ['Publishing', [
    ['publish.pr_review', 'enum:manual,auto', 'PR reviews', 'manual: wait in the review queue for approval; auto: publish without approval.'],
    ['publish.issue_triage', 'enum:manual,auto', 'Issue triage', 'manual: wait in the review queue for approval; auto: publish without approval.'],
    ['auto_publish_verdicts', 'verdicts', 'Auto-publish verdicts', 'With PR reviews on auto, only these verdicts publish automatically; the rest wait for approval.'],
    ['auto_publish_min_confidence', 'float', 'Auto-publish min confidence (0–1)', 'Below this model confidence an item always waits for approval.'],
    ['manual_paths', 'list', 'Always require approval for paths', 'Comma-separated globs, e.g. security/*. A PR touching any of them is never auto-published.'],
    ['auto_close_min_confidence', 'float', 'Auto-close min confidence (0–1)', 'Duplicates that would also be closed need at least this confidence to publish automatically.'],
    ['digest', 'enum:off,daily,weekly', 'Digest', 'A summary of the queue, decisions, SLA breaches and LLM use, sent to channels subscribed to the digest event.'],
    ['approvals_required', 'int', 'Approvals required', 'Distinct approvers needed before a pending result is published (1-5). Editing the result clears the approvals given so far.'],
    ['close_approvals_required', 'int', 'Approvals to close an issue', 'The same for results that close an issue. Above 1, closing is never automatic.'],
    ['assign_to', 'list', 'Assign new results to', 'Usernames, one per line. Each new pending result goes to the one with the fewest pending items.'],
    ['escalate_to', 'list', 'Escalate to', 'Usernames, one per line. A result still pending after the time below goes to one of them (an escalated notification is raised).'],
    ['escalate_after_hours', 'int', 'Escalate after (hours)', '0: never.'],
    ['link_prs_to_issues', 'bool', 'Link related PRs on issues', 'A triaged issue gets a note naming reviewed pull requests that say they fix it or whose wording is close to it.'],
    ['sla_hours', 'int', 'Decision SLA (hours)', 'A result still pending after this long raises an sla_breach notification, once. 0: off.'],
    ['daily_llm_calls', 'optint', 'Daily LLM calls', 'Calls per UTC day; then reviews and triage wait until midnight. Blank: unlimited.'],
    ['daily_llm_cost', 'optmoney', 'Daily LLM spend limit', 'Checked before each call, from the prices above. Blank: unlimited.'],
    ['daily_llm_tokens', 'optint', 'Daily LLM tokens', 'Input plus output tokens per UTC day (as reported by the provider; checked before each call). Blank: unlimited.'],
    ['auto_publish_max_findings', 'optint', 'Auto-publish max findings', 'PR reviews with more findings than this wait for approval. Empty: no limit.'],
    ['dry_run', 'bool', 'Dry run', 'Never post to the forge, even when approved or on auto.'],
  ]],
  ['Issue triage', [
    ['duplicate_threshold', 'float', 'Duplicate threshold (0–1)', 'Minimum similarity for an existing issue to count as a duplicate.'],
    ['duplicate_action', 'enum:comment,comment_label,comment_close', 'Duplicate action', 'comment: reply only; comment_label: also add the duplicate label; comment_close: also close the issue.'],
    ['duplicate_label', 'text', 'Duplicate label', 'Label added when the action includes labelling.'],
    ['triage_labels', 'bool', 'Apply suggested labels', 'Apply topic labels suggested by triage.'],
    ['label_vocabulary', 'list', 'Label vocabulary', 'Comma-separated labels the model may suggest (e.g. bug, feature, docs). Empty: any.'],
    ['ask_missing_info', 'bool', 'Ask for missing information', 'Bug reports lacking version, steps or logs get a comment asking for them.'],
    ['needs_info_label', 'text', 'Needs-info label', 'Label added with that comment (empty for none).'],
    ['cross_project_duplicates', 'list', 'Also look for duplicates in projects', 'Project slugs whose issues count as candidates; matches appear as slug#N. Comma separated.'],
    ['labels_from_history', 'bool', 'Label from author history', "When the issue text matches no topic, label it with the author's top topics from contributor memory."],
    ['comment_on_non_duplicates', 'bool', 'Comment on non-duplicates', 'Also post a triage comment when no duplicate was found.'],
  ]],
  ['Polling and sync', [
    ['poll_minutes', 'int', 'Poll the forge every (minutes)', 'Each poll queues new issues for triage; the results wait in the review queue. Without the Bugzilla filters below, the first poll only records what is already open. Set 0 to rely on webhooks or manual jobs.'],
    ['triage_statuses', 'list', 'Bugzilla statuses to triage', 'Comma-separated, e.g. NEW, UNCONFIRMED. Empty: every open bug. Setting this or the owners below also triages the matching bugs that already exist.'],
    ['triage_assignees', 'list', 'Bugzilla owners that count as unassigned', 'Comma-separated logins, e.g. samba-qa@samba.org (the default owner of new bugs). Empty: any assignee.'],
    ['poll_batch', 'int', 'Triage at most per poll', 'Bounds model cost: a poll or "Poll now" queues this many issues; the rest wait for the next one.'],
    ['sync_hours', 'int', 'Auto-sync issues every (hours)', 'Refresh duplicate detection memory without creating triage results. 0: manual sync only.'],
  ]],
  ['Stale issues', [
    ['stale_days', 'int', 'Nudge after (days)', 'Open synced issues idle this long get a reminder in the review queue (checked hourly). 0 disables.'],
    ['stale_message', 'text', 'Reminder text', '{days} is replaced by the idle period.'],
    ['stale_close_days', 'int', 'Propose closing after (days)', 'Open issues idle this long are proposed for closing (only issues that were nudged; needs the nudge on). 0 disables.'],
    ['stale_close_message', 'text', 'Closing message', 'Posted when closing; {days} is replaced.'],
    ['spam_action', 'enum:off,label,close', 'Spam handling', 'Issues that look like spam (spam words, mostly links) get a queue item that labels, or labels and closes, them without a comment; never auto-published.'],
    ['spam_label', 'text', 'Spam label', 'Label for suspected spam.'],
    ['priority_rules', 'list', 'Priority rules', 'Comma-separated rules label:keyword|keyword, e.g. priority-high:crash|data loss, priority-low:typo. The first rule whose keyword appears in a new issue labels it.'],
    ['stale_label', 'text', 'Stale label', 'Added with the reminder; blank for none.'],
  ]],
  ['Retention', [
    ['retention_days', 'optint', 'Keep finished data (days)', 'Finished jobs, published/dropped queue items, events and deliveries older than this are deleted. Blank: server default; 0: keep forever.'],
  ]],
];
const getp = (o, path) => path.split('.').reduce((x, k) => x?.[k], o);
const setp = (o, path, v) => {
  const ks = path.split('.');
  const last = ks.pop();
  ks.reduce((x, k) => (x[k] ??= {}), o)[last] = v;
};

// Model options: shown on the Model step of the project editor instead of in a policy section.
const MODEL_FIELDS = [
  ['second_model', 'line', 'Second-opinion model', 'Name of another model on the same provider. Each PR is reviewed twice; only findings both reviews report in the same file and category are kept, the verdict is the milder one, and a disagreement holds the item for manual review. Doubles LLM cost.'],
  ['lenses', 'list', 'Review lenses', 'Comma-separated: correctness, security, tests, api-compat, performance, maintainability, or the name of a skill installed on the server (--skills-dir). Each reviews the PR from its angle (one model run per lens, several at a time) and the results are merged. Empty: one general review.'],
  ['lens_models', 'lines', 'Lens models', 'One per line, lens: model. That lens runs on the named model (same provider and key as the project) instead of the project\'s; the lens must be in the list above.'],
  ['synthesis_model', 'line', 'Merge and summary model', 'Model for the merge and summary calls; empty: the project\'s model.'],
  ['lens_synthesis', 'bool', 'Merge and summarise lens results', 'With lenses: the model groups findings that describe the same defect and writes the summary and the order (two more calls). It cannot add, change or drop findings.'],
  ['lens_preflight', 'lines', 'Lens preflight scripts', 'One per line, skill: script [args]. The script of that skill runs before the lens reviews and its output is given to the model as fact. Slow scripts hold the review back.'],
  ['llm_price_in', 'money', 'Price per million input tokens', 'In your own currency unit; 0 = unpriced. Used to show spend and to enforce the daily cost limit.'],
  ['llm_price_out', 'money', 'Price per million output tokens', 'Same unit as the input price.'],
  ['llm_prices', 'lines', 'Prices of other models', 'One per line, model: input output (per million tokens). For lens, merge and second-opinion models that cost differently from the two prices above.'],
];

// "Start from a preset" and "Save as preset" for the Model step. c holds the provider/model/baseUrl controls.
function presetBar(presets, c, editor) {
  const pick = sel([['', presets.length ? 'Start from a preset…' : 'No presets saved yet'], ...presets.map((p) => [p.name, p.name])], '');
  const note = h('p', { class: 'help' });
  pick.addEventListener('change', () => {
    const p = presets.find((x) => x.name === pick.value);
    note.textContent = p ? `${p.description ? `${p.description} ` : ''}${t('Fills the fields below; change anything before saving.')}` : '';
    if (!p) return;
    const changed = (el) => el.dispatchEvent(new Event('change', { bubbles: true }));
    c.provider.value = p.llm.provider; c.model.value = p.llm.model;
    editor.set(p.policy);
    changed(c.provider); changed(c.model);
    c.baseUrl.value = p.llm.base_url;  // last: changing the provider drops a locked address
    c.baseUrl.readOnly = state.session.role !== 'admin' && !!p.llm.base_url;
    changed(c.baseUrl);
  });
  const name = inp('text', '', { placeholder: 'Preset name', maxlength: 60 });
  const save = btn('Save as preset', async () => {
    if (!name.value.trim()) throw new Error('Name the preset first');
    const pol = editor.read();
    const saved = await api('POST', '/api/presets', { name: name.value.trim(), description: '', llm: { provider: c.provider.value, model: c.model.value.trim(), base_url: c.baseUrl.value.trim() },
      policy: Object.fromEntries(MODEL_FIELDS.map(([k]) => [k, pol[k]])) });
    const i = presets.findIndex((x) => x.id === saved.id);
    if (i >= 0) presets[i] = saved; else { presets.push(saved); pick.append(h('option', { value: saved.name }, saved.name)); }
    toast(t('Preset {name} saved (the API key is not part of it)', { name: saved.name }), 'ok');
  }, 'small');
  return h('div', { class: 'preset-bar' }, field('Preset', pick), note,
    h('div', { class: 'row' }, name, save));
}

// Bugzilla needinfo options: shown on their own wizard step instead of in a policy section.
const NEEDINFO_FIELDS = [
  ['needinfo_flag', 'bool', 'Bugzilla needinfo flag', 'Bugzilla only: also request the missing information through a needinfo flag on the reporter, so it shows in their dashboard. Bugzilla clears it when they comment.'],
  ['needinfo_remind_days', 'int', 'Needinfo reminder after (days)', 'Bugzilla: a reporter who has not answered the needinfo request after this many days gets a reminder in the review queue (checked hourly). Needs the needinfo flag. 0 disables.'],
  ['needinfo_remind_message', 'text', 'Reminder text', '{days} is replaced by the days since the request.'],
  ['needinfo_close_days', 'int', 'Needinfo close after (days)', 'Bugzilla: propose closing as INCOMPLETE this many days after the reminder was published, if still unanswered. 0 disables.'],
  ['needinfo_close_message', 'text', 'Needinfo closing message', '{days} is replaced by the days since the reminder.'],
];

function policyEditor(policy) {
  const readers = [];
  const writers = {}; // path -> (value) => void, to fill a control from a preset
  const num = (el, label, int) => {
    const n = int ? parseInt(el.value, 10) : parseFloat(el.value);
    if (Number.isNaN(n)) throw new Error(t('{field}: enter a number', { field: t(label) }));
    return n;
  };
  const make = ([path, type, label, help]) => {
    const v = getp(policy, path);
    if (type === 'bool') {
      const c = cbox(v);
      readers.push([path, () => c.checked]);
      writers[path] = (x) => { c.checked = !!x; };
      return checkField(label, c, help);
    }
    if (type === 'verdicts') {
      const boxes = VERDICTS.map((x) => [x, cbox((v || []).includes(x))]);
      readers.push([path, () => boxes.filter(([, c]) => c.checked).map(([x]) => x)]);
      return h('fieldset', null, h('legend', null, label),
        h('div', { class: 'inline-checks' }, boxes.map(([x, c]) => checkField(x, c))), h('small', { class: 'help' }, help));
    }
    let c;
    if (type.startsWith('enum:')) {
      c = sel(type.slice(5).split(','), v);
      readers.push([path, () => c.value]);
      writers[path] = (x) => { c.value = x; };
    } else if (type === 'int' || type === 'float') {
      const int = type === 'int';
      c = inp('number', v, int ? { min: 0, step: 1 } : { min: 0, max: 1, step: 0.01 });
      readers.push([path, () => num(c, label, int)]);
      writers[path] = (x) => { c.value = x; };
    } else if (type === 'optint') {
      c = inp('number', v ?? '', { min: 0, step: 1, placeholder: 'server default' });
      readers.push([path, () => (c.value.trim() === '' ? null : num(c, label, true))]);
      writers[path] = (x) => { c.value = x ?? ''; };
    } else if (type === 'money') {
      c = inp('number', v, { min: 0, step: 0.01 });
      readers.push([path, () => num(c, label, false)]);
      writers[path] = (x) => { c.value = x; };
    } else if (type === 'optmoney') {
      c = inp('number', v ?? '', { min: 0, step: 0.01, placeholder: 'unlimited' });
      readers.push([path, () => (c.value.trim() === '' ? null : num(c, label, false))]);
      writers[path] = (x) => { c.value = x ?? ''; };
    } else if (type === 'text') {
      c = h('textarea', { rows: 5, maxlength: 4000 }, v || '');
      readers.push([path, () => c.value.trim()]);
      writers[path] = (x) => { c.value = x || ''; };
    } else if (type === 'lines') {
      c = h('textarea', { rows: 3, class: 'mono', spellcheck: 'false' }, (v || []).join('\n'));
      readers.push([path, () => c.value.split('\n').map((x) => x.trim()).filter(Boolean)]);
      writers[path] = (x) => { c.value = (x || []).join('\n'); };
    } else if (type === 'list') {
      c = inp('text', (v || []).join(', '));
      readers.push([path, () => parseList(c.value)]);
      writers[path] = (x) => { c.value = (x || []).join(', '); };
    } else {
      c = inp('text', v);
      readers.push([path, () => c.value.trim()]);
      writers[path] = (x) => { c.value = x || ''; };
    }
    return field(label, c, help);
  };
  const node = h('div');
  const prOnly = [];
  const bzOnly = [];
  let schedule;
  for (const [title, fields, prs] of POLICY_SECTIONS) {
    const controls = fields.map((spec) => {
      const field = make(spec);
      if (['review_prs', 'review_on_update', 'skip_draft_prs', 'publish.pr_review', 'auto_publish_verdicts',
        'skip_paths', 'manual_paths', 'link_prs_to_issues'].includes(spec[0])) prOnly.push(field);
      return field;
    });
    const group = h('details', { class: 'policy-section' }, h('summary', null, title), h('div', { class: 'fields' }, controls));
    if (title === 'Polling and sync') bzOnly.push(controls[1], controls[2]);
    if (prs) prOnly.push(group);
    if (title === 'Polling and sync') schedule = group;
    else node.append(group);
  }
  const needinfo = h('div', { class: 'fields' }, NEEDINFO_FIELDS.map(make));
  const model = h('div', { class: 'fields' }, MODEL_FIELDS.map(make));
  const read = () => {
    const out = structuredClone(policy);
    for (const [path, fn] of readers) setp(out, path, fn());
    return out;
  };
  const set = (values) => { for (const [k, x] of Object.entries(values)) writers[k]?.(x); };
  return { node, needinfo, model, read, set, schedule, prOnly, bzOnly };
}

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

async function viewProjects(q, args) {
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
  const blank = { id: null, name: '', description: '', llm: { provider: 'heuristic', model: '', base_url: '' }, policy: {} };
  const editForm = (p) => {
    const pe = policyEditor({ ...DEFAULT_POLICY, ...p.policy });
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

const HOWTO = {
  github: ['Repository → Settings → Webhooks → Add webhook.', 'Payload URL: the URL above. Content type: application/json.', 'Secret: the webhook secret above.', 'Events: "Let me select individual events" → Pull requests and Issues.'],
  forgejo: ['Repository → Settings → Webhooks → Add webhook → Forgejo.', 'Target URL: the URL above. POST content type: application/json.', 'Secret: the webhook secret above.', 'Trigger on: custom events → Pull request and Issues.'],
  bitbucket: ['Repository → Repository settings → Webhooks → Add webhook.', 'URL: the URL above.', 'Secret: the webhook secret above (Bitbucket signs with X-Hub-Signature).', 'Triggers: Pull request (created, updated, merged, declined) and Issue (created, updated).'],
  bugzilla: ['Optional: Bugzilla has no built-in webhooks. Use Source → Polling and sync instead, or ask a server administrator to forward bug.create and bug.modify to the URL above.', 'Send the webhook secret in X-Webhook-Token. This is not your Bugzilla API key.'],
  gerrit: ['Install the Gerrit webhooks plugin and add a remote for this project (projects/All-Projects/webhooks.config or the project webhooks.config).', 'URL: the URL above.', 'The plugin cannot sign requests: let a reverse proxy add the header X-Webhook-Token with the webhook secret above.', 'Events: patchset-created, change-merged, change-abandoned, comment-added. Token field: user:HTTP-password. Host: the Gerrit base URL.'],
  azure: ['Project settings → Service hooks → Create subscription → Web Hooks.', 'URL: the URL above. Basic authentication password: the webhook secret above (any user name).', 'Events: Pull request created, Pull request updated and Pull request commented on. Repository must be set to this one.', 'Token field: a personal access token (Code read & write). Host: https://dev.azure.com/<organisation>. Repository: project/repository.'],
  gitlab: ['Project → Settings → Webhooks → Add new webhook.', 'URL: the URL above (GitLab always sends JSON).', 'Secret token: the webhook secret above.', 'Triggers: Merge request events and Issues events.'],
};

// Step-by-step forms: one panel at a time, blocks revealed once what they depend on has been answered.
function revealer() {
  const blocks = [];
  return { blocks, when_: (cond, ...kids) => { const el = h('div', { class: 'reveal' }, ...kids); blocks.push([el, cond]); return el; } };
}
// steps: [{ title, ok(), body: [nodes] }]; onRefresh(cur) runs before every repaint, submit() on the last step.
function wizard(steps, rv, { createLabel, onRefresh, submit }) {
  let cur = 0;
  let reached = 0;
  const panels = steps.map((s) => h('section', { class: 'wizard-step', hidden: true }, h('h2', null, s.title), ...s.body));
  const nav = h('ol', { class: 'stepper' });
  // A step with skip() true is left out of the stepper and passed over by Back/Next (its answers do not apply).
  const live = () => steps.map((s, i) => i).filter((i) => !steps[i].skip?.());
  const after = () => live().find((i) => i > cur);
  const before = () => live().filter((i) => i < cur).pop();
  const back = btn('Back', () => show(before()));
  const next = h('button', { type: 'submit', class: 'btn primary' });
  const refresh = () => {
    onRefresh?.(cur);
    for (const [el, cond] of rv.blocks) el.hidden = !cond();
    const last = after() === undefined;
    next.textContent = t(last ? createLabel : 'Next');
    next.disabled = !steps[cur].ok();
    back.hidden = before() === undefined;
    nav.replaceChildren(...live().map((i) => h('li', { class: i === cur ? 'current' : i <= reached ? 'done' : '' },
      i <= reached && i !== cur ? h('a', { href: '#', onclick: (e) => { e.preventDefault(); show(i); } }, steps[i].title) : h('span', null, steps[i].title))));
  };
  const show = (i) => {
    cur = i;
    reached = Math.max(reached, i);
    panels.forEach((p, k) => { p.hidden = k !== i; });
    refresh();
  };
  const form = h('form', { class: 'wizard', onsubmit: guard(async () => {
    if (after() !== undefined) { show(after()); return; }
    await submit();
  }) }, nav, ...panels, h('div', { class: 'row' }, back, next));
  form.addEventListener('input', refresh);
  form.addEventListener('change', refresh);
  show(0);
  return form;
}

// Editing something that exists: the same steps as sections that can be opened in any order, with one Save that stays visible.
function settingsForm(steps, rv, { dirty, onRefresh, submit }) {
  let cur = 0;
  const panels = steps.map((s) => h('section', { class: 'wizard-step panel', hidden: true }, h('h2', null, s.title), ...s.body));
  const links = steps.map((s, i) => h('li', null, h('button', { type: 'button', onclick: () => { cur = i; refresh(); } }, s.title)));
  const status = h('span', { class: 'grow', role: 'status' });
  const save = h('button', { type: 'submit', class: 'btn primary' }, 'Save');
  const refresh = () => {
    onRefresh();
    for (const [el, cond] of rv.blocks) el.hidden = !cond();
    if (steps[cur].skip?.()) cur = 0;
    const bad = steps.find((s) => !s.skip?.() && !s.ok());
    steps.forEach((s, i) => {
      panels[i].hidden = i !== cur;
      links[i].hidden = !!s.skip?.();
      links[i].firstChild.setAttribute('aria-current', String(i === cur));
    });
    save.disabled = !!bad;
    const changed = dirty();
    status.textContent = bad ? `${t('Needs attention:')} ${t(bad.title)}` : changed ? t('Unsaved changes') : t('No unsaved changes');
    status.className = `grow ${bad ? 'bad' : changed ? 'changed' : 'muted'}`;
  };
  const form = h('form', { class: 'settings', onsubmit: guard(submit) },
    h('nav', { 'aria-label': 'Settings sections' }, h('ul', { class: 'sections' }, links)),
    h('div', null, ...panels, h('div', { class: 'savebar' }, status, save)));
  form.addEventListener('input', refresh);
  form.addEventListener('change', refresh);
  // the browser cannot point at an invalid field in a hidden section, and would refuse to save without a word
  form.addEventListener('invalid', (e) => {
    e.target.closest('details')?.setAttribute('open', '');
    if (form.querySelector('.wizard-step:not([hidden]) :invalid')) return;
    cur = panels.findIndex((x) => x.contains(e.target));
    refresh();
  }, true);
  refresh();
  return form;
}

// "Add" button for the page header and the panel it opens: the wizard inside only appears when asked for.
function addPanel(label, make) {
  const body = h('section', { class: 'panel add', hidden: true });
  const open = btn(label, () => {
    body.hidden = !body.hidden;
    if (!body.hidden) body.replaceChildren(make());
  }, 'primary');
  return [open, body];
}

// Bugzilla uses a product, not a repository. Keep the key next to its server, also for split trackers.
function forgeFields({ forge, host, token, repo, useApp }, project, tracker = false) {
  const saved = tracker ? project?.tracker : project;
  const bugzilla = () => forge.value === 'bugzilla';
  const node = h('div');
  const status = h('small', { role: 'status', class: 'help' });
  const product = h('div');
  const manual = () => field('Bugzilla product', repo, 'Enter the exact product name, including spaces, or load the list above. Not a project slug or bug number.');
  const placeholders = [host.placeholder, token.placeholder, repo.placeholder];
  let revision = 0;
  function reset() {
    revision++;
    status.textContent = '';
    if (bugzilla() && !product.contains(repo)) product.replaceChildren(manual());
  }
  host.addEventListener('input', reset);
  token.addEventListener('input', reset);
  const load = btn('Test connection & load products', async () => {
    if (!safeUrl(host.value.trim())) {
      status.textContent = t('Enter the full server URL, starting with https://.');
      host.focus();
      return;
    }
    const request = ++revision;
    status.textContent = t('Connecting…');
    try {
      const { products } = await api('POST', '/api/bugzilla/products', {
        host: host.value.trim(), token: token.value.trim(), project_id: project?.id, tracker,
      });
      if (request !== revision) return;
      if (!products.length) {
        status.textContent = t('Connected, but no products are visible. Check the account permissions.');
        return;
      }
      const current = repo.value.trim();
      const choice = sel([['', 'Choose a product…'], ...products], current);
      const sync = () => { repo.value = choice.value; };
      choice.addEventListener('input', sync);
      choice.addEventListener('change', sync);
      status.textContent = t('Connected · {n} products', { n: products.length });
      product.replaceChildren(field('Bugzilla product', choice, current && !choice.value
        ? t('“{name}” was not found. Choose a product before saving.', { name: current }) : 'Only bugs in this product are included.'));
      choice.dispatchEvent(new Event('input', { bubbles: true }));
      choice.focus();
    } catch (err) {
      if (request === revision) status.textContent = err.message;
    }
  });
  const render = () => {
    reset();
    if (bugzilla()) {
      host.placeholder = 'https://bugzilla.example.org';
      token.placeholder = t(saved?.has_token && saved.forge === 'bugzilla' ? 'Saved for the original server' : 'Paste a Bugzilla API key');
      repo.placeholder = 'Samba 4.1 and newer';
      node.replaceChildren(
        field('Bugzilla server URL', host, 'Include https:// and any installation directory. Leave off /rest, /rest.cgi and bug links.'),
        field('Bugzilla API key', token, 'Create one in Bugzilla → Preferences → API Keys. Public products may work without a key. Leave blank to keep a saved key on the same server.'),
        h('div', { class: 'row' }, load, status), product);
    } else {
      [host.placeholder, token.placeholder, repo.placeholder] = placeholders;
      const key = field(saved?.has_token ? 'Forge token (set)' : 'Forge token', token,
        saved?.has_token ? 'Leave blank to keep the key on the same server.' : 'Needed for private projects and publishing.');
      node.replaceChildren(field('Repository', repo, 'Use owner/name or group/project.'),
        ...((tracker || forge.value !== 'github' || host.value) ? [field('Host', host, 'Leave blank for the public host.')] : []));
      node.append(key);
    }
  };
  forge.addEventListener('change', () => {
    if (useApp) useApp.checked = false;
    token.value = host.value = repo.value = '';
    render();
  });
  render();
  const valid = () => repo.value.trim() && (!bugzilla() || safeUrl(host.value.trim()));
  return { node, bugzilla, valid };
}

// The project's home is where its issues live. Its pull requests are there too unless they are on another forge
// (for example issues on Codeberg, pull requests on GitHub). Stored as: forge/repo/token = pull requests, tracker = home.
function prPlace(project, home, useApp, when_) {
  const split = !!project?.tracker;
  const c = {
    mode: sel([['home', 'In the same place as the project'], ['other', 'On another forge']], split ? 'other' : 'home'),
    forge: sel(FORGES.filter((f) => f !== 'bugzilla'), split ? project.forge : 'github'),
    repo: inp('text', split ? project.repo : '', { placeholder: 'owner/name or group/project', autocomplete: 'off' }),
    host: inp('text', split ? project.host : '', { placeholder: 'git.example.org' }),
    token: inp('password', '', { autocomplete: 'new-password', placeholder: split && project.has_token ? 'token set — leave empty to keep' : 'forge access token' }),
  };
  const fields = forgeFields({ ...c, useApp }, split ? project : null);
  const other = () => c.mode.value === 'other';
  const forge = () => (other() ? c.forge.value : home.forge.value);
  const possible = () => other() || home.forge.value !== 'bugzilla';
  const app = () => useApp.checked && forge() === 'github';
  const node = h('div', null,
    field('Pull requests are', c.mode, 'Choose "On another forge" when the project is hosted in one place but contributions arrive in another, for example issues on Codeberg and pull requests on GitHub.'),
    when_(() => !possible(), h('p', { class: 'help' }, 'Bugzilla has no pull requests, so none will be reviewed. Choose another forge to review pull requests from there.')),
    when_(other, field('Forge', c.forge), fields.node),
    when_(() => forge() === 'github' && possible(), checkField('Use a GitHub App instead of a token', useApp)));
  // The slot stored as the project's own forge, and the tracker that holds the home when pull requests live elsewhere.
  const stored = (homeToken) => {
    const own = other() ? { forge: c.forge.value, repo: c.repo.value.trim(), host: c.host.value.trim(), token: c.token.value.trim() }
      : { forge: home.forge.value, repo: home.repo.value.trim(), host: home.host.value.trim(), token: homeToken };
    return { own, tracker: other() ? { forge: home.forge.value, repo: home.repo.value.trim(), host: home.host.value.trim(), token: homeToken } : null };
  };
  return { c, node, other, forge, possible, app, valid: () => !other() || fields.valid(), stored };
}

// A new project is set up step by step: each step shows only what its earlier answers make relevant.
function projectWizard(teams, presets) {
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
    appKey: h('textarea', { rows: 4, class: 'mono', autocomplete: 'off', spellcheck: 'false', placeholder: '-----BEGIN RSA PRIVATE KEY-----' }),
    reviewPrs: cbox(true), triage: cbox(true),
    askInfo: cbox(true), needinfo: cbox(true),
    remindDays: inp('number', '7', { min: '0', max: '3650' }), closeDays: inp('number', '7', { min: '0', max: '3650' }),
    mode: sel([['manual', 'A person approves every result'], ['auto', 'Publish confident results automatically']], 'manual'),
    minConf: inp('number', '0.9', { min: '0', max: '1', step: '0.05' }),
    assign: inp('text', '', { placeholder: 'ann, bob' }),
    approvals: inp('number', '1', { min: '1', max: '5' }),
    closeApprovals: inp('number', '1', { min: '1', max: '5' }),
    escalateTo: inp('text', '', { placeholder: 'eve' }), escalateAfter: inp('number', '0', { min: '0' }),
    staleDays: inp('number', '0', { min: '0' }), staleCloseDays: inp('number', '0', { min: '0' }),
    sla: inp('number', '0', { min: '0' }),
    provider: sel(PROVIDERS, 'heuristic'),
    model: inp('text', ''),
    baseUrl: inp('text', '', { placeholder: 'provider default' }),
    apiKey: inp('password', '', { autocomplete: 'new-password', placeholder: 'API key (if required)' }),
    team: sel([['', 'No team'], ...teams.map((t) => [t.id, t.name])], ''),
  };
  const lensOpts = policyEditor({ ...DEFAULT_POLICY });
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
      policy: { ...DEFAULT_POLICY, ...Object.fromEntries(MODEL_FIELDS.map(([k]) => [k, lensOpts.read()[k]])), review_prs: c.reviewPrs.checked && prs.possible(), triage_issues: c.triage.checked,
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

async function viewProject(id, page) {
  const token = renderToken;
  if (id === 'new') {
    const teams = (await api('GET', '/api/teams')).items;
    const presets = (await api('GET', '/api/presets')).items;
    return projectWizard(teams, presets);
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
  const policy = policyEditor({ ...DEFAULT_POLICY, ...p.policy });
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
      placeholder: p.github_app ? 'key set — leave empty to keep' : '-----BEGIN RSA PRIVATE KEY-----' }),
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
      if (token === renderToken) {
        projectSettingsChanged = null;
        toast('Project saved', 'ok');
        await route();
      }
    },
  });
  initial = values();
  if (token === renderToken) {
    projectSettingsChanged = () => values() !== initial;
    projectSettingsHistoryIndex = window.navigation?.currentEntry?.index;
  }
  return h('div', null, head, form);
}

function importButton(label, onload) {
  const file = h('input', { type: 'file', accept: 'application/json,.json', hidden: true, onchange: guard(async () => {
    const f = file.files[0];
    file.value = '';
    if (!f) return;
    let doc;
    try { doc = JSON.parse(await f.text()); } catch { toast('Not a valid JSON file', 'error'); return; }
    await onload(doc);
  }) });
  return h('span', null, btn(label, () => file.click()), file);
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
        await route();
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
      await route();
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
    await route();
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
          await route();
        }, 'danger small'))]), emptyState('No teams.', 'Add one to give several people the same role on a group of projects.')),
    editor);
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

// ---------------------------------------------------------------- jobs & events
async function viewJob(q, [id]) {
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


async function viewJobs(q) {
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
    await route();
  }, 'small');

  const content = tab === 'jobs'
    ? table(['ID', 'Project', 'Kind', 'Ref', 'Status', 'Attempts', 'Error', 'Created', 'Finished', ...(manage ? [''] : [])], d.items.map((j) => [
      h('a', { href: `#/job/${j.id}` }, `#${j.id}`), j.project_slug, kindName(j.kind), j.ref, statusBadge(j.status), j.attempts,
      h('span', { title: j.error }, (j.error || '').slice(0, 80)), when(j.created_at), when(j.finished_at),
      ...(manage ? [canManageProject(j.project_id) && h('span', null,
        (j.status === 'failed' || j.status === 'cancelled') && btn('Retry', async () => {
          await api('POST', `/api/jobs/${j.id}/retry`);
          toast(t('Job #{id} requeued', { id: j.id }), 'ok');
          await route();
        }, 'small'),
        j.status === 'queued' && btn(j.priority > 0 ? 'Normal' : 'Run next', async () => {
          await api('POST', `/api/jobs/${j.id}/priority`, { priority: j.priority > 0 ? 0 : 10 });
          await route();
        }, 'small'),
        j.status === 'queued' && btn('Run now', async () => {
          await api('POST', `/api/jobs/${j.id}/run`);
          toast(t('Job #{id} started', { id: j.id }), 'ok');
          await route();
        }, 'small'),
        j.status === 'queued' && btn('Cancel', async () => {
          await api('POST', `/api/jobs/${j.id}/cancel`);
          toast(t('Job #{id} cancelled', { id: j.id }), 'ok');
          await route();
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
        await route();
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
  if (tab !== 'deliveries') state.refresh = () => route(true);  // deliveries have a selection that a re-render would lose
  return root;
}

// ---------------------------------------------------------------- users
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
      await route();
    },
  });
}

async function viewAccount() {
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

async function viewUsers(q, [page]) {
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
        await route();
      }) }),
      when(u.created_at),
      btn('Delete', async () => {
        if (!await dialog(t('Delete user "{name}"?', { name: u.username }), { body: 'They are signed out and can no longer use rrm.', ok: 'Delete user', danger: true })) return;
        await api('DELETE', `/api/users/${u.id}`);
        toast('User deleted', 'ok');
        await route();
      }, 'small danger'),
    ])));
}

const b64u = {
  dec: (s) => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/')), (ch) => ch.charCodeAt(0)),
  enc: (buf) => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, ''),
};

async function passkeyLogin() {
  const o = await api('POST', '/api/passkey/login/begin');
  const cred = await navigator.credentials.get({ publicKey: { challenge: b64u.dec(o.challenge), rpId: o.rpId, timeout: o.timeout,
    userVerification: o.userVerification, allowCredentials: [] } });
  const r = cred.response;
  await api('POST', '/api/passkey/login/finish', { id: cred.id, clientDataJSON: b64u.enc(r.clientDataJSON),
    authenticatorData: b64u.enc(r.authenticatorData), signature: b64u.enc(r.signature) });
  state.session = await api('GET', '/api/session');
  showApp();
}

async function passkeyAdd(name) {
  const o = await api('POST', '/api/me/passkeys/begin');
  const cred = await navigator.credentials.create({ publicKey: { ...o, challenge: b64u.dec(o.challenge),
    user: { ...o.user, id: b64u.dec(o.user.id) }, excludeCredentials: o.excludeCredentials.map((e) => ({ ...e, id: b64u.dec(e.id) })) } });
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
        await route();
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
      table(['Name', 'Added', 'Last used', ''], pk.items.map((p) => [p.name, when(p.created_at), p.last_used_at ? when(p.last_used_at) : 'never',
        btn('Remove', async () => {
          if (!await dialog(t('Remove passkey "{name}"?', { name: p.name }), { body: 'It can no longer be used to sign in.', ok: 'Remove passkey', danger: true })) return;
          await api('DELETE', `/api/me/passkeys/${p.id}`);
          await route();
        }, 'danger small')]), 'No passkeys yet.'),
      h('div', { class: 'form-row' }, field('Name', pname), h('div', { class: 'field submit' },
        btn('Add a passkey', async () => { await passkeyAdd(pname.value); toast('Passkey added', 'ok'); await route(); })))]);
  }
  const name = inp('text', '', { required: true, placeholder: 'token name' });
  const secret = h('div');
  const list = h('div');
  const paintTokens = (items) => list.replaceChildren(table(['Name', 'Created', 'Last used', ''], items.map((x) => [x.name, when(x.created_at), x.last_used_at ? when(x.last_used_at) : 'never',
    btn('Revoke', async () => {
      if (!await dialog(t('Revoke token "{name}"?', { name: x.name }), { body: 'Programs that use it lose access at once.', ok: 'Revoke token', danger: true })) return;
      await api('DELETE', `/api/me/tokens/${x.id}`);
      await route();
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
        await route();
      }, 'small')])),
    ss.items.length > 1 && btn('Sign out all other sessions', async () => {
      const r = await api('POST', '/api/me/sessions/revoke-others');
      toast(t('{n} session(s) ended', { n: r.revoked }), 'ok');
      await route();
    }, 'danger')]);
  return cards.map((x) => h('section', { class: 'panel' }, x));
}

// ---------------------------------------------------------------- notification channels
async function viewChannels(q, [page]) {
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
          await route();
        }, 'small'), ' ',
        btn('Delete', async () => {
          if (!await dialog(t('Delete channel "{name}"?', { name: c.name }), { body: 'It gets no further notifications.', ok: 'Delete channel', danger: true })) return;
          await api('DELETE', `/api/channels/${c.id}`);
          await route();
        }, 'small danger'))] : []),
    ]), emptyState('No channels yet.', 'Send results and failures to Slack, e-mail, Jira, Linear or your own webhook.')));
}

const KIND_INFO = {
  slack: { about: 'Posts a message to a Slack channel.', target: 'Incoming-webhook URL', place: 'https://hooks.slack.com/services/…', help: 'Create one under Slack → Apps → Incoming Webhooks.' },
  email: { about: 'Sends an e-mail. The server needs RRM_SMTP_HOST (and optionally _PORT, _FROM, _USER, _PASSWORD, _SECURITY) set.', target: 'Address(es)', place: 'ops@example.org, lead@example.org', help: 'Comma separated.' },
  webhook: { about: 'Sends signed JSON to any URL, for your own tooling.', target: 'URL', place: 'https://example.org/rrm-hook', help: 'Each POST carries X-RRM-Signature: sha256=<hmac of the body>.',
    secret: 'Signing secret', secretHelp: 'At least 16 characters; the receiver uses it to verify the signature.', gen: true },
  jira: { about: 'Opens a Jira task per event.', target: 'Project URL', place: 'https://example.atlassian.net/KEY', help: 'The site followed by the project key.',
    secret: 'Email and API token', secretHelp: 'Written as email:api-token (Jira Cloud basic auth).' },
  linear: { about: 'Opens a Linear issue per event.', target: 'Team id', place: 'team id', help: 'The id of the team that receives the issues.',
    secret: 'API key', secretHelp: 'A personal Linear API key.' },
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
  const needsSecret = () => !!info().secret;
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
      secretLabel.textContent = t(i.secret || '');
      secretHelp.textContent = t(i.secretHelp || '');
      if (!nameTouched) name.value = `${kind.value} · ${proj.value ? projects.find((p) => String(p.id) === proj.value)?.slug : t('all projects')}`;
    },
    submit: async () => {
      await api('POST', '/api/channels', {
        name: name.value.trim(), kind: kind.value, target: target.value, secret: needsSecret() ? secret.value : '',
        project_id: proj.value ? +proj.value : null, events: events.filter(([, cb]) => cb.checked).map(([e]) => e),
      });
      toast('Channel added', 'ok');
      await route();
    },
  });
}

// ---------------------------------------------------------------- audit
async function viewAudit(q, [page]) {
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
        await route();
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

// ---------------------------------------------------------------- boot
document.getElementById('logout').addEventListener('click', guard(async () => {
  if ((projectSettingsChanged?.() || drafts.size) && !await dialog('Sign out?', { ok: 'Sign out', danger: true,
    body: [projectSettingsChanged?.() && 'Unsaved project settings are discarded.', drafts.size > 0 && 'Unsaved drafts are discarded.'] })) return;
  await api('POST', '/api/logout');
  stopLive();
  state.session = { authenticated: false, setup_required: false };
  location.hash = '';
  showAuth();
}));
// theme: auto follows the OS; remembered in this browser
const THEMES = [['auto', 'Same as system'], ['light', 'Light'], ['dark', 'Dark']];
function applyTheme(theme) {
  if (theme === 'auto') document.documentElement.removeAttribute('data-theme');
  else document.documentElement.dataset.theme = theme;
}
const savedTheme = localStorage.getItem('rrm-theme');
const theme = THEMES.some(([key]) => key === savedTheme) ? savedTheme : 'auto';
applyTheme(theme);
// the language is kept in the browser too and applied on reload
document.getElementById('account').after(
  field('Theme', sel(THEMES, theme, { id: 'theme', onchange: (e) => { localStorage.setItem('rrm-theme', e.target.value); applyTheme(e.target.value); } })),
  field('Language', sel(Object.entries(LANGS), currentLang(), { id: 'lang', onchange: (e) => setLang(e.target.value) })));
translatePage();

// mobile menu: the button is only visible on narrow screens (CSS); links close it
const menuBtn = document.getElementById('menu');
menuBtn.addEventListener('click', () => {
  const open = nav.classList.toggle('open');
  menuBtn.setAttribute('aria-expanded', String(open));
});
nav.addEventListener('click', (e) => {
  if (e.target.closest('a')) { nav.classList.remove('open'); menuBtn.setAttribute('aria-expanded', 'false'); }
});

document.addEventListener('click', (e) => {
  const a = e.target.closest('a[href^="#/"]');
  if (e.defaultPrevented || e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey ||
      !a || (a.target && a.target !== '_self') || a.hasAttribute('download') ||
      a.hash === location.hash || !projectSettingsChanged?.()) return;
  if (!confirm(t('Discard unsaved project settings?'))) e.preventDefault();
  else projectSettingsChanged = null;
});
window.addEventListener('hashchange', (e) => {
  if (restoringSettingsLocation) { restoringSettingsLocation = false; return; }
  if (projectSettingsChanged?.() && !confirm(t('Discard unsaved project settings?'))) {
    const delta = projectSettingsHistoryIndex - window.navigation?.currentEntry?.index;
    if (Number.isInteger(delta) && delta !== 0) {
      restoringSettingsLocation = true;
      history.go(delta);
    } else {
      // shortcut: browsers without navigation entry indices lose forward history; use indices when supported.
      history.pushState(null, '', e.oldURL);
    }
    return;
  }
  projectSettingsChanged = null;
  route();
});
document.addEventListener('visibilitychange', refreshPage);
setInterval(() => { if (!state.queueKey || live?.readyState !== 1) refreshPage(); }, 15000);

(async () => {
  try {
    state.session = await api('GET', '/api/session');
  } catch (e) {
    main.replaceChildren(h('p', { class: 'error' }, t('Cannot reach the server: {error}', { error: e.message })));
    return;
  }
  if (state.session.authenticated && !state.session.setup_required) showApp();
  else showAuth();
})();
