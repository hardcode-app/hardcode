#!/usr/bin/env python3
"""
The VS Code image's start-up scripts, run for real without the 12 GB image.

- The SSH proxy stanza the entrypoint writes, read back by the real OpenSSH
  client: ``%h`` and ``%p`` must reach the proxy command as the destination's
  host and port.
- The sandbox's own SSH key, which the entrypoint makes once when the home
  has none: made by the real ssh-keygen, kept private, and never made
  beside a key the home already has.
- GitHub, one repository at a time: hardcode-github saving each
  repository's token in a file of its own and setting git up, the real git
  then answered with the right token, gh's wrapper handing gh the right
  one, and what's missing said plainly. Against a fake proxy and GitHub
  (tests/fixtures/fake_github_curl.py).
- The Kubernetes home-seeding script, run as uid 1000 in a container onto a
  volume root that belongs to root and is world-writable, as a freshly
  provisioned PVC is.
- The VS Code extensions: how the VS Code container keeps the home's
  extensions in step with the profile's list (hardcode-sync-extensions,
  once and watching), checks their publishers (hardcode-verify-extensions)
  and says why one couldn't be installed. Both run for real against a fake
  VS Code CLI and a fake Marketplace (tests/fixtures/fake_code.py and
  fake_marketplace_curl.py), the latter also answering as the real one
  did (tests/fixtures/marketplace_catalogue_answer.json), and the waits
  between tries on a clock the test sets (tests/fixtures/fake_date.py).
- The build image's runner, images/build/run.sh: the caps it starts the
  container with, against a fake ``docker`` (tests/fixtures/fake_docker.py).
- The profile's own Ubuntu packages, which the entrypoint installs on
  Kubernetes (hardcode-install-packages): names checked before apt runs,
  apt as root, and apt's own message for a package the archive doesn't
  have. Against a fake sudo and apt-get (tests/fixtures/fake_sudo.py and
  fake_apt.py).
- The profile's setup script, which the entrypoint runs on Kubernetes
  (hardcode-run-setup), with the real bash and timeout: in the home, with
  the container's environment, under bash -euo pipefail, its lines
  prefixed; stopped with what it started at its timeout; never held up by
  what it leaves running; and the line it ends with, as the operator reads
  it. Then the real entrypoint, with the commands around it recording
  their calls (tests/fixtures/fake_call.py): the packages, then the
  script, then VS Code, which starts whatever became of the script.
- Claude Code and Codex together: hardcode-codex-sessions, run for real
  over a Codex home of the test's (its state databases, its lock files,
  some held by a process of the test's), listing the live sessions for a
  folder or all of them; and the instructions each agent is given, which
  name the same agents and signatures, and which the image installs only
  when it has both.

Every container is memory-capped.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterator, Optional

import harness
from harness import ROOT, Docker, Suite

VSCODE = ROOT / "images" / "vscode"
SSH_PROXY_CONFIG = VSCODE / "ssh-proxy-config.sh"
SSH_KEY = VSCODE / "ssh-key.sh"
GITHUB = VSCODE / "github.sh"
GH_WRAPPER = VSCODE / "gh.sh"
INSTALL_PACKAGES = VSCODE / "install-packages.sh"
RUN_SETUP = VSCODE / "run-setup.sh"
ENTRYPOINT = VSCODE / "entrypoint.sh"
CODEX_SESSIONS = VSCODE / "codex-sessions.py"
MESSAGING_CLAUDE = VSCODE / "messaging-claude.md"
MESSAGING_CODEX = VSCODE / "messaging-codex.toml"
VSCODE_DOCKERFILE = VSCODE / "Dockerfile"

# A program that holds an exclusive lock on each file it is given, says
# "held", and sleeps: a live Codex session, as far as its lock files go.
# Given a file whose lock another process holds, it waits for it, as a
# second process wanting a held lock does (/proc/locks says "->" of it).
LOCK_HOLDER = (
    "import fcntl, sys, time\n"
    "files = [open(path, 'w') for path in sys.argv[1:]]\n"
    "for file in files:\n"
    "    fcntl.flock(file, fcntl.LOCK_EX)\n"
    "print('held', flush=True)\n"
    "time.sleep(300)\n"
)
FIXTURES = ROOT / "tests" / "fixtures"

# The real Marketplace's answer about the Docker and Ruby tools' extensions
# (the query hardcode-verify-extensions makes, flags 529), trimmed to what
# the check reads. Each needs extensions VS Code has built in.
RECORDED_ANSWER = FIXTURES / "marketplace_catalogue_answer.json"

# The fake Marketplace: what each extension needs. One pulls in a
# dependency, one is a pack, and two publishers have no verified domain, one
# of them a reviewed exception.
MARKETPLACE = {
    "core.one": {},
    "py.one": {"extensionDependencies": ["py.dep"]},
    "py.dep": {},
    "go.pack": {"extensionPack": ["go.member"]},
    "go.member": {},
    "me.mine": {"extensionDependencies": ["me.dep"]},
    "me.dep": {},
    "bad.one": {},
    "lldb.reviewed": {},
    "user.own": {},
    "user.two": {},
    # A verified extension that depends on an unverified one, and one whose
    # package pulls it in though the Marketplace doesn't list it.
    "good.parent": {"extensionDependencies": ["bad.one"]},
    "sly.parent": {"extensionDependencies": ["bad.one"], "listed": {"extensionDependencies": []}},
    # Packages that pull in more than the Marketplace lists, and fail to
    # install part of the way: VS Code has put the first of what they need
    # in place by then. One of those is unverified; the other is verified,
    # beside one that was there already.
    "half.parent": {
        "extensionDependencies": ["bad.one", "nonexistent.extension"],
        "listed": {"extensionDependencies": []},
    },
    "half.good": {
        "extensionDependencies": ["core.one", "lone.dep", "nonexistent.extension"],
        "listed": {"extensionDependencies": []},
    },
    "lone.dep": {},
    # One needing what VS Code has built in, as the Docker and Ruby tools'
    # extensions do; one needing a built-in this VS Code doesn't have; one
    # needing what this VS Code ships but publishes on the Marketplace too,
    # which is asked about there (and this one doesn't have it); and one
    # needing an extension the Marketplace doesn't have at all.
    "uses.builtin": {"extensionDependencies": ["vscode.git", "vscode.yaml"]},
    "uses.retired": {"extensionDependencies": ["vscode.retired"]},
    "uses.jsdebug": {"extensionDependencies": ["ms-vscode.js-debug"]},
    "lost.parent": {"extensionDependencies": ["gone.dep"]},
    # One the Marketplace lists with spaces around the commas.
    "spaced.parent": {
        "extensionDependencies": ["core.one", "py.dep"],
        "listed": {"extensionDependencies": [" core.one", " py.dep "]},
    },
}

# A chain of ten verified extensions, each needing the next, the last of
# them needing an unverified one: deeper than the checks once went before
# they stopped. And a chain of eighteen, deeper than they go at all.
MARKETPLACE.update({f"chain.{level}": {"extensionDependencies": [f"chain.{level + 1}"]} for level in range(1, 10)})
MARKETPLACE["chain.10"] = {"extensionDependencies": ["bad.one"]}
MARKETPLACE.update({f"deep.{level}": {"extensionDependencies": [f"deep.{level + 1}"]} for level in range(1, 18)})
MARKETPLACE["deep.18"] = {}

UNVERIFIED = "bad.one,lldb.reviewed"

# What the fake VS Code has built in: its folder of them, each folder's
# manifest's publisher and name. All but one are VS Code's own.
BUILT_IN = {
    "git": ("vscode", "git"),
    "docker": ("vscode", "docker"),
    "yaml": ("vscode", "yaml"),
    "ms-vscode.js-debug": ("ms-vscode", "js-debug"),
}

# Why an extension needing one VS Code can't find fails, as the fake VS Code
# CLI says it the way VS Code 1.150 does, around Node's warning.
NOT_FOUND = (
    "Extension 'nonexistent.extension' not found. "
    "Make sure you use the full extension ID, including the publisher, e.g.: ms-dotnettools.csharp"
)


def check_ssh_proxy_stanza(suite: Suite, scratch: Path) -> None:
    """
    OpenSSH parses the generated stanza with its host and port tokens intact.

    ``ssh -G`` prints the configuration as OpenSSH understood it, with ``%h``
    and ``%p`` still unexpanded (they are filled in at connect time). A
    doubled percent sign in the stanza would reach ``nc`` as a literal "%h".
    """
    config = scratch / "ssh_config"

    for proxy in ("squid:3128", "p-squid.sandbox.svc.cluster.local:3128"):
        host, port = proxy.rsplit(":", 1)
        stanza = harness.run(["bash", SSH_PROXY_CONFIG, host, port])
        config.write_text(stanza.text, encoding="utf-8")

        parsed = harness.run(["ssh", "-G", "-F", config, "-p", "443", "ssh.github.com"])
        got = next((line for line in parsed.text.splitlines() if line.lower().startswith("proxycommand ")), "")
        want = f"proxycommand nc -X connect -x {proxy} %h %p"

        suite.check(
            f"OpenSSH reads the stanza for {proxy} with its host/port tokens intact",
            got == want,
            f"got:  {got}\nwant: {want}",
        )

    usage = harness.run(["bash", SSH_PROXY_CONFIG, "only-one"])
    suite.check("usage is checked", not usage.ok, usage.text)


def check_ssh_key(suite: Suite, scratch: Path) -> None:
    """
    A home with no SSH key gets an ed25519 one, private to its owner, once;
    a home with a key of its own keeps it and gets no other.
    """
    home = scratch / "ssh-home"
    home.mkdir()
    environment = {**os.environ, "HOME": str(home)}

    def make() -> harness.Output:
        return harness.run(["bash", SSH_KEY, "dev@hardcode"], env=environment)

    first = make()
    private = home / ".ssh" / "id_ed25519"
    public = home / ".ssh" / "id_ed25519.pub"
    made = first.ok and private.exists() and public.exists()
    suite.check(
        "a home with no key gets one, and is told where its public half is",
        made and first.text.strip() == str(public),
        f"exit {first.code}\n{first.text}",
    )
    if not made:
        return

    suite.check(
        "the key is ed25519, with the comment it was given",
        public.read_text(encoding="utf-8").split()[::2] == ["ssh-ed25519", "dev@hardcode"],
        public.read_text(encoding="utf-8"),
    )

    # ssh refuses a private key others can read, and a folder others can write.
    modes = (oct(private.stat().st_mode & 0o777), oct((home / ".ssh").stat().st_mode & 0o777))
    suite.check("only its owner can read the key or its folder", modes == ("0o600", "0o700"), str(modes))

    key = private.read_bytes()
    second = make()
    suite.check(
        "the next start keeps it, and says nothing",
        second.ok and second.text == "" and private.read_bytes() == key,
        f"exit {second.code}\n{second.text}",
    )

    # A home whose key is of another kind keeps that one alone.
    other = scratch / "rsa-home"
    (other / ".ssh").mkdir(parents=True)
    (other / ".ssh" / "id_rsa").write_text("a key of the user's own\n", encoding="utf-8")
    kept = harness.run(["bash", SSH_KEY, "dev@hardcode"], env={**os.environ, "HOME": str(other)})
    suite.check(
        "a home with a key of its own gets no other",
        kept.ok and not (other / ".ssh" / "id_ed25519").exists(),
        f"exit {kept.code}\n{kept.text}",
    )

    usage = harness.run(["bash", SSH_KEY], env=environment)
    suite.check("usage is checked", not usage.ok, usage.text)


def check_github(suite: Suite, scratch: Path) -> None:
    """
    hardcode-github and gh's wrapper, run for real with the real git.
    """
    home = scratch / "github-home"
    home.mkdir()

    # The helper, the wrapper, and in place of curl and the real gh, the fakes.
    bin_dir = scratch / "github-bin"
    bin_dir.mkdir()
    for name, source in (
        ("hardcode-github", GITHUB),
        ("gh", GH_WRAPPER),
        ("curl", FIXTURES / "fake_github_curl.py"),
        ("real-gh", FIXTURES / "gh_token_probe.py"),
    ):
        shutil.copyfile(source, bin_dir / name)
        (bin_dir / name).chmod(0o755)

    environment = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HARDCODE_REAL_GH": str(bin_dir / "real-gh"),
        "FAKE_TOKENS": "github_pat_app=me/app,github_pat_other=me/other",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        environment.pop(name, None)

    def run(*command: object, input: Optional[str] = None, cwd: Optional[Path] = None, **extra: str) -> harness.Output:
        return harness.run(command, input=input, cwd=cwd, env={**environment, **extra})

    tokens = home / ".config" / "github-tokens"
    app_token = tokens / "me" / "app"

    # Setting a repository up: the token in its own file, git's settings, the check.
    first = run("hardcode-github", "Me/App", input="github_pat_app\n")
    saved = app_token.exists() and app_token.read_text(encoding="utf-8") == "github_pat_app\n"
    suite.check(
        "a repository's token is saved in a file of its own",
        first.ok and saved,
        f"exit {first.code}\n{first.text}",
    )
    if not saved:
        return

    modes = tuple(oct(path.stat().st_mode & 0o777) for path in (app_token, app_token.parent, tokens))
    suite.check("only its owner can read it, or its folders", modes == ("0o600", "0o700", "0o700"), str(modes))

    link = next((line.strip() for line in first.text.splitlines() if "personal-access-tokens/new" in line), "")
    filled = all(part in link for part in ("target_name=me", "expires_in=30", "contents=write", "pull_requests=write"))
    # Nothing that reaches the repository's CI, which runs with its secrets.
    filled = filled and "actions=" not in link and "workflows=" not in link
    suite.check("the link fills GitHub's form in", filled, link)
    suite.check(
        "the check says it's ready, and when the token expires",
        "git clone https://github.com/me/app.git" in first.text and "expires 2026-12-03" in first.text,
        first.text,
    )

    # The real git asks the helper, which answers for the repository the address names.
    asked = run("git", "credential", "fill", input="url=https://github.com/Me/App.git\n\n")
    suite.check("git gets that repository's token", "password=github_pat_app" in asked.text, asked.text)
    elsewhere = run("git", "credential", "fill", input="url=https://github.com/someone/else.git\n\n")
    suite.check("and none for a repository without one", "github_pat" not in elsewhere.text, elsewhere.text)

    rewrites = run("git", "config", "--global", "--get-all", "url.https://github.com/.insteadof")
    suite.check(
        "SSH addresses go over HTTPS",
        rewrites.text.split() == ["git@github.com:", "ssh://git@github.com/"],
        rewrites.text,
    )

    settings = (home / ".gitconfig").read_text(encoding="utf-8")

    # A token saved by hand, readable by others, is made private again.
    app_token.chmod(0o644)
    tokens.chmod(0o755)
    again = run("hardcode-github", "me/app", input="\n")
    suite.check(
        "running it again keeps the token, and git's settings as they were",
        again.ok and saved and (home / ".gitconfig").read_text(encoding="utf-8") == settings,
        f"exit {again.code}\n{again.text}",
    )
    modes = tuple(oct(path.stat().st_mode & 0o777) for path in (app_token, tokens))
    suite.check("...and a token left readable by others private again", modes == ("0o600", "0o700"), str(modes))

    second = run("hardcode-github", "me/other", input="github_pat_other\n")
    suite.check(
        "a second repository adds a token, and replaces none",
        second.ok
        and app_token.read_text(encoding="utf-8") == "github_pat_app\n"
        and (tokens / "me" / "other").read_text(encoding="utf-8") == "github_pat_other\n",
        f"exit {second.code}\n{second.text}",
    )

    # gh's wrapper hands gh the token of the repository it works on.
    def token_gh_got(*arguments: str, cwd: Optional[Path] = None, **extra: str) -> str:
        return run("gh", *arguments, cwd=cwd, **extra).text.strip()

    clone = scratch / "github-clone"
    run("git", "init", "-q", clone)
    run("git", "-C", clone, "remote", "add", "origin", "git@github.com:me/app.git")

    for description, got, wanted in (
        ("gh api repos/OWNER/REPO: that repository's", token_gh_got("api", "repos/me/other/pulls"), "github_pat_other"),
        ("gh -R OWNER/REPO: that repository's", token_gh_got("-R", "me/app", "run", "list"), "github_pat_app"),
        ("gh in a clone: its origin's", token_gh_got("run", "list", cwd=clone), "github_pat_app"),
        ("a GH_TOKEN of your own wins", token_gh_got("api", "repos/me/app", GH_TOKEN="mine"), "mine"),
        ("a repository without a token: none", token_gh_got("api", "repos/someone/else"), "(none)"),
    ):
        suite.check(f"gh's token: {description}", got == wanted, f"got {got}, wanted {wanted}")

    # What doesn't work is said, with what to do.
    refused = run("hardcode-github", "me/app", input="\n", FAKE_REFUSED="https://api.github.com/repos/me/app")
    suite.check(
        "a missing allowlist entry: the command that adds it",
        not refused.ok and "hardcode allow github:me/app rw" in refused.text,
        refused.text,
    )

    unseen = run("hardcode-github", "me/third", input="github_pat_app\n")
    suite.check(
        "a token that can't see the repository: what to check on GitHub",
        not unseen.ok and "Resource owner is me" in unseen.text,
        unseen.text,
    )

    read_only = run("hardcode-github", "me/app", input="\n", FAKE_READ_ONLY="github_pat_app")
    suite.check(
        "a token that may not push: says so",
        not read_only.ok and "may read but not push" in read_only.text,
        read_only.text,
    )

    classic = run("hardcode-github", "me/fourth", input="ghp_classic\n")
    suite.check(
        "a classic token is refused, and not saved",
        not classic.ok and not (tokens / "me" / "fourth").exists() and "fine-grained" in classic.text,
        classic.text,
    )

    for bad in ("me", "me/..", "me/app/more"):
        refusal = run("hardcode-github", bad)
        suite.check(
            f"'{bad}' isn't a repository, and is refused",
            refusal.code == 2,
            f"exit {refusal.code}\n{refusal.text}",
        )


def seed_home_script() -> str:
    """
    The seeding script, as the operator puts it into the VS Code container pod.
    """
    sys.path[:0] = [str(ROOT / "cli"), str(ROOT / "admin")]
    from hardcode_admin import manifests

    return manifests.SEED_HOME


def check_home_seeding(suite: Suite, docker: Docker, scratch: Path) -> None:
    """
    The image's home is copied onto an empty volume once, by uid 1000,
    without needing to own the volume root.
    """
    # A small stand-in for the image's home: a tool, a dotfile, and the
    # link to the shared volume.
    home = scratch / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    claude = home / ".local" / "bin" / "claude"
    claude.write_text("#!/bin/sh\n", encoding="utf-8")
    claude.chmod(0o755)
    (home / ".bashrc").write_text("# rc\n", encoding="utf-8")
    (home / "shared").symlink_to("/shared")

    # The volume root as a provisioner leaves it: root's, mode 777, with
    # lost+found inside.
    volume = scratch / "pvc"
    provision = "mkdir -p /t/pvc/lost+found && chown 0:0 /t/pvc && chmod 777 /t/pvc"
    docker.run(harness.BUILD_IMAGE, "sh", "-c", provision, memory="64m", volumes=[f"{scratch}:/t"])

    # The script takes the image's home and the volume as $1 and $2, as the
    # pod's init container passes them.
    seed_command = ["bash", "-c", seed_home_script(), "seed-home", "/home/dev", "/mnt/home"]

    def seed() -> harness.Output:
        return docker.run(
            "ubuntu:26.04",
            *seed_command,
            memory="128m",
            user="1000:1000",
            volumes=[f"{home}:/home/dev:ro", f"{volume}:/mnt/home"],
        )

    first = seed()
    claude_copy = volume / ".local" / "bin" / "claude"
    shared_link = volume / "shared"
    seeded = (
        first.ok
        and (volume / ".hardcode-seeded").exists()
        and claude_copy.exists()
        and claude_copy.stat().st_mode & 0o111 != 0
        and shared_link.is_symlink()
        and str(shared_link.readlink()) == "/shared"
    )
    listing = harness.run(["ls", "-la", volume]).text
    suite.check(
        "seeded as uid 1000 without touching the root-owned volume root",
        seeded,
        f"exit {first.code}\n{first.text}\n{listing}",
    )

    second = seed()
    suite.check("a second start is a no-op", second.ok, second.text)


class ExtensionWorld:
    """
    A VS Code container's extension setup in a scratch directory: the fake
    Marketplace, the profile's list, a home, VS Code's folder of built-in
    extensions, and a PATH where ``code`` and ``curl`` are the fakes and
    ``hardcode-verify-extensions`` the real script. With *clock*, ``date +%s``
    tells the time the test sets (``set_clock``).
    """

    def __init__(self, scratch: Path, clock: bool = False):
        self.root = scratch / "extensions"
        self.market = self.root / "market"
        self.home = self.root / "home"
        self.log = self.root / "code.log"
        self.wanted = self.root / "wanted"
        self.built_in = self.root / "built-in"
        self.clock = self.root / "clock"

        self.market.mkdir(parents=True)
        self.home.mkdir()
        for extension_id, needs in MARKETPLACE.items():
            publisher, name = extension_id.split(".")
            manifest = {"publisher": publisher, "name": name, **needs}
            (self.market / f"{extension_id}.json").write_text(json.dumps(manifest), encoding="utf-8")

        for folder, (publisher, name) in BUILT_IN.items():
            (self.built_in / folder).mkdir(parents=True)
            manifest = {"name": name, "publisher": publisher, "version": "10.0.0"}
            (self.built_in / folder / "package.json").write_text(json.dumps(manifest), encoding="utf-8")

        # Copies, made executable as the image's COPY --chmod makes them: the
        # checkout keeps its scripts at 0644.
        programs = [
            ("code", FIXTURES / "fake_code.py"),
            ("curl", FIXTURES / "fake_marketplace_curl.py"),
            ("hardcode-verify-extensions", VSCODE / "verify-extensions.sh"),
        ]
        if clock:
            programs.append(("date", FIXTURES / "fake_date.py"))
            self.set_clock(1_000_000)

        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for name, source in programs:
            shutil.copyfile(source, bin_dir / name)
            (bin_dir / name).chmod(0o755)
        self.path = f"{bin_dir}:{os.environ['PATH']}"

    def set_clock(self, seconds: int) -> None:
        """
        Set the time ``date +%s`` tells, in seconds since the epoch.
        """
        self.clock.write_text(f"{seconds}\n", encoding="utf-8")

    def want(self, *lines: str, complete: bool = True) -> None:
        """
        Write the profile's list, as the CLI does: in place, ending with the
        end marker unless it is caught half-written.
        """
        text = "# the profile's extensions\n" + "".join(f"{line}\n" for line in lines)
        if complete:
            text += "# end\n"

        with open(self.wanted, "w", encoding="utf-8") as handle:
            handle.write(text)

    def environment(self, **variables: str) -> dict:
        """
        The scripts' environment in this world, with *variables* added.
        """
        return {
            **os.environ,
            "PATH": self.path,
            "HOME": str(self.home),
            "FAKE_MARKETPLACE": str(self.market),
            "FAKE_CODE_LOG": str(self.log),
            "FAKE_UNVERIFIED": UNVERIFIED,
            "FAKE_NOW_FILE": str(self.clock),
            "HARDCODE_EXTENSIONS_WANTED": str(self.wanted),
            "HARDCODE_VSCODE_BUILTIN_EXTENSIONS": str(self.built_in),
            **variables,
        }

    def sync(self, **variables: str) -> harness.Output:
        """
        One pass of the sync, as a start does.
        """
        self.log.write_text("", encoding="utf-8")
        return harness.run(["bash", VSCODE / "sync-extensions.sh"], env=self.environment(**variables))

    def verify(self, *arguments: str, **variables: str) -> harness.Output:
        """
        hardcode-verify-extensions with these arguments.
        """
        return harness.run(["hardcode-verify-extensions", *arguments], env=self.environment(**variables))

    def installed(self) -> set[str]:
        """
        What the home has now.
        """
        extensions = self.home / ".vscode-server" / "extensions"
        found = set()

        for manifest in extensions.glob("*/package.json"):
            data = json.loads(manifest.read_text(encoding="utf-8"))
            found.add(f"{data['publisher']}.{data['name']}")

        return found

    def calls(self) -> list[str]:
        """
        The installs and uninstalls of the last pass.
        """
        return [line for line in self.log.read_text(encoding="utf-8").splitlines() if line]

    def status(self) -> dict:
        """
        What the sync last said about how far it got.
        """
        path = self.home / ".vscode-server" / ".hardcode-extensions-status.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def install_by_hand(self, extension_id: str) -> None:
        """
        Install an extension the way someone would in VS Code itself.
        """
        harness.run(
            [
                sys.executable,
                FIXTURES / "fake_code.py",
                "--extensions-dir",
                self.home / ".vscode-server" / "extensions",
                "--install-extension",
                extension_id,
            ],
            env=self.environment(),
        )


def admin_reading(log: str) -> Optional[dict]:
    """
    What the Kubernetes admin makes of a VS Code container's log: how far
    its extensions have got, and why those that failed did.
    """
    sys.path[:0] = [str(ROOT / "cli"), str(ROOT / "admin")]
    from hardcode_admin.web import extension_status_from_log

    return extension_status_from_log(log)


def check_extension_sync(suite: Suite, world: ExtensionWorld) -> None:
    """
    Each pass brings the home in step with the profile's list, and only
    touches what it answers for.
    """
    everything = {"core.one", "py.one", "py.dep", "go.pack", "go.member"}

    world.want("core.one", "py.one", "go.pack")
    first = world.sync()
    suite.check(
        "the first start installs the list, with dependencies and pack members",
        first.ok and world.installed() == everything,
        f"{first.text}\n{sorted(world.installed())}",
    )
    suite.check(
        "and says so",
        world.status().get("state") == "done"
        and world.status().get("installed") == 3
        and world.status().get("total") == 3,
        world.status(),
    )

    unchanged = world.sync()
    suite.check("a pass with nothing changed touches nothing", unchanged.ok and world.calls() == [], unchanged.text)

    # Something the user installed in VS Code themselves: never touched.
    world.install_by_hand("user.own")

    world.want("core.one", "py.one")
    go_off = world.sync()
    suite.check(
        "a language switched off takes its extensions, pack members included",
        go_off.ok and world.installed() == {"core.one", "py.one", "py.dep", "user.own"},
        f"{go_off.text}\n{sorted(world.installed())}",
    )

    world.want("core.one", "py.one", "me.mine")
    mine = world.sync()
    suite.check(
        "the profile's own extension is installed and checked",
        mine.ok and {"me.mine", "me.dep"} <= world.installed(),
        f"{mine.text}\n{sorted(world.installed())}",
    )

    world.want("core.one", "py.one", "me.mine", "bad.one", "lldb.reviewed unverified-ok")
    bad = world.sync()
    refused_file = world.home / ".vscode-server" / ".hardcode-extensions-refused"
    suite.check(
        "an extension from an unverified publisher is removed again and remembered",
        bad.ok
        and "bad.one" not in world.installed()
        and refused_file.read_text(encoding="utf-8").split() == ["bad.one"]
        and world.status().get("refused") == ["bad.one"],
        f"{bad.text}\n{sorted(world.installed())}\n{world.status()}",
    )
    suite.check(
        "...never installed, not even while it is checked: VS Code is running",
        "install bad.one" not in world.calls(),
        "\n".join(world.calls()),
    )
    suite.check("a reviewed exception is installed", "lldb.reviewed" in world.installed(), sorted(world.installed()))

    # Every question to the Marketplace has a time limit, so a stalled one
    # can't hold the sync up.
    curl_log = world.root / "curl.log"
    curl_log.write_text("", encoding="utf-8")
    world.want("core.one", "py.one", "me.mine", "user.two")
    world.sync(FAKE_CURL_LOG=str(curl_log))
    queries = [line for line in curl_log.read_text(encoding="utf-8").splitlines() if line]
    suite.check(
        "every Marketplace query has a time limit",
        bool(queries) and all("--connect-timeout" in query and "--max-time" in query for query in queries),
        "\n".join(queries) or "no queries",
    )
    world.want("core.one", "py.one", "me.mine", "bad.one", "lldb.reviewed unverified-ok")
    world.sync()

    again = world.sync()
    suite.check("a refused extension isn't fetched again", again.ok and world.calls() == [], again.text)

    world.want("core.one", "py.one", "go.pack")
    down = world.sync(FAKE_MARKETPLACE_DOWN="1")
    unreachable = "curl: (7) Failed to connect to marketplace.visualstudio.com"
    suite.check(
        "with the Marketplace unreachable, what can't be checked doesn't stay, and is to be tried again",
        down.ok and "go.pack" not in world.installed() and world.status().get("failed") == ["go.pack"],
        f"{down.text}\n{sorted(world.installed())}\n{world.status()}",
    )
    suite.check(
        "...saying why, in the log and the status",
        f"[vscode] WARNING: VS Code extension go.pack couldn't be installed or checked: {unreachable}"
        in down.text.splitlines()
        and world.status().get("reasons") == {"go.pack": unreachable},
        f"{down.text}\n{world.status()}",
    )

    back = world.sync()
    suite.check(
        "and the next pass brings it",
        back.ok
        and {"go.pack", "go.member"} <= world.installed()
        and world.status().get("failed") == []
        and world.status().get("reasons") == {},
        f"{back.text}\n{sorted(world.installed())}\n{world.status()}",
    )
    suite.check(
        "extensions dropped from the list are removed; the one the user added stays",
        not {"me.mine", "me.dep", "lldb.reviewed"} & world.installed() and "user.own" in world.installed(),
        sorted(world.installed()),
    )

    # The CLI caught mid-write: the list has no end marker yet.
    world.want("core.one", complete=False)
    half = world.sync()
    suite.check(
        "a list caught half-written changes nothing",
        half.ok and world.calls() == [] and {"py.one", "go.pack"} <= world.installed(),
        f"{half.text}\n{sorted(world.installed())}",
    )


def check_extension_dependencies(suite: Suite, world: ExtensionWorld) -> None:
    """
    What an extension pulls in (dependencies, a pack's members) is checked
    before anything is installed, as far as the Marketplace lists it: VS
    Code is running, and would pick up whatever lands in its folder. What a
    package pulls in beyond that is checked on arrival, and takes the whole
    set with it, the extension asked for included.
    """
    world.want("good.parent")
    listed = world.sync()
    suite.check(
        "a verified extension needing an unverified one is refused before anything is installed",
        listed.ok
        and not {"good.parent", "bad.one"} & world.installed()
        and not [call for call in world.calls() if call.startswith("install ")],
        f"{listed.text}\n{world.calls()}\n{sorted(world.installed())}",
    )
    suite.check(
        "...and said so: refused, nothing installed",
        world.status().get("refused") == ["good.parent"] and world.status().get("installed") == 0,
        str(world.status()),
    )

    world.want("sly.parent")
    unlisted = world.sync()
    suite.check(
        "one whose package pulls in more than the Marketplace lists: the whole set removed on arrival",
        unlisted.ok and not {"sly.parent", "bad.one"} & world.installed() and "uninstall sly.parent" in world.calls(),
        f"{unlisted.text}\n{world.calls()}\n{sorted(world.installed())}",
    )
    suite.check(
        "...and said so: refused, nothing installed",
        world.status().get("refused") == ["sly.parent"] and world.status().get("installed") == 0,
        str(world.status()),
    )


def check_extension_closure(suite: Suite, world: ExtensionWorld) -> None:
    """
    Nothing is installed until everything it pulls in has been checked, all
    the way down, and whatever an install leaves behind is accounted for,
    whether it finished or not.
    """
    world.want("chain.1")
    chained = world.sync()
    suite.check(
        "an unverified extension ten levels down is refused before anything is installed",
        chained.ok
        and not [call for call in world.calls() if call.startswith("install ")]
        and world.status().get("refused") == ["chain.1"],
        f"{chained.text}\n{world.calls()}\n{world.status()}",
    )

    world.want("deep.1")
    deep = world.sync()
    suite.check(
        "a chain deeper than the checks go is refused, not checked part of the way",
        not [call for call in world.calls() if call.startswith("install ")]
        and world.status().get("failed") == ["deep.1"]
        and not any(extension.startswith("deep.") for extension in world.installed()),
        f"{deep.text}\n{world.calls()}\n{world.status()}",
    )

    world.want("half.parent")
    half = world.sync()
    suite.check(
        "an install that fails part of the way doesn't leave an unverified extension behind",
        "install bad.one" in world.calls()
        and "uninstall bad.one" in world.calls()
        and not {"bad.one", "half.parent"} & world.installed()
        and world.status().get("refused") == ["half.parent"],
        f"{half.text}\n{world.calls()}\n{sorted(world.installed())}\n{world.status()}",
    )

    world.want("core.one")
    world.sync()
    world.want("core.one", "half.good")
    partly = world.sync()
    suite.check(
        "...nor a verified one, which is tried again whole, and what was there before stays",
        "install lone.dep" in world.calls()
        and "lone.dep" not in world.installed()
        and "core.one" in world.installed()
        and "uninstall core.one" not in world.calls()
        and world.status().get("failed") == ["half.good"],
        f"{partly.text}\n{world.calls()}\n{sorted(world.installed())}\n{world.status()}",
    )


def check_extension_watch(suite: Suite, world: ExtensionWorld) -> None:
    """
    Watching, the sync follows a change to the list within seconds, with
    VS Code already up; nothing restarts.
    """
    world.want("core.one", "py.one", "go.pack")
    world.sync()

    watcher = subprocess.Popen(
        ["bash", VSCODE / "sync-extensions.sh", "--watch"],
        env=world.environment(HARDCODE_EXTENSIONS_POLL="0.2"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        world.want("core.one", "py.one", "go.pack", "me.mine")

        deadline = time.time() + 30
        while time.time() < deadline and "me.mine" not in world.installed():
            time.sleep(0.2)

        suite.check(
            "a change to the list is installed by the watcher, within seconds",
            "me.mine" in world.installed() and watcher.poll() is None,
            sorted(world.installed()),
        )
    finally:
        watcher.terminate()
        watcher.wait(timeout=10)


def check_extension_verifier(suite: Suite, world: ExtensionWorld) -> None:
    """
    hardcode-verify-extensions on what extensions pull in. What VS Code has
    built in is left out of the check, but only the exact ids in its own
    folder of them, and only its own (publisher "vscode"); what the
    Marketplace doesn't have is named; a list with spaces around its commas
    reads as clean ids. And the catalogue's extensions that need built-ins
    pass against what the real Marketplace answered.
    """
    built_in = world.verify("--with-dependencies", "uses.builtin")
    suite.check(
        "an extension needing what VS Code has built in passes, the built-ins not asked about",
        built_in.ok and "Verified 1 extensions" in built_in.text,
        f"exit {built_in.code}\n{built_in.text}",
    )

    lost = world.verify("--with-dependencies", "lost.parent")
    suite.check(
        "one needing an extension the Marketplace doesn't have fails, naming it",
        lost.code == 1 and lost.text.strip() == "not found on the Marketplace: gone.dep",
        f"exit {lost.code}\n{lost.text}",
    )

    others = world.verify("--with-dependencies", "uses.retired", "uses.jsdebug")
    suite.check(
        "...as does one needing a built-in this VS Code doesn't have, or one it has that isn't VS Code's own",
        others.code == 1 and others.text.strip() == "not found on the Marketplace: ms-vscode.js-debug, vscode.retired",
        f"exit {others.code}\n{others.text}",
    )

    asked = world.verify("vscode.git")
    suite.check(
        "a built-in asked about by name is asked about on the Marketplace, like any other",
        asked.code == 1 and asked.text.strip() == "not found on the Marketplace: vscode.git",
        f"exit {asked.code}\n{asked.text}",
    )

    spaced = world.verify("--with-dependencies", "spaced.parent")
    suite.check(
        "a dependency list with spaces around its commas reads as clean ids",
        spaced.ok and "Verified 3 extensions" in spaced.text,
        f"exit {spaced.code}\n{spaced.text}",
    )

    # The two the catalogue brings with the Docker and Ruby tools, which
    # failed every pass while VS Code's own were looked for on the
    # Marketplace.
    sys.path[:0] = [str(ROOT / "cli")]
    from hardcode_cli import langs

    recorded = json.loads(RECORDED_ANSWER.read_text(encoding="utf-8"))["results"][0]["extensions"]
    ids = sorted(f"{item['publisher']['publisherName']}.{item['extensionName']}".lower() for item in recorded)
    catalogue = {extension for lang in langs.CATALOGUE for extension in lang.extensions}
    suite.check(
        "the recorded answer is about extensions the catalogue brings",
        ids == ["ms-azuretools.vscode-containers", "shopify.ruby-lsp"] and set(ids) <= catalogue,
        str(ids),
    )

    answered = world.verify("--with-dependencies", *ids, FAKE_MARKETPLACE_RECORDED=str(RECORDED_ANSWER))
    suite.check(
        "both verify against the Marketplace's recorded answer",
        answered.ok and "Verified 2 extensions" in answered.text,
        f"exit {answered.code}\n{answered.text}",
    )

    elsewhere = world.verify(
        "--with-dependencies",
        *ids,
        FAKE_MARKETPLACE_RECORDED=str(RECORDED_ANSWER),
        HARDCODE_VSCODE_BUILTIN_EXTENSIONS=str(world.root / "no-such-folder"),
    )
    suite.check(
        "...and, with a VS Code that has none of those built in, fail naming them",
        elsewhere.code == 1
        and elsewhere.text.strip() == "not found on the Marketplace: vscode.docker, vscode.git, vscode.yaml",
        f"exit {elsewhere.code}\n{elsewhere.text}",
    )


def check_extension_reasons(suite: Suite, world: ExtensionWorld) -> None:
    """
    An extension that couldn't be installed or checked is logged with why,
    and the status file says why too, whether its check or its install
    failed: what the check said, or VS Code's installer, in a line without
    the installer's framing and Node's warnings.
    """
    world.want("core.one", "uses.builtin", "lost.parent", "half.good")
    synced = world.sync()
    lines = synced.text.splitlines()

    missing = "not found on the Marketplace: gone.dep"
    warnings = [line for line in lines if "WARNING" in line]
    suite.check(
        "a check that fails and an install that fails are each logged with why",
        warnings
        == [
            f"[vscode] WARNING: VS Code extension half.good couldn't be installed or checked: {NOT_FOUND}",
            f"[vscode] WARNING: VS Code extension lost.parent couldn't be installed or checked: {missing}",
        ],
        synced.text,
    )
    suite.check(
        "...the status says why",
        world.status().get("failed") == ["half.good", "lost.parent"]
        and world.status().get("reasons") == {"half.good": NOT_FOUND, "lost.parent": missing},
        str(world.status()),
    )
    suite.check(
        "...and the end of the pass names them",
        "[vscode] extensions: 2 of 4 installed, 2 to try again (half.good, lost.parent)" in lines,
        synced.text,
    )
    suite.check(
        "...which the Kubernetes admin reads from the log, with why",
        admin_reading(synced.text)
        == {
            "state": "done",
            "installed": 2,
            "total": 4,
            "refused": 0,
            "failed": 2,
            "reasons": {"half.good": NOT_FOUND, "lost.parent": missing},
        },
        str(admin_reading(synced.text)),
    )
    suite.check(
        "an extension needing what VS Code has built in is installed, and the built-ins aren't",
        {"core.one", "uses.builtin"} <= world.installed() and not [call for call in world.calls() if "vscode." in call],
        f"{world.calls()}\n{sorted(world.installed())}",
    )


def check_extension_retries(suite: Suite, world: ExtensionWorld) -> None:
    """
    Watching, an extension that couldn't be installed is tried again after
    the first wait, then after twice as long each time, up to the longest
    wait; a change of the list tries it again at once, and starts the waits
    over. Its reason is logged once, not at every try. On a clock the test
    sets, with a first wait of a minute and a longest of four.
    """
    start = 1_000_000
    world.set_clock(start)
    world.want("core.one", "lost.parent")

    watch_log = world.root / "watch.log"
    with open(watch_log, "w", encoding="utf-8") as log_file:
        watcher = subprocess.Popen(
            ["bash", VSCODE / "sync-extensions.sh", "--watch"],
            env=world.environment(
                HARDCODE_EXTENSIONS_POLL="0.1",
                HARDCODE_EXTENSIONS_RETRY="60",
                HARDCODE_EXTENSIONS_RETRY_MAX="240",
            ),
            stdout=subprocess.DEVNULL,
            stderr=log_file,
        )

    def logged() -> list[str]:
        return watch_log.read_text(encoding="utf-8").splitlines()

    def started() -> int:
        # A pass that tries something starts with "extensions: 1 of 2
        # installed, installing 1".
        return sum(1 for line in logged() if re.search(r" installed, installing \d+$", line))

    def finished() -> int:
        # Every pass ends with "extensions: 1 of 2 installed, 1 to try again (lost.parent)".
        summary = r"^\[vscode\] extensions: \d+ of \d+ installed(, \d+ refused)?(, \d+ to try again \([^)]*\))?$"
        return sum(1 for line in logged() if re.search(summary, line))

    def warnings() -> list[str]:
        return [line for line in logged() if "couldn't be installed or checked" in line]

    def tried_at(seconds: int) -> bool:
        # Not a second before: nothing starts while the clock is short of it.
        before = (started(), finished())
        world.set_clock(seconds - 1)
        time.sleep(1)
        if (started(), finished()) != before:
            return False

        world.set_clock(seconds)
        harness.wait_until(lambda: finished() > before[1], 30, 0.1)
        return (started(), finished()) == (before[0] + 1, before[1] + 1)

    try:
        harness.wait_until(lambda: finished() >= 1, 30, 0.1)
        reason = "not found on the Marketplace: gone.dep"
        suite.check(
            "watching, the first try logs why the extension couldn't be installed",
            warnings()
            == [f"[vscode] WARNING: VS Code extension lost.parent couldn't be installed or checked: {reason}"]
            and world.status().get("reasons") == {"lost.parent": reason},
            "\n".join(logged()),
        )

        # Tried again after 1, 2 and 4 minutes, then 4 again: the longest wait.
        at = start
        schedule = []
        for wait in (60, 120, 240, 240):
            at += wait
            schedule.append((wait, tried_at(at)))
        suite.check(
            "it is tried again after a minute, then twice as long each time, up to the longest wait",
            all(on_time for _, on_time in schedule),
            f"{schedule}\n" + "\n".join(logged()),
        )
        suite.check(
            "...its reason logged only the first time, and the end of every pass naming it",
            len(warnings()) == 1
            and [line for line in logged() if "to try again" in line]
            == ["[vscode] extensions: 1 of 2 installed, 1 to try again (lost.parent)"] * 5,
            "\n".join(logged()),
        )
        suite.check(
            "...where the Kubernetes admin still finds why, passes back",
            (admin_reading("\n".join(logged())) or {}).get("reasons") == {"lost.parent": reason},
            str(admin_reading("\n".join(logged()))),
        )

        before = finished()
        world.want("core.one", "lost.parent", "py.one")
        harness.wait_until(lambda: finished() > before, 30, 0.1)
        suite.check(
            "a change of the list tries it again at once",
            finished() == before + 1 and "py.one" in world.installed() and len(warnings()) == 1,
            "\n".join(logged()),
        )
        suite.check(
            "...and starts its waits over: a minute again",
            tried_at(at + 60),
            "\n".join(logged()),
        )
    finally:
        watcher.terminate()
        watcher.wait(timeout=10)


def check_build_runner_cpus(suite: Suite, scratch: Path) -> None:
    """
    images/build/run.sh caps the container's CPUs at BUILD_CPUS (4), but
    never above what the Docker daemon has: Docker refuses a larger cap, and
    a CI runner may have 2.
    """
    bin_dir = scratch / "fake-docker"
    bin_dir.mkdir()
    shutil.copyfile(FIXTURES / "fake_docker.py", bin_dir / "docker")
    (bin_dir / "docker").chmod(0o755)

    # As on a machine: outside the build image, with the real socket path.
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in ("HARDCODE_BUILD_IMAGE", "BUILD_CPUS", "BUILD_IMAGE_REBUILD")
    }
    environment.update(
        {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "DOCKER_HOST": "unix:///var/run/docker.sock",
            "HARDCODE_BUILD_CACHE": str(scratch / "build-cache"),
            "TMPDIR": str(scratch),
        }
    )

    def cpus(**variables: str) -> str:
        output = harness.run(
            ["bash", ROOT / "images" / "build" / "run.sh", "true"],
            env={**environment, **variables},
        )
        lines = output.text.splitlines()
        return lines[lines.index("--cpus") + 1] if "--cpus" in lines else output.text.strip()

    cases = [
        ("a daemon with 2 CPUs: 2", {"FAKE_DOCKER_CPUS": "2"}, "2"),
        ("with 8: the cap, 4", {"FAKE_DOCKER_CPUS": "8"}, "4"),
        ("a smaller BUILD_CPUS as it is", {"FAKE_DOCKER_CPUS": "2", "BUILD_CPUS": "1.5"}, "1.5"),
        ("a daemon that can't say: the cap", {}, "4"),
    ]
    for name, variables, expected in cases:
        got = cpus(**variables)
        suite.check(f"run.sh's CPU cap, {name}", got == expected, f"wanted {expected}, got {got}")


def check_package_install(suite: Suite, scratch: Path) -> None:
    """
    hardcode-install-packages, which the entrypoint runs on Kubernetes for
    the profile's own Ubuntu packages, against a fake sudo and apt-get:
    every name is checked before apt runs, then the archive's lists are
    read and the packages installed, as root and without recommends; a
    package the archive doesn't have fails with apt's own message.
    """
    bin_dir = scratch / "apt-bin"
    bin_dir.mkdir()
    for name, source in (
        ("hardcode-install-packages", INSTALL_PACKAGES),
        ("sudo", FIXTURES / "fake_sudo.py"),
        ("apt-get", FIXTURES / "fake_apt.py"),
    ):
        shutil.copyfile(source, bin_dir / name)
        (bin_dir / name).chmod(0o755)

    log = scratch / "apt-calls.jsonl"
    environment = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_APT_LOG": str(log),
        "FAKE_APT_MISSING": "no-such-package",
    }

    def install(*names: str) -> harness.Output:
        log.write_text("", encoding="utf-8")
        return harness.run(["hardcode-install-packages", *names], env=environment)

    def calls() -> list[dict]:
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]

    done = install("jq", "postgresql-client")
    wanted = [["update", "-q"], ["install", "-y", "-q", "--no-install-recommends", "jq", "postgresql-client"]]
    suite.check(
        "the packages are installed after the archive's lists are read",
        done.ok and [call["args"] for call in calls()] == wanted,
        f"exit {done.code}\n{done.text}\n{calls()}",
    )
    suite.check(
        "...as root, with nobody asked anything",
        all(call["sudo"] and call["frontend"] == "noninteractive" for call in calls()),
        str(calls()),
    )

    refused = install("jq", "jq;rm -rf ~")
    suite.check(
        "a name that isn't a package's is refused before apt runs",
        not refused.ok and "not an Ubuntu package name: jq;rm -rf ~" in refused.text and calls() == [],
        f"exit {refused.code}\n{refused.text}\n{calls()}",
    )

    missing = install("jq", "no-such-package")
    suite.check(
        "a package the archive doesn't have fails, with apt's own message",
        not missing.ok and "E: Unable to locate package no-such-package" in missing.text,
        f"exit {missing.code}\n{missing.text}",
    )

    usage = install()
    suite.check("usage is checked", not usage.ok and "usage:" in usage.text, usage.text)


def setup_reading(log: str) -> dict:
    """
    What the Kubernetes operator makes of a VS Code container's log: how its
    setup script went at its start.
    """
    sys.path[:0] = [str(ROOT / "cli"), str(ROOT / "admin")]
    from hardcode_admin.manifests import setup_result

    return setup_result(log)


def alive(pid: int) -> bool:
    """
    Whether process *pid* is still running: there, and not a zombie waiting
    to be reaped.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return False

    # The state comes after the command's name, which is in brackets.
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def user_name() -> str:
    """
    This process's user's name, as id -un says it.
    """
    return harness.run(["id", "-un"]).text.strip()


class SetupWorld:
    """
    A home and a bin folder for hardcode-run-setup (the real one, and the
    real bash and timeout), whose runs write to a file: a test sees when the
    runner itself ends, whatever the script leaves running.
    """

    def __init__(self, scratch: Path):
        self.scratch = scratch
        self.home = scratch / "setup-home"
        self.bin = scratch / "setup-bin"
        self.home.mkdir()
        self.bin.mkdir()
        shutil.copyfile(RUN_SETUP, self.bin / "hardcode-run-setup")
        (self.bin / "hardcode-run-setup").chmod(0o755)
        self.runs = 0

    def environment(self, **more: str) -> dict:
        return {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.home),
            "FROM_THE_PROFILE": "from the profile's env",
            **more,
        }

    def run(self, script: str, seconds: object = 30, stdin: str = "", wait: float = 60) -> tuple[int, str, float]:
        """
        Run *script* bounded by *seconds*, with *stdin* offered on its
        standard input: the runner's exit code, what it logged, and how
        long the runner took.
        """
        self.runs += 1
        script_path = self.scratch / f"setup-{self.runs}.sh"
        script_path.write_text(script, encoding="utf-8")
        log_path = self.scratch / f"setup-{self.runs}.log"

        started = time.monotonic()
        with open(log_path, "w", encoding="utf-8") as log:
            runner = subprocess.Popen(
                ["hardcode-run-setup", str(script_path), str(seconds)],
                stdin=subprocess.PIPE,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=self.environment(),
                cwd=self.scratch,
                text=True,
            )
            runner.communicate(stdin, timeout=wait)

        elapsed = time.monotonic() - started

        # The prefixer may still be writing the last of a script that left
        # something running: a moment for it.
        time.sleep(0.3)

        return runner.returncode, log_path.read_text(encoding="utf-8"), elapsed


def check_setup_script(suite: Suite, scratch: Path) -> None:
    """
    hardcode-run-setup, which the VS Code container's entrypoint runs on
    Kubernetes for the profile's setup script.
    """
    world = SetupWorld(scratch)

    # In the home, as the container's user, with its environment; every
    # line prefixed, a last line without a newline too, blank lines left
    # out, and the result on a line of its own after them.
    script = 'echo "in $PWD as $(id -un)"\necho\necho "$FROM_THE_PROFILE" >&2\nprintf "no newline"\n'
    code, log, _ = world.run(script)
    lines = log.splitlines()
    suite.check(
        "a script that succeeds runs in the home, with the container's environment",
        code == 0
        and f"[setup] in {world.home} as {user_name()}" in lines
        and "[setup] from the profile's env" in lines,
        log,
    )
    suite.check(
        "...every line it writes prefixed, and the result on a line of its own, last",
        "[setup] no newline" in lines
        and "[setup] " not in lines
        and "" not in lines
        and re.match(r"^\[vscode\] setup script: done in \d+s$", lines[-1]) is not None,
        log,
    )
    suite.check(
        "...and the operator reads it as done",
        setup_reading(log)["result"] == "done" and lines[0].startswith("[vscode] setup script: running it in"),
        f"{setup_reading(log)}\n{log}",
    )

    # bash -euo pipefail: a failing command, a failing pipeline and an unset
    # variable each stop it there.
    for name, failing in (
        ("a command that fails", "false"),
        ("a pipeline that fails part of the way", "false | true"),
        ("an unset variable", 'echo "$NOT_SET_ANYWHERE"'),
    ):
        code, log, _ = world.run(f"echo before\n{failing}\necho after\n")
        suite.check(
            f"{name} stops the script (bash -euo pipefail), said with its exit status",
            code == 1
            and "[setup] before" in log
            and "[setup] after" not in log
            and re.search(
                r"^\[vscode\] WARNING: setup script: failed with exit status 1 after \d+s; VS Code starts anyway$",
                log,
                re.M,
            )
            and setup_reading(log)["result"] == "failed",
            log,
        )

    code, log, _ = world.run("exit 3\n")
    suite.check(
        "an exit status of the script's own is said",
        code == 1 and setup_reading(log)["message"].startswith("failed with exit status 3 after "),
        log,
    )

    # Nothing on its standard input: a prompt gets an end of file at once.
    code, log, _ = world.run('if read -r line; then echo "read: $line"; else echo nothing to read; fi\n', stdin="yes\n")
    suite.check("the script's standard input is empty", code == 0 and "[setup] nothing to read" in log, log)

    # At its timeout it is stopped, and so is what it started.
    child_pid = scratch / "setup-child.pid"
    code, log, elapsed = world.run(f"sleep 300 &\necho $! > {child_pid}\nwait\n", seconds=2)
    child = int(child_pid.read_text(encoding="utf-8"))
    suite.check(
        "a script still running at its timeout is stopped, and said to be",
        code == 1
        and 2 <= elapsed < 8
        and "[vscode] WARNING: setup script: timed out after 2s and was stopped; VS Code starts anyway" in log
        and setup_reading(log)["result"] == "timedOut",
        f"{elapsed:.1f}s\n{log}",
    )
    suite.check("...with what it started", harness.wait_until(lambda: not alive(child), 5, 0.2), f"pid {child}")

    # One that ignores TERM is killed ten seconds later, and so is what it
    # started that ignores TERM too: Ubuntu's timeout kills the script
    # alone, and the runner the rest of its process group.
    stubborn_pid = scratch / "setup-stubborn.pid"
    stubborn = f"(trap '' TERM; exec sleep 300) &\necho $! > {stubborn_pid}\n"
    code, log, elapsed = world.run(f"trap '' TERM\n{stubborn}sleep 300\n", seconds=1)
    child = int(stubborn_pid.read_text(encoding="utf-8"))
    suite.check(
        "...and one that ignores TERM is killed ten seconds on",
        code == 1 and 11 <= elapsed < 20 and setup_reading(log)["result"] == "timedOut",
        f"{elapsed:.1f}s\n{log}",
    )
    suite.check(
        "...with what it started that ignores TERM too",
        harness.wait_until(lambda: not alive(child), 5, 0.2),
        f"pid {child}",
    )

    # One that goes at TERM, leaving behind something that ignores it: that
    # is killed once its ten seconds are up, and only then is the result
    # said. bash's word for the killed script isn't in the log.
    code, log, elapsed = world.run(f"{stubborn}sleep 300\n", seconds=1)
    child = int(stubborn_pid.read_text(encoding="utf-8"))
    suite.check(
        "what a script stopped at its timeout leaves behind ignoring TERM is killed ten seconds on",
        code == 1
        and 11 <= elapsed < 20
        and not alive(child)
        and setup_reading(log)["result"] == "timedOut"
        and "Killed" not in log
        and "Terminated" not in log,
        f"{elapsed:.1f}s, pid {child}\n{log}",
    )

    # What it leaves running holds nothing up, though it still writes to
    # the log through the prefixer, which keeps the pipe open: the script's
    # last line is in the log at once all the same, before the result.
    leftover_pid = scratch / "setup-leftover.pid"
    code, log, elapsed = world.run(f"(sleep 300; echo late) &\necho $! > {leftover_pid}\necho started it\n")
    leftover = int(leftover_pid.read_text(encoding="utf-8"))
    lines = log.splitlines()
    suite.check(
        "a process the script leaves running doesn't hold up the start",
        code == 0 and elapsed < 10 and setup_reading(log)["result"] == "done",
        f"{elapsed:.1f}s\n{log}",
    )
    suite.check(
        "...and the script's last line is logged before the result",
        "[setup] started it" in lines and lines.index("[setup] started it") < len(lines) - 1,
        log,
    )
    os.kill(leftover, 9)

    code, log, _ = world.run("echo never\n", seconds="ten")
    suite.check(
        "a timeout that isn't whole seconds is said, and nothing runs",
        code == 1 and "[setup] never" not in log and "isn't a whole number of seconds" in log,
        log,
    )

    missing = harness.run(
        ["hardcode-run-setup", scratch / "no-such-script.sh", "5"],
        env=world.environment(),
    )
    suite.check(
        "a script that isn't there is said",
        missing.code == 1 and setup_reading(missing.text)["result"] == "failed" and "no script to run" in missing.text,
        missing.text,
    )


def check_entrypoint_setup_order(suite: Suite, scratch: Path) -> None:
    """
    The real entrypoint, with HARDCODE_PACKAGES and HARDCODE_SETUP set as
    the operator sets them, and the commands around the script recording
    their calls: the packages first, then the script, then VS Code, which
    starts whether the script succeeds, fails or times out.
    """
    bin_dir = scratch / "entrypoint-bin"
    bin_dir.mkdir()
    for name in ("hardcode-install-packages", "hardcode-ssh-key", "hardcode-sync-extensions", "code"):
        shutil.copyfile(FIXTURES / "fake_call.py", bin_dir / name)
        (bin_dir / name).chmod(0o755)
    for name, source in (("hardcode-run-setup", RUN_SETUP), ("hardcode-entrypoint", ENTRYPOINT)):
        shutil.copyfile(source, bin_dir / name)
        (bin_dir / name).chmod(0o755)

    def start(script: Optional[str], seconds: str = "30") -> tuple[harness.Output, list[str]]:
        home = scratch / f"entrypoint-home-{time.monotonic_ns()}"
        home.mkdir()
        calls = home / "calls.jsonl"
        calls.write_text("", encoding="utf-8")

        environment = {
            key: value for key, value in os.environ.items() if not key.endswith("_PROXY") and not key.endswith("_proxy")
        }
        environment.update(
            {
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "HOME": str(home),
                "FAKE_CALLS": str(calls),
                "HARDCODE_PACKAGES": "jq",
            },
        )
        if script is not None:
            script_path = home / "setup.sh"
            script_path.write_text(script, encoding="utf-8")
            environment.update({"HARDCODE_SETUP": str(script_path), "HARDCODE_SETUP_TIMEOUT": seconds})

        output = harness.run(["hardcode-entrypoint"], env=environment, timeout=60)
        names = [json.loads(line)["name"] for line in calls.read_text(encoding="utf-8").splitlines() if line]

        # The extensions' watcher starts in the background, just before VS Code.
        return output, [name for name in names if name != "hardcode-sync-extensions"]

    # The script records itself, with the variable the profile's
    # environment gave the entrypoint.
    record = 'printf \'{"name": "setup", "args": []}\\n\' >> "$FAKE_CALLS"\n'

    output, calls = start(record)
    suite.check(
        "the entrypoint runs the profile's packages, then its setup script, then VS Code",
        output.ok and calls == ["hardcode-ssh-key", "hardcode-install-packages", "setup", "code"],
        f"{calls}\n{output.text}",
    )

    output, calls = start(record + "exit 7\n")
    suite.check(
        "...and VS Code starts when the script fails",
        output.ok and calls[-2:] == ["setup", "code"] and "failed with exit status 7" in output.text,
        f"{calls}\n{output.text}",
    )

    output, calls = start(record + "sleep 300\n", seconds="1")
    suite.check(
        "...or times out",
        output.ok and calls[-2:] == ["setup", "code"] and "timed out after 1s" in output.text,
        f"{calls}\n{output.text}",
    )

    output, calls = start(None)
    suite.check(
        "without a script (Compose, or a profile with none) nothing is run for it",
        output.ok
        and calls == ["hardcode-ssh-key", "hardcode-install-packages", "code"]
        and "setup script" not in output.text,
        f"{calls}\n{output.text}",
    )


@contextlib.contextmanager
def sqlite3_connection(path: Path) -> Iterator:
    """
    A connection to the SQLite database at *path*, committed and closed
    after the block.
    """
    import sqlite3

    connection = sqlite3.connect(path)
    try:
        yield connection
        connection.commit()
    finally:
        connection.close()


def state_database(path: Path, rows: list[dict]) -> None:
    """
    A Codex state database at *path*, with the columns of its threads table
    hardcode-codex-sessions reads, and *rows* in it.
    """
    import sqlite3

    columns = ("id", "name", "title", "cwd", "model", "originator", "source", "updated_at_ms")
    connection = sqlite3.connect(path)
    try:
        connection.execute(f"create table threads ({', '.join(columns)})")
        for row in rows:
            connection.execute(
                f"insert into threads values ({', '.join('?' * len(columns))})",
                [row.get(column) for column in columns],
            )
        connection.commit()
    finally:
        connection.close()


def check_codex_sessions(suite: Suite, scratch: Path) -> None:
    """
    hardcode-codex-sessions over a Codex home of the test's, in a folder
    whose name has characters a URI gives meanings to: four sessions whose
    lock is held (one with no row in the database yet, one with no folder
    in it), one whose lock file is left from a session that ended, an
    older database that says otherwise of one of them, and a process
    waiting for one of the held locks.
    """
    codex_home = scratch / "codex?home#1%20"
    locks = codex_home / "thread-writer-locks"
    locks.mkdir(parents=True)

    # Real paths, as the helper compares them with the folder it is given.
    project = Path(os.path.realpath(scratch)) / "project"
    (project / "sub").mkdir(parents=True)
    elsewhere = Path(os.path.realpath(scratch)) / "elsewhere"
    elsewhere.mkdir()

    hour = 3600 * 1000
    now = int(time.time() * 1000)
    state_database(codex_home / "state_3.sqlite", [{"id": "thread-a", "cwd": str(project), "model": "gpt-5-old"}])
    state_database(
        codex_home / "state_5.sqlite",
        [
            {
                "id": "thread-a",
                "name": "Review the parser",
                "cwd": str(project),
                "model": "gpt-6.2-sol",
                "originator": "codex_vscode",
                "updated_at_ms": now - hour,
            },
            {
                "id": "thread-b",
                "title": "Ended long ago",
                "cwd": str(project),
                "model": "gpt-6.3-astra",
                "updated_at_ms": now - 5 * hour,
            },
            {
                "id": "thread-d",
                "title": "Write the docs\nand more",
                "cwd": str(elsewhere),
                "model": "gpt-6-luna",
                "source": "cli",
                "updated_at_ms": now,
            },
            # A second later than A's hour, in the same minute as like as not.
            {"id": "thread-e", "name": "No folder", "cwd": "", "updated_at_ms": now - hour + 1000},
        ],
    )
    for thread in ("thread-a", "thread-b", "thread-c", "thread-d", "thread-e"):
        (locks / f"{thread}.lock").write_text("", encoding="utf-8")

    environment = {**os.environ, "CODEX_HOME": str(codex_home)}

    def sessions(*arguments: object, cwd: Path = project) -> harness.Output:
        return harness.run([sys.executable, CODEX_SESSIONS, *arguments], cwd=cwd, env=environment)

    nothing = sessions("--all")
    suite.check(
        "with no lock held, there is no live session, and it says so",
        nothing.code == 1 and "No live Codex sessions." in nothing.text,
        nothing.text,
    )

    held = [locks / f"{thread}.lock" for thread in ("thread-a", "thread-c", "thread-d", "thread-e")]
    holder = subprocess.Popen(
        [sys.executable, "-c", LOCK_HOLDER, *held],
        stdout=subprocess.PIPE,
        text=True,
    )
    waiter = None
    try:
        suite.require("the test holds four sessions' locks", holder.stdout.readline().strip() == "held")

        # Somebody waiting for A's lock: waiting isn't holding.
        waiter = subprocess.Popen([sys.executable, "-c", LOCK_HOLDER, held[0]], stdout=subprocess.PIPE, text=True)
        suite.require(
            "...and another process waits for one of them",
            harness.wait_until(lambda: f" {waiter.pid} " in Path("/proc/locks").read_text(encoding="utf-8"), 5, 0.1),
        )

        here = sessions()
        lines = here.text.splitlines()
        suite.check(
            "the live sessions for the folder: not one whose lock is free, another folder's, or one not known yet",
            here.ok
            and lines[0].split() == ["THREAD", "NAME", "CWD", "MODEL", "CLIENT", "UPDATED"]
            and len(lines) == 2
            and lines[1].startswith("thread-a  Review the parser")
            and "gpt-6.2-sol" in lines[1]
            and "codex_vscode" in lines[1],
            here.text,
        )

        inside = sessions(cwd=project / "sub")
        suite.check("...and those of a folder around it", inside.ok and "thread-a" in inside.text, inside.text)

        everything = json.loads(sessions("--all", "--json").text)
        suite.check(
            "--all lists every live session, the most recently active first to the millisecond, one not known yet last",
            [session["thread"] for session in everything] == ["thread-d", "thread-e", "thread-a", "thread-c"]
            and everything[0]["name"] == "Write the docs"
            and everything[3]["name"] is None,
            json.dumps(everything, indent=2),
        )
        suite.check(
            "...each with the pid holding its lock, not one waiting for it",
            all(session["pid"] == holder.pid for session in everything),
            f"holder {holder.pid}, waiter {waiter.pid}\n{json.dumps(everything, indent=2)}",
        )

        root = sessions("/")
        suite.check(
            "the root folder has every session with a folder, and one without a folder is no folder's",
            root.ok and all(thread in root.text for thread in ("thread-a", "thread-d")) and "thread-e" not in root.text,
            root.text,
        )

        table = sessions("--all")
        suite.check(
            "...and in a table, one without a message yet named so",
            table.ok and "thread-c  (no messages yet)" in table.text,
            table.text,
        )

        other = sessions(codex_home)
        suite.check(
            "a folder with none says so",
            other.code == 1 and f"No live Codex sessions for {os.path.realpath(codex_home)}." in other.text,
            other.text,
        )

        usage = sessions("--all", project)
        suite.check("--all with a folder is refused", usage.code == 2 and "--all" in usage.text, usage.text)

        # A newer database Codex keeps otherwise: the sessions are known by
        # their locks alone, and listed only with --all.
        state_database(codex_home / "state_9.sqlite", [])
        with sqlite3_connection(codex_home / "state_9.sqlite") as connection:
            connection.execute("alter table threads rename to conversations")
        here = sessions()
        everything = sessions("--all", "--json")
        suite.check(
            "a database without the threads table lists no folder's sessions, every one with --all, and no error",
            here.code == 1
            and "No live Codex sessions for" in here.text
            and everything.ok
            and sorted(session["thread"] for session in json.loads(everything.text))
            == ["thread-a", "thread-c", "thread-d", "thread-e"],
            f"{here.text}\n{everything.text}",
        )
    finally:
        for process in (waiter, holder):
            if process is not None:
                process.kill()
                process.wait()

    after = sessions("--all")
    suite.check("once the sessions end, none is live", after.code == 1, after.text)


def check_messaging_files(suite: Suite) -> None:
    """
    The instructions Claude Code and Codex are given about each other: the
    same agents and models by name in both, the signatures each tells the
    other to look for, the commands they name, and the image installing
    them, and the helper, only when it has both.
    """
    import tomllib

    claude = MESSAGING_CLAUDE.read_text(encoding="utf-8")
    codex_config = tomllib.loads(MESSAGING_CODEX.read_text(encoding="utf-8"))
    codex = codex_config.get("developer_instructions", "")
    dockerfile = VSCODE_DOCKERFILE.read_text(encoding="utf-8")

    def names(text: str) -> str:
        # The sentence wherever its lines break.
        found = re.search(r"A\s+name\s+picks\s+the\s+agent\s+and\s+its\s+model:(.*?)means\s+sol\.", text, re.S)
        return " ".join(found[1].split()) if found else ""

    suite.check(
        "Codex's is a system-wide config of developer_instructions alone",
        list(codex_config) == ["developer_instructions"] and codex.strip(),
        str(list(codex_config)),
    )
    suite.check(
        "both name the same agents and models",
        names(claude) and names(claude) == names(codex),
        f"{names(claude)!r}\n{names(codex)!r}",
    )
    suite.check(
        "...and the same signatures, each the one the other looks for",
        all(signature in text for signature in ("[From Claude session", "[Codex thread") for text in (claude, codex))
        and "[Codex thread $CODEX_THREAD_ID]" in codex,
    )
    suite.check(
        "Claude is told the helper and how to queue to Codex, Codex how to find and message Claude",
        "hardcode-codex-sessions" in claude
        and "codex queue --thread <id> --message" in claude
        and "--resume" in claude
        and "claude agents --json --all" in codex
        and 'claude -p "Send a message to <name>:' in codex,
    )

    both = 'if [ "${INSTALL_CLAUDE_CLI}" = "true" ] && [ "${INSTALL_CODEX_CLI}" = "true" ]; then'
    installed = dockerfile[dockerfile.index(both) :] if both in dockerfile else ""
    suite.check(
        "the image installs them, and the helper, only when it has both",
        "install -D -m 0644 /usr/local/share/hardcode/messaging-claude.md /etc/claude-code/CLAUDE.md" in installed
        and "install -D -m 0644 /usr/local/share/hardcode/messaging-codex.toml /etc/codex/config.toml" in installed
        and "ln -s /usr/local/share/hardcode/codex-sessions.py /usr/local/bin/hardcode-codex-sessions" in installed,
        installed[:600],
    )
    suite.check(
        "...with the Python the helper runs on",
        "apt-install nodejs npm python3" in dockerfile
        and CODEX_SESSIONS.read_text(encoding="utf-8").startswith("#!/usr/bin/env python3"),
    )


def run_checks(suite: Suite) -> None:
    with harness.scratch_directory("hc-images-") as scratch, Docker() as docker:
        suite.section("ssh proxy configuration")
        check_ssh_proxy_stanza(suite, scratch)

        suite.section("the sandbox's own SSH key")
        check_ssh_key(suite, scratch)

        suite.section("GitHub, one repository at a time")
        check_github(suite, scratch)

        suite.section("seeding a home onto a root-owned volume")
        check_home_seeding(suite, docker, scratch)

        suite.section("VS Code extensions, installed by the running container")
        world = ExtensionWorld(scratch)
        check_extension_sync(suite, world)
        check_extension_watch(suite, ExtensionWorld(scratch / "watch"))
        check_extension_dependencies(suite, ExtensionWorld(scratch / "dependencies"))
        check_extension_closure(suite, ExtensionWorld(scratch / "closure"))
        check_extension_verifier(suite, ExtensionWorld(scratch / "verifier"))
        check_extension_reasons(suite, ExtensionWorld(scratch / "reasons"))
        check_extension_retries(suite, ExtensionWorld(scratch / "retries", clock=True))

        suite.section("the build image's runner")
        check_build_runner_cpus(suite, scratch)

        suite.section("the profile's own Ubuntu packages, installed at start on Kubernetes")
        check_package_install(suite, scratch)

        suite.section("the profile's setup script, run at start on Kubernetes")
        check_setup_script(suite, scratch)
        check_entrypoint_setup_order(suite, scratch)

        suite.section("Claude Code and Codex together")
        check_codex_sessions(suite, scratch)
        check_messaging_files(suite)


if __name__ == "__main__":
    harness.main("images", run_checks)
