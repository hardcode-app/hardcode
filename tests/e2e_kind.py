#!/usr/bin/env python3
"""
End to end on a local kind cluster.

Installs the chart with the admin image built from this checkout, signs in
through the API (password and TOTP), creates profiles through it and checks
that the operator builds them, and that a member sees only their own and
asks for an entry an admin then approves; that a forward gets its Service,
its Ingress at the host the chart makes and its port in the VS Code pod's
NetworkPolicy, and goes with them, and that the API server takes the CRD's
forwards as its schema says; that a setup script reaches its ConfigMap and
the VS Code container's mount, and the API server holds it to the CRD's
length. The VS Code image isn't loaded (it is 12 GB),
so vscode pods stay Pending, but squid and CoreDNS come up for real, and a
small probe pod in a VS Code container's network position checks that the
NetworkPolicies are enforced (kind's own network plugin enforces them). A
profile with the probe's image in the VS Code image's place runs its Docker
sidecar for real, on volumes the cluster's StorageClass provisions.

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

CRD = ROOT / "helm" / "hardcode" / "crds" / "profiles.hardcode-app.github.io.yaml"

ADMIN_IMAGE = "hardcode-admin:e2e"
SQUID_IMAGE = os.environ.get("SQUID_IMAGE", "hardcode-squid:test")
PROBE_IMAGE = "hardcode-probe:test"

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
    "configmap/e2e-coredns",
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
    Build the admin and squid images from the checkout, and the probe,
    and load them into the cluster's node.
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

    for image in (ADMIN_IMAGE, SQUID_IMAGE, PROBE_IMAGE):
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


def check_members(suite: Suite, kubectl: Kubectl, api: AdminApi) -> AdminApi:
    """
    A member, given team-b: they see it and nothing else, and an entry they
    ask for waits in the requests Secret until the admin approves it. The
    member's client, signed in, for the checks after.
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

    return member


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


def check_env_from(suite: Suite, kubectl: Kubectl, api: AdminApi, member: AdminApi) -> None:
    """
    Secrets for team-b's VS Code container's environment (spec.envFrom),
    given through the API: one labelled for team-b reaches the VS Code
    container, and no other; one without the label leaves the
    StatefulSet as it was, and the status says why. The operator reads
    each Secret's metadata alone, as PartialObjectMetadata, which only a
    real API server can show it does. Its *member*, signed in, can't set
    them.
    """
    suite.section("Secrets for the VS Code container's environment")

    label = "hardcode-app.github.io/profile"
    created = [
        kubectl("create", "secret", "generic", "team-b-dev", "--from-literal=E2E_SECRET=from-the-secret"),
        kubectl("label", "secret", "team-b-dev", f"{label}=team-b"),
        kubectl("create", "secret", "generic", "e2e-unlabelled", "--from-literal=E2E_SECRET=nobodys"),
    ]
    suite.require("the Secrets are made", all(output.ok for output in created), created[-1].text)

    def secrets_of(container: str) -> str:
        path = f'{{.spec.template.spec.containers[?(@.name=="{container}")].envFrom[*].secretRef.name}}'
        return kubectl.field("sts/team-b-vscode", path)

    reply = api.call("PATCH", "/api/profiles/team-b", {"envFrom": [{"secret": "team-b-dev"}]})
    suite.check("an admin gives team-b its Secret", "error" not in reply, str(reply))
    suite.check(
        "...and the operator gives it to the VS Code container",
        harness.wait_until(lambda: secrets_of("vscode") == "team-b-dev", 60, 2),
        kubectl("get", "profile", "team-b", "-o", "jsonpath={.status.message}").text,
    )
    suite.check("...and not to the Docker sidecar", secrets_of("docker") == "", secrets_of("docker"))

    template = kubectl.field("sts/team-b-vscode", "{.spec.template}")
    reply = api.call("PATCH", "/api/profiles/team-b", {"envFrom": [{"secret": "e2e-unlabelled"}]})
    suite.check("an admin names a Secret that isn't labelled for team-b", "error" not in reply, str(reply))

    def refused() -> bool:
        message = kubectl.field("profile/team-b", "{.status.message}")
        return f"the Secret e2e-unlabelled isn't labelled {label}: team-b" in message

    suite.check(
        "...which the status says, by its name",
        harness.wait_until(refused, 60, 2),
        kubectl.field("profile/team-b", "{.status.message}"),
    )
    suite.check(
        "...and the VS Code StatefulSet is left as it was",
        kubectl.field("sts/team-b-vscode", "{.spec.template}") == template,
    )

    reply = member.call("PATCH", "/api/profiles/team-b", {"envFrom": []})
    suite.check("a member can't change them", "only an admin can change envFrom" in str(reply), str(reply))

    reply = api.call("PATCH", "/api/profiles/team-b", {"envFrom": []})
    suite.check(
        "taken away, the VS Code container has none",
        harness.wait_until(lambda: secrets_of("vscode") == "", 60, 2),
        str(reply),
    )


def check_setup(suite: Suite, kubectl: Kubectl, api: AdminApi, member: AdminApi) -> None:
    """
    A setup script for team-b's VS Code container (spec.setup), given
    through the API: the operator puts it in a ConfigMap of team-b's,
    which only the VS Code container mounts, and takes both away with it;
    its *member*, signed in, can't set it. The API server holds a Profile's
    script to the CRD's maxLength in characters, as the chart counts them.
    """
    suite.section("a setup script for the VS Code container")

    script = "if ! command -v e2e-tool >/dev/null; then\n  echo installing\nfi\n"

    def mounts_of(container: str) -> str:
        path = f'{{.spec.template.spec.containers[?(@.name=="{container}")].volumeMounts[*].name}}'
        return kubectl.field("sts/team-b-vscode", path)

    reply = api.call("PATCH", "/api/profiles/team-b", {"setup": script})
    suite.check("an admin gives team-b a setup script", "error" not in reply, str(reply))
    suite.check(
        "...which the operator puts in a ConfigMap of team-b's",
        harness.wait_until(lambda: kubectl.exists("configmap/team-b-setup"), 60, 2),
        kubectl.field("profile/team-b", "{.status.message}"),
    )
    suite.check(
        "...as it was given",
        kubectl.field("configmap/team-b-setup", "{.data.setup\\.sh}") == script.strip(),
        kubectl("get", "configmap", "team-b-setup", "-o", "yaml").text,
    )
    suite.check(
        "...and the VS Code container mounts, and not the Docker sidecar",
        harness.wait_until(lambda: "setup-script" in mounts_of("vscode").split(), 60, 2)
        and "setup-script" not in mounts_of("docker").split(),
        f"{mounts_of('vscode')} / {mounts_of('docker')}",
    )

    reply = member.call("PATCH", "/api/profiles/team-b", {"setup": None})
    suite.check("a member can't change it", "only an admin can change setup" in str(reply), str(reply))

    # What the CRD's schema forbids, refused by the API server itself; a
    # dry run, which stores nothing. PyYAML comes from the build image.
    import yaml

    crd = yaml.safe_load(CRD.read_text(encoding="utf-8"))
    spec = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]
    longest = spec["properties"]["setup"]["maxLength"]
    for case, setup, ok in (
        ("the longest script the CRD takes, of characters of two bytes each", "é" * longest, True),
        ("one character longer", "#" * (longest + 1), False),
    ):
        profile = {
            "apiVersion": "hardcode-app.github.io/v1alpha1",
            "kind": "Profile",
            "metadata": {"name": "e2e-setup"},
            "spec": {"setup": setup},
        }
        created = kubectl("create", "--dry-run=server", "-f", "-", input=json.dumps(profile))
        if ok:
            suite.check(f"the API server takes {case}", created.ok, created.text[-300:])
        else:
            suite.check(
                f"the API server refuses {case}",
                not created.ok and "spec.setup" in created.text,
                created.text[-300:],
            )

    reply = api.call("PATCH", "/api/profiles/team-b", {"setup": None})
    suite.check(
        "taken away, its ConfigMap goes, and the mount with it",
        harness.wait_until(lambda: not kubectl.exists("configmap/team-b-setup"), 60, 2)
        and "setup-script" not in mounts_of("vscode").split(),
        str(reply),
    )


def check_suspend_and_delete(suite: Suite, kubectl: Kubectl, api: AdminApi) -> None:
    suite.section("suspend and delete")

    api.call("PATCH", "/api/profiles/team-b", {"suspended": True})
    scaled_down = harness.wait_until(lambda: kubectl.field("sts/team-b-vscode", "{.spec.replicas}") == "0", 60, 2)
    suite.check("suspend scales the VS Code container to 0", scaled_down)

    api.call("DELETE", "/api/profiles/team-b")
    gone = harness.wait_until(lambda: not kubectl.exists("sts/team-b-vscode"), timeout=120, interval=2)
    suite.check("delete removes team-b and everything it owned", gone)

    suite.note(kubectl("get", "profiles").text)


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
            member = check_members(suite, kubectl, api)
            check_policies_enforced(suite, kubectl)
            check_docker_sidecar(suite, kubectl)
            check_env_from(suite, kubectl, api, member)
            check_setup(suite, kubectl, api, member)
            check_suspend_and_delete(suite, kubectl, api)


if __name__ == "__main__":
    harness.main("e2e_kind", run_checks)
