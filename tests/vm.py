#!/usr/bin/env python3
"""
The VM sidecar's two images: HardCode's KVM device plugin
(images/kvm-plugin) and the VM (images/vm).

    tests/vm.py                                build the images and test them
    KVM_PLUGIN_IMAGE=name tests/vm.py          test a plugin image you built yourself
    VM_IMAGE=name tests/vm.py                  test a VM image you built yourself (the whole
                                               image, or its runtime stage)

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
   the list, Allocate, /dev/kvm going and coming back, a kubelet restart;
   then SIGTERM.
5. The VM's unit tests (images/vm/test_hardcode_vm.py), on the build
   image's Python and on the VM image's.
6. The VM's entrypoint in the image's runtime stage (everything but the
   cloud image), with the real qemu-img and cloud-localds and a fake qemu
   (tests/fixtures/fake_qemu.py), as the operator would run it (a read-only
   root, no capabilities, uid 1000), a small qcow2 standing in for the
   cloud image and /dev/null for /dev/kvm: the first start, a restart, a
   larger and a smaller size, a volume too small, the seed, qemu's command
   line, the readiness check, SIGTERM, a guest that won't shut down, and
   what it refuses.
7. A real boot: the whole image, with KVM, booting the cloud image, SSH to
   the guest as dev, and a clean shutdown. Only where the Docker host has
   /dev/kvm and the cloud image is pinned; elsewhere the section says why
   and is skipped.

Every container is memory-capped.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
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
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHardCodeTestKeyHardCodeTestKeyHardCode hardcode-vm-test"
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

    daemonset = yaml.safe_load(rendered.text)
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

    waited = harness.run(["docker", "wait", kubelet], timeout=180)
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
        len(registrations) == 2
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
        "after a kubelet restart (every socket removed, the kubelet's made anew) it registers again",
        step("devices", "after the restart").get("devices") == healthy
        and "the kubelet has restarted" in said
        and said.count("registered with the kubelet as hardcode-app.github.io/kvm") == 2,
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

    def options(self, runtime: Path, kvm: bool = True, volume: Optional[list[str]] = None, **environment) -> list[str]:
        """
        docker run's options for the VM container: as the operator would
        run it, with the fake qemu ahead of the real one. *volume* is the
        disk's volume, when it isn't the suite's folder.
        """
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
            f"{self.keys}:/etc/hardcode-vm/ssh:ro",
            "--volume",
            f"{self.ca}:/etc/hardcode-vm/proxy-ca:ro",
            "--volume",
            f"{self.baked}:{BAKED}:ro",
            "--volume",
            f"{FIXTURES / 'fake_qemu.py'}:/usr/local/bin/qemu-system-x86_64:ro",
        ]
        if kvm:
            options += ["--volume", "/dev/null:/dev/kvm"]

        return options

    def start(
        self,
        case: str,
        kvm: bool = True,
        volume: Optional[list[str]] = None,
        **environment,
    ) -> tuple[harness.Output, Path]:
        """
        Run the VM container to its end, its guest powering itself off at
        once; what it said, and its scratch folder.
        """
        runtime = scratch_folder(self.scratch, f"run-{case}")
        environment.setdefault("FAKE_QEMU_POWER_OFF", "1")
        options = self.options(runtime, kvm, volume, **environment)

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
    ]
    suite.check(
        "qemu: KVM and the host's CPU, the disk and the seed as virtio drives, user-mode networking with SSH on "
        "127.0.0.1:2222 alone, QMP on its socket",
        all(part in text for part in wanted),
        text,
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

    runtime = scratch_folder(world.scratch, "run-stubborn")
    name = f"hc-vm-stubborn-{secrets.token_hex(3)}"
    options = world.options(runtime, FAKE_QEMU_IGNORE_POWERDOWN="1", SHUTDOWN_SECONDS="2")
    started = world.containers.run(VM_RUNTIME_IMAGE, memory="512m", options=options, name=name)
    suite.require("the VM starts again", started.ok and wait_for_log(name, "fake qemu: running", 60))

    harness.run(["docker", "kill", "--signal", "TERM", name])
    waited = harness.run(["docker", "wait", name], timeout=60)
    log = harness.run(["docker", "logs", name]).text
    suite.check(
        "a guest that doesn't shut down in SHUTDOWN_SECONDS has qemu stopped, and the container says so",
        waited.text.strip() == "1"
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

    ran, _ = world.start("no kvm", kvm=False)
    suite.check(
        "no /dev/kvm: it stops (3) and says the pod has no KVM",
        ran.code == 3 and "there is no /dev/kvm in this container" in ran.text,
        ran.text,
    )

    ran, _ = world.start("bad size", SIZE="lots")
    suite.check("a SIZE that isn't one: it stops (2) and says so", ran.code == 2 and "SIZE is a size" in ran.text)

    ran, _ = world.start("no proxy", PROXY_URL="")
    suite.check(
        "no proxy: it stops (2) and says so",
        ran.code == 2 and "PROXY_URL is the profile's proxy" in ran.text,
        ran.text,
    )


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


def check_real_boot(suite: Suite, containers: Containers, scratch: Path) -> None:
    """
    The whole image with KVM: the guest boots, answers SSH as dev, has
    the proxy and the CA, and shuts down cleanly on SIGTERM.
    """
    suite.section("a real boot, with KVM")

    kvm = host_kvm(containers)
    if kvm is None:
        suite.note("skipped: the Docker host has no /dev/kvm, so no VM can run here")
        return
    if set(cloud_image_serial()) <= {"0"}:
        suite.note(
            "skipped: the cloud image isn't pinned yet (images/vm/Dockerfile; maintenance/pins.py vendor --write)"
        )
        return

    if "VM_IMAGE" not in os.environ:
        build(suite, VM_IMAGE, VM_CONTEXT, VM_CONTEXT / "Dockerfile")

    # A key pair, and a CA, as the operator makes them.
    secrets_folder = scratch_folder(scratch, "real-secrets")
    made = containers.run(
        harness.BUILD_IMAGE,
        "-c",
        "ssh-keygen -q -t ed25519 -N '' -C hardcode-vm -f /out/id_ed25519"
        " && openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 1"
        " -subj /CN=hardcode-test-ca -keyout /out/ca.key -out /out/ca.pem 2>/dev/null"
        " && chmod 0644 /out/*",
        memory="128m",
        options=["--volume", f"{secrets_folder}:/out", "--entrypoint", "sh"],
    )
    suite.require("a key pair and a CA are made", made.ok, made.text)

    keys = scratch_folder(scratch, "real-ssh")
    (keys / "authorized_keys").write_bytes((secrets_folder / "id_ed25519.pub").read_bytes())
    ca = scratch_folder(scratch, "real-ca")
    (ca / "ca.pem").write_bytes((secrets_folder / "ca.pem").read_bytes())
    for path in (keys / "authorized_keys", ca / "ca.pem"):
        path.chmod(0o644)

    volume = scratch_folder(scratch, "real-volume")
    runtime = scratch_folder(scratch, "real-run")
    name = f"hc-vm-real-{secrets.token_hex(3)}"
    options = ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
    options += ["--device", "/dev/kvm", "--group-add", str(kvm["group"])]
    for setting in ("CPUS=2", "MEMORY=2Gi", "SIZE=8Gi", f"PROXY_URL={PROXY}", "SHUTDOWN_SECONDS=90"):
        options += ["--env", setting]
    options += [
        "--volume",
        f"{volume}:/var/lib/hardcode-vm",
        "--volume",
        f"{runtime}:/run/hardcode-vm",
        "--volume",
        f"{keys}:/etc/hardcode-vm/ssh:ro",
        "--volume",
        f"{ca}:/etc/hardcode-vm/proxy-ca:ro",
    ]
    started = containers.run(VM_IMAGE, memory="3g", options=options, name=name)
    suite.require("the VM starts with KVM", started.ok, started.text)

    answered = harness.wait_until(lambda: harness.run(["docker", "exec", name, "hardcode-vm", "ready"]).ok, 420, 5)
    suite.require(
        "the guest boots and its SSH server answers",
        answered,
        harness.run(["docker", "logs", "--tail", "60", name]).text,
    )

    # What the guest says of itself, a line each: its user, sudo, the CAs
    # cloud-init added, the proxy, and its root filesystem's size in GiB.
    remote = (
        'echo "user=$(id -un)"; sudo -n true && echo sudo=yes; '
        'for file in /usr/local/share/ca-certificates/*.crt; do openssl x509 -noout -subject -in "$file"; done; '
        "grep https_proxy /etc/environment; "
        'echo "root=$(df --output=size -B1G / | tail -1 | tr -d " ")"'
    )
    script = (
        "cp /secrets/id_ed25519 /tmp/key && chmod 0600 /tmp/key && "
        "ssh -i /tmp/key -p 2222 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes "
        f"dev@127.0.0.1 '{remote}'"
    )
    inside = containers.run(
        harness.BUILD_IMAGE,
        "-c",
        script,
        memory="128m",
        options=["--network", f"container:{name}", "--volume", f"{secrets_folder}:/secrets:ro", "--entrypoint", "sh"],
        timeout=120,
    )
    root = re.search(r"^root=(\d+)$", inside.text, re.MULTILINE)
    suite.check(
        "ssh reaches the guest as dev, with sudo, the proxy CA trusted, the proxy in its environment, and its root "
        "grown to the disk",
        inside.ok
        and "user=dev" in inside.text
        and "sudo=yes" in inside.text
        and "hardcode-test-ca" in inside.text
        and f'https_proxy="{PROXY}"' in inside.text
        and root is not None
        and int(root.group(1)) >= 7,
        inside.text,
    )

    harness.run(["docker", "kill", "--signal", "TERM", name])
    waited = harness.run(["docker", "wait", name], timeout=150)
    log = harness.run(["docker", "logs", "--tail", "30", name]).text
    suite.check(
        "SIGTERM shuts the guest down cleanly",
        waited.text.strip() == "0" and "the guest shut down cleanly" in log,
        log,
    )


def body(suite: Suite) -> None:
    with Containers() as containers:
        check_plugin_image(suite, containers)

        with harness.scratch_directory("hc-vm-") as scratch:
            check_probe(suite, containers, scratch)
            check_kubelet(suite, containers, scratch)

            check_vm_image(suite, containers)
            world = VmWorld(suite, containers, scratch)
            first = check_disk(suite, world)
            check_seed(suite, world, first)
            check_running(suite, world)
            check_refusals(suite, world)

            check_real_boot(suite, containers, scratch)


if __name__ == "__main__":
    harness.main("vm", body)
