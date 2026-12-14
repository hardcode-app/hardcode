#!/usr/bin/env python3
"""
The Helm chart: lint it, render it, and check the objects it renders.
"""

from __future__ import annotations

import json
import sys

import harness
from harness import ROOT, Suite

CHART = ROOT / "helm" / "hardcode"
BUNDLED_ALLOWLIST = CHART / "files" / "allowlist.txt"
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
# container's, the Docker sidecar's, squid's, CoreDNS's, and the init
# containers' (render-allowlist, chown-volumes, seed-home).
RESOURCE_KEYS = [
    "resources",
    "dockerResources",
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


def render_profiles(suite: Suite, *settings: str) -> list[dict]:
    """
    Just the Profile objects the chart renders with *settings* (``--set``
    values).
    """
    import yaml

    command = ["helm", "template", "hc", CHART, "--namespace", "sandbox", "--show-only", "templates/profiles.yaml"]
    for setting in settings:
        command += ["--set", setting]

    rendered = harness.run(command)
    suite.require(f"profiles render with {' '.join(settings)}", rendered.ok, rendered.text)

    return [document for document in yaml.safe_load_all(rendered.text) if document]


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
        "the operator may read and resize claims, nothing more",
        set(claims["verbs"]) == {"get", "list", "watch", "patch"},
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


if __name__ == "__main__":
    harness.main("helm", run_checks)
