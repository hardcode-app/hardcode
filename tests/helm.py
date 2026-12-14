#!/usr/bin/env python3
"""
The Helm chart: lint it, render it, and check the objects it renders.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

import harness
from harness import ROOT, Suite

CHART = ROOT / "helm" / "hardcode"
BUNDLED_ALLOWLIST = CHART / "files" / "allowlist.txt"
CRD = CHART / "crds" / "profiles.hardcode-app.github.io.yaml"
BOOTSTRAP_ADMIN = ["--set", "admin.email=a@b.co", "--set", "admin.password=secretsecret"]

# The languages team-a is declared with.
TEAM_A_LANGUAGES = ["python", "go"]

# The labels the admin's Deployment and Service find its pod by, in the
# release "hc".
ADMIN_SELECTOR = {
    "app.kubernetes.io/name": "hardcode",
    "app.kubernetes.io/instance": "hc",
    "app.kubernetes.io/component": "admin",
}

# The profileDefaults keys of the containers' resources: the VS Code
# container's, the Docker sidecar's, the VM sidecar's, squid's, CoreDNS's,
# and the init containers' (render-allowlist, chown-volumes, seed-home).
RESOURCE_KEYS = [
    "resources",
    "dockerResources",
    "vmResources",
    "squidResources",
    "corednsResources",
    "renderAllowlistResources",
    "chownVolumesResources",
    "seedHomeResources",
]

# Every object the chart renders with a bootstrap admin, an Ingress for the
# admin, and two profiles. What a profile turns into (its ConfigMaps,
# Services, pods, ...) is the operator's to create, not the chart's:
# admin/tests and tests/e2e_kind.py check those.
EXPECTED_OBJECTS = [
    "CustomResourceDefinition/profiles.hardcode-app.github.io",
    "Deployment/hc-hardcode-admin",
    "Ingress/hc-hardcode-admin",
    "NetworkPolicy/hc-hardcode-sandbox-default-deny",
    "Profile/default",
    "Profile/team-a",
    "Role/hc-hardcode-admin",
    "RoleBinding/hc-hardcode-admin",
    "Secret/hc-hardcode-admin-bootstrap",
    "Service/hc-hardcode-admin",
    "ServiceAccount/hc-hardcode-admin",
]


def check_lint(suite: Suite) -> None:
    lint = harness.run(["helm", "lint", CHART, *BOOTSTRAP_ADMIN])
    suite.check("lint", "0 chart(s) failed" in lint.text, lint.text)

    # A bootstrap admin needs both halves: an email without a password is an
    # account nobody can sign in to.
    lint = harness.run(["helm", "lint", CHART, "--set", "admin.email=a@b.co"])
    suite.check("email without password is refused", "admin.password is required" in lint.text, lint.text)

    lint = harness.run(["helm", "lint", CHART])
    suite.check("lint without a bootstrap admin", "0 chart(s) failed" in lint.text, lint.text)


def render() -> harness.Output:
    """
    The chart rendered with a bit of everything switched on.
    """
    settings = [
        "admin.email=a@b.co",
        "admin.password=secretsecret",
        "admin.ingress.enabled=true",
        "profiles[0].name=default",
        "profiles[1].name=team-a",
        "profiles[1].vscodeHost=a.example.com",
        "profiles[1].suspended=true",
        f"profiles[1].languages={{{','.join(TEAM_A_LANGUAGES)}}}",
        "profiles[1].extensions={eamodio.gitlens}",
        "profiles[1].packages={jq,postgresql-client}",
        "profiles[1].owner=member@example.com",
    ]
    allowlist = ROOT / "template" / "allowlist.txt"

    command = ["helm", "template", "hc", CHART, "--namespace", "sandbox", "--include-crds"]
    for setting in settings:
        command += ["--set", setting]
    command += ["--set-file", f"profiles[0].allowlist={allowlist}"]

    return harness.run(command)


def profiles_rendered(*settings: str, options: tuple[str, ...] = ()) -> tuple[harness.Output, list[dict]]:
    """
    The Profile objects the chart renders with *settings* (``--set``
    values), and helm's *options* besides (``--set-json``, ``-f``, ...):
    the output, and the documents (none when it failed).
    """
    import yaml

    command = ["helm", "template", "hc", CHART, "--namespace", "sandbox", "--show-only", "templates/profiles.yaml"]
    for setting in settings:
        command += ["--set", setting]
    command += options

    rendered = harness.run(command)
    documents = [document for document in yaml.safe_load_all(rendered.text) if document] if rendered.ok else []

    return rendered, documents


def render_profiles(suite: Suite, *settings: str) -> list[dict]:
    """
    Just the Profile objects the chart renders with *settings* (``--set``
    values), which must render.
    """
    rendered, documents = profiles_rendered(*settings)
    suite.require(f"profiles render with {' '.join(settings)}", rendered.ok, rendered.text)

    return documents


def check_profile_allowlists(suite: Suite, team_a: dict) -> None:
    """
    A chart profile carries its own allowlist as it is, whatever its
    languages: the entries HardCode provides to them are the operator's to
    add, so the chart has nothing to cut or add.
    """
    bundled = BUNDLED_ALLOWLIST.read_text(encoding="utf-8")

    suite.check(
        "a profile with languages of its own gets the bundled allowlist as it is",
        team_a["allowlist"] == bundled and team_a["languages"] == TEAM_A_LANGUAGES,
        team_a["allowlist"],
    )

    # The chart's default languages, for a profile without its own.
    profiles = render_profiles(suite, "profileDefaults.languages={rust,perl}", "profiles[0].name=inherits")
    spec = profiles[0]["spec"]
    suite.check(
        "the chart's default languages don't pin a profile's, nor change its allowlist",
        spec["allowlist"] == bundled and "languages" not in spec,
        spec["allowlist"],
    )

    spec = render_profiles(suite, "profiles[0].name=everything")[0]["spec"]
    suite.check(
        "without languages, the bundled allowlist as it is",
        spec["allowlist"] == bundled and "languages" not in spec and "extensions" not in spec,
        spec["allowlist"],
    )


def check_rendered_objects(suite: Suite, documents: list[dict]) -> None:
    def first(kind: str) -> dict:
        return next(document for document in documents if document["kind"] == kind)

    kinds = sorted(f"{document['kind']}/{document['metadata']['name']}" for document in documents)
    suite.check("the expected objects are rendered", kinds == EXPECTED_OBJECTS, "\n".join(kinds))

    profiles = {document["metadata"]["name"]: document for document in documents if document["kind"] == "Profile"}
    suite.check(
        "a profile carries the allowlist it was given, as it is",
        profiles["default"]["spec"]["allowlist"] == (ROOT / "template" / "allowlist.txt").read_text(encoding="utf-8"),
    )
    team_a = profiles["team-a"]["spec"]
    suite.check(
        "a profile carries its other settings",
        team_a.get("suspended") is True
        and team_a.get("vscodeHost") == "a.example.com"
        and team_a.get("extensions") == ["eamodio.gitlens"]
        and team_a.get("packages") == ["jq", "postgresql-client"]
        and team_a.get("owner") == "member@example.com",
        json.dumps(team_a, indent=2),
    )
    check_profile_allowlists(suite, team_a)

    # The operator reads the bootstrap admin from the Secret, and the
    # defaults for every profile from one JSON value.
    container = first("Deployment")["spec"]["template"]["spec"]["containers"][0]
    environment = {variable["name"]: variable for variable in container["env"]}
    suite.check(
        "the admin's bootstrap account comes from the Secret",
        environment["ADMIN_EMAIL"]["valueFrom"]["secretKeyRef"]["name"] == "hc-hardcode-admin-bootstrap",
    )

    suite.check(
        "the links in the admins' emails go to the admin's Ingress",
        environment["ADMIN_URL"]["value"] == "http://hardcode-admin.example.com",
        json.dumps(environment["ADMIN_URL"]),
    )
    suite.check("no emails without an SMTP server", "SMTP_HOST" not in environment, str(sorted(environment)))

    defaults = json.loads(environment["PROFILE_DEFAULTS_JSON"]["value"])
    suite.check(
        "profile defaults: network policies on, a privileged Docker daemon",
        defaults["networkPolicy"]["enabled"] is True and defaults["docker"]["privileged"] is True,
        json.dumps(defaults, indent=2),
    )
    suite.check(
        "profile defaults: memory limits on the VS Code container and the Docker daemon",
        defaults["resources"]["limits"]["memory"] == "8Gi" and defaults["dockerResources"]["limits"]["memory"] == "4Gi",
        json.dumps(defaults, indent=2),
    )
    suite.check(
        "profile defaults: no default languages, which means all of them",
        defaults["languages"] == [],
        json.dumps(defaults, indent=2),
    )

    rules = first("Role")["rules"]
    groups = {group for rule in rules for group in rule["apiGroups"]}
    suite.check(
        "the Role covers exactly the API groups the operator uses",
        groups == {"hardcode-app.github.io", "", "apps", "networking.k8s.io"},
        str(groups),
    )
    claims = next(rule for rule in rules if "persistentvolumeclaims" in rule["resources"])
    suite.check(
        "the operator may read, resize and make claims (a VM's disk), nothing more",
        set(claims["verbs"]) == {"get", "list", "watch", "create", "patch"},
        str(claims),
    )

    # The admin reads the proxies' logs (blocked traffic) and the VS Code
    # containers' (how far their extensions have got).
    pod_logs = [rule for rule in rules if "pods/log" in rule["resources"]]
    suite.check(
        "the admin may read pods' logs, nothing more",
        [rule["verbs"] for rule in pod_logs] == [["get"]],
        str(pod_logs),
    )

    crd = first("CustomResourceDefinition")
    suite.check("Profile has a status subresource", crd["spec"]["versions"][0]["subresources"] == {"status": {}})

    # Everything the operator creates is shut off by default; the profile's
    # own policies then open exactly what each component needs.
    deny = first("NetworkPolicy")["spec"]
    suite.check(
        "the namespace default-deny selects everything the operator manages",
        deny
        == {
            "podSelector": {"matchLabels": {"app.kubernetes.io/managed-by": "hardcode-operator"}},
            "policyTypes": ["Ingress", "Egress"],
        },
        json.dumps(deny, indent=2),
    )


def render_admin(*settings: str, options: tuple[str, ...] = ()) -> tuple[harness.Output, list[dict]]:
    """
    The admin's Deployment and Secrets the chart renders with *settings*
    (``--set`` values), and helm's *options* besides (``--set-json``, ...):
    the output, and the documents.
    """
    import yaml

    command = ["helm", "template", "hc", CHART, "--namespace", "sandbox", "--show-only", "templates/operator.yaml"]
    for setting in settings:
        command += ["--set", setting]
    command += options

    rendered = harness.run(command)
    documents = [document for document in yaml.safe_load_all(rendered.text) if document] if rendered.ok else []

    return rendered, documents


def check_admin_email(suite: Suite) -> None:
    """
    The SMTP server the admins' emails go out through: its settings in the
    admin's environment, its login from a Secret, and the portal's address
    for the links.
    """
    rendered, documents = render_admin(
        "admin.url=https://admin.example.com",
        "admin.smtp.host=smtp.example.com",
        "admin.smtp.from=hardcode@example.com",
        "admin.smtp.username=hardcode",
        "admin.smtp.password=smtp-secret",
    )
    suite.require("the admin renders with an SMTP server", rendered.ok, rendered.text)

    deployment = next(document for document in documents if document["kind"] == "Deployment")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    environment = {variable["name"]: variable for variable in container["env"]}

    values = {name: environment[name].get("value") for name in ("SMTP_HOST", "SMTP_PORT", "SMTP_TLS", "SMTP_FROM")}
    suite.check(
        "the server's settings are in the admin's environment",
        values
        == {
            "SMTP_HOST": "smtp.example.com",
            "SMTP_PORT": "",
            "SMTP_TLS": "starttls",
            "SMTP_FROM": "hardcode@example.com",
        },
        json.dumps(values),
    )
    suite.check(
        "the portal's address is the one given",
        environment["ADMIN_URL"]["value"] == "https://admin.example.com",
    )

    secrets = {document["metadata"]["name"]: document for document in documents if document["kind"] == "Secret"}
    login = environment["SMTP_PASSWORD"]["valueFrom"]["secretKeyRef"]
    suite.check(
        "the login comes from a Secret of its own, never the environment's values",
        login == {"name": "hc-hardcode-admin-smtp", "key": "password"}
        and secrets["hc-hardcode-admin-smtp"]["stringData"] == {"username": "hardcode", "password": "smtp-secret"},
        json.dumps(login),
    )

    rendered, documents = render_admin(
        "admin.smtp.host=smtp.example.com",
        "admin.smtp.from=hardcode@example.com",
        "admin.smtp.existingSecret=our-smtp",
    )
    names = [document["metadata"]["name"] for document in documents if document["kind"] == "Secret"]
    deployment = next(document for document in documents if document["kind"] == "Deployment")
    environment = {
        variable["name"]: variable for variable in deployment["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    suite.check(
        "an existing Secret's login is used, and no Secret is made",
        environment["SMTP_USERNAME"]["valueFrom"]["secretKeyRef"]["name"] == "our-smtp" and names == [],
        str(names),
    )
    suite.check("without an Ingress or an address, the emails have no link", environment["ADMIN_URL"]["value"] == "")

    rendered, _ = render_admin("admin.smtp.host=smtp.example.com")
    suite.check(
        "a server without a sender is refused",
        not rendered.ok and "admin.smtp.from is required" in rendered.text,
        rendered.text,
    )

    rendered, _ = render_admin(
        "admin.smtp.host=smtp.example.com",
        "admin.smtp.from=hardcode@example.com",
        "admin.smtp.username=hardcode",
    )
    suite.check(
        "a login without a password is refused",
        not rendered.ok and "admin.smtp.password is required" in rendered.text,
        rendered.text,
    )

    # What the admin would refuse as it starts, operator and all, is refused
    # at helm's time instead.
    rendered, _ = render_admin(
        "admin.smtp.host=smtp.example.com",
        "admin.smtp.from=hardcode@example.com",
        "admin.smtp.tls=ssl",
    )
    suite.check(
        "a protection that isn't one is refused",
        not rendered.ok and "admin.smtp.tls is starttls, tls or none" in rendered.text,
        rendered.text,
    )

    rendered, _ = render_admin("admin.url=admin.example.com")
    suite.check(
        "an address without its scheme is refused",
        not rendered.ok and "admin.url is the admin UI's address" in rendered.text,
        rendered.text,
    )


def admin_container(documents: list[dict]) -> dict:
    """
    The admin's container in the rendered *documents*.
    """
    deployment = next(document for document in documents if document["kind"] == "Deployment")

    return deployment["spec"]["template"]["spec"]["containers"][0]


def profile_defaults(documents: list[dict]) -> dict:
    """
    The defaults the operator is given for every profile, from the admin's
    environment in the rendered *documents*.
    """
    environment = {variable["name"]: variable for variable in admin_container(documents)["env"]}

    return json.loads(environment["PROFILE_DEFAULTS_JSON"]["value"])


def resource_keys(defaults: dict) -> list[str]:
    """
    The resources blocks among the profile *defaults*: every key named
    for resources but the switch.
    """
    blocks = [key for key in defaults if key == "resources" or key.endswith("Resources")]

    return sorted(key for key in blocks if key != "builtInResources")


def check_resources(suite: Suite) -> None:
    """
    The containers' resources as the chart hands them to the operator: its
    own on by default; switched off, with the blocks values.yaml sets given
    as null, nothing of the kind at all; each container's block as given;
    and the admin's own container without any.
    """
    rendered, documents = render_admin()
    suite.require("the admin renders", rendered.ok, rendered.text)

    defaults = profile_defaults(documents)
    suite.check(
        "by default, the operator's own resources, and only the VS Code container's and the sidecar's set",
        defaults["builtInResources"] is True and resource_keys(defaults) == ["dockerResources", "resources"],
        json.dumps(defaults, indent=2),
    )
    suite.check(
        "the admin's own container is capped by default",
        admin_container(documents)["resources"]["limits"]["memory"] == "256Mi",
        json.dumps(admin_container(documents).get("resources")),
    )

    rendered, documents = render_admin(
        "profileDefaults.builtInResources=false",
        "profileDefaults.resources=null",
        "profileDefaults.dockerResources=null",
        "admin.resources=null",
    )
    suite.require("the admin renders without resources", rendered.ok, rendered.text)

    defaults = profile_defaults(documents)
    suite.check(
        "switched off and cleared, the operator gets no resources at all",
        defaults["builtInResources"] is False and resource_keys(defaults) == [],
        json.dumps(defaults, indent=2),
    )
    suite.check(
        "admin.resources: null leaves the admin's requests and limits out",
        "resources" not in admin_container(documents),
        json.dumps(admin_container(documents).get("resources")),
    )

    # Helm merges an empty block with the chart's defaults: {} clears
    # nothing, which is why the documentation says null.
    rendered, documents = render_admin(options=("--set-json", "admin.resources={}"))
    suite.check(
        "admin.resources: {} keeps the defaults (Helm merges it), so null is the way to none",
        rendered.ok and admin_container(documents)["resources"]["limits"]["memory"] == "256Mi",
        rendered.text,
    )

    # A block for every container, CPU and memory, requests and limits,
    # each value different.
    blocks = {}
    for number, key in enumerate(RESOURCE_KEYS, start=1):
        blocks[key] = {
            "requests": {"cpu": f"{number}01m", "memory": f"{number}02Mi"},
            "limits": {"cpu": f"{number}03m", "memory": f"{number}04Mi"},
        }

    options = ()
    for key, block in blocks.items():
        options += ("--set-json", f"profileDefaults.{key}={json.dumps(block)}")

    rendered, documents = render_admin("profileDefaults.builtInResources=false", options=options)
    suite.require("the admin renders with a block for every container", rendered.ok, rendered.text)

    defaults = profile_defaults(documents)
    given = {key: defaults.get(key) for key in RESOURCE_KEYS}
    suite.check("every container's block reaches the operator as given", given == blocks, json.dumps(given, indent=2))

    # Only a real false switches them off: the operator would take a
    # quoted "false" for on.
    rendered, _ = render_admin(options=("--set-string", "profileDefaults.builtInResources=false"))
    suite.check(
        "a builtInResources that isn't true or false is refused",
        not rendered.ok and "profileDefaults.builtInResources is true or false" in rendered.text,
        rendered.text,
    )


def admin_labels(documents: list[dict]) -> dict:
    """
    The admin pod's labels in the rendered *documents*: the ones its
    Deployment and its Service select it by, and the ones the pod itself
    carries.
    """
    deployment = next(document for document in documents if document["kind"] == "Deployment")
    service = next(document for document in documents if document["kind"] == "Service")

    return {
        "deployment": deployment["spec"]["selector"]["matchLabels"],
        "service": service["spec"]["selector"],
        "pod": deployment["spec"]["template"]["metadata"]["labels"],
    }


def check_pod_labels(suite: Suite) -> None:
    """
    The cluster's own labels on the admin's pod (admin.podLabels), for its
    NetworkPolicies: on the pod alone, never in the Deployment's selector
    (which can't change, so helm upgrade would fail) or the Service's; and
    never one of the selector's own, which would take the pod away from
    both.
    """
    rendered, documents = render_admin()
    suite.require("the admin renders", rendered.ok, rendered.text)

    default = admin_labels(documents)
    suite.check(
        "by default, the admin's pod carries the selector's labels and nothing else",
        default["pod"] == default["deployment"] == default["service"] == ADMIN_SELECTOR,
        json.dumps(default, indent=2),
    )

    rendered, documents = render_admin("admin.podLabels.app=hardcode-admin")
    suite.require("the admin renders with a label of the cluster's own", rendered.ok, rendered.text)

    labelled = admin_labels(documents)
    suite.check(
        "the cluster's own label is on the admin's pod",
        labelled["pod"] == {**ADMIN_SELECTOR, "app": "hardcode-admin"},
        json.dumps(labelled, indent=2),
    )
    suite.check(
        "the Deployment's and the Service's selectors are unchanged",
        labelled["deployment"] == default["deployment"] and labelled["service"] == default["service"],
        json.dumps(labelled, indent=2),
    )

    # A label's value is a string; --set makes 1 a number, which the API
    # server would refuse.
    rendered, documents = render_admin("admin.podLabels.tier=1")
    suite.check(
        "a number is given as a string, as a label's value is",
        rendered.ok and admin_labels(documents)["pod"].get("tier") == "1",
        rendered.text,
    )

    for key in ADMIN_SELECTOR:
        label = json.dumps({key: "other"})
        rendered, _ = render_admin(options=("--set-json", f"admin.podLabels={label}"))
        suite.check(
            f"a label the admin's pod is found by is refused: {key}",
            not rendered.ok and f"admin.podLabels can't set {key}" in rendered.text,
            rendered.text,
        )


def check_host_template(suite: Suite) -> None:
    """
    profileDefaults.vscodeHostTemplate: handed to the operator as it is,
    and refused at helm's time unless it names {name} once and makes a host
    name of a name.
    """

    def with_template(template: str) -> tuple[harness.Output, list[dict]]:
        """
        The admin rendered with *template*, given as a JSON string: --set
        would read a value starting with { as a list.
        """
        return render_admin(options=("--set-json", f"profileDefaults.vscodeHostTemplate={json.dumps(template)}"))

    rendered, documents = with_template("hardcode-{name}.example.com")
    suite.require("the admin renders with a host template", rendered.ok, rendered.text)
    suite.check(
        "the template reaches the operator as it is",
        profile_defaults(documents)["vscodeHostTemplate"] == "hardcode-{name}.example.com",
        json.dumps(profile_defaults(documents).get("vscodeHostTemplate")),
    )

    rendered, documents = render_admin()
    suite.check(
        "without one, no template",
        profile_defaults(documents)["vscodeHostTemplate"] == "",
        json.dumps(profile_defaults(documents).get("vscodeHostTemplate")),
    )

    refused = {
        "without {name}": "hardcode.example.com",
        "with {name} twice": "{name}.{name}.example.com",
    }
    for case, template in refused.items():
        rendered, _ = with_template(template)
        suite.check(
            f"a template {case} is refused",
            not rendered.ok and "vscodeHostTemplate names {name} exactly once" in rendered.text,
            rendered.text,
        )

    # Capitals, an underscore, a single part, a part over 63 characters.
    for template in (
        "Hardcode-{name}.example.com",
        "hc_{name}.example.com",
        "hardcode-{name}",
        "{name}" + "x" * 60 + ".a.b",
    ):
        rendered, _ = with_template(template)
        suite.check(
            f"a template that makes no host name is refused: {template}",
            not rendered.ok and "which isn't a host name" in rendered.text,
            rendered.text,
        )


def check_prune_hours(suite: Suite) -> None:
    """
    profileDefaults.docker.pruneHours: after how many hours every Docker
    sidecar cleans up unused images and build cache, 24 by default; 0,
    empty or null for never; a whole number handed to the operator, which
    reads it as the sidecars' setting; anything else refused at helm's
    time.
    """
    # The operator's own reading of what the chart hands it, imported here
    # because this file first runs outside the build image.
    sys.path[:0] = [str(ROOT / "cli"), str(ROOT / "admin")]
    from hardcode_admin import manifests

    def hours(documents: list[dict]) -> int:
        """
        The hours the operator takes from the rendered *documents*.
        """
        return manifests.prune_hours({}, profile_defaults(documents))

    rendered, documents = render_admin()
    suite.require("the admin renders", rendered.ok, rendered.text)
    defaults = profile_defaults(documents)
    suite.check(
        "by default, every sidecar cleans up after 24 hours",
        defaults["docker"]["pruneHours"] == 24 and hours(documents) == 24,
        json.dumps(defaults["docker"]),
    )

    # From --set, a number of hours is an int to Helm; from a values file
    # (or --set-json), a float.
    for option in ("--set", "--set-json"):
        rendered, documents = render_admin(options=(option, "profileDefaults.docker.pruneHours=48"))
        suite.require(f"the admin renders with 48 hours ({option})", rendered.ok, rendered.text)
        suite.check(
            f"48 hours ({option}) reach the operator as 48",
            profile_defaults(documents)["docker"]["pruneHours"] == 48 and hours(documents) == 48,
            json.dumps(profile_defaults(documents)["docker"]),
        )

    never = {
        "0": ("--set", "0"),
        "empty": ("--set", ""),
        "null": ("--set-json", "null"),
    }
    for case, (option, value) in never.items():
        rendered, documents = render_admin(options=(option, f"profileDefaults.docker.pruneHours={value}"))
        suite.check(
            f"{case} is never",
            rendered.ok and hours(documents) == 0,
            rendered.text,
        )

    refused = {
        "below nought": ("--set", "-1"),
        "over a year": ("--set", "8761"),
        "a fraction": ("--set-json", "1.5"),
        "a quoted number": ("--set-string", "24"),
        "a word": ("--set", "daily"),
        "true": ("--set", "true"),
    }
    for case, (option, value) in refused.items():
        rendered, _ = render_admin(options=(option, f"profileDefaults.docker.pruneHours={value}"))
        suite.check(
            f"{case} is refused",
            not rendered.ok and "profileDefaults.docker.pruneHours is a whole number of hours" in rendered.text,
            rendered.text,
        )


def check_forwards(suite: Suite) -> None:
    """
    The forwards: profileDefaults.forwardHostTemplate and .forwards handed
    to the operator as they are, and refused at helm's time unless the
    template names {forward} and {name} once each and makes a host name of
    them, and each forward has a name and a port a forward may have; a
    chart profile's own forwards on its Profile.
    """

    def with_json(key: str, value: object) -> tuple[harness.Output, list[dict]]:
        """
        The admin rendered with *value* at profileDefaults.*key*, given as
        JSON: --set would read a value starting with { as a list.
        """
        return render_admin(options=("--set-json", f"profileDefaults.{key}={json.dumps(value)}"))

    template = "{forward}-{name}.dev.example.com"
    forwards = [{"name": "app", "port": 3000}]

    rendered, documents = render_admin(
        options=(
            "--set-json",
            f"profileDefaults.forwardHostTemplate={json.dumps(template)}",
            "--set-json",
            f"profileDefaults.forwards={json.dumps(forwards)}",
        )
    )
    suite.require("the admin renders with forwards", rendered.ok, rendered.text)

    defaults = profile_defaults(documents)
    suite.check(
        "the template and the forwards reach the operator as they are",
        defaults["forwardHostTemplate"] == template and defaults["forwards"] == forwards,
        json.dumps(defaults, indent=2),
    )

    rendered, documents = render_admin()
    defaults = profile_defaults(documents)
    suite.check(
        "without them, no forwards are served",
        defaults["forwardHostTemplate"] == "" and defaults["forwards"] == [],
        json.dumps(defaults, indent=2),
    )

    for case, refused in {
        "without {forward}": "{name}.dev.example.com",
        "without {name}": "{forward}.dev.example.com",
        "with {forward} twice": "{forward}-{forward}-{name}.dev.example.com",
    }.items():
        rendered, _ = with_json("forwardHostTemplate", refused)
        suite.check(
            f"a forward template {case} is refused",
            not rendered.ok and "names {forward} and {name} exactly once each" in rendered.text,
            rendered.text,
        )

    rendered, _ = with_json("forwardHostTemplate", "{forward}-{name}")
    suite.check(
        "a forward template that makes no host name is refused",
        not rendered.ok and "which isn't a host name" in rendered.text,
        rendered.text,
    )

    for case, (refused, said) in {
        "VS Code's port": ([{"name": "app", "port": 8000}], "the VS Code pod's own"),
        "the Docker daemon's port": ([{"name": "app", "port": 2376}], "the VS Code pod's own"),
        "the VM's SSH port": ([{"name": "app", "port": 2222}], "2222 the VM's SSH"),
        "a name starting with a digit": ([{"name": "9lives", "port": 3000}], "isn't a forward's name"),
        "a port out of range": ([{"name": "app", "port": 70000}], "a number from 1 to 65535"),
        "a port that isn't a number": ([{"name": "app", "port": "http"}], "a number from 1 to 65535"),
        "a name twice": ([{"name": "app", "port": 3000}, {"name": "app", "port": 3001}], "names app twice"),
    }.items():
        rendered, _ = with_json("forwards", refused)
        suite.check(f"a forward with {case} is refused", not rendered.ok and said in rendered.text, rendered.text)

    # A chart profile's own forwards are on its Profile.
    profiles = render_profiles(
        suite,
        "profiles[0].name=team-a",
        "profiles[0].forwards[0].name=django",
        "profiles[0].forwards[0].port=9000",
    )
    suite.check(
        "a chart profile carries its own forwards",
        profiles[0]["spec"].get("forwards") == [{"name": "django", "port": 9000}],
        json.dumps(profiles[0]["spec"].get("forwards")),
    )


def check_ingress_from(suite: Suite) -> None:
    """
    profileDefaults.networkPolicy.ingressFrom: NetworkPolicy peers, handed
    to the operator as they are; anything else refused at helm's time.
    """

    def with_peers(peers: object) -> tuple[harness.Output, list[dict]]:
        return render_admin(options=("--set-json", f"profileDefaults.networkPolicy.ingressFrom={json.dumps(peers)}"))

    rendered, documents = render_admin()
    suite.check(
        "by default, the VS Code pods may be reached from anywhere, as before",
        profile_defaults(documents)["networkPolicy"]["ingressFrom"] == [],
        rendered.text[-2000:],
    )

    peers = [
        {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "ingress-nginx"}}},
        {"ipBlock": {"cidr": "10.1.0.0/16"}},
    ]
    rendered, documents = with_peers(peers)
    suite.require("the admin renders with peers", rendered.ok, rendered.text)
    suite.check(
        "the peers reach the operator as they are",
        profile_defaults(documents)["networkPolicy"]["ingressFrom"] == peers,
        json.dumps(profile_defaults(documents)["networkPolicy"], indent=2),
    )

    for case, refused in {
        "a peer that isn't a list": {"podSelector": {}},
        "a peer of another kind": [{"namespace": "ingress-nginx"}],
        "an empty peer": [{}],
    }.items():
        rendered, _ = with_peers(refused)
        suite.check(
            f"{case} is refused",
            not rendered.ok and "profileDefaults.networkPolicy.ingressFrom" in rendered.text,
            rendered.text,
        )


def check_access_options(suite: Suite) -> None:
    """
    profileDefaults.access: named sets of Ingress annotations, handed to
    the operator as they are; refused at helm's time unless every option
    is a DNS label's name with a description and annotations and nothing
    else, and the default is one of them. A chart profile names one that
    is, or the chart is refused: the operator would leave it without
    Ingresses.
    """

    def with_access(value: object) -> tuple[harness.Output, list[dict]]:
        """
        The admin rendered with *value* at profileDefaults.access, given
        as JSON.
        """
        return render_admin(options=("--set-json", f"profileDefaults.access={json.dumps(value)}"))

    rendered, documents = render_admin()
    suite.require("the admin renders", rendered.ok, rendered.text)
    suite.check(
        "by default, no access options and no default",
        profile_defaults(documents)["access"] == {"default": "", "options": {}},
        json.dumps(profile_defaults(documents).get("access")),
    )

    access = {
        "default": "developers",
        "options": {
            "developers": {
                "description": "All developers",
                "ingressAnnotations": {
                    "traefik.ingress.kubernetes.io/router.middlewares": "hardcode-developers@kubernetescrd",
                },
            },
            "ryan": {
                "description": "Ryan only",
                "ingressAnnotations": {
                    "traefik.ingress.kubernetes.io/router.middlewares": "hardcode-developer-ryan@kubernetescrd",
                },
                "forwardIngressAnnotations": {
                    "traefik.ingress.kubernetes.io/router.middlewares": "hardcode-developers@kubernetescrd",
                },
            },
            # Nothing but a name: the chart's annotations as they are.
            "plain": {},
        },
    }
    rendered, documents = with_access(access)
    suite.require("the admin renders with access options", rendered.ok, rendered.text)
    suite.check(
        "the access options reach the operator as they are",
        profile_defaults(documents)["access"] == access,
        json.dumps(profile_defaults(documents).get("access"), indent=2),
    )

    rendered, documents = render_admin(options=("--set-json", "profileDefaults.access=null"))
    suite.check(
        "access: null is no options",
        rendered.ok and "access" not in profile_defaults(documents),
        rendered.text,
    )

    # An option's empty map for the forwards reaches the operator as one:
    # it lays nothing over the forwards' annotations, where a missing one
    # would give them the option's ingressAnnotations.
    empty = {"options": {"ryan": {"ingressAnnotations": {"auth": "ryan"}, "forwardIngressAnnotations": {}}}}
    rendered, documents = with_access(empty)
    suite.check(
        "an option's empty forwardIngressAnnotations reaches the operator as an empty map",
        rendered.ok and profile_defaults(documents)["access"]["options"]["ryan"].get("forwardIngressAnnotations") == {},
        rendered.text,
    )

    # Each refusal, and the words that say what is wrong. The chart's own
    # default (default "", options {}) is merged under each.
    refused = {
        "access that isn't a map": ("developers", "profileDefaults.access is a map"),
        "a misspelt key of access": ({"defualt": "developers"}, "profileDefaults.access has default and options"),
        "options that aren't a map": ({"options": ["developers"]}, "profileDefaults.access.options maps"),
        "a name with capitals": ({"options": {"Developers": {}}}, "isn't an option's name"),
        "a name that starts with -": ({"options": {"-developers": {}}}, "isn't an option's name"),
        "a name with an underscore": ({"options": {"dev_team": {}}}, "isn't an option's name"),
        "an option that isn't a map": ({"options": {"developers": "all"}}, "developers is a map of its description"),
        "an option with nothing under it": (
            {"options": {"developers": None}},
            "developers has nothing under it: write developers: {} for an option that adds no annotations",
        ),
        "an option with a host": (
            {"options": {"developers": {"host": "a.example.com"}}},
            "developers has host, but an access option sets only the Ingresses' annotations",
        ),
        "an option with a TLS Secret": (
            {"options": {"developers": {"ingressTLSSecret": "other-tls"}}},
            "developers has ingressTLSSecret, but an access option sets only the Ingresses' annotations",
        ),
        "annotations that aren't a map": (
            {"options": {"developers": {"ingressAnnotations": ["a"]}}},
            "developers's ingressAnnotations is a map of annotations",
        ),
        "an annotation that isn't text": (
            {"options": {"developers": {"forwardIngressAnnotations": {"example.com/open": True}}}},
            "the value of example.com/open is text",
        ),
        "a description that isn't text": (
            {"options": {"developers": {"description": 5}}},
            "developers's description is text",
        ),
        "a default that isn't an option": (
            {"default": "everyone", "options": {"developers": {}}},
            "profileDefaults.access.default is everyone, which isn't one of profileDefaults.access.options",
        ),
        "a default without options": (
            {"default": "everyone"},
            "profileDefaults.access.default is everyone, which isn't one of",
        ),
        # Only null is none: a falsy value is something the operator can't
        # read, and it would fail every profile closed on it.
        "access false": (False, "profileDefaults.access is a map"),
        "access 0": (0, "profileDefaults.access is a map"),
        "access empty text": ("", "profileDefaults.access is a map"),
        "access an empty list": ([], "profileDefaults.access is a map"),
        "options false": ({"options": False}, "profileDefaults.access.options maps"),
        "options an empty list": ({"options": []}, "profileDefaults.access.options maps"),
        "options 0": ({"options": 0}, "profileDefaults.access.options maps"),
        "a default false": ({"default": False}, "profileDefaults.access.default is the name of one of"),
        "a default 0": ({"default": 0}, "profileDefaults.access.default is the name of one of"),
    }
    for case, (value, said) in refused.items():
        rendered, _ = with_access(value)
        suite.check(f"{case} is refused", not rendered.ok and said in rendered.text, rendered.text)

    check_access_settings_agree(suite, with_access)

    # --set reads a name of digits as a number: the refusal says to quote it.
    rendered, _ = render_admin("profileDefaults.access.options.123.description=x", "profileDefaults.access.default=123")
    suite.check(
        "a default of digits, as a number, is refused, saying to quote it",
        not rendered.ok and "123 isn't (quote a name of digits" in rendered.text and "--set-string" in rendered.text,
        rendered.text,
    )

    # A chart profile's own option: on its Profile when the chart has it,
    # and refused when it doesn't.
    options = ("--set-json", f"profileDefaults.access={json.dumps(access)}")
    rendered, profiles = profiles_rendered("profiles[0].name=ryans", "profiles[0].access=ryan", options=options)
    suite.check(
        "a chart profile names one of the options",
        rendered.ok and profiles[0]["spec"].get("access") == "ryan",
        rendered.text,
    )

    rendered, _ = profiles_rendered("profiles[0].name=ryans", "profiles[0].access=everyone", options=options)
    suite.check(
        "a chart profile naming an option the chart doesn't have is refused",
        not rendered.ok
        and "profiles: ryans's access everyone isn't one of profileDefaults.access.options (developers, plain, ryan)"
        in rendered.text,
        rendered.text,
    )

    rendered, _ = profiles_rendered("profiles[0].name=ryans", "profiles[0].access=ryan")
    suite.check(
        "a chart profile naming an option, on a chart without any, is refused",
        not rendered.ok and "isn't one of profileDefaults.access.options (none)" in rendered.text,
        rendered.text,
    )

    rendered, _ = profiles_rendered("profiles[0].name=ryans", "profiles[0].access=123", options=options)
    suite.check(
        "a chart profile's access of digits, as a number, is refused, saying to quote it",
        not rendered.ok and "ryans's access is an option's name, as text: 123 isn't (quote" in rendered.text,
        rendered.text,
    )


# profileDefaults.access settings as a whole (not each option's), which
# the chart and the operator must judge alike: what the chart takes, the
# operator can read; what it refuses, the operator would fail every profile
# closed on, had it been given it by other means.
ACCESS_SETTINGS_SAMPLES = [
    None,
    {},
    {"default": None},
    {"options": None},
    {"default": "", "options": {}},
    {"options": {"dev": {}}},
    {"default": "dev", "options": {"dev": {}}},
    False,
    0,
    "",
    [],
    "developers",
    {"options": False},
    {"options": []},
    {"options": 0},
    {"options": "dev"},
    {"default": False},
    {"default": 0},
    {"default": 5},
    {"default": []},
    {"Default": "dev", "options": {"dev": {}}},
]


def check_access_settings_agree(suite: Suite, with_access) -> None:
    """
    The chart's checks of profileDefaults.access as a whole and the
    operator's (``manifests.access_settings_problem``) agree on every
    sample in ``ACCESS_SETTINGS_SAMPLES``: the chart renders exactly those
    the operator finds nothing wrong with, as the chart passes them on.
    *with_access* renders the admin with a value at profileDefaults.access.
    """
    sys.path[:0] = [str(ROOT / "cli"), str(ROOT / "admin")]
    from hardcode_admin import manifests

    for sample in ACCESS_SETTINGS_SAMPLES:
        rendered, documents = with_access(sample)

        # What the operator would have: the chart's own, where it renders;
        # otherwise the sample as Helm merges it with the chart's defaults
        # (a map into the chart's map, null taking a key away).
        if rendered.ok:
            given = profile_defaults(documents)
        elif isinstance(sample, dict):
            merged = {"default": "", "options": {}, **sample}
            given = {"access": {key: value for key, value in merged.items() if value is not None}}
        else:
            given = {"access": sample}

        problem = manifests.access_settings_problem(given)
        suite.check(
            f"the chart and the operator agree on access {json.dumps(sample)}",
            rendered.ok == (problem == ""),
            f"the chart {'renders' if rendered.ok else 'refuses'} it; the operator says {problem!r}",
        )


def check_declarative(suite: Suite) -> None:
    """
    admin.declarative: the admin's DECLARATIVE, "0" unless the chart says
    true; anything but a real true or false refused at helm's time.
    """

    def declarative(documents: list[dict]) -> str:
        """
        The admin's DECLARATIVE in the rendered *documents*.
        """
        environment = {variable["name"]: variable for variable in admin_container(documents)["env"]}

        return environment["DECLARATIVE"]["value"]

    rendered, documents = render_admin()
    suite.require("the admin renders", rendered.ok, rendered.text)
    suite.check("by default, the admin UI changes profiles", declarative(documents) == "0")

    rendered, documents = render_admin("admin.declarative=true")
    suite.require("the admin renders declarative", rendered.ok, rendered.text)
    suite.check("admin.declarative: true reaches the admin", declarative(documents) == "1")

    # The release, whose profiles declarative mode tells from the others.
    environment = {variable["name"]: variable for variable in admin_container(documents)["env"]}
    suite.check(
        "the admin is told its release",
        environment.get("RELEASE_NAME", {}).get("value") == "hc",
        json.dumps(environment.get("RELEASE_NAME")),
    )

    for value in ("true", "yes"):
        rendered, _ = render_admin(options=("--set-string", f"admin.declarative={value}"))
        suite.check(
            f"a declarative of {value!r} as text is refused",
            not rendered.ok and "admin.declarative is true or false" in rendered.text,
            rendered.text,
        )


def check_shared_allowlist(suite: Suite) -> None:
    """
    profileDefaults.sharedAllowlist: the entries every profile has, as
    text in the allowlist's own format, handed to the operator as it is
    (the operator checks its lines); anything but text refused at helm's
    time.
    """
    rendered, documents = render_admin()
    suite.require("the admin renders", rendered.ok, rendered.text)
    suite.check(
        "by default, no shared entries of the chart's",
        profile_defaults(documents)["sharedAllowlist"] == "",
        json.dumps(profile_defaults(documents).get("sharedAllowlist")),
    )

    text = "# Our own\nregistry.example.com\ngit.example.com/our-team   rw\n"
    rendered, documents = render_admin(options=("--set-json", f"profileDefaults.sharedAllowlist={json.dumps(text)}"))
    suite.require("the admin renders with shared entries", rendered.ok, rendered.text)
    suite.check(
        "the shared entries reach the operator as they are",
        profile_defaults(documents)["sharedAllowlist"] == text,
        json.dumps(profile_defaults(documents).get("sharedAllowlist")),
    )

    for case, value in {"a list of entries": ["registry.example.com"], "a map": {"registry.example.com": "rw"}}.items():
        rendered, _ = render_admin(options=("--set-json", f"profileDefaults.sharedAllowlist={json.dumps(value)}"))
        suite.check(
            f"{case} is refused",
            not rendered.ok and "profileDefaults.sharedAllowlist is text" in rendered.text,
            rendered.text,
        )


# A chart profile with every field of a Profile's spec: the values the
# sample-maker (spec_sample) can't make from the CRD's schema alone, by
# field. A string with a pattern needs one here, as does a list of them, so
# that the sample is one the CRD takes.
SPEC_SAMPLES = {
    "allowlist": "# A profile's own\nexample.com\ngithub.com/team-a/app.git   rw\noff pypi.org\n",
    "access": "ryan",
    "vscodeHost": "team-a.code.example.com",
    "extensions": ["eamodio.gitlens", "ms-python.black-formatter"],
    "packages": ["jq", "postgresql-client"],
    "forwards": [{"name": "django", "port": 9000}, {"name": "app", "enabled": False}],
    "resources": {"requests": {"cpu": "500m", "memory": "2Gi"}, "limits": {"memory": "12Gi"}},
    "dockerResources": {"requests": {"cpu": "200m", "memory": "512Mi"}, "limits": {"memory": "6Gi"}},
    "vm": {"enabled": True, "cpus": 4, "memory": "8Gi", "size": "80Gi", "storageClass": "fast", "image": "vm:1"},
    "vmResources": {"requests": {"cpu": "1", "memory": "8Gi"}, "limits": {"memory": "9Gi"}},
    "env": {"EDITOR": "vim", "TEAM": "a"},
    "extraVolumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "team-a-data"}}],
    "extraVolumeMounts": [{"name": "data", "mountPath": "/data"}],
}


class NoSample(Exception):
    """
    A field of the CRD's schema the sample-maker can't make a value for:
    one for SPEC_SAMPLES.
    """


def spec_sample(path: str, schema: dict) -> object:
    """
    A value for the field at *path* (``spec.docker.image``) of the CRD's
    *schema*: an enum's first choice, a number its minimum allows, true, a
    list of one sample, and an object with a sample of each of its fields.
    ``NoSample`` for one it can't make sure the CRD takes: a string with a
    pattern, an object with no fields of its own, a type it doesn't know.
    """
    kind = schema.get("type")
    name = path.rsplit(".", 1)[-1].removesuffix("[]")

    if kind == "string" and schema.get("enum"):
        return schema["enum"][0]
    if kind == "string" and not schema.get("pattern"):
        return f"sample-{name}"
    if kind == "integer":
        return schema.get("minimum", 0) + 1
    if kind == "boolean":
        return True
    if kind == "array" and "items" in schema:
        return [spec_sample(f"{path}[]", schema["items"])]
    if kind == "object" and schema.get("properties"):
        return {key: spec_sample(f"{path}.{key}", value) for key, value in schema["properties"].items()}
    if kind == "object" and isinstance(schema.get("additionalProperties"), dict):
        return {"SAMPLE": spec_sample(f"{path}.SAMPLE", schema["additionalProperties"])}

    raise NoSample(path)


def check_profile_passthrough(suite: Suite) -> None:
    """
    A chart profile's entry goes into its Profile's spec as it is given:
    every field of the CRD's spec, read from the CRD itself, so that a
    field added to it later is checked too (or, if no sample can be made
    of it, named here as one to add to SPEC_SAMPLES). An empty list is
    passed on as it is, so languages: [] is none, as for any Profile.
    """
    import yaml

    crd = yaml.safe_load(CRD.read_text(encoding="utf-8"))
    fields = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"]

    entry = {}
    missing = []
    for field, schema in fields.items():
        if field in SPEC_SAMPLES:
            entry[field] = SPEC_SAMPLES[field]
            continue

        try:
            entry[field] = spec_sample(f"spec.{field}", schema)
        except NoSample as error:
            missing.append(str(error))

    suite.check(
        "a sample for every field of the CRD's spec",
        not missing,
        f"add one to SPEC_SAMPLES in tests/helm.py: {', '.join(missing)}",
    )

    # The option the sample names, so that the chart takes it.
    values = {
        "profileDefaults": {"access": {"options": {SPEC_SAMPLES["access"]: {"description": "Ryan only"}}}},
        "profiles": [{"name": "everything", **entry}],
    }

    with tempfile.TemporaryDirectory(prefix="hc-helm-") as directory:
        values_file = Path(directory) / "values.yaml"
        values_file.write_text(json.dumps(values, indent=2), encoding="utf-8")

        rendered, profiles = profiles_rendered(options=("--values", str(values_file)))

    suite.require("a profile with every field renders", rendered.ok, rendered.text)

    # Each field as it was given, and nothing besides.
    spec = profiles[0]["spec"]
    different = [field for field in sorted(set(entry) | set(spec)) if entry.get(field) != spec.get(field)]
    suite.check(
        f"all {len(entry)} fields of the CRD's spec reach the Profile as given",
        not different,
        "\n".join(f"{field}: gave {entry.get(field)!r}, got {spec.get(field)!r}" for field in different),
    )

    # An empty list is the profile's: no languages at all, not the chart's.
    rendered, profiles = profiles_rendered(
        options=("--set-json", 'profiles=[{"name": "none", "languages": [], "extensions": []}]'),
    )
    suite.check(
        "an empty list is passed on as it is",
        rendered.ok and profiles[0]["spec"].get("languages") == [] and profiles[0]["spec"].get("extensions") == [],
        rendered.text,
    )

    rendered, _ = profiles_rendered(options=("--set-json", 'profiles=["default"]'))
    suite.check(
        "a profile that isn't a map is refused",
        not rendered.ok and "each of profiles is a map" in rendered.text,
        rendered.text,
    )

    # A key that isn't a field of the CRD's spec (taken from the CRD
    # itself) is refused, rather than dropped by the API server.
    rendered, _ = profiles_rendered("profiles[0].name=ryans", "profiles[0].acess=ryan")
    suite.check(
        "a misspelt field is refused, naming it",
        not rendered.ok
        and "profiles: ryans has acess, which isn't a field of a Profile's spec (access, allowlist" in rendered.text,
        rendered.text,
    )
    suite.check(
        "...and listing every field of the CRD's spec",
        all(field in rendered.text for field in fields),
        rendered.text,
    )

    # The release it comes from, in an annotation of HardCode's own, there
    # whatever applies the rendered chart.
    rendered, profiles = profiles_rendered("profiles[0].name=ryans")
    suite.check(
        "a chart profile names its release",
        rendered.ok and profiles[0]["metadata"].get("annotations", {}).get("hardcode-app.github.io/release") == "hc",
        rendered.text,
    )

    # A null is left out, as if the key weren't there.
    rendered, profiles = profiles_rendered(
        options=("--set-json", 'profiles=[{"name": "nobodys", "owner": null, "image": "img:1"}]'),
    )
    suite.check(
        "a field given null is left out of the spec",
        rendered.ok and "owner" not in profiles[0]["spec"] and profiles[0]["spec"].get("image") == "img:1",
        rendered.text,
    )


def render_kvm_plugin(
    *settings: str,
    options: tuple[str, ...] = (),
    kind: str = "DaemonSet",
) -> tuple[harness.Output, list[dict]]:
    """
    The whole chart rendered with *settings* (``--set`` values) and helm's
    *options*: the output, and the objects of *kind* in it (the KVM device
    plugin's DaemonSet, by default).
    """
    import yaml

    command = ["helm", "template", "hc", CHART, "--namespace", "sandbox"]
    for setting in settings:
        command += ["--set", setting]
    command += options

    rendered = harness.run(command)
    documents = [document for document in yaml.safe_load_all(rendered.text) if document] if rendered.ok else []

    return rendered, [document for document in documents if document["kind"] == kind]


def check_kvm_plugin(suite: Suite) -> None:
    """
    kvm.devicePlugin: off by default; on, a DaemonSet that isn't privileged,
    whose plugin runs as root with no capabilities and only the kubelet's
    directory, and whose probe runs unprivileged with the node's /dev
    read-only; kvm.group, count and kubeletDir checked at helm's time.
    """
    rendered, daemonsets = render_kvm_plugin()
    _, policies = render_kvm_plugin(kind="NetworkPolicy")
    suite.check(
        "off by default: no DaemonSet, and no NetworkPolicy of its own",
        rendered.ok
        and daemonsets == []
        and [policy["metadata"]["name"] for policy in policies] == ["hc-hardcode-sandbox-default-deny"],
        rendered.text[-500:],
    )

    on = ("kvm.devicePlugin.enabled=true", "kvm.group=108")
    rendered, daemonsets = render_kvm_plugin(
        *on,
        "kvm.devicePlugin.count=40",
        "kvm.devicePlugin.nodeSelector.kvm=yes",
        "imagePullSecrets[0].name=registry",
    )
    suite.require("on, it renders one DaemonSet", rendered.ok and len(daemonsets) == 1, rendered.text[-2000:])

    daemonset = daemonsets[0]
    pod = daemonset["spec"]["template"]["spec"]
    containers = {container["name"]: container for container in pod["containers"]}
    plugin, probe = containers.get("plugin", {}), containers.get("probe", {})
    volumes = {volume["name"]: volume for volume in pod["volumes"]}

    def mounts(container: dict) -> dict:
        return {mount["name"]: mount for mount in container.get("volumeMounts", [])}

    suite.check(
        "the DaemonSet is the plugin's (hc-hardcode-kvm-plugin), with its image, the pull secrets and the node "
        "selector",
        daemonset["metadata"]["name"] == "hc-hardcode-kvm-plugin"
        and set(containers) == {"plugin", "probe"}
        and plugin["image"] == probe["image"] == "hardcode-kvm-plugin:latest"
        and pod.get("imagePullSecrets") == [{"name": "registry"}]
        and pod.get("nodeSelector") == {"kvm": "yes"},
        json.dumps(pod, indent=2),
    )
    suite.check(
        "the plugin is given the group and the count",
        plugin["args"][:5] == ["serve", "--group", "108", "--count", "40"],
        str(plugin["args"]),
    )

    for name, container in containers.items():
        security = container["securityContext"]
        suite.check(
            f"{name}: not privileged, no capabilities, no privilege escalation, a read-only root, a memory limit",
            "privileged" not in security
            and security["capabilities"] == {"drop": ["ALL"]}
            and security["allowPrivilegeEscalation"] is False
            and security["readOnlyRootFilesystem"] is True
            and "memory" in container["resources"]["limits"],
            json.dumps(container, indent=2),
        )

    suite.check(
        "nothing of the node's but what the two need: no host network, PIDs or IPC, no API token",
        not any(pod.get(key) for key in ("hostNetwork", "hostPID", "hostIPC"))
        and pod["automountServiceAccountToken"] is False
        and set(volumes) == {"device-plugins", "dev", "masked", "report"},
        json.dumps(pod, indent=2),
    )
    suite.check(
        "the plugin: root (owner of the kubelet's directory), the kubelet's directory and the probe's report "
        "read-only, never the node's /dev",
        plugin["securityContext"]["runAsUser"] == 0
        and set(mounts(plugin)) == {"device-plugins", "report"}
        and mounts(plugin)["report"].get("readOnly") is True
        and mounts(plugin)["device-plugins"]["mountPath"] == "/var/lib/kubelet/device-plugins"
        and volumes["device-plugins"]["hostPath"] == {"path": "/var/lib/kubelet/device-plugins", "type": "Directory"},
        json.dumps({"plugin": plugin, "volumes": volumes}, indent=2),
    )
    probe_mounts = [
        (mount["name"], mount["mountPath"], mount.get("readOnly", False)) for mount in probe["volumeMounts"]
    ]
    suite.check(
        "the probe: unprivileged, the node's /dev read-only (a directory that always exists, never /dev/kvm "
        "itself), and the report",
        probe["securityContext"]["runAsUser"] == 65532
        and probe["securityContext"]["runAsNonRoot"] is True
        and ("dev", "/host/dev", True) in probe_mounts
        and ("report", "/run/hardcode-kvm", False) in probe_mounts
        and volumes["dev"]["hostPath"] == {"path": "/dev", "type": "Directory"}
        and "emptyDir" in volumes["report"]
        and probe["args"][:3] == ["probe", "--device", "/host/dev/kvm"],
        json.dumps({"probe": probe, "volumes": volumes}, indent=2),
    )

    # The node's /dev has filesystems in it that a plain read-only mount
    # leaves writable. Recursively read-only where the node can, and never
    # a reason for the pod not to start where it can't; and the writable
    # ones, and the node's terminals, hidden under empty read-only folders
    # everywhere.
    dev_mount = next(mount for mount in probe["volumeMounts"] if mount["name"] == "dev")
    masked = sorted(path for name, path, read_only in probe_mounts if name == "masked" and read_only)
    suite.check(
        "...recursively read-only where the node can (IfPossible, never Enabled, which would stop the pod on "
        "containerd 1.7)",
        dev_mount.get("recursiveReadOnly") == "IfPossible" and "mountPropagation" not in dev_mount,
        json.dumps(dev_mount),
    )
    # Before 1.30 the API server doesn't know recursiveReadOnly: left out
    # there, the masks kept.
    probes = {}
    for version in ("1.29.9", "1.30.0", "1.33.4"):
        rendered, found = render_kvm_plugin(*on, options=("--kube-version", version))
        pod = found[0]["spec"]["template"]["spec"] if found else {}
        probes[version] = next(
            (container for container in pod.get("containers", []) if container["name"] == "probe"), {}
        )
    recursive = {
        version: next(mount for mount in probe["volumeMounts"] if mount["name"] == "dev").get("recursiveReadOnly")
        for version, probe in probes.items()
        if probe
    }
    suite.check(
        "...rendered for Kubernetes 1.30 and later only, whose API server knows the field; the masks on every version",
        recursive == {"1.29.9": None, "1.30.0": "IfPossible", "1.33.4": "IfPossible"}
        and all(
            sum(mount["name"] == "masked" for mount in probe.get("volumeMounts", [])) == 3 for probe in probes.values()
        ),
        json.dumps(recursive),
    )
    suite.check(
        "...with /dev/shm, /dev/mqueue and /dev/pts under empty read-only folders, in the probe alone",
        masked == ["/host/dev/mqueue", "/host/dev/pts", "/host/dev/shm"]
        and len(probe_mounts) == 5
        and volumes["masked"].get("emptyDir", {}).get("medium") == "Memory"
        and "masked" not in mounts(plugin),
        json.dumps(probe_mounts),
    )

    # No network for the plugin's pods, in or out.
    rendered, policies = render_kvm_plugin(*on, kind="NetworkPolicy")
    own = [policy for policy in policies if policy["metadata"]["name"] == "hc-hardcode-kvm-plugin"]
    selector = daemonset["spec"]["selector"]["matchLabels"]
    suite.check(
        "a NetworkPolicy takes every network away from the plugin's pods: both kinds of traffic, no rule letting "
        "any in",
        len(own) == 1
        and own[0]["spec"]["podSelector"] == {"matchLabels": selector}
        and selector == daemonset["spec"]["template"]["metadata"]["labels"]
        and own[0]["spec"]["policyTypes"] == ["Ingress", "Egress"]
        and "ingress" not in own[0]["spec"]
        and "egress" not in own[0]["spec"],
        json.dumps(own, indent=2),
    )

    # A gid from a values file is a float to Helm, from --set an int: the
    # plugin is given the same whole number either way.
    rendered, daemonsets = render_kvm_plugin(
        options=("--set-json", "kvm.group=1000000", "--set", "kvm.devicePlugin.enabled=true")
    )
    args = daemonsets[0]["spec"]["template"]["spec"]["containers"][0]["args"] if daemonsets else []
    suite.check(
        "a large gid from a values file reaches the plugin as a whole number",
        rendered.ok and args[1:3] == ["--group", "1000000"],
        rendered.text[-500:] + str(args),
    )

    microk8s = "/var/snap/microk8s/common/var/lib/kubelet/device-plugins"
    rendered, daemonsets = render_kvm_plugin(*on, f"kvm.devicePlugin.kubeletDir={microk8s}")
    volume = daemonsets[0]["spec"]["template"]["spec"]["volumes"][0] if daemonsets else {}
    suite.check(
        "MicroK8s's directory is taken",
        rendered.ok and volume.get("hostPath", {}).get("path") == microk8s,
        rendered.text[-500:],
    )

    # The plugin on, with a group: what the cases below add to.
    switched_on = ["--set", "kvm.devicePlugin.enabled=true", "--set", "kvm.group=108"]
    refused = {
        "no group with the plugin on": (["--set", "kvm.devicePlugin.enabled=true"], "kvm.group is required"),
        "group 0, root's": (["--set", "kvm.group=0"], "kvm.group is the gid"),
        "a fraction": (["--set-json", "kvm.group=1.5"], "kvm.group is the gid"),
        "a quoted gid": (["--set-string", "kvm.group=108"], "kvm.group is the gid"),
        "a quoted switch": (["--set-string", "kvm.devicePlugin.enabled=true"], "enabled is true or false"),
        "count 0": (switched_on + ["--set", "kvm.devicePlugin.count=0"], "count is"),
        "count 1001": (switched_on + ["--set", "kvm.devicePlugin.count=1001"], "count is"),
    }
    for directory in ("/", "/var/lib/kubelet", "relative/device-plugins", "/var/lib/../kubelet/device-plugins"):
        refused[f"kubeletDir {directory}"] = (
            switched_on + ["--set", f"kvm.devicePlugin.kubeletDir={directory}"],
            "kubeletDir is the kubelet's device-plugin directory",
        )

    for case, (options, message) in refused.items():
        rendered, _ = render_kvm_plugin(options=tuple(options))
        suite.check(f"refused: {case}", not rendered.ok and message in rendered.text, rendered.text[-500:])


def check_vm(suite: Suite) -> None:
    """
    The VM: profileDefaults.vm and vmResources handed to the operator as
    they are, and refused at helm's time unless the switches are true or
    false, cpus a whole number from 1 to 255, memory and size sizes;
    kvm.devicePlugin.enabled and kvm.group reaching the operator through
    its environment, the group required by the privileged fallback as by
    the plugin; and the CRD's spec.vm, spec.devices and
    spec.vmResources, with no field for the privileged fallback, which is
    the chart's alone.
    """
    import yaml

    rendered, documents = render_admin()
    suite.require("the admin renders", rendered.ok, rendered.text)
    defaults = profile_defaults(documents)
    suite.check(
        "the VM is off for every profile by default, unprivileged, with the chart's image and sizes",
        defaults["vm"]
        == {
            "enabled": False,
            "image": "hardcode-vm:latest",
            "cpus": 2,
            "memory": "4Gi",
            "size": "50Gi",
            "storageClass": "",
            "privileged": False,
        }
        and defaults.get("vmResources") is None,
        json.dumps({"vm": defaults.get("vm"), "vmResources": defaults.get("vmResources")}),
    )

    def kvm_environment(*options: str) -> dict:
        _, found = render_admin(options=options)
        variables = {variable["name"]: variable for variable in admin_container(found)["env"]} if found else {}
        return {name: variables.get(name, {}).get("value") for name in ("KVM_DEVICE_PLUGIN", "KVM_GROUP")}

    suite.check(
        "the chart's KVM reaches the operator: off and no group by default",
        kvm_environment() == {"KVM_DEVICE_PLUGIN": "0", "KVM_GROUP": ""},
        json.dumps(kvm_environment()),
    )
    suite.check(
        "...the device plugin and its group, a large gid from a values file as a whole number",
        kvm_environment("--set", "kvm.devicePlugin.enabled=true", "--set-json", "kvm.group=1000000")
        == {"KVM_DEVICE_PLUGIN": "1", "KVM_GROUP": "1000000"},
        json.dumps(kvm_environment("--set", "kvm.devicePlugin.enabled=true", "--set-json", "kvm.group=1000000")),
    )

    refused = {
        "a quoted switch": (("--set-string", "profileDefaults.vm.enabled=true"), "vm.enabled is true or false"),
        "a quoted fallback": (("--set-string", "profileDefaults.vm.privileged=true"), "vm.privileged is true or false"),
        "no CPUs": (("--set", "profileDefaults.vm.cpus=0"), "vm.cpus is a whole number"),
        "too many CPUs": (("--set", "profileDefaults.vm.cpus=256"), "vm.cpus is a whole number"),
        "half a CPU": (("--set-json", "profileDefaults.vm.cpus=1.5"), "vm.cpus is a whole number"),
        "a memory that isn't a size": (("--set", "profileDefaults.vm.memory=lots"), "vm.memory is a size"),
        "a disk in GB": (("--set", "profileDefaults.vm.size=50GB"), "vm.size is a size"),
        "resources that aren't a block": (("--set", "profileDefaults.vmResources=big"), "vmResources is a resources"),
        "the privileged fallback without the nodes' group": (
            ("--set", "profileDefaults.vm.privileged=true"),
            "kvm.group is required with profileDefaults.vm.privileged",
        ),
    }
    for case, (options, said) in refused.items():
        rendered, _ = render_admin(options=options)
        suite.check(f"refused: {case}", not rendered.ok and said in rendered.text, rendered.text[-400:])

    rendered, _ = render_admin(options=("--set", "profileDefaults.vm.privileged=true", "--set", "kvm.group=108"))
    suite.check("the privileged fallback with the nodes' group renders", rendered.ok, rendered.text[-400:])

    crd = yaml.safe_load((CHART / "crds" / "profiles.hardcode-app.github.io.yaml").read_text(encoding="utf-8"))
    spec = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"]
    suite.check(
        "the CRD has spec.vm (no privileged: the chart's alone), spec.devices (kvm alone) and spec.vmResources",
        set(spec["vm"]["properties"]) == {"enabled", "cpus", "memory", "size", "storageClass", "image"}
        and spec["devices"]["items"]["enum"] == ["kvm"]
        and spec["vmResources"]["type"] == "object"
        and "2222" in spec["forwards"]["description"],
        json.dumps({key: spec.get(key) for key in ("vm", "devices")}, indent=2),
    )

    # The API server keeps only the status fields the CRD names.
    status = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["status"]["properties"]
    vm_status = status.get("vm", {}).get("properties", {})
    suite.check(
        "the CRD keeps the status's weakened, and its vm: state, message and a short disk's size and asked",
        status.get("weakened", {}).get("type") == "array"
        and set(vm_status) == {"state", "message", "disk"}
        and set(vm_status["disk"].get("properties", {})) == {"size", "asked"},
        json.dumps({key: status.get(key) for key in ("weakened", "vm")}, indent=2),
    )

    rendered, profiles = profiles_rendered(
        options=("--set-json", 'profiles=[{"name": "vmp", "vm": {"enabled": true}, "devices": ["kvm"]}]'),
    )
    suite.check(
        "a chart profile may have a VM and devices",
        rendered.ok and profiles[0]["spec"]["vm"] == {"enabled": True} and profiles[0]["spec"]["devices"] == ["kvm"],
        rendered.text[-400:],
    )


def run_checks(suite: Suite) -> None:
    # PyYAML comes from the build image; imported here rather than at the top
    # because this file first runs on the workstation, to get into the image.
    import yaml

    suite.section("lint")
    check_lint(suite)

    suite.section("render")
    rendered = render()
    suite.require("template renders", rendered.ok, rendered.text)

    documents = [document for document in yaml.safe_load_all(rendered.text) if document]
    suite.note(f"{len(documents)} documents")
    check_rendered_objects(suite, documents)

    suite.section("the admins' emails")
    check_admin_email(suite)

    suite.section("the containers' resources")
    check_resources(suite)

    suite.section("the admin pod's labels")
    check_pod_labels(suite)

    suite.section("the VS Code host template")
    check_host_template(suite)

    suite.section("the Docker sidecar's clean-up")
    check_prune_hours(suite)

    suite.section("forwards")
    check_forwards(suite)

    suite.section("who may reach a VS Code pod")
    check_ingress_from(suite)

    suite.section("access options")
    check_access_options(suite)

    suite.section("declarative mode")
    check_declarative(suite)

    suite.section("the chart's shared allowlist")
    check_shared_allowlist(suite)

    suite.section("a chart profile's spec, as given")
    check_profile_passthrough(suite)

    suite.section("the KVM device plugin")
    check_kvm_plugin(suite)

    suite.section("the VM")
    check_vm(suite)


if __name__ == "__main__":
    harness.main("helm", run_checks)
