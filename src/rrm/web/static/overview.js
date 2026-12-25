// Overview and workflow.
import { t, tServer } from './i18n.js';
import { queueLink, state } from './state.js';
import { badge, emptyState, eventRows, h, kindName, pageHead, pct, table, when } from './ui.js';
import { api } from './api.js';

const WHY_CLS = { overdue: 'bad', escalated: 'bad', 'publishing failed': 'bad', 'assigned to you': 'info' };
export async function viewWorkflow() {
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

export async function viewDashboard() {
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
    if (token === state.token) queueLink.dataset.count = d.outbox_pending;
    overview.replaceChildren(h('div', { class: 'stats' },
      stat(d.mine, 'Assigned to you', '#/queue?assignee=me'),
      stat(d.outbox_pending, 'Awaiting approval', '#/queue'),
      stat(d.outbox_failed, 'Publishing failures', '#/queue?status=failed', true)), needsPanel(flow));
    if (analytics.open) await paintAnalytics();
  };
  analytics.addEventListener('toggle', () => {
    if (analytics.open) paintAnalytics().catch((e) => body.replaceChildren(h('p', { class: 'error' }, e.message)));
  });
  const token = state.token;
  await paint();
  if (token === state.token) state.refresh = paint;
  return h('div', { class: 'overview' }, pageHead('Overview'), overview, analytics);
}
