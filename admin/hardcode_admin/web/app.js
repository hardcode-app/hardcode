/**
 * The admin UI's page.
 *
 * It talks to the admin API (web.py) with fetch, and shows six views: the
 * profiles, one profile (its languages and tools first, then its
 * extensions, allowlist, blocked traffic, forwards, access and settings),
 * the members' requests, the entries and the forwards every profile has
 * (the cluster's shared list, All allowlists and All forwards), and the
 * people.
 * Each view is a function returning its HTML and the buttons for the
 * header; `render()` puts the current one on the page and `bind()` wires
 * up its controls.
 *
 * Who is signed in decides what there is: an admin sees everything; a
 * member sees only the profiles they own, and the allowlist's controls as
 * their rights have them (none, ask or edit, and rw, ssh and names on the
 * network). The API checks the same; the page only leaves out what would
 * be refused.
 *
 * Where the profiles are defined by the deployment (the chart's
 * admin.declarative), nothing here changes one: every page shows them as
 * they are, with a line saying so, a member asks for what they would have
 * changed, and an admin is shown the line each request adds to the
 * deployment's values, and marks it done.
 *
 * A profile is built around languages and tools: each opens its block of
 * the allowlist and brings its VS Code extensions, which the running
 * VS Code container installs in the background. The catalogue of them
 * comes from GET /api/languages once, at start-up.
 */
'use strict';

const $ = (selector) => document.querySelector(selector);

const ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

/** Text made safe to put into HTML, attributes included. */
const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (character) => ESCAPES[character]);

// What the page is showing, and what it knows.
const state = {
  me: null,
  view: 'profiles',
  profiles: [],
  profile: null,
  showToken: false, // whether the Access tab shows the VS Code token, or hides it
  tab: 'languages',
  // Every language and tool a profile can have: [{key, name, desc, kind, domains, extensions}].
  catalogue: [],
  blocked: [],
  since: '30m',
  // The accounts (People), which an admin's page also reads for the owner a
  // profile can be given.
  users: [],
  // The members' requests: every one for an admin, a member's own for them.
  requests: [],
  // The request an admin's email linked to (#request/<id>), marked on the
  // Requests page.
  highlight: '',
  query: '',
  // The cluster's shared list and the chart's (GET /api/shared), for the All
  // allowlists and All forwards pages, and each page's form and its last result.
  shared: { allowlist: [], forwards: [], chartAllowlist: [], chartForwards: [], chartProblems: [], problem: '', ignored: false },
  sharedEntry: '',
  sharedFlag: '',
  sharedResult: '',
  sharedForwardName: '',
  sharedForwardPort: '',
  sharedForwardResult: '',
  prefill: '', // the allowlist form's entry, from Blocked traffic
  prefillFlag: '', // and its access: ssh for a refused SSH tunnel
  lanPrefill: { name: '', address: '' }, // the On your network form, from Blocked traffic or a moved name
  // The On your network card's last Check: the profile it was for, and each
  // name's {address, resolves, state} then. The ten-second refresh never
  // looks names up, so this is kept apart from the profile it replaces.
  lanChecks: { profile: '', pins: {} },
  // The ten-second refresh's interval, while signed in.
  poller: null,
};

const TITLES = {
  profiles: 'Profiles',
  requests: 'Requests',
  bulk: 'All allowlists',
  'shared-forwards': 'All forwards',
  users: 'People',
  profile: 'Profile',
};

// A member's allowlist rights, in the People page's words.
const ALLOWLIST_RIGHTS = {
  none: 'only an admin changes the allowlist',
  ask: 'asks for entries; an admin approves each',
  edit: 'changes the allowlist at once',
};

// An entry's access, in words.
const ACCESS_WORDS = { '': 'read-only', rw: 'read-write', ssh: 'ssh tunnel' };
// What an allowlist edit did, by its op, for its toast.
const ALLOWLIST_DONE = { enable: 'switched on', disable: 'switched off', remove: 'removed', add: 'added' };
const TAB_TITLES = {
  languages: 'Languages / Tools',
  extensions: 'Extensions',
  allowlist: 'Allowlist',
  blocked: 'Blocked traffic',
  forwards: 'Forwards',
  access: 'Access',
  settings: 'Settings',
};

// Where a forward every profile has comes from: its badge, and what the badge says.
const FORWARD_ORIGINS = {
  chart: { badge: 'chart', why: "Every profile has it: the chart's profileDefaults.forwards" },
  shared: { badge: 'shared', why: "Every profile has it: this cluster's shared forwards (All forwards)" },
};

// The containers whose memory limit the settings change: the key the API
// names each with (memoryLimit), its resources block in the spec, and its name.
const MEMORY_LIMITS = {
  vscode: { block: 'resources', name: 'VS Code container' },
  docker: { block: 'dockerResources', name: 'Docker sidecar' },
};

// Debian's rule for a package's name, which the API checks too (hardcode_cli/packages.py):
// lower-case letters, digits, +, - and ., at least two characters, starting with a letter or digit.
const PACKAGE_NAME = /^[a-z0-9][a-z0-9+.-]+$/;

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/**
 * What a change's answer says restarts, for its toast: " · squid, coredns
 * restart in 5 seconds", counted from the answer's due time; nothing when no
 * pod restarts. The operator applies every change a few seconds after the
 * last, so the time moves with each.
 */
function restartNote(answer) {
  const restarts = (answer && answer.restarts) || [];
  if (!restarts.length) {
    return '';
  }

  const seconds = Math.max(1, Math.round(answer.due - Date.now() / 1000));
  const verb = restarts.length === 1 ? 'restarts' : 'restart';
  return ` · ${restarts.join(', ')} ${verb} in ${seconds} seconds`;
}

/** A message in the corner that goes away by itself; errors stay longer. */
function toast(message, kind = '') {
  const element = document.createElement('div');
  element.className = `toast ${kind}`;
  element.textContent = message;
  $('#toasts').appendChild(element);

  setTimeout(() => element.remove(), kind === 'error' ? 7000 : 3500);
}

/**
 * Call the admin API and return its JSON answer. A 401 outside signing in
 * means the session ended: back to the sign-in form. A failure is thrown as
 * an Error with the server's message and the response's `status`.
 *
 * `options.poll` marks the page's background refresh, which the server
 * doesn't count as activity: an open tab nobody uses still times out.
 */
async function api(method, path, body, options = {}) {
  // Every write carries the JSON content type: the server refuses writes
  // without it, which keeps plain cross-site forms out.
  const headers = method === 'GET' ? {} : { 'Content-Type': 'application/json' };
  if (options.poll) {
    headers['X-HardCode-Poll'] = '1';
  }

  const response = await fetch(path, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
    credentials: 'same-origin',
  });
  const data = response.status === 204 ? null : await response.json().catch(() => null);

  const signingIn = path.startsWith('/api/login') || path.startsWith('/api/totp');
  if (response.status === 401 && !signingIn) {
    showLogin();
    throw new Error('signed out');
  }

  if (!response.ok) {
    const error = new Error((data && data.error) || `${method} ${path}: ${response.status}`);
    error.status = response.status;
    throw error;
  }

  return data;
}

/** The API, with a failure shown as a toast (and still thrown, so the caller stops). */
async function call(method, path, body, options = {}) {
  try {
    return await api(method, path, body, options);
  } catch (error) {
    toast(error.message, 'error');
    throw error;
  }
}

const profilePath = (suffix = '') => `/api/profiles/${state.profile.name}${suffix}`;

/** A language's or tool's name from the catalogue; its key when the catalogue doesn't have it. */
function languageName(key) {
  const lang = state.catalogue.find((entry) => entry.key === key);
  return lang ? lang.name : key;
}

/** Whether *key* is a language or a tool, in words: "language" or "tool". */
function languageKind(key) {
  const lang = state.catalogue.find((entry) => entry.key === key);
  return lang ? lang.kind : 'language';
}

/** Whether an admin is signed in; a member otherwise. */
function isAdmin() {
  return Boolean(state.me && state.me.role === 'admin');
}

/**
 * Whether the profiles are defined by the deployment (the chart's
 * admin.declarative): the API refuses every change of one, and of the
 * entries and forwards every profile has.
 */
function isDeclarative() {
  return Boolean(state.me && state.me.declarative);
}

/**
 * What the signed-in account may do with a profile's allowlist: "edit" for
 * an admin, and a member's own right ("none", "ask" or "edit"). Where the
 * deployment defines the profiles, an admin changes nothing here, and a
 * member who may change or ask asks: an admin adds it to the deployment.
 */
function allowlistRight() {
  if (isAdmin()) {
    return isDeclarative() ? 'none' : 'edit';
  }

  const right = state.me.rights.allowlist;
  return isDeclarative() && right !== 'none' ? 'ask' : right;
}

/**
 * Whether the signed-in account may add what *access* names: "" a
 * read-only entry, "rw", "ssh", or "lan" (a name on the network). Where the
 * deployment defines the profiles, an admin adds nothing here.
 */
function mayOpen(access) {
  if (isAdmin()) {
    return !isDeclarative();
  }
  if (allowlistRight() === 'none') {
    return false;
  }

  return access === '' || state.me.rights[access] === true;
}

/** Whether the Requests page is there for the signed-in account: an admin's, or a member's who asks. */
function hasRequests() {
  return isAdmin() || allowlistRight() === 'ask';
}

/** How many requests wait for an admin. */
function pendingCount() {
  return state.requests.filter((request) => request.state === 'pending').length;
}

/** The count of requests waiting, beside Requests in the navigation. */
function showRequestCount() {
  const count = $('#nav-requests');
  count.textContent = String(pendingCount());
  count.classList.toggle('hidden', !pendingCount());
}

// ---------------------------------------------------------------------------
// Signing in: a password, then a TOTP code (or, the first time, enrolment)
// ---------------------------------------------------------------------------

/**
 * The sign-in form, at its password step. The refresh stops: it would only
 * get 401s, and each one would put this form back to its first step.
 */
function showLogin() {
  clearInterval(state.poller);
  state.poller = null;

  $('#shell').classList.add('hidden');
  $('#login').classList.remove('hidden');
  $('#login-step-password').classList.remove('hidden');
  $('#login-step-enrol').classList.add('hidden');
  $('#login-step-totp').classList.add('hidden');
  $('#lg-email').focus();
}

function showApp() {
  $('#login').classList.add('hidden');
  $('#shell').classList.remove('hidden');
}

$('#lg-submit').onclick = async () => {
  $('#lg-error').textContent = '';

  let answer;
  try {
    answer = await api('POST', '/api/login', { email: $('#lg-email').value.trim(), password: $('#lg-password').value });
  } catch (error) {
    $('#lg-error').textContent = error.message;
    return;
  }

  $('#login-step-password').classList.add('hidden');

  if (answer.next === 'enrol') {
    $('#lg-qr').src = answer.qr;
    $('#lg-secret').textContent = `Manual entry: ${answer.secret}`;
    $('#login-step-enrol').classList.remove('hidden');
  }

  $('#login-step-totp').classList.remove('hidden');
  $('#lg-code').value = '';
  $('#lg-code').focus();
};

$('#lg-password').onkeydown = (event) => {
  if (event.key === 'Enter') $('#lg-submit').click();
};

$('#lg-verify').onclick = async () => {
  $('#lg-code-error').textContent = '';

  try {
    await api('POST', '/api/totp', { code: $('#lg-code').value.trim() });
  } catch (error) {
    // "wrong code" (web.py's second_factor) is the one 401 that leaves the
    // challenge open. Any other means it is over: it timed out after five
    // minutes ("sign in first"), took too many wrong codes, or was revoked.
    // A code can't help then; the password step comes back.
    const challengeOver = error.status === 401 && error.message !== 'wrong code';
    if (challengeOver) {
      const timedOut = error.message === 'sign in first';
      showLogin();
      $('#lg-error').textContent = timedOut ? 'the sign-in timed out; enter your password again' : error.message;
      return;
    }

    $('#lg-code-error').textContent = error.message;
    return;
  }

  await boot();
};

$('#lg-code').onkeydown = (event) => {
  if (event.key === 'Enter') $('#lg-verify').click();
};

$('#btn-logout').onclick = async () => {
  await api('POST', '/api/logout', {});
  showLogin();
};

// ---------------------------------------------------------------------------
// Views
// ---------------------------------------------------------------------------

function render() {
  $('#view-title').textContent = TITLES[state.view];
  $('#crumb').textContent = state.view === 'profile' && state.profile ? `/ ${state.profile.name}` : '';

  // One profile's view belongs under Profiles in the navigation.
  document.querySelectorAll('.nav-item').forEach((button) => {
    const current = button.dataset.view === state.view || (state.view === 'profile' && button.dataset.view === 'profiles');
    button.classList.toggle('active', current);
  });

  showRequestCount();

  const views = {
    profiles: profilesView,
    requests: requestsView,
    bulk: bulkView,
    'shared-forwards': sharedForwardsView,
    users: peopleView,
    profile: profileView,
  };
  const { html, actions } = views[state.view]();

  // Where the deployment defines the profiles, every page about them says
  // so, once, above what it shows; People is the portal's own. An admin is
  // told on every page when no profile can have its access option.
  const notice = isDeclarative() && state.view !== 'users' ? declarativeNotice() : '';
  $('#view').innerHTML = crdBanner() + notice + html;
  $('#top-actions').innerHTML = actions || '';

  bind();
}

/**
 * Where the deployment defines the profiles, a profile it didn't make (in
 * the admin UI or with kubectl, before the switch) still runs: its badge
 * in the list of profiles, saying so; nothing otherwise.
 */
function outsideDeploymentBadge(profile) {
  if (!profile.outsideDeployment) {
    return '';
  }

  const why = "Made outside the chart's profiles[]: add it there, or delete it with kubectl";
  return ` <span class="badge bad" title="${esc(why)}">not in the deployment's values</span>`;
}

/**
 * A profile's egress options for the list of profiles: a badge naming
 * those it has, each a path out of the sandbox to a service in the
 * cluster that the proxy doesn't see; nothing without any.
 */
function directBadge(profile) {
  if (!(profile.direct || []).length) {
    return '';
  }

  const why = "Reaches these services in the cluster directly, not through the proxy: the allowlist doesn't apply to that traffic, and Blocked traffic doesn't show it";
  return ` <span class="badge direct" title="${esc(why)}">direct: ${esc(profile.direct.join(', '))}</span>`;
}

/** The same on the profile's own page: what it means, and what to do about it. */
function outsideDeploymentNote(profile) {
  if (!profile.outsideDeployment) {
    return '';
  }

  return (
    '<div class="callout">Not in the deployment\'s values: this profile was made outside the chart\'s <code>profiles[]</code> ' +
    '(here or with <code>kubectl</code>, before the deployment defined the profiles), and still runs. Add it to <code>profiles[]</code>, ' +
    'or delete it with <code>kubectl</code>, which deletes its volumes too.</div>'
  );
}

/**
 * An admin's banner while the cluster's Profile CRD can't keep a profile's
 * access option (the operator's check): every profile is without its
 * Ingresses until the chart's CRD is applied. Nothing otherwise.
 */
function crdBanner() {
  if (!isAdmin() || !state.me.crdProblem) {
    return '';
  }

  return `<div class="callout">No profile has an Ingress: ${esc(state.me.crdProblem)}.</div>`;
}

/** The line above every page about the profiles where the deployment defines them. */
function declarativeNotice() {
  return (
    '<div class="callout info">Profiles are defined by the deployment: they, and the entries and forwards every profile has, ' +
    "change with the chart's values (<code>admin.declarative</code>), not here.</div>"
  );
}

/**
 * Whether a form in the view holds unsaved input, or the focus: a poll that
 * re-rendered now would throw it away.
 */
function formDirty() {
  const view = $('#view');
  const active = document.activeElement;
  if (active && view.contains(active) && /^(INPUT|SELECT|TEXTAREA)$/.test(active.tagName)) return true;

  const changed = (element) => {
    if (element.type === 'checkbox') return element.checked !== element.defaultChecked;

    if (element.tagName === 'SELECT') {
      const defaultIndex = [...element.options].findIndex((option) => option.defaultSelected);
      return element.selectedIndex !== defaultIndex && element.selectedIndex !== 0;
    }

    return element.value !== element.defaultValue;
  };

  return [...view.querySelectorAll('input, select, textarea')].some(changed);
}

function phasePill(profile) {
  const suspended = profile.suspended ? ' (suspended)' : '';
  return `<span class="phase ${esc(profile.phase)}"></span>${esc(profile.phase)}${suspended}`;
}

function accessBadge(flag) {
  if (flag === 'rw') return '<span class="badge rw">rw</span>';
  if (flag === 'ssh') return '<span class="badge ssh">ssh</span>';
  return '<span class="badge ro">read-only</span>';
}

/**
 * A profile's languages for the list of profiles: a badge for each (its
 * tools are left to its own page), or "all" or "none".
 */
function languageBadges(keys) {
  const languages = state.catalogue.filter((lang) => lang.kind === 'language');
  const chosen = languages.filter((lang) => (keys || []).includes(lang.key));

  if (!chosen.length) {
    return '<span class="muted small">none</span>';
  }
  if (chosen.length === languages.length) {
    return '<span class="muted small">all</span>';
  }

  const badges = chosen.map((lang) => `<span class="badge">${esc(lang.name)}</span>`).join('');
  return `<div class="language-badges">${badges}</div>`;
}

/**
 * The header's New profile button: always an admin's; a member's while
 * they have fewer profiles than their rights allow, and otherwise greyed
 * out, saying why. None where the deployment defines the profiles.
 */
function newProfileButton() {
  if (isDeclarative()) {
    return '';
  }

  if (isAdmin()) {
    return '<button class="btn primary" data-act="new-profile">＋ New profile</button>';
  }

  // Those being deleted are going away, and don't count, as the API has it.
  const limit = state.me.rights.profiles;
  const owned = state.profiles.filter((profile) => profile.phase !== 'Deleting').length;
  if (owned < limit) {
    return '<button class="btn primary" data-act="new-profile">＋ New profile</button>';
  }

  const why = limit ? `Your account may have ${limit} profiles, and has them` : "Your account can't create profiles: an admin gives you yours";
  return `<button class="btn primary" disabled title="${esc(why)}">＋ New profile</button>`;
}

/** The list of profiles, with the search box and the button that makes a new one; an admin also sees whose each is, under its name. */
function profilesView() {
  const query = state.query.toLowerCase();
  const matching = state.profiles.filter(
    (profile) => !query || profile.name.includes(query) || (profile.image || '').includes(query) || (profile.owner || '').includes(query),
  );

  const owner = (profile) => (isAdmin() && profile.owner ? `<div class="muted small">${esc(profile.owner)}</div>` : '');

  const rows = matching
    .map(
      (profile) => `<tr class="clickable" data-open="${esc(profile.name)}">
    <td><b class="mono">${esc(profile.name)}</b>${owner(profile)}</td><td>${phasePill(profile)}${outsideDeploymentBadge(profile)}${directBadge(profile)}<div class="muted small">${esc(profile.message)}</div></td>
    <td>${languageBadges(profile.languages)}</td>
    <td class="mono small nowrap">${esc(profile.image)}</td><td class="nowrap">${profile.entries} <span class="muted small">(${profile.rw} rw · ${profile.ssh} ssh)</span></td>
    <td class="muted small nowrap">${esc((profile.createdAt || '').slice(0, 10))}</td></tr>`,
    )
    .join('');

  const ready = state.profiles.filter((profile) => profile.phase === 'Ready').length;
  let empty = 'No profiles yet. Create one: each is a complete sandbox (VS Code, Docker, proxy, DNS) built around the languages and tools you choose, with its own allowlist.';
  if (!isAdmin() && !state.me.rights.profiles) {
    empty = 'No profiles yet. An admin gives you yours: ask one.';
  }
  if (isDeclarative()) {
    empty = "No profiles yet: the deployment defines them (the chart's profiles).";
  }

  const toolbar =
    `<div class="toolbar"><input type="text" id="q" placeholder="Search profiles…" value="${esc(state.query)}">` +
    `<span class="spacer"></span><span class="muted small">${state.profiles.length} profiles · ${ready} ready</span>` +
    `<button class="btn small" data-act="refresh">Refresh</button></div>`;

  return {
    actions: newProfileButton(),
    html: `
      ${toolbar}
      <div class="card" style="padding:0"><table><thead><tr><th>Name</th><th>Status</th><th>Languages</th><th>Image</th><th>Allowlist</th><th>Created</th></tr></thead>
      <tbody>${rows || `<tr><td colspan="6" class="empty">${esc(empty)}</td></tr>`}</tbody></table></div>`,
  };
}

/** Mono chips, one per value, each with its value as the tooltip (a long one is cut short); *none* when there are no values. */
function chipList(values, none) {
  if (!values.length) {
    return `<span class="muted small">${esc(none)}</span>`;
  }

  const chips = values.map((value) => `<span class="value-chip mono" title="${esc(value)}">${esc(value)}</span>`).join('');
  return `<div class="value-chips">${chips}</div>`;
}

/**
 * One language's or tool's card: its switch, its toolchain, what it opens
 * and what it brings. The switch can't move where the deployment defines
 * the profiles.
 */
function languageCard(lang) {
  const checked = lang.enabled ? 'checked' : '';
  const fixed = isDeclarative() ? 'disabled' : '';

  return `<div class="card language-card ${lang.enabled ? 'on' : ''}">
      <div class="language-head"><div><b>${esc(lang.name)}</b><div class="muted small">${esc(lang.desc)}</div></div>
        <label class="switch" title="${esc(lang.enabled ? 'Switch off' : 'Switch on')}"><input type="checkbox" data-lang="${esc(lang.key)}" ${checked} ${fixed}><span></span></label></div>
      <div class="language-part"><div class="language-label">Opens</div>${chipList(lang.domains, 'no allowlist entries')}</div>
      <div class="language-part"><div class="language-label">Brings</div>${chipList(lang.extensions, 'no extensions')}</div></div>`;
}

/**
 * The languages / tools tab: what the profile is built around, languages
 * first and then the tools, each switchable; then its own Ubuntu packages.
 */
function languagesTab(profile) {
  const languages = profile.languages.filter((lang) => lang.kind === 'language');
  const tools = profile.languages.filter((lang) => lang.kind === 'tool');

  /** "3 of 9 on", for one group. */
  const count = (group) => `${group.filter((lang) => lang.enabled).length} of ${group.length} on`;

  const note =
    '<div class="callout info">On Kubernetes the image (<b>Settings</b>) decides which toolchains a VS Code container has; the default image has them all. ' +
    'A language or tool opens its allowlist entries (the proxy reloads with them a few seconds after the last change), and the running VS Code container installs or removes its VS Code extensions in the background within about a minute, without a restart.</div>';

  return `${note}
      <div class="group-head"><h2>Languages</h2><span class="muted small">${count(languages)}</span></div>
      <div class="language-grid">${languages.map(languageCard).join('')}</div>
      <div class="group-head"><h2>Tools</h2><span class="muted small">${count(tools)}</span></div>
      <div class="language-grid">${tools.map(languageCard).join('')}</div>
      ${packagesCard(profile)}`;
}

/**
 * The Ubuntu packages card: the profile's own packages, each with its ✕,
 * and the box that adds more (several at once, separated by spaces). The
 * image is shared on Kubernetes, so the VS Code container installs them as
 * it starts: a change restarts it, and every start takes longer for them.
 * Where the deployment defines the profiles, the packages are as it says.
 */
function packagesCard(profile) {
  const fixed = isDeclarative();
  const remove = (name) =>
    fixed ? '' : `<button class="btn ghost small icon" data-pkg-remove="${esc(name)}" title="Remove; the VS Code container restarts without it">✕</button>`;

  const chips = profile.packages.map((name) => `<span class="package-chip">${esc(name)}${remove(name)}</span>`).join('');
  const none = '<span class="muted small">None yet.</span>';

  const form = fixed
    ? ''
    : `<div class="form-row">
        <div class="field grow"><label>Package</label><input type="text" class="mono" id="pk-name" placeholder="its name in Ubuntu's archive: postgresql-client"></div>
        <button class="btn primary" data-act="pkg-add">Add</button></div>
      <div class="form-error" id="pk-error"></div>`;

  return `<div class="card" id="packages-card" style="margin-top:14px"><h2>Ubuntu packages</h2>
      <p class="muted small" style="margin-top:0">This profile's own, from Ubuntu 26.04's archive. The image is shared on Kubernetes, so the VS Code container installs them through the proxy as it starts: a change restarts it, and every start takes longer for them. When one can't be installed, none are, and the container's log says why.</p>
      <div class="value-chips">${chips || none}</div>
      ${form}</div>`;
}

/**
 * How far the running VS Code container has got with the profile's
 * extensions (the profile's extensionStatus, read from the container's log):
 * installing, or done, with what it refused and what it will try again,
 * and why each of those couldn't be installed, a line each. The element
 * carries an id so that the refresh can replace it on its own while a form
 * on the tab holds input.
 */
function extensionStatus(status) {
  if (!status) {
    return '<div class="callout info" id="ext-status">No word from the VS Code container about its extensions yet: it isn\'t running, or has only just started.</div>';
  }

  let progress = `${status.installed} of ${status.total} installed`;
  if (status.state === 'installing') {
    progress = `Installing in the background: ${status.installed} of ${status.total} in place`;
  } else if (status.installed === status.total) {
    progress = `All ${status.total} installed`;
  }

  const parts = [`<b>${esc(progress)}</b>`];
  if (status.refused) {
    parts.push(`${esc(status.refused)} refused: a publisher without a verified domain`);
  }
  if (status.failed) {
    parts.push(`${esc(status.failed)} to try again: they couldn't be installed or checked`);
  }

  // Blue while installing, green once everything is in place, and the
  // callout's own amber when something was refused or is still missing.
  let kind = 'info';
  if (status.refused) {
    kind = '';
  } else if (status.state === 'done') {
    kind = status.installed === status.total ? 'ok' : '';
  }

  const reasons = Object.entries(status.reasons).map(([id, reason]) => extensionReason(id, reason));

  return `<div class="callout ${kind}" id="ext-status">${parts.join(' · ')}${reasons.join('')}</div>`;
}

/**
 * Why the VS Code container couldn't install or check extension *id*, as
 * its log said: *reason*, or null when the log said so further back than
 * the admin reads it.
 */
function extensionReason(id, reason) {
  const why = reason === null ? "why is further back in the VS Code container's log" : reason;
  return `<div class="ext-reason"><span class="mono">${esc(id)}</span>: ${esc(why)}</div>`;
}

/**
 * The extensions tab: how far the VS Code container has got with them; what
 * every VS Code container has and what each language that is on brings, as
 * chips; then the profile's own, which are added and removed here.
 */
function extensionsTab(profile) {
  const extensions = profile.extensions;
  const bringing = profile.languages.filter((lang) => lang.enabled && lang.extensions.length);
  const offLanguages = profile.languages.filter((lang) => !lang.enabled && lang.extensions.length);

  /** One source's line: its name, then its extensions. */
  const source = (name, ids) => `<div class="source-row"><div class="source-name">${esc(name)}</div>${chipList(ids, '')}</div>`;

  const core = extensions.filter((extension) => extension.source === 'core').map((extension) => extension.id);
  let given = source('Every VS Code container', core);
  for (const lang of bringing) {
    given += source(lang.name, lang.extensions);
  }

  const off = offLanguages.length
    ? `<p class="muted small" style="margin:10px 0 0">Not installed, their languages being off: ${esc(offLanguages.map((lang) => lang.name).join(', '))}. Switching one on under <b>Languages / Tools</b> brings its extensions.</p>`
    : '';

  const custom = extensions.filter((extension) => extension.source === 'custom');
  const own = custom.map((extension) => ownExtensionRow(extension, extensions)).join('');
  const none = '<tr><td colspan="3" class="muted small">None yet.</td></tr>';

  // Where the deployment defines the profiles, its own are as it says.
  const form = isDeclarative()
    ? ''
    : `<div class="form-row">
        <div class="field grow"><label>Extension id</label><input type="text" class="mono" id="ex-id" placeholder="publisher.name, as the Marketplace shows it (eamodio.gitlens)"></div>
        <button class="btn primary" data-act="ext-add">Add</button></div>
        <div class="form-error" id="ex-error"></div>`;

  return `${extensionStatus(profile.extensionStatus)}
      <div class="card" style="margin-bottom:14px"><h2>Included</h2>${given}${off}</div>
      <div class="card"><h2>Your extensions</h2>${form}
        <table class="own-extensions"><tbody>${own || none}</tbody></table>
        <p class="muted small" style="margin:10px 0 0">Only extensions whose publisher has a domain the Marketplace has verified are installed; any other is refused, and the VS Code container's log says so. A change reaches the running VS Code container within about a minute: it installs or removes the extension in the background, without a restart.</p></div>`;
}

/**
 * One of the profile's own extensions, with its remove button (none where
 * the deployment defines the profiles). One the vscode gets anyway (every
 * VS Code container's, or a language's that is on) is marked as such.
 */
function ownExtensionRow(extension, extensions) {
  const id = esc(extension.id);

  const provider = extensions.find((other) => other.id === extension.id && other.source !== 'custom' && other.enabled);
  let note = '';
  if (provider) {
    const from = provider.source === 'core' ? 'every VS Code container' : languageName(provider.source);
    note = `<span class="badge rw">already comes with ${esc(from)}</span>`;
  }

  return (
    `<tr><td class="mono">${id}</td><td>${note}</td>` +
    `<td class="actions">${isDeclarative() ? '' : `<button class="btn ghost small icon" data-ext-remove="${id}" title="Remove">✕</button>`}</td></tr>`
  );
}

/** The heading of an allowlist section: where its entries come from. */
function allowlistSectionTitle(entry) {
  if (entry.source === 'chart' || entry.source === 'shared') {
    return `${entry.section} · every profile on this cluster`;
  }
  if (entry.provided && entry.language) {
    return `${languageName(entry.language)} · comes with the ${languageKind(entry.language)}`;
  }
  if (entry.provided) {
    return `${entry.section} · every profile`;
  }

  return `${entry.section || 'Custom'} · this profile's own`;
}

/**
 * The allowlist form's Access choices: read-only always, read-write and
 * ssh where the signed-in account may add them.
 */
function accessOptions() {
  let options = '<option value="">read-only (GET, clone/pull)</option>';
  if (mayOpen('rw')) {
    options += '<option value="rw">read-write (uploads, push)</option>';
  }
  if (mayOpen('ssh')) {
    options += `<option value="ssh" ${state.prefillFlag === 'ssh' ? 'selected' : ''}>ssh tunnel</option>`;
  }

  return options;
}

/**
 * The allowlist tab's form: an admin's adds an entry; a member's adds one
 * or asks for it, as their rights say, with what an admin is told why. A
 * member whose allowlist is an admin's has a note in its place, and so
 * has an admin where the deployment defines the profiles.
 */
function allowlistForm() {
  const right = allowlistRight();
  if (isAdmin() && isDeclarative()) {
    return (
      '<div class="callout info">This profile\'s allowlist is its <code>allowlist</code> in the deployment\'s values (<code>profiles[]</code>): change it there. ' +
      'A member who asks for an entry is shown on <b>Requests</b>, with the line to add.</div>'
    );
  }
  if (right === 'none') {
    return '<div class="callout info">An admin decides what this profile may reach: ask one when it needs something more. <b>Blocked traffic</b> shows what it was refused.</div>';
  }

  const asking = right === 'ask';
  const reason = asking
    ? '<div class="field grow"><label>Why (for the admin)</label><input type="text" id="al-reason" placeholder="the docs for our build tool"></div>'
    : '';

  let note =
    'The entries HardCode provides (every profile\'s, and those of the languages and tools that are on), and those this cluster shares with every profile, can be switched off but not deleted: one switched off stays off through updates, and one an update adds arrives switched on. ' +
    'The running proxy is given changes a few seconds after the last one (squid and CoreDNS restart with the new rules, and the profile is <i>Pending</i> until they have).';
  if (asking) {
    note =
      'What you ask for waits until an admin approves it; switching an entry off, or deleting one of the profile\'s own, happens at once. ' +
      'The entries HardCode provides, and those this cluster shares with every profile, can be switched off but not deleted.';
  }
  if (asking && isDeclarative()) {
    note = 'The deployment defines this profile: what you ask for waits until an admin adds it there, and the next deploy brings it.';
  }
  if (isAdmin()) {
    note += ' To allow an entry on every profile, those made later too, use <b>All allowlists</b>. <button class="btn ghost small" data-act="al-raw">Edit as text…</button>';
  }

  return `<div class="card" style="margin-bottom:14px"><div class="form-row">
        <div class="field grow"><label>Entry</label><input type="text" class="mono" id="al-entry" placeholder="example.com · .example.com · github.com/team · github:owner/repo · host:22 (ssh)" value="${esc(state.prefill)}"></div>
        <div class="field"><label>Access</label><select id="al-flag">${accessOptions()}</select></div>
        ${reason}<button class="btn primary" data-act="al-add">${asking ? 'Ask' : 'Add'}</button></div>
        <div class="form-error" id="al-error"></div>
        <p class="muted small" style="margin:0">${note}</p></div>`;
}

/** What a request asks for, in a few words: the entry and its access, or a name and its address. */
function requestedChange(request) {
  if (request.kind === 'lan') {
    return `<span class="mono">${esc(request.entry)}</span> <span class="muted small">to reach</span> <span class="mono">${esc(request.address)}</span>`;
  }

  const verb = request.op === 'enable' ? '<span class="muted small">switched on:</span> ' : '';
  return `${verb}<span class="mono">${esc(request.entry)}</span> ${accessBadge(request.access)}`;
}

/**
 * The requests waiting for this profile, above its entries: an admin
 * approves or denies each here too (or, where the deployment defines the
 * profiles, is shown its line for the deployment, and marks it done); a
 * member sees theirs waiting. Nothing when none wait.
 */
function waitingRequestsCard(profile) {
  if (!profile.requests.length) {
    return '';
  }

  const rows = profile.requests
    .map((request) => {
      const decide = isAdmin() ? requestButtons(request) : '<span class="muted small">waiting for an admin</span>';
      const who = isAdmin() ? `<td class="small">${esc(request.by)}</td>` : '';

      return `<tr><td>${requestedChange(request)}${chartLines(request)}</td>${who}<td class="muted small">${esc(request.reason)}</td><td class="actions">${decide}</td></tr>`;
    })
    .join('');

  return `<div class="card" style="margin-bottom:14px;padding:0"><table><thead><tr><th>Asked for</th>${isAdmin() ? '<th>By</th>' : ''}<th>Why</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>`;
}

/**
 * An admin's Approve and Deny buttons for a request; Deny alone, saying
 * why, when its profile has gone or isn't theirs any more. Where the
 * deployment defines the profiles, nothing is approved here: Done, once
 * its line is in the deployment, and Decline.
 */
function requestButtons(request) {
  const declarative = isDeclarative();
  const deny = `<button class="btn small" data-deny="${esc(request.id)}">${declarative ? 'Decline' : 'Deny'}</button>`;
  if (request.profileGone) {
    return `<span class="muted small">its profile was deleted</span> ${deny}`;
  }
  if (request.notTheirs) {
    return `<span class="muted small">the profile isn't theirs any more</span> ${deny}`;
  }

  if (declarative) {
    return `<button class="btn primary small" data-done="${esc(request.id)}" title="Its line is in the deployment's values">Done</button> ${deny}`;
  }

  return `<button class="btn primary small" data-approve="${esc(request.id)}">Approve</button> ${deny}`;
}

/**
 * Where the deployment defines the profiles, what an admin changes in its
 * values for a request (its chartLines): the lines to add to the profile's
 * allowlist, and any to take out, each block with Copy; or that the
 * allowlist has it already, or why the change can't be made. Nothing
 * otherwise.
 */
function chartLines(request) {
  const lines = request.chartLines;
  if (!lines) {
    return '';
  }

  if (lines.problem) {
    return `<div class="chart-lines muted small">Can't be added: ${esc(lines.problem)}</div>`;
  }
  if (!lines.add.length && !lines.remove.length) {
    return '<div class="chart-lines muted small">The profile\'s allowlist has it already: mark it done.</div>';
  }

  /** One block of lines, with its words above and its Copy button. */
  const block = (words, list) => {
    const joined = list.join('\n');
    return (
      `<div class="muted small">${words}</div>` +
      `<div class="chart-line-block"><pre class="mono small">${esc(joined)}</pre><button class="btn ghost small" data-copy="${esc(joined)}">Copy</button></div>`
    );
  };

  const where = `the <code>allowlist</code> of profile <b>${esc(request.profile)}</b> in the deployment's values (<code>profiles[].allowlist</code>)`;
  let html = '';
  if (lines.add.length) {
    html += block(`Add to ${where}, then deploy:`, lines.add);
  }
  if (lines.remove.length) {
    html += block(lines.add.length ? 'and take out:' : `Take out of ${where}, then deploy:`, lines.remove);
  }

  return `<div class="chart-lines">${html}</div>`;
}

/**
 * The allowlist tab: the add form, the requests waiting, and every entry
 * by section: the profile's own, which one just added joins, then those
 * HardCode provides (every profile's, then the languages' and tools').
 *
 * A provided entry carries a badge where the delete button would be: it
 * comes with every profile, or with its language (Languages / Tools). It
 * can still be switched off, and stays off through updates. A member whose
 * allowlist is an admin's sees the entries without their switches and
 * delete buttons, and so does everyone where the deployment defines the
 * profiles.
 */
function allowlistTab(profile) {
  const readOnly = allowlistRight() === 'none' || isDeclarative();
  let rows = '';
  let lastSection = null;

  for (const entry of profile.allowlist) {
    // A section of the profile's own may share a block's name: where an
    // entry comes from tells them apart.
    const section = `${entry.source}/${entry.section}`;
    if (section !== lastSection) {
      rows += `<tr class="section-row"><td colspan="5">${esc(allowlistSectionTitle(entry))}</td></tr>`;
      lastSection = section;
    }

    // The flag travels with the entry: an SSH entry and the HTTPS entry for
    // the same host are different rules.
    const name = esc(entry.entry);
    const flag = esc(entry.flag);
    const checked = entry.enabled ? 'checked' : '';

    // Where the delete button would be, a provided entry has a badge
    // instead, saying where it comes from.
    let remove = readOnly ? '' : `<button class="btn ghost small icon" data-remove="${name}" data-flag="${flag}" title="Delete">✕</button>`;
    if (entry.source === 'chart') {
      const why = "Comes with every profile on this cluster (the chart's profileDefaults.sharedAllowlist): switch it off here to stop allowing it";
      remove = `<span class="badge language" title="${esc(why)}">chart</span>`;
    } else if (entry.source === 'shared') {
      const why = 'Comes with every profile on this cluster (All allowlists): switch it off here to stop allowing it';
      remove = `<span class="badge language" title="${esc(why)}">shared</span>`;
    } else if (entry.provided && entry.language) {
      const language = languageName(entry.language);
      const why = `Comes with ${language}: switch it off here, or the language off under Languages / Tools`;
      remove = `<span class="badge language" title="${esc(why)}">${esc(language)}</span>`;
    } else if (entry.provided) {
      const why = 'Comes with every profile: switch it off here to stop allowing it';
      remove = `<span class="badge language" title="${esc(why)}">every profile</span>`;
    }

    // A member can't switch on what their rights don't let them add.
    const disabled = readOnly || (!entry.enabled && !mayOpen(entry.flag)) ? 'disabled' : '';

    rows +=
      `<tr class="${entry.enabled ? '' : 'disabled'}">` +
      `<td style="width:48px"><label class="switch"><input type="checkbox" data-toggle="${name}" data-flag="${flag}" ${checked} ${disabled}><span></span></label></td>` +
      `<td class="entry mono">${name}</td>` +
      `<td class="nowrap"><span class="badge">${esc(entry.kind)}</span> ${accessBadge(entry.flag)}</td>` +
      `<td class="muted small">${esc(entry.comment)}</td>` +
      `<td class="actions">${remove}</td></tr>`;
  }

  return `
      ${allowlistForm()}
      ${waitingRequestsCard(profile)}
      ${lanCard(profile)}
      ${directCard(profile)}
      <div class="card" style="padding:0"><table><thead><tr><th></th><th>Entry</th><th>Type / access</th><th>Note</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>`;
}

/**
 * A pin as the last Check found it: its state and what its name resolved
 * to, when that Check was for this profile and the pin still has the
 * address it had then; "unchecked" otherwise, as the profile gives it.
 */
function checkedPin(profileName, pin) {
  const checked = state.lanChecks.profile === profileName ? state.lanChecks.pins[pin.name] : null;
  if (!checked || checked.address !== pin.address) {
    return pin;
  }

  return { ...pin, resolves: checked.resolves, state: checked.state };
}

/** A pin's state on the On your network card, in words. */
function lanStatus(pin) {
  if (pin.problem) {
    return `invalid: ${pin.problem}`;
  }
  if (pin.ignored) {
    return `ignored: ${pin.ignored}`;
  }
  if (pin.state === 'unchecked') {
    return 'not checked';
  }
  if (pin.state === 'moved') {
    return `now resolves to ${pin.resolves.join(', ')}`;
  }
  if (pin.state === 'unresolved') {
    return "ok (doesn't resolve from the admin)";
  }
  return 'ok';
}

/**
 * Why the operator takes none of this profile's pins, when it doesn't: the
 * chart doesn't switch them on, or doesn't list the cluster's own ranges.
 */
function lanOff(view) {
  if (!view.off) {
    return '';
  }
  if (!view.enabled) {
    return '<div class="callout">This cluster doesn\'t let names reach its network: the operator ignores these until the chart sets <code>profileDefaults.lan.enabled</code>.</div>';
  }
  return `<div class="callout">The operator ignores these: ${esc(view.off)}, so that no name can reach the cluster's own API server, pods or nodes.</div>`;
}

/**
 * The On your network card of the allowlist tab: the names this profile
 * lets reach an address on the network, each with its state, and a form to
 * add one. The admin's pod usually can't see that network, so the address
 * is typed, never looked up; the names are looked up only on Check. When
 * the operator takes no pins, it says why.
 */
function lanCard(profile) {
  const view = profile.lan;

  const rows = view.pins
    .map((listed) => {
      const pin = checkedPin(profile.name, listed);

      // A name that moved keeps its address: the move is filled into the
      // form, for someone to look at and save, never followed.
      const move =
        pin.state === 'moved' && !pin.problem
          ? `<button class="btn small" data-lan-move="${esc(pin.name)}" data-address="${esc(pin.resolves[0])}">Move…</button> `
          : '';

      const fixed = allowlistRight() === 'none' || isDeclarative();
      const remove = fixed ? '' : `<button class="btn ghost small icon" data-lan-remove="${esc(pin.name)}" title="Remove">✕</button>`;
      const moveHere = mayOpen('lan') ? move : '';

      return (
        `<tr><td class="entry mono">${esc(pin.name)}</td><td class="mono">${esc(pin.address)}</td>` +
        `<td class="muted small">${esc(lanStatus(pin))}</td>` +
        `<td class="actions">${moveHere}${remove}</td></tr>`
      );
    })
    .join('');

  const off = lanOff(view);
  const empty = '<tr><td colspan="4" class="empty">No name of this profile reaches your network.</td></tr>';
  const check = view.pins.length
    ? '<button class="btn small" data-act="lan-check" title="Look the names up from the admin, as they resolve now">Check</button>'
    : '';

  return `<div class="card" id="lan-card" style="margin-bottom:14px"><h2>On your network</h2>${off}
      <p class="muted small">The proxy refuses names that point inside your own network. A name listed here may reach the address shown, and nothing else on your network.</p>
      ${lanForm()}
      <table><thead><tr><th>Name</th><th>Address</th><th>State</th><th class="actions">${check}</th></tr></thead><tbody>${rows || empty}</tbody></table></div>`;
}

/** An egress option's ports, in a few words: 1433/TCP, or 8000-8010/TCP for a range. */
function egressPorts(option) {
  return option.ports.map((port) => `${port.port}${port.endPort ? `-${port.endPort}` : ''}/${port.protocol}`).join(', ');
}

/**
 * The allowlist tab's card of the profile's egress options: the services
 * in the cluster it reaches directly, not through the proxy, each with the
 * names to reach it by and its ports, and each it names but doesn't get,
 * saying why. Nothing without any.
 */
function directCard(profile) {
  const options = profile.egress || [];
  if (!options.length) {
    return '';
  }

  const rows = options
    .map((option) => {
      if (option.problem) {
        return `<tr><td class="mono">${esc(option.name)}</td><td colspan="3" class="muted small">Left out: ${esc(option.problem)}.</td></tr>`;
      }

      return (
        `<tr><td class="mono">${esc(option.name)}</td><td class="small">${esc(option.description)}</td>` +
        `<td class="mono small">${esc(option.names.join(' ') || 'none')}</td><td class="mono small nowrap">${esc(egressPorts(option))}</td></tr>`
      );
    })
    .join('');

  return `<div class="card" style="margin-bottom:14px"><h2>Direct, not through the proxy</h2>
      <p class="muted small">This profile reaches these services in the cluster directly, from its VS Code container and its Docker containers, by the names and on the ports shown. The proxy doesn't see that traffic: this allowlist doesn't apply to it, and Blocked traffic doesn't show it. An admin chooses them, from the cluster's.</p>
      <table><thead><tr><th>Option</th><th>What it is</th><th>Names</th><th>Ports</th></tr></thead><tbody>${rows}</tbody></table></div>`;
}

/**
 * The On your network card's form, for an account that may let names
 * reach the network: a member who asks can say why, and asks. Nothing
 * for anyone else.
 */
function lanForm() {
  if (!mayOpen('lan')) {
    return '';
  }

  const asking = allowlistRight() === 'ask';
  const reason = asking
    ? '<div class="field grow"><label>Why (for the admin)</label><input type="text" id="lan-reason" placeholder="our git server"></div>'
    : '';

  return `<div class="form-row">
        <div class="field grow"><label>Name</label><input type="text" class="mono" id="lan-name" placeholder="gitlab.example.com" value="${esc(state.lanPrefill.name)}"></div>
        <div class="field"><label>Address</label><input type="text" class="mono" id="lan-address" placeholder="192.168.71.200" value="${esc(state.lanPrefill.address)}"></div>
        ${reason}<button class="btn" data-act="lan-add">${asking ? 'Ask to let it reach that address' : 'Let it reach that address'}</button></div>
      <div class="form-error" id="lan-error"></div>`;
}

// Why the proxy refused, when it said, as Blocked traffic shows it.
const REFUSED_BECAUSE = { 'internal-address': 'resolves to an internal address' };

/**
 * A Blocked traffic row's buttons. An SSH tunnel's "Allow host" fills in
 * its host and port, with ssh; a name refused for pointing inside your
 * network is offered On your network instead, since an entry wouldn't let
 * it through.
 */
function blockedActions(target) {
  // A member who asks asks for them; one who can't, has no buttons.
  const verb = allowlistRight() === 'ask' ? 'Ask for' : 'Allow';

  if (target.reason === 'internal-address') {
    return mayOpen('lan') ? `<button class="btn small" data-allow-lan="${esc(target.host)}">${verb} on your network</button>` : '';
  }

  // "Allow URL" offers the URL's directory, without its scheme.
  const directory = target.url ? target.url.replace(/^https?:\/\//, '').replace(/\/[^/]*$/, '') : '';
  const allowUrl = target.url && mayOpen('') ? `<button class="btn small" data-allow="${esc(directory)}">${verb} URL</button>` : '';

  let host = target.host;
  let flag = '';
  if (target.port) {
    host = target.port === 22 ? target.host : `${target.host}:${target.port}`;
    flag = 'ssh';
  }

  if (!mayOpen(flag)) {
    return allowUrl;
  }

  return `<button class="btn small" data-allow="${esc(host)}" data-flag="${esc(flag)}">${verb} host</button>${allowUrl}`;
}

/** What the Blocked traffic tab's buttons do, in a line above its rows. */
function blockedCallout() {
  const right = allowlistRight();
  if (isAdmin() && isDeclarative()) {
    return "This is what the sandbox was refused. To allow something, add it to the profile's allowlist in the deployment's values.";
  }
  if (right === 'none') {
    return 'This is what the sandbox was refused. An admin decides what it may reach: tell one what it needs.';
  }
  if (right === 'ask' && isDeclarative()) {
    return '"Ask for host" and "Ask for URL" pre-fill the allowlist form; nothing is allowed until you ask there and an admin adds it to the deployment.';
  }
  if (right === 'ask') {
    return '"Ask for host" and "Ask for URL" pre-fill the allowlist form; nothing is allowed until you ask there and an admin approves it.';
  }

  return '"Allow host" and "Allow URL" pre-fill the allowlist form; nothing is allowed until you add it there.';
}

/** The blocked-traffic tab: what the proxy and DNS filter refused, and why when it said. */
function blockedTab() {
  const rows = state.blocked
    .map((target) => {
      const what = target.kind === 'dns' ? 'DNS ' + esc(target.method) : esc(target.method);
      const why = REFUSED_BECAUSE[target.reason] ? `<div class="muted small">${esc(REFUSED_BECAUSE[target.reason])}</div>` : '';

      return (
        `<tr><td><span class="badge ${target.kind === 'dns' ? 'dns' : ''}">${what}</span></td>` +
        `<td class="mono">${esc(target.url || target.target)}${why}</td><td>${esc(target.count)}</td>` +
        `<td class="actions">${blockedActions(target)}</td></tr>`
      );
    })
    .join('');

  const periods = ['10m', '30m', '2h', '24h']
    .map((period) => `<option ${state.since === period ? 'selected' : ''}>${period}</option>`)
    .join('');
  const empty = '<tr><td colspan="4" class="empty">Nothing blocked in this period (or the pods aren\'t running yet).</td></tr>';

  const toolbar =
    `<div class="toolbar"><span class="muted">Refused in the last</span><select id="since">${periods}</select>` +
    `<button class="btn small" data-act="refresh-blocked">Refresh</button></div>`;

  return `${toolbar}
      <div class="callout info">${esc(blockedCallout())}</div>
      <div class="card" style="padding:0"><table><thead><tr><th>What</th><th>Target</th><th>Count</th><th></th></tr></thead><tbody>${rows || empty}</tbody></table></div>`;
}

/**
 * Who may reach a profile through its Ingresses, in a line: its access
 * option, by its description or name (the cluster's default, unless the
 * profile names its own), or why it can't have one. Nothing while the
 * cluster has no access options and the profile names none.
 */
function accessOptionLine(profile) {
  const option = profile.accessOption;
  if (option.problem) {
    return `<div class="callout">No Ingress, VS Code's or the forwards': ${esc(option.problem)}.</div>`;
  }
  if (!option.name) {
    return '';
  }

  const which = option.own ? '' : " (the cluster's default)";
  return `<p class="muted small">Who may reach it through the cluster's Ingress: <b>${esc(option.description || option.name)}</b>${esc(which)}.</p>`;
}

/** The access tab: how to reach the profile's VS Code, and who may through its Ingress. */
function accessTab(profile) {
  const access = profile.access;
  const status = profile.status;

  // The token is a credential: shown only when asked for, never in a
  // link's text. The links still open the real URL.
  const shown = state.showToken ? access.url : maskedUrl(access.url);

  // Without a host of its own, with one another Ingress in the namespace
  // serves (the cluster names every profile's), or with an access option
  // it can't have, a port-forward.
  let why = 'No <code>vscodeHost</code> set';
  if (access.hostTaken) {
    why = `Its address, ${esc(access.hostTaken)}, so it has no Ingress`;
  }
  if (access.accessProblem) {
    why = 'Its access option isn\'t one of the cluster\'s, so it has no Ingress';
  }
  const how = access.host
    ? `<p>Published at <a href="${esc(access.url)}" target="_blank" rel="noopener">${esc('https://' + access.host)}</a> (Ingress). Put TLS and your own sign-in in front of it; the token below is the only protection otherwise.</p>`
    : `<p>${why}: reach it with a port-forward from a machine with cluster access:</p><pre class="mono small">${esc(access.portForward)}</pre><p>then open <a href="${esc(access.url)}" target="_blank" rel="noopener">${esc(maskedUrl(access.url))}</a></p>`;

  return `<div class="card accent"><h2>VS Code</h2>
      ${how}
      ${accessOptionLine(profile)}
      <div class="url-box"><input type="text" class="mono small" readonly value="${esc(shown)}" id="vs-url"><button class="btn small" data-act="toggle-token">${state.showToken ? 'Hide' : 'Show'}</button><button class="btn small" data-act="copy-url">Copy</button></div>
      <div style="margin-top:10px"><button class="btn small" data-act="rotate-token" title="A new token: every copy of this one stops working, and VS Code restarts">New token…</button></div>
      <p class="muted small" style="margin-top:10px">Token secret: <code>${esc(status.tokenSecret || '')}</code> · proxy: <code>${esc(status.proxyURL || '')}</code> · DNS: <code>${esc(status.dnsClusterIP || '')}</code></p></div>`;
}

/**
 * A URL with its token hidden: the token is a credential, and a screen is
 * seen by more than its owner (a screenshot, a shared screen).
 */
function maskedUrl(url) {
  return String(url || '').replace(/([?&]tkn=)[^&#]+/, '$1••••••••');
}

/** The chart's template for every forward's host ({forward} and {name} in it); '' while the cluster serves none. */
function forwardTemplate() {
  return (state.me && state.me.forwardHostTemplate) || '';
}

/** The address the chart's template gives the forward *forward* of a profile called *name*. */
function forwardAddress(name, forward) {
  const host = forwardTemplate().split('{name}').join(name).split('{forward}').join(forward);
  return `https://${host}/`;
}

/**
 * Where a forward is reached, in its row: its address, or why it has none
 * (switched off, or the operator's reason), or, while the cluster serves no
 * forwards, the port-forward that reaches it.
 */
function forwardReach(forward) {
  if (forward.url) {
    return `<a class="mono small" href="${esc(forward.url)}" target="_blank" rel="noopener">${esc(forward.url)}</a>`;
  }
  if (!forward.enabled) {
    return '<span class="muted small">switched off on this profile</span>';
  }
  if (forward.problem) {
    return `<span class="badge bad">not served</span> <span class="muted small">${esc(forward.problem)}</span>`;
  }

  return `<code class="small">${esc(forward.portForward)}</code>`;
}

/**
 * One forward's row: an inherited one (the chart's, or the cluster's shared
 * list's) with its switch and its badge, and a ✕ that puts it back on its
 * port when the profile gave it another; one of the profile's own with ✕.
 * A member sees them without the switch and the buttons, and so does an
 * admin where the deployment defines the profiles.
 */
function forwardRow(forward) {
  const admin = isAdmin() && !isDeclarative();
  const name = esc(forward.name);
  const origin = FORWARD_ORIGINS[forward.source];

  let toggle = '';
  if (origin) {
    toggle = `<label class="switch"><input type="checkbox" data-fw-toggle="${name}" ${forward.enabled ? 'checked' : ''} ${admin ? '' : 'disabled'}><span></span></label>`;
  }

  let port = esc(forward.port);
  if (forward.inheritedPort !== null) {
    port += ` <span class="muted small">(moved from ${esc(forward.inheritedPort)})</span>`;
  }

  let actions = '';
  if (origin) {
    actions = `<span class="badge language" title="${esc(origin.why)}">${esc(origin.badge)}</span>`;
  }
  if (admin && forward.source === 'profile') {
    actions = `<button class="btn ghost small icon" data-fw-remove="${name}" title="Remove">✕</button>`;
  }
  if (admin && forward.inheritedPort !== null) {
    actions += ` <button class="btn ghost small icon" data-fw-remove="${name}" title="Back to port ${esc(forward.inheritedPort)}">✕</button>`;
  }

  return (
    `<tr class="${forward.enabled ? '' : 'disabled'}"><td style="width:48px">${toggle}</td>` +
    `<td class="entry mono">${name}</td><td class="nowrap">${port}</td>` +
    `<td>${forwardReach(forward)}</td><td class="actions nowrap">${actions}</td></tr>`
  );
}

/**
 * The forwards tab's form, an admin's: a name and a port, with the address
 * the name makes as it is typed. A member has a note in its place, and so
 * has an admin where the deployment defines the profiles.
 */
function forwardForm(profile) {
  if (isDeclarative()) {
    return (
      '<div class="callout info">The deployment defines the forwards: this profile\'s are its <code>forwards</code> in the chart\'s values (<code>profiles[]</code>), ' +
      'and those every profile has are <code>profileDefaults.forwards</code>.</div>'
    );
  }
  if (!isAdmin()) {
    return '<div class="callout info">An admin adds forwards, and switches them on and off: a forward publishes a server in the sandbox to whoever reaches its address.</div>';
  }

  const preview = forwardTemplate() ? esc(forwardAddress(profile.name, 'name')) : '';

  return `<div class="card" style="margin-bottom:14px"><div class="form-row">
        <div class="field grow"><label>Name</label><input type="text" class="mono" id="fw-name" placeholder="django"></div>
        <div class="field"><label>Port</label><input type="number" class="mono" id="fw-port" min="1" max="65535" placeholder="9000" style="width:110px"></div>
        <button class="btn primary" data-act="fw-add">Add</button></div>
        <div class="muted small mono" id="fw-address">${preview}</div>
        <div class="form-error" id="fw-error"></div>
        <p class="muted small" style="margin:8px 0 0">A server in the VS Code container, or a port a Docker container publishes (<code>docker run -p</code>), listening on <code>0.0.0.0</code>, not <code>127.0.0.1</code>. A forward has no token: whoever reaches its address reaches the server, unless the cluster's Ingress settings put a sign-in in front of it. A forward every profile has, given another port here, is moved on this profile alone.</p></div>`;
}

/**
 * The forwards tab: the servers in the sandbox that are published at an
 * address of their own, each through the cluster's ingress controller:
 * those every profile has (the chart's, then the cluster's shared list),
 * then the profile's own. While the cluster serves none, it says so, and
 * each row has the port-forward that reaches it instead.
 */
function forwardsTab(profile) {
  const rows = profile.forwards.map((forward) => forwardRow(forward)).join('');
  const empty = '<tr><td colspan="5" class="empty">No forwards: a server in this sandbox is reached with a port-forward.</td></tr>';

  const off = forwardTemplate()
    ? ''
    : '<div class="callout">This cluster serves no forwards: its chart has no <code>forwardHostTemplate</code>. A server in the sandbox is reached with the port-forward each row shows, from a computer with access to the cluster.</div>';

  return `${off}${forwardForm(profile)}
      <div class="card" style="padding:0"><table><thead><tr><th></th><th>Forward</th><th>Port</th><th>Address</th><th></th></tr></thead><tbody>${rows || empty}</tbody></table></div>`;
}

/**
 * The settings tab. Empty fields show the inherited value as a placeholder;
 * left empty, the profile keeps inheriting it. Where the deployment defines
 * the profiles, everyone sees them as they are, with nothing to save or
 * delete.
 */
function settingsTab(profile) {
  const spec = profile.spec;
  const effective = spec.effective;
  const status = `<div class="card" style="margin-top:14px"><h2>Status</h2><pre class="mono small" style="white-space:pre-wrap">${esc(JSON.stringify(profile.status, null, 2))}</pre></div>`;

  if (isDeclarative()) {
    return `<div class="card"><h2>Settings</h2><div class="kv">
      ${readOnlySettings(profile)}
      </div></div>
      ${status}`;
  }

  const settings = isAdmin() ? adminSettings(profile) : readOnlySettings(profile);

  return `<div class="card"><h2>Settings</h2><div class="kv">
      ${settings}
      <div class="k">Suspended</div><div><label class="check"><input type="checkbox" id="st-suspended" ${effective.suspended ? 'checked' : ''}> scale the VS Code container to 0 (keeps its volumes)</label></div>
      </div><div style="margin-top:14px"><button class="btn primary" data-act="save-settings" data-version="${esc(profile.version)}">Save</button></div></div>
      ${status}
      <div class="card" style="margin-top:14px;border-color:rgba(248,113,113,.35)"><h2>Delete profile</h2><p class="muted small">Removes the pods, services, policies, secrets and every volume (home directory included).</p><button class="btn danger" data-act="delete-profile">Delete ${esc(profile.name)}…</button></div>`;
}

/**
 * The owner choice: nobody, or one of the accounts, with *selected* chosen.
 * An owner who has no account (removed since, or the accounts couldn't be
 * read) is there too, chosen, so the form says who it is and saving it
 * leaves them as they are.
 */
function ownerOptions(selected) {
  const nobody = `<option value="" ${selected ? '' : 'selected'}>nobody (admins only)</option>`;
  const people = state.users
    .map((user) => `<option value="${esc(user.email)}" ${user.email === selected ? 'selected' : ''}>${esc(user.email)}${user.role === 'admin' ? ' (admin)' : ''}</option>`)
    .join('');

  const known = state.users.some((user) => user.email === selected);
  const gone = selected && !known ? `<option value="${esc(selected)}" selected>${esc(selected)} (no account)</option>` : '';

  return nobody + gone + people;
}

/**
 * The access choice: the cluster's default (or, without one, the chart's
 * annotations alone), then each of the chart's access options, with
 * *selected* chosen. One the chart doesn't have (removed from it since) is
 * there too, chosen, saying the profile has no Ingress with it.
 */
function accessOptionChoices(selected) {
  const options = state.me.accessOptions || [];
  const label = (option) => (option.description ? `${option.name}: ${option.description}` : option.name);

  const fallback = options.find((option) => option.name === state.me.accessDefault);
  const inherit = fallback ? `the cluster's default (${label(fallback)})` : "none: the chart's Ingress settings alone";

  const known = options.some((option) => option.name === selected);
  const gone = selected && !known ? `<option value="${esc(selected)}" selected>${esc(selected)} (not one of the cluster's: no Ingress)</option>` : '';

  const choices = options.map((option) => `<option value="${esc(option.name)}" ${option.name === selected ? 'selected' : ''}>${esc(label(option))}</option>`).join('');

  return `<option value="" ${selected ? '' : 'selected'}>${esc(inherit)}</option>${gone}${choices}`;
}

/**
 * The settings' access row: an admin's choice of the profile's access
 * option. None while the cluster has no access options and the profile
 * names none: its Ingresses have the chart's settings, as always.
 */
function accessSetting(profile) {
  const own = profile.accessOption.own;
  if (!(state.me.accessOptions || []).length && !own) {
    return '';
  }

  return `<div class="k">Access (Ingress)</div><div><select id="st-access">${accessOptionChoices(own)}</select> <span class="muted small">(who may reach its VS Code and forwards)</span></div>`;
}

/**
 * Boxes for the cluster's egress options, those named in *chosen* ticked,
 * each marked with *attribute* (data-<attribute>="<name>"); and one for
 * each name in *chosen* the cluster doesn't have, ticked, saying it is
 * left out, so that saving keeps it or unticking takes it away.
 */
function egressBoxes(chosen, attribute) {
  const options = state.me.egressOptions || [];
  const box = (name, label, checked) =>
    `<label class="check"><input type="checkbox" data-${attribute}="${esc(name)}" ${checked ? 'checked' : ''}> ${esc(label)}</label>`;

  const known = options.map((option) => {
    const label = option.description ? `${option.name}: ${option.description}` : option.name;
    return box(option.name, label, chosen.includes(option.name));
  });
  const gone = chosen
    .filter((name) => !options.some((option) => option.name === name))
    .map((name) => box(name, `${name} (not one of the cluster's: left out)`, true));

  return `<div class="egress-choices">${known.concat(gone).join('')}</div>`;
}

/** The names of the egress options ticked among the boxes marked *attribute* inside *container*. */
function tickedEgress(container, attribute) {
  const key = attribute.replace(/-([a-z])/g, (_, letter) => letter.toUpperCase());
  return [...container.querySelectorAll(`[data-${attribute}]`)].filter((box) => box.checked).map((box) => box.dataset[key]);
}

/**
 * The settings' egress options: an admin's choice of the cluster's direct
 * paths to services in it. None while the cluster has no egress options
 * and the profile names none.
 */
function egressSetting(profile) {
  const chosen = profile.egress.map((option) => option.name);
  if (!(state.me.egressOptions || []).length && !chosen.length) {
    return '';
  }

  return `<div class="k">Direct egress</div><div>${egressBoxes(chosen, 'egress')}<div class="muted small">Services in the cluster it reaches directly, not through the proxy, which doesn't see that traffic. A change restarts nothing.</div></div>`;
}

/**
 * The egress options ticked in the settings, when they differ from the
 * profile's; undefined when they don't, so that saving the form sends
 * nothing for them.
 */
function changedEgress() {
  const ticked = tickedEgress($('#view'), 'egress');
  const was = state.profile.egress.map((option) => option.name);

  if ([...ticked].sort().join() === [...was].sort().join()) {
    return undefined;
  }

  return ticked;
}

/** An admin's settings of a profile: who owns it, its image, its host and who may reach it, its direct egress, its home volume, its Docker sidecar and its clean-up, the memory limits, and the Secrets its VS Code container takes its environment from. */
function adminSettings(profile) {
  const spec = profile.spec;
  const effective = spec.effective;

  return `<div class="k">Owner</div><div><select id="st-owner">${ownerOptions(profile.owner)}</select> <span class="muted small">(they see and manage it in this portal)</span></div>
      <div class="k">Image</div><div><input type="text" class="mono" id="st-image" value="${esc(spec.image || '')}" placeholder="${esc(effective.image)}" style="width:100%"></div>
      <div class="k">VS Code host (Ingress)</div><div>${hostSetting(profile)}</div>
      ${accessSetting(profile)}
      ${egressSetting(profile)}
      <div class="k">Home volume</div><div><input type="text" class="mono" id="st-home" value="${esc((spec.home && spec.home.size) || '')}" placeholder="${esc(effective.home.size)}" style="width:120px"> <span class="muted small">(an existing volume is grown when its StorageClass allows; it can't shrink)</span></div>
      <div class="k">Docker sidecar</div><div><label class="check"><input type="checkbox" id="st-docker" ${effective.docker.enabled ? 'checked' : ''}> enabled (privileged container)</label></div>
      <div class="k">Docker clean-up</div><div>${pruneSetting(profile)}</div>
      <div class="k">VS Code memory limit</div><div>${memoryLimitField(profile, 'vscode')}</div>
      <div class="k">Docker sidecar memory limit</div><div>${memoryLimitField(profile, 'docker')}</div>
      <div class="k">Environment from Secrets</div><div>${envFromSetting(profile)}</div>
      <div class="k">Setup script</div><div>${setupSetting(profile)}</div>`;
}

/** The names of the Secrets a profile's VS Code container takes its environment from (spec.envFrom), in order. */
function envFromNames(profile) {
  return (profile.spec.envFrom || []).map((item) => item.secret);
}

/**
 * The settings' Secrets for the VS Code container's environment: a box of
 * their names, which are all this page ever has of them. Sent only when
 * it changes (changedEnvFrom).
 */
function envFromSetting(profile) {
  const names = envFromNames(profile).join(' ');
  const label = `hardcode-app.github.io/profile: ${profile.name}`;
  const input = `<input type="text" class="mono" id="st-envfrom" value="${esc(names)}" data-was="${esc(names)}" placeholder="none" style="width:100%">`;

  return `${input}<div class="muted small">Secret names, separated by spaces. Each key becomes a variable of the VS Code container, which restarts. Only Secrets labelled <span class="mono">${esc(label)}</span> are used. A change to a Secret's values takes effect when the container next starts.</div>`;
}

/**
 * The Secrets in the settings' box as the API takes them ([{secret}]),
 * when the box was changed; undefined when it holds what it was drawn
 * with, so that saving the form sends nothing for them.
 */
function changedEnvFrom() {
  const box = $('#st-envfrom');
  const names = box.value.trim().split(/[\s,]+/).filter(Boolean);

  if (names.join(' ') === box.dataset.was) {
    return undefined;
  }

  return names.map((secret) => ({ secret }));
}

/**
 * The settings' setup script: a box of the profile's own (spec.setup),
 * with what it is for and how it went at the last start (setupResult).
 * Sent only when it changes (changedSetup).
 */
function setupSetting(profile) {
  const script = profile.spec.setup || '';
  const minutes = profile.spec.effective.setupTimeoutMinutes;
  // The parser drops a newline straight after <textarea>: this one, so that
  // a script's own first line, blank or not, is kept.
  const box = `<textarea id="st-setup" spellcheck="false" placeholder="none" data-was="${esc(script)}">\n${esc(script)}</textarea>`;
  const hint = `A bash script run at every start of the VS Code container, after its packages and before VS Code, as dev (with sudo) in the home, stopped after ${esc(minutes)} minutes. Only the home and shared folder are kept between starts: check before installing, pin each download's sha256, and allow its hosts. Members see it: no secrets here (use Secrets). A change restarts the container.`;

  return `<div class="setup-script">${box}<div class="muted small">${hint}</div>${setupResult(profile)}</div>`;
}

/**
 * The setup script as it is, for whoever can't change it, with how it
 * went at the last start: the settings' cell itself, so that a long line
 * scrolls inside it rather than widening the page.
 */
function setupView(profile) {
  const script = profile.spec.effective.setup;
  if (!script) {
    return '<div class="setup-script small">none</div>';
  }

  return `<div class="setup-script"><pre class="mono small">${esc(script)}</pre>${setupResult(profile)}</div>`;
}

/**
 * How the setup script went at the VS Code container's last start, as the
 * operator read it from the container's log (status.setup): a line, in
 * red when it failed, timed out or said nothing; '' until the operator
 * has said, and without a script.
 */
function setupResult(profile) {
  const setup = (profile.status || {}).setup;
  if (!setup || !profile.spec.effective.setup) {
    return '';
  }

  const failed = ['failed', 'timedOut', 'unknown'].includes(setup.result);
  const words = setup.result === 'running' ? setup.message : `Last start: ${setup.message}`;

  return `<div class="small setup-result ${failed ? 'failed' : 'muted'}">${esc(words)}</div>`;
}

/**
 * The setup script in the settings' box as the API takes it (null for
 * none), when the box was changed; undefined when it holds what it was
 * drawn with, so that saving the form sends nothing for it.
 */
function changedSetup() {
  const box = $('#st-setup');
  if (box.value === box.dataset.was) {
    return undefined;
  }

  return box.value.trim() ? box.value : null;
}

/**
 * The settings' VS Code host: a box for the profile's own, or, where the
 * chart's template names every profile's, the address it gives, with what
 * became of a host of the profile's own (the operator's note).
 */
function hostSetting(profile) {
  const spec = profile.spec;
  const effective = spec.effective;

  if (!hostTemplate()) {
    return `<input type="text" class="mono" id="st-host" value="${esc(spec.vscodeHost || '')}" placeholder="none: use port-forward" style="width:100%">`;
  }

  const address = effective.vscodeHost ? `https://${effective.vscodeHost}` : 'none';
  const note = effective.vscodeHostNote ? `<div class="muted small">${esc(effective.vscodeHostNote)}</div>` : '';

  return `<span class="mono small">${esc(address)}</span> <span class="muted small">(the cluster names every profile's host)</span>${note}`;
}

/**
 * The Docker sidecar's clean-up of unused images and build cache in the
 * settings, in the words of the command and the app: ticked, after the
 * hours in the box, the profile's own, or, with the box left empty, the
 * cluster's default, which the placeholder and the note show; unticked,
 * they are kept. Sent only when it changes (changedPruneHours).
 */
function pruneSetting(profile) {
  const prune = profile.prune;
  const docker = profile.spec.docker || {};
  const own = docker.pruneHours > 0 ? String(docker.pruneHours) : '';
  const on = prune.hours > 0;

  const unit = prune.default === 1 ? 'hour' : 'hours';
  const fallback = prune.default > 0 ? `${prune.default} ${unit}` : 'never';

  const tick = `<label class="check"><input type="checkbox" id="st-prune" ${on ? 'checked' : ''}> Clean up unused Docker images and build cache after</label>`;
  const box = `<input type="text" class="mono" id="st-prune-hours" value="${esc(own)}" placeholder="${esc(prune.default || '')}" inputmode="numeric" style="width:70px" ${on ? '' : 'disabled'}>`;

  return `<div class="prune-setting">${tick}<span>${box} hours</span><span class="muted small">(empty: the cluster's default, ${esc(fallback)})</span></div>`;
}

/** A container's memory limit as the operator gives it (*container*: vscode, docker); '' for none. */
function memoryLimitOf(profile, container) {
  const block = profile.spec.effective[MEMORY_LIMITS[container].block] || {};
  return (block.limits && block.limits.memory) || '';
}

/**
 * A container's memory limit in the settings: a box with the limit it has,
 * which is sent only when it changes. "No limit" is offered only where the
 * cluster's chart has switched its built-in resources off: while they are
 * on, every container has one, and the box says so.
 */
function memoryLimitField(profile, container) {
  const limit = memoryLimitOf(profile, container);
  const input = `<input type="text" class="mono" id="st-memory-${container}" value="${esc(limit)}" data-was="${esc(limit)}" placeholder="no limit" style="width:120px" ${limit ? '' : 'disabled'}>`;

  if (profile.builtInResources) {
    return `<div class="memory-limit">${input}<span class="muted small">(a size such as 16Gi; the cluster's chart gives every container a memory limit)</span></div>`;
  }

  const none = `<label class="check"><input type="checkbox" id="st-nolimit-${container}" data-no-limit="${container}" ${limit ? '' : 'checked'}> no limit</label>`;
  return `<div class="memory-limit">${input}${none}<span class="muted small">(no limit: it can take all of its node's memory)</span></div>`;
}

/**
 * The settings as they are, for whoever can't change them: a member, whose
 * are an admin's to decide, and everyone where the deployment defines the
 * profiles, when an admin sees the owner and whether it is suspended too.
 */
function readOnlySettings(profile) {
  const effective = profile.spec.effective;
  const host = effective.vscodeHost || 'none: reached with a port-forward';

  const option = profile.accessOption;
  let access = '';
  if (option.problem) {
    access = `<div class="k">Access</div><div class="small">none: ${esc(option.problem)}</div>`;
  } else if (option.name) {
    access = `<div class="k">Access</div><div class="small">${esc(option.description || option.name)}</div>`;
  }

  // Its egress options, by their descriptions: each a path the proxy
  // doesn't see.
  let direct = '';
  if (profile.egress.length) {
    const words = profile.egress.map((option) => {
      if (option.problem) {
        return `${option.name} (left out)`;
      }
      return option.description ? `${option.name}: ${option.description}` : option.name;
    });
    direct = `<div class="k">Direct egress</div><div class="small">${esc(words.join('; '))} <span class="muted">(not through the proxy)</span></div>`;
  }

  let owner = '';
  if (isAdmin()) {
    owner = `<div class="k">Owner</div><div class="small">${esc(profile.owner || 'nobody (admins only)')}</div>`;
  }

  let suspended = '';
  let who = 'An admin decides these.';
  if (isDeclarative()) {
    suspended = `<div class="k">Suspended</div><div class="small">${effective.suspended ? 'yes: the VS Code container is scaled to 0' : 'no'}</div>`;
    who = "The deployment decides these: the profile's entry in the chart's values.";
  }

  return `${owner}<div class="k">Image</div><div class="mono small">${esc(effective.image)}</div>
      <div class="k">VS Code host</div><div class="mono small">${esc(host)}</div>
      ${access}
      ${direct}
      <div class="k">Home volume</div><div class="mono small">${esc(effective.home.size)}</div>
      <div class="k">Docker sidecar</div><div class="small">${effective.docker.enabled ? 'on' : 'off'}</div>
      <div class="k">Docker clean-up</div><div class="small">${esc(profile.prune.words)}</div>
      <div class="k">Memory limits</div><div class="small">VS Code container <span class="mono">${esc(memoryLimitOf(profile, 'vscode') || 'none')}</span>, Docker sidecar <span class="mono">${esc(memoryLimitOf(profile, 'docker') || 'none')}</span></div>
      <div class="k">Environment from Secrets</div><div class="mono small">${esc(envFromNames(profile).join(' ') || 'none')}</div>
      <div class="k">Setup script</div>${setupView(profile)}
      ${suspended}
      <div class="k"></div><div class="muted small">${esc(who)}</div>`;
}

/** One profile: its tabs, and in the header its phase and what can be done with it. */
function profileView() {
  const profile = state.profile;
  if (!profile) return { html: '<div class="empty">Loading…</div>' };

  const tabs = Object.keys(TAB_TITLES)
    .map((tab) => `<button class="tab ${state.tab === tab ? 'active' : ''}" data-tab="${tab}">${TAB_TITLES[tab]}</button>`)
    .join('');

  const bodies = {
    languages: () => languagesTab(profile),
    extensions: () => extensionsTab(profile),
    allowlist: () => allowlistTab(profile),
    blocked: blockedTab,
    forwards: () => forwardsTab(profile),
    access: () => accessTab(profile),
    settings: () => settingsTab(profile),
  };
  const body = bodies[state.tab]();

  // Amber while on its way somewhere; a profile being deleted is going away,
  // which the plain pill says better than a warning.
  let phaseClass = 'warn';
  if (profile.phase === 'Ready') {
    phaseClass = 'ok';
  }
  if (profile.phase === 'Error') {
    phaseClass = 'bad';
  }
  if (profile.phase === 'Deleting') {
    phaseClass = '';
  }

  const openVscode =
    profile.access && profile.access.host
      ? `<a class="btn primary" href="${esc(profile.access.url)}" target="_blank" rel="noopener">Open VS Code ↗</a>`
      : '';

  // Where the deployment defines the profiles, it suspends them too.
  const suspend = isDeclarative() ? '' : `<button class="btn" data-act="toggle-suspend">${profile.suspended ? '▶ Resume' : '■ Suspend'}</button>`;

  return {
    actions: `<span class="pill ${phaseClass}">${esc(profile.phase)}${profile.suspended ? ' · suspended' : ''}</span>
      ${suspend}
      ${openVscode}
      <button class="btn ghost" data-act="back">← Profiles</button>`,
    html: `${outsideDeploymentNote(profile)}<div class="tabs">${tabs}</div>${body}`,
  };
}

/**
 * The ConfigMap the admins' shared list is kept in, ignored where the
 * deployment defines the profiles: a line saying so when there is one,
 * since what it holds reaches no profile. Nothing otherwise.
 */
function ignoredSharedList() {
  if (!state.shared.ignored) {
    return '';
  }

  return '<div class="callout">The ConfigMap <code>hardcode-shared</code> holds entries and forwards of its own, which are ignored: with the profiles defined by the deployment, only the chart\'s apply.</div>';
}

/**
 * The entries every profile has besides HardCode's: the chart's
 * (profileDefaults.sharedAllowlist), as they are, with what of them no
 * profile is given, then the cluster's shared list, each with ✕, and the
 * form that adds one with its access. Every profile allows them, those
 * made later too, unless it switches one off on its Allowlist tab. The
 * entry and access last used are drawn back in, so the form isn't left
 * holding unsaved input that stops the refresh from redrawing it. Where
 * the deployment defines the profiles, the chart's alone.
 */
function bulkView() {
  const declarative = isDeclarative();
  const accesses = [
    ['', 'read-only'],
    ['rw', 'read-write'],
    ['ssh', 'ssh tunnel'],
  ];
  const options = accesses
    .map(([flag, label]) => `<option value="${esc(flag)}" ${state.sharedFlag === flag ? 'selected' : ''}>${esc(label)}</option>`)
    .join('');

  /** One entry's row: the chart's with its badge, the shared list's with ✕. */
  const row = (entry, source) => {
    const name = esc(entry.entry);
    const invalid = entry.invalid ? ' <span class="badge bad" title="No profile is given it">invalid</span>' : '';
    const action =
      source === 'chart'
        ? `<span class="badge language" title="${esc("The chart's profileDefaults.sharedAllowlist: it changes with the chart's values")}">chart</span>`
        : `<button class="btn ghost small icon" data-sa-remove="${name}" data-flag="${esc(entry.flag)}" title="Remove from every profile">✕</button>`;

    return (
      `<tr><td class="entry mono">${name}</td>` +
      `<td class="nowrap"><span class="badge">${esc(entry.kind)}</span> ${accessBadge(entry.flag)}${invalid}</td>` +
      `<td class="muted small">${esc(entry.comment)}</td>` +
      `<td class="actions">${action}</td></tr>`
    );
  };

  const shared = declarative ? [] : state.shared.allowlist;
  const rows = state.shared.chartAllowlist.map((entry) => row(entry, 'chart')).join('') + shared.map((entry) => row(entry, 'shared')).join('');
  const empty = '<tr><td colspan="4" class="empty">No entries every profile has besides HardCode\'s.</td></tr>';

  const callouts = state.shared.chartProblems.map((problem) => `<div class="callout">${esc(problem)}</div>`);
  if (state.shared.problem) {
    callouts.push(`<div class="callout">${esc(state.shared.problem)}</div>`);
  }

  let intro = `Entries here are allowed on <b>every profile</b> (${state.profiles.length}), and on those made later, beside each one's own entries and the ones HardCode provides: the chart's (<code>profileDefaults.sharedAllowlist</code>) first, then those added here. A profile switches one off on its <b>Allowlist</b> tab, as it does one of HardCode's. Each profile's proxy restarts with a change a few seconds after the last one.`;
  let form = `<div class="card" style="margin-bottom:14px"><div class="form-row">
        <div class="field grow"><label>Entry</label><input type="text" class="mono" id="sa-entry" placeholder="github.com/ourcompany · github:ourcompany/tool" value="${esc(state.sharedEntry)}"></div>
        <div class="field"><label>Access</label><select id="sa-flag">${options}</select></div>
        <button class="btn primary" data-act="sa-add">Add to every profile</button></div>
        <div class="form-error" id="sa-error"></div>
        <p class="muted small" style="margin:0">An ssh entry and the HTTPS entry for the same host are separate rules. An entry HardCode or the chart gives every profile already is nothing to add.</p>
        <pre class="mono small" id="sa-result">${esc(state.sharedResult)}</pre></div>`;

  if (declarative) {
    intro = `Entries here are allowed on <b>every profile</b> (${state.profiles.length}), and on those made later, beside each one's own entries and the ones HardCode provides: the chart's <code>profileDefaults.sharedAllowlist</code>. A profile switches one off with an <code>off</code> line in its own allowlist.`;
    form = ignoredSharedList();
  }

  return {
    html: `<div class="callout info">${intro}</div>
      ${callouts.join('')}
      ${form}
      <div class="card" style="padding:0"><table><thead><tr><th>Entry</th><th>Type / access</th><th>Note</th><th></th></tr></thead><tbody>${rows || empty}</tbody></table></div>`,
  };
}

/**
 * The cluster's shared forwards: every profile has them, those made later
 * too, after the chart's and before its own, unless it switches one off.
 * The chart's are listed first, as they are, then the shared ones, each
 * with ✕. The name and port last used are drawn back in, so the form isn't
 * left holding unsaved input. Where the deployment defines the profiles,
 * the chart's alone.
 */
function sharedForwardsView() {
  const declarative = isDeclarative();
  const template = forwardTemplate();
  const shared = state.shared;

  /** One forward's row: its name, its port, its address on a profile, and ✕ or its badge. */
  const row = (forward, source) => {
    const address = template ? forwardAddress('<profile>', forward.name) : '';
    const action =
      source === 'shared'
        ? `<button class="btn ghost small icon" data-sf-remove="${esc(forward.name)}" title="Remove from every profile">✕</button>`
        : `<span class="badge language" title="${esc(FORWARD_ORIGINS.chart.why)}">chart</span>`;

    return `<tr><td class="entry mono">${esc(forward.name)}</td><td>${esc(forward.port)}</td><td class="mono small">${esc(address)}</td><td class="actions">${action}</td></tr>`;
  };

  const own = declarative ? [] : shared.forwards;
  const rows = shared.chartForwards.map((forward) => row(forward, 'chart')).join('') + own.map((forward) => row(forward, 'shared')).join('');
  const empty = '<tr><td colspan="4" class="empty">No forwards every profile has.</td></tr>';

  const callouts = [];
  if (!template) {
    callouts.push('<div class="callout">This cluster serves no forwards: its chart has no <code>forwardHostTemplate</code>. Ask whoever runs it.</div>');
  }
  if (shared.problem) {
    callouts.push(`<div class="callout">${esc(shared.problem)}</div>`);
  }

  let form = `<div class="card" style="margin-bottom:14px"><div class="form-row">
        <div class="field grow"><label>Name</label><input type="text" class="mono" id="sf-name" placeholder="storybook" value="${esc(state.sharedForwardName)}"></div>
        <div class="field"><label>Port</label><input type="number" class="mono" id="sf-port" min="1" max="65535" placeholder="6006" style="width:110px" value="${esc(state.sharedForwardPort)}"></div>
        <button class="btn primary" data-act="sf-add">Add to every profile</button></div>
        <div class="form-error" id="sf-error"></div>
        <pre class="mono small" id="sf-result">${esc(state.sharedForwardResult)}</pre></div>`;
  if (declarative) {
    form = ignoredSharedList();
  }

  return {
    html: `<div class="callout info">Forwards here are on <b>every profile</b> (${state.profiles.length}), and on those made later, each at an address of its own, unless a profile switches one off on its <b>Forwards</b> tab. They reach the profiles within seconds; nothing restarts. A forward has no token: whoever reaches its address reaches the server, unless the cluster's Ingress settings put a sign-in in front of it.</div>
      ${callouts.join('')}
      ${form}
      <div class="card" style="padding:0"><table><thead><tr><th>Forward</th><th>Port</th><th>Address</th><th></th></tr></thead><tbody>${rows || empty}</tbody></table></div>`,
  };
}

/** A request's state, in words: waiting, or who approved or denied it and when. */
function requestState(request) {
  if (request.state === 'pending') {
    return '<span class="badge rw">waiting</span>';
  }

  // Done: an admin added it to the deployment, which defines the profiles.
  const badges = {
    approved: '<span class="badge ro">approved</span>',
    done: '<span class="badge ro" title="Added to the deployment, which defines the profiles">done</span>',
  };
  const badge = badges[request.state] || '<span class="badge">denied</span>';
  return `${badge} <span class="muted small">${esc(request.decidedBy)} · ${esc((request.decidedAt || '').slice(0, 10))}</span>`;
}

/**
 * The members' requests: an admin's page has those waiting, each to
 * approve or deny (or, where the deployment defines the profiles, with the
 * line to add to its values, to mark done or decline), then the latest
 * decided; a member's has their own, with what became of each. The
 * request an email linked to is marked.
 */
function requestsView() {
  const waiting = state.requests.filter((request) => request.state === 'pending');
  const decided = state.requests.filter((request) => request.state !== 'pending');

  /** One request's row; *last* is its decision, or (waiting, for an admin) its buttons. */
  const row = (request, last) => {
    const marked = request.id === state.highlight ? 'highlight' : '';
    const who = isAdmin() ? `<td class="small">${esc(request.by)}</td>` : '';

    return (
      `<tr class="${marked}" id="request-${esc(request.id)}"><td class="mono nowrap">${esc(request.profile)}</td>${who}` +
      `<td>${requestedChange(request)}${chartLines(request)}</td><td class="muted small">${esc(request.reason)}</td>` +
      `<td class="muted small nowrap">${esc((request.createdAt || '').slice(0, 10))}</td><td class="actions">${last}</td></tr>`
    );
  };

  const whoHead = isAdmin() ? '<th>By</th>' : '';
  const head = `<thead><tr><th>Profile</th>${whoHead}<th>Asked for</th><th>Why</th><th>Asked</th><th></th></tr></thead>`;
  const columns = isAdmin() ? 6 : 5;

  const waitingRows = waiting.map((request) => row(request, isAdmin() ? requestButtons(request) : requestState(request))).join('');
  const decidedRows = decided.map((request) => row(request, requestState(request))).join('');
  const none = `<tr><td colspan="${columns}" class="empty">Nothing is waiting.</td></tr>`;

  let callout = 'What you ask for in a profile\'s allowlist waits here until an admin approves or denies it.';
  if (isDeclarative()) {
    callout = 'What you ask for in a profile\'s allowlist waits here until an admin adds it to the deployment, which defines the profiles, or declines it.';
  }
  if (isAdmin()) {
    callout = state.me.mail
      ? 'Members ask for entries here. Every admin is emailed about each new request, with a link to it here.'
      : 'Members ask for entries here. To have every admin emailed about each one too, give the chart an SMTP server (<code>admin.smtp</code>).';
  }
  if (isAdmin() && isDeclarative()) {
    callout += ' The deployment defines the profiles: add a request\'s line to the profile\'s allowlist in its values, deploy, and mark the request done.';
  }

  const history = decided.length
    ? `<div class="group-head"><h2>Decided</h2></div><div class="card" style="padding:0"><table>${head}<tbody>${decidedRows}</tbody></table></div>`
    : '';

  return {
    html: `<div class="callout info">${callout}</div>
      <div class="group-head"><h2>Waiting</h2><span class="muted small">${waiting.length}</span></div>
      <div class="card" style="padding:0"><table>${head}<tbody>${waitingRows || none}</tbody></table></div>
      ${history}`,
  };
}

/** A person's rights, in a few words: an admin's are everything; a member's are listed. */
function rightsSummary(person) {
  if (person.role === 'admin') {
    return '<span class="muted small">everything</span>';
  }

  const rights = person.rights;
  const extras = [];
  if (rights.allowlist !== 'none') {
    if (rights.rw) {
      extras.push('read-write');
    }
    if (rights.ssh) {
      extras.push('ssh');
    }
    if (rights.lan) {
      extras.push('your network');
    }
  }

  const profiles = `${rights.profiles} ${rights.profiles === 1 ? 'profile' : 'profiles'} of their own`;
  const also = extras.length ? `, with ${extras.join(', ')}` : '';
  return `<span class="small">${esc(profiles)} · ${esc(ALLOWLIST_RIGHTS[rights.allowlist])}${esc(also)}</span>`;
}

/** The people: everyone who signs in here, with their role and rights, and how to add, change or remove one. */
function peopleView() {
  const rows = state.users
    .map((user) => {
      const you = user.email === state.me.email ? ' <span class="badge">you</span>' : '';
      const role = user.role === 'admin' ? '<span class="badge rw">admin</span>' : '<span class="badge">member</span>';
      const twoFactor = user.totpEnrolled ? '<span class="badge ro">enrolled</span>' : '<span class="badge rw">pending</span>';

      return (
        `<tr><td>${esc(user.email)}${you}</td><td>${role}</td><td>${rightsSummary(user)}</td>` +
        `<td>${esc(user.profiles)}</td><td>${twoFactor}</td>` +
        `<td class="muted small nowrap">${esc((user.createdAt || '').slice(0, 10))}</td>` +
        `<td class="actions"><button class="btn small" data-edit-user="${esc(user.email)}">Edit…</button> ` +
        `<button class="btn small" data-reset-totp="${esc(user.email)}">Reset 2FA</button> ` +
        `<button class="btn ghost small icon" data-del-user="${esc(user.email)}" title="Remove">✕</button></td></tr>`
      );
    })
    .join('');

  const note =
    '<div class="callout info">Admins can do everything here. A member signs in here too, and sees only the profiles they own: an admin gives them one (its <b>Settings</b>), or they create their own, as many as their rights allow. ' +
    'Everyone enrols an authenticator at their first sign-in; accounts live in the <code>hardcode-admin-users</code> Secret.</div>';

  return {
    actions: '<button class="btn primary" data-act="add-person">＋ Add person</button>',
    html: `${note}
      <div class="card" style="padding:0"><table><thead><tr><th>Email</th><th>Role</th><th>Rights</th><th>Profiles</th><th>2FA</th><th>Added</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>`,
  };
}

// ---------------------------------------------------------------------------
// Dialogs
// ---------------------------------------------------------------------------

/** Show a dialog; *onOpen* wires up its controls. Anything marked data-close closes it. */
function modal(html, onOpen) {
  const card = $('#modal-card');
  card.innerHTML = html;
  frameDialog(card);
  $('#modal').classList.remove('hidden');

  card.querySelectorAll('[data-close]').forEach((button) => {
    button.onclick = closeModal;
  });

  if (onOpen) onOpen(card);
}

function closeModal() {
  $('#modal').classList.add('hidden');
}

/**
 * Puts everything between a dialog's title and its footer (the error line
 * and the buttons at its end) into one .modal-body, which scrolls when the
 * dialog is taller than the window: the title and the buttons stay in view.
 */
function frameDialog(card) {
  const children = [...card.children];

  let first = 0;
  if (children.length && children[0].tagName === 'H2') {
    first = 1;
  }

  let last = children.length;
  while (last > first && children[last - 1].matches('.modal-actions, .form-error')) {
    last -= 1;
  }

  const body = document.createElement('div');
  body.className = 'modal-body';
  card.insertBefore(body, children[last] || null);
  children.slice(first, last).forEach((child) => {
    body.appendChild(child);
  });
}

/** The chart's template for every profile's VS Code host ({name} in it); '' without one. */
function hostTemplate() {
  return (state.me && state.me.vscodeHostTemplate) || '';
}

/** The VS Code host the chart's template gives a profile called *name*. */
function templatedHost(name) {
  return hostTemplate().split('{name}').join(name);
}

/**
 * The languages a new profile starts with: a copy's are its source's; one
 * from the template has the tools and no languages, which are chosen next.
 */
function startingLanguages(source) {
  if (source) {
    const profile = state.profiles.find((candidate) => candidate.name === source);
    return profile ? profile.languages : [];
  }

  return state.catalogue.filter((lang) => lang.kind === 'tool').map((lang) => lang.key);
}

/** The picker's checkboxes for one kind of the catalogue: "language" or "tool". */
function languagePicker(kind) {
  const boxes = state.catalogue
    .filter((lang) => lang.kind === kind)
    .map((lang) => `<label class="check" title="${esc(lang.desc)}"><input type="checkbox" data-pick="${esc(lang.key)}">${esc(lang.name)}</label>`)
    .join('');

  return `<div class="language-picker">${boxes}</div>`;
}

/**
 * The new-profile dialog's admin-only fields: who owns it, who may reach
 * it (its access option, where the cluster has any), and optionally an
 * image and a host name. A member's profile is their own, with the
 * defaults. Where the chart's template names every profile's host, there
 * is no host to give: the dialog shows the address the name makes instead.
 */
function newProfileAdminFields() {
  if (!isAdmin()) {
    return '';
  }

  const access = (state.me.accessOptions || []).length
    ? `<div class="field"><label>Access (who may reach it through the Ingress)</label><select id="np-access">${accessOptionChoices('')}</select></div>`
    : '';

  const egress = (state.me.egressOptions || []).length
    ? `<div class="field"><label>Direct egress (services in the cluster, not through the proxy)</label><div id="np-egress">${egressBoxes([], 'np-egress')}</div></div>`
    : '';

  const host = hostTemplate()
    ? `<div class="field"><label>VS Code address</label><div class="mono small" id="np-address"></div></div>`
    : `<div class="field"><label>VS Code host for an Ingress (optional)</label><input type="text" class="mono" id="np-host" placeholder="team-a.code.example.com"></div>`;

  return `<div class="field"><label>Owner</label><select id="np-owner">${ownerOptions('')}</select></div>
    ${access}
    ${egress}
    <div class="field"><label>VS Code image (optional)</label><input type="text" class="mono" id="np-image" placeholder="registry.example.com/hardcode/vscode:1.0"></div>
    ${host}`;
}

/**
 * The new-profile dialog: a name, where it starts from, the languages and
 * tools it is built around, and for an admin who owns it, and optionally an
 * image and a host name.
 */
function newProfileModal() {
  const sources = state.profiles.map((profile) => `<option value="${esc(profile.name)}">copy of ${esc(profile.name)}</option>`).join('');

  const html = `<h2>New profile</h2><p class="muted small">A complete sandbox: VS Code, rootless Docker, proxy and DNS filter, built around the languages and tools you choose, with its own allowlist and volumes.</p>
    <div class="field"><label>Name</label><input type="text" class="mono" id="np-name" placeholder="team-a"></div>
    <div class="field"><label>Allowlist and settings from</label><select id="np-from"><option value="">the template</option>${sources}</select></div>
    <div class="field"><label>Languages</label>${languagePicker('language')}</div>
    <div class="field"><label>Tools</label>${languagePicker('tool')}</div>
    <p class="muted small" style="margin:0">A language or tool opens its allowlist entries and brings its VS Code extensions, installed in the background; the image decides which toolchains there are.</p>
    ${newProfileAdminFields()}
    <div class="form-error" id="np-error"></div>
    <div class="modal-actions"><button class="btn" data-close>Cancel</button><button class="btn primary" id="np-create">Create</button></div>`;

  modal(html, (card) => {
    const field = (id) => card.querySelector(id);
    const boxes = [...card.querySelectorAll('[data-pick]')];
    const picked = () => boxes.filter((box) => box.checked).map((box) => box.dataset.pick);

    // The picker starts from where the profile starts from, and so does
    // the access option: a copy of a profile only its owner may reach
    // starts the same, rather than on the cluster's default, maybe wider.
    let starting = [];
    const pickStarting = () => {
      starting = startingLanguages(field('#np-from').value);
      boxes.forEach((box) => {
        box.checked = starting.includes(box.dataset.pick);
      });

      const source = state.profiles.find((candidate) => candidate.name === field('#np-from').value);
      const access = field('#np-access');
      if (access) {
        access.innerHTML = accessOptionChoices(source ? source.access : '');
      }

      // The direct paths too: a copy starts with its source's.
      const egress = field('#np-egress');
      if (egress) {
        egress.innerHTML = egressBoxes(source ? source.egress || [] : [], 'np-egress');
      }
    };
    field('#np-from').onchange = pickStarting;
    pickStarting();

    // The address the chart's host template makes of the name, as it is typed.
    const address = field('#np-address');
    if (address) {
      const showAddress = () => {
        const name = field('#np-name').value.trim().toLowerCase() || 'name';
        address.textContent = `https://${templatedHost(name)}`;
      };
      field('#np-name').oninput = showAddress;
      showAddress();
    }

    field('#np-create').onclick = async () => {
      const source = field('#np-from').value;
      const body = { name: field('#np-name').value.trim(), from: source };
      if (isAdmin()) {
        body.owner = field('#np-owner').value;
        body.image = field('#np-image').value.trim();
        if (field('#np-host')) {
          body.vscodeHost = field('#np-host').value.trim();
        }
        if (field('#np-access')) {
          body.access = field('#np-access').value;
        }
        if (field('#np-egress')) {
          body.egress = tickedEgress(card, 'np-egress');
        }
      }

      // A copy left with its source's languages keeps its source's allowlist
      // as it is; other languages, or the template, bring the blocks in step.
      // Without the catalogue there is nothing to choose from: the profile
      // gets the default. (Both lists are in catalogue order.)
      const languages = picked();
      const changed = languages.join() !== starting.join();
      if (state.catalogue.length && (!source || changed)) {
        body.languages = languages;
      }

      let created;
      try {
        created = await api('POST', '/api/profiles', body);
      } catch (error) {
        field('#np-error').textContent = error.message;
        return;
      }

      // The name as the API made it ("Team-A" becomes "team-a"), not as typed.
      closeModal();
      toast(`Profile ${created.name} created; the operator is bringing it up`, 'ok');
      await loadProfiles();
      openProfile(created.name, 'languages');
    };

    field('#np-name').focus();
  });
}

/**
 * The add-or-change dialog for a person: their email and a temporary
 * password when they are new, their role, and a member's rights. With
 * *person*, it changes theirs.
 */
function personModal(person) {
  const rights = person ? person.rights : { profiles: 1, allowlist: 'none', rw: false, ssh: false, lan: false };
  const role = person ? person.role : 'member';

  const allowlistChoices = Object.entries(ALLOWLIST_RIGHTS)
    .map(([key, words]) => `<option value="${key}" ${rights.allowlist === key ? 'selected' : ''}>${esc(words)}</option>`)
    .join('');

  /** A tick for one of the rights that come on top of asking or editing. */
  const tick = (key, words) =>
    `<label class="check"><input type="checkbox" id="pm-${key}" ${rights[key] ? 'checked' : ''}> ${esc(words)}</label>`;

  const identity = person
    ? `<p class="muted small">${esc(person.email)}</p>`
    : `<div class="field"><label>Email</label><input type="email" id="pm-email"></div>
    <div class="field"><label>Temporary password (12+ characters)</label><input type="text" id="pm-password" class="mono"></div>`;

  const html = `<h2>${person ? 'Change a person' : 'Add a person'}</h2>
    ${identity}
    <div class="field"><label>Role</label><select id="pm-role"><option value="member" ${role === 'member' ? 'selected' : ''}>Member: their own profiles</option><option value="admin" ${role === 'admin' ? 'selected' : ''}>Admin: everything</option></select></div>
    <div id="pm-rights">
      <div class="field"><label>Profiles they may create</label><input type="number" id="pm-profiles" min="0" max="100" value="${esc(rights.profiles)}" style="width:100px"></div>
      <div class="field"><label>Their profiles' allowlists</label><select id="pm-allowlist">${allowlistChoices}</select></div>
      <div class="field"><label>When they ask or change, they may also have</label><div class="rights-ticks">${tick('rw', 'read-write entries (uploads, push)')}${tick('ssh', 'ssh tunnels')}${tick('lan', 'names on your network')}</div></div>
    </div>
    <div class="form-error" id="pm-error"></div>
    <div class="modal-actions"><button class="btn" data-close>Cancel</button><button class="btn primary" id="pm-save">${person ? 'Save' : 'Add'}</button></div>`;

  modal(html, (card) => {
    const field = (id) => card.querySelector(id);

    // A member's rights are for members: an admin has every one.
    const showRights = () => field('#pm-rights').classList.toggle('hidden', field('#pm-role').value === 'admin');
    field('#pm-role').onchange = showRights;
    showRights();

    field('#pm-save').onclick = async () => {
      const body = {
        role: field('#pm-role').value,
        rights: {
          profiles: Number(field('#pm-profiles').value),
          allowlist: field('#pm-allowlist').value,
          rw: field('#pm-rw').checked,
          ssh: field('#pm-ssh').checked,
          lan: field('#pm-lan').checked,
        },
      };

      try {
        if (person) {
          await api('PATCH', `/api/users/${encodeURIComponent(person.email)}`, body);
        } else {
          await api('POST', '/api/users', { ...body, email: field('#pm-email').value.trim(), password: field('#pm-password').value });
        }
      } catch (error) {
        field('#pm-error').textContent = error.message;
        return;
      }

      closeModal();
      await reloadUsers();
      toast(person ? 'Saved; it applies at once' : 'Added; they enrol their authenticator at first sign-in', 'ok');
    };

    const first = field('#pm-email') || field('#pm-role');
    first.focus();
  });
}

/** The profile's own allowlist as text, in a modal, saved whole (on the version it was opened at). */
function rawAllowlistModal() {
  const text = state.profile.spec.effective.allowlist;

  // The version the text was taken at. The poll keeps state.profile current
  // while the editor is open, so it can't be read at save time.
  const openedAt = state.profile.version;

  const html = `<h2>Allowlist of ${esc(state.profile.name)}</h2><p class="muted small">The profile's own entries, and an <code>off &lt;entry&gt;</code> line for each provided entry it switches off. The provided entries aren't here: they come with every profile, with its languages and tools, and with this cluster's shared lists (the chart's, and All allowlists), and the Allowlist tab lists them.</p><textarea id="raw-text">${esc(text)}</textarea><div class="form-error" id="raw-error"></div>
    <div class="modal-actions"><button class="btn" data-close>Cancel</button><button class="btn primary" id="raw-save">Save</button></div>`;

  modal(html, (card) => {
    card.querySelector('#raw-save').onclick = async () => {
      let answer;
      try {
        answer = await api('PATCH', profilePath(), { allowlist: card.querySelector('#raw-text').value, version: openedAt });
      } catch (error) {
        card.querySelector('#raw-error').textContent = error.message;
        return;
      }

      closeModal();
      await openProfile(state.profile.name);
      toast(`Allowlist saved${restartNote(answer)}`, 'ok');
    };
  });
}

// ---------------------------------------------------------------------------
// Loading
// ---------------------------------------------------------------------------

/**
 * The list of profiles, fetched again, and the view redrawn unless a form
 * in it holds input. *poll* marks the background refresh's request.
 */
async function loadProfiles(poll = false) {
  state.profiles = await call('GET', '/api/profiles', undefined, { poll });
  if (['profiles', 'bulk', 'shared-forwards'].includes(state.view) && !formDirty()) {
    render();
  }
}

/**
 * Show one profile, at *tab* when one is given (opened from the list, it is
 * its languages); without, at the tab it was showing, as after an edit. It
 * is fetched before the view changes: a profile that can't be opened (the
 * toast says why) leaves the page where it was, with the list still
 * refreshing.
 */
async function openProfile(name, tab) {
  const profile = await call('GET', `/api/profiles/${name}`);

  state.view = 'profile';
  state.profile = profile;
  if (tab) {
    state.tab = tab;
  }
  render();

  if (state.tab === 'blocked') actions['refresh-blocked']();
}

/**
 * Switch one of the open profile's languages or tools on or off. The list
 * sent is made from the profile as it is now, not as the page last drew it,
 * so a switch another admin made meanwhile isn't undone. The operator gives
 * the proxy the language's allowlist entries or takes them away, a few
 * seconds after the last change; the running VS Code container follows
 * with the extensions by itself.
 */
async function setLanguage(key, enabled) {
  const current = await call('GET', profilePath());

  const others = current.languages.filter((lang) => lang.enabled && lang.key !== key).map((lang) => lang.key);
  const languages = enabled ? [...others, key] : others;

  const answer = await call('PATCH', profilePath(), { languages });
  await openProfile(state.profile.name);

  const lang = state.catalogue.find((entry) => entry.key === key);
  let what = enabled ? 'its allowlist entries open' : 'its allowlist entries close';
  what += ' as the proxy restarts';
  if (lang && lang.extensions.length) {
    const how = enabled ? 'installed' : 'removed';
    what += `; its VS Code extensions are ${how} in the background within about a minute`;
  }

  toast(`${languageName(key)} ${enabled ? 'on' : 'off'}: ${what}${restartNote(answer)}`, 'ok');
}

/**
 * One edit of the open profile's own extensions; the answer says what
 * happened, and a change is on its way to the running VS Code container.
 */
async function editExtensions(op, id) {
  const answer = await api('POST', profilePath('/extensions'), { op, id });
  await openProfile(state.profile.name);

  let message = answer.message;
  if (answer.changed) {
    const how = op === 'add' ? 'installs' : 'removes';
    message += `; the VS Code container ${how} it in the background within about a minute`;
  }

  toast(`${message}${restartNote(answer)}`, answer.changed ? 'ok' : '');
}

/**
 * One edit of the open profile's own Ubuntu packages; the answer says what
 * happened, and that the VS Code container restarts for a change.
 */
async function editPackages(op, names) {
  const answer = await api('POST', profilePath('/packages'), { op, names });
  await openProfile(state.profile.name);

  toast(`${answer.message}${restartNote(answer)}`, answer.changed ? 'ok' : '');
}

/**
 * One edit of the open profile's forwards (add, remove, enable, disable);
 * the answer says what happened. Nothing restarts.
 */
async function editForwards(op, name, port) {
  const answer = await api('POST', profilePath('/forwards'), { op, name, port });
  await openProfile(state.profile.name);

  toast(answer.message, answer.changed ? 'ok' : '');
}

/**
 * One edit of the cluster's shared entries (add or remove), then the page
 * drawn again with the list as it is now and what the edit did. A refusal
 * is said beside the form.
 */
async function editSharedAllowlist(op, entry, flag) {
  let answer;
  try {
    answer = await api('POST', '/api/shared/allowlist', { op, entry, flag });
  } catch (error) {
    $('#sa-error').textContent = error.message;
    return;
  }

  // An added entry empties the form, which is then clean again for the
  // refresh; one that changed nothing stays in it.
  if (op === 'add' && answer.changed) {
    state.sharedEntry = '';
    state.sharedFlag = '';
  }

  const restarts = answer.restarts ? " · every profile's proxy restarts with it a few seconds after the last change" : '';
  state.sharedResult = `${answer.message}${restarts}`;
  state.shared = await call('GET', '/api/shared');
  render();
}

/** The All forwards page's result: what the edit did, then where the forward is served, a line per profile. */
function describeSharedForwardResult(answer) {
  const lines = Object.entries(answer.profiles || {}).map(([profile, outcome]) => `  ${profile.padEnd(24)} ${outcome}`);
  return [answer.message, ...lines].join('\n');
}

/**
 * One edit of the cluster's shared forwards (add or remove), then the page
 * drawn again with the list as it is now and what the edit did. A refusal
 * is said beside the form.
 */
async function editSharedForwards(op, name, port) {
  let answer;
  try {
    answer = await api('POST', '/api/shared/forwards', { op, name, port });
  } catch (error) {
    $('#sf-error').textContent = error.message;
    return;
  }

  // An added forward empties the form, which is then clean again for the
  // refresh; one that changed nothing stays in it.
  if (op === 'add' && answer.changed) {
    state.sharedForwardName = '';
    state.sharedForwardPort = '';
  }

  state.sharedForwardResult = describeSharedForwardResult(answer);
  state.shared = await call('GET', '/api/shared');
  render();
}

async function reloadUsers() {
  state.users = await call('GET', '/api/users');
  render();
}

/**
 * The requests, fetched again for the count in the navigation and the
 * Requests page, which is redrawn unless a form in it holds input. *poll*
 * marks the background refresh's request. Nothing for a member who doesn't
 * ask.
 */
async function loadRequests(poll = false) {
  if (!hasRequests()) {
    return;
  }

  state.requests = await call('GET', '/api/requests', undefined, { poll });
  showRequestCount();

  if (state.view === 'requests' && !formDirty()) {
    render();
  }
}

/**
 * Approve, deny or mark done a request (*decision*), then show what it
 * did: the requests again, and the profile when one is open.
 */
async function decideRequest(id, decision) {
  const answer = await call('POST', `/api/requests/${encodeURIComponent(id)}/${decision}`, {});
  const request = answer.request;

  if (decision === 'approve') {
    toast(`Approved ${request.entry} on ${request.profile}${restartNote(answer)}`, 'ok');
  } else if (decision === 'done') {
    toast(`Marked ${request.entry} on ${request.profile} done: the next deploy brings it`, 'ok');
  } else {
    toast(`${isDeclarative() ? 'Declined' : 'Denied'} ${request.entry} on ${request.profile}`, 'ok');
  }

  await loadRequests();
  if (state.view === 'profile' && state.profile) {
    await openProfile(state.profile.name);
  } else {
    render();
  }
}

/**
 * What an allowlist edit's answer means, as a toast: a request made, or
 * the change made (*done*, its words), with what restarts for it.
 */
function allowlistOutcome(answer, done) {
  if (answer.requested) {
    const until = isDeclarative() ? 'an admin adds it to the deployment' : 'an admin approves it';
    toast(`Asked for ${answer.request.entry}: it waits until ${until}`, 'ok');
    loadRequests();
    return;
  }

  toast(`${done}${restartNote(answer)}`, 'ok');
}

/**
 * The memory limits the settings form changes, as the API's memoryLimit
 * takes them: a size, or null for none, by container; only those that
 * differ from what the form was drawn with. A box emptied without ticking
 * "no limit" changes nothing.
 */
function changedMemoryLimits() {
  const changed = {};

  for (const container of Object.keys(MEMORY_LIMITS)) {
    const box = $(`#st-memory-${container}`);
    const none = $(`#st-nolimit-${container}`);
    const was = box.dataset.was;
    const value = none && none.checked ? '' : box.value.trim() || was;

    if (value !== was) {
      changed[container] = value || null;
    }
  }

  return changed;
}

/**
 * The Docker sidecar's clean-up as PATCH /api/profiles/<name> takes it
 * (docker.pruneHours): a number of hours, 0 for never, or null for the
 * cluster's default; undefined when the form has it as it was drawn. Hours
 * that aren't a whole number go as they were typed, and the API says what
 * it takes.
 */
function changedPruneHours() {
  const on = $('#st-prune');
  const box = $('#st-prune-hours');
  const hours = box.value.trim();

  if (on.checked === on.defaultChecked && hours === box.defaultValue) {
    return undefined;
  }

  if (!on.checked) {
    return 0;
  }

  if (!hours) {
    return null;
  }

  return /^\d+$/.test(hours) ? Number(hours) : hours;
}

/**
 * Ask before taking the memory limit away from the containers *names*
 * says: what that lets code in the sandbox do. Resolves to the answer.
 */
function confirmNoMemoryLimit(names) {
  const which = names.join(' and the ');
  const html = `<h2>No memory limit on the ${esc(which)}?</h2><p>Without one, code in the sandbox can use all of its node's memory: a runaway build, a program that leaks or code that means harm can starve the other pods on the node, and Kubernetes evicts pods, this one's or others', when the node runs out.</p><div class="modal-actions"><button class="btn" data-close>Cancel</button><button class="btn danger" id="no-limit-yes">Take the limit away</button></div>`;

  return new Promise((resolve) => {
    modal(html, (card) => {
      card.querySelector('[data-close]').onclick = () => {
        closeModal();
        resolve(false);
      };
      card.querySelector('#no-limit-yes').onclick = () => {
        closeModal();
        resolve(true);
      };
    });
  });
}

// ---------------------------------------------------------------------------
// Actions, by the data-act of the button that starts them
// ---------------------------------------------------------------------------

const actions = {
  'new-profile': newProfileModal,

  // Called with the button, which mustn't land in loadProfiles' *poll*: a
  // click is activity.
  refresh() {
    return loadProfiles();
  },

  back() {
    state.view = 'profiles';
    render();
    loadProfiles();
  },

  'al-raw': rawAllowlistModal,

  async 'fw-add'() {
    const name = $('#fw-name').value.trim();
    const port = Number($('#fw-port').value);

    try {
      await editForwards('add', name, port);
    } catch (error) {
      $('#fw-error').textContent = error.message;
    }
  },

  'sa-add'() {
    state.sharedEntry = $('#sa-entry').value.trim();
    state.sharedFlag = $('#sa-flag').value;

    return editSharedAllowlist('add', state.sharedEntry, state.sharedFlag);
  },

  'sf-add'() {
    state.sharedForwardName = $('#sf-name').value.trim();
    state.sharedForwardPort = $('#sf-port').value.trim();

    return editSharedForwards('add', state.sharedForwardName, Number(state.sharedForwardPort));
  },

  async 'ext-add'() {
    const id = $('#ex-id').value.trim();

    try {
      await editExtensions('add', id);
    } catch (error) {
      $('#ex-error').textContent = error.message;
    }
  },

  async 'pkg-add'() {
    const names = $('#pk-name').value.trim().split(/\s+/).filter(Boolean);

    // Checked here first, with the API's rule, so that a name that isn't
    // one is said next to the form at once.
    const bad = names.find((name) => !PACKAGE_NAME.test(name));
    if (!names.length || bad) {
      $('#pk-error').textContent = bad
        ? `'${bad}' is not an Ubuntu package name: lower-case letters, digits, +, - and ., at least two characters`
        : "Type a package's name, as Ubuntu's archive has it";
      return;
    }

    try {
      await editPackages('add', names);
    } catch (error) {
      $('#pk-error').textContent = error.message;
    }
  },

  async 'al-add'() {
    const entry = $('#al-entry').value.trim();
    const flag = $('#al-flag').value;
    const reason = $('#al-reason') ? $('#al-reason').value.trim() : '';

    let answer;
    try {
      answer = await api('POST', profilePath('/allowlist'), { op: 'add', entry, flag, reason });
    } catch (error) {
      $('#al-error').textContent = error.message;
      return;
    }

    state.prefill = '';
    state.prefillFlag = '';
    await openProfile(state.profile.name);
    allowlistOutcome(answer, `Added ${entry}`);
  },

  async 'lan-add'() {
    const name = $('#lan-name').value.trim();
    const address = $('#lan-address').value.trim();
    const reason = $('#lan-reason') ? $('#lan-reason').value.trim() : '';

    let answer;
    try {
      answer = await api('POST', profilePath('/lan'), { op: 'add', name, address, reason });
    } catch (error) {
      $('#lan-error').textContent = error.message;
      return;
    }

    state.lanPrefill = { name: '', address: '' };
    await openProfile(state.profile.name);
    allowlistOutcome(answer, answer.message);
  },

  // Look the open profile's names on the network up, which the refresh
  // never does: the answer fills in each pin's state, and stays until the
  // next Check or another profile.
  async 'lan-check'() {
    const name = state.profile.name;
    const checked = await call('POST', profilePath('/lan/check'), {});

    const pins = {};
    for (const pin of checked.pins) {
      pins[pin.name] = { address: pin.address, resolves: pin.resolves, state: pin.state };
    }
    state.lanChecks = { profile: name, pins };

    if (state.view === 'profile' && state.profile && state.profile.name === name) {
      render();
    }
  },

  async 'refresh-blocked'() {
    state.blocked = await call('GET', profilePath(`/blocked?since=${state.since}`));
    render();
  },

  'copy-url'() {
    navigator.clipboard.writeText(state.profile.access.url);
    toast('URL copied, token included', 'ok');
  },

  'toggle-token'() {
    state.showToken = !state.showToken;
    render();
  },

  async 'rotate-token'() {
    const name = esc(state.profile.name);
    const html = `<h2>A new VS Code token for ${name}?</h2><p>Every copy of the current token stops working (a screenshot, a shared screen, a browser history), and VS Code restarts with the new one in a few seconds: open windows need the new URL.</p><div class="modal-actions"><button class="btn" data-close>Cancel</button><button class="btn primary" id="rotate-yes">New token</button></div>`;

    modal(html, (card) => {
      card.querySelector('#rotate-yes').onclick = async () => {
        const answer = await call('POST', profilePath('/token'), {});
        closeModal();
        state.showToken = false;
        toast(answer.message, 'ok');
        await openProfile(state.profile.name);
      };
    });
  },

  async 'save-settings'() {
    const body = {
      suspended: $('#st-suspended').checked,
      // The version the form was rendered at, kept in the DOM: the poll moves
      // state.profile on while the form is being filled in.
      version: $('[data-act="save-settings"]').dataset.version,
    };

    // A member's form has the one setting that is theirs.
    if (!isAdmin()) {
      const answer = await call('PATCH', profilePath(), body);
      await openProfile(state.profile.name);
      toast(`Saved${restartNote(answer)}`, 'ok');
      return;
    }

    body.image = $('#st-image').value.trim();
    if ($('#st-host')) {
      body.vscodeHost = $('#st-host').value.trim();
    }

    // The owner, sent only when it changed: saving the form after another
    // admin gave the profile to someone doesn't take it back. The access
    // option the same.
    const owner = $('#st-owner');
    if (owner.value !== (state.profile.owner || '')) {
      body.owner = owner.value;
    }

    const access = $('#st-access');
    if (access && access.value !== state.profile.accessOption.own) {
      body.access = access.value;
    }

    const egress = changedEgress();
    if (egress !== undefined) {
      body.egress = egress;
    }

    // The sidecar's box and its clean-up are drawn from the effective
    // values, which may be the chart's defaults. Each is sent only when it
    // was changed, so saving the form doesn't pin the profile to today's
    // default; the API merges what is sent into the profile's own.
    const docker = $('#st-docker');
    const dockerChanges = {};
    if (docker.checked !== docker.defaultChecked) {
      dockerChanges.enabled = docker.checked;
    }

    const pruneHours = changedPruneHours();
    if (pruneHours !== undefined) {
      dockerChanges.pruneHours = pruneHours;
    }

    if (Object.keys(dockerChanges).length) {
      body.docker = dockerChanges;
    }

    const home = $('#st-home').value.trim();
    if (home) {
      body.home = { size: home };
    }

    // The memory limits, sent only when they changed, as the sidecar's box
    // is: what the form shows is what the containers have, maybe the
    // chart's. Taking one away asks first.
    const memoryLimit = changedMemoryLimits();
    if (Object.keys(memoryLimit).length) {
      body.memoryLimit = memoryLimit;
    }

    // The Secrets, by name, only when the box changed: an empty box takes
    // them all away.
    const envFrom = changedEnvFrom();
    if (envFrom !== undefined) {
      body.envFrom = envFrom;
    }

    // The setup script, only when the box changed: an empty box takes it
    // away.
    const setup = changedSetup();
    if (setup !== undefined) {
      body.setup = setup;
    }

    const takenAway = Object.keys(memoryLimit).filter((container) => memoryLimit[container] === null);
    if (takenAway.length && !(await confirmNoMemoryLimit(takenAway.map((container) => MEMORY_LIMITS[container].name)))) {
      return;
    }

    const answer = await call('PATCH', profilePath(), body);
    await openProfile(state.profile.name);
    toast(`Saved${restartNote(answer)}`, 'ok');
  },

  async 'toggle-suspend'() {
    await call('PATCH', profilePath(), { suspended: !state.profile.suspended });
    await openProfile(state.profile.name);
  },

  async 'delete-profile'() {
    const name = esc(state.profile.name);
    const html = `<h2>Delete ${name}?</h2><p>Its pods, services, secrets and volumes (home directory included) are removed. This can't be undone.</p><div class="modal-actions"><button class="btn" data-close>Cancel</button><button class="btn danger" id="del-yes">Delete</button></div>`;

    modal(html, (card) => {
      card.querySelector('#del-yes').onclick = async () => {
        await call('DELETE', profilePath());
        closeModal();
        toast('Profile deleted', 'ok');
        actions.back();
      };
    });
  },

  'add-person'() {
    personModal(null);
  },
};

// ---------------------------------------------------------------------------
// Wiring the controls of the view on the page
// ---------------------------------------------------------------------------

/** Run *handler* for each element in the view matching *selector*. */
function each(selector, handler) {
  $('#view').querySelectorAll(selector).forEach(handler);
}

/**
 * One allowlist edit to the open profile, then show the result: for a
 * member who asks, switching an entry on is a request, and the switch is
 * drawn off again until an admin approves it.
 */
async function editAllowlist(op, entry, flag) {
  const answer = await call('POST', profilePath('/allowlist'), { op, entry, flag });
  await openProfile(state.profile.name);

  if (answer.requested || answer.changed) {
    allowlistOutcome(answer, `${entry}: ${ALLOWLIST_DONE[op] || op}`);
  }
}

/** The language switches, the package form and ✕ buttons, and the extension form and buttons of a profile's view. */
function bindLanguagesAndExtensions() {
  each('[data-lang]', (toggle) => {
    toggle.onchange = async () => {
      try {
        await setLanguage(toggle.dataset.lang, toggle.checked);
      } catch {
        // The toast said why. Put the switch back where it was drawn, as the
        // allowlist's switches are: left flipped, it counts as unsaved input.
        toggle.checked = toggle.defaultChecked;
      }
    };
  });

  const extensionId = $('#ex-id');
  if (extensionId) {
    extensionId.onkeydown = (event) => {
      if (event.key === 'Enter') {
        actions['ext-add']();
      }
    };
  }

  each('[data-ext-remove]', (button) => {
    button.onclick = async () => {
      try {
        await editExtensions('remove', button.dataset.extRemove);
      } catch (error) {
        toast(error.message, 'error');
      }
    };
  });

  const packageName = $('#pk-name');
  if (packageName) {
    packageName.onkeydown = (event) => {
      if (event.key === 'Enter') {
        actions['pkg-add']();
      }
    };
  }

  each('[data-pkg-remove]', (button) => {
    button.onclick = async () => {
      try {
        await editPackages('remove', [button.dataset.pkgRemove]);
      } catch (error) {
        toast(error.message, 'error');
      }
    };
  });
}

/**
 * The Forwards tab's switches, ✕ buttons and form, with the address its name
 * makes as it is typed, the All forwards page's form and ✕ buttons, and
 * Enter in the All allowlists page's entry.
 */
function bindForwards() {
  each('[data-fw-toggle]', (toggle) => {
    toggle.onchange = async () => {
      try {
        await editForwards(toggle.checked ? 'enable' : 'disable', toggle.dataset.fwToggle);
      } catch (error) {
        // Put the switch back where it was drawn, as the allowlist's are.
        toast(error.message, 'error');
        toggle.checked = toggle.defaultChecked;
      }
    };
  });

  each('[data-fw-remove]', (button) => {
    button.onclick = async () => {
      try {
        await editForwards('remove', button.dataset.fwRemove);
      } catch (error) {
        toast(error.message, 'error');
      }
    };
  });

  each('[data-sf-remove]', (button) => {
    button.onclick = () => editSharedForwards('remove', button.dataset.sfRemove);
  });

  const name = $('#fw-name');
  if (name) {
    name.oninput = () => {
      if (forwardTemplate()) {
        $('#fw-address').textContent = forwardAddress(state.profile.name, name.value.trim().toLowerCase() || 'name');
      }
    };
  }

  // Enter in a form's box adds, as its button does.
  const enterAdds = { '#fw-name': 'fw-add', '#fw-port': 'fw-add', '#sf-name': 'sf-add', '#sf-port': 'sf-add', '#sa-entry': 'sa-add' };
  for (const [selector, action] of Object.entries(enterAdds)) {
    const box = $(selector);
    if (box) {
      box.onkeydown = (event) => {
        if (event.key === 'Enter') {
          actions[action]();
        }
      };
    }
  }
}

/** Wire up the controls of the view just rendered. */
function bind() {
  const buttons = [...$('#view').querySelectorAll('[data-act]'), ...$('#top-actions').querySelectorAll('[data-act]')];
  buttons.forEach((button) => {
    button.onclick = () => actions[button.dataset.act](button);
  });

  each('[data-open]', (row) => {
    row.onclick = () => openProfile(row.dataset.open, 'languages');
  });

  bindLanguagesAndExtensions();

  each('[data-tab]', (tab) => {
    tab.onclick = () => {
      state.tab = tab.dataset.tab;
      render();
      if (state.tab === 'blocked') actions['refresh-blocked']();
    };
  });

  const search = $('#q');
  if (search) {
    search.oninput = () => {
      // Rendering replaces the box; keep the focus and the caret where they were.
      state.query = search.value;
      const caret = search.selectionStart;
      render();
      $('#q').focus();
      $('#q').setSelectionRange(caret, caret);
    };
  }

  const since = $('#since');
  if (since) {
    since.onchange = () => {
      state.since = since.value;
      actions['refresh-blocked']();
    };
  }

  const entry = $('#al-entry');
  if (entry) {
    entry.onkeydown = (event) => {
      if (event.key === 'Enter') actions['al-add']();
    };
  }

  each('[data-toggle]', (toggle) => {
    toggle.onchange = async () => {
      try {
        await editAllowlist(toggle.checked ? 'enable' : 'disable', toggle.dataset.toggle, toggle.dataset.flag);
      } catch {
        // The toast said why. Put the switch back where it was drawn: left
        // flipped it shows a state the allowlist doesn't have, and counts as
        // unsaved input, so the refresh would never redraw it.
        toggle.checked = toggle.defaultChecked;
      }
    };
  });

  each('[data-remove]', (button) => {
    button.onclick = () => editAllowlist('remove', button.dataset.remove, button.dataset.flag);
  });

  bindForwards();

  // "no limit" leaves the memory limit's box out; unticked, it is back,
  // with the limit the container had.
  each('[data-no-limit]', (box) => {
    box.onchange = () => {
      const input = $(`#st-memory-${box.dataset.noLimit}`);
      input.disabled = box.checked;
      if (!box.checked && !input.value) {
        input.value = input.dataset.was;
      }
    };
  });

  // The clean-up's hours are in use only while it is ticked: unticked,
  // unused images and build cache are kept.
  each('#st-prune', (box) => {
    box.onchange = () => {
      $('#st-prune-hours').disabled = !box.checked;
    };
  });

  // The names come from logs the sandbox produced: pre-fill the form for a
  // look, don't allow anything in one click.
  each('[data-allow]', (button) => {
    button.onclick = () => {
      state.prefill = button.dataset.allow;
      state.prefillFlag = button.dataset.flag || '';
      state.tab = 'allowlist';
      render();
      $('#al-entry').focus();
    };
  });

  // The same for On your network: the name, and the address for someone
  // who knows it to type (or the one a moved name now has, to look at).
  each('[data-allow-lan]', (button) => {
    button.onclick = () => {
      state.lanPrefill = { name: button.dataset.allowLan, address: '' };
      state.tab = 'allowlist';
      render();
      $('#lan-address').focus();
    };
  });

  each('[data-lan-move]', (button) => {
    button.onclick = () => {
      state.lanPrefill = { name: button.dataset.lanMove, address: button.dataset.address };
      render();
      $('#lan-address').focus();
    };
  });

  each('[data-lan-remove]', (button) => {
    button.onclick = async () => {
      const answer = await call('POST', profilePath('/lan'), { op: 'remove', name: button.dataset.lanRemove });
      await openProfile(state.profile.name);
      toast(answer.message, 'ok');
    };
  });

  each('[data-sa-remove]', (button) => {
    button.onclick = () => editSharedAllowlist('remove', button.dataset.saRemove, button.dataset.flag);
  });

  each('[data-approve]', (button) => {
    button.onclick = () => decideRequest(button.dataset.approve, 'approve');
  });

  each('[data-deny]', (button) => {
    button.onclick = () => decideRequest(button.dataset.deny, 'deny');
  });

  each('[data-done]', (button) => {
    button.onclick = () => decideRequest(button.dataset.done, 'done');
  });

  // A request's lines for the deployment's values, as they are shown.
  each('[data-copy]', (button) => {
    button.onclick = () => {
      navigator.clipboard.writeText(button.dataset.copy);
      toast('Copied', 'ok');
    };
  });

  each('[data-edit-user]', (button) => {
    button.onclick = () => personModal(state.users.find((user) => user.email === button.dataset.editUser));
  });

  each('[data-reset-totp]', (button) => {
    button.onclick = async () => {
      await call('POST', `/api/users/${encodeURIComponent(button.dataset.resetTotp)}/reset-totp`, {});
      await reloadUsers();
      toast('2FA reset; they enrol again at next sign-in', 'ok');
    };
  });

  each('[data-del-user]', (button) => {
    button.onclick = async () => {
      await call('DELETE', `/api/users/${encodeURIComponent(button.dataset.delUser)}`);
      await reloadUsers();
    };
  });
}

// ---------------------------------------------------------------------------
// The navigation, and start-up
// ---------------------------------------------------------------------------

document.querySelectorAll('.nav-item').forEach((button) => {
  button.onclick = async () => {
    state.view = button.dataset.view;
    state.highlight = '';
    if (state.view === 'users') {
      state.users = await call('GET', '/api/users');
    }
    if (state.view === 'requests') {
      state.requests = await call('GET', '/api/requests');
    }
    if (state.view === 'bulk' || state.view === 'shared-forwards') {
      state.shared = await call('GET', '/api/shared');
    }
    if (state.view !== 'profile') {
      state.profile = null;
    }

    render();
    if (['profiles', 'bulk', 'shared-forwards'].includes(state.view)) {
      loadProfiles();
    }
  };
});

// A click outside the dialog closes it.
$('#modal').onclick = (event) => {
  if (event.target === $('#modal')) closeModal();
};

/**
 * Keep the view current, without ever redrawing over a form someone is
 * filling in. Its requests say they are the poll's: they aren't activity.
 *
 * A profile's extensions installing in the background are followed here
 * too: while a form on the Extensions tab holds input, their status alone
 * is redrawn.
 */
function poll() {
  // A change of role or rights an admin made, and the requests' count in
  // the navigation, on every page.
  refreshMe().catch(() => {});
  loadRequests(true).catch(() => {});

  if (state.view === 'profiles') {
    loadProfiles(true);
    return;
  }

  if (state.view === 'profile' && state.profile) {
    const name = state.profile.name;
    const stillShown = () => state.view === 'profile' && state.profile && state.profile.name === name;

    api('GET', `/api/profiles/${name}`, undefined, { poll: true })
      .then((profile) => {
        // Another profile was opened while this was on its way.
        if (!stillShown()) {
          return;
        }

        state.profile = profile;
        if (state.tab !== 'blocked' && !formDirty()) {
          render();
          return;
        }

        const status = $('#ext-status');
        if (status) {
          status.outerHTML = extensionStatus(profile.extensionStatus);
        }
      })
      .catch((error) => {
        // Deleted elsewhere (another admin, kubectl): back to the list, said
        // once, rather than a failed refresh every ten seconds. Other
        // failures of a background refresh pass quietly; the next one retries.
        if (error.status === 404 && stillShown()) {
          toast(`Profile ${name} no longer exists`, 'error');
          state.view = 'profiles';
          state.profile = null;
          render();
          loadProfiles(true);
        }
      });
  }
}

/**
 * The navigation and the corner for the signed-in account: who it is, and
 * what an admin has that a member doesn't (the API would refuse it anyway).
 */
function showNavigation() {
  $('#me').textContent = state.me.email;
  $('#ns').textContent = `namespace ${state.me.namespace} · ${isAdmin() ? 'admin' : 'member'}`;

  document.querySelectorAll('.admin-only').forEach((element) => element.classList.toggle('hidden', !isAdmin()));
  document.querySelector('[data-view="requests"]').classList.toggle('hidden', !hasRequests());
}

/**
 * The signed-in account as the API has it now, for the refresh: a role or
 * rights an admin changed meanwhile show at once, with the navigation and
 * the view to match (a page that isn't theirs any more leaves for the
 * profiles); signed out, the sign-in form.
 */
async function refreshMe() {
  const me = await api('GET', '/api/me', undefined, { poll: true });
  if (!me) {
    showLogin();
    return;
  }

  const changed = JSON.stringify([me.role, me.rights]) !== JSON.stringify([state.me.role, state.me.rights]);
  state.me = me;
  if (!changed) {
    return;
  }

  showNavigation();

  const adminsOnly = ['users', 'bulk', 'shared-forwards'].includes(state.view);
  if ((adminsOnly && !isAdmin()) || (state.view === 'requests' && !hasRequests())) {
    state.view = 'profiles';
    state.profile = null;
  }
  if (isAdmin()) {
    state.users = await call('GET', '/api/users').catch(() => []);
  }

  if (!formDirty()) {
    render();
  }
}

/**
 * Start up, or start again after signing in: the sign-in form, or the
 * profiles and a refresh every ten seconds. Only one refresh ever runs.
 */
async function boot() {
  state.me = await api('GET', '/api/me');
  if (!state.me) {
    return showLogin();
  }

  showApp();
  showNavigation();

  // The languages and tools never change while the admin runs: read once.
  // Without them (the toast says why) the page still works, with nothing to
  // pick from when making a profile. An admin also reads the accounts, for
  // the owner a profile can be given.
  state.catalogue = await call('GET', '/api/languages').catch(() => []);
  if (isAdmin()) {
    state.users = await call('GET', '/api/users').catch(() => []);
  }
  await loadRequests().catch(() => {});

  // An admin's email links to one request (#request/<id>): the Requests
  // page, with it marked, once signed in.
  const linked = location.hash.match(/^#request\/([A-Za-z0-9_-]+)$/);
  state.view = linked && hasRequests() ? 'requests' : 'profiles';
  state.highlight = linked ? linked[1] : '';

  render();
  await loadProfiles();

  if (state.highlight) {
    const row = document.getElementById(`request-${state.highlight}`);
    if (row) {
      row.scrollIntoView({ block: 'center' });
    }
  }

  clearInterval(state.poller);
  state.poller = setInterval(poll, 10000);
}

boot();
