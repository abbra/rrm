// UI translations. Strings are looked up by their English text, so an untranslated string simply stays English.
// To add a language: add a catalogue below and its name to LANGS. Dynamic sentences (built with template
// strings, server error messages) are not translated.
const CATALOGS = {
  de: {
    'Dashboard': 'Übersicht', 'Review queue': 'Prüfwarteschlange', 'Projects': 'Projekte', 'Jobs & events': 'Aufträge & Ereignisse',
    'Notifications': 'Benachrichtigungen', 'Users': 'Benutzer', 'Audit log': 'Protokoll', 'Logout': 'Abmelden', 'Menu': 'Menü',
    'Skip to content': 'Zum Inhalt springen', 'Loading…': 'Lädt…', 'Colour theme': 'Farbschema',
    'Account': 'Konto', 'Actions': 'Aktionen', 'Add channel': 'Kanal hinzufügen', 'Add user': 'Benutzer hinzufügen',
    'Change your password': 'Passwort ändern', 'How results are treated': 'Umgang mit Ergebnissen', 'Last 30 days': 'Letzte 30 Tage',
    'Recent webhook events': 'Letzte Webhook-Ereignisse', 'Security': 'Sicherheit', 'API tokens': 'API-Token',
    'Candidate duplicates': 'Mögliche Duplikate', 'Contributors': 'Mitwirkende', 'Review': 'Prüfung', 'Triage': 'Triage',
    'Result': 'Ergebnis', 'Error': 'Fehler', 'Log': 'Log', 'Payload': 'Nutzlast', 'Project roles': 'Projektrollen',
    'Signed-in sessions': 'Angemeldete Sitzungen',
    'Webhook events': 'Webhook-Ereignisse', 'Reviews': 'Prüfungen', 'Triage results': 'Triage-Ergebnisse', 'Published': 'Veröffentlicht',
    'Dropped': 'Verworfen', 'Failed jobs': 'Fehlgeschlagene Aufträge', 'Pending in outbox': 'Offen im Ausgang', 'Queued jobs': 'Wartende Aufträge',
    'Failed outbox': 'Fehlgeschlagener Ausgang', 'Published (7 days)': 'Veröffentlicht (7 Tage)', 'No results yet.': 'Noch keine Ergebnisse.',
    'Add labels': 'Labels hinzufügen', 'Apply': 'Anwenden', 'Approve & publish': 'Freigeben & veröffentlichen',
    'Approve selected': 'Auswahl freigeben', 'Cancel': 'Abbrechen', 'Copy': 'Kopieren', 'Copy secret': 'Geheimnis kopieren',
    'Create token': 'Token erstellen', 'Delete': 'Löschen', 'Disable two-factor': 'Zwei-Faktor deaktivieren', 'Drop': 'Verwerfen',
    'Drop selected': 'Auswahl verwerfen', 'Enable': 'Aktivieren', 'Erase a person…': 'Person löschen…', 'Not a duplicate': 'Kein Duplikat',
    'Mark as duplicate': 'Als Duplikat markieren', 'Re-review': 'Erneut prüfen', 'Redeliver': 'Erneut zustellen', 'Refresh': 'Aktualisieren',
    'Regenerate': 'Neu erzeugen', 'Register webhook on forge': 'Webhook im Forge anlegen', 'Remove': 'Entfernen', 'Retry': 'Wiederholen',
    'Revoke': 'Widerrufen', 'Run cleanup now': 'Bereinigung jetzt ausführen', 'Save edits': 'Änderungen speichern', 'Set role': 'Rolle setzen',
    'Set up two-factor': 'Zwei-Faktor einrichten', 'Sign out': 'Abmelden', 'Sign out all other sessions': 'Alle anderen Sitzungen abmelden',
    'Sync issues into memory': 'Issues ins Gedächtnis übernehmen', 'Test connection': 'Verbindung testen', 'Test': 'Test',
    'Export settings': 'Einstellungen exportieren', 'Import settings…': 'Einstellungen importieren…', 'Import project…': 'Projekt importieren…',
    'Compare with the previous review': 'Mit der vorherigen Prüfung vergleichen', 'Reasoning': 'Begründung', 'Dismiss': 'Ausblenden', 'Restore': 'Wiederherstellen',
    'Name': 'Name', 'Slug': 'Kürzel', 'Forge': 'Forge', 'Repository': 'Repository', 'Enabled': 'Aktiv', 'Token': 'Token', 'Pending': 'Offen',
    'Queued': 'Wartend', 'Status': 'Status', 'Created': 'Erstellt', 'Finished': 'Beendet', 'Kind': 'Art', 'Attempts': 'Versuche',
    'Received': 'Empfangen', 'Project': 'Projekt', 'Event': 'Ereignis', 'Outcome': 'Ergebnis', 'Reason': 'Grund', 'Delivery': 'Zustellung',
    'Severity': 'Schwere', 'Pattern': 'Muster', 'Location': 'Ort', 'Message': 'Nachricht', 'Similarity': 'Ähnlichkeit',
    'When': 'Wann', 'Actor': 'Akteur', 'Action': 'Aktion', 'Detail': 'Detail', 'Username': 'Benutzername', 'Role': 'Rolle', 'User': 'Benutzer',
    'Kept': 'Übernommen', 'Edited first': 'Zuerst bearbeitet', 'Results': 'Ergebnisse', 'Auto': 'Automatisch',
    'No findings.': 'Keine Befunde.', 'No candidate duplicates.': 'Keine möglichen Duplikate.', 'Language': 'Sprache',
    'Sign in': 'Anmelden', 'Password': 'Passwort', 'Save': 'Speichern',
  },
};

export const LANGS = { en: 'English', de: 'Deutsch' };

export function currentLang() {
  const saved = localStorage.getItem('rrm-lang');
  if (saved && saved in LANGS) return saved;
  const guess = (navigator.language || 'en').slice(0, 2);
  return guess in LANGS ? guess : 'en';
}

const catalog = CATALOGS[currentLang()] || {};
export const t = (s) => (typeof s === 'string' && Object.hasOwn(catalog, s) ? catalog[s] : s);

export function setLang(lang) {
  localStorage.setItem('rrm-lang', lang);
  location.reload();
}

// Static markup in index.html: translate text and aria-labels once at load.
export function translatePage(root = document) {
  document.documentElement.lang = currentLang();
  for (const el of root.querySelectorAll('[data-t], a, button, #main > p, .skip')) {
    if (el.children.length === 0 && el.textContent.trim()) el.textContent = t(el.textContent.trim());
  }
  for (const el of root.querySelectorAll('[aria-label]')) el.setAttribute('aria-label', t(el.getAttribute('aria-label')));
}
