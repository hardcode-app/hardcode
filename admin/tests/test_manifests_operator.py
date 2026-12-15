"""
Tests for what a Profile renders into (hardcode_admin.manifests) and for the
operator that applies it (hardcode_admin.operator), against a fake API server.
"""

import base64
import dataclasses
import http.client
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

from hardcode_admin import manifests, operator, shared
from hardcode_admin.operator import Operator, _status_only, allowlist_hash, generate_ca, profiles_path
from hardcode_cli import allowlist, langs, prune

from .helpers import VALUES, FakeK8s, chart_defaults, profile, ready_pod

REPO = Path(__file__).resolve().parent.parent.parent
PROFILES = profiles_path("test")
STATEFULSETS = "/apis/apps/v1/namespaces/test/statefulsets"
DEPLOYMENTS = "/apis/apps/v1/namespaces/test/deployments"
CONFIGMAPS = "/api/v1/namespaces/test/configmaps"
SECRETS = "/api/v1/namespaces/test/secrets"
INGRESSES = "/apis/networking.k8s.io/v1/namespaces/test/ingresses"
STS = f"{STATEFULSETS}/p3-vscode"

SERVICES = "/api/v1/namespaces/test/services"
NETWORK_POLICIES = "/apis/networking.k8s.io/v1/namespaces/test/networkpolicies"

# The chart's vscodeHostTemplate, and one that makes no host of a 32
# character name (its first part would be 73 characters).
HOST_TEMPLATE = "hardcode-{name}.example.com"
LONG_HOST_TEMPLATE = "{name}-" + "x" * 40 + ".example.com"

# The chart's forwardHostTemplate.
FORWARD_TEMPLATE = "{forward}-{name}.dev.example.com"


def find(objects, kind, name=None):
    """
    The first rendered object of *kind* (and *name*, when given).
    """
    return next(obj for obj in objects if obj["kind"] == kind and (name is None or obj["metadata"]["name"] == name))


def env_of(container):
    """
    A container's environment as a dict of name to value.
    """
    return {variable["name"]: variable.get("value") for variable in container["env"]}


def pod_spec(obj):
    return obj["spec"]["template"]["spec"]


def containers_of(objects):
    """
    Every container and init container in the rendered pods, by (the
    workload's name, the container's name), as a dict to the container.
    """
    found = {}

    for obj in objects:
        if obj["kind"] not in ("Deployment", "StatefulSet"):
            continue

        spec = pod_spec(obj)
        for container in spec.get("initContainers", []) + spec["containers"]:
            found[(obj["metadata"]["name"], container["name"])] = container

    return found


class EffectiveSpecTests(unittest.TestCase):
    def test_defaults_and_overrides(self):
        spec = manifests.effective_spec(
            profile("p", {"image": "mine:1", "docker": {"enabled": False}, "home": {"size": "50Gi"}}),
            chart_defaults({"image": "default:1", "home": {"size": "", "storageClass": "fast"}}),
        )

        self.assertEqual(spec["image"], "mine:1")
        self.assertEqual(spec["home"], {"size": "50Gi", "storageClass": "fast"})
        self.assertFalse(spec["docker"]["enabled"])
        self.assertTrue(spec["docker"]["privileged"])
        self.assertEqual(spec["squidResources"], manifests.SQUID_RESOURCES)
        self.assertEqual(
            manifests.effective_spec({"metadata": {"name": "x"}}, chart_defaults())["image"],
            "hardcode-vscode:latest",
        )

    def test_empty_strings_mean_inherit(self):
        spec = manifests.effective_spec(
            profile("p", {"image": "", "vscodeHost": "", "home": {"size": ""}}),
            chart_defaults({"image": "default:1", "home": {"size": ""}}),
        )

        self.assertEqual((spec["image"], spec["vscodeHost"], spec["home"]["size"]), ("default:1", "", "20Gi"))

    def test_languages_and_extensions(self):
        def languages(spec, defaults=None):
            return manifests.effective_spec(profile("p", spec), chart_defaults(defaults))["languages"]

        self.assertEqual(languages({}), list(langs.LANGS), "a profile that doesn't choose has them all")
        self.assertEqual(languages({}, {"languages": []}), list(langs.LANGS), "an empty chart default means all")
        self.assertEqual(languages({}, {"languages": ["go", "python"]}), ["python", "go"], "the chart's default")
        self.assertEqual(
            languages({"languages": ["docker", "rust", "cobol"]}, {"languages": ["go"]}),
            ["rust", "docker"],
            "the profile's own, in catalogue order, without keys the catalogue doesn't know",
        )
        self.assertEqual(languages({"languages": []}, {"languages": ["go"]}), [], "an empty list of its own is none")

        self.assertEqual(manifests.effective_spec(profile("p"), chart_defaults())["extensions"], [])
        self.assertEqual(
            manifests.effective_spec(profile("p", {"extensions": ["eamodio.gitlens"]}), chart_defaults())["extensions"],
            ["eamodio.gitlens"],
        )

    def test_packages(self):
        def packages(spec):
            return manifests.effective_spec(profile("p", spec), chart_defaults())["packages"]

        self.assertEqual(packages({}), [])
        self.assertEqual(packages({"packages": ["jq", "postgresql-client", "jq"]}), ["jq", "postgresql-client"])
        self.assertEqual(
            packages({"packages": ["jq", "Bad_Name", "x; rm -rf /", 7]}),
            ["jq"],
            "only package names, as the CRD has it, ever reach the container",
        )

    def test_every_container_keeps_a_memory_limit(self):
        spec = manifests.effective_spec(profile("p"), chart_defaults({"resources": None, "dockerResources": None}))
        self.assertEqual(spec["resources"], manifests.VSCODE_RESOURCES)
        self.assertEqual(spec["dockerResources"], manifests.DOCKER_RESOURCES)

        spec = manifests.effective_spec(
            profile("p", {"resources": {"requests": {"cpu": "2"}, "limits": {"cpu": "4"}}}),
            chart_defaults({"resources": None, "dockerResources": {"limits": {"memory": "16Gi"}}}),
        )
        self.assertEqual(
            spec["resources"],
            {"requests": {"cpu": "2"}, "limits": {"cpu": "4", "memory": "8Gi"}},
            "an override without a memory limit gets the default one",
        )
        self.assertEqual(spec["dockerResources"]["limits"]["memory"], "16Gi")
        self.assertEqual(manifests.with_memory_limit("junk", manifests.SQUID_RESOURCES)["limits"]["memory"], "512Mi")

    def test_compose_and_the_chart_pin_the_same_images(self):
        # Dependabot moves each pair together: CoreDNS in compose.yaml's
        # "image:" line, and Docker's image in the FROM line of the Docker
        # sidecar's Dockerfile, which Compose builds HardCode's image on; and
        # the chart's values keys named "image".
        compose = (REPO / "compose.yaml").read_text(encoding="utf-8")
        sidecar = (REPO / "images" / "docker" / "Dockerfile").read_text(encoding="utf-8")
        chart = chart_defaults()

        pinned = {
            "coredns": re.search(r"^ +image: (coredns/coredns:\S+)$", compose, re.MULTILINE),
            "docker": re.search(r"^FROM (docker:\S+)$", sidecar, re.MULTILINE),
        }
        for key, found in pinned.items():
            with self.subTest(image=key):
                self.assertIsNotNone(found, f"no {key} image pinned")
                self.assertEqual(
                    chart[key]["image"],
                    found.group(1),
                    f"the chart's profileDefaults.{key}.image follows it",
                )

    def test_the_operator_has_no_images_of_its_own(self):
        for key in ("docker", "coredns"):
            with self.subTest(image=key):
                chart = chart_defaults({key: {"image": ""}})

                with self.assertRaisesRegex(ValueError, rf"no {key}\.image: neither the profile's spec nor the chart"):
                    manifests.render(profile("p"), chart, {"caCert": "C", "allowlistHash": "h"})

        own = manifests.effective_spec(profile("p", {"docker": {"image": "mine:1"}}), chart_defaults())
        self.assertEqual(own["dockerImage"], "mine:1", "a profile can name its own")

    def test_a_profile_without_a_memory_limit_inherits_the_charts(self):
        spec = manifests.effective_spec(
            profile("p", {"resources": {"requests": {"memory": "12Gi"}}}),
            chart_defaults()
            | {
                "resources": {"requests": {"memory": "1Gi"}, "limits": {"memory": "16Gi"}},
                "dockerResources": {"requests": {"cpu": "1"}},
            },
        )

        self.assertEqual(
            spec["resources"],
            {"requests": {"memory": "12Gi"}, "limits": {"memory": "16Gi"}},
            "the chart's default limit, not the built-in 8Gi",
        )
        self.assertEqual(
            spec["dockerResources"],
            {"requests": {"cpu": "1"}, "limits": {"memory": "4Gi"}},
            "a chart default without a limit falls back to the built-in one",
        )

    def test_quantities(self):
        self.assertEqual(manifests.quantity_bytes("20Gi"), 20 * 2**30)
        self.assertEqual(manifests.quantity_bytes("500M"), 500 * 10**6)
        self.assertEqual(manifests.quantity_bytes("1.5Ti"), 1.5 * 2**40)
        self.assertEqual(manifests.quantity_bytes("1024"), 1024)
        self.assertLess(manifests.quantity_bytes("20Gi"), manifests.quantity_bytes("50Gi"))

        for size in ("20Gi", "500Mi", "1.5T", "1024"):
            self.assertTrue(manifests.is_quantity(size), size)
        for size in ("50GB", "20 Gi", "Gi", "", "-1Gi"):
            self.assertFalse(manifests.is_quantity(size), size)

    def test_names_and_paths(self):
        names = manifests.Names("team-a")
        self.assertEqual(
            (
                names.squid,
                names.dns,
                names.vscode,
                names.vscode_pod,
                names.token,
                names.proxy_ca,
                names.extensions,
                names.pvc("home"),
            ),
            (
                "team-a-squid",
                "team-a-dns",
                "team-a-vscode",
                "team-a-vscode-0",
                "team-a-vscode-token",
                "team-a-proxy-ca",
                "team-a-vscode-extensions",
                "home-team-a-vscode-0",
            ),
        )

        secret = {"apiVersion": "v1", "kind": "Secret", "metadata": {"namespace": "ns", "name": "s"}}
        self.assertEqual(manifests.path_for(secret), "/api/v1/namespaces/ns/secrets/s")

        statefulset = {"apiVersion": "apps/v1", "kind": "StatefulSet", "metadata": {"namespace": "ns", "name": "d"}}
        self.assertEqual(manifests.path_for(statefulset), "/apis/apps/v1/namespaces/ns/statefulsets/d")

        self.assertEqual(
            manifests.collection_path("ns", "networking.k8s.io/v1", "Ingress"),
            "/apis/networking.k8s.io/v1/namespaces/ns/ingresses",
        )


class ResourcesTests(unittest.TestCase):
    """
    Each container's resources: the operator's own by default, the chart's
    and a profile's blocks instead, and nothing at all on a cluster whose
    chart switches the operator's own off.
    """

    CTX = {"dnsClusterIP": "10.96.0.5", "caCert": "CERT", "allowlistHash": "h", "tokenHash": "t"}

    # Every container a profile's pods have, with Docker on, and the
    # profileDefaults key each one's resources come from.
    CONTAINERS = {
        ("p-squid", "render-allowlist"): "renderAllowlistResources",
        ("p-squid", "squid"): "squidResources",
        ("p-coredns", "render-allowlist"): "renderAllowlistResources",
        ("p-coredns", "coredns"): "corednsResources",
        ("p-vscode", "chown-volumes"): "chownVolumesResources",
        ("p-vscode", "seed-home"): "seedHomeResources",
        ("p-vscode", "vscode"): "resources",
        ("p-vscode", "docker"): "dockerResources",
    }

    BUILT_IN = {
        "resources": manifests.VSCODE_RESOURCES,
        "dockerResources": manifests.DOCKER_RESOURCES,
        "squidResources": manifests.SQUID_RESOURCES,
        "corednsResources": manifests.COREDNS_RESOURCES,
        "renderAllowlistResources": manifests.RENDER_RESOURCES,
        "chownVolumesResources": manifests.CHOWN_RESOURCES,
        "seedHomeResources": manifests.SEED_RESOURCES,
    }

    def chart_without_resources(self, blocks=None):
        """
        The chart's defaults with the operator's own resources switched off
        and the blocks values.yaml sets given as null, which Helm leaves out;
        with *blocks* besides.
        """
        defaults = chart_defaults({"builtInResources": False})
        del defaults["resources"]
        del defaults["dockerResources"]

        return {**defaults, **(blocks or {})}

    def resources_by_container(self, spec, defaults):
        """
        Each container's resources in the pods *spec* and *defaults* render.
        """
        objects = manifests.render(profile("p", spec), defaults, self.CTX)

        return {name: container.get("resources") for name, container in containers_of(objects).items()}

    def test_by_default_every_container_has_the_operators_own(self):
        found = self.resources_by_container({}, chart_defaults())

        self.assertEqual(set(found), set(self.CONTAINERS), "every container, init containers included")
        for name, key in self.CONTAINERS.items():
            with self.subTest(container=name):
                self.assertEqual(found[name], self.BUILT_IN[key])

    def test_switched_off_and_nothing_configured_no_container_has_any(self):
        found = self.resources_by_container({}, self.chart_without_resources())

        self.assertEqual(set(found), set(self.CONTAINERS))
        for name in self.CONTAINERS:
            with self.subTest(container=name):
                self.assertEqual(found[name], {}, "no requests and no limits, CPU or memory")

    def test_each_block_lands_on_its_container(self):
        # A block of its own for each key: CPU and memory, requests and
        # limits, each value different, so that a block on the wrong
        # container shows.
        blocks = {}
        for number, key in enumerate(self.BUILT_IN, start=1):
            blocks[key] = {
                "requests": {"cpu": f"{number}01m", "memory": f"{number}02Mi"},
                "limits": {"cpu": f"{number}03m", "memory": f"{number}04Mi"},
            }

        for switch in (True, False):
            with self.subTest(builtInResources=switch):
                defaults = chart_defaults({"builtInResources": switch, **blocks})
                found = self.resources_by_container({}, defaults)

                for name, key in self.CONTAINERS.items():
                    self.assertEqual(found[name], blocks[key], f"{name} takes profileDefaults.{key}")

    def test_switched_off_blocks_are_used_as_given(self):
        defaults = self.chart_without_resources(
            {
                "squidResources": {"requests": {"cpu": "1"}},
                "resources": {"requests": {"memory": "2Gi"}, "limits": {"memory": "16Gi"}},
                "dockerResources": {"limits": {"memory": "6Gi"}},
                "seedHomeResources": "junk",
            }
        )
        found = self.resources_by_container(
            {"resources": {"limits": {"cpu": "2"}}, "dockerResources": {}},
            defaults,
        )

        self.assertEqual(found[("p-squid", "squid")], {"requests": {"cpu": "1"}}, "no memory limit is added")
        self.assertEqual(
            found[("p-vscode", "vscode")],
            {"limits": {"cpu": "2"}},
            "the profile's own, without the chart's memory limit",
        )
        self.assertEqual(found[("p-vscode", "docker")], {}, "a profile's empty block is none, not the chart's")
        self.assertEqual(found[("p-vscode", "seed-home")], {}, "a block that isn't one is none")
        self.assertEqual(found[("p-coredns", "coredns")], {})

    def test_only_the_chart_and_only_false_switches_them_off(self):
        self.assertTrue(manifests.built_in_resources(None))
        self.assertTrue(manifests.built_in_resources({}))
        self.assertTrue(manifests.built_in_resources({"builtInResources": "false"}), "only a real false")
        self.assertFalse(manifests.built_in_resources({"builtInResources": False}))

        spec = manifests.effective_spec(profile("p", {"builtInResources": False}), chart_defaults())
        self.assertEqual(spec["squidResources"], manifests.SQUID_RESOURCES, "a profile can't switch them off")

    def test_values_yaml_shows_the_operators_own(self):
        # values.yaml shows the blocks it leaves unset, commented out, with
        # the operator's values: they must be those.
        lines = VALUES.read_text(encoding="utf-8").splitlines()
        shown = {}

        for index, line in enumerate(lines):
            match = re.match(r"^  # (\w+Resources):$", line)
            if not match:
                continue

            block = []
            for following in lines[index + 1 :]:
                if not following.startswith("  #   "):
                    break
                block.append(following[len("  # ") :])

            shown[match.group(1)] = yaml.safe_load("\n".join(block))

        unset = {key: value for key, value in self.BUILT_IN.items() if key not in ("resources", "dockerResources")}
        self.assertEqual(shown, unset)
        self.assertEqual(chart_defaults()["resources"], manifests.VSCODE_RESOURCES)
        self.assertEqual(chart_defaults()["dockerResources"], manifests.DOCKER_RESOURCES)
        self.assertIs(chart_defaults()["builtInResources"], True)


class RenderTests(unittest.TestCase):
    CTX = {"dnsClusterIP": "10.96.0.5", "caCert": "CERT", "allowlistHash": "h", "tokenHash": "t"}

    def test_full_sandbox_with_owner_references(self):
        objects = manifests.render(
            profile("p1", {"vscodeHost": "p1.example.com"}),
            chart_defaults({"image": "reg/vscode:1", "ingressClassName": "nginx", "ingressTLSSecret": "wild"}),
            self.CTX,
        )

        self.assertEqual(
            [f"{obj['kind']}/{obj['metadata']['name']}" for obj in objects],
            [
                "ConfigMap/p1-allowlist",
                "ConfigMap/p1-vscode-extensions",
                "ConfigMap/p1-proxy-ca-cert",
                "ConfigMap/p1-coredns",
                "Service/p1-squid",
                "Service/p1-dns",
                "Service/p1-vscode",
                "NetworkPolicy/p1-vscode",
                "NetworkPolicy/p1-squid",
                "NetworkPolicy/p1-coredns",
                "Deployment/p1-squid",
                "Deployment/p1-coredns",
                "StatefulSet/p1-vscode",
                "Ingress/p1-vscode",
            ],
            "isolation before workloads, the Ingress last",
        )
        for obj in objects:
            self.assertEqual(obj["metadata"]["ownerReferences"][0]["uid"], "u1")
            self.assertEqual(obj["metadata"]["namespace"], "test")

        for obj in objects:
            if obj["kind"] in ("Deployment", "StatefulSet"):
                self.assertIs(
                    pod_spec(obj)["automountServiceAccountToken"],
                    False,
                    f"{obj['metadata']['name']}: no cluster credentials in a sandbox pod",
                )
            if obj["kind"] == "Deployment":
                self.assertEqual(
                    obj["spec"]["strategy"],
                    {"type": "Recreate"},
                    "the old policy pod goes before the new one starts",
                )

        # The VS Code container: its daemon beside it, its DNS, its limits, its volumes.
        statefulset = find(objects, "StatefulSet")
        pod = pod_spec(statefulset)
        vscode, docker = pod["containers"]

        env = env_of(vscode)
        self.assertEqual((env["ENABLE_DOCKER"], env["DOCKER_HOST"]), ("true", "tcp://localhost:2376"))
        self.assertEqual(env["HTTPS_PROXY"], "http://p1-squid.test.svc.cluster.local:3128")
        self.assertEqual(pod["dnsConfig"]["nameservers"], ["10.96.0.5"])
        self.assertEqual([vscode["name"], docker["name"]], ["vscode", "docker"])
        self.assertEqual(vscode["image"], "reg/vscode:1")
        self.assertEqual(vscode["resources"]["limits"]["memory"], "8Gi")
        self.assertEqual(docker["resources"]["limits"]["memory"], "4Gi", "the sidecar is capped too")

        self.assertEqual(statefulset["spec"]["persistentVolumeClaimRetentionPolicy"]["whenDeleted"], "Delete")
        self.assertEqual(
            [claim["metadata"]["name"] for claim in statefulset["spec"]["volumeClaimTemplates"]],
            ["home", "shared", "docker-data"],
        )
        self.assertEqual(
            statefulset["spec"]["template"]["metadata"]["annotations"], {"hardcode-app.github.io/token-hash": "t"}
        )

        chown, seed = pod["initContainers"]
        self.assertEqual(chown["name"], "chown-volumes", "the volumes are their user's before anything uses them")
        self.assertEqual(
            (seed["name"], seed["image"], seed["command"][-2:]),
            ("seed-home", "reg/vscode:1", ["/home/dev", "/mnt/home"]),
        )
        self.assertIn("cp -a", seed["command"][2])

        # The Ingress, with the chart's class and TLS secret.
        ingress = find(objects, "Ingress")
        self.assertEqual(ingress["spec"]["rules"][0]["host"], "p1.example.com")
        self.assertEqual(ingress["spec"]["ingressClassName"], "nginx")
        self.assertEqual(ingress["spec"]["tls"][0]["secretName"], "wild")

        # The DNS Service keeps the address it was given; squid is capped,
        # and its renderer answers for the proxy's own name.
        self.assertEqual(find(objects, "Service", "p1-dns")["spec"]["clusterIP"], "10.96.0.5")

        squid_pod = pod_spec(find(objects, "Deployment", "p1-squid"))
        self.assertEqual(env_of(squid_pod["initContainers"][0])["EXTRA_ZONES"], "p1-squid.test.svc.cluster.local")
        self.assertEqual(
            squid_pod["containers"][0]["resources"]["limits"]["memory"],
            "512Mi",
            "the proxy is memory-capped",
        )

    def test_suspended_without_docker_policy_or_ingress(self):
        objects = manifests.render(
            profile("p2", {"suspended": True, "docker": {"enabled": False}, "networkPolicy": {"enabled": False}}),
            chart_defaults(),
            {"caCert": "C", "allowlistHash": "h"},
        )

        statefulset = find(objects, "StatefulSet")
        containers = pod_spec(statefulset)["containers"]
        self.assertEqual(statefulset["spec"]["replicas"], 0)
        self.assertEqual([container["name"] for container in containers], ["vscode"])

        env = env_of(containers[0])
        self.assertEqual(env["ENABLE_DOCKER"], "false")
        self.assertNotIn("DOCKER_HOST", env, "no daemon, no DOCKER_* pointing at one")

        self.assertEqual(
            [claim["metadata"]["name"] for claim in statefulset["spec"]["volumeClaimTemplates"]],
            ["home", "shared", "docker-data"],
            "the claim set never depends on the sidecar",
        )
        self.assertFalse(any(obj["kind"] in ("NetworkPolicy", "Ingress") for obj in objects))
        self.assertTrue(all(obj["spec"]["replicas"] == 0 for obj in objects if obj["kind"] == "Deployment"))

        # Before the DNS Service has an address, nothing resolves.
        self.assertNotIn("clusterIP", find(objects, "Service", "p2-dns")["spec"])
        self.assertEqual(pod_spec(statefulset)["dnsConfig"]["nameservers"], ["127.0.0.1"])

    def test_existing_claims_are_kept_verbatim(self):
        current = manifests.claim_templates(manifests.effective_spec(profile("p2"), chart_defaults()))

        objects = manifests.render(
            profile("p2", {"home": {"size": "50Gi"}}),
            chart_defaults(),
            {**self.CTX, "existingClaims": current},
        )

        self.assertEqual(
            find(objects, "StatefulSet")["spec"]["volumeClaimTemplates"],
            current,
            "immutable on the API: a size change goes to the PVC instead",
        )

    def test_token_change_rolls_the_vscode(self):
        def template(token_hash):
            objects = manifests.render(profile("p"), chart_defaults(), {**self.CTX, "tokenHash": token_hash})
            return find(objects, "StatefulSet")["spec"]["template"]

        self.assertNotEqual(template("before"), template("after"))

    def wanted(self, spec, defaults=None):
        """
        The extension list a profile's ConfigMap hands its VS Code container.
        """
        objects = manifests.render(profile("p", spec), chart_defaults(defaults), self.CTX)
        return find(objects, "ConfigMap", "p-vscode-extensions")["data"]

    def test_the_extension_list_is_its_languages_and_its_own(self):
        spec = {"languages": ["python", "codex_cli"], "extensions": ["eamodio.gitlens", "foo.bar"]}

        data = self.wanted(spec)
        self.assertEqual(
            data, {"wanted": langs.extension_list(["python", "codex_cli"], ["eamodio.gitlens", "foo.bar"])}
        )
        self.assertIn("openai.chatgpt\n", data["wanted"], "the Codex CLI brings its extension")
        self.assertTrue(data["wanted"].endswith(f"{langs.EXTENSION_LIST_END}\n"), "a complete list")

        # Without languages of its own: the chart's default, or every one.
        self.assertEqual(self.wanted({}, {"languages": ["go"]}), {"wanted": langs.extension_list(["go"], [])})
        self.assertEqual(self.wanted({}), {"wanted": langs.extension_list(list(langs.LANGS), [])})
        self.assertEqual(self.wanted({"languages": []}), {"wanted": langs.extension_list([], [])}, "core only")

    def test_the_extension_list_is_mounted_as_a_directory(self):
        objects = manifests.render(profile("p", {"extensions": ["eamodio.gitlens"]}), chart_defaults(), self.CTX)
        pod = pod_spec(find(objects, "StatefulSet"))
        vscode = pod["containers"][0]

        mount = next(mount for mount in vscode["volumeMounts"] if mount["name"] == "extensions")
        self.assertEqual(
            mount,
            {"name": "extensions", "mountPath": "/etc/hardcode/extensions", "readOnly": True},
            "a directory: the kubelet updates it in a running pod, which it never does for a subPath",
        )
        volume = next(volume for volume in pod["volumes"] if volume["name"] == "extensions")
        self.assertEqual(volume, {"name": "extensions", "configMap": {"name": "p-vscode-extensions"}})

        env = env_of(vscode)
        self.assertEqual(
            [name for name in env if name.startswith("INSTALL_") or name == "VSCODE_EXTENSIONS"],
            [],
            "the list isn't in the environment, where a change would restart the pod",
        )

    def test_a_profiles_own_variable_wins_without_a_duplicate(self):
        own = {"HTTP_PROXY": "http://mine:3128", "PIP_CERT": "", "VSCODE_DEFAULT_FOLDER": "/shared"}
        spec = {"languages": ["python"], "env": own}
        vscode = pod_spec(find(manifests.render(profile("p", spec), chart_defaults(), self.CTX), "StatefulSet"))[
            "containers"
        ][0]
        names = [variable["name"] for variable in vscode["env"]]

        # Ours (the proxy, the CA bundle) and the profile's alike:
        # server-side apply refuses a variable twice.
        self.assertEqual(sorted(set(names)), sorted(names))
        for name, value in own.items():
            self.assertEqual(env_of(vscode)[name], value, name)

    def test_new_languages_and_extensions_leave_the_pod_alone(self):
        def rendered(spec):
            objects = manifests.render(profile("p", spec), chart_defaults(), self.CTX)
            return find(objects, "StatefulSet")["spec"]["template"], self.wanted(spec)

        before, before_list = rendered({"languages": ["python"]})

        for change in ({"languages": ["python", "go"]}, {"languages": ["python"], "extensions": ["eamodio.gitlens"]}):
            after, after_list = rendered(change)
            self.assertEqual(
                after,
                before,
                f"{change}: the pod template is the same, so the VS Code container keeps running",
            )
            self.assertNotEqual(after_list, before_list, f"{change}: the change goes into its extension list")

    def test_the_vscode_container_installs_the_packages_as_it_starts(self):
        def template(spec):
            return find(manifests.render(profile("p", spec), chart_defaults(), self.CTX), "StatefulSet")["spec"][
                "template"
            ]

        # None: no variable, and the pod is as it always was.
        without = template({"languages": ["python"]})
        self.assertNotIn("HARDCODE_PACKAGES", env_of(without["spec"]["containers"][0]))

        # The image is shared: the entrypoint installs them at every start,
        # so a change rolls the pod.
        with_packages = template({"languages": ["python"], "packages": ["jq", "postgresql-client"]})
        vscode = with_packages["spec"]["containers"][0]
        self.assertEqual(env_of(vscode)["HARDCODE_PACKAGES"], "jq postgresql-client")
        self.assertNotEqual(with_packages, without)

        # The sidecar has nothing to install.
        docker = with_packages["spec"]["containers"][1]
        self.assertNotIn("HARDCODE_PACKAGES", env_of(docker))


@unittest.skipUnless(shutil.which("openssl"), "needs openssl")
class LanTests(unittest.TestCase):
    """
    Names on the network (a profile's lan lines): off unless the chart says
    so and lists the cluster's own ranges, and then one egress rule each, to
    that one address.
    """

    CTX = RenderTests.CTX
    ALLOWLIST = """\
gitlab.example.com:22222 ssh
registry.example.com/v2
lan gitlab.example.com 192.168.71.200
lan registry.example.com fd00::10
lan unused.example.com 192.168.71.201
lan pods.example.com 10.244.1.5
"""

    def render(self, lan=None, allowlist=ALLOWLIST):
        """
        The objects a profile with *allowlist* renders to, on a chart with
        *lan* as its profileDefaults.lan.
        """
        defaults = chart_defaults({"lan": lan} if lan is not None else {})
        return manifests.render(profile("p", {"allowlist": allowlist}), defaults, self.CTX)

    def squid_egress(self, objects):
        return find(objects, "NetworkPolicy", "p-squid")["spec"]["egress"]

    def proxy_allowlist(self, objects):
        return find(objects, "ConfigMap", "p-allowlist")["data"]["allowlist.txt"]

    def test_off_by_default_the_operator_ignores_every_pin(self):
        objects = self.render()

        self.assertEqual(len(self.squid_egress(objects)), 2, "the internet and the cluster's DNS, nothing more")
        self.assertNotIn("lan ", self.proxy_allowlist(objects))
        self.assertFalse(manifests.lan_settings(chart_defaults())["enabled"])

    def test_without_the_clusters_ranges_every_pin_is_ignored_as_when_off(self):
        objects = self.render({"enabled": True, "clusterRanges": []})

        self.assertEqual(len(self.squid_egress(objects)), 2, "no pin gets a way out")
        self.assertNotIn("\nlan ", self.proxy_allowlist(objects))

        spec = manifests.effective_spec(
            profile("p", {"allowlist": self.ALLOWLIST}),
            chart_defaults({"lan": {"enabled": True}}),
        )
        self.assertEqual({pin["ignored"] for pin in spec["lan"]["pins"]}, {manifests.LAN_NO_CLUSTER_RANGES})
        self.assertEqual(manifests.lan_off(spec["lan"]), manifests.LAN_NO_CLUSTER_RANGES)
        self.assertIn("profileDefaults.lan.clusterRanges first", manifests.LAN_NO_CLUSTER_RANGES)

    def test_the_renderer_gets_the_clusters_ranges_and_no_devnet(self):
        objects = self.render({"enabled": True, "clusterRanges": ["10.244.0.0/16", "10.96.0.0/12"]})
        squid = find(objects, "Deployment", "p-squid")["spec"]["template"]["spec"]
        env = env_of(squid["initContainers"][0])

        self.assertEqual(env["CLUSTER_RANGES"], "10.244.0.0/16 10.96.0.0/12")
        self.assertEqual(env["DEVNET_SUBNET"], "", "a cluster has no devnet: not Compose's default either")

        # A pin into Compose's default devnet is no problem on a cluster.
        pins = manifests.effective_pins(
            "lan box.example.com 172.31.253.7\n",
            "",
            {"enabled": True, "clusterRanges": ["10.244.0.0/16"]},
        )
        self.assertEqual([(pin["problem"], pin["ignored"]) for pin in pins], [("", "")])

    def test_the_operator_never_tests_for_this_computer(self):
        # The bind test (a socket bound to the address) would test the
        # operator's own pod, not anyone's computer: it is the command's.
        allowlist = self.ALLOWLIST + "lan nas.example.com 192.168.1.5\n"

        with mock.patch("socket.socket", side_effect=AssertionError("a bind test")) as tested:
            objects = self.render({"enabled": True, "clusterRanges": ["10.244.0.0/16"]}, allowlist)

        tested.assert_not_called()
        self.assertIn("\nlan nas.example.com 192.168.1.5\n", self.proxy_allowlist(objects))

    def test_a_profile_cant_switch_it_on(self):
        spec = manifests.effective_spec(
            profile("p", {"allowlist": self.ALLOWLIST, "lan": {"enabled": True}}), chart_defaults()
        )

        self.assertFalse(spec["lan"]["enabled"])

    def test_on_each_pin_its_entries_use_gets_one_address_on_their_ports(self):
        objects = self.render({"enabled": True, "clusterRanges": ["10.244.0.0/16", "10.96.0.0/12"]})
        rules = self.squid_egress(objects)[2:]

        self.assertEqual(
            rules,
            [
                {
                    "to": [{"ipBlock": {"cidr": "192.168.71.200/32"}}],
                    "ports": [{"port": 22222, "protocol": "TCP"}],
                },
                {
                    "to": [{"ipBlock": {"cidr": "fd00::10/128"}}],
                    "ports": [{"port": 80, "protocol": "TCP"}, {"port": 443, "protocol": "TCP"}],
                },
            ],
            "no rule for a pin no entry uses, nor for one in the cluster's ranges",
        )

        rendered = self.proxy_allowlist(objects)
        self.assertIn("\nlan gitlab.example.com 192.168.71.200\n", rendered)
        self.assertIn("\nlan unused.example.com 192.168.71.201\n", rendered)
        self.assertNotIn("pods.example.com", rendered)

    def test_the_pins_are_in_the_effective_spec_with_why_one_is_ignored(self):
        spec = manifests.effective_spec(
            profile("p", {"allowlist": self.ALLOWLIST}),
            chart_defaults({"lan": {"enabled": True, "clusterRanges": ["10.244.0.0/16"]}}),
        )

        ignored = {pin["name"]: pin["ignored"] for pin in spec["lan"]["pins"]}
        self.assertEqual(ignored["gitlab.example.com"], "")
        self.assertEqual(ignored["pods.example.com"], manifests.LAN_CLUSTER)

    def test_a_pin_outside_the_profiles_ranges_reaches_the_proxy_to_refuse(self):
        objects = manifests.render(
            profile(
                "p",
                {
                    "allowlist": "gitlab.example.com ssh\nlan gitlab.example.com 192.168.71.200\n",
                    "internalRanges": "10.0.0.0/8",
                },
            ),
            chart_defaults({"lan": {"enabled": True, "clusterRanges": ["10.244.0.0/16"]}}),
            self.CTX,
        )

        self.assertIn("\nlan gitlab.example.com 192.168.71.200\n", self.proxy_allowlist(objects))
        self.assertEqual(len(self.squid_egress(objects)), 2, "but no way out for it")


class OperatorTests(unittest.TestCase):
    def setUp(self):
        self.k8s = FakeK8s()
        self.operator = Operator(self.k8s, chart_defaults({"image": "img:1"}))
        self.created = self.k8s.create(PROFILES, profile("p3"))

    def current(self, name="p3"):
        return self.k8s.get(f"{PROFILES}/{name}")

    def update(self, spec, name="p3"):
        """
        Change a profile's spec, as an admin would, and return the profile.
        """
        return self.k8s.merge_patch(f"{PROFILES}/{name}", {"spec": spec})

    def status_writes(self):
        return sum(1 for path in self.k8s.patched if path.endswith("/status"))

    def current_pods(self, name="p3", components=("vscode", "squid", "coredns")):
        """
        Ready pods carrying the hashes the current templates carry.
        """
        pods = []

        for component in components:
            if component == "vscode":
                workload = self.k8s.get(f"{STATEFULSETS}/{name}-vscode")
            else:
                workload = self.k8s.get(f"{DEPLOYMENTS}/{name}-{component}")

            pod = ready_pod(name, component)
            pod["metadata"]["annotations"] = dict(workload["spec"]["template"]["metadata"].get("annotations") or {})
            pods.append(pod)

        return pods

    def test_generate_ca(self):
        cert, key = generate_ca("x")

        self.assertIn("BEGIN CERTIFICATE", cert)
        self.assertIn("PRIVATE KEY", key)
        self.assertEqual(allowlist_hash("a"), allowlist_hash("a"))
        self.assertNotEqual(allowlist_hash("a"), allowlist_hash("b"))

    def test_reconcile_creates_everything_and_is_idempotent(self):
        status = self.operator.reconcile(self.created)

        ca = self.k8s.get(f"{SECRETS}/p3-proxy-ca")
        self.assertIn("ca.key", ca["data"])
        self.assertTrue(self.k8s.get(f"{SECRETS}/p3-vscode-token")["data"]["token"])
        self.assertEqual(self.k8s.get("/api/v1/namespaces/test/services/p3-dns")["spec"]["clusterIP"], "10.96.0.10")

        pod = pod_spec(self.k8s.get(STS))
        self.assertEqual(pod["dnsConfig"]["nameservers"], ["10.96.0.10"])
        self.assertEqual(pod["containers"][0]["image"], "img:1")
        self.assertIn(
            "BEGIN CERTIFICATE",
            self.k8s.get("/api/v1/namespaces/test/configmaps/p3-proxy-ca-cert")["data"]["ca.pem"],
        )

        self.assertEqual((status["phase"], status["dnsClusterIP"]), ("Pending", "10.96.0.10"))
        self.assertEqual(self.current()["status"]["phase"], "Pending")
        self.assertTrue(self.current()["status"]["lastReconciled"])

        # Once the pods are up, the profile is Ready, and nothing was regenerated.
        ca_before = ca["data"]["ca.pem"]
        self.k8s.pods = self.current_pods()
        status = self.operator.reconcile(self.current())
        self.assertEqual(status["phase"], "Ready")
        self.assertEqual(
            self.k8s.get(f"{SECRETS}/p3-proxy-ca")["data"]["ca.pem"],
            ca_before,
            "the CA is generated once",
        )

        self.update({"suspended": True})
        self.assertEqual(self.operator.reconcile(self.current())["phase"], "Suspended")
        self.assertEqual(self.k8s.get(STS)["spec"]["replicas"], 0)

    def test_status_is_written_only_when_it_changes(self):
        self.operator.reconcile(self.created)
        self.operator.reconcile(self.current())
        self.operator.reconcile(self.current())
        self.assertEqual(self.status_writes(), 1, "an unchanged profile settles instead of re-triggering itself")

        self.k8s.pods = self.current_pods()
        self.operator.reconcile(self.current())
        self.assertEqual(self.status_writes(), 2, "a real change is written")

    def test_status_only_events_are_not_reconciled(self):
        self.assertFalse(_status_only({"metadata": {"generation": 2}, "status": {"observedGeneration": 1}}))
        self.assertTrue(_status_only({"metadata": {"generation": 2}, "status": {"observedGeneration": 2}}))
        self.assertFalse(_status_only({"metadata": {}}))

        def event(kind, generation):
            self.operator._on_event(
                kind,
                {"metadata": {"name": "p3", "generation": generation}, "status": {"observedGeneration": 2}},
            )

        event("MODIFIED", 2)
        self.assertEqual(self.operator._timers, {})

        event("MODIFIED", 3)
        self.operator._timers.pop("p3").cancel()

        event("ADDED", 2)
        self.operator._timers.pop("p3").cancel()

    def test_clearing_the_host_removes_the_ingress(self):
        created = self.k8s.create(PROFILES, profile("p5", {"vscodeHost": "p5.example.com"}))
        self.operator.reconcile(created)
        ingress = f"{INGRESSES}/p5-vscode"
        self.assertIsNotNone(self.k8s.get(ingress))

        self.operator.reconcile(self.update({"vscodeHost": None}, name="p5"))
        self.assertIsNone(self.k8s.get(ingress), "no host, no route")

        def policies():
            return [path for path in self.k8s.store if "/networkpolicies/p5-" in path]

        self.assertEqual(len(policies()), 3)
        self.operator.reconcile(self.update({"networkPolicy": {"enabled": False}}, name="p5"))
        self.assertEqual(policies(), [])

        # Somebody else's Ingress that carries our label is left alone.
        self.k8s.create(
            INGRESSES,
            {
                "apiVersion": "networking.k8s.io/v1",
                "kind": "Ingress",
                "metadata": {"name": "theirs", "namespace": "test", "labels": {"hardcode-app.github.io/profile": "p5"}},
                "spec": {},
            },
        )
        self.operator.reconcile(self.current("p5"))
        self.assertIsNotNone(self.k8s.get(f"{INGRESSES}/theirs"))

    def test_volumes_grow_but_never_shrink(self):
        self.operator.reconcile(self.created)
        pvc = "/api/v1/namespaces/test/persistentvolumeclaims/home-p3-vscode-0"
        self.k8s.create(
            "/api/v1/namespaces/test/persistentvolumeclaims",
            {
                "apiVersion": "v1",
                "kind": "PersistentVolumeClaim",
                "metadata": {"name": "home-p3-vscode-0", "namespace": "test"},
                "spec": {"resources": {"requests": {"storage": "20Gi"}}},
            },
        )

        def requested():
            return self.k8s.get(pvc)["spec"]["resources"]["requests"]["storage"]

        status = self.operator.reconcile(self.update({"home": {"size": "50Gi"}}))
        self.assertEqual(requested(), "50Gi")
        self.assertNotIn("stays", status["message"])

        template = self.k8s.get(STS)["spec"]["volumeClaimTemplates"][0]
        self.assertEqual(
            template["spec"]["resources"]["requests"]["storage"],
            "20Gi",
            "the immutable template is left as it was",
        )

        status = self.operator.reconcile(self.update({"home": {"size": "10Gi"}}))
        self.assertEqual(requested(), "50Gi")
        self.assertIn("can't shrink", status["message"])

    def test_new_languages_and_extensions_reach_the_running_pod_through_its_config_map(self):
        self.operator.reconcile(self.update({"languages": ["python"]}))
        extension_list = "/api/v1/namespaces/test/configmaps/p3-vscode-extensions"
        template = self.k8s.get(STS)["spec"]["template"]

        self.assertEqual(self.k8s.get(extension_list)["data"]["wanted"], langs.extension_list(["python"], []))

        self.operator.reconcile(self.update({"languages": ["python", "go"], "extensions": ["eamodio.gitlens"]}))

        self.assertEqual(
            self.k8s.get(extension_list)["data"]["wanted"],
            langs.extension_list(["python", "go"], ["eamodio.gitlens"]),
        )
        self.assertEqual(
            self.k8s.get(STS)["spec"]["template"],
            template,
            "the pod isn't restarted: it follows its list by itself",
        )

    def test_sidecar_toggle_keeps_the_statefulset_updatable(self):
        self.operator.reconcile(self.created)
        before = self.k8s.get(STS)["spec"]["volumeClaimTemplates"]

        self.operator.reconcile(self.update({"docker": {"enabled": False}}))

        after = self.k8s.get(STS)
        self.assertEqual(after["spec"]["volumeClaimTemplates"], before)
        self.assertEqual(
            [container["name"] for container in pod_spec(after)["containers"]],
            ["vscode"],
            "the privileged sidecar really goes away",
        )

    def test_reconcile_by_name_reports_errors_on_the_object(self):
        self.operator.openssl = "/nonexistent/openssl"

        self.operator.reconcile_by_name("p3")
        self.assertEqual(self.current()["status"]["phase"], "Error")

        self.operator.reconcile_by_name("missing")  # no object: nothing to do, and no error

    def test_a_persistent_error_settles(self):
        self.operator.openssl = "/nonexistent/openssl"
        for _ in range(3):
            self.operator.reconcile_by_name("p3")

        self.assertEqual(self.status_writes(), 1, "the same error isn't written again and again")

        current = self.current()
        self.assertEqual(current["status"]["observedGeneration"], current["metadata"]["generation"])
        self.assertTrue(_status_only(current), "our own error write is recognised as ours, not reconciled again")
        self.operator._on_event("MODIFIED", current)
        self.assertEqual(self.operator._timers, {})

        self.operator.openssl = "openssl"
        self.operator.reconcile_by_name("p3")
        self.assertEqual(self.current()["status"]["phase"], "Pending", "and a later success replaces it")

    def test_pending_message_names_what_is_waiting(self):
        self.operator.reconcile(self.created)
        stuck_vscode = {
            "metadata": {
                "name": "p3-vscode-0",
                "labels": {"hardcode-app.github.io/profile": "p3", "hardcode-app.github.io/component": "vscode"},
            },
            "status": {"conditions": [], "containerStatuses": [{"state": {"waiting": {"reason": "ImagePullBackOff"}}}]},
        }
        self.k8s.pods = self.current_pods(components=("squid",)) + [stuck_vscode]

        status = self.operator.reconcile(self.current())

        self.assertEqual(status["message"], "waiting for vscode, coredns (ImagePullBackOff)")

    def test_the_proxy_is_given_the_provided_entries_and_the_profiles_own(self):
        self.update({"languages": ["rust"], "allowlist": "mine.example rw\noff crates.io\n"})
        self.operator.reconcile(self.current())

        given = self.k8s.get(f"{CONFIGMAPS}/p3-allowlist")["data"]["allowlist.txt"]
        self.assertIn("\nupdate.code.visualstudio.com\n", given, "every profile's")
        self.assertIn("\nstatic.crates.io\n", given, "the language's")
        self.assertIn("\n#crates.io ", given, "switched off")
        self.assertIn("\nmine.example rw\n", given, "the profile's own")
        self.assertNotIn("\noff ", given)

    def test_an_update_of_the_provided_entries_rolls_the_proxy_and_is_logged(self):
        self.update({"languages": ["rust"]})
        self.operator.reconcile(self.current())
        before = self.k8s.get(f"{DEPLOYMENTS}/p3-squid")["spec"]["template"]["metadata"]["annotations"]

        rust = langs.BY_KEY["rust"]
        newer = dataclasses.replace(rust, domains=(*rust.domains, "newrustsite.com"))
        catalogue = tuple(newer if lang.key == "rust" else lang for lang in langs.CATALOGUE)

        with mock.patch.object(langs, "CATALOGUE", catalogue), self.assertLogs("hardcode.operator") as logged:
            self.operator.reconcile(self.current())

        after = self.k8s.get(f"{DEPLOYMENTS}/p3-squid")["spec"]["template"]["metadata"]["annotations"]
        self.assertNotEqual(before, after, "a new hash rolls the proxy")
        self.assertIn("profile p3: allowlist Rust: + newrustsite.com", "\n".join(logged.output))

    def test_pods_on_the_previous_policy_do_not_make_a_profile_ready(self):
        self.operator.reconcile(self.created)
        self.k8s.pods = self.current_pods()
        self.assertEqual(self.operator.reconcile(self.current())["phase"], "Ready")

        # Switch a provided entry off: until the proxy and DNS pods are
        # replaced, the old policy is the one running.
        status = self.operator.reconcile(self.update({"allowlist": "off update.code.visualstudio.com\n"}))
        self.assertEqual(status["phase"], "Pending", "the old proxy and DNS pods are still the ones running")
        self.assertIn("squid, coredns still on the previous policy", status["message"])
        self.assertEqual(
            status["observedGeneration"],
            self.current()["metadata"]["generation"],
            "the spec was reconciled; the policy isn't running yet",
        )

        self.k8s.pods = self.current_pods()
        self.assertEqual(self.operator.reconcile(self.current())["phase"], "Ready")

        self.k8s.pods[0]["metadata"]["deletionTimestamp"] = "2026-10-08T00:00:00Z"
        self.assertEqual(
            self.operator.reconcile(self.current())["phase"],
            "Pending",
            "a pod on its way out doesn't count",
        )

    def test_a_refused_ingress_does_not_stop_isolation(self):
        self.k8s.create(PROFILES, profile("p6", {"vscodeHost": "p6.example.com"}))
        self.k8s.refuse["Ingress"] = 422

        self.operator.reconcile_by_name("p6")

        policies = [path for path in self.k8s.store if "/networkpolicies/p6-" in path]
        self.assertEqual(len(policies), 3, "the policies were applied before anything else")
        self.assertIsNotNone(self.k8s.get(f"{STATEFULSETS}/p6-vscode"))

        status = self.current("p6")["status"]
        self.assertEqual(status["phase"], "Error")
        self.assertIn("Ingress not applied", status["message"])

        del self.k8s.refuse["Ingress"]
        self.operator.reconcile_by_name("p6")
        self.assertEqual(self.current("p6")["status"]["phase"], "Pending")

    def test_fixed_token_is_honoured_and_rolls_the_vscode(self):
        created = self.k8s.create(PROFILES, profile("p4", {"vscodeToken": "fixed-token"}))
        self.operator.reconcile(created)

        def token():
            secret = self.k8s.get(f"{SECRETS}/p4-vscode-token")
            return base64.b64decode(secret["data"]["token"]).decode()

        def token_hash():
            statefulset = self.k8s.get(f"{STATEFULSETS}/p4-vscode")
            return statefulset["spec"]["template"]["metadata"]["annotations"]["hardcode-app.github.io/token-hash"]

        self.assertEqual(token(), "fixed-token")
        hash_before = token_hash()

        self.operator.reconcile(self.update({"vscodeToken": "rotated"}, name="p4"))
        self.assertEqual(token(), "rotated")
        self.assertNotEqual(
            token_hash(),
            hash_before,
            "the pod template changed, so the server restarts with the new token",
        )

        self.operator.reconcile(self.update({"vscodeToken": ""}, name="p4"))
        self.assertEqual(token(), "rotated", "clearing the fixed token keeps the current one")

    def test_reconcile_while_in_flight_requeues_without_blocking(self):
        self.operator._inflight.add("p3")

        worker = threading.Thread(target=self.operator.reconcile_by_name, args=("p3",))
        worker.start()
        worker.join(2)

        self.assertFalse(worker.is_alive(), "must not wait on the lock it needs to requeue")
        timer = self.operator._timers.pop("p3", None)
        self.assertIsNotNone(timer, "the profile is looked at again later")
        timer.cancel()
        self.assertIn("p3", self.operator._inflight, "the other reconcile is left alone")


class HostTemplateTests(unittest.TestCase):
    """
    The chart's vscodeHostTemplate: every profile's VS Code host made of its
    name, whatever the profile says (it comes from the admin UI, kubectl or
    the chart alike); without one, the profile's own host, as before.
    """

    def setUp(self):
        self.k8s = FakeK8s()
        self.defaults = chart_defaults({"image": "img:1", "vscodeHostTemplate": HOST_TEMPLATE})
        self.operator = Operator(self.k8s, self.defaults)

    def host(self, name, spec=None, defaults=None):
        """
        The host a profile's Ingress gets, and its status's note on it.
        """
        spec = manifests.effective_spec(profile(name, spec), defaults or self.defaults)

        return spec["vscodeHost"], spec["vscodeHostNote"]

    def hosts(self):
        """
        The hosts of every Ingress there is, by the Ingress's path.
        """
        return {
            path: obj["spec"]["rules"][0]["host"]
            for path, obj in self.k8s.store.items()
            if path.startswith(f"{INGRESSES}/")
        }

    def test_the_host_is_made_of_the_name(self):
        self.assertEqual(self.host("team-a"), ("hardcode-team-a.example.com", ""))

    def test_without_a_template_the_profiles_own_host(self):
        defaults = chart_defaults({"image": "img:1"})

        self.assertEqual(self.host("team-a", {"vscodeHost": "a.example.com"}, defaults), ("a.example.com", ""))
        self.assertEqual(self.host("team-a", {}, defaults), ("", ""))

    def test_the_profiles_own_host_is_ignored_and_said_so(self):
        host, note = self.host("team-a", {"vscodeHost": "intranet.example.com"})

        self.assertEqual(host, "hardcode-team-a.example.com")
        self.assertIn("its own vscodeHost intranet.example.com is ignored", note)
        self.assertEqual(
            self.host("team-a", {"vscodeHost": "hardcode-team-a.example.com"}),
            ("hardcode-team-a.example.com", ""),
            "the template's own host is nothing to say",
        )

    def test_a_name_that_makes_no_host_gets_none(self):
        defaults = chart_defaults({"vscodeHostTemplate": LONG_HOST_TEMPLATE})

        host, note = self.host("a" * 32, defaults=defaults)
        self.assertEqual(host, "")
        self.assertTrue(note.startswith("Ingress not applied"), note)
        self.assertIn("a part between dots is over 63 characters", note)

        self.assertEqual(self.host("team-a", defaults=defaults)[1], "", "a shorter name is fine")

    def test_every_profile_gets_its_ingress(self):
        self.k8s.create(PROFILES, profile("team-a"))
        self.operator.reconcile_by_name("team-a")

        self.assertEqual(self.hosts(), {f"{INGRESSES}/team-a-vscode": "hardcode-team-a.example.com"})

    def test_the_operator_ignores_the_profiles_own_host_and_reports_it(self):
        self.k8s.create(PROFILES, profile("team-a", {"vscodeHost": "intranet.example.com"}))
        self.operator.reconcile_by_name("team-a")

        self.assertEqual(self.hosts(), {f"{INGRESSES}/team-a-vscode": "hardcode-team-a.example.com"})

        status = self.k8s.get(f"{PROFILES}/team-a")["status"]
        self.assertNotEqual(status["phase"], "Error", "it keeps running")
        self.assertIn("its own vscodeHost intranet.example.com is ignored", status["message"])
        self.assertIsNotNone(self.k8s.get(f"{STATEFULSETS}/team-a-vscode"))

    def test_an_existing_profile_moves_to_its_host(self):
        self.k8s.create(PROFILES, profile("team-a", {"vscodeHost": "intranet.example.com"}))
        Operator(self.k8s, chart_defaults({"image": "img:1"})).reconcile_by_name("team-a")
        self.assertEqual(self.hosts(), {f"{INGRESSES}/team-a-vscode": "intranet.example.com"})

        # The chart gains a template, and the admin, restarted with it,
        # reconciles the profile again: one Ingress, the old host gone.
        self.operator.reconcile_by_name("team-a")
        self.assertEqual(self.hosts(), {f"{INGRESSES}/team-a-vscode": "hardcode-team-a.example.com"})

    def test_a_profile_whose_name_makes_no_host_says_so(self):
        # From kubectl: the admin UI would have refused the name.
        long_name = "a" * 32
        self.k8s.create(PROFILES, profile(long_name))
        Operator(
            self.k8s, chart_defaults({"image": "img:1", "vscodeHostTemplate": LONG_HOST_TEMPLATE})
        ).reconcile_by_name(long_name)

        self.assertEqual(self.hosts(), {}, "no Ingress")
        self.assertIsNotNone(self.k8s.get(f"{STATEFULSETS}/{long_name}-vscode"), "the rest is there")

        status = self.k8s.get(f"{PROFILES}/{long_name}")["status"]
        self.assertEqual(status["phase"], "Error")
        self.assertIn("isn't a host name", status["message"])

    def admin_ingress(self, host="hardcode-admin.example.com"):
        """
        An Ingress in the namespace that isn't a profile's: the admin's own.
        """
        self.k8s.create(
            INGRESSES,
            {
                "apiVersion": "networking.k8s.io/v1",
                "kind": "Ingress",
                "metadata": {
                    "name": "hc-hardcode-admin",
                    "namespace": "test",
                    "labels": {"app.kubernetes.io/managed-by": "Helm"},
                },
                "spec": {"rules": [{"host": host}]},
            },
        )

    def test_a_host_another_ingress_serves_stays_its(self):
        self.admin_ingress()
        self.k8s.create(PROFILES, profile("admin"))
        self.k8s.create(PROFILES, profile("team-a"))

        self.operator.reconcile_by_name("admin")
        self.operator.reconcile_by_name("team-a")

        self.assertEqual(
            self.hosts(),
            {
                f"{INGRESSES}/hc-hardcode-admin": "hardcode-admin.example.com",
                f"{INGRESSES}/team-a-vscode": "hardcode-team-a.example.com",
            },
            "the admin's Ingress keeps its host, and the profile gets none",
        )
        self.assertIsNotNone(self.k8s.get(f"{STATEFULSETS}/admin-vscode"), "the rest of it is there")

        status = self.k8s.get(f"{PROFILES}/admin")["status"]
        self.assertEqual(status["phase"], "Error")
        self.assertIn(
            "Ingress not applied: its VS Code host hardcode-admin.example.com is already the host of the Ingress "
            "hc-hardcode-admin",
            status["message"],
        )

        # Its own Ingress is no one else's: reconciled again, team-a keeps it.
        self.operator.reconcile(self.k8s.get(f"{PROFILES}/team-a"))
        self.assertNotEqual(self.k8s.get(f"{PROFILES}/team-a")["status"]["phase"], "Error")
        self.assertIn(f"{INGRESSES}/team-a-vscode", self.hosts())

    def test_an_ingress_made_later_takes_the_host_back(self):
        self.k8s.create(PROFILES, profile("admin"))
        self.operator.reconcile_by_name("admin")
        self.assertIn(f"{INGRESSES}/admin-vscode", self.hosts())

        self.admin_ingress()
        self.operator.reconcile(self.k8s.get(f"{PROFILES}/admin"))

        self.assertEqual(self.hosts(), {f"{INGRESSES}/hc-hardcode-admin": "hardcode-admin.example.com"})

    def test_another_profiles_old_host_is_waited_for(self):
        # team-a had team-b's host as its own before the chart had a template.
        self.k8s.create(PROFILES, profile("team-a", {"vscodeHost": "hardcode-team-b.example.com"}))
        Operator(self.k8s, chart_defaults({"image": "img:1"})).reconcile_by_name("team-a")
        self.k8s.create(PROFILES, profile("team-b"))

        self.operator.reconcile_by_name("team-b")
        self.assertNotIn(f"{INGRESSES}/team-b-vscode", self.hosts(), "never two Ingresses with one host")

        self.operator.reconcile_by_name("team-a")
        self.operator.reconcile(self.k8s.get(f"{PROFILES}/team-b"))
        self.assertEqual(
            self.hosts(),
            {
                f"{INGRESSES}/team-a-vscode": "hardcode-team-a.example.com",
                f"{INGRESSES}/team-b-vscode": "hardcode-team-b.example.com",
            },
        )

    def test_without_a_template_a_host_of_its_own_is_as_before(self):
        self.admin_ingress("shared.example.com")
        self.k8s.create(PROFILES, profile("team-a", {"vscodeHost": "shared.example.com"}))

        Operator(self.k8s, chart_defaults({"image": "img:1"})).reconcile_by_name("team-a")

        self.assertEqual(self.hosts()[f"{INGRESSES}/team-a-vscode"], "shared.example.com")
        self.assertNotEqual(self.k8s.get(f"{PROFILES}/team-a")["status"]["phase"], "Error")


class ForwardTests(unittest.TestCase):
    """
    Forwards: a port of a profile's VS Code pod at the host the chart's
    forwardHostTemplate makes of its name and the profile's, through the
    profile's forwards Service and an Ingress each. One that can't be served
    has neither, and the profile's status says why, while the rest of the
    profile runs.
    """

    def setUp(self):
        self.k8s = FakeK8s()
        self.defaults = chart_defaults(
            {
                "image": "img:1",
                "forwardHostTemplate": FORWARD_TEMPLATE,
                "ingressClassName": "nginx",
                "ingressAnnotations": {"auth": "vscode"},
                "ingressTLSSecret": "vscode-tls",
            }
        )
        self.operator = Operator(self.k8s, self.defaults)

    def forwards(self, name, spec=None, defaults=None):
        """
        A profile's forwards, as the operator works them out.
        """
        spec = manifests.effective_spec(profile(name, spec), defaults or self.defaults)

        return [(forward["name"], forward["port"], forward["source"], forward["host"]) for forward in spec["forwards"]]

    def make(self, name, forwards, created="2026-12-01T00:00:00Z", **spec):
        """
        A profile in the API, made at *created*, with *forwards* of its own
        (none: no spec.forwards at all).
        """
        if forwards:
            spec["forwards"] = forwards

        self.k8s.create(PROFILES, profile(name, spec))
        self.k8s.store[f"{PROFILES}/{name}"]["metadata"]["creationTimestamp"] = created

    def reconcile(self, name):
        """
        Reconcile a profile at once (the operator would hold an edit a few
        seconds), and return its status.
        """
        return self.operator.reconcile(self.k8s.get(f"{PROFILES}/{name}"))

    def update(self, name, forwards):
        self.k8s.merge_patch(f"{PROFILES}/{name}", {"spec": {"forwards": forwards}})

    def forward_hosts(self):
        """
        Every forward's Ingress there is, by name, with its host.
        """
        return {
            obj["metadata"]["name"]: obj["spec"]["rules"][0]["host"]
            for path, obj in self.k8s.store.items()
            if path.startswith(f"{INGRESSES}/")
            and obj["metadata"]["labels"].get(manifests.LABEL_COMPONENT) == "forward"
        }

    def rendered(self, spec, defaults=None, taken=None):
        """
        What a profile ryan with *spec* renders into.
        """
        ctx = {"dnsClusterIP": "10.96.0.5", "caCert": "C", "allowlistHash": "h", "takenHosts": taken or {}}
        return manifests.render(profile("ryan", spec), defaults or self.defaults, ctx)

    # -- what a forward is -----------------------------------------------------

    def test_the_host_is_made_of_the_forwards_name_and_the_profiles(self):
        self.assertEqual(
            self.forwards("ryan", {"forwards": [{"name": "django", "port": 9000}]}),
            [("django", 9000, "profile", "django-ryan.dev.example.com")],
        )

    def test_the_charts_then_the_shared_lists_then_the_profiles(self):
        chart = chart_defaults(
            {
                "forwardHostTemplate": FORWARD_TEMPLATE,
                "forwards": [{"name": "app", "port": 3000}, {"name": "docs", "port": 8080}],
            }
        )
        listed = shared.Shared(forwards=[{"name": "docs", "port": 8088}, {"name": "storybook", "port": 6006}])
        defaults = shared.with_shared(chart, listed)
        spec = {"forwards": [{"name": "api", "port": 9000}, {"name": "app", "port": 3001}]}

        self.assertEqual(
            self.forwards("ryan", spec, defaults),
            [
                ("app", 3001, "chart", "app-ryan.dev.example.com"),
                ("docs", 8088, "shared", "docs-ryan.dev.example.com"),
                ("storybook", 6006, "shared", "storybook-ryan.dev.example.com"),
                ("api", 9000, "profile", "api-ryan.dev.example.com"),
            ],
            "the chart's first, the shared list's next, each moved by a later entry of its name, then the profile's own",
        )

        forwards = manifests.effective_forwards(profile("ryan", spec), defaults)
        self.assertEqual([forward["inheritedPort"] for forward in forwards], [3000, None, None, None])

    def test_a_profile_switches_one_it_inherits_off(self):
        defaults = shared.with_shared(
            chart_defaults({"forwardHostTemplate": FORWARD_TEMPLATE, "forwards": [{"name": "app", "port": 3000}]}),
            shared.Shared(forwards=[{"name": "docs", "port": 8088}]),
        )
        spec = {
            "forwards": [
                {"name": "app", "enabled": False},
                {"name": "docs", "enabled": False},
                {"name": "none", "enabled": False},
            ]
        }

        forwards = manifests.effective_forwards(profile("ryan", spec), defaults)
        self.assertEqual(
            [(forward["name"], forward["enabled"], forward["host"]) for forward in forwards],
            [("app", False, ""), ("docs", False, "")],
            "switched off, and an off for a forward nobody gives it switches nothing",
        )

        objects = self.rendered(spec, defaults)
        self.assertFalse(any(obj["metadata"]["name"].startswith("ryan-forward") for obj in objects))

    def test_without_the_template_no_forward_is_served(self):
        defaults = chart_defaults({"image": "img:1"})
        spec = {"forwards": [{"name": "django", "port": 9000}]}

        self.assertEqual(self.forwards("ryan", spec, defaults), [("django", 9000, "profile", "")])

        objects = self.rendered(spec, defaults)
        self.assertFalse(any(obj["metadata"]["name"].startswith("ryan-forward") for obj in objects))
        policy = find(objects, "NetworkPolicy", "ryan-vscode")
        self.assertEqual(policy["spec"]["ingress"], [{"ports": [{"port": 8000, "protocol": "TCP"}]}], "as before")

        # The operator says so, without putting the profile in Error.
        self.k8s.create(PROFILES, profile("ryan", spec))
        status = Operator(self.k8s, defaults).reconcile(self.k8s.get(f"{PROFILES}/ryan"))
        self.assertEqual(status["phase"], "Pending")
        self.assertIn(f"forward django not served: {manifests.FORWARDS_OFF}", status["message"])

    def share(self, *forwards):
        """
        The cluster's shared forwards, as the admin writes them.
        """
        listed = shared.read(self.k8s, "test")
        shared.write(self.k8s, "test", shared.Shared(forwards=list(forwards), version=listed.version))

    def test_a_shared_forward_reaches_every_profile_those_made_later_too(self):
        self.make("old", [])
        self.reconcile("old")
        self.assertEqual(self.forward_hosts(), {})

        self.share({"name": "web", "port": 3000})
        self.reconcile("old")
        self.make("new", [], created="2026-12-09T00:00:00Z")
        self.reconcile("new")

        self.assertEqual(
            self.forward_hosts(),
            {"old-forward.web": "web-old.dev.example.com", "new-forward.web": "web-new.dev.example.com"},
        )
        self.assertNotIn("forwards", self.k8s.get(f"{PROFILES}/new")["spec"], "nothing is copied into it")

        # Switched off on one profile, it goes there alone.
        self.update("old", [{"name": "web", "enabled": False}])
        self.reconcile("old")
        self.assertEqual(self.forward_hosts(), {"new-forward.web": "web-new.dev.example.com"})

        # Taken off the list, it goes everywhere.
        self.share()
        self.reconcile("new")
        self.assertEqual(self.forward_hosts(), {})

    def test_a_shared_forward_that_collides_is_refused_on_that_profile_alone(self):
        # Shared forward web of b-c is web-b-c; profile c's own forward web-b is too.
        self.make("c", [{"name": "web-b", "port": 4000}], created="2026-12-01T00:00:00Z")
        self.make("b-c", [], created="2026-12-02T00:00:00Z")
        self.make("d", [], created="2026-12-03T00:00:00Z")
        self.share({"name": "web", "port": 3000})

        later = self.reconcile("b-c")
        self.assertEqual(later["phase"], "Error")
        self.assertIn(
            "forward web not served: web-b-c.dev.example.com is already the host of profile c's", later["message"]
        )

        self.assertNotEqual(self.reconcile("d")["phase"], "Error")
        self.assertIn("d-forward.web", self.forward_hosts())

    def test_a_shared_list_nobody_can_read_serves_nothing_and_says_so(self):
        self.make("ryan", [])
        self.k8s.create(
            CONFIGMAPS,
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": shared.NAME},
                "data": {shared.FORWARDS: "{"},
            },
        )

        status = self.reconcile("ryan")
        self.assertIn(f"the ConfigMap {shared.NAME}'s {shared.FORWARDS} isn't a JSON list", status["message"])
        self.assertEqual(self.forward_hosts(), {})

    # -- what it renders into --------------------------------------------------

    def test_the_service_ingress_and_policy_carry_the_forward_ports(self):
        spec = {
            "forwards": [
                {"name": "django", "port": 9000},
                {"name": "storybook", "port": 6006},
                {"name": "api", "port": 9000},
            ]
        }
        objects = self.rendered(spec)

        # One Service for them all, each port once, to the VS Code pod.
        service = find(objects, "Service", "ryan-forwards")
        self.assertEqual(service["spec"]["selector"], manifests.selector(profile("ryan"), "vscode"))
        self.assertEqual(
            service["spec"]["ports"],
            [
                {"name": "forward-9000", "port": 9000, "targetPort": 9000, "protocol": "TCP"},
                {"name": "forward-6006", "port": 6006, "targetPort": 6006, "protocol": "TCP"},
            ],
        )
        self.assertEqual(
            find(objects, "Service", "ryan-vscode")["spec"]["ports"],
            [{"name": "vscode", "port": 8000, "targetPort": "vscode"}],
            "VS Code's Service stays as it is",
        )

        # An Ingress each, with the chart's class, and the VS Code Ingress's
        # annotations and TLS Secret while the chart gives forwards none.
        ingresses = {obj["metadata"]["name"]: obj for obj in objects if obj["kind"] == "Ingress"}
        self.assertEqual(sorted(ingresses), ["ryan-forward.api", "ryan-forward.django", "ryan-forward.storybook"])

        django = ingresses["ryan-forward.django"]
        rule = django["spec"]["rules"][0]
        self.assertEqual(rule["host"], "django-ryan.dev.example.com")
        self.assertEqual(
            rule["http"]["paths"][0]["backend"],
            {"service": {"name": "ryan-forwards", "port": {"number": 9000}}},
        )
        self.assertEqual(django["spec"]["ingressClassName"], "nginx")
        self.assertEqual(
            django["spec"]["tls"], [{"secretName": "vscode-tls", "hosts": ["django-ryan.dev.example.com"]}]
        )
        self.assertEqual(django["metadata"]["annotations"], {"auth": "vscode"})
        self.assertEqual(django["metadata"]["labels"][manifests.LABEL_FORWARD], "django")
        self.assertEqual(django["metadata"]["ownerReferences"][0]["uid"], "u1")

        # The VS Code pod may be reached on them, from anywhere by default.
        policy = find(objects, "NetworkPolicy", "ryan-vscode")
        self.assertEqual(
            policy["spec"]["ingress"],
            [{"ports": [{"port": port, "protocol": "TCP"} for port in (8000, 9000, 6006)]}],
        )

        # The pod itself doesn't change.
        without = self.rendered({})
        self.assertEqual(find(objects, "StatefulSet"), find(without, "StatefulSet"), "a forward restarts nothing")
        self.assertEqual(manifests.restarts(profile("ryan"), profile("ryan", spec), self.defaults), [])

    def test_forwards_have_annotations_and_a_certificate_of_their_own(self):
        defaults = {
            **self.defaults,
            "forwardIngressAnnotations": {"auth": "forwards"},
            "forwardIngressTLSSecret": "forwards-tls",
        }
        objects = self.rendered(
            {"vscodeHost": "ryan.example.com", "forwards": [{"name": "web", "port": 3000}]}, defaults
        )

        vscode = find(objects, "Ingress", "ryan-vscode")
        forward = find(objects, "Ingress", "ryan-forward.web")
        self.assertEqual(
            (vscode["metadata"]["annotations"], vscode["spec"]["tls"][0]["secretName"]),
            ({"auth": "vscode"}, "vscode-tls"),
        )
        self.assertEqual(
            (forward["metadata"]["annotations"], forward["spec"]["tls"][0]["secretName"]),
            ({"auth": "forwards"}, "forwards-tls"),
        )

    def test_the_charts_peers_alone_reach_the_vscode_pod(self):
        peers = [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "ingress-nginx"}}}]
        defaults = chart_defaults({**self.defaults, "networkPolicy": {"ingressFrom": peers}})

        objects = self.rendered({"forwards": [{"name": "web", "port": 3000}]}, defaults)

        rule = find(objects, "NetworkPolicy", "ryan-vscode")["spec"]["ingress"][0]
        self.assertEqual(rule["from"], peers)
        self.assertEqual([port["port"] for port in rule["ports"]], [8000, 3000], "VS Code's port and the forward's")

        # A profile's spec can't say otherwise: only the chart decides.
        spec = {"forwards": [], "networkPolicy": {"ingressFrom": []}}
        self.assertEqual(
            manifests.effective_spec(profile("ryan", spec), defaults)["networkPolicy"]["ingressFrom"], peers
        )

    # -- what can't be served --------------------------------------------------

    def test_a_reserved_port_a_bad_name_or_port_and_an_overlong_host_are_refused(self):
        long_name = "x" * 60
        self.make(
            "ryan",
            [
                {"name": "vscode-again", "port": 8000},
                {"name": "docker-api", "port": 2376},
                {"name": "9lives", "port": 9000},
                {"name": "huge", "port": 70000},
                {"name": long_name, "port": 9001},
                {"name": "web", "port": 3000},
            ],
        )

        status = self.reconcile("ryan")

        self.assertEqual(status["phase"], "Error")
        for said in (
            "forward vscode-again not served: port 8000 is VS Code's own",
            "forward docker-api not served: port 2376 is the Docker daemon's TLS API",
            "forward 9lives not served: its name isn't a forward's name",
            "forward huge not served: its port 70000 isn't a number from 1 to 65535",
            f"forward {long_name} not served: the chart's forwardHostTemplate makes {long_name}-ryan.dev.example.com "
            "of it, which isn't a host name (a part between dots is over 63 characters)",
        ):
            self.assertIn(said, status["message"])

        # The one that can be served is, and the rest of the profile runs.
        self.assertEqual(self.forward_hosts(), {"ryan-forward.web": "web-ryan.dev.example.com"})
        self.assertEqual([port["port"] for port in self.k8s.get(f"{SERVICES}/ryan-forwards")["spec"]["ports"]], [3000])
        self.assertIsNotNone(self.k8s.get(f"{STATEFULSETS}/ryan-vscode"))

    def test_of_two_equal_hosts_the_later_profile_is_refused(self):
        # Forward a-b of c and forward a of b-c both make a-b-c.
        self.make("b-c", [{"name": "a", "port": 4000}], created="2026-12-02T00:00:00Z")
        self.make("c", [{"name": "a-b", "port": 3000}], created="2026-12-01T00:00:00Z")

        # The later one is refused even when it is reconciled first.
        later = self.reconcile("b-c")
        self.assertEqual(later["phase"], "Error")
        self.assertIn(
            "forward a not served: a-b-c.dev.example.com is already the host of profile c's forward a-b",
            later["message"],
        )

        earlier = self.reconcile("c")
        self.assertNotEqual(earlier["phase"], "Error")
        self.assertEqual(self.forward_hosts(), {"c-forward.a-b": "a-b-c.dev.example.com"})
        self.assertIsNone(self.k8s.get(f"{SERVICES}/b-c-forwards"))

    def test_made_at_the_same_moment_the_name_decides(self):
        self.make("c", [{"name": "a-b", "port": 3000}])
        self.make("b-c", [{"name": "a", "port": 4000}])

        self.assertNotEqual(self.reconcile("b-c")["phase"], "Error", "b-c comes before c")
        self.assertIn("is already the host of profile b-c's forward a", self.reconcile("c")["message"])

    def test_a_forward_never_takes_a_vscode_host(self):
        defaults = {**self.defaults, "vscodeHostTemplate": "hardcode-{name}.dev.example.com"}
        self.operator = Operator(self.k8s, defaults)

        # Its own, and that of a profile made after it: an Ingress
        # controller could send VS Code's requests, token and all, to the
        # forward's server.
        self.make("old", [{"name": "hardcode", "port": 3000}, {"name": "hardcode-y", "port": 3001}])
        self.make("y-old", [], created="2026-12-05T00:00:00Z")

        message = self.reconcile("old")["message"]
        self.assertIn(
            "forward hardcode not served: hardcode-old.dev.example.com is already this profile's VS Code host",
            message,
        )
        self.assertIn(
            "forward hardcode-y not served: hardcode-y-old.dev.example.com is already profile y-old's VS Code host",
            message,
        )
        self.assertEqual(self.forward_hosts(), {})

    def test_another_ingress_in_the_namespace_keeps_its_host(self):
        self.k8s.create(
            INGRESSES,
            {
                "apiVersion": "networking.k8s.io/v1",
                "kind": "Ingress",
                "metadata": {
                    "name": "hc-hardcode-admin",
                    "namespace": "test",
                    "labels": {manifests.MANAGED_BY: "Helm"},
                },
                "spec": {"rules": [{"host": "hardcode-admin.dev.example.com"}]},
            },
        )
        self.make("admin", [{"name": "hardcode", "port": 3000}])

        self.assertIn(
            "forward hardcode not served: hardcode-admin.dev.example.com is already the host of the Ingress "
            "hc-hardcode-admin",
            self.reconcile("admin")["message"],
        )
        self.assertEqual(self.forward_hosts(), {})

    def test_an_ingress_the_api_refuses_is_said_and_the_others_are_made(self):
        self.make("ryan", [{"name": "web", "port": 3000}])
        self.k8s.refuse["Ingress"] = 422

        status = self.reconcile("ryan")

        self.assertEqual(status["phase"], "Error")
        self.assertIn("forward web not served: its Ingress was refused", status["message"])
        self.assertIsNotNone(self.k8s.get(f"{SERVICES}/ryan-forwards"), "the Service is applied with the others")

    # -- when a forward goes ---------------------------------------------------

    def test_a_forward_that_goes_takes_its_ingress_and_the_last_its_service(self):
        self.make("ryan", [{"name": "web", "port": 3000}, {"name": "api", "port": 9000}])
        self.reconcile("ryan")
        self.assertEqual(sorted(self.forward_hosts()), ["ryan-forward.api", "ryan-forward.web"])

        self.update("ryan", [{"name": "web", "port": 3000}])
        self.reconcile("ryan")
        self.assertEqual(sorted(self.forward_hosts()), ["ryan-forward.web"])
        self.assertEqual([port["port"] for port in self.k8s.get(f"{SERVICES}/ryan-forwards")["spec"]["ports"]], [3000])

        policy = self.k8s.get(f"{NETWORK_POLICIES}/ryan-vscode")
        self.assertEqual([port["port"] for port in policy["spec"]["ingress"][0]["ports"]], [8000, 3000])

        self.update("ryan", None)
        status = self.reconcile("ryan")
        self.assertEqual(self.forward_hosts(), {})
        self.assertIsNone(self.k8s.get(f"{SERVICES}/ryan-forwards"), "no forward, no Service")
        self.assertNotEqual(status["phase"], "Error")

        # The Services every profile has stay.
        for service in ("ryan-squid", "ryan-dns", "ryan-vscode"):
            self.assertIsNotNone(self.k8s.get(f"{SERVICES}/{service}"), service)


class SharedAllowlistTests(unittest.TestCase):
    """
    The cluster's shared entries: in every profile's proxy, those made
    later too, beside its own and HardCode's, without being copied into
    any; a profile switches one off as it does one of HardCode's.
    """

    def setUp(self):
        self.k8s = FakeK8s()
        self.operator = Operator(self.k8s, chart_defaults({"image": "img:1"}))

    def share(self, text):
        """
        The cluster's shared entries, as the admin writes them.
        """
        listed = shared.read(self.k8s, "test")
        shared.write(self.k8s, "test", dataclasses.replace(listed, allowlist=text))

    def make(self, name, own="pypi.org\n"):
        self.k8s.create(PROFILES, profile(name, {"allowlist": own}))
        return self.operator.reconcile(self.k8s.get(f"{PROFILES}/{name}"))

    def given(self, name):
        """
        The allowlist a profile's proxy is given.
        """
        return self.k8s.get(f"{CONFIGMAPS}/{name}-allowlist")["data"]["allowlist.txt"]

    def test_the_proxy_gets_them_under_their_own_heading(self):
        defaults = shared.with_shared(chart_defaults(), shared.Shared(allowlist="artifacts.example.com\n"))
        spec = manifests.effective_spec(profile("p"), defaults)

        self.assertEqual(spec["clusterSharedAllowlist"], "artifacts.example.com\n")
        self.assertIn(
            f"\n{allowlist.heading(allowlist.SHARED_SECTION)}\nartifacts.example.com\n", spec["proxyAllowlist"]
        )
        self.assertNotIn("artifacts.example.com", spec["allowlist"], "the profile's own stay its own")

    def test_a_shared_entry_reaches_every_profile_those_made_later_too(self):
        self.make("old")
        self.assertNotIn("artifacts.example.com", self.given("old"))

        self.share("artifacts.example.com\n")

        # The list changed the profile's policy: held a few seconds, as any
        # change of it is, then the proxy is given it.
        self.assertGreater(self.operator.change_hold(self.k8s.get(f"{PROFILES}/old")), 0)
        self.operator.reconcile(self.k8s.get(f"{PROFILES}/old"))
        self.assertIn("\nartifacts.example.com\n", self.given("old"))

        self.make("new")
        self.assertIn("\nartifacts.example.com\n", self.given("new"))
        self.assertEqual(self.k8s.get(f"{PROFILES}/new")["spec"]["allowlist"], "pypi.org\n", "nothing copied into it")

    def test_a_profile_switches_one_off(self):
        self.share("artifacts.example.com\nsonar.example.com rw\n")
        self.make("p", own="pypi.org\noff sonar.example.com\n")

        self.assertIn("\nartifacts.example.com\n", self.given("p"))
        self.assertIn("\n#sonar.example.com", self.given("p"))
        self.assertFalse(
            [item for item in allowlist.parse(self.given("p")) if item.enabled and item.entry == "sonar.example.com"]
        )


class ChartSharedAllowlistTests(unittest.TestCase):
    """
    The chart's shared list (profileDefaults.sharedAllowlist): in every
    profile's proxy, those made later too, after HardCode's entries and
    before the cluster's shared list and the profile's own; a profile
    switches one off as it does one of HardCode's, and a line of it that
    isn't an entry is never given to a proxy, and said in every status.
    """

    CHART = "chart.example.com\ngit.example.com/team rw\n"

    def setUp(self):
        self.k8s = FakeK8s()
        self.operator = Operator(self.k8s, chart_defaults({"image": "img:1", "sharedAllowlist": self.CHART}))

    def make(self, name, own="pypi.org\n"):
        self.k8s.create(PROFILES, profile(name, {"allowlist": own}))
        return self.operator.reconcile(self.k8s.get(f"{PROFILES}/{name}"))

    def given(self, name):
        """
        The allowlist a profile's proxy is given.
        """
        return self.k8s.get(f"{CONFIGMAPS}/{name}-allowlist")["data"]["allowlist.txt"]

    def test_every_profile_has_them_those_made_later_too(self):
        self.make("old")
        self.make("new")

        for name in ("old", "new"):
            self.assertIn(
                f"\n{allowlist.heading(allowlist.CHART_SECTION)}\nchart.example.com\ngit.example.com/team        rw\n",
                self.given(name),
            )
            self.assertEqual(self.k8s.get(f"{PROFILES}/{name}")["spec"]["allowlist"], "pypi.org\n", "nothing copied")

    def test_hardcodes_then_the_charts_then_the_clusters_then_its_own(self):
        listed = shared.read(self.k8s, "test")
        shared.write(self.k8s, "test", dataclasses.replace(listed, allowlist="cluster.example.com\n"))
        self.make("p", own="mine.example.com\n")

        lines = self.given("p").splitlines()
        order = [
            lines.index(allowlist.heading("VS Code")),
            lines.index(allowlist.heading(allowlist.CHART_SECTION)),
            lines.index("chart.example.com"),
            lines.index(allowlist.heading(allowlist.SHARED_SECTION)),
            lines.index("cluster.example.com"),
            lines.index(allowlist.heading("Custom")),
            lines.index("mine.example.com"),
        ]
        self.assertEqual(order, sorted(order))

    def test_a_profile_switches_one_off(self):
        self.make("p", own="pypi.org\noff chart.example.com\n")

        self.assertIn("\n#chart.example.com", self.given("p"))
        self.assertFalse(
            [item for item in allowlist.parse(self.given("p")) if item.enabled and item.entry == "chart.example.com"]
        )

    def test_a_line_that_isnt_an_entry_is_left_out_and_said_in_every_status(self):
        self.operator = Operator(
            self.k8s,
            chart_defaults({"image": "img:1", "sharedAllowlist": "good.example.com\nnot an entry\noff x.org\n"}),
        )

        for name in ("a", "b"):
            status = self.make(name)

            self.assertIn(
                "the chart's profileDefaults.sharedAllowlist: not an entry: not an allowlist entry", status["message"]
            )
            self.assertIn("off x.org: an off line belongs in a profile's own allowlist", status["message"])
            self.assertNotEqual(status["phase"], "Error", "the rest of the list is served")
            self.assertIn("\ngood.example.com\n", self.given(name))
            self.assertFalse([item for item in allowlist.parse(self.given(name)) if item.invalid], "no proxy stops")


class AccessOptionTests(unittest.TestCase):
    """
    Access options (profileDefaults.access): named sets of Ingress
    annotations a profile picks by name. Each lays its annotations over the
    chart's, key by key, on VS Code's Ingress and on the forwards'; nothing
    else. One the profile can't have leaves it without any Ingress, never
    on the default.
    """

    OPTIONS = {
        "developers": {
            "description": "All developers",
            "ingressAnnotations": {"router.middlewares": "hardcode-developers@kubernetescrd"},
        },
        "ryan": {
            "description": "Ryan only",
            "ingressAnnotations": {"router.middlewares": "hardcode-developer-ryan@kubernetescrd"},
            "forwardIngressAnnotations": {"router.middlewares": "hardcode-developers@kubernetescrd"},
        },
    }

    def setUp(self):
        self.k8s = FakeK8s()
        self.defaults = self.chart()
        self.operator = Operator(self.k8s, self.defaults)

    def chart(self, options=None, default="developers", **more):
        """
        The chart's profileDefaults with access *options* (``OPTIONS`` by
        default) and *default*, and Ingress settings of its own: a class,
        annotations for VS Code and the forwards, and TLS Secrets.
        """
        return chart_defaults(
            {
                "image": "img:1",
                "forwardHostTemplate": FORWARD_TEMPLATE,
                "ingressClassName": "traefik",
                "ingressAnnotations": {"router.entrypoints": "websecure", "router.middlewares": "chart-wide"},
                "ingressTLSSecret": "vscode-tls",
                "forwardIngressTLSSecret": "forwards-tls",
                "access": {"default": default, "options": self.OPTIONS if options is None else options},
                **more,
            }
        )

    def rendered(self, spec, defaults=None):
        """
        What a profile ryan with a host, a forward and *spec* renders into.
        """
        ctx = {"dnsClusterIP": "10.96.0.5", "caCert": "C", "allowlistHash": "h"}
        full = {"vscodeHost": "ryan.example.com", "forwards": [{"name": "web", "port": 3000}], **spec}

        return manifests.render(profile("ryan", full), defaults or self.defaults, ctx)

    def annotations(self, objects):
        """
        The annotations of the VS Code Ingress and of forward web's, in
        what a profile renders into; ``None`` for one it hasn't.
        """
        found = {obj["metadata"]["name"]: obj["metadata"]["annotations"] for obj in objects if obj["kind"] == "Ingress"}

        return found.get("ryan-vscode"), found.get("ryan-forward.web")

    def ingresses(self):
        """
        The names of the Ingresses in the API.
        """
        return sorted(
            obj["metadata"]["name"] for path, obj in self.k8s.store.items() if path.startswith(f"{INGRESSES}/")
        )

    # -- which option -----------------------------------------------------------

    def test_a_profile_has_its_own_or_the_default(self):
        option, problem = manifests.access_option({"access": "ryan"}, self.defaults)
        self.assertEqual((option.name, option.description, problem), ("ryan", "Ryan only", ""))

        option, problem = manifests.access_option({}, self.defaults)
        self.assertEqual((option.name, problem), ("developers", ""))

        self.assertEqual(manifests.access_option({}, self.chart(default="")), (None, ""), "no default: none")
        self.assertEqual(manifests.access_option({}, chart_defaults()), (None, ""), "no options: none")

    def test_an_option_the_chart_doesnt_have_is_a_problem_never_the_default(self):
        option, problem = manifests.access_option({"access": "priya"}, self.defaults)

        self.assertIsNone(option)
        self.assertEqual(problem, "its access option priya isn't one of the chart's (profileDefaults.access.options)")
        self.assertIsNone(manifests.access_option({"access": "ryan"}, chart_defaults())[0], "nor without options")

    def test_a_default_the_chart_doesnt_have_is_a_problem(self):
        option, problem = manifests.access_option({}, self.chart(default="gone"))

        self.assertIsNone(option)
        self.assertIn("the chart's default access option gone (profileDefaults.access.default)", problem)

    def test_an_option_that_sets_more_than_annotations_is_none(self):
        options = {
            "hosts": {"ingressAnnotations": {"a": "b"}, "host": "elsewhere.example.com"},
            "numbers": {"ingressAnnotations": {"a": 1}},
            "Bad_Name": {"ingressAnnotations": {"a": "b"}},
        }

        self.assertEqual(manifests.access_options(self.chart(options)), {})
        for name in options:
            self.assertTrue(manifests.access_option({"access": name}, self.chart(options))[1], name)

    def test_access_settings_the_chart_would_refuse_leave_every_profile_without_ingresses(self):
        broken = {
            "not a map": ["developers"],
            "a key it doesn't take": {"Default": "developers", "options": self.OPTIONS},
            "options that aren't a map": {"default": "", "options": ["developers"]},
            "a default that isn't a name": {"default": 5, "options": self.OPTIONS},
        }

        for case, access in broken.items():
            defaults = {**self.defaults, "access": access}

            for spec in ({}, {"access": "ryan"}):
                option, problem = manifests.access_option(spec, defaults)
                self.assertIsNone(option, case)
                self.assertTrue(problem.startswith("the chart's profileDefaults.access"), f"{case}: {problem}")

            self.assertEqual(self.annotations(self.rendered({}, defaults)), (None, None), case)
            self.assertEqual(manifests.access_options(defaults), {}, case)

    def test_no_access_settings_at_all_is_none(self):
        defaults = {key: value for key, value in self.defaults.items() if key != "access"}

        self.assertEqual(manifests.access_option({}, defaults), (None, ""))

    # -- what it changes ---------------------------------------------------------

    def test_vscode_has_the_charts_annotations_with_the_options_over_them(self):
        vscode, _ = self.annotations(self.rendered({"access": "ryan"}))

        self.assertEqual(
            vscode,
            {"router.entrypoints": "websecure", "router.middlewares": "hardcode-developer-ryan@kubernetescrd"},
            "the option's key replaces the chart's; the chart's others stay",
        )

    def test_the_forwards_have_the_options_for_forwards(self):
        _, forward = self.annotations(self.rendered({"access": "ryan"}))

        self.assertEqual(
            forward,
            {"router.entrypoints": "websecure", "router.middlewares": "hardcode-developers@kubernetescrd"},
        )

    def test_without_its_own_for_forwards_an_option_gives_them_its_ingress_annotations(self):
        _, forward = self.annotations(self.rendered({"access": "developers"}))

        self.assertEqual(
            forward,
            {"router.entrypoints": "websecure", "router.middlewares": "hardcode-developers@kubernetescrd"},
        )

    def test_the_forwards_base_is_the_charts_for_forwards_when_it_has_them(self):
        defaults = self.chart(forwardIngressAnnotations={"router.entrypoints": "forwards", "cert": "wildcard-dev"})
        _, forward = self.annotations(self.rendered({"access": "ryan"}, defaults))

        self.assertEqual(
            forward,
            {
                "router.entrypoints": "forwards",
                "cert": "wildcard-dev",
                "router.middlewares": "hardcode-developers@kubernetescrd",
            },
        )

    def test_an_empty_map_for_the_forwards_lays_nothing_over_them(self):
        options = {**self.OPTIONS, "ryan": {**self.OPTIONS["ryan"], "forwardIngressAnnotations": {}}}
        vscode, forward = self.annotations(self.rendered({"access": "ryan"}, self.chart(options)))

        self.assertEqual(vscode["router.middlewares"], "hardcode-developer-ryan@kubernetescrd")
        self.assertEqual(
            forward,
            {"router.entrypoints": "websecure", "router.middlewares": "chart-wide"},
            "the forwards keep the chart's, not the option's ingressAnnotations",
        )

    def test_none_for_the_forwards_gives_them_the_options_ingress_annotations(self):
        options = {**self.OPTIONS, "ryan": {**self.OPTIONS["ryan"], "forwardIngressAnnotations": None}}
        _, forward = self.annotations(self.rendered({"access": "ryan"}, self.chart(options)))

        self.assertEqual(forward["router.middlewares"], "hardcode-developer-ryan@kubernetescrd")
        self.assertIsNone(manifests.access_options(self.chart(options))["ryan"].forward_ingress_annotations)

    def test_hosts_and_certificates_stay_the_charts(self):
        objects = self.rendered({"access": "ryan"})
        vscode = find(objects, "Ingress", "ryan-vscode")
        forward = find(objects, "Ingress", "ryan-forward.web")

        self.assertEqual(
            (
                vscode["spec"]["rules"][0]["host"],
                vscode["spec"]["tls"][0]["secretName"],
                vscode["spec"]["ingressClassName"],
            ),
            ("ryan.example.com", "vscode-tls", "traefik"),
        )
        self.assertEqual(
            (forward["spec"]["rules"][0]["host"], forward["spec"]["tls"][0]["secretName"]),
            ("web-ryan.dev.example.com", "forwards-tls"),
        )

    def test_without_options_the_charts_annotations_as_ever(self):
        defaults = self.chart(options={}, default="")
        vscode, forward = self.annotations(self.rendered({}, defaults))

        expected = {"router.entrypoints": "websecure", "router.middlewares": "chart-wide"}
        self.assertEqual((vscode, forward), (expected, expected))
        self.assertEqual(manifests.effective_spec(profile("ryan"), defaults)["accessProblem"], "")

    # -- failing closed ----------------------------------------------------------

    def test_an_unknown_option_renders_no_ingress_at_all(self):
        objects = self.rendered({"access": "priya"})

        self.assertEqual(self.annotations(objects), (None, None), "no VS Code Ingress, no forward's, not the default's")
        self.assertFalse([obj for obj in objects if obj["metadata"]["name"] == "ryan-forwards"], "nor their Service")

        spec = manifests.effective_spec(profile("ryan", {"access": "priya"}), self.defaults)
        self.assertEqual(spec["accessOption"], "")
        self.assertIn("priya", spec["accessProblem"])

    def test_an_option_removed_from_the_chart_takes_the_ingresses_away_and_says_why(self):
        spec = {"vscodeHost": "ryan.example.com", "forwards": [{"name": "web", "port": 3000}], "access": "ryan"}
        self.k8s.create(PROFILES, profile("ryan", spec))

        status = self.operator.reconcile(self.k8s.get(f"{PROFILES}/ryan"))
        self.assertEqual(self.ingresses(), ["ryan-forward.web", "ryan-vscode"])
        self.assertNotEqual(status["phase"], "Error")

        # The chart is deployed again without the option: the operator
        # starts with the new profileDefaults.
        without_ryan = {"developers": self.OPTIONS["developers"]}
        self.operator = Operator(self.k8s, self.chart(without_ryan))
        status = self.operator.reconcile(self.k8s.get(f"{PROFILES}/ryan"))

        self.assertEqual(self.ingresses(), [], "both Ingresses removed, none on the default")
        self.assertIsNone(self.k8s.get(f"{SERVICES}/ryan-forwards"))
        self.assertEqual(status["phase"], "Error")
        self.assertIn(
            "Ingresses not applied: its access option ryan isn't one of the chart's (profileDefaults.access.options)",
            status["message"],
        )
        self.assertNotIn("forward web not served", status["message"], "said once, for every Ingress")

        # The rest of the profile runs.
        self.assertIsNotNone(self.k8s.get(f"{STATEFULSETS}/ryan-vscode"))
        self.assertIsNotNone(self.k8s.get(f"{CONFIGMAPS}/ryan-allowlist"))

    def test_the_ingresses_go_before_anything_else_in_the_pass_can_fail(self):
        spec = {"vscodeHost": "ryan.example.com", "forwards": [{"name": "web", "port": 3000}], "access": "ryan"}
        self.k8s.create(PROFILES, profile("ryan", spec))
        self.operator.reconcile(self.k8s.get(f"{PROFILES}/ryan"))
        self.assertEqual(self.ingresses(), ["ryan-forward.web", "ryan-vscode"])

        # The option goes from the chart, and the pass then fails early on.
        self.operator = Operator(self.k8s, self.chart({"developers": self.OPTIONS["developers"]}))

        def failing(profile, names):
            raise RuntimeError("the CA can't be read")

        self.operator._proxy_ca = failing

        with self.assertRaises(RuntimeError):
            self.operator.reconcile(self.k8s.get(f"{PROFILES}/ryan"))

        self.assertEqual(self.ingresses(), [], "removed before the failure")

    # -- a CRD older than the chart ------------------------------------------------

    def test_a_crd_that_drops_the_option_fails_every_profile_closed(self):
        self.k8s.profile_crd_lacks = {"access"}
        self.k8s.create(PROFILES, profile("ryan", {"vscodeHost": "ryan.example.com", "access": "ryan"}))

        self.assertEqual(self.operator.check_crd(), manifests.CRD_WITHOUT_ACCESS)
        self.assertEqual(self.k8s.dry_runs, [PROFILES], "asked in a dry run")
        self.assertEqual(
            [obj["metadata"]["name"] for path, obj in self.k8s.store.items() if path.startswith(f"{PROFILES}/")],
            ["ryan"],
            "and nothing made",
        )

        status = self.operator.reconcile(self.k8s.get(f"{PROFILES}/ryan"))
        self.assertEqual(self.ingresses(), [], "no Ingress, not the default's")
        self.assertEqual(status["phase"], "Error")
        self.assertIn(f"Ingresses not applied: {manifests.CRD_WITHOUT_ACCESS}", status["message"])

    def test_applying_the_crd_clears_it_at_the_next_resync(self):
        self.k8s.profile_crd_lacks = {"access"}
        self.operator.check_crd()
        self.k8s.create(PROFILES, profile("ryan", {"vscodeHost": "ryan.example.com"}))

        # The chart's CRD is applied; the next resync looks again.
        self.k8s.profile_crd_lacks = set()
        self.operator.enqueue = lambda name, delay=0.3: None
        self.operator.resync_all()
        self.assertEqual(self.operator.crd_problem, "")

        status = self.operator.reconcile(self.k8s.get(f"{PROFILES}/ryan"))
        self.assertEqual(self.ingresses(), ["ryan-vscode"])
        self.assertNotEqual(status["phase"], "Error")

    def wait_for(self, condition, seconds=10.0):
        """
        Wait, for *seconds* at most, until *condition* holds: for what a
        background thread of the operator's does.
        """
        deadline = time.monotonic() + seconds
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.01)

        return condition()

    def test_the_operator_asks_as_it_starts(self):
        self.k8s.profile_crd_lacks = {"access"}

        self.operator.start(resync_seconds=3600)
        answered = self.wait_for(lambda: self.operator.crd_problem == manifests.CRD_WITHOUT_ACCESS)
        self.operator.stop.set()

        self.assertTrue(answered, self.operator.crd_problem)
        self.assertEqual(self.k8s.dry_run_timeouts[0], operator.CRD_CHECK_TIMEOUT, "an ask of its own length")

    def test_without_options_nothing_is_asked(self):
        self.k8s.profile_crd_lacks = {"access"}
        operator = Operator(self.k8s, self.chart(options={}, default=""))

        self.assertEqual(operator.check_crd(), "")
        self.assertEqual(self.k8s.dry_runs, [])

    def test_a_check_that_fails_keeps_a_crd_that_keeps_the_option(self):
        self.k8s.create(PROFILES, profile("ryan", {"vscodeHost": "ryan.example.com", "access": "ryan"}))
        self.assertEqual(self.operator.check_crd(), "")
        self.operator.reconcile(self.k8s.get(f"{PROFILES}/ryan"))
        self.assertEqual(self.ingresses(), ["ryan-vscode"])

        # A hiccup at the next resync: the last answer stands, and the
        # Ingress with it.
        self.k8s.refuse_dry_run = 503
        self.assertEqual(self.operator.check_crd(), "")
        status = self.operator.reconcile(self.k8s.get(f"{PROFILES}/ryan"))
        self.assertEqual(self.ingresses(), ["ryan-vscode"])
        self.assertNotEqual(status["phase"], "Error")

    def test_a_check_that_fails_keeps_a_crd_that_drops_the_option(self):
        self.k8s.profile_crd_lacks = {"access"}
        self.assertEqual(self.operator.check_crd(), manifests.CRD_WITHOUT_ACCESS)

        self.k8s.refuse_dry_run = 503
        self.assertEqual(self.operator.check_crd(), manifests.CRD_WITHOUT_ACCESS, "still closed")

    def test_a_check_that_has_never_been_made_fails_closed_until_it_is(self):
        self.k8s.refuse_dry_run = 400

        for _ in range(2):
            problem = self.operator.check_crd()
            self.assertTrue(
                problem.startswith("the cluster's Profile CRD couldn't be checked for spec.access"), problem
            )
            self.assertIsNone(manifests.access_option({}, self.operator.inherited("test"))[0])

        # The next resync gets an answer: open again.
        self.k8s.refuse_dry_run = 0
        self.assertEqual(self.operator.check_crd(), "")
        self.assertEqual(manifests.access_option({}, self.operator.inherited("test"))[0].name, "developers")

    def ingress_deletions(self):
        """
        The Ingresses deleted so far, by path.
        """
        return [path for path in self.k8s.deleted if path.startswith(f"{INGRESSES}/")]

    def restarted(self, now):
        """
        A new operator, as after a restart, on the clock *now* (a one-item
        list the test moves), waiting for its CRD's answer as start()
        makes it, with the reconciles it queues recorded in
        ``self.enqueued`` rather than timed.
        """
        restarted = Operator(self.k8s, self.defaults, clock=lambda: now[0])
        self.enqueued = []
        restarted.enqueue = lambda name, delay=0.3: self.enqueued.append(name)
        restarted.begin_crd_wait()

        return restarted

    def with_an_ingress(self):
        """
        Profile ryan, with its VS Code Ingress made by an operator that had
        its answer.
        """
        self.k8s.create(PROFILES, profile("ryan", {"vscodeHost": "ryan.example.com", "access": "ryan"}))
        self.operator.check_crd()
        self.operator.reconcile(self.k8s.get(f"{PROFILES}/ryan"))
        self.assertEqual(self.ingresses(), ["ryan-vscode"])

    def test_start_returns_at_once_whatever_the_asks_take(self):
        asking = threading.Event()
        done = threading.Event()

        def slow(path, obj, dry_run=False, timeout=30):
            # Every ask takes its whole timeout, and longer.
            asking.set()
            done.wait(timeout=30)
            raise OSError("timed out")

        self.k8s.create = slow

        began = time.monotonic()
        self.operator.start(resync_seconds=3600)
        took = time.monotonic() - began

        self.assertTrue(asking.wait(timeout=5), "the ask runs, in the background")
        problem = self.operator.crd_problem
        self.operator.stop.set()
        done.set()

        self.assertLess(took, 1.0, "start() waits for no ask")
        self.assertEqual(problem, operator.CRD_NOT_CHECKED_YET, "closed until it has asked")

    def test_a_first_failure_then_an_answer_prunes_no_ingress(self):
        self.with_an_ingress()
        now = [0.0]
        restarted = self.restarted(now)

        # The first ask meets an API server that is restarting.
        self.k8s.refuse_next_dry_runs = 1
        self.assertFalse(restarted.crd_check_step())

        # The watch's events and the resync are held, not reconciled.
        applied = len(self.k8s.applied)
        restarted.reconcile_by_name("ryan")
        self.assertEqual(len(self.k8s.applied), applied, "nothing applied while it waits")
        self.assertEqual(self.ingresses(), ["ryan-vscode"])

        # The next ask is answered: the held reconcile goes ahead, with it.
        now[0] = 1.0
        self.assertTrue(restarted.crd_check_step())
        self.assertIn("ryan", self.enqueued)

        restarted.reconcile_by_name("ryan")
        self.assertEqual(self.ingresses(), ["ryan-vscode"])
        self.assertEqual(self.ingress_deletions(), [], "never pruned")

    def test_reconciles_are_held_then_released_by_the_first_answer(self):
        self.k8s.create(PROFILES, profile("ryan", {"vscodeHost": "ryan.example.com"}))
        self.k8s.create(PROFILES, profile("lee", {"vscodeHost": "lee.example.com"}))
        restarted = self.restarted([0.0])
        self.k8s.refuse_next_dry_runs = 1

        self.assertFalse(restarted.crd_check_step())
        for name in ("ryan", "lee"):
            restarted.reconcile_by_name(name)

        self.assertTrue(restarted.holding())
        self.assertEqual(self.ingresses(), [], "none made meanwhile")
        self.assertEqual(self.enqueued, [])

        self.assertTrue(restarted.crd_check_step())
        self.assertFalse(restarted.holding())
        self.assertEqual(sorted(set(self.enqueued)), ["lee", "ryan"], "the held ones, and every profile")

    def test_at_the_deadline_an_unknown_answer_fails_closed(self):
        self.with_an_ingress()
        now = [0.0]
        restarted = self.restarted(now)
        self.k8s.refuse_dry_run = 503

        self.assertFalse(restarted.crd_check_step())
        restarted.reconcile_by_name("ryan")
        self.assertEqual(self.ingresses(), ["ryan-vscode"], "held, not pruned, within the wait")

        # The wait is up, and still no answer: the held reconcile goes ahead,
        # closed, and the asks carry on.
        now[0] = operator.CRD_HOLD_SECONDS
        self.assertFalse(restarted.crd_check_step())
        self.assertEqual(self.enqueued, ["ryan"])
        self.assertFalse(restarted.holding())

        status = restarted.reconcile(self.k8s.get(f"{PROFILES}/ryan"))
        self.assertEqual(self.ingresses(), [])
        self.assertIn("couldn't be checked for spec.access", status["message"])

    def test_the_asks_survive_whatever_one_raises(self):
        restarted = self.restarted([0.0])
        asks = []
        check = restarted.check_crd

        def failing_once():
            asks.append(1)
            if len(asks) == 1:
                raise RuntimeError("something nobody expected")
            return check()

        restarted.check_crd = failing_once

        with mock.patch.object(operator, "CRD_CHECK_WAITS", (0.0,)):
            restarted._crd_check_loop()

        self.assertEqual(len(asks), 2, "asked again after the exception")
        self.assertEqual(restarted.crd_problem, "")

    def test_an_answer_that_isnt_a_profile_or_is_cut_short_is_no_answer(self):
        self.assertEqual(self.operator.check_crd(), "")

        answers = {
            "a body that isn't JSON": lambda path, obj, dry_run=False, timeout=30: "<html>Bad Gateway</html>",
            "a list": lambda path, obj, dry_run=False, timeout=30: [],
        }

        def cut_short(path, obj, dry_run=False, timeout=30):
            raise http.client.IncompleteRead(b"{")

        answers["a read cut short"] = cut_short

        for case, create in answers.items():
            self.k8s.create = create
            self.assertEqual(self.operator.check_crd(), "", f"{case}: the last answer stands")

            restarted = self.restarted([0.0])
            self.assertFalse(restarted.crd_check_step(), f"{case}: no answer, and nothing raised")
            self.assertIn("couldn't be checked", restarted.crd_problem, f"{case}: no answer yet, closed")

    def test_a_default_that_isnt_an_option_leaves_every_profile_without_ingresses(self):
        self.operator = Operator(self.k8s, self.chart(default="gone"))
        self.k8s.create(PROFILES, profile("ryan", {"vscodeHost": "ryan.example.com", "vscodeToken": "fixed-token"}))

        status = self.operator.reconcile(self.k8s.get(f"{PROFILES}/ryan"))

        self.assertEqual(self.ingresses(), [])
        self.assertIn("Ingresses not applied: the chart's default access option gone", status["message"])


class DeclarativeOperatorTests(unittest.TestCase):
    """
    The operator in declarative mode (the chart's admin.declarative): the
    cluster's shared list (the ConfigMap hardcode-shared) shapes no profile.
    """

    def setUp(self):
        self.k8s = FakeK8s()
        self.defaults = chart_defaults({"image": "img:1", "forwardHostTemplate": FORWARD_TEMPLATE})
        self.k8s.create(PROFILES, profile("ryan", {"vscodeHost": "ryan.example.com", "vscodeToken": "fixed-token"}))

    def rendered(self, declarative):
        """
        Everything profile ryan has in the API once reconciled (by kind and
        name: kind, its data or spec), with or without *declarative*, in a
        cluster of its own.
        """
        self.k8s = FakeK8s()
        self.k8s.create(PROFILES, profile("ryan", {"vscodeHost": "ryan.example.com", "vscodeToken": "fixed-token"}))
        listed = shared.Shared(allowlist="cluster.example.com\n", forwards=[{"name": "docs", "port": 8080}])
        shared.write(self.k8s, "test", listed)

        operator = Operator(self.k8s, self.defaults, declarative=declarative)
        operator._proxy_ca = lambda profile, names: "CA"
        status = operator.reconcile(self.k8s.get(f"{PROFILES}/ryan"))

        owned = {}
        for path, obj in self.k8s.store.items():
            if obj["metadata"].get("labels", {}).get(manifests.LABEL_PROFILE) == "ryan":
                owned[(obj["kind"], obj["metadata"]["name"])] = obj.get("data") or obj.get("spec")

        return owned, status

    def test_the_shared_list_has_no_effect_on_what_is_rendered(self):
        declared, _ = self.rendered(declarative=True)
        listed, _ = self.rendered(declarative=False)

        self.assertNotIn("cluster.example.com", declared[("ConfigMap", "ryan-allowlist")]["allowlist.txt"])
        self.assertNotIn(("Ingress", "ryan-forward.docs"), declared)
        self.assertIn("cluster.example.com", listed[("ConfigMap", "ryan-allowlist")]["allowlist.txt"])
        self.assertIn(("Ingress", "ryan-forward.docs"), listed)

        # Without the ConfigMap at all, the same as in declarative mode.
        self.k8s = FakeK8s()
        self.k8s.create(PROFILES, profile("ryan", {"vscodeHost": "ryan.example.com", "vscodeToken": "fixed-token"}))
        operator = Operator(self.k8s, self.defaults)
        operator._proxy_ca = lambda profile, names: "CA"
        operator.reconcile(self.k8s.get(f"{PROFILES}/ryan"))
        without = {
            (obj["kind"], obj["metadata"]["name"]): obj.get("data") or obj.get("spec")
            for obj in self.k8s.store.values()
            if obj["metadata"].get("labels", {}).get(manifests.LABEL_PROFILE) == "ryan"
        }
        self.assertEqual(declared, without)

    def test_a_profile_the_release_didnt_make_says_so(self):
        self.k8s.create(PROFILES, profile("chart-made"))
        self.k8s.store[f"{PROFILES}/chart-made"]["metadata"]["annotations"] = {manifests.ANNOTATION_RELEASE: "hc"}

        declared = Operator(self.k8s, self.defaults, declarative=True, release="hc")
        declared._proxy_ca = lambda profile, names: "CA"

        outside = declared.reconcile(self.k8s.get(f"{PROFILES}/ryan"))
        self.assertIn(manifests.NOT_IN_DEPLOYMENT, outside["message"])
        self.assertNotEqual(outside["phase"], "Error", "it runs, as it did")

        inside = declared.reconcile(self.k8s.get(f"{PROFILES}/chart-made"))
        self.assertNotIn(manifests.NOT_IN_DEPLOYMENT, inside["message"])

        # Another release's, or none known, isn't this deployment's.
        self.assertFalse(manifests.in_release(self.k8s.get(f"{PROFILES}/chart-made"), "other"))
        self.assertFalse(manifests.in_release(self.k8s.get(f"{PROFILES}/chart-made"), ""))

        # Without declarative mode, nothing is said.
        listed = Operator(self.k8s, self.defaults, release="hc")
        listed._proxy_ca = lambda profile, names: "CA"
        self.assertNotIn(manifests.NOT_IN_DEPLOYMENT, listed.reconcile(self.k8s.get(f"{PROFILES}/ryan"))["message"])

    def test_a_shared_list_nobody_can_read_isnt_said_either(self):
        self.k8s.store[shared.path("test")] = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": shared.NAME, "namespace": "test", "resourceVersion": "1"},
            "data": {shared.FORWARDS: "{"},
        }

        status = Operator(self.k8s, self.defaults, declarative=True).reconcile(self.k8s.get(f"{PROFILES}/ryan"))
        self.assertNotIn(shared.NAME, status["message"])
        self.assertEqual(
            Operator(self.k8s, self.defaults, declarative=True).inherited("test")[manifests.SHARED],
            {
                "allowlist": "",
                "forwards": [],
            },
        )


class SharedVolumeTests(unittest.TestCase):
    """
    The chart's profileDefaults.shared, the shared volume's size and
    storage class, reaches every profile's claim, beside the cluster's
    shared list, which the operator and the admin carry in the same
    profileDefaults.
    """

    def test_the_operator_gives_the_claim_the_charts_size_and_class(self):
        k8s = FakeK8s()
        k8s.create(CONFIGMAPS, {"metadata": {"name": shared.NAME}, "data": {shared.ALLOWLIST: "a.example.com\n"}})
        operator = Operator(k8s, chart_defaults({"image": "img:1", "shared": {"size": "50Gi", "storageClass": "fast"}}))
        k8s.create(PROFILES, profile("p"))

        operator.reconcile(k8s.get(f"{PROFILES}/p"))

        claims = k8s.get(f"{STATEFULSETS}/p-vscode")["spec"]["volumeClaimTemplates"]
        claim = next(item for item in claims if item["metadata"]["name"] == "shared")
        self.assertEqual(
            (claim["spec"]["resources"]["requests"]["storage"], claim["spec"].get("storageClassName")),
            ("50Gi", "fast"),
        )

    def test_the_shared_list_has_a_key_of_its_own(self):
        values = yaml.safe_load(VALUES.read_text(encoding="utf-8"))["profileDefaults"]
        inherited = shared.with_shared(values, shared.Shared(allowlist="a.example.com\n"))

        self.assertNotIn(manifests.SHARED, values, "no key of the chart's is replaced")
        self.assertEqual(inherited["shared"], values["shared"])


class RestartsTests(unittest.TestCase):
    """
    What a change of a profile restarts (manifests.restarts): the components
    whose pod template it changes.
    """

    def setUp(self):
        self.defaults = chart_defaults({"image": "img:1"})
        self.before = profile("p5")

    def after(self, **spec):
        changed = profile("p5")
        changed["spec"] = {**changed.get("spec", {}), **spec}
        return changed

    def test_an_allowlist_restarts_the_proxy_and_the_dns_server(self):
        restarted = manifests.restarts(self.before, self.after(allowlist="pypi.org\nexample.com\n"), self.defaults)
        self.assertEqual(restarted, ["squid", "coredns"])

    def test_packages_restart_vscode(self):
        self.assertEqual(manifests.restarts(self.before, self.after(packages=["jq"]), self.defaults), ["vscode"])

    def test_a_setup_script_restarts_vscode(self):
        script = self.after(setup="echo one\n")

        self.assertEqual(manifests.restarts(self.before, script, self.defaults), ["vscode"])
        self.assertEqual(manifests.restarts(script, self.after(setup="echo two\n"), self.defaults), ["vscode"])
        self.assertEqual(manifests.restarts(script, self.before, self.defaults), ["vscode"], "and taking it away")
        self.assertEqual(manifests.restarts(script, self.after(setup="echo one\n"), self.defaults), [])

    def test_secrets_for_the_environment_restart_vscode(self):
        secrets = self.after(envFrom=[{"secret": "p5-dev"}])

        self.assertEqual(manifests.restarts(self.before, secrets, self.defaults), ["vscode"])
        self.assertEqual(manifests.restarts(secrets, self.before, self.defaults), ["vscode"], "and taking them away")

    def test_suspending_and_nothing_restart_nothing(self):
        self.assertEqual(manifests.restarts(self.before, self.after(suspended=True), self.defaults), [])
        self.assertEqual(manifests.restarts(self.before, profile("p5"), self.defaults), [])

    def test_nothing_is_said_without_the_charts_images(self):
        self.assertEqual(manifests.restarts(self.before, self.after(packages=["jq"]), {"image": "img:1"}), [])


class EnvFromRenderTests(unittest.TestCase):
    """
    spec.envFrom: Secrets whose keys become the VS Code container's
    environment, and no other container's.
    """

    CTX = {"dnsClusterIP": "10.96.0.5", "caCert": "CERT", "allowlistHash": "h", "tokenHash": "t"}

    def containers(self, spec):
        """
        Every container of a profile with *spec*, by (workload, container).
        """
        return containers_of(manifests.render(profile("p", spec), chart_defaults(), self.CTX))

    def test_only_the_vscode_container_takes_the_secrets(self):
        containers = self.containers({"envFrom": [{"secret": "p-dev"}, {"secret": "p-tokens"}]})

        self.assertEqual(
            containers[("p-vscode", "vscode")]["envFrom"],
            [{"secretRef": {"name": "p-dev"}}, {"secretRef": {"name": "p-tokens"}}],
            "in the profile's order: of two with the same key, the later wins",
        )

        others = [key for key, container in containers.items() if "envFrom" in container and key[1] != "vscode"]
        self.assertEqual(others, [], "not Docker, squid, CoreDNS or any init container")
        self.assertIn(("p-vscode", "docker"), containers)
        self.assertIn(("p-squid", "squid"), containers)
        self.assertIn(("p-coredns", "coredns"), containers)

    def test_the_containers_own_environment_still_wins(self):
        # Kubernetes gives env precedence over envFrom: the operator's
        # variables and the profile's own keep their values.
        vscode = self.containers({"envFrom": [{"secret": "p-dev"}], "env": {"EDITOR": "vim"}})[("p-vscode", "vscode")]

        self.assertEqual(env_of(vscode)["EDITOR"], "vim")
        self.assertIn("HTTPS_PROXY", env_of(vscode))
        self.assertEqual(vscode["envFrom"], [{"secretRef": {"name": "p-dev"}}])

    def test_without_secrets_the_container_is_as_it_was(self):
        for spec in ({}, {"envFrom": []}, {"envFrom": None}):
            with self.subTest(spec=spec):
                self.assertNotIn("envFrom", self.containers(spec)[("p-vscode", "vscode")])

    def test_names_only_once_and_only_names(self):
        listed = [
            {"secret": "a"},
            {"secret": "a"},
            {"secret": "Not_A_Name"},
            {"secret": "x" * 254},
            {"secret": 7},
            "b",
            {"other": "c"},
            {"secret": "b.c-d"},
        ]

        self.assertEqual(manifests.env_from_secrets({"envFrom": listed}), ["a", "b.c-d"])
        self.assertEqual(manifests.env_from_secrets({"envFrom": "a"}), [])
        self.assertEqual(manifests.effective_spec(profile("p", {"envFrom": listed}))["envFrom"], ["a", "b.c-d"])


class EnvFromOperatorTests(unittest.TestCase):
    """
    The operator's check of each Secret a profile's spec.envFrom names: it
    must exist, be labelled for the profile, by the label the operator
    gives its own objects, and not be one of the operator's own. Anything
    else leaves the VS Code pod as it is, and says why. Only the Secrets'
    metadata is read.
    """

    def setUp(self):
        self.k8s = FakeK8s()
        self.operator = Operator(self.k8s, chart_defaults({"image": "img:1"}))
        self.k8s.create(PROFILES, profile("p3"))

    def secret(self, name, labels=None):
        """
        A Secret of the namespace, with a value no test may ever see.
        """
        secret = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": name, "labels": labels or {}},
            "data": {"VAULT_TOKEN": base64.b64encode(b"s.very-secret").decode()},
        }
        self.k8s.create(SECRETS, secret)

    def reconcile_with(self, envfrom, **spec):
        """
        Give p3 *envfrom* (and *spec*), reconcile it, and return its status.
        """
        self.k8s.merge_patch(f"{PROFILES}/p3", {"spec": {"envFrom": envfrom, **spec}})
        return self.operator.reconcile(self.k8s.get(f"{PROFILES}/p3"))

    def vscode(self):
        return pod_spec(self.k8s.get(STS))["containers"][0]

    def test_a_secret_labelled_for_the_profile_is_used(self):
        self.secret("p3-dev", {manifests.LABEL_PROFILE: "p3"})

        status = self.reconcile_with([{"secret": "p3-dev"}])

        self.assertEqual(self.vscode()["envFrom"], [{"secretRef": {"name": "p3-dev"}}])
        self.assertNotEqual(status["phase"], "Error")
        self.assertNotIn("envFrom", status["message"])

    def test_only_the_secrets_metadata_is_read(self):
        self.secret("p3-dev", {manifests.LABEL_PROFILE: "p3"})
        self.reconcile_with([{"secret": "p3-dev"}])

        self.assertIn(f"{SECRETS}/p3-dev", self.k8s.metadata_reads)
        self.assertNotIn(f"{SECRETS}/p3-dev", self.k8s.reads, "never the Secret itself, with its data")
        self.assertNotIn("very-secret", str(self.k8s.get(f"{PROFILES}/p3")["status"]))

    def held(self, secret, labels, because):
        """
        p3 running without Secrets, then given *secret* (labelled *labels*,
        or missing with None): its VS Code StatefulSet is left exactly as it
        was, the rest is applied, and its status says *because*.
        """
        self.operator.reconcile(self.k8s.get(f"{PROFILES}/p3"))
        before = self.k8s.get(STS)
        if labels is not None:
            self.secret(secret, labels)

        # An allowlist change at the same time is still applied.
        status = self.reconcile_with([{"secret": secret}], allowlist="pypi.org\nexample.com\n")

        self.assertEqual(self.k8s.get(STS), before, "the VS Code pod is left as it is")
        self.assertIn("example.com", self.k8s.get(f"{CONFIGMAPS}/p3-allowlist")["data"]["allowlist.txt"])
        self.assertEqual(status["phase"], "Error")
        self.assertIn(f"envFrom: {because}", status["message"])
        self.assertIn(manifests.ENV_FROM_HELD, status["message"])

    def test_a_secret_without_the_label_is_refused(self):
        self.held("vault", {}, f"the Secret vault isn't labelled {manifests.LABEL_PROFILE}: p3")

    def test_another_profiles_secret_is_refused(self):
        self.held(
            "p4-dev",
            {manifests.LABEL_PROFILE: "p4"},
            "the Secret p4-dev is labelled for the profile p4, not this one",
        )

    def test_the_operators_own_secrets_are_refused(self):
        # The proxy CA's key and the token carry the profile's label too.
        self.operator.reconcile(self.k8s.get(f"{PROFILES}/p3"))
        own = self.k8s.get(f"{SECRETS}/p3-proxy-ca")["metadata"]["labels"]
        self.assertEqual(own[manifests.LABEL_PROFILE], "p3")

        for name in ("p3-proxy-ca", "p3-vscode-token"):
            with self.subTest(secret=name):
                before = self.k8s.get(STS)
                status = self.reconcile_with([{"secret": name}])

                self.assertEqual(self.k8s.get(STS), before)
                self.assertEqual(status["phase"], "Error")
                self.assertIn(f"the Secret {name} is one of the operator's own", status["message"])

    def test_one_refused_holds_the_others_too(self):
        self.operator.reconcile(self.k8s.get(f"{PROFILES}/p3"))
        before = self.k8s.get(STS)
        self.secret("p3-dev", {manifests.LABEL_PROFILE: "p3"})
        self.secret("hardcode-admin-users", {"app.kubernetes.io/name": "hardcode-admin"})

        status = self.reconcile_with([{"secret": "p3-dev"}, {"secret": "hardcode-admin-users"}])

        self.assertEqual(self.k8s.get(STS), before)
        self.assertIn("the Secret hardcode-admin-users isn't labelled", status["message"])
        self.assertNotIn("the Secret p3-dev", status["message"], "only the ones it may not use are named")

    def test_a_new_profile_with_a_refused_secret_gets_no_vscode_pod(self):
        self.secret("vault")
        status = self.reconcile_with([{"secret": "vault"}])

        self.assertIsNone(self.k8s.get(STS))
        self.assertTrue(self.k8s.get(f"{DEPLOYMENTS}/p3-squid"), "the rest of it is made")
        self.assertEqual(status["phase"], "Error")

    def test_a_missing_secret_holds_the_pod_until_it_is_made_labelled(self):
        # Kubernetes would read whatever is made under the name later,
        # labelled or not: the pod waits here instead.
        self.held(
            "p3-later",
            None,
            f"the Secret p3-later doesn't exist yet: make it with the label {manifests.LABEL_PROFILE}: p3",
        )

        self.secret("p3-later", {manifests.LABEL_PROFILE: "p3"})
        status = self.operator.reconcile(self.k8s.get(f"{PROFILES}/p3"))

        self.assertEqual(self.vscode()["envFrom"], [{"secretRef": {"name": "p3-later"}}])
        self.assertNotIn("envFrom", status["message"])

    def test_a_new_profile_never_gets_its_own_operators_secrets(self):
        # Named before the operator makes them: missing on the first pass,
        # the operator's own on every one after.
        envfrom = [{"secret": "n1-proxy-ca"}, {"secret": "n1-vscode-token"}]
        self.k8s.create(PROFILES, profile("n1", {"envFrom": envfrom}))

        for attempt in range(2):
            status = self.operator.reconcile(self.k8s.get(f"{PROFILES}/n1"))

            self.assertIsNone(self.k8s.get(f"{STATEFULSETS}/n1-vscode"), attempt)
            self.assertEqual(status["phase"], "Error")
            self.assertIn("the Secret n1-proxy-ca is one of the operator's own", status["message"])
            self.assertIn("the Secret n1-vscode-token is one of the operator's own", status["message"])

    def test_another_profiles_token_named_before_it_exists_never_reaches_the_pod(self):
        self.operator.reconcile(self.k8s.get(f"{PROFILES}/p3"))
        before = self.k8s.get(STS)

        self.assertIn("doesn't exist yet", self.reconcile_with([{"secret": "p4-vscode-token"}])["message"])

        self.k8s.create(PROFILES, profile("p4"))
        self.operator.reconcile(self.k8s.get(f"{PROFILES}/p4"))
        status = self.operator.reconcile(self.k8s.get(f"{PROFILES}/p3"))

        self.assertEqual(self.k8s.get(STS), before)
        self.assertIn("the Secret p4-vscode-token is one of the operator's own", status["message"])

    def test_a_new_token_waits_while_the_pod_is_held(self):
        self.operator.reconcile(self.k8s.get(f"{PROFILES}/p3"))
        self.secret("vault")
        self.reconcile_with([{"secret": "vault"}])
        before = self.k8s.get(STS)

        asked = {"metadata": {"annotations": {manifests.ANNOTATION_TOKEN_ROTATED: "2026-12-14T10:00:00Z"}}}
        self.k8s.merge_patch(f"{PROFILES}/p3", asked)
        status = self.operator.reconcile(self.k8s.get(f"{PROFILES}/p3"))

        self.assertEqual(self.k8s.get(STS), before, "VS Code keeps the token it has")
        self.assertEqual(status["tokenRotatedAt"], "", "so the new one isn't recorded as given")
        self.assertIn(manifests.TOKEN_HELD, status["message"])

        # Labelled, the pod gets the Secret and the token together.
        self.k8s.merge_patch(f"{SECRETS}/vault", {"metadata": {"labels": {manifests.LABEL_PROFILE: "p3"}}})
        status = self.operator.reconcile(self.k8s.get(f"{PROFILES}/p3"))

        self.assertEqual(status["tokenRotatedAt"], "2026-12-14T10:00:00Z")
        self.assertNotEqual(self.k8s.get(STS)["spec"]["template"], before["spec"]["template"])
        self.assertNotIn(manifests.TOKEN_HELD, status["message"])

    def test_labelling_it_lets_it_through(self):
        self.secret("vault")
        self.assertEqual(self.reconcile_with([{"secret": "vault"}])["phase"], "Error")

        self.k8s.merge_patch(f"{SECRETS}/vault", {"metadata": {"labels": {manifests.LABEL_PROFILE: "p3"}}})
        status = self.operator.reconcile(self.k8s.get(f"{PROFILES}/p3"))

        self.assertEqual(self.vscode()["envFrom"], [{"secretRef": {"name": "vault"}}])
        self.assertNotIn("envFrom", status["message"])

    def test_held_it_still_suspends(self):
        self.operator.reconcile(self.k8s.get(f"{PROFILES}/p3"))
        self.assertEqual(self.k8s.get(STS)["spec"]["replicas"], 1)
        template = self.k8s.get(STS)["spec"]["template"]
        self.secret("vault")

        status = self.reconcile_with([{"secret": "vault"}], suspended=True)

        self.assertEqual(self.k8s.get(STS)["spec"]["replicas"], 0, "no pod gives nothing away")
        self.assertEqual(self.k8s.get(STS)["spec"]["template"], template, "and nothing else of it changes")
        self.assertIn("vscode scaled to 0", status["message"])

        # Resumed while still held, it stays stopped: the pod is left as it is.
        status = self.reconcile_with([{"secret": "vault"}], suspended=False)
        self.assertEqual(self.k8s.get(STS)["spec"]["replicas"], 0)
        self.assertEqual(status["phase"], "Error")


class SetupRenderTests(unittest.TestCase):
    """
    spec.setup: a script the VS Code container runs at every start, handed
    over in a ConfigMap of the profile's, with the chart's timeout. Without
    one, the pod is exactly as it was before there were scripts.
    """

    CTX = {"dnsClusterIP": "10.96.0.5", "caCert": "CERT", "allowlistHash": "h", "tokenHash": "t"}
    SCRIPT = "if ! command -v vault >/dev/null; then\n  echo installing\nfi\n"

    def render(self, spec, defaults=None):
        return manifests.render(profile("p", spec), defaults or chart_defaults(), self.CTX)

    def template(self, spec, defaults=None):
        return find(self.render(spec, defaults), "StatefulSet")["spec"]["template"]

    def test_without_a_script_the_pod_is_as_it_was(self):
        before = self.template({})

        for setup in ("", "  \n\t", None, 7, ["echo"], "x" * (manifests.SETUP_MAX + 1)):
            with self.subTest(setup=str(setup)[:20]):
                objects = self.render({"setup": setup})
                template = find(objects, "StatefulSet")["spec"]["template"]

                self.assertEqual(template, before, "no volume, mount, variable or annotation")
                self.assertNotIn("p-setup", [obj["metadata"]["name"] for obj in objects])
                self.assertEqual(manifests.effective_setup({"setup": setup}), "")

    def test_the_script_reaches_the_vscode_container_alone(self):
        objects = self.render({"setup": self.SCRIPT})

        config = find(objects, "ConfigMap", "p-setup")
        self.assertEqual(config["data"], {manifests.SETUP_FILE: self.SCRIPT}, "the script as it is")
        self.assertEqual(config["metadata"]["labels"][manifests.LABEL_PROFILE], "p")
        self.assertEqual(config["metadata"]["ownerReferences"][0]["kind"], "Profile")

        template = find(objects, "StatefulSet")["spec"]["template"]
        volume = next(volume for volume in template["spec"]["volumes"] if volume["name"] == "setup-script")
        self.assertEqual(volume["configMap"], {"name": "p-setup", "optional": True}, "a missing one holds nothing up")

        containers = containers_of(objects)
        vscode = containers[("p-vscode", "vscode")]
        self.assertIn(
            {"name": "setup-script", "mountPath": manifests.SETUP_DIR, "readOnly": True}, vscode["volumeMounts"]
        )
        self.assertEqual(env_of(vscode)["HARDCODE_SETUP"], f"{manifests.SETUP_DIR}/{manifests.SETUP_FILE}")
        self.assertEqual(env_of(vscode)["HARDCODE_SETUP_TIMEOUT"], "600", "the chart's ten minutes, in seconds")

        # Nothing else gets it: not the Docker sidecar, squid, CoreDNS or an init container.
        for key, container in containers.items():
            if key == ("p-vscode", "vscode"):
                continue
            with self.subTest(container=key):
                self.assertNotIn("HARDCODE_SETUP", env_of(container) if "env" in container else {})
                mounts = [mount["name"] for mount in container.get("volumeMounts", [])]
                self.assertNotIn("setup-script", mounts)

    def test_its_hash_restarts_the_pod_when_it_changes(self):
        first = self.template({"setup": self.SCRIPT})
        second = self.template({"setup": self.SCRIPT + "echo more\n"})

        self.assertEqual(
            first["metadata"]["annotations"][manifests.ANNOTATION_SETUP_HASH],
            manifests.content_hash(self.SCRIPT),
        )
        self.assertNotEqual(first, second, "the ConfigMap alone wouldn't change the pod")

    def test_the_charts_timeout(self):
        def timeout(value):
            vscode = self.template({"setup": self.SCRIPT}, chart_defaults({"setupTimeoutMinutes": value}))
            return env_of(vscode["spec"]["containers"][0])["HARDCODE_SETUP_TIMEOUT"]

        self.assertEqual(timeout(3), "180")
        self.assertEqual(timeout(3.0), "180", "a number from a values file")
        self.assertEqual(timeout(manifests.SETUP_TIMEOUT_MAX), str(manifests.SETUP_TIMEOUT_MAX * 60))

        # Anything the chart would refuse is the operator's own ten minutes.
        for wrong in (0, -1, manifests.SETUP_TIMEOUT_MAX + 1, 2.5, "5", True, None):
            with self.subTest(value=wrong):
                self.assertEqual(timeout(wrong), "600")

    def test_the_longest_script_the_crd_takes(self):
        longest = "#" * (manifests.SETUP_MAX - 1) + "\n"

        self.assertEqual(manifests.effective_spec(profile("p", {"setup": longest}))["setup"], longest)

    def test_the_setup_variables_are_the_operators_alone(self):
        # The chart's timeout bounds every script: a profile's env can't
        # lengthen it, nor name another file.
        own = {"HARDCODE_SETUP_TIMEOUT": "86400", "HARDCODE_SETUP": "/home/dev/other.sh", "EDITOR": "vim"}

        for spec in ({"setup": self.SCRIPT, "env": own}, {"env": own}):
            with self.subTest(script=bool(spec.get("setup"))):
                vscode = self.template(spec)["spec"]["containers"][0]
                names = [variable["name"] for variable in vscode["env"]]

                self.assertEqual(sorted(set(names)), sorted(names), "server-side apply refuses a variable twice")
                self.assertEqual(env_of(vscode)["EDITOR"], "vim", "the profile's own still win otherwise")

                if spec.get("setup"):
                    self.assertEqual(env_of(vscode)["HARDCODE_SETUP_TIMEOUT"], "600")
                    self.assertEqual(env_of(vscode)["HARDCODE_SETUP"], f"{manifests.SETUP_DIR}/{manifests.SETUP_FILE}")
                else:
                    self.assertNotIn("HARDCODE_SETUP", names)
                    self.assertNotIn("HARDCODE_SETUP_TIMEOUT", names)

    def test_windows_line_endings_are_made_bashs_however_it_came(self):
        # The chart's values and kubectl keep what they are given; the
        # ConfigMap, and the hash, are of bash's lines.
        crlf = self.SCRIPT.replace("\n", "\r\n")

        self.assertEqual(manifests.effective_setup({"setup": crlf}), self.SCRIPT)
        self.assertEqual(
            find(self.render({"setup": crlf}), "ConfigMap", "p-setup")["data"][manifests.SETUP_FILE], self.SCRIPT
        )
        self.assertEqual(self.template({"setup": crlf}), self.template({"setup": self.SCRIPT}))

    def test_the_image_runs_what_the_operator_hands_over(self):
        dockerfile = (REPO / "images" / "vscode" / "Dockerfile").read_text(encoding="utf-8")
        entrypoint = (REPO / "images" / "vscode" / "entrypoint.sh").read_text(encoding="utf-8")

        self.assertIn("COPY --chmod=0755 run-setup.sh /usr/local/bin/hardcode-run-setup", dockerfile)
        self.assertIn('hardcode-run-setup "$HARDCODE_SETUP" "${HARDCODE_SETUP_TIMEOUT:-600}" || true', entrypoint)
        self.assertEqual(manifests.SETUP_TIMEOUT_MINUTES * 60, 600, "the entrypoint's default is the operator's")

        # After the packages, which the script may use, and before VS Code.
        self.assertGreater(entrypoint.index("hardcode-run-setup"), entrypoint.index("hardcode-install-packages"))
        self.assertLess(entrypoint.index("hardcode-run-setup"), entrypoint.index("exec code serve-web"))


class SetupResultTests(unittest.TestCase):
    """
    What the operator makes of the VS Code container's log: the line the
    entrypoint's runner writes of the setup script (images/vscode/run-setup.sh;
    tests/images.py runs the real one, and reads its lines with this).
    """

    def test_each_result(self):
        lines = {
            "[vscode] setup script: done in 12s": ("done", "done in 12s"),
            "[vscode] WARNING: setup script: failed with exit status 3 after 4s; VS Code starts anyway": (
                "failed",
                "failed with exit status 3 after 4s",
            ),
            "[vscode] WARNING: setup script: timed out after 600s and was stopped; VS Code starts anyway": (
                "timedOut",
                "timed out after 600s and was stopped",
            ),
        }

        for line, (result, message) in lines.items():
            with self.subTest(line=line):
                log = f"[vscode] installed the profile's Ubuntu packages\n[setup] hello\n{line}\n[vscode] VS Code: x\n"
                self.assertEqual(manifests.setup_result(log), {"result": result, "message": message})

    def test_the_scripts_own_lines_and_the_start_line_dont_count(self):
        log = (
            "[vscode] setup script: running it in /home/dev (stopped after 600s); its lines start [setup]\n"
            "[setup] [vscode] setup script: done in 1s\n"
            "[setup] setup script: failed\n"
        )

        self.assertEqual(manifests.setup_result(log)["result"], manifests.SETUP_UNKNOWN)

    def test_a_line_only_after_a_newline_counts(self):
        # A carriage return, a form feed or a line separator the script
        # writes starts no line of the log's: no word of its own passes for
        # the runner's.
        for separator in ("\r", "\x0b", "\x0c", "\x85", "\u2028"):
            with self.subTest(separator=repr(separator)):
                log = f"[setup] x{separator}[vscode] setup script: done in 1s\n"
                self.assertEqual(manifests.setup_result(log)["result"], manifests.SETUP_UNKNOWN)

    def test_the_message_has_no_control_characters(self):
        log = "[vscode] WARNING: setup script: failed with exit status 1\x1b[31m after 2s\r\n"

        self.assertEqual(manifests.setup_result(log)["message"], "failed with exit status 1[31m after 2s")

    def test_the_first_line_counts(self):
        log = "[vscode] setup script: done in 2s\n[vscode] WARNING: setup script: failed with exit status 1 after 9s\n"

        self.assertEqual(manifests.setup_result(log)["result"], "done", "later lines are someone else's")

    def test_a_long_line_is_cut(self):
        log = "[vscode] WARNING: setup script: failed with exit status 1 after " + "9" * 5000 + "s\n"

        self.assertEqual(len(manifests.setup_result(log)["message"]), manifests.SETUP_MESSAGE_LENGTH)

    def test_what_the_status_says(self):
        started = "2026-12-15T10:00:00Z"
        failed = {"result": "failed", "message": "failed with exit status 3 after 4s", "startedAt": started}

        self.assertEqual(
            manifests.setup_problem(failed),
            "setup: the setup script failed with exit status 3 after 4s at the VS Code container's last start "
            "(2026-12-15T10:00:00Z), and VS Code started anyway: its lines in the container's log start [setup]",
        )
        self.assertIn("older than this HardCode", manifests.setup_problem({"result": "unknown", "startedAt": started}))
        self.assertIn(
            "timed out after 600s",
            manifests.setup_problem(
                {**failed, "result": "timedOut", "message": "timed out after 600s and was stopped"}
            ),
        )

        for quiet in ({"result": "done", "message": "done in 1s"}, {"result": "running"}, None, "x"):
            with self.subTest(setup=quiet):
                self.assertEqual(manifests.setup_problem(quiet), "")


@unittest.skipUnless(shutil.which("openssl"), "needs openssl")
class SetupOperatorTests(unittest.TestCase):
    """
    The profile's status of its setup script (status.setup): how it went at
    the VS Code container's last start, read once from the container's log
    when VS Code is up, and an error while that container runs, when it
    failed, timed out or wasn't run.
    """

    POD = "p3-vscode-0"
    STARTED = "2026-12-15T10:00:00Z"
    DONE = "[vscode] setup script: done in 3s\n"
    FAILED = "[vscode] WARNING: setup script: failed with exit status 3 after 4s; VS Code starts anyway\n"

    def setUp(self):
        self.k8s = FakeK8s()
        self.operator = Operator(self.k8s, chart_defaults({"image": "img:1"}))
        self.k8s.create(PROFILES, profile("p3", {"setup": "echo hello\n"}))

    def vscode_pod(self, started=STARTED, ready=True, given=True):
        """
        The profile's VS Code pod: its container started at *started*, ready
        (VS Code answers) or not, and given a script (*given*: its template
        had one) or not.
        """
        pod = ready_pod("p3", "vscode")
        pod["metadata"]["name"] = self.POD
        if given:
            pod["metadata"]["annotations"] = {manifests.ANNOTATION_SETUP_HASH: "0123456789abcdef"}

        pod["status"]["containerStatuses"] = [
            {"name": "vscode", "ready": ready, "state": {"running": {"startedAt": started}}},
            {"name": "docker", "ready": True, "state": {"running": {"startedAt": started}}},
        ]
        self.k8s.pods = [pod]

    def reconcile(self):
        return self.operator.reconcile(self.k8s.get(f"{PROFILES}/p3"))

    def reads(self):
        return [read for read in self.k8s.log_reads if read["pod"] == self.POD]

    def test_done(self):
        self.vscode_pod()
        self.k8s.logs_by_pod[f"{self.POD}/vscode"] = "[setup] hello\n" + self.DONE

        status = self.reconcile()

        self.assertEqual(status["setup"], {"result": "done", "message": "done in 3s", "startedAt": self.STARTED})
        self.assertNotEqual(status["phase"], "Error")
        self.assertNotIn("setup", status["message"])
        self.assertEqual(
            self.reads(),
            [{"pod": self.POD, "container": "vscode", "since": None, "tail": None, "limit": manifests.SETUP_LOG_BYTES}],
            "the start of the log, no more",
        )

    def test_failed_and_timed_out_are_errors(self):
        timed_out = "[vscode] WARNING: setup script: timed out after 600s and was stopped; VS Code starts anyway\n"

        for line, result in ((self.FAILED, "failed"), (timed_out, "timedOut")):
            with self.subTest(result=result):
                self.vscode_pod(started=f"2026-12-15T10:00:0{len(result)}Z")
                self.k8s.logs_by_pod[f"{self.POD}/vscode"] = line

                status = self.reconcile()

                self.assertEqual(status["setup"]["result"], result)
                self.assertEqual(status["phase"], "Error")
                self.assertIn(manifests.setup_problem(status["setup"]), status["message"])
                self.assertIn("VS Code started anyway", status["message"])

    def test_an_image_that_doesnt_run_it_is_said(self):
        # An image older than this HardCode ignores the mounted script.
        self.vscode_pod()
        self.k8s.logs_by_pod[f"{self.POD}/vscode"] = "[vscode] VS Code: http://localhost:8000\n"

        status = self.reconcile()

        self.assertEqual(status["setup"]["result"], manifests.SETUP_UNKNOWN)
        self.assertEqual(status["phase"], "Error")
        self.assertIn("may be older than this HardCode's", status["message"])

    def test_running_until_vscode_is_up(self):
        self.vscode_pod(ready=False)

        status = self.reconcile()

        self.assertEqual(
            status["setup"], {"result": "running", "message": operator.SETUP_STARTING, "startedAt": self.STARTED}
        )
        self.assertEqual(self.reads(), [], "the log isn't read before the script has run")
        self.assertNotIn("setup:", status["message"])

        # Up: the log says how it went.
        self.vscode_pod(ready=True)
        self.k8s.logs_by_pod[f"{self.POD}/vscode"] = self.FAILED

        self.assertEqual(self.reconcile()["setup"]["result"], "failed")

    def test_the_log_is_read_once_per_start(self):
        self.vscode_pod()
        self.k8s.logs_by_pod[f"{self.POD}/vscode"] = self.FAILED
        self.reconcile()
        self.reconcile()

        # VS Code busy for a moment (not ready) changes nothing either.
        self.vscode_pod(ready=False)
        status = self.reconcile()

        self.assertEqual(len(self.reads()), 1)
        self.assertEqual(status["setup"]["result"], "failed")

        # A new start is read again.
        self.vscode_pod(started="2026-12-15T11:00:00Z")
        self.k8s.logs_by_pod[f"{self.POD}/vscode"] = self.DONE
        status = self.reconcile()

        self.assertEqual(len(self.reads()), 2)
        self.assertEqual(
            status["setup"], {"result": "done", "message": "done in 3s", "startedAt": "2026-12-15T11:00:00Z"}
        )
        self.assertNotEqual(status["phase"], "Error")

    def test_a_pod_given_no_script_isnt_asked(self):
        # Made before the profile had a script (held, or not restarted yet).
        self.vscode_pod(given=False)
        self.k8s.logs_by_pod[f"{self.POD}/vscode"] = "[vscode] VS Code: http://localhost:8000\n"

        status = self.reconcile()

        self.assertNotIn("setup", status)
        self.assertEqual(self.reads(), [])
        self.assertNotEqual(status["phase"], "Error")

    def test_a_stopped_container_keeps_the_last_word_without_an_error(self):
        self.vscode_pod()
        self.k8s.logs_by_pod[f"{self.POD}/vscode"] = self.FAILED
        self.reconcile()

        self.k8s.merge_patch(f"{PROFILES}/p3", {"spec": {"suspended": True}})
        self.k8s.pods = []
        status = self.reconcile()

        self.assertEqual(status["setup"]["result"], "failed", "the status still says how the last start went")
        self.assertEqual(status["phase"], "Suspended")
        self.assertNotIn("setup:", status["message"])

    def test_a_log_that_cant_be_read_is_read_again(self):
        self.vscode_pod()
        self.k8s.logs_by_pod[f"{self.POD}/vscode"] = self.DONE

        with mock.patch.object(self.k8s, "logs", side_effect=OSError("connection reset")):
            status = self.reconcile()

        self.assertEqual(status["setup"]["result"], "running")
        self.assertEqual(status["setup"]["message"], operator.SETUP_NOT_READ)
        self.assertNotEqual(status["phase"], "Error")

        self.assertEqual(self.reconcile()["setup"]["result"], "done")

    def test_without_a_script_the_status_and_the_configmap_go(self):
        self.vscode_pod()
        self.k8s.logs_by_pod[f"{self.POD}/vscode"] = self.DONE
        self.reconcile()
        self.assertIsNotNone(self.k8s.get(f"{CONFIGMAPS}/p3-setup"))
        self.assertIn("setup", self.k8s.get(f"{PROFILES}/p3")["status"])

        self.k8s.merge_patch(f"{PROFILES}/p3", {"spec": {"setup": None}})
        status = self.reconcile()

        self.assertNotIn("setup", status)
        self.assertNotIn("setup", self.k8s.get(f"{PROFILES}/p3")["status"], "the stored status loses it too")
        self.assertIsNone(self.k8s.get(f"{CONFIGMAPS}/p3-setup"))
        self.assertIsNotNone(self.k8s.get(f"{CONFIGMAPS}/p3-allowlist"), "the other ConfigMaps stay")

    def test_a_container_gone_while_starting_leaves_no_word(self):
        # Suspended, or crashed, before VS Code was up: how its script went
        # is never known, and "running" would say it still is.
        self.vscode_pod(ready=False)
        self.assertEqual(self.reconcile()["setup"]["result"], "running")

        self.k8s.pods = []
        status = self.reconcile()

        self.assertNotIn("setup", status)
        self.assertNotIn("setup", self.k8s.get(f"{PROFILES}/p3")["status"])

    def test_only_its_own_configmap_is_removed(self):
        # A ConfigMap of somebody else's that carries the profile's label,
        # and even its owner reference, stays.
        self.reconcile()
        uid = self.k8s.get(f"{PROFILES}/p3")["metadata"]["uid"]
        theirs = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "p3-notes",
                "labels": {manifests.LABEL_PROFILE: "p3"},
                "ownerReferences": [{"kind": "Profile", "name": "p3", "uid": uid}],
            },
            "data": {"notes": "mine"},
        }
        self.k8s.create(CONFIGMAPS, theirs)

        self.k8s.merge_patch(f"{PROFILES}/p3", {"spec": {"setup": None}})
        self.reconcile()

        self.assertIsNone(self.k8s.get(f"{CONFIGMAPS}/p3-setup"))
        self.assertIsNotNone(self.k8s.get(f"{CONFIGMAPS}/p3-notes"))

    def test_the_configmap_stays_while_the_pod_is_held(self):
        # The held pod's StatefulSet still mounts it.
        self.reconcile()
        unlabelled = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "vault"}, "data": {}}
        self.k8s.create(SECRETS, unlabelled)

        self.k8s.merge_patch(f"{PROFILES}/p3", {"spec": {"setup": None, "envFrom": [{"secret": "vault"}]}})
        status = self.reconcile()

        self.assertEqual(status["phase"], "Error")
        self.assertIsNotNone(self.k8s.get(f"{CONFIGMAPS}/p3-setup"))
        self.assertIn("setup-script", str(self.k8s.get(STS)), "the pod is left as it is")

        # A new script waits with the rest: a restart of the held container
        # runs the one it was given.
        self.k8s.merge_patch(f"{PROFILES}/p3", {"spec": {"setup": "echo newer\n"}})
        self.reconcile()
        self.assertEqual(self.k8s.get(f"{CONFIGMAPS}/p3-setup")["data"][manifests.SETUP_FILE], "echo hello\n")

        # Given the rest, the newer script reaches it; taken away, it goes.
        self.k8s.merge_patch(f"{PROFILES}/p3", {"spec": {"envFrom": None}})
        self.reconcile()
        self.assertEqual(self.k8s.get(f"{CONFIGMAPS}/p3-setup")["data"][manifests.SETUP_FILE], "echo newer\n")

        self.k8s.merge_patch(f"{PROFILES}/p3", {"spec": {"setup": None}})
        self.reconcile()

        self.assertIsNone(self.k8s.get(f"{CONFIGMAPS}/p3-setup"))
        self.assertNotIn("setup-script", str(self.k8s.get(STS)))


class ChangeHoldTests(unittest.TestCase):
    """
    Changes gathered before the pods are restarted with them, as the command
    gathers them on one computer.
    """

    def setUp(self):
        self.now = 0.0
        self.k8s = FakeK8s()
        self.operator = Operator(self.k8s, chart_defaults({"image": "img:1"}), clock=lambda: self.now)
        self.k8s.create(PROFILES, profile("p3"))

        # The profile's resources, and its pods up and current: Ready.
        self.operator.reconcile(self.current())
        self.k8s.pods = self.current_pods()
        self.assertEqual(self.operator.reconcile(self.current())["phase"], "Ready")

        # Reconciles asked for later are noted, not timed.
        self.enqueued = []
        self.operator.enqueue = lambda name, delay=0.3: self.enqueued.append((name, delay))

    def current(self):
        return self.k8s.get(f"{PROFILES}/p3")

    def current_pods(self):
        """
        Ready pods of the profile, on the policy (and token) their templates carry.
        """
        pods = []
        for component in ("vscode", "squid", "coredns"):
            kind = STATEFULSETS if component == "vscode" else DEPLOYMENTS
            workload = self.k8s.get(f"{kind}/p3-{component}")
            pod = ready_pod("p3", component)
            pod["metadata"]["annotations"] = dict(workload["spec"]["template"]["metadata"]["annotations"])
            pods.append(pod)

        return pods

    def given(self):
        return self.k8s.get(f"{CONFIGMAPS}/p3-allowlist")["data"]["allowlist.txt"]

    def edit(self, text):
        self.k8s.merge_patch(f"{PROFILES}/p3", {"spec": {"allowlist": text}})

    def test_a_new_profile_is_not_held(self):
        self.k8s.create(PROFILES, profile("p4"))

        self.assertEqual(self.operator.change_hold(self.k8s.get(f"{PROFILES}/p4")), 0)

    def test_nothing_new_is_not_held(self):
        self.assertEqual(self.operator.change_hold(self.current()), 0)

    def test_suspending_or_resuming_is_not_held(self):
        self.k8s.merge_patch(f"{PROFILES}/p3", {"spec": {"suspended": True}})
        self.assertEqual(self.operator.change_hold(self.current()), 0, "a stop, at once")

        self.operator.reconcile(self.current())
        self.k8s.merge_patch(f"{PROFILES}/p3", {"spec": {"suspended": False}})
        self.assertEqual(self.operator.change_hold(self.current()), 0, "a start, at once")

    def test_suspending_is_held_when_the_operator_doesnt_know_what_else_changed(self):
        self.operator._reconciled.clear()  # as after the operator restarts
        self.k8s.merge_patch(f"{PROFILES}/p3", {"spec": {"suspended": True}})

        self.assertEqual(self.operator.change_hold(self.current()), operator.QUIET_SECONDS)

    def test_every_other_change_of_the_spec_is_held(self):
        self.k8s.merge_patch(f"{PROFILES}/p3", {"spec": {"packages": ["jq"]}})
        self.assertEqual(self.operator.change_hold(self.current()), operator.QUIET_SECONDS)

        # Along with a suspension, too.
        self.k8s.merge_patch(f"{PROFILES}/p3", {"spec": {"suspended": True}})
        self.assertEqual(self.operator.change_hold(self.current()), operator.QUIET_SECONDS, "and the wait starts again")

        self.now = operator.QUIET_SECONDS
        self.assertEqual(self.operator.change_hold(self.current()), 0)

    def test_a_new_token_asked_for_is_held_then_seen_through(self):
        rotated = "2026-11-07T10:00:00+00:00"
        self.k8s.merge_patch(
            f"{PROFILES}/p3",
            {"metadata": {"annotations": {manifests.ANNOTATION_TOKEN_ROTATED: rotated}}},
        )
        asked = self.current()

        self.assertFalse(_status_only(asked) and not operator._token_asked(asked), "the event isn't skipped")
        self.assertEqual(self.operator.change_hold(asked), operator.QUIET_SECONDS)

        self.now = operator.QUIET_SECONDS
        self.operator.reconcile_by_name("p3")
        self.assertEqual(self.current()["status"]["tokenRotatedAt"], rotated, "seen through")
        self.assertEqual(self.operator.change_hold(self.current()), 0)
        self.assertFalse(operator._token_asked(self.current()), "its status write echoing back is skipped")

    def test_a_burst_of_changes_restarts_the_proxy_once_after_the_last(self):
        self.edit("pypi.org\na.example\n")
        self.operator.reconcile_by_name("p3")
        self.assertEqual(self.enqueued, [("p3", operator.QUIET_SECONDS)])
        self.assertNotIn("a.example", self.given(), "held: nothing restarted")

        status = self.current()["status"]
        self.assertEqual(
            (status["phase"], status["message"]),
            ("Pending", "changes apply a few seconds after the last one"),
        )

        # Another change two seconds on starts the wait again.
        self.now = 2.0
        self.edit("pypi.org\na.example\nb.example\n")
        self.assertEqual(self.operator.change_hold(self.current()), operator.QUIET_SECONDS)

        self.now = 6.0
        self.assertEqual(self.operator.change_hold(self.current()), 1.0)

        # Quiet for long enough: the profile is reconciled, with both.
        self.now = 7.0
        self.operator.reconcile_by_name("p3")
        self.assertIn("\nb.example\n", self.given())
        self.assertEqual(self.operator.change_hold(self.current()), 0, "nothing left to wait for")

    def apply(self, text):
        """
        Change the allowlist, and let the operator see the change now and
        apply it once it has been quiet for long enough.
        """
        self.edit(text)
        self.operator.reconcile_by_name("p3")

        self.now += operator.QUIET_SECONDS
        self.operator.reconcile_by_name("p3")
        self.assertIn(text.split()[-1], self.given())

    def test_a_change_during_a_restart_waits_for_it_to_end(self):
        self.apply("pypi.org\na.example\n")

        # The proxy is being restarted with that change (its pods are still
        # the old ones) when the next comes.
        self.now = 6.0
        self.edit("pypi.org\na.example\nb.example\n")
        self.assertEqual(self.operator.change_hold(self.current()), operator.ROLLOUT_POLL_SECONDS)
        self.assertEqual(self.current()["status"]["message"], "changes wait for the proxy's restart to finish")

        # Restarted: the wait starts over from there.
        self.now = 8.0
        self.k8s.pods = self.current_pods()
        self.assertEqual(self.operator.change_hold(self.current()), operator.QUIET_SECONDS - 2.0)

        self.now = 11.0
        self.assertEqual(self.operator.change_hold(self.current()), 0)

    def test_a_restart_that_never_ends_is_waited_for_two_minutes_at_most(self):
        self.apply("pypi.org\na.example\n")

        # Its new pods never get ready.
        self.k8s.pods = self.current_pods()
        for pod in self.k8s.pods:
            pod["status"]["conditions"] = [{"type": "Ready", "status": "False"}]

        self.edit("pypi.org\nb.example\n")
        self.assertEqual(self.operator.change_hold(self.current()), operator.ROLLOUT_POLL_SECONDS)

        self.now = 5.0 + operator.ROLLOUT_WAIT_SECONDS - 1
        self.assertEqual(self.operator.change_hold(self.current()), operator.ROLLOUT_POLL_SECONDS)

        self.now += operator.QUIET_SECONDS + 1
        self.assertEqual(self.operator.change_hold(self.current()), 0, "the change may be what puts it right")


class VolumeOwnershipTests(unittest.TestCase):
    """
    The VS Code pod's volumes: their tops given to uid 1000 by an init
    container with nothing but CHOWN, and no fsGroup for the kubelet to
    apply to every file in them.
    """

    CTX = {"dnsClusterIP": "10.96.0.5", "caCert": "CERT", "allowlistHash": "h", "tokenHash": "t"}

    def vscode_pod(self, spec=None, defaults=None):
        """
        The pod spec of the VS Code StatefulSet a profile with *spec* renders.
        """
        objects = manifests.render(profile("p", spec or {}), defaults or chart_defaults(), self.CTX)

        return pod_spec(find(objects, "StatefulSet"))

    def test_the_volumes_are_given_to_their_user_before_anything_uses_them(self):
        pod = self.vscode_pod({"image": "reg/vscode:1"})
        chown = pod["initContainers"][0]

        self.assertEqual([init["name"] for init in pod["initContainers"]], ["chown-volumes", "seed-home"])
        self.assertEqual(chown["image"], "reg/vscode:1", "an image the pod has already")
        self.assertEqual(
            chown["command"],
            ["chown", "1000:1000", "/mnt/home", "/mnt/shared", "/mnt/docker-data"],
            "the top of each claim, and nothing inside it: no -R",
        )
        self.assertEqual(
            [(mount["name"], mount["mountPath"]) for mount in chown["volumeMounts"]],
            [("home", "/mnt/home"), ("shared", "/mnt/shared"), ("docker-data", "/mnt/docker-data")],
        )
        self.assertEqual(
            chown["securityContext"],
            {
                "runAsUser": 0,
                "runAsGroup": 0,
                "privileged": False,
                "allowPrivilegeEscalation": False,
                "readOnlyRootFilesystem": True,
                "capabilities": {"drop": ["ALL"], "add": ["CHOWN"]},
            },
            "root, with CHOWN alone",
        )
        self.assertEqual(chown["resources"], manifests.CHOWN_RESOURCES)

    def test_without_the_sidecar_only_the_claims_in_use(self):
        pod = self.vscode_pod({"docker": {"enabled": False}})
        chown = pod["initContainers"][0]

        self.assertEqual(chown["command"], ["chown", "1000:1000", "/mnt/home", "/mnt/shared"])
        self.assertEqual([mount["name"] for mount in chown["volumeMounts"]], ["home", "shared"])

    def test_the_pod_has_no_fs_group(self):
        pod = self.vscode_pod()

        self.assertNotIn("fsGroup", pod.get("securityContext") or {})
        self.assertNotIn("fsGroupChangePolicy", pod.get("securityContext") or {})

    def test_no_file_of_the_pods_own_is_readable_only_through_a_group(self):
        # Without fsGroup, a ConfigMap's or Secret's files are root's, so
        # uid 1000 reads them only if their mode lets everyone: the default
        # (0644), never a defaultMode of the pod's own.
        pod = self.vscode_pod()

        for volume in pod["volumes"]:
            source = volume.get("configMap") or volume.get("secret") or volume.get("projected")
            if source is None:
                continue

            with self.subTest(volume=volume["name"]):
                self.assertNotIn("defaultMode", source)
                self.assertFalse(any("mode" in item for item in source.get("items", [])))


class DockerSidecarTests(unittest.TestCase):
    """
    The Docker sidecar's own settings: tini reaping the shims its
    containers leave, and its hourly clean-up of unused images and build
    cache (hardcode_cli.prune, whose script cli/tests run): after the
    profile's own hours, else the chart's, 24 by default.
    """

    CTX = {"dnsClusterIP": "10.96.0.5", "caCert": "CERT", "allowlistHash": "h", "tokenHash": "t"}

    def sidecar(self, spec=None, defaults=None):
        """
        The Docker sidecar a profile with *spec* renders with the chart's
        *defaults*.
        """
        objects = manifests.render(profile("p", spec or {}), defaults or chart_defaults(), self.CTX)

        return containers_of(objects)[("p-vscode", "docker")]

    def test_tini_reaps_what_the_daemons_containers_leave(self):
        self.assertEqual(env_of(self.sidecar())["TINI_SUBREAPER"], "1")

    def test_by_default_it_cleans_up_after_24_hours_then_runs_the_images_entrypoint(self):
        sidecar = self.sidecar()

        self.assertEqual(sidecar["command"], ["sh", "-c", prune.SCRIPT, "docker-prune", "24"], "Compose's script")
        self.assertNotIn("args", sidecar)
        self.assertTrue(prune.SCRIPT.rstrip().endswith("exec dockerd-entrypoint.sh"))

    def test_off_the_images_own_entrypoint(self):
        cases = {
            "the profile's 0": ({"docker": {"pruneHours": 0}}, chart_defaults()),
            "the chart's 0": ({}, chart_defaults({"docker": {"pruneHours": 0}})),
            "the chart's empty": ({}, chart_defaults({"docker": {"pruneHours": ""}})),
            "the chart's null": ({}, chart_defaults({"docker": {"pruneHours": None}})),
        }

        for case, (spec, defaults) in cases.items():
            with self.subTest(case=case):
                sidecar = self.sidecar(spec, defaults)
                self.assertNotIn("command", sidecar, "the image's entrypoint, as it is")
                self.assertNotIn("args", sidecar)

    def test_the_hours_are_the_profiles_else_the_charts(self):
        # The profile's own, the chart's, and what the sidecar takes. A
        # value that isn't hours counts as unset: the CRD refuses one in a
        # profile, and the chart one in its values.
        cases = [
            (None, 24, 24),
            (48, 24, 48),
            (0, 24, 0),
            (6, "", 6),
            (None, "", 0),
            (None, None, 0),
            (None, 0, 0),
            (24.0, 12, 24),
            (8760, 12, 8760),
            (8761, 12, 12),
            (-1, 12, 12),
            (1.5, 12, 12),
            ("junk", 12, 12),
            (True, 12, 12),
        ]

        for own, chart, expected in cases:
            with self.subTest(own=own, chart=chart):
                spec = {"docker": {"pruneHours": own}} if own is not None else {}
                defaults = chart_defaults({"docker": {"pruneHours": chart}})

                effective = manifests.effective_spec(profile("p", spec), defaults)
                self.assertEqual(effective["docker"]["pruneHours"], expected)

    def test_values_yaml_cleans_up_after_24_hours(self):
        self.assertEqual(chart_defaults()["docker"]["pruneHours"], 24)
        self.assertEqual(manifests.prune_hours({}, chart_defaults()), 24)

    def test_the_crd_takes_the_hours_the_cli_takes(self):
        crd = yaml.safe_load(
            (REPO / "helm" / "hardcode" / "crds" / "profiles.hardcode-app.github.io.yaml").read_text(encoding="utf-8")
        )
        spec = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]
        hours = spec["properties"]["docker"]["properties"]["pruneHours"]

        self.assertEqual(
            (hours["type"], hours["minimum"], hours["maximum"]),
            ("integer", prune.OFF, prune.MAX_HOURS),
        )


@unittest.skipUnless(shutil.which("bash") and os.name != "nt", "needs bash")
class SeedHomeTests(unittest.TestCase):
    """
    The VS Code container's seed-home init script, run for real on temporary directories.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "image-home"
        self.volume = Path(self.tmp.name) / "pvc"

        (self.home / ".local" / "bin").mkdir(parents=True)
        (self.home / ".local" / "bin" / "claude").write_text("#!/bin/sh\n", encoding="utf-8")
        (self.home / ".bashrc").write_text("# rc\n", encoding="utf-8")
        (self.home / "shared").symlink_to("/shared")

        # A fresh ext4 volume isn't empty.
        self.volume.mkdir()
        (self.volume / "lost+found").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def seed(self):
        command = ["bash", "-c", manifests.SEED_HOME, "seed-home", str(self.home), str(self.volume)]
        return subprocess.run(command, capture_output=True, text=True)

    def test_fresh_volume_is_seeded_once(self):
        result = self.seed()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.volume / ".local" / "bin" / "claude").exists())
        self.assertEqual((self.volume / ".bashrc").read_text(encoding="utf-8"), "# rc\n")
        self.assertEqual(os.readlink(self.volume / "shared"), "/shared")
        self.assertTrue((self.volume / ".hardcode-seeded").exists())

        (self.volume / ".bashrc").write_text("# mine\n", encoding="utf-8")
        self.assertEqual(self.seed().returncode, 0)
        self.assertEqual(
            (self.volume / ".bashrc").read_text(encoding="utf-8"), "# mine\n", "an established home is left alone"
        )

    def test_an_interrupted_seeding_is_redone(self):
        # Half a copy from last time, that never got as far as the marker.
        (self.volume / ".vscode-server").mkdir()

        self.assertEqual(self.seed().returncode, 0)

        self.assertTrue((self.volume / ".local" / "bin" / "claude").exists())
        self.assertTrue((self.volume / ".hardcode-seeded").exists())
        self.assertEqual(os.readlink(self.volume / "shared"), "/shared")


if __name__ == "__main__":
    unittest.main()
