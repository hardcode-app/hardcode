# The admin UI and API

The admin UI is where a team's HardCode on [Kubernetes](kubernetes.md) is
run from: create sandboxes (profiles) for people, choose their languages
and tools, decide what each may reach, see what they were refused, hand
out VS Code's address, publish the servers they run, suspend, resume and
delete them, and manage the people who sign in. It is served by the same process as the operator, and
speaks a small JSON API that the page, the end-to-end test and your own
scripts use ([the API](#the-api)).

Two kinds of people sign in. **Admins** can do everything. **Members**
see only the profiles they own, and work on them themselves: an admin
gives them a profile, or they create their own, and an admin decides what
they may do with its allowlist ([People](#people),
[What a member sees](#what-a-member-sees)).

Where the cluster's profiles are defined by its deployment (the chart's
`admin.declarative`), the admin UI shows them and changes none of them
([Where the deployment defines the profiles](#where-the-deployment-defines-the-profiles)).

## Signing in

![Sign-in](images/admin-login.png)

Admins and members sign in the same way.

1. Enter your email and password.
2. **The first time**, the page shows a QR code, and the secret written
   out, for an authenticator app (Google Authenticator, 1Password, Authy,
   …). Scan it, and enter the code the app shows to finish.

   ![Enrolling an authenticator](images/admin-enrol.png)

3. **Every time after that**, enter the current code from your
   authenticator app.

   ![The second factor](images/admin-totp.png)

The code step lasts 5 minutes. After that, or after too many wrong codes,
the page asks for your password again and says why. A session ends after
2 hours without activity, and after 12 hours in any case; a tab left open
doesn't keep it alive.

## Profiles

![Profiles](images/admin-profiles.png)

The list shows every profile with its phase and message from the
operator, who owns it (under its name), its languages (*all* when every
one is on; its tools are on its own page), its image, its allowlist counts
(enabled entries, `rw`, `ssh`) and its age. A profile with egress
options is marked *direct: mssql*: services in the cluster it reaches
directly, a path the proxy doesn't see
([Kubernetes](kubernetes.md#services-in-the-cluster-egress-options)). A profile being deleted shows *Deleting* until Kubernetes has
removed everything it owned; its name is free again after that. Search
filters the list, which refreshes itself every 10 seconds.

### Create a profile

![New profile](images/admin-new-profile.png)

1. Click **＋ New profile**.
2. Give it a **Name**: `a-z`, `0-9` and `-`, up to 32 characters,
   starting with a letter and not ending in `-` (the operator names
   Services after it; capitals are made lowercase).
3. Choose where its **allowlist and settings** come from: the template,
   or a copy of an existing profile (a copy never takes the source's
   Ingress host, fixed token, access option, egress options or Secrets
   for its environment, which are labelled for the source alone).
4. Tick its **languages and tools**. From the template, the five tools
   are ticked and no language: pick the ones the profile is for, and the
   allowlist entries HardCode provides follow them. A copy starts with its
   source's ticked, and keeps its source's allowlist (its own entries, and
   the provided ones it switches off) whatever languages it ends up with.
5. Optionally, give it an **Owner**: the member it is for, who then sees
   and manages it here. With nobody, only admins see it.
6. Where the cluster has access options, choose its **Access**: who may
   reach its VS Code and its forwards through the cluster's Ingress
   ([Settings](#settings)). The cluster's default, or for a copy its
   source's option; you can change either.
7. Where the cluster has egress options, tick its **Direct egress**: the
   services in the cluster it reaches directly, not through the proxy
   ([Settings](#settings)). None, or for a copy its source's; you can
   change either.
8. Optionally, give it a **VS Code image** and a **VS Code host** for an
   Ingress. Where the cluster names every profile's host itself (the
   chart's `vscodeHostTemplate`), the dialog shows the **VS Code address**
   the name makes instead, and refuses a name too long for it.
9. Click **Create**. The operator brings the profile up within seconds.

### A profile's page

Open a profile from the list. The header shows its phase,
**■ Suspend** / **▶ Resume** (scales the VS Code container, the proxy and
the DNS server to zero, keeping their volumes) and **Open VS Code ↗** when
the profile has a host name. Seven tabs follow; a profile opens on its
languages and tools.

#### Languages / Tools

![Languages tab](images/admin-profile-languages.png)

A card for each language, then each tool, with its switch, the toolchain
it stands for, the allowlist entries it **opens** and the VS Code
extensions it **brings** (one too long for the card is cut short with
"…", and its tooltip has it whole).

Switching one sets `spec.languages`, and the operator gives the proxy the
language's entries, or takes them away, restarting it five seconds after
the last change (`spec.allowlist`
isn't touched, and an entry switched off there stays off). Its extensions
follow without a restart: the operator rewrites the profile's extension
list (the `<profile>-vscode-extensions` ConfigMap), the kubelet brings the
change into the running pod, and the VS Code container installs and
removes extensions to match in the background, starting within about a
minute (the **Extensions** tab shows how far it has got).

On Kubernetes, the image (**Settings**) decides which toolchains a VS Code
container actually has. The default image has them all, so a language
switched off still has its compiler there, just not its registries or its
extensions.

**Ubuntu packages**, below the tools, adds packages of the profile's
own: the VS Code container installs them each time it starts, which
makes starting slower, and a change restarts it. For more than packages,
give the profile an image of its own under **Settings**.

The list sent is made from the profile as it is at the moment of the
switch, so another admin's switch meanwhile isn't undone, and a concurrent
allowlist edit is kept (the write is redone on top of it, as single
allowlist edits are). A switch whose write fails goes back.

#### Extensions

![Extensions tab](images/admin-profile-extensions.png)

First, how far the running VS Code container has got with its extensions,
read from the end of its log and kept current by the page's ten-second
refresh: *Installing in the background: 9 of 14 in place* while it works,
*All 14 installed* once it is done, with how many were **refused** (a
publisher without a verified domain) and how many are **to try again**
(they couldn't be installed or checked; the container tries again after
a minute, then less and less often, up to once an hour), each of those
with why, as the container's log said it, or a note that the VS Code
container hasn't reported yet (suspended, or only just started). The log
says why once; when that is too far back for the page to read, the page
says so.

Then what the VS Code container gets, and why: the extensions **every VS
Code container** has, then those of each language and tool that is on; a
line names the ones that are off and would bring some.

Below, **Your extensions**, the profile's own (`spec.extensions`): add one
by its id (`publisher.name`, as the Marketplace shows it), or remove one
with **✕**. Adding one the VS Code container gets anyway changes nothing
and says so (*… already comes with Python*); one of yours that a language
switched on later also brings is marked *already comes with …*; a
language's own extension can't be removed here (*… comes with Python;
switch that off in Languages / Tools to remove it*). Only extensions whose
publisher has a domain the Marketplace has verified are installed: any
other is refused, and the VS Code container's log says so. A change
reaches the running VS Code container within about a minute (the kubelet
updates the ConfigMap in the pod on its own schedule), and it installs or
removes the extension in the background, without a restart.

#### Allowlist

![Allowlist tab](images/admin-profile-allowlist.png)

Every entry, as in the desktop app: the profile's own first, then
HardCode's, then those this cluster gives every profile, grouped by where
they come from. Each has a switch and, for
your own, a delete button; the form at the top adds one
([entries explained](allowlist.md)), or with `github:OWNER/REPO` one
GitHub repository's two entries ([GitHub](github.md)).

- A row's switch and delete button act on that row's rule, so an SSH
  entry and the HTTPS entry for the same host are handled apart; a switch
  whose edit fails goes back to where it was.
- A provided entry has a badge (*every profile*, or its language) where
  the delete button would be: it can be switched off, which writes
  `off <entry>` into `spec.allowlist` and lasts through updates and
  language switches, but not deleted.
- The entries this cluster gives every profile
  ([All allowlists](#all-allowlists)) come last, in two groups: the
  chart's (*Shared by the chart*, each with the badge *chart*), then the
  ones kept on All allowlists (*Shared*, each with the badge *shared*).
  They are switched off and on as HardCode's are, and not deleted here. A
  member switches one back on as their rights let them switch one of
  HardCode's.
- Changes go into `spec.allowlist`, and the operator rolls the profile's
  proxy and DNS server five seconds after the last one, so they are live
  within seconds, and several changes in a row are one restart; there is
  no separate *Apply*. Each change says so: *squid, coredns restart in 5
  seconds*. The profile is *Pending* until the proxy has them.
- Two admins editing the same profile at once can't lose each other's
  edits: every single-entry write names the version it read, and one that
  lost the race is applied again on top of the newer text.
- Requests from the profile's member that wait for an admin are listed
  above the entries, with **Approve** and **Deny**, as on the
  [Requests](#requests) page.
- **On your network** lists the names that may reach an address on the
  network, with a form for a name and its address. **Check** looks the
  names up (a row says *not checked* until then); one marked *now
  resolves to …* has **Move…**, and **✕** removes one. The chart decides
  whether these are used at all; while it doesn't, the card says so
  ([Kubernetes](kubernetes.md)).
- **Direct, not through the proxy**, where the profile has egress
  options, lists the services in the cluster its VS Code container and
  its Docker containers reach directly: each option's description, and
  the names and ports it reaches them by. The proxy doesn't see that
  traffic: this allowlist doesn't apply to it, and **Blocked traffic**
  doesn't show it. An option the cluster no longer has is listed as left
  out, with why ([Kubernetes](kubernetes.md#services-in-the-cluster-egress-options)).

**Edit as text…** opens `spec.allowlist` (the profile's own entries and
its `off` lines; the provided entries aren't in it) for bigger edits. A
`github:OWNER/REPO` line in it, read-only or `rw`, is saved as that
repository's two entries, and `off github:OWNER/REPO` as their two `off`
lines. It is checked before it is saved, and the save carries the version of the
spec the editor was opened at (its `generation`), so if anyone changed the
profile's spec meanwhile it is refused with *changed since you opened it*
rather than overwriting their change (the Settings form does the same);
the operator's status updates don't count as a change. While a form holds
unsaved input, the page's ten-second refresh leaves it alone.

![Editing the allowlist as text](images/admin-raw-allowlist.png)

#### Blocked traffic

![Blocked traffic tab](images/admin-profile-blocked.png)

What this profile's proxy and DNS server refused in the last 10 minutes
to 24 hours, read from their logs and counted by target. **Allow host**
and **Allow URL** fill in the Allowlist tab's form with the name: it came
from the sandbox's own traffic, so it gets a look before it is allowed
([what to ask](staying-safe.md#read-blocked-traffic-before-you-allow-anything)).
A row that says *resolves to an internal address* points inside the
network; **Allow on your network** fills in the On your network form.

#### Forwards

![Forwards tab](images/admin-profile-forwards.png)

The servers in the sandbox that are published at an address of their own:
a dev server in the VS Code container, or a port a Docker container
publishes (`docker run -p`), each listening on `0.0.0.0`
([Kubernetes](kubernetes.md#forwards)). Each row has the forward's name,
its port and its address, which the cluster makes of the forward's name
and the profile's (`django` of `team-a` is
`https://django-team-a.dev.example.com/`).

- First come the forwards every profile has: the chart's (*chart*), and
  the cluster's shared ones from [All forwards](#all-forwards)
  (*shared*). A switch turns one off on this profile, and back on. Giving
  one another port here moves it on this profile alone, and **✕** puts it
  back.
- Then the profile's own: **Name** and **Port**, then **Add**, with the
  address the name makes shown as you type; **✕** removes one.
- A forward that isn't served says why: switched off, or *not served*
  with the operator's reason (a host somebody else has, a port that is the
  pod's own). A name whose address another profile, VS Code or another
  Ingress has already is refused as you add it.
- Where the cluster serves no forwards (its chart has no
  `forwardHostTemplate`), the tab says so, and each row has the
  `kubectl port-forward` that reaches the port instead.

A forward has no token: whoever reaches its address reaches the server,
unless the cluster's Ingress settings put a sign-in in front of it. Only
admins add, switch and remove forwards; a member sees their profile's,
with their addresses. Nothing restarts for a forward.

#### Access

![Access tab](images/admin-profile-access.png)

VS Code's address, with its token hidden (**Show** reveals it; **Copy**
and the links use the whole address), behind the Ingress, or with the
`kubectl port-forward` command to use instead: without a host, or where
the address the cluster gives it is another Ingress's in the namespace
(the tab says whose). Where the cluster has access options, a line says
who may reach it through the Ingress (its access option's description);
a profile whose access option the cluster doesn't have has no Ingress
at all, and the tab says why. **New token…** writes a new
token into the profile's token Secret after asking, so that every copy of
the old one stops working: the operator restarts VS Code with it a few
seconds later (a token the spec fixes, `vscodeToken`, is changed there
instead).
Below: the names of the token Secret, the proxy's address and the DNS
ClusterIP.

#### Settings

![Settings tab](images/admin-profile-settings.png)

- **The owner**: the member the profile belongs to, who sees and manages
  it, or nobody (only admins see it).
- **The image**: empty means the operator's default, shown as the
  placeholder; saving the form with it empty keeps inheriting.
- **The VS Code host** for an Ingress: clearing it removes the Ingress.
  Where the cluster names every profile's host (the chart's
  `vscodeHostTemplate`), this shows the address it gives instead, and
  whether a host of the profile's own is being ignored.
- **The access option**, where the cluster has any: who may reach its VS
  Code and its forwards through the cluster's Ingress, one of the named
  choices the chart gives (*All developers*, *Ryan only*), or the
  cluster's default. Each is a set of the Ingress's settings your ingress
  controller acts on; you choose by name, and nobody sees the settings
  here ([Kubernetes](kubernetes.md#who-may-reach-a-profile-access-options)).
  A profile that names one the cluster no longer has gets no Ingress,
  never the default's, until it is given one that is. Where the cluster's
  Profile CRD is older than the chart, an option can't be kept: saving
  one says so, and every page tells admins until the CRD is applied
  ([Kubernetes](kubernetes.md#running-it-day-to-day)).
- **Direct egress**, where the cluster has egress options: a box for
  each, ticked for the services in the cluster the profile reaches
  directly, not through the proxy (a dev database, say), with its
  description. The chart defines what each reaches; you choose by name
  ([Kubernetes](kubernetes.md#services-in-the-cluster-egress-options)).
  Saved only when changed, and a change restarts nothing. One the cluster
  no longer has stays ticked, marked *left out*, until it is unticked;
  the profile goes without it meanwhile.
- **The home volume's size**: a Kubernetes quantity such as `20Gi` or
  `500Mi`. An existing volume is grown where the StorageClass allows; it
  can't shrink.
- **The Docker sidecar**, switchable at any time. The box shows the value
  in effect, and is saved only when changed, so a profile that inherits
  the chart's default keeps inheriting it.
- **The Docker clean-up**: every hour, the Docker sidecar removes the
  images no container uses (running or stopped) that were built or pulled
  longer ago than this many hours, and the build cache unused that long,
  so that its volume doesn't fill up. It never removes containers,
  volumes or networks. An image someone built and hasn't run goes too,
  and is pulled or built again when next needed. Ticked, it cleans up
  after the hours in the box; with the box empty, after the cluster's
  default, which the box and the note beside it show (the chart's
  `profileDefaults.docker.pruneHours`, 24 hours unless your cluster
  changed it). Unticked, unused images and build cache are kept. Like the
  sidecar's box, it is saved only when changed; the VS Code pod restarts
  with it a few seconds later.
- **The memory limits** of the VS Code container and of the Docker
  sidecar (its containers count against its own): a Kubernetes quantity
  such as `16Gi`, at least `512Mi`, and no less than the memory the
  container asks for (its request). The boxes show the limits in effect,
  and each is saved only when changed; the VS Code pod restarts with it a
  few seconds later. Only the memory limit changes: a profile with
  resources of its own keeps the rest of them, and one without gets the
  ones it had (the chart's) with the new limit, so that it still asks for
  as much as before. **No limit** is there only when the cluster's chart
  has switched the operator's own resources off
  (`profileDefaults.builtInResources: false`); while they are on, every
  container has a memory limit, and the boxes say so. Taking a limit away
  asks first: code in the sandbox can then use all of its node's memory
  ([security](security.md#not-covered)). There are no process limits per
  container on Kubernetes.
- **Environment from Secrets**: the names of Secrets in the cluster's
  namespace, separated by spaces, whose keys become environment variables
  of the VS Code container: a token or a key that shouldn't be kept in
  the profile. Only a Secret labelled `hardcode-app.github.io/profile`
  with the profile's name is used; for any other, or one that doesn't
  exist yet, the operator leaves the VS Code pod as it is (and every other
  change of it waits, a new token too), and the status below says which
  and why
  ([Kubernetes](kubernetes.md#secrets-in-a-profiles-environment)). The
  page has the names alone: it never reads a Secret. It is saved only
  when changed (emptied, the Secrets are taken away), and the VS Code pod
  restarts with it a few seconds later; a change of a Secret's values
  reaches the container at its next start.
- **The setup script**: a bash script the VS Code container runs at every
  start, after its packages and before VS Code, for a tool the Ubuntu
  archive doesn't have, such as a vendor's CLI. It runs as `dev`, with
  `sudo`, in the home, with the container's environment, under `bash
  -euo pipefail`, and is stopped after the cluster's timeout (10 minutes
  unless the chart says otherwise). Only the home and the shared folder
  are kept from one start to the next, so a script checks before it
  installs anything; pin each download's sha256 in it, and add its hosts
  to the allowlist
  ([Kubernetes](kubernetes.md#a-profiles-setup-script) has an example).
  Under it, how it went at the last start: in red when it failed, timed
  out, or the container's log said nothing of it (an image older than
  HardCode's own); VS Code starts either way, and the status below says
  so too. Members see the script: keep secrets out of it, in the Secrets
  above. It is saved only when changed (emptied, it is taken away), and
  the VS Code pod restarts with it a few seconds later.
- **Suspended**.

Then the profile's raw status, and **Delete profile**, which asks first:

![Deleting a profile](images/admin-delete.png)

Deleting removes everything the profile owns, its volumes included.

## All allowlists

![All allowlists](images/admin-bulk.png)

Admins only. The entries **every profile** on this cluster has, those
made later too, beside its own and the ones HardCode provides. First the
chart's (*chart*: `profileDefaults.sharedAllowlist`, which changes only
with the chart's values), with what is wrong with any of its lines;
then the cluster's shared list, which you keep here. **Entry** and
**Access**, then **Add to every profile**, adds one (one there already
with another access gets the new one), or with `github:OWNER/REPO` one
GitHub repository's two entries; **✕** takes one away from every
profile. An *ssh tunnel* entry and the HTTPS entry for the same host are
separate rules, and an entry HardCode or the chart gives every profile
already is nothing to add.

The list is kept in the ConfigMap `hardcode-shared`, beside the profiles,
and isn't copied into them: every profile has it as it is now. A profile
switches one of its entries off on its [Allowlist](#allowlist) tab, as it
does one of HardCode's. After a change, every profile's proxy and DNS
server restart with it a few seconds later, as the page says. Entries
added to each profile before this list existed stay in those profiles.

## All forwards

![All forwards](images/admin-shared-forwards.png)

Admins only. The forwards every profile on this cluster has, those made
later too: the chart's (*chart*, as they are), then the cluster's shared
ones, which you keep here. **Name** and **Port**, then **Add to every
profile**, adds one; **✕** removes one from every profile; adding one
that is there already with another port moves it. The result lists each
profile's address for it, or why it isn't served there (switched off on
that profile, a host somebody else has). A profile switches one off on
its [Forwards](#forwards) tab, and gives one another port there.

The list is kept in the ConfigMap `hardcode-shared`, beside the profiles,
and isn't copied into them: every profile has it as it is now. A name
that would make no address even for the shortest profile name is
refused. The operator applies a change to every profile at once; nothing
restarts.

## Requests

![Requests](images/admin-requests.png)

What members have asked to allow. **Waiting** lists the requests no admin
has decided yet, newest first: the profile, who asked, the entry and its
access (or a name and the address it should reach), and why they said they
need it. **Approve** makes the change, as if you had added it on the
profile's Allowlist tab, and the proxy restarts with it a few seconds later; **Deny**
changes nothing. Either way the member sees what became of it. **Decided**
lists the latest decisions, and who made them.

The count beside **Requests** in the navigation says how many are waiting.

When the chart has an SMTP server (`admin.smtp`), every admin also gets an
email about each new request, with a link to it here. The link opens this
page with the request marked, once you have signed in: approving or denying
always takes a signed-in admin, never the link alone. Without an SMTP
server, requests are only shown here.

A request for a profile someone has since deleted with `kubectl`, or given
to someone else, can only be denied: it says so instead of **Approve**. Deleting a profile here forgets the requests waiting for it.

Where the deployment defines the profiles, nothing is approved here: each
waiting request shows the line to add to that profile's allowlist in the
deployment's values, with **Copy**, and **Done** and **Decline**
([below](#where-the-deployment-defines-the-profiles)).

## People

![People](images/admin-people.png)

Everyone who signs in here, with their role, their rights, how many
profiles they own and whether they have enrolled their authenticator.

**＋ Add person** asks for an email, a temporary password (12 characters
or more) and a role: a **member** (their own profiles) or an **admin**
(everything). They enrol their authenticator app when they first sign in.
**Edit…** changes someone's role, or a member's rights:

![Changing a person](images/admin-person.png)

- **Profiles they may create**: how many of their own, 0 for none (an
  admin can still give them one). Profiles an admin gives them count
  towards it too.
- **Their profiles' allowlists**:
  - *only an admin changes the allowlist*: they see it, and can't change it.
  - *asks for entries; an admin approves each*: what they add waits on the
    [Requests](#requests) page.
  - *changes the allowlist at once*: what they add is added.
- **When they ask or change, they may also have** read-write entries,
  ssh tunnels, and names on your network. Without a tick, they can't add
  that kind of entry at all, not even by asking.

Changes apply at once, and the person's page follows within ten seconds. **Reset 2FA** makes someone
enrol again; **✕** removes a person. Removing a member leaves their
profiles as they are, with their email as the owner, for an admin to give
to someone else or delete. The last admin can't be removed or made a
member.

Removing a person ends their sessions at once, and so do a password
change (except for the session that made it) and a 2FA reset.

## What a member sees

![A member's Allowlist tab](images/admin-member-allowlist.png)

A member's navigation has **Profiles**, and **Requests** when they ask for
entries. Their profile list has only the profiles they own; anyone else's
isn't there for them at all. On their own profiles they can:

- suspend and resume them, and delete them;
- create new ones, as many as their rights allow: from the template, or as
  a copy of one of their own, which takes its allowlist, languages,
  extensions and packages, and the chart's defaults for the rest;
- switch languages and tools on and off, and add extensions and Ubuntu
  packages;
- open VS Code, copy its address and give it a new token;
- see **Blocked traffic**;
- change the allowlist as their rights allow. Switching an entry off, or
  deleting one of the profile's own, is always at once for a member who
  asks or changes; what they add waits for an admin when they ask. A
  member who asks can say why, which the admins see.

The image, the VS Code host, who may reach it (its access option, by
its description), its direct egress (each option's description, names
and ports), the forwards, the volumes, the Docker sidecar and its
clean-up, the memory limits, the Secrets of its environment (shown by
name), the setup script (shown as it is, with how it went at the last
start) and the owner are an admin's: a member's
Settings tab shows them, and has only **Suspended** to change; their
**Forwards** tab shows the forwards and their addresses, without the
switches and buttons. **All allowlists**, **All forwards** and **People**
aren't there for them.

Switching a language or tool on opens the entries HardCode provides for
it, whatever the member's allowlist rights: those are HardCode's own
list. Claude Code's and Codex's include read-write entries for their own
services ([security](security.md#the-admin-ui)).

## Where the deployment defines the profiles

![Requests, where the deployment defines the profiles](images/admin-declarative-requests.png)

On a cluster deployed from infrastructure code, the chart can be the only
place a profile's settings come from (`admin.declarative`,
[Kubernetes](kubernetes.md#profiles-defined-by-the-deployment)). Every
page about the profiles then starts with *Profiles are defined by the
deployment*, and shows them as they are:

- Nothing here changes a profile: there is no **＋ New profile**,
  **Suspend**, **Save** or **Delete**, and no switch, form or **✕** on a
  profile's tabs. The same goes for **All allowlists** and **All
  forwards**, which show the chart's entries and forwards. A list kept
  there from before is ignored, and the page says so.
- **Requests** still come in, from members who ask or who could change
  the allowlist themselves, and every admin is still emailed. Each one
  waiting shows the exact line to add to that profile's `allowlist` in
  the deployment's values (or to take out, for an entry switched back
  on), with **Copy**. Add it, deploy, then click **Done**; the member sees
  it done. **Decline** says no. Once the deployment has the line, the
  request says so.
- What changes no profile still works: opening VS Code, **New token…**,
  **Blocked traffic**, **Check** on *On your network*, and **People**.
- A profile the deployment didn't make (made here or with `kubectl` before
  the switch) is marked *not in the deployment's values*, in the list of
  profiles and on its page: it still runs, and nothing here changes or
  deletes it. Move it into the chart's values, or delete it with `kubectl`
  ([Kubernetes](kubernetes.md#switching-it-on-where-profiles-exist-already)).

## Reference

### How sign-in is protected

- **Passwords** are stored as scrypt hashes (N=2¹⁵, r=8, p=1, 16-byte
  salt). A password is hashed at most twice at a time, the other sign-ins
  waiting their turn: each hash takes 32 MB, and eight at once (the
  server's threads) were the container's whole 256 MiB. An unknown email
  costs the same password check as a wrong password, so response times
  don't reveal which accounts exist.
- **Codes** are TOTP, RFC 6238 (SHA-1, 6 digits, 30 s, one step of drift
  accepted), and **a code is accepted once**: the step it was used for is
  remembered. A code is used up in the same write that checks it, so two
  requests carrying the same code can't both get in.
- **The session cookie** (`hc_session`) is `HttpOnly`, `SameSite=Strict`
  and `Secure` according to `COOKIE_SECURE`; it lives 12 hours and
  expires after 2 hours idle. The page's own ten-second refresh isn't
  activity: it sends `X-HardCode-Poll: 1`, so a tab left open times out
  too.
- **The code step** (the password-only stage) lives 5 minutes and is
  thrown away after **5 wrong codes**, and the account itself allows **15
  wrong codes per 15 minutes across challenges**: signing in with the
  password again doesn't buy more guesses.
- **Failed passwords**: eight from one address for one account within 15
  minutes block that pair, and 40 from anywhere block the account, for
  the rest of the window. The address is the connection's, unless it came
  from a proxy listed in `admin.trustedProxies` (`TRUSTED_PROXIES`); then
  it is taken from `X-Forwarded-For`, read from the right: past the
  proxies listed, the next address is the client's, as the first of them
  saw it (anything to its left is whatever the client sent, so it never
  counts).
- **Writing requests** must carry a JSON content type and come from the
  page's own origin (`Origin` / `Sec-Fetch-Site` are checked), which keeps
  cross-site and sibling-subdomain requests out; the page refuses to be
  framed.
- **Revocation is immediate**: removing an admin ends their sessions, and
  so do a password change (except the session that made it) and a 2FA
  reset; every request checks again that the account still exists with
  the credentials the session was created under. Sessions are kept in
  memory (the admin runs as one gunicorn worker), so a restart signs
  everyone out.

Accounts, admins' and members', live in the `hardcode-admin-users` Secret
(`users.json`) in the release's namespace, each with its `role` and a
member's `rights`. Every change to it is written with the version it was
read at (and refused and redone if the Secret moved meanwhile), and the
admin's own writes are serialised, so concurrent account changes can't
undo each other. The bootstrap admin from the chart's values is created
only while that list is empty.

### Members and requests

- **A profile is a member's** when its `spec.owner` is their email. Every
  request about a profile checks it: another's profile is `404` to a
  member, as if it weren't there, and an admin's route (the forwards, the
  shared list, the accounts, approving and denying) is `403`. The account
  is read on every request, so a change of role or rights applies at
  once.
- **What a member may change**: `PATCH /api/profiles/{name}` with
  `suspended` or `languages`; anything else (`image`, `vscodeHost`, the
  volumes, `docker`, `resources`, `env`, `envFrom`, `setup`, the allowlist
  as text, `owner`, …) is `403`. A new profile of theirs is theirs, can't be given an image,
  a host or an owner, and is counted and created under one lock, so two at
  once can't both take the last one their limit allows. A copy of one of
  theirs takes only what they may set themselves (`allowlist`,
  `languages`, `extensions`, `packages`), so an admin's settings for one
  profile (the Docker sidecar, a mount, the environment, the setup
  script) stay that profile's.
- **A profile given away meanwhile** isn't written to. Every write about a
  member's profile is made on the version that was checked to be theirs,
  conditionally on it: when the profile changed (given to someone else,
  say), the write is refused, the profile read again and checked again,
  and so it is `404` to them. Deleting is conditional the same way, on the
  profile's uid and version. A new token is asked for on the profile
  first, as the `hardcode-app.github.io/token-rotated-at` annotation
  written on the version checked to be theirs, and only then written into
  the token Secret the profile owns (not one an earlier profile of the
  name left). An approval checks the profile is still the asker's on the
  version it writes.
- **What an allowlist edit opens** is judged by what the proxy would be
  given, not by what the request says: the profile's own allowlist before
  and after the edit, with its languages' entries. Each entry the edit
  would allow that wasn't allowed (read-only where the same entry was
  read-write doesn't count) needs the member's allowlist right, and a
  read-write, ssh or network one its tick. So switching on
  `github:OWNER/REPO`, or one entry switched off by an admin, needs the
  `rw` tick when those entries are read-write. The comparison is made
  under the profile's languages and under every language, since a member
  may switch languages: taking away an admin's `off` line counts while
  its language is off too. The flag is `""`, `rw` or `ssh` for every op,
  and a switch's request keeps only whether it is the ssh rule. An edit
  that opens nothing
  (switching off, deleting) is made at once for a member who asks or
  edits; under *ask*, one that opens something becomes a request, and is
  checked again on the text it is finally made on.
- **Requests** are kept in the `hardcode-admin-requests` Secret
  (`requests.json`), versioned as the accounts are. A request records the
  edit to make (`op`, `entry`, `flag`, or a name and `address`) and what
  it would open (`access`), which is what the admins are shown. Asking for
  the same change again, as the same person, is the request already
  waiting; someone else's for it is a request of their own. A member has at
  most 20 waiting and everyone 150; a request is at most 2 KB as stored
  (its reason at most 500 characters), and the latest 100 decided
  requests are kept, so the Secret stays well under the 1 MiB Kubernetes
  allows one. An approval for a profile that has gone, or that no longer
  belongs to the member who asked, is refused before anything is marked.
  Otherwise approving marks the request first, so a second admin can't
  decide it meanwhile; if the edit then can't be made, the request waits
  again.
- **Declarative mode** (`admin.declarative`, the environment's
  `DECLARATIVE=1`): every endpoint that writes a Profile's spec or the
  shared lists is `403` (*this cluster's profiles are defined by its
  deployment (the chart's admin.declarative): change them in the chart's
  values*), whoever asks, once they are signed in: making, changing and
  deleting profiles, their extensions, packages and forwards, an admin's
  allowlist and network edits, the shared lists, and approving a request.
  A member's allowlist or network edit that would open something becomes
  a request under either right, *ask* or *edit*; any other that would
  write the spec is `403`. A new token writes only the profile's
  annotation and its token Secret, and stays. Each waiting request an
  admin lists carries `chartLines`: the lines the edit an approval would
  make adds to the profile's allowlist as it is now (`add`) and takes out
  of it (`remove`), written as the allowlist writes them, or why it
  can't be made (`problem`). `POST /api/requests/{id}/done` marks one
  done; elsewhere it is `400`. The admin and the operator read no
  `hardcode-shared`.
- **Emails** are sent with Python's `smtplib`, one per admin, in a thread
  of their own, so no request waits for the server; a failure is logged
  (`couldn't email the admins about request …`). TLS is checked against
  the image's certificates. The link is `ADMIN_URL/#request/<id>`: it
  only opens the page, and the page asks for a sign-in first.

### The API

All paths are relative to the admin Service. Request and response bodies
are JSON; every `POST`, `PATCH` and `DELETE` must send `Content-Type:
application/json` (`415` otherwise, even without a body) and, from a
browser, come from the admin's own origin (`403` otherwise). A body is
at most 1 MiB, signing in included (`413` otherwise: anyone who can reach
the sign-in page could otherwise have the admin read as much as they
send). Errors are `{"error": "…"}` with the status codes below. Everything except
`/healthz`, `/api/login`, `/api/totp` and `/api/me` needs a fully
signed-in session; a session whose account was removed or had its
credentials changed gets `401`. A member gets `403` for a route that is
an admin's alone, and `404` for a profile that isn't theirs
([members and requests](#members-and-requests)). A request carrying
`X-HardCode-Poll: 1` (the page's background refresh sends it) doesn't
count as activity for the idle timeout. The answer to a change that
restarts pods says which, and when: `restarts` (`vscode`, `squid`,
`coredns`) and `due` (seconds since the epoch, five seconds on, as the
operator applies a profile's changes five seconds after its last). In
declarative mode every write of a profile's spec or of the shared lists
is `403` ([members and requests](#members-and-requests)).

| Method and path | Body | Response |
|---|---|---|
| `POST /api/login` | `{email, password}` | `{"next": "totp"}` or, when not yet enrolled, `{"next": "enrol", "otpauth", "secret", "qr"}` (an SVG data URL); sets the cookie. `401` wrong, `429` throttled |
| `POST /api/totp` | `{code}` | `{"ok": true, "email"}`; `401` `wrong code` for a wrong or already-used code (the fifth wrong one ends the challenge: sign in again), any other `401` (`sign in first` once the 5-minute challenge has expired) means the challenge is over |
| `POST /api/logout` | `{}` | `{"ok": true}` |
| `GET /api/me` | | `{"email", "namespace", "role": "admin"\|"member", "rights", "mail", "vscodeHostTemplate", "forwardHostTemplate", "declarative", "accessOptions", "accessDefault", "egressOptions", "crdProblem"}` or `null`; `rights` is a member's (`null` for an admin), `mail` whether new requests are emailed to the admins, `vscodeHostTemplate` the chart's template for every profile's VS Code host (`""` without one), `forwardHostTemplate` its template for every forward's (`""`: the cluster serves no forwards), `declarative` whether the deployment defines the profiles, `accessOptions` the chart's access options (`[{name, description}…]`, never their annotations), `accessDefault` the default one's name (`""` for none), `egressOptions` the chart's egress options (`[{name, description, names, ports}…]`, never their peers), and `crdProblem` what keeps every profile from having an access option (the cluster's Profile CRD is older than the chart, or couldn't be checked; `""` when nothing does); all four `null` for a member |
| `GET /api/profiles` | | `[summary…]`: `name`, `createdAt`, `image`, `suspended`, `phase` (the operator's, or `Deleting` while Kubernetes removes the profile), `message`, `languages` (the keys of the languages and tools that are on, in catalogue order), `entries`, `rw`, `ssh`, `vscodeHost`, `owner` (an email, or `""`), `access` (its own access option's name, `""` for the chart's default), `egress` (the egress options it names), `direct` (those it has: the ones the chart has), `outsideDeployment` (in declarative mode, one the chart's release didn't render: no `hardcode-app.github.io/release` annotation naming it). A member gets only their own |
| `GET /api/languages` | | the catalogue, languages first and then tools: `[{key, name, desc, kind: "language"\|"tool", domains, extensions}…]` (`domains`: the allowlist entries it opens; `extensions`: the VS Code extensions it brings) |
| `POST /api/profiles` | `{name, from?, languages?, image?, vscodeHost?, owner?, access?, egress?}` | `201` summary, with the name as stored (lowercased). With `languages` (keys or the CLI's aliases, such as `js`), the profile gets them as `spec.languages`; without, a copy keeps its source's languages, and a profile from the template has none of its own (`profileDefaults.languages`, or all of them). Its `spec.allowlist` is the template's, or the copy's source's, either way; a copy never takes its source's `vscodeHost`, `vscodeToken`, `owner`, `access` or `egress` (its own `access`, or none, is the chart's default; its own `egress`, or none), nor its `envFrom`; an admin's copy takes the rest of its source's spec, its `setup` script included, and a member's only `allowlist`, `languages`, `extensions` and `packages`. `owner` is an account's email, `access` one of the chart's access options (empty: its default), and `egress` a list of the chart's egress options' names. A member's profile is their own; `403` when they give `image`, `vscodeHost`, `owner`, `access` or `egress`, or have as many profiles as their rights allow. `400` bad name (`a-z`, `0-9`, `-`, up to 32 characters, a letter first, not ending in `-`, and one the chart's `vscodeHostTemplate` makes a host name of, as its `forwardHostTemplate` must for each forward the profile would have), host name (any `vscodeHost` while the chart has a template), language, owner, access option or egress option, `500` when the cluster's Profile CRD drops the `access` or `egress` given (the profile is made without it), `404` unknown `from` (or a member's copy of another's), `409` exists or is still being deleted, or the chart's `vscodeHostTemplate` makes its name a host another Ingress in the namespace serves |
| `GET /api/template` | | `{"allowlist"}`: what new profiles start from |
| `GET /api/profiles/{name}` | | summary + `languages` (here the whole catalogue, each entry with `enabled`) + `extensions` (every extension the VS Code container gets and why: `[{id, source: "core"\|<language key>\|"custom", enabled, duplicate?}…]`, those of languages that are off with `enabled: false`; `duplicate` marks one of the profile's own that the catalogue lists too) + `extensionStatus` (how far the running VS Code container has got with them, from the latest progress line in the last 1000 lines of its log: `{state: "installing"\|"done", installed, total, refused, failed, reasons}`, `installed` of the `total` wanted extensions in place, `refused` turned away for an unverified publisher, `failed` to be tried again, `reasons` why each of those failed, by its id (the reason the log last gave for it, at most 1000 characters, or `null` when that is further back than the lines read); while installing, `refused`, `failed` and `reasons` count this pass so far; `null` when there is no pod or no such line yet) + `spec` (with `effective`, the defaults filled in) + `status` + `allowlist` (every entry, provided and the profile's own, as in the CLI's `hardcode --json allowlist`, with the chart's shared ones as `source: "chart"` and the cluster's as `source: "shared"`) + `access` (`token`, `url`, `portForward`, `host`, and `hostTaken`: with the chart's `vscodeHostTemplate`, whose the host it gives is when another Ingress in the namespace serves it, and then `host` is empty and `url` the port-forward's; `accessProblem`: why it has no Ingress for its access option, and then the same) + `accessOption` (`{name, description, own, problem}`: the access option its Ingresses get, `""` for none; `own` the name the profile gives itself, `""` for the chart's default; `problem` why it can't have one, when it then has no Ingress) + `egress` (the egress options it names, in its order: `[{name, description, names, ports, problem}…]`, `ports` as the NetworkPolicy has them, `{port, protocol, endPort?}`; `problem` why one is left out, and then the rest empty; never an option's peers) + `forwards` (every forward it has, the chart's and the cluster's shared ones first: `[{name, port, source: "chart"\|"shared"\|"profile", inheritedPort, enabled, host, problem, url, portForward}…]`; `inheritedPort` is the port an entry of its own replaces, `enabled` false for one it switched off, `problem` why one isn't served, as the operator has it, `url` empty for one that isn't, and `portForward` the `kubectl` command that reaches its port without an Ingress) + `requests` (those waiting for this profile: every one to an admin, a member's own to them) + `builtInResources` (whether the chart gives every container a memory limit, `profileDefaults.builtInResources`: only without, `memoryLimit` may take one away) + `prune` (the Docker sidecar's clean-up of unused images and build cache, in the words of `hardcode docker prune`: `{hours, default, words}`, the `hours` in effect, `0` for never, the `default` a profile without its own takes, the chart's `profileDefaults.docker.pruneHours`, and the setting in words, e.g. "Clean up unused Docker images and build cache after 24 hours") + `version` (the spec's `generation`, for an editing precondition) |
| `PATCH /api/profiles/{name}` | any of `image`, `suspended`, `home`, `shared`, `docker`, `resources`, `env`, `envFrom`, `setup`, `vscodeHost`, `networkPolicy`, `upstreamDNS`, `extraVolumes`, `extraVolumeMounts`, `allowlist` (an empty `image`/`vscodeHost` removes the field; a text `allowlist` gets its final newline, and its `github:OWNER/REPO` lines become the repository's two entries; `envFrom` is `[{"secret": "<name>"}…]`, a Secret's name each, once, up to 20, and `[]` or `null` takes them away; `setup` is the setup script, as text, up to 65536 characters, its Windows line endings made `\n`, and an empty or blank text or `null` takes it away; a block such as `docker` is merged into the profile's, so `{"docker": {"pruneHours": 48}}` keeps its `enabled`, and a field given `null` is removed; `docker.pruneHours`, the hours after which the Docker sidecar cleans up unused images and build cache, is a whole number from `1` to `8760`, `0` for never, or `null` for the chart's `profileDefaults.docker.pruneHours` again), `owner` (an account's email; empty: nobody's), `access` (one of the chart's access options; empty: the chart's default), `egress` (a list of the chart's egress options' names, each once, up to 20; `[]` or `null` takes them away; a change restarts nothing), `languages` (the whole list of languages and tools to have on; the provided allowlist entries follow it), `memoryLimit` (`{"vscode": "16Gi", "docker": null}`: a container's new memory limit, or `null` for none; only the limit changes, merged into the profile's `resources` or `dockerResources` when it has them, else given the block the container has now with the new limit; a container that has it already is left alone), plus an optional `version` (the `version` a `GET` returned: the edit is refused if the spec changed since; status updates don't count) | summary, with `restarts` and `due` when pods restart; `400` for an allowlist with an invalid entry, a `github:` line that isn't one repository, an `envFrom` that isn't such a list, a `setup` that isn't text or is too long, a `vscodeHost` that isn't a host name (or any but an empty one while the chart's `vscodeHostTemplate` names every profile's), a `home`/`shared`/`docker` `size` that isn't a Kubernetes quantity (`20Gi`, `500Mi`), a `docker.pruneHours` that isn't a whole number from `0` to `8760` or `null` (text such as `"24"` too), or `languages` that aren't a list of known languages, or an `owner` with no account, an `access` that isn't one of the chart's options, an `egress` that isn't a list of the chart's egress options, a `memoryLimit` that isn't a quantity, is under `512Mi` or under the container's memory request, is `null` while the chart's `builtInResources` is on, or comes with the block it changes (`resources` and `memoryLimit.vscode`); `403` for a member changing anything but `suspended` and `languages`, and in declarative mode; `500` when the cluster's Profile CRD drops the `access`, the `envFrom`, the `setup` or the `egress` given (it is older than the chart); `409` if the spec changed since the `version` given, or the profile since it was read (a `languages` change is first redone on top of a concurrent edit, a few times) |
| `DELETE /api/profiles/{name}` | | `{"ok": true}`; the requests waiting for it are forgotten |
| `POST /api/profiles/{name}/token` | | `{"message", "restarts", "due"}`: a new VS Code token in the profile's token Secret; the operator restarts VS Code with it a few seconds later. `400` when the spec fixes the token (`vscodeToken`), `409` before the operator has made one |
| `POST /api/profiles/{name}/extensions` | `{op: "add"\|"remove", id}` | `{"changed": bool, "message"}`: an extension of the profile's own added to or removed from `spec.extensions` (the running VS Code container installs or removes it in the background within about a minute, without a restart); adding one the VS Code container already gets is `changed: false` (`… already comes with Python`, `… is already added`). `400` for an id that isn't `publisher.name`, removing a language's (`… comes with Python; switch that off in Languages / Tools to remove it`; one every VS Code container has can't be removed) or one the profile doesn't have, and for adding one to a profile that has 100 of its own already |
| `POST /api/profiles/{name}/allowlist` | `{op: "add"\|"remove"\|"enable"\|"disable", entry, flag?, reason?}` | `{"changed": bool}`, with the CLI's rules: a provided entry is switched off and on with an `off` line, and `add` of one switches it back on. A member's edit goes by their rights: `403` without them (or without the tick for a read-write or ssh entry it would open); one that would open something, under *ask*, is `202` `{"changed": false, "requested": true, "request"}`, with `reason` for the admins (`400` when the request would be too long, or too many are waiting). `400` invalid op, entry or flag, or `remove` of a provided entry |
| `POST /api/profiles/{name}/lan` | `{op: "add"\|"remove", name, address?, reason?}` | `{"changed": bool, "message"}`; a member's goes as an allowlist edit does, a new name or address needing the network tick |
| `POST /api/profiles/{name}/lan/check` | `{}` | the On your network card, every name looked up from the admin |
| `POST /api/profiles/{name}/forwards` | `{op: "add"\|"remove"\|"enable"\|"disable", name, port?}` | `{"changed": bool, "message"}`: `add` a forward with its `name` and `port` (one it has is moved to the port; one it inherits gets an entry of its own, and its own port back when it is given it), `remove` one of its own (or its entry for an inherited one), `disable` or `enable` one the chart or the shared list gives it (`spec.forwards`' `{name, enabled: false}`). `400` for a name that isn't a-z, 0-9 and `-` with a letter first, a port that isn't 1 to 65535 or is 8000 or 2376, an address that isn't a host name, any `add` while the cluster serves no forwards, removing an inherited one (switch it off), switching one of its own, or more than 20 of its own; `409` for an address another profile's VS Code or forward, or another Ingress in the namespace, has. Admins only |
| `GET /api/shared` | | the cluster's shared list, and the chart's: `{"allowlist": [entry…], "forwards": [{name, port}…], "chartAllowlist", "chartForwards", "chartProblems", "problem", "declarative", "ignored"}`; `allowlist` its entries as a profile's allowlist lists them, `chartAllowlist` the chart's (`profileDefaults.sharedAllowlist`) and `chartForwards` its forwards, which come first, `chartProblems` what of the chart's list no profile is given, a sentence each, `problem` what keeps the ConfigMap `hardcode-shared` from being read (`""`), `declarative` whether the deployment defines the profiles, and `ignored` whether there is a ConfigMap it ignores. Admins only |
| `POST /api/shared/forwards` | `{op: "add"\|"remove", name, port?}` | `{"changed": bool, "message", "profiles"}`: a forward added to the shared list (moved, when it is there with another port) or removed from it; `profiles` says, for an added one, each profile's address for it, `switched off on this profile`, or `not served: …`. Every profile is reconciled at once. `400` as for one profile's, for a name that makes no host name even for a profile called `a`, more than 20, or removing one that isn't there. Admins only |
| `POST /api/shared/allowlist` | `{op: "add"\|"remove", entry, flag?}` | `{"changed": bool, "message"}`, with `restarts` and `due` when it changed: an entry allowed on every profile (the cluster's shared list), or taken away; one there with another access gets the new one, and one HardCode gives every profile already is `changed: false`. Every profile is reconciled at once, and its proxy restarts with the list. `400` for an invalid op, entry or flag, or removing one that isn't there. Admins only |
| `GET /api/requests` | | `[request…]`: waiting first (newest first), then decided (the latest decision first). Each has `id`, `profile`, `by`, `kind` (`entry` or `lan`), `op`, `entry`, `flag`, `access` (what it would open: `""`, `rw` or `ssh`), `address`, `reason`, `createdAt`, `state` (`pending`, `approved`, `denied`, or `done` in declarative mode), `decidedBy`, `decidedAt`, `profileGone` and `notTheirs` (its profile now belongs to someone else); in declarative mode, each waiting one an admin lists has `chartLines` (`{add, remove, problem}`: the lines to add to and take out of the profile's allowlist in the deployment's values). A member gets their own |
| `POST /api/requests/{id}/approve` | `{}` | `{"request", "changed"}`: the change is made; `404` no such request or its profile has gone, `409` decided already or the profile no longer the asker's. Admins only |
| `POST /api/requests/{id}/deny` | `{}` | `{"request"}`; `404`, `409` as above. Admins only |
| `POST /api/requests/{id}/done` | `{}` | `{"request"}`, marked `done`: in declarative mode, its line is in the deployment's values; nothing changes here. `400` outside declarative mode (approve it instead), `404`, `409` as above. Admins only |
| `GET /api/profiles/{name}/blocked?since=10m\|30m\|2h\|24h` | | `[{kind, method, host, url, target, client, count}…]` |
| `GET /api/users` | | `[{email, role, rights, profiles, totpEnrolled, createdAt}…]`; `profiles` is how many they own. Admins only |
| `POST /api/users` | `{email, password, role?, rights?}` | `201`: a member unless `role` is `admin`. `rights` is `{profiles, allowlist: "none"\|"ask"\|"edit", rw, ssh, lan}`; what it leaves out is `{profiles: 1, allowlist: "none", rw: false, ssh: false, lan: false}`. `400` invalid. Admins only |
| `PATCH /api/users/{email}` | `{role?, rights?}` | the account as `GET /api/users` lists it; `rights` replaces them whole. `400` for making the last admin a member. Admins only |
| `DELETE /api/users/{email}` | | `400` for the last admin. Admins only |
| `POST /api/users/{email}/reset-totp` | `{}` | Admins only |
| `POST /api/users/{email}/password` | `{password}` | an admin's for anyone, a member's for themselves |
| `GET /healthz` | | `{"ok": true}` (no session needed; the probes use it) |

A session from a script, with the TOTP secret read from the Secret:

```sh
api() { curl -sS -b cj -c cj -H 'Content-Type: application/json' "$@"; }
api -X POST http://localhost:8080/api/login -d '{"email":"you@example.com","password":"…"}'
code=$(cd admin && python3 -c "from hardcode_admin.totp import totp; print(totp('$SECRET'))")
api -X POST http://localhost:8080/api/totp -d "{\"code\":\"$code\"}"
api -X POST http://localhost:8080/api/shared/allowlist -d '{"op":"add","entry":"github.com/ourcompany","flag":"rw"}'
```

### Configuration

The chart sets these from its values; they matter when you run the admin
yourself.

| Variable | Default | Meaning |
|---|---|---|
| `K8S_NAMESPACE` | the service account's | the namespace to manage |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | | the bootstrap admin, used only while no accounts exist |
| `USERS_SECRET` | `hardcode-admin-users` | where accounts are kept |
| `PROFILE_DEFAULTS_JSON` | `{}` | the chart's `profileDefaults` |
| `COOKIE_SECURE` | `auto` | `auto` (`Secure` when the request came over HTTPS, to the admin itself or to a proxy that says so with `X-Forwarded-Proto`) / `always` / `never` |
| `TRUSTED_PROXIES` | empty | comma-separated addresses or CIDRs whose `X-Forwarded-For` is believed |
| `ADMIN_URL` | the chart's `admin.url`, or its Ingress's host | the portal's address, for the links in the admins' emails |
| `SMTP_HOST` | empty: no emails | the SMTP server members' requests are emailed through |
| `SMTP_PORT` | `587`, or `465` with `SMTP_TLS=tls` | |
| `SMTP_TLS` | `starttls` | `starttls`, `tls` (from the start) or `none` |
| `SMTP_FROM` | | the sender's address; needed with `SMTP_HOST` |
| `SMTP_USERNAME`, `SMTP_PASSWORD` | empty: no login | the server's login, from a Secret |
| `OPERATOR`, `ADMIN` | `1` | set either to `0` to run only the other half |
| `DECLARATIVE` | `0` | the chart's `admin.declarative`: `1`, the chart's values are the only source of a profile's configuration (the admin writes no Profile's spec and no shared list, and the operator ignores `hardcode-shared`) |
| `RELEASE_NAME` | the chart's release | the Helm release whose profiles are the deployment's: in declarative mode, a profile whose `hardcode-app.github.io/release` annotation (which the chart writes on its `profiles[]`) doesn't name it is marked *not in the deployment's values* |
| `TEMPLATE_ALLOWLIST` | `/app/template-allowlist.txt`, else the checkout's `template/allowlist.txt` | what new profiles start from |
| `K8S_API`, `K8S_TOKEN`, `K8S_CA_FILE` | in-cluster | for development: `kubectl proxy`, then `K8S_API=http://127.0.0.1:8001` |
| `PORT` | `8080` | |

### For contributors

From a checkout, against any cluster you have access to:

```sh
kubectl apply -f helm/hardcode/crds/
kubectl proxy &
cd admin && K8S_API=http://127.0.0.1:8001 K8S_NAMESPACE=sandbox ADMIN_EMAIL=you@example.com ADMIN_PASSWORD='a long password' python3 -m hardcode_admin
```

```
admin/hardcode_admin/web.py        the API and the page's routes (Flask)
admin/hardcode_admin/operator.py   watch, reconcile, status
admin/hardcode_admin/manifests.py  the objects one Profile turns into
admin/hardcode_admin/shared.py     the cluster's shared list, in the ConfigMap hardcode-shared
admin/hardcode_admin/k8s.py        a urllib client for the Kubernetes API: get, list, server-side apply, merge patch, create, delete, logs, watch
admin/hardcode_admin/auth.py       scrypt passwords, the accounts (roles and rights), sessions, the login throttle
admin/hardcode_admin/approvals.py  members' requests: asked for, approved, denied, or done (declarative mode)
admin/hardcode_admin/mail.py       the admins' emails about requests (smtplib)
admin/hardcode_admin/totp.py       TOTP and otpauth URLs
admin/hardcode_admin/wsgi.py       builds everything from the environment; `app` for gunicorn
admin/hardcode_admin/web/          index.html, app.js, admin.css (base.css and the icon are copied from app/ into the image)
admin/tests/                       unit and API tests against an in-memory Kubernetes API
images/admin/Dockerfile            the image: Python and openssl from the Ubuntu archive; Flask, gunicorn and qrcode as uv.lock locks them
images/admin/pyproject.toml        the image's Python packages, and uv.lock, which locks them by hash
```
