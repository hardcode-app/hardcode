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


def check_setup(suite: Suite) -> None:
    """
    A profile's setup script (profiles[].setup), written into its Profile
    as given, as text and up to the CRD's maxLength in characters (the
    chart reads it from the CRD, which the admin's tests hold to the
    operator's), refused at helm's time otherwise; and
    profileDefaults.setupTimeoutMinutes, 10 by default, handed to the
    operator, and refused unless a whole number of minutes from 1 to 120.
    """
    import yaml

    sys.path[:0] = [str(ROOT / "cli"), str(ROOT / "admin")]
    from hardcode_admin import manifests

    crd = yaml.safe_load(CRD.read_text(encoding="utf-8"))
    longest = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"]["setup"][
        "maxLength"
    ]

    with harness.scratch_directory("hc-helm-setup-") as scratch:

        def with_setup(value: object) -> tuple[harness.Output, list[dict]]:
            """
            The profiles rendered with one profile, a, whose setup is
            *value*, from a values file as a deployment gives it.
            """
            values = scratch / "values.yaml"
            values.write_text(json.dumps({"profiles": [{"name": "a", "setup": value}]}), encoding="utf-8")
            return profiles_rendered(options=("-f", str(values)))

        script = 'set -x\nif ! command -v vault >/dev/null; then\n  echo "$HOME"\nfi\n'
        rendered, documents = with_setup(script)
        suite.check(
            "a profile's setup script is written into its Profile as it is given",
            rendered.ok and documents[0]["spec"]["setup"] == script,
            rendered.text,
        )

        script_file = scratch / "setup.sh"
        script_file.write_text(script, encoding="utf-8")
        rendered, documents = profiles_rendered(
            "profiles[0].name=a",
            options=("--set-file", f"profiles[0].setup={script_file}"),
        )
        suite.check(
            "...from a file with --set-file too",
            rendered.ok and documents[0]["spec"]["setup"] == script,
            rendered.text,
        )

        rendered, documents = with_setup(None)
        suite.check("a null one is left out", rendered.ok and "setup" not in documents[0]["spec"], rendered.text)

        for case, value in (("a number", 7), ("a list", ["echo hello"]), ("a map", {"run": "echo"})):
            rendered, _ = with_setup(value)
            suite.check(
                f"{case} is refused",
                not rendered.ok and "profiles: a's setup is a bash script, as text" in rendered.text,
                rendered.text,
            )

        # The CRD counts characters, as the API server does: one of two
        # bytes each is as long as one of one.
        for case, value, ok in (
            ("the longest the CRD takes", "#" * longest, True),
            ("...of characters of two bytes each", "é" * longest, True),
            ("one character longer", "#" * (longest + 1), False),
            ("...of two bytes each", "é" * (longest + 1), False),
        ):
            rendered, documents = with_setup(value)
            if ok:
                suite.check(case, rendered.ok and documents[0]["spec"]["setup"] == value, rendered.text[-300:])
            else:
                suite.check(
                    f"{case} is refused",
                    not rendered.ok and f"setup script is longer than {longest} characters" in rendered.text,
                    rendered.text[-300:],
                )

    rendered, documents = render_admin()
    suite.require("the admin renders", rendered.ok, rendered.text)
    defaults = profile_defaults(documents)
    suite.check(
        "by default, a setup script may run for 10 minutes",
        defaults["setupTimeoutMinutes"] == 10 and manifests.setup_timeout_minutes(defaults) == 10,
        json.dumps(defaults.get("setupTimeoutMinutes")),
    )

    for option in ("--set", "--set-json"):
        rendered, documents = render_admin(options=(option, "profileDefaults.setupTimeoutMinutes=30"))
        suite.check(
            f"30 minutes ({option}) reach the operator as 30",
            rendered.ok and manifests.setup_timeout_minutes(profile_defaults(documents)) == 30,
            rendered.text,
        )

    refused = {
        "nought": ("--set", "0"),
        "over two hours": ("--set", "121"),
        "a fraction": ("--set-json", "1.5"),
        "a quoted number": ("--set-string", "10"),
        "a word": ("--set", "ten"),
        "empty": ("--set", ""),
        "null": ("--set-json", "null"),
        "true": ("--set", "true"),
    }
    for case, (option, value) in refused.items():
        rendered, _ = render_admin(options=(option, f"profileDefaults.setupTimeoutMinutes={value}"))
        suite.check(
            f"a timeout of {case} is refused",
            not rendered.ok and "profileDefaults.setupTimeoutMinutes is a whole number of minutes" in rendered.text,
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


# github:OWNER/REPO lines as the chart's lists may have them, and lines
# around them: each is given to the chart and to the CLI's expand_github,
# which must agree on what it becomes, or both refuse it.
GITHUB_LINES = [
    "github:acme/tool",
    "github:acme/tool rw",
    "  GitHub:Acme/Tool.git   rw   # our tool",
    "\tgithub:acme/tool\trw\t#\ttabs",
    "github:acme/tool#no space",
    "off github:acme/tool",
    "off github:acme/tool   # not here",
    "github:a-b-c/x_y.z-1",
    "github:acme/.dotfiles",
    "github:acme/....git",
    "github:acme/tool.git.git",
    "# github:acme/tool",
    "#github:acme/tool rw",
    "github.com/acme/tool.git    rw",
    "off pypi.org",
    "",
    # Spaces are ASCII's alone, in both: another space before a line leaves
    # it as it is, and one in a comment is the comment's.
    "\u00a0github:acme/tool",
    "\u2003github:acme/tool rw",
    "github:acme/tool rw  # note\u00a0",
    # Refused:
    "github:acme",
    "github:",
    "github:acme/tool/more",
    "github:-acme/tool",
    "github:" + "a" * 40 + "/tool",
    "github:acme/" + "x" * 101,
    "github:acme/tool!",
    "github:acme/.",
    "github:acme/..",
    "github:acme/...",
    "github:acme/.git",
    "github:acme/..git",
    "github:acme/...git",
    "github:acme/tool ssh",
    "github:acme/tool ro",
    "github:acme/tool rw more",
    "off github:acme/tool rw",
    "off github:acme/tool ssh",
    "github:acme/tool\u00a0rw",
    "github:acme/tool rw\u00a0",
]


def check_github_lines(suite: Suite) -> None:
    """
    github:OWNER/REPO lines in the chart's lists, a profile's allowlist and
    profileDefaults.sharedAllowlist: the chart writes each as the
    repository's two entries (hardcode.githubEntries), as the admin's text
    editor does with the CLI's expand_github, which is the same rule
    written in Python. Every line of GITHUB_LINES goes through both: the
    same text, or both refuse it, the chart with the CLI's words and where
    the line is.
    """
    sys.path[:0] = [str(ROOT / "cli")]
    from hardcode_cli import allowlist

    disagree = []
    expanded_lines = []

    # A line after each, as a YAML block (allowlist: |) keeps one newline
    # at its end and no more.
    for line in GITHUB_LINES:
        text = f"pypi.org\n{line}\nexample.com\n"
        try:
            expected = allowlist.expand_github(text)
            refusal = ""
        except allowlist.AllowlistError as error:
            expected = None
            refusal = str(error)

        profiles = json.dumps([{"name": "p", "allowlist": text}])
        rendered, documents = profiles_rendered(options=("--set-json", f"profiles={profiles}"))

        if expected is None:
            said = f"profiles: p's allowlist: {refusal}"
            if rendered.ok or said not in rendered.text:
                disagree.append(f"{line!r}: the CLI refuses it ({refusal}); the chart: {rendered.text.strip()[-300:]}")
            continue

        expanded_lines.append(line)
        got = documents[0]["spec"]["allowlist"] if rendered.ok else rendered.text.strip()[-300:]
        if got != expected:
            disagree.append(f"{line!r}: the CLI writes {expected!r}; the chart {got!r}")

    suite.check(
        f"a profile's allowlist: the chart and the CLI agree on all {len(GITHUB_LINES)} lines",
        not disagree,
        "\n".join(disagree),
    )

    # The shared list: the lines both take, together, as the operator is
    # given them; and one that isn't one repository fails the release.
    shared = "".join(f"{line}\n" for line in expanded_lines)
    rendered, documents = render_admin(options=("--set-json", f"profileDefaults.sharedAllowlist={json.dumps(shared)}"))
    given = profile_defaults(documents).get("sharedAllowlist") if rendered.ok else rendered.text
    suite.check(
        "the chart's shared list: the operator is given what the CLI writes",
        given == allowlist.expand_github(shared),
        f"{given!r}\n{allowlist.expand_github(shared)!r}",
    )

    bad = "registry.example.com\ngithub:acme rw\n"
    rendered, _ = render_admin(options=("--set-json", f"profileDefaults.sharedAllowlist={json.dumps(bad)}"))
    suite.check(
        "the chart's shared list: a github: line that isn't one repository fails the release, saying where",
        not rendered.ok
        and "profileDefaults.sharedAllowlist: 'github:acme rw': github: takes one repository" in rendered.text,
        rendered.text,
    )

    # A profile's allowlist is read line by line: anything but text is
    # refused, saying what it should be.
    rendered, _ = profiles_rendered(options=("--set-json", 'profiles=[{"name": "p", "allowlist": ["x"]}]'))
    suite.check(
        "a profile's allowlist that isn't text is refused",
        not rendered.ok and "profiles: p's allowlist is text in the allowlist's own format" in rendered.text,
        rendered.text,
    )


# An egress option the chart takes: the dev cluster's SQL Server, by its
# namespace's and its pods' labels, on its one port, with its Service's
# name for the profile's CoreDNS to answer.
MSSQL_OPTION = {
    "description": "The dev cluster's SQL Server",
    "to": [
        {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "mssql"}},
            "podSelector": {"matchLabels": {"app": "mssql"}},
        },
    ],
    "ports": [{"port": 1433, "protocol": "TCP"}],
    "names": ["mssql.mssql.svc.cluster.local"],
}


def egress_option(**changes: object) -> dict:
    """
    ``MSSQL_OPTION`` with *changes* laid over it; a change to None takes
    the key away.
    """
    option = {**MSSQL_OPTION, **changes}

    return {key: value for key, value in option.items() if value is not None}


# An option with a matchExpressions peer, a range of ports and UDP.
CACHE_OPTION = egress_option(
    description="The dev cluster's Redis",
    to=[
        {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "cache"}},
            "podSelector": {"matchExpressions": [{"key": "app", "operator": "In", "values": ["redis"]}]},
        },
    ],
    ports=[{"port": 6379, "endPort": 6380}, {"port": 6379, "protocol": "UDP"}],
    names=["redis.cache.svc.cluster.local"],
)

# Egress options the chart and the operator must judge alike: what the
# chart takes, the operator gives a profile; what it refuses, the operator
# leaves out. Each is (its name, its settings).
EGRESS_OPTION_SAMPLES = [
    ("mssql", MSSQL_OPTION),
    ("mssql", egress_option(description=None, names=None)),
    ("mssql", egress_option(names=[])),
    ("cache", CACHE_OPTION),
    ("mssql", egress_option(to=[{"podSelector": {"matchExpressions": [{"key": "app", "operator": "Exists"}]}}])),
    ("mssql", egress_option(to=[{"namespaceSelector": {"matchLabels": {"team": "data"}}}])),
    ("mssql", egress_option(to=[{"ipBlock": {"cidr": "10.96.12.7/32"}}])),
    ("mssql", egress_option(to=[{"ipBlock": {"cidr": "10.96.12.7/32"}, "podSelector": {"matchLabels": {"a": "b"}}}])),
    ("mssql", egress_option(to=None)),
    ("mssql", egress_option(to=[])),
    ("mssql", egress_option(to={"podSelector": {"matchLabels": {"app": "mssql"}}})),
    ("mssql", egress_option(to=[{}])),
    ("mssql", egress_option(to=["mssql"])),
    ("mssql", egress_option(to=[{"podSelector": {}}])),
    ("mssql", egress_option(to=[{"namespaceSelector": {}, "podSelector": {}}])),
    ("mssql", egress_option(to=[{"podSelector": {"matchLabels": {}}}])),
    ("mssql", egress_option(to=[{"podSelector": {"matchLabels": {"app": "mssql"}, "matchFields": {}}}])),
    ("mssql", egress_option(to=[{"podSelector": {"matchLabels": {"replicas": 1}}}])),
    ("mssql", egress_option(to=[{"podSelector": {"matchLabels": ["app"]}}])),
    ("mssql", egress_option(to=[{"podSelector": {"matchExpressions": [{"key": "app", "operator": "Equals"}]}}])),
    (
        "mssql",
        egress_option(to=[{"podSelector": {"matchExpressions": [{"key": "app", "operator": "In", "values": "a"}]}}]),
    ),
    ("mssql", egress_option(to=[{"podSelector": {"matchExpressions": [{"operator": "Exists"}]}}])),
    ("mssql", egress_option(to=[{"podSelector": {"matchExpressions": {"key": "app"}}}])),
    ("mssql", egress_option(to=[{"serviceSelector": {"matchLabels": {"app": "mssql"}}}])),
    ("mssql", egress_option(ports=None)),
    ("mssql", egress_option(ports=[])),
    ("mssql", egress_option(ports=[1433])),
    ("mssql", egress_option(ports=[{"protocol": "TCP"}])),
    ("mssql", egress_option(ports=[{"port": "1433"}])),
    ("mssql", egress_option(ports=[{"port": "tds"}])),
    ("mssql", egress_option(ports=[{"port": 0}])),
    ("mssql", egress_option(ports=[{"port": 65536}])),
    ("mssql", egress_option(ports=[{"port": 1433.5}])),
    ("mssql", egress_option(ports=[{"port": 1433, "protocol": "tcp"}])),
    ("mssql", egress_option(ports=[{"port": 1433, "protocol": "ICMP"}])),
    ("mssql", egress_option(ports=[{"port": 1433, "endPort": 1432}])),
    ("mssql", egress_option(ports=[{"port": 1433, "endPort": 65536}])),
    ("mssql", egress_option(ports=[{"port": 1433, "endPort": "1434"}])),
    ("mssql", egress_option(ports=[{"port": 1433, "name": "tds"}])),
    ("mssql", egress_option(names="mssql.mssql.svc.cluster.local")),
    ("mssql", egress_option(names=["*.mssql.svc.cluster.local"])),
    ("mssql", egress_option(names=[".mssql.svc.cluster.local"])),
    ("mssql", egress_option(names=["mssql"])),
    ("mssql", egress_option(names=["10.96.12.7"])),
    ("mssql", egress_option(names=["MSSQL.mssql.svc.cluster.local"])),
    ("mssql", egress_option(names=["mssql.mssql.svc.cluster.local."])),
    ("mssql", egress_option(names=["mssql_db.mssql.svc.cluster.local"])),
    ("mssql", egress_option(names=[f"{'a' * 64}.mssql.svc.cluster.local"])),
    ("mssql", egress_option(names=[5])),
    ("mssql", egress_option(description=5)),
    ("mssql", egress_option(cidr="10.96.12.7/32")),
    ("mssql", "a database"),
    ("MSSQL", MSSQL_OPTION),
    ("-mssql", MSSQL_OPTION),
    ("ms_sql", MSSQL_OPTION),
    # The whole of a name, as Go's regexMatch has it: Python's $ also
    # matches before a final newline.
    ("mssql\n", MSSQL_OPTION),
    ("mssql", egress_option(names=["mssql.mssql.svc.cluster.local\n"])),
    # Labels and expressions the API server takes, and ones it refuses,
    # which would hold up a profile's whole reconcile.
    ("mssql", egress_option(to=[{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "mssql", "tier": ""}}}])),
    ("mssql", egress_option(to=[{"podSelector": {"matchLabels": {"app": "Ms_SQL.2022"}}}])),
    ("mssql", egress_option(to=[{"podSelector": {"matchLabels": {"app": "my app"}}}])),
    ("mssql", egress_option(to=[{"podSelector": {"matchLabels": {"app": "-mssql"}}}])),
    ("mssql", egress_option(to=[{"podSelector": {"matchLabels": {"app": "a" * 64}}}])),
    ("mssql", egress_option(to=[{"podSelector": {"matchLabels": {"": "mssql"}}}])),
    ("mssql", egress_option(to=[{"podSelector": {"matchLabels": {"Example.com/app": "mssql"}}}])),
    ("mssql", egress_option(to=[{"podSelector": {"matchLabels": {"a/b/app": "mssql"}}}])),
    ("mssql", egress_option(to=[{"podSelector": {"matchLabels": {"/app": "mssql"}}}])),
    ("mssql", egress_option(to=[{"podSelector": {"matchLabels": {f"{'a' * 64}": "mssql"}}}])),
    ("mssql", egress_option(to=[{"podSelector": {"matchExpressions": [{"key": "", "operator": "Exists"}]}}])),
    ("mssql", egress_option(to=[{"podSelector": {"matchExpressions": [{"key": "app", "operator": "In"}]}}])),
    (
        "mssql",
        egress_option(to=[{"podSelector": {"matchExpressions": [{"key": "app", "operator": "NotIn", "values": []}]}}]),
    ),
    (
        "mssql",
        egress_option(
            to=[{"podSelector": {"matchExpressions": [{"key": "app", "operator": "Exists", "values": ["a"]}]}}]
        ),
    ),
    (
        "mssql",
        egress_option(
            to=[{"podSelector": {"matchExpressions": [{"key": "app", "operator": "In", "values": ["a b"]}]}}]
        ),
    ),
    (
        "mssql",
        egress_option(
            to=[
                {
                    "podSelector": {
                        "matchExpressions": [{"key": "example.com/role", "operator": "In", "values": ["primary", ""]}],
                    },
                },
            ],
        ),
    ),
    (
        "mssql",
        egress_option(
            to=[{"podSelector": {"matchExpressions": [{"key": "app", "operator": "DoesNotExist", "values": []}]}}]
        ),
    ),
]

# profileDefaults.egress as a whole, as for ACCESS_SETTINGS_SAMPLES.
EGRESS_SETTINGS_SAMPLES = [
    None,
    {},
    {"options": None},
    {"options": {}},
    {"options": {"mssql": MSSQL_OPTION}},
    False,
    0,
    "",
    [],
    "mssql",
    {"options": False},
    {"options": []},
    {"options": 0},
    {"options": "mssql"},
    {"Options": {}},
    {"default": "mssql", "options": {"mssql": MSSQL_OPTION}},
]


def check_egress_options(suite: Suite) -> None:
    """
    profileDefaults.egress: direct paths to services in the cluster, handed
    to the operator as they are; refused at helm's time unless every
    option's peers are selectors, never an ipBlock, its ports are listed
    and its names are exact DNS names. A chart profile names options the
    chart has, each once, or the chart is refused.
    """

    def with_egress(value: object) -> tuple[harness.Output, list[dict]]:
        """
        The admin rendered with *value* at profileDefaults.egress, given as
        JSON.
        """
        return render_admin(options=("--set-json", f"profileDefaults.egress={json.dumps(value)}"))

    rendered, documents = render_admin()
    suite.require("the admin renders", rendered.ok, rendered.text)
    suite.check(
        "by default, no egress options",
        profile_defaults(documents)["egress"] == {"options": {}},
        json.dumps(profile_defaults(documents).get("egress")),
    )

    egress = {"options": {"mssql": MSSQL_OPTION, "cache": CACHE_OPTION}}
    rendered, documents = with_egress(egress)
    suite.require("the admin renders with egress options", rendered.ok, rendered.text)
    suite.check(
        "the egress options reach the operator as they are",
        profile_defaults(documents)["egress"] == egress,
        json.dumps(profile_defaults(documents).get("egress"), indent=2),
    )

    # Each refusal, and the words that say what is wrong.
    refused = {
        "an ipBlock peer": (
            egress_option(to=[{"ipBlock": {"cidr": "10.96.12.7/32"}}]),
            "mssql's to: a peer can't be an ipBlock: policy sees a Service's pods, not its address",
        ),
        "an option without ports": (
            egress_option(ports=None),
            "mssql needs ports: an option reaches the ports it lists, never all of them",
        ),
        "an empty list of ports": (
            egress_option(ports=[]),
            "mssql needs ports: an option reaches the ports it lists, never all of them",
        ),
        "a port without a number": (
            egress_option(ports=[{"protocol": "TCP"}]),
            "mssql's ports: each has a port, a number from 1 to 65535",
        ),
        "a named port": (
            egress_option(ports=[{"port": "tds"}]),
            "mssql's ports: each has a port, a number from 1 to 65535",
        ),
        "a wildcard name": (
            egress_option(names=["*.mssql.svc.cluster.local"]),
            "mssql's names: *.mssql.svc.cluster.local isn't an exact DNS name (no wildcards",
        ),
        "a name with a leading dot": (
            egress_option(names=[".mssql.svc.cluster.local"]),
            "isn't an exact DNS name (no wildcards",
        ),
        "an address as a name": (
            egress_option(names=["10.96.12.7"]),
            "mssql's names: 10.96.12.7 isn't an exact DNS name",
        ),
        "an option without peers": (
            egress_option(to=None),
            "mssql needs to: the NetworkPolicy peers it reaches",
        ),
        "a peer of empty selectors": (
            egress_option(to=[{"namespaceSelector": {}, "podSelector": {}}]),
            "mssql's to: a peer selects by labels (matchLabels or matchExpressions)",
        ),
        "a peer that isn't selectors": (
            egress_option(to=[{"serviceSelector": {"matchLabels": {"app": "mssql"}}}]),
            "mssql's to: a peer has namespaceSelector and podSelector, not serviceSelector",
        ),
        "a misspelt key of an option": (
            egress_option(cidr="10.96.12.7/32"),
            "mssql has cidr, but an egress option has only description, to, ports and names",
        ),
    }
    for case, (option, said) in refused.items():
        rendered, _ = with_egress({"options": {"mssql": option}})
        suite.check(f"{case} is refused", not rendered.ok and said in rendered.text, rendered.text)

    rendered, _ = with_egress({"optoins": {}})
    suite.check(
        "a misspelt key of egress is refused",
        not rendered.ok and "profileDefaults.egress has options, not optoins" in rendered.text,
        rendered.text,
    )

    check_egress_agree(suite, with_egress)

    # A chart profile's options: on its Profile when the chart has them,
    # and refused when it doesn't, twice, or not as a list of names.
    options = ("--set-json", f"profileDefaults.egress={json.dumps(egress)}")
    rendered, profiles = profiles_rendered(
        "profiles[0].name=ryans",
        "profiles[0].egress[0]=mssql",
        "profiles[0].egress[1]=cache",
        options=options,
    )
    suite.check(
        "a chart profile names egress options",
        rendered.ok and profiles[0]["spec"].get("egress") == ["mssql", "cache"],
        rendered.text,
    )

    rendered, profiles = profiles_rendered("profiles[0].name=ryans", options=options)
    suite.check(
        "a chart profile that names none has none",
        rendered.ok and "egress" not in profiles[0]["spec"],
        rendered.text,
    )

    refused_profiles = {
        "naming an option the chart doesn't have": (
            ("profiles[0].egress[0]=postgres",),
            options,
            "profiles: ryans's egress postgres isn't one of profileDefaults.egress.options (cache, mssql)",
        ),
        "naming an option, on a chart without any": (
            ("profiles[0].egress[0]=mssql",),
            (),
            "profiles: ryans's egress mssql isn't one of profileDefaults.egress.options (none)",
        ),
        "naming an option twice": (
            ("profiles[0].egress[0]=mssql", "profiles[0].egress[1]=mssql"),
            options,
            "profiles: ryans's egress names mssql twice",
        ),
        "giving a name rather than a list": (
            ("profiles[0].egress=mssql",),
            options,
            "profiles: ryans's egress is a list of egress options' names, e.g. [mssql]",
        ),
        "naming an option of digits, as a number": (
            ("profiles[0].egress[0]=123",),
            options,
            "profiles: ryans's egress lists options' names, as text: 123 isn't",
        ),
    }
    for case, (settings, helm_options, said) in refused_profiles.items():
        rendered, _ = profiles_rendered("profiles[0].name=ryans", *settings, options=helm_options)
        suite.check(
            f"a chart profile {case} is refused",
            not rendered.ok and said in rendered.text,
            rendered.text,
        )


def check_egress_agree(suite: Suite, with_egress) -> None:
    """
    The chart's checks of profileDefaults.egress and the operator's agree:
    on each option in ``EGRESS_OPTION_SAMPLES``
    (``manifests.egress_option_problem``) and on each value of the whole in
    ``EGRESS_SETTINGS_SAMPLES`` (``manifests.egress_settings_problem``).
    The chart renders exactly those the operator finds nothing wrong with.
    *with_egress* renders the admin with a value at profileDefaults.egress.
    """
    sys.path[:0] = [str(ROOT / "cli"), str(ROOT / "admin")]
    from hardcode_admin import manifests

    for name, settings in EGRESS_OPTION_SAMPLES:
        rendered, _ = with_egress({"options": {name: settings}})
        problem = manifests.egress_option_problem(name, settings)
        suite.check(
            f"the chart and the operator agree on egress option {json.dumps(name)} {json.dumps(settings)}",
            rendered.ok == (problem == ""),
            f"the chart {'renders' if rendered.ok else 'refuses'} it; the operator says {problem!r}\n{rendered.text}",
        )

    for sample in EGRESS_SETTINGS_SAMPLES:
        rendered, documents = with_egress(sample)

        # What the operator would have, as for access's samples.
        if rendered.ok:
            given = profile_defaults(documents)
        elif isinstance(sample, dict):
            merged = {"options": {}, **sample}
            given = {"egress": {key: value for key, value in merged.items() if value is not None}}
        else:
            given = {"egress": sample}

        problem = manifests.egress_settings_problem(given)
        suite.check(
            f"the chart and the operator agree on egress {json.dumps(sample)}",
            rendered.ok == (problem == ""),
            f"the chart {'renders' if rendered.ok else 'refuses'} it; the operator says {problem!r}",
        )


# A chart profile with every field of a Profile's spec: the values the
# sample-maker (spec_sample) can't make from the CRD's schema alone, by
# field. A string with a pattern needs one here, as does a list of them, so
# that the sample is one the CRD takes.
SPEC_SAMPLES = {
    "allowlist": "# A profile's own\nexample.com\ngithub.com/team-a/app.git   rw\noff pypi.org\n",
    "access": "ryan",
    "egress": ["mssql"],
    "vscodeHost": "team-a.code.example.com",
    "extensions": ["eamodio.gitlens", "ms-python.black-formatter"],
    "packages": ["jq", "postgresql-client"],
    "forwards": [{"name": "django", "port": 9000}, {"name": "app", "enabled": False}],
    "resources": {"requests": {"cpu": "500m", "memory": "2Gi"}, "limits": {"memory": "12Gi"}},
    "dockerResources": {"requests": {"cpu": "200m", "memory": "512Mi"}, "limits": {"memory": "6Gi"}},
    "env": {"EDITOR": "vim", "TEAM": "a"},
    "envFrom": [{"secret": "team-a-dev"}, {"secret": "team-a.tokens"}],
    "setup": 'if ! command -v vault >/dev/null; then\n  echo "installing: $HOME"\nfi\n',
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

    # The options the sample names, so that the chart takes them.
    values = {
        "profileDefaults": {
            "access": {"options": {SPEC_SAMPLES["access"]: {"description": "Ryan only"}}},
            "egress": {"options": {name: MSSQL_OPTION for name in SPEC_SAMPLES["egress"]}},
        },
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

    suite.section("a profile's setup script")
    check_setup(suite)

    suite.section("forwards")
    check_forwards(suite)

    suite.section("who may reach a VS Code pod")
    check_ingress_from(suite)

    suite.section("access options")
    check_access_options(suite)

    suite.section("egress options")
    check_egress_options(suite)

    suite.section("declarative mode")
    check_declarative(suite)

    suite.section("the chart's shared allowlist")
    check_shared_allowlist(suite)

    suite.section("a chart profile's spec, as given")
    check_profile_passthrough(suite)

    suite.section("github:OWNER/REPO in the chart's lists")
    check_github_lines(suite)


if __name__ == "__main__":
    harness.main("helm", run_checks)
