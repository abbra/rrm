// Calls to the server.
import { t } from './i18n.js';
import { shell, state } from './state.js';
import { toast } from './ui.js';

export async function api(method, path, body) {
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
    shell.showAuth();
    throw fail('Not authenticated');
  }
  if (!res.ok) {
    const msg = data?.error || `HTTP ${res.status}`;
    toast(msg, 'error');
    throw fail(msg);
  }
  return data;
}
