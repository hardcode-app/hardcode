#!/usr/bin/env python3
"""
End to end on a local kind cluster.

Installs the chart with the admin image built from this checkout, signs in
through the API (password and TOTP), creates profiles through it and checks
that the operator builds them, and that a member sees only their own and
asks for an entry an admin then approves; that a forward gets its Service,
its Ingress at the host the chart makes and its port in the VS Code pod's
NetworkPolicy, and goes with them, and that the API server takes the CRD's
forwards as its schema says. The VS Code image isn't loaded (it is 12 GB),
so vscode pods stay Pending, but squid and CoreDNS come up for real, and a
small probe pod in a VS Code container's network position checks that the
NetworkPolicies are enforced (kind's own network plugin enforces them). A
profile with the probe's image in the VS Code image's place runs its Docker
sidecar for real, on volumes the cluster's StorageClass provisions. Last,
the chart's KVM device plugin starts on the node, built from the checkout:
both its containers run, it registers with the real kubelet and, with no
usable /dev/kvm there, advertises nothing; the probe sees the node's /dev
read-only, its /dev/shm empty and unwritable; and the node's /dev is as it
was. A profile with a VM then gets its disk, a PVC of its own, and its pod
waits, the status saying that no node offers KVM (kind has none to give).

    tests/e2e_kind.py                create the cluster "hardcode-e2e", test, delete it
    KEEP_CLUSTER=1 tests/e2e_kind.py leave the cluster for inspection
    CLUSTER=name tests/e2e_kind.py   use a kind cluster you already have
    KIND_NODE_MEMORY=8g ...          the hard memory cap on the kind node container
    SQUID_IMAGE=name ...             a squid image you built, instead of building one

The suite uses a kubeconfig of its own, so your contexts are never touched.
"""

from __future__ import annotations

import base64
import contextlib
import http.cookiejar
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Iterator, Optional

import harness
from harness import FIXTURES, ROOT, Docker, Suite

CLUSTER = os.environ.get("CLUSTER", "hardcode-e2e")
NAMESPACE = "hardcode-e2e"
NODE_MEMORY = os.environ.get("KIND_NODE_MEMORY", "8g")
KEEP_CLUSTER = os.environ.get("KEEP_CLUSTER") == "1"

ADMIN_IMAGE = "hardcode-admin:e2e"
SQUID_IMAGE = os.environ.get("SQUID_IMAGE", "hardcode-squid:test")
PROBE_IMAGE = "hardcode-probe:test"
PLUGIN_IMAGE = "hardcode-kvm-plugin:e2e"

# The KVM device plugin's group: one no node's /dev/kvm has, so that even a
# node with KVM (a kind node sees its host's devices) offers none.
KVM_GROUP = 4242
KVM_RESOURCE = "hardcode-app.github.io/kvm"

ADMIN_EMAIL = "admin@example.com"
ADMIN_PASSWORD = "e2e-bootstrap-password"
MEMBER_EMAIL = "member@example.com"
MEMBER_PASSWORD = "e2e-member-password"
API_PORT = 18081
API = f"http://127.0.0.1:{API_PORT}"

# Everything the chart and the operator create for the profile "e2e".
PROFILE_RESOURCES = [
    "networkpolicy/hc-hardcode-sandbox-default-deny",
    "secret/e2e-proxy-ca",
    "secret/e2e-vscode-token",
    "configmap/e2e-allowlist",
    "configmap/e2e-vscode-extensions",
    "configmap/e2e-proxy-ca-cert",
    "service/e2e-squid",
    "service/e2e-dns",
    "service/e2e-vscode",
    "deployment/e2e-squid",
    "deployment/e2e-coredns",
    "statefulset/e2e-vscode",
    "networkpolicy/e2e-vscode",
    "networkpolicy/e2e-squid",
    "networkpolicy/e2e-coredns",
]

# The probe image: Ubuntu with Python, built here rather than pulled, because
# kind can't import a multi-platform image from Docker's image store, only
# one built locally for this platform. It stands in for the VS Code image
# too, where the Docker sidecar is what is tested: its init containers need
# a shell, cp and chown, which it has, and its command waits for ever.
PROBE_DOCKERFILE = """\
FROM ubuntu:26.04
RUN apt-get update \\
 && apt-get install -y --no-install-recommends python3-minimal \\
 && rm -rf /var/lib/apt/lists/*
CMD ["sleep", "infinity"]
"""

# The chart's template for every forward's host, and the host it makes of
# team-b's forward web. No ingress controller serves it: the Ingress is
# what is checked.
FORWARD_TEMPLATE = "{forward}-{name}.forwards.e2e.test"
FORWARD_HOST = "web-team-b.forwards.e2e.test"

# The profile whose Docker sidecar runs for real, and its pod.
DOCKER_PROFILE = "e2e-docker"
DOCKER_POD = f"{DOCKER_PROFILE}-vscode-0"


class Kubectl:
    """
    kubectl and helm against the test cluster, through the suite's own kubeconfig.
    """

    def __init__(self, kubeconfig: Path):
        self.environment = {**os.environ, "KUBECONFIG": str(kubeconfig)}

    def __call__(
        self,
        *arguments: object,
        namespace: str = NAMESPACE,
        input: Optional[str] = None,
        timeout: float = 300,
    ) -> harness.Output:
        command = ["kubectl", "-n", namespace, *arguments]
        return harness.run(command, input=input, env=self.environment, timeout=timeout)

    def helm(self, *arguments: object) -> harness.Output:
        return harness.run(["helm", *arguments], env=self.environment, timeout=600)

    def exists(self, resource: str) -> bool:
        return self("get", resource).ok

    def field(self, resource: str, path: str, namespace: str = NAMESPACE) -> str:
        """
        One field of a resource, by JSONPath: ``{.spec.clusterIP}``.
        """
        output = self("get", resource, "-o", f"jsonpath={path}", namespace=namespace)
        return output.text.strip() if output.ok else ""

    def rolled_out(self, deployment: str) -> harness.Output:
        """
        Wait for a Deployment's newest pods to be ready.
        """
        return self("rollout", "status", f"deploy/{deployment}", "--timeout=180s", timeout=200)

    def pod_ip(self, profile: str, component: str) -> str:
        selector = f"hardcode-app.github.io/profile={profile},hardcode-app.github.io/component={component}"
        output = self("get", "pods", "-l", selector, "-o", "jsonpath={.items[0].status.podIP}")
        return output.text.strip()


class AdminApi:
    """
    The admin's HTTP API, reached through a port-forward, with a session cookie.
    """

    def __init__(self) -> None:
        cookies = urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        self._opener = urllib.request.build_opener(cookies)

    def call(self, method: str, path: str, body: Optional[dict] = None) -> dict:
        """
        Send a request and return the JSON reply, error replies included:
        the API explains a refusal in the body.
        """
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            f"{API}{path}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )

        try:
            with self._opener.open(request, timeout=30) as response:
                reply = json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            reply = json.loads(error.read() or b"{}")

        # Every route this suite calls answers with an object.
        return reply if isinstance(reply, dict) else {"reply": reply}

    def healthy(self) -> bool:
        try:
            with self._opener.open(f"{API}/healthz", timeout=2):
                return True
        except OSError:
            return False


@contextlib.contextmanager
def kind_cluster(suite: Suite) -> Iterator[Kubectl]:
    """
    The test cluster, created when it doesn't exist and deleted afterwards.

    A cluster that already existed is left in place, with the chart
    uninstalled; KEEP_CLUSTER=1 leaves everything.
    """
    descriptor, name = tempfile.mkstemp(prefix="hc-e2e-kubeconfig-")
    os.close(descriptor)
    kubeconfig = Path(name)
    kubectl = Kubectl(kubeconfig)

    existing = harness.run(["kind", "get", "clusters"]).text.split()
    created = CLUSTER not in existing

    if created:
        suite.section(f"creating kind cluster {CLUSTER}")
        output = harness.run(
            ["kind", "create", "cluster", "--name", CLUSTER, "--wait", "120s", "--kubeconfig", kubeconfig],
            timeout=600,
        )
        if not output.ok:
            suite.abort("kind could not create the cluster", output.text)
    else:
        kubeconfig.write_text(harness.run(["kind", "get", "kubeconfig", "--name", CLUSTER]).text, encoding="utf-8")

    try:
        # Whatever runs in the test cluster, it can't take more than this from
        # the host. A proxy once took 58 GB from inside a test cluster.
        node = f"{CLUSTER}-control-plane"
        capped = harness.run(["docker", "update", "--memory", NODE_MEMORY, "--memory-swap", NODE_MEMORY, node])
        suite.require(f"the kind node container is capped at {NODE_MEMORY}", capped.ok, capped.text)

        yield kubectl
    finally:
        if KEEP_CLUSTER:
            suite.note(f"kept: cluster {CLUSTER}, release hc in {NAMESPACE} (KUBECONFIG={kubeconfig})")
        else:
            if created:
                harness.run(["kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", kubeconfig], timeout=300)
            else:
                kubectl.helm("-n", NAMESPACE, "uninstall", "hc")
                kubectl("delete", "namespace", NAMESPACE, "--wait=false")
            kubeconfig.unlink(missing_ok=True)


@contextlib.contextmanager
def port_forward(kubectl: Kubectl) -> Iterator[None]:
    """
    The admin Service on localhost while the block runs.
    """
    forward = subprocess.Popen(
        ["kubectl", "-n", NAMESPACE, "port-forward", "svc/hc-hardcode-admin", f"{API_PORT}:80"],
        env=kubectl.environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        yield
    finally:
        forward.terminate()
        forward.wait(timeout=10)


def load_images(suite: Suite, docker: Docker) -> None:
    """
    Build the admin, squid and KVM device plugin images from the checkout,
    and the probe, and load them into the cluster's node.
    """
    suite.section("building and loading images")

    built = docker.build(ADMIN_IMAGE, ROOT, dockerfile=ROOT / "images" / "admin" / "Dockerfile")
    suite.require(f"{ADMIN_IMAGE} builds", built.ok, built.text)

    # The proxy as it is in the tree, not whatever was built last.
    if "SQUID_IMAGE" not in os.environ:
        built = docker.build(SQUID_IMAGE, ROOT / "images" / "squid")
        suite.require(f"{SQUID_IMAGE} builds", built.ok, built.text)

    built = docker.build_from_text(PROBE_IMAGE, PROBE_DOCKERFILE)
    suite.require(f"{PROBE_IMAGE} builds", built.ok, built.text)

    built = docker.build(PLUGIN_IMAGE, ROOT, dockerfile=ROOT / "images" / "kvm-plugin" / "Dockerfile")
    suite.require(f"{PLUGIN_IMAGE} builds", built.ok, built.text)

    for image in (ADMIN_IMAGE, SQUID_IMAGE, PROBE_IMAGE, PLUGIN_IMAGE):
        loaded = harness.run(["kind", "load", "docker-image", image, "--name", CLUSTER], timeout=600)
        suite.require(f"{image} is loaded into the cluster", loaded.ok, loaded.text)


def install_chart(suite: Suite, kubectl: Kubectl) -> None:
    suite.section("installing the chart")

    settings = [
        f"admin.email={ADMIN_EMAIL}",
        f"admin.password={ADMIN_PASSWORD}",
        "admin.image.repository=hardcode-admin",
        "admin.image.tag=e2e",
        "admin.image.pullPolicy=Never",
        # The VS Code image isn't loaded: its pods stay Pending, on purpose.
        "profileDefaults.image=hardcode-vscode:e2e-not-loaded",
        f"profileDefaults.squidImage={SQUID_IMAGE}",
        "profileDefaults.imagePullPolicy=IfNotPresent",
        "profileDefaults.docker.enabled=false",
        "profiles[0].name=e2e",
    ]
    command = ["upgrade", "--install", "hc", ROOT / "helm" / "hardcode", "-n", NAMESPACE]
    command += ["--create-namespace", "--wait", "--timeout", "180s"]
    for setting in settings:
        command += ["--set", setting]

    # As JSON: --set would read a value starting with { as a list.
    command += ["--set-json", f"profileDefaults.forwardHostTemplate={json.dumps(FORWARD_TEMPLATE)}"]

    installed = kubectl.helm(*command)
    suite.require("the chart installs", installed.ok, installed.text)

    rolled_out = kubectl.rolled_out("hc-hardcode-admin")
    suite.require("the admin is running", rolled_out.ok, rolled_out.text)


def sign_in(
    suite: Suite, kubectl: Kubectl, api: AdminApi, email: str = ADMIN_EMAIL, password: str = ADMIN_PASSWORD
) -> None:
    """
    Sign in as *email* (the bootstrap admin, unless said otherwise): the
    password first, then enrol in TOTP with the secret the admin stored, as
    an authenticator app would.
    """
    suite.section(f"signing in as {email} (password + TOTP)")
    suite.require("the admin answers through the port-forward", harness.wait_until(api.healthy, timeout=30))

    reply = api.call("POST", "/api/login", {"email": email, "password": password})
    suite.require("the password is accepted and enrolment is next", reply.get("next") == "enrol", str(reply))

    users = json.loads(base64.b64decode(kubectl.field("secret/hardcode-admin-users", r"{.data.users\.json}")))
    secret = next(user["totpSecret"] for user in users if user["email"] == email)

    # The admin's own TOTP code, imported here because this file first runs
    # outside the build image, where only the standard library is assumed.
    sys.path[:0] = [str(ROOT / "cli"), str(ROOT / "admin")]
    from hardcode_admin.totp import totp

    reply = api.call("POST", "/api/totp", {"code": totp(secret)})
    suite.require("the TOTP code is accepted", reply.get("ok") is True, str(reply))
    suite.note(f"signed in as {api.call('GET', '/api/me')}")


def check_reconciled(suite: Suite, kubectl: Kubectl) -> None:
    """
    The profile the chart created is turned into its resources.
    """
    suite.section("the chart's profile is reconciled")

    def phase() -> str:
        return kubectl.field("profile/e2e", "{.status.phase}")

    harness.wait_until(lambda: phase() != "", timeout=120, interval=2)
    message = kubectl.field("profile/e2e", "{.status.message}")
    suite.require(
        "the operator reports on the profile without an error",
        phase() not in ("", "Error"),
        f"{phase()}: {message}",
    )
    suite.note(f"phase: {phase()} ({message})")

    missing = [resource for resource in PROFILE_RESOURCES if not kubectl.exists(resource)]
    suite.require(
        f"all {len(PROFILE_RESOURCES)} resources exist (the namespace deny-all included)",
        not missing,
        f"missing: {missing}",
    )

    # The VS Code container resolves names only through the profile's own filtering DNS.
    dns_ip = kubectl.field("svc/e2e-dns", "{.spec.clusterIP}")
    nameserver = kubectl.field("sts/e2e-vscode", "{.spec.template.spec.dnsConfig.nameservers[0]}")
    suite.require(
        f"the VS Code container's nameserver is the DNS Service ({dns_ip})",
        dns_ip == nameserver,
        f"nameserver {nameserver}",
    )

    coredns = kubectl.rolled_out("e2e-coredns")
    suite.require("the CoreDNS pod is ready", coredns.ok, coredns.text)

    squid = kubectl.rolled_out("e2e-squid")
    if not squid.ok:
        pods = kubectl("get", "pods", "-l", "hardcode-app.github.io/component=squid").text
        logs = kubectl("logs", "deploy/e2e-squid", "-c", "squid", "--tail=20").text
        suite.abort("the squid pod is not ready", f"{pods}\n{logs}")
    suite.check("the squid pod is ready (rendered allowlist, CA secret, TLS inspection config)", True)


def check_profiles_through_api(suite: Suite, kubectl: Kubectl, api: AdminApi) -> None:
    suite.section("profiles through the API")

    reply = api.call("POST", "/api/profiles", {"name": "team-b", "from": "e2e", "vscodeHost": "b.example.com"})
    suite.require("team-b is created", reply.get("name") == "team-b", str(reply))
    harness.wait_until(lambda: kubectl.exists("sts/team-b-vscode"), timeout=60, interval=2)
    suite.check("team-b gets an Ingress for its host", kubectl.exists("ingress/team-b-vscode"))

    reply = api.call("POST", "/api/shared/allowlist", {"op": "add", "entry": "github.com/ourcompany", "flag": ""})
    suite.check("an entry is added to the cluster's shared list", reply.get("changed") is True, str(reply))

    def rolled_into_config_maps() -> bool:
        for profile in ("e2e", "team-b"):
            allowlist = kubectl.field(f"configmap/{profile}-allowlist", r"{.data.allowlist\.txt}")
            if not any(line.startswith("github.com/ourcompany") for line in allowlist.splitlines()):
                return False

        return True

    suite.check(
        "...and the operator rolls it into both profiles' ConfigMaps",
        harness.wait_until(rolled_into_config_maps, 60, 2),
    )
    suite.check(
        "...without copying it into their specs",
        "github.com/ourcompany" not in kubectl.field("profile/team-b", "{.spec.allowlist}"),
    )

    # The entries HardCode provides are the operator's to add: there in the
    # ConfigMap, though not in the spec, and one switched off through the
    # API is commented out there.
    def config_map_lines() -> list[str]:
        return kubectl.field("configmap/team-b-allowlist", r"{.data.allowlist\.txt}").splitlines()

    spec_allowlist = kubectl.field("profile/team-b", "{.spec.allowlist}")
    suite.check(
        "the operator adds the provided entries, which the spec doesn't have",
        "update.code.visualstudio.com" in config_map_lines() and "update.code.visualstudio.com" not in spec_allowlist,
    )

    reply = api.call(
        "POST", "/api/profiles/team-b/allowlist", {"op": "disable", "entry": "update.code.visualstudio.com"}
    )
    suite.check("a provided entry is switched off through the API", reply.get("changed") is True, str(reply))
    suite.check(
        "...and the operator comments it out in the ConfigMap",
        harness.wait_until(
            lambda: any(line.startswith("#update.code.visualstudio.com") for line in config_map_lines()),
            60,
            2,
        ),
    )

    # An extension of the profile's own goes into the VS Code container's
    # extension list, which the running container follows, and nowhere
    # else: the pod template stays as it was, so nothing restarts.
    generation = kubectl.field("sts/team-b-vscode", "{.metadata.generation}")
    reply = api.call("POST", "/api/profiles/team-b/extensions", {"op": "add", "id": "eamodio.gitlens"})
    suite.check("an extension of the profile's own is added", reply.get("changed") is True, str(reply))

    def in_the_extension_list() -> bool:
        wanted = kubectl.field("configmap/team-b-vscode-extensions", "{.data.wanted}")
        return "eamodio.gitlens" in wanted.splitlines()

    suite.check(
        "...and the operator writes it into the extension list",
        harness.wait_until(in_the_extension_list, 60, 2),
    )
    suite.check(
        "...without touching the VS Code container's pod template",
        kubectl.field("sts/team-b-vscode", "{.metadata.generation}") == generation,
        f"generation {generation} before",
    )

    reply = api.call("POST", "/api/profiles/team-b/allowlist", {"op": "add", "entry": "bad entry"})
    suite.check("an invalid entry is refused", "error" in reply, str(reply))

    api.call("PATCH", "/api/profiles/team-b", {"vscodeHost": ""})
    removed = harness.wait_until(lambda: not kubectl.exists("ingress/team-b-vscode"), timeout=60, interval=2)
    suite.check("clearing the host removes the Ingress", removed)


def check_forwards(suite: Suite, kubectl: Kubectl, api: AdminApi) -> None:
    """
    A forward of team-b's, given through the API: the operator gives the
    profile its forwards Service, an Ingress at the host the chart's
    forwardHostTemplate makes, and the forward's port in the VS Code pod's
    NetworkPolicy. A forward of the cluster's shared list reaches both
    profiles, and team-b switches it off, which the API server takes as
    the CRD's rule allows; forwards the CRD's schema forbids are refused by
    the API server itself. Taken away, the forwards take their Ingresses
    and the Service with them.
    """
    suite.section("forwards")

    def state() -> str:
        """
        What there is of the profiles' forwards, for a failure to show.
        """
        objects = kubectl(
            "get", "svc,ingress,networkpolicy", "-l", "app.kubernetes.io/managed-by=hardcode-operator", "-o", "wide"
        ).text
        status = kubectl.field("profile/team-b", "{.status.phase}: {.status.message}")
        forwards = kubectl.field("profile/team-b", "{.spec.forwards}")
        return f"{objects}\nteam-b: {status}\nteam-b's spec.forwards: {forwards}"

    def ingress(name: str, path: str) -> str:
        """
        One field of an Ingress, by JSONPath.
        """
        return kubectl.field(f"ingress/{name}", path)

    reply = api.call("POST", "/api/profiles/team-b/forwards", {"op": "add", "name": "web", "port": 3000})
    suite.require("a forward is added to team-b through the API", reply.get("changed") is True, str(reply))
    suite.check("...at the host the chart's template makes", FORWARD_HOST in str(reply.get("message")), str(reply))

    served = harness.wait_until(lambda: kubectl.exists("ingress/team-b-forward.web"), timeout=60, interval=2)
    suite.require("the operator makes its Ingress, team-b-forward.web", served, state())

    backend = (
        "{.spec.rules[0].http.paths[0].backend.service.name}:{.spec.rules[0].http.paths[0].backend.service.port.number}"
    )
    suite.check(
        f"the Ingress is at {FORWARD_HOST}, to port 3000 of the Service team-b-forwards",
        ingress("team-b-forward.web", "{.spec.rules[0].host}") == FORWARD_HOST
        and ingress("team-b-forward.web", backend) == "team-b-forwards:3000",
        kubectl("describe", "ingress", "team-b-forward.web").tail(30),
    )

    selector = json.loads(kubectl.field("svc/team-b-forwards", "{.spec.selector}") or "{}")
    suite.check(
        "the Service team-b-forwards has the port, to team-b's VS Code pod",
        kubectl.field("svc/team-b-forwards", "{.spec.ports[*].port}") == "3000"
        and selector.get("hardcode-app.github.io/component") == "vscode"
        and selector.get("hardcode-app.github.io/profile") == "team-b",
        kubectl("describe", "svc", "team-b-forwards").tail(30),
    )
    suite.check(
        "the VS Code pod's NetworkPolicy lets VS Code's port and the forward's in",
        kubectl.field("networkpolicy/team-b-vscode", "{.spec.ingress[0].ports[*].port}") == "8000 3000",
        kubectl("describe", "networkpolicy", "team-b-vscode").tail(30),
    )
    suite.check(
        "team-b's status has nothing against it",
        "not served" not in kubectl.field("profile/team-b", "{.status.message}"),
        state(),
    )

    # The cluster's shared forwards: both profiles have them, and one
    # switches one off, an entry ({name, enabled: false}) the CRD's rule
    # lets through.
    reply = api.call("POST", "/api/shared/forwards", {"op": "add", "name": "docs", "port": 8080})
    suite.require("a forward is added to the cluster's shared list", reply.get("changed") is True, str(reply))

    def both_served() -> bool:
        return kubectl.exists("ingress/e2e-forward.docs") and kubectl.exists("ingress/team-b-forward.docs")

    suite.check(
        "...and both profiles get its Ingress", harness.wait_until(both_served, timeout=60, interval=2), state()
    )

    reply = api.call("POST", "/api/profiles/team-b/forwards", {"op": "disable", "name": "docs"})
    suite.require("team-b switches it off through the API", reply.get("changed") is True, str(reply))
    switched_off = harness.wait_until(lambda: not kubectl.exists("ingress/team-b-forward.docs"), timeout=60, interval=2)
    suite.check(
        "...which takes its Ingress there, and leaves the other profile's",
        switched_off and kubectl.exists("ingress/e2e-forward.docs"),
        state(),
    )

    # What the CRD's schema forbids, refused by the API server itself.
    refusals = {
        "a port and enabled: false at once": (
            [{"name": "web", "port": 3000, "enabled": False}],
            "a forward has a port, or is enabled: false",
        ),
        "neither a port nor enabled: false": ([{"name": "web"}], "a forward has a port, or is enabled: false"),
        "a name starting with a digit": ([{"name": "9lives", "port": 3000}], "spec.forwards[0].name"),
        "a port over 65535": ([{"name": "web", "port": 70000}], "spec.forwards[0].port"),
        "a name twice": ([{"name": "web", "port": 3000}, {"name": "web", "port": 3001}], "Duplicate value"),
    }
    for case, (forwards, said) in refusals.items():
        profile = {
            "apiVersion": "hardcode-app.github.io/v1alpha1",
            "kind": "Profile",
            "metadata": {"name": "e2e-bad-forward"},
            "spec": {"forwards": forwards},
        }
        applied = kubectl("apply", "-f", "-", input=json.dumps(profile))
        suite.check(
            f"the API server refuses a forward with {case}", not applied.ok and said in applied.text, applied.text
        )

        if applied.ok:
            kubectl("delete", "profile", "e2e-bad-forward", "--wait=false")

    # Taken away, a forward takes its Ingress, and the last one the Service.
    api.call("POST", "/api/shared/forwards", {"op": "remove", "name": "docs"})
    reply = api.call("POST", "/api/profiles/team-b/forwards", {"op": "remove", "name": "web"})
    suite.require("team-b's forward is removed through the API", reply.get("changed") is True, str(reply))

    def all_gone() -> bool:
        resources = (
            "ingress/team-b-forward.web",
            "ingress/e2e-forward.docs",
            "svc/team-b-forwards",
            "svc/e2e-forwards",
        )
        return not any(kubectl.exists(resource) for resource in resources)

    suite.check(
        "...and the forwards' Ingresses and Services go with them",
        harness.wait_until(all_gone, timeout=60, interval=2),
        state(),
    )
    suite.check(
        "the VS Code pod's NetworkPolicy lets VS Code's port alone in again",
        kubectl.field("networkpolicy/team-b-vscode", "{.spec.ingress[0].ports[*].port}") == "8000",
        kubectl("describe", "networkpolicy", "team-b-vscode").tail(30),
    )


def check_members(suite: Suite, kubectl: Kubectl, api: AdminApi) -> None:
    """
    A member, given team-b: they see it and nothing else, and an entry they
    ask for waits in the requests Secret until the admin approves it.
    """
    rights = {"profiles": 1, "allowlist": "ask", "rw": False, "ssh": False, "lan": False}
    reply = api.call("POST", "/api/users", {"email": MEMBER_EMAIL, "password": MEMBER_PASSWORD, "rights": rights})
    suite.require("the admin adds a member", reply.get("ok") is True, str(reply))

    reply = api.call("PATCH", "/api/profiles/team-b", {"owner": MEMBER_EMAIL})
    suite.require("and gives them team-b", reply.get("owner") == MEMBER_EMAIL, str(reply))

    member = AdminApi()
    sign_in(suite, kubectl, member, MEMBER_EMAIL, MEMBER_PASSWORD)

    suite.section("a member's profiles and requests")
    names = [profile["name"] for profile in member.call("GET", "/api/profiles")["reply"]]
    suite.check("the member sees team-b and nothing else", names == ["team-b"], str(names))
    suite.check(
        "another's profile isn't there for them",
        member.call("GET", "/api/profiles/e2e").get("error") == "no profile 'e2e'",
    )

    body = {"op": "add", "entry": "docs.example.com", "reason": "e2e"}
    reply = member.call("POST", "/api/profiles/team-b/allowlist", body)
    suite.require("an entry the member asks for becomes a request", reply.get("requested") is True, str(reply))
    suite.check(
        "...kept in the requests Secret",
        kubectl.exists("secret/hardcode-admin-requests"),
    )
    suite.check(
        "...and not in the profile yet",
        "docs.example.com" not in kubectl.field("profile/team-b", "{.spec.allowlist}"),
    )

    request_id = reply["request"]["id"]
    reply = api.call("POST", f"/api/requests/{request_id}/approve", {})
    suite.check("the admin approves it", reply.get("changed") is True, str(reply))
    suite.check(
        "...and the entry is in the profile",
        "docs.example.com" in kubectl.field("profile/team-b", "{.spec.allowlist}"),
    )

    states = [request["state"] for request in member.call("GET", "/api/requests")["reply"]]
    suite.check("the member sees it approved", states == ["approved"], str(states))


def check_policies_enforced(suite: Suite, kubectl: Kubectl) -> None:
    """
    A pod in a VS Code container's network position reaches its profile's squid and
    DNS, and nothing else.

    It carries a VS Code container's labels, so the namespace deny-all and the profile's
    vscode policy select it. Targets are addressed by IP, since the only
    nameserver it may reach is the profile's own: the Services, and the pods
    behind them, because policies are written against pod addresses.
    """
    suite.section("the policies are enforced: a probe in the VS Code container's network position")

    # The shared list's edit above rolled squid and CoreDNS (their strategy is
    # Recreate). Until the new pods are up, the Services have no endpoints
    # and refuse connections rather than route them.
    for deployment in ("e2e-squid", "e2e-coredns"):
        rolled_out = kubectl.rolled_out(deployment)
        suite.require(f"{deployment} rolled out after the allowlist change", rolled_out.ok, rolled_out.text)

    def service_ip(name: str, namespace: str = NAMESPACE) -> str:
        return kubectl.field(f"svc/{name}", "{.spec.clusterIP}", namespace=namespace)

    allowed = {
        "squid-svc": f"{service_ip('e2e-squid')}:3128",
        "squid-pod": f"{kubectl.pod_ip('e2e', 'squid')}:3128",
        "dns-svc": f"{service_ip('e2e-dns')}:53",
        "dns-pod": f"{kubectl.pod_ip('e2e', 'coredns')}:53",
    }
    refused = {
        "other-profile-squid-svc": f"{service_ip('team-b-squid')}:3128",
        "other-profile-squid-pod": f"{kubectl.pod_ip('team-b', 'squid')}:3128",
        "admin": f"{service_ip('hc-hardcode-admin')}:80",
        "cluster-dns": f"{service_ip('kube-dns', namespace='kube-system')}:53",
        "internet": "1.1.1.1:443",
    }
    targets = " ".join(f"{name}={address}" for name, address in {**allowed, **refused}.items())

    probe = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": "e2e-probe",
            "labels": {
                "hardcode-app.github.io/profile": "e2e",
                "hardcode-app.github.io/component": "vscode",
                "app.kubernetes.io/managed-by": "hardcode-operator",
            },
        },
        "spec": {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "containers": [
                {
                    "name": "probe",
                    "image": PROBE_IMAGE,
                    "imagePullPolicy": "Never",
                    "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"memory": "64Mi"}},
                    "env": [{"name": "TARGETS", "value": targets}],
                    "command": ["python3", "-c", (FIXTURES / "network_probe.py").read_text(encoding="utf-8")],
                }
            ],
        },
    }
    applied = kubectl("apply", "-f", "-", input=json.dumps(probe))
    suite.require("the probe pod is created", applied.ok, applied.text)

    finished = kubectl(
        "wait", "--for=jsonpath={.status.phase}=Succeeded", "pod/e2e-probe", "--timeout=180s", timeout=200
    )
    if not finished.ok:
        suite.abort("the probe pod didn't finish", kubectl("describe", "pod", "e2e-probe").tail(12))

    report = kubectl("logs", "e2e-probe").text
    suite.note(report)
    lines = report.splitlines()

    unreachable = [name for name in allowed if f"reachable {name}" not in lines]
    suite.check(
        "it reaches its own squid (3128) and its own DNS (53), by Service and by pod",
        not unreachable,
        f"couldn't reach: {unreachable}",
    )
    reached = [name for name in refused if not any(line.startswith(f"unreachable {name} ") for line in lines)]
    suite.check(
        "and nothing else: another profile's proxy, the admin, cluster DNS and the internet are refused",
        not reached,
        f"reached, though the policies must refuse: {reached}",
    )

    kubectl("delete", "pod", "e2e-probe", "--wait=false")


def check_docker_sidecar(suite: Suite, kubectl: Kubectl) -> None:
    """
    A profile's Docker sidecar starts on volumes the cluster's StorageClass
    has just provisioned, whose roots are root's (kind's local-path makes
    them so, as most provisioners do): the chown-volumes init container
    gives them to uid 1000 first, which rootless dockerd needs to chmod its
    data root. Its VS Code container is the probe image, which waits. The
    chart has every sidecar clean up unused images and build cache by
    default (pruneHours: 24), so this one starts under the clean-up's loop.
    """
    suite.section("the Docker sidecar on freshly provisioned volumes")

    profile = {
        "apiVersion": "hardcode-app.github.io/v1alpha1",
        "kind": "Profile",
        "metadata": {"name": DOCKER_PROFILE},
        "spec": {
            "image": PROBE_IMAGE,
            # The probe image's user, whose home seed-home copies.
            "user": "ubuntu",
            "docker": {"enabled": True},
            "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"memory": "128Mi"}},
            "dockerResources": {"requests": {"cpu": "100m", "memory": "128Mi"}, "limits": {"memory": "1Gi"}},
        },
    }
    applied = kubectl("apply", "-f", "-", input=json.dumps(profile))
    suite.require(f"the profile {DOCKER_PROFILE} is created", applied.ok, applied.text)

    def sidecar(path: str) -> str:
        """
        A field of the Docker sidecar's status in its pod, by its JSONPath
        there: ``.ready``, ``.restartCount``.
        """
        return kubectl.field(f"pod/{DOCKER_POD}", f'{{.status.containerStatuses[?(@.name=="docker")]{path}}}')

    # Docker's image is pulled by the node, from Docker Hub.
    ready = harness.wait_until(lambda: sidecar(".ready") == "true", timeout=300, interval=5)
    if not ready:
        described = kubectl("describe", "pod", DOCKER_POD).tail(30)
        chown = kubectl("logs", DOCKER_POD, "-c", "chown-volumes", "--tail=10").text
        logs = kubectl("logs", DOCKER_POD, "-c", "docker", "--tail=30").text
        suite.abort("the Docker sidecar didn't become ready", f"{described}\n{chown}\n{logs}")

    suite.check(
        "the Docker sidecar becomes ready, without restarting",
        sidecar(".restartCount") == "0",
        f"restarts: {sidecar('.restartCount')}",
    )

    exit_code = kubectl.field(
        f"pod/{DOCKER_POD}",
        '{.status.initContainerStatuses[?(@.name=="chown-volumes")].state.terminated.exitCode}',
    )
    suite.check("chown-volumes ran first, and finished", exit_code == "0", f"exit code: {exit_code!r}")

    claim = f"pvc/docker-data-{DOCKER_POD}"
    storage_class = kubectl.field(claim, "{.spec.storageClassName}")
    suite.check(
        f"its Docker volume was provisioned for it, by the StorageClass {storage_class or '(none)'}",
        kubectl.field(claim, "{.status.phase}") == "Bound" and storage_class != "",
        kubectl("get", claim, "-o", "wide").text,
    )

    # dockerd chmods its data root to 710 as it starts, which only the
    # owner may do.
    data_root = "/home/rootless/.local/share/docker"
    owner = kubectl("exec", DOCKER_POD, "-c", "docker", "--", "stat", "-c", "%u %a", data_root)
    suite.check(
        "the daemon's data root is uid 1000's, with the mode dockerd gave it (710)",
        owner.ok and owner.text.strip() == "1000 710",
        owner.text,
    )

    # The prune runs under the image's entrypoint, which keeps the first
    # process: rootlesskit, as without it.
    processes = kubectl("exec", DOCKER_POD, "-c", "docker", "--", "ps", "-o", "pid,args")
    lines = [line.strip() for line in processes.text.splitlines()]
    suite.check(
        "the hourly clean-up waits beside the daemon, whose rootlesskit is still the first process",
        any(line.startswith("1 rootlesskit") for line in lines) and any("sleep 3600" in line for line in lines),
        processes.text,
    )

    kubectl("delete", "profile", DOCKER_PROFILE, "--wait=false")


def check_suspend_and_delete(suite: Suite, kubectl: Kubectl, api: AdminApi) -> None:
    suite.section("suspend and delete")

    api.call("PATCH", "/api/profiles/team-b", {"suspended": True})
    scaled_down = harness.wait_until(lambda: kubectl.field("sts/team-b-vscode", "{.spec.replicas}") == "0", 60, 2)
    suite.check("suspend scales the VS Code container to 0", scaled_down)

    api.call("DELETE", "/api/profiles/team-b")
    gone = harness.wait_until(lambda: not kubectl.exists("sts/team-b-vscode"), timeout=120, interval=2)
    suite.check("delete removes team-b and everything it owned", gone)

    suite.note(kubectl("get", "profiles").text)


def node_dev(node: str) -> set[str]:
    """
    The kind node's /dev, one level: each entry's type and name, as find
    prints them ("c /dev/null", "d /dev/pts").
    """
    listed = harness.run(
        ["docker", "exec", node, "find", "/dev", "-mindepth", "1", "-maxdepth", "1", "-printf", "%y %p\n"]
    )
    return set(listed.text.split("\n")) - {""} if listed.ok else set()


def check_kvm_plugin(suite: Suite, kubectl: Kubectl) -> None:
    """
    The chart's KVM device plugin on the kind node, as the chart runs it.
    kind has no KVM to give (and kvm.group is one no node has): both
    containers run, the plugin registers with the real kubelet and
    advertises nothing, the probe's /dev is read-only, its /dev/shm (and
    /dev/mqueue, /dev/pts) hidden under empty read-only folders, and the
    node's /dev is left exactly as it was.
    """
    suite.section("the KVM device plugin on the node")

    node = f"{CLUSTER}-control-plane"
    before = node_dev(node)
    suite.require("the node's /dev can be listed", bool(before))

    upgraded = kubectl.helm(
        "upgrade",
        "hc",
        ROOT / "helm" / "hardcode",
        "-n",
        NAMESPACE,
        "--reuse-values",
        "--set",
        "kvm.devicePlugin.enabled=true",
        "--set",
        f"kvm.group={KVM_GROUP}",
        "--set",
        f"kvm.devicePlugin.image={PLUGIN_IMAGE}",
    )
    suite.require("the chart takes kvm.devicePlugin.enabled", upgraded.ok, upgraded.text)

    selector = "app.kubernetes.io/component=kvm-plugin"

    def states() -> dict:
        """
        Each of the plugin pod's containers, by name: "running", or what
        it waits on or ended with (CreateContainerError: ...).
        """
        listed = kubectl("get", "pods", "-l", selector, "-o", "json")
        pods = json.loads(listed.text)["items"] if listed.ok else []
        found = {}
        for pod in pods:
            for status in pod.get("status", {}).get("containerStatuses", []):
                state = status.get("state", {})
                if "running" in state:
                    found[status["name"]] = "running"
                else:
                    detail = state.get("waiting") or state.get("terminated") or {}
                    found[status["name"]] = f"{detail.get('reason', 'unknown')}: {detail.get('message', '')}".strip()
        return found

    running = harness.wait_until(lambda: states() == {"plugin": "running", "probe": "running"}, 180, 3)
    if not running:
        suite.abort(
            f"the plugin's pod isn't running both containers: {states() or 'no pod'}",
            kubectl("describe", "pods", "-l", selector).tail(40),
        )
    suite.check("both of the plugin's containers run (the plugin, and the probe with the node's /dev)", True)

    def plugin_log() -> str:
        return kubectl("logs", "-l", selector, "-c", "plugin", "--tail=100").text

    said = harness.wait_until(
        lambda: "registered with the kubelet as" in plugin_log() and "advertising none:" in plugin_log(), 60, 2
    )
    suite.check(
        "the plugin registers with the kubelet, and advertises nothing: the node has no /dev/kvm it may give",
        said,
        f"the plugin's log, which should say 'registered with the kubelet as' and 'advertising none:':\n{plugin_log()}",
    )

    pod = kubectl("get", "pods", "-l", selector, "-o", "jsonpath={.items[0].metadata.name}").text.strip()
    report = kubectl("exec", pod, "-c", "probe", "--", "cat", "/run/hardcode-kvm/node.json")
    facts = json.loads(report.text) if report.ok and report.text.strip().startswith("{") else {}
    suite.check(
        f"the probe reports no /dev/kvm the plugin may use (none, or not group {KVM_GROUP}'s)",
        bool(facts) and (facts.get("exists") is False or facts.get("gid") != KVM_GROUP),
        f"the probe's report: {report.text}",
    )

    def allocatable() -> Optional[str]:
        return json.loads(kubectl.field("nodes", "{.items[0].status.allocatable}", namespace=NAMESPACE) or "{}").get(
            KVM_RESOURCE
        )

    # The kubelet reports an empty list as a capacity of 0, on its next
    # status update.
    settled = harness.wait_until(lambda: allocatable() in (None, "0"), 60, 5)
    suite.check(
        f"the node's allocatable {KVM_RESOURCE} is 0, or not there at all",
        settled,
        f"allocatable {KVM_RESOURCE}: {allocatable()!r}",
    )

    # As the probe's user: each of these must be empty, and refuse a write.
    for path in ("/host/dev/shm", "/host/dev/mqueue", "/host/dev/pts"):
        listed = kubectl("exec", pod, "-c", "probe", "--", "ls", "-A", path)
        touched = kubectl("exec", pod, "-c", "probe", "--", "touch", f"{path}/hardcode-e2e")
        suite.check(
            f"in the probe, {path} is an empty folder it can't write",
            listed.ok and listed.text.strip() == "" and not touched.ok,
            f"ls -A {path}: exit {listed.code}, {listed.text.strip()!r}; touch: exit {touched.code}, "
            f"{touched.text.strip()!r} (it should fail)",
        )

    touched = kubectl("exec", pod, "-c", "probe", "--", "touch", "/host/dev/hardcode-e2e")
    suite.check(
        "in the probe, the node's /dev itself refuses a write",
        not touched.ok,
        f"touch /host/dev/hardcode-e2e: exit {touched.code}, {touched.text.strip()!r} (it should fail)",
    )

    recursive = kubectl.field(
        f"pod/{pod}", '{.status.containerStatuses[?(@.name=="probe")].volumeMounts[?(@.name=="dev")].recursiveReadOnly}'
    )
    suite.note(f"the probe's /dev is recursively read-only on this node: {recursive or 'not reported'}")

    after = node_dev(node)
    suite.check(
        "the node's /dev is as it was: nothing made, nothing gone",
        after == before,
        f"made: {sorted(after - before)}\ngone: {sorted(before - after)}",
    )


def check_vm_profile(suite: Suite, kubectl: Kubectl) -> None:
    """
    A profile with a VM, with the device plugin on and no KVM on the node:
    the operator makes its disk (<profile>-vm-disk, the Profile's), its pod
    can't be scheduled, and its status says that no node offers KVM, in
    words; deleting the profile takes the disk.
    """
    suite.section("a profile with a VM, where no node offers KVM")

    # The operator learns of the plugin from its environment, which the
    # upgrade changed: the admin's pod is new.
    rolled_out = kubectl.rolled_out("hc-hardcode-admin")
    suite.require("the admin runs with the chart's KVM settings", rolled_out.ok, rolled_out.text)

    name = "e2e-vm"
    profile = {
        "apiVersion": "hardcode-app.github.io/v1alpha1",
        "kind": "Profile",
        "metadata": {"name": name},
        "spec": {"vm": {"enabled": True, "size": "2Gi"}},
    }
    applied = kubectl("apply", "-f", "-", input=json.dumps(profile))
    suite.require(f"the profile {name} is created", applied.ok, applied.text)

    disk = f"pvc/{name}-vm-disk"
    made = harness.wait_until(lambda: kubectl.exists(disk), 120, 3)
    owner = kubectl.field(disk, "{.metadata.ownerReferences[0].kind}/{.metadata.ownerReferences[0].name}")
    suite.check(
        f"its disk, {name}-vm-disk, is made, and is the Profile's",
        made and owner == f"Profile/{name}",
        f"exists: {made}, owner: {owner!r}\n{kubectl('get', 'pvc').text}",
    )

    def message() -> str:
        return kubectl.field(f"profile/{name}", "{.status.message}")

    said = harness.wait_until(lambda: "no node offers KVM" in message(), 180, 5)
    phase = kubectl.field(f"pod/{name}-vscode-0", "{.status.phase}")
    suite.check(
        "its pod waits, and its status says, in words, that no node offers KVM",
        said and phase == "Pending",
        f"pod phase: {phase!r}\nstatus: {message()!r}\n{kubectl('describe', 'pod', f'{name}-vscode-0').tail(15)}",
    )

    kubectl("delete", "profile", name, "--wait=true", timeout=180)
    gone = harness.wait_until(lambda: not kubectl.exists(disk), 120, 3)
    suite.check("deleting the profile takes its disk", gone, kubectl("get", "pvc").text)


def run_checks(suite: Suite) -> None:
    with Docker() as docker, kind_cluster(suite) as kubectl:
        load_images(suite, docker)
        install_chart(suite, kubectl)

        api = AdminApi()
        with port_forward(kubectl):
            sign_in(suite, kubectl, api)
            check_reconciled(suite, kubectl)
            check_profiles_through_api(suite, kubectl, api)
            check_forwards(suite, kubectl, api)
            check_members(suite, kubectl, api)
            check_policies_enforced(suite, kubectl)
            check_docker_sidecar(suite, kubectl)
            check_suspend_and_delete(suite, kubectl, api)

        check_kvm_plugin(suite, kubectl)
        check_vm_profile(suite, kubectl)


if __name__ == "__main__":
    harness.main("e2e_kind", run_checks)
