# HardCode on Kubernetes

<img src="../assets/hardcode-128.png" align="right" width="96" alt="">

An **operator** turns `Profile` objects into sandboxes, and an **admin UI**
(email + password + authenticator app) lets a team manage them. Both run in
one small Deployment from the `hardcode-admin` image.

```
kind: Profile                         what the operator builds from it
apiVersion: hardcode-app.github.io/v1alpha1
metadata: { name: team-a }            team-a-vscode     StatefulSet (VS Code + rootless Docker) + Service [+ Ingress]
spec:                                 team-a-squid      Deployment + Service: inspecting proxy
  languages: [python, docker]         team-a-coredns    Deployment + Service: filtering DNS (VS Code's only nameserver), + a ConfigMap
  extensions: [eamodio.gitlens]       team-a-allowlist  ConfigMap, rendered by an init container in both
  allowlist: |                        team-a-vscode-extensions ConfigMap: the extensions VS Code installs as it runs
    api.anthropic.com   rw            team-a-proxy-ca   Secret (CA key + cert, generated once) + a ConfigMap with the cert
    github.com/team-a                 team-a-vscode-token Secret
  image: reg.example.com/vscode:1.0   three NetworkPolicies: the VS Code pod can reach squid and that DNS, nothing else
                                      (but the services of the egress options it is given, directly)
  vscodeHost: a.code.example.com      team-a-forwards   Service, and an Ingress per forward (team-a-forward.django)
  forwards: [{name: django, port: 9000}]
```

A profile's **languages and tools** come first: they decide which package
registries its allowlist opens (a block per language) and which VS Code
extensions the VS Code container installs, beside `extensions` of its own,
in the background and without a restart. The image decides which toolchains
exist; the default image has them all.

Everything a profile owns carries an owner reference, so deleting the
Profile deletes all of it, volumes included (the StatefulSet's PVC retention
policy). Each profile gets its own CA, token, DNS ClusterIP (allocated by
Kubernetes and fed back into the pod's `dnsConfig`) and allowlist, so
profiles are isolated from each other and can run different images.

| Compose stack | Chart |
|---|---|
| `profiles/<name>/` (.env, allowlist.txt, override) | a `Profile` object: `spec.languages`, `spec.extensions`, `spec.allowlist`, `spec.image`, sizes, mounts |
| `hardcode enable/disable <lang>`, `hardcode extension add` | the **Languages / Tools** and **Extensions** tabs, or a patch to `spec.languages` / `spec.extensions` |
| `hardcode -p name up` | the operator, as soon as the Profile exists |
| `hardcode --all allow …` | `profileDefaults.sharedAllowlist` in the chart's values, or **All allowlists** in the admin UI (the cluster's shared list); profiles made later get both |
| `hardcode mount` | `spec.extraVolumes` + `spec.extraVolumeMounts` (PVCs), applied to vscode and docker |
| `hardcode forward` | `spec.forwards` → an Ingress per forward at the chart's `forwardHostTemplate`; **All forwards** for every profile |
| the gateway | `vscodeHost` → an Ingress per profile, and one per forward, or `kubectl port-forward` |

## Requirements

- A CNI that **enforces NetworkPolicy** (Calico, Cilium, Antrea, …). Without
  it the VS Code container has normal pod networking and the allowlist only applies to
  traffic that chooses to use the proxy.
- A node that allows a **privileged container** for the rootless Docker
  sidecar (`profileDefaults.docker.privileged`), or `docker.enabled: false`.
- A **registry** the cluster can pull `vscode`, `hardcode-squid` and
  `hardcode-admin` from.
- An Ingress controller if you want VS Code and the admin UI reachable without
  port-forwards. Put TLS in front of both; the admin UI's session cookie is
  marked `Secure` when it sees `X-Forwarded-Proto: https`.

## Install

Build and push the images (the VS Code image is about 12 GB):

```sh
hardcode build
docker build -f images/admin/Dockerfile -t hardcode-admin .
for i in hardcode-vscode:default hardcode-squid:latest hardcode-admin:latest; do
  docker tag $i registry.example.com/hardcode/${i%%:*}:1.0 && docker push registry.example.com/hardcode/${i%%:*}:1.0
done
```

```sh
helm upgrade --install hardcode helm/hardcode -n sandbox --create-namespace \
  --set admin.email=you@example.com --set admin.password='a long bootstrap password' \
  --set admin.image.repository=registry.example.com/hardcode/hardcode-admin --set admin.image.tag=1.0 \
  --set profileDefaults.image=registry.example.com/hardcode/vscode:1.0 \
  --set profileDefaults.squidImage=registry.example.com/hardcode/hardcode-squid:1.0 \
  --set 'profiles[0].name=default' --set-file 'profiles[0].allowlist=template/allowlist.txt'
```

Then (the chart's notes repeat this): port-forward or Ingress to the admin
service, sign in with the bootstrap admin, scan the QR code with your
authenticator app, and you're in. The bootstrap account is only used when no
accounts exist yet; add the rest, admins and members, from the **People**
page. Accounts (scrypt password hashes, TOTP secrets, roles and rights)
live in the `hardcode-admin-users` Secret, members' requests in
`hardcode-admin-requests`; sessions are in memory.

Helm installs the CRD (`crds/`) on the first install only: after an
upgrade whose CRD changed, apply it with `kubectl apply -f
helm/hardcode/crds/`. An older CRD drops a profile's `spec.access` as it is
written, so while access options are configured the operator checks the
installed CRD as it starts and at every pass (a dry-run create, which
stores nothing): until the CRD keeps `spec.access`, no profile gets an
Ingress, each one's status says why, and the admin UI tells admins
([details](../docs/kubernetes.md#running-it-day-to-day)).

## The admin UI

- **Profiles**: status, owner, languages, image, allowlist size; create (choosing
  its languages first, from the template or as a copy of another profile,
  with an optional owner, image and VS Code host), open one.
- **A profile**: its languages (what each opens and brings), its extensions
  (the languages' and its own), its allowlist (toggle, add, delete, or edit
  as text), blocked traffic from its squid and CoreDNS pods with one-click
  allow, its forwards (a server in the sandbox at an address of its own;
  admins add and switch them), the VS Code URL and token, settings (image,
  host, access option, direct egress, volume size, Docker sidecar, Secrets
  for its environment, suspend), delete.
- **Requests**: members' requests for allowlist entries, to approve or deny
  (emailed to every admin when `admin.smtp` is set).
- **All allowlists** and **All forwards**: the entries and the forwards
  every profile has, those made later too: the chart's
  (`profileDefaults.sharedAllowlist`, `profileDefaults.forwards`), shown
  as they are, and the cluster's shared list, in the ConfigMap
  `hardcode-shared`, which admins change; a profile switches one off.
- **People**: admins and members; add, change a member's rights, remove,
  reset someone's 2FA. A member signs in too, and sees only the profiles
  they own.

Every change is a patch to the Profile object; the operator applies it within
seconds (squid and CoreDNS restart on an allowlist change). `kubectl` works
just as well: `kubectl edit profile team-a`.

### Profiles defined by the deployment

When the release is deployed from infrastructure code and everything that
shapes a profile should live there, set `admin.declarative: true` and
define the profiles in `profiles[]`. The admin UI then shows the profiles
read-only, with a line saying they are defined by the deployment, and its
API refuses every change to a profile or to the shared lists; the operator
ignores the `hardcode-shared` ConfigMap (the UI says so when it exists).
Status, VS Code's address and token, a new token, blocked traffic and the
accounts still work. A member's allowlist request is still recorded and
emailed: the admin sees the exact line to add to that profile's
`allowlist` in the values, copies it, and marks the request done (or
declines it). Without it, a `helm upgrade` puts back every field the chart
renders, so an entry approved in the UI on a chart-made profile would be
lost at the next deploy. Switched on where profiles exist already, it
leaves those made in the UI running (marked *not in the deployment's
values*) and the fields the UI set on chart-made ones in place: see
[Switching it on where profiles exist already](../docs/kubernetes.md#switching-it-on-where-profiles-exist-already)
for clearing them up.

## Values

See [values.yaml](hardcode/values.yaml); every key is commented. The main
ones: `admin.email`/`admin.password` (or `admin.existingSecret`),
`admin.image`, `admin.ingress`, `admin.url` and `admin.smtp` (the admins'
emails about members' requests), `profileDefaults.*` (images, sizes, docker,
`docker.pruneHours`: after how many hours every Docker sidecar cleans up
unused images and build cache, 24 by default, `setupTimeoutMinutes`: how
long a profile's setup script may run at a start, 10 by default, network policy, Ingress class for profiles with a VS
Code host, `vscodeHostTemplate` to name every profile's host from its
name, `forwardHostTemplate` and `forwards` for forwards,
`networkPolicy.ingressFrom` for who may reach the VS Code pods,
`sharedAllowlist` for entries every profile has, and `access` for access
options), `admin.declarative`, and `profiles[]` to create profiles with
the chart: every key of an entry but `name` goes into the Profile's spec
as it is given (any field of the CRD), and an empty or missing
`allowlist` is the bundled one. In a profile's `allowlist` and in
`sharedAllowlist`, a `github:OWNER/REPO` line (read-only or `rw`) is
one GitHub repository's two entries. A profile's `envFrom` names Secrets,
each labelled `hardcode-app.github.io/profile: <name>`, whose keys become
its VS Code container's environment
([Secrets in a profile's environment](../docs/kubernetes.md#secrets-in-a-profiles-environment)).
A profile's `setup` is a bash script its VS Code container runs at every
start, for tools the Ubuntu archive doesn't have
([A profile's setup script](../docs/kubernetes.md#a-profiles-setup-script)):
`setup: |` and its lines, or `--set-file 'profiles[0].setup=setup.sh'`.

**Access options** decide who may reach each profile through your
Ingress controller, without HardCode ever handling an address: each is a
name, a description, and Ingress annotations (a Traefik middleware with
an IP allowlist, say). A profile picks one (`spec.access`, or in the
admin UI); a profile without one gets `access.default`.

```yaml
profileDefaults:
  access:
    default: developers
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

The VS Code Ingress gets `ingressAnnotations` with the option's laid over
them, key by key; the forwards' Ingresses get the forwards' annotations
with the option's `forwardIngressAnnotations` laid over them (or, when it
has none, its `ingressAnnotations`; `forwardIngressAnnotations: {}` lays
nothing over them). An option sets annotations only: hosts
and TLS Secrets stay the chart's. A profile naming an option the chart
doesn't have gets no Ingress at all, and its status says why: it never
falls back to the default.

**Egress options** are direct paths from a profile's VS Code pod to
services in the cluster that the proxy can't carry, such as a dev
database: each is NetworkPolicy peers (`namespaceSelector` and
`podSelector` only, never an `ipBlock`), the ports it reaches (at least
one), and the exact names the profile's CoreDNS answers for it from the
cluster's DNS. A profile picks them by name (`spec.egress`, which only
admins and the chart set); the proxy doesn't see that traffic, and the
Docker sidecar's containers share it. A change restarts nothing.

```yaml
profileDefaults:
  egress:
    options:
      mssql:
        description: The dev cluster's SQL Server
        to:
          - namespaceSelector: { matchLabels: { kubernetes.io/metadata.name: mssql } }
            podSelector: { matchLabels: { app: mssql } }
        ports: [{ port: 1433, protocol: TCP }]
        names: [mssql.mssql.svc.cluster.local]
profiles:
  - name: team-a
    egress: [mssql]
```

A profile naming an option the chart doesn't have goes without it, and
its status says so ([details](../docs/kubernetes.md#services-in-the-cluster-egress-options)).

Every container the operator creates has CPU and memory requests and a
memory limit of the operator's own unless the chart gives it a
`resources` block (`profileDefaults.resources`, `.dockerResources`,
`.squidResources`, `.corednsResources`, and the init containers'
`.renderAllowlistResources`, `.chownVolumesResources` and
`.seedHomeResources`); a profile's
`spec.resources` and `spec.dockerResources` come first. On a cluster that
runs its pods without requests or limits on purpose, set
`profileDefaults.builtInResources: false`, with `profileDefaults.resources`
and `.dockerResources` (and `admin.resources`, if you want) given as `null`:
then no container has any but those you configure, used as given. `null`,
not `{}`, since Helm merges an empty block with the defaults. See
[A cluster without requests or limits](../docs/kubernetes.md#a-cluster-without-requests-or-limits).

## Tests

`tests/helm.py` lints and renders the chart; `tests/admin.py` runs the
operator and the API against an in-memory Kubernetes API; `tests/e2e_kind.py`
installs the chart on a local kind cluster, signs in with TOTP through the
API, checks a member's view and an approved request, and checks the
operator builds, changes and deletes profiles for real
(squid and CoreDNS pods come up; the VS Code image isn't loaded, so those pods
stay Pending, but for one whose Docker sidecar starts on volumes the
cluster has just provisioned).

The full documentation is in [docs/kubernetes.md](../docs/kubernetes.md) (chart, CRD, operator) and [docs/admin.md](../docs/admin.md) (UI with screenshots, API).
