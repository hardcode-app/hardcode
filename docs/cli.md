# The `hardcode` command

`hardcode` does everything the [desktop app](app.md) does, from a terminal
or a script. Both use the same profiles, so you can switch between them
whenever you like. [Getting started](getting-started.md#the-hardcode-command)
says how to install it.

It never needs root, and refuses to run under `sudo` (as root it would use
root's profiles, not yours): Docker's group, Docker Desktop or rootless
Docker are all it needs.

## Everyday use

Every command acts on the `default` profile unless you name another with
`-p NAME`, before or after the command.

**Start, open, stop:**

```sh
hardcode up                  # build if needed, and start (the first time, it asks what to build the profile around)
hardcode open                # open VS Code in your browser
hardcode stop                # stop; everything is kept
hardcode status              # every profile: its port, and whether it runs
```

**What the sandbox may reach** ([the allowlist](allowlist.md)):

```sh
hardcode allowlist                         # every entry, on or off
hardcode allow github.com/your-org         # clone and pull from your organisation (read-only)
hardcode allow github.com/your-org/app rw  # ... and push to one repository
hardcode deny github.com/your-org          # switch an entry off
hardcode blocked                           # what the sandbox tried to reach in the last 30 minutes, and couldn't
```

**Languages, tools and extensions:**

```sh
hardcode languages                 # every language and tool, on or off
hardcode enable rust               # switch one on (the image is rebuilt now)
hardcode disable java --no-build   # switch one off, and rebuild later with: hardcode rebuild
hardcode extension add eamodio.gitlens
```

**Your folders and ports:**

```sh
hardcode mount ~/Git git --ro      # your ~/Git, read-only, at ~/git in the sandbox
hardcode unmount git
hardcode forward 3000              # a server in the sandbox, at http://localhost:3000
hardcode unforward 3000
```

**How much of your computer it may use** ([memory and processes](profiles.md#memory-and-processes)):

```sh
hardcode limits                                  # how much memory, and how many processes, each container may use
hardcode limit vscode --memory 16g               # more memory for the VS Code container
hardcode limit docker --processes 4096           # more processes for the Docker daemon
```

**More profiles** ([Profiles](profiles.md)):

```sh
hardcode profile add api --lang python,docker,claude
hardcode -p api up
hardcode profile remove api
```

**When something's wrong** ([Troubleshooting](troubleshooting.md)):

```sh
hardcode ps                  # the profile's containers, and their state
hardcode logs squid          # a container's log (vscode, docker, squid, coredns, gateway, allowlist, pki)
hardcode shell               # a terminal in the sandbox, as dev
```

## Reference

```
hardcode [-p NAME | --all] [--json] [--config DIR] <command> [args]
```

`hardcode --help` shows a summary; `hardcode <command> --help` shows one
command's options.

### Shared options

| Option | Meaning |
|---|---|
| `-p NAME`, `--profile NAME` | The profile to act on, before or after the command. Default: `$HARDCODE_PROFILE`, else `default`. |
| `--all` | Act on every profile. Accepted by `allow`, `deny`, `allowlist` (`enable`, `disable`, `remove`), `apply`, `mount`, `unmount`, `enable`, `disable`, `rebuild`, `docker`, `extension`, `lan add`, `lan remove`, `package add`, `package remove` and `token`. |
| `--json` | Machine-readable output ([below](#--json-output)); what the desktop app uses. |
| `--config DIR` | The folder the profiles are kept in (the home). Default: `$HARDCODE_CONFIG`, else `~/.config/hardcode` on Linux (`$XDG_CONFIG_HOME/hardcode`), `~/Library/Application Support/HardCode` on macOS, `%LOCALAPPDATA%\HardCode` on Windows. |
| `--version` | The command's version: `hardcode 0.1.0`, or `hardcode 0.1.0 (dev, 2c419ae)` for a development build, with the commit it was built from. |

Exit codes: `0` success; `1` a reported error (`error: …` on stderr; a
damaged `compose.override.yaml` is reported with its path, never as a
traceback); `2` a usage error, or no command. With `--all`, `1` only when
every profile failed; a profile the change failed on is reported as
`skipped`.

**One change to a profile at a time.** Every command that changes a
profile's files or containers takes the profile's lock (`.lock` in its
folder). A second one, from another terminal or the app, says `waiting for
another change to profile 'NAME' to finish...` and goes ahead when the
first is done, so two quick changes are applied one after the other
instead of colliding. The lock goes with the process that holds it,
however it ends.

### Starting and stopping

| Command | Does |
|---|---|
| `up [--build] [service…]` | Start the profile (`docker compose up -d`), building the images that don't exist yet (`--build`: build them again first). With no such profile yet, on a terminal, it asks which languages and tools to build it around (Enter alone: the five tools) and makes it; without a terminal it says how to (`hardcode profile add default --lang …`). It writes the proxy's allowlist as this HardCode provides it first, as `apply` does, so entries a newer HardCode added to a block arrive (and ones it dropped go), and prints what changed (`allowlist: Rust: + newrustsite.com`); the start renders it for the proxy, running or not. Any change waiting to recreate containers is made by the start. |
| `down [-v]` | Remove the containers; with `-v` the storage too (the home folder, `/shared`, the Docker daemon's data, the proxy's certificate). |
| `start`, `stop`, `restart` | Start, stop or restart the existing containers, keeping everything. `start` and `restart` give the proxy its allowlist first, as `up` does. Changes waiting to recreate containers are left to the start. |
| `build [service…]` | Build the profile's images. |
| `logs [-f] [--tail N] [service…]` | Containers' logs: followed with `-f`, the last `N` lines of each with `--tail`. With `--json`, the last lines (200 unless `--tail` says otherwise) as one string. `logs applier` is the applier's log instead: each change that recreates containers, and what became of it. |
| `ps` | The profile's containers and their state. |
| `shell` | A login shell (`bash -l`) in the VS Code container, as `dev`. |
| `open [--no-browser]` | Print VS Code's address with its token, and open it in your browser (`--no-browser`: just print it). The address is where the running gateway really publishes VS Code. Says what is missing when there is none: the profile isn't running, VS Code is still starting (no token yet), or the gateway isn't running. The token never goes to the logs: this is the way to get it. |
| `token rotate` | A new VS Code token, so that every copy of the old one (a screenshot, a shared screen, a browser's history) stops working: a running VS Code restarts with it a few seconds later; a stopped profile gets it at its next start. A token fixed in `.env` (`VSCODE_CONNECTION_TOKEN`) is refused: change it there. |
| `port <number>` | Move VS Code to another port on this machine: `VSCODE_PORT` in `.env`, and a running profile's gateway recreated on it a few seconds later (VS Code itself carries on). Refused for a port another profile publishes or one of this profile's forwards; if another program holds it, Docker can't publish it, and the old port goes back. |
| `compose <args…>` | Any `docker compose` command for the profile, with its project, settings and override (`hardcode compose build --no-cache vscode`). This is the only way to run Compose for a profile: its Compose file needs what the command sets. |

### Profiles

| Command | Does |
|---|---|
| `profiles`, `status` | Every profile with its port, internal network and state; with `--json`, also the home they are in and the command's version. |
| `profile add NAME --lang LIST` | Create a profile from the template, built around exactly the languages and tools in `LIST` (`python,go,docker`; `--lang ""` for none), with a port (the lowest from 11111 no other profile uses) and an internal network no other profile or Docker network uses. |
| `profile add NAME --from P [--lang LIST]` | Create a profile as a copy of profile `P` ([what a copy takes](profiles.md#copy-a-profile)), with `P`'s languages and tools unless `--lang` gives others. |
| `profile remove NAME [-y]` | Remove the profile's containers and storage (`down -v`) and its VS Code image, then delete its folder. Asks first unless `-y` (`--yes`). Any profile can go, `default` and the last one included: the next `up` asks for a new one. The folder goes only once the containers and storage are gone: if that fails, the files stay, and the error says so; an image that couldn't be removed is reported. |

Profile names: `a-z`, `0-9` and `-`, up to 32 characters, starting and
ending with a letter or digit. (On Kubernetes, names must also start with
a letter.)

### Languages, tools and extensions

A profile is built around its languages and five tools (build essentials,
the Docker CLI, Kubernetes, the Claude Code CLI, the Codex CLI). Each
decides what the image installs, which [allowlist entries](allowlist.md#what-hardcode-provides)
are open, and which VS Code extensions the sandbox gets.

| Command | Does |
|---|---|
| `languages` | Every language and tool: on or off, how many allowlist entries it opens and extensions it brings, and whether the image was built with other ones. For a profile that doesn't exist yet, the catalogue, every entry off. |
| `enable <lang>… [--no-build]`, `disable <lang>… [--no-build]` | Switch languages and tools on or off: `INSTALL_<LANG>` in `.env`; the allowlist entries they bring (a running proxy takes them by itself, a few seconds later; `allowlist.txt` isn't touched, and an entry switched off there stays off); the extension list (a running sandbox installs or removes the extensions within seconds); then the image is rebuilt with the new software and the VS Code container recreated. `--no-build` leaves the image for a later `rebuild`, and does everything else at once. |
| `rebuild` | Rebuild the VS Code image with the profile's languages and tools, and recreate the container if it runs. Gives the proxy its allowlist too, as `up` does. |
| `extensions` | Every VS Code extension the sandbox gets, and where it comes from: every VS Code container, a language or tool, or the profile's own. While the sandbox runs, which are still installing, refused (a publisher without a verified domain) or to be tried again, with why (`couldn't install; tried again later: …`). |
| `extension add\|remove <publisher.name>` | Add or remove one of the profile's own extensions (`VSCODE_EXTENSIONS` in `.env`). A running sandbox installs or removes it within seconds, without a restart. One a language or tool already brings isn't added twice; a language's own goes when the language is switched off, and the one every sandbox has can't be removed. Only publishers with a verified domain are installed. |
| `packages` | The profile's own Ubuntu packages, and whether a rebuild is due to install them. |
| `package add\|remove <name>…` | Add or remove Ubuntu packages of the profile's own (`VSCODE_PACKAGES` in `.env`). The next `rebuild` installs them. |
| `image` | Where the profile's own Dockerfile steps are (`profiles/NAME/image/Dockerfile`), whether it has any, and whether a rebuild is due. |
| `image save -- <text>` | Write the profile's own Dockerfile steps. The next `rebuild` builds them on HardCode's image. |

Languages: `python node java android dotnet go rust cpp ruby perl`; tools:
`build_essentials docker kubernetes claude_cli codex_cli`. Short names
work too: `c`, `c++`, `cxx`, `c#`, `csharp`, `net`, `.net`, `js`,
`javascript`, `ts`, `typescript`, `nodejs`, `golang`, `claude`,
`claude_code`, `codex`, `build`, `build_essential`, `essentials`, `k8s`,
`kubectl`, `helm`. A `-` counts as `_`, and case doesn't matter.

### The allowlist

| Command | Does |
|---|---|
| `allowlist` | Every entry of one profile's allowlist, as the app lists them: its own from `allowlist.txt` first, then those HardCode provides, by block (every profile's, then its languages' and tools'); each on or off, with its access and note; an invalid line is marked. The names on your network follow, in a section of their own. |
| `allow <entry> [rw\|ssh]` | Add the entry (or uncomment and re-flag an existing line); a running proxy takes it five seconds after the allowlist's last change, in place. A provided entry that already allows as much isn't added; one that was switched off is switched back on. `github:OWNER/REPO` adds the two entries one GitHub repository needs, `github.com/OWNER/REPO.git` and `api.github.com/repos/OWNER/REPO`; `deny` accepts it too ([GitHub from the sandbox](github.md)). When the entry's name points inside your network, it asks whether to let the name reach that address; `--lan` says yes without asking ([a server on your own network](allowlist.md#a-server-on-your-own-network)). |
| `lan` | The names that may reach an address on your network, each with its state: `ok`, `moved` (the name points elsewhere now; the approved address stays), `unresolved`, or `this-computer` (a pin written by hand to this computer, which the proxy is never given). |
| `lan add <name> [address]` | Let one name reach one address on your network: the address given, or the one the name has now. Adding a name again moves it. |
| `lan remove <name>` | Stop letting the name reach its address. |
| `lan check <name>` | What the name resolves to now, and whether that is on your network; it says why when an address can't be pinned (this computer, or the sandbox's own network). |
| `deny <entry> [ssh]` | Switch an entry off: one of the profile's own is commented out (wherever it is in the file), a provided one gets an `off <entry>` line. An error if it isn't on. `ssh` means the host's SSH entry; without it, its HTTPS one. |
| `allowlist enable\|disable\|remove <entry> [ssh]` | Comment the entry's line back in, comment it out, or delete it. A provided entry is switched on or off (its `off` line removed or added) and can't be removed: it would come back with its block. `github:OWNER/REPO` acts on both its entries. |
| `apply` | Make every change waiting at once: give a running proxy the allowlist, with the entries this HardCode provides, and recreate the containers waiting to be; says what changed. For after you edited `allowlist.txt` by hand, and for a script that needs its changes in force before its next step. |
| `blocked [--since 10m\|30m\|2h\|24h]` | What the proxy and the DNS server refused, by target, most frequent first. Default: the last 30 minutes. |

An edit of the allowlist (`allow`, `deny`, `allowlist enable|disable|remove`,
`lan add|remove`, and `enable`/`disable` for the entries a language or
tool brings) on a running profile returns once its files are written: the
proxy reloads with it by itself, in place, five seconds after the
allowlist's last change, so a script's edits in a row are one reload after
the last ([how](allowlist.md#how-edits-are-made)). An edit doesn't wait
for containers being recreated for another change. If the proxy refuses
the list, it keeps the rules it has, and `ps --json` says why
(`proxy.error`). `apply` gives the proxy the allowlist at once: if it is
refused, it fails (exit 1, the change kept) with the reason.

A change that recreates containers (`port`, `forward`, `unforward`,
`mount`, `unmount`, `docker on|off`, `docker prune`, `device on|off`, `limit`, `token
rotate`) on a running profile is checked and written at once, and says
which containers restart: `forwarding localhost:3000 -> vscode:3000
(gateway restarts in 5 seconds; hardcode apply: now)`. They are
recreated five seconds after the profile's last such change, all at once,
by a process of HardCode's on this computer; each change pushes the time
out. When they can't be
recreated with the changes (another program holds a port, say), the
changes are undone: the files go back as they were, the containers are
recreated from them, and `ps --json` says which were undone and why
(`changes.undone`, `changes.error`) until the next change. `hardcode logs
applier` shows what it did. A start or a stop takes the changes waiting
with it.
[The allowlist](allowlist.md#entry-format) has the entry format.

### Ports and folders

| Command | Does |
|---|---|
| `forward <port> [vscode\|docker] [target]` | Publish `localhost:<port>` (on `VSCODE_BIND`) to port `target` (the same port by default) in the VS Code container, or with `docker` in the Docker daemon's container (for a container's `docker run -p` port). Refused: the VS Code port, 8000, a port another profile uses (every profile holding it is named), and `docker` on a profile without the Docker daemon. Another profile's damaged `compose.override.yaml` is a warning (its forwards can't be counted), not a stop. Recreates the gateway a few seconds later if the profile runs; if the gateway can't start with the forward (the port is taken on this machine), the forward is undone, the gateway started again as it was, and `ps --json` gives Compose's reason. |
| `unforward <port>` | Remove a forward. |
| `mount <local> <remote> [--ro]` | Share a folder of this machine with the VS Code container and the Docker daemon, at the same path in both. `<local>` must exist. `<remote>` is absolute, or relative to the home folder (`git` is `/home/dev/git`). A folder under your home folder is written as `${HOME}/…`. Recreates both containers a few seconds later if the profile runs, undoing the mount if they can't start with it. A folder that is, holds or is inside HardCode's home is refused, so that a profile's files stay out of every sandbox. |
| `unmount <remote>` | Remove a mount from both. A mount written by hand as `/home/${DEV_USER:-dev}/git` is the one `unmount git` names. |

### The Docker daemon, and the whole profile

| Command | Does |
|---|---|
| `docker on\|off` | The Docker daemon beside the VS Code container. `off` leaves it out of the profile: nothing privileged runs for it, and there is no `docker` inside (the harder sandbox). On a running profile it applies a few seconds later: the daemon's container is stopped and removed (its data is kept for `on`), the VS Code container is recreated, and nothing recreates the daemon while it is off. `down` always covers it. |
| `docker prune [HOURS\|off]` | Clean up unused Docker images and build cache after `HOURS` hours (24 unless the profile says otherwise): every hour, the Docker daemon removes the images no container uses (running or stopped) that were built or pulled longer ago than that, and the build cache unused that long; never containers, volumes or networks. An image you built and haven't run goes too, and is built again when you next need it. Without `HOURS`, says the profile's setting (`--json`: `hours`, 0 for off, `default`, `max`, `words` and whether the daemon is `docker` on). `HOURS` is from 1 to 8760; `off` (or `0`) is never. It is `DOCKER_PRUNE_HOURS` in the profile's `.env`, taken out again when it is the default. The Docker daemon restarts a few seconds later if the profile runs (its containers stop with it); while it is off, it takes it when switched on. With `--all`, every profile. |
| `devices` | The devices of this computer the VS Code container may use (`kvm`, `gpu`, `nvidia`): each one on or off, and whether this computer has it. |
| `device on\|off <name> [--yes]` | Give the VS Code container a device of this computer, or take it away; the container restarts a few seconds later. `on` asks first, since it weakens the sandbox, and needs `--yes` without a terminal. Linux only ([devices of your computer](vscode-image.md#devices-of-your-computer)). |
| `limits` | How much memory, and how many processes, the VS Code container (`vscode`) and the Docker daemon (`docker`) may use, each marked when it is the default, and how much memory this computer's Docker has (on macOS and Windows, its virtual machine's) when Docker can say. A container without a memory limit is named, with the command that puts one back. |
| `limit vscode\|docker [--memory SIZE] [--processes N] [--yes]` | Change a container's memory limit, its process limit, or both, in the profile's `.env` (`VSCODE_MEMORY`, `VSCODE_PIDS`, `DOCKER_MEMORY`, `DOCKER_PIDS`); a limit set to its default is taken out of the `.env` again. `SIZE` is a size such as `16g` or `1536m` (`16G` and `16GiB` are `16g`), at least `512m`: less is refused, as a container doesn't start in it. `--memory none` takes the memory limit away (`0` in the `.env`, which Compose takes as none); it weakens the sandbox, so it asks first, and needs `--yes` without a terminal. `N` is from 512 to 4194304: a process limit is never taken away. The container restarts a few seconds later if the profile runs (the Docker daemon's containers stop with it); while the Docker daemon is off, its limits wait for it. One profile at a time: no `--all`. |
| `show` | The profile's languages, extensions, allowlist, forwards and mounts, the Docker daemon and its clean-up, devices and limits at a glance, and whether the image needs a rebuild. |

### Environment variables

| Variable | Effect |
|---|---|
| `HARDCODE_PROFILE` | Default for `-p`. |
| `HARDCODE_CONFIG` | Default for `--config`: the folder the profiles are kept in. |

### `--json` output

Commands that change something print `{"results": [...]}`, one result per
profile they touched:

```json
{
  "results": [
    {"profile": "default", "message": "allowed github.com/ourcompany (rw)", "changed": true, "applied": true, "data": {}, "reloading": true, "restarts": [], "due": 1762500000.0}
  ]
}
```

`applied` is `true` when the running containers take the change, `false`
when the profile isn't running (the change applies at its next start), and
`null` when there was nothing to apply. `reloading` is `true` when the
running proxy reloads with the change by itself; `restarts` names the
containers recreated for it (with every change waiting); `due` says when,
in seconds since the epoch: until then it isn't in force. `profile add`
puts the new profile's `name`, `source`, `port`, `subnet` and `languages`
in `data`; `open` puts the `url` there; `apply` its `changes`.

Queries print their own objects:

| Command | Shape |
|---|---|
| `profiles` / `status` | `{"home": "<folder>", "version": "<as --version says it>", "profiles": [{"name", "port", "subnet", "state", "running"}]}` |
| `ps` | `{"services": [{"service", "state", "status", "health"}], "docker": true, "error": "", "extensions": {"state", "installed", "total"}, "proxy": {"reloading", "due", "behind", "error"}, "changes": {"changes", "services", "token", "due", "applying", "undone", "error"}}` (`docker: false` when the Docker CLI isn't found; `error` says why Compose couldn't list the containers, such as a daemon that isn't running, and is empty when it could; `extensions` is how far the running VS Code container's extensions have got, `state` `installing` or `done`, and `null` when it isn't running; `proxy` is `{"reloading", "due", "behind", "error"}`: whether the running proxy is about to reload with a change, and when (`due`, in seconds since the epoch), whether it hasn't the allowlist the files say, and while it hasn't, why the list was refused, `""` when it wasn't; `changes` is what waits to recreate containers: what each change said, the containers, whether VS Code gets a new token, when (`due`), whether they are being recreated now (`applying`), and the last changes undone, with why, until the next change) |
| `show` | `{"profile", "env": {…}, "vscodePort", "allowlist": [entries], "forwards": [{port, host, target}], "mounts": [{local, remote, mode}], "langs": [languages], "extensions": [extensions], "lan": [pins], "packages": [names], "dockerfile": {"path", "exists"}, "image": {"built", "languages", "packages", "dockerfile"}, "rebuildNeeded", "rebuildReasons", "docker": bool, "devices": [devices], "limits": {limits}, "profiles": [{name, port}]}` (`image.built` is `false` with no image and `null` when Docker can't say; `image.languages` is `[]` with no image, the image's languages and tools when it has the label, `null` when nobody can tell; `rebuildNeeded` is `null` when nobody can tell; `devices` and `limits` as `devices` and `limits` print them) |
| `languages` | `{"languages": [languages], "rebuildNeeded": bool}` |
| `devices` | `{"devices": [{"key", "name", "summary", "warning", "enabled", "available", "reason"}]}` |
| `limits` | `{"containers": [{"key", "name", "memory", "memoryBytes", "unlimited", "processes", "memoryDefault", "processesDefault"}], "memory", "minimum": {"memory", "processes"}, "warning"}`: each container's limits as the profile has them (`memory` and `processes` as the `.env` says them, or compose.yaml's default; `memory` is `"none"` and `unlimited` `true` without a memory limit; `memoryBytes` in bytes, `null` without one), the VS Code container first; `memory`, how much this computer's Docker has, in bytes (`null` when Docker can't say); the smallest limits `limit` takes; and `warning`, what taking a memory limit away lets code in the sandbox do |
| `packages` | `{"packages": [names], "image": [names the image was built with], "rebuildNeeded", "rebuildReasons"}` |
| `image` | `{"path", "exists", "dockerfile", "starter", "base", "rebuildNeeded", "rebuildReasons", …}` |
| `extensions` | `{"extensions": [extensions], "refused": [ids], "status": {"state", "total", "installed", "pending": [ids], "refused": [ids], "failed": [ids], "reasons": {id: reason}, "updated"}}` (`status` is what the running VS Code container's extension sync last wrote, `reasons` why each failed one couldn't be installed or checked, a line of text by its id; `null` when it isn't running, and when the file isn't what the sync writes) |
| `allowlist` | `{"allowlist": [entries]}`, the same list `show` has |
| `lan` | `{"lan": [pins]}`: each one's `name`, `address`, what it `resolves` to now, its `state`, and `moveTo`, the address a move would pin it to (empty when there's none it may move to) |
| `blocked` | `{"blocked": [{"kind": "http"\|"dns", "method", "host", "url", "target", "client", "count"}]}` |
| `logs` | `{"services": [names], "logs": "…"}`: without colours, and without the service-name prefix when one service is named |

An **allowlist entry** is `{"id", "entry", "flag", "comment", "enabled",
"invalid", "provided", "source", "section", "language", "line",
"off_line", "kind"}`: `id` is its place in the list; `kind` one of `host`,
`subdomains`, `path`, `ssh`; `provided` whether HardCode provides it;
`source` the block's key (`vscode`, `os_packages`, `registries`,
`github_raw`, or a language's) or `custom` for the profile's own;
`section` the block's name (for the profile's own, the section of
`allowlist.txt` it is in); `language` the language or tool it comes with
(`""` for the others); `line` its line in `allowlist.txt` (`-1` for a
provided one).

A **language** is `{"key", "name", "desc", "kind": "language"|"tool",
"domains": [allowlist entries it opens], "rw": [those of them that are
rw], "extensions": [ids it brings], "enabled", "inImage"}` (`inImage`:
whether the image was built with it; `null` when Docker can't say).

An **extension** is `{"id", "source": "core"|<language key>|"custom",
"enabled", "duplicate"}`: every language's extensions are listed, with
`enabled` only for languages that are on; `duplicate`, on the profile's
own only, marks one that a language or every VS Code container brings
anyway.

### Examples

```sh
hardcode up --build                                    # build the images again, and start
hardcode allow github.com/ourcompany rw                # clone and push within the organisation
hardcode allow ssh.github.com:443 ssh                  # ... or over SSH, if you must
hardcode deny .gcr.io                                  # no Google registry for this profile
hardcode forward 3000                                  # a dev server in the VS Code container -> http://localhost:3000
hardcode forward 8080 docker 80                        # a container's published port 80 -> http://localhost:8080
hardcode mount ~/Git git --ro                          # read your repositories at ~/git, no writes back
hardcode profile add api --lang python,docker          # a profile for a Python service, nothing else open
hardcode disable dotnet java                           # a smaller image, those registries closed (one rebuild)
hardcode extension add eamodio.gitlens                 # an extension of the profile's own
hardcode profile add client-x --from default
hardcode -p client-x allow api.client-x.example rw
hardcode -p client-x docker off                        # no Docker daemon for this one: nothing privileged
hardcode -p client-x limit vscode --memory 4g          # ... and a smaller share of this computer's memory
hardcode --all allow docs.ourcompany.example
hardcode --json blocked --since 24h | jq '.blocked[] | select(.count > 10)'
hardcode compose exec vscode id                        # anything docker compose can do
```
