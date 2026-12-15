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

# On the VS Code pod's template, while the profile has a setup script: the
# script's hash. The script reaches the pod in a ConfigMap, which the
# template doesn't otherwise change with, and a change of it restarts the
# pod, as a change of its packages does.
ANNOTATION_SETUP_HASH = f"{GROUP}/setup-hash"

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
# Services, only the forwards' ever is: the others are always wanted. (The
# setup script's ConfigMap, the one ConfigMap a profile may not have, is
# removed by its name: Operator.prune_setup.)
OPTIONAL_KINDS = {
    "Ingress": "networking.k8s.io/v1",
    "NetworkPolicy": "networking.k8s.io/v1",
    "Service": "v1",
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
RESERVED_PORTS = {8000: "VS Code's own", 2376: "the Docker daemon's TLS API"}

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

# An egress option's name: a DNS label, as the chart checks the names of
# profileDefaults.egress.options and the CRD the items of spec.egress.
EGRESS_OPTION_NAME = ACCESS_OPTION_NAME

# The keys profileDefaults.egress has, and those of each of its options,
# as the chart checks them.
EGRESS_SETTINGS = ("options",)
EGRESS_OPTION_KEYS = ("description", "to", "ports", "names")

# What an egress option's NetworkPolicy peers may be: a namespaceSelector,
# a podSelector, or both. Never an ipBlock: a Service's address is
# rewritten to a pod's before the policy is checked, so an ipBlock on it
# never matches, and an address outside the cluster is a lan line's.
EGRESS_PEER_KEYS = ("namespaceSelector", "podSelector")

# A label selector's keys, and the operators of its matchExpressions.
SELECTOR_KEYS = ("matchLabels", "matchExpressions")
SELECTOR_EXPRESSION_KEYS = ("key", "operator", "values")
SELECTOR_OPERATORS = ("In", "NotIn", "Exists", "DoesNotExist")
# The operators that take values, at least one; the others take none.
SELECTOR_OPERATORS_WITH_VALUES = ("In", "NotIn")

# A label's name (a key's part after any prefix) and a label's value, as
# the API server takes them: up to 63 letters, digits, -, _ and ., the
# first and the last a letter or a digit. A value may also be empty.
LABEL_NAME = re.compile(r"[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?")
# A key's prefix, before its "/": a DNS subdomain, up to 253 characters.
LABEL_PREFIX = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*")
LABEL_PREFIX_MAX = 253
LABEL_WORDS = "up to 63 letters, digits, -, _ and ., starting and ending with a letter or a digit"

# The keys of an egress option's port, and the protocols it may name.
EGRESS_PORT_KEYS = ("port", "protocol", "endPort")
EGRESS_PROTOCOLS = ("TCP", "UDP", "SCTP")

# Where the profile's CoreDNS reads its configuration from, and the files
# there: the top, which takes in the Corefile the allowlist is rendered
# into (render-allowlist's, in the generated volume) and the server blocks
# of the profile's egress options' names. CoreDNS's reload, which the
# rendered Corefile switches on, reads them every two seconds, and a change
# of either reaches a running CoreDNS without a restart.
COREDNS_CONFIG = "/etc/hardcode/coredns"
COREDNS_TOP = "Corefile"
COREDNS_DIRECT = "direct.server"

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

# What the admin says when the cluster's Profile CRD dropped the Secrets an
# admin gave a profile's environment.
CRD_WITHOUT_ENV_FROM = (
    "the cluster's Profile CRD is older than this chart (it has no spec.envFrom): "
    "apply the chart's CRD with kubectl apply -f crds/"
)

# What the admin says when the cluster's Profile CRD dropped the egress
# options an admin gave a profile.
CRD_WITHOUT_EGRESS = (
    "the cluster's Profile CRD is older than this chart (it has no spec.egress): "
    "apply the chart's CRD with kubectl apply -f crds/"
)

# What a profile's status and the admin say of a profile the deployment
# doesn't define, while it defines the profiles (declarative mode): one
# made in the admin UI or with kubectl, before or besides the chart.
NOT_IN_DEPLOYMENT = (
    "not in the deployment's values: it was made outside the chart's profiles[]; "
    "add it there, or delete it with kubectl"
)

# A Secret's name, as a profile's spec.envFrom names one: a DNS subdomain,
# up to 253 characters, as Kubernetes names Secrets. The CRD has the same
# rule.
SECRET_NAME = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$")
SECRET_NAME_MAX = 253

# Why the operator leaves a profile's VS Code pod as it is, said once after
# the Secrets of its spec.envFrom it may not use.
ENV_FROM_HELD = (
    "the VS Code pod is left as it is, and every other change of it waits, "
    "until each exists, labelled for this profile, or is taken out of envFrom"
)

# What a held profile's status adds while a new VS Code token waits with
# everything else.
TOKEN_HELD = "the new VS Code token waits too: VS Code keeps the one it has"

# What the admin says when the cluster's Profile CRD dropped the setup
# script an admin gave a profile.
CRD_WITHOUT_SETUP = (
    "the cluster's Profile CRD is older than this chart (it has no spec.setup): "
    "apply the chart's CRD with kubectl apply -f crds/"
)

# A profile's setup script (spec.setup), which the VS Code container runs at
# every start on Kubernetes (images/vscode/run-setup.sh): the longest, in
# characters, as the CRD's maxLength (the admin's tests check that they
# agree); and where the container finds it, the profile's ConfigMap of it
# mounted as a folder.
SETUP_MAX = 65536
SETUP_DIR = "/etc/hardcode/setup"
SETUP_FILE = "setup.sh"

# How long a setup script may run at a start before it is stopped, in
# minutes, unless the chart's profileDefaults.setupTimeoutMinutes says
# otherwise; and the longest that may say, as the chart checks it.
SETUP_TIMEOUT_MINUTES = 10
SETUP_TIMEOUT_MAX = 120

# The variables the VS Code container's entrypoint runs the setup script
# with: its file and its timeout. The operator's alone, whatever the
# profile's env says, so that the chart's timeout bounds every script.
SETUP_VARIABLES = ("HARDCODE_SETUP", "HARDCODE_SETUP_TIMEOUT")

# The line the VS Code container logs at each start of how its setup script
# went (images/vscode/run-setup.sh): "[vscode] setup script: done in 12s",
# or after "[vscode] WARNING: ", "setup script: failed with exit status 3
# after 4s" or "setup script: timed out after 600s and was stopped", each
# of those two followed by "; VS Code starts anyway". Searched for with ^ at
# the start of a line: only after a newline, as the log has its lines (a
# carriage return or a form feed the script writes starts no line of its
# own). Its group 1 is what happened, and group 2 the rest of what it says,
# up to the semicolon.
SETUP_RESULT_LINE = re.compile(
    r"^\[vscode\] (?:WARNING: )?setup script: (done|failed|timed out)\b([^;\n]*)",
    re.MULTILINE,
)

# How much of the VS Code container's log is read, from its start, for
# that line: it comes after the packages' and the script's output, and
# before VS Code's own. More than any setup writes, and a small read for an
# admin with 256 MiB: the log is whatever the sandbox writes.
SETUP_LOG_BYTES = 4 * 1024 * 1024

# Control characters, which a status message doesn't keep.
CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")

# What a profile's status.setup.result says of each line, and of a log
# without one.
SETUP_RESULTS = {"done": "done", "failed": "failed", "timed out": "timedOut"}
SETUP_UNKNOWN = "unknown"

# What status.setup.result says while the VS Code container that runs the
# script hasn't started VS Code yet.
SETUP_RUNNING = "running"

# The longest status.setup.message: anything in the container can write
# to its log.
SETUP_MESSAGE_LENGTH = 300

# What status.setup.message says when the log has no word of the script.
SETUP_NO_WORD = "the start of the VS Code container's log says nothing of the setup script"


@dataclass(frozen=True)
class SecretCheck:
    """
    What the operator found of one Secret a profile's spec.envFrom names
    (``secret``): ``state`` ``ok``, ``missing`` or ``refused`` (the profile
    may not use it), and ``reason``, the words its status says them in
    (``""`` for ``ok``). Either of the last two leaves the VS Code pod as
    it is.
    """

    secret: str
    state: str
    reason: str = ""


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
    def setup(self) -> str:
        """
        The ConfigMap of the profile's setup script, while it has one.
        """
        return f"{self.profile}-setup"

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
        """
        CoreDNS's Deployment, its NetworkPolicy, and the ConfigMap of its
        own configuration (``COREDNS_CONFIG``).
        """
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


@dataclass(frozen=True)
class EgressOption:
    """
    One of the chart's egress options (``profileDefaults.egress.options``):
    a path from a profile's VS Code pod straight to a service in the
    cluster (a database, say), not through the proxy, for protocols an HTTP
    proxy can't carry.

    ``to`` are its NetworkPolicy peers (selectors only), ``ports`` its
    ports, each ``{port, protocol}`` with ``endPort`` for a range, and
    ``names`` the exact DNS names the profile's CoreDNS answers for it from
    the cluster's DNS. ``description`` is what the admin UI shows.
    """

    name: str
    description: str = ""
    to: list = field(default_factory=list)
    ports: list = field(default_factory=list)
    names: list = field(default_factory=list)


def _whole_number(value: Any) -> Optional[int]:
    """
    *value* as a whole number, as JSON or Helm may carry one (``1433`` or
    ``1433.0``); ``None`` for anything else, text and true included.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)

    return None


def is_label_key(key: Any) -> bool:
    """
    Whether *key* is a label's key as the API server takes it: a name
    (``LABEL_NAME``), after a DNS subdomain and a "/" when it has a prefix
    (``kubernetes.io/metadata.name``).
    """
    if not isinstance(key, str):
        return False

    prefix, slash, name = key.rpartition("/")
    if slash and (len(prefix) > LABEL_PREFIX_MAX or not LABEL_PREFIX.fullmatch(prefix)):
        return False

    return bool(LABEL_NAME.fullmatch(name))


def is_label_value(value: Any) -> bool:
    """
    Whether *value* is a label's value as the API server takes it: empty,
    or as a label's name is (``LABEL_NAME``).
    """
    return isinstance(value, str) and (value == "" or bool(LABEL_NAME.fullmatch(value)))


def _selector_problem(where: str, selector: Any) -> str:
    """
    What keeps *selector* from being a label selector the API server
    takes, as the chart says it, *where* naming it (``mssql's to: a peer's
    podSelector``); ``""`` when nothing does. Its labels' keys and values
    are the API server's (``is_label_key``, ``is_label_value``), and so are
    its expressions': In and NotIn with values, Exists and DoesNotExist
    with none. A policy it refused would hold up the profile's whole
    reconcile.
    """
    if not isinstance(selector, dict):
        return f"{where} is a label selector (matchLabels, matchExpressions)"

    for key in selector:
        if key not in SELECTOR_KEYS:
            return f"{where} has matchLabels and matchExpressions, not {key}"

    labels = selector.get("matchLabels")
    if labels is not None and not _is_annotations(labels):
        return f"{where}'s matchLabels is a map of labels, each a name and a text"

    for label, value in (labels or {}).items():
        if not is_label_key(label):
            return (
                f"{where}'s matchLabels: {label!r} isn't a label's key ({LABEL_WORDS}, after a DNS name and / if any)"
            )
        if not is_label_value(value):
            return f"{where}'s matchLabels: {label}'s value {value!r} isn't a label's value (empty, or {LABEL_WORDS})"

    expressions = selector.get("matchExpressions")
    if expressions is None:
        return ""
    if not isinstance(expressions, list):
        return f"{where}'s matchExpressions is a list of {{key, operator, values}}"

    for expression in expressions:
        if not isinstance(expression, dict) or set(expression) - set(SELECTOR_EXPRESSION_KEYS):
            return f"{where}'s matchExpressions is a list of {{key, operator, values}}"

        values = expression.get("values")
        good_values = values is None or (isinstance(values, list) and all(isinstance(text, str) for text in values))
        if not isinstance(expression.get("key"), str) or expression.get("operator") not in SELECTOR_OPERATORS:
            return f"{where}'s matchExpressions: each has a key and an operator ({', '.join(SELECTOR_OPERATORS)})"
        if not good_values:
            return f"{where}'s matchExpressions: each one's values are a list of texts"

        if not is_label_key(expression["key"]):
            return f"{where}'s matchExpressions: {expression['key']!r} isn't a label's key ({LABEL_WORDS})"

        # In and NotIn compare with their values; Exists and DoesNotExist
        # take none. The API server refuses anything else.
        wants_values = expression["operator"] in SELECTOR_OPERATORS_WITH_VALUES
        if wants_values and not values:
            return f"{where}'s matchExpressions: In and NotIn need values"
        if not wants_values and values:
            return f"{where}'s matchExpressions: Exists and DoesNotExist take no values"

        for value in values or []:
            if not is_label_value(value):
                return f"{where}'s matchExpressions: {value!r} isn't a label's value (empty, or {LABEL_WORDS})"

    return ""


def _selects_by_labels(selector: dict) -> bool:
    """
    Whether a label selector narrows anything: ``{}`` is every pod, or
    every namespace.
    """
    return bool(selector.get("matchLabels") or selector.get("matchExpressions"))


def _egress_peer_problem(name: str, peer: Any) -> str:
    """
    What keeps *peer* from being one of egress option *name*'s ``to``
    peers, as the chart says it; ``""`` when nothing does. A peer has a
    namespaceSelector, a podSelector or both, and at least one of them
    selects by labels: a peer of empty selectors alone would be every pod
    of the profile's namespace (the other profiles') or of the cluster.
    """
    if not isinstance(peer, dict) or not peer:
        return f"{name}'s to: each peer has a namespaceSelector, a podSelector or both"

    for key in peer:
        if key == "ipBlock":
            return (
                f"{name}'s to: a peer can't be an ipBlock: policy sees a Service's pods, not its address, "
                "so select them by namespaceSelector and podSelector (an address outside the cluster is a lan line's)"
            )
        if key not in EGRESS_PEER_KEYS:
            return f"{name}'s to: a peer has namespaceSelector and podSelector, not {key}"

    for key, selector in peer.items():
        problem = _selector_problem(f"{name}'s to: a peer's {key}", selector)
        if problem:
            return problem

    if not any(_selects_by_labels(selector) for selector in peer.values()):
        return (
            f"{name}'s to: a peer selects by labels (matchLabels or matchExpressions): "
            "empty selectors alone are every pod of the namespace, or of the cluster"
        )

    return ""


def _egress_port(name: str, port: Any) -> tuple[Optional[dict], str]:
    """
    One of egress option *name*'s ports as the NetworkPolicy gets it
    (``{port, protocol}``, TCP unless it says, with ``endPort`` for a
    range), and what keeps it from being one, as the chart says it (``""``
    when nothing does). A port is a number: a rule with none would be
    every port.
    """
    if not isinstance(port, dict):
        return None, f"{name}'s ports: each is {{port, protocol, endPort}}, e.g. {{port: 1433, protocol: TCP}}"

    for key in port:
        if key not in EGRESS_PORT_KEYS:
            return None, f"{name}'s ports: a port has port, protocol and endPort, not {key}"

    number = _whole_number(port.get("port"))
    if number is None or not 1 <= number <= 65535:
        return None, f"{name}'s ports: each has a port, a number from 1 to 65535"

    protocol = port.get("protocol")
    if protocol is not None and protocol not in EGRESS_PROTOCOLS:
        return None, f"{name}'s ports: a port's protocol is TCP, UDP or SCTP, not {protocol}"

    rule = {"port": number, "protocol": protocol or "TCP"}

    if port.get("endPort") is not None:
        end = _whole_number(port["endPort"])
        if end is None or not number <= end <= 65535:
            return None, f"{name}'s ports: endPort is a number from the port's ({number}) to 65535"

        rule["endPort"] = end

    return rule, ""


def dns_name_problem(value: Any) -> str:
    """
    What keeps *value* from being an exact DNS name an egress option's
    ``names`` may list, in words that finish "… isn't an exact DNS name
    (...)"; ``""`` when nothing does. Dot-separated parts of a-z, 0-9 and
    -, two at least, the last not all digits (an address isn't a name),
    and no wildcard: CoreDNS answers exactly that name.
    """
    if not isinstance(value, str):
        return "it isn't text"
    if value.startswith(".") or "*" in value:
        return "no wildcards: CoreDNS answers exactly the name"

    problem = host_problem(value)
    if problem:
        return problem

    # The whole of it, as the chart's check: HOST_PATTERN's $ also matches
    # before a final newline, which would end up in CoreDNS's configuration.
    if not HOST_PATTERN.fullmatch(value):
        return "it isn't dot-separated parts of a-z, 0-9 and -"

    if value.rsplit(".", 1)[-1].isdigit():
        return "an address isn't a name"

    return ""


def egress_option_problem(name: Any, settings: Any) -> str:
    """
    What keeps *settings* from being the chart's egress option *name*, as
    the chart says it (``""`` when nothing does): a name that isn't a DNS
    label; a key other than description, to, ports and names; no peers
    (``to``) or a peer that isn't selectors (``_egress_peer_problem``);
    no ports, or one that isn't a port (``_egress_port``); a name that
    isn't an exact DNS name (``dns_name_problem``).
    """
    if not isinstance(name, str) or not EGRESS_OPTION_NAME.fullmatch(name):
        return f"{name!r} isn't an option's name: a-z, 0-9 and -, up to 63 characters, not starting or ending with -"

    if not isinstance(settings, dict):
        return f"{name} is a map of its description, to, ports and names"

    for key in settings:
        if key not in EGRESS_OPTION_KEYS:
            return f"{name} has {key}, but an egress option has only description, to, ports and names"

    description = settings.get("description")
    if description is not None and not isinstance(description, str):
        return f"{name}'s description is text"

    peers = settings.get("to")
    if not isinstance(peers, list) or not peers:
        return f"{name} needs to: the NetworkPolicy peers it reaches (namespaceSelector, podSelector)"

    for peer in peers:
        problem = _egress_peer_problem(name, peer)
        if problem:
            return problem

    ports = settings.get("ports")
    if not isinstance(ports, list) or not ports:
        return f"{name} needs ports: an option reaches the ports it lists, never all of them"

    for port in ports:
        _, problem = _egress_port(name, port)
        if problem:
            return problem

    names = settings.get("names")
    if names is not None and not isinstance(names, list):
        return f"{name}'s names is a list of exact DNS names"

    for item in names or []:
        problem = dns_name_problem(item)
        if problem:
            return f"{name}'s names: {item} isn't an exact DNS name ({problem})"

    return ""


def _egress_option(name: str, settings: dict) -> EgressOption:
    """
    The egress option *settings* make, once ``egress_option_problem``
    finds nothing wrong with them: its ports as the NetworkPolicy gets
    them, its names each once.
    """
    ports = [_egress_port(name, port)[0] for port in settings["ports"]]
    names = list(dict.fromkeys(settings.get("names") or []))

    return EgressOption(
        name=name,
        description=settings.get("description") or "",
        to=copy.deepcopy(settings["to"]),
        ports=ports,
        names=names,
    )


def egress_settings_problem(defaults: Optional[dict] = None) -> str:
    """
    What is wrong with the chart's ``profileDefaults.egress`` as a whole,
    in words a profile's status can say, as the chart would refuse it: not
    a map, a key other than ``options``, options that aren't a map. ``""``
    when nothing is, no egress settings at all included.
    """
    egress = (defaults or {}).get("egress")
    if egress is None:
        return ""

    if not isinstance(egress, dict):
        return "the chart's profileDefaults.egress isn't a map of options"

    unknown = sorted(str(key) for key in egress if key not in EGRESS_SETTINGS)
    if unknown:
        return f"the chart's profileDefaults.egress has {', '.join(unknown)}, which isn't options"

    options = egress.get("options")
    if options is not None and not isinstance(options, dict):
        return "the chart's profileDefaults.egress.options isn't a map of options by name"

    return ""


def egress_options(defaults: Optional[dict] = None) -> dict[str, EgressOption]:
    """
    The chart's egress options (``profileDefaults.egress.options``) by
    name, in the chart's order; none without any, and none while the
    egress settings as a whole are wrong (``egress_settings_problem``).
    One the chart would have refused (``egress_option_problem``) is left
    out: only a profileDefaults written by other means could have it.
    """
    if egress_settings_problem(defaults):
        return {}

    egress = (defaults or {}).get("egress") or {}
    options = egress.get("options") or {}

    return {
        name: _egress_option(name, settings)
        for name, settings in options.items()
        if not egress_option_problem(name, settings)
    }


def chosen_egress(spec: dict) -> list[str]:
    """
    The egress options a profile's *spec* names (``spec.egress``), each
    once, in its order; anything that isn't a name is left out, as the CRD
    refuses it.
    """
    listed = spec.get("egress")
    if not isinstance(listed, list):
        return []

    return list(dict.fromkeys(item for item in listed if isinstance(item, str) and item))


def effective_egress(spec: dict, defaults: Optional[dict] = None) -> tuple[list[EgressOption], dict[str, str]]:
    """
    The chart's egress options a profile gets (those its *spec* names that
    the chart has, in its order), and why each other one it names is left
    out, by name: one the chart doesn't have (removed from it since, say),
    one the chart would refuse, or every one while the chart's egress
    settings as a whole are wrong. Leaving one out takes the path away,
    which is the safe way to fail: nothing else is held up.
    """
    egress = (defaults or {}).get("egress") or {}
    settings_problem = egress_settings_problem(defaults)
    given = {} if settings_problem else (egress.get("options") or {})
    options = egress_options(defaults)

    found = []
    left_out = {}
    for name in chosen_egress(spec):
        if name in options:
            found.append(options[name])
        elif settings_problem:
            left_out[name] = settings_problem
        elif name in given:
            left_out[name] = f"the chart's can't be given ({egress_option_problem(name, given[name])})"
        else:
            left_out[name] = "it isn't one of the chart's (profileDefaults.egress.options)"

    return found, left_out


def egress_left_out_report(left_out: dict[str, str]) -> list[str]:
    """
    What a profile's status says of the egress options it names and
    doesn't get (``effective_egress``'s *left_out*), one sentence each.
    """
    return [f"egress option {name} left out: {why}" for name, why in left_out.items()]


def allowlist_zones(text: str) -> set[str]:
    """
    The DNS zones the allowlist the proxy is given (*text*, the effective
    spec's ``proxyAllowlist``) makes of its entries: each active entry's
    host, without its path, port or wildcard dot. Each covers every name
    under it too, as in the Corefile the renderer writes
    (images/squid/allowlist-render.sh).
    """
    zones = set()

    for item in allowlist.parse(text):
        if not item.enabled or item.invalid or item.off_line or item.lan_line:
            continue

        entry = item.entry.lower()
        host = entry.partition(":")[0] if item.flag == "ssh" else entry.partition("/")[0]
        zones.add(host.lstrip(".").rstrip("."))

    return zones


def _in_zones(name: str, zones: set[str]) -> bool:
    """
    Whether one of *zones* answers *name*: the zone itself, or a name
    under it.
    """
    return any(name == zone or name.endswith(f".{zone}") for zone in zones)


def direct_names(options: list[EgressOption], answered: set[str]) -> list[str]:
    """
    The names the profile's CoreDNS answers for its egress *options*, each
    once, but those another of its zones (*answered*: the allowlist's, and
    the proxy's own name) answers already. CoreDNS refuses two server
    blocks for one zone: it would keep its previous configuration, or not
    start at all. Such a name resolves through that zone anyway.
    """
    names = dict.fromkeys(name for option in options for name in option.names)

    return [name for name in names if not _in_zones(name, answered)]


def direct_server_blocks(names: list[str]) -> str:
    """
    The CoreDNS server blocks that answer exactly *names* from the
    cluster's DNS (the CoreDNS pod's own resolv.conf), one each: a name
    under one of them gets NXDOMAIN, as every other name does. A comment
    alone without any, which CoreDNS reads as nothing.
    """
    lines = ["# Written by the HardCode operator: the names of the profile's egress options."]
    if not names:
        lines.append("# None: every name but the allowlist's gets NXDOMAIN.")

    for name in names:
        # A name under it: one more part, or several, before it.
        under = "^(?:[^.]+\\.)+" + name.replace(".", "\\.") + "\\.$"
        lines += [
            "",
            f"{name} {{",
            "    template ANY ANY {",
            f'        match "{under}"',
            "        rcode NXDOMAIN",
            "        fallthrough",
            "    }",
            "    forward . /etc/resolv.conf",
            "    errors",
            "}",
        ]

    return "\n".join(lines) + "\n"


def coredns_top() -> str:
    """
    The top of the profile's CoreDNS configuration: the Corefile the
    allowlist is rendered into, then the egress options' server blocks.
    """
    return (
        "# Written by the HardCode operator. CoreDNS reloads it, and what it takes in, by itself.\n"
        "import /etc/coredns/Corefile\n"
        f"import {COREDNS_CONFIG}/{COREDNS_DIRECT}\n"
    )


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


def effective_setup(spec: dict) -> str:
    """
    The profile's setup script (``spec.setup``), or ``""`` for none. One
    that is blank, one that isn't text, and one longer than ``SETUP_MAX``
    (which the CRD refuses) are none: the VS Code pod is then as it is
    without one.

    Windows' line endings are made bash's, whichever way the script came
    (the admin's API, the chart's values, kubectl): a carriage return
    would end every command's last word.
    """
    script = spec.get("setup")
    if not isinstance(script, str) or not script.strip() or len(script) > SETUP_MAX:
        return ""

    return script.replace("\r\n", "\n")


def setup_timeout_minutes(defaults: Optional[dict] = None) -> int:
    """
    How long a profile's setup script may run at a start before it is
    stopped, in minutes: the chart's ``profileDefaults.setupTimeoutMinutes``,
    a whole number from 1 to ``SETUP_TIMEOUT_MAX``, which the chart checks.
    Anything else, and nothing, is ``SETUP_TIMEOUT_MINUTES``.
    """
    minutes = _whole_number((defaults or {}).get("setupTimeoutMinutes"))
    if minutes is None or not 1 <= minutes <= SETUP_TIMEOUT_MAX:
        return SETUP_TIMEOUT_MINUTES

    return minutes


def setup_result(log: str) -> dict:
    """
    How the setup script went at a VS Code container's start, from the
    container's log (*log*, from its start): ``result`` (``done``,
    ``failed``, ``timedOut``, or ``unknown`` when the log has no word of
    it) and ``message``, the line's own words ("failed with exit status 3
    after 4s"), without control characters. The first such line counts:
    the script runs once per start, before VS Code, and anything later is
    someone else's. The log is searched as it is, never split into a list
    of its lines.
    """
    found = SETUP_RESULT_LINE.search(log)
    if not found:
        return {"result": SETUP_UNKNOWN, "message": SETUP_NO_WORD}

    message = CONTROL_CHARACTERS.sub("", f"{found.group(1)}{found.group(2)}").strip()

    return {"result": SETUP_RESULTS[found.group(1)], "message": message[:SETUP_MESSAGE_LENGTH]}


def setup_problem(setup: Optional[dict]) -> str:
    """
    What a profile's status message says, as an error, of the setup script
    at its VS Code container's last start (*setup*, the status's
    ``setup``): that it failed, timed out, or said nothing in the log (an
    image older than this HardCode doesn't run it). ``""`` while it runs,
    once it has run, and without one.
    """
    if not isinstance(setup, dict):
        return ""

    result = setup.get("result")
    started = setup.get("startedAt") or "unknown"
    where = f"at the VS Code container's last start ({started})"

    if result in ("failed", "timedOut"):
        return (
            f"setup: the setup script {setup.get('message')} {where}, and VS Code started anyway: "
            "its lines in the container's log start [setup]"
        )

    if result == SETUP_UNKNOWN:
        return (
            f"setup: {SETUP_NO_WORD} {where}: its image (spec.image) may be older than this HardCode's, "
            "and not run it, or the script wrote more than that before it ended"
        )

    return ""


def is_secret_name(name: Any) -> bool:
    """
    Whether *name* is a Secret's name (``SECRET_NAME``, ``SECRET_NAME_MAX``).
    """
    return isinstance(name, str) and len(name) <= SECRET_NAME_MAX and bool(SECRET_NAME.match(name))


def env_from_secrets(spec: dict) -> list[str]:
    """
    The Secrets a profile's VS Code container takes environment variables
    from (``spec.envFrom``, each ``{secret: <name>}``), by name, in their
    order and without repeats. Anything else is left out, as the CRD
    refuses it.
    """
    listed = spec.get("envFrom") or []
    if not isinstance(listed, list):
        return []

    named = [item.get("secret") for item in listed if isinstance(item, dict)]

    return list(dict.fromkeys(name for name in named if is_secret_name(name)))


def check_env_from_secret(profile_name: str, secret: str, found: Optional[dict]) -> SecretCheck:
    """
    Whether the profile *profile_name* may take its VS Code container's
    environment from the Secret *secret*, whose metadata alone
    (``K8s.get_metadata``'s; ``None`` while there is no such Secret) is
    *found*. Its data is never read for this.

    It may when the Secret carries the label ``LABEL_PROFILE`` with the
    profile's name: whoever may write a profile's spec.envFrom (an admin,
    the chart) could otherwise give the sandbox any Secret of the
    namespace, the admin's accounts or another profile's token. Never one
    of the operator's own (``MANAGED_BY``): they carry the profile's label
    too, and one of them is the key of its proxy's CA.

    A Secret that doesn't exist yet is ``missing``, and holds the pod as a
    refused one does: Kubernetes reads a Secret as the container starts,
    without asking anyone, so a pod given one that doesn't exist would
    start with whatever is made under that name later (another profile's
    token, as the operator makes it), labelled or not.
    """
    if found is None:
        reason = f"the Secret {secret} doesn't exist yet: make it with the label {LABEL_PROFILE}: {profile_name}"
        return SecretCheck(secret, "missing", reason)

    labels = (found.get("metadata") or {}).get("labels") or {}
    marked = labels.get(LABEL_PROFILE)

    if labels.get(MANAGED_BY) == OPERATOR:
        reason = f"the Secret {secret} is one of the operator's own, which no profile takes its environment from"
    elif marked is None:
        reason = f"the Secret {secret} isn't labelled {LABEL_PROFILE}: {profile_name}"
    elif marked != profile_name:
        reason = f"the Secret {secret} is labelled for the profile {marked}, not this one"
    else:
        return SecretCheck(secret, "ok")

    return SecretCheck(secret, "refused", reason)


def env_from_report(checks: list[SecretCheck]) -> list[str]:
    """
    What a profile's status says of its spec.envFrom (*checks*, one per
    Secret), as errors: the Secrets that don't exist yet and those it may
    not use, which leave its VS Code pod as it is, in one sentence;
    nothing when it may use them all.
    """
    held = [check.reason for check in checks if check.state != "ok"]
    if not held:
        return []

    return [f"envFrom: {'; '.join(held)}: {ENV_FROM_HELD}"]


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

    ``envFrom`` names the Secrets the VS Code container takes environment
    variables from (``env_from_secrets``): names only, never their data.

    ``setup`` is the profile's setup script (``effective_setup``; ``""``
    for none), and ``setupTimeoutMinutes`` how long it may run at a start
    (``setup_timeout_minutes``), which only the chart sets.

    ``vscodeHost`` is the host its Ingress gets, from the chart's template
    when there is one (``vscode_host``), and ``vscodeHostNote`` what its
    status says about that. ``forwards`` are its forwards
    (``effective_forwards``), and ``networkPolicy.ingressFrom`` the peers
    that may reach its VS Code pod, which only the chart sets (empty:
    anywhere). ``accessOption`` is the name of the access option its
    Ingresses get (``access_option``; empty for none), and
    ``accessProblem`` what keeps it from having one, which leaves it no
    Ingress at all; its annotations aren't here, as members see this.
    ``egress`` names the egress options it gets (``effective_egress``), a
    path to each that isn't through the proxy, and ``egressProblems`` says
    why it doesn't get each other one it names, as its status does
    (``egress_left_out_report``); their peers aren't here either.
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
    egress, egress_left_out = effective_egress(spec, defaults)

    internal_ranges = pick("internalRanges", fallback="")
    lan_config = lan_settings(defaults)
    pins = effective_pins(own_allowlist, internal_ranges, lan_config)
    ignored = {pin["name"]: pin["ignored"] for pin in pins if pin["ignored"]}
    vscode_host_name, vscode_host_note = vscode_host(profile, defaults)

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
        "setup": effective_setup(spec),
        "setupTimeoutMinutes": setup_timeout_minutes(defaults),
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
        "env": spec.get("env") or {},
        "envFrom": env_from_secrets(spec),
        "extraVolumes": spec.get("extraVolumes") or [],
        "extraVolumeMounts": spec.get("extraVolumeMounts") or [],
        "vscodeHost": vscode_host_name,
        "vscodeHostNote": vscode_host_note,
        "vscodeToken": spec.get("vscodeToken") or "",
        "accessOption": access.name if access else "",
        "accessProblem": access_problem,
        "egress": [option.name for option in egress],
        "egressProblems": egress_left_out_report(egress_left_out),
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
    def egress_options(self) -> list[EgressOption]:
        """
        The egress options the profile gets (``effective_egress``), with
        their peers, ports and names.
        """
        return effective_egress(self.profile.get("spec") or {}, self.defaults)[0]

    @property
    def direct_names(self) -> list[str]:
        """
        The names its CoreDNS answers for its egress options
        (``direct_names``): all of theirs but those the allowlist's zones,
        or the proxy's own name, answer already.
        """
        answered = allowlist_zones(self.spec["proxyAllowlist"]) | {self.squid_fqdn}

        return direct_names(self.egress_options, answered)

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
    The allowlist, the VS Code extensions the profile wants, the public
    half of the profile's proxy CA, and CoreDNS's own configuration.

    The extension list is mounted as a directory, which the kubelet keeps up
    to date in a running pod: the VS Code container watches it and installs
    or removes extensions by itself, so a change doesn't restart the pod.
    CoreDNS's is too, and CoreDNS reloads it by itself: a change of the
    profile's egress options restarts nothing.

    With a setup script, its ConfigMap too, which the VS Code container
    runs at every start: the script's hash on the pod's template restarts
    the pod when it changes (``_vscode_statefulset``). Without one, there is
    no such ConfigMap, and the operator removes one left from before.
    """
    spec = build.spec
    wanted = langs.extension_list(spec["languages"], spec["extensions"])

    setup = []
    if spec["setup"]:
        setup = [
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": build.meta(build.names.setup, "config"),
                "data": {SETUP_FILE: spec["setup"]},
            },
        ]

    return [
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
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": build.meta(build.names.coredns, "config"),
            "data": {
                COREDNS_TOP: coredns_top(),
                COREDNS_DIRECT: direct_server_blocks(build.direct_names),
            },
        },
    ] + setup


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
    """
    The profile's filtering CoreDNS. It starts from its own configuration
    (``COREDNS_CONFIG``, the ConfigMap ``Names.coredns``), which takes in
    the Corefile render-allowlist writes and the server blocks of the
    profile's egress options' names: a directory the kubelet keeps up to
    date, and CoreDNS reloads, so a change of those restarts nothing. A new
    allowlist restarts it, as ever (the allowlist's hash).
    """
    spec, names = build.spec, build.names

    coredns = {
        "name": "coredns",
        "image": pinned_image(spec, "corednsImage", "coredns.image"),
        "imagePullPolicy": spec["imagePullPolicy"],
        "args": ["-conf", f"{COREDNS_CONFIG}/{COREDNS_TOP}"],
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
        "volumeMounts": [
            {"name": "generated", "mountPath": "/etc/coredns", "readOnly": True},
            # A directory, not a subPath: only then does a change reach the pod.
            {"name": "coredns-config", "mountPath": COREDNS_CONFIG, "readOnly": True},
        ],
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
                        {"name": "coredns-config", "configMap": {"name": names.coredns}},
                    ],
                },
            },
        },
    }


def _vscode_service(build: _Build) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": build.meta(build.names.vscode, "vscode"),
        "spec": {
            "type": "ClusterIP",
            "selector": build.selector("vscode"),
            "ports": [{"name": "vscode", "port": 8000, "targetPort": "vscode"}],
        },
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
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": build.meta(build.names.forwards, "forwards"),
        "spec": {
            "type": "ClusterIP",
            "selector": build.selector("vscode"),
            "ports": [
                {"name": f"forward-{port}", "port": port, "targetPort": port, "protocol": "TCP"} for port in ports
            ],
        },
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

    With a setup script, HARDCODE_SETUP names its file (``SETUP_DIR``),
    and HARDCODE_SETUP_TIMEOUT gives the seconds it may run for: the
    entrypoint runs it after the packages. Without one, neither is there.
    These two are the operator's alone (``SETUP_VARIABLES``): the profile's
    env can't set them, so the chart's timeout bounds every script.

    The profile's own win, but for those two: one of ours with the same name is left out, since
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

    setup = []
    if spec["setup"]:
        setup = [
            {"name": "HARDCODE_SETUP", "value": f"{SETUP_DIR}/{SETUP_FILE}"},
            {"name": "HARDCODE_SETUP_TIMEOUT", "value": str(spec["setupTimeoutMinutes"] * 60)},
        ]

    ours = proxy_env(build.proxy_url) + docker + settings + wanted + setup
    custom = [{"name": name, "value": str(value)} for name, value in spec["env"].items() if name not in SETUP_VARIABLES]

    kept = [variable for variable in ours if variable["name"] not in spec["env"] or variable["name"] in SETUP_VARIABLES]

    return kept + custom


def _vscode_container(build: _Build) -> dict:
    """
    The VS Code container. With Secrets in the profile's spec.envFrom, it
    takes each one's keys as environment variables (``envFrom``), it alone
    of the pod's and the profile's containers. Kubernetes gives ``env``
    precedence over ``envFrom``: a variable the operator sets (the proxy,
    the token) or the profile's own ``env`` sets keeps that value whatever
    a Secret has, and of two Secrets with the same key, the later wins.
    Without any, the key isn't there, and the pod is as it was.

    With a setup script, its ConfigMap is mounted read-only at
    ``SETUP_DIR``, where the entrypoint finds it (HARDCODE_SETUP).
    """
    spec = build.spec

    env_from = {}
    if spec["envFrom"]:
        env_from = {"envFrom": [{"secretRef": {"name": secret}} for secret in spec["envFrom"]]}

    setup = []
    if spec["setup"]:
        setup = [{"name": "setup-script", "mountPath": SETUP_DIR, "readOnly": True}]

    return {
        "name": "vscode",
        "image": spec["image"],
        "imagePullPolicy": spec["imagePullPolicy"],
        "ports": [{"name": "vscode", "containerPort": 8000}],
        **env_from,
        "env": _vscode_env(build),
        # NET_RAW goes: no raw sockets, so no crafting packets past the proxy.
        "securityContext": {"runAsUser": 1000, "runAsGroup": 1000, "capabilities": {"drop": ["NET_RAW"]}},
        "readinessProbe": {"tcpSocket": {"port": "vscode"}, "periodSeconds": 5},
        "resources": spec["resources"],
        "volumeMounts": [
            {"name": "home", "mountPath": build.home},
            {"name": "shared", "mountPath": "/shared"},
            {"name": "proxy-ca", "mountPath": "/proxy-ca", "readOnly": True},
            {"name": "docker-certs-client", "mountPath": "/certs/client", "readOnly": True},
            {"name": "dshm", "mountPath": "/dev/shm"},
            # A directory, not a subPath: only then does a change reach the pod.
            {"name": "extensions", "mountPath": "/etc/hardcode/extensions", "readOnly": True},
            *setup,
            *spec["extraVolumeMounts"],
        ],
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

    # A new token changes the pod template, which restarts the server with it.
    annotations = {ANNOTATION_TOKEN_HASH: build.ctx.get("tokenHash", "")}

    # The setup script reaches the pod in its ConfigMap, which the
    # template doesn't change with: its hash does, so a change of it
    # restarts the pod, and the new script runs. Optional: a pod whose
    # ConfigMap has gone still starts (VS Code is never held up by its
    # script), and the entrypoint says there was no script to run.
    if spec["setup"]:
        volumes.append({"name": "setup-script", "configMap": {"name": names.setup, "optional": True}})
        annotations[ANNOTATION_SETUP_HASH] = content_hash(spec["setup"])

    if spec["docker"]["enabled"]:
        containers.append(_docker_container(build))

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
                    "annotations": annotations,
                },
                "spec": {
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
                },
            },
            "volumeClaimTemplates": claims,
        },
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

    Each egress option the profile gets adds one egress rule to the VS Code
    pod's: its peers, on its ports, and nothing else (``_egress_rules``).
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
                *_egress_rules(build),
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


def _egress_rules(build: _Build) -> list[dict]:
    """
    The VS Code pod's egress rules for its egress options: one each, to the
    option's peers (selectors, which policy applies to the pods behind a
    Service, after kube-proxy has rewritten its address), on the option's
    ports. Not through the proxy: the Docker sidecar shares the pod's
    network, so its containers have the same path.
    """
    return [{"to": copy.deepcopy(option.to), "ports": copy.deepcopy(option.ports)} for option in build.egress_options]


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
