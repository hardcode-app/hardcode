# HardCode on Kubernetes

This page is for whoever runs HardCode for a team. On a cluster, each
sandbox is a **`Profile`** object, and an **operator** keeps everything the
sandbox needs in step with it: its VS Code pod, its proxy, its DNS server,
the network policies that keep it in. An **admin UI**, with sign-in by
email, password and an authenticator app, lets you create and manage
profiles without `kubectl` ([Admin UI and API](admin.md)), and lets the
people who use them sign in too: a member sees and manages only their own
profiles, and asks for what their sandbox should reach. The operator and
the admin UI are one small Deployment, from the `hardcode-admin` image.

```
kind: Profile                         what the operator builds from it
apiVersion: hardcode-app.github.io/v1alpha1
metadata: { name: team-a }            team-a-vscode             StatefulSet (vscode + rootless Docker sidecar), Service, [Ingress]
spec:                                 team-a-squid              Deployment + Service: the inspecting proxy
  allowlist: |                        team-a-coredns            Deployment; Service team-a-dns: the filtering DNS, the VS Code container's only nameserver
    api.anthropic.com   rw            team-a-allowlist          ConfigMap, rendered into rule files by an init container in both
    github.com/team-a                 team-a-vscode-extensions  ConfigMap: the VS Code extensions to keep installed, followed without a restart
  languages: [python, docker]         team-a-proxy-ca           Secret (CA key + certificate, generated once); team-a-proxy-ca-cert ConfigMap (certificate)
  image: reg.example.com/vscode:1.0   team-a-vscode-token       Secret
  vscodeHost: a.code.example.com      [team-a-forwards          Service, and an Ingress for each forward: team-a-forward.django]
  forwards:                           three NetworkPolicies: the VS Code pod can reach its squid and that DNS, nothing else
    - { name: django, port: 9000 }
```

## Before you start

- **A CNI that enforces NetworkPolicy** (Calico, Cilium, Antrea, …).
  Without one, the VS Code pod has normal pod networking, and the
  allowlist only applies to traffic that chooses to use the proxy: the
  sandbox isn't a sandbox.
- **Privileged containers allowed**, for each profile's Docker sidecar
  (`profileDefaults.docker.privileged`, `true` by default): rootless
  `dockerd` needs user namespaces and `/dev/net/tun`. Profiles that don't
  need Docker can do without (`docker.enabled: false`).
- **A default StorageClass** (or `home.storageClass` and the like): each
  profile claims volumes for its home folder (20Gi), `/shared` (5Gi) and
  its Docker daemon (30Gi). A new volume may be root's, as most
  provisioners leave it: the pod gives it to its user as it starts.
- **Images the cluster can pull.** A released chart points at the images
  that release published on GHCR
  (`ghcr.io/hardcode-app/hardcode-{vscode,squid,gateway,admin}`, and
  `hardcode-kvm-plugin` with [KVM on the nodes](#kvm-on-the-nodes), and
  `hardcode-vm` for [a virtual machine](#a-virtual-machine-beside-vs-code)).
  Development builds publish `edge` and `sha-<commit>` tags. To use your
  own, build them from this repository and push them to your registry.

## Install

1. **Install the chart**, with the first admin's email and password (12
   characters or more), from HardCode's Helm repository:

   ```sh
   helm repo add hardcode https://hardcode-app.github.io/hardcode
   helm install hardcode hardcode/hardcode --version <version> \
     --namespace hardcode --create-namespace \
     --set admin.email=you@example.com --set admin.password='a long password'
   ```

   or straight from the registry, the same chart:
   `helm install hardcode oci://ghcr.io/hardcode-app/charts/hardcode --version <version> …`.
   `helm repo update` brings the repository's list up to date.
   `--devel` instead of `--version` installs the newest development build
   (`X.Y.Z-dev.N`, with its `sha-<commit>` images). From a checkout,
   `helm install hardcode ./helm/hardcode …` works too, with
   `--set profileDefaults.image=…` and `--set profileDefaults.squidImage=…`
   naming images you built and pushed. `admin.existingSecret` can name a
   Secret with keys `email` and `password` instead.

2. **Wait for the operator**, as `helm install` prints:

   ```sh
   kubectl -n hardcode rollout status deploy/hardcode-admin
   ```

3. **Open the admin UI.** Without an Ingress for it:

   ```sh
   kubectl -n hardcode port-forward svc/hardcode-admin 8080:80
   ```

   then open `http://localhost:8080/`. For your team, enable
   `admin.ingress` (with TLS) instead.

4. **Sign in** with the first admin's email and password, and enrol an
   authenticator app as the page asks ([Signing in](admin.md#signing-in)).
   The chart's admin is used only while there are no accounts; after that,
   everyone is added on the UI's **People** page.

5. **Create a profile**: **＋ New profile** in the admin UI
   ([Profiles](admin.md#profiles)), a `Profile` object applied with
   `kubectl` ([below](#the-profile-resource)), or `profiles:` in the
   chart's values. The operator brings it up within seconds.

6. **Give its user VS Code**: add them as a member on the **People** page
   and make them the profile's owner (its **Settings** tab); they sign in
   and open VS Code themselves. Or hand them its address: see
   [Reaching VS Code](#reaching-vs-code).

## Reaching VS Code

With `vscodeHost` set on a profile, the operator creates an Ingress for it
(using `profileDefaults.ingressClassName`, `.ingressAnnotations` and
`.ingressTLSSecret`), and the admin UI's **Access** tab shows the address
with its token. **Put TLS and your own sign-in (an OAuth proxy, a VPN) in
front of it**: otherwise the token is its only protection.

Where an ingress controller and external-dns act on every Ingress, a
host typed for each profile is a risk: an admin could claim a host
another service on the same controller already serves (whose users, and
their sign-ins, could then reach the sandbox), or make DNS names in any
zone external-dns writes. Let the chart name the hosts instead:
`profileDefaults.vscodeHostTemplate`, such as
`hardcode-{name}.example.com`, gives every profile an Ingress at the host
its name makes. A profile's own `vscodeHost` is then ignored (its status
says so), the admin UI shows the address rather than asking for one, and
a name that would make no valid host (a part over 63 characters) is
refused when the profile is created. Nor does a profile get a host
another Ingress in the namespace already serves (the admin UI's own, for
a profile called `admin` under `hardcode-{name}.example.com`): the name
is refused when the profile is created, and if that Ingress came later,
or the profile from `kubectl`, the other Ingress keeps the host and the
profile gets no Ingress, in `Error`, its status naming the host and whose
it is. A profile that had a host of its own moves to its template's host
on the next reconcile, which the admin's restart with the new chart
starts; until it has, another profile whose template host that was waits
for it. Without the template, a profile's own host is never checked
against other Ingresses, as before.

A wildcard certificate (`*.example.com`) covers one level only: keep the
whole name in the first part, as in `hardcode-{name}.example.com`, not
`{name}.code.example.com`, which would need `*.code.example.com`.

Without a host name, use a port-forward and the token from its Secret:

```sh
kubectl -n hardcode port-forward svc/team-a-vscode 8000:8000
kubectl -n hardcode get secret team-a-vscode-token -o jsonpath='{.data.token}' | base64 -d
```

then open `http://localhost:8000/?tkn=<token>`.

### Who may reach a profile: access options

HardCode never looks at who is connecting: your ingress controller does,
as an Ingress's annotations ask it to (a Traefik middleware that lets in
certain addresses, an OAuth sign-in). To give profiles different
audiences, name sets of annotations in the chart, and let each profile pick
one:

```yaml
profileDefaults:
  access:
    default: developers       # a profile that picks none gets this one
    options:
      developers:
        description: All developers
        ingressAnnotations:
          traefik.ingress.kubernetes.io/router.middlewares: hardcode-developers@kubernetescrd
      ryan:
        description: Ryan only
        ingressAnnotations:
          traefik.ingress.kubernetes.io/router.middlewares: hardcode-developer-ryan@kubernetescrd
        forwardIngressAnnotations:
          traefik.ingress.kubernetes.io/router.middlewares: hardcode-developers@kubernetescrd
```

A profile names its option in `spec.access`. An admin picks it from a list
on the profile's **Settings** tab, or as they make it; its member sees the
option's description, never its annotations. An option lays its
annotations over the chart's, key by key, and changes nothing else:

- **VS Code's Ingress** gets `ingressAnnotations` with the option's
  `ingressAnnotations` over them.
- **The forwards' Ingresses** get the chart's annotations for forwards
  (`forwardIngressAnnotations`, or without them `ingressAnnotations`) with
  the option's `forwardIngressAnnotations` over them, or, when it has none
  (left out, or `null`), its `ingressAnnotations`. So VS Code can be its
  owner's alone while its forwards are open to the team, as `ryan`'s are
  above. `forwardIngressAnnotations: {}` lays nothing over the forwards'
  own: they keep the chart's.

The hosts and TLS Secrets stay the chart's: an option has only a
description and annotations. The chart checks the options as it is
deployed (each name a-z, 0-9 and `-`; `default` one of them), and refuses
a profile of its own (`profiles[]`) that names one it doesn't have.

**It fails closed.** A profile that names an option the chart doesn't
have (one removed from the chart since, or a name written with `kubectl`)
gets no Ingress at all, neither VS Code's nor its forwards', and is in
`Error`, its status saying why (`Ingresses not applied: its access option
ryan isn't one of the chart's …`). It never falls back to the default,
which may let more people in; a port-forward still reaches it. So does
every profile while the `default` names an option the chart doesn't have,
or while `profileDefaults.access` is something the chart would refuse
(given to the operator by other means): which option any profile should
have can't then be told. So does every profile while the cluster's
Profile CRD is older than the chart and drops `spec.access` ([Upgrading
HardCode](#running-it-day-to-day)). Without any options, every profile's
Ingresses have the chart's annotations, as ever.

## Forwards

A forward publishes a server in a sandbox at an address of its own: a dev
server in the VS Code container, or a port a Docker container publishes
(`docker run -p`). It is what `hardcode forward` is on your own computer,
with an Ingress for the port the gateway would publish. Forward `django`
on port 9000 of profile `ryan` is served at `django-ryan.dev.example.com`.

The chart names every forward's host, as it can VS Code's:
`profileDefaults.forwardHostTemplate`, such as
`{forward}-{name}.dev.example.com`, with `{forward}` and `{name}` once
each. Without it, no forward is served (a profile's forwards are still
listed, each with the `kubectl port-forward` that reaches it). There are
no hosts of a profile's own, for the same reason as for VS Code. Give the
forwards a domain level of their own: a wildcard certificate covers one
level, and they usually sit under another one from the VS Code hosts
(`profileDefaults.forwardIngressTLSSecret`; without it, the VS Code
Ingress's `ingressTLSSecret`).

Every profile has the same forwards first, then its own:

1. the chart's, `profileDefaults.forwards` (`[{name: app, port: 3000}]`);
2. the cluster's shared forwards, which admins keep on the admin UI's
   **All forwards** page ([admin](admin.md#all-forwards)). They are in the
   ConfigMap `hardcode-shared`, which the admin makes the first time one is
   added (`forwards.json`, a JSON list of `{name, port}`), and every
   profile has them, the ones made later too; nothing is copied into the
   profiles;
3. the profile's own, `spec.forwards`.

A later one with the same name gives the forward its port. A profile
switches a forward of the chart's or the cluster's off with
`{name: app, enabled: false}` in its `spec.forwards` (the **Forwards** tab's
switch), and back on by taking that entry away. Only admins add, move,
switch or remove forwards ([security](security.md#the-admin-ui)); a
member sees their profile's, with their addresses.

For each forward it serves, the operator gives the profile one Service,
`<profile>-forwards`, with each forward's port, and an Ingress,
`<profile>-forward.<forward>`, with the chart's Ingress class and
`profileDefaults.forwardIngressAnnotations` (without them, the VS Code
Ingress's `ingressAnnotations`), with the profile's access option's over
them ([access options](#who-may-reach-a-profile-access-options)). The VS
Code pod's NetworkPolicy lets the
ports in. Nothing restarts: the pod itself doesn't change. A forward that
goes takes its Ingress with it, and the last one the Service.

- **The server listens on `0.0.0.0`**, not `127.0.0.1` or `localhost`: the
  Service reaches it at the pod's address. The VS Code container and the
  Docker sidecar share the pod's network, and a port a container publishes
  with `docker run -p` is a port of the pod too.
- **A forward has no token.** Whoever reaches its address reaches the
  server: it is as open as its Ingress's annotations make it. Put your
  sign-in in them (or in the access options'), as for VS Code, and narrow
  who may reach the pods
  (`profileDefaults.networkPolicy.ingressFrom`, below).
- **Not 8000, 2376 or 2222**: those are the pod's own (VS Code, the
  Docker daemon's TLS API, and the VM's SSH server). A forward's name is
  a-z, 0-9 and `-`, up to 63 characters, starting with a letter, so that
  no host of a forward looks like the ones other tools make of port
  numbers.
- **No two hosts are the same.** `{forward}-{name}` can be read two ways
  (forward `a-b` of profile `c`, forward `a` of profile `b-c`), so the
  operator checks every forward's host against every profile's VS Code
  host and forwards, and every other Ingress in the namespace (the admin's
  own, say). Of two forwards with one host, the profile made first keeps
  it, and the later one isn't served. A forward never takes a VS Code
  host, whichever profile is older: an Ingress controller could send that
  VS Code's requests, token and all, to the forward's server. The admin UI
  refuses a profile's forward whose host is somebody's already; a shared
  one, or one from `kubectl` or the chart, is refused by the operator on
  the profiles where it collides, and **All forwards** says where.
- **What can't be served says why.** A forward with a port or a name it
  can't have, a host that isn't one (over 63 characters a part, or 253 in
  all) or one somebody else has, gets no Ingress, and the profile is in
  `Error`, its message naming the forward and why
  (`forward django not served: port 8000 is VS Code's own`); the rest of
  the profile runs.

**Who may reach the VS Code pods.** By default, anything in the cluster
may reach a VS Code pod on VS Code's port and its forwards', as Kubernetes
allows any pod to reach another unless a policy says otherwise.
`profileDefaults.networkPolicy.ingressFrom` lists the NetworkPolicy peers
that may (`namespaceSelector`, `podSelector`, `ipBlock`), such as your
ingress controller's namespace:

```yaml
profileDefaults:
  networkPolicy:
    ingressFrom:
      - namespaceSelector:
          matchLabels: { kubernetes.io/metadata.name: ingress-nginx }
```

A dev server seldom has a sign-in of its own: set it. `kubectl
port-forward` doesn't go through these policies, and keeps working.

## Running it day to day

| To | In the admin UI | Or |
|---|---|---|
| change what a sandbox may reach | the profile's **Allowlist** tab | `spec.allowlist` |
| change it in every sandbox at once, and in those made later | **All allowlists** | `POST /api/shared/allowlist` |
| switch a language or tool | the profile's **Languages / Tools** tab | `spec.languages` |
| add a VS Code extension | the profile's **Extensions** tab | `spec.extensions` |
| see what a sandbox was refused | the profile's **Blocked traffic** tab | `GET /api/profiles/{name}/blocked` |
| publish a server in a sandbox | the profile's **Forwards** tab | `spec.forwards`, or `POST /api/profiles/{name}/forwards` |
| publish one in every sandbox | **All forwards** | `POST /api/shared/forwards` |
| stop a sandbox, keeping its volumes | **■ Suspend** (and **▶ Resume**) | `spec.suspended: true` |
| replace VS Code's token | **New token…** on the **Access** tab | `POST /api/profiles/{name}/token` |
| delete a sandbox and its volumes | **Delete profile** on the **Settings** tab | `kubectl delete profile <name>` |
| let someone sign in | **＋ Add person** on **People** | `POST /api/users` |
| give a sandbox to a member | **Owner** on the **Settings** tab | `spec.owner` |
| choose who may reach a sandbox's Ingresses | **Access** on the **Settings** tab | `spec.access` ([access options](#who-may-reach-a-profile-access-options)) |
| decide what a member asked for | **Approve** or **Deny** on **Requests** (**Done** or **Decline** where the deployment defines the profiles) | `POST /api/requests/{id}/approve` |

Changes are live within seconds: the operator applies a profile's
changes five seconds after its last one, so several changes in a row are
one restart of the pods they touch (the proxy and DNS server for the
allowlist; VS Code for its settings, packages and a new token), and an
allowlist change made while they are still restarting for the last one
waits for that restart to end (two minutes at most), then five seconds
more. The profile is *Pending* meanwhile, its message saying so, and the
admin says which pods restart, and when. Suspending or resuming a
profile isn't held: it is a stop or a start. Language and extension
changes reach the running VS Code container within about a minute,
without a restart.

**Upgrading HardCode** is a `helm upgrade` to the new chart version. Helm
installs the CRD on the first install only: apply the new one with
`kubectl apply -f` from the chart's `crds/` folder when it changes. At its
next pass (a minute at most), the operator brings every profile's
allowlist up to the new version's entries and logs what changed.

A CRD older than the chart drops the fields it doesn't know as a profile
is written, `spec.access` among them, and a profile meant for a narrow
[access option](#who-may-reach-a-profile-access-options) would quietly
get the default. So while the chart has access options, the operator
checks the installed CRD as it starts and at every pass: it asks the API
server to create a Profile with an access option in a dry run, which
stores nothing, and looks at what would have been stored. If the option
is gone, **no profile gets an Ingress**: each is in `Error`, saying `the
cluster's Profile CRD is older than this chart (it has no spec.access):
apply the chart's CRD with kubectl apply -f crds/`, and the admin UI shows
admins the same on every page. Applying the CRD clears it at the next
pass. A check that fails (a timeout, an API server restarting) is logged,
and the last answer stands, so a hiccup takes no Ingress away. As it
starts, the operator asks in the background at once, then after 1, 2 and
4 seconds and every 5 after them, each ask giving up after 5 seconds; it
applies nothing until the first answer, for a minute at most, so a blip
as it restarts takes nothing away. Every other change waits with it: an
allowlist edit, a suspend or a resume made in that minute is applied
when the answer comes, or when the minute is up. Still without an answer
after that minute, every profile is without Ingresses, saying the CRD `couldn't be
checked`, and the asks carry on; the first answer puts the Ingresses
back at once. An admission webhook that refuses dry runs makes every
check fail
([Troubleshooting](troubleshooting.md#every-profile-is-in-error-its-profile-crd-couldnt-be-checked)).
An admin who gives a profile an access option the cluster drops is told
so at once. Without access options nothing is checked.

## Profiles defined by the deployment

Where HardCode is deployed from infrastructure code (a Helm release in
Terraform, CDKTF or Argo CD), everything that shapes a profile can live in
that code and change only with a deploy. Set `admin.declarative: true`:

- **The chart's values are the only source of changes.** The admin UI
  and its API refuse every change to a profile (making, editing,
  suspending or deleting one; its allowlist, extensions, packages,
  forwards, access option and settings) and to **All allowlists** and
  **All forwards**. Every page about the profiles says they are defined by
  the deployment, and shows them as they are. What was changed before the
  switch stays until you clear it up ([below](#switching-it-on-where-profiles-exist-already)).
- **Describe the profiles in `profiles:`.** Every key of an entry but
  `name` goes into the profile's spec as it is given, so any field of the
  [`Profile` resource](#the-profile-resource) can be set there. What every
  profile has is `profileDefaults.sharedAllowlist` and
  `profileDefaults.forwards`.
- **The cluster's shared list is ignored.** The operator doesn't read the
  ConfigMap `hardcode-shared`, so nothing outside the chart shapes a
  profile; if one is left from before, **All allowlists** says it is
  ignored.
- **Members still ask.** A member's request for an entry is recorded and
  emailed to the admins as before, whether their rights say *ask* or
  *edit*: nothing reaches the profile from the admin UI. On **Requests** an
  admin sees the exact line to add to that profile's `allowlist` in the
  values, with a **Copy** button; they add it, deploy, and mark the request
  **Done**, or **Decline** it.
- **What changes no profile still works**: its status, VS Code's address
  and a new token, blocked traffic, the `kubectl port-forward` commands,
  and the accounts on **People**.

Off (the default), both the admin UI and the chart write profiles, and
nothing reconciles the two: a `helm upgrade` puts back every field the
chart gives a profile (its `allowlist` too, taking away an entry approved
in the admin UI since) and keeps the fields only the admin UI set.

### Switching it on where profiles exist already

Declarative mode stops the admin UI changing profiles from the moment it
is on; it doesn't undo what was changed before:

- **Profiles made in the admin UI or with `kubectl` keep running**, and the
  admin UI can no longer delete them. They are marked *not in the
  deployment's values*, in the admin UI's list of profiles, on their page,
  and in each one's status.
- **A profile the chart made keeps the fields the admin UI set on it that
  the chart doesn't give** (an access option, a memory limit, say): `helm
  upgrade` puts back the fields the chart gives, and leaves the others.

To make the chart's values the only source of every profile:

1. **List the profiles the release didn't make.** The chart marks each
   profile of its `profiles:` with its release's name, in an annotation of
   its own (`hardcode-app.github.io/release`), whatever applies it: helm,
   Argo CD, or `helm template` piped to `kubectl apply`. These have none
   (`<none>`). The annotation says the release rendered the profile, not
   that it is in the values now: where whatever applies the chart doesn't
   prune (Argo CD without pruning, say), a profile taken out of
   `profiles:` stays, annotated, and still counts as the release's, so
   delete it yourself:

   ```sh
   kubectl -n hardcode get profiles \
     -o custom-columns='NAME:.metadata.name,RELEASE:.metadata.annotations.hardcode-app\.github\.io/release'
   ```

2. **Move each one into `profiles:`, or delete it.** To keep one, give it
   an entry in `profiles:` with its spec (`kubectl -n hardcode get profile
   <name> -o yaml` shows it), and deploy: rendered by the chart, it gets
   the annotation. Where helm itself applies the chart, let the release
   take the object over first, or helm refuses to touch one it didn't
   make (Argo CD and `kubectl apply` take it over as they apply it):

   ```sh
   kubectl -n hardcode annotate profile <name> \
     meta.helm.sh/release-name=<release> meta.helm.sh/release-namespace=hardcode
   kubectl -n hardcode label profile <name> app.kubernetes.io/managed-by=Helm
   ```

   Otherwise delete it: `kubectl -n hardcode delete profile <name>`. That
   deletes everything the profile has, **its volumes too**: its home
   folder, `/shared`, and its Docker daemon's images, containers and
   volumes. Nothing of it can be got back.
3. **Take the fields only the admin UI set off the chart's profiles.**
   Compare each one's spec (`kubectl -n hardcode get profile <name> -o
   yaml`) with its entry in `profiles:`, and remove what the entry doesn't
   have, a field at a time:

   ```sh
   kubectl -n hardcode patch profile <name> --type=json -p '[{"op": "remove", "path": "/spec/access"}]'
   ```

4. **Delete the cluster's shared list**, if there is one: it is ignored
   anyway (`kubectl -n hardcode delete configmap hardcode-shared`).

## Keeping a team's sandboxes safe

Everything in [Staying safe](staying-safe.md) applies to each sandbox.
On a cluster, also:

- **Check that NetworkPolicy is enforced.** Without enforcement, the
  policies exist but do nothing.
- **Leave `profileDefaults.networkPolicy.defaultDeny` on.** It denies all
  traffic to and from every sandbox pod before any profile exists.
- **Switch Docker off where it isn't needed** (`docker.enabled: false`, or
  the **Docker sidecar** box on a profile's **Settings** tab): the sidecar
  is privileged by default.
- **Put TLS and a sign-in in front of every VS Code Ingress**, and TLS on
  the admin UI's.
- **Name the VS Code hosts in the chart**
  (`profileDefaults.vscodeHostTemplate`) where an ingress controller or
  external-dns acts on every Ingress, so that no admin can claim a host
  another service serves ([Reaching VS Code](#reaching-vs-code)).
- **Put a sign-in in front of every forward**, in
  `profileDefaults.forwardIngressAnnotations` (or the VS Code Ingress's,
  which forwards share without them): a forward has no token, and
  publishes a server in the sandbox to whoever reaches it
  ([Forwards](#forwards)).
- **Give each profile the audience it needs** with access options
  (`profileDefaults.access`): a profile picks one of the chart's sets of
  annotations by name. One that names an option the chart doesn't have
  gets no Ingress at all, never the default's
  ([access options](#who-may-reach-a-profile-access-options)).
- **Define the profiles in code** (`admin.declarative: true`) when the
  chart is deployed from infrastructure code: nothing but the chart's
  values can then change a profile, or what every profile has
  ([Profiles defined by the deployment](#profiles-defined-by-the-deployment)).
- **Let only the ingress controller reach the VS Code pods**
  (`profileDefaults.networkPolicy.ingressFrom`): by default, every pod in
  the cluster can reach VS Code and the forwards' servers directly.
- **Set `admin.trustedProxies`** to your Ingress controller's addresses,
  so the admin's sign-in throttle sees real client addresses. Then let
  only the Ingress controller reach the admin's pod, with a NetworkPolicy
  of your own: anything that reaches the pod directly from an address in
  that list is believed just the same, and can make up the address the
  throttle sees (when the list is the pod network, that is every pod in
  the cluster). `admin.podLabels` gives the pod a label for your policy
  to select it by.
- **Keep the KVM device plugin to the nodes meant for virtual machines**
  (`kvm.devicePlugin.nodeSelector`), when it is on: on each node it runs,
  one of its containers is root, with no capabilities, beside the kubelet
  ([KVM on the nodes](#kvm-on-the-nodes)).
- **Mind the nodes.** Kubernetes lets a pod reach the node it runs on
  whatever the policies say, so node-local services (a metadata endpoint,
  a node-level DNS cache, the kubelet) need a node firewall or a CNI with
  host policies.
- **Keep the private ranges out of the proxy's reach.**
  `profileDefaults.networkPolicy.squidEgressExcept` keeps the proxy away
  from private, link-local and loopback addresses; relax it only for an
  internal registry, and narrow `internalRanges` to match.
- **Give members the rights they need, no more.** A member's
  allowlist rights start at *only an admin changes it*; *ask* has an admin
  approve each entry, and read-write entries, ssh tunnels and names on
  your network each need their own tick ([People](admin.md#people)). A
  member can switch languages and tools on, which opens the entries
  HardCode provides for them: Claude Code's and Codex's include
  read-write ones for their own services.
- **Give the admins' emails a real address.** With `admin.smtp`, every
  admin is emailed about each request, with a link that only opens the
  portal; set `admin.url` (or the admin's Ingress) so the link goes to
  the right place.
- **Names on your network are off.** A profile's *On your network* names
  are ignored until the chart sets `profileDefaults.lan.enabled: true`;
  a profile can't switch it on. When it is on, each name in use gets one
  egress rule for the proxy: its address alone, on its `ssh` port or on
  80 and 443. List the cluster's own pod and service ranges in
  `profileDefaults.lan.clusterRanges`: the operator can't read them
  itself, and until they're listed it ignores every pin, as the admin's
  card says. Pins into those ranges are refused.

The [security model](security.md#not-covered) lists every limit.

## KVM on the nodes

HardCode's KVM device plugin lets pods use KVM, the hardware
virtualisation that runs virtual machines at full speed, without making
any container privileged. It runs on the nodes as a DaemonSet
(`hardcode-kvm-plugin`), tells each node's kubelet that it can give out
`hardcode-app.github.io/kvm`, and gives each container that asks for it
`/dev/kvm`, read-write, and nothing else. `/dev/kvm` is shared: a node
offers `kvm.devicePlugin.count` of them (100), so that many containers
there can have it at once. A pod asks for it in a container's resource
limits: `hardcode-app.github.io/kvm: 1`.

It is off by default. To switch it on:

1. **Find the group that owns `/dev/kvm` on your nodes.** On a node:

   ```sh
   stat -c '%G %g %a' /dev/kvm     # e.g. "kvm 108 660"
   ```

   The number (108 here) must be the same on every node that should run
   virtual machines, and `/dev/kvm` must be read-write for that group:
   660, as the udev rules of Ubuntu and most distributions make it.

2. **Give the chart that group, and switch the plugin on:**

   ```sh
   helm upgrade hardcode hardcode/hardcode --reuse-values \
     --set kvm.devicePlugin.enabled=true --set kvm.group=108
   ```

   On MicroK8s, add
   `--set kvm.devicePlugin.kubeletDir=/var/snap/microk8s/common/var/lib/kubelet/device-plugins`,
   where it keeps the kubelet's device plugins. `kvm.devicePlugin.nodeSelector`
   and `.tolerations` keep the plugin to the nodes you choose. From a
   checkout, build its image yourself
   (`docker build -f images/kvm-plugin/Dockerfile -t <registry>/hardcode-kvm-plugin .`),
   push it, and name it in `kvm.devicePlugin.image`.

3. **See what each node offers:**

   ```sh
   kubectl get nodes -o custom-columns='NODE:.metadata.name,KVM:.status.allocatable.hardcode-app\.github\.io/kvm'
   kubectl -n hardcode logs ds/hardcode-kvm-plugin -c plugin
   ```

   A node whose `/dev/kvm` is missing, belongs to another group or isn't
   read-write for it offers none, and the plugin's log says which (one
   line each time that changes). A pod that needs KVM is placed only on a
   node that offers it, and waits (*Pending*) while none does.

The plugin isn't privileged
([security model](security.md#kvm-on-kubernetes-the-device-plugin)),
but it mounts two folders of each node's (the kubelet's device-plugin
directory, and `/dev`, read-only, to see `/dev/kvm`), and one of its
containers runs as root: the release's namespace must allow that, as the
Docker sidecar's privileged container already needs (Pod Security's
*privileged* level). The node's `/dev` is read-only all the way down
where the node can do that (Kubernetes 1.33, containerd 2.0 or CRI-O
1.30: MicroK8s 1.35 and later; before Kubernetes 1.30 the chart doesn't
ask for it), and its `/dev/shm`, `/dev/mqueue` and `/dev/pts` are hidden
from the plugin on every node: each node needs those three, as every node
systemd boots has ([when one hasn't](troubleshooting.md#the-kvm-device-plugins-probe-container-doesnt-start)). A NetworkPolicy takes the
plugin's pods' network away; it needs none. Nodes that enforce SELinux may
refuse an unprivileged container the kubelet's directory; the chart has
no setting for that.

## A virtual machine beside VS Code

An admin can give a profile a virtual machine: Ubuntu 26.04, a whole
system of its own, for what a container can't do (systemd services, a
kernel module, a firewall of its own). It runs in a sidecar of the
profile's VS Code pod (`vm`), with qemu and KVM, so it is inside the same
sandbox: the same network, NetworkPolicies, proxy and DNS. From VS Code's
terminal, `ssh vm` signs in to it as `dev`, who may use `sudo`. The
guest's programs and `apt` go through the profile's proxy and trust its
certificate, so what the guest reaches is the profile's allowlist; `apt`'s
Ubuntu mirrors are in every profile's allowlist already.

It needs KVM on the nodes: the device plugin
([KVM on the nodes](#kvm-on-the-nodes)). Without the plugin, the chart
can make the VM's sidecar privileged instead, with the node's `/dev/kvm`
(`profileDefaults.vm.privileged: true`, with `kvm.group` as step 1 there
finds it, which the sidecar's user needs to open it): only that sidecar,
never the VS Code container, and the
[security model](security.md#a-virtual-machine-on-kubernetes) says what
that gives away. With the fallback, every node the profiles' pods may run
on needs `/dev/kvm`: the chart has no node selector for them, and a pod
on a node without one waits in *ContainerCreating*. With neither, a VM
doesn't start, and the admin's switch is greyed out and says why.

Only an admin switches it on, for one profile, on the profile's
**Settings** tab ([admin](admin.md#settings)), or in its spec; its member
sees it and how it is, and can't change it.
`profileDefaults.vm.enabled: true` gives one to every profile that
doesn't say otherwise.

```yaml
spec:
  vm:
    enabled: true
    cpus: 4         # the chart's profileDefaults.vm when left out: 2
    memory: 8Gi     # 4Gi
    size: 100Gi     # the guest's disk: 50Gi
```

- **Its disk** is a volume of its own, the PVC `<profile>-vm-disk`, which
  the operator makes the first time the VM is on, in `vm.storageClass` or
  the default StorageClass. The volume is larger than `size`, by about
  8.5% and 400Mi (55955Mi for 50Gi): room for what an ext4 filesystem
  keeps for itself as it is made by default (5% for root, its inode
  tables and journal), and for the disk image's own tables. On such a
  volume, or one whose filesystem keeps less (XFS; ext4 made with no
  room for root, as the many CSI drivers that format through Kubernetes'
  mount library make it), the guest gets all of `size`. Where the volume's filesystem keeps more, the guest gets
  what fits, and `status.vm.disk`, the profile's message and the admin
  say how big the disk is. A larger `size` grows the volume, where its
  StorageClass allows that, and the guest's disk at its next start; it
  never shrinks, and the status says when it can't grow. It stays while
  the VM is off or the profile suspended, and goes when the profile is
  deleted.
- **Every restart of the VS Code pod restarts the VM**: switching it on or
  off, a change of its CPUs, memory or image, the profile's packages, a
  new image, a chart upgrade. The guest is shut down cleanly first (the
  pod gives it 100 of its 120 seconds to stop) and boots again: what is
  on its disk stays, what was running doesn't. A larger disk restarts
  nothing.
- **VS Code doesn't wait for the guest.** The profile is `Ready` when VS
  Code is, and its Services keep sending to VS Code while the guest
  boots. The status's `vm` says how the guest is: `pending` while the pod
  isn't running or the sidecar is on its way to starting, `booting` until
  its SSH server answers, `ready`, or `stopped` with why (KVM it can't
  use, a setting it can't run with, a full volume); the profile's
  message says it too, until it is ready. The Services send to the pod
  whether VS Code itself is ready or not (`publishNotReadyAddresses`), so
  as the pod starts, a browser may briefly get a refused connection
  rather than *no endpoints*; nothing more is reachable than before.
- **No node with KVM to spare**: the pod waits (*Pending*), and the
  status says `no node offers KVM`.
- **Memory**: the guest has `memory`, and its sidecar counts on top of VS
  Code's. While the operator gives containers resources of its own
  (`builtInResources`), the sidecar asks for the guest's memory and is
  limited to that and 512Mi for qemu itself; `vmResources` (the
  profile's, or the chart's) can raise the limit, never lower it. With
  `builtInResources: false`, it gets `vmResources` exactly.
- **The key**: the operator makes an SSH key pair for each profile the
  first time its VM is on (the Secret `<profile>-vm-key`), and keeps it.
  The VS Code container gets the private half, read-only, and the ssh
  client's settings for `vm`; nothing is written into the home folder.
  At every boot the guest accepts that key alone. If the key may have
  been seen by anyone else, give the VM a new disk as well as a new key:
  whoever had the key had `root` in the guest, and may have left another
  way in. Switch the VM off, delete its key and its disk
  (`kubectl delete secret <profile>-vm-key` and
  `kubectl delete pvc <profile>-vm-disk`), and switch it on again: the
  operator makes both anew.
- **Port 2222** is the guest's SSH server, on the pod's own loopback: no
  forward may use it. No other port of the guest's can be reached from
  outside it, by a forward either.
- **KVM in VS Code itself**: `spec.devices: [kvm]` gives the VS Code
  container `/dev/kvm` from the device plugin, for the Android emulator
  say, as `hardcode device on kvm` does on your computer. Only through
  the plugin: the VS Code container is never made privileged for it, and
  without the plugin the status says why, and the admin doesn't offer it.

A profile with KVM, its VM's or VS Code's, is marked `weakened: kvm` in
its status and in the admin (`kvm (privileged)` with the fallback). The
VM's image is `profileDefaults.vm.image` (a released chart: the
release's `hardcode-vm` on GHCR, for amd64 nodes only); from a checkout,
build it (`docker build -t <registry>/hardcode-vm images/vm`), push it,
and name it there.

## Reference

### Values

| Value | Default | Meaning |
|---|---|---|
| `admin.image.repository`, `.tag`, `.pullPolicy` | `hardcode-admin`, `latest`, `IfNotPresent` (a released chart: the release's image on GHCR) | the operator/admin image |
| `admin.email`, `admin.password` | empty | the first admin (12+ character password). Either both, or `admin.existingSecret` |
| `admin.existingSecret` | empty | a Secret with keys `email` and `password` instead of the two above |
| `admin.url` | empty: the Ingress's host, when `admin.ingress` is on | the admin UI's address as people open it, for the links in the admins' emails |
| `admin.smtp.host`, `.port`, `.tls` | empty (no emails), empty (587, or 465 with `tls`), `starttls` | the SMTP server the admins are emailed through about members' requests; `tls` is `starttls`, `tls` (from the start) or `none` |
| `admin.smtp.from` | empty | the address the emails come from; needed with `admin.smtp.host` |
| `admin.smtp.username`, `.password`, `.existingSecret` | empty | the server's login, when it wants one: both, kept in a Secret the chart makes, or a Secret with keys `username` and `password` |
| `admin.ui.enabled` | `true` | serve the web UI and API; the operator runs regardless |
| `admin.declarative` | `false` | `true`: the chart's values are the only source of a profile's configuration. The admin refuses every change to a profile and to the shared lists, a member's allowlist edit becomes a request whose line an admin adds to `profiles[]`, and the operator ignores the ConfigMap `hardcode-shared` ([Profiles defined by the deployment](#profiles-defined-by-the-deployment)). `true` or `false` only (anything else fails at `helm` time) |
| `admin.service.type`, `.port` | `ClusterIP`, `80` | |
| `admin.ingress.enabled`, `.className`, `.annotations`, `.host`, `.tls` | off | an Ingress for the admin UI; put TLS on it |
| `admin.cookieSecure` | `auto` | `auto`: the session cookie is `Secure` when the request came over HTTPS, to the admin itself or to a proxy that says so (`X-Forwarded-Proto`); `always`; `never` (plain-HTTP port-forward) |
| `admin.trustedProxies` | `[]` | addresses/CIDRs (the Ingress controller's pods or nodes) whose `X-Forwarded-For` the login throttle believes, read from the right (the first address none of them added is the client); from anyone else the header is ignored. Once it is set, let only those proxies reach the admin's pod ([Keeping a team's sandboxes safe](#keeping-a-teams-sandboxes-safe)) |
| `admin.resources`, `.nodeSelector`, `.tolerations` | 96Mi request / 256Mi limit | `admin.resources: null` for no requests or limits (not `{}`: Helm merges an empty block with the defaults) |
| `admin.podLabels` | `{}` | labels of your own on the admin's pod (operator and UI), for your NetworkPolicies to select it by, e.g. `{app: hardcode-admin}`. Only on the pod: its Deployment and Service keep selecting it by `app.kubernetes.io/name`, `/instance` and `/component`, which the chart won't let you set here. The pods the operator creates for profiles don't get them |
| `imagePullSecrets` | `[]` | for the admin image |
| `profileDefaults.image`, `.squidImage`, `.docker.image`, `.coredns.image` | `hardcode-vscode:latest`, `hardcode-squid:latest` (a released chart: the release's images on GHCR), `docker:29.9.2-dind-rootless`, `coredns/coredns:1.15.0` (each by digest) | images every profile uses unless its spec says otherwise. The last two are pinned by digest and Dependabot moves them (Docker's together with `images/docker`'s base, CoreDNS with `compose.yaml`'s), and the operator has no copy of its own: a profile whose Docker sidecar or CoreDNS has no image is reported with an error. The Docker sidecar here is still Docker's own image, so its containers and builds don't trust the proxy's CA by themselves (see below); HardCode's sidecar image, which Compose runs, comes to Kubernetes next |
| `profileDefaults.imagePullPolicy`, `.imagePullSecrets` | `IfNotPresent`, `[]` | |
| `profileDefaults.languages` | `[]` (all of them) | the languages and tools of a profile that doesn't list its own (`spec.languages`); see [Languages on Kubernetes](#languages-on-kubernetes) |
| `profileDefaults.sharedAllowlist` | empty | allowlist entries every profile has, those made later too, in the allowlist's own form (a `\|` block): after HardCode's entries and before the cluster's shared list and the profile's own. A profile switches one off with `off <entry>`. A line that isn't an entry is left out and said in every profile's status ([The cluster's shared list](#the-clusters-shared-list)) |
| `profileDefaults.upstreamDNS` | `/etc/resolv.conf` | where allowlisted names resolve (the node's resolvers), or IPs |
| `profileDefaults.home`, `.shared`, `.docker` | sizes 20Gi / 5Gi / 30Gi, default StorageClass; `docker.enabled: true`, `docker.privileged: true` | volumes and the Docker sidecar |
| `profileDefaults.docker.pruneHours` | `24` | clean up unused Docker images and build cache after this many hours: every hour, each Docker sidecar removes the images no container uses (running or stopped) that were built or pulled longer ago than that, and the build cache unused that long (`docker image prune --all` and `docker builder prune --all`, `--filter until=<hours>h`). Never containers, volumes or networks. Nothing else removes them, and the daemon's volume would fill up. The one surprise: an image someone built and hasn't run for that long goes too, and is built again when next needed. A whole number from 1 to 8760; `0`, empty or `null`: never (anything else fails at `helm` time). A profile can set its own (`spec.docker.pruneHours`). Each run is logged in the sidecar's log (`[prune] …`), a failure too. A change restarts the VS Code pod of every profile that takes this one |
| `profileDefaults.builtInResources` | `true` | whether the operator gives containers resources of its own: its requests and memory limits (below) where nothing is configured, and a memory limit on any block without one. `false` for clusters that run their pods without requests or limits on purpose: each container then gets exactly the block configured for it, and none without one. Give `resources` and `dockerResources` as `null` too, as `values.yaml` sets them ([below](#a-cluster-without-requests-or-limits)) |
| `profileDefaults.resources`, `.dockerResources` | 250m CPU / 1Gi requests, 8Gi limit; 100m / 256Mi, 4Gi | the VS Code container's and the sidecar's resources (Kubernetes `resources` blocks: requests and limits, CPU and memory). A profile can set its own. While `builtInResources` is on, a profile's without a memory limit gets the limit set here (and, without one here either, the built-in 8Gi / 4Gi) |
| `profileDefaults.vm.enabled`, `.cpus`, `.memory`, `.size`, `.storageClass`, `.image` | `false`, `2`, `4Gi`, `50Gi`, empty (the default StorageClass), `hardcode-vm:latest` (a released chart: the release's image on GHCR) | the [virtual machine](#a-virtual-machine-beside-vs-code) of a profile that doesn't set its own (`spec.vm`): whether it has one, the guest's CPUs (1 to 255), memory (at least 512Mi) and disk (at least 1Gi), the disk's StorageClass, and the sidecar's image. `enabled` is `true` or `false`, and the rest are checked at `helm` time; a VM whose memory or disk is too small doesn't start, and its status says why |
| `profileDefaults.vm.privileged` | `false` | without the KVM device plugin, give a VM's sidecar KVM by making it privileged, with the node's `/dev/kvm`; never the VS Code container. Needs `kvm.group` (checked at `helm` time). The profile is marked `weakened: kvm (privileged)` ([security](security.md#a-virtual-machine-on-kubernetes)). Only the chart sets it |
| `profileDefaults.vmResources` | `null` | the VM sidecar's resources. While `builtInResources` is on, the sidecar asks for the guest's memory unless this asks for something, and its memory limit is never under the guest's memory and 512Mi for qemu, whatever this says; with it off, exactly this. A profile can set its own (`spec.vmResources`) |
| `profileDefaults.squidResources`, `.corednsResources` | unset: the operator's own, 50m / 128Mi requests and a 512Mi limit; 20m / 32Mi and 128Mi | squid's and CoreDNS's resources; the CRD has no fields for them, so only the chart sets them |
| `profileDefaults.renderAllowlistResources`, `.chownVolumesResources`, `.seedHomeResources` | unset: the operator's own, 10m / 32Mi requests and a 256Mi limit; 10m / 16Mi and 64Mi; 50m / 64Mi and 256Mi | the init containers': `render-allowlist` in squid's and CoreDNS's pods (it checks each policy with squid's own parser), `chown-volumes` in the VS Code pod (it gives the top of each volume to the containers' user at every start), `seed-home` there too (it copies the image's home into a new volume once). Only the chart sets them |
| `profileDefaults.networkPolicy.enabled` | `true` | the three NetworkPolicies per profile |
| `profileDefaults.networkPolicy.defaultDeny` | `true` | a policy the chart installs that denies everything to and from every pod the operator creates, before any profile exists; a profile's own policies then allow what its pods need (so a profile with `networkPolicy.enabled: false` is fully isolated while this is on) |
| `profileDefaults.networkPolicy.squidEgressCIDR`, `.squidEgressExcept` | `0.0.0.0/0` except `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10`, `169.254.0.0/16`, `127.0.0.0/8` | where squid may connect. Private, shared, link-local (cloud metadata) and loopback ranges are excluded so the sandbox can't reach cluster, LAN or node services through the proxy; relax for an internal registry |
| `profileDefaults.internalRanges`, `.clientRanges` | empty (squid's defaults) | address ranges an allowlisted name must never resolve to (squid refuses the request); who may use a profile's proxy. Space-separated; narrow the first for a registry on an internal address, widen the second for an unusual pod network |
| `profileDefaults.lan.enabled`, `.lan.clusterRanges` | `false`, empty | whether profiles' *On your network* names are used at all; the cluster's own pod and service ranges, which they may not point into (until they're listed, every pin is ignored) |
| `profileDefaults.vscodeHostTemplate` | empty | every profile's VS Code host, made from its name: `{name}` exactly once, e.g. `hardcode-{name}.example.com` (anything else fails at `helm` time). Set, every profile gets an Ingress at its host and its own `vscodeHost` is ignored; under a wildcard certificate, keep `{name}` in the first part ([Reaching VS Code](#reaching-vs-code)). Empty: each profile's own `vscodeHost`, or none |
| `profileDefaults.ingressClassName`, `.ingressAnnotations`, `.ingressTLSSecret` | empty | the Ingress a profile with a VS Code host gets, and its forwards (the class always; the annotations and TLS Secret without their own, below) |
| `profileDefaults.forwardHostTemplate` | empty: no forwards are served | every forward's host, made from its name and the profile's: `{forward}` and `{name}` once each, e.g. `{forward}-{name}.dev.example.com` (anything else fails at `helm` time) ([Forwards](#forwards)) |
| `profileDefaults.forwards` | `[]` | the forwards every profile has, first: `[{name: app, port: 3000}]`; a name once, a port from 1 to 65535 other than 8000, 2376 and 2222 (checked at `helm` time). The cluster's shared forwards and a profile's own come after them |
| `profileDefaults.forwardIngressAnnotations`, `.forwardIngressTLSSecret` | empty: the VS Code Ingress's (`ingressAnnotations`, `ingressTLSSecret`) | the forwards' Ingresses' annotations (your sign-in: a forward has no token) and TLS Secret (forwards usually sit under a wildcard certificate of their own) |
| `profileDefaults.access.options`, `.access.default` | `{}`, empty | named sets of Ingress annotations a profile picks by name (`spec.access`): each option's `ingressAnnotations` over the chart's on VS Code's Ingress, and its `forwardIngressAnnotations` (when it has none, its `ingressAnnotations`; `{}`: nothing) over the forwards' annotations; a `description` for the admin UI, and nothing else (checked at `helm` time). `default` is the option of a profile without its own. A profile naming an option that isn't one gets no Ingresses ([access options](#who-may-reach-a-profile-access-options)) |
| `profileDefaults.networkPolicy.ingressFrom` | `[]`: anywhere | the NetworkPolicy peers (`namespaceSelector`, `podSelector`, `ipBlock`) that may reach a VS Code pod, on VS Code's port and its forwards', e.g. your ingress controller's namespace; anything else fails at `helm` time. Only the chart sets it ([Forwards](#forwards)) |
| `kvm.devicePlugin.enabled` | `false` | HardCode's KVM device plugin on the nodes ([KVM on the nodes](#kvm-on-the-nodes)) |
| `kvm.devicePlugin.image` | `hardcode-kvm-plugin:latest` (a released chart: the release's image on GHCR) | the plugin's image |
| `kvm.devicePlugin.kubeletDir` | `/var/lib/kubelet/device-plugins` | the kubelet's device-plugin directory on the nodes; MicroK8s: `/var/snap/microk8s/common/var/lib/kubelet/device-plugins`. An absolute path ending in `/device-plugins` (anything else fails at `helm` time) |
| `kvm.devicePlugin.count` | `100` | how many containers on a node may have `/dev/kvm` at once: a whole number from 1 to 1000 |
| `kvm.devicePlugin.nodeSelector`, `.tolerations` | `{}`, `[]` | the nodes the plugin runs on |
| `kvm.group` | `null` | the gid that owns `/dev/kvm` on the nodes (`stat -c %g /dev/kvm`); a node whose `/dev/kvm` has another group, or isn't read-write for it, offers no KVM. Required with the plugin and with `profileDefaults.vm.privileged`: a whole number, not 0 (root's group), checked at `helm` time |
| `profiles[]` | `[]` | profiles to create with the chart: `name`, and any field of a profile's spec ([below](#the-profile-resource)), each put into the Profile as it is given. `allowlist` empty or left out is the bundled `files/allowlist.txt` (`--set-file 'profiles[0].allowlist=template/allowlist.txt'` for the repository's); `languages` left out is `profileDefaults.languages`, and `[]` is none; `access` must be one of `profileDefaults.access.options` (checked at `helm` time). The allowlist is the profile's own part, as it is: the operator adds the entries HardCode provides to the profile's languages, and the shared lists' |

### A cluster without requests or limits

By default every container the operator creates asks for some CPU and
memory and has a memory limit, so that a runaway build or proxy is
stopped before it takes the node. Some clusters run every pod without
requests or limits, on purpose: when only a few pods have requests, the
scheduler places pods badly, and a limit set too low stops a healthy
sandbox while the node has memory free. On such a cluster, switch the
operator's own off, and clear the two blocks `values.yaml` sets:

```yaml
profileDefaults:
  builtInResources: false
  resources: null
  dockerResources: null
admin:
  resources: null       # the admin's own container too, if you want
```

Then no container or init container the operator creates has requests or
limits. A container with a block of its own gets exactly that, with
nothing added (`profileDefaults.squidResources: {limits: {memory: 1Gi}}`
gives squid that limit and no requests), and a profile's `spec.resources`
and `spec.dockerResources` still come first, as given. Write `null`, not
`{}`: Helm merges an empty block with the chart's defaults, which leaves
them in place.

Without a memory limit, only the node stops a sandbox that uses too much
memory. Squid's descriptor table stays capped (`max_filedescriptors`)
either way. On such a cluster the admin's Settings offer **No limit** for
a profile's VS Code container and Docker sidecar, after a warning; with
the operator's own on, they don't, as the operator would give the
container a limit again.

### The `Profile` resource

```yaml
apiVersion: hardcode-app.github.io/v1alpha1
kind: Profile
metadata:
  name: team-a
spec:
  allowlist: |            # same format as a profile's allowlist.txt
    api.anthropic.com   rw
    github.com/team-a   rw
  languages: [python, node, build_essentials, docker, claude_cli]
  extensions: [eamodio.gitlens]
  image: registry.example.com/hardcode/vscode:1.0
  vscodeHost: team-a.code.example.com
  forwards:
    - { name: django, port: 9000 }
    - { name: app, enabled: false } # one of the chart's or the cluster's, switched off here
  home: { size: 50Gi }
```

| `spec.` field | Default | Meaning |
|---|---|---|
| `allowlist` | empty (the admin UI starts new profiles from the template) | the profile's own allowlist: its own entries, and an `off <entry>` line for each provided entry it switches off ([format](allowlist.md#entry-format)). The operator adds the entries HardCode provides |
| `languages` | `profileDefaults.languages`, or all of them | the languages and tools the profile is built around: `python`, `node`, `java`, `android`, `dotnet`, `go`, `rust`, `cpp`, `ruby`, `perl`, `build_essentials`, `docker`, `kubernetes`, `claude_cli`, `codex_cli` (an empty list: none). They decide the VS Code container's extensions and the allowlist entries HardCode provides. See [below](#languages-on-kubernetes) |
| `extensions` | `[]` | VS Code extensions of the profile's own (`publisher.name`, up to 100), kept installed besides those every VS Code container has and those of its languages; a change is installed or removed in the running container, without a restart; only publishers with a domain the Marketplace has verified |
| `owner` | empty | the email of the admin UI account the profile belongs to: that member sees and manages it there. Empty: only admins see it. The operator doesn't use it |
| `packages` | `[]` | Ubuntu packages of the profile's own (up to 200). The VS Code container installs them through its proxy each time it starts, which makes starting slower; a change restarts it. For more than packages, use `image` |
| `image`, `squidImage`, `docker.image`, `coredns.image`, `imagePullPolicy`, `imagePullSecrets` | `profileDefaults` | images |
| `suspended` | `false` | scale the VS Code container, squid and CoreDNS to 0; volumes stay |
| `user` | `dev` | the VS Code container user (the image's `USERNAME`); sets the home mount path |
| `upstreamDNS`, `internalRanges`, `clientRanges` | `profileDefaults` | |
| `vscodeHost` | empty | create an Ingress for VS Code on this host; empty means port-forward only. Ignored while the chart's `profileDefaults.vscodeHostTemplate` names every profile's host: the status's message says so |
| `vscodeToken` | empty | a fixed connection token; empty means generated once and kept in the token Secret |
| `access` | empty: `profileDefaults.access.default`, or none | the access option its Ingresses get, by name: one of the chart's `profileDefaults.access.options`. A name the chart doesn't have leaves the profile without any Ingress, and its status says so ([access options](#who-may-reach-a-profile-access-options)) |
| `forwards` | `[]` | forwards of the profile's own (`{name, port}`, up to 20, a name once), served at the host the chart's `forwardHostTemplate` makes, after the chart's and the cluster's shared forwards; an entry with the name of one of those gives it its port, and `{name, enabled: false}` switches it off ([Forwards](#forwards)) |
| `home`, `shared`, `docker` (`size`, `storageClass`; `docker.enabled`, `docker.privileged`, `docker.pruneHours`) | `profileDefaults` | sizes apply to new volumes and grow existing ones where the StorageClass allows expansion; they can't shrink. `docker.enabled: false` runs the profile without the privileged sidecar. `docker.pruneHours`: the profile's own hours for cleaning up unused Docker images and build cache (1 to 8760), `0` for never; unset, the chart's. The admin's Settings tab changes it |
| `vm` (`enabled`, `cpus`, `memory`, `size`, `storageClass`, `image`) | `profileDefaults.vm` | a [virtual machine](#a-virtual-machine-beside-vs-code) beside VS Code, in a sidecar of its pod, which `ssh vm` reaches. Needs the chart's KVM device plugin, or its privileged fallback; without either it doesn't start, and the status says why. `cpus` 1 to 255, `memory` at least 512Mi, `size` (the guest's disk) at least 1Gi: it grows, never shrinks. Switching it, or changing `cpus`, `memory` or `image`, restarts the VS Code pod and the guest with it. Only an admin changes it in the admin |
| `devices` | `[]` | devices of the node for the VS Code container itself: `kvm`, `/dev/kvm` through the chart's KVM device plugin. Without the plugin it isn't given (the VS Code container is never made privileged for it), and the status says so. A change restarts the VS Code pod. Only an admin changes it in the admin |
| `vmResources` | `profileDefaults` | the VM sidecar's resources; while the chart's `builtInResources` is on, its memory limit is never under the guest's memory and 512Mi |
| `resources`, `dockerResources` | `profileDefaults` | the VS Code container's and the sidecar's resources. While the chart's `builtInResources` is on, a memory limit is added when these leave it out (`profileDefaults`', or the operator's own); with it off, they are used as given. The admin's Settings change their memory limit ([admin](admin.md#settings)); a pod has no process limit per container |
| `env` | `{}` | extra environment for the VS Code container (`VSCODE_DEFAULT_FOLDER`, …); a name the operator also sets (the proxy, the CA bundle) takes this value instead |
| `extraVolumes`, `extraVolumeMounts` | `[]` | mounted into both the VS Code container and docker: the Kubernetes equivalent of `hardcode mount`. The pod has no `fsGroup`, and `chown-volumes` leaves these alone: their files must be readable (and writable, where they should be) by uid 1000 by their own owner and mode, such as a Secret's or ConfigMap's default mode, 0644 |
| `networkPolicy.enabled`, `.squidEgressCIDR`, `.squidEgressExcept` | `profileDefaults` | |

Names follow the admin's rule (`a-z`, `0-9` and `-`, up to 32 characters,
starting with a letter and not ending in `-`); the CRD refuses others,
since the name prefixes every Service and pod the profile gets, and a
Service name must start with a letter. (The CLI's local profiles may start
with a digit: Compose has no such limit.)

`status` carries `phase` (`Pending`, `Ready`, `Suspended`, `Error`; the
admin shows `Deleting` while Kubernetes removes a deleted profile),
`message` (what it is waiting for, such as
`waiting for vscode (ImagePullBackOff)`, or
`changes apply a few seconds after the last one`, and what couldn't be
made, such as `forward django not served: …` or `Ingresses not applied:
its access option ryan isn't one of the chart's …`), `observedGeneration`,
`dnsClusterIP`, `proxyURL`, `vscodeService`, `tokenSecret`,
`tokenRotatedAt` (when the new token VS Code was last given was asked
for), `lastReconciled`, `weakened` (what weakens the sandbox: `kvm`, or
`kvm (privileged)` while a VM's sidecar is privileged for it; absent
when nothing does) and `vm` (while the profile has a VM: `{state,
message, disk}`, `state` one of `pending`, `booting`, `ready` and
`stopped`; `disk`, `{size, asked}`, only while the guest's disk is
smaller than `vm.size` asks, its volume having no more room). `kubectl get profiles` (short name `hcp`) shows the
phase, the owner, the image, whether it is suspended, the DNS ClusterIP
and its age.

### Languages on Kubernetes

A profile is built around languages, as on your own computer: each one
opens its block of the allowlist and brings its VS Code extensions. What
differs is the image. With the `hardcode` command, a profile's languages
are build arguments, and the VS Code image is built with just those
toolchains. On Kubernetes the image is built beforehand and named in
`image` (or `profileDefaults.image`): **the image decides which toolchains
a VS Code container has**, and the default image has them all. A language
there decides:

- **the allowlist**: its block of provided entries (its registries). The
  operator gives the proxy the provided entries of the profile's languages
  and tools, and the chart's and the cluster's shared ones, with `spec.allowlist`, the
  profile's own entries and the provided ones it switches off
  (`off <entry>`), whenever it applies the profile, so the proxy follows a change of `spec.languages` within
  seconds, however it was made. An upgrade of HardCode whose blocks
  changed reaches every profile at the operator's next pass, which logs
  what changed (`profile team-a: allowlist Rust: + newrustsite.com`) and
  rolls the proxy; a provided entry a profile switched off stays off.
- **the extensions**: the operator writes the extensions the profile
  wants (every VS Code container's, those of its languages and tools, and
  its own `extensions`) into the ConfigMap `<profile>-vscode-extensions`
  (key `wanted`), which is mounted into the VS Code container as a
  directory, `/etc/hardcode/extensions`. The kubelet updates a ConfigMap
  mounted that way in a running pod (one mounted with `subPath` it never
  would), on its own sync period, typically within a minute.
  `hardcode-sync-extensions --watch` runs in the background in the
  container, notices the new list within seconds, installs what the
  profile now has and removes what it no longer has (extensions installed
  by hand in VS Code are left alone), one at a time, each held to the
  verified-publisher rule. The pod template doesn't change, so **nothing
  restarts**; the container picks a change up within about a minute. The
  sync logs its progress in the container's log (`[vscode] extensions: 9
  of 14 installed, installing 5` while it works, `[vscode] extensions: 14
  of 14 installed`, with `, 1 refused` or `, 1 to try again (a.b)` when
  there are any, once it is done), and why an extension couldn't be
  installed or checked, once for each reason (`[vscode] WARNING: VS Code
  extension a.b couldn't be installed or checked: not found on the
  Marketplace: c.d`); the admin's **Extensions** tab reads both. Such an
  extension is tried again after a minute, then after twice as long each
  time, up to an hour, and at once when the list changes.

A profile without `spec.languages` has the chart's
`profileDefaults.languages`, or all of them when that is empty; changing
`profileDefaults.languages` later changes the extensions and the provided
allowlist entries of such profiles at their next reconcile.

### The cluster's shared list

What every profile on the cluster has, those made later too, besides its
own and HardCode's and the chart's: a ConfigMap in the release's
namespace, `hardcode-shared`, which the admin makes the first time one of
its pages (**All allowlists**, **All forwards**) writes to it. Helm
doesn't own it, so `helm upgrade` never resets it, and `helm uninstall`
leaves it, as it leaves the accounts' Secret. Where the deployment defines
the profiles (`admin.declarative`), it is ignored: the operator reads none
of it, and the admin writes none.

| Key | Holds |
|---|---|
| `allowlist.txt` | entries in the allowlist's own form ([format](allowlist.md#entry-format)), one a line: every profile's proxy gets them under *Shared*, after HardCode's and the chart's and before the profile's own. A profile switches one off with `off <entry>` in `spec.allowlist`. Commented-out, `off` and `lan` lines aren't entries of it, and a line the proxy couldn't make sense of is left out of every profile's rules rather than stopping their proxies |
| `forwards.json` | a JSON list of `{name, port}`: every profile's forwards after the chart's ([Forwards](#forwards)). A profile switches one off with `{name, enabled: false}` in `spec.forwards` |

Nothing of it is copied into the profiles. Only admins change it, on the
admin UI or with `kubectl edit configmap hardcode-shared`; every profile
gets a change within seconds of the admin making it (a minute with
`kubectl`), and the proxies restart with a change of `allowlist.txt` as
they do with any change of a profile's allowlist.

The chart has a list of entries of its own, `profileDefaults.sharedAllowlist`,
in the same form, which changes only with the chart's values: every
profile's proxy gets it under *Shared by the chart*, after HardCode's
entries and before the ConfigMap's. A profile switches one of its entries
off in the same way. The operator checks it with the proxy's own rules: a
line that isn't an entry is left out of every proxy's rules and said in
every profile's status (`the chart's profileDefaults.sharedAllowlist: …`),
and its `off` and `lan` lines are ignored, as they belong in a profile's
own allowlist. **All allowlists** shows the chart's entries above the
ConfigMap's, and what is wrong with any of them.

### What the operator does

- Watches `Profile` objects in its namespace (and lists them all again
  every 60 s); events for one profile within 0.3 s are coalesced into one
  reconcile.
- On reconcile it **ensures** the CA Secret (an RSA-3072 CA valid 10
  years, generated with `openssl`, once) and the token Secret (24 random
  bytes, or `spec.vscodeToken`; a changed fixed token is written to the
  Secret and, through a hash in the pod template, **restarts the VS Code
  container** so the running server uses it; so does a new token written
  into the Secret, which is how the admin's **New token…** works: it
  writes the profile's `hardcode-app.github.io/token-rotated-at`
  annotation, which the operator sees, as the Secret), applies
  the DNS Service first so Kubernetes allocates its ClusterIP, then
  **server-side applies** the rest in this order: configuration, Services,
  the **NetworkPolicies**, and only then the pods, with that IP in the VS
  Code pod's `dnsConfig` (`dnsPolicy: None`: CoreDNS is the only
  nameserver). The Ingresses come last, each on its own: a host the API
  refuses puts the profile in `Error` with the reason, but leaves the
  isolated pods, and the other Ingresses, in place. It **removes** an
  Ingress, the forwards' Service or NetworkPolicies the profile no longer
  wants (host cleared, a forward gone, policies switched off, an access
  option the chart doesn't have).
- It reads the cluster's shared list, the ConfigMap `hardcode-shared`, on
  every pass (never in declarative mode), so a change of it reaches every
  profile, those made later
  too ([The shared list](#the-clusters-shared-list)). The admin has every
  profile reconciled at once after a change it makes; one made with
  `kubectl` arrives at the next pass, within a minute. A forwards list it
  can't read serves no shared forward, and every profile's status says
  so.
- The proxy's allowlist is **computed on every pass**: `spec.allowlist`
  with the entries this version of HardCode provides to the profile's
  languages, then the chart's and the cluster's shared entries, into the
  `<profile>-allowlist` ConfigMap; when that differs from what the
  ConfigMap had, each changed entry is logged.
- **Ready means the current policy is what's running.** A squid or CoreDNS
  pod counts only if it is Ready, not being deleted, and carries the hash
  of the allowlist just applied (the VS Code container likewise with its
  token hash); otherwise the status says `… still on the previous policy`.
  The proxy and DNS Deployments use the `Recreate` strategy: a policy
  change stops the old pod before the new one starts, so a replacement
  that can't start means no proxy rather than the previous policy
  carrying on.
- A StatefulSet's claim templates are immutable, so every VS Code
  container is created with all three (`home`, `shared`, `docker-data`;
  the last unused while the sidecar is off) and they are never touched
  again; the sidecar can be switched on and off freely. A size change is
  applied to the existing PVC (expansion, where the StorageClass allows
  it); a smaller size is reported in the status, not applied.
- A new volume's root is usually root's, which the containers' user
  (uid 1000) can't write in, and rootless `dockerd` changes its data
  root's mode as it starts, which only the owner may do: on a root-owned
  volume it stops at once, and the sidecar restarts over and over. So the
  VS Code pod's first init container, `chown-volumes`, gives the top
  directory of each volume its containers mount (`home`, `shared`, and
  `docker-data` while the sidecar is on) to uid and gid 1000, at every
  start, which changes nothing once done. Only the top: rootless Docker
  keeps the files of its containers' users under its subordinate ids
  (100000 and up), and a recursive change would make them root's inside
  the containers (a database that checks who owns its data would refuse
  to start). It runs as root with every capability dropped but `CHOWN`,
  from the VS Code image the pod has already.
- The VS Code pod has **no `fsGroup`**. With one, the kubelet goes
  through every file of every volume at each start, Docker's data with
  its image layers included, to give it that group and group read and
  write, which changes their group and permissions inside the containers
  and takes longer as the data grows (`fsGroupChangePolicy:
  OnRootMismatch` wouldn't spare Docker's volume, whose root `dockerd`
  sets to 710 at each start). Nothing of the pod's own needs one: its
  ConfigMaps keep their default mode, 0644, and the daemon's certificates
  are written by the user that reads them.
- A fresh home PVC is empty, unlike a Docker volume. A `seed-home` init
  container copies the image's home folder (VS Code server, Claude Code,
  dotfiles; the extensions aren't in the image) in once, entry by entry,
  and marks it `.hardcode-seeded` last, so a copy that was interrupted is
  done again and a seeded home is left alone.
- Every object carries an **owner reference** to the Profile, so deleting
  the Profile deletes all of it; the StatefulSet's
  `persistentVolumeClaimRetentionPolicy` (`whenDeleted: Delete`,
  `whenScaled: Retain`) removes the volumes with it and keeps them across
  suspend and resume.
- The squid and CoreDNS pod templates carry a hash of the allowlist, so
  **changing `spec.allowlist` rolls both** and the new rules are live
  within seconds; the VS Code container isn't restarted. Changing
  `spec.languages` or `spec.extensions` rewrites the extension ConfigMap
  only: the running VS Code container follows it, and isn't restarted
  either.
- Status is written through the `status` subresource when it changed (a
  write is a watch event; the operator ignores events that only carried
  its own status, so an unchanged profile settles instead of reconciling
  itself forever); pods becoming ready reach the status through the
  resync. An exception during reconcile puts the profile in `Error` with
  the message.
- Memory limits on every container by default: vscode 8Gi and sidecar
  4Gi (`resources`, `dockerResources`), squid 512Mi, CoreDNS 128Mi, the
  init containers 256Mi (`chown-volumes` 64Mi), the admin itself 256Mi,
  each with requests besides. A profile that sets resources without a
  memory limit gets the chart's (`profileDefaults`), or the built-in one
  when the chart has none. Squid's, CoreDNS's and the init containers'
  are set only in the chart (`profileDefaults.squidResources`,
  `.corednsResources`, `.renderAllowlistResources`,
  `.chownVolumesResources`, `.seedHomeResources`): the CRD has no fields
  for them. A runaway process is OOM-killed, never allowed to eat
  the node. A chart with `profileDefaults.builtInResources: false` turns
  the operator's own off: each container then has only what is configured
  for it, which may be nothing
  ([A cluster without requests or limits](#a-cluster-without-requests-or-limits)).

The VS Code pod: the `chown-volumes` and `seed-home` init containers
(above), the `vscode` container (uid 1000, `NET_RAW` dropped, proxy
variables and CA paths set exactly as with Compose, `ENABLE_DOCKER`
telling it whether a daemon is beside it, the extension list mounted
read-only at `/etc/hardcode/extensions`, 1Gi `/dev/shm`) and the `docker`
sidecar (privileged by default, proxy variables, `SSL_CERT_FILE` pointing
at the proxy CA), sharing the `shared` PVC and the daemon's client
certificates. No sandbox pod mounts a service-account token.

The sidecar runs Docker's image as it is, its entrypoint starting the
daemon under `rootlesskit` and Docker's `tini` (`docker-init`). There
`tini` isn't the first process, so the sidecar sets `TINI_SUBREAPER`:
`tini` then takes in the containerd shim each container leaves behind as
it exits, and reaps it, where it would otherwise stay a zombie (and
`tini` warns as it starts). While it cleans up unused images and build
cache (`docker.pruneHours`, 24 hours unless the chart or the profile
says otherwise), the sidecar's command is a short loop that runs `docker
image prune --all` and `docker builder prune --all` once an hour, through
the daemon's own socket (`unix:///run/user/1000/docker.sock`), and then
the image's entrypoint in its place, so the daemon starts and is watched
as without it. It is the same script as Compose's
(`cli/hardcode_cli/prune.py`).

The sidecar still runs Docker's own image, without HardCode's setup for
the proxy's certificate. A container that makes HTTPS requests needs
`/proxy-ca` mounted and `SSL_CERT_FILE` set to its bundle, and an image
build needs the certificate copied in. Moving the sidecar to HardCode's
image comes next.

A profile with a [VM](#a-virtual-machine-beside-vs-code) gets two more
things before its pod: its **key pair**, the Secret `<profile>-vm-key`
(an Ed25519 key made once with `ssh-keygen`), and its **disk**, the PVC
`<profile>-vm-disk`. The operator makes the disk itself, owned by the
Profile, rather than as a claim template, which an existing StatefulSet
can't gain; it grows it with a patch, and never shrinks it. The VS Code
pod then has:

- the `vm` sidecar: uid 1000, every capability dropped, a read-only root,
  no privilege escalation, and `hardcode-app.github.io/kvm: 1` from the
  device plugin, under the runtime's default seccomp profile; with the
  chart's fallback instead, privileged, with the node's `/dev/kvm` (a
  hostPath of type `CharDevice`). Its settings are
  in its environment, the disk's size in the ConfigMap `<profile>-vm`
  (which the sidecar reads as it starts, so that a larger disk restarts
  nothing). Its readiness probe waits for the guest's SSH server, and
  QMP's socket, which controls the VM, is in an emptyDir only the sidecar
  mounts;
- `kvm.group` as a supplementary group, and 120 seconds to stop, of which
  the sidecar gives the guest 100 to shut down;
- in the VS Code container, the private key, read-only, at
  `/etc/hardcode/vm`, the ssh client's settings for `vm` at
  `/etc/ssh/ssh_config.d/05-hardcode-vm.conf` (ahead of the image's
  proxy settings: ssh takes the first value it reads), and a known-hosts
  file of its own, in an emptyDir. The container's own security settings
  and resources stay as they are;
- VS Code's Service and the forwards' with `publishNotReadyAddresses`, so
  that a booting guest, which keeps the pod from being ready, never takes
  VS Code offline. That passes over VS Code's own readiness too: while
  it starts, a connection is refused rather than finding no endpoint,
  and nothing is reachable that wasn't.

The sidecar logs how big the guest's disk is, and how big `size` asks,
before the guest's console. The operator reads that line from the head of
the sidecar's log, among the sidecar's own lines before the guest's first,
a few times at most for each start of it, and says in the status when the
disk is smaller than the `size` the spec asks now. The guest writes to the
same log, so the note is for information only: nothing acts on it
([security](security.md#a-virtual-machine-on-kubernetes)).

`spec.devices: [kvm]` gives the `vscode` container the device plugin's
resource and the pod `kvm.group`, and nothing else. A profile with
neither renders exactly as it did before them.

NetworkPolicies: the VS Code pod may talk to its squid on 3128 and its
CoreDNS on 53, and accept 8000 and its forwards' ports (from
`networkPolicy.ingressFrom`'s peers, or anywhere without them); squid may
reach `squidEgressCIDR` (minus the exceptions) and kube-system DNS;
CoreDNS may send DNS anywhere. A VM's guest connects from the VS Code
pod, through qemu, so the same rules hold for it.

### RBAC

The operator reads its service-account token from the projected file each
time it is used, so the kubelet's rotation never leaves it with an expired
credential. Its ServiceAccount has a namespaced Role: full access to
`profiles` and `profiles/status`, `configmaps`, `secrets`, `services`,
`deployments`, `statefulsets`, `networkpolicies`, `ingresses`; read access
to `pods` and `pods/log` (for the blocked-traffic view, and how far a VS
Code container has got with its extensions); read, create
and patch on `persistentvolumeclaims` (to make a VM's disk, and to grow
volumes). Nothing cluster-wide: install
one release per namespace.

### How it maps to Compose

| With the `hardcode` command | On Kubernetes |
|---|---|
| `profiles/<name>/` (`.env`, `allowlist.txt`, override) | a `Profile` object: `spec.allowlist`, `spec.languages`, `spec.extensions`, `spec.image`, sizes, mounts |
| `hardcode -p name up` | the operator, as soon as the Profile exists |
| `hardcode --all allow …` | **All allowlists** in the admin UI, or `POST /api/shared/allowlist`: the cluster's shared list, which profiles made later get too; or the chart's `profileDefaults.sharedAllowlist` |
| `hardcode enable` / `disable` (a language) | `spec.languages`, switched on the admin's **Languages / Tools** tab (its allowlist entries and extensions; the image stays as it is) |
| `hardcode allowlist` | the admin's **Allowlist** tab, or `GET /api/profiles/{name}` (its `allowlist`) |
| `profiles/<name>/proxy/allowlist.txt` | the `<profile>-allowlist` ConfigMap |
| `hardcode extension add` / `remove` | `spec.extensions`, on the admin's **Extensions** tab, which also shows how far the installing has got |
| `hardcode mount` | `spec.extraVolumes` + `spec.extraVolumeMounts`, applied to vscode and docker |
| `hardcode device on kvm` | `spec.devices: [kvm]`, through the chart's KVM device plugin only |
| `hardcode forward` | `spec.forwards`, on the admin's **Forwards** tab (or **All forwards**, for every profile): an Ingress per forward, at the host the chart's `forwardHostTemplate` makes; `kubectl port-forward` to the VS Code pod while the chart has none |
| the gateway | an Ingress per profile (`vscodeHost`) and per forward, or `kubectl port-forward` |
| `hardcode down -v` / `profile remove` | `suspended: true` / deleting the Profile |
| the `pki` and `allowlist` one-shots | the CA Secret (once) and the render init container (every pod start) |
| `allowlist-watch`, which reloads the running proxy in place | none: the operator restarts the proxy and DNS server with each change |

### Chart layout

```
helm/hardcode/Chart.yaml
helm/hardcode/values.yaml
helm/hardcode/crds/profiles.hardcode-app.github.io.yaml   the CRD (installed by helm on first install; upgrade it with kubectl apply: the operator checks it keeps spec.access)
helm/hardcode/templates/operator.yaml           ServiceAccount, Role, RoleBinding, bootstrap Secret, Deployment, Service, Ingress
helm/hardcode/templates/profiles.yaml           the profiles from values
helm/hardcode/templates/kvm-plugin.yaml         the KVM device plugin's DaemonSet, with kvm.devicePlugin.enabled
helm/hardcode/templates/NOTES.txt               what helm install prints: how to reach the admin UI and the profiles
helm/hardcode/files/allowlist.txt               the bundled allowlist new profiles start with: their own part (the template's)
```

`tests/helm.py` and `tests/e2e_kind.py` test the chart and the operator
([Testing](testing.md)).
