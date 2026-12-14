# Development

## Repository layout

```
compose.yaml                the stack, parameterised by profile; with images/ and template/ it ships inside the hardcode command
compose.image.yaml          merged after compose.yaml for a profile with Dockerfile steps of its own: HardCode's image as a base, the profile's steps on it
template/                   what a new profile starts from: .env (every setting, commented out), allowlist.txt, compose.override.yaml
images/vscode/              the VS Code image: Dockerfile, entrypoint.sh, sync-extensions.sh, verify-extensions.sh, ssh_config, ssh-proxy-config.sh, ssh-key.sh, github.sh, gh.sh, install-packages.sh
images/squid/               the proxy image: squid.conf, entrypoint, make-ca.sh (pki), allowlist-render.sh
images/gateway/             publishes ports from the internal network to the host (socat)
images/docker/              the Docker sidecar: Docker's docker:dind-rootless image with hardcode_runc.py on top, the runc wrapper
                            that gives containers and build steps the proxy CA; test_hardcode_runc.py, its unit tests
images/admin/               the Kubernetes operator + admin UI image; pyproject.toml and uv.lock, its Python packages
images/kvm-plugin/          the KVM device plugin (hardcode_kvm), which gives pods /dev/kvm; proto/, the kubelet's device-plugin API,
                            vendored with its licence; pyproject.toml and uv.lock, its Python packages; test_hardcode_kvm.py, its unit tests
images/vm/                  the VM sidecar: qemu and Ubuntu 26.04's cloud image; hardcode_vm.py, its entrypoint; test_hardcode_vm.py,
                            its unit tests
images/build/               the build image: the Ubuntu 26.04 environment everything is built and tested in (run.sh runs a command there);
                            pyproject.toml and uv.lock, its Python packages; uv/requirements.txt, uv itself
cli/hardcode                the command, runnable from the checkout (with the checkout's stack)
cli/hardcode_cli/           the Python package; cli/tests/ its unit tests; cli/pyproject.toml, and cli/setup.py, which puts the stack into the package
app/src/                    the desktop app's page; app/src-tauri/ the Rust shell
admin/hardcode_admin/       the operator and admin API (Flask); admin/tests/
helm/hardcode/              the chart: CRD, operator, profiles, the KVM device plugin
tests/                      the test suites, in Python (commits.py, lint.py, cli.py, app.py, admin.py, proxy.py, images.py, docker.py, vm.py, helm.py, release.py, maintenance.py, e2e_kind.py, run_all.py), their shared harness.py and their fixtures/
release/                    a release's steps (release.py), its known vulnerabilities (scan.py, scan.sh), its notes (notes.md, dev-notes.md), and the updater's public key (updater.pub, once there is one)
maintenance/                what keeps dependencies moving: what is pinned and how old (pins.py), and which updates merge themselves (merge.py)
docs/                       this documentation; docs/images/ the screenshots; docs/tools/ how they are made
assets/                     the icon
.github/workflows/          CI, the release, and the dependency updates (dependencies.yml)
pyproject.toml              Python formatting and lint settings (ruff, then isort; tests/lint.py --fix applies them)
AGENTS.md                   ground rules for anyone changing the code
```

## Conventions

- **The CLI is the source of behaviour.** The app shells out to
  `hardcode --json`; the admin imports `hardcode_cli` for the allowlist,
  blocked-traffic and language code. A rule about an allowlist entry, a port
  or a profile name lives once, in `cli/hardcode_cli`, with a unit test.
- **Python 3.9+, standard library only** in the CLI (YAML through `yq`,
  PyYAML or `yq`'s image, whichever exists). The admin adds Flask and,
  optionally, `qrcode`; both from the Ubuntu archive. No new runtime
  dependency without a discussion first.
- **Packages from the Ubuntu 26.04 archive first**; a vendor source only
  where the archive has nothing usable, with the reason written next to it.
  VS Code extensions only from domain-verified publishers; an exception is
  marked `unverified-ok` on its line and justified in a comment.
- **Every function has a test**; `docker compose`, the Kubernetes API and
  the clock are injected so tests are fast and need nothing installed.
- **Shell scripts** start with `set -euo pipefail` (or `-uo` where a
  failure must be reported, not aborted on) and quote everything.
- **The page code is plain JS**, no bundler, no framework; `esc()` every
  value you put in HTML.
- **Rust stays minimal**: find the CLI, run it, stream output, store
  settings. New behaviour goes into the CLI and the page.
- **Hard memory caps** on everything that runs locally during development
  and tests: `docker run --memory`, `docker update --memory` for kind nodes,
  `systemd-run --user --scope -p MemoryMax=` for host processes.
- **Everything builds and tests in Ubuntu 26.04 containers.** The build
  image (`images/build`) is the environment: the archive's toolchains plus
  a few pinned binaries, and Python packages locked by uv. `tests/*.py` and `app/build.sh` re-run themselves
  in it through `images/build/run.sh`; nothing is installed on
  workstations or CI runners, so every build is the same build. What's
  missing goes into the Dockerfile, pinned, not onto the machine.
- **Code is written to be read**: full docstrings, spaced-out functions,
  comments where the code isn't obvious; the rules for each language are in
  [AGENTS.md](../AGENTS.md#6-code-style).
- **Formatting is not argued about**: `tests/lint.py --fix` runs ruff
  (format and its default rules, a 120-column line) and then isort on the
  Python, as `pyproject.toml` configures them, and `cargo fmt` on the Rust;
  `tests/lint.py` checks.
- **Never touch a user's own profiles** from tests or tooling; use a
  temporary home (`--config`, as `tests/cli.py` does): outside the default
  home, profiles' Compose projects carry the home's id, so they can't be
  the user's.
- Documentation lives in `docs/` and is part of every change
  ([AGENTS.md](../AGENTS.md)).

## How to…

### Add a language to the image

1. `images/vscode/Dockerfile`: a section guarded by `INSTALL_<LANG>`, archive
   packages first; add the `ARG`.
2. `compose.yaml`: pass the build arg from `.env`, off by default
   (`${INSTALL_<LANG>:-false}`); `template/.env`: the key in the list of
   languages.
3. `cli/hardcode_cli/langs.py`: a `Lang` in `CATALOGUE` (key, display name,
   what it installs, the allowlist entries it opens and which take uploads,
   the VS Code extensions it brings), notes for entries whose name doesn't
   say what they are for (`NOTES`), and any aliases;
   `cli/tests/test_langs.py`. Its allowlist entries are nowhere
   else: every profile with the language gets them from here.
4. The key in the CRD's `spec.languages` enum.
5. `docs/vscode-image.md` and the README's table.

### Add a setting

A profile's `.env` holds only what differs, so a setting is its default in
`compose.yaml` (`${NAME:-default}`), which is where the CLI reads it from
too (`stack.defaults`), and a commented line with that default in
`template/.env`, which `cli/tests/test_langs.py` checks is there. Existing
profiles get the default without anything being written to them.

### Add a CLI command

1. `cli/hardcode_cli/ops.py`: the operation on one profile, returning a
   `Result`; tests in `cli/tests/test_ops.py` with `FakeRunner`.
2. `cli/hardcode_cli/cli.py`: the subparser and `cmd_*`, through `_for_each`
   if it should support `--all` (add it to `ALL_CAPABLE`); the `USAGE`
   block; `cli/tests/test_cli.py`.
3. If the app should expose it: a channel in `app/src/bridge.js` and the
   view in `app/src/app.js`; a scenario step in `tests/cli.py` if it writes
   files Compose must accept.
4. `docs/cli.md` (and `docs/app.md` with a regenerated screenshot).

### Add an admin API route

1. `admin/hardcode_admin/web.py`: the route, `require("full")`, `body()`,
   `HttpError` for client errors; `admin/tests/test_web.py` with the Flask
   test client and `FakeK8s`.
2. The page: `admin/hardcode_admin/web/app.js`.
3. `docs/admin.md`: the API table and, for UI changes, a regenerated
   screenshot (`docs/tools/screenshots.sh admin-…`, plus a fixture response
   in `docs/tools/admin-fixture.js` if the route is new).

### Change what a Profile creates

`admin/hardcode_admin/manifests.py` (`render`) with
`admin/tests/test_manifests_operator.py`; the CRD schema in
`helm/hardcode/crds/` for new spec fields; the Role in
`helm/hardcode/templates/operator.yaml` for new resource kinds;
`tests/e2e_kind.py`'s resource list; `docs/kubernetes.md`.

### Change the allowlist format

Four places must agree, in this order: `images/squid/allowlist-render.sh`
(what the proxy enforces), `cli/hardcode_cli/allowlist.py` (`validate`,
`parse_line`) with `cli/tests/test_allowlist.py`, the template's comments,
and `docs/allowlist.md`. The admin and the app inherit the CLI's rules.

### Regenerate the screenshots

`docs/tools/screenshots.sh` ([how it works](testing.md#screenshots)). Add a
new view to the `SHOTS` table and, if it needs data, to the fixtures.

## Running things from the checkout

```sh
cli/hardcode --config /tmp/hc status                            # the CLI, with the checkout's stack and a home of its own
tests/app.py                                                   # the app: tests, build, headless smoke
app/build.sh bundle                                            # ... the installers (.deb, .rpm, AppImage) with the CLI sidecar, and the launcher
app/build.sh desktop                                           # a launcher for the release build in your app grid (Linux)
app/build.sh cli                                               # the standalone hardcode binary -> dist/
app/build.sh wheel                                             # the CLI's Python package, with its stack -> dist/
images/build/run.sh                                            # a shell in the build image, checkout and caches mounted
images/build/run.sh uv lock --project images/admin             # lock an image's Python packages again, after changing its pyproject.toml
cd admin && K8S_API=http://127.0.0.1:8001 K8S_NAMESPACE=sandbox ADMIN_EMAIL=… ADMIN_PASSWORD=… python3 -m hardcode_admin   # the admin, via kubectl proxy
docker build -f images/admin/Dockerfile -t hardcode-admin .    # the admin image (context: the repository root)
hardcode build squid && hardcode up squid                      # after editing squid.conf
```

The app is run where it's installed, not in the container (it drives the
Docker of the machine it runs on): from the launcher `app/build.sh bundle`
writes on a Linux desktop (it starts the release build), or install the
`.deb`, or run the AppImage.

## Dependencies

Nobody pins by hand. Everything that builds HardCode is pinned exactly (a
crate's version in `Cargo.lock`, a Python package's in a `uv.lock`, an
action's commit, an image's tag, a vendor binary's version and checksums), and
something moves each pin, at a pace that leaves time for a compromised
release to be found first:

| What | Moved by |
|---|---|
| The app's crates, the images' Python packages (their `uv.lock`), uv itself (`images/build/uv`), `cli/requirements.txt`, the actions | Dependabot, weekly, one grouped pull request per ecosystem |
| The images: the Dockerfiles' bases (Ubuntu's dated builds, and Docker's `docker:dind-rootless` under the Docker sidecar, `images/docker`), the same Docker image as the chart's `docker.image`, CoreDNS (`compose.yaml` and the chart's `coredns.image`), and the BuildKit every image builder runs (`.github/buildkit/Dockerfile`, which no one builds) | Dependabot, weekly, one pull request for all of them |
| The Rust the release's macOS and Windows builds use (`app/src-tauri/rust-toolchain.toml`) | Dependabot, weekly |
| The build image's vendor binaries: kind, kubectl, helm, OSV-Scanner, the Tauri CLI | `maintenance/pins.py vendor`, weekly ([`dependencies.yml`](../.github/workflows/dependencies.yml)), as the `pins/vendor-binaries` pull request, with each publisher's checksums |
| The VM's guest: Ubuntu 26.04's cloud image, one dated build of it (`images/vm/Dockerfile`: the build's serial and the image's SHA-256) | `maintenance/pins.py vendor`, in the same pull request: the newest build a week old, as cloud-images.ubuntu.com lists them (by the later of its folder's time and its serial's date), with the checksum from that build's `SHA256SUMS`; when the site can't be read, the cloud image waits and the binaries move all the same. The image's build checks the download against the pin, and `SHA256SUMS` against Canonical's signature (`gpgv`, with the cloud images' key from the base image's `ubuntu-keyring`) |
| The AppImage's tools (AppRun, linuxdeploy and its AppImage plugin), pinned by checksum in the build image at the release tags the Tauri CLI names | a person, with the Tauri CLI: `app/build.sh bundle` fails if the CLI fetches a tool that isn't pinned (but Tauri's GStreamer plugin, which the CLI itself pins by SHA-256, so it moves with the CLI) |
| Everything the lock files pull in, indirect crates and Python packages included, which Dependabot doesn't move | the lock refresh, nightly ([`dependencies.yml`](../.github/workflows/dependencies.yml)), as the `pins/locks` pull request: `cargo update` with a week's `min-publish-age` (`app/src-tauri/.cargo/config.toml`), on the Rust `app/src-tauri/rust-toolchain.toml` pins (1.100 or later, where Cargo has it), and `uv lock --upgrade` with each project's `exclude-newer` |
| The Python the release's macOS and Windows builds use | uv: the newest 3.14 the pinned uv knows, checked against the hash uv carries, so it moves with uv |

**A week old, always.** Dependabot proposes a release only once it is seven
days old (its `cooldown`; security updates aren't held back), and so does
the vendor binaries' workflow. CI's *Pin ages* job then looks up every pin a
pull request changes where it was published (crates.io, PyPI, Docker Hub,
GitHub's releases, cloud-images.ubuntu.com), the crates and Python packages a lock file update
pulls in included, and
fails if one is younger than a week or can't be dated
(`maintenance/pins.py ages`). A version counts from its newest file: a
GitHub release's asset uploaded again after the release was published, or
a PyPI version's wheel uploaded after its sdist, is as young as that
upload. A pin also changes when its files do for the same version (the
hashes a lock file or a requirements file records, the checksums the
build image pins), and is aged then too; a change that leaves every pin's
version and files as they were (a comment, the order of the lines) ages
nothing. The vendor binaries' pull request is checked the same way:
its workflow starts CI by hand on its branch, and the job runs there too.
The actions aren't aged there: Dependabot's cooldown holds them, and a
person merges them.

**Python packages through uv, by hash.** The admin image, the KVM device
plugin's and the build image take their Python libraries from PyPI, never
from the archive's `python3-*` packages, so the two never mix. Each image's `pyproject.toml`
lists what it needs, and `uv.lock` beside it locks that and everything it
pulls in, with every file's hash: the build image's for Linux, macOS and
Windows, since the release's macOS and Windows builds install it too; the
plugin's has grpcio-tools besides, in a group of its own (`generate`),
which makes the kubelet API's Python code from the vendored
`proto/api.proto` while the image is built, from the same lock as the
grpcio and protobuf it is for, and isn't in the image. The
archive's pip installs uv itself, pinned by hash in
`images/build/uv/requirements.txt`; uv then installs a lock with
`uv sync --locked --no-build`: every file checked against its hash, wheels
only, so no package's build script runs, onto the archive's Python (it
never downloads one). In the admin image, neither uv nor pip is left. A
project's `exclude-newer = "1 week"` keeps everything it locks, the
packages pulled in included, a week old, as Dependabot's cooldown does.
After changing a `pyproject.toml`, lock again in the build image:
`images/build/run.sh uv lock --project images/admin` (or
`images/build`, `images/kvm-plugin`); `uv lock --upgrade` moves everything to its newest
week-old version.

**Merged without anyone, when nothing needs anyone.** After every CI run,
and daily, `maintenance/merge.py` merges, by rebase, each dependency update
whose CI passed on its newest commit, its pin-age check included, that is
up to date with `main`, and
whose updates are all patch or minor ones (or a newer dated build of the
same image), and, from one of our own jobs' `pins/` branches, that changes
only the files that job makes. One behind `main` gets `@dependabot rebase`; one whose only
failure was its pin-age check gets that job run again a day later. What is
left for a person: a major update, a package the lock refresh takes back
to an older version (one whose version was withdrawn, while its next isn't
a week old yet), any action (each is new code the workflows run with their
tokens), a pull request with anyone else's commit, and anything that
failed. `maintenance/merge.py --dry-run` says
what it would do.

The jobs that act hold a write token, so they run nothing but
`maintenance/`'s scripts, on the runner's own Python: no build image, no
cache, no third-party action. The lock refresh runs Cargo, uv and the
build image, so it is a job of its own that only reads; the job that
proposes its result takes the four lock files from it by name and nothing
else. Pushes and merges made with a workflow's token start no workflow, so
the vendor binaries' and the lock refresh's jobs start CI on their branches
themselves; GitHub must also allow workflows to open pull requests
(Settings → Actions → General → *Allow GitHub Actions to create and
approve pull requests*).

## Repository settings

Part of what keeps HardCode's build safe lives in GitHub's settings rather
than in these files; keep it so:

| Setting | What it does |
|---|---|
| Ruleset *main: history* | no one, admins included, can force-push to `main` or delete it |
| Ruleset *main: CI before a merge* | a merge into `main` needs every CI check to pass and the branch to be up to date; admins may push directly |
| Ruleset *release tags* | only admins create `v*` tags; no one moves or deletes one |
| Release immutability | a published release's files and tag are locked, and GitHub attests it |
| Actions: workflow permissions | the token is read-only unless a job asks for more; workflows may open pull requests (the vendor binaries') |
| Actions: require actions pinned to a full commit | an action by tag or branch doesn't run |
| Actions: approval for outside contributors | every outside contributor's workflow run waits for approval |
| Secret scanning and push protection | a push carrying a known kind of secret is refused |
| Private vulnerability reporting | people report a way out of the sandbox privately (the *Security* tab) |
| Organisation: public packages | the organisation's *Package creation* setting allows public packages |
| Pages | built and deployed by GitHub Actions (*Source: GitHub Actions*): the Helm repository's `index.yaml`, and the newest chart until its release carries it. Its `github-pages` environment lets `main` and the `v*` tags deploy, so that a release's run can too |
| The packages are public | the seven images (`hardcode-{vscode,squid,gateway,admin,docker,kvm-plugin,vm}`) and the chart (`charts/hardcode`), so that a cluster and `helm install` pull them without a token. GHCR makes a package private as it is first pushed, whatever the repository's visibility: a new image is made public by hand once (the organisation's Packages, the package, *Package settings*, *Change visibility*), and until it is the release workflow publishes nothing (`release.py public`) |

A new CI job that should gate merges goes into the second ruleset's
required checks, under the job's name.

## Versioning

The version lives in the release's tag. The files that carry one (the
CLI's and the admin's `__init__.py` and `pyproject.toml`, the app's
`Cargo.toml`, `Cargo.lock` and `tauri.conf.json`, the chart's `Chart.yaml`)
stay at the development version in the repository, and the release
workflow writes the tag's into all of them before it builds
(`release/release.py stamp`; `release.VERSIONED` lists them, and
`tests/release.py` checks they agree). [releasing.md](releasing.md) has
the rest.
