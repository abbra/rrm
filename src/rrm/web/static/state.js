// What the pages share. Imported variables cannot be reassigned, so what changes is a property.

export const state = {
  session: { authenticated: false },
  refresh: null,  // re-reads the shown page, if it can
  queueKey: null,  // the queue's keyboard shortcuts while it is shown
  token: 0,  // counts page changes: an answer that arrives for an earlier page is dropped
  unsaved: null,  // tells whether the open project settings have unsaved changes
  unsavedAt: undefined,  // where in the browser history that page is
};
// Set by app.js, which imports the pages, so that they need not import it: showApp, showAuth, route.
export const shell = {};
export const LIMIT = 25;
export const drafts = new Map();
export const queueLink = document.querySelector('#nav [data-r="queue"]');
export const main = document.getElementById('main');
export const nav = document.getElementById('nav');
export const userbox = document.getElementById('userbox');

export const canManageProject = (id) => state.session.role === 'admin' || state.session.memberships?.[id] === 'admin';
