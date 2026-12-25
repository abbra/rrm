// DOM helpers and the parts every page is built from. All data is attacker-controlled:
// DOM is built only via h() (createElement / setAttribute / text nodes); no HTML string parsing.
import { currentLang, t } from './i18n.js';
import { LIMIT } from './state.js';

let uid = 0;

export function h(tag, attrs, ...kids) {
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

export const safeUrl = (u) => (/^https?:\/\//i.test(u || '') ? u : null);
export const link = (url, text) => {
  const u = safeUrl(url);
  return u ? h('a', { href: u, target: '_blank', rel: 'noopener noreferrer' }, text) : text;
};

export function toast(msg, kind = 'info') {
  const el = h('div', { class: `toast ${kind}`, role: kind === 'error' ? 'alert' : null }, h('span', null, msg),
    h('button', { type: 'button', class: 'close', 'aria-label': 'Dismiss', onclick: () => el.remove() }, '×'));
  document.getElementById('toasts').append(el);
  setTimeout(() => el.remove(), kind === 'error' ? 9000 : 4500);
}

// Wraps an event handler: no default action, disables the pressed button while running,
// and toasts non-API errors (API errors are already toasted by api()).
export const guard = (fn) => async (e) => {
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
export function dialog(title, { body = [], ok = 'Continue', danger = false, valid = () => true, value = () => true, alt } = {}) {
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
export function askText(title, { label, value = '', help, type = 'text', attrs, required = true, body = [], valid = () => true, ...rest }) {
  const c = type === 'textarea' ? h('textarea', { rows: 4, ...attrs }, value) : inp(type, value, attrs);
  const text = () => (type === 'password' ? c.value : c.value.trim());
  return dialog(title, { ...rest, body: [body, field(label, c, help)].flat(), value: text,
    valid: () => (!required || text() !== '') && c.checkValidity() && valid(text()) });
}
export const closeDialog = () => document.querySelector('dialog[open]')?.close();

export const btn = (text, onclick, cls = '') => h('button', { type: 'button', class: `btn ${cls}`.trim(), onclick: guard(onclick) }, text);
export const badge = (text, cls = '') => h('span', { class: `badge ${cls}`.trim() }, text);
export const chips = (arr) => (arr || []).map((x) => h('span', { class: 'chip' }, document.createTextNode(x)));  // labels are data: not translated
export const skippedText = (n) => (n ? t(', {n} skipped', { n }) : '');
export const muted = (t) => h('span', { class: 'muted' }, t);

const STATUS_CLS = {
  pending: 'warn', approved: 'info', published: 'ok', dropped: '', failed: 'bad',
  queued: 'info', running: 'warn', done: 'ok', cancelled: '', ignored: '', rejected: 'bad',
};
export const statusBadge = (s) => badge(s, STATUS_CLS[s] || '');
const KIND_NAMES = {
  review_pr: 'Review pull request', triage_issue: 'Triage issue', sync_issues: 'Sync issues', poll_project: 'Poll for new work',
  ingest_issue: 'Remember issue', comment_reply: 'Reply to comment', pr_review: 'Pull request review', issue_triage: 'Issue triage',
};
export const kindName = (k) => t(KIND_NAMES[k] || k);

// The same top of page everywhere. back: [href, label]; tabs: [[href, label, current], ...]
export const pageHead = (title, { desc, back, actions = [], tabs = [] } = {}) => h('header', { class: 'page-head' },
  back && h('a', { class: 'back', href: back[0] }, back[1]),
  h('div', { class: 'title' }, h('div', { class: 'grow' }, h('h1', null, title), desc && h('p', { class: 'muted' }, desc)),
    actions.some(Boolean) && h('div', { class: 'row' }, actions)),
  tabs.length > 0 && h('div', { class: 'tabs' }, tabs.map(([href, label, current]) => h('a', { href, 'aria-current': current ? 'page' : null }, label))));
// Why a list is empty, and what to do about it.
export const emptyState = (title, help, action) => h('div', { class: 'empty' }, h('strong', null, title), help && h('p', { class: 'muted' }, help), action);
// A folded panel whose content is only built (and loaded) when it is first opened.
export const fold = (title, make) => {
  const el = h('details', { class: 'panel fold', ontoggle: () => { if (el.open && el.children.length === 1) el.append(make()); } }, h('summary', null, title));
  return el;
};

const relativeTime = new Intl.RelativeTimeFormat(currentLang(), { style: currentLang() === 'en' ? 'narrow' : 'short' });
export function when(iso) {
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
export function table(head, rows, empty = 'Nothing to show.') {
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

export function pager(total, offset, go) {
  const end = Math.min(offset + LIMIT, total);
  return h('div', { class: 'pager' },
    h('button', { type: 'button', class: 'btn small', disabled: offset <= 0, onclick: () => go(Math.max(0, offset - LIMIT)) }, '← Prev'),
    h('span', null, total ? t('{from}–{to} of {total}', { from: offset + 1, to: end, total }) : '0 results'),
    h('button', { type: 'button', class: 'btn small', disabled: end >= total, onclick: () => go(offset + LIMIT) }, 'Next →'));
}

export const sel = (opts, value, attrs) => h('select', attrs, opts.map((o) => {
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
export const field = (label, ctl, help) => {
  const [id, hel] = ctlIds(ctl, help);
  return h('div', { class: 'field' }, h('label', { for: id }, label), ctl, hel);
};
export const checkField = (label, ctl, help) => {
  const [id, hel] = ctlIds(ctl, help);
  return h('div', { class: 'field check' }, ctl, h('label', { for: id }, label), hel);
};
export const inp = (type, value, extra) => h('input', { type, value: value ?? '', ...extra });
export const cbox = (checked, extra) => h('input', { type: 'checkbox', checked: !!checked, ...extra });
export const parseList = (s) => s.split(',').map((x) => x.trim()).filter(Boolean);
export const randHex = () => [...crypto.getRandomValues(new Uint8Array(16))].map((b) => b.toString(16).padStart(2, '0')).join('');

export async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast('Copied', 'ok');
  } catch {
    toast('Copy failed; select the text and copy manually', 'error');
  }
}

export const searchBox = (value, submit, label = 'Search') => h('label', null, label, inp('search', value, {
  placeholder: 'text…', 'aria-label': label,
  onkeydown: (e) => { if (e.key === 'Enter') submit(e.target.value.trim()); },
}));
export const qs = (o) => {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(o)) if (v !== '' && v != null) q.set(k, v);
  const s = q.toString();
  return s ? `?${s}` : '';
};
export const go = (route, params) => {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params || {})) if (v) q.set(k, v);
  const s = q.toString();
  location.hash = `#/${route}${s ? `?${s}` : ''}`;
};

export const eventRows = (items, full) => table(
  full ? ['Received', 'Project', 'Kind', 'Action', 'Ref', 'Status', 'Reason', 'Delivery'] : ['Received', 'Project', 'Event', 'Ref', 'Status', 'Reason'],
  items.map((e) => (full
    ? [when(e.received_at), e.project_slug, e.kind, e.action, e.ref, statusBadge(e.status), e.reason, h('code', null, e.delivery_id)]
    : [when(e.received_at), e.project_slug, `${e.kind} ${e.action}`.trim(), e.ref, statusBadge(e.status), e.reason])),
  'No webhook events yet.');

export const VERDICT_CLS = { approve: 'ok', comment: 'info', request_changes: 'bad' };
export const pct = (x) => `${Math.round(x * 100)}%`;

export function importButton(label, onload) {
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
