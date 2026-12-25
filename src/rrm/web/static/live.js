// Pages that keep themselves up to date, and desktop notifications.
import { t } from './i18n.js';
import { main, state } from './state.js';
import { cbox, guard, h } from './ui.js';
import { api } from './api.js';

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
export function notifyToggle() {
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
export function refreshPage() {
  if (!document.hidden && !document.querySelector('dialog[open]')) state.refresh?.().catch(() => {});
}

export let live = null;
export function startLive() {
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
export function stopLive() { live?.close(); live = null; }
