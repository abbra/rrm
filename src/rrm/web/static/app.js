// Admin UI for rrm.web: the frame around the pages, and which page an address shows. Vanilla ES2020, no build step.
import { currentLang, LANGS, setLang, t, translatePage } from './i18n.js';
import { drafts, main, nav, shell, state, userbox } from './state.js';
import { closeDialog, dialog, field, guard, h, sel } from './ui.js';
import { api } from './api.js';
import { viewAccount } from './account.js';
import { viewAudit } from './audit.js';
import { INVITE_KEY, inviteToken, showAuth, viewInvite } from './auth.js';
import { viewChannels } from './channels.js';
import { viewJob, viewJobs } from './jobs.js';
import { live, refreshPage, startLive, stopLive } from './live.js';
import { viewNeedinfo } from './needinfo.js';
import { viewDashboard, viewWorkflow } from './overview.js';
import { viewProjects } from './projects.js';
import { viewQueue } from './queue.js';
import { viewUsers } from './users.js';

let restoringSettingsLocation = false;
window.addEventListener('beforeunload', (e) => {
  if (drafts.size || state.unsaved?.()) { e.preventDefault(); e.returnValue = true; }
});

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
  const token = ++state.token;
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
    if (token !== state.token) return;
    main.replaceChildren(node);
    const named = key === 'account' ? document.getElementById('account') : key === 'invite' ? node.querySelector('h1') : nav.querySelector(`[data-r="${key === 'job' ? 'jobs' : key}"]`);
    document.title = `${named.textContent} · RRM`;
    if (!silent) main.focus({ preventScroll: true });  // screen readers announce the new page
  } catch (e) {
    if (token === state.token) main.replaceChildren(h('p', { class: 'error' }, t('Failed to load: {error}', { error: e.message })));
  } finally {
    if (token === state.token) main.removeAttribute('aria-busy');
  }
}

Object.assign(shell, { showApp, showAuth, route });

document.getElementById('logout').addEventListener('click', guard(async () => {
  if ((state.unsaved?.() || drafts.size) && !await dialog('Sign out?', { ok: 'Sign out', danger: true,
    body: [state.unsaved?.() && 'Unsaved project settings are discarded.', drafts.size > 0 && 'Unsaved drafts are discarded.'] })) return;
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
      a.hash === location.hash || !state.unsaved?.()) return;
  if (!confirm(t('Discard unsaved project settings?'))) e.preventDefault();
  else state.unsaved = null;
});
window.addEventListener('hashchange', (e) => {
  if (restoringSettingsLocation) { restoringSettingsLocation = false; return; }
  if (state.unsaved?.() && !confirm(t('Discard unsaved project settings?'))) {
    const delta = state.unsavedAt - window.navigation?.currentEntry?.index;
    if (Number.isInteger(delta) && delta !== 0) {
      restoringSettingsLocation = true;
      history.go(delta);
    } else {
      // shortcut: browsers without navigation entry indices lose forward history; use indices when supported.
      history.pushState(null, '', e.oldURL);
    }
    return;
  }
  state.unsaved = null;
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
