// The fields that say where a project lives.
import { t } from './i18n.js';
import { btn, checkField, field, h, inp, safeUrl, sel } from './ui.js';
import { api } from './api.js';
import { FORGES } from './policy.js';

export const HOWTO = {
  github: ['Repository → Settings → Webhooks → Add webhook.', 'Payload URL: the URL above. Content type: application/json.', 'Secret: the webhook secret above.', 'Events: "Let me select individual events" → Pull requests and Issues.'],
  forgejo: ['Repository → Settings → Webhooks → Add webhook → Forgejo.', 'Target URL: the URL above. POST content type: application/json.', 'Secret: the webhook secret above.', 'Trigger on: custom events → Pull request and Issues.'],
  bitbucket: ['Repository → Repository settings → Webhooks → Add webhook.', 'URL: the URL above.', 'Secret: the webhook secret above (Bitbucket signs with X-Hub-Signature).', 'Triggers: Pull request (created, updated, merged, declined) and Issue (created, updated).'],
  bugzilla: ['Optional: Bugzilla has no built-in webhooks. Use Source → Polling and sync instead, or ask a server administrator to forward bug.create and bug.modify to the URL above.', 'Send the webhook secret in X-Webhook-Token. This is not your Bugzilla API key.'],
  gerrit: ['Install the Gerrit webhooks plugin and add a remote for this project (projects/All-Projects/webhooks.config or the project webhooks.config).', 'URL: the URL above.', 'The plugin cannot sign requests: let a reverse proxy add the header X-Webhook-Token with the webhook secret above.', 'Events: patchset-created, change-merged, change-abandoned, comment-added. Token field: user:HTTP-password. Host: the Gerrit base URL.'],
  azure: ['Project settings → Service hooks → Create subscription → Web Hooks.', 'URL: the URL above. Basic authentication password: the webhook secret above (any user name).', 'Events: Pull request created, Pull request updated and Pull request commented on. Repository must be set to this one.', 'Token field: a personal access token (Code read & write). Host: https://dev.azure.com/<organisation>. Repository: project/repository.'],
  gitlab: ['Project → Settings → Webhooks → Add new webhook.', 'URL: the URL above (GitLab always sends JSON).', 'Secret token: the webhook secret above.', 'Triggers: Merge request events and Issues events.'],
};

// Bugzilla uses a product, not a repository. Keep the key next to its server, also for split trackers.
export function forgeFields({ forge, host, token, repo, useApp }, project, tracker = false) {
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
export function prPlace(project, home, useApp, when_) {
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
