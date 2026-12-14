#!/usr/bin/env python3
"""
The VM sidecar: an Ubuntu 26.04 virtual machine, run by qemu with KVM in a
container of the profile's VS Code pod, so that it stays inside the
profile's sandbox (its network namespace, NetworkPolicy, proxy and DNS).
Standard-library Python on the archive's python3; installed in the image as
/usr/local/bin/hardcode-vm, its entrypoint.

    hardcode-vm          prepare the disk and the seed, then run the VM until SIGTERM
    hardcode-vm ready    exit 0 once the guest's SSH server answers on 127.0.0.1:2222
                         (the container's readiness check)

What the pod gives it (the operator renders this):

    CPUS                 the guest's CPUs, a whole number (2)
    MEMORY               the guest's memory, a Kubernetes quantity (4Gi); the
                         container's memory limit must leave qemu's own
                         overhead above it
    SIZE                 the guest's disk, a Kubernetes quantity (50Gi): it
                         grows to this, never shrinks
    PROXY_URL            the profile's squid (status.proxyURL), which the
                         guest's apt and programs go through
    SHUTDOWN_SECONDS     how long a clean shutdown may take before qemu is
                         stopped (100): less than the pod's grace period

    /var/lib/hardcode-vm/              the disk's volume (its own PVC), writable: disk.qcow2
    /run/hardcode-vm/                  writable scratch (an emptyDir; the root is read-only):
                                       the seed, its sources, and qemu's QMP socket, qmp.sock
    /etc/hardcode-vm/ssh/authorized_keys  the profile's VM public key (OpenSSH, a line each)
    /etc/hardcode-vm/proxy-ca/ca.pem   the profile's proxy CA (PEM), which squid signs with
    /dev/kvm                           KVM, read-write for the container's user (uid 1000):
                                       from the device plugin, with kvm.group as a
                                       supplementary group, or the privileged fallback

The guest's SSH server is forwarded to 127.0.0.1:2222 only: the pod's own
containers reach it, its Services and Ingresses don't. The other way, the
guest reaches the pod's loopback at 10.0.2.2 (user-mode networking's name
for the host): VS Code's port and the Docker daemon's 2376 among them, the
same reach as the VS Code container's own processes. QMP's socket, in
/run/hardcode-vm, controls the VM entirely: that emptyDir is mounted in no
other container of the pod.

Why it stopped: a fatal problem is said in the log and written to
/dev/termination-log, where the kubelet looks for why a container stopped,
and which the operator reads. The exit code is only a hint, kept off
qemu's own (0, 1): 78 the settings, 69 no usable KVM, 74 the volume, the
seed or qemu-img, 75 a guest that didn't shut down in time.

On each start:

1. The disk. The first start copies the cloud image baked into the image
   to the volume and resizes it to SIZE; a later one grows it when SIZE is
   larger, and never shrinks it. Either way it is kept to what the volume
   can hold, so that a full guest disk can't fill the volume and stop the
   guest; the log says how big it is, and how big SIZE asks for
   (DISK_LINE), which the operator reads. cloud-init's growpart takes the
   guest's partition the rest of the way as it boots.
2. The seed: a NoCloud seed (cloud-localds) with the user dev, the public
   key, apt and the environment set to the proxy, and the proxy CA trusted
   (squid inspects TLS). At every boot the guest's
   ~dev/.ssh/authorized_keys is made exactly the keys given here: a key
   the profile no longer has is removed from authorized_keys at the next
   start. That holds for a guest nobody has tampered with, and no further:
   whoever held the old key had passwordless root in the guest and could
   have left another way in: a key that may have been compromised means
   a new disk, not only a new key (docs/security.md).
3. qemu-system-x86_64, with KVM, the disk and the seed as virtio drives,
   user-mode networking (the guest's connections leave from the pod), a
   QMP socket, and qemu's own seccomp sandbox. On SIGTERM,
   system_powerdown over QMP, again every few seconds (a guest still in
   its firmware or early boot doesn't hear the first), until the guest
   has shut down or SHUTDOWN_SECONDS have passed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable

MiB = 1024 * 1024
GiB = 1024 * MiB


@dataclass(frozen=True)
class Paths:
    """
    Where everything is: the image's own, and the pod's mounts.
    """

    baked: Path = Path("/opt/hardcode-vm/ubuntu-26.04-server-cloudimg-amd64.img")
    volume: Path = Path("/var/lib/hardcode-vm")
    runtime: Path = Path("/run/hardcode-vm")
    keys: Path = Path("/etc/hardcode-vm/ssh/authorized_keys")
    proxy_ca: Path = Path("/etc/hardcode-vm/proxy-ca/ca.pem")
    kvm: Path = Path("/dev/kvm")
    termination_log: Path = Path("/dev/termination-log")

    @property
    def disk(self) -> Path:
        """
        The guest's disk.
        """
        return self.volume / "disk.qcow2"

    @property
    def partial_disk(self) -> Path:
        """
        The disk while the first start makes it: moved to its name once it
        is whole, so an interrupted copy is never taken for a disk.
        """
        return self.volume / "disk.qcow2.partial"

    @property
    def seed(self) -> Path:
        """
        The NoCloud seed.
        """
        return self.runtime / "seed.img"

    @property
    def qmp(self) -> Path:
        """
        qemu's QMP socket.
        """
        return self.runtime / "qmp.sock"


# The guest's SSH server, forwarded to the pod's loopback only.
SSH_HOST = "127.0.0.1"
SSH_PORT = 2222

# The guest's user: the VS Code container's.
USER = "dev"

# The guest's apt mirrors, the cloud image's own defaults, named so that a
# change of cloud-init's defaults can't move them: every profile's
# allowlist has them (the OS package mirrors), read-only.
MIRRORS = {
    "primary": "http://archive.ubuntu.com/ubuntu",
    "security": "http://security.ubuntu.com/ubuntu",
}

# The guest's PATH, as Ubuntu's /etc/environment has it: the seed writes
# that file whole, with the proxy settings after it.
GUEST_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/usr/games:/usr/local/games:/snap/bin"

# What the guest reaches without the proxy.
NO_PROXY = "localhost,127.0.0.1,::1"

# Run by cloud-init at every boot (bootcmd), as root, with the profile's
# keys as its arguments: the guest user's authorized_keys becomes exactly
# those keys, so a key the profile no longer has is removed from it at the
# next start (in a guest nobody has tampered with: see the module's
# docstring). The first
# boot runs it before cloud-init has made the user, which then gets the
# keys from users: itself. The keys are arguments, never part of the
# script, so nothing in one can change what runs.
AUTHORIZED_KEYS_SCRIPT = f"""set -eu
home="$(getent passwd {USER} | cut -d: -f6)"
if [ -z "$home" ]; then
  exit 0
fi
mkdir -p "$home/.ssh"
chown {USER}: "$home/.ssh"
chmod 0700 "$home/.ssh"
keys="$(mktemp)"
printf '%s\\n' "$@" > "$keys"
install -m 0600 -o {USER} -g "$(id -gn {USER})" "$keys" "$home/.ssh/authorized_keys"
rm -f "$keys"
"""

# Room the disk leaves on its volume: qcow2's own tables (about 0.02% of the
# disk), and some to spare. The operator sizes the volume for this, and for
# what ext4 keeps from the container's user (manifests.vm_disk_size).
HEADROOM_BYTES = 64 * MiB
HEADROOM_FRACTION = Decimal("0.005")

# The line every start logs about the disk, before the guest's console: the
# operator reads it from the head of the container's log, and says in the
# profile's status when the disk is smaller than SIZE asks
# (operator.vm_disk_from_log reads it; keep the two alike). It takes only
# the first such line among the entrypoint's own before the guest's first,
# so it must come before qemu starts, and every line the entrypoint writes
# before then starts with "[vm] " (log).
DISK_LINE = "the guest's disk: {size} bytes ({size_words}), SIZE asks for {asked} bytes ({asked_words})"

# A Kubernetes quantity: a number, and a binary or decimal suffix.
QUANTITY = re.compile(r"^([0-9]+(?:\.[0-9]+)?)(Ki|Mi|Gi|Ti|k|M|G|T)?$")
UNITS = {
    None: 1,
    "k": 1000,
    "M": 1000**2,
    "G": 1000**3,
    "T": 1000**4,
    "Ki": 1024,
    "Mi": 1024**2,
    "Gi": 1024**3,
    "Ti": 1024**4,
}

# A proxy's URL, as status.proxyURL has it.
PROXY = re.compile(r"^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?/?$")

# Exit codes, kept off qemu's own (0 and 1) and taken from sysexits.h: the
# settings are wrong (EX_CONFIG); the container has no usable KVM
# (EX_UNAVAILABLE); the volume, the seed or qemu-img failed (EX_IOERR); the
# guest didn't shut down in time, and qemu was stopped (EX_TEMPFAIL). The
# operator reads /dev/termination-log, not these.
EXIT_SETTINGS = 78
EXIT_KVM = 69
EXIT_IO = 74
EXIT_STOPPED = 75

# How often a shutdown asks the guest again: a guest in its firmware, or
# early in its boot, doesn't act on system_powerdown.
POWERDOWN_EVERY = 5.0

# qemu's seccomp sandbox: no obsolete system calls, no change of user or
# group, no new processes, no changes to its scheduling or CPU affinity.
SANDBOX = "on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny"

# Characters YAML won't take as they are, though JSON leaves them be: DEL and
# the C1 controls, which YAML can't print or (NEL) reads as a line break, as
# it does the line and paragraph separators, folding them in a quoted
# string; and the two noncharacters at the BMP's end. The seed writes them
# as \u escapes, which both read alike.
YAML_UNPRINTABLE = re.compile("[\x7f-\x9f\u2028\u2029\ufffe\uffff]")


class Fatal(Exception):
    """
    The VM can't be started; the message says why, in words for the
    profile's status.
    """

    def __init__(self, message: str, code: int = EXIT_SETTINGS):
        super().__init__(message)
        self.code = code


def log(message: str) -> None:
    """
    A line in the container's log, told apart from the guest's console.
    """
    print(f"[vm] {message}", flush=True)


def quantity(name: str, text: str) -> int:
    """
    A Kubernetes quantity (4Gi, 500M, 1073741824) in bytes.
    """
    match = QUANTITY.match(text.strip())
    if match is None:
        raise Fatal(f"{name} is a size such as 4Gi or 50Gi, not {text!r}")

    try:
        number = Decimal(match.group(1))
    except InvalidOperation as error:
        raise Fatal(f"{name} is a size such as 4Gi or 50Gi, not {text!r}") from error

    return int(number * UNITS[match.group(2)])


def gib(size: int) -> str:
    """
    *size* bytes, in GiB for the log.
    """
    return f"{size / GiB:.1f} GiB"


@dataclass(frozen=True)
class Settings:
    """
    The VM's settings, from the container's environment, checked.
    """

    cpus: int
    memory: int
    size: int
    proxy: str
    shutdown_seconds: int

    @classmethod
    def from_environment(cls, environment: dict) -> "Settings":
        """
        Read and check CPUS, MEMORY, SIZE, PROXY_URL and SHUTDOWN_SECONDS.
        """
        cpus = environment.get("CPUS", "2").strip()
        if not cpus.isdigit() or not 1 <= int(cpus) <= 255:
            raise Fatal(f"CPUS is a whole number of CPUs from 1 to 255, not {cpus!r}")

        memory = quantity("MEMORY", environment.get("MEMORY", "4Gi"))
        if memory < 512 * MiB:
            raise Fatal(f"MEMORY is at least 512Mi, which Ubuntu needs to boot, not {environment.get('MEMORY')!r}")

        size = quantity("SIZE", environment.get("SIZE", "50Gi"))
        if size < GiB:
            raise Fatal(f"SIZE is at least 1Gi, not {environment.get('SIZE')!r}")

        proxy = environment.get("PROXY_URL", "").strip()
        if not PROXY.match(proxy):
            raise Fatal(f"PROXY_URL is the profile's proxy, such as http://team-a-squid:3128, not {proxy!r}")

        shutdown = environment.get("SHUTDOWN_SECONDS", "100").strip()
        if not shutdown.isdigit() or not 1 <= int(shutdown) <= 3600:
            raise Fatal(f"SHUTDOWN_SECONDS is a whole number of seconds from 1 to 3600, not {shutdown!r}")

        return cls(int(cpus), memory, size, proxy.rstrip("/"), int(shutdown))


# ---------------------------------------------------------------------------
# What the container must have
# ---------------------------------------------------------------------------


def check_kvm(path: Path, opener: Callable[[str, int], int] = os.open) -> None:
    """
    Refuse to go on without /dev/kvm the container's user can open
    read-write, saying what the pod lacks.
    """
    if not path.exists():
        raise Fatal(
            f"there is no {path} in this container: the pod has neither KVM from the device plugin "
            "(the resource hardcode-app.github.io/kvm) nor the privileged fallback",
            EXIT_KVM,
        )

    try:
        descriptor = opener(str(path), os.O_RDWR | os.O_CLOEXEC)
    except PermissionError as error:
        groups = ", ".join(str(group) for group in os.getgroups()) or "none"
        raise Fatal(
            f"{path} can't be opened read-write by uid {os.getuid()} (groups: {groups}): "
            "the pod needs kvm.group, the group that owns /dev/kvm on the node, as a supplementary group",
            EXIT_KVM,
        ) from error
    except OSError as error:
        raise Fatal(f"{path} can't be opened: {error.strerror or error}", EXIT_KVM) from error

    os.close(descriptor)


def read_keys(path: Path) -> list[str]:
    """
    The public keys at *path*, a line each, without comments or blank lines.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise Fatal(
            f"no public key at {path} ({error.strerror or error}): the profile's VM key belongs there"
        ) from error
    except UnicodeDecodeError as error:
        raise Fatal(
            f"{path} isn't UTF-8 text ({error.reason} at byte {error.start}): OpenSSH public keys are"
        ) from error

    keys = [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if not keys:
        raise Fatal(f"{path} holds no public key: the profile's VM key belongs there")

    return keys


def read_certificates(path: Path) -> list[str]:
    """
    The PEM certificates at *path*, each whole.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise Fatal(
            f"no proxy CA at {path} ({error.strerror or error}): the profile's proxy CA belongs there"
        ) from error
    except UnicodeDecodeError as error:
        raise Fatal(f"{path} isn't UTF-8 text ({error.reason} at byte {error.start}): a PEM certificate is") from error

    found = re.findall(r"-----BEGIN CERTIFICATE-----\s.*?-----END CERTIFICATE-----", text, re.DOTALL)
    if not found:
        raise Fatal(f"{path} holds no PEM certificate: the profile's proxy CA belongs there")

    return [certificate + "\n" for certificate in found]


# ---------------------------------------------------------------------------
# 1. The disk
# ---------------------------------------------------------------------------

Runner = Callable[..., subprocess.CompletedProcess]


def virtual_size(path: Path, run: Runner) -> int:
    """
    The size of the disk image at *path* as the guest sees it, as qemu-img
    reads it: as qcow2 and nothing else, so that a file of another kind at
    that path is refused rather than probed as whatever it looks like.
    """
    done = run(
        ["qemu-img", "info", "--format=qcow2", "--output=json", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if done.returncode != 0:
        raise Fatal(
            f"qemu-img can't read {path} as the VM's qcow2 disk: {(done.stderr or done.stdout).strip()}",
            EXIT_IO,
        )

    try:
        return int(json.loads(done.stdout)["virtual-size"])
    except (KeyError, TypeError, ValueError) as error:
        raise Fatal(
            f"qemu-img's answer about {path} can't be read ({error!r}): {done.stdout[:200]!r}", EXIT_IO
        ) from error


def resize(path: Path, size: int, run: Runner) -> None:
    """
    Grow the disk image at *path* to *size* bytes.
    """
    done = run(
        ["qemu-img", "resize", "--format=qcow2", str(path), str(size)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if done.returncode != 0:
        raise Fatal(f"qemu-img can't resize {path} to {size} bytes: {(done.stderr or done.stdout).strip()}", EXIT_IO)


def sync(path: Path) -> None:
    """
    Make what is written to the file or folder at *path* durable: on the
    disk, not only in the node's page cache, so that a crash of the node
    can't leave it empty or half-written.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def room(paths: Paths, disk: Path, statvfs: Callable[[str], os.statvfs_result] = os.statvfs) -> int:
    """
    How big the disk may be on its volume: what the volume has free for an
    unprivileged user, and what the disk already holds there, less the
    headroom; in whole MiB.
    """
    try:
        stats = statvfs(str(paths.volume))
        held = disk.stat().st_blocks * 512 if disk.exists() else 0
    except OSError as error:
        raise Fatal(
            f"the disk's volume, {paths.volume}, can't be looked at: {error.strerror or error}", EXIT_IO
        ) from error

    free = stats.f_bavail * stats.f_frsize

    usable = Decimal(free + held) * (1 - HEADROOM_FRACTION) - HEADROOM_BYTES
    return max(0, int(usable)) // MiB * MiB


def prepare_disk(
    paths: Paths,
    settings: Settings,
    run: Runner = subprocess.run,
    statvfs: Callable[[str], os.statvfs_result] = os.statvfs,
    durable: Callable[[Path], None] = sync,
) -> int:
    """
    Make the guest's disk, or grow it, as the module says; its size.

    The first start's disk is made beside its name, made durable (synced),
    and only then given its name, with the folder synced after: a node
    that crashes at any point leaves either no disk.qcow2, or a whole one.
    """
    try:
        if paths.partial_disk.exists():
            log("removing a disk an interrupted first start left half-made")
            paths.partial_disk.unlink()

        if paths.disk.exists():
            disk = paths.disk
        else:
            log(f"first start: copying the cloud image to the disk's volume ({paths.disk})")
            shutil.copyfile(paths.baked, paths.partial_disk)
            durable(paths.partial_disk)
            disk = paths.partial_disk
    except OSError as error:
        raise Fatal(
            f"the cloud image can't be copied to the disk's volume, {paths.volume}: {error.strerror or error}",
            EXIT_IO,
        ) from error

    current = virtual_size(disk, run)
    target = (settings.size // MiB) * MiB

    limit = room(paths, disk, statvfs)
    if target > limit:
        log(
            f"the volume has room for a disk of {gib(limit)}, not the {gib(target)} SIZE asks for: "
            f"the disk is kept to {gib(limit)}, so that a full guest disk can't fill the volume and stop the guest"
        )
        target = limit

    try:
        if target > current:
            resize(disk, target, run)
            durable(disk)
            log(f"the disk grew from {gib(current)} to {gib(target)}; the guest takes the rest as it boots (growpart)")
        elif target < current:
            log(
                f"the disk is {gib(current)}, more than {gib(target)}: a disk never shrinks, so it stays {gib(current)}"
            )
        else:
            log(f"the disk is {gib(current)}, as asked")

        if disk == paths.partial_disk:
            os.replace(paths.partial_disk, paths.disk)
            durable(paths.volume)
    except OSError as error:
        raise Fatal(f"the disk, {disk}, can't be made durable: {error.strerror or error}", EXIT_IO) from error

    size = max(current, target)
    asked = (settings.size // MiB) * MiB
    log(DISK_LINE.format(size=size, size_words=gib(size), asked=asked, asked_words=gib(asked)))

    return size


# ---------------------------------------------------------------------------
# 2. The seed
# ---------------------------------------------------------------------------


def proxy_environment(proxy: str) -> dict:
    """
    The variables that send programs through *proxy*, in both spellings.
    """
    return {
        "http_proxy": proxy,
        "https_proxy": proxy,
        "no_proxy": NO_PROXY,
        "HTTP_PROXY": proxy,
        "HTTPS_PROXY": proxy,
        "NO_PROXY": NO_PROXY,
    }


def cloud_config(keys: list[str], certificates: list[str], proxy: str) -> dict:
    """
    The guest's cloud-init configuration (user-data), as a dict.

    - The user dev, with the profile's key, passwordless sudo and no
      password (the guest is the developer's own, as the VS Code container
      is); no ubuntu user, no root login, no password logins.
    - The proxy CA trusted, so that TLS through squid verifies.
    - apt through the proxy, to the mirrors every profile's allowlist has.
    - The proxy for everything else: /etc/environment, which every login
      and SSH command gets, and systemd's default environment, which its
      services get. Written whole each time, so a change replaces it.
    - The guest user's authorized_keys rewritten to exactly the keys at
      every boot (AUTHORIZED_KEYS_SCRIPT), so an old key is removed from
      it: cloud-init's users: only adds.
    - SSH host keys kept when the seed changes, so ssh vm doesn't see a new
      host after a key or proxy change; the root partition grown to the
      disk at every boot.
    """
    variables = proxy_environment(proxy)
    environment = f'PATH="{GUEST_PATH}"\n' + "".join(f'{name}="{value}"\n' for name, value in variables.items())
    systemd = "[Manager]\nDefaultEnvironment=" + " ".join(f'"{name}={value}"' for name, value in variables.items())

    return {
        "bootcmd": [["sh", "-c", AUTHORIZED_KEYS_SCRIPT, "hardcode-authorized-keys", *keys]],
        "users": [
            {
                "name": USER,
                "gecos": "HardCode",
                "shell": "/bin/bash",
                "sudo": "ALL=(ALL) NOPASSWD:ALL",
                "lock_passwd": True,
                "ssh_authorized_keys": keys,
            }
        ],
        "disable_root": True,
        "ssh_pwauth": False,
        "ssh_deletekeys": False,
        "ca_certs": {"trusted": certificates},
        "apt": {
            "http_proxy": proxy,
            "https_proxy": proxy,
            "primary": [{"arches": ["default"], "uri": MIRRORS["primary"]}],
            "security": [{"arches": ["default"], "uri": MIRRORS["security"]}],
        },
        "write_files": [
            {"path": "/etc/environment", "content": environment, "owner": "root:root", "permissions": "0644"},
            {
                "path": "/etc/systemd/system.conf.d/90-hardcode-proxy.conf",
                "content": systemd + "\n",
                "owner": "root:root",
                "permissions": "0644",
            },
        ],
        "growpart": {"mode": "auto", "devices": ["/"]},
        "resize_rootfs": True,
    }


def seed_files(keys: list[str], certificates: list[str], proxy: str) -> tuple[str, str]:
    """
    The seed's user-data and meta-data, as text.

    Both are JSON, which YAML reads as it is: nothing in a key or a URL can
    change the document's shape. Characters beyond ASCII are written as
    they are (UTF-8), not as JSON's \\u escapes: YAML reads a character
    beyond the BMP's escapes as two halves of nothing (surrogates), and
    cloud-init stops on it. The few YAML can't take as they are stay
    escaped (YAML_UNPRINTABLE). The instance ID is the user-data's hash:
    cloud-init applies its per-instance settings (the user, the key, the
    CA, apt) again exactly when they change.
    """
    config = json.dumps(cloud_config(keys, certificates, proxy), indent=2, ensure_ascii=False)
    config = YAML_UNPRINTABLE.sub(lambda found: f"\\u{ord(found.group()):04x}", config)
    user_data = "#cloud-config\n" + config + "\n"
    instance = "hardcode-" + hashlib.sha256(user_data.encode("utf-8")).hexdigest()[:16]
    meta_data = json.dumps({"instance-id": instance, "local-hostname": "vm"}, indent=2) + "\n"

    return user_data, meta_data


def make_seed(paths: Paths, settings: Settings, run: Runner = subprocess.run) -> None:
    """
    Write the seed's sources to the scratch folder, and the seed from them
    (cloud-localds: its default, an ISO 9660 filesystem labelled cidata).
    """
    keys = read_keys(paths.keys)
    certificates = read_certificates(paths.proxy_ca)
    user_data, meta_data = seed_files(keys, certificates, settings.proxy)

    try:
        (paths.runtime / "user-data").write_text(user_data, encoding="utf-8")
        (paths.runtime / "meta-data").write_text(meta_data, encoding="utf-8")
    except OSError as error:
        raise Fatal(f"the seed can't be written to {paths.runtime}: {error.strerror or error}", EXIT_IO) from error

    done = run(
        [
            "cloud-localds",
            str(paths.seed),
            str(paths.runtime / "user-data"),
            str(paths.runtime / "meta-data"),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if done.returncode != 0:
        raise Fatal(f"cloud-localds can't make the seed: {(done.stderr or done.stdout).strip()}", EXIT_IO)

    log(f"the seed: the user {USER} with {len(keys)} key(s), the proxy {settings.proxy}, its CA trusted")


# ---------------------------------------------------------------------------
# 3. qemu
# ---------------------------------------------------------------------------


def qemu_command(paths: Paths, settings: Settings) -> list[str]:
    """
    qemu's command line: KVM and the host's CPU; no display, the guest's
    serial console on the container's output, and no monitor but QMP on
    its socket (as -nographic, without its monitor on stdio); the disk and
    the seed as virtio drives; user-mode networking, so the guest's
    connections leave from the pod, with the guest's SSH on the pod's
    loopback only; and qemu's seccomp sandbox (SANDBOX), so that a guest
    that breaks into qemu can't spawn, change user or retune scheduling.
    """
    return [
        "qemu-system-x86_64",
        "-name",
        "hardcode-vm",
        "-enable-kvm",
        "-machine",
        "q35",
        "-cpu",
        "host",
        "-smp",
        str(settings.cpus),
        "-m",
        f"{settings.memory // MiB}M",
        "-nodefaults",
        "-no-user-config",
        "-display",
        "none",
        "-serial",
        "stdio",
        "-monitor",
        "none",
        "-drive",
        f"file={paths.disk},format=qcow2,if=virtio,discard=unmap",
        "-drive",
        f"file={paths.seed},format=raw,if=virtio,readonly=on",
        "-netdev",
        f"user,id=net0,hostfwd=tcp:{SSH_HOST}:{SSH_PORT}-:22",
        # No option ROM: the guest boots from its disk, never the network.
        "-device",
        "virtio-net-pci,netdev=net0,romfile=",
        "-qmp",
        f"unix:{paths.qmp},server=on,wait=off",
        "-sandbox",
        SANDBOX,
    ]


def qmp(path: Path, command: str, timeout: float = 5.0) -> dict:
    """
    Run one QMP *command* over qemu's socket: the greeting, the
    capabilities handshake, then the command; its answer.
    """
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        connection.connect(str(path))
        lines = connection.makefile("rb")

        def answer() -> dict:
            # Events can come before the answer: skip them.
            while True:
                line = lines.readline()
                if not line:
                    raise ConnectionError("qemu closed its QMP socket")
                message = json.loads(line)
                if "return" in message or "error" in message:
                    return message

        greeting = json.loads(lines.readline() or b"{}")
        if "QMP" not in greeting:
            raise ConnectionError(f"not QMP's greeting: {greeting}")

        for execute in ("qmp_capabilities", command):
            connection.sendall(json.dumps({"execute": execute}).encode("utf-8") + b"\n")
            reply = answer()
            if "error" in reply:
                raise ConnectionError(f"{execute}: {reply['error'].get('desc', reply['error'])}")

        return reply


@dataclass
class Supervisor:
    """
    qemu, run until it ends or the container is told to stop; then the
    guest asked to shut down, and given its time.
    """

    command: list[str]
    qmp_socket: Path
    shutdown_seconds: int
    environment: dict = field(default_factory=dict)
    stopping: threading.Event = field(default_factory=threading.Event)
    popen: Callable[..., subprocess.Popen] = subprocess.Popen
    ask: Callable[[Path, str], dict] = qmp
    clock: Callable[[], float] = time.monotonic
    powerdown_every: float = POWERDOWN_EVERY

    def run(self) -> int:
        """
        Start qemu and wait; its exit code, or 0 after a clean shutdown.
        """
        log("starting the VM: " + " ".join(self.command))
        process = self.popen(self.command, stdin=subprocess.DEVNULL, env=self.environment or None)

        while not self.stopping.is_set():
            try:
                code = process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                continue

            log(f"qemu ended ({code}): the guest powered off" if code == 0 else f"qemu ended with {code}")
            return code

        return self.shut_down(process)

    def shut_down(self, process: subprocess.Popen) -> int:
        """
        system_powerdown over QMP, asked again every few seconds until the
        guest has shut down (a guest in its firmware or early boot doesn't
        hear the first), and qemu stopped when SHUTDOWN_SECONDS run out. A
        QMP that doesn't answer (qemu only just started) is asked again
        too.
        """
        log(f"stopping: asking the guest to shut down (system_powerdown), {self.shutdown_seconds} seconds at most")
        deadline = self.clock() + self.shutdown_seconds
        asked = 0
        problem = ""

        while self.clock() < deadline:
            try:
                self.ask(self.qmp_socket, "system_powerdown")
                asked += 1
                if asked == 2:
                    log(f"the guest hasn't shut down yet: asking again every {self.powerdown_every:.0f} seconds")
            except (OSError, ValueError) as error:
                if str(error) != problem:
                    log(f"QMP didn't take system_powerdown ({error}); trying again")
                    problem = str(error)

            try:
                code = process.wait(timeout=min(self.powerdown_every, max(0.0, deadline - self.clock())))
            except subprocess.TimeoutExpired:
                continue

            log("the guest shut down cleanly")
            return 0 if code == 0 else code

        log(f"the guest didn't shut down in {self.shutdown_seconds} seconds: stopping qemu")
        return self.stop(process)

    def stop(self, process: subprocess.Popen) -> int:
        """
        Stop qemu as a power cut would: SIGTERM, then SIGKILL; EXIT_STOPPED,
        since the guest didn't shut down.
        """
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

        return EXIT_STOPPED


# ---------------------------------------------------------------------------
# Readiness
# ---------------------------------------------------------------------------


def ready(host: str = SSH_HOST, port: int = SSH_PORT, timeout: float = 3.0) -> tuple[bool, str]:
    """
    Whether the guest's SSH server answers: its banner (SSH-2.0-...), not
    just the port, which user-mode networking accepts on before the guest
    is listening, and closes again. Whether, and what was seen.
    """
    try:
        with socket.create_connection((host, port), timeout=timeout) as connection:
            connection.settimeout(timeout)
            received = b""
            while b"\n" not in received and len(received) < 255:
                chunk = connection.recv(255)
                if not chunk:
                    break
                received += chunk
    except OSError as error:
        return False, f"nothing answers on {host}:{port}: {error.strerror or error}"

    banner = received.split(b"\n", 1)[0].strip()
    if banner.startswith(b"SSH-2.0-"):
        return True, f"the guest's SSH server answers: {banner.decode('ascii', 'replace')}"

    return False, f"{host}:{port} took the connection, but no SSH server answered (yet)"


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


def write_termination_log(paths: Paths, message: str) -> None:
    """
    Leave *message* where the kubelet reads why a container stopped, when
    the pod has that file (it does on Kubernetes).
    """
    if paths.termination_log.exists():
        try:
            paths.termination_log.write_text(message + "\n", encoding="utf-8")
        except OSError:
            pass


def start(paths: Paths, environment: dict, stopping: threading.Event) -> int:
    """
    Everything a start does, in order (the module's docstring); the exit
    code.
    """
    settings = Settings.from_environment(environment)
    check_kvm(paths.kvm)

    for folder, what in ((paths.volume, "the disk's volume"), (paths.runtime, "the scratch folder")):
        if not os.access(folder, os.W_OK):
            raise Fatal(f"{what}, {folder}, isn't writable by uid {os.getuid()}", EXIT_IO)

    # cloud-localds and qemu-img make their temporary files here: the
    # image's root is read-only.
    scratch = paths.runtime / "tmp"
    try:
        scratch.mkdir(exist_ok=True)
    except OSError as error:
        raise Fatal(f"the scratch folder, {scratch}, can't be made: {error.strerror or error}", EXIT_IO) from error
    children = {**environment, "TMPDIR": str(scratch)}

    def run(command: list[str], **options) -> subprocess.CompletedProcess:
        return subprocess.run(command, env=children, **options)

    prepare_disk(paths, settings, run)
    if stopping.is_set():
        return 0

    make_seed(paths, settings, run)
    if stopping.is_set():
        return 0

    supervisor = Supervisor(
        qemu_command(paths, settings),
        paths.qmp,
        settings.shutdown_seconds,
        environment=children,
        stopping=stopping,
    )
    return supervisor.run()


def main(argv: list[str], paths: Paths = Paths()) -> int:
    """
    ``hardcode-vm`` or ``hardcode-vm ready``.
    """
    if argv == ["ready"]:
        answered, said = ready()
        print(said, flush=True)
        return 0 if answered else 1

    if argv:
        print("usage: hardcode-vm [ready]", file=sys.stderr)
        return EXIT_SETTINGS

    # PID 1 ignores SIGTERM unless it says otherwise.
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())

    try:
        return start(paths, dict(os.environ), stopping)
    except Fatal as error:
        log(f"can't start the VM: {error}")
        write_termination_log(paths, str(error))
        return error.code
    except OSError as error:
        # What no step says in its own words (qemu-img or qemu not there,
        # say): said all the same, rather than as a traceback.
        message = f"{error.strerror or error}{f' ({error.filename})' if error.filename else ''}"
        log(f"can't start the VM: {message}")
        write_termination_log(paths, message)
        return EXIT_IO


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
