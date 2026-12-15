/**
 * Loaded before the admin page's app.js when it is rendered for the
 * documentation screenshots: `fetch` answers from fixture data
 * (fixture-data.json, written by fixture-data.py) instead of the API, and
 * `?view=` drives the page to the state being documented:
 *
 *   login | enrol | totp | profiles | profile-languages | profile-extensions |
 *   profile-allowlist | profile-blocked | profile-forwards | profile-access |
 *   profile-settings | bulk | shared-forwards | people | person | requests |
 *   new-profile | raw-allowlist | delete | member-allowlist
 *
 * The member- views are a member's (priya@example.com, who asks for
 * entries); the others an admin's. `requests` is opened as an admin's email
 * links to it, with `#request/<id>` after the address. `&template=` gives
 * the chart's host template (`hardcode-{name}.example.com`), which names
 * every profile's VS Code host. The cluster serves forwards, at the hosts
 * the fixture's forwardHostTemplate makes, and has access options and
 * egress options (team-a has one).
 * `&declarative=1` is a cluster whose deployment defines the profiles
 * (the chart's admin.declarative): its requests carry the lines an admin
 * adds to the deployment's values.
 */
'use strict';

(() => {
  const params = new URLSearchParams(location.search);
  const view = params.get('view') || 'profiles';
  const signedIn = !['login', 'enrol', 'totp'].includes(view);
  const member = view.startsWith('member-');
  const fixture = fetch('/fixture-data.json').then((response) => response.json());

  const vscodeHostTemplate = params.get('template') || '';
  const declarative = params.get('declarative') === '1';
  const you = { email: 'you@example.com', namespace: 'sandbox', role: 'admin', rights: null, mail: true, vscodeHostTemplate, declarative };
  let me = signedIn ? you : null;

  const json = (body, status = 200) =>
    new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

  // The admin API, answered from the fixture.
  window.fetch = async (url, options = {}) => {
    const data = await fixture;
    const path = String(url).split('?')[0];
    const method = (options.method || 'GET').toUpperCase();

    if (path === '/api/me') {
      const forwardHostTemplate = data.forwardHostTemplate;
      if (me && member) {
        const rights = data.member.rights;
        return json({ email: data.member.email, namespace: 'sandbox', role: 'member', rights, mail: true, vscodeHostTemplate, forwardHostTemplate, declarative, accessOptions: null, accessDefault: null, egressOptions: null });
      }
      return json(me && { ...me, forwardHostTemplate, accessOptions: data.accessOptions, accessDefault: data.accessDefault, egressOptions: data.egressOptions });
    }

    if (path === '/api/login') {
      const enrolment = { next: 'enrol', otpauth: data.otpauth, secret: data.secret, qr: data.qr };
      return json(view === 'enrol' ? enrolment : { next: 'totp' });
    }

    if (path === '/api/totp') {
      me = you;
      return json({ ok: true, email: me.email });
    }

    if (path === '/api/logout') {
      me = null;
      return json({ ok: true });
    }

    if (path === '/api/profiles' && method === 'GET') {
      return json(member ? data.profiles.filter((profile) => profile.owner === data.member.email) : data.profiles);
    }
    if (path === '/api/requests') {
      const requests = declarative ? data.declarativeRequests : data.requests;
      return json(member ? requests.filter((request) => request.by === data.member.email) : requests);
    }
    if (path.startsWith('/api/requests/')) return json({ request: data.requests[0], changed: true });
    if (path === '/api/template') return json({ allowlist: data.template });
    if (path === '/api/languages') return json(data.catalogue);
    if (path.endsWith('/extensions')) return json({ changed: true, message: 'added extension' });
    if (path === '/api/shared') return json(data.shared);
    if (path === '/api/shared/allowlist') return json(data.sharedEntryAdded);
    if (path === '/api/shared/forwards') return json(data.sharedForwardAdded);
    if (path.endsWith('/forwards')) return json({ changed: true, message: 'added forward' });
    if (path.endsWith('/blocked')) return json(data.blocked);
    if (path.startsWith('/api/profiles/')) return json(data.profile);
    if (path === '/api/users') return json(data.users);

    return json({ ok: true });
  };

  // -- drive the page to the view being documented

  const $ = (selector) => document.querySelector(selector);

  const waitFor = (condition) =>
    new Promise((resolve) => {
      const timer = setInterval(() => {
        if (condition()) {
          clearInterval(timer);
          resolve();
        }
      }, 50);
    });

  /** The sign-in form, filled in; for enrol and totp, the password step done too. */
  async function signingIn() {
    await waitFor(() => !$('#login').classList.contains('hidden'));
    $('#lg-email').value = 'you@example.com';
    $('#lg-password').value = 'correct horse battery staple';
    if (view === 'login') return;

    $('#lg-submit').click();
    await waitFor(() => !$('#login-step-totp').classList.contains('hidden'));
    $('#lg-code').value = '492817';
  }

  /**
   * All allowlists with an entry added to every profile; All forwards with
   * a forward added to every profile; People; or People with a member's
   * dialog open.
   */
  async function navigation() {
    const pages = { bulk: 'bulk', 'shared-forwards': 'shared-forwards' };
    $(`.nav-item[data-view="${pages[view] || 'users'}"]`).click();

    if (view === 'shared-forwards') {
      await waitFor(() => $('#sf-name'));
      $('#sf-name').value = 'docs';
      $('#sf-port').value = '8080';
      $('[data-act="sf-add"]').click();
      await waitFor(() => $('#sf-result') && $('#sf-result').textContent);
      return;
    }

    if (view === 'bulk') {
      await waitFor(() => $('#sa-entry'));
      $('#sa-entry').value = 'pkg.go.dev';
      $('[data-act="sa-add"]').click();
      await waitFor(() => $('#sa-result') && $('#sa-result').textContent);
      return;
    }

    await waitFor(() => $('[data-reset-totp]'));
    if (view === 'person') {
      $('[data-edit-user="priya@example.com"]').click();
    }
  }

  /**
   * team-a, opened at the tab being documented, with its dialog open for
   * raw-allowlist and delete; for member-allowlist, as its member sees it,
   * with an entry being asked for.
   */
  async function oneProfile() {
    $('[data-open="team-a"]').click();
    await waitFor(() => $('[data-tab]'));

    const tabs = {
      'profile-languages': 'languages',
      'profile-extensions': 'extensions',
      'profile-blocked': 'blocked',
      'profile-forwards': 'forwards',
      'profile-access': 'access',
      'profile-settings': 'settings',
      delete: 'settings',
    };
    const tab = tabs[view] || 'allowlist';
    $(`[data-tab="${tab}"]`).click();
    await waitFor(() => $('.tab.active').dataset.tab === tab && (tab !== 'blocked' || $('#view tbody tr td.mono')));

    // The allowlist scrolled to the cluster's shared entries, which come
    // after HardCode's: the end of those still in view, then the chart's
    // and the shared list's.
    if (view === 'profile-allowlist') {
      const scroller = $('#view');
      const block = [...scroller.querySelectorAll('tr.section-row')].find((row) => row.textContent.includes('every profile on this cluster'));
      scroller.scrollTop += block.getBoundingClientRect().top - scroller.getBoundingClientRect().top - 240;
    }

    if (view === 'raw-allowlist') $('[data-act="al-raw"]').click();
    if (view === 'delete') $('[data-act="delete-profile"]').click();

    if (view === 'member-allowlist') {
      $('#al-entry').value = 'registry.terraform.io';
      $('#al-reason').value = 'the providers our infrastructure code uses';
    }
  }

  window.addEventListener('load', async () => {
    if (!signedIn) {
      await signingIn();
      return;
    }

    // The Requests page opens by itself, from the link in the address.
    if (view === 'requests') return;

    await waitFor(() => $('[data-open]'));
    if (view === 'profiles') return;

    if (['bulk', 'shared-forwards', 'people', 'person'].includes(view)) {
      await navigation();
      return;
    }

    // A new profile from the template, with two languages picked besides
    // the tools it starts with.
    if (view === 'new-profile') {
      $('[data-act="new-profile"]').click();
      $('#np-name').value = 'team-c';
      if ($('#np-host')) {
        $('#np-host').value = 'team-c.code.example.com';
      }
      $('#np-name').dispatchEvent(new Event('input'));
      $('[data-pick="python"]').checked = true;
      $('[data-pick="rust"]').checked = true;
      return;
    }

    await oneProfile();
  });
})();
