# Security model

HardCode is a sandbox for running code and AI agents you don't fully
trust, with a narrow path to the outside that you can inspect. This page is
the complete account: what is enforced, where, and what isn't. For
practical advice on using HardCode so that you stay protected, read
[Staying safe](staying-safe.md).

## The boundary

The sandbox is the **container and its network**, not the user account.
`dev`, the user inside, has `sudo` without a password, and that's fine:
even root in the VS Code container has no route out and no capability to
make one.

```
  trusted: your computer, your browser, the hardcode command and its stack, your profiles
  ─────────────────────────────────────────────────────────────────
  untrusted: everything inside vscode and docker (code, tools, Claude, containers)
             their only exits: squid (allowlisted URLs) and CoreDNS (allowlisted names)
```

`vscode` is the container VS Code and your tools run in, `docker` the
Docker daemon beside it, `squid` the proxy that checks every web request,
and CoreDNS the DNS server that answers name lookups.
[Architecture](architecture.md) shows how they fit together.

## Enforced

### The network

- **No route out.** `vscode` and `docker` are attached only to an
  `internal` Docker network in **isolated gateway mode** (Docker 28+): no
  default route, and no address on the host's side of the bridge, so
  services listening on your computer can't be reached through it either.
  On Kubernetes, a namespace-wide policy the chart installs denies all
  traffic to and from every sandbox pod before any profile exists; each
  profile's own policies then allow the VS Code container exactly two
  destinations, its squid and its CoreDNS, and let nothing in but
  VS Code's port and the ports of its forwards, from the peers the chart
  names (`profileDefaults.networkPolicy.ingressFrom`; anywhere without
  them). Those policies are applied before the pods they isolate, and an
  Ingress the API refuses can't keep them from being applied. Sandbox
  pods carry no service-account token.
- **Every HTTP(S) request is checked by URL and method.** Traffic leaves
  only through squid, on ports 80 and 443 (and the port of each `ssh`
  entry, to its host), to host names only (no IP addresses; the allowlist
  refuses them). Squid decrypts HTTPS with the
  profile's own certificate authority, so read-only entries can't be used
  to upload, and a path entry really is limited to that path: dot segments
  (`/allowed/../secret`, `%2e%2e`, `..%2f`, `..;`) and backslashes, plain or
  `%5c`-encoded, are refused in every request, since a server may tidy them
  away (servers written with Windows in mind treat a backslash as a
  separator). Refused requests trigger no DNS lookups. `tests/proxy.py`
  checks all of this against a real squid and a server that tidies paths,
  over plain HTTP and through an inspected HTTPS tunnel, and that an
  upstream certificate nobody vouches for is refused.
- **An allowed name can't point inside.** After the name and URL checks,
  squid resolves the name and refuses loopback, link-local (cloud
  metadata), private and shared address space (`EGRESS_INTERNAL_RANGES`;
  `internalRanges` on Kubernetes, where the NetworkPolicy excludes the same
  ranges). So a name someone allowed from *Blocked traffic* can't reach
  your computer, your local network or a metadata service, even if it
  resolves there.
- **A name on your network reaches one address, and only that.** A
  `lan <name> <address>` line is an exception for one exact name: squid
  resolves that name from its own hosts file, never from DNS, and lets
  it reach that address. Any other name that points at the address is
  still refused, and a pin without an entry for its name allows nothing.
  The address must be inside the internal ranges and can't be loopback,
  link-local, multicast or `0.0.0.0/8`. HardCode asks before adding one,
  checks at every start and `hardcode apply` whether the name still resolves
  there, and never moves a pin by itself. Over `ssh`, a pin is a whole
  tunnel to that host's port, uninspected, like any `ssh` entry.
  The proxy also refuses, for every name, the addresses of its own
  networks and their gateways (on Compose, a gateway is your computer)
  and the sandbox's own network (`DEVNET_SUBNET`), so no pin reaches the
  sandbox's containers or your computer; the command refuses a pin to any
  address of your computer before it is written.
  `tests/proxy.py` checks all of this against the real squid.
- **DNS can't carry data out.** A name that isn't allowed gets NXDOMAIN
  ("no such name") from CoreDNS and is logged; queries straight to
  outside resolvers have no route.
- **No packet games.** The VS Code container drops `NET_RAW` and never had
  `NET_ADMIN`: no ARP or packet spoofing towards the containers beside it,
  no route changes. The containers on both the internal network and
  another one (squid, CoreDNS and the gateway) have IP forwarding
  switched off, so none of them can route for the internal network.
  CoreDNS runs read-only with every capability dropped but
  `NET_BIND_SERVICE`; squid and the gateway drop all capabilities and
  can't gain privileges.

### The proxy's certificate authority

- **It is per profile, and its key stays with squid.** The `pki` one-shot
  container (the operator, on Kubernetes) generates it into a volume (a
  Secret); the VS Code container and `docker` receive only the
  certificate. Squid checks upstream certificates against the public
  roots; a bad upstream certificate is an error, never silently accepted.

### The policy in force

- **An empty allowlist allows nothing.** Switching every entry off renders
  a deny-all policy and a DNS that answers NXDOMAIN to everything, not an
  error that would leave the previous policy running.
- **HardCode's own entries stay current, and a profile's exceptions stay
  put.** The entries HardCode provides (every profile's, and its languages'
  and tools') live in one place, the catalogue, and aren't copied into
  profiles. A fix to them (a host added, or one dropped because it
  shouldn't have been there) reaches every profile at its next start or
  `hardcode apply`, or on Kubernetes at the operator's next pass, and is
  printed or logged. A provided entry a profile switched off stays off through every
  update.
- **The proxy runs the policy the profile says, or the one it had.** The
  allowlist's renderer turns the list into the proxy's rules in a folder
  of its own, checks them with squid's own parser, and only then
  publishes them, file by file with a manifest of their sha256 last;
  squid takes a copy of a published policy only once it matches the
  manifest, checks it again with its own CA and networks, and only then
  reloads with it (SIGHUP). A policy either refuses is never loaded:
  squid keeps the one it has, which a reload with a bad rule would stop
  outright, and its healthcheck fails while it does. The renderer says
  what it published, by the list's sha256, so `hardcode` reports what
  the proxy has, not what it was given.
- **A change reaches a running proxy a few seconds after it is made.**
  An edit of the allowlist returns once it is written, and the proxy
  reloads with it in place five seconds after the list last changed (the
  `allowlist-watch` service; on Kubernetes, the operator restarts the
  proxy after waiting the same way): an entry you remove stays allowed
  until then, and a stream of changes holds the reload off until it
  stops. The app counts down meanwhile, and says *allowlist not applied*
  when the list is refused; `hardcode apply` gives the proxy the
  allowlist at once and fails if it is refused, for when a removal can't
  wait. The DNS server reloads its list within two seconds of the proxy
  (CoreDNS's `reload 2s`).
- **Changes that recreate containers wait the same way.** VS Code's port,
  a forward, a mount, the Docker daemon, a device or a new token is
  checked and written at once, and its containers are recreated five
  seconds after the profile's last such change, by a process of
  `hardcode`'s on your computer (`hardcode logs applier` shows what it
  did). Until then the containers run as they were: a new token, say,
  takes the old one's place only then. A change the containers can't be
  recreated with is undone, with the files as they were before it, and
  said.

### Docker inside the sandbox

- **Docker is rootless, and not `--privileged`**, on Compose. Containers
  you start inside, `--privileged` and `--network host` included, are
  inside the same network sandbox and go through the same proxy.
- **The daemon is Docker's own image, with one layer added.** The image
  (`images/docker`) is `docker:dind-rootless`, pinned by digest. Its
  dockerd, containerd, runc, rootlesskit and entrypoint are unchanged,
  which `tests/docker.py` checks. The added layer holds the image's own
  Python and a `runc` wrapper. The container keeps the security options,
  devices, volumes and limits it had before. On Kubernetes, the sidecar
  still runs Docker's image without the wrapper. On both, the container
  starts Docker's entrypoint through a few lines of shell that first
  start an hourly clean-up of the images no container uses and the build
  cache (`docker image prune` and `docker builder prune`, through the
  daemon's own socket; never containers, volumes or networks), and it
  sets `TINI_SUBREAPER`, so Docker's `tini` reaps what exited containers
  leave behind. Neither changes what the daemon may do.
- **Containers and builds trust the proxy's certificate, and nothing else
  changes.** The wrapper runs before the real `runc`:
  - For a container, it mounts a copy of each certificate bundle in the
    image, with the proxy's certificate added. The copy is removed with the
    container.
  - For a build step, it adds the certificate to the image's bundle and
    removes it before the layer is written; if it can't, the step fails.
    A `RUN` step that copies or moves the bundle elsewhere takes the
    certificate with it, and that copy stays in the image. The
    certificate is public and only that profile's proxy has its key, but
    an image built this way and used elsewhere trusts that proxy.
  - It covers Java trust stores, and sets `SSL_CERT_FILE` and
    `NODE_EXTRA_CA_CERTS`.

  It adds no capabilities, namespaces, devices or other mounts, and passes
  every other `runc` command through unchanged. Trusting the proxy's
  certificate adds no trust: all of a container's HTTPS goes through that
  proxy anyway.
- **An image's files are treated as untrusted.** The wrapper opens them
  only inside the image's root filesystem (`openat2` with
  `RESOLVE_IN_ROOT`), so a symlink can't point it at the sidecar's own
  files, such as the daemon's TLS key. It reads regular files only, up to
  10 MiB each.
- **On Kubernetes, one init container runs as root, with one
  capability.** A new volume is usually root's, and rootless Docker must
  own its data folder. So `chown-volumes`, the VS Code pod's first init
  container, makes uid 1000 the owner of the top folder of each of the
  pod's own volumes (home, `/shared`, Docker's) as the pod starts. It runs
  as root with every capability dropped but `CHOWN`, not privileged,
  unable to gain privileges and on a read-only filesystem, and it never
  goes inside a volume: a recursive change would make the files of
  Docker's containers root's inside them. It runs before anything from
  the sandbox does, from the same image as the VS Code container.
- **On Kubernetes, the VS Code pod has no `fsGroup`.** With one, the
  kubelet would give every file in every volume the group and group
  read and write at each start, Docker's image layers included, changing
  what their permissions are inside containers. Nothing of HardCode's
  needs it; a volume a profile mounts of its own (`extraVolumes`) must
  let uid 1000 in by its own owner and mode.
- **The Docker daemon is optional.** `hardcode docker off` (the switch on
  the docker row of the app's Overview, `docker.enabled: false` on
  Kubernetes) leaves the rootless daemon out of the profile entirely:
  nothing runs with `seccomp=unconfined` or privileged for it, and there
  is no `docker` inside. That is the harder sandbox, for profiles that
  don't need containers.

### KVM on Kubernetes: the device plugin

HardCode's KVM device plugin (`images/kvm-plugin`, the chart's
`kvm.devicePlugin`, off by default) gives pods `/dev/kvm` without making
any container privileged. A device plugin is part of the node's trusted
base: the kubelet gives a container whatever the plugin's answer to
`Allocate` names, devices and mounts alike, and the plugin shares the
kubelet's device-plugin directory with every other plugin on the node.
HardCode's answer is `/dev/kvm`, read-write, and nothing else (no mounts,
environment, annotations or CDI devices, and never `m`, which would let a
container make device files), which `tests/vm.py` checks against a
kubelet over the real API.

- **Nothing is privileged.** Both of the DaemonSet's containers drop every
  capability, can't gain privileges, have a read-only root, a memory limit
  and the runtime's default seccomp profile. The pod has no API token and
  no host network, PIDs or IPC, and a NetworkPolicy beside the DaemonSet
  takes its network away, in and out (where the CNI enforces policies): it
  talks to the kubelet over Unix sockets alone.
- **The plugin runs as root, for two files.** The kubelet's device-plugin
  directory is root's (mode 0750), and so is the kubelet's socket in it
  (0755): connecting to that socket, and making the plugin's own beside
  it, take root's ownership, and with every capability dropped that
  ownership is all root has. The plugin mounts that directory and nothing
  else of the node's; it never sees the node's `/dev`. The chart refuses
  a `kubeletDir` that doesn't end in `/device-plugins`, so that a typo
  can't give it `/var/lib/kubelet` (every pod's volumes) or `/`.
- **A second container sees the node's `/dev`, as an unprivileged user.**
  Whether `/dev/kvm` exists, and its owner and mode, can only be read
  where it is. A hostPath of `/dev/kvm` itself won't do: typed as a
  character device, the pod would never start on a node without one;
  untyped, the kubelet would make a directory at `/dev/kvm` on such a
  node, which KVM's device could then never take. So the probe mounts the
  node's `/dev`, read-only, runs as uid 65532 with no capabilities, looks
  at `/dev/kvm` with `lstat` every ten seconds, and writes what it saw to
  a file in memory that the plugin reads. The container runtime's device
  rules let it open none of the node's devices beyond the few every
  container has (`null`, `zero`, `random`, terminals): it sees the device
  files, and opens none. It isn't root, which owns most of `/dev`, so
  that the node's terminals those rules do allow (`/dev/pts`), which
  belong to whoever is logged in there, stay out of its reach.
- **None of the node's `/dev` is writable to the probe.** A read-only
  mount leaves the filesystems mounted inside `/dev` as they are, and two
  are anyone's to write: `/dev/shm` and `/dev/mqueue` (mode 1777). The
  mount is recursively read-only (`recursiveReadOnly`) wherever the node
  can do it: Kubernetes 1.33 (1.31 with its feature gate), containerd 2.0
  or CRI-O 1.30, Linux 5.12. It asks for that as `IfPossible`, not
  `Enabled`, which would keep the pod from starting on an older runtime:
  MicroK8s 1.34 and older run containerd 1.7 (1.35 has 2.1, 1.36 2.2).
  The chart leaves the field out for Kubernetes before 1.30, whose API
  server doesn't know it, rather than raising its own minimum.
  On every node, whatever its runtime, `/dev/shm`, `/dev/mqueue` and
  `/dev/pts` are hidden under empty, read-only folders of the pod's own,
  so the probe can't write the first two or reach the node's terminals.
  Those three are mounted on every node systemd boots; a node whose kernel
  has no POSIX message queues has no `/dev/mqueue`, and the probe can't
  start there (its pod says so). `/dev/hugepages` isn't hidden: the
  kernel makes it root's, mode 0755, where systemd mounts it, so the probe
  can't write it; and systemd doesn't mount it in a user-namespaced
  machine (LXD), where a hidden folder's missing mount point would keep
  the pod from starting.
- **KVM is advertised only where an unprivileged qemu can use it**:
  KVM's own device (10:232, not a link), owned by `kvm.group` and
  read-write for that group. On any other node, or when the probe's
  report is older than half a minute, dated in the future, or not what
  the probe writes (each field of its type), the plugin advertises
  nothing and refuses `Allocate`, and its log says why.
- **`kvm.group` is never 0.** Pods that use KVM get it as a
  supplementary group, and root's group would give them every file it
  may write; the chart refuses it, and so does the plugin.

### A virtual machine on Kubernetes

A profile's virtual machine (`vm`, off by default; only an admin switches
it on) is Ubuntu 26.04 run by qemu with KVM, in a sidecar of the
profile's VS Code pod (`images/vm`). It is no stronger a sandbox inside
the sandbox: code in the guest is as trusted as code in VS Code.

- **The guest is inside the profile's sandbox.** qemu's user-mode
  networking makes the guest's connections from the pod itself, so the
  pod's NetworkPolicies, proxy and DNS hold for the guest as they do for
  VS Code: its only way out is the profile's squid, and its allowlist.
  The guest's `apt` uses the Ubuntu mirrors every profile's allowlist
  has; a VM adds no entry.
- **The guest reaches the pod's loopback**, as `10.0.2.2` (user-mode
  networking's name for the host): VS Code's port, the Docker daemon's
  TLS API (2376) and whatever else listens on `127.0.0.1` in the pod. That
  is what the VS Code container's own processes reach, and nothing more.
- **Its SSH server is on the pod's loopback alone** (`127.0.0.1:2222`):
  the pod's containers reach it, and its Services, Ingresses and forwards
  don't (no forward may have port 2222). No other port of the guest's is
  reachable from outside it.
- **With the device plugin, nothing is privileged.** The sidecar runs as
  uid 1000 with every capability dropped, no privilege escalation, a
  read-only root and the runtime's default seccomp profile, and with a
  memory limit unless the chart's `builtInResources` is off; its one
  device is `/dev/kvm`. qemu adds its own seccomp
  sandbox (`-sandbox on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny`),
  so a guest that breaks into qemu can't start a program, change user or
  change its scheduling, and is still in an unprivileged container of
  the pod. What remains is KVM itself: a bug in the kernel's KVM is a
  way onto the node, and the profile is marked `weakened: kvm` in its
  status and in the admin, which asks before switching a VM on.
- **QMP, which controls the VM entirely**, is a socket in an emptyDir that
  only the sidecar mounts: the VS Code container can't reach it.
- **The privileged fallback.** Without the device plugin, the chart's
  `profileDefaults.vm.privileged` (off by default, and the chart's alone:
  a profile can't set it) makes the VM's sidecar privileged, with the
  node's `/dev/kvm` mounted. A privileged container sees every device of
  the node, and the container runtime hardly holds it in, so a way out of
  qemu is then a way onto the node as root. In particular:
  - `allowPrivilegeEscalation: false` is gone (Kubernetes refuses it
    beside `privileged`). The image has no setuid or setgid program left
    for a way up from uid 1000 (`tests/vm.py` checks), but whatever runs
    there could gain privileges by any other route.
  - The runtime's seccomp profile doesn't apply: containerd and CRI-O
    give a privileged container none, whatever it asks for, so the
    operator doesn't ask. qemu's own `-sandbox` is the only system-call
    filter left.
  - The VM's image (`vm.image`, the chart's or a profile's) then runs
    privileged on the node. Only an admin sets a profile's, through the
    API or `kubectl` (the admin's page has no box for it), as with
    `extraVolumes`; choose it as you would any privileged image.

  Only that sidecar is privileged: the VS Code container keeps its own
  settings, and a profile's `devices` never takes this route (without
  the plugin, it isn't given). The profile is marked `weakened: kvm
  (privileged)`, and the admin's question before switching a VM on says
  what that adds.
- **`kvm.group` is the whole pod's.** Kubernetes gives supplementary
  groups to a pod, not a container, so while the VM or `devices: kvm` is
  on, every container of the VS Code pod (VS Code, the Docker sidecar,
  the init containers) has the group. A container without `/dev/kvm`
  can't open it all the same, but the Docker sidecar is privileged by
  default (`docker.privileged`), and a privileged container has every
  device of the node: its rootless daemon, uid 1000 with the group, can
  then open the node's `/dev/kvm`. The containers that daemon starts
  probably can't, as rootless Docker sets their groups inside its user
  namespace, where the node's KVM group isn't mapped; that is untested.
  For the rest, the group reaches only files it owns, in the containers'
  images and volumes.
- **The key is the profile's, and the guest's root.** The operator makes
  an Ed25519 key pair for each profile once, with `ssh-keygen`, into the
  Secret `<profile>-vm-key`. The VS Code container has the private half
  read-only, mounted from the Secret, never written into the home; the
  guest accepts that key alone, made so at every boot. That holds for a
  guest nobody has tampered with, and no further: the key gives `dev`,
  with `sudo` and no password, so whoever held it could have left
  another way in. A key that may have leaked means a new disk, not only
  a new key ([how](kubernetes.md#a-virtual-machine-beside-vs-code)).
- **The disk's size in the status is the guest's to forge.** It comes
  from the sidecar's log, which the guest's console writes to as well.
  The operator reads only the sidecar's own lines before the guest's
  first, the first disk line among them, with numbers of at most 20
  digits and the `size` the spec asks, and a line that doesn't parse is
  no line. But once the kubelet rotates the log (which a guest can force,
  by printing enough), its head is the guest's alone, and root in the
  guest could write a line that passes. So the note is for information
  only: nothing acts on it, and at worst it says the disk is smaller than
  it is.
- **The guest's host key is trusted on first use**, into a known-hosts
  file in memory that each start of the pod begins empty: anything in
  the pod that could answer on the guest's port in its place could do
  what the guest can anyway.
- **The guest's image is pinned.** The cloud image baked into the
  sidecar is one dated build of Ubuntu's, by serial and SHA-256, checked
  as the image is built and moved only a week after it is published
  ([development.md](development.md#dependencies)); qemu is the archive's.

### The coding agents

- **Claude Code's telemetry and error reporting are off**, and their hosts
  (and the claude.ai connector proxy) aren't on the allowlist. Its own
  hosts (the API, sign-in, downloads) are the Claude Code CLI's block, on
  by default: `hardcode disable claude` closes them and removes its
  extension, as for Codex.
- **The Codex CLI** (on by default) can upload to OpenAI: its block opens
  `auth.openai.com`, `chatgpt.com/backend-api` and `api.openai.com`, all
  `rw`, as an agent that calls a model API must. Its metrics, crash
  reports and update check are off in its first configuration, and their
  hosts closed. `hardcode disable codex` closes the block. Codex's own
  sandbox (bubblewrap) needs user namespaces, which the VS Code container
  doesn't allow, so its first configuration runs it without one
  (`sandbox_mode = "danger-full-access"`): the container, its proxy and
  its network are the boundary, as for Claude Code. Allowing user
  namespaces in the container to give Codex its own would weaken the
  container for everything else.

"On by default" means that both are ticked when you make a profile from
the template, are what an empty answer to `hardcode up`'s first question
gives, and, on Kubernetes, are on in a profile that doesn't list its
languages while the chart's `profileDefaults.languages` is empty.

### VS Code and its extensions

- **VS Code is local and token-protected.** It is published on
  `127.0.0.1` only, with a connection token kept in the home volume. The
  token is treated as a credential: never written to a log (VS Code's own
  mention of it is hidden as it prints), hidden in the app and the admin
  until asked for, and replaceable at once (`hardcode token rotate`,
  *New token…*), which makes every copy of the old one useless.
- **Only verified VS Code extension publishers.** Each extension is
  checked before the running container installs it, with everything the
  Marketplace says it pulls in (dependencies, pack members) all the way
  down: a chain deeper than 16 levels is refused rather than checked part
  of the way. It is checked again as it arrives, and the whole set is
  removed if any of it fails; an install that fails part of the way leaves
  nothing behind either, and what was installed before it stays. There
  are explicit, reviewed exceptions. The rule keeps a mistaken or
  look-alike choice off a profile's list; it doesn't stop code inside the
  sandbox from installing extensions itself.
- **What VS Code has built in isn't looked for on the Marketplace.** A
  dependency or pack member that ships inside the image's VS Code (the
  Docker and Ruby extensions need `vscode.docker`, `vscode.yaml` and
  `vscode.git`) is never on the Marketplace, and is left out of the check
  and of the walk down what extensions pull in. Only the exact ids the
  image's own VS Code has count: read, at every check, from the manifests
  in its folder of built-in extensions
  (`/usr/share/code/resources/app/extensions`, from Microsoft's `.deb`),
  and only those whose publisher is `vscode`, the name the Marketplace
  keeps for VS Code itself. Not any `vscode.*` name: one this VS Code
  doesn't have counts as missing, and fails the check. The other
  publishers' extensions VS Code bundles there (`ms-vscode.js-debug`) are
  checked on the Marketplace like any other, and so is an extension asked
  about by name (on the list, or arriving in the home's extensions
  folder), whatever its id.

### The image

- **A profile's files stay out of every sandbox.** No container mounts
  the profile's folder. The VS Code container gets one file from it, its
  extension list, read-only; the allowlist's renderer (`allowlist` and
  `allowlist-watch`) gets its `proxy/` folder, where it reads the list
  the proxy is given and writes what it did with it. The renderer has no
  network, nothing in the sandbox reaches it, and `allowlist-watch` runs
  with every capability dropped but the one that lets it write in your
  folder (`DAC_OVERRIDE`), no new privileges, and a read-only filesystem. `hardcode mount` refuses a folder that is,
  holds or is inside HardCode's home. This matters most for a profile's
  own Dockerfile steps (`image/`): whoever can change them runs code on
  your computer at the next rebuild.
- **The image is built outside the sandbox.** Its packages and your own
  Dockerfile steps are built by your computer's Docker, with your
  computer's network, not through the allowlist. On Kubernetes, a
  profile's packages are installed by its VS Code container at start,
  through its proxy, from the Ubuntu archive every profile allows.

### Your computer's resources

- **Nothing can eat the host.** Every container has a hard memory limit,
  unless you take one away (below): on Compose, the VS Code container
  (`VSCODE_MEMORY`, 8g) and the Docker
  daemon (`DOCKER_MEMORY`, 4g) from the profile's `.env`, squid 512m,
  the allowlist's renderer 256m (squid's parser, which checks each
  policy, sizes its tables for squid's descriptors), CoreDNS 128m, the
  gateway and the one-shots less; on Kubernetes the same
  for every container (`resources`, `dockerResources`; a profile that
  leaves the memory limit out still gets the default), unless the chart
  switches the operator's own resources off
  (`profileDefaults.builtInResources: false`, for clusters that run every
  pod without requests or limits on purpose): then a container has only
  the limit configured for it, and without one nothing but the node stops
  it ([Kubernetes](kubernetes.md#a-cluster-without-requests-or-limits)).
  Squid's descriptor table is capped as well (`max_filedescriptors
  65536`; an unlimited container limit once made it allocate tens of
  GB). The VS Code
  container and the Docker daemon also have a process limit
  (`VSCODE_PIDS`, `DOCKER_PIDS`, from 512 to 4194304), which nothing can
  take away. A profile can change its two memory limits (at least 512m)
  and its process limits (`hardcode limit`, the app's Limits card, an
  admin's settings on Kubernetes), and can take a memory limit away
  ([not covered](#not-covered)).
- **What your computer reads from a sandbox is bounded.** Every
  container's log is rotated (at most 3 files of 10 MB, `x-logging` in
  `compose.yaml`), so a sandbox can't fill your disk through the proxy's
  log, which it writes just by making requests, and *Blocked traffic* and
  `hardcode logs` read a bounded amount. The limits are kept outside the
  sandbox, where it can't change them: `hardcode` stops any command it
  runs once it has printed more than 64 MiB (the extension status the VS
  Code container writes: 64 KiB, and taken only when it has the fields and
  sizes the extension sync writes, with no control characters in the
  reasons it gives, which `hardcode extensions` prints; the sync takes
  them out of what VS Code and the check say), and the app stops the
  command at 128 MiB and cuts a streamed line at 64 KiB. A command `hardcode` reads
  runs in a session of its own (on Windows, a job), so that what it starts
  is stopped with it, whether it ends, runs out of time or prints too
  much. That is best effort: a process that leaves the session, or on
  Windows one started in the moment before the job holds the command, is
  left running. Either way `hardcode` stops reading from it after a few
  seconds and lets go of its pipes, so nothing a command leaves behind can
  keep `hardcode` waiting. On Kubernetes the kubelet rotates logs, and the
  admin reads at most 16 MiB of one.

### The admin UI

- **A sandbox's policy is changed from outside it.** On Kubernetes, a
  profile's allowlist changes only through the admin UI's accounts or the
  Kubernetes API. The sandbox can't reach the admin: its policies let it
  reach its own proxy and DNS server, nothing else (the end-to-end test
  checks the admin among what it is refused).
- **Two roles, checked on every request.** An admin can do everything. A
  member works only on the profiles whose `spec.owner` is their email;
  anyone else's is `404` to them, as if it weren't there. The account is
  read on every request, so a change of role or rights applies at once,
  and the last admin can't be removed or made a member.
- **A member changes a policy only as their rights say**: not at all, by
  asking an admin to approve each entry, or at once; and read-write
  entries, ssh tunnels and names on the network each need a tick of their
  own. What an edit opens is judged by the allowlist the proxy would get
  before and after it, with the profile's languages, not by what the
  request names: switching on an entry an admin switched off, or
  `github:OWNER/REPO`, counts as the read-write entries it turns back on,
  whichever languages are on at the time. The cluster's shared entries,
  the chart's and the admins', count as HardCode's: switching one back on
  that an admin switched off needs the rights it opens.
  Taking something away is never held back.
- **What weakens a sandbox stays an admin's**: the image, the privileged
  Docker sidecar, the volumes and extra mounts, the environment, the
  network policy settings, the Ingress host, the access option, the
  forwards, the VM and the devices. A member's
  own profiles, and their copies of them, get the chart's defaults for
  these, as many as their rights allow; a copy keeps its source's
  allowlist, read-write entries included, but not its forwards.
- **The cluster's shared list is an admin's.** Its entries and forwards
  (the ConfigMap `hardcode-shared`) reach every profile, those made later
  and members' included, so only an admin adds or removes them; a profile
  may switch one off. Anyone who can edit that ConfigMap with the
  Kubernetes API can do the same. The chart's own shared entries
  (`profileDefaults.sharedAllowlist`) change only with its values; the
  operator checks each line with the allowlist's own parser, and a line
  that isn't an entry is left out of every proxy's rules (and said in every
  profile's status) rather than given to them.
- **Access options fail closed.** Who may reach a profile's VS Code and
  forwards is the ingress controller's to enforce, through annotations;
  the chart names sets of them (`profileDefaults.access.options`), and a
  profile picks one by name. An option lays its annotations over the
  chart's and can change nothing else: the chart refuses an option with
  any other key, so no option can move a host or a certificate. A profile
  that names an option the chart doesn't have, or would take a default
  that isn't one, gets no Ingress at all, VS Code's or its forwards', and
  an `Error` status saying why: it never falls back to the default or to
  the chart's annotations alone, either of which may let more people in.
  Only an admin picks a profile's option, and the admin UI refuses a name
  the chart doesn't have; a member sees its description, never its
  annotations. Helm installs a chart's CRD on the first install only, and
  an older CRD drops `spec.access` as a profile is written, which would
  quietly give a profile the default: while the chart has access options,
  the operator checks the installed CRD as it starts and at every pass,
  with a dry-run create (no new permission, nothing stored), and until it
  keeps `spec.access` no profile gets an Ingress. A check that fails keeps
  the last answer, so that a passing API error neither takes the
  Ingresses away nor gives them back. Before the first answer since it
  started, the operator applies nothing for up to a minute, then fails
  every profile closed, and keeps asking every few seconds. A profile of
  the chart's is told by an annotation the chart writes itself
  (`hardcode-app.github.io/release`), not by Helm's own,
  which a `helm template` pipeline such as Argo CD never writes.
- **Declarative mode keeps a profile's configuration in the chart.** With
  `admin.declarative`, the admin API refuses every write to a Profile's
  spec, and to the shared lists, whoever asks (members' requests are
  recorded, and an admin adds them to the deployment's values), and the
  operator ignores `hardcode-shared`. Nothing but the chart's values, and
  whoever can write Profiles with the Kubernetes API, can then change what
  a profile may reach or who may reach it; a `helm upgrade` can't quietly
  undo, or keep, a change made in the admin UI. It works from the switch
  on, not before it: a profile made in the admin UI or with `kubectl`
  before keeps running (marked *not in the deployment's values*, in the
  admin UI and its status), and a field the admin UI set on one of the
  chart's profiles, which the chart doesn't give, stays through every
  `helm upgrade`. Until they are moved into the chart's values or deleted,
  and those fields taken off, the chart isn't the only source
  ([clean-up](kubernetes.md#switching-it-on-where-profiles-exist-already)).
  Deleting a profile deletes its volumes too.
- **A forward is an admin's decision.** It publishes a server in the
  sandbox, with no token, to whoever reaches its address: a way in that
  the allowlist doesn't cover, through which code in the sandbox can hand
  data to anyone who reaches the host. Only an admin adds, moves, switches
  or removes one, on one profile or, through the cluster's shared list,
  on every profile, those made later and members' included; a member sees
  their profile's forwards and nothing more.
- **The chart names every forward's host**
  (`profileDefaults.forwardHostTemplate`), as it can VS Code's, so that no
  admin can claim a host another service serves. No two forwards get the
  same host (the profile made first keeps it), and a forward never gets a
  VS Code host or another Ingress's in the namespace, whichever came
  first: an Ingress controller could otherwise send a VS Code's requests,
  its token in their address, or an admin's sign-in, to a server in a
  sandbox.
- **The requests can't crowd each other out.** Each is at most 2 KB as
  stored, a member has at most 20 waiting and everyone 150, so the Secret
  they are kept in stays under Kubernetes' size limit; an approval is
  refused for a profile that no longer belongs to the member who asked.
- **Approving takes a signed-in admin.** The email about a request links
  to the portal and nothing more: approving is a request from the admin's
  own page, with a session that passed the password and the code, so a
  mail scanner that follows the link can't approve anything. The admin is
  shown what the change would open, as worked out from the allowlist, and
  the member's reason quoted as they wrote it.
- **The SMTP login is a Secret's**, given to the admin's container as its
  environment; with `starttls` or `tls` the server's certificate is
  checked.
- **The chart can name every VS Code host.** An admin types a profile's
  host as free text, checked only as a host name; where an ingress
  controller and external-dns act on every Ingress, that lets an admin
  claim a host another service on the same controller serves, or a DNS
  name in any zone external-dns writes. With
  `profileDefaults.vscodeHostTemplate`, the operator makes every
  profile's host from its name and ignores the profile's own, wherever
  the profile came from (the admin UI, `kubectl`, the chart), and gives
  none a host another Ingress in the namespace serves (the admin portal's,
  say): that one keeps it.
- **The admin trusts the Kubernetes API by the cluster's own CA**, the
  service account's `ca.crt` and nothing else, and checks the server's
  name. Python's extra strict checks (`VERIFY_X509_STRICT`, the default
  from 3.13) are off for that connection alone: some clusters' CAs
  (MicroK8s', older kubeadm ones) lack the `keyUsage` field they insist
  on, and every other client of the cluster trusts them as they are. The
  SMTP server's certificate is checked strictly.

### HardCode's own releases

- **The app installs only signed updates.** A release's app takes an
  update from the project's newest GitHub release only when its signature
  checks out against the key the app was built with
  (`release/updater.pub`) and was made for the version announced, so a
  tampered `latest.json` can't pass an older release off as newer; only
  over HTTPS; and only when you say so
  ([releasing.md](releasing.md#the-apps-updater)). Development and local
  builds have no updater. The key that signs updates is given to one job,
  which builds nothing and runs only the Tauri CLI's signer over the
  finished installers: the app's builds, and the hundreds of crates' build
  scripts they run, never hold it.
- **Known vulnerabilities are reported with every build.** A release's
  and a development build's description ends with what OSV-Scanner finds
  in what HardCode is built from (the app's crates, the Python pins) and
  in the images that are its boundary (squid, the gateway, the admin,
  the Docker sidecar, the KVM device plugin, the VM sidecar, CoreDNS),
  with the full list as
  `vulnerabilities.json`. The scanner, checksum-pinned in the build image,
  runs with no network, no token and a read-only filesystem against
  databases downloaded before it starts, so a compromised scanner could
  only misreport. Findings don't stop a release: a base image always
  carries some nobody has fixed yet.
- **Releases are built from nothing cached.** Any job that runs on `main`
  can write to the repository's Actions cache: CI's, and with it any build
  script or tool those jobs run. The release workflow restores none of it
  (no BuildKit cache, no cargo cache, no `target/`), so what it publishes
  comes from the commit and what the build downloads, pinned as the
  Dockerfiles and lock files say. Its actions are pinned by commit, and
  only the jobs that publish hold the permissions to; those run no
  third-party action, and no checkout leaves its token behind.
- **What is published can't be changed, and says where it came from.**
  Releases are immutable: once published, their files and tags are locked,
  and GitHub attests each release. Every file and image is also attested
  as built by the release workflow from its commit, which
  `gh attestation verify` checks ([releasing.md](releasing.md#what-a-release-publishes)).
  Only the repository's admins can push a release tag; no one can move or
  delete one, nor rewrite `main`'s history, and nothing merges into `main`
  until CI has passed.
- **What builds a release is pinned and a week old.** The BuildKit every
  image is built with, the build image's tools (the AppImage's included,
  which the Tauri CLI would otherwise download unchecked), the Rust and
  Python of the macOS and Windows builds, the crates and the Python
  packages: each pinned, checked by checksum or hash where it is
  downloaded, and taken only once it has been published for a week
  ([development.md](development.md#dependencies)).

## Not covered

- **A device you give a profile weakens the sandbox.** `hardcode device on`
  gives the VS Code container a device of your computer: `/dev/kvm`,
  `/dev/dri` (and `/dev/kfd`), or NVIDIA's GPUs through its container
  toolkit. Each is a part of your kernel that code in the sandbox can
  call, and a bug in it is a way out. NVIDIA's toolkit runs as root on
  your computer, and has had container escapes (CVE-2024-0132,
  CVE-2025-23266). Devices are off by default, the app and the command
  ask before switching one on, and the app marks the profile *weakened*
  while one is on. Only the VS Code container gets them, never the
  containers of the Docker daemon. On Kubernetes, a profile's VM and its
  `devices: [kvm]` do the same with the node's KVM
  ([above](#a-virtual-machine-on-kubernetes)).
- **A memory limit you take away weakens the sandbox.** `hardcode limit
  vscode --memory none` (or `docker`) writes `0` for the container's
  memory limit, which Compose takes as none: no `mem_limit` and no
  `memswap_limit`, so Docker records no limit on either
  (`HostConfig.Memory` and `.MemorySwap` both 0). Code in that container
  can then use all of your computer's memory, and swap: a runaway build, a
  leak or code that means harm can slow your computer to a crawl, and the
  kernel's out-of-memory killer may stop your own programs rather than the
  sandbox's. The limits stay on by default; the app and the command
  ask before taking one away, which is asked for by name (`none`), never
  by a number; the app marks the profile *weakened* while a container has
  none; and a copy of the profile gets the limit back. The process limits
  can't be taken away, and the proxy, DNS server and gateway keep their
  fixed limits. On Kubernetes, a container can be without a memory limit
  only where the chart switched the operator's own resources off
  (`profileDefaults.builtInResources: false`); while they are on, the
  operator gives every container one, whatever a profile's spec says, and
  the admin's settings offer none. Where they are off, the admin's
  settings ask before taking one away.
- **`rw` and `ssh` entries can receive data.** With credentials, anything
  allowed `rw` (the Claude API, a git namespace you push to) can be
  written to, and an `ssh` entry is a whole host with nothing inspected.
  The allowlist limits where traffic can go, not what is sent. Keep both
  short, and prefer paths to hosts.
- **Read-only is by HTTP method.** A service that accepts uploads through
  `GET` query strings would get through; none of the default entries do.
- **Credentials in the sandbox are available to everything in it.** What
  you sign in to inside the sandbox (Claude Code, Codex, git, an API key in
  an environment variable) is stored there, where any code running in the
  sandbox can read it and use it against whatever the allowlist allows.
  Give the sandbox narrowly scoped credentials, and revoke them when you
  no longer need them.
- **Squid sees plaintext.** It logs URLs, not bodies, but anyone with
  access to the `squid` container (or pod) can see decrypted traffic.
- **DNS allows subdomains** of every listed name, exact-host entries
  included. Their name servers belong to the same operator.
- **A writable host mount is a way out.** Anything inside, Claude
  included, can edit `.git/hooks`, `.git/config`, build scripts and the
  like in a mounted folder, and your computer runs them the next time you
  use that repository there. Mount read-only what you only need to read,
  and review changes before running them on your computer. And since
  `dev` has `sudo`, files written there as root are root's on your
  computer too (the usual file capabilities aren't dropped): expect to
  need `sudo` to clean up, and keep such mounts on filesystems mounted
  `nosuid`. Docker's user-namespace remapping, or rootless Docker, on your
  computer makes root in the container an unprivileged user outside: worth
  it for setups that need writable mounts.
- **`sudo` is root in the VS Code container.** The boundary is the
  container and the network, not the user account.
- **`docker` runs with `seccomp=unconfined` and `systempaths=unconfined`**
  on Compose (rootless user namespaces need them; the daemon itself is an
  unprivileged user), and **privileged by default on Kubernetes**. Switch
  it off on profiles that don't need Docker (`hardcode docker off`).
- **The token is the only protection for VS Code behind an Ingress** on
  Kubernetes. Put TLS and your own sign-in in front of it.
- **A forward has no protection of its own.** Whoever reaches a forward's
  address reaches the server behind it, which code in the sandbox runs: it
  can serve anything the sandbox holds (its files, the credentials in it)
  to anyone who reaches the host, whatever the allowlist says. A forward
  is as open as its Ingress's annotations make it: put your sign-in in
  them (`profileDefaults.forwardIngressAnnotations`, or an access
  option's). And by default any
  pod in the cluster can reach a VS Code pod's forwarded ports, and
  VS Code's, directly: `profileDefaults.networkPolicy.ingressFrom` keeps
  everything but the peers it names (your ingress controller's namespace)
  out.
- **Members can open what HardCode provides.** A member may switch
  languages and tools on and off, whatever their allowlist rights, and
  each opens the entries HardCode provides for it: Claude Code's and
  Codex's include read-write entries for their own services. A member
  whose rights say *edit* needs nobody's approval for what their ticks
  allow.
- **The Kubernetes API is above the admin UI's roles.** Anyone who can
  edit `Profile` objects, the `hardcode-shared` ConfigMap or the
  `hardcode-admin-users` Secret, in the release's namespace can change any
  sandbox's policy, or every sandbox's, or make themselves an admin. Keep that access to the people who run HardCode.
- **The admin's login throttle keys on the client address.** Behind a
  proxy, it believes `X-Forwarded-For` only from the addresses in
  `admin.trustedProxies`, read from the right, so a client can't pick its
  own; set them, or every client looks like the proxy. Anything that
  reaches the admin's pod directly from a listed address is believed just
  the same, so on a cluster a NetworkPolicy of your own should let only
  the proxies in (`admin.podLabels` gives the pod a label to select it
  by); listing the whole pod network without one trusts every pod in the
  cluster. Password hashing is limited to two at a time, so a burst of
  sign-ins can't exhaust the admin's memory; it can make sign-ins wait.
- **The app's updates are as trustworthy as the signing key.** Whoever
  holds it, and can publish a release in the project's repository, can
  ship an update every installed app accepts; keep it offline, with a
  password. The update check itself (one request to GitHub as the app
  starts) comes from your computer, not from a sandbox: the allowlist
  doesn't apply to the app.
- **NetworkPolicy doesn't isolate a pod from its own node.** Kubernetes
  allows traffic between a pod and the node hosting it regardless of
  policy, so the Compose stack's host isolation has no exact equivalent:
  node-local services (a metadata endpoint, a node-level DNS cache, the
  kubelet) need a node firewall or a CNI with host policies. Squid's own
  refusal of internal addresses still covers proxied traffic.

## Practices

[Staying safe](staying-safe.md) explains these step by step.

- Add git **namespaces**, never whole hosts (`github.com/ourcompany`, not
  `github.com`): a whole host lets anything inside read every public
  repository, and, with credentials, write to any it can reach.
- Give `rw` only to the hosts that need `POST`: the Claude API, the
  Marketplace, sign-in flows, the namespace you push to.
- Watch *Blocked traffic* before widening the list; most refusals are
  telemetry.
- One profile per trust level: a client's code in its own profile with its
  own allowlist, image and volumes; `hardcode docker off` where containers
  aren't needed.
- Keep `VSCODE_BIND=127.0.0.1`. To share a sandbox, put TLS and
  authentication in front, or use the Kubernetes chart.
- Treat a profile's folder (in your HardCode home) as configuration that
  encodes policy: review changes to its `allowlist.txt` like code.
- Keep HardCode up to date, and rebuild each profile's image after an
  update.

## Reporting a vulnerability

Found a way out of the sandbox? Please report it privately, through the
*Security* tab of the
[repository](https://github.com/hardcode-app/hardcode), rather than in an
issue.
