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
  (`ghcr.io/hardcode-app/hardcode-{vscode,squid,gateway,admin}`).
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
- **Not 8000 or 2376**: those are the pod's own (VS Code, and the Docker
  daemon's TLS API). A forward's name is a-z, 0-9 and `-`, up to 63
  characters, starting with a letter, so that no host of a forward looks
  like the ones other tools make of port numbers.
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

## Services in the cluster: egress options

A sandbox's only way out is its proxy, and squid carries HTTP, HTTPS and
the `ssh` entries' tunnels, nothing else. A dev database in the cluster
(SQL Server, Postgres) speaks a protocol of its own, and a `lan` line
can't help: it may not point into the cluster's own ranges, and a policy
written against a Service's address never matches anyway, since
kube-proxy rewrites it to a pod's before the policy is checked. Egress
options are the way: direct paths from a profile's VS Code pod to pods in
the cluster, which the chart names and a profile picks by name.

```yaml
profileDefaults:
  egress:
    options:
      mssql:
        description: The dev cluster's SQL Server
        # NetworkPolicy peers: namespaceSelector and/or podSelector only
        to:
          - namespaceSelector: { matchLabels: { kubernetes.io/metadata.name: mssql } }
            podSelector: { matchLabels: { app: mssql } }
        ports: [{ port: 1433, protocol: TCP }]
        # Exact names the profile's CoreDNS answers from the cluster's DNS
        names: [mssql.mssql.svc.cluster.local]
profiles:
  - name: team-a
    egress: [mssql]
```

A profile names its options in `spec.egress`. Only an admin picks them,
on the profile's **Settings** tab or as they make it, and the chart for
its own profiles; a member sees each option's description, names and
ports, never its peers. For each option a profile has, the operator:

- **adds one egress rule to the VS Code pod's NetworkPolicy**: the
  option's `to` and `ports`, nothing else. It is a direct path, not
  through the proxy: squid doesn't see what goes over it, check it or log
  it. The Docker sidecar shares the pod's network, so its containers and
  builds reach the service too. The policy sees the pods behind a
  Service, after kube-proxy has rewritten its address and port, so
  `ports` are the pods' own (the Service's `targetPort`), and a peer
  selects the pods: give it a `namespaceSelector`, as above, since a
  `podSelector` alone selects pods in HardCode's own namespace, where the
  profiles' pods are.
- **has the profile's CoreDNS answer the option's `names`**, exactly,
  from the cluster's DNS (the CoreDNS pod's own resolver). Not a name
  under one (`x.mssql.mssql.svc.cluster.local`) or beside it: every other
  name is filtered as before, `NXDOMAIN` unless the allowlist has it. List
  the Service's full name, as above; the VS Code container's search
  domains (`<namespace>.svc.cluster.local`, `svc.cluster.local`,
  `cluster.local`) complete a shorter one to it, so `mssql.mssql` works
  too. A name the allowlist answers already (one of its entries' hosts,
  or a name under one) stays the allowlist's.

The service's namespace must let the profile's pods in, if policies of
its own keep other namespaces out.

A change of a profile's options, or of the chart's, restarts nothing: the
operator rewrites the NetworkPolicy, which takes effect at once, and the
ConfigMap CoreDNS reads the names from (`<profile>-coredns`), which
reaches the CoreDNS pod when the kubelet next syncs its volumes (within
a minute or so) and CoreDNS then reloads within seconds. So a name goes
on answering a little while after its option is taken away, while the
path itself is closed. The profile's status lists the options in force
(`direct`), and the admin UI marks the profile *direct: mssql*: a path
the proxy doesn't see.

The chart checks the options as it is deployed: each name a-z, 0-9 and
`-`; `to` at least one peer, each a `namespaceSelector`, a `podSelector`
or both, at least one of them selecting by labels (empty selectors alone
are every pod of a namespace, the other profiles' included, or of the
cluster), labels and expressions the API server takes (In and NotIn with
values, Exists and DoesNotExist with none), and never an `ipBlock`;
`ports` at least one, each a number from 1 to 65535 (`endPort` for a
range; TCP unless `protocol` says `UDP` or `SCTP`): an option reaches
only the ports it lists; `names` exact DNS names, no wildcards; and
nothing else. A profile of its own (`profiles[]`) may name only options
it has, each once. The checks keep an option from being refused by the
API server, which would hold up the profile's policies; how narrow a
selector is stays the chart's to decide (`DoesNotExist` on a label no
pod has matches every pod).

**It fails closed.** A profile that names an option the chart doesn't
have (one removed since, or a name written with `kubectl`) goes without
it, rule and names, and its status says so (`egress option mssql left
out: it isn't one of the chart's (profileDefaults.egress.options)`); the
rest of the profile runs. A profile with `networkPolicy.enabled: false`
has no policy to add the rule to: while the chart's `defaultDeny` is on,
its pods reach nothing at all, the options' services included.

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
| let a sandbox reach a service in the cluster, such as a dev database | **Direct egress** on the **Settings** tab | `spec.egress` ([egress options](#services-in-the-cluster-egress-options)) |
| install a tool the Ubuntu archive doesn't have, such as a vendor's CLI | **Setup script** on the **Settings** tab | `spec.setup` ([setup script](#a-profiles-setup-script)) |
| decide what a member asked for | **Approve** or **Deny** on **Requests** (**Done** or **Decline** where the deployment defines the profiles) | `POST /api/requests/{id}/approve` |

Changes are live within seconds: the operator applies a profile's
changes five seconds after its last one, so several changes in a row are
one restart of the pods they touch (the proxy and DNS server for the
allowlist; VS Code for its settings, packages, setup script and a new
token), and an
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
is written. Of `spec.envFrom`, the admin says so as an admin saves it
(`the cluster's Profile CRD is older than this chart (it has no
spec.envFrom)`), and the VS Code container goes without the Secrets until
the CRD is applied and they are given again; the chart's `profiles[]`
are written by Helm, which says nothing, so apply the CRD before a
release whose profiles have `envFrom`. Of `spec.egress`, likewise: the
admin says so as an admin saves options, and the profile goes without
them (no rule, no names) until the CRD is applied and they are given
again; the chart's `profiles[]` lose it without a word, as `envFrom`
does, so apply the CRD before a release whose profiles have `egress`.
Of `spec.setup`, likewise: the admin says so as an admin saves a script
(`it has no spec.setup`), and the VS Code container starts without
running it; apply the CRD before a release whose profiles have `setup`.
The first operator that knows egress options restarts each
profile's CoreDNS once, as its configuration moves into a ConfigMap of
its own (`<profile>-coredns`). Of `spec.access`, a profile meant for a narrow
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

## Secrets in a profile's environment

A profile's VS Code container can take environment variables from
Kubernetes Secrets: a Vault token, an SSH private key, an API key. A
profile's `env` holds plain values in the Profile itself, readable by
anything that can read Profiles (and, from the chart's values, kept in the
Helm release); `envFrom` names Secrets instead, and the values stay in
them.

1. Make the Secret in the release's namespace, labelled for the profile:

   ```sh
   kubectl -n hardcode create secret generic ryan-dev \
     --from-literal=VAULT_TOKEN=… --from-file=SSH_PRIVATE_KEY=id_ed25519
   kubectl -n hardcode label secret ryan-dev hardcode-app.github.io/profile=ryan
   ```

2. Name it in the profile: in the chart's values,

   ```yaml
   profiles:
     - name: ryan
       envFrom:
         - secret: ryan-dev
   ```

   or on the admin UI's **Settings** tab (**Environment from Secrets**),
   or in `spec.envFrom` with `kubectl edit profile ryan`.

Each key of the Secret becomes a variable of the VS Code container, and of
no other container: not the Docker sidecar's, the proxy's or the DNS
server's. Kubernetes gives a container's own `env` precedence over
`envFrom`, so a variable HardCode sets (the proxy, the VS Code token, the
CA bundle) or the profile's `env` sets keeps that value; of two Secrets
with the same key, the one named later wins.

- **Only Secrets labelled for the profile.** The operator uses a Secret
  only when it carries the label `hardcode-app.github.io/profile` with the
  profile's name, and never one of its own (the proxy CA's, the VS Code
  token's), which carry that label too. For any other, such as the
  admin's accounts, another profile's Secret or one without the label, it
  leaves the VS Code pod as it is, and every other change of it waits (a
  new image, a new token: VS Code keeps the one it has, and the status
  says so), until the Secret is labelled or taken out of `envFrom`. The
  status says which and why: `envFrom: the Secret vault isn't labelled
  hardcode-app.github.io/profile: ryan: the VS Code pod is left as it is
  …`, in `Error`. The rest of the profile, its allowlist say, is still
  applied, and a suspended profile is still stopped; one resumed stays
  stopped until then.
- **A Secret that doesn't exist yet** holds the pod the same way, and the
  status says so (`the Secret ryan-dev doesn't exist yet: make it with the
  label …`). Kubernetes reads a Secret as the container starts, without
  asking anyone, so a pod that named one before it existed would start
  with whatever is made under that name later, labelled or not: another
  profile's token, as the operator makes it, say.
- **The operator looks again at every pass**, within a minute: a Secret
  made, or labelled, is given to the pod then.
- **A change of `envFrom` restarts the VS Code pod.** A change of a
  Secret's values doesn't: the container gets them at its next start (a
  change that restarts the pod, a new token, a restart of its own), as
  Kubernetes gives Secrets to `envFrom`.
- **To stop a profile using a Secret**, take it out of `envFrom`. Taking
  the label away leaves the VS Code pod as it is, the Secret still named
  in it, and a container that restarts reads it again; so does deleting
  the Secret, and a container that restarts then reads whatever is made
  under its name next, labelled or not.
- **Only admins and the chart set it.** Members see the Secrets' names on
  the Settings tab, never their values: neither the admin UI nor its API
  reads a Secret for this, and the operator reads their metadata alone.
  In declarative mode it comes through `profiles[]`, like every other
  field.

## A profile's setup script

On Kubernetes the VS Code image is shared. `spec.packages` installs
Ubuntu packages as the container starts, but a tool the archive doesn't
have, such as a vendor's CLI (HashiCorp's Vault, say) or a pinned binary
from a release page, needs a step of its own. A profile's own `spec.image`
works too, but it has to be built again for every HardCode release. A
**setup script** (`spec.setup`) is the lighter way: a bash script the VS
Code container runs at every start. With the `hardcode` command, a
profile's own Dockerfile steps do this job instead, once, as its image is
built ([Your own packages and steps](vscode-image.md#your-own-packages-and-steps)).

Give it in the chart's values,

```yaml
profiles:
  - name: ryan
    packages: [jq]
    setup: |
      # bash, run at every start of ryan's VS Code container
      …
```

or from a file with `--set-file 'profiles[0].setup=setup.sh'`, or on the
admin UI's **Settings** tab (**Setup script**), or in `spec.setup` with
`kubectl edit profile ryan`. Up to 65536 characters.

**How it runs:**

- At **every start** of the VS Code container: after the profile's
  packages, so it can use them, and before VS Code.
- As the container's user, `dev`, who has `sudo` without a password; in
  the home; with the container's environment: the proxy settings, the
  profile's `env` and the Secrets of its `envFrom`.
- Under `bash -euo pipefail`: the first command that fails, an unset
  variable, or a pipeline that fails part of the way ends it. Its standard
  input is empty, so nothing waits for an answer.
- Its output goes to the VS Code container's log, each line starting
  `[setup]` (blank lines are left out), and one line says how it went:
  `[vscode] setup script: done in 12s`, or a `WARNING:` that it failed or
  timed out (`kubectl logs ryan-vscode-0 -c vscode | grep setup`).
- It is **stopped after `profileDefaults.setupTimeoutMinutes`** (10 by
  default, up to 120): `TERM` to it and what it started, then `KILL` to
  whatever of that is left ten seconds later, so a hung download can't
  keep VS Code down. A process it moves out of its process group
  (`setsid`) is out of reach, and so is one it leaves running when it
  ends: both keep running. The profile's `env` can't change the timeout:
  `HARDCODE_SETUP` and `HARDCODE_SETUP_TIMEOUT` are the operator's.
- **A failure or a timeout doesn't keep VS Code from starting.** The
  profile's status says so, and nobody has to read the log to find out:
  `status.setup` has the `result` (`done`, `failed`, `timedOut`, or
  `running` while the container starts), the log's words for it (`failed
  with exit status 3 after 4s`) and when that container started. While
  that container runs, a failure or a timeout puts the profile in
  `Error`, its message saying `setup: the setup script failed with exit
  status 3 after 4s at the VS Code container's last start (…), and VS Code
  started anyway`. The operator reads the log once per start, once VS Code
  is up, its first 4 MiB. `unknown` means those have no word of the
  script: a VS Code image older than this HardCode (a profile's own
  `spec.image`, say) doesn't run it, or the script wrote more than that.
  The status is what the sandbox's own log says: it tells an admin how
  the script went, and is no check on what runs in the sandbox.
- **A change of the script restarts the VS Code pod**, as a change of its
  packages does, and so does a change of the chart's timeout, for every
  profile with a script. A change made while the script is still running
  waits for VS Code to come up, after the script ends or its timeout:
  Kubernetes replaces a StatefulSet's pod only once it is ready. To start
  again at once, delete the pod (`kubectl delete pod ryan-vscode-0`); it
  is made again with the change. The script reaches the container in a ConfigMap
  of the profile's, `<profile>-setup`, mounted at `/etc/hardcode/setup`;
  a profile without a script has neither, and its pod is as it was.
- **Only admins and the chart set it.** Members see it on the Settings
  tab. In declarative mode it comes through `profiles[]`, like every other
  field.

**Writing one:**

- **It runs on every start, and the container's filesystem starts fresh
  each time.** Only the home and the shared folder persist; what a script
  puts anywhere else (with `sudo`, under `/usr/local`) is gone at the next
  start, and done again. So every step checks before it acts: skip an
  install when the tool is already there, and keep downloads in the home
  rather than fetching them on every start.
- **Check for the version, not just the name.** Install into a folder
  named for the version in the home (`~/.local/opt/vault-1.2.3`) and link
  it into `~/.local/bin`, which is on the `PATH`. Then raising the pinned
  version installs the new one, and the script can remove the one before,
  so an old copy isn't kept for ever.
- **Removing a line from the script doesn't uninstall what it already put
  in the home.** Remove that by hand, or have the script remove it.
- **Verify every download against a sha256 pinned in the script**, never
  against the vendor's checksum file fetched alongside it: a compromised
  release comes with a matching checksum file. Take the pin once, from a
  release you've checked (HashiCorp signs each release's `SHA256SUMS`:
  check the signature with their key, then copy the line of the file you
  download).
- **Downloads go through the proxy**, so their hosts need allowlist
  entries: `releases.hashicorp.com/vault/` for the one below.
- **No secrets in the script.** Anyone who can read the Profile can read
  it, members on its Settings tab included. A token belongs in a Secret,
  given through [`envFrom`](#secrets-in-a-profiles-environment); the
  script reads it from its environment.

**An example: the Vault CLI**, one release, checked against its pinned
sha256, and installed only when that release isn't in the home yet. Fill
in the release you want and its sha256 (for an arm64 cluster,
`linux_arm64` and its own); raise both together to move to another, and
the one before is removed:

```bash
# The Vault CLI: one release, checked against the sha256 pinned here, and
# installed only when that release isn't in the home yet. Raise both
# together to move to another; the one before is removed.
vault_version="X.Y.Z"
vault_sha256="<the sha256 of vault_X.Y.Z_linux_amd64.zip>"

zip="vault_${vault_version}_linux_amd64.zip"
folder="$HOME/.local/opt/vault-$vault_version"
download="$HOME/.cache/setup/$zip"

if [ ! -x "$folder/vault" ]; then
  # Downloaded once, into the home: a start that fails after it doesn't
  # fetch it again.
  if [ ! -f "$download" ]; then
    mkdir -p "$(dirname "$download")"
    curl -fsSL -o "$download.part" "https://releases.hashicorp.com/vault/$vault_version/$zip"
    mv "$download.part" "$download"
  fi

  # Against the pin, never a checksum file fetched alongside.
  if ! echo "$vault_sha256  $download" | sha256sum --check --status; then
    rm -f "$download"
    echo "$zip doesn't match the pinned sha256; removed it" >&2
    exit 1
  fi

  rm -rf "$folder.part" "$folder"
  mkdir -p "$folder.part"
  unzip -q "$download" vault -d "$folder.part"
  mv "$folder.part" "$folder"
  rm -f "$download"
fi

mkdir -p "$HOME/.local/bin"
ln -sfn "$folder/vault" "$HOME/.local/bin/vault"

# The releases pinned before this one.
find "$HOME/.local/opt" -maxdepth 1 -name 'vault-[0-9]*' ! -name "vault-$vault_version" -exec rm -rf {} +

vault version
```

with the allowlist entry `releases.hashicorp.com/vault/`. The VS Code
image has `curl` and `unzip`. A Vault token for the CLI belongs in a
Secret the profile takes its environment from (`VAULT_TOKEN`, with
`VAULT_ADDR` in its `env`), not here.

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
- **Put a profile's secrets in Secrets labelled for it** (`spec.envFrom`),
  not in its `env`, which anything that can read Profiles reads. The
  label is the permission: whoever may label Secrets in the namespace
  decides what each profile may read, so label a Secret for the one
  profile that needs it ([Secrets in a profile's environment](#secrets-in-a-profiles-environment)).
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
- **Keep egress options narrow.** Each is a path around the proxy: what
  goes over it isn't checked or logged, and the Docker sidecar's
  containers share it. Select the service's own pods by their labels in
  its own namespace, list only its ports, and give it only to the profiles
  that need it ([egress options](#services-in-the-cluster-egress-options)).
- **Names on your network are off.** A profile's *On your network* names
  are ignored until the chart sets `profileDefaults.lan.enabled: true`;
  a profile can't switch it on. When it is on, each name in use gets one
  egress rule for the proxy: its address alone, on its `ssh` port or on
  80 and 443. List the cluster's own pod and service ranges in
  `profileDefaults.lan.clusterRanges`: the operator can't read them
  itself, and until they're listed it ignores every pin, as the admin's
  card says. Pins into those ranges are refused.

The [security model](security.md#not-covered) lists every limit.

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
| `profileDefaults.sharedAllowlist` | empty | allowlist entries every profile has, those made later too, in the allowlist's own form (a `\|` block): after HardCode's entries and before the cluster's shared list and the profile's own. A profile switches one off with `off <entry>`. A `github:OWNER/REPO` line, read-only or `rw`, is that repository's two entries, as `hardcode allow` writes them; one that isn't a repository fails at `helm` time. Any other line that isn't an entry is left out and said in every profile's status ([The cluster's shared list](#the-clusters-shared-list)) |
| `profileDefaults.upstreamDNS` | `/etc/resolv.conf` | where allowlisted names resolve (the node's resolvers), or IPs |
| `profileDefaults.home`, `.shared`, `.docker` | sizes 20Gi / 5Gi / 30Gi, default StorageClass; `docker.enabled: true`, `docker.privileged: true` | volumes and the Docker sidecar |
| `profileDefaults.docker.pruneHours` | `24` | clean up unused Docker images and build cache after this many hours: every hour, each Docker sidecar removes the images no container uses (running or stopped) that were built or pulled longer ago than that, and the build cache unused that long (`docker image prune --all` and `docker builder prune --all`, `--filter until=<hours>h`). Never containers, volumes or networks. Nothing else removes them, and the daemon's volume would fill up. The one surprise: an image someone built and hasn't run for that long goes too, and is built again when next needed. A whole number from 1 to 8760; `0`, empty or `null`: never (anything else fails at `helm` time). A profile can set its own (`spec.docker.pruneHours`). Each run is logged in the sidecar's log (`[prune] …`), a failure too. A change restarts the VS Code pod of every profile that takes this one |
| `profileDefaults.setupTimeoutMinutes` | `10` | how long a profile's [setup script](#a-profiles-setup-script) may run at a start of its VS Code container before it is stopped, with everything it started; VS Code starts anyway, and the status says so. A whole number of minutes from 1 to 120 (anything else fails at `helm` time). A change restarts the VS Code pod of every profile with a script |
| `profileDefaults.builtInResources` | `true` | whether the operator gives containers resources of its own: its requests and memory limits (below) where nothing is configured, and a memory limit on any block without one. `false` for clusters that run their pods without requests or limits on purpose: each container then gets exactly the block configured for it, and none without one. Give `resources` and `dockerResources` as `null` too, as `values.yaml` sets them ([below](#a-cluster-without-requests-or-limits)) |
| `profileDefaults.resources`, `.dockerResources` | 250m CPU / 1Gi requests, 8Gi limit; 100m / 256Mi, 4Gi | the VS Code container's and the sidecar's resources (Kubernetes `resources` blocks: requests and limits, CPU and memory). A profile can set its own. While `builtInResources` is on, a profile's without a memory limit gets the limit set here (and, without one here either, the built-in 8Gi / 4Gi) |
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
| `profileDefaults.forwards` | `[]` | the forwards every profile has, first: `[{name: app, port: 3000}]`; a name once, a port from 1 to 65535 other than 8000 and 2376 (checked at `helm` time). The cluster's shared forwards and a profile's own come after them |
| `profileDefaults.forwardIngressAnnotations`, `.forwardIngressTLSSecret` | empty: the VS Code Ingress's (`ingressAnnotations`, `ingressTLSSecret`) | the forwards' Ingresses' annotations (your sign-in: a forward has no token) and TLS Secret (forwards usually sit under a wildcard certificate of their own) |
| `profileDefaults.access.options`, `.access.default` | `{}`, empty | named sets of Ingress annotations a profile picks by name (`spec.access`): each option's `ingressAnnotations` over the chart's on VS Code's Ingress, and its `forwardIngressAnnotations` (when it has none, its `ingressAnnotations`; `{}`: nothing) over the forwards' annotations; a `description` for the admin UI, and nothing else (checked at `helm` time). `default` is the option of a profile without its own. A profile naming an option that isn't one gets no Ingresses ([access options](#who-may-reach-a-profile-access-options)) |
| `profileDefaults.egress.options` | `{}` | direct paths from a profile's VS Code pod to services in the cluster, not through the proxy, by name, which a profile picks (`spec.egress`): each option's `to` (NetworkPolicy peers: a `namespaceSelector`, a `podSelector` or both, selecting by labels; never an `ipBlock`), `ports` (at least one: `{port, protocol, endPort}`) and `names` (exact DNS names its CoreDNS answers from the cluster's DNS), with a `description` for the admin UI, and nothing else (checked at `helm` time). A profile naming an option that isn't one goes without it ([egress options](#services-in-the-cluster-egress-options)) |
| `profileDefaults.networkPolicy.ingressFrom` | `[]`: anywhere | the NetworkPolicy peers (`namespaceSelector`, `podSelector`, `ipBlock`) that may reach a VS Code pod, on VS Code's port and its forwards', e.g. your ingress controller's namespace; anything else fails at `helm` time. Only the chart sets it ([Forwards](#forwards)) |
| `profiles[]` | `[]` | profiles to create with the chart: `name`, and any field of a profile's spec ([below](#the-profile-resource)), each put into the Profile as it is given. `allowlist` empty or left out is the bundled `files/allowlist.txt` (`--set-file 'profiles[0].allowlist=template/allowlist.txt'` for the repository's); `languages` left out is `profileDefaults.languages`, and `[]` is none; `access` must be one of `profileDefaults.access.options`, and each of `egress` one of `profileDefaults.egress.options`, once (checked at `helm` time). The allowlist is the profile's own part, as it is: the operator adds the entries HardCode provides to the profile's languages, and the shared lists'. In it, a `github:OWNER/REPO` line, read-only or `rw`, is written into the Profile as that repository's two entries, `github.com/OWNER/REPO.git` and `api.github.com/repos/OWNER/REPO` (as `hardcode allow github:OWNER/REPO` writes them), and `off github:OWNER/REPO` as their two `off` lines; one that isn't a repository fails at `helm` time ([GitHub](github.md)) |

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
  envFrom:
    - secret: team-a-dev          # labelled hardcode-app.github.io/profile: team-a
  setup: |                        # bash, at every start of the VS Code container
    …
```

| `spec.` field | Default | Meaning |
|---|---|---|
| `allowlist` | empty (the admin UI starts new profiles from the template) | the profile's own allowlist: its own entries, and an `off <entry>` line for each provided entry it switches off ([format](allowlist.md#entry-format)). The operator adds the entries HardCode provides |
| `languages` | `profileDefaults.languages`, or all of them | the languages and tools the profile is built around: `python`, `node`, `java`, `android`, `dotnet`, `go`, `rust`, `cpp`, `ruby`, `perl`, `build_essentials`, `docker`, `kubernetes`, `claude_cli`, `codex_cli` (an empty list: none). They decide the VS Code container's extensions and the allowlist entries HardCode provides. See [below](#languages-on-kubernetes) |
| `extensions` | `[]` | VS Code extensions of the profile's own (`publisher.name`, up to 100), kept installed besides those every VS Code container has and those of its languages; a change is installed or removed in the running container, without a restart; only publishers with a domain the Marketplace has verified |
| `owner` | empty | the email of the admin UI account the profile belongs to: that member sees and manages it there. Empty: only admins see it. The operator doesn't use it |
| `packages` | `[]` | Ubuntu packages of the profile's own (up to 200). The VS Code container installs them through its proxy each time it starts, which makes starting slower; a change restarts it. For more than packages, use `setup` |
| `setup` | empty | a bash script the VS Code container runs at every start, after its packages and before VS Code, up to 65536 characters: as `dev` (with `sudo`), in the home, with the profile's `env`, `envFrom` and the proxy, under `bash -euo pipefail`, its lines in the container's log after `[setup]`, and stopped after the chart's `setupTimeoutMinutes`. A failure or a timeout doesn't keep VS Code from starting; `status.setup` says how it went. A change restarts the VS Code pod. No secrets: anyone who can read the Profile can read it. Only admins and the chart set it ([A profile's setup script](#a-profiles-setup-script)) |
| `image`, `squidImage`, `docker.image`, `coredns.image`, `imagePullPolicy`, `imagePullSecrets` | `profileDefaults` | images |
| `suspended` | `false` | scale the VS Code container, squid and CoreDNS to 0; volumes stay |
| `user` | `dev` | the VS Code container user (the image's `USERNAME`); sets the home mount path |
| `upstreamDNS`, `internalRanges`, `clientRanges` | `profileDefaults` | |
| `vscodeHost` | empty | create an Ingress for VS Code on this host; empty means port-forward only. Ignored while the chart's `profileDefaults.vscodeHostTemplate` names every profile's host: the status's message says so |
| `vscodeToken` | empty | a fixed connection token; empty means generated once and kept in the token Secret |
| `access` | empty: `profileDefaults.access.default`, or none | the access option its Ingresses get, by name: one of the chart's `profileDefaults.access.options`. A name the chart doesn't have leaves the profile without any Ingress, and its status says so ([access options](#who-may-reach-a-profile-access-options)) |
| `egress` | `[]` | the chart's egress options the profile has, by name (`profileDefaults.egress.options`, up to 20): direct paths from its VS Code pod, and its Docker sidecar's containers, to services in the cluster, not through the proxy, and their exact names in its CoreDNS. One the chart doesn't have is left out, and the status says so. A change restarts nothing. Only admins and the chart set it ([egress options](#services-in-the-cluster-egress-options)) |
| `forwards` | `[]` | forwards of the profile's own (`{name, port}`, up to 20, a name once), served at the host the chart's `forwardHostTemplate` makes, after the chart's and the cluster's shared forwards; an entry with the name of one of those gives it its port, and `{name, enabled: false}` switches it off ([Forwards](#forwards)) |
| `home`, `shared`, `docker` (`size`, `storageClass`; `docker.enabled`, `docker.privileged`, `docker.pruneHours`) | `profileDefaults` | sizes apply to new volumes and grow existing ones where the StorageClass allows expansion; they can't shrink. `docker.enabled: false` runs the profile without the privileged sidecar. `docker.pruneHours`: the profile's own hours for cleaning up unused Docker images and build cache (1 to 8760), `0` for never; unset, the chart's. The admin's Settings tab changes it |
| `resources`, `dockerResources` | `profileDefaults` | the VS Code container's and the sidecar's resources. While the chart's `builtInResources` is on, a memory limit is added when these leave it out (`profileDefaults`', or the operator's own); with it off, they are used as given. The admin's Settings change their memory limit ([admin](admin.md#settings)); a pod has no process limit per container |
| `env` | `{}` | extra environment for the VS Code container (`VSCODE_DEFAULT_FOLDER`, …); a name the operator also sets (the proxy, the CA bundle) takes this value instead, but for the setup script's `HARDCODE_SETUP` and `HARDCODE_SETUP_TIMEOUT`, which are the operator's. Plain values, in the Profile itself: a secret belongs in `envFrom` |
| `envFrom` | `[]` | Secrets in the namespace whose keys become environment variables of the VS Code container, and of no other container: `[{secret: team-a-dev}]`, up to 20, each once. Only a Secret labelled `hardcode-app.github.io/profile` with the profile's name is used, never one of the operator's own: for any other, or one that doesn't exist yet, the operator leaves the VS Code pod as it is, and the status names the Secret and why. A variable `env` or the operator sets keeps that value. A change restarts the VS Code pod; a change of a Secret's values reaches it at its next start ([Secrets in a profile's environment](#secrets-in-a-profiles-environment)). Only admins and the chart set it |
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
its access option ryan isn't one of the chart's …`), `direct` (the egress
options in force, when it has any), `setup` (how its setup script went at
the VS Code container's last start, when it has one: `result`, `message`
and `startedAt`), `observedGeneration`,
`dnsClusterIP`, `proxyURL`, `vscodeService`, `tokenSecret`,
`tokenRotatedAt` (when the new token VS Code was last given was asked
for) and `lastReconciled`. `kubectl get profiles` (short name `hcp`) shows the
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
off in the same way. A `github:OWNER/REPO` line in it, read-only or `rw`,
is that GitHub repository's two entries: the chart writes them as it
renders, and fails on one that isn't a repository. The operator checks
the list with the proxy's own rules: a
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
  Ingress, the forwards' Service, NetworkPolicies or the setup script's
  ConfigMap the profile no longer wants (host cleared, a forward gone,
  policies switched off, an access option the chart doesn't have, the
  script taken away).
- A profile's setup script goes into a ConfigMap of its own
  (`<profile>-setup`), which the VS Code container mounts, with the
  script's hash on the pod's template, so a change restarts it. Once the
  container is ready (the script runs before VS Code), the operator reads
  its log from the start, once per start, for the line that says how the
  script went, and keeps it in `status.setup`
  ([A profile's setup script](#a-profiles-setup-script)).
- For each Secret a profile's `spec.envFrom` names, it asks the API
  server for the Secret's metadata alone (`PartialObjectMetadata`, never
  its data) and checks its label, after making its own: one the profile
  may not use, or one that doesn't exist yet, leaves the VS Code
  StatefulSet unapplied, and the profile in `Error` saying why
  ([Secrets in a profile's environment](#secrets-in-a-profiles-environment)).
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

NetworkPolicies: the VS Code pod may talk to its squid on 3128 and its
CoreDNS on 53, and to each of its egress options' peers on that option's
ports, and accept 8000 and its forwards' ports (from
`networkPolicy.ingressFrom`'s peers, or anywhere without them); squid may
reach `squidEgressCIDR` (minus the exceptions) and kube-system DNS;
CoreDNS may send DNS anywhere.

CoreDNS reads its configuration from the ConfigMap `<profile>-coredns`
(`/etc/hardcode/coredns/Corefile`): the Corefile the allowlist is rendered
into, then a server block for each name of the profile's egress options
(`direct.server`), which forwards that exact name to the CoreDNS pod's
own resolver and answers `NXDOMAIN` for a name under it. Its `reload`
sees a change of either within seconds, without a restart.

### RBAC

The operator reads its service-account token from the projected file each
time it is used, so the kubelet's rotation never leaves it with an expired
credential. Its ServiceAccount has a namespaced Role: full access to
`profiles` and `profiles/status`, `configmaps`, `secrets` (its own; of
those a profile's `envFrom` names, it asks for the metadata alone),
`services`, `deployments`, `statefulsets`, `networkpolicies`,
`ingresses`; read access
to `pods` and `pods/log` (for the blocked-traffic view, how far a VS
Code container has got with its extensions, and how its setup script
went); read and patch on
`persistentvolumeclaims` (to grow volumes). Nothing cluster-wide: install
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
| `hardcode package add` / `remove` | `spec.packages`, installed as the VS Code container starts |
| a profile's own Dockerfile steps (`image/Dockerfile`, built once) | `spec.setup`, a script the VS Code container runs at every start ([A profile's setup script](#a-profiles-setup-script)) |
| `hardcode mount` | `spec.extraVolumes` + `spec.extraVolumeMounts`, applied to vscode and docker |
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
helm/hardcode/templates/NOTES.txt               what helm install prints: how to reach the admin UI and the profiles
helm/hardcode/files/allowlist.txt               the bundled allowlist new profiles start with: their own part (the template's)
```

`tests/helm.py` and `tests/e2e_kind.py` test the chart and the operator
([Testing](testing.md)).
