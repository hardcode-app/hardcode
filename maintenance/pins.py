#!/usr/bin/env python3
"""
What the repository pins, and how old each pin is: nothing that builds
HardCode is taken until it has been published for a week, the time a
compromised release usually takes to be found and pulled.

    maintenance/pins.py ages BASE
        every pin that differs from the git ref BASE's, and when it was
        published; fails when one is younger than a week, or its age can't
        be told (CI runs it on every pull request)
    maintenance/pins.py vendor [--write] [--message FILE]
        the build image's vendor binaries (kind, kubectl, helm, OSV-Scanner,
        the Tauri CLI) and the VM's cloud image (Ubuntu 26.04's): the newest
        release of each that is a week old, with its publisher's checksums;
        --write puts them in images/build/Dockerfile and images/vm/Dockerfile,
        and --message writes the commit message that proposes them
    maintenance/pins.py locks BASE --message FILE
        what the lock files (Cargo.lock, the images' uv.lock) change against
        the git ref BASE, after the nightly refresh, as the commit message
        that proposes it, with Dependabot's metadata

Beside the vendor binaries, the build image pins the AppImage's tools at
the release tags the Tauri CLI names; they aren't moved here, but aged
like any release. A GitHub release is as old as its newest file: an asset
uploaded again after the release was published counts from then. A
cloud image's build is as old as the later of its serial's date and the
time cloud-images.ubuntu.com's listing gives its folder (when a file was
last added to it).

The actions the workflows use aren't aged here: Dependabot's cooldown holds
them back a week, and each one waits for a person before it is merged.

Standard library only. GITHUB_TOKEN, when set, is used for GitHub's API.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

ROOT = Path(__file__).resolve().parent.parent

# How long a release must have been published before it is taken.
MINIMUM_AGE = timedelta(days=7)

# The files that pin something, by what they pin.
CARGO_LOCK = "app/src-tauri/Cargo.lock"
REQUIREMENTS = ["cli/requirements.txt", "images/build/uv/requirements.txt"]
UV_LOCKS = ["images/admin/uv.lock", "images/build/uv.lock", "images/kvm-plugin/uv.lock"]
IMAGE_FILES = [
    ".github/buildkit/Dockerfile",
    "compose.yaml",
    "helm/hardcode/values.yaml",
    "images/admin/Dockerfile",
    "images/build/Dockerfile",
    "images/docker/Dockerfile",
    "images/gateway/Dockerfile",
    "images/kvm-plugin/Dockerfile",
    "images/squid/Dockerfile",
    "images/vm/Dockerfile",
    "images/vscode/Dockerfile",
]
BUILD_DOCKERFILE = "images/build/Dockerfile"
VM_DOCKERFILE = "images/vm/Dockerfile"
RUST_TOOLCHAIN = "app/src-tauri/rust-toolchain.toml"

CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"
PYPI = "https://pypi.org/simple"

# "image: coredns/coredns:1.15.0@sha256:..." in YAML, "FROM ubuntu:..." in a
# Dockerfile: the reference is the first word after either.
IMAGE_LINE = re.compile(r"^[ \t]*(?:image:|FROM)[ \t]+(\S+)", re.MULTILINE | re.IGNORECASE)

# "pyyaml==6.0.3" in a requirements file, alone on its line or followed by
# " \" and its hashes on the lines after.
REQUIREMENT_LINE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s\\]+)[ \t]*\\?[ \t\r]*$", re.MULTILINE)

# "ARG HELM_VERSION=4.3.0" in the build image's Dockerfile.
ARG_LINE = "ARG {name}={value}"


@dataclass(frozen=True)
class Pin:
    """
    One thing the repository pins: a crate, a Python package, an image, or
    a vendor binary's release.
    """

    kind: str
    name: str
    version: str


@dataclass(frozen=True)
class Vendor:
    """
    A vendor binary the build image downloads: its ARG name in the
    Dockerfile, the GitHub repository it is released from, how its release
    tags are spelt, and where each architecture's checksum comes from.
    """

    arg: str
    repository: str
    tag: str
    checksums: dict[str, str]


# The build image's vendor binaries. A checksum is the release asset's
# digest, which GitHub publishes for it ("asset:NAME"), or a file the
# publisher serves beside the download ("url:URL").
VENDORS = [
    Vendor(
        arg="KIND",
        repository="kubernetes-sigs/kind",
        tag="v{version}",
        checksums={"AMD64": "asset:kind-linux-amd64", "ARM64": "asset:kind-linux-arm64"},
    ),
    Vendor(
        arg="KUBECTL",
        repository="kubernetes/kubernetes",
        tag="v{version}",
        checksums={
            "AMD64": "url:https://dl.k8s.io/release/v{version}/bin/linux/amd64/kubectl.sha256",
            "ARM64": "url:https://dl.k8s.io/release/v{version}/bin/linux/arm64/kubectl.sha256",
        },
    ),
    Vendor(
        arg="HELM",
        repository="helm/helm",
        tag="v{version}",
        checksums={
            "AMD64": "url:https://get.helm.sh/helm-v{version}-linux-amd64.tar.gz.sha256sum",
            "ARM64": "url:https://get.helm.sh/helm-v{version}-linux-arm64.tar.gz.sha256sum",
        },
    ),
    Vendor(
        arg="OSV_SCANNER",
        repository="google/osv-scanner",
        tag="v{version}",
        checksums={"AMD64": "asset:osv-scanner_linux_amd64", "ARM64": "asset:osv-scanner_linux_arm64"},
    ),
    Vendor(
        arg="TAURI_CLI",
        repository="tauri-apps/tauri",
        tag="tauri-cli-v{version}",
        checksums={"AMD64": "asset:cargo-tauri-x86_64-unknown-linux-gnu.tgz"},
    ),
]

# The AppImage's tools, pinned in the build image's Dockerfile at the release
# tags the Tauri CLI names ("ARG APPRUN_TAG=apprun-old"): aged, not moved.
FIXED_RELEASES = {
    "APPRUN": "tauri-apps/binary-releases",
    "LINUXDEPLOY": "tauri-apps/binary-releases",
    "LINUXDEPLOY_PLUGIN_APPIMAGE": "linuxdeploy/linuxdeploy-plugin-appimage",
}


@dataclass(frozen=True)
class CloudImage:
    """
    A cloud image the VM's image bakes in: Ubuntu's, of one release (26.04),
    pinned at one dated build of it (its serial, as "release-20261201") by
    its ARGs in the Dockerfile ("ARG CLOUD_IMAGE_SERIAL=...",
    "ARG CLOUD_IMAGE_SHA256_AMD64=...").
    """

    arg: str
    release: str
    file: str
    architecture: str

    @property
    def listing(self) -> str:
        """
        The page that lists the release's builds, each a folder.
        """
        return f"https://cloud-images.ubuntu.com/releases/{self.release}/"

    def checksums(self, serial: str) -> str:
        """
        The SHA256SUMS of the build *serial*, which Canonical signs
        (SHA256SUMS.gpg, checked as the image is built).
        """
        return f"{self.listing}release-{serial}/SHA256SUMS"


CLOUD_IMAGE = CloudImage(
    arg="CLOUD_IMAGE",
    release="26.04",
    file="ubuntu-26.04-server-cloudimg-amd64.img",
    architecture="AMD64",
)

# A build's folder in the listing ('href="release-20261201/"') and what
# follows it, up to the next link: its time is in there ("2026-12-02 14:33").
CLOUD_RELEASE = re.compile(r'href="release-(\d{8}(?:\.\d+)?)/"(.*?)(?=href=|$)', re.DOTALL)
LISTED_TIME = re.compile(r"(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2})")

Fetch = Callable[[str, dict], bytes]


class PinError(Exception):
    """
    A pin can't be read, aged or moved; the message says which and why.
    """


def fetch_url(url: str, headers: dict) -> bytes:
    """
    The body *url* answers with, asked with *headers* (and GITHUB_TOKEN, for
    GitHub's API).
    """
    headers = {"User-Agent": "hardcode-maintenance (https://github.com/hardcode-app/hardcode)", **headers}

    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"

    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read()
    except (urllib.error.URLError, TimeoutError) as error:
        raise PinError(f"{url}: {error}") from error


# ---------------------------------------------------------------------------
# What is pinned
# ---------------------------------------------------------------------------


def crate_records(text: str) -> dict[Pin, frozenset[str]]:
    """
    The crates.io packages a Cargo.lock holds, each with its checksum.
    """
    records = {}

    for block in text.split("[[package]]")[1:]:
        fields = dict(re.findall(r'^(name|version|source|checksum) = "([^"]*)"$', block, re.MULTILINE))

        if fields.get("source") == CRATES_IO:
            checksum = fields.get("checksum")
            records[Pin("crate", fields["name"], fields["version"])] = frozenset({checksum} if checksum else ())

    return records


def crates(text: str) -> set[Pin]:
    """
    The crates.io packages a Cargo.lock holds.
    """
    return set(crate_records(text))


def requirement_records(text: str) -> dict[Pin, frozenset[str]]:
    """
    The Python packages a requirements file pins with ``==``, each with the
    hashes on the lines after it (none, without them).
    """
    records: dict[Pin, frozenset[str]] = {}
    found = list(REQUIREMENT_LINE.finditer(text))

    for index, match in enumerate(found):
        end = found[index + 1].start() if index + 1 < len(found) else len(text)
        hashes = frozenset(re.findall(r"--hash=(\S+)", text[match.end() : end]))

        pin = Pin("pypi", match.group(1).lower(), match.group(2))
        records[pin] = records.get(pin, frozenset()) | hashes

    return records


def requirements(text: str) -> set[Pin]:
    """
    The Python packages a requirements file pins with ``==``, with their
    hashes or without.
    """
    return set(requirement_records(text))


def uv_lock_records(text: str) -> dict[Pin, frozenset[str]]:
    """
    The PyPI packages a uv.lock holds (not the project itself, nor anything
    from another source), each with its files' hashes: its sdist's and its
    wheels'.
    """
    records = {}

    for package in tomllib.loads(text).get("package", []):
        if package.get("source", {}).get("registry") == PYPI:
            files = [package.get("sdist") or {}, *(package.get("wheels") or [])]
            hashes = frozenset(file["hash"] for file in files if file.get("hash"))
            records[Pin("pypi", package["name"], package["version"])] = hashes

    return records


def uv_lock(text: str) -> set[Pin]:
    """
    The PyPI packages a uv.lock holds: not the project itself, nor anything
    from another source.
    """
    return set(uv_lock_records(text))


def images(text: str) -> set[Pin]:
    """
    The images a Compose file, the chart's values or a Dockerfile names
    with a tag: not ours (hardcode-*), and not one put together from
    variables or build stages.
    """
    pins = set()

    for reference in IMAGE_LINE.findall(text):
        if "$" in reference or reference.startswith("hardcode-"):
            continue

        name, _, version = reference.partition(":")
        if version:
            pins.add(Pin("image", name, version))

    return pins


def _checksums(text: str, arg: str) -> frozenset[str]:
    """
    The checksums the build image's Dockerfile pins for *arg*'s downloads,
    an architecture each ("ARG HELM_SHA256_AMD64=..."), as ``AMD64=...``.
    """
    found = re.findall(rf"^ARG {arg}_SHA256_([A-Z0-9]+)=(\S+)$", text, re.MULTILINE)
    return frozenset(f"{architecture}={checksum}" for architecture, checksum in found)


def vendor_records(text: str) -> dict[Pin, frozenset[str]]:
    """
    The vendor binaries' versions the build image's Dockerfile pins, and
    the AppImage tools' release tags, each with the checksums it pins for
    their downloads.
    """
    records = {}

    for vendor in VENDORS:
        match = re.search(rf"^ARG {vendor.arg}_VERSION=(\S+)$", text, re.MULTILINE)
        if match is None:
            raise PinError(f"{BUILD_DOCKERFILE} has no ARG {vendor.arg}_VERSION")

        pin = Pin("release", vendor.repository, vendor.tag.format(version=match.group(1)))
        records[pin] = _checksums(text, vendor.arg)

    for arg, repository in FIXED_RELEASES.items():
        match = re.search(rf"^ARG {arg}_TAG=(\S+)$", text, re.MULTILINE)
        if match is None:
            raise PinError(f"{BUILD_DOCKERFILE} has no ARG {arg}_TAG")

        records[Pin("release", repository, match.group(1))] = _checksums(text, arg)

    return records


def vendor_pins(text: str) -> set[Pin]:
    """
    The vendor binaries' versions the build image's Dockerfile pins, and
    the AppImage tools' release tags.
    """
    return set(vendor_records(text))


def cloud_image_records(text: str) -> dict[Pin, frozenset[str]]:
    """
    The cloud image the VM's Dockerfile pins: its release's serial, with
    the checksum it pins for the image.
    """
    match = re.search(rf"^ARG {CLOUD_IMAGE.arg}_SERIAL=(\S+)$", text, re.MULTILINE)
    if match is None:
        raise PinError(f"{VM_DOCKERFILE} has no ARG {CLOUD_IMAGE.arg}_SERIAL")

    return {Pin("cloud-image", CLOUD_IMAGE.file, match.group(1)): _checksums(text, CLOUD_IMAGE.arg)}


def rust_toolchain(text: str) -> set[Pin]:
    """
    The Rust release a rust-toolchain.toml names, as rust-lang/rust's GitHub
    release.
    """
    channel = tomllib.loads(text).get("toolchain", {}).get("channel", "")
    if not re.fullmatch(r"\d+\.\d+\.\d+", channel):
        raise PinError(f"{RUST_TOOLCHAIN} names {channel or 'no channel'}, not a Rust release (1.2.3)")

    return {Pin("release", "rust-lang/rust", channel)}


def records_in(read: Callable[[str], Optional[str]]) -> dict[Pin, frozenset[str]]:
    """
    Everything the repository pins, its files read with *read* (a path's
    text, or None when the file isn't there), each with the records of the
    files it pins: their hashes and checksums, from every file that pins it.
    An image's digest is in its version; a Rust release has none.
    """
    found: dict[Pin, frozenset[str]] = {}

    def add(records: dict[Pin, frozenset[str]]) -> None:
        for pin, files in records.items():
            found[pin] = found.get(pin, frozenset()) | files

    lock = read(CARGO_LOCK)
    if lock is not None:
        add(crate_records(lock))

    for name in REQUIREMENTS:
        text = read(name)
        if text is not None:
            add(requirement_records(text))

    for name in UV_LOCKS:
        text = read(name)
        if text is not None:
            add(uv_lock_records(text))

    for name in IMAGE_FILES:
        text = read(name)
        if text is not None:
            add({pin: frozenset() for pin in images(text)})

    dockerfile = read(BUILD_DOCKERFILE)
    if dockerfile is not None:
        add(vendor_records(dockerfile))

    dockerfile = read(VM_DOCKERFILE)
    if dockerfile is not None:
        add(cloud_image_records(dockerfile))

    toolchain = read(RUST_TOOLCHAIN)
    if toolchain is not None:
        add({pin: frozenset() for pin in rust_toolchain(toolchain)})

    return found


def pins_in(read: Callable[[str], Optional[str]]) -> set[Pin]:
    """
    Everything the repository pins, its files read with *read*.
    """
    return set(records_in(read))


def reader_at(ref: str, root: Path = ROOT) -> Callable[[str], Optional[str]]:
    """
    A reader of the files as the git ref *ref* has them.
    """

    def read(name: str) -> Optional[str]:
        shown = subprocess.run(
            ["git", "show", f"{ref}:{name}"],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        return shown.stdout if shown.returncode == 0 else None

    return read


def reader_of(root: Path = ROOT) -> Callable[[str], Optional[str]]:
    """
    A reader of the files as they are in the folder *root*.
    """

    def read(name: str) -> Optional[str]:
        path = root / name
        return path.read_text(encoding="utf-8") if path.exists() else None

    return read


# ---------------------------------------------------------------------------
# When a pin was published
# ---------------------------------------------------------------------------


def _json(fetch: Fetch, url: str, headers: Optional[dict] = None) -> dict:
    """
    *url*'s answer, as JSON.
    """
    try:
        return json.loads(fetch(url, headers or {}))
    except ValueError as error:
        raise PinError(f"{url}: not JSON ({error})") from error


def _when(text: str) -> datetime:
    """
    An ISO 8601 time, as the registries write it ("...Z" included).
    """
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def docker_hub_repository(name: str) -> Optional[str]:
    """
    The Docker Hub repository an image name is pulled from (official images
    are library/NAME), or None for an image from another registry.
    """
    first = name.split("/")[0]
    if "." in first or ":" in first or first == "localhost":
        return None

    return name if "/" in name else f"library/{name}"


def release_published(release: dict) -> datetime:
    """
    How old a GitHub release's files are: when it was published, or when one
    of its assets was last uploaded, if that is later (an asset can be
    replaced long after the release was published).
    """
    times = [_when(release["published_at"])]

    for asset in release.get("assets") or []:
        for key in ("created_at", "updated_at"):
            if asset.get(key):
                times.append(_when(asset[key]))

    return max(times)


def published(pin: Pin, fetch: Fetch) -> datetime:
    """
    When *pin* was published, as its registry says: for a version with
    several files (a PyPI version's, a GitHub release's), when the newest of
    them was.
    """
    if pin.kind == "crate":
        answer = _json(fetch, f"https://crates.io/api/v1/crates/{pin.name}/{pin.version}")
        return _when(answer["version"]["created_at"])

    # A PyPI version is as old as its newest file: a wheel can be uploaded
    # long after the version's first files, and a lock takes the wheel.
    if pin.kind == "pypi":
        answer = _json(fetch, f"https://pypi.org/pypi/{pin.name}/{pin.version}/json")
        uploads = [_when(file["upload_time_iso_8601"]) for file in answer.get("urls") or []]
        if not uploads:
            raise PinError(f"PyPI has no files for {pin.name} {pin.version}")
        return max(uploads)

    if pin.kind == "image":
        return _image_published(pin, fetch)

    if pin.kind == "release":
        answer = _json(fetch, f"https://api.github.com/repos/{pin.name}/releases/tags/{pin.version}")
        return release_published(answer)

    if pin.kind == "cloud-image":
        releases = cloud_image_releases(CLOUD_IMAGE, fetch)
        if pin.version not in releases:
            raise PinError(f"{CLOUD_IMAGE.listing} lists no release-{pin.version}")
        return releases[pin.version]

    raise PinError(f"no registry for a {pin.kind} pin")


def cloud_image_releases(image: CloudImage, fetch: Fetch) -> dict[str, datetime]:
    """
    Each build of *image*'s release the listing has, by serial, with when
    it was published: the later of the time the listing gives its folder
    (UTC, as cloud-images.ubuntu.com writes it) and its serial's own date,
    so that neither a folder's old time nor a serial dated ahead passes off
    a young build as a week old.
    """
    text = fetch(image.listing, {}).decode("utf-8", "replace")
    releases = {}

    for match in CLOUD_RELEASE.finditer(text):
        when = LISTED_TIME.search(match.group(2))
        if when is None:
            continue

        try:
            listed = datetime.fromisoformat(f"{when.group(1)}T{when.group(2)}:00+00:00")
            dated = serial_date(match.group(1))
        except ValueError as error:
            raise PinError(f"{image.listing}: release-{match.group(1)}'s time can't be read ({error})") from error

        releases[match.group(1)] = max(listed, dated)

    if not releases:
        raise PinError(f"{image.listing} lists no release-YYYYMMDD folders with their times")

    return releases


def serial_date(serial: str) -> datetime:
    """
    A cloud image build's serial ("20261201", or "20261201.1") as the date
    it names, at its start, UTC.
    """
    return datetime.strptime(serial[:8], "%Y%m%d").replace(tzinfo=timezone.utc)


def _image_published(pin: Pin, fetch: Fetch) -> datetime:
    """
    When an image's tag was last pushed to Docker Hub. A pinned digest must
    be the one the tag has now: a digest the tag has moved on from can't be
    dated.
    """
    repository = docker_hub_repository(pin.name)
    if repository is None:
        raise PinError(f"{pin.name} isn't on Docker Hub, the only registry its age can be read from")

    tag, _, digest = pin.version.partition("@")
    answer = _json(fetch, f"https://hub.docker.com/v2/repositories/{repository}/tags/{tag}")

    if digest and answer.get("digest") != digest:
        raise PinError(f"{pin.name}:{tag} is {answer.get('digest')} now, not the pinned {digest}: its age can't be told")

    return _when(answer["tag_last_pushed"])


@dataclass
class Aged:
    """
    A pin, and how old it is (or why that can't be told).
    """

    pin: Pin
    published: Optional[datetime]
    problem: str = ""

    def old_enough(self, now: datetime) -> bool:
        """
        Whether it was published at least MINIMUM_AGE before *now*.
        """
        return self.published is not None and now - self.published >= MINIMUM_AGE


def age_all(
    pins: Iterable[Pin],
    fetch: Fetch = fetch_url,
    sleep: Callable[[float], None] = time.sleep,
) -> list[Aged]:
    """
    Each pin with when it was published; one that can't be dated says why.
    crates.io asks for a request a second at most, and gets it.
    """
    aged = []

    for pin in sorted(pins, key=lambda pin: (pin.kind, pin.name, pin.version)):
        if pin.kind == "crate":
            sleep(1)

        try:
            aged.append(Aged(pin, published(pin, fetch)))
        except (PinError, KeyError, ValueError) as error:
            aged.append(Aged(pin, None, str(error) or type(error).__name__))

    return aged


def ages(
    base: str,
    root: Path = ROOT,
    fetch: Fetch = fetch_url,
    now: Optional[datetime] = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """
    Report every pin that differs from *base*'s and how old it is; 1 when
    one is younger than MINIMUM_AGE or can't be dated, else 0.

    A pin differs when its version does, or when the files it pins do (their
    hashes and checksums) for a version *base* pins too: a file added to a
    version, or replaced, since it was published is what the lock or the
    image takes. A change that leaves both alone (a comment, the order of a
    file) dates nothing.
    """
    now = now or datetime.now(timezone.utc)
    current = records_in(reader_of(root))
    before = records_in(reader_at(base, root))
    new = {pin for pin, files in current.items() if before.get(pin) != files}

    if not new:
        print(f"no pin differs from {base}'s")
        return 0

    refused = 0
    for item in age_all(new, fetch, sleep):
        label = f"{item.pin.kind} {item.pin.name} {item.pin.version}"
        if item.pin in before:
            label += " (its files changed)"

        if item.published is None:
            print(f"REFUSED  {label}: {item.problem}")
            refused += 1
        elif not item.old_enough(now):
            days = (now - item.published).days
            print(f"REFUSED  {label}: published {item.published:%Y-%m-%d}, {days} days ago (a week is needed)")
            refused += 1
        else:
            print(f"ok       {label}: published {item.published:%Y-%m-%d}")

    print(f"{len(new)} new pins, {refused} refused")

    return 1 if refused else 0


# ---------------------------------------------------------------------------
# The build image's vendor binaries, and the VM's cloud image
# ---------------------------------------------------------------------------


def _version_tuple(version: str) -> tuple[int, ...]:
    """
    "4.3.0" as (4, 3, 0), for comparing.
    """
    return tuple(int(part) for part in version.split("."))


def update_type(old: str, new: str) -> str:
    """
    Dependabot's word for the step from *old* to *new*.
    """
    old_parts = _version_tuple(old)
    new_parts = _version_tuple(new)

    if old_parts[0] != new_parts[0]:
        return "version-update:semver-major"
    if old_parts[1:2] != new_parts[1:2]:
        return "version-update:semver-minor"

    return "version-update:semver-patch"


def newest_release(vendor: Vendor, fetch: Fetch, now: datetime) -> Optional[dict]:
    """
    The newest release of *vendor* that is published, not a prerelease, at
    least MINIMUM_AGE old (its files too), and tagged as its releases are (a repository
    such as Tauri's releases several things): ``{"version", "published",
    "assets"}``, or None.
    """
    pattern = re.compile("^" + re.escape(vendor.tag).replace(re.escape("{version}"), r"(\d+\.\d+\.\d+)") + "$")
    best = None

    # The newest are first; five pages reach back far enough for any of them.
    for page in range(1, 6):
        url = f"https://api.github.com/repos/{vendor.repository}/releases?per_page=100&page={page}"
        releases = json.loads(fetch(url, {"Accept": "application/vnd.github+json"}))
        if not releases:
            break

        for release in releases:
            match = pattern.match(release.get("tag_name") or "")
            if match is None or release.get("draft") or release.get("prerelease"):
                continue

            when = release_published(release)
            if now - when < MINIMUM_AGE:
                continue

            version = match.group(1)
            if best is None or _version_tuple(version) > _version_tuple(best["version"]):
                best = {"version": version, "published": when, "assets": release.get("assets") or []}

    return best


def checksum(vendor: Vendor, arch: str, release: dict, fetch: Fetch) -> str:
    """
    The publisher's SHA-256 of *vendor*'s download for *arch*, in *release*.
    """
    source = vendor.checksums[arch].format(version=release["version"])
    kind, _, where = source.partition(":")

    if kind == "asset":
        for asset in release["assets"]:
            if asset.get("name") == where:
                digest = asset.get("digest") or ""
                if not digest.startswith("sha256:"):
                    raise PinError(f"GitHub publishes no SHA-256 for {where} in {vendor.repository}")
                return digest[len("sha256:") :]
        raise PinError(f"{vendor.repository} {release['version']} has no asset {where}")

    text = fetch(where, {}).decode("utf-8").split()
    if not text or not re.fullmatch(r"[0-9a-f]{64}", text[0]):
        raise PinError(f"{where} holds no SHA-256")

    return text[0]


def vendor_updates(dockerfile: str, fetch: Fetch, now: datetime) -> list[dict]:
    """
    For each vendor binary with a release newer than the one *dockerfile*
    (the build image's) pins and a week old: ``{"name", "source", "file",
    "old", "new", "published", "values"}``, *values* being the ARGs it
    sets.
    """
    updates = []

    for vendor in VENDORS:
        current = re.search(rf"^ARG {vendor.arg}_VERSION=(\S+)$", dockerfile, re.MULTILINE).group(1)
        release = newest_release(vendor, fetch, now)

        if release is None or _version_tuple(release["version"]) <= _version_tuple(current):
            continue

        values = {f"{vendor.arg}_VERSION": release["version"]}
        for arch in vendor.checksums:
            values[f"{vendor.arg}_SHA256_{arch}"] = checksum(vendor, arch, release, fetch)

        updates.append(
            {
                "name": vendor.arg.lower().replace("_", "-"),
                "source": vendor.repository,
                "file": BUILD_DOCKERFILE,
                "old": current,
                "new": release["version"],
                "published": release["published"],
                "values": values,
            }
        )

    return updates


def cloud_image_checksum(image: CloudImage, serial: str, fetch: Fetch) -> str:
    """
    The SHA-256 of *image* in its build *serial*, from that build's
    SHA256SUMS ("<sha256> *<file>").
    """
    url = image.checksums(serial)

    for line in fetch(url, {}).decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == image.file and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            return parts[0]

    raise PinError(f"{url} has no SHA-256 for {image.file}")


def cloud_image_update(dockerfile: str, fetch: Fetch, now: datetime) -> Optional[dict]:
    """
    The cloud image's newest build that is a week old, when it is newer than
    the one *dockerfile* (the VM image's) pins, as vendor_updates has them;
    None otherwise.
    """
    current = next(iter(cloud_image_records(dockerfile))).version
    releases = cloud_image_releases(CLOUD_IMAGE, fetch)

    old_enough = [serial for serial, when in releases.items() if now - when >= MINIMUM_AGE]
    if not old_enough:
        return None

    newest = max(old_enough, key=_version_tuple)
    if _version_tuple(newest) <= _version_tuple(current):
        return None

    return {
        "name": "ubuntu-cloud-image",
        "source": f"Ubuntu's {CLOUD_IMAGE.release} cloud image ({CLOUD_IMAGE.file})",
        "file": VM_DOCKERFILE,
        "old": current,
        "new": newest,
        "published": releases[newest],
        "values": {
            f"{CLOUD_IMAGE.arg}_SERIAL": newest,
            f"{CLOUD_IMAGE.arg}_SHA256_{CLOUD_IMAGE.architecture}": cloud_image_checksum(CLOUD_IMAGE, newest, fetch),
        },
    }


def apply_updates(dockerfile: str, updates: list[dict]) -> str:
    """
    *dockerfile* with each update's ARGs set: its version and checksums.
    """
    for update in updates:
        for name, value in update["values"].items():
            dockerfile, count = re.subn(
                rf"^ARG {name}=\S+$",
                ARG_LINE.format(name=name, value=value),
                dockerfile,
                flags=re.MULTILINE,
            )
            if count != 1:
                raise PinError(f"{update['file']} has {count} lines ARG {name}=, not one")

    return dockerfile


def commit_message(updates: list[dict]) -> str:
    """
    The commit that proposes *updates*: a Conventional Commits subject, a
    line per binary or image, and the metadata Dependabot writes, which
    maintenance/merge.py reads alike for both. A cloud image's serial is a
    date: merge.py takes a newer one as a newer dated build.
    """
    binaries = [update["name"] for update in updates if update["file"] == BUILD_DOCKERFILE]
    images = [update["name"] for update in updates if update["file"] == VM_DOCKERFILE]

    parts = []
    if binaries:
        parts.append(f"the build image's {', '.join(binaries)}")
    if images:
        parts.append(f"the VM's {', '.join(images)}")
    lines = [f"build(deps): bump {' and '.join(parts)}", ""]

    for update in updates:
        lines.append(
            f"Bumps {update['source']} from {update['old']} to {update['new']}, "
            f"released {update['published']:%Y-%m-%d}; checksums from its publisher."
        )

    lines += ["", "---", "updated-dependencies:"]
    for update in updates:
        lines += [
            f"- dependency-name: {update['name']}",
            f"  dependency-version: {update['new']}",
            f"  update-type: {update_type(update['old'], update['new'])}",
        ]
    lines.append("...")

    return "\n".join(lines) + "\n"


def vendor(
    write: bool,
    message: Optional[Path],
    root: Path = ROOT,
    fetch: Fetch = fetch_url,
    now: Optional[datetime] = None,
) -> int:
    """
    Report the vendor binaries' and the cloud image's newer releases; with
    *write*, put them in their Dockerfiles, and with *message*, write the
    commit message there.
    """
    now = now or datetime.now(timezone.utc)
    dockerfiles = {BUILD_DOCKERFILE: (root / BUILD_DOCKERFILE).read_text(encoding="utf-8")}

    updates = vendor_updates(dockerfiles[BUILD_DOCKERFILE], fetch, now)

    # cloud-images.ubuntu.com not answering, or answering with what can't
    # be read, holds back the cloud image alone: said, and the binaries'
    # updates go on.
    if (root / VM_DOCKERFILE).exists():
        dockerfiles[VM_DOCKERFILE] = (root / VM_DOCKERFILE).read_text(encoding="utf-8")
        try:
            update = cloud_image_update(dockerfiles[VM_DOCKERFILE], fetch, now)
        except PinError as error:
            print(f"the VM's cloud image is left as it is: {error}", file=sys.stderr)
            update = None

        if update is not None:
            updates.append(update)

    if not updates:
        print("every vendor binary and the cloud image are at their newest release that is a week old")
        return 0

    for update in updates:
        print(f"{update['source']}: {update['old']} -> {update['new']} ({update['published']:%Y-%m-%d})")

    if write:
        for name, text in dockerfiles.items():
            changes = [update for update in updates if update["file"] == name]
            if changes:
                (root / name).write_text(apply_updates(text, changes), encoding="utf-8")
    if message is not None:
        message.write_text(commit_message(updates), encoding="utf-8")

    return 0


# ---------------------------------------------------------------------------
# The lock files, refreshed
# ---------------------------------------------------------------------------

# The lock files the nightly refresh moves, and how each is read.
LOCKS = {CARGO_LOCK: crates, **{name: uv_lock for name in UV_LOCKS}}


def _numbers(version: str) -> tuple[int, ...]:
    """
    A version's leading number in each dotted part ("1.0.0rc1" as (1, 0, 0)),
    for telling what kind of step a change is; () when it has none.
    """
    numbers = []
    for part in version.split("."):
        match = re.match(r"\d+", part)
        if match is None:
            break
        numbers.append(int(match.group()))

    return tuple(numbers)


# The update type of a package that goes to an older version, which isn't
# one of Dependabot's: maintenance/merge.py leaves it for a person. A lock
# refresh takes one when the package's version was withdrawn (yanked) and
# its next one isn't a week old yet, and no version ever moves backwards.
DOWNGRADE = "version-downgrade"


def version_update(old: str, new: str) -> str:
    """
    Dependabot's word for a package going from *old* to *new*: a package
    the lock didn't have (*old* empty) counts as a minor update, and a
    version that can't be read as a major one, which waits for a person.
    An older version is ``DOWNGRADE``, which waits for a person too.
    """
    before, after = _numbers(old), _numbers(new)

    if not old:
        return "version-update:semver-minor"
    if before and after and after < before:
        return DOWNGRADE
    if not before or not after or before[0] != after[0]:
        return "version-update:semver-major"
    if before[1:2] != after[1:2]:
        return "version-update:semver-minor"

    return "version-update:semver-patch"


def lock_changes(old: set[Pin], new: set[Pin]) -> list[dict]:
    """
    What changed between two readings of a lock file: for each name whose
    versions differ, ``{"name", "old", "new"}`` in version order, with an
    empty old for a package added and an empty new for one removed (a lock
    can hold two versions of one crate).
    """
    changes = []

    for name in sorted({pin.name for pin in old ^ new}):
        before = sorted((pin.version for pin in old - new if pin.name == name), key=_numbers)
        after = sorted((pin.version for pin in new - old if pin.name == name), key=_numbers)

        for index in range(max(len(before), len(after))):
            changes.append(
                {
                    "name": name,
                    "old": before[index] if index < len(before) else "",
                    "new": after[index] if index < len(after) else "",
                }
            )

    return changes


def locks_message(changed: dict[str, list[dict]]) -> str:
    """
    The commit that proposes the refreshed lock files (*changed*: each
    file's changes): a subject, a line per package, and Dependabot's
    metadata, which maintenance/merge.py reads, for every package added or
    moved.
    """
    count = sum(len(changes) for changes in changed.values())
    lines = [
        f"build(deps): refresh the lock files, {count} packages",
        "",
        "What the lock files pull in, indirect packages included, moved to the",
        "newest version of each published a week ago or earlier (Cargo's",
        "min-publish-age, uv's exclude-newer).",
    ]

    for name, changes in changed.items():
        lines += ["", f"{name}:"]
        for change in changes:
            if not change["old"]:
                lines.append(f"- {change['name']} {change['new']} (added)")
            elif not change["new"]:
                lines.append(f"- {change['name']} {change['old']} (removed)")
            elif version_update(change["old"], change["new"]) == DOWNGRADE:
                lines.append(f"- {change['name']} {change['old']} -> {change['new']} (backwards: waits for a person)")
            else:
                lines.append(f"- {change['name']} {change['old']} -> {change['new']}")

    lines += ["", "---", "updated-dependencies:"]
    for changes in changed.values():
        for change in changes:
            if change["new"]:
                lines += [
                    f"- dependency-name: {change['name']}",
                    f"  dependency-version: {change['new']}",
                    f"  update-type: {version_update(change['old'], change['new'])}",
                ]
    lines.append("...")

    return "\n".join(lines) + "\n"


def locks(base: str, message: Path, root: Path = ROOT) -> int:
    """
    Write the commit message for what the lock files change against the
    git ref *base* to *message*; nothing when they haven't changed.
    """
    before, after = reader_at(base, root), reader_of(root)
    changed = {}

    for name, read in LOCKS.items():
        old, new = before(name), after(name)
        if old is None or new is None or old == new:
            continue

        changes = lock_changes(read(old), read(new))
        if changes:
            changed[name] = changes

    if not changed:
        print("the lock files are as they were")
        return 0

    for name, changes in changed.items():
        print(f"{name}: {len(changes)} packages")

    message.write_text(locks_message(changed), encoding="utf-8")
    return 0


def main(argv: list[str]) -> int:
    """
    The command line; see the module's docstring.
    """
    parser = argparse.ArgumentParser(prog="pins.py", description="What the repository pins, and how old it is.")
    commands = parser.add_subparsers(dest="command", required=True)

    command = commands.add_parser("ages", help="how old every pin that differs from BASE's is")
    command.add_argument("base")

    command = commands.add_parser(
        "vendor",
        help="the build image's vendor binaries' and the VM's cloud image's newest week-old releases",
    )
    command.add_argument("--write", action="store_true")
    command.add_argument("--message", type=Path)

    command = commands.add_parser("locks", help="the refreshed lock files' changes against BASE, as a commit message")
    command.add_argument("base")
    command.add_argument("--message", type=Path, required=True)

    arguments = parser.parse_args(argv)

    try:
        if arguments.command == "ages":
            return ages(arguments.base)
        if arguments.command == "locks":
            return locks(arguments.base, arguments.message)

        return vendor(arguments.write, arguments.message)

    except PinError as error:
        print(f"pins.py: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
