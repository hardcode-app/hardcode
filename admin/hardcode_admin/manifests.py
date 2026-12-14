"""
The Kubernetes objects one Profile turns into.

They have the same shape as the Compose stack: a VS Code container pod (VS Code, with a
rootless Docker daemon beside it), squid, the filtering CoreDNS, and
NetworkPolicies that leave the VS Code container no way out but through that squid and
that DNS. In place of the gateway: an Ingress for VS Code, and one for each
of the profile's forwards (a port of the VS Code pod), through a Service of
their own.
"""

from __future__ import annotations

import copy
import hashlib
import ipaddress
import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from hardcode_cli import allowlist, lan, langs, packages, prune

# HardCode's API group, and the prefix of its labels and annotations: the
# project's GitHub organisation's namespace, which only it controls.
GROUP = "hardcode-app.github.io"
VERSION = "v1alpha1"
API_VERSION = f"{GROUP}/{VERSION}"
LABEL_PROFILE = f"{GROUP}/profile"
LABEL_COMPONENT = f"{GROUP}/component"

# On a forward's Ingress: the forward's name.
LABEL_FORWARD = f"{GROUP}/forward"

# Who made an object, as the label every one of the operator's carries says.
MANAGED_BY = "app.kubernetes.io/managed-by"
OPERATOR = "hardcode-operator"

# On a pod template: the policy or token it was made with, so that a change
# rolls the pods.
ANNOTATION_ALLOWLIST_HASH = f"{GROUP}/allowlist-hash"
ANNOTATION_TOKEN_HASH = f"{GROUP}/token-hash"

# On a profile: when a new VS Code token was last asked for (the admin's
# rotate_token writes it), which the operator records in the profile's
# status once VS Code has it.
ANNOTATION_TOKEN_ROTATED = f"{GROUP}/token-rotated-at"

# The components whose pods a change of a profile can restart.
WORKLOADS = ("vscode", "squid", "coredns")

# The operator's own resources for each container: requests, and a hard
# memory limit, so that a runaway build, a misbehaving proxy or a nested
# container is OOM-killed, never allowed to eat the node. The chart replaces
# any of them (profileDefaults.<key>, the keys in effective_spec), and a
# profile the VS Code container's and the Docker sidecar's (spec.resources,
# .dockerResources); the CRD has no fields for the others. While these are
# on, a block without a memory limit still gets one. The chart switches all
# of this off (profileDefaults.builtInResources: false) for clusters that
# run their pods without requests or limits on purpose: then each container
# has exactly the resources configured for it, or none.
VSCODE_RESOURCES = {"requests": {"cpu": "250m", "memory": "1Gi"}, "limits": {"memory": "8Gi"}}
DOCKER_RESOURCES = {"requests": {"cpu": "100m", "memory": "256Mi"}, "limits": {"memory": "4Gi"}}
SQUID_RESOURCES = {"requests": {"cpu": "50m", "memory": "128Mi"}, "limits": {"memory": "512Mi"}}
COREDNS_RESOURCES = {"requests": {"cpu": "20m", "memory": "32Mi"}, "limits": {"memory": "128Mi"}}
# The allowlist's renderer, the init container of squid's and CoreDNS's
# pods, checks each policy with squid's own parser, which sizes its tables
# for squid.conf's descriptors.
RENDER_RESOURCES = {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"memory": "256Mi"}}
CHOWN_RESOURCES = {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"memory": "64Mi"}}
SEED_RESOURCES = {"requests": {"cpu": "50m", "memory": "64Mi"}, "limits": {"memory": "256Mi"}}

# The VM sidecar (images/vm): the operator's own resources for it, while
# builtInResources is on, are worked out from the guest's memory
# (vm_resources): it asks for the guest's memory, and is limited to that
# and qemu's own overhead above it (VM_OVERHEAD), never to a default that
# would kill a guest which has only grown into the memory it was given.
VM_OVERHEAD = 512 * 1024 * 1024
VM_CPU_REQUEST = "250m"

# The VM's guest, its disk and its shutdown: the chart's defaults are
# profileDefaults.vm; these stand in where it gives none.
VM_DEFAULTS = {"image": "hardcode-vm:latest", "cpus": 2, "memory": "4Gi", "size": "50Gi", "storageClass": ""}

# The fields of spec.vm, which the CRD lists too; privileged isn't one: the
# fallback is the chart's alone (profileDefaults.vm.privileged).
VM_FIELDS = ("enabled", "cpus", "memory", "size", "storageClass", "image")

# The guest's smallest memory and disk, as the sidecar's entrypoint refuses
# less (hardcode_vm.Settings), and its most CPUs.
VM_MIN_MEMORY = 512 * 1024 * 1024
VM_MIN_SIZE = 1024 * 1024 * 1024
VM_MAX_CPUS = 255

# The room the disk's volume has above the guest's disk: qcow2's own tables
# and some to spare, as the sidecar keeps the disk within what the volume
# has free for its user, less these (hardcode_vm.HEADROOM_FRACTION and
# HEADROOM_BYTES).
VM_DISK_HEADROOM_FRACTION = 0.005
VM_DISK_HEADROOM_BYTES = 64 * 1024 * 1024

# What a filesystem made on the volume keeps from its user, so that the
# volume is made large enough for the guest to get all of its size
# (vm_disk_size). ext4 as mke2fs makes it by default, which keeps the most
# of the filesystems a provisioner makes (XFS keeps less):
#
# - 5% of its blocks for root (-m 5), which the sidecar's uid 1000 can't use.
#   Provisioners that format through Kubernetes' mount-utils pass -m 0, and
#   then that 5% is the volume's to spare.
# - Its inode tables: a 256-byte inode for every 16 KiB (inode_size and
#   inode_ratio), 1/64 of the volume; and a block bitmap and an inode bitmap
#   for every 32768 blocks, 1/16384.
# - Its journal: at most 64 MiB below 16 GiB, and above it at most 1/128 of
#   the volume (128 MiB from 16 GiB, doubling with the volume to 1 GiB from
#   128 GiB): within 64 MiB and 1/128 of the volume either way.
# - Some fixed room: the superblock's backups, each with the group
#   descriptors and the blocks reserved to grow them (about 4 MiB a backup,
#   a dozen to two dozen of them), the orphan file, the root and lost+found
#   folders, and the kernel's own reserve against running out (the smaller
#   of 2% and 16 MiB).
#
# tests/vm.py makes ext4 filesystems of the sizes this gives and checks the
# sidecar finds room for the whole disk on each.
VM_VOLUME_RESERVED_FRACTION = 0.05
VM_VOLUME_METADATA_FRACTION = 1 / 64 + 1 / 16384 + 1 / 128
VM_VOLUME_FIXED_BYTES = (64 + 256) * 1024 * 1024

# How long the pod gives its containers to stop while the VM is on, and how
# long of that the sidecar gives the guest to shut down (SHUTDOWN_SECONDS),
# so that the kubelet's SIGKILL never cuts a clean shutdown short.
VM_GRACE_SECONDS = 120
VM_SHUTDOWN_SECONDS = 100

# Where the VS Code container finds what ssh vm needs: the profile's VM key
# (the private half), the ssh client's configuration for Host vm (a file of
# Ubuntu's ssh_config.d, named to come before the image's proxy stanza,
# 10-hardcode-proxy.conf, since ssh takes the first value it reads), and a
# known-hosts file of its own, in an emptyDir, never the home.
VM_KEY_DIRECTORY = "/etc/hardcode/vm"
VM_SSH_CONFIG = "05-hardcode-vm.conf"
VM_SSH_CONFIG_PATH = f"/etc/ssh/ssh_config.d/{VM_SSH_CONFIG}"
VM_KNOWN_HOSTS_DIRECTORY = "/run/hardcode/vm-ssh"

# The KVM device plugin's resource (images/kvm-plugin), which a container
# asks for to be given /dev/kvm.
KVM_RESOURCE = f"{GROUP}/kvm"

# The devices a profile may give its VS Code container (spec.devices), as the
# desktop app's hardcode device does; on Kubernetes, only through the device
# plugin, never by making the VS Code container privileged.
DEVICES = ("kvm",)

# Why a profile's VM, or a device, can't be given KVM, in the status's words.
VM_NO_KVM = (
    "this cluster gives no KVM: the chart's kvm.devicePlugin is off, and so is its fallback, "
    "profileDefaults.vm.privileged"
)
VM_NO_GROUP = (
    "the chart's fallback, profileDefaults.vm.privileged, needs kvm.group: the gid that owns /dev/kvm on the nodes, "
    "which the VM's user opens it as"
)
DEVICE_NO_PLUGIN = (
    "this cluster has no KVM device plugin (the chart's kvm.devicePlugin): the VS Code container is never "
    "made privileged for it"
)

# What the admin's switch for a profile's VM, and for KVM in its VS Code
# container, says they give, as hardcode device on kvm says before it
# switches the device on; and what every restart of the VS Code pod does to
# a VM, which its dialog says too.
KVM_WARNING = (
    "Code in the sandbox can use the node's kernel virtualisation interface (/dev/kvm), to run virtual "
    "machines. A bug in that interface is a way out of the sandbox, onto the node."
)
VM_RESTARTS = (
    "The VM runs beside VS Code in the profile's pod: every restart of that pod (a change of its packages, "
    "an image or a chart upgrade, this switch) shuts the guest down cleanly and boots it again."
)
VM_PRIVILEGED_WARNING = (
    "This cluster has no KVM device plugin: the VM's sidecar is a privileged container, with the node's "
    "/dev/kvm. A way out of qemu is then a way onto the node as root."
)

# The resource names in REST paths.
PLURALS = {
    "ConfigMap": "configmaps",
    "Secret": "secrets",
    "Service": "services",
    "Deployment": "deployments",
    "StatefulSet": "statefulsets",
    "NetworkPolicy": "networkpolicies",
    "Ingress": "ingresses",
    "Profile": "profiles",
    "PersistentVolumeClaim": "persistentvolumeclaims",
}

# Kinds a profile may or may not have, depending on its spec, by their API
# version. The operator removes the ones that are no longer wanted. Of the
# Services, only the forwards' ever is: the others are always wanted.
OPTIONAL_KINDS = {
    "Ingress": "networking.k8s.io/v1",
    "NetworkPolicy": "networking.k8s.io/v1",
    "Service": "v1",
    "ConfigMap": "v1",
}

CLAIMS = ("home", "shared", "docker-data")

# What an Ingress host may be: dot-separated DNS labels of a-z, 0-9 and -,
# none starting or ending with -, each up to 63 characters, 253 in all.
HOST_LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
HOST_PATTERN = re.compile(rf"^{HOST_LABEL}(\.{HOST_LABEL})+$")
HOST_LABEL_MAX = 63
HOST_MAX = 253

# The placeholders of the chart's host templates: the profile's name, in
# profileDefaults.vscodeHostTemplate and .forwardHostTemplate, and the
# forward's, in the second.
HOST_TEMPLATE_NAME = "{name}"
HOST_TEMPLATE_FORWARD = "{forward}"

# A forward's name: a DNS label that starts with a letter, so that it keeps
# clear of the hosts other tools make of port numbers. The CRD has the same
# pattern for spec.forwards, and the chart for profileDefaults.forwards.
FORWARD_NAME = re.compile(r"^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$")
FORWARD_NAME_RULE = "a-z, 0-9 and -, up to 63 characters, starting with a letter and not ending in -"

# The ports of the VS Code pod that are its own already, and whose they are:
# no forward may have one.
RESERVED_PORTS = {
    8000: "VS Code's own",
    2376: "the Docker daemon's TLS API",
    2222: "the VM's SSH, on the pod's own loopback",
}

# Why a profile's forwards aren't served: the cluster serves none.
FORWARDS_OFF = "this cluster serves no forwards (the chart's profileDefaults.forwardHostTemplate is empty)"

# Where the chart's profileDefaults, as the operator and the admin pass them
# around, carry the cluster's shared list (shared.with_shared): what every
# profile inherits besides the chart's. Never a key profileDefaults could
# have: "shared" there is the shared volume's size and storage class, which
# the list would replace. HardCode's own prefix, and a slash, keep it apart
# from any value the chart has or will have.
SHARED = f"{GROUP}/cluster-shared"

# An access option's name: a DNS label, as the chart checks the names of
# profileDefaults.access.options and the CRD spec.access.
ACCESS_OPTION_NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")

# The keys of an access option whose values are Ingress annotations: the VS
# Code Ingress's, and the forwards'.
ACCESS_ANNOTATIONS = ("ingressAnnotations", "forwardIngressAnnotations")

# The keys profileDefaults.access has, as the chart checks it.
ACCESS_SETTINGS = ("default", "options")

# On a profile the chart renders (profiles[]): the Helm release it comes
# from. The chart writes it, so it is there whatever applies the rendered
# chart (helm itself, Argo CD, helm template | kubectl apply), unlike
# Helm's own meta.helm.sh annotations, which only helm writes.
ANNOTATION_RELEASE = f"{GROUP}/release"

# Where the defaults the operator and the admin pass around carry what keeps
# every profile from having an access option: a CRD that can't keep
# spec.access (the operator's check_crd). Never a key profileDefaults has.
CRD_PROBLEM = f"{GROUP}/crd-problem"

# What every profile's status says while the cluster's Profile CRD prunes
# spec.access: a profile's access option would be dropped as it is written,
# and it would quietly get the default.
CRD_WITHOUT_ACCESS = (
    "the cluster's Profile CRD is older than this chart (it has no spec.access): "
    "apply the chart's CRD with kubectl apply -f crds/"
)

# What a profile's status and the admin say of a profile the deployment
# doesn't define, while it defines the profiles (declarative mode): one
# made in the admin UI or with kubectl, before or besides the chart.
NOT_IN_DEPLOYMENT = (
    "not in the deployment's values: it was made outside the chart's profiles[]; "
    "add it there, or delete it with kubectl"
)

# Squid's private networks to stay out of, unless the chart says otherwise:
# RFC 1918, shared address space, link-local (cloud metadata) and loopback.
PRIVATE_RANGES = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16", "127.0.0.0/8"]

SYSTEM_CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"

# A fresh home PVC is empty, unlike a Docker volume, which is seeded from the
# image. This copies the image's home (the VS Code server, Claude Code,
# dotfiles) in once; the extensions aren't in the image, and the VS Code
# container installs them into the home volume as it runs.
SEED_HOME = """set -e
home="$1"; mnt="$2"
# The marker is written last, so a seeding that didn't finish runs again. The
# entries are copied one by one, so the volume root's own ownership and times,
# which may be root's, are never touched.
if [ ! -e "$mnt/.hardcode-seeded" ]; then
  find "$home" -mindepth 1 -maxdepth 1 -exec cp -a -t "$mnt/" -- {} +
  touch "$mnt/.hardcode-seeded"
fi
[ -L "$mnt/shared" ] || [ -e "$mnt/shared" ] || ln -s /shared "$mnt/shared"
"""

# The user the VS Code container and the Docker sidecar run as (Docker's
# rootless image's "rootless"), to whom the chown-volumes init container
# gives the top of each volume.
VOLUME_OWNER = "1000:1000"

# Where the chown-volumes init container mounts each claim.
CHOWN_MOUNTS = "/mnt"

# A Kubernetes quantity: a number with an optional decimal or binary suffix.
_QUANTITY = re.compile(r"^(\d+(?:\.\d+)?)([KMGTPE]i?|[kmun]?)$")
_SCALE = {
    "": 1,
    "k": 10**3,
    "K": 10**3,
    "M": 10**6,
    "G": 10**9,
    "T": 10**12,
    "P": 10**15,
    "E": 10**18,
    "Ki": 2**10,
    "Mi": 2**20,
    "Gi": 2**30,
    "Ti": 2**40,
    "Pi": 2**50,
    "Ei": 2**60,
    "m": 1e-3,
    "u": 1e-6,
    "n": 1e-9,
}


def in_release(profile: dict, release: str) -> bool:
    """
    Whether *profile* is one the chart's release called *release* renders
    (its ``profiles[]``): the chart's annotation on it
    (``ANNOTATION_RELEASE``) names that release. ``False`` for every
    profile while the release isn't known (``release`` empty). The
    namespace is the profile's own, and the release's.

    In declarative mode the chart's values are meant to be the only source
    of a profile's configuration, but a profile made in the admin UI or
    with kubectl before the switch carries on running: this tells it apart,
    so that it can be said. It says the release rendered the profile once,
    not that the values have it now: a profile taken out of profiles[] that
    whatever applies the chart doesn't prune keeps the annotation.
    """
    annotations = (profile.get("metadata") or {}).get("annotations") or {}

    return bool(release) and annotations.get(ANNOTATION_RELEASE) == release


def with_crd_problem(defaults: Optional[dict], problem: str) -> dict:
    """
    The chart's profileDefaults (*defaults*, the shared list in them or
    not) with what keeps every profile from having an access option
    (*problem*, ``CRD_PROBLEM``): ``access_option`` fails every profile
    closed on it. *defaults* as they are without one.
    """
    if not problem:
        return dict(defaults or {})

    return {**(defaults or {}), CRD_PROBLEM: problem}


def is_quantity(value: str) -> bool:
    """
    Whether *value* is a size the operator can read: a number with an
    optional decimal or binary suffix (``20Gi``, ``500Mi``, ``1.5T``), as
    Kubernetes writes one. Anything else (``50GB``) would put the profile
    in Error when its volumes are compared.
    """
    return bool(_QUANTITY.match(value))


def quantity_bytes(value: str) -> float:
    """
    A Kubernetes quantity (``20Gi``, ``500M``, ``1e9``) as a plain number.
    """
    text = str(value).strip()

    match = _QUANTITY.match(text)
    if match:
        return float(match.group(1)) * _SCALE[match.group(2)]

    return float(text)


@dataclass(frozen=True)
class Names:
    """
    The names of everything a profile owns, all prefixed with the profile's.
    """

    profile: str

    @property
    def allowlist(self) -> str:
        return f"{self.profile}-allowlist"

    @property
    def extensions(self) -> str:
        return f"{self.profile}-vscode-extensions"

    @property
    def proxy_ca(self) -> str:
        return f"{self.profile}-proxy-ca"

    @property
    def proxy_ca_public(self) -> str:
        return f"{self.profile}-proxy-ca-cert"

    @property
    def token(self) -> str:
        return f"{self.profile}-vscode-token"

    @property
    def squid(self) -> str:
        return f"{self.profile}-squid"

    @property
    def dns(self) -> str:
        return f"{self.profile}-dns"

    @property
    def coredns(self) -> str:
        return f"{self.profile}-coredns"

    @property
    def vscode(self) -> str:
        return f"{self.profile}-vscode"

    @property
    def vscode_pod(self) -> str:
        """
        The VS Code StatefulSet's one pod.
        """
        return f"{self.vscode}-0"

    @property
    def forwards(self) -> str:
        """
        The Service the forwards' Ingresses send to: the forward ports of
        the VS Code pod.
        """
        return f"{self.profile}-forwards"

    def forward(self, name: str) -> str:
        """
        One forward's Ingress. The dot keeps the names apart: no profile or
        forward name has one, so ``a-forward.vscode`` is only ever profile
        a's forward vscode. With a dash, ``a-forward-vscode`` would also be
        profile ``a-forward``'s VS Code Ingress, and ``a-forward-forward-b``
        both a's forward ``forward-b`` and ``a-forward``'s forward ``b``.
        """
        return f"{self.profile}-forward.{name}"

    def pvc(self, claim: str) -> str:
        """
        The PVC a StatefulSet's claim template becomes for its one pod.
        """
        return f"{claim}-{self.vscode}-0"

    @property
    def vm(self) -> str:
        """
        The VM's ConfigMap: its disk's size (SIZE, which the sidecar reads
        as it starts, so that a larger size restarts nothing) and the ssh
        client's configuration for Host vm.
        """
        return f"{self.profile}-vm"

    @property
    def vm_key(self) -> str:
        """
        The Secret with the profile's VM key pair, made once.
        """
        return f"{self.profile}-vm-key"

    @property
    def vm_disk(self) -> str:
        """
        The VM's disk: a PVC of its own, the operator's, not a claim
        template (those can't change on an existing StatefulSet).
        """
        return f"{self.profile}-vm-disk"


# ---------------------------------------------------------------------------
# The spec, with defaults
# ---------------------------------------------------------------------------


def _pick(spec: dict, defaults: dict, *keys: str, fallback: Any = None) -> Any:
    """
    The first of ``spec[k0][k1]...``, ``defaults[k0][k1]...`` and *fallback*
    that is set.

    An empty string counts as not set: an empty field in the UI means
    "inherit".
    """
    for source in (spec, defaults):
        value: Any = source
        for key in keys:
            value = value.get(key) if isinstance(value, dict) else None

        if value is not None and value != "":
            return value

    return fallback


def pinned_image(spec: dict, key: str, name: str) -> str:
    """
    The image the effective *spec* has under *key*. The chart pins it
    (``profileDefaults.<name>``), as compose.yaml does, and the operator
    keeps no copy of its own to fall out of step: without one, the
    ``ValueError`` says which is missing, and the operator reports it on
    the profile.
    """
    image = spec.get(key)
    if not image:
        raise ValueError(f"no {name}: neither the profile's spec nor the chart's profileDefaults sets it")

    return image


def built_in_resources(defaults: Optional[dict] = None) -> bool:
    """
    Whether the operator gives containers resources of its own: the
    built-in requests and memory limits (``VSCODE_RESOURCES`` and the
    rest) where nothing is configured, and a memory limit on any block
    without one. On unless the chart says ``false``
    (``profileDefaults.builtInResources``); a profile's spec can't switch
    it off.
    """
    return (defaults or {}).get("builtInResources") is not False


def prune_hours(spec: dict, defaults: Optional[dict] = None) -> int:
    """
    After how many hours the Docker sidecar cleans up its daemon's unused
    images and build cache (``hardcode_cli.prune``), 0 for never: the
    profile's own ``spec.docker.pruneHours`` when it has one (0 is its
    own "off"), else the chart's ``profileDefaults.docker.pruneHours``,
    where empty or null is off too. A value that isn't hours counts as
    unset: the CRD refuses one in a profile, the chart one in its values.
    """
    for source in (spec, defaults or {}):
        docker = source.get("docker")
        if not isinstance(docker, dict):
            continue

        hours = prune.hours_value(docker.get("pruneHours"))
        if hours is not None:
            return hours

    return prune.OFF


def with_memory_limit(resources: Any, default: dict) -> dict:
    """
    *resources* as given, but never without a memory limit.
    """
    merged = copy.deepcopy(resources) if isinstance(resources, dict) else {}

    limits = merged.setdefault("limits", {})
    if not isinstance(limits, dict):
        merged["limits"] = limits = {}

    if not limits.get("memory"):
        limits["memory"] = default["limits"]["memory"]

    return merged


def host_problem(host: str) -> str:
    """
    What keeps *host* from being an Ingress's host name, in words that
    finish "which isn't a host name (...)"; empty when nothing does.
    """
    if len(host) > HOST_MAX:
        return f"it is over {HOST_MAX} characters"

    if any(len(label) > HOST_LABEL_MAX for label in host.split(".")):
        return f"a part between dots is over {HOST_LABEL_MAX} characters"

    if not HOST_PATTERN.match(host):
        return "it isn't dot-separated parts of a-z, 0-9 and -"

    return ""


def templated_host(template: str, name: str, forward: str = "") -> tuple[str, str]:
    """
    The host one of the chart's host templates gives a profile called
    *name* (vscodeHostTemplate), or its forward called *forward*
    (forwardHostTemplate), and what keeps it from being a host name
    (``host_problem``; empty when nothing does).
    """
    host = template.replace(HOST_TEMPLATE_NAME, name).replace(HOST_TEMPLATE_FORWARD, forward)

    return host, host_problem(host)


def vscode_host(profile: dict, defaults: Optional[dict] = None) -> tuple[str, str]:
    """
    The host a profile's VS Code Ingress gets (empty for none), and a note
    for its status (empty when there is nothing to say).

    Without the chart's vscodeHostTemplate, the profile's own vscodeHost.
    With one, the template's host for the profile's name, whatever the
    profile says: host names are the cluster operator's to give, not each
    admin's, whose free text could otherwise claim a host another service
    on the same ingress controller serves, or a DNS name in any zone
    external-dns writes. A host of the profile's own that differs is
    reported as ignored. A name the template makes no host name of gets no
    Ingress, and the note says why ("Ingress not applied", which makes the
    profile's phase Error).
    """
    own = (profile.get("spec") or {}).get("vscodeHost") or ""
    template = (defaults or {}).get("vscodeHostTemplate") or ""
    if not template:
        return own, ""

    name = (profile.get("metadata") or {}).get("name", "")
    host, problem = templated_host(template, name)

    if problem:
        return (
            "",
            f"Ingress not applied: the chart's vscodeHostTemplate makes {host} of its name, which isn't a host name ({problem})",
        )

    if own and own != host:
        return host, f"its own vscodeHost {own} is ignored: the chart's vscodeHostTemplate gives it {host}"

    return host, ""


@dataclass(frozen=True)
class AccessOption:
    """
    One of the chart's access options (``profileDefaults.access.options``):
    its ``name``, its ``description`` (empty without one), and the
    annotations it lays over the chart's on a profile's VS Code Ingress
    (``ingress_annotations``, empty when it has none) and on its forwards'
    Ingresses (``forward_ingress_annotations``). For the forwards, ``None``
    means the option gives none of its own, and its ``ingress_annotations``
    are laid over theirs instead; ``{}`` means it gives an empty map, which
    lays nothing over them.

    Annotations are all an option has: who may reach a profile is the
    ingress controller's to enforce (a Traefik middleware, say), and an
    option changes no host and no TLS Secret.
    """

    name: str
    description: str = ""
    ingress_annotations: dict = field(default_factory=dict)
    forward_ingress_annotations: Optional[dict] = None


def _is_annotations(value: Any) -> bool:
    """
    Whether *value* is what an access option's annotations may be, as the
    chart checks them: nothing (``None``), or a map of strings.
    """
    if value is None:
        return True

    if not isinstance(value, dict):
        return False

    return all(isinstance(key, str) and isinstance(text, str) for key, text in value.items())


def _access_option(name: Any, settings: Any) -> Optional[AccessOption]:
    """
    The access option the chart calls *name*, from its *settings*; ``None``
    for one the chart refuses (a name that isn't a DNS label, a key other
    than ``description`` and the annotations, annotations that aren't a
    map of strings), which only a profileDefaults written by other means
    could have: a profile that names it then gets no Ingress, rather than
    Ingresses wider than the option meant.

    Its annotations for the forwards stay ``None`` when it has none (the
    key missing, or null), apart from an empty map, which Helm keeps as it
    is given.
    """
    if not isinstance(name, str) or not ACCESS_OPTION_NAME.match(name) or not isinstance(settings, dict):
        return None

    if set(settings) - {"description", *ACCESS_ANNOTATIONS}:
        return None

    description = settings.get("description") or ""
    vscode = settings.get("ingressAnnotations")
    forwards = settings.get("forwardIngressAnnotations")

    if not isinstance(description, str) or not _is_annotations(vscode) or not _is_annotations(forwards):
        return None

    return AccessOption(name, description, dict(vscode or {}), None if forwards is None else dict(forwards))


def access_settings_problem(defaults: Optional[dict] = None) -> str:
    """
    What is wrong with the chart's ``profileDefaults.access`` as a whole, in
    words a profile's status can say, as the chart would refuse it: not a
    map, a key other than ``default`` and ``options`` (a misspelt
    ``Default`` would otherwise leave every profile without its default),
    options that aren't a map, a default that isn't a name. ``""`` when
    nothing is, no access settings at all included.
    """
    access = (defaults or {}).get("access")
    if access is None:
        return ""

    if not isinstance(access, dict):
        return "the chart's profileDefaults.access isn't a map of default and options"

    unknown = sorted(str(key) for key in access if key not in ACCESS_SETTINGS)
    if unknown:
        return f"the chart's profileDefaults.access has {', '.join(unknown)}, which isn't default or options"

    options = access.get("options")
    if options is not None and not isinstance(options, dict):
        return "the chart's profileDefaults.access.options isn't a map of options by name"

    default = access.get("default")
    if default is not None and not isinstance(default, str):
        return "the chart's profileDefaults.access.default isn't an option's name"

    return ""


def access_options(defaults: Optional[dict] = None) -> dict[str, AccessOption]:
    """
    The chart's access options (``profileDefaults.access.options``) by
    name, in the chart's order; none without any, and none while the access
    settings as a whole are wrong (``access_settings_problem``). One the
    chart would have refused is left out (``_access_option``).
    """
    if access_settings_problem(defaults):
        return {}

    access = (defaults or {}).get("access") or {}
    options = access.get("options") or {}

    found = {}
    for name, settings in options.items():
        option = _access_option(name, settings)
        if option:
            found[name] = option

    return found


def access_default(defaults: Optional[dict] = None) -> str:
    """
    The name of the access option a profile without one of its own gets
    (``profileDefaults.access.default``); ``""`` when the chart names none,
    or its access settings are wrong (``access_settings_problem``).
    """
    if access_settings_problem(defaults):
        return ""

    access = (defaults or {}).get("access") or {}

    return str(access.get("default") or "")


def access_option(spec: dict, defaults: Optional[dict] = None) -> tuple[Optional[AccessOption], str]:
    """
    The access option a profile's Ingresses get (its *spec*'s ``access``,
    or without one the chart's default), and what keeps it from having one
    (``""`` when nothing does). ``None`` and no problem: the chart names
    no option for it, and its Ingresses have the chart's annotations.

    It fails closed. A profile that names an option the chart doesn't have
    (removed from the chart since, say), or that would get a default the
    chart doesn't have, gets a problem, and with it no Ingress at all,
    never the default's or the chart's annotations: either may let more
    people reach it than the option it names. So does every profile while
    the chart's access settings as a whole are wrong
    (``access_settings_problem``): which option any of them should have
    can't be told; and while the cluster's Profile CRD can't keep a
    profile's access option (*defaults*' ``CRD_PROBLEM``), which would
    then be dropped as it is written.
    """
    crd_problem = str((defaults or {}).get(CRD_PROBLEM) or "")
    if crd_problem:
        return None, crd_problem

    settings_problem = access_settings_problem(defaults)
    if settings_problem:
        return None, settings_problem

    options = access_options(defaults)

    own = str(spec.get("access") or "")
    if own:
        if own in options:
            return options[own], ""

        return None, f"its access option {own} isn't one of the chart's (profileDefaults.access.options)"

    default = access_default(defaults)
    if not default:
        return None, ""

    if default in options:
        return options[default], ""

    return (
        None,
        f"the chart's default access option {default} (profileDefaults.access.default) isn't one of its options",
    )


def vscode_ingress_annotations(defaults: Optional[dict], option: Optional[AccessOption]) -> dict:
    """
    The annotations of a profile's VS Code Ingress: the chart's
    (``profileDefaults.ingressAnnotations``), with those of its access
    *option* (``None`` for none) laid over them, key by key.
    """
    annotations = dict((defaults or {}).get("ingressAnnotations") or {})

    if option:
        annotations.update(option.ingress_annotations)

    return annotations


def forward_ingress_annotations(defaults: Optional[dict], option: Optional[AccessOption]) -> dict:
    """
    The annotations of a profile's forwards' Ingresses: the chart's for
    forwards (``profileDefaults.forwardIngressAnnotations``, or without
    any its ``ingressAnnotations``), with those of its access *option* laid
    over them, key by key: the option's for forwards, or, when it gives
    none (the key missing, or null), its ``ingressAnnotations``. So VS Code
    and the forwards can differ (VS Code its owner's alone, the forwards
    the team's), or share an option's; an option's empty map for the
    forwards leaves theirs as the chart has them.
    """
    defaults = defaults or {}
    annotations = dict(defaults.get("forwardIngressAnnotations") or defaults.get("ingressAnnotations") or {})

    if option and option.forward_ingress_annotations is None:
        annotations.update(option.ingress_annotations)
    elif option:
        annotations.update(option.forward_ingress_annotations)

    return annotations


def shared_allowlists(defaults: Optional[dict] = None) -> list[allowlist.SharedList]:
    """
    The lists of entries every profile inherits besides HardCode's, as
    ``hardcode_cli.allowlist`` takes them, in order: the chart's
    (``profileDefaults.sharedAllowlist``), then the cluster's shared list
    (``SHARED``: the ConfigMap the admins keep, which declarative mode
    leaves empty).
    """
    defaults = defaults or {}
    chart = str(defaults.get("sharedAllowlist") or "")
    admins = str((defaults.get(SHARED) or {}).get("allowlist") or "")

    return [
        allowlist.SharedList(chart, allowlist.CHART, allowlist.CHART_SECTION),
        allowlist.SharedList(admins, allowlist.SHARED, allowlist.SHARED_SECTION),
    ]


def chart_allowlist_problems(defaults: Optional[dict] = None) -> list[str]:
    """
    What of the chart's shared list (``profileDefaults.sharedAllowlist``)
    no profile is given (``allowlist.shared_problems``), each saying where
    it is, as every profile's status says it. The chart can't check the
    list's lines: the allowlist's parser is this one, and the proxy's.
    """
    text = str((defaults or {}).get("sharedAllowlist") or "")

    return [f"the chart's profileDefaults.sharedAllowlist: {problem}" for problem in allowlist.shared_problems(text)]


def forward_port(value: Any) -> Optional[int]:
    """
    A forward's port as a number, from a spec (an integer, or a whole
    number as JSON may carry one) or a request (digits too); ``None`` for
    anything that isn't a port from 1 to 65535.
    """
    port = None

    if isinstance(value, bool):
        port = None
    elif isinstance(value, int):
        port = value
    elif isinstance(value, float) and value.is_integer():
        port = int(value)
    elif isinstance(value, str) and value.strip().isdigit():
        port = int(value.strip())

    if port is None or not 1 <= port <= 65535:
        return None

    return port


def forward_entries(value: Any) -> list[dict]:
    """
    The entries of a list of forwards (the chart's, the cluster's shared
    list, or a profile's spec), the first of each name: ``{name, port,
    off}``, ``off`` being true for a profile's ``{name, enabled: false}``,
    which switches an inherited forward off. (Not ``off: true``: YAML 1.1,
    which kubectl and Helm read, takes an unquoted ``off`` key for
    ``false``.) Anything that isn't an entry is left out. The port is as
    given, for the status to quote.
    """
    entries: dict[str, dict] = {}

    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict):
            continue

        name = str(item.get("name") or "")
        entry = {"name": name, "port": item.get("port"), "off": item.get("enabled") is False}
        entries.setdefault(name, entry)

    return list(entries.values())


def inherited_forwards(defaults: Optional[dict] = None) -> list[dict]:
    """
    The forwards every profile has, before its own: the chart's
    (``profileDefaults.forwards``), then the cluster's shared list
    (``SHARED``), whose entry for a name the chart has too gives that
    forward its port, where the chart's has it in the list. Each is
    ``{name, port, source}``, ``source`` being ``chart`` or ``shared``:
    whichever gave it its port.
    """
    defaults = defaults or {}
    shared = defaults.get(SHARED) or {}
    inherited: dict[str, dict] = {}

    for source, entries in (("chart", defaults.get("forwards")), ("shared", shared.get("forwards"))):
        for entry in forward_entries(entries):
            inherited[entry["name"]] = {"name": entry["name"], "port": entry["port"], "source": source}

    return list(inherited.values())


def _forward_problem(name: str, port: Any) -> str:
    """
    What keeps a forward from being served, whatever the cluster's hosts:
    its name, or its port; empty when nothing does.
    """
    if not FORWARD_NAME.match(name):
        return f"its name isn't a forward's name ({FORWARD_NAME_RULE})"

    number = forward_port(port)
    if number is None:
        return f"its port {port} isn't a number from 1 to 65535"
    if number in RESERVED_PORTS:
        return f"port {number} is {RESERVED_PORTS[number]}"

    return ""


def effective_forwards(profile: dict, defaults: Optional[dict] = None) -> list[dict]:
    """
    A profile's forwards: those every profile has (``inherited_forwards``:
    the chart's, then the cluster's shared list), each on the port of the
    profile's own entry of the same name when it has one, or switched off
    by its ``{name, enabled: false}``; then the profile's others
    (``spec.forwards``), in their order. A later entry with the same name
    gives the forward its port.

    Each has its ``name``, ``port``, ``source`` (``chart``, ``shared``, or
    ``profile`` for one of the profile's own), ``inheritedPort`` (the port
    the profile's entry replaces; ``None`` when it replaces none),
    ``enabled`` (false when the profile switched it off), ``host`` (what
    the chart's forwardHostTemplate makes of it; empty while the cluster
    has none, or for a forward that isn't served) and ``problem``: why it
    can't be served (its name, its port, a host that isn't a host name, or
    the profile's access option, ``access_option``, which leaves it no
    Ingress), empty when nothing keeps it from it. Whether another profile
    has its host already is ``taken_hosts``' to say.
    """
    defaults = defaults or {}
    name = (profile.get("metadata") or {}).get("name", "")
    template = str(defaults.get("forwardHostTemplate") or "")
    _, access_problem = access_option(profile.get("spec") or {}, defaults)

    inherited = inherited_forwards(defaults)
    inherited_names = {entry["name"] for entry in inherited}
    own = forward_entries((profile.get("spec") or {}).get("forwards"))
    own_by_name = {entry["name"]: entry for entry in own}

    # Those every profile has first, each moved or switched off by the
    # profile's entry of its name, then the profile's others. A profile's
    # "enabled: false" for a forward nobody gives it switches nothing off.
    merged = []
    for entry in inherited:
        mine = own_by_name.get(entry["name"])

        if mine and mine["off"]:
            merged.append({**entry, "inheritedPort": None, "enabled": False})
        elif mine:
            merged.append({**entry, "port": mine["port"], "inheritedPort": entry["port"], "enabled": True})
        else:
            merged.append({**entry, "inheritedPort": None, "enabled": True})

    for entry in own:
        if entry["name"] not in inherited_names and not entry["off"]:
            merged.append(
                {
                    "name": entry["name"],
                    "port": entry["port"],
                    "source": "profile",
                    "inheritedPort": None,
                    "enabled": True,
                }
            )

    forwards = []
    for entry in merged:
        problem = ""
        host = ""

        if entry["enabled"]:
            problem = _forward_problem(entry["name"], entry["port"])

        if entry["enabled"] and template and not problem:
            host, wrong = templated_host(template, name, entry["name"])
            if wrong:
                problem = f"the chart's forwardHostTemplate makes {host} of it, which isn't a host name ({wrong})"
            elif access_problem:
                problem = access_problem

        port = forward_port(entry["port"])
        forwards.append({**entry, "port": entry["port"] if port is None else port, "host": host, "problem": problem})

    return forwards


def profile_order(profile: dict) -> tuple[str, str]:
    """
    Where a profile comes among the namespace's: by when it was made, then
    by name. Of two forwards with the same host, the earlier profile's has
    it.
    """
    metadata = profile.get("metadata") or {}

    return str(metadata.get("creationTimestamp") or ""), str(metadata.get("name") or "")


def served_hosts(ingresses: list[dict], skip: Callable[[dict], bool]) -> dict[str, str]:
    """
    The hosts the namespace's *ingresses* serve, each with whose it is, in
    words that finish "… is already": ``the host of the Ingress <name>``.
    Those *skip* says (given an Ingress's metadata) are left out.
    """
    served: dict[str, str] = {}

    for ingress in ingresses:
        metadata = ingress.get("metadata") or {}
        if skip(metadata):
            continue

        for rule in (ingress.get("spec") or {}).get("rules") or []:
            if rule.get("host"):
                served.setdefault(rule["host"], f"the host of the Ingress {metadata.get('name', '')}")

    return served


def vscode_host_taken(profile: dict, defaults: Optional[dict], ingresses: list[dict]) -> str:
    """
    Whose a profile's VS Code host is already, in words (``served_hosts``),
    when the chart's vscodeHostTemplate makes it and an Ingress in the
    namespace (*ingresses*) that isn't one of the profile's own serves it;
    ``""`` when nobody else has it.

    The host is the cluster's to give, so it mustn't be one somebody else
    serves (the admin's own portal, say), whose users and their sign-ins an
    Ingress controller could then send to the sandbox: the Ingress there
    keeps it, and the profile gets none. Without the template, a profile's
    own host is as it always was, unchecked.
    """
    if not (defaults or {}).get("vscodeHostTemplate"):
        return ""

    host, _ = vscode_host(profile, defaults)
    if not host:
        return ""

    name = profile["metadata"]["name"]

    def its_own(metadata: dict) -> bool:
        return (metadata.get("labels") or {}).get(LABEL_PROFILE) == name

    return served_hosts(ingresses, its_own).get(host, "")


def taken_hosts(
    profile: dict,
    profiles: list[dict],
    defaults: Optional[dict],
    ingresses: list[dict],
    all_forwards: bool = False,
) -> dict[str, str]:
    """
    The hosts *profile*'s forwards can't have, each with whose it is, in
    words that finish "… is already": the host of every Ingress in the
    namespace that isn't the operator's (the admin's own, say), every VS
    Code host (the profile's own included), and the forward hosts of every
    profile made before it (``profile_order``), or with *all_forwards* of
    every other profile, as the admin API refuses one someone has.

    A VS Code host is never a forward's, whichever profile is older: an
    Ingress controller may send the requests for a host to either of two
    Ingresses that have it, and a VS Code address carries its token. The
    profiles being deleted (*profiles* is the namespace's, as listed) are
    left out.
    """
    name = profile["metadata"]["name"]
    here = profile_order(profile)

    # Somebody else's Ingresses first: the operator's own are the profiles'.
    def operators(metadata: dict) -> bool:
        return (metadata.get("labels") or {}).get(MANAGED_BY) == OPERATOR

    taken = served_hosts(ingresses, operators)

    others = [
        other
        for other in profiles
        if other["metadata"]["name"] != name and not other["metadata"].get("deletionTimestamp")
    ]

    own_host, _ = vscode_host(profile, defaults)
    if own_host:
        taken.setdefault(own_host, "this profile's VS Code host")

    for other in others:
        host, _ = vscode_host(other, defaults)
        if host:
            taken.setdefault(host, f"profile {other['metadata']['name']}'s VS Code host")

    for other in sorted(others, key=profile_order):
        if not all_forwards and profile_order(other) >= here:
            continue

        for forward in effective_forwards(other, defaults):
            if forward["host"] and not forward["problem"]:
                whose = f"the host of profile {other['metadata']['name']}'s forward {forward['name']}"
                taken.setdefault(forward["host"], whose)

    return taken


def forward_states(forwards: list[dict], taken: dict[str, str]) -> list[dict]:
    """
    *forwards* (``effective_forwards``) with ``problem`` saying, too, when
    another has a forward's host already (*taken*, ``taken_hosts``).
    """
    states = []

    for forward in forwards:
        problem = forward["problem"]
        if not problem and forward["host"] in taken:
            problem = f"{forward['host']} is already {taken[forward['host']]}"

        states.append({**forward, "problem": problem})

    return states


def served_forwards(forwards: list[dict], taken: dict[str, str]) -> list[dict]:
    """
    The forwards that get an Ingress: those with a host, nothing keeping
    them from being served, and a host nobody else has (*taken*).
    """
    return [forward for forward in forward_states(forwards, taken) if forward["host"] and not forward["problem"]]


def effective_languages(spec: dict, defaults: Optional[dict] = None) -> list[str]:
    """
    The languages and tools a profile is built around, in catalogue order.

    The profile's own list when it has one (an empty list means none), else
    the chart's ``profileDefaults.languages`` when that names any, else every
    one, as the default image has them all. Keys the catalogue doesn't know
    are left out.
    """
    chosen = spec.get("languages")

    if chosen is None:
        chosen = (defaults or {}).get("languages") or list(langs.LANGS)

    return [key for key in langs.LANGS if key in chosen]


def effective_packages(spec: dict) -> list[str]:
    """
    The profile's own Ubuntu packages, in their order and without repeats.
    Anything that isn't a package's name by Debian's rule is left out, as
    the CRD refuses it: only names ever reach the VS Code container.
    """
    named = [item for item in spec.get("packages") or [] if isinstance(item, str)]

    return list(dict.fromkeys(name for name in named if packages.PACKAGE_NAME.match(name)))


def lan_settings(defaults: Optional[dict] = None) -> dict:
    """
    Whether this cluster lets a profile's names reach an address on its
    network (``profileDefaults.lan.enabled``, off unless the chart says
    so), and the ranges no name may be pinned into (``.clusterRanges``):
    the cluster's own pod and service ranges, which the operator can't read
    for itself with the namespace's permissions only. Without them, the
    operator takes no pin at all (``lan_off``).

    Only the chart decides: a profile's spec can't switch it on.
    """
    settings = (defaults or {}).get("lan") or {}
    if not isinstance(settings, dict):
        settings = {}

    cluster_ranges = settings.get("clusterRanges") or []
    if not isinstance(cluster_ranges, list):
        cluster_ranges = []

    return {"enabled": settings.get("enabled") is True, "clusterRanges": [str(item) for item in cluster_ranges]}


# Why the operator ignores a pin, when it does.
LAN_OFF = "this cluster doesn't let names reach its network (the chart's profileDefaults.lan.enabled)"
LAN_NO_CLUSTER_RANGES = "list the cluster's pod and service ranges in profileDefaults.lan.clusterRanges first"
LAN_CLUSTER = "inside the cluster's own pod or service ranges (the chart's profileDefaults.lan.clusterRanges)"

# The sandbox's own network that pins are checked against: none, since a
# cluster has no devnet. The operator gives the renderer an empty
# DEVNET_SUBNET to match, and the cluster's own ranges (CLUSTER_RANGES).
CLUSTER_DEVNET: tuple[str, ...] = ()


def lan_off(settings: dict) -> str:
    """
    Why the operator takes none of a profile's pins on this cluster (with
    the *settings* of ``lan_settings``): the chart doesn't switch them on,
    or it doesn't list the cluster's own ranges, without which a pin could
    reach the API server, a pod or a node. ``""`` when it takes them.
    """
    if not settings["enabled"]:
        return LAN_OFF
    if not settings["clusterRanges"]:
        return LAN_NO_CLUSTER_RANGES

    return ""


def effective_pins(text: str, internal_ranges: str, settings: dict) -> list[dict]:
    """
    The names a profile's allowlist (*text*) pins to an address on the
    network, each as ``allowlist.Pin.as_dict`` with ``ignored``: why the
    operator leaves it out of the proxy's rules and the NetworkPolicy
    (it takes no pins on this cluster, ``lan_off``, or the address is in
    the cluster's own ranges), ``""`` when it doesn't. A pin with a problem
    of its own (``problem``) is passed on, and the proxy refuses to start
    with it, as it does with any invalid line.
    """
    ranges = lan.internal_ranges(internal_ranges)
    off = lan_off(settings)
    found = []

    for pin in allowlist.pins(text, ranges, CLUSTER_DEVNET):
        ignored = off
        if not ignored and not pin.problem and lan.in_ranges(pin.address, settings["clusterRanges"]):
            ignored = LAN_CLUSTER

        found.append({**pin.as_dict(), "ignored": ignored})

    return found


def kvm_settings(defaults: Optional[dict] = None) -> dict:
    """
    What the chart says of KVM on the nodes, as the operator is given it
    (``kvm`` in *defaults*, from the chart's kvm block): whether the device
    plugin runs (``devicePlugin``), and the gid that owns /dev/kvm there
    (``group``; None when the chart names none).
    """
    kvm = (defaults or {}).get("kvm") or {}
    group = kvm.get("group")
    whole = isinstance(group, int) and not isinstance(group, bool) and group > 0

    return {"devicePlugin": kvm.get("devicePlugin") is True, "group": group if whole else None}


def vm_kvm(defaults: Optional[dict] = None) -> tuple[str, str]:
    """
    How a VM gets KVM on this cluster: ``plugin`` (the chart's device
    plugin), ``privileged`` (its fallback, profileDefaults.vm.privileged,
    with the nodes' kvm.group, which the sidecar's user needs to open the
    node's /dev/kvm), or ``""`` with why not.
    """
    kvm = kvm_settings(defaults)
    if kvm["devicePlugin"]:
        return "plugin", ""

    chart = (defaults or {}).get("vm") if isinstance((defaults or {}).get("vm"), dict) else {}
    if chart.get("privileged") is not True:
        return "", VM_NO_KVM
    if kvm["group"] is None:
        return "", VM_NO_GROUP

    return "privileged", ""


def mebibytes(size: float) -> str:
    """
    A number of bytes as a Kubernetes quantity in whole MiB, rounded up.
    """
    return f"{math.ceil(size / (1024 * 1024))}Mi"


def vm_disk_size(size: str) -> str:
    """
    The size of the PVC for a guest disk of *size*, so that the guest gets
    all of it on an ext4 volume as mke2fs makes it by default: the disk,
    the headroom the sidecar keeps on the volume (qcow2's tables, and some
    to spare), and what the filesystem keeps from the sidecar's user (its
    root reserve, metadata and journal, and some fixed room:
    VM_VOLUME_*). About 8.5% more than *size*, and some 400 MiB.

    A filesystem that keeps more than that leaves the guest less, which the
    sidecar says, and the profile's status with it.
    """
    # What the sidecar needs free for its user: room = free * (1 -
    # fraction) - bytes, at least the disk.
    free = (quantity_bytes(size) + VM_DISK_HEADROOM_BYTES) / (1 - VM_DISK_HEADROOM_FRACTION)

    # The volume that leaves that much free, with the filesystem's fixed
    # room taken first and its fractions of the whole volume after.
    kept = VM_VOLUME_RESERVED_FRACTION + VM_VOLUME_METADATA_FRACTION
    return mebibytes((free + VM_VOLUME_FIXED_BYTES) / (1 - kept))


def vm_resources(own_resources: bool, configured: Any, memory: str) -> dict:
    """
    The VM sidecar's resources: *configured* (the profile's vmResources,
    else the chart's) as given while the operator adds nothing of its own
    (``built_in_resources`` off). While it does, the guest's *memory* is
    asked for (unless *configured* asks for something), and the memory
    limit is at least that and qemu's overhead (VM_OVERHEAD): never less,
    which would OOM-kill a guest that has only grown into the memory it
    was given.
    """
    block = copy.deepcopy(configured) if isinstance(configured, dict) else {}
    if not own_resources:
        return block

    needed = quantity_bytes(memory) + VM_OVERHEAD
    requests = dict(block.get("requests") or {"cpu": VM_CPU_REQUEST, "memory": memory})
    limits = dict(block.get("limits") or {})

    given = str(limits.get("memory") or "")
    if not is_quantity(given) or quantity_bytes(given) < needed:
        limits["memory"] = mebibytes(needed)

    # Kubernetes refuses a request above its limit.
    asked = str(requests.get("memory") or "")
    if is_quantity(asked) and quantity_bytes(asked) > quantity_bytes(limits["memory"]):
        requests["memory"] = limits["memory"]

    return {**block, "requests": requests, "limits": limits}


def vm_settings(spec: dict, defaults: Optional[dict] = None) -> dict:
    """
    The profile's VM, as the operator runs it: spec.vm over the chart's
    profileDefaults.vm over VM_DEFAULTS, with ``privileged`` the chart's
    alone (the CRD has no such field), ``kvm`` how the sidecar gets
    /dev/kvm (``plugin``: the device plugin; ``privileged``: the chart's
    fallback, a privileged sidecar and the node's /dev/kvm; ``""``: no
    sidecar, with the VM off, or on and nothing to give it KVM, or with
    settings it can't run with), and ``problem`` why it has no sidecar
    while it is on.
    """
    own = spec.get("vm") if isinstance(spec.get("vm"), dict) else {}
    chart = (defaults or {}).get("vm") if isinstance((defaults or {}).get("vm"), dict) else {}

    def pick(key: str) -> Any:
        for source in (own, chart):
            if source.get(key) not in (None, ""):
                return source[key]
        return VM_DEFAULTS.get(key)

    vm = {
        "enabled": pick("enabled") is True,
        "image": str(pick("image")),
        "cpus": pick("cpus"),
        "memory": str(pick("memory")),
        "size": str(pick("size")),
        "storageClass": str(pick("storageClass") or ""),
        "privileged": chart.get("privileged") is True,
        "kvm": "",
        "problem": "",
    }
    if not vm["enabled"]:
        return vm

    cpus = vm["cpus"]
    if isinstance(cpus, bool) or not isinstance(cpus, int) or not 1 <= cpus <= VM_MAX_CPUS:
        vm["problem"] = f"vm.cpus is a whole number of CPUs from 1 to {VM_MAX_CPUS}, not {cpus!r}"
    elif not is_quantity(vm["memory"]) or quantity_bytes(vm["memory"]) < VM_MIN_MEMORY:
        vm["problem"] = f"vm.memory is at least 512Mi, a size such as 4Gi, not {vm['memory']!r}"
    elif not is_quantity(vm["size"]) or quantity_bytes(vm["size"]) < VM_MIN_SIZE:
        vm["problem"] = f"vm.size is at least 1Gi, a size such as 50Gi, not {vm['size']!r}"
    else:
        vm["kvm"], vm["problem"] = vm_kvm(defaults)

    return vm


def effective_devices(spec: dict, defaults: Optional[dict] = None) -> tuple[list[str], list[str], str]:
    """
    The devices the profile asks for its VS Code container (spec.devices,
    those HardCode knows), those it is given (through the device plugin,
    which only then), and why it isn't given those it asks for.
    """
    asked = [device for device in DEVICES if device in (spec.get("devices") or [])]
    if not asked:
        return [], [], ""

    if not kvm_settings(defaults)["devicePlugin"]:
        return asked, [], DEVICE_NO_PLUGIN

    return asked, asked, ""


def weakened(vm: dict, given: list[str]) -> list[str]:
    """
    How the profile's sandbox is weakened, in the words the desktop app's
    header uses: kvm while a VM sidecar or the VS Code container has
    /dev/kvm, kvm (privileged) while the VM's sidecar is privileged for it.
    """
    if vm["kvm"] == "privileged":
        return ["kvm (privileged)"]
    if vm["kvm"] == "plugin" or "kvm" in given:
        return ["kvm"]

    return []


def effective_spec(profile: dict, defaults: Optional[dict] = None) -> dict:
    """
    The profile's spec, with the operator's defaults filled in, and
    ``proxyAllowlist``: the allowlist the proxy is given, the profile's own
    (``allowlist``) with the entries this HardCode provides to its
    languages, the chart's shared entries (``chartAllowlist``) and the
    cluster's (``clusterSharedAllowlist``, from *defaults*' ``SHARED``), and
    without the pins the operator ignores (``lan``, ``effective_pins``).

    The Docker sidecar's and CoreDNS's images have no built-in default: the
    chart pins them (``profileDefaults``), and they are None without one
    (``pinned_image`` refuses to render them).

    Each container's resources are the profile's block, else the chart's,
    else the operator's own; with those switched off
    (``built_in_resources``), the profile's or the chart's block as it is,
    else ``{}``: no requests and no limits.

    ``docker.pruneHours`` is the profile's, else the chart's (``prune_hours``).

    ``vm`` is its VM (``vm_settings``), ``vmResources`` its sidecar's
    resources (``vm_resources``), ``devices`` the devices it asks for its
    VS Code container and ``devicesGiven`` those it gets
    (``effective_devices``), with ``devicesProblem`` why not; ``kvmGroup``
    the gid that owns /dev/kvm on the nodes (``kvm_settings``), and
    ``weakened`` what weakens its sandbox (``weakened``).

    ``vscodeHost`` is the host its Ingress gets, from the chart's template
    when there is one (``vscode_host``), and ``vscodeHostNote`` what its
    status says about that. ``forwards`` are its forwards
    (``effective_forwards``), and ``networkPolicy.ingressFrom`` the peers
    that may reach its VS Code pod, which only the chart sets (empty:
    anywhere). ``accessOption`` is the name of the access option its
    Ingresses get (``access_option``; empty for none), and
    ``accessProblem`` what keeps it from having one, which leaves it no
    Ingress at all; its annotations aren't here, as members see this.
    """
    spec = profile.get("spec") or {}
    own_resources = built_in_resources(defaults)

    def pick(*keys: str, fallback: Any = None) -> Any:
        return _pick(spec, defaults or {}, *keys, fallback=fallback)

    def resources(key: str, built_in: dict) -> dict:
        # Without the operator's own, exactly what is configured: nothing is
        # added to it, not even a memory limit.
        if not own_resources:
            configured = pick(key, fallback={})
            return copy.deepcopy(configured) if isinstance(configured, dict) else {}

        # A profile's resources without a memory limit inherit the chart's
        # (profileDefaults), and only without one there the built-in limit.
        inherited = with_memory_limit((defaults or {}).get(key), built_in)

        return with_memory_limit(pick(key, fallback=built_in), inherited)

    own_allowlist = spec.get("allowlist") or ""
    inherited_lists = shared_allowlists(defaults)
    languages = effective_languages(spec, defaults)
    access, access_problem = access_option(spec, defaults)

    internal_ranges = pick("internalRanges", fallback="")
    lan_config = lan_settings(defaults)
    pins = effective_pins(own_allowlist, internal_ranges, lan_config)
    ignored = {pin["name"]: pin["ignored"] for pin in pins if pin["ignored"]}
    vscode_host_name, vscode_host_note = vscode_host(profile, defaults)
    vm = vm_settings(spec, defaults)
    devices_asked, devices_given, devices_problem = effective_devices(spec, defaults)

    # Who may reach the VS Code pod is the chart's alone, as the CRD has no
    # field for it. A list that isn't one is passed on as it is: the API
    # server refuses the policy, rather than the pod being left open.
    ingress_from = ((defaults or {}).get("networkPolicy") or {}).get("ingressFrom") or []

    return {
        "image": pick("image", fallback="hardcode-vscode:latest"),
        "squidImage": pick("squidImage", fallback="hardcode-squid:latest"),
        "dockerImage": pick("docker", "image"),
        "corednsImage": pick("coredns", "image"),
        "imagePullPolicy": pick("imagePullPolicy", fallback="IfNotPresent"),
        "imagePullSecrets": pick("imagePullSecrets", fallback=[]),
        "allowlist": own_allowlist,
        "chartAllowlist": inherited_lists[0].text,
        "clusterSharedAllowlist": inherited_lists[1].text,
        "proxyAllowlist": allowlist.render(allowlist.ignore_pins(own_allowlist, ignored), languages, inherited_lists),
        "lan": {**lan_config, "pins": pins},
        "languages": languages,
        "extensions": list(spec.get("extensions") or []),
        "packages": effective_packages(spec),
        "suspended": bool(spec.get("suspended")),
        "user": spec.get("user") or "dev",
        "upstreamDNS": pick("upstreamDNS", fallback="/etc/resolv.conf"),
        "internalRanges": internal_ranges,
        "clientRanges": pick("clientRanges", fallback=""),
        "home": {
            "size": pick("home", "size", fallback="20Gi"),
            "storageClass": pick("home", "storageClass", fallback=""),
        },
        "shared": {
            "size": pick("shared", "size", fallback="5Gi"),
            "storageClass": pick("shared", "storageClass", fallback=""),
        },
        "docker": {
            "enabled": pick("docker", "enabled", fallback=True),
            "privileged": pick("docker", "privileged", fallback=True),
            "size": pick("docker", "size", fallback="30Gi"),
            "storageClass": pick("docker", "storageClass", fallback=""),
            "pruneHours": prune_hours(spec, defaults),
        },
        "resources": resources("resources", VSCODE_RESOURCES),
        "dockerResources": resources("dockerResources", DOCKER_RESOURCES),
        "squidResources": resources("squidResources", SQUID_RESOURCES),
        "corednsResources": resources("corednsResources", COREDNS_RESOURCES),
        "renderAllowlistResources": resources("renderAllowlistResources", RENDER_RESOURCES),
        "chownVolumesResources": resources("chownVolumesResources", CHOWN_RESOURCES),
        "seedHomeResources": resources("seedHomeResources", SEED_RESOURCES),
        "vm": vm,
        "vmResources": vm_resources(own_resources, pick("vmResources"), vm["memory"]) if vm["kvm"] else {},
        "devices": devices_asked,
        "devicesGiven": devices_given,
        "devicesProblem": devices_problem,
        "kvmGroup": kvm_settings(defaults)["group"],
        "weakened": weakened(vm, devices_given),
        "env": spec.get("env") or {},
        "extraVolumes": spec.get("extraVolumes") or [],
        "extraVolumeMounts": spec.get("extraVolumeMounts") or [],
        "vscodeHost": vscode_host_name,
        "vscodeHostNote": vscode_host_note,
        "vscodeToken": spec.get("vscodeToken") or "",
        "accessOption": access.name if access else "",
        "accessProblem": access_problem,
        "forwards": effective_forwards(profile, defaults),
        "networkPolicy": {
            "enabled": pick("networkPolicy", "enabled", fallback=True),
            "squidEgressCIDR": pick("networkPolicy", "squidEgressCIDR", fallback="0.0.0.0/0"),
            "squidEgressExcept": pick("networkPolicy", "squidEgressExcept", fallback=list(PRIVATE_RANGES)),
            "ingressFrom": copy.deepcopy(ingress_from),
        },
    }


# ---------------------------------------------------------------------------
# Building blocks
# ---------------------------------------------------------------------------


def labels(profile: dict, component: str) -> dict:
    """
    The labels on everything a profile owns.
    """
    return {
        "app.kubernetes.io/name": "hardcode",
        "app.kubernetes.io/managed-by": "hardcode-operator",
        LABEL_PROFILE: profile["metadata"]["name"],
        LABEL_COMPONENT: component,
    }


def selector(profile: dict, component: str) -> dict:
    """
    The labels that pick one component's pods.
    """
    return {LABEL_PROFILE: profile["metadata"]["name"], LABEL_COMPONENT: component}


def owner_reference(profile: dict) -> dict:
    """
    Makes the Profile the owner: deleting it deletes what it owns.
    """
    return {
        "apiVersion": API_VERSION,
        "kind": "Profile",
        "name": profile["metadata"]["name"],
        "uid": profile["metadata"]["uid"],
        "controller": True,
        "blockOwnerDeletion": True,
    }


def meta(profile: dict, name: str, component: str) -> dict:
    """
    The metadata of an object the profile owns.
    """
    return {
        "name": name,
        "namespace": profile["metadata"]["namespace"],
        "labels": labels(profile, component),
        "ownerReferences": [owner_reference(profile)],
    }


def proxy_env(proxy_url: str) -> list[dict]:
    """
    The proxy variables, in both the capitalised and the lower-case spelling,
    since tools disagree on which they read.
    """
    no_proxy = "localhost,127.0.0.1,::1"
    variables = (
        ("HTTP_PROXY", proxy_url),
        ("HTTPS_PROXY", proxy_url),
        ("NO_PROXY", no_proxy),
        ("http_proxy", proxy_url),
        ("https_proxy", proxy_url),
        ("no_proxy", no_proxy),
    )

    return [{"name": name, "value": value} for name, value in variables]


def path_for(obj: dict) -> str:
    """
    The REST path of an object.
    """
    metadata = obj["metadata"]
    return f"{collection_path(metadata['namespace'], obj['apiVersion'], obj['kind'])}/{metadata['name']}"


def collection_path(namespace: str, api_version: str, kind: str) -> str:
    """
    The REST path of the objects of one kind in a namespace.
    """
    base = "/api/v1" if api_version == "v1" else f"/apis/{api_version}"
    return f"{base}/namespaces/{namespace}/{PLURALS[kind]}"


def pvc_template(name: str, size: str, storage_class: str) -> dict:
    """
    A StatefulSet claim template; the cluster's default storage class unless
    one is named.
    """
    spec: dict = {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": size}}}
    if storage_class:
        spec["storageClassName"] = storage_class

    return {"metadata": {"name": name}, "spec": spec}


def claim_templates(spec: dict) -> list[dict]:
    """
    The three claims every VS Code container StatefulSet is created with.

    The Docker data claim is there even with the daemon switched off: a
    StatefulSet's claim templates can't change afterwards, and the daemon can
    be switched on later.
    """
    return [
        pvc_template("home", spec["home"]["size"], spec["home"]["storageClass"]),
        pvc_template("shared", spec["shared"]["size"], spec["shared"]["storageClass"]),
        pvc_template("docker-data", spec["docker"]["size"], spec["docker"]["storageClass"]),
    ]


# ---------------------------------------------------------------------------
# One profile's objects
# ---------------------------------------------------------------------------


@dataclass
class _Build:
    """
    What every part of a profile's rendering needs to know.
    """

    profile: dict
    spec: dict
    defaults: dict
    ctx: dict
    names: Names
    namespace: str

    @property
    def squid_fqdn(self) -> str:
        return f"{self.names.squid}.{self.namespace}.svc.cluster.local"

    @property
    def proxy_url(self) -> str:
        return f"http://{self.squid_fqdn}:3128"

    @property
    def home(self) -> str:
        return f"/home/{self.spec['user']}"

    @property
    def replicas(self) -> int:
        return 0 if self.spec["suspended"] else 1

    @property
    def dns_ip(self) -> Optional[str]:
        return self.ctx.get("dnsClusterIP")

    @property
    def forwards(self) -> list[dict]:
        """
        The forwards that get an Ingress: those whose host nobody else has
        (the operator's ``takenHosts``; nobody's without them).
        """
        return served_forwards(self.spec["forwards"], self.ctx.get("takenHosts") or {})

    @property
    def access_option(self) -> Optional[AccessOption]:
        """
        The access option the profile's Ingresses get (``access_option``);
        ``None`` for none, or for one it can't have, when it gets no
        Ingress at all.
        """
        return access_option(self.profile.get("spec") or {}, self.defaults)[0]

    @property
    def vm_on(self) -> bool:
        """
        Whether the profile's VS Code pod has a VM sidecar: the VM is on,
        and the cluster gives it KVM (``vm_settings``).
        """
        return bool(self.spec["vm"]["kvm"])

    @property
    def kvm_group(self) -> list[int]:
        """
        The pod's supplementary groups: the gid that owns /dev/kvm on the
        nodes, while a container of the pod has /dev/kvm (the VM sidecar, or
        the VS Code container's devices), so that its unprivileged user can
        open it; none otherwise, and none when the chart names no group.
        """
        uses_kvm = self.vm_on or "kvm" in self.spec["devicesGiven"]
        group = self.spec["kvmGroup"]

        return [group] if uses_kvm and group else []

    @property
    def forward_ports(self) -> list[int]:
        """
        The ports of the VS Code pod the forwards reach, each once: two
        forwards may name the same port.
        """
        return list(dict.fromkeys(forward["port"] for forward in self.forwards))

    def meta(self, name: str, component: str) -> dict:
        return meta(self.profile, name, component)

    def labels(self, component: str) -> dict:
        return labels(self.profile, component)

    def selector(self, component: str) -> dict:
        return selector(self.profile, component)

    def pods_of(self, component: str) -> dict:
        """
        A NetworkPolicy peer: the pods of one of this profile's components.
        """
        return {"podSelector": {"matchLabels": self.selector(component)}}


def _render_allowlist_init(build: _Build) -> dict:
    """
    The init container that renders the allowlist into squid's and CoreDNS's
    configuration, as the Compose stack's one-shot ``allowlist`` service does.
    """
    spec = build.spec

    return {
        "name": "render-allowlist",
        "image": spec["squidImage"],
        "imagePullPolicy": spec["imagePullPolicy"],
        "command": ["/usr/local/bin/allowlist-render"],
        "resources": spec["renderAllowlistResources"],
        "securityContext": {"runAsUser": 0},
        "env": [
            {"name": "UPSTREAM_DNS", "value": spec["upstreamDNS"]},
            # The VS Code container reaches squid by name, so the DNS filter answers for it.
            {"name": "EXTRA_ZONES", "value": build.squid_fqdn},
            {"name": "INTERNAL_RANGES", "value": spec["internalRanges"]},
            {"name": "CLIENT_RANGES", "value": spec["clientRanges"]},
            # A cluster has no devnet (the renderer's default is Compose's);
            # its own pod and service ranges are what no pin, and no request
            # through the proxy, may reach.
            {"name": "DEVNET_SUBNET", "value": " ".join(CLUSTER_DEVNET)},
            {"name": "CLUSTER_RANGES", "value": " ".join(spec["lan"]["clusterRanges"])},
        ],
        "volumeMounts": [
            {"name": "allowlist", "mountPath": "/config", "readOnly": True},
            {"name": "generated", "mountPath": "/out"},
        ],
    }


def _config_maps(build: _Build) -> list[dict]:
    """
    The allowlist, the VS Code extensions the profile wants, and the public
    half of the profile's proxy CA.

    The extension list is mounted as a directory, which the kubelet keeps up
    to date in a running pod: the VS Code container watches it and installs
    or removes extensions by itself, so a change doesn't restart the pod.
    """
    spec = build.spec
    wanted = langs.extension_list(spec["languages"], spec["extensions"])

    vm = []
    if build.vm_on:
        vm = [
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": build.meta(build.names.vm, "config"),
                "data": {"size": spec["vm"]["size"], VM_SSH_CONFIG: vm_ssh_config()},
            }
        ]

    return vm + [
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": build.meta(build.names.allowlist, "config"),
            "data": {"allowlist.txt": spec["proxyAllowlist"]},
        },
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": build.meta(build.names.extensions, "config"),
            "data": {"wanted": wanted},
        },
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": build.meta(build.names.proxy_ca_public, "config"),
            "data": {"ca.pem": build.ctx["caCert"]},
        },
    ]


def vm_ssh_config() -> str:
    """
    The ssh client's configuration for ``ssh vm`` in the VS Code container:
    the guest's SSH server on the pod's own loopback, as dev, with the
    profile's VM key, straight there (not through the proxy, which the
    image's Host * stanza sends everything else through), and a known-hosts
    file of its own that takes the guest's host key the first time.
    """
    return f"""# HardCode: ssh vm reaches this profile's virtual machine, the VM sidecar of
# this pod, on the pod's own loopback (the operator's <profile>-vm ConfigMap).
Host vm
    HostName 127.0.0.1
    Port 2222
    User dev
    IdentityFile {VM_KEY_DIRECTORY}/id_ed25519
    IdentitiesOnly yes
    ProxyCommand none
    UserKnownHostsFile {VM_KNOWN_HOSTS_DIRECTORY}/known_hosts
    StrictHostKeyChecking accept-new
    LogLevel ERROR
"""


def _squid_service(build: _Build) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": build.meta(build.names.squid, "squid"),
        "spec": {
            "type": "ClusterIP",
            "selector": build.selector("squid"),
            "ports": [{"name": "proxy", "port": 3128, "targetPort": "proxy"}],
        },
    }


def _squid_deployment(build: _Build) -> dict:
    spec, names = build.spec, build.names

    squid = {
        "name": "squid",
        "image": spec["squidImage"],
        "imagePullPolicy": spec["imagePullPolicy"],
        "ports": [{"name": "proxy", "containerPort": 3128}],
        "securityContext": {
            "runAsUser": 13,
            "runAsGroup": 13,
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
        },
        "readinessProbe": {"tcpSocket": {"port": "proxy"}, "periodSeconds": 5},
        "livenessProbe": {"tcpSocket": {"port": "proxy"}, "periodSeconds": 20},
        "resources": spec["squidResources"],
        "volumeMounts": [
            {"name": "generated", "mountPath": "/etc/squid/generated", "subPath": "squid", "readOnly": True},
            {"name": "proxy-ca", "mountPath": "/proxy-ca", "readOnly": True},
            {"name": "spool", "mountPath": "/var/spool/squid"},
        ],
    }

    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": build.meta(names.squid, "squid"),
        "spec": {
            "replicas": build.replicas,
            # Recreate: a policy change stops the old proxy before the new one
            # starts. A replacement that can't start means no proxy, never the
            # previous policy carrying on.
            "strategy": {"type": "Recreate"},
            "selector": {"matchLabels": build.selector("squid")},
            "template": {
                "metadata": {
                    "labels": build.labels("squid"),
                    # A new allowlist changes the pod template, which rolls the pod.
                    "annotations": {ANNOTATION_ALLOWLIST_HASH: build.ctx["allowlistHash"]},
                },
                "spec": {
                    "automountServiceAccountToken": False,
                    "imagePullSecrets": spec["imagePullSecrets"],
                    "securityContext": {"fsGroup": 13},  # squid's group reads the CA
                    "initContainers": [_render_allowlist_init(build)],
                    "containers": [squid],
                    "volumes": [
                        {"name": "allowlist", "configMap": {"name": names.allowlist}},
                        {"name": "generated", "emptyDir": {}},
                        {"name": "spool", "emptyDir": {}},
                        {"name": "proxy-ca", "secret": {"secretName": names.proxy_ca, "defaultMode": 0o440}},
                    ],
                },
            },
        },
    }


def _dns_service(build: _Build) -> dict:
    service: dict = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": build.meta(build.names.dns, "coredns"),
        "spec": {
            "type": "ClusterIP",
            "selector": build.selector("coredns"),
            "ports": [
                {"name": "dns-udp", "port": 53, "targetPort": "dns-udp", "protocol": "UDP"},
                {"name": "dns-tcp", "port": 53, "targetPort": "dns-tcp", "protocol": "TCP"},
            ],
        },
    }

    # The VS Code container's resolver is this Service's address, so once Kubernetes has
    # allocated one it is kept; the first time, it is left to Kubernetes.
    if build.dns_ip:
        service["spec"]["clusterIP"] = build.dns_ip

    return service


def _coredns_deployment(build: _Build) -> dict:
    spec, names = build.spec, build.names

    coredns = {
        "name": "coredns",
        "image": pinned_image(spec, "corednsImage", "coredns.image"),
        "imagePullPolicy": spec["imagePullPolicy"],
        "args": ["-conf", "/etc/coredns/Corefile"],
        "ports": [
            {"name": "dns-udp", "containerPort": 53, "protocol": "UDP"},
            {"name": "dns-tcp", "containerPort": 53, "protocol": "TCP"},
        ],
        "securityContext": {
            "runAsUser": 65532,
            "runAsGroup": 65532,
            "readOnlyRootFilesystem": True,
            "allowPrivilegeEscalation": False,
            # Port 53 is a privileged port; that is the one capability it keeps.
            "capabilities": {"drop": ["ALL"], "add": ["NET_BIND_SERVICE"]},
        },
        "readinessProbe": {"tcpSocket": {"port": "dns-tcp"}, "periodSeconds": 5},
        "resources": spec["corednsResources"],
        "volumeMounts": [{"name": "generated", "mountPath": "/etc/coredns", "readOnly": True}],
    }

    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": build.meta(names.coredns, "coredns"),
        "spec": {
            "replicas": build.replicas,
            "strategy": {"type": "Recreate"},
            "selector": {"matchLabels": build.selector("coredns")},
            "template": {
                "metadata": {
                    "labels": build.labels("coredns"),
                    "annotations": {ANNOTATION_ALLOWLIST_HASH: build.ctx["allowlistHash"]},
                },
                "spec": {
                    "automountServiceAccountToken": False,
                    "imagePullSecrets": spec["imagePullSecrets"],
                    "initContainers": [_render_allowlist_init(build)],
                    "containers": [coredns],
                    "volumes": [
                        {"name": "allowlist", "configMap": {"name": names.allowlist}},
                        {"name": "generated", "emptyDir": {}},
                    ],
                },
            },
        },
    }


def _vscode_service(build: _Build) -> dict:
    """
    VS Code's Service. While the profile has a VM, its pod is ready only
    once the guest is (the sidecar's readiness check): the Service sends to
    the pod all the same (publishNotReadyAddresses), so that a booting or
    rebooting guest never takes VS Code offline.
    """
    spec = {
        "type": "ClusterIP",
        "selector": build.selector("vscode"),
        "ports": [{"name": "vscode", "port": 8000, "targetPort": "vscode"}],
    }
    if build.vm_on:
        spec["publishNotReadyAddresses"] = True

    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": build.meta(build.names.vscode, "vscode"),
        "spec": spec,
    }


def _forwards_service(build: _Build) -> Optional[dict]:
    """
    The forwards' Service, while the profile has a forward to serve: each
    forward port of the VS Code pod, as it is. A server in the VS Code
    container and a port Docker publishes (``docker run -p``, which
    rootlesskit's port driver opens in the pod) are both ports of the pod,
    which its containers share. The ports aren't declared on the
    containers, so that a forward never changes the pod, nor restarts it.
    """
    ports = build.forward_ports
    if not ports:
        return None

    # A Service's port names are at most 15 characters: forward-65535 is 13.
    spec = {
        "type": "ClusterIP",
        "selector": build.selector("vscode"),
        "ports": [{"name": f"forward-{port}", "port": port, "targetPort": port, "protocol": "TCP"} for port in ports],
    }

    # As VS Code's: a booting guest doesn't take the forwards offline.
    if build.vm_on:
        spec["publishNotReadyAddresses"] = True

    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": build.meta(build.names.forwards, "forwards"),
        "spec": spec,
    }


def _vscode_env(build: _Build) -> list[dict]:
    """
    The VS Code container's environment: the proxy, the Docker daemon beside
    it when there is one, the VS Code token, the CA bundle for tools that
    don't read the system's, the profile's own Ubuntu packages when it has
    any, and last the profile's own variables.

    The image is shared here, not built per profile, so the packages are
    installed as the container starts (HARDCODE_PACKAGES, which the
    entrypoint reads): a change of them restarts the pod. Without any,
    the variable isn't there, and the pod is as it was.

    The profile's own win: one of ours with the same name is left out, since
    the same variable twice in one container is something server-side apply
    refuses, and the profile would never start.
    """
    spec = build.spec
    docker_enabled = spec["docker"]["enabled"]

    docker = []
    if docker_enabled:
        docker = [
            {"name": "DOCKER_HOST", "value": "tcp://localhost:2376"},
            {"name": "DOCKER_TLS_VERIFY", "value": "1"},
            {"name": "DOCKER_CERT_PATH", "value": "/certs/client"},
            {"name": "TESTCONTAINERS_HOST_OVERRIDE", "value": "localhost"},
        ]

    settings = [
        {"name": "ENABLE_DOCKER", "value": "true" if docker_enabled else "false"},
        {"name": "VSCODE_PUBLISHED_PORT", "value": "8000"},
        {"name": "VSCODE_CONNECTION_TOKEN", "valueFrom": {"secretKeyRef": {"name": build.names.token, "key": "token"}}},
        {"name": "DISABLE_TELEMETRY", "value": "1"},
        {"name": "DISABLE_ERROR_REPORTING", "value": "1"},
        {"name": "ENABLE_CLAUDEAI_MCP_SERVERS", "value": "false"},
        {"name": "SSL_CERT_FILE", "value": SYSTEM_CA_BUNDLE},
        {"name": "NODE_EXTRA_CA_CERTS", "value": "/usr/local/share/ca-certificates/hardcode-proxy-ca.crt"},
        {"name": "REQUESTS_CA_BUNDLE", "value": SYSTEM_CA_BUNDLE},
        {"name": "PIP_CERT", "value": SYSTEM_CA_BUNDLE},
        # Codex reads this one for its WebSocket connections too.
        {"name": "CODEX_CA_CERTIFICATE", "value": SYSTEM_CA_BUNDLE},
    ]

    wanted = []
    if spec["packages"]:
        wanted = [{"name": "HARDCODE_PACKAGES", "value": packages.join(spec["packages"])}]

    ours = proxy_env(build.proxy_url) + docker + settings + wanted
    custom = [{"name": name, "value": str(value)} for name, value in spec["env"].items()]

    return [variable for variable in ours if variable["name"] not in spec["env"]] + custom


def _vscode_container(build: _Build) -> dict:
    """
    The VS Code container. Its devices (spec.devices, through the device
    plugin) are a resource limit, which has the plugin give it /dev/kvm:
    never privileged. While the profile has a VM, ssh vm works in it with
    no setup: the profile's VM key, read-only, the ssh client's entry for
    the VM, and a known-hosts file of its own (``vm_ssh_config``).
    """
    spec = build.spec

    resources = spec["resources"]
    if "kvm" in spec["devicesGiven"]:
        resources = copy.deepcopy(resources)
        resources.setdefault("limits", {})[KVM_RESOURCE] = "1"

    vm = []
    if build.vm_on:
        vm = [
            {"name": "vm-key", "mountPath": VM_KEY_DIRECTORY, "readOnly": True},
            {"name": "vm-config", "mountPath": VM_SSH_CONFIG_PATH, "subPath": VM_SSH_CONFIG, "readOnly": True},
            {"name": "vm-known-hosts", "mountPath": VM_KNOWN_HOSTS_DIRECTORY},
        ]

    return {
        "name": "vscode",
        "image": spec["image"],
        "imagePullPolicy": spec["imagePullPolicy"],
        "ports": [{"name": "vscode", "containerPort": 8000}],
        "env": _vscode_env(build),
        # NET_RAW goes: no raw sockets, so no crafting packets past the proxy.
        "securityContext": {"runAsUser": 1000, "runAsGroup": 1000, "capabilities": {"drop": ["NET_RAW"]}},
        "readinessProbe": {"tcpSocket": {"port": "vscode"}, "periodSeconds": 5},
        "resources": resources,
        "volumeMounts": [
            {"name": "home", "mountPath": build.home},
            {"name": "shared", "mountPath": "/shared"},
            {"name": "proxy-ca", "mountPath": "/proxy-ca", "readOnly": True},
            {"name": "docker-certs-client", "mountPath": "/certs/client", "readOnly": True},
            {"name": "dshm", "mountPath": "/dev/shm"},
            # A directory, not a subPath: only then does a change reach the pod.
            {"name": "extensions", "mountPath": "/etc/hardcode/extensions", "readOnly": True},
            *vm,
            *spec["extraVolumeMounts"],
        ],
    }


def _vm_container(build: _Build) -> dict:
    """
    The VM sidecar (images/vm, whose entrypoint's header is the contract):
    qemu with KVM, the guest's disk on its own PVC, a seed of the profile's
    key, proxy and CA, and the guest's SSH on the pod's loopback alone.

    It runs as uid 1000 with every capability dropped, no privilege
    escalation and a read-only root. KVM reaches it through the device
    plugin (a resource limit), with kvm.group as a supplementary group of
    the pod; or, with the plugin off, through the chart's fallback: a
    privileged container with the node's /dev/kvm (``vm.kvm``). Its
    scratch emptyDir, with qemu's QMP socket, is mounted in no other
    container. The disk's size is read from the profile's VM ConfigMap as
    it starts, so that a larger one restarts nothing.
    """
    spec, names = build.spec, build.names
    vm = spec["vm"]

    # The runtime's default seccomp profile, which qemu with KVM runs under
    # (Docker applies it by default, and tests/vm.py boots a guest so);
    # qemu's own -sandbox narrows it further.
    security = {
        "runAsUser": 1000,
        "runAsGroup": 1000,
        "runAsNonRoot": True,
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    mounts = [
        {"name": "vm-disk", "mountPath": "/var/lib/hardcode-vm"},
        {"name": "vm-run", "mountPath": "/run/hardcode-vm"},
        {"name": "vm-authorized-keys", "mountPath": "/etc/hardcode-vm/ssh", "readOnly": True},
        {"name": "proxy-ca", "mountPath": "/etc/hardcode-vm/proxy-ca", "readOnly": True},
    ]
    resources = copy.deepcopy(spec["vmResources"])

    if vm["kvm"] == "plugin":
        resources.setdefault("limits", {})[KVM_RESOURCE] = "1"
    else:
        # The fallback: privileged, which rules out allowPrivilegeEscalation
        # false (the API server refuses the two together), and gets no
        # seccomp profile from the runtime whatever it asks (containerd and
        # CRI-O give a privileged container none), so none is asked for:
        # qemu's -sandbox is all that is left. The guest still runs as uid
        # 1000, in an image with no setuid program (images/vm/Dockerfile).
        del security["allowPrivilegeEscalation"]
        del security["seccompProfile"]
        security["privileged"] = True
        mounts.append({"name": "kvm", "mountPath": "/dev/kvm"})

    return {
        "name": "vm",
        "image": vm["image"],
        "imagePullPolicy": spec["imagePullPolicy"],
        "env": [
            {"name": "CPUS", "value": str(vm["cpus"])},
            {"name": "MEMORY", "value": vm["memory"]},
            {"name": "SIZE", "valueFrom": {"configMapKeyRef": {"name": names.vm, "key": "size"}}},
            {"name": "PROXY_URL", "value": build.proxy_url},
            {"name": "SHUTDOWN_SECONDS", "value": str(VM_SHUTDOWN_SECONDS)},
        ],
        "securityContext": security,
        # The guest's SSH banner, not the port, which qemu's user-mode
        # networking takes connections on before the guest listens.
        "readinessProbe": {
            "exec": {"command": ["/usr/local/bin/hardcode-vm", "ready"]},
            "periodSeconds": 10,
            "timeoutSeconds": 5,
        },
        "resources": resources,
        "volumeMounts": mounts,
    }


def _docker_container(build: _Build) -> dict:
    """
    The rootless Docker daemon beside the VS Code container, reached on localhost over TLS.

    The image's own entrypoint starts it, unless it cleans up unused
    images and build cache (``docker.pruneHours``): then a loop runs beside
    it first (``hardcode_cli.prune.SCRIPT``, as on Compose), and the
    entrypoint takes the loop's shell's place.
    """
    spec = build.spec
    docker_info = "DOCKER_HOST=unix:///run/user/1000/docker.sock docker info >/dev/null 2>&1"

    container = {
        "name": "docker",
        "image": pinned_image(spec, "dockerImage", "docker.image"),
        "imagePullPolicy": spec["imagePullPolicy"],
        "env": proxy_env(build.proxy_url)
        + [
            {"name": "DOCKER_TLS_CERTDIR", "value": "/certs"},
            {"name": "SSL_CERT_FILE", "value": "/proxy-ca/ca.pem"},
            # The image runs dockerd under its tini (docker-init) inside
            # rootlesskit, where tini isn't the first process. As a
            # subreaper, it is given the containerd shim each container
            # leaves behind as it exits, and reaps it: otherwise the shim
            # stays a zombie under rootlesskit, which reaps only its own
            # child, and tini warns as it starts.
            {"name": "TINI_SUBREAPER", "value": "1"},
        ],
        "securityContext": {"privileged": spec["docker"]["privileged"]},
        "readinessProbe": {
            "exec": {"command": ["sh", "-c", docker_info]},
            "periodSeconds": 10,
            "initialDelaySeconds": 10,
        },
        "resources": spec["dockerResources"],
        "volumeMounts": [
            {"name": "docker-data", "mountPath": "/home/rootless/.local/share/docker"},
            {"name": "docker-certs", "mountPath": "/certs"},
            {"name": "docker-certs-client", "mountPath": "/certs/client"},
            {"name": "shared", "mountPath": "/shared"},
            {"name": "proxy-ca", "mountPath": "/proxy-ca", "readOnly": True},
            *spec["extraVolumeMounts"],
        ],
    }

    hours = spec["docker"]["pruneHours"]
    if hours:
        container["command"] = ["sh", "-c", prune.SCRIPT, "docker-prune", str(hours)]

    return container


def _chown_volumes_init(build: _Build) -> dict:
    """
    The init container that gives the top of each volume the pod's
    containers mount (home and shared; docker-data while the Docker sidecar
    is on) to uid 1000, their user.

    A new volume's root is root's on most provisioners, and the users can't
    write in it. Rootless dockerd even chmods its data root as it starts,
    which only the owner may do: on a root-owned volume it exits, and the
    sidecar restarts for ever.

    Only the top, never what is inside: rootless Docker keeps the files of
    its containers' users under its subordinate ids (100000 and up), and a
    recursive chown would make them root's inside the containers. It runs
    at every start, where it changes nothing once done, as root with every
    capability dropped but CHOWN.
    """
    spec = build.spec

    claims = ["home", "shared"]
    if spec["docker"]["enabled"]:
        claims.append("docker-data")

    # The VM's disk, a volume of the pod's (not a claim template), whose
    # sidecar writes the guest's disk as uid 1000.
    if build.vm_on:
        claims.append("vm-disk")

    mounts = [{"name": claim, "mountPath": f"{CHOWN_MOUNTS}/{claim}"} for claim in claims]
    tops = [mount["mountPath"] for mount in mounts]

    return {
        "name": "chown-volumes",
        # The VS Code image, which the pod has already: its chown.
        "image": spec["image"],
        "imagePullPolicy": spec["imagePullPolicy"],
        # No -R: the mount points alone.
        "command": ["chown", VOLUME_OWNER, *tops],
        "securityContext": {
            "runAsUser": 0,
            "runAsGroup": 0,
            "privileged": False,
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"], "add": ["CHOWN"]},
        },
        "resources": spec["chownVolumesResources"],
        "volumeMounts": mounts,
    }


def _vscode_statefulset(build: _Build) -> dict:
    spec, names = build.spec, build.names

    # A StatefulSet's claim templates are immutable: an existing one keeps its own.
    claims = build.ctx.get("existingClaims") or claim_templates(spec)

    containers = [_vscode_container(build)]
    volumes = [
        {"name": "proxy-ca", "configMap": {"name": names.proxy_ca_public}},
        {"name": "extensions", "configMap": {"name": names.extensions}},
        {"name": "docker-certs", "emptyDir": {}},
        {"name": "docker-certs-client", "emptyDir": {}},
        {"name": "dshm", "emptyDir": {"medium": "Memory", "sizeLimit": "1Gi"}},
        *spec["extraVolumes"],
    ]

    if spec["docker"]["enabled"]:
        containers.append(_docker_container(build))

    if build.vm_on:
        containers.append(_vm_container(build))
        volumes += _vm_volumes(build)

    seed_home = {
        "name": "seed-home",
        "image": spec["image"],
        "imagePullPolicy": spec["imagePullPolicy"],
        "command": ["bash", "-c", SEED_HOME, "seed-home", build.home, "/mnt/home"],
        "securityContext": {"runAsUser": 1000, "runAsGroup": 1000},
        "resources": spec["seedHomeResources"],
        "volumeMounts": [{"name": "home", "mountPath": "/mnt/home"}],
    }

    # Names resolve only through the profile's own filtering DNS. Before its
    # Service has an address (the very first render), nothing resolves.
    dns_config = {
        "nameservers": [build.dns_ip or "127.0.0.1"],
        "searches": [f"{build.namespace}.svc.cluster.local", "svc.cluster.local", "cluster.local"],
    }

    pod = {
        "automountServiceAccountToken": False,
        "imagePullSecrets": spec["imagePullSecrets"],
        "dnsPolicy": "None",
        "dnsConfig": dns_config,
        # No fsGroup: with one, the kubelet goes through every
        # file of every volume at each start to give it that
        # group and group rw, Docker's data with its image
        # layers included, which changes their group and
        # permissions inside the containers, and takes longer
        # as the data grows. chown-volumes gives the volumes'
        # tops to uid 1000 instead.
        "initContainers": [_chown_volumes_init(build), seed_home],
        "containers": containers,
        "volumes": volumes,
    }

    # The group that may open /dev/kvm, while a container has it. It is the
    # whole pod's (Kubernetes has supplementary groups per pod only). A
    # container without /dev/kvm can't open it all the same, but the Docker
    # sidecar is privileged by default, and a privileged container has
    # every device of the node: its uid-1000 daemon can then open /dev/kvm.
    # The containers it starts probably can't (rootless Docker sets their
    # groups in its user namespace); untested. docs/security.md says so.
    if build.kvm_group:
        pod["securityContext"] = {"supplementalGroups": build.kvm_group}

    # Time for the guest to shut down cleanly when the pod stops, above the
    # sidecar's own SHUTDOWN_SECONDS.
    if build.vm_on:
        pod["terminationGracePeriodSeconds"] = VM_GRACE_SECONDS

    return {
        "apiVersion": "apps/v1",
        "kind": "StatefulSet",
        "metadata": build.meta(names.vscode, "vscode"),
        "spec": {
            "serviceName": names.vscode,
            "replicas": build.replicas,
            "selector": {"matchLabels": build.selector("vscode")},
            "persistentVolumeClaimRetentionPolicy": {"whenDeleted": "Delete", "whenScaled": "Retain"},
            "template": {
                "metadata": {
                    "labels": build.labels("vscode"),
                    # A new token changes the pod template, which restarts the server with it.
                    "annotations": {ANNOTATION_TOKEN_HASH: build.ctx.get("tokenHash", "")},
                },
                "spec": pod,
            },
            "volumeClaimTemplates": claims,
        },
    }


def _vm_volumes(build: _Build) -> list[dict]:
    """
    The volumes of the VM sidecar and of ssh vm: the guest's disk (the
    operator's PVC), the sidecar's scratch emptyDir (its seed and QMP
    socket), the profile's VM key (its public half to the sidecar as the
    guest's authorized_keys, its private half to the VS Code container),
    the VM's ConfigMap (ssh vm's entry), a known-hosts emptyDir, and, for
    the privileged fallback, the node's /dev/kvm, which must be KVM's
    character device.
    """
    names = build.names

    volumes = [
        {"name": "vm-disk", "persistentVolumeClaim": {"claimName": names.vm_disk}},
        {"name": "vm-run", "emptyDir": {"sizeLimit": "64Mi"}},
        {
            "name": "vm-authorized-keys",
            "secret": {
                "secretName": names.vm_key,
                "items": [{"key": "id_ed25519.pub", "path": "authorized_keys"}],
                "defaultMode": 0o444,
            },
        },
        # Readable by the VS Code container's user: the files are root's, and
        # ssh refuses a key of its own user's that others may read, not one
        # of root's. Only the pod's own containers can reach the guest's SSH.
        {
            "name": "vm-key",
            "secret": {
                "secretName": names.vm_key,
                "items": [{"key": "id_ed25519", "path": "id_ed25519"}],
                "defaultMode": 0o444,
            },
        },
        {"name": "vm-config", "configMap": {"name": names.vm}},
        {"name": "vm-known-hosts", "emptyDir": {"sizeLimit": "1Mi"}},
    ]

    if build.spec["vm"]["kvm"] == "privileged":
        volumes.append({"name": "kvm", "hostPath": {"path": "/dev/kvm", "type": "CharDevice"}})

    return volumes


def vm_disk_claim(profile: dict, spec: dict) -> dict:
    """
    The VM's disk: a PVC of its own, owned by the Profile (deleted with
    it), sized for the guest's disk and its headroom (``vm_disk_size``).
    Made by the operator, never a StatefulSet's claim template: an
    existing StatefulSet's can't change.
    """
    names = Names(profile["metadata"]["name"])
    claim_spec: dict = {
        "accessModes": ["ReadWriteOnce"],
        "resources": {"requests": {"storage": vm_disk_size(spec["vm"]["size"])}},
    }
    if spec["vm"]["storageClass"]:
        claim_spec["storageClassName"] = spec["vm"]["storageClass"]

    return {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": meta(profile, names.vm_disk, "vm"),
        "spec": claim_spec,
    }


@dataclass(frozen=True)
class _Route:
    """
    What one Ingress serves: its name and component, its host, the Service
    and port it sends to, and the annotations and TLS Secret it gets.
    """

    name: str
    component: str
    host: str
    service: str
    port: int
    annotations: dict
    tls_secret: str


def _ingress_for(build: _Build, route: _Route) -> dict:
    """
    An Ingress of the profile's: one host, everything under it to one port
    of one Service, with the chart's Ingress class.
    """
    backend = {"service": {"name": route.service, "port": {"number": route.port}}}
    spec: dict = {
        "rules": [
            {
                "host": route.host,
                "http": {"paths": [{"path": "/", "pathType": "Prefix", "backend": backend}]},
            }
        ]
    }

    if build.defaults.get("ingressClassName"):
        spec["ingressClassName"] = build.defaults["ingressClassName"]
    if route.tls_secret:
        spec["tls"] = [{"secretName": route.tls_secret, "hosts": [route.host]}]

    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "Ingress",
        "metadata": {
            **build.meta(route.name, route.component),
            "annotations": copy.deepcopy(route.annotations),
        },
        "spec": spec,
    }


def _ingress(build: _Build) -> Optional[dict]:
    """
    The VS Code container's Ingress, when the profile has a host name for it
    that nobody else has (the operator's ``vscodeHostTaken``:
    ``vscode_host_taken``), and an access option it can have: one it can't
    leaves it none (``access_option``). Its annotations are the chart's
    with its access option's over them (``vscode_ingress_annotations``).
    """
    host = build.spec["vscodeHost"]
    if not host or build.ctx.get("vscodeHostTaken") or build.spec["accessProblem"]:
        return None

    defaults = build.defaults
    route = _Route(
        name=build.names.vscode,
        component="ingress",
        host=host,
        service=build.names.vscode,
        port=8000,
        annotations=vscode_ingress_annotations(defaults, build.access_option),
        tls_secret=defaults.get("ingressTLSSecret") or "",
    )

    return _ingress_for(build, route)


def _forward_ingresses(build: _Build) -> list[dict]:
    """
    An Ingress for each forward served: one each, so that one the API
    server refuses doesn't take the others with it, and each has its host
    alone in its TLS block. Forwards often sit under another wildcard
    certificate than the VS Code hosts, and may be meant to have other
    annotations: the chart's forwardIngressAnnotations and
    forwardIngressTLSSecret, or, without them, the VS Code Ingress's, with
    the profile's access option's over the annotations
    (``forward_ingress_annotations``). A profile with an access option it
    can't have serves no forward (``effective_forwards``).
    """
    defaults = build.defaults
    annotations = forward_ingress_annotations(defaults, build.access_option)
    tls_secret = defaults.get("forwardIngressTLSSecret") or defaults.get("ingressTLSSecret") or ""

    ingresses = []
    for forward in build.forwards:
        route = _Route(
            name=build.names.forward(forward["name"]),
            component="forward",
            host=forward["host"],
            service=build.names.forwards,
            port=forward["port"],
            annotations=annotations,
            tls_secret=tls_secret,
        )

        ingress = _ingress_for(build, route)
        ingress["metadata"]["labels"][LABEL_FORWARD] = forward["name"]
        ingresses.append(ingress)

    return ingresses


def _network_policies(build: _Build) -> list[dict]:
    """
    The isolation: the VS Code container may talk to its squid and its DNS and nothing
    else; squid may reach the internet but not private networks; the DNS
    filter may talk to the cluster's DNS.

    The VS Code pod may be reached on VS Code's port and on the ports its
    forwards serve, from the chart's ``networkPolicy.ingressFrom`` peers
    (the ingress controller's namespace, say), or from anywhere without
    them. A forward's server has no token of its own, and a dev server
    seldom has any sign-in: without peers, every pod in the cluster can
    reach it.
    """
    if not build.spec["networkPolicy"]["enabled"]:
        return []

    settings = build.spec["networkPolicy"]
    dns_ports = [{"port": 53, "protocol": "UDP"}, {"port": 53, "protocol": "TCP"}]
    proxy_port = [{"port": 3128, "protocol": "TCP"}]

    # What reaches the VS Code pod: VS Code, and the forwards served, from
    # the chart's peers when it names any (no "from" is anywhere).
    served_ports = [8000, *build.forward_ports]
    reaching_vscode: dict = {"ports": [{"port": port, "protocol": "TCP"} for port in served_ports]}
    if settings["ingressFrom"]:
        reaching_vscode["from"] = copy.deepcopy(settings["ingressFrom"])

    def policy(name: str, component: str, rules: dict) -> dict:
        return {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": build.meta(name, "policy"),
            "spec": {
                "podSelector": {"matchLabels": build.selector(component)},
                "policyTypes": ["Ingress", "Egress"],
                **rules,
            },
        }

    vscode = policy(
        build.names.vscode,
        "vscode",
        {
            "ingress": [reaching_vscode],
            "egress": [
                {"to": [build.pods_of("squid")], "ports": proxy_port},
                {"to": [build.pods_of("coredns")], "ports": dns_ports},
            ],
        },
    )

    internet = {"cidr": settings["squidEgressCIDR"], "except": settings["squidEgressExcept"]}
    cluster_dns = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}}}
    squid = policy(
        build.names.squid,
        "squid",
        {
            "ingress": [{"from": [build.pods_of("vscode")], "ports": proxy_port}],
            "egress": [
                {"to": [{"ipBlock": internet}]},
                {"to": [cluster_dns], "ports": dns_ports},
                *_pin_rules(build),
            ],
        },
    )

    coredns = policy(
        build.names.coredns,
        "coredns",
        {
            "ingress": [{"from": [build.pods_of("vscode")], "ports": dns_ports}],
            "egress": [{"ports": dns_ports}],
        },
    )

    return [vscode, squid, coredns]


def _pin_rules(build: _Build) -> list[dict]:
    """
    The squid egress rules the names pinned to an address on the network
    need: one per pin the operator takes, to that one address (a /32, or a
    /128), on the ports its allowlist entries use (an SSH entry's port, or
    80 and 443). A pin no entry uses gets none, as it allows nothing.
    """
    entries = allowlist.effective(build.spec["allowlist"], build.spec["languages"], shared_allowlists(build.defaults))
    rules = []

    for pin in build.spec["lan"]["pins"]:
        if pin["ignored"] or pin["problem"]:
            continue

        ports = allowlist.entry_ports(entries, pin["name"])
        if not ports:
            continue

        address = ipaddress.ip_address(pin["address"])
        rules.append(
            {
                "to": [{"ipBlock": {"cidr": f"{address}/{address.max_prefixlen}"}}],
                "ports": [{"port": port, "protocol": "TCP"} for port in ports],
            }
        )

    return rules


def content_hash(text: str) -> str:
    """
    A short fingerprint of a text, for pod template annotations: a change
    of the text rolls the pods.
    """
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def restarts(before: dict, after: dict, defaults: Optional[dict]) -> list[str]:
    """
    The components (``WORKLOADS``) whose pods a change of a profile from
    *before* to *after* restarts: those whose pod template it changes, by
    the allowlist's hash too, with which the proxy and the DNS server
    restart. What the operator finds in the cluster (the DNS server's
    address, the CA, the token) is the same stand-in for both: a change of
    the spec is all this looks at. Suspending or resuming restarts nothing;
    it stops or starts VS Code. Nothing is said without the settings the
    chart gives (its pinned images).
    """

    def templates(profile: dict) -> dict:
        spec = effective_spec(profile, defaults)
        ctx = {
            "dnsClusterIP": "10.0.0.10",
            "caCert": "",
            "allowlistHash": content_hash(spec["proxyAllowlist"]),
            "tokenHash": "",
            "existingClaims": None,
        }

        found = {}
        for obj in render(profile, defaults, ctx):
            if obj["kind"] in ("Deployment", "StatefulSet"):
                found[obj["metadata"]["labels"][LABEL_COMPONENT]] = obj["spec"]["template"]

        return found

    # A setting the chart should give and doesn't (an image) leaves nothing
    # to compare: the operator reports it on the profile.
    try:
        old = templates(before)
        new = templates(after)
    except ValueError:
        return []

    return [component for component in WORKLOADS if old.get(component) != new.get(component)]


def render(profile: dict, defaults: Optional[dict], ctx: dict) -> list[dict]:
    """
    Everything a profile owns, in the order to apply it.

    *ctx* carries what the operator found or computed: ``dnsClusterIP``
    (absent the first time, so Kubernetes allocates one), ``caCert``,
    ``allowlistHash`` and ``tokenHash`` (changes roll the pods), and
    ``existingClaims`` (the current StatefulSet's claim templates, which are
    immutable, when there is one), ``takenHosts``: the hosts its forwards
    can't have (``taken_hosts``; none without), and ``vscodeHostTaken``:
    whose its VS Code host is already, when it is somebody else's
    (``vscode_host_taken``), which leaves it without a VS Code Ingress.
    """
    build = _Build(
        profile=profile,
        spec=effective_spec(profile, defaults),
        defaults=defaults or {},
        ctx=ctx,
        names=Names(profile["metadata"]["name"]),
        namespace=profile["metadata"]["namespace"],
    )

    configs = _config_maps(build)
    services = [_squid_service(build), _dns_service(build), _vscode_service(build)]
    policies = _network_policies(build)
    workloads = [_squid_deployment(build), _coredns_deployment(build), _vscode_statefulset(build)]

    forwards_service = _forwards_service(build)
    if forwards_service:
        services.append(forwards_service)

    ingress = _ingress(build)
    exposure = ([ingress] if ingress else []) + _forward_ingresses(build)

    # Configuration, then services, then the policies that isolate the pods,
    # and only then the pods themselves. The Ingresses, the one thing that
    # can be refused for reasons of their own, come last.
    return configs + services + policies + workloads + exposure
