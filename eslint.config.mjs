// Finds what a missing import or a typo leaves behind. The page has no build step, so nothing else would before a user does.
const browser = ['Event', 'EventSource', 'HTMLButtonElement', 'Notification', 'URLSearchParams', 'atob', 'btoa', 'clearTimeout', 'confirm', 'crypto', 'document',
  'fetch', 'history', 'localStorage', 'location', 'navigator', 'requestAnimationFrame', 'sessionStorage', 'setInterval', 'setTimeout', 'structuredClone', 'window'];

export default [{
  languageOptions: { ecmaVersion: 2022, sourceType: 'module', globals: Object.fromEntries(browser.map((name) => [name, 'readonly'])) },
  rules: { 'no-undef': 'error', 'no-unused-vars': 'error' },
}];
