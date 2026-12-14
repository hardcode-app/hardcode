#!/usr/bin/env python3
"""
The VM sidecar's two images: HardCode's KVM device plugin
(images/kvm-plugin) and the VM (images/vm).

    tests/vm.py                                build the images and test them
    KVM_PLUGIN_IMAGE=name tests/vm.py          test a plugin image you built yourself
    VM_IMAGE=name tests/vm.py                  test a VM image you built yourself (the whole
                                               image, or its runtime stage)
    BUILD_ENV=VM_BOOT_TCG VM_BOOT_TCG=1 tests/vm.py
                                               boot the real VM without KVM, under qemu's
                                               own emulator (TCG): slowly, but anywhere

1. The plugin's unit tests (images/kvm-plugin/test_hardcode_kvm.py), in its
   image: the rule that decides whether a node's /dev/kvm is advertised,
   the probe's report, the list, Allocate.
2. The plugin's image: its user and entrypoint, its Python packages and
   nothing to build them with, the kubelet's API as vendored.
3. The probe, run as the chart runs it (its arguments and security
   settings, read from the rendered chart): a node without /dev/kvm,
   another device at that path, and the Docker host's own /dev/kvm when it
   has one.
4. The plugin and a kubelet, over Unix sockets in a shared folder: the
   plugin's serve, as the chart runs it, beside a kubelet that goes
   through its life with it (tests/fixtures/fake_kubelet.py): registration,
   the list, Allocate, /dev/kvm going and coming back, the kubelet no
   longer watching the list, a kubelet restart; then SIGTERM.
5. The VM's unit tests (images/vm/test_hardcode_vm.py), on the build
   image's Python and on the VM image's; its image without a setuid or
   setgid file (the chart's privileged fallback can't forbid gaining
   privileges). The volume the operator makes for the disk, made an ext4
   filesystem by mke2fs as it formats by default, at sizes from 1Gi to
   1Ti: the sidecar finds room on it for the whole disk (read from the
   superblock as the kernel's statfs works it out, without mounting it).
6. The VM's entrypoint in the image's runtime stage (everything but the
   cloud image), with the real qemu-img and cloud-localds and a fake qemu
   (tests/fixtures/fake_qemu.py), as the operator would run it (a read-only
   root, no capabilities, uid 1000), a small qcow2 standing in for the
   cloud image and /dev/null for /dev/kvm: the first start, a restart, a
   larger and a smaller size, a volume too small (and the line about the
   disk the operator reads, read by the operator's own code), one that
   fills up, a file at the disk's path that isn't the VM's disk; the seed
   (read back as
   cloud-init's YAML reads it, a key with a character beyond the BMP in
   it) and its authorized_keys command run for real as root
   (tests/fixtures/authorized_keys_cases.py); qemu's command line; the
   readiness check, SIGTERM, a guest that hears only the second
   powerdown, one that won't shut down; what it refuses, and why, in
   /dev/termination-log. Then the real qemu with the entrypoint's whole
   command line, through a shim that swaps KVM for TCG
   (tests/fixtures/qemu_tcg.py): it starts, under its seccomp sandbox,
   answers QMP, and is stopped when nothing powers down.
7. A real boot: the whole image booting the cloud image with KVM
   (--device /dev/kvm, its group added): cloud-init reading the seed, the
   user dev with the key and sudo, the proxy for logins, apt and systemd,
   the proxy CA trusted, the root grown to the disk, readiness on the SSH
   banner, and an ACPI shutdown on SIGTERM; then a second start with
   another key and a larger disk: the old key refused, the new one alone,
   the root grown again, the host key kept. In CI (CI=true) it must run:
   a runner without /dev/kvm, or an unpinned cloud image, fails it.
   Elsewhere it says why it is skipped. VM_BOOT_TCG=1 boots it under TCG
   instead, through the same shim, where there is no KVM.

Every container is memory-capped.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Optional

import harness
from harness import FIXTURES, ROOT, Suite

PLUGIN_CONTEXT = ROOT / "images" / "kvm-plugin"
VM_CONTEXT = ROOT / "images" / "vm"
PLUGIN_IMAGE = os.environ.get("KVM_PLUGIN_IMAGE", "hardcode-kvm-plugin:test")
VM_RUNTIME_IMAGE = os.environ.get("VM_IMAGE", "hardcode-vm:test-runtime")
VM_IMAGE = os.environ.get("VM_IMAGE", "hardcode-vm:test")

# The group and count the chart is rendered with, and the fake kubelet's
# node has.
GROUP = 4242
COUNT = 3

# What the VM is given, and where.
PROXY = "http://hc-test-squid.sandbox.svc.cluster.local:3128"
# A key whose comment has a character beyond the BMP (a key emoji), which
# the seed must carry to cloud-init as it is.
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHardCodeTestKeyHardCodeTestKeyHardCode hardcode-vm-test \U0001f511"
OTHER_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAnotherTestKeyAnotherTestKeyAnotherTe hardcode-vm-rotated"

# The entrypoint's exit codes (images/vm/hardcode_vm.py).
EXIT_SETTINGS, EXIT_KVM, EXIT_IO, EXIT_STOPPED = 78, 69, 74, 75
CERTIFICATE = "-----BEGIN CERTIFICATE-----\nMIIBhardcodetest\n-----END CERTIFICATE-----\n"
BAKED = "/opt/hardcode-vm/ubuntu-26.04-server-cloudimg-amd64.img"

MiB = 1024 * 1024
GiB = 1024 * MiB


class Containers:
    """
    Containers the suite starts with options harness.Docker doesn't have
    (capabilities dropped, a read-only root, devices), each memory-capped;
    the detached ones are removed when the ``with`` block ends.
    """

    def __init__(self) -> None:
        self.names: list[str] = []

    def __enter__(self) -> "Containers":
        return self

    def __exit__(self, *exc_info) -> None:
        if self.names:
            harness.run(["docker", "rm", "--force", *self.names])
        self.names.clear()

    def run(
        self,
        image: str,
        *command: object,
        memory: str,
        options: list[str] = (),
        name: Optional[str] = None,
        timeout: float = 600,
    ) -> harness.Output:
        """
        Run a container: to completion and removed, or, with a *name*,
        detached until the suite is done with it.
        """
        arguments = ["docker", "run", "--memory", memory, "--memory-swap", memory]
        if name is None:
            arguments += ["--rm"]
        else:
            arguments += ["--detach", "--name", name]
            self.names.append(name)

        return harness.run([*arguments, *options, image, *command], timeout=timeout)

    def remove(self, name: str) -> None:
        """
        Remove a detached container now.
        """
        harness.run(["docker", "rm", "--force", name])
        if name in self.names:
            self.names.remove(name)


def build(suite: Suite, tag: str, context: Path, dockerfile: Path, target: Optional[str] = None) -> None:
    """
    Build an image, or stop the suite.
    """
    command = ["docker", "build", "--quiet", "--tag", tag, "--file", dockerfile]
    if target is not None:
        command += ["--target", target]

    built = harness.run([*command, context], timeout=1800)
    suite.require(f"{tag} builds", built.ok, built.tail(30))


def image_config(reference: str) -> dict:
    """
    An image's configuration, as the daemon reports it.
    """
    inspected = harness.run(["docker", "image", "inspect", "--format", "{{json .Config}}", reference])
    return json.loads(inspected.text) if inspected.ok else {}


def unittest_count(output: harness.Output) -> str:
    """
    How many tests unittest says it ran.
    """
    ran = re.search(r"^Ran (\d+) tests?", output.text, re.MULTILINE)
    return ran.group(1) if ran else "?"


def scratch_folder(parent: Path, name: str) -> Path:
    """
    A folder in the scratch directory that the containers' users (root
    without capabilities, 65532, 1000) can all write in.
    """
    folder = parent / name
    folder.mkdir()
    folder.chmod(0o777)
    return folder


def wait_for_log(name: str, text: str, timeout: float) -> bool:
    """
    Whether a container's log says *text* within *timeout* seconds.
    """
    return harness.wait_until(lambda: text in harness.run(["docker", "logs", name]).text, timeout, 0.5)


def events(text: str) -> list[dict]:
    """
    The JSON lines in a container's output.
    """
    found = []
    for line in text.splitlines():
        if line.startswith("{"):
            found.append(json.loads(line))
    return found


# ---------------------------------------------------------------------------
# 1 and 2: the plugin's unit tests, and its image
# ---------------------------------------------------------------------------


def check_plugin_image(suite: Suite, containers: Containers) -> None:
    """
    Build the plugin's image, run its unit tests in it, and check how it is
    put together.
    """
    suite.section(f"the KVM device plugin's unit tests and image ({PLUGIN_IMAGE})")

    if "KVM_PLUGIN_IMAGE" not in os.environ:
        build(suite, PLUGIN_IMAGE, ROOT, PLUGIN_CONTEXT / "Dockerfile")

    tests = containers.run(
        PLUGIN_IMAGE,
        "-m",
        "unittest",
        "discover",
        "-s",
        "/src",
        "-t",
        "/src",
        memory="256m",
        options=["--env", "PYTHONPATH=/src:/app", "--volume", f"{PLUGIN_CONTEXT}:/src:ro", "--entrypoint", "python3"],
    )
    suite.check(f"its unit tests, in its image: {unittest_count(tests)} tests", tests.ok, tests.tail(40))

    config = image_config(PLUGIN_IMAGE)
    suite.check(
        "it runs python3 -m hardcode_kvm, as an unprivileged user unless the pod says otherwise",
        config.get("Entrypoint") == ["python3", "-m", "hardcode_kvm"] and config.get("User") == "65532:65532",
        json.dumps({key: config.get(key) for key in ("Entrypoint", "User")}),
    )

    script = (
        "import importlib.util, api_pb2, grpc, google.protobuf\n"
        "print(api_pb2.DESCRIPTOR.package, sorted(api_pb2.DESCRIPTOR.services_by_name))\n"
        "print('generator' if importlib.util.find_spec('grpc_tools') else 'no generator')\n"
    )
    inside = containers.run(PLUGIN_IMAGE, "-c", script, memory="128m", options=["--entrypoint", "python3"])
    suite.check(
        "it has grpcio, protobuf and the kubelet's API (v1beta1: Registration, DevicePlugin), and not the generator",
        inside.ok and inside.text.splitlines()[-2:] == ["v1beta1 ['DevicePlugin', 'Registration']", "no generator"],
        inside.text,
    )

    # The vendored API, as its header says: unchanged below it.
    proto = (PLUGIN_CONTEXT / "proto" / "api.proto").read_text(encoding="utf-8")
    recorded = re.search(r"^// ([0-9a-f]{64})\):$", proto, re.MULTILINE)
    body = proto[proto.index("// To regenerate") :]
    suite.check(
        "the kubelet's API is vendored unchanged below its header, which says where from (v0.37.3)",
        recorded is not None
        and hashlib.sha256(body.encode("utf-8")).hexdigest() == recorded.group(1)
        and "kubernetes/kubelet/blob/v0.37.3/" in proto
        and (PLUGIN_CONTEXT / "proto" / "LICENSE").read_text(encoding="utf-8").lstrip().startswith("Apache License"),
    )


def chart_containers(group: int = GROUP, count: int = COUNT) -> dict:
    """
    The plugin's containers as the chart renders them, by name.
    """
    # PyYAML comes from the build image; imported here because this file
    # first runs on the workstation, to get into the image.
    import yaml

    rendered = harness.run(
        [
            "helm",
            "template",
            "hc",
            ROOT / "helm" / "hardcode",
            "--show-only",
            "templates/kvm-plugin.yaml",
            "--set",
            "kvm.devicePlugin.enabled=true",
            "--set",
            f"kvm.group={group}",
            "--set",
            f"kvm.devicePlugin.count={count}",
        ]
    )
    if not rendered.ok:
        return {}

    # The template's NetworkPolicy comes first (Helm sorts by kind).
    documents = [document for document in yaml.safe_load_all(rendered.text) if document]
    daemonset = next(document for document in documents if document["kind"] == "DaemonSet")
    return {container["name"]: container for container in daemonset["spec"]["template"]["spec"]["containers"]}


def as_the_chart_runs(container: dict) -> list[str]:
    """
    docker run's options for a container's security settings, as the chart
    gives them: its user, no capabilities, a read-only root, no privilege
    escalation.
    """
    security = container["securityContext"]
    options = ["--user", f"{security['runAsUser']}:{security['runAsGroup']}"]

    if security.get("capabilities", {}).get("drop") == ["ALL"]:
        options += ["--cap-drop", "ALL"]
    if security.get("readOnlyRootFilesystem"):
        options += ["--read-only"]
    if security.get("allowPrivilegeEscalation") is False:
        options += ["--security-opt", "no-new-privileges"]

    return options


# ---------------------------------------------------------------------------
# 3: the probe
# ---------------------------------------------------------------------------


def host_kvm(containers: Containers) -> Optional[dict]:
    """
    The Docker host's /dev/kvm, as stat sees it (its type, device numbers
    in hex, group), or None when it has none.
    """
    looked = containers.run(
        harness.BUILD_IMAGE,
        "stat",
        "-c",
        "%F %t:%T %g",
        "/hostdev/kvm",
        memory="64m",
        options=["--volume", "/dev:/hostdev:ro"],
    )
    if not looked.ok:
        return None

    kind, numbers, group = looked.text.strip().rsplit(" ", 2)
    return {"kind": kind, "numbers": numbers, "group": int(group)}


def run_probe(suite: Suite, containers: Containers, scratch: Path, case: str, mounts: list[str]) -> dict:
    """
    The probe, as the chart runs it, with *mounts* for the node's /dev:
    its first report, and its log.
    """
    probe = chart_containers()["probe"]
    report = scratch_folder(scratch, f"report-{case}")
    name = f"hc-vm-probe-{secrets.token_hex(3)}"

    options = as_the_chart_runs(probe) + ["--volume", f"{report}:/run/hardcode-kvm"]
    for mount in mounts:
        options += ["--volume", mount]

    started = containers.run(PLUGIN_IMAGE, *probe["args"], memory="48m", options=options, name=name)
    suite.require(f"the probe starts ({case})", started.ok, started.text)

    written = harness.wait_until(lambda: (report / "node.json").exists(), 20, 0.5)
    log = harness.run(["docker", "logs", name]).text
    containers.remove(name)
    suite.require(f"the probe reports ({case})", written, log)

    return {"report": json.loads((report / "node.json").read_text(encoding="utf-8")), "log": log}


def check_probe(suite: Suite, containers: Containers, scratch: Path) -> None:
    """
    The probe on a node without /dev/kvm, with another device at that path,
    and on the Docker host's own /dev/kvm.
    """
    suite.section("the probe, as the chart runs it")

    containers_in_chart = chart_containers()
    suite.require("the chart renders the plugin's DaemonSet", set(containers_in_chart) == {"plugin", "probe"})

    empty = scratch_folder(scratch, "dev-without-kvm")
    seen = run_probe(suite, containers, scratch, "no kvm", [f"{empty}:/host/dev:ro"])
    suite.check(
        "a node without /dev/kvm: the report says so, and so does the log",
        seen["report"].get("exists") is False
        and not seen["report"].get("error")
        and "probe: no /dev/kvm" in seen["log"]
        and isinstance(seen["report"].get("checked"), float),
        json.dumps(seen),
    )

    seen = run_probe(suite, containers, scratch, "another device", ["/dev/null:/host/dev/kvm:ro"])
    suite.check(
        "another device at /dev/kvm (here /dev/null): reported as it is, device 1:3",
        seen["report"].get("character") is True
        and (seen["report"].get("major"), seen["report"].get("minor")) == (1, 3)
        and "probe: /dev/kvm is device 1:3" in seen["log"],
        json.dumps(seen),
    )

    kvm = host_kvm(containers)
    if kvm is None:
        suite.note("skipped: the Docker host has no /dev/kvm, to show the probe the real device")
        return

    seen = run_probe(suite, containers, scratch, "the host's kvm", ["/dev/kvm:/host/dev/kvm:ro"])
    suite.check(
        f"the Docker host's /dev/kvm: KVM's device, 10:232, of group {kvm['group']}",
        (seen["report"].get("major"), seen["report"].get("minor")) == (10, 232)
        and seen["report"].get("gid") == kvm["group"],
        json.dumps(seen),
    )


# ---------------------------------------------------------------------------
# 4: the plugin and a kubelet
# ---------------------------------------------------------------------------


def check_kubelet(suite: Suite, containers: Containers, scratch: Path) -> None:
    """
    The plugin's serve, as the chart runs it, through a kubelet's life with
    it; then stopped.
    """
    suite.section("the plugin and a kubelet, over Unix sockets (tests/fixtures/fake_kubelet.py)")

    plugins = scratch_folder(scratch, "device-plugins")
    report = scratch_folder(scratch, "report-kubelet")
    token = secrets.token_hex(3)
    kubelet, serve = f"hc-vm-kubelet-{token}", f"hc-vm-serve-{token}"

    started = containers.run(
        PLUGIN_IMAGE,
        "/fixtures/fake_kubelet.py",
        "/plugins",
        "/report/node.json",
        GROUP,
        memory="128m",
        name=kubelet,
        options=[
            "--user",
            "0:0",
            "--cap-drop",
            "ALL",
            "--entrypoint",
            "python3",
            "--volume",
            f"{plugins}:/plugins",
            "--volume",
            f"{report}:/report",
            "--volume",
            f"{FIXTURES}:/fixtures:ro",
        ],
    )
    suite.require("the kubelet starts", started.ok, started.text)

    plugin = chart_containers()["plugin"]
    options = as_the_chart_runs(plugin) + [
        "--volume",
        f"{plugins}:/var/lib/kubelet/device-plugins",
        "--volume",
        f"{report}:/run/hardcode-kvm:ro",
    ]
    started = containers.run(PLUGIN_IMAGE, *plugin["args"], memory="128m", name=serve, options=options)
    suite.require("the plugin starts, as root with no capabilities and a read-only root", started.ok, started.text)

    waited = harness.run(["docker", "wait", kubelet], timeout=300)
    seen = events(harness.run(["docker", "logs", kubelet]).text)
    said = harness.run(["docker", "logs", serve]).text
    suite.require(
        "the kubelet goes through its life with the plugin",
        waited.ok and waited.text.strip() == "0" and seen[-1:] == [{"event": "done"}],
        json.dumps(seen, indent=1) + "\n" + said,
    )

    def step(event: str, name: str = "") -> dict:
        return next((item for item in seen if item["event"] == event and item.get("step", "") == name), {})

    registrations = [item for item in seen if item["event"] == "registered"]
    suite.check(
        "it registers as hardcode-app.github.io/kvm (v1beta1, at hardcode-kvm.sock), needing no optional call",
        len(registrations) == 6
        and all(
            item["version"] == "v1beta1"
            and item["endpoint"] == "hardcode-kvm.sock"
            and item["resource"] == "hardcode-app.github.io/kvm"
            and item["options"] == {"pre_start_required": False, "get_preferred_allocation_available": False}
            for item in registrations
        )
        and step("options").get("pre_start_required") is False,
        json.dumps(registrations),
    )

    healthy = [[f"kvm-{index}", "Healthy"] for index in range(COUNT)]
    suite.check(
        f"its list: {COUNT} devices, healthy, while the node's /dev/kvm can be used",
        step("devices", "first").get("devices") == healthy,
        json.dumps(step("devices", "first")),
    )

    only_kvm = {"devices": [["/dev/kvm", "/dev/kvm", "rw"]], "mounts": 0, "envs": 0, "annotations": 0, "cdi_devices": 0}
    suite.check(
        "Allocate gives each container /dev/kvm, read-write, and nothing else",
        step("allocated", "one container").get("containers") == [only_kvm]
        and step("allocated", "two containers").get("containers") == [only_kvm, only_kvm],
        json.dumps([step("allocated", "one container"), step("allocated", "two containers")]),
    )
    suite.check(
        "...and refuses a device it doesn't have",
        step("refused", "unknown").get("code") == "INVALID_ARGUMENT",
        json.dumps(step("refused", "unknown")),
    )

    gone = step("refused", "kvm gone")
    suite.check(
        "when the node's /dev/kvm goes, it sends an empty list, refuses Allocate and says why",
        step("devices", "kvm gone").get("devices") == []
        and gone.get("code") == "FAILED_PRECONDITION"
        and "this node has no /dev/kvm" in gone.get("details", "")
        and "advertising none: this node has no /dev/kvm" in said,
        json.dumps([step("devices", "kvm gone"), gone]) + "\n" + said,
    )
    suite.check(
        "...and the devices again when it is back",
        step("devices", "kvm back").get("devices") == healthy
        and said.count(f"advertising {COUNT} devices: the node's /dev/kvm is KVM's device, of group {GROUP}") == 2,
        said,
    )
    suite.check(
        "when the kubelet stops watching the list without restarting, it registers again after its grace",
        step("devices", "after the watch was dropped").get("devices") == healthy
        and "the kubelet hasn't watched the list for 10 seconds: registering again" in said,
        said,
    )
    suite.check(
        "after a kubelet restart (every socket removed, the kubelet's made anew) it registers again",
        step("devices", "after the restart").get("devices") == healthy and "the kubelet has restarted" in said,
        said,
    )

    # A kubelet that takes the registration and doesn't watch: asked 10,
    # 20 and 40 seconds apart, said once in the log.
    unwatched = next((item["at"] for item in seen if item["event"] == "unwatched"), 0)
    times = [item["at"] for item in registrations[-3:]]
    gaps = [later - earlier for earlier, later in zip([unwatched, *times], times)]
    suite.check(
        "a kubelet that takes the registration and never watches is asked again after 10, 20, then 40 seconds",
        len(gaps) == 3
        and 9 <= gaps[0] <= 14
        and 18 <= gaps[1] <= 25
        and 37 <= gaps[2] <= 46
        and step("devices", "after backing off").get("devices") == healthy,
        f"seconds between: {gaps}",
    )
    suite.check(
        "...and the log says so once an episode, not at each registration",
        said.count("the kubelet hasn't watched the list for 10 seconds") == 2
        and said.count("registered with the kubelet as hardcode-app.github.io/kvm") == 4,
        said,
    )

    stopped = harness.run(["docker", "stop", "--time", "10", serve], timeout=60)
    code = harness.run(["docker", "inspect", "--format", "{{.State.ExitCode}}", serve]).text.strip()
    said = harness.run(["docker", "logs", serve]).text
    suite.check(
        "on SIGTERM it stops, and takes its socket with it",
        stopped.ok
        and code == "0"
        and said.rstrip().endswith("stopped")
        and not (plugins / "hardcode-kvm.sock").exists(),
        f"exit {code}\n{said}",
    )


# ---------------------------------------------------------------------------
# 5 and 6: the VM's unit tests, and its entrypoint
# ---------------------------------------------------------------------------


class VmWorld:
    """
    What the VM container is given: its volume, scratch folder, key and
    CA, the stand-in cloud image, and the fake qemu.
    """

    def __init__(self, suite: Suite, containers: Containers, scratch: Path):
        self.containers = containers
        self.scratch = scratch
        self.volume = scratch_folder(scratch, "volume")

        keys = scratch_folder(scratch, "ssh")
        (keys / "authorized_keys").write_text(f"{KEY}\n", encoding="utf-8")
        (keys / "authorized_keys").chmod(0o644)
        self.keys = keys

        ca = scratch_folder(scratch, "proxy-ca")
        (ca / "ca.pem").write_text(CERTIFICATE, encoding="utf-8")
        (ca / "ca.pem").chmod(0o644)
        self.ca = ca

        # The cloud image's stand-in: a 64 MiB qcow2, made by the image's
        # own qemu-img.
        baked = scratch_folder(scratch, "baked")
        made = containers.run(
            VM_RUNTIME_IMAGE,
            "create",
            "-q",
            "-f",
            "qcow2",
            "/baked/cloud.img",
            "64M",
            memory="128m",
            options=["--entrypoint", "qemu-img", "--volume", f"{baked}:/baked"],
        )
        suite.require("a qcow2 stands in for the cloud image", made.ok, made.text)
        self.baked = baked / "cloud.img"

    def options(
        self,
        runtime: Path,
        kvm: bool = True,
        volume: Optional[list[str]] = None,
        qemu: str = "fake_qemu.py",
        keys: Optional[Path] = None,
        **environment,
    ) -> list[str]:
        """
        docker run's options for the VM container: as the operator would
        run it, with *qemu* (a fixture: the fake, or the TCG shim) ahead of
        the real one, and runtime/termination-log as /dev/termination-log.
        *volume* is the disk's volume, when it isn't the suite's folder.
        """
        termination = runtime / "termination-log"
        termination.write_text("", encoding="utf-8")
        termination.chmod(0o666)

        settings = {
            "CPUS": "2",
            "MEMORY": "1Gi",
            "SIZE": "1Gi",
            "PROXY_URL": PROXY,
            "SHUTDOWN_SECONDS": "5",
            "FAKE_QEMU_RECORD": "/run/hardcode-vm/qemu-command.json",
            **environment,
        }

        options = ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
        for name, value in settings.items():
            options += ["--env", f"{name}={value}"]

        options += volume or ["--volume", f"{self.volume}:/var/lib/hardcode-vm"]
        options += [
            "--volume",
            f"{runtime}:/run/hardcode-vm",
            "--volume",
            f"{keys or self.keys}:/etc/hardcode-vm/ssh:ro",
            "--volume",
            f"{self.ca}:/etc/hardcode-vm/proxy-ca:ro",
            "--volume",
            f"{self.baked}:{BAKED}:ro",
            "--volume",
            f"{FIXTURES / qemu}:/usr/local/bin/qemu-system-x86_64:ro",
            "--volume",
            f"{termination}:/dev/termination-log",
        ]
        if kvm:
            options += ["--volume", "/dev/null:/dev/kvm"]

        return options

    def start(
        self,
        case: str,
        kvm: bool = True,
        volume: Optional[list[str]] = None,
        keys: Optional[Path] = None,
        **environment,
    ) -> tuple[harness.Output, Path]:
        """
        Run the VM container to its end, its guest powering itself off at
        once; what it said, and its scratch folder (termination-log in it
        is what the kubelet would have read).
        """
        runtime = scratch_folder(self.scratch, f"run-{case}")
        environment.setdefault("FAKE_QEMU_POWER_OFF", "1")
        options = self.options(runtime, kvm, volume, keys=keys, **environment)

        return self.containers.run(VM_RUNTIME_IMAGE, memory="512m", options=options, timeout=120), runtime

    def disk_size(self) -> int:
        """
        The disk's virtual size, as the image's qemu-img reads it; 0 when
        it can't.
        """
        read = self.containers.run(
            VM_RUNTIME_IMAGE,
            "info",
            "--output=json",
            "/volume/disk.qcow2",
            memory="128m",
            options=["--entrypoint", "qemu-img", "--volume", f"{self.volume}:/volume:ro"],
        )
        return json.loads(read.text)["virtual-size"] if read.ok else 0


def setuid_files(image: str) -> tuple[list[str], str]:
    """
    Every file and folder in *image* with a setuid or setgid bit, read from
    its whole filesystem as `docker export` gives it (as root sees it, which
    a find in the container, as its uid 1000, wouldn't); and what went
    wrong, if anything did.
    """
    created = harness.run(["docker", "create", "--memory", "64m", "--memory-swap", "64m", image])
    if not created.ok:
        return [], created.tail(10)

    container = created.text.strip().splitlines()[-1]
    try:
        exported = subprocess.Popen(["docker", "export", container], stdout=subprocess.PIPE)
        found = []
        with tarfile.open(fileobj=exported.stdout, mode="r|") as archive:
            for member in archive:
                if member.mode & 0o6000:
                    found.append(f"/{member.name} ({member.mode:o})")
        exported.wait()
        return found, "" if exported.returncode == 0 else f"docker export ended with {exported.returncode}"
    finally:
        harness.run(["docker", "rm", "--force", container])


def check_vm_image(suite: Suite, containers: Containers) -> None:
    """
    The VM's unit tests, on both Pythons; and its image, put together.
    """
    suite.section(f"the VM's unit tests and image ({VM_RUNTIME_IMAGE})")
    harness.run_unittests(suite, "its unit tests, on the build image's Python", VM_CONTEXT, VM_CONTEXT)

    if "VM_IMAGE" not in os.environ:
        build(suite, VM_RUNTIME_IMAGE, VM_CONTEXT, VM_CONTEXT / "Dockerfile", target="runtime")

    tests = containers.run(
        VM_RUNTIME_IMAGE,
        "-m",
        "unittest",
        "discover",
        "-s",
        "/src",
        "-t",
        "/src",
        memory="256m",
        options=["--volume", f"{VM_CONTEXT}:/src:ro", "--entrypoint", "python3"],
    )
    suite.check(f"its unit tests, on the VM image's Python: {unittest_count(tests)} tests", tests.ok, tests.tail(40))

    config = image_config(VM_RUNTIME_IMAGE)
    suite.check(
        "it runs hardcode-vm, as uid 1000",
        config.get("Entrypoint") == ["/usr/local/bin/hardcode-vm"] and config.get("User") == "1000:1000",
        json.dumps({key: config.get(key) for key in ("Entrypoint", "User")}),
    )

    tools = containers.run(
        VM_RUNTIME_IMAGE,
        "-c",
        "for tool in qemu-system-x86_64 qemu-img cloud-localds isoinfo python3; do command -v $tool; done",
        memory="64m",
        options=["--entrypoint", "sh"],
    )
    suite.check(
        "it has qemu for x86, qemu-img, cloud-localds and python3, from the archive",
        tools.ok and len(tools.text.split()) == 5 and "/usr/local" not in tools.text,
        tools.text,
    )

    # In the chart's privileged fallback nothing stops a setuid program
    # raising uid 1000 to root (allowPrivilegeEscalation can't be false).
    found, problem = setuid_files(VM_RUNTIME_IMAGE)
    suite.check(
        "no file or folder in it is setuid or setgid",
        not found and not problem,
        problem or "\n".join(found[:20]),
    )


# The guest disks whose volumes are made as ext4 filesystems: the smallest
# the sidecar takes, the edges of mke2fs's journal sizes (16 GiB, 128 GiB),
# the chart's default and a large one.
EXT4_SIZES = ("1Gi", "2Gi", "15Gi", "16Gi", "50Gi", "127Gi", "128Gi", "1Ti")


def ext4_free(volume: int, folder: Path) -> tuple[int, str]:
    """
    What an unprivileged user may use of an ext4 filesystem that mke2fs
    makes with its defaults on a volume of *volume* bytes (a sparse file
    in *folder*), as the kernel's statfs reports it (f_bavail); or 0 and
    what went wrong.

    Read from the new filesystem's superblock, as ext4_statfs works it
    out: its free blocks, less those reserved for root, less the kernel's
    own reserve against running out (the smaller of 2% of the blocks and
    4096). Nothing is mounted: that needs privileges the suite hasn't got.
    """
    image = folder / "volume.img"
    with image.open("wb") as handle:
        handle.truncate(volume)

    try:
        # Lazy initialisation and no discard: what mke2fs writes, not what
        # it counts.
        made = harness.run(
            ["mkfs.ext4", "-q", "-F", "-E", "lazy_itable_init=1,lazy_journal_init=1,nodiscard", image],
        )
        if not made.ok:
            return 0, made.tail(10)

        header = harness.run(["dumpe2fs", "-h", image])
        if not header.ok:
            return 0, header.tail(10)
    finally:
        image.unlink()

    def field(name: str) -> int:
        found = re.search(rf"^{name}:\s+(\d+)$", header.text, re.MULTILINE)
        return int(found.group(1)) if found else 0

    blocks = field("Block count")
    kernel_reserve = min(blocks // 50, 4096)
    free_blocks = field("Free blocks") - field("Reserved block count") - kernel_reserve

    return free_blocks * field("Block size"), ""


def check_disk_volume(suite: Suite, scratch: Path) -> None:
    """
    The volume the operator makes for the disk (manifests.vm_disk_size),
    made an ext4 filesystem as mke2fs makes it by default, has room for the
    whole disk by the sidecar's own reckoning (hardcode_vm.room), at every
    size in EXT4_SIZES; and the volume without the filesystem's share
    would not have.
    """
    suite.section("the VM's disk: an ext4 volume as the operator sizes it")

    sys.path[:0] = [str(ROOT / "cli"), str(ROOT / "admin"), str(VM_CONTEXT)]
    import hardcode_vm
    from hardcode_admin import manifests

    folder = scratch_folder(scratch, "ext4")
    paths = hardcode_vm.Paths(baked=folder / "baked.img", volume=folder, runtime=folder)

    def room(volume: int) -> tuple[int, str]:
        """
        The disk the sidecar would make on that volume, and what went wrong.
        """
        free, problem = ext4_free(volume, folder)
        if problem:
            return 0, problem

        statvfs = os.statvfs_result((4096, 4096, 0, 0, free // 4096, 0, 0, 0, 0, 255))
        return hardcode_vm.room(paths, folder / "disk.qcow2", statvfs=lambda _: statvfs), ""

    for size in EXT4_SIZES:
        volume = manifests.vm_disk_size(size)
        wanted = int(manifests.quantity_bytes(size))
        disk, problem = room(int(manifests.quantity_bytes(volume)))
        suite.check(
            f"a {size} disk on its volume ({volume}, ext4): room for {disk / GiB:.2f} GiB",
            not problem and disk >= wanted,
            problem or f"{disk} bytes for a {wanted}-byte disk",
        )

    # The volume as it was sized before: the disk and the sidecar's
    # headroom alone, which ext4 leaves too little of.
    wanted = 50 * GiB
    disk, problem = room(int(wanted * 1.005) + 64 * MiB)
    suite.check(
        f"without the filesystem's share, a 50Gi disk would get {disk / GiB:.2f} GiB",
        not problem and disk < wanted,
        problem,
    )


def check_disk(suite: Suite, world: VmWorld) -> Path:
    """
    The disk through a profile's life: made, kept, grown, never shrunk, and
    kept to what its volume holds. The first start's scratch folder.
    """
    suite.section("the VM's entrypoint: the disk")

    ran, first = world.start("first")
    suite.require("the first start runs to its end", ran.ok, ran.tail(30))
    suite.check(
        "the first start copies the cloud image to the volume and resizes it to SIZE",
        "first start: copying the cloud image" in ran.text
        and "the disk grew from 0.1 GiB to 1.0 GiB" in ran.text
        and world.disk_size() == GiB
        and not (world.volume / "disk.qcow2.partial").exists(),
        ran.text,
    )

    before = (world.volume / "disk.qcow2").stat().st_mtime_ns
    ran, _ = world.start("again")
    suite.check(
        "a restart with the same SIZE leaves the disk as it is",
        ran.ok
        and "the disk is 1.0 GiB, as asked" in ran.text
        and "first start" not in ran.text
        and (world.volume / "disk.qcow2").stat().st_mtime_ns == before
        and world.disk_size() == GiB,
        ran.text,
    )

    ran, _ = world.start("larger", SIZE="2Gi")
    suite.check(
        "a larger SIZE grows it at the next start",
        ran.ok and "the disk grew from 1.0 GiB to 2.0 GiB" in ran.text and world.disk_size() == 2 * GiB,
        ran.text,
    )

    ran, _ = world.start("smaller", SIZE="1Gi")
    suite.check(
        "a smaller SIZE never shrinks it, and the log says so",
        ran.ok and "a disk never shrinks, so it stays 2.0 GiB" in ran.text and world.disk_size() == 2 * GiB,
        ran.text,
    )

    foreign = scratch_folder(world.scratch, "foreign-volume")
    (foreign / "disk.qcow2").write_bytes(b"\0" * 65536)
    (foreign / "disk.qcow2").chmod(0o666)
    ran, runtime = world.start("foreign", volume=["--volume", f"{foreign}:/var/lib/hardcode-vm"])
    said = (runtime / "termination-log").read_text(encoding="utf-8")
    suite.check(
        "a file at the disk's path that isn't the VM's qcow2 disk is never probed as another kind: it stops "
        f"({EXIT_IO}), saying so where the kubelet looks",
        ran.code == EXIT_IO and "as the VM's qcow2 disk" in said and "Traceback" not in ran.text,
        f"exit {ran.code}\n{said}\n{ran.text}",
    )

    ran, runtime = world.start(
        "full volume",
        volume=["--mount", "type=tmpfs,destination=/var/lib/hardcode-vm,tmpfs-size=65536,tmpfs-mode=1777"],
    )
    said = (runtime / "termination-log").read_text(encoding="utf-8")
    suite.check(
        f"a volume that fills up during the first copy: it stops ({EXIT_IO}) with the reason, no traceback",
        ran.code == EXIT_IO
        and "can't be copied to the disk's volume" in said
        and "No space left on device" in said
        and "Traceback" not in ran.text,
        f"exit {ran.code}\n{said}\n{ran.text}",
    )

    ran, _ = world.start(
        "small volume",
        SIZE="10Gi",
        volume=["--mount", "type=tmpfs,destination=/var/lib/hardcode-vm,tmpfs-size=536870912,tmpfs-mode=1777"],
    )
    suite.check(
        "a volume too small for SIZE keeps the disk to what it holds, and says so",
        ran.ok
        and "the volume has room for a disk of 0.4 GiB, not the 10.0 GiB SIZE asks for" in ran.text
        and "the disk grew from 0.1 GiB to 0.4 GiB" in ran.text,
        ran.text,
    )

    # The operator reads that from the head of the log, as it is written:
    # the container's own output, from its first line (docker run's, before
    # it, aren't in a pod's log).
    sys.path[:0] = [str(ROOT / "cli"), str(ROOT / "admin")]
    from hardcode_admin.operator import vm_disk_from_log

    start = ran.text.find("[vm] ")
    said = vm_disk_from_log(ran.text[start:] if start >= 0 else "")
    suite.check(
        "the operator reads the disk's size and SIZE from the log: a 0.4 GiB disk of the 10 GiB asked",
        said is not None and said[1] == 10 * GiB and 0.3 * GiB < said[0] < 0.5 * GiB,
        f"{said}\n{ran.tail(10)}",
    )

    return first


def iso_volume_id(path: Path) -> str:
    """
    An ISO 9660 filesystem's volume identifier, from its primary volume
    descriptor (sector 16); "" when *path* isn't one.
    """
    with path.open("rb") as file:
        file.seek(16 * 2048)
        descriptor = file.read(2048)

    if descriptor[1:6] != b"CD001":
        return ""

    return descriptor[40:72].decode("ascii", "replace").strip()


def check_seed(suite: Suite, world: VmWorld, runtime: Path) -> None:
    """
    The seed the first start made, and qemu's command line.
    """
    suite.section("the VM's entrypoint: the seed and qemu's command line")

    user_data = (runtime / "user-data").read_text(encoding="utf-8")
    config = json.loads(user_data.split("\n", 1)[1]) if user_data.startswith("#cloud-config\n") else {}
    meta = json.loads((runtime / "meta-data").read_text(encoding="utf-8"))
    files = {item["path"]: item["content"] for item in config.get("write_files", [])}
    user = (config.get("users") or [{}])[0]

    suite.check(
        "the seed is an ISO 9660 filesystem labelled cidata (cloud-init's NoCloud)",
        iso_volume_id(runtime / "seed.img") == "cidata",
        iso_volume_id(runtime / "seed.img"),
    )

    packed = world.containers.run(
        VM_RUNTIME_IMAGE,
        "-R",
        "-i",
        "/run/hardcode-vm/seed.img",
        "-x",
        "/user-data",
        memory="64m",
        options=["--entrypoint", "isoinfo", "--volume", f"{runtime}:/run/hardcode-vm:ro"],
    )
    suite.check("...holding the user-data the entrypoint wrote", packed.ok and packed.text == user_data, packed.text)

    # cloud-init reads the user-data as YAML (PyYAML): the key, with its
    # character beyond the BMP, must come out of it as it went in.
    import yaml

    read = yaml.safe_load(user_data)
    suite.check(
        "the user-data reads as cloud-init's YAML reads it, a key with a character beyond the BMP intact",
        read == config and read["users"][0]["ssh_authorized_keys"] == [KEY] and "\\ud83d" not in user_data,
        user_data[:2000],
    )

    suite.check(
        "the user dev, with the profile's key, passwordless sudo, no password; no root or password logins",
        user.get("name") == "dev"
        and user.get("ssh_authorized_keys") == [KEY]
        and user.get("lock_passwd") is True
        and user.get("sudo") == "ALL=(ALL) NOPASSWD:ALL"
        and len(config["users"]) == 1
        and config.get("disable_root") is True
        and config.get("ssh_pwauth") is False,
        json.dumps(config, indent=1),
    )
    suite.check(
        "the proxy CA trusted, as ca_certs",
        config.get("ca_certs") == {"trusted": [CERTIFICATE]},
        json.dumps(config.get("ca_certs")),
    )
    suite.check(
        "apt through the proxy, to archive.ubuntu.com and security.ubuntu.com",
        config.get("apt", {}).get("http_proxy") == PROXY
        and config.get("apt", {}).get("https_proxy") == PROXY
        and config["apt"]["primary"][0]["uri"] == "http://archive.ubuntu.com/ubuntu"
        and config["apt"]["security"][0]["uri"] == "http://security.ubuntu.com/ubuntu",
        json.dumps(config.get("apt")),
    )
    suite.check(
        "everything else through the proxy: /etc/environment and systemd's default environment",
        f'https_proxy="{PROXY}"' in files.get("/etc/environment", "")
        and f'"HTTPS_PROXY={PROXY}"' in files.get("/etc/systemd/system.conf.d/90-hardcode-proxy.conf", ""),
        json.dumps(files, indent=1),
    )
    suite.check(
        "growpart takes the root partition to the disk; the host keys stay; the instance is the settings' hash",
        config.get("growpart") == {"mode": "auto", "devices": ["/"]}
        and config.get("ssh_deletekeys") is False
        and re.fullmatch(r"hardcode-[0-9a-f]{16}", meta.get("instance-id", "")) is not None
        and meta.get("local-hostname") == "vm",
        json.dumps(meta),
    )

    check_authorized_keys(suite, world, runtime)

    command = json.loads((runtime / "qemu-command.json").read_text(encoding="utf-8"))
    text = " ".join(command)
    wanted = [
        "-enable-kvm -machine q35 -cpu host -smp 2 -m 1024M",
        "-nodefaults -no-user-config -display none -serial stdio -monitor none",
        "-drive file=/var/lib/hardcode-vm/disk.qcow2,format=qcow2,if=virtio,discard=unmap",
        "-drive file=/run/hardcode-vm/seed.img,format=raw,if=virtio,readonly=on",
        "-netdev user,id=net0,hostfwd=tcp:127.0.0.1:2222-:22",
        "-device virtio-net-pci,netdev=net0,romfile=",
        "-qmp unix:/run/hardcode-vm/qmp.sock,server=on,wait=off",
        "-sandbox on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny",
    ]
    suite.check(
        "qemu: KVM and the host's CPU, the disk and the seed as virtio drives, user-mode networking with SSH on "
        "127.0.0.1:2222 alone, QMP on its socket, its seccomp sandbox",
        all(part in text for part in wanted),
        text,
    )


def check_authorized_keys(suite: Suite, world: VmWorld, runtime: Path) -> None:
    """
    The seed's authorized_keys command, run for real as root in an Ubuntu
    container (tests/fixtures/authorized_keys_cases.py): nothing before the
    user exists, exactly the seed's keys after, and exactly the new seed's
    after the profile's key changed, a key added by hand gone too.
    """
    # The second seed, with another key: what the entrypoint writes for it.
    sys.path.insert(0, str(VM_CONTEXT))
    import hardcode_vm

    seeds = scratch_folder(world.scratch, "seeds")
    (seeds / "first").write_bytes((runtime / "user-data").read_bytes())
    rotated, _ = hardcode_vm.seed_files([OTHER_KEY], [CERTIFICATE], PROXY)
    (seeds / "second").write_text(rotated, encoding="utf-8")
    for seed in ("first", "second"):
        (seeds / seed).chmod(0o644)

    ran = world.containers.run(
        harness.BUILD_IMAGE,
        "/fixtures/authorized_keys_cases.py",
        "/seeds/first",
        "/seeds/second",
        memory="128m",
        options=["--volume", f"{FIXTURES}:/fixtures:ro", "--volume", f"{seeds}:/seeds:ro", "--entrypoint", "python3"],
    )
    cases = {item.pop("case"): item for item in events(ran.text)}

    suite.check(
        "the keys command, on the first boot before the user exists, leaves it to cloud-init's users:",
        cases.get("before the user") == {"exit": 0, "wrote": False},
        ran.text,
    )
    first = cases.get("first", {})
    suite.check(
        "...then makes authorized_keys exactly the seed's key, dev's and 0600, in dev's 0700 .ssh",
        first.get("exit") == 0
        and first.get("file") == {"mode": "0o600", "owner": "dev", "text": f"{KEY}\n"}
        and first.get("folder") == {"mode": "0o700", "owner": "dev"},
        ran.text,
    )
    suite.check(
        "...and at a start after the profile's key changed, exactly the new key: the old one, and one added by "
        "hand, gone",
        cases.get("rotated", {}).get("file") == {"mode": "0o600", "owner": "dev", "text": f"{OTHER_KEY}\n"},
        ran.text,
    )


def check_running(suite: Suite, world: VmWorld) -> None:
    """
    The readiness check, SIGTERM, and a guest that won't shut down.
    """
    suite.section("the VM's entrypoint: readiness and shutdown")

    runtime = scratch_folder(world.scratch, "run-ready")
    name = f"hc-vm-guest-{secrets.token_hex(3)}"
    options = world.options(runtime, FAKE_QEMU_BOOT_SECONDS="6")
    started = world.containers.run(VM_RUNTIME_IMAGE, memory="512m", options=options, name=name)
    suite.require(
        "the VM starts",
        started.ok and wait_for_log(name, "fake qemu: running", 60),
        started.text + harness.run(["docker", "logs", name]).text,
    )

    early = harness.run(["docker", "exec", name, "hardcode-vm", "ready"])
    suite.check(
        "not ready while the forwarded port only takes connections and closes them (the guest is booting)",
        not early.ok and "no SSH server answered" in early.text,
        early.text,
    )

    booted = wait_for_log(name, "the guest has booted", 30)
    late = harness.run(["docker", "exec", name, "hardcode-vm", "ready"])
    suite.check(
        "ready once the guest's SSH server answers with its banner",
        booted and late.ok and "the guest's SSH server answers: SSH-2.0-" in late.text,
        late.text,
    )

    begun = time.monotonic()
    harness.run(["docker", "kill", "--signal", "TERM", name])
    waited = harness.run(["docker", "wait", name], timeout=60)
    log = harness.run(["docker", "logs", name]).text
    suite.check(
        "SIGTERM asks the guest to shut down over QMP, waits for it, and ends cleanly",
        waited.text.strip() == "0"
        and time.monotonic() - begun < 20
        and "asking the guest to shut down (system_powerdown)" in log
        and "fake qemu: QMP system_powerdown" in log
        and "the guest shut down cleanly" in log,
        log,
    )
    world.containers.remove(name)

    runtime = scratch_folder(world.scratch, "run-late")
    name = f"hc-vm-late-{secrets.token_hex(3)}"
    options = world.options(runtime, FAKE_QEMU_POWERDOWN_AFTER="2", SHUTDOWN_SECONDS="30")
    started = world.containers.run(VM_RUNTIME_IMAGE, memory="512m", options=options, name=name)
    suite.require(
        "the VM starts, its guest deaf to the first powerdown",
        started.ok and wait_for_log(name, "fake qemu: running", 60),
    )

    harness.run(["docker", "kill", "--signal", "TERM", name])
    waited = harness.run(["docker", "wait", name], timeout=60)
    log = harness.run(["docker", "logs", name]).text
    suite.check(
        "a guest that doesn't hear the first powerdown (in its firmware, early in its boot) is asked again, and "
        "shuts down cleanly",
        waited.text.strip() == "0"
        and log.count("fake qemu: QMP system_powerdown") == 2
        and "asking again every 5 seconds" in log
        and "the guest shut down cleanly" in log,
        log,
    )
    world.containers.remove(name)

    runtime = scratch_folder(world.scratch, "run-stubborn")
    name = f"hc-vm-stubborn-{secrets.token_hex(3)}"
    options = world.options(runtime, FAKE_QEMU_IGNORE_POWERDOWN="1", SHUTDOWN_SECONDS="2")
    started = world.containers.run(VM_RUNTIME_IMAGE, memory="512m", options=options, name=name)
    suite.require("the VM starts again", started.ok and wait_for_log(name, "fake qemu: running", 60))

    harness.run(["docker", "kill", "--signal", "TERM", name])
    waited = harness.run(["docker", "wait", name], timeout=60)
    log = harness.run(["docker", "logs", name]).text
    suite.check(
        f"a guest that doesn't shut down in SHUTDOWN_SECONDS, asked again and again, has qemu stopped ({EXIT_STOPPED})",
        waited.text.strip() == str(EXIT_STOPPED)
        and log.count("fake qemu: QMP system_powerdown") >= 1
        and "the guest didn't shut down in 2 seconds: stopping qemu" in log
        and "fake qemu: terminated" in log,
        log,
    )
    world.containers.remove(name)


def check_refusals(suite: Suite, world: VmWorld) -> None:
    """
    What the entrypoint won't start without, said in words.
    """
    suite.section("the VM's entrypoint: what it refuses")

    ran, runtime = world.start("no kvm", kvm=False)
    said = (runtime / "termination-log").read_text(encoding="utf-8")
    suite.check(
        f"no /dev/kvm: it stops ({EXIT_KVM}) and says the pod has no KVM, in its log and where the kubelet looks",
        ran.code == EXIT_KVM
        and "there is no /dev/kvm in this container" in ran.text
        and "there is no /dev/kvm in this container" in said,
        f"{ran.text}\n{said}",
    )

    ran, runtime = world.start("bad size", SIZE="lots")
    suite.check(
        f"a SIZE that isn't one: it stops ({EXIT_SETTINGS}) and says so",
        ran.code == EXIT_SETTINGS and "SIZE is a size" in (runtime / "termination-log").read_text(encoding="utf-8"),
        ran.text,
    )

    latin = scratch_folder(world.scratch, "ssh-latin-1")
    (latin / "authorized_keys").write_bytes(b"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHardCode caf\xe9\n")
    (latin / "authorized_keys").chmod(0o644)
    ran, runtime = world.start("latin-1 key", keys=latin)
    said = (runtime / "termination-log").read_text(encoding="utf-8")
    suite.check(
        f"a key file that isn't UTF-8: it stops ({EXIT_SETTINGS}) and says so, no traceback",
        ran.code == EXIT_SETTINGS and "isn't UTF-8 text" in said and "Traceback" not in ran.text,
        f"exit {ran.code}\n{said}\n{ran.text}",
    )

    ran, _ = world.start("no proxy", PROXY_URL="")
    suite.check(
        f"no proxy: it stops ({EXIT_SETTINGS}) and says so",
        ran.code == EXIT_SETTINGS and "PROXY_URL is the profile's proxy" in ran.text,
        ran.text,
    )


def check_real_qemu(suite: Suite, world: VmWorld) -> None:
    """
    The real qemu with the entrypoint's whole command line, through the
    shim that swaps KVM for TCG (tests/fixtures/qemu_tcg.py): it starts,
    under its own seccomp sandbox, answers QMP, and, with no operating
    system to hear the powerdown, is asked again and again and then
    stopped.
    """
    suite.section("the real qemu, with the entrypoint's command line (TCG for KVM)")

    runtime = scratch_folder(world.scratch, "run-real-qemu")
    name = f"hc-vm-qemu-{secrets.token_hex(3)}"
    options = world.options(runtime, qemu="qemu_tcg.py", MEMORY="512Mi", SHUTDOWN_SECONDS="12")
    started = world.containers.run(VM_RUNTIME_IMAGE, memory="1g", options=options, name=name)
    suite.require(
        "the VM starts with the real qemu",
        started.ok and wait_for_log(name, "qemu (TCG, for the test):", 60),
        started.text + harness.run(["docker", "logs", name]).text,
    )

    # Docker's seccomp filter is the container's; qemu's -sandbox adds one
    # of its own on top.
    harness.wait_until(lambda: harness.run(["docker", "exec", name, "test", "-S", "/run/hardcode-vm/qmp.sock"]).ok, 30)
    filters = harness.run(
        [
            "docker",
            "exec",
            name,
            "sh",
            "-c",
            "for process in /proc/[0-9]*; do"
            ' if [ "$(cat $process/comm)" = qemu-system-x86 ]; then grep Seccomp_filters $process/status; fi;'
            " done; grep Seccomp_filters /proc/1/status",
        ]
    )
    counts = [int(number) for number in re.findall(r"^Seccomp_filters:\s+(\d+)$", filters.text, re.MULTILINE)]
    suite.check(
        "qemu runs under its own seccomp sandbox, on top of the container's",
        len(counts) == 2 and counts[0] > counts[1],
        filters.text,
    )

    harness.run(["docker", "kill", "--signal", "TERM", name])
    waited = harness.run(["docker", "wait", name], timeout=90)
    log = harness.run(["docker", "logs", name]).text
    suite.check(
        "QMP answers system_powerdown; with nothing to hear it, it is asked again until the time runs out, and qemu "
        f"is stopped ({EXIT_STOPPED})",
        waited.text.strip() == str(EXIT_STOPPED)
        and "asking again every 5 seconds" in log
        and "QMP didn't take" not in log
        and "the guest didn't shut down in 12 seconds: stopping qemu" in log,
        log[-3000:],
    )
    world.containers.remove(name)


# ---------------------------------------------------------------------------
# 7: a real boot
# ---------------------------------------------------------------------------


def cloud_image_serial() -> str:
    """
    The cloud image's serial, as images/vm/Dockerfile pins it.
    """
    dockerfile = (VM_CONTEXT / "Dockerfile").read_text(encoding="utf-8")
    match = re.search(r"^ARG CLOUD_IMAGE_SERIAL=(\S+)$", dockerfile, re.MULTILINE)
    return match.group(1) if match else ""


class Boot:
    """
    The whole VM image, booted for real: with KVM (the Docker host's
    /dev/kvm, its group added, as the device plugin and kvm.group give a
    pod), or with TCG through tests/fixtures/qemu_tcg.py when asked for.
    The disk's volume is kept from one start to the next.
    """

    def __init__(self, suite: Suite, containers: Containers, scratch: Path, kvm: Optional[dict]):
        self.suite = suite
        self.containers = containers
        self.scratch = scratch
        self.kvm = kvm
        self.volume = scratch_folder(scratch, "real-volume")

        # Two key pairs, and a CA, as the operator makes them.
        self.secrets = scratch_folder(scratch, "real-secrets")
        made = containers.run(
            harness.BUILD_IMAGE,
            "-c",
            "ssh-keygen -q -t ed25519 -N '' -C first -f /out/first"
            " && ssh-keygen -q -t ed25519 -N '' -C second -f /out/second"
            " && openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 1"
            " -subj /CN=hardcode-test-ca -keyout /out/ca.key -out /out/ca.pem 2>/dev/null"
            " && chmod 0644 /out/*",
            memory="128m",
            options=["--volume", f"{self.secrets}:/out", "--entrypoint", "sh"],
        )
        suite.require("two key pairs and a CA are made", made.ok, made.text)

    def start(self, case: str, key: str, size: str) -> tuple[str, Path]:
        """
        Start the VM with the public half of *key* and a disk of *size*;
        its container's name and scratch folder.
        """
        keys = scratch_folder(self.scratch, f"real-ssh-{case}")
        (keys / "authorized_keys").write_bytes((self.secrets / f"{key}.pub").read_bytes())
        ca = scratch_folder(self.scratch, f"real-ca-{case}")
        (ca / "ca.pem").write_bytes((self.secrets / "ca.pem").read_bytes())
        for file in (keys / "authorized_keys", ca / "ca.pem"):
            file.chmod(0o644)

        runtime = scratch_folder(self.scratch, f"real-run-{case}")
        name = f"hc-vm-real-{case}-{secrets.token_hex(3)}"
        options = ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
        if self.kvm is not None:
            options += ["--device", "/dev/kvm", "--group-add", str(self.kvm["group"])]
        else:
            options += [
                "--volume",
                "/dev/null:/dev/kvm",
                "--volume",
                f"{FIXTURES / 'qemu_tcg.py'}:/usr/local/bin/qemu-system-x86_64:ro",
            ]
        for setting in ("CPUS=2", "MEMORY=2Gi", f"SIZE={size}", f"PROXY_URL={PROXY}", "SHUTDOWN_SECONDS=120"):
            options += ["--env", setting]
        options += [
            "--volume",
            f"{self.volume}:/var/lib/hardcode-vm",
            "--volume",
            f"{runtime}:/run/hardcode-vm",
            "--volume",
            f"{keys}:/etc/hardcode-vm/ssh:ro",
            "--volume",
            f"{ca}:/etc/hardcode-vm/proxy-ca:ro",
        ]

        started = self.containers.run(VM_IMAGE, memory="3g", options=options, name=name)
        self.suite.require(f"the VM starts ({case})", started.ok, started.text)

        # TCG emulates every instruction: a boot takes many times as long.
        patience = 420 if self.kvm is not None else 3600
        ready = harness.wait_until(
            lambda: harness.run(["docker", "exec", name, "hardcode-vm", "ready"]).ok, patience, 5
        )
        self.suite.require(
            f"the guest boots, and its SSH server answers ({case}): the readiness check's banner",
            ready,
            harness.run(["docker", "logs", "--tail", "80", name]).text,
        )

        return name, runtime

    def ssh(self, name: str, key: str, remote: str = "bash -s < /fixtures/vm_guest_facts.sh") -> harness.Output:
        """
        ssh to the guest as dev with *key*, from a container in the VM
        container's network namespace (as the VS Code container is), running
        *remote*: by default, tests/fixtures/vm_guest_facts.sh.
        """
        script = (
            f"cp /secrets/{key} /tmp/key && chmod 0600 /tmp/key && "
            "ssh -i /tmp/key -p 2222 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "
            f"-o BatchMode=yes -o ConnectTimeout=30 dev@127.0.0.1 {remote}"
        )
        return self.containers.run(
            harness.BUILD_IMAGE,
            "-c",
            script,
            memory="128m",
            options=[
                "--network",
                f"container:{name}",
                "--volume",
                f"{self.secrets}:/secrets:ro",
                "--volume",
                f"{FIXTURES}:/fixtures:ro",
                "--entrypoint",
                "sh",
            ],
            timeout=600,
        )

    def shut_down(self, name: str) -> tuple[str, str]:
        """
        SIGTERM, as the kubelet sends it: the exit code, and the log's end.
        """
        harness.run(["docker", "kill", "--signal", "TERM", name])
        waited = harness.run(["docker", "wait", name], timeout=300)
        log = harness.run(["docker", "logs", "--tail", "40", name]).text
        self.containers.remove(name)
        return waited.text.strip(), log


def guest_facts(output: harness.Output) -> dict:
    """
    tests/fixtures/vm_guest_facts.sh's key=value lines; a key said more than
    once (ca) holds them all.
    """
    facts: dict = {}
    for line in output.text.splitlines():
        key, separator, value = line.partition("=")
        if separator and re.fullmatch(r"[a-z_]+", key):
            facts.setdefault(key, []).append(value)

    return {key: values if len(values) > 1 else values[0] for key, values in facts.items()}


def keys_of(facts: dict) -> str:
    """
    The guest's authorized_keys, from its facts.
    """
    return base64.b64decode(facts.get("keys", "")).decode("utf-8", "replace")


def check_real_boot(suite: Suite, containers: Containers, scratch: Path) -> None:
    """
    The whole image booting the cloud image: cloud-init and everything the
    seed sets, readiness, an ACPI shutdown; then a start with another key
    and a larger disk. In CI it must run; elsewhere it says why not, and
    VM_BOOT_TCG=1 runs it without KVM.
    """
    tcg = os.environ.get("VM_BOOT_TCG") == "1"
    required = os.environ.get("CI") == "true"
    suite.section("a real boot, " + ("under TCG (VM_BOOT_TCG=1)" if tcg else "with KVM"))

    def cannot(reason: str) -> None:
        if required:
            suite.check(f"the real boot runs in CI: {reason}", False, reason)
        else:
            suite.note(f"skipped: {reason}")

    if set(cloud_image_serial()) <= {"0"}:
        cannot("the cloud image isn't pinned yet (images/vm/Dockerfile; maintenance/pins.py vendor --write pins it)")
        return

    kvm = None if tcg else host_kvm(containers)
    if kvm is None and not tcg:
        cannot(
            "the Docker host has no /dev/kvm, so no VM can run with KVM here (in CI, the job's KVM step gives the "
            "runner's to the kvm group); VM_BOOT_TCG=1 boots it under TCG instead"
        )
        return

    if "VM_IMAGE" not in os.environ:
        build(suite, VM_IMAGE, VM_CONTEXT, VM_CONTEXT / "Dockerfile")

    boot = Boot(suite, containers, scratch, kvm)
    first_key = (boot.secrets / "first.pub").read_text(encoding="utf-8")
    second_key = (boot.secrets / "second.pub").read_text(encoding="utf-8")
    certificate_subject = "CN=hardcode-test-ca"

    # The first start: everything the seed sets.
    name, runtime = boot.start("first", "first", "8Gi")
    instance = json.loads((runtime / "meta-data").read_text(encoding="utf-8"))["instance-id"]
    seen = boot.ssh(name, "first")
    facts = guest_facts(seen)
    cas = facts.get("ca", [])
    cas = cas if isinstance(cas, list) else [cas]

    suite.check(
        "cloud-init read the seed (its instance) and finished",
        facts.get("cloud_init") == "done" and facts.get("instance") == instance,
        seen.text,
    )
    suite.check(
        "ssh reaches the guest as dev, with the profile's key alone in authorized_keys (0600, dev's), and sudo",
        seen.ok
        and facts.get("user") == "dev"
        and facts.get("sudo") == "yes"
        and keys_of(facts) == first_key
        and facts.get("keys_file") == "600 dev",
        seen.text,
    )
    suite.check(
        "the proxy for logins, for apt and for systemd's services",
        facts.get("environment") == f'https_proxy="{PROXY}"'
        and PROXY in facts.get("apt", "")
        and f"HTTPS_PROXY={PROXY}" in facts.get("systemd", ""),
        seen.text,
    )
    suite.check(
        "the proxy CA trusted: added by cloud-init, and in the system's bundle",
        any(certificate_subject in ca for ca in cas) and facts.get("ca_in_bundle") == "yes",
        seen.text,
    )
    suite.check(
        "the root filesystem grown to the 8 GiB disk (growpart)",
        facts.get("root_gib", "0").isdigit() and int(facts["root_gib"]) >= 7,
        seen.text,
    )
    host_key = facts.get("host_key", "")

    code, log = boot.shut_down(name)
    suite.check(
        "SIGTERM shuts the guest down cleanly (ACPI, over QMP)",
        code == "0" and "the guest shut down cleanly" in log,
        log,
    )

    # The second start: another key, a larger disk.
    name, _ = boot.start("second", "second", "10Gi")
    seen = boot.ssh(name, "second")
    facts = guest_facts(seen)
    refused = boot.ssh(name, "first", "true")

    suite.check(
        "after the key changed: the new key logs in, alone in authorized_keys, and the old one is refused",
        seen.ok and keys_of(facts) == second_key and not refused.ok and "Permission denied" in refused.text,
        seen.text + refused.text,
    )
    suite.check(
        "the root grown again to the larger disk, and the host's key kept",
        facts.get("root_gib", "0").isdigit()
        and int(facts["root_gib"]) >= 9
        and bool(host_key)
        and facts.get("host_key") == host_key,
        seen.text,
    )

    code, log = boot.shut_down(name)
    suite.check("SIGTERM shuts it down cleanly again", code == "0" and "the guest shut down cleanly" in log, log)


def body(suite: Suite) -> None:
    with Containers() as containers:
        check_plugin_image(suite, containers)

        with harness.scratch_directory("hc-vm-") as scratch:
            check_probe(suite, containers, scratch)
            check_kubelet(suite, containers, scratch)

            check_vm_image(suite, containers)
            check_disk_volume(suite, scratch)
            world = VmWorld(suite, containers, scratch)
            first = check_disk(suite, world)
            check_seed(suite, world, first)
            check_running(suite, world)
            check_refusals(suite, world)
            check_real_qemu(suite, world)

            check_real_boot(suite, containers, scratch)


if __name__ == "__main__":
    harness.main("vm", body)
