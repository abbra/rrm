// Step-by-step forms for something new, and the same steps as sections for something that exists.
import { t } from './i18n.js';
import { btn, guard, h } from './ui.js';

// Step-by-step forms: one panel at a time, blocks revealed once what they depend on has been answered.
export function revealer() {
  const blocks = [];
  return { blocks, when_: (cond, ...kids) => { const el = h('div', { class: 'reveal' }, ...kids); blocks.push([el, cond]); return el; } };
}
// steps: [{ title, ok(), body: [nodes] }]; onRefresh(cur) runs before every repaint, submit() on the last step.
export function wizard(steps, rv, { createLabel, onRefresh, submit }) {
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
export function settingsForm(steps, rv, { dirty, onRefresh, submit }) {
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
export function addPanel(label, make) {
  const body = h('section', { class: 'panel add', hidden: true });
  const open = btn(label, () => {
    body.hidden = !body.hidden;
    if (!body.hidden) body.replaceChildren(make());
  }, 'primary');
  return [open, body];
}
