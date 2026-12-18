#!/usr/bin/env python3
"""
The steps of a release that aren't a build: the release workflow
(.github/workflows/release.yml) runs them, and tests/release.py tests them.

    release/release.py stamp VERSION
        write VERSION into every file that carries HardCode's version
    release/release.py dev COMMIT [--run N]
        mark a development build of COMMIT: the command's --version, and the
        app, say "0.1.0 (dev, COMMIT)"; with the workflow's run number N, the
        Python package becomes 0.1.0.devN and the RPM's release 0.devN, so
        each development build's packages upgrade the last one's
    release/release.py dev-deb --run N DIR
        give each .deb in DIR, once built, the development build's version,
        0.1.0~devN, for the same reason (its file keeps its name)
    release/release.py updater-config --repository OWNER/REPO OUT
        the Tauri configuration a release builds the app with: the updater,
        when release/updater.pub holds the key it trusts (else nothing)
    release/release.py sign --version VERSION DIR
        sign DIR's installers for the app's updater (each FILE.sig), with
        the key in TAURI_SIGNING_PRIVATE_KEY: a job of its own, after the
        builds, so that no build ever holds the key
    release/release.py gather DIR
        move the files in DIR's folders into DIR: the builds' files, as
        they are downloaded, into the one list a release publishes
    release/release.py manifest --version VERSION --repository OWNER/REPO DIR
        DIR/latest.json, which the app's updater reads, from DIR's signed installers
    release/release.py notes --version VERSION --repository OWNER/REPO OUT
        the release's description, from release/notes.md
    release/release.py dev-notes --commit COMMIT --run N --chart VERSION --repository OWNER/REPO OUT
        the development build's description, from release/dev-notes.md
    release/release.py checksums DIR
        DIR/SHA256SUMS, for every file in DIR
    release/release.py public --prefix ghcr.io/OWNER/hardcode --tag TAG --chart VERSION
        pull each image the build published at TAG, and its chart at VERSION,
        without a token, as a cluster or helm install does: GHCR makes a
        package private as it is first pushed, and nobody can pull it then
    release/release.py helm-index --repository OWNER/REPO [--chart FILE --site URL] OUT
        OUT/index.yaml, the Helm repository's index (GitHub Pages serves it,
        for helm repo add): the chart of every published release, and of
        the development builds kept (the newest five), each where its
        release keeps it, indexed by helm repo index; with --chart, this
        run's chart too, which no release carries yet, copied into OUT and
        indexed at the site's URL; GITHUB_TOKEN, when set, goes to GitHub's
        API alone

Standard library only: it runs in the build image and on the macOS and
Windows runners alike.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parent.parent

# The public key the app trusts its updates to be signed with (minisign, as
# `cargo tauri signer generate` writes it). Without it, a release has no
# updater; see docs/releasing.md.
UPDATER_KEY = ROOT / "release" / "updater.pub"

# A release's version: X.Y.Z, or X.Y.Z-N for a prerelease. The prerelease
# part is a number because Windows installers (MSI) only take numbers.
VERSION = re.compile(r"^\d+\.\d+\.\d+(-\d+)?$")

# Every file that carries HardCode's version, and how to find it there: the
# pattern's one group is the version.
VERSIONED = [
    ("cli/hardcode_cli/__init__.py", r'^__version__ = "([^"]+)"$'),
    ("cli/pyproject.toml", r'^version = "([^"]+)"$'),
    ("admin/hardcode_admin/__init__.py", r'^__version__ = "([^"]+)"$'),
    ("admin/pyproject.toml", r'^version = "([^"]+)"$'),
    ("app/src-tauri/Cargo.toml", r'^version = "([^"]+)"$'),
    ("app/src-tauri/Cargo.lock", r'^name = "hardcode-app"\nversion = "([^"]+)"$'),
    ("app/src-tauri/tauri.conf.json", r'^  "version": "([^"]+)",$'),
    ("helm/hardcode/Chart.yaml", r"^version: (\S+)$"),
    ("helm/hardcode/Chart.yaml", r'^appVersion: "([^"]+)"$'),
]

# Where a development build is marked as one, and how to find the mark
# there: the pattern's one group is the mark, empty in a release.
BUILD_MARK = ("cli/hardcode_cli/__init__.py", r'^__build__ = "([^"]*)"$')

# A development build's packages carry versions of their own, which sort
# after the last development build's and before the release's: the Python
# package's (PEP 440's X.Y.Z.devN, in its pyproject.toml), the RPM's release
# (0.devN, below a release's 1, in Tauri's configuration), and the Debian
# package's (X.Y.Z~devN, written into the built .deb: dev_deb). Windows and
# macOS installers replace what is installed whatever their version.
WHEEL_VERSION = ("cli/pyproject.toml", r'^version = "([^"]+)"$')
TAURI_CONF = "app/src-tauri/tauri.conf.json"
RUN = re.compile(r"^[0-9]+$")

# A commit, as git names it: its hash, or the start of it.
COMMIT = re.compile(r"^[0-9a-f]{7,40}$")

# The installers the app's updater can apply, by the key it looks for in
# latest.json ({os}-{arch}-{installer}), and the end of their file names.
# An install that doesn't know its installer looks for {os}-{arch}: the
# first of its platform here.
INSTALLERS = [
    ("linux-x86_64-appimage", "_amd64.AppImage"),
    ("linux-x86_64-deb", "_amd64.deb"),
    ("linux-x86_64-rpm", ".x86_64.rpm"),
    ("darwin-aarch64-app", "_aarch64.app.tar.gz"),
    ("windows-x86_64-nsis", "_x64-setup.exe"),
    ("windows-x86_64-msi", "_x64_en-US.msi"),
]

# Where a release's files are downloaded from.
DOWNLOAD = "https://github.com/{repository}/releases/download/v{version}/{name}"

# The release's own page.
PAGE = "https://github.com/{repository}/releases/tag/v{version}"

# Where the app looks for the newest release: GitHub redirects "latest" to
# the newest release that is neither a draft nor a prerelease.
LATEST = "https://github.com/{repository}/releases/latest/download/latest.json"


# The images a published build pushes (release.yml's images job), by name:
# ghcr.io/<owner>/hardcode-<name>. Its chart is ghcr.io/<owner>/charts/hardcode.
IMAGES = ("vscode", "squid", "gateway", "admin", "docker")

# What a registry is asked for, whichever kind of manifest a reference has:
# an image's index or manifest, or a chart's.
MANIFESTS = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)

# How a registry says where to get a token for a pull: the parameters of
# `WWW-Authenticate: Bearer realm="...",service="...",scope="..."`.
CHALLENGE = re.compile(r'(\w+)="([^"]*)"')

# What a registry's refusal of an anonymous pull means: GHCR answers 401
# for a private package, 403 for one that doesn't exist, and 404 for a tag a
# package doesn't have.
REFUSALS = {
    401: "private",
    403: "private, or no such package",
    404: "no such tag",
}

# Where GitHub's API lists a repository's releases, a page at a time.
RELEASES_API = "https://api.github.com/repos/{repository}/releases?per_page=100&page={page}"

# The chart a release carries: hardcode-<version>.tgz, the version a
# release's (X.Y.Z) or a development build's (X.Y.Z-dev.N).
CHART_ASSET = re.compile(r"^hardcode-(\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?)\.tgz$")

# A development build's chart: hardcode-X.Y.Z-dev.N.tgz, N its run's number.
DEV_CHART = re.compile(r"^hardcode-\d+\.\d+\.\d+-dev\.(\d+)\.tgz$")

# How many development builds stay published, the newest by run number:
# the dev-release job retires the others as it publishes one, and the Helm
# repository's index keeps the charts of those it keeps, so that a cluster
# can go back to one it ran. The workflow's step has this number as KEEP
# (tests/release.py checks that they agree).
DEV_BUILDS_KEPT = 5

# One HTTPS GET, given the URL and the headers: the status, the headers
# (their names in lower case) and the body. Tests stand in for it.
Fetch = Callable[[str, dict], tuple[int, dict, bytes]]


class ReleaseError(Exception):
    """
    A release step can't be done; the message says why.
    """


def check_version(version: str) -> str:
    """
    *version*, if a release can carry it.
    """
    if not VERSION.match(version):
        raise ReleaseError(
            f"{version!r} is not a release version: X.Y.Z, or X.Y.Z-N for a prerelease "
            "(a number: Windows installers take nothing else)"
        )

    return version


def stamp(version: str, root: Path = ROOT) -> list[str]:
    """
    Write *version* into every file that carries HardCode's version; the
    files changed, as ``path: old -> new``.
    """
    check_version(version)
    changes = []

    for name, pattern in VERSIONED:
        path = root / name
        text = path.read_text(encoding="utf-8")

        match = re.search(pattern, text, re.MULTILINE)
        if match is None:
            raise ReleaseError(f"no version in {name} (looked for {pattern})")

        start, end = match.span(1)
        path.write_text(text[:start] + version + text[end:], encoding="utf-8")
        changes.append(f"{name}: {match.group(1)} -> {version}")

    return changes


def versions(root: Path = ROOT) -> dict[str, str]:
    """
    The version each file that carries one says, by ``path`` (and the line's
    pattern, for a file with two).
    """
    found = {}

    for name, pattern in VERSIONED:
        text = (root / name).read_text(encoding="utf-8")
        match = re.search(pattern, text, re.MULTILINE)
        found[f"{name} {pattern}"] = match.group(1) if match else ""

    return found


def mark_dev(commit: str, root: Path = ROOT, run: Optional[str] = None) -> str:
    """
    Mark the files at *root* as a development build of *commit*: the
    command's ``--version``, and the app, which shows the command's, say
    "0.1.0 (dev, *commit*)". With the workflow's *run* number, the Python
    package's version and the RPM's release become the development
    build's. The changes, as ``path: old -> new``, a line each.
    """
    if not COMMIT.match(commit):
        raise ReleaseError(f"{commit!r} is not a commit: its hash, or the start of it, in lowercase hex")
    if run is not None and not RUN.match(run):
        raise ReleaseError(f"{run!r} is not a run number")

    changes = []

    name, pattern = BUILD_MARK
    path = root / name
    text = path.read_text(encoding="utf-8")

    match = re.search(pattern, text, re.MULTILINE)
    if match is None:
        raise ReleaseError(f"no build mark in {name} (looked for {pattern})")

    mark = f"dev, {commit}"
    start, end = match.span(1)
    path.write_text(text[:start] + mark + text[end:], encoding="utf-8")
    changes.append(f"{name}: {match.group(1)!r} -> {mark!r}")

    if run is None:
        return "\n".join(changes)

    # The Python package: X.Y.Z.devN.
    name, pattern = WHEEL_VERSION
    path = root / name
    text = path.read_text(encoding="utf-8")
    match = re.search(pattern, text, re.MULTILINE)
    if match is None:
        raise ReleaseError(f"no version in {name} (looked for {pattern})")

    wheel = f"{match.group(1)}.dev{run}"
    start, end = match.span(1)
    path.write_text(text[:start] + wheel + text[end:], encoding="utf-8")
    changes.append(f"{name}: {match.group(1)!r} -> {wheel!r}")

    # The RPM: release 0.devN.
    path = root / TAURI_CONF
    config = json.loads(path.read_text(encoding="utf-8"))
    rpm = config.setdefault("bundle", {}).setdefault("linux", {}).setdefault("rpm", {})
    old = rpm.get("release", "1")
    rpm["release"] = f"0.dev{run}"
    path.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    changes.append(f"{TAURI_CONF}: the RPM's release {old!r} -> {rpm['release']!r}")

    return "\n".join(changes)


def dev_deb(
    directory: Path, run: str, runner: Callable[..., subprocess.CompletedProcess] = subprocess.run
) -> list[str]:
    """
    Give each Debian package in *directory* the development build's version,
    its version with ~devRUN after it, which Debian sorts after the last
    development build's and before the release's. Only the control file's
    Version changes, by unpacking and packing it again with dpkg-deb; the
    file keeps its name. The changes, as ``name: old -> new``.
    """
    if not RUN.match(run):
        raise ReleaseError(f"{run!r} is not a run number")

    packages = sorted(directory.glob("*.deb"))
    if not packages:
        raise ReleaseError(f"no .deb in {directory}")

    changes = []
    for package in packages:
        with tempfile.TemporaryDirectory(prefix="dev-deb-") as temporary:
            tree = Path(temporary) / "package"
            runner(["dpkg-deb", "--raw-extract", str(package), str(tree)], check=True)

            control = tree / "DEBIAN" / "control"
            text = control.read_text(encoding="utf-8")
            match = re.search(r"^Version: (\S+)$", text, re.MULTILINE)
            if match is None:
                raise ReleaseError(f"{package.name} has no Version in its control file")

            version = f"{match.group(1)}~dev{run}"
            start, end = match.span(1)
            control.write_text(text[:start] + version + text[end:], encoding="utf-8")

            runner(
                ["dpkg-deb", "--root-owner-group", "--build", str(tree), str(package)], check=True, capture_output=True
            )
            changes.append(f"{package.name}: {match.group(1)} -> {version}")

    return changes


def build_mark(root: Path = ROOT) -> str:
    """
    The development build's mark the files at *root* carry: empty in a
    release, and in the checkout.
    """
    name, pattern = BUILD_MARK
    match = re.search(pattern, (root / name).read_text(encoding="utf-8"), re.MULTILINE)

    if match is None:
        raise ReleaseError(f"no build mark in {name} (looked for {pattern})")

    return match.group(1)


def updater_config(repository: str, key: Path = UPDATER_KEY) -> dict:
    """
    The Tauri configuration a release adds to the app's: the updater, which
    checks the repository's newest release, trusts *key*, and refuses a
    release signed for another version than it says it is. Nothing without
    *key*: that release has no updater.

    The build doesn't sign (no createUpdaterArtifacts): it runs every
    crate's build script, and the signing key is never where they can read
    it. ``sign`` signs the finished installers, in a job of its own.
    """
    if not key.exists():
        return {}

    if not re.match(r"^[\w.-]+/[\w.-]+$", repository):
        raise ReleaseError(f"{repository!r} is not a GitHub repository (OWNER/REPO)")

    return {
        "plugins": {
            "updater": {
                "pubkey": key.read_text(encoding="utf-8").strip(),
                "endpoints": [LATEST.format(repository=repository)],
                "requireSignedVersion": True,
            },
        },
    }


def sign(
    version: str,
    directory: Path,
    environment: Optional[dict] = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> list[str]:
    """
    Sign each installer in *directory* the app's updater can apply (each
    gets its FILE.sig), for *version*, with the Tauri CLI's signer and the
    key in *environment*'s TAURI_SIGNING_PRIVATE_KEY (and its password in
    TAURI_SIGNING_PRIVATE_KEY_PASSWORD); the names signed.

    It runs nothing else: the release workflow gives the key to this step
    alone, in a job that builds nothing.
    """
    check_version(version)
    environment = dict(os.environ if environment is None else environment)

    if not environment.get("TAURI_SIGNING_PRIVATE_KEY"):
        raise ReleaseError("TAURI_SIGNING_PRIVATE_KEY isn't set: the updater's key signs the installers")
    environment.setdefault("TAURI_SIGNING_PRIVATE_KEY_PASSWORD", "")

    installers = sorted(path for path in directory.iterdir() if path.is_file() and _installer(path.name))
    if not installers:
        raise ReleaseError(f"no installer the updater can apply in {directory}")

    for installer in installers:
        signed = runner(
            ["cargo", "tauri", "signer", "sign", "--app-version", version, str(installer)],
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if signed.returncode != 0 or not installer.with_name(f"{installer.name}.sig").exists():
            raise ReleaseError(f"signing {installer.name} failed: {(signed.stderr or signed.stdout).strip()[-500:]}")

    return [installer.name for installer in installers]


def gather(directory: Path) -> list[str]:
    """
    Move every file in *directory*'s folders into *directory* itself, and
    remove the folders; the names of the files moved. The builds' files
    are downloaded in the folders they were built in (``deb/``,
    ``appimage/``, ``dmg/``...), and a release publishes one flat list, so
    two files of one name are refused before anything is moved.
    """
    files = sorted(path for path in directory.rglob("*") if path.is_file())

    seen: dict[str, Path] = {}
    for path in files:
        if path.name in seen:
            raise ReleaseError(f"two files called {path.name}: {seen[path.name]} and {path}")
        seen[path.name] = path

    moved = []
    for path in files:
        if path.parent != directory:
            path.rename(directory / path.name)
            moved.append(path.name)

    # The folders, now empty: in reverse order, a folder's own come first.
    for folder in sorted((path for path in directory.rglob("*") if path.is_dir()), reverse=True):
        folder.rmdir()

    return moved


def _installer(name: str) -> Optional[str]:
    """
    The updater's key for the installer called *name*, if it is one.
    """
    for key, ending in INSTALLERS:
        if name.endswith(ending):
            return key

    return None


def manifest(version: str, repository: str, directory: Path, now: Optional[datetime] = None) -> Optional[dict]:
    """
    latest.json for the signed installers in *directory*: for each, where to
    download it and its signature (its ``.sig`` file). None when nothing in
    *directory* is signed: a release without an updater.

    Every installer the updater knows must be there and signed: the updater
    rejects the whole file when one entry is incomplete.
    """
    check_version(version)

    signed = sorted(path for path in directory.iterdir() if path.name.endswith(".sig"))
    if not signed:
        return None

    platforms = {}
    for signature in signed:
        installer = signature.with_name(signature.name[: -len(".sig")])
        key = _installer(installer.name)

        if key is None:
            continue
        if not installer.exists():
            raise ReleaseError(f"{signature.name} signs {installer.name}, which isn't in {directory}")
        if key in platforms:
            raise ReleaseError(f"two installers for {key}: {platforms[key]['url']} and {installer.name}")

        platforms[key] = {
            "url": DOWNLOAD.format(repository=repository, version=version, name=installer.name),
            "signature": signature.read_text(encoding="utf-8").strip(),
        }

    missing = [key for key, _ in INSTALLERS if key not in platforms]
    if missing:
        raise ReleaseError(f"no signed installer for {', '.join(missing)} in {directory}")

    # An install that doesn't know its installer: the first of its platform.
    for key, _ in INSTALLERS:
        platform = key.rsplit("-", 1)[0]
        platforms.setdefault(platform, platforms[key])

    published = (now or datetime.now(timezone.utc)).replace(microsecond=0)

    return {
        "version": version,
        "notes": PAGE.format(repository=repository, version=version),
        "pub_date": published.isoformat().replace("+00:00", "Z"),
        "platforms": platforms,
    }


def _fill(template: Path, values: dict[str, str]) -> str:
    """
    *template* with its ``{{name}}``s replaced by *values*; a name that
    isn't one of them is refused.
    """
    text = template.read_text(encoding="utf-8")
    for name, value in values.items():
        text = text.replace("{{" + name + "}}", value)

    unknown = re.findall(r"\{\{\s*(\w+)\s*\}\}", text)
    if unknown:
        raise ReleaseError(f"{template.name} names {', '.join(sorted(set(unknown)))}, which a release doesn't have")

    return text


def notes(version: str, repository: str, template: Path = ROOT / "release" / "notes.md") -> str:
    """
    The release's description: *template* with its ``{{name}}``s filled in.
    """
    check_version(version)

    values = {
        "version": version,
        "repository": repository,
        # Image and chart names are lowercase, whatever the owner's name is.
        "owner": repository.split("/")[0].lower(),
    }

    return _fill(template, values)


def dev_notes(
    commit: str,
    run: str,
    chart: str,
    repository: str,
    root: Path = ROOT,
    template: Path = ROOT / "release" / "dev-notes.md",
) -> str:
    """
    The development build's description: *template* with the commit it was
    built from, the version its files carry (the checkout's, at *root*),
    its Python package's (that version's .devRUN), and its chart's version,
    filled in.
    """
    if not COMMIT.match(commit):
        raise ReleaseError(f"{commit!r} is not a commit: its hash, or the start of it, in lowercase hex")
    if not RUN.match(run):
        raise ReleaseError(f"{run!r} is not a run number")

    version = next(iter(versions(root).values()))
    values = {
        "commit": commit,
        "version": version,
        "wheel": f"{version}.dev{run}",
        "chart": chart,
        "repository": repository,
        "owner": repository.split("/")[0].lower(),
    }

    return _fill(template, values)


def checksums(directory: Path) -> str:
    """
    ``SHA256SUMS`` for every file in *directory* (but itself), in the format
    ``sha256sum -c`` reads.
    """
    lines = []

    for path in sorted(directory.iterdir()):
        if path.name == "SHA256SUMS" or not path.is_file():
            continue

        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1 << 20), b""):
                digest.update(block)

        lines.append(f"{digest.hexdigest()}  {path.name}\n")

    return "".join(lines)


def _fetch(url: str, headers: dict) -> tuple[int, dict, bytes]:
    """
    One HTTPS GET: the status, the headers (their names in lower case) and
    the body. An error status is an answer like any other.
    """
    request = urllib.request.Request(url, headers=headers)

    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, {key.lower(): value for key, value in response.headers.items()}, response.read()
    except urllib.error.HTTPError as error:
        return error.code, {key.lower(): value for key, value in error.headers.items()}, error.read()


def pullable(reference: str, fetch: Fetch = _fetch) -> int:
    """
    Whether anyone can pull *reference* (``registry/name:tag``) without a
    token, as a cluster or ``helm install`` does: its manifest, asked for
    as is, then with the anonymous token the registry hands out when it
    asks for one. The status the registry answered with: 200 when it can.

    The token is only asked for at the realm the registry names, over
    HTTPS; nothing of ours is sent anywhere.
    """
    registry, rest = reference.split("/", 1)
    name, tag = rest.rsplit(":", 1)
    url = f"https://{registry}/v2/{name}/manifests/{tag}"
    accept = {"Accept": MANIFESTS}

    status, headers, _ = fetch(url, accept)
    if status != 401:
        return status

    # A registry that hands out tokens says where, for which service and
    # scope (GHCR: its /token, for repository:<name>:pull).
    challenge = headers.get("www-authenticate", "")
    asked = dict(CHALLENGE.findall(challenge))
    realm = asked.get("realm", "")
    if not challenge.lower().startswith("bearer ") or not realm.startswith("https://"):
        return status

    query = urllib.parse.urlencode({key: asked[key] for key in ("service", "scope") if key in asked})
    status, _, body = fetch(f"{realm}?{query}", {})
    if status != 200:
        return status

    answer = json.loads(body)
    token = answer.get("token") or answer.get("access_token") or ""
    status, _, _ = fetch(url, {**accept, "Authorization": f"Bearer {token}"})

    return status


def check_public(prefix: str, tag: str, chart: str, fetch: Fetch = _fetch) -> list[str]:
    """
    Pull each image a build published under *prefix* (``ghcr.io/<owner>/hardcode``)
    at *tag*, and its chart at version *chart*, as anyone would, without a
    token (``pullable``): the references, all of them pulled. Raises naming
    each that can't be, with its status, and what to do.

    GHCR makes a package private as it is first pushed, whatever the
    repository's visibility: a new image, or the chart in a new place,
    can't be pulled by a cluster or ``helm install`` until someone makes it
    public, and the build that pushed it mustn't be published as if it
    could.
    """
    references = [f"{prefix}-{name}:{tag}" for name in IMAGES]
    references.append(f"{prefix.rsplit('/', 1)[0]}/charts/hardcode:{chart}")

    refused = []
    for reference in references:
        status = pullable(reference, fetch)
        if status != 200:
            refused.append(f"{reference} ({status}: {REFUSALS.get(status, 'the registry refused it')})")

    if refused:
        raise ReleaseError(
            f"can't be pulled without a token: {'; '.join(refused)}. A package GHCR made private as it was "
            "first pushed is made public in the organisation's Packages (the package, Package settings, Change "
            "visibility); then run the build again"
        )

    return references


def published_charts(repository: str, fetch: Fetch = _fetch, token: str = "") -> list[tuple[str, str]]:
    """
    The chart of each release of *repository* that is published (not a
    draft), a development build's included: its file's name and where it is
    downloaded from, newest release first. *token*, when given, goes to
    GitHub's API with each request, and nowhere else.
    """
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    charts = []
    page = 1
    while True:
        status, _, body = fetch(RELEASES_API.format(repository=repository, page=page), headers)
        if status != 200:
            raise ReleaseError(f"GitHub's API didn't list {repository}'s releases ({status})")

        releases = json.loads(body)
        if not releases:
            return charts

        for item in releases:
            if item.get("draft"):
                continue
            for asset in item.get("assets") or []:
                if CHART_ASSET.match(asset.get("name", "")):
                    charts.append((asset["name"], asset["browser_download_url"]))

        page += 1


def newest_dev_builds(charts: list[tuple[str, str]], count: int) -> list[tuple[str, str]]:
    """
    *charts* (each a file's name and where it is downloaded from) with only
    the newest *count* development builds' charts, by run number; every
    release's stays. In their order.
    """
    numbers = []
    for name, _ in charts:
        found = DEV_CHART.match(name)
        if found:
            numbers.append(int(found[1]))

    kept = set(sorted(numbers, reverse=True)[:count])

    newest = []
    for name, url in charts:
        found = DEV_CHART.match(name)
        if found is None or int(found[1]) in kept:
            newest.append((name, url))

    return newest


def helm_index(
    repository: str,
    out: Path,
    fetch: Fetch = _fetch,
    token: str = "",
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    chart: Optional[Path] = None,
    site: str = "",
) -> list[str]:
    """
    Write *out*/index.yaml, the Helm repository's index: every published
    release's chart (``published_charts``), each downloaded and indexed by
    ``helm repo index`` at its own release's download address, so that Helm
    reads each chart's own Chart.yaml and records its sha256 as it is. The
    versions indexed, newest first.

    *chart*, when given, is this run's own package, which no release
    carries yet: it is copied into *out*, beside the index, and indexed at
    *site*, the address *out* is served from, so that it can be installed
    before the rest of its release is built. A release that already
    carries a chart of its name keeps it: that one is indexed, once. A
    development build's chart of this run's joins the newest of the other
    development builds' (``newest_dev_builds``), ``DEV_BUILDS_KEPT`` in
    all, as its release retires the others as it is published.

    A development build's chart (X.Y.Z-dev.N) is in it while its build is
    published; Helm installs it only when asked (``--devel``, or its
    version). Downloads carry no token: the releases are public.
    """
    charts = published_charts(repository, fetch, token)

    # This run's chart, unless a release already carries it.
    own: Optional[Path] = None
    if chart is not None:
        if not CHART_ASSET.match(chart.name):
            raise ReleaseError(f"{chart.name} isn't a chart's package (hardcode-X.Y.Z.tgz)")
        if not site:
            raise ReleaseError("a chart of this run's needs the site it is served from (--site)")
        if chart.name not in {name for name, _ in charts}:
            own = chart

    # A development build's chart joins the newest of the others: its
    # release retires the rest as it is published (the dev-release job).
    if own is not None and DEV_CHART.match(own.name):
        charts = newest_dev_builds(charts, DEV_BUILDS_KEPT - 1)

    if not charts and own is None:
        raise ReleaseError(f"no published release of {repository} carries a chart")

    versions = []
    with tempfile.TemporaryDirectory(prefix="helm-index-") as temporary:
        index: Optional[Path] = None

        for number, (name, url) in enumerate(charts):
            status, _, data = fetch(url, {})
            if status != 200:
                raise ReleaseError(f"{url} couldn't be downloaded ({status})")

            # A folder for each release's chart, indexed at that release's
            # download address and merged into the index so far.
            folder = Path(temporary) / str(number)
            folder.mkdir()
            (folder / name).write_bytes(data)

            command = ["helm", "repo", "index", str(folder), "--url", url.rsplit("/", 1)[0]]
            if index is not None:
                command += ["--merge", str(index)]
            try:
                runner(command, check=True, capture_output=True, text=True)
            except subprocess.CalledProcessError as error:
                raise ReleaseError(f"helm couldn't index {name}: {(error.stderr or '').strip()}") from error

            index = folder / "index.yaml"
            versions.append(CHART_ASSET.match(name).group(1))

        # This run's chart last, at the site's address, served beside the
        # index; the newest, so first among the versions.
        if own is not None:
            folder = Path(temporary) / "site"
            folder.mkdir()
            shutil.copyfile(own, folder / own.name)

            command = ["helm", "repo", "index", str(folder), "--url", site.rstrip("/")]
            if index is not None:
                command += ["--merge", str(index)]
            try:
                runner(command, check=True, capture_output=True, text=True)
            except subprocess.CalledProcessError as error:
                raise ReleaseError(f"helm couldn't index {own.name}: {(error.stderr or '').strip()}") from error

            index = folder / "index.yaml"
            versions.insert(0, CHART_ASSET.match(own.name).group(1))

        out.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(index, out / "index.yaml")
        if own is not None:
            shutil.copyfile(own, out / own.name)

    return versions


def main(argv: list[str]) -> int:
    """
    The command line; see the module's docstring.
    """
    parser = argparse.ArgumentParser(prog="release.py", description="The steps of a release that aren't a build.")
    commands = parser.add_subparsers(dest="command", required=True)

    command = commands.add_parser("stamp", help="write VERSION into every file that carries the version")
    command.add_argument("version")

    command = commands.add_parser("dev", help="mark a development build of COMMIT")
    command.add_argument("commit")
    command.add_argument("--run")

    command = commands.add_parser("dev-deb", help="give DIR's .deb packages the development build's version")
    command.add_argument("--run", required=True)
    command.add_argument("directory", type=Path)

    command = commands.add_parser("updater-config", help="the Tauri configuration a release builds the app with")
    command.add_argument("--repository", required=True)
    command.add_argument("out", type=Path)

    command = commands.add_parser("sign", help="sign DIR's installers for the app's updater")
    command.add_argument("--version", required=True)
    command.add_argument("directory", type=Path)

    command = commands.add_parser("gather", help="move the files in DIR's folders into DIR")
    command.add_argument("directory", type=Path)

    command = commands.add_parser("manifest", help="DIR/latest.json, from DIR's signed installers")
    command.add_argument("--version", required=True)
    command.add_argument("--repository", required=True)
    command.add_argument("directory", type=Path)

    command = commands.add_parser("notes", help="the release's description")
    command.add_argument("--version", required=True)
    command.add_argument("--repository", required=True)
    command.add_argument("out", type=Path)

    command = commands.add_parser("dev-notes", help="the development build's description")
    command.add_argument("--commit", required=True)
    command.add_argument("--run", required=True)
    command.add_argument("--chart", required=True)
    command.add_argument("--repository", required=True)
    command.add_argument("out", type=Path)

    command = commands.add_parser("checksums", help="DIR/SHA256SUMS")
    command.add_argument("directory", type=Path)

    command = commands.add_parser("helm-index", help="OUT/index.yaml, the Helm repository's index")
    command.add_argument("--repository", required=True)
    command.add_argument("--chart", type=Path, help="this run's chart, which no release carries yet")
    command.add_argument("--site", default="", help="the address OUT is served from, for --chart")
    command.add_argument("out", type=Path)

    command = commands.add_parser("public", help="pull the build's images and chart without a token")
    command.add_argument("--prefix", required=True)
    command.add_argument("--tag", required=True)
    command.add_argument("--chart", required=True)

    arguments = parser.parse_args(argv)

    try:
        if arguments.command == "stamp":
            for change in stamp(arguments.version):
                print(change)

        elif arguments.command == "dev":
            print(mark_dev(arguments.commit, run=arguments.run))

        elif arguments.command == "dev-deb":
            print("\n".join(dev_deb(arguments.directory, arguments.run)))

        elif arguments.command == "updater-config":
            config = updater_config(arguments.repository)
            arguments.out.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
            print("the updater, checking " + LATEST.format(repository=arguments.repository) if config else "no updater")

        elif arguments.command == "sign":
            signed = sign(arguments.version, arguments.directory)
            print(f"signed {', '.join(signed)}")

        elif arguments.command == "gather":
            moved = gather(arguments.directory)
            print(f"{len(moved)} files moved into {arguments.directory}")

        elif arguments.command == "manifest":
            latest = manifest(arguments.version, arguments.repository, arguments.directory)
            if latest is None:
                print("nothing is signed: no latest.json")
            else:
                (arguments.directory / "latest.json").write_text(json.dumps(latest, indent=2) + "\n", encoding="utf-8")
                print(f"latest.json: {', '.join(sorted(latest['platforms']))}")

        elif arguments.command == "notes":
            arguments.out.write_text(notes(arguments.version, arguments.repository), encoding="utf-8")

        elif arguments.command == "dev-notes":
            text = dev_notes(arguments.commit, arguments.run, arguments.chart, arguments.repository)
            arguments.out.write_text(text, encoding="utf-8")

        elif arguments.command == "checksums":
            (arguments.directory / "SHA256SUMS").write_text(checksums(arguments.directory), encoding="utf-8")

        elif arguments.command == "helm-index":
            token = os.environ.get("GITHUB_TOKEN", "")
            versions = helm_index(
                arguments.repository,
                arguments.out,
                token=token,
                chart=arguments.chart,
                site=arguments.site,
            )
            print(f"index.yaml: {', '.join(versions)}")

        elif arguments.command == "public":
            for reference in check_public(arguments.prefix, arguments.tag, arguments.chart):
                print(f"pulled without a token: {reference}")

    except (ReleaseError, OSError) as error:
        print(f"release.py: {error}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
