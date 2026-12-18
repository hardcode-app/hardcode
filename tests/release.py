#!/usr/bin/env python3
"""
The steps of a release that aren't a build (release/release.py): the version
written into every file that carries it, a development build's mark, the
updater's configuration, the builds' files gathered into one folder, the
latest.json the app's updater reads (from
installers signed for real, with a throwaway key), the release's and the
development build's descriptions, the checksums, the known vulnerabilities'
section, whether a nightly run builds and when a development build is
published, that nothing is published before its images and chart can be
pulled without a token (against a stand-in for GHCR), the Helm repository's
index (charts packaged and indexed by the real Helm, which reads the index
back as helm repo add does), and what builds a
release: the pinned BuildKit, the actions and secrets each job gets, and the
macOS and Windows builds' toolchains. And the command as a release ships it,
one file frozen with PyInstaller: an applier it starts in the background
outlives it.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import http.server
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

import yaml

import harness
from harness import FIXTURES, ROOT, Suite

REPOSITORY = "Example-Owner/hardcode"

release = harness.release_steps()


def load_scan():
    """
    release/scan.py, as a module (its name is taken by nothing, but loaded
    alike).
    """
    spec = importlib.util.spec_from_file_location("release_scan", ROOT / "release" / "scan.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    return module


scan = load_scan()


def copy_versioned(root: Path) -> None:
    """
    Copy every file that carries the version into *root*, at its own path.
    """
    for name, _ in release.VERSIONED:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)


def check_versions(suite: Suite) -> None:
    found = release.versions()
    suite.check(
        f"every file carries the same version ({', '.join(sorted(set(found.values())))})",
        len(set(found.values())) == 1 and "" not in found.values(),
        "\n".join(f"{key}: {value!r}" for key, value in found.items()),
    )

    with tempfile.TemporaryDirectory(prefix="hc-stamp-") as temporary:
        root = Path(temporary)
        copy_versioned(root)
        before = {name: (root / name).read_text(encoding="utf-8") for name, _ in release.VERSIONED}

        changes = release.stamp("12.34.56-7", root)
        stamped = release.versions(root)
        suite.check(
            "stamp writes the version into every one of them",
            set(stamped.values()) == {"12.34.56-7"} and len(changes) == len(release.VERSIONED),
            "\n".join(changes),
        )

        # Nothing but the version changed: put the old one back, and the
        # files are as they were (Cargo.lock's other packages included).
        old = next(iter(found.values()))
        unchanged = all(
            (root / name).read_text(encoding="utf-8").replace("12.34.56-7", old) == before[name]
            for name, _ in release.VERSIONED
        )
        suite.check("...and nothing else", unchanged)

        config = json.loads((root / "app/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
        suite.check("...and tauri.conf.json is still JSON", config["version"] == "12.34.56-7", str(config)[:200])

    refused = []
    for version in ("1.2", "v1.2.3", "1.2.3-rc.1", "1.2.3 "):
        try:
            release.check_version(version)
        except release.ReleaseError:
            refused.append(version)
    suite.check(
        "a version a release can't carry is refused (MSI wants numbers)",
        len(refused) == 4,
        f"refused {refused}",
    )


def check_dev_mark(suite: Suite) -> None:
    suite.check(
        "the checkout isn't marked as a development build",
        release.build_mark() == "",
        repr(release.build_mark()),
    )

    with tempfile.TemporaryDirectory(prefix="hc-dev-") as temporary:
        root = Path(temporary)
        name, _ = release.BUILD_MARK
        (root / name).parent.mkdir(parents=True)
        shutil.copy2(ROOT / name, root / name)
        before = (root / name).read_text(encoding="utf-8")

        change = release.mark_dev("2c419ae", root)
        after = (root / name).read_text(encoding="utf-8")
        suite.check(
            "dev marks the build with its commit, and changes nothing else",
            release.build_mark(root) == "dev, 2c419ae" and after.replace('"dev, 2c419ae"', '""') == before,
            change,
        )

        # The marked module, loaded: what --version and the app show.
        spec = importlib.util.spec_from_file_location("marked_cli", root / name)
        marked = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(marked)
        suite.check(
            f"...so the command says {marked.version_text()!r}",
            marked.version_text() == f"{marked.__version__} (dev, 2c419ae)",
        )

        refused = []
        for commit in ("2C419AE", "2c419", "2c419ae; true", "", "g2c419ae"):
            try:
                release.mark_dev(commit, root)
            except release.ReleaseError:
                refused.append(commit)
        suite.check("a commit that isn't a hash is refused", len(refused) == 5, f"refused {refused}")

    with tempfile.TemporaryDirectory(prefix="hc-dev-") as temporary:
        root = Path(temporary)
        for name in (release.BUILD_MARK[0], release.WHEEL_VERSION[0], release.TAURI_CONF):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, root / name)
        version = next(iter(release.versions().values()))
        config_before = json.loads((root / release.TAURI_CONF).read_text(encoding="utf-8"))

        release.mark_dev("2c419ae", root, run="12")
        pyproject = (root / release.WHEEL_VERSION[0]).read_text(encoding="utf-8")
        config = json.loads((root / release.TAURI_CONF).read_text(encoding="utf-8"))
        rpm = config["bundle"].pop("linux")
        suite.check(
            "with its run number, the Python package becomes X.Y.Z.devN and the RPM's release 0.devN, "
            "and nothing else in Tauri's configuration changes",
            f'\nversion = "{version}.dev12"\n' in pyproject
            and rpm == {"rpm": {"release": "0.dev12"}}
            and config == config_before,
            f"{rpm}\n{pyproject[:300]}",
        )

        try:
            release.mark_dev("2c419ae", root, run="12; true")
            refused = ""
        except release.ReleaseError as error:
            refused = str(error)
        suite.check("a run number that isn't one is refused", "run number" in refused, refused)

    # PEP 440 orders the Python package's versions so.
    from packaging.version import Version

    suite.check(
        "...which sort after the last development build's and before the release's",
        Version(f"{version}.dev9") < Version(f"{version}.dev12") < Version(version),
    )

    # The Debian package, built for real and given the development version.
    with tempfile.TemporaryDirectory(prefix="hc-dev-deb-") as temporary:
        folder = Path(temporary)
        tree = folder / "tree"
        (tree / "DEBIAN").mkdir(parents=True)
        (tree / "usr" / "bin").mkdir(parents=True)
        (tree / "usr" / "bin" / "hardcode-app").write_text("#!/bin/sh\n", encoding="utf-8")
        (tree / "DEBIAN" / "control").write_text(
            "Package: hard-code\nVersion: 0.1.0\nArchitecture: amd64\n"
            "Maintainer: HardCode <hardcode@example.com>\nDescription: a test\n",
            encoding="utf-8",
        )
        (folder / "bundle").mkdir()
        package = folder / "bundle" / "HardCode_0.1.0_amd64.deb"
        built = harness.run(["dpkg-deb", "--root-owner-group", "--build", tree, package])

        changes = release.dev_deb(folder / "bundle", "12")
        field = harness.run(["dpkg-deb", "--field", package, "Version"])
        contents = harness.run(["dpkg-deb", "--contents", package])

        def before(older: str, newer: str) -> bool:
            return harness.run(["dpkg", "--compare-versions", older, "lt", newer]).ok

        suite.check(
            "dev-deb gives a built .deb the development version, X.Y.Z~devN, under the same name and contents",
            built.ok
            and changes == ["HardCode_0.1.0_amd64.deb: 0.1.0 -> 0.1.0~dev12"]
            and field.text.strip() == "0.1.0~dev12"
            and "root/root" in contents.text
            and "./usr/bin/hardcode-app" in contents.text
            and [path.name for path in (folder / "bundle").iterdir()] == ["HardCode_0.1.0_amd64.deb"],
            f"{changes}\n{field.text}\n{contents.text}",
        )
        suite.check(
            "...which Debian sorts after the last development build's and before the release's",
            before("0.1.0~dev9", "0.1.0~dev12") and before("0.1.0~dev12", "0.1.0"),
        )


def check_updater_config(suite: Suite) -> None:
    with tempfile.TemporaryDirectory(prefix="hc-updater-") as temporary:
        key = Path(temporary) / "updater.pub"

        suite.check(
            "without release/updater.pub, a release has no updater",
            release.updater_config(REPOSITORY, key) == {},
        )

        key.write_text("dW50cnVzdGVkIGNvbW1lbnQ6IG1pbmlzaWduIHB1YmxpYyBrZXk=\n", encoding="utf-8")
        config = release.updater_config(REPOSITORY, key)
        updater = config.get("plugins", {}).get("updater", {})

        suite.check(
            "with it, the updater trusts that key and only the newest release",
            updater.get("pubkey") == key.read_text(encoding="utf-8").strip()
            and updater.get("endpoints") == [f"https://github.com/{REPOSITORY}/releases/latest/download/latest.json"],
            json.dumps(config, indent=2),
        )
        suite.check(
            "...requires each release signed for its own version",
            updater.get("requireSignedVersion") is True,
            json.dumps(config, indent=2),
        )
        suite.check(
            "...and nothing in the build signs: the key goes only to release.py sign",
            "bundle" not in config,
            json.dumps(config, indent=2),
        )
        suite.check(
            "...over HTTPS only (nothing dangerous set)",
            not any(name.startswith("dangerous") for name in updater),
            json.dumps(updater),
        )

        try:
            release.updater_config("not a repository", key)
            suite.check("a repository that isn't OWNER/REPO is refused", False)
        except release.ReleaseError as error:
            suite.check("a repository that isn't OWNER/REPO is refused", True, str(error))

    # The command line: what the release workflow runs.
    with tempfile.TemporaryDirectory(prefix="hc-updater-") as temporary:
        out = Path(temporary) / "tauri.updater.conf.json"
        output = harness.run(
            [sys.executable, ROOT / "release" / "release.py", "updater-config", "--repository", REPOSITORY, out]
        )
        expected = "no updater" if not release.UPDATER_KEY.exists() else "the updater, checking"
        suite.check(
            f"release.py updater-config: {output.text.strip()}",
            output.ok
            and expected in output.text
            and out.exists()
            and isinstance(json.loads(out.read_text(encoding="utf-8")), dict),
            output.text,
        )


def check_gather(suite: Suite) -> None:
    with tempfile.TemporaryDirectory(prefix="hc-gather-") as temporary:
        directory = Path(temporary)

        # As the builds' files are downloaded: each in the folder it was built in.
        arrived = {
            "appimage/HardCode_1.2.3_amd64.AppImage": "a",
            "deb/HardCode_1.2.3_amd64.deb": "b",
            "macos/HardCode_aarch64.app.tar.gz": "c",
            "bundle/nsis/HardCode_1.2.3_x64-setup.exe": "d",
            "hardcode-linux-x64": "e",
        }
        for name, content in arrived.items():
            (directory / name).parent.mkdir(parents=True, exist_ok=True)
            (directory / name).write_text(content, encoding="utf-8")

        output = harness.run([sys.executable, ROOT / "release" / "release.py", "gather", directory])
        left = sorted(path.relative_to(directory).as_posix() for path in directory.rglob("*"))
        suite.check(
            "gather moves every file out of its folder, and removes the folders",
            output.ok
            and left == sorted(Path(name).name for name in arrived)
            and (directory / "HardCode_1.2.3_x64-setup.exe").read_text(encoding="utf-8") == "d",
            output.text + "\n".join(left),
        )

        (directory / "again").mkdir()
        (directory / "again" / "hardcode-linux-x64").write_text("f", encoding="utf-8")
        try:
            release.gather(directory)
            suite.check("two files of one name are refused, before anything moves", False)
        except release.ReleaseError as error:
            suite.check(
                "two files of one name are refused, before anything moves",
                (directory / "again" / "hardcode-linux-x64").exists()
                and (directory / "hardcode-linux-x64").read_text(encoding="utf-8") == "e",
                str(error),
            )


def check_manifest(suite: Suite) -> None:
    version = "2.3.4"

    with tempfile.TemporaryDirectory(prefix="hc-manifest-") as temporary:
        directory = Path(temporary) / "dist"
        directory.mkdir()

        suite.check("nothing signed: no latest.json", release.manifest(version, REPOSITORY, directory) is None)

        # A throwaway key, and an installer of every kind signed with it.
        key = Path(temporary) / "throwaway.key"
        generated = harness.run(["cargo", "tauri", "signer", "generate", "--ci", "--password", "", "--write-keys", key])
        suite.require("a throwaway signing key", generated.ok and key.exists(), generated.text)

        names = [
            f"HardCode_{version}_amd64.AppImage",
            f"HardCode_{version}_amd64.deb",
            f"HardCode-{version}-1.x86_64.rpm",
            "HardCode_aarch64.app.tar.gz",
            f"HardCode_{version}_x64-setup.exe",
            f"HardCode_{version}_x64_en-US.msi",
        ]
        for name in names:
            (directory / name).write_bytes(f"the {name} installer".encode())
        (directory / "hardcode-linux-x64").write_bytes(b"not an installer")

        # The release's own signing step, the key given as the workflow gives it.
        try:
            release.sign(version, directory, {**os.environ, "TAURI_SIGNING_PRIVATE_KEY": ""})
            suite.check("release.py sign refuses to run without the key", False)
        except release.ReleaseError as error:
            suite.check("release.py sign refuses to run without the key", "TAURI_SIGNING_PRIVATE_KEY" in str(error))

        environment = {
            **os.environ,
            "TAURI_SIGNING_PRIVATE_KEY": key.read_text(encoding="utf-8"),
            "TAURI_SIGNING_PRIVATE_KEY_PASSWORD": "",
        }
        try:
            signed = release.sign(version, directory, environment)
        except release.ReleaseError as error:
            suite.abort("release.py sign", str(error))
        suite.check(
            "release.py sign signs every installer, and nothing else",
            sorted(signed) == sorted(names) and not (directory / "hardcode-linux-x64.sig").exists(),
            ", ".join(signed),
        )

        published = datetime(2026, 10, 13, 1, 2, 3, 456, tzinfo=timezone.utc)
        latest = release.manifest(version, REPOSITORY, directory, now=published)
        platforms = latest["platforms"]

        suite.check(
            "latest.json has every installer, and a default for each platform",
            sorted(platforms)
            == sorted([key for key, _ in release.INSTALLERS] + ["linux-x86_64", "darwin-aarch64", "windows-x86_64"]),
            json.dumps(sorted(platforms)),
        )
        suite.check(
            "...the defaults: the AppImage, the app, the -setup.exe",
            platforms["linux-x86_64"] == platforms["linux-x86_64-appimage"]
            and platforms["darwin-aarch64"] == platforms["darwin-aarch64-app"]
            and platforms["windows-x86_64"] == platforms["windows-x86_64-nsis"],
        )
        suite.check(
            "...each downloaded from the release",
            platforms["linux-x86_64-deb"]["url"]
            == f"https://github.com/{REPOSITORY}/releases/download/v{version}/HardCode_{version}_amd64.deb",
            platforms["linux-x86_64-deb"]["url"],
        )
        suite.check(
            "...with its own signature",
            all(
                platforms[key]["signature"] == (directory / f"{name}.sig").read_text(encoding="utf-8").strip()
                for (key, _), name in zip(release.INSTALLERS, names)
            ),
        )

        # The signature is base64 of minisign's text. Its trusted comment,
        # which the signature covers, is tab-separated fields, one of them
        # the version it was signed for.
        decoded = base64.b64decode(platforms["windows-x86_64-msi"]["signature"]).decode()
        trusted = [line for line in decoded.splitlines() if line.startswith("trusted comment: ")]
        fields = trusted[0][len("trusted comment: ") :].split("\t") if trusted else []
        suite.check(
            f"...signed for the release's version (requireSignedVersion has it to check): {version}",
            f"version:{version}" in fields,
            decoded,
        )
        suite.check(
            "...the version, its page as the notes, the time to the second",
            (latest["version"], latest["notes"], latest["pub_date"])
            == (version, f"https://github.com/{REPOSITORY}/releases/tag/v{version}", "2026-10-13T01:02:03Z"),
            json.dumps({key: value for key, value in latest.items() if key != "platforms"}),
        )

        # The updater rejects a latest.json with an incomplete entry, so a
        # missing installer stops the release instead.
        (directory / f"HardCode-{version}-1.x86_64.rpm.sig").unlink()
        try:
            release.manifest(version, REPOSITORY, directory)
            suite.check("an installer without its signature stops the release", False)
        except release.ReleaseError as error:
            suite.check(
                "an installer without its signature stops the release",
                "linux-x86_64-rpm" in str(error),
                str(error),
            )


def check_notes_and_checksums(suite: Suite) -> None:
    text = release.notes("2.3.4", REPOSITORY)
    suite.check(
        "the release's description names its files, images and chart",
        "{{" not in text
        and "hardcode_cli-2.3.4-py3-none-any.whl" in text
        and "oci://ghcr.io/example-owner/charts/hardcode --version 2.3.4" in text,
        text,
    )

    with tempfile.TemporaryDirectory(prefix="hc-notes-") as temporary:
        template = Path(temporary) / "notes.md"
        template.write_text("{{version}} and {{nonsense}}", encoding="utf-8")
        try:
            release.notes("2.3.4", REPOSITORY, template)
            suite.check("a name a release doesn't have is refused", False)
        except release.ReleaseError as error:
            suite.check("a name a release doesn't have is refused", "nonsense" in str(error), str(error))

    version = next(iter(release.versions().values()))
    text = release.dev_notes("2c419ae", "7", f"{version}-dev.7", REPOSITORY)
    suite.check(
        "the development build's description names its commit, files, images and chart",
        "{{" not in text
        and f"`{version} (dev, 2c419ae)`" in text
        and f"hardcode_cli-{version}.dev7-py3-none-any.whl" in text
        and f"oci://ghcr.io/example-owner/charts/hardcode --version {version}-dev.7" in text
        and "ghcr.io/example-owner/hardcode-{vscode,squid,gateway,admin}:sha-2c419ae" in text,
        text,
    )

    with tempfile.TemporaryDirectory(prefix="hc-dev-notes-") as temporary:
        out = Path(temporary) / "notes.md"
        output = harness.run(
            [
                sys.executable,
                ROOT / "release" / "release.py",
                "dev-notes",
                "--commit",
                "2c419ae",
                "--run",
                "7",
                "--chart",
                f"{version}-dev.7",
                "--repository",
                REPOSITORY,
                out,
            ]
        )
        suite.check(
            "release.py dev-notes writes it",
            output.ok and out.exists() and out.read_text(encoding="utf-8") == text,
            output.text,
        )

    with tempfile.TemporaryDirectory(prefix="hc-sums-") as temporary:
        directory = Path(temporary)
        (directory / "a.txt").write_text("a", encoding="utf-8")
        (directory / "b.bin").write_bytes(bytes(range(256)) * 5000)

        output = harness.run([sys.executable, ROOT / "release" / "release.py", "checksums", directory])
        checked = harness.run(["sha256sum", "-c", "SHA256SUMS"], cwd=directory)
        suite.check(
            "SHA256SUMS is what sha256sum -c reads, and holds every file",
            output.ok and checked.ok and checked.text.count(": OK") == 2,
            output.text + checked.text,
        )


def report(*packages: tuple, path: str = "/repo/app/src-tauri/Cargo.lock") -> dict:
    """
    A scanner report (OSV-Scanner's JSON) with a finding per (package,
    version, id, CVSS score, fixed version or None), all found in *path*.
    """
    listed = []
    for name, version, key, score, fixed in packages:
        events = [{"introduced": "0"}] + ([{"fixed": fixed}] if fixed else [])
        listed.append(
            {
                "package": {"name": name, "version": version, "ecosystem": "crates.io"},
                "vulnerabilities": [
                    {
                        "id": key,
                        "summary": f"{name} is broken",
                        "affected": [{"package": {"name": name}, "ranges": [{"events": events}]}],
                    }
                ],
                "groups": [{"ids": [key, f"GHSA-{key}"], "max_severity": score}],
            }
        )

    return {"results": [{"source": {"path": path}, "packages": listed}]}


def check_scan(suite: Suite) -> None:
    with tempfile.TemporaryDirectory(prefix="hc-scan-") as temporary:
        directory = Path(temporary)

        asked = []
        written = scan.databases(directory, lambda url: asked.append(url) or b"zip")
        suite.check(
            "OSV's databases, one per ecosystem, where the scanner reads them offline",
            [path.relative_to(directory).as_posix() for path in written]
            == [f"osv-scalibr/{ecosystem}/all.zip" for ecosystem in scan.ECOSYSTEMS]
            and asked == [scan.DATABASES.format(ecosystem=ecosystem) for ecosystem in scan.ECOSYSTEMS],
            "\n".join(asked),
        )

    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    listed = dict(scan.images("ghcr.io/owner/hardcode", "sha-2c419ae", compose))
    suite.check(
        "the images scanned: ours as this run published them, the Docker sidecar too, and CoreDNS as "
        "compose.yaml pins it",
        listed["squid"] == "ghcr.io/owner/hardcode-squid:sha-2c419ae"
        and listed["docker"] == "ghcr.io/owner/hardcode-docker:sha-2c419ae"
        and set(listed) == {"squid", "gateway", "admin", "docker", "coredns"}
        and listed["coredns"].startswith("coredns/coredns:"),
        str(listed),
    )

    suite.check(
        "references as skopeo takes them: with their registry, by digest alone when pinned by one",
        scan.qualified("coredns/coredns:1.15.0@sha256:abc") == "docker.io/coredns/coredns@sha256:abc"
        and scan.qualified("docker:29.9.2-dind-rootless@sha256:def") == "docker.io/library/docker@sha256:def"
        and scan.qualified("ghcr.io/owner/hardcode-squid:sha-2c419ae") == "ghcr.io/owner/hardcode-squid:sha-2c419ae"
        and scan.qualified("localhost:5000/thing:1") == "localhost:5000/thing:1",
    )

    with tempfile.TemporaryDirectory(prefix="hc-scan-") as temporary:
        directory = Path(temporary) / "images"
        commands = []

        def skopeo(command, **options):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")

        saved = scan.save(
            [("squid", "ghcr.io/owner/hardcode-squid:sha-2c419ae"), ("coredns", "coredns/coredns:1.15.0@sha256:abc")],
            directory,
            "linux/arm64",
            "someone:token",
            skopeo,
        )
        suite.check(
            "each image is copied from its registry, one platform, into a Docker archive the scanner reads",
            [path.name for path in saved] == ["squid.tar", "coredns.tar"]
            and commands[0][:7] == ["skopeo", "copy", "--quiet", "--override-os", "linux", "--override-arch", "arm64"]
            and commands[1][-2:]
            == [
                "docker://docker.io/coredns/coredns@sha256:abc",
                f"docker-archive:{directory}/coredns.tar:scan/coredns:latest",
            ],
            "\n".join(" ".join(command) for command in commands),
        )
        suite.check(
            "...the read-only token given to ghcr.io's, and to nothing else",
            "--src-creds" in commands[0] and "--src-creds" not in commands[1],
            "\n".join(" ".join(command) for command in commands),
        )

    # The lock files' report: the app's crates, and a Python package in the
    # admin's lock.
    source = report(
        ("zip", "4.6.1", "RUSTSEC-1", "10.0", "9.0.0"),
        ("zip", "4.6.1", "RUSTSEC-4", "9.1", "9.0.5"),
        ("glib", "0.18.5", "RUSTSEC-2", "6.9", "0.20.0"),
        ("zvariant", "5.15.0", "RUSTSEC-3", "", None),
    )
    source["results"] += report(
        ("werkzeug", "3.1.9", "PYSEC-1", "7.5", "3.1.10"),
        path="/repo/images/admin/uv.lock",
    )["results"]

    reports = {
        "source": source,
        "squid": report(("openssl", "3.5.0", "UBUNTU-1", "7.5", "3.5.1")),
        "docker": report(
            # The same module in two binaries: one issue.
            ("github.com/moby/go-archive", "0.2.0", "GO-1", "7.5", "0.3.0"),
            ("github.com/moby/go-archive", "0.2.0", "GO-1", "7.5", "0.3.0"),
            # A binary whose version the scanner can't read, and a "fix"
            # older than what is installed: neither is counted.
            ("github.com/moby/moby/v2", "(devel)", "GO-2", "8.8", "2.0.0"),
            ("github.com/coredns/coredns", "0.0.0-20261021021732-a6fde3fe339c", "GO-3", "7.5", "1.14.3"),
            ("glib", "2.88.1-r1", "ALPINE-1", "7.8", "2.66.6-r0"),
        ),
    }
    text, details = scan.summary(reports, "OSV-Scanner 9.9.9", datetime(2026, 11, 1, tzinfo=timezone.utc))
    suite.check(
        "the description's section counts each issue once, by severity, for each thing scanned",
        "| The app's crates, and the Python packages the command, the admin and the build use | 2 | 1 | 1 | 0 | 1 | 0 |"
        in text
        and "| The proxy and allowlist renderer (hardcode-squid) | 0 | 1 | 0 | 0 | 0 | 0 |" in text
        and "OSV-Scanner 9.9.9 against OSV's databases of 2026-11-01" in text,
        text,
    )
    suite.check(
        "...not counting a binary whose version can't be read, nor a fix older than what is installed",
        "| The Docker sidecar (hardcode-docker) | 0 | 1 | 0 | 0 | 0 | 3 |" in text,
        text,
    )
    fixed = [line for line in text.splitlines() if line.startswith("- ")]
    suite.check(
        "...and the critical and high a newer version fixes, a line for each package, the most severe first, "
        "each named for its image or its lock",
        fixed
        == [
            "- zip 4.6.1 → 9.0.5, in the app's crates: 2 critical",
            "- github.com/moby/go-archive 0.2.0 → 0.3.0, in the Docker sidecar: 1 high",
            "- openssl 3.5.0 → 3.5.1, in the proxy: 1 high",
            "- werkzeug 3.1.9 → 3.1.10, in the admin's Python packages: 1 high",
        ]
        and [entry["scanned"] for entry in details] == ["source", "squid", "docker"]
        and len(details[2]["findings"]) == 4,
        text,
    )

    with tempfile.TemporaryDirectory(prefix="hc-scan-") as temporary:
        directory = Path(temporary)
        for name, content in reports.items():
            (directory / f"{name}.json").write_text(json.dumps(content), encoding="utf-8")

        out = directory / "vulnerabilities.md"
        output = harness.run(
            [
                sys.executable,
                ROOT / "release" / "scan.py",
                "summary",
                directory,
                "--scanner",
                "OSV-Scanner 9.9.9",
                "--out",
                out,
            ]
        )
        suite.check(
            "release/scan.py summary writes the section and vulnerabilities.json",
            output.ok
            and out.read_text(encoding="utf-8").startswith("## Known vulnerabilities")
            and len(json.loads((directory / "vulnerabilities.json").read_text(encoding="utf-8"))) == 3,
            output.text,
        )


def workflow(name: str) -> dict:
    """
    .github/workflows/NAME, as YAML: its "on" key under "on" (YAML 1.1,
    which PyYAML reads, takes it for true).
    """
    loaded = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))
    if True in loaded:
        loaded["on"] = loaded.pop(True)

    return loaded


def step(job: dict, name: str) -> dict:
    """
    The step of *job* called *name*.
    """
    return next(item for item in job["steps"] if item.get("name") == name)


def run_with_gh(script: str, variables: dict) -> tuple[subprocess.CompletedProcess, list[str]]:
    """
    A workflow step's script, run as GitHub runs a bash step, in a folder of
    its own, with tests/fixtures/fake_gh.py answering for gh: what it did,
    and the gh calls it made.
    """
    with tempfile.TemporaryDirectory(prefix="hc-step-") as temporary:
        folder = Path(temporary)
        (folder / "bin").mkdir()
        (folder / "bin" / "gh").symlink_to(ROOT / "tests" / "fixtures" / "fake_gh.py")
        log = folder / "gh.log"
        log.write_text("", encoding="utf-8")

        environment = {
            **os.environ,
            "PATH": f"{folder / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "owner/hardcode",
            "GITHUB_OUTPUT": str(folder / "output"),
            "FAKE_GH_LOG": str(log),
            **variables,
        }
        done = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
            cwd=folder,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        output = (folder / "output").read_text(encoding="utf-8") if (folder / "output").exists() else ""
        calls = log.read_text(encoding="utf-8").splitlines()

    return subprocess.CompletedProcess(done.args, done.returncode, output, done.stderr), calls


def check_nightly(suite: Suite) -> None:
    definition = workflow("release.yml")
    jobs = definition["jobs"]

    # Every job but the check waits on the version job, which waits on the
    # check: skipping the version job skips the build.
    not_waiting = []
    for name, job in jobs.items():
        needs = job.get("needs", [])
        needs = [needs] if isinstance(needs, str) else needs
        if name not in ("changed", "version") and "version" not in needs:
            not_waiting.append(name)

    suite.check(
        "a nightly run is scheduled; every job waits on the version job, which waits on the check",
        len(definition["on"]["schedule"]) == 1
        and jobs["version"]["needs"] == "changed"
        and jobs["version"]["if"] == "needs.changed.outputs.build == 'true'"
        and not not_waiting,
        f"not waiting on the version job: {not_waiting}",
    )

    # The check's own script, against the stand-in for gh.
    script = jobs["changed"]["steps"][0]["run"]
    head = "a" * 40

    def decided(event: str, dev_commit: str) -> str:
        variables = {
            "GITHUB_EVENT_NAME": event,
            "GITHUB_SHA": head,
            "FAKE_RELEASE_LIST": "dev-7" if dev_commit else "",
            "FAKE_DEV_COMMIT": dev_commit,
        }
        done, _ = run_with_gh(script, variables)
        return done.stdout.strip() if done.returncode == 0 else done.stderr

    # Several development builds are kept: the last is the highest run
    # number, in whatever order GitHub lists them.
    several = {
        "GITHUB_EVENT_NAME": "schedule",
        "GITHUB_SHA": head,
        "FAKE_RELEASE_LIST": "dev-9\ndev-12\ndev-10\ndev-11\ndev-8",
        "FAKE_DEV_COMMIT": head,
    }
    _, several_calls = run_with_gh(script, several)
    asked = [call for call in several_calls if "/git/ref/tags/" in call]
    suite.check(
        "...the last development build being the one with the highest run number",
        len(asked) == 1 and "/git/ref/tags/dev-12 " in asked[0] + " ",
        str(several_calls),
    )

    decisions = {
        "nightly, main unchanged": decided("schedule", head),
        "nightly, main moved": decided("schedule", "b" * 40),
        "nightly, no development build": decided("schedule", ""),
        "by hand, main unchanged": decided("workflow_dispatch", head),
        "a tag": decided("push", head),
    }
    suite.check(
        "...which skips a nightly run while main is the last development build's commit, and builds otherwise",
        decisions
        == {
            "nightly, main unchanged": "build=false",
            "nightly, main moved": "build=true",
            "nightly, no development build": "build=true",
            "by hand, main unchanged": "build=true",
            "a tag": "build=true",
        },
        str(decisions),
    )

    # The development build's publishing, against the stand-in for gh.
    current = step(jobs["dev-release"], "Still main's newest")["run"]
    publishing = step(jobs["dev-release"], "Publish, then retire all but the newest development builds")
    publish = publishing["run"]
    variables = {"GITHUB_SHA": head, "COMMIT": head[:7], "CHART": "0.1.0-dev.9"}

    moved, moved_calls = run_with_gh(current, {**variables, "FAKE_MAIN_COMMIT": "b" * 40})
    still, _ = run_with_gh(current, {**variables, "FAKE_MAIN_COMMIT": head})
    suite.check(
        "a development build is published only while main is its commit; otherwise the last one stays",
        moved.returncode == 0
        and moved.stdout.strip() == "publish=false"
        and not any(call.startswith("release ") for call in moved_calls)
        and still.stdout.strip() == "publish=true",
        f"main moved: {moved.stdout} {moved_calls}\nmain current: {still.stdout}",
    )

    suite.check(
        "the development builds kept are as many as the Helm repository's index keeps",
        str(publishing["env"]["KEEP"]) == str(release.DEV_BUILDS_KEPT) and release.DEV_BUILDS_KEPT == 5,
        f"KEEP {publishing['env']['KEEP']}, DEV_BUILDS_KEPT {release.DEV_BUILDS_KEPT}",
    )

    # Seven listed, in no order: the five with the highest run numbers stay,
    # this one among them.
    listed = "dev-9\ndev-3\ndev-12\ndev-8\ndev-11\ndev-7\ndev-10"
    environment = {**variables, "TAG": "dev-12", "KEEP": str(release.DEV_BUILDS_KEPT), "FAKE_RELEASE_LIST": listed}
    published, calls = run_with_gh(publish, environment)
    releases = [call for call in calls if call.startswith(("release create", "release delete"))]
    suite.check(
        "...under a tag of its own, dev-<run>, before all but the newest five are retired, by run number",
        published.returncode == 0
        and releases[0].startswith("release create dev-12 ")
        and sorted(call.split()[2] for call in releases[1:]) == ["dev-3", "dev-7"]
        and all(call.startswith("release delete") and "--cleanup-tag" in call for call in releases[1:]),
        "\n".join(calls) + published.stderr,
    )

    # Fewer than that: none goes. And this one never does, even unlisted.
    few = {**environment, "FAKE_RELEASE_LIST": "dev-11\ndev-10"}
    _, few_calls = run_with_gh(publish, few)
    crowded = {**environment, "TAG": "dev-4", "FAKE_RELEASE_LIST": listed}
    _, crowded_calls = run_with_gh(publish, crowded)
    suite.check(
        "...none while fewer are published, and never the build being published",
        not any(call.startswith("release delete") for call in few_calls)
        and not any(call.startswith("release delete dev-4 ") for call in crowded_calls),
        "\n".join(few_calls + crowded_calls),
    )


class FakeRegistry:
    """
    A stand-in for GHCR, answering ``release.pullable``'s requests as GHCR
    does: a manifest asked for without a token is refused with where to get
    one; the token is handed out for a public package, refused (401) for a
    private one and (403) for one that doesn't exist; and a public package's
    manifest is there (200) for its tags, not (404) for others. Every
    request is kept, with its headers.
    """

    def __init__(self, public: dict, private: tuple = (), realm: str = "https://registry.test/token"):
        self.public = public  # name -> its tags
        self.private = set(private)
        self.realm = realm
        self.requests: list[tuple[str, dict]] = []

    def __call__(self, url: str, headers: dict) -> tuple[int, dict, bytes]:
        self.requests.append((url, dict(headers)))

        if url.startswith(self.realm):
            scope = re.search(r"scope=repository%3A(.+)%3Apull", url).group(1).replace("%2F", "/")
            if scope in self.private:
                return 401, {}, b'{"errors": [{"code": "UNAUTHORIZED"}]}'
            if scope not in self.public:
                return 403, {}, b'{"errors": [{"code": "DENIED"}]}'
            return 200, {}, json.dumps({"token": f"anonymous-{scope}"}).encode()

        name, tag = re.match(r"https://registry\.test/v2/(.+)/manifests/(.+)$", url).groups()
        if headers.get("Authorization") != f"Bearer anonymous-{name}":
            challenge = f'Bearer realm="{self.realm}",service="registry.test",scope="repository:{name}:pull"'
            return 401, {"www-authenticate": challenge}, b""

        return (200 if tag in self.public[name] else 404), {}, b"{}"


def check_public(suite: Suite) -> None:
    prefix = "registry.test/owner/hardcode"
    images = [f"owner/hardcode-{name}" for name in release.IMAGES]
    everything = {name: ["sha-2c419ae"] for name in images}
    everything["owner/charts/hardcode"] = ["1.2.3-dev.7"]

    registry = FakeRegistry(everything)
    pulled = release.check_public(prefix, "sha-2c419ae", "1.2.3-dev.7", registry)
    suite.check(
        "every image and the chart, pulled without a token",
        pulled
        == [f"registry.test/{name}:sha-2c419ae" for name in images]
        + ["registry.test/owner/charts/hardcode:1.2.3-dev.7"],
        str(pulled),
    )
    manifests = [headers for url, headers in registry.requests if "/manifests/" in url]
    tokens = [url for url, _ in registry.requests if "/manifests/" not in url]
    suite.check(
        "each manifest is asked for as is, then with the anonymous token, fetched where the registry said",
        manifests[0] == {"Accept": release.MANIFESTS}
        and sum("Authorization" in headers for headers in manifests) == 6
        and len(tokens) == 6
        and all(url.startswith("https://registry.test/token?service=registry.test&scope=") for url in tokens),
        "\n".join(url for url, _ in registry.requests),
    )

    # A new image GHCR made private as it was first pushed, a chart that
    # wasn't pushed, and a tag an image doesn't have: each named, and why.
    newly = dict(everything)
    newly["owner/charts/hardcode"] = ["1.2.2-dev.6"]
    try:
        release.check_public(
            prefix, "sha-2c419ae", "1.2.3-dev.7", FakeRegistry(newly, private={"owner/hardcode-docker"})
        )
        suite.check("a private image or a chart not there stops the build", False)
    except release.ReleaseError as error:
        message = str(error)
        suite.check(
            "a private image or a chart not there stops the build, each named with why",
            "registry.test/owner/hardcode-docker:sha-2c419ae (401: private)" in message
            and "registry.test/owner/charts/hardcode:1.2.3-dev.7 (404: no such tag)" in message
            and "hardcode-vscode" not in message
            and "Change visibility" in message,
            message,
        )

    missing = {name: tags for name, tags in everything.items() if name != "owner/hardcode-admin"}
    try:
        release.check_public(prefix, "sha-2c419ae", "1.2.3-dev.7", FakeRegistry(missing))
        suite.check("an image never pushed stops it too", False)
    except release.ReleaseError as error:
        suite.check(
            "an image never pushed stops it too",
            "hardcode-admin:sha-2c419ae (403: private, or no such package)" in str(error),
            str(error),
        )

    # A realm that isn't HTTPS gets nothing: the refusal is the answer.
    plain = FakeRegistry(everything, realm="http://registry.test/token")
    suite.check(
        "no token is asked for anywhere but over HTTPS",
        release.pullable("registry.test/owner/hardcode-squid:sha-2c419ae", plain) == 401
        and not any(url.startswith("http://") for url, _ in plain.requests),
        "\n".join(url for url, _ in plain.requests),
    )

    # The workflow: what it pushes is what is checked, and nothing is
    # published before the check passes.
    jobs = workflow("release.yml")["jobs"]
    pushed = [item["name"] for item in jobs["images"]["strategy"]["matrix"]["image"]]
    public = jobs["public"]
    run = step(public, "Pull each image and the chart without a token")["run"]
    suite.check(
        "the images the workflow pushes are the ones checked",
        pushed == list(release.IMAGES),
        f"pushed {pushed}, checked {list(release.IMAGES)}",
    )
    suite.check(
        "the check runs after the images and the chart are pushed, whenever they are",
        set(public["needs"]) == {"version", "images", "chart"}
        and public["if"] == "needs.version.outputs.image-tag != ''"
        and "release/release.py public" in run
        and public["permissions"] == {"contents": "read"},
        str(public),
    )
    suite.check(
        "neither a release nor a development build is published before it passes",
        "public" in jobs["release"]["needs"] and "public" in jobs["dev-release"]["needs"],
    )


def package_chart(folder: Path, version: str) -> bytes:
    """
    The chart, packaged by Helm at *version* (its appVersion too, as the
    release workflow packages it): the .tgz's bytes.
    """
    built = harness.run(
        [
            "helm",
            "package",
            ROOT / "helm" / "hardcode",
            "--version",
            version,
            "--app-version",
            version,
            "--destination",
            folder,
        ]
    )
    if not built.ok:
        raise RuntimeError(built.text)

    return (folder / f"hardcode-{version}.tgz").read_bytes()


def helm_reads(out: Path, scratch: Path) -> list[str]:
    """
    What Helm makes of the index in *out*, served over HTTP as GitHub Pages
    serves it: the versions ``helm search repo`` lists, development builds
    included, after ``helm repo add``, in a Helm home of its own.
    """
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(out))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    environment = {
        **os.environ,
        "HELM_CONFIG_HOME": str(scratch / "config"),
        "HELM_CACHE_HOME": str(scratch / "cache"),
        "HELM_DATA_HOME": str(scratch / "data"),
        "NO_PROXY": "127.0.0.1",
        "no_proxy": "127.0.0.1",
    }
    try:
        address = f"http://127.0.0.1:{server.server_address[1]}"
        added = harness.run(["helm", "repo", "add", "hardcode-test", address], env=environment)
        if not added.ok:
            return [added.text]

        found = harness.run(
            ["helm", "search", "repo", "hardcode-test/hardcode", "--devel", "--versions", "-o", "json"],
            env=environment,
        )
        return sorted(item["version"] for item in json.loads(found.text)) if found.ok else [found.text]
    finally:
        server.shutdown()


def check_helm_index(suite: Suite) -> None:
    with tempfile.TemporaryDirectory(prefix="hc-helm-index-") as temporary:
        scratch = Path(temporary)
        charts = {version: package_chart(scratch, version) for version in ("1.2.3", "1.2.4-dev.7", "1.2.2")}
        download = "https://github.com/Example-Owner/hardcode/releases/download"

        # Releases as GitHub's API lists them: the development build, a
        # release, a draft (left out), and a release with no chart.
        releases = [
            {"tag_name": "dev-7", "draft": False, "prerelease": True, "assets": [
                {"name": "hardcode-1.2.4-dev.7.tgz", "browser_download_url": f"{download}/dev-7/hardcode-1.2.4-dev.7.tgz"},
                {"name": "SHA256SUMS", "browser_download_url": f"{download}/dev-7/SHA256SUMS"},
            ]},
            {"tag_name": "v1.2.3", "draft": False, "prerelease": False, "assets": [
                {"name": "hardcode-1.2.3.tgz", "browser_download_url": f"{download}/v1.2.3/hardcode-1.2.3.tgz"},
            ]},
            {"tag_name": "v1.2.2", "draft": True, "prerelease": False, "assets": [
                {"name": "hardcode-1.2.2.tgz", "browser_download_url": f"{download}/v1.2.2/hardcode-1.2.2.tgz"},
            ]},
            {"tag_name": "v1.0.0", "draft": False, "prerelease": False, "assets": []},
        ]  # fmt: skip
        requests: list[tuple[str, dict]] = []

        def fetch(url: str, headers: dict) -> tuple[int, dict, bytes]:
            requests.append((url, dict(headers)))
            if url.startswith("https://api.github.com/repos/Example-Owner/hardcode/releases?"):
                page = int(re.search(r"page=(\d+)$", url).group(1))
                return 200, {}, json.dumps(releases if page == 1 else []).encode()
            name = url.rsplit("/", 1)[1]
            version = release.CHART_ASSET.match(name).group(1)
            return 200, {}, charts[version]

        out = scratch / "pages"
        indexed = release.helm_index(REPOSITORY, out, fetch, token="t0ken")
        index = yaml.safe_load((out / "index.yaml").read_text(encoding="utf-8"))
        entries = {entry["version"]: entry for entry in index["entries"]["hardcode"]}

        suite.check(
            "the index has every published release's chart and the development build's, not a draft's",
            indexed == ["1.2.4-dev.7", "1.2.3"] and sorted(entries) == ["1.2.3", "1.2.4-dev.7"],
            f"indexed {indexed}, entries {sorted(entries)}",
        )
        suite.check(
            "each where its own release keeps it, with its sha256 as published",
            entries["1.2.3"]["urls"] == [f"{download}/v1.2.3/hardcode-1.2.3.tgz"]
            and entries["1.2.4-dev.7"]["urls"] == [f"{download}/dev-7/hardcode-1.2.4-dev.7.tgz"]
            and all(entries[version]["digest"] == hashlib.sha256(charts[version]).hexdigest() for version in entries),
            json.dumps(entries, default=str)[:600],
        )
        suite.check(
            "the token goes to GitHub's API alone",
            all(("Authorization" in headers) == url.startswith("https://api.github.com/") for url, headers in requests)
            and any(headers.get("Authorization") == "Bearer t0ken" for _, headers in requests),
            "\n".join(f"{url} {sorted(headers)}" for url, headers in requests),
        )
        read = helm_reads(out, scratch / "helm")
        suite.check(
            "Helm reads it as helm repo add does, the development build with --devel",
            read == ["1.2.3", "1.2.4-dev.7"],
            str(read),
        )

        # This run's chart, which no release carries yet: indexed first, at
        # the site's address, and served beside the index; a development
        # build's beside the other development builds kept.
        site = "https://example-owner.github.io/hardcode"
        built = scratch / "built"
        built.mkdir()
        charts["1.2.5-dev.8"] = package_chart(built, "1.2.5-dev.8")
        charts["1.2.6"] = package_chart(built, "1.2.6")

        early = scratch / "pages-early"
        indexed = release.helm_index(REPOSITORY, early, fetch, chart=built / "hardcode-1.2.5-dev.8.tgz", site=site)
        index = yaml.safe_load((early / "index.yaml").read_text(encoding="utf-8"))
        entries = {entry["version"]: entry for entry in index["entries"]["hardcode"]}
        suite.check(
            "this run's chart, which no release carries yet, is indexed first, at the site's address, beside the index",
            indexed == ["1.2.5-dev.8", "1.2.4-dev.7", "1.2.3"]
            and entries["1.2.5-dev.8"]["urls"] == [f"{site}/hardcode-1.2.5-dev.8.tgz"]
            and entries["1.2.5-dev.8"]["digest"] == hashlib.sha256(charts["1.2.5-dev.8"]).hexdigest()
            and (early / "hardcode-1.2.5-dev.8.tgz").read_bytes() == charts["1.2.5-dev.8"],
            f"indexed {indexed}; {json.dumps(entries.get('1.2.5-dev.8'), default=str)[:300]}",
        )
        suite.check(
            "...a development build's beside the development build before it, where its release keeps it",
            sorted(entries) == ["1.2.3", "1.2.4-dev.7", "1.2.5-dev.8"]
            and entries["1.2.3"]["urls"] == [f"{download}/v1.2.3/hardcode-1.2.3.tgz"]
            and entries["1.2.4-dev.7"]["urls"] == [f"{download}/dev-7/hardcode-1.2.4-dev.7.tgz"],
            str(sorted(entries)),
        )
        read = helm_reads(early, scratch / "helm-early")
        suite.check(
            "...and Helm reads it as helm repo add does",
            read == ["1.2.3", "1.2.4-dev.7", "1.2.5-dev.8"],
            str(read),
        )

        # Six development builds published before this one, newest first as
        # GitHub lists them: this run's and the newest four of them stay,
        # the five releases the dev-release job keeps, by run number.
        older = [f"1.2.4-dev.{number}" for number in (7, 6, 5, 4, 3, 2)]
        for version in older:
            charts.setdefault(version, package_chart(scratch, version))
        many = [
            {"tag_name": f"dev-{version.rsplit('.', 1)[1]}", "draft": False, "prerelease": True, "assets": [
                {"name": f"hardcode-{version}.tgz",
                 "browser_download_url": f"{download}/dev-{version.rsplit('.', 1)[1]}/hardcode-{version}.tgz"},
            ]}
            for version in older
        ] + [release_item for release_item in releases if release_item["tag_name"] != "dev-7"]  # fmt: skip

        def fetch_many(url: str, headers: dict) -> tuple[int, dict, bytes]:
            if url.startswith("https://api.github.com/repos/Example-Owner/hardcode/releases?"):
                page = int(re.search(r"page=(\d+)$", url).group(1))
                return 200, {}, json.dumps(many if page == 1 else []).encode()
            return fetch(url, headers)

        kept = scratch / "pages-kept"
        indexed = release.helm_index(REPOSITORY, kept, fetch_many, chart=built / "hardcode-1.2.5-dev.8.tgz", site=site)
        suite.check(
            "a development build's chart joins the newest four of the others, the five the releases keep",
            indexed == ["1.2.5-dev.8", "1.2.4-dev.7", "1.2.4-dev.6", "1.2.4-dev.5", "1.2.4-dev.4", "1.2.3"],
            str(indexed),
        )
        suite.check(
            "...whatever order they are listed in, by run number",
            [name for name, _ in release.newest_dev_builds(
                [("hardcode-1.2.4-dev.3.tgz", "c"), ("hardcode-1.2.3.tgz", "r"), ("hardcode-1.2.4-dev.12.tgz", "a"),
                 ("hardcode-1.2.4-dev.9.tgz", "b")],
                2,
            )] == ["hardcode-1.2.3.tgz", "hardcode-1.2.4-dev.12.tgz", "hardcode-1.2.4-dev.9.tgz"],
        )  # fmt: skip

        tagged = scratch / "pages-tagged"
        indexed = release.helm_index(REPOSITORY, tagged, fetch, chart=built / "hardcode-1.2.6.tgz", site=site)
        suite.check(
            "a release's chart of this run's keeps the development build's beside it",
            indexed == ["1.2.6", "1.2.4-dev.7", "1.2.3"] and (tagged / "hardcode-1.2.6.tgz").exists(),
            str(indexed),
        )

        (built / "hardcode-1.2.3.tgz").write_bytes(charts["1.2.3"])
        again = scratch / "pages-again"
        indexed = release.helm_index(REPOSITORY, again, fetch, chart=built / "hardcode-1.2.3.tgz", site=site)
        entries = {
            entry["version"]: entry
            for entry in yaml.safe_load((again / "index.yaml").read_text(encoding="utf-8"))["entries"]["hardcode"]
        }
        suite.check(
            "a chart its release already carries is indexed once, where the release keeps it, and not copied",
            indexed == ["1.2.4-dev.7", "1.2.3"]
            and entries["1.2.3"]["urls"] == [f"{download}/v1.2.3/hardcode-1.2.3.tgz"]
            and not (again / "hardcode-1.2.3.tgz").exists(),
            f"indexed {indexed}",
        )

        def no_releases(url: str, headers: dict) -> tuple[int, dict, bytes]:
            return 200, {}, b"[]"

        first = scratch / "pages-first"
        indexed = release.helm_index(REPOSITORY, first, no_releases, chart=built / "hardcode-1.2.6.tgz", site=site)
        suite.check("the first chart of all, with no release yet, is indexed alone", indexed == ["1.2.6"], str(indexed))

        refusals = [
            ("a file that isn't a chart's package", built / "chart.tgz", site, "isn't a chart's package"),
            ("a chart of this run's without the site's address", built / "hardcode-1.2.6.tgz", "", "--site"),
        ]
        for number, (name, chart, where, said) in enumerate(refusals):
            nowhere = scratch / f"refused-{number}"
            try:
                release.helm_index(REPOSITORY, nowhere, fetch, chart=chart, site=where)
                suite.check(f"{name}: no index", False)
            except release.ReleaseError as error:
                suite.check(f"{name}: no index, saying so", said in str(error) and not nowhere.exists(), str(error))

        # Nothing to index, or a chart that can't be downloaded: no index.
        cases = [
            ("no release carries a chart", [], "carries a chart"),
            ("a chart that can't be downloaded", releases[:1], "couldn't be downloaded (404)"),
        ]
        for number, (name, listed, said) in enumerate(cases):

            def broken(url: str, headers: dict, listed=listed) -> tuple[int, dict, bytes]:
                if url.startswith("https://api.github.com/"):
                    page = int(re.search(r"page=(\d+)$", url).group(1))
                    return 200, {}, json.dumps(listed if page == 1 else []).encode()
                return 404, {}, b""

            nowhere = scratch / f"broken-{number}"
            try:
                release.helm_index(REPOSITORY, nowhere, broken)
                suite.check(f"{name}: no index", False)
            except release.ReleaseError as error:
                suite.check(f"{name}: no index, saying so", said in str(error) and not nowhere.exists(), str(error))

    # The workflow: made as soon as the run's chart and images can be pulled,
    # not after the desktop app's builds, with the run's chart; deployed by
    # GitHub's own Pages actions, from a job that can write Pages and
    # nothing else.
    jobs = workflow("release.yml")["jobs"]
    pages = jobs["helm-repo"]
    uses = [item.get("uses", "") for item in pages["steps"]]
    index_run = step(pages, "The index (in the build image)")["run"]
    suite.check(
        "the index is made with the run's chart as soon as it can be pulled, and deployed to Pages",
        set(pages["needs"]) == {"version", "chart", "public"}
        and "if" not in pages
        and any(item.get("with", {}).get("name") == "chart" for item in pages["steps"])
        and '--chart "dist/hardcode-$CHART.tgz"' in index_run
        and '--site "$site"' in index_run
        and pages["permissions"] == {"contents": "read", "pages": "write", "id-token": "write"}
        and pages["environment"]["name"] == "github-pages"
        and "release/release.py helm-index" in index_run
        and any(item.startswith("actions/upload-pages-artifact@") for item in uses)
        and any(item.startswith("actions/deploy-pages@") for item in uses),
        str(pages),
    )


def check_build_supply(suite: Suite) -> None:
    workflows = {name: workflow(name) for name in ("ci.yml", "release.yml", "dependencies.yml")}
    actions = sorted((ROOT / ".github" / "actions").glob("*/action.yml"))

    # Every docker/setup-buildx-action goes through .github/actions/buildx,
    # which gives it the BuildKit image .github/buildkit/Dockerfile pins.
    texts = {path: path.read_text(encoding="utf-8") for path in (ROOT / ".github").rglob("*.yml")}
    buildx_users = sorted(
        str(path.relative_to(ROOT)) for path, text in texts.items() if "docker/setup-buildx-action@" in text
    )
    buildx = (ROOT / ".github" / "actions" / "buildx" / "action.yml").read_text(encoding="utf-8")
    pinned = (ROOT / ".github" / "buildkit" / "Dockerfile").read_text(encoding="utf-8")
    suite.check(
        "every image builder runs the BuildKit image pinned by digest, not the moving buildx-stable-1",
        buildx_users == [".github/actions/buildx/action.yml"]
        and "driver-opts: image=${{ steps.buildkit.outputs.image }}" in buildx
        and re.search(r"^FROM moby/buildkit:v[\d.]+@sha256:[0-9a-f]{64}$", pinned, re.M) is not None,
        f"setup-buildx-action used in: {buildx_users}",
    )

    # A job that can write runs only GitHub's and Docker's actions and our own.
    third_party = []
    for name, loaded in workflows.items():
        for job_name, job in loaded["jobs"].items():
            permissions = job.get("permissions") or {}
            if "write" not in permissions.values():
                continue
            for item in job.get("steps", []):
                uses = item.get("uses", "")
                if uses and not uses.startswith(("actions/", "docker/", "./")):
                    third_party.append(f"{name} {job_name}: {uses}")
    suite.check(
        "a job that can write runs no third-party action",
        not third_party,
        "\n".join(third_party),
    )

    # No checkout leaves its token for the steps after it.
    kept = []
    for name in ("ci.yml", "release.yml"):
        for job_name, job in workflows[name]["jobs"].items():
            for item in job.get("steps", []):
                if item.get("uses", "").startswith("actions/checkout@"):
                    if (item.get("with") or {}).get("persist-credentials") is not False:
                        kept.append(f"{name} {job_name}")
    suite.check("no checkout in CI or the release keeps its token", not kept, "\n".join(kept))

    # No secret but the job's own token outside the job that signs.
    secrets = []
    for job_name, job in workflows["release.yml"]["jobs"].items():
        names = set(re.findall(r"secrets\.(\w+)", yaml.safe_dump(job))) - {"GITHUB_TOKEN"}
        if names and job_name != "sign":
            secrets.append(f"{job_name}: {sorted(names)}")
    suite.check(
        "no secret but the job's own token is handed to any release job but the one that signs",
        not secrets,
        "\n".join(secrets),
    )

    jobs = workflows["release.yml"]["jobs"]
    publish = step(jobs["release"], "Publish")["run"]
    suite.check(
        "a release is published with gh, at the tag that was pushed (none is made)",
        'gh release create "$GITHUB_REF_NAME"' in publish and "--verify-tag" in publish,
        publish,
    )

    # The updater's zip feature unpacks Tauri v1's zipped bundles; HardCode's
    # updates are the installers themselves (release.INSTALLERS).
    lock = (ROOT / "app" / "src-tauri" / "Cargo.lock").read_text(encoding="utf-8")
    suite.check(
        "the app carries no zip extractor: its updates are installers, never zipped bundles",
        '\nname = "zip"\n' not in lock and not any(name.endswith(".zip") for _, name in release.INSTALLERS),
    )

    def attests(job: dict) -> list[dict]:
        return [item.get("with") or {} for item in job["steps"] if "attest-build-provenance@" in item.get("uses", "")]

    def before(job: dict, first: str, then: str) -> bool:
        names = [item.get("uses", "") + " " + (item.get("name") or "") for item in job["steps"]]
        return min(i for i, name in enumerate(names) if first in name) < min(
            i for i, name in enumerate(names) if then in name
        )

    image, files, dev = attests(jobs["images"]), attests(jobs["release"]), attests(jobs["dev-release"])
    suite.check(
        "everything published is attested first: the images by digest, in the registry, and every release file",
        image
        == [
            {
                "subject-name": "${{ needs.version.outputs.prefix }}-${{ matrix.image.name }}",
                "subject-digest": "${{ steps.build.outputs.digest }}",
                "push-to-registry": True,
            }
        ]
        and files == [{"subject-path": "dist/release/*"}]
        and dev == [{"subject-path": "dist/dev/*"}]
        and before(jobs["release"], "attest-build-provenance@", "Publish")
        and before(jobs["dev-release"], "attest-build-provenance@", "Publish, then retire"),
        f"{image}\n{files}\n{dev}",
    )

    native = jobs["app-native"]
    uses = [item.get("uses", "") for item in native["steps"]]
    rust = next(item for item in native["steps"] if item.get("uses", "").startswith("dtolnay/rust-toolchain@"))
    suite.check(
        "the macOS and Windows builds use the pinned Rust and uv's Python, and Cargo.lock as it is",
        rust["with"]["toolchain"] == "${{ steps.rust.outputs.channel }}"
        and "app/src-tauri/rust-toolchain.toml"
        in next(item for item in native["steps"] if item.get("id") == "rust")["run"]
        and "./.github/actions/python" in uses
        and not any(item.startswith("actions/setup-python@") for item in uses)
        and "-- --locked" in step(native, "Build")["run"]
        and [path.parent.name for path in actions] == ["build-image", "buildx", "python"],
        str(uses),
    )


def check_frozen_applier(suite: Suite) -> None:
    """
    The command a release ships (and the app carries) is one file, frozen
    with PyInstaller as app/build.sh and the release workflow freeze it: it
    unpacks itself into a folder it deletes as it ends. A change that
    recreates containers starts the profile's applier as a copy of it and
    ends; the copy must not run from the folder that is about to go.
    frozen_spawner.py does what the change does, with the CLI's own _spawn,
    and its copy what the applier does: wait, then load what it hadn't.
    """
    with harness.scratch_directory("hc-frozen-") as scratch:
        built = harness.run(
            [
                "pyinstaller",
                "--onefile",
                "--name",
                "frozen_spawner",
                "--paths",
                ROOT / "cli",
                "--distpath",
                scratch / "dist",
                "--workpath",
                scratch / "work",
                "--specpath",
                scratch,
                FIXTURES / "frozen_spawner.py",
            ],
            timeout=600,
        )
        suite.require("PyInstaller freezes it as a release freezes the command", built.ok, built.tail(20))

        marker = scratch / "the-copy-lived"
        started = harness.run([scratch / "dist" / "frozen_spawner", "start", marker], timeout=60)
        suite.check("the frozen command starts its copy and ends", started.ok, started.text)

        lived = harness.wait_until(marker.exists, timeout=30, interval=0.5)
        suite.check(
            "the copy outlives it and does its work, from a folder of its own",
            lived,
            "the copy never wrote its marker: it ran from the folder the frozen command deleted as it ended",
        )


def run_checks(suite: Suite) -> None:
    suite.section("the version")
    check_versions(suite)

    suite.section("a development build's mark")
    check_dev_mark(suite)

    suite.section("the updater's configuration")
    check_updater_config(suite)

    suite.section("the builds' files, gathered")
    check_gather(suite)

    suite.section("latest.json")
    check_manifest(suite)

    suite.section("the descriptions and the checksums")
    check_notes_and_checksums(suite)

    suite.section("known vulnerabilities")
    check_scan(suite)

    suite.section("the nightly development build")
    check_nightly(suite)

    suite.section("published images and chart, pulled without a token")
    check_public(suite)

    suite.section("the Helm repository's index")
    check_helm_index(suite)

    suite.section("what builds a release")
    check_build_supply(suite)

    suite.section("the frozen command's background applier")
    check_frozen_applier(suite)


if __name__ == "__main__":
    harness.main("release", run_checks)
