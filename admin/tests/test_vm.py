"""
A profile's virtual machine and devices (spec.vm, spec.devices): what they
render into (the VM sidecar, its disk, its key, ssh vm; /dev/kvm through
the device plugin, or the chart's privileged fallback for the VM alone),
what the operator makes and says of them, and the admin's API, which only
admins write them through.
"""

import base64
import copy
import json
import unittest

from hardcode_admin import manifests
from hardcode_admin.operator import (
    VM_DISK_READS,
    Operator,
    profiles_path,
    unschedulable_for_kvm,
    vm_disk_from_log,
    vm_state,
)
from hardcode_admin.web import create_app

from .helpers import FakeK8s, chart_defaults, profile, ready_pod
from .test_manifests_operator import containers_of, find, pod_spec
from .test_members import MEMBER_EMAIL, ROOT, TEMPLATE, MemberTestCase

PROFILES = profiles_path("test")
STS = "/apis/apps/v1/namespaces/test/statefulsets/vmp-vscode"
PVCS = "/api/v1/namespaces/test/persistentvolumeclaims"
DISK = f"{PVCS}/vmp-vm-disk"
KEY = "/api/v1/namespaces/test/secrets/vmp-vm-key"
VM_CONFIG = "/api/v1/namespaces/test/configmaps/vmp-vm"

# The line the VM's sidecar logs about its disk (hardcode_vm.DISK_LINE), and
# the SIZE a VM of the chart's defaults asks for, in bytes.
DISK_LOG = "[vm] the guest's disk: {size} bytes (x GiB), SIZE asks for {asked} bytes (y GiB)\n"
FIFTY_GI = 50 * 1024**3

# The cluster's KVM, as the operator is given it: the device plugin on, and
# the nodes' kvm group.
PLUGIN = {"kvm": {"devicePlugin": True, "group": 108}}
NO_PLUGIN = {"kvm": {"devicePlugin": False, "group": 108}}
FALLBACK = {"kvm": {"devicePlugin": False, "group": 108}, "vm": {"privileged": True}}

# What the operator found in the cluster, the same for every rendering here.
CTX = {"dnsClusterIP": "10.0.0.10", "caCert": "CA", "allowlistHash": "h", "tokenHash": "t", "existingClaims": None}


def defaults(chart: dict, **more) -> dict:
    """
    The chart's profileDefaults with *chart*'s KVM settings and *more*.
    """
    return chart_defaults({"image": "img:1", **copy.deepcopy(chart), **more})


def render(spec: dict, chart: dict, ctx: dict = None) -> list[dict]:
    """
    Everything a profile called vmp with *spec* renders into on a cluster
    with *chart*'s settings.
    """
    return manifests.render(profile("vmp", spec), defaults(chart), {**CTX, **(ctx or {})})


def vscode_pod(objects: list[dict]) -> dict:
    """
    The VS Code pod's spec, as its StatefulSet's template has it.
    """
    return pod_spec(find(objects, "StatefulSet"))


def container(objects: list[dict], name: str) -> dict:
    """
    One of the VS Code pod's containers, by name; {} when it has none.
    """
    return containers_of(objects).get(("vmp-vscode", name), {})


VM_ON = {"vm": {"enabled": True}}


class RenderTests(unittest.TestCase):
    """
    The VS Code pod with a VM, with KVM from the device plugin.
    """

    def setUp(self):
        self.on = render(VM_ON, PLUGIN)
        self.off = render({}, PLUGIN)

    def test_the_sidecar_is_unprivileged_with_kvm_from_the_plugin(self):
        vm = container(self.on, "vm")
        self.assertEqual(
            vm["securityContext"],
            {
                "runAsUser": 1000,
                "runAsGroup": 1000,
                "runAsNonRoot": True,
                "allowPrivilegeEscalation": False,
                "readOnlyRootFilesystem": True,
                "capabilities": {"drop": ["ALL"]},
                "seccompProfile": {"type": "RuntimeDefault"},
            },
        )
        self.assertEqual(vm["resources"]["limits"][manifests.KVM_RESOURCE], "1")
        self.assertEqual(vm["image"], "hardcode-vm:latest")
        self.assertNotIn("kvm", [mount["name"] for mount in vm["volumeMounts"]])

    def test_its_contract_with_the_image(self):
        vm = container(self.on, "vm")
        env = {variable["name"]: variable for variable in vm["env"]}
        self.assertEqual(env["CPUS"]["value"], "2")
        self.assertEqual(env["MEMORY"]["value"], "4Gi")
        self.assertEqual(env["SIZE"]["valueFrom"], {"configMapKeyRef": {"name": "vmp-vm", "key": "size"}})
        self.assertEqual(env["PROXY_URL"]["value"], "http://vmp-squid.test.svc.cluster.local:3128")
        self.assertEqual(env["SHUTDOWN_SECONDS"]["value"], "100")
        self.assertEqual(
            {mount["mountPath"]: mount.get("readOnly", False) for mount in vm["volumeMounts"]},
            {
                "/var/lib/hardcode-vm": False,
                "/run/hardcode-vm": False,
                "/etc/hardcode-vm/ssh": True,
                "/etc/hardcode-vm/proxy-ca": True,
            },
        )
        self.assertEqual(vm["readinessProbe"]["exec"]["command"], ["/usr/local/bin/hardcode-vm", "ready"])

    def test_the_pod_has_the_group_and_the_time_to_shut_down(self):
        pod = vscode_pod(self.on)
        self.assertEqual(pod["securityContext"], {"supplementalGroups": [108]})
        self.assertEqual(pod["terminationGracePeriodSeconds"], 120)
        self.assertLess(manifests.VM_SHUTDOWN_SECONDS, pod["terminationGracePeriodSeconds"])

    def test_the_vscode_container_keeps_its_security_and_resources(self):
        on, off = container(self.on, "vscode"), container(self.off, "vscode")
        self.assertEqual(on["securityContext"], off["securityContext"])
        self.assertEqual(on["resources"], off["resources"])
        self.assertEqual(json.dumps(on["securityContext"]), json.dumps(off["securityContext"]))

    def test_ssh_vm_works_from_the_vscode_container(self):
        mounts = {mount["name"]: mount for mount in container(self.on, "vscode")["volumeMounts"]}
        self.assertEqual(mounts["vm-key"], {"name": "vm-key", "mountPath": "/etc/hardcode/vm", "readOnly": True})
        self.assertEqual(mounts["vm-config"]["mountPath"], "/etc/ssh/ssh_config.d/05-hardcode-vm.conf")
        self.assertEqual(mounts["vm-config"]["subPath"], "05-hardcode-vm.conf")

        config = find(self.on, "ConfigMap", "vmp-vm")["data"]
        self.assertEqual(config["size"], "50Gi")
        ssh = config["05-hardcode-vm.conf"]
        for line in (
            "Host vm",
            "HostName 127.0.0.1",
            "Port 2222",
            "User dev",
            "IdentityFile /etc/hardcode/vm/id_ed25519",
            "ProxyCommand none",
            "StrictHostKeyChecking accept-new",
            "UserKnownHostsFile /run/hardcode/vm-ssh/known_hosts",
        ):
            self.assertIn(f"    {line}" if line != "Host vm" else line, ssh)

        # Before the image's proxy stanza, 10-hardcode-proxy.conf: ssh takes
        # the first value it reads.
        self.assertLess(manifests.VM_SSH_CONFIG, "10-hardcode-proxy.conf")

    def test_the_keys_halves_go_where_each_belongs(self):
        volumes = {volume["name"]: volume for volume in vscode_pod(self.on)["volumes"]}
        self.assertEqual(volumes["vm-key"]["secret"]["items"], [{"key": "id_ed25519", "path": "id_ed25519"}])
        self.assertEqual(
            volumes["vm-authorized-keys"]["secret"]["items"],
            [{"key": "id_ed25519.pub", "path": "authorized_keys"}],
        )
        self.assertEqual(volumes["vm-disk"]["persistentVolumeClaim"], {"claimName": "vmp-vm-disk"})

        # The private half isn't in the sidecar, the public half isn't in VS Code.
        sidecar = [mount["name"] for mount in container(self.on, "vm")["volumeMounts"]]
        vscode = [mount["name"] for mount in container(self.on, "vscode")["volumeMounts"]]
        self.assertNotIn("vm-key", sidecar)
        self.assertNotIn("vm-authorized-keys", vscode)

    def test_the_qmp_folder_is_the_sidecars_alone(self):
        mounted = [
            name
            for (workload, name), each in containers_of(self.on).items()
            if any(mount["name"] == "vm-run" for mount in each.get("volumeMounts", []))
        ]
        self.assertEqual(mounted, ["vm"])

    def test_the_services_send_to_a_pod_whose_guest_is_booting(self):
        served = {**PLUGIN, "forwardHostTemplate": "{forward}-{name}.dev.example.com"}
        on = render({**VM_ON, "forwards": [{"name": "web", "port": 3000}]}, served)
        self.assertTrue(find(on, "Service", "vmp-vscode")["spec"]["publishNotReadyAddresses"])
        self.assertTrue(find(on, "Service", "vmp-forwards")["spec"]["publishNotReadyAddresses"])

    def test_chown_volumes_gives_the_disk_to_the_guests_user(self):
        chown = container(self.on, "chown-volumes")
        self.assertIn("/mnt/vm-disk", chown["command"])

    def test_the_disk_is_never_a_claim_template(self):
        self.assertEqual(
            [claim["metadata"]["name"] for claim in find(self.on, "StatefulSet")["spec"]["volumeClaimTemplates"]],
            ["home", "shared", "docker-data"],
        )


class WithoutVmTests(unittest.TestCase):
    """
    A profile without a VM or devices renders as it did before them, on any
    cluster, KVM or none.
    """

    def test_nothing_of_the_vm_without_one(self):
        for chart in ({}, PLUGIN, NO_PLUGIN, FALLBACK):
            with self.subTest(chart=chart):
                objects = render({}, chart)
                pod = vscode_pod(objects)
                self.assertNotIn("securityContext", pod)
                self.assertNotIn("terminationGracePeriodSeconds", pod)
                self.assertEqual([each["name"] for each in pod["containers"]], ["vscode", "docker"])
                self.assertFalse([volume for volume in pod["volumes"] if volume["name"].startswith(("vm-", "kvm"))])
                self.assertNotIn("publishNotReadyAddresses", find(objects, "Service", "vmp-vscode")["spec"])
                self.assertFalse([obj for obj in objects if obj["metadata"]["name"] == "vmp-vm"])

    def test_the_clusters_kvm_changes_nothing_of_it(self):
        self.assertEqual(render({}, PLUGIN), render({}, {}))
        self.assertEqual(render({}, FALLBACK), render({}, {}))

    def test_a_vm_switched_off_is_none(self):
        self.assertEqual(render({"vm": {"enabled": False, "cpus": 8}}, PLUGIN), render({}, PLUGIN))


class FallbackTests(unittest.TestCase):
    """
    Without the device plugin: the chart's privileged fallback, or no VM.
    """

    def test_privileged_only_the_sidecar_with_the_nodes_kvm(self):
        objects = render(VM_ON, FALLBACK)
        vm = container(objects, "vm")
        self.assertTrue(vm["securityContext"]["privileged"])
        self.assertNotIn("allowPrivilegeEscalation", vm["securityContext"])
        self.assertNotIn("seccompProfile", vm["securityContext"], "a privileged container gets none")
        self.assertEqual(vm["securityContext"]["runAsUser"], 1000)
        self.assertNotIn(manifests.KVM_RESOURCE, vm["resources"].get("limits", {}))
        self.assertIn({"name": "kvm", "mountPath": "/dev/kvm"}, vm["volumeMounts"])

        volumes = {volume["name"]: volume for volume in vscode_pod(objects)["volumes"]}
        self.assertEqual(volumes["kvm"]["hostPath"], {"path": "/dev/kvm", "type": "CharDevice"})

        # Every other container as it was: no privilege anywhere else.
        for (workload, name), each in containers_of(objects).items():
            if name != "vm" and name != "docker":
                self.assertFalse((each.get("securityContext") or {}).get("privileged"), name)
        vscode, without = container(objects, "vscode"), container(render({}, FALLBACK), "vscode")
        self.assertEqual(
            (vscode["securityContext"], vscode["resources"]),
            (without["securityContext"], without["resources"]),
        )

        spec = manifests.effective_spec(profile("vmp", VM_ON), defaults(FALLBACK))
        self.assertEqual(spec["weakened"], ["kvm (privileged)"])

        # The sidecar's user opens the node's /dev/kvm as kvm.group's member.
        self.assertEqual(vscode_pod(objects)["securityContext"], {"supplementalGroups": [108]})

    def test_the_fallback_without_the_nodes_group_no_sidecar_and_why(self):
        chart = {"kvm": {"devicePlugin": False}, "vm": {"privileged": True}}
        objects = render(VM_ON, chart)
        self.assertEqual(container(objects, "vm"), {})

        spec = manifests.effective_spec(profile("vmp", VM_ON), defaults(chart))
        self.assertEqual(spec["vm"]["problem"], manifests.VM_NO_GROUP)
        self.assertEqual(spec["weakened"], [])

    def test_neither_no_sidecar_and_why(self):
        objects = render(VM_ON, NO_PLUGIN)
        self.assertEqual(container(objects, "vm"), {})
        self.assertEqual(objects, render({}, NO_PLUGIN))

        spec = manifests.effective_spec(profile("vmp", VM_ON), defaults(NO_PLUGIN))
        self.assertEqual(spec["vm"]["problem"], manifests.VM_NO_KVM)
        self.assertEqual(spec["weakened"], [])

    def test_the_profile_cant_switch_the_fallback_on(self):
        spec = manifests.effective_spec(
            profile("vmp", {"vm": {"enabled": True, "privileged": True}}), defaults(NO_PLUGIN)
        )
        self.assertFalse(spec["vm"]["privileged"])
        self.assertEqual(spec["vm"]["kvm"], "")


class DeviceTests(unittest.TestCase):
    """
    spec.devices: [kvm], the VS Code container's own /dev/kvm.
    """

    def test_with_the_plugin_the_resource_and_the_group(self):
        objects = render({"devices": ["kvm"]}, PLUGIN)
        vscode = container(objects, "vscode")
        self.assertEqual(vscode["resources"]["limits"][manifests.KVM_RESOURCE], "1")
        self.assertEqual(vscode["securityContext"], container(render({}, PLUGIN), "vscode")["securityContext"])
        self.assertEqual(vscode_pod(objects)["securityContext"], {"supplementalGroups": [108]})

        spec = manifests.effective_spec(profile("vmp", {"devices": ["kvm"]}), defaults(PLUGIN))
        self.assertEqual(spec["weakened"], ["kvm"])

    def test_without_it_never_and_never_privileged(self):
        for chart in (NO_PLUGIN, FALLBACK):
            with self.subTest(chart=chart):
                self.assertEqual(render({"devices": ["kvm"]}, chart), render({}, chart))
                spec = manifests.effective_spec(profile("vmp", {"devices": ["kvm"]}), defaults(chart))
                self.assertEqual((spec["devicesGiven"], spec["devicesProblem"]), ([], manifests.DEVICE_NO_PLUGIN))


class ResourcesTests(unittest.TestCase):
    """
    The sidecar's memory: the guest's, and qemu's own above it.
    """

    def sidecar(self, spec: dict, **chart) -> dict:
        return container(render({**VM_ON, **spec}, {**PLUGIN, **chart}), "vm")["resources"]

    def test_the_guests_memory_and_qemus_above_it(self):
        resources = self.sidecar({"vm": {"enabled": True, "memory": "6Gi"}})
        self.assertEqual(resources["requests"], {"cpu": "250m", "memory": "6Gi"})
        self.assertEqual(resources["limits"]["memory"], "6656Mi")
        self.assertGreaterEqual(
            manifests.quantity_bytes(resources["limits"]["memory"]), manifests.quantity_bytes("6Gi")
        )

    def test_never_the_operators_default_limit(self):
        resources = self.sidecar({"vmResources": {"limits": {"memory": "1Gi"}}})
        self.assertEqual(resources["limits"]["memory"], "4608Mi")

    def test_a_higher_limit_given_is_kept(self):
        resources = self.sidecar({"vmResources": {"requests": {"cpu": "1"}, "limits": {"memory": "16Gi"}}})
        self.assertEqual(resources["limits"]["memory"], "16Gi")
        self.assertEqual(resources["requests"], {"cpu": "1"})

    def test_without_built_in_resources_as_given(self):
        resources = self.sidecar({"vmResources": {"limits": {"memory": "1Gi"}}}, builtInResources=False)
        self.assertEqual(resources, {"limits": {"memory": "1Gi", manifests.KVM_RESOURCE: "1"}})

        resources = self.sidecar({}, builtInResources=False, vmResources=None)
        self.assertEqual(resources, {"limits": {manifests.KVM_RESOURCE: "1"}})

    def test_the_disks_volume_has_room_for_the_disk(self):
        self.assertEqual(manifests.vm_disk_size("50Gi"), "55955Mi")
        self.assertGreater(
            manifests.quantity_bytes(manifests.vm_disk_size("1Gi")),
            manifests.quantity_bytes("1Gi") * 1.005 + 64 * 1024 * 1024 - 1,
        )


class RestartsTests(unittest.TestCase):
    """
    What a change of the VM restarts: the VS Code pod, for the VM on or off,
    its CPUs, memory or image, and the devices; nothing for its disk's size.
    """

    def restarts(self, before: dict, after: dict) -> list[str]:
        chart = defaults(PLUGIN)
        return manifests.restarts(profile("vmp", before), profile("vmp", after), chart)

    def test_these_restart_vscode(self):
        on = {"vm": {"enabled": True}}
        cases = {
            "on": ({}, on),
            "off": (on, {}),
            "cpus": (on, {"vm": {"enabled": True, "cpus": 4}}),
            "memory": (on, {"vm": {"enabled": True, "memory": "8Gi"}}),
            "image": (on, {"vm": {"enabled": True, "image": "vm:2"}}),
            "devices": ({}, {"devices": ["kvm"]}),
        }
        for case, (before, after) in cases.items():
            with self.subTest(case=case):
                self.assertEqual(self.restarts(before, after), ["vscode"])

    def test_the_disks_size_restarts_nothing(self):
        self.assertEqual(self.restarts(VM_ON, {"vm": {"enabled": True, "size": "80Gi"}}), [])

    def test_profiles_without_a_vm_are_untouched(self):
        self.assertEqual(self.restarts({}, {"vm": {"enabled": False, "cpus": 4}}), [])


class StateTests(unittest.TestCase):
    """
    What the status says of the VM, from its sidecar's status.
    """

    def pod(self, vm_status: dict) -> dict:
        return {"status": {"containerStatuses": [{"name": "vscode", "ready": True}, {"name": "vm", **vm_status}]}}

    def test_booting_ready_and_stopped(self):
        self.assertEqual(vm_state(self.pod({"ready": False, "state": {"running": {}}}))["state"], "booting")
        self.assertEqual(vm_state(self.pod({"ready": True, "state": {"running": {}}}))["state"], "ready")

        stopped = vm_state(
            self.pod(
                {
                    "ready": False,
                    "state": {"waiting": {"reason": "CrashLoopBackOff"}},
                    "lastState": {"terminated": {"exitCode": 69, "message": "there is no /dev/kvm in this container"}},
                }
            )
        )
        self.assertEqual(stopped, {"state": "stopped", "message": "there is no /dev/kvm in this container"})
        self.assertEqual(vm_state(None)["state"], "pending")

        # Stopped this time, with no last state yet.
        exited = vm_state(self.pod({"state": {"terminated": {"exitCode": 74, "message": "the volume is full\n"}}}))
        self.assertEqual(exited, {"state": "stopped", "message": "the volume is full"})

    def test_waiting_for_its_first_start_is_pending(self):
        # Every start goes through these, and a fallback pod on a node
        # without /dev/kvm stays in ContainerCreating.
        for reason in ("PodInitializing", "ContainerCreating", "ImagePullBackOff"):
            with self.subTest(reason=reason):
                waiting = vm_state(self.pod({"ready": False, "state": {"waiting": {"reason": reason}}}))
                self.assertEqual(waiting["state"], "pending")
                self.assertIn(reason, waiting["message"])

        no_reason = vm_state(self.pod({"ready": False, "state": {"waiting": {}}}))
        self.assertEqual(no_reason["state"], "pending")

    def test_the_disk_line_the_sidecar_logs(self):
        # As hardcode_vm.DISK_LINE writes it (tests/vm.py reads the real one).
        head = "[vm] first start\n" + DISK_LOG.format(size=1024, asked=2048) + "SeaBIOS (version 1.17)\n"
        self.assertEqual(vm_disk_from_log(head), (1024, 2048))
        self.assertIsNone(vm_disk_from_log("[vm] first start\nthe guest's disk: 1 bytes\n"))

    def test_only_the_entrypoints_first_line_is_the_disk_line(self):
        own = DISK_LOG.format(size=1024, asked=2048)
        forged = DISK_LOG.format(size=1, asked=2048)
        cases = {
            "the first, not a later one": (own + forged, (1024, 2048)),
            "none after the guest's console begins": ("[vm] first start\nSeaBIOS\n" + forged, None),
            "none in a head that is all the guest's": ("login: \n" + forged, None),
            "not too many digits": (DISK_LOG.format(size="9" * 5000, asked=2048), None),
            "not 21 digits": (DISK_LOG.format(size="1" * 21, asked=2048), None),
            "ASCII digits only": (DISK_LOG.format(size="\u0661\u0662", asked=2048), None),
            "the whole line": ("[vm] " + own, None),
        }
        for case, (head, said) in cases.items():
            with self.subTest(case=case):
                self.assertEqual(vm_disk_from_log(head), said)

    def test_no_node_offers_kvm(self):
        pending = {
            "status": {
                "phase": "Pending",
                "conditions": [
                    {
                        "type": "PodScheduled",
                        "status": "False",
                        "reason": "Unschedulable",
                        "message": f"0/3 nodes are available: 3 Insufficient {manifests.KVM_RESOURCE}.",
                    }
                ],
            }
        }
        self.assertTrue(unschedulable_for_kvm(pending))
        pending["status"]["conditions"][0]["message"] = "0/3 nodes are available: 3 Insufficient memory."
        self.assertFalse(unschedulable_for_kvm(pending))


class OperatorTests(unittest.TestCase):
    """
    The operator: the VM's key and disk, kept as they should be, and its
    status.
    """

    def setUp(self):
        self.k8s = FakeK8s()
        self.operator = Operator(self.k8s, defaults(PLUGIN))

    def reconcile(self, spec: dict) -> dict:
        stored = self.k8s.get(f"{PROFILES}/vmp")
        if stored:
            self.k8s.merge_patch(f"{PROFILES}/vmp", {"spec": {"vm": None, "devices": None}})
            self.k8s.merge_patch(f"{PROFILES}/vmp", {"spec": spec})
        else:
            self.k8s.create(PROFILES, profile("vmp", spec))
        return self.operator.reconcile(self.k8s.get(f"{PROFILES}/vmp"))

    def test_a_vm_on_an_existing_statefulset_gets_its_disk_and_keeps_the_claim_templates(self):
        self.reconcile({})
        templates = self.k8s.get(STS)["spec"]["volumeClaimTemplates"]
        self.assertIsNone(self.k8s.get(DISK))

        self.reconcile(VM_ON)
        disk = self.k8s.get(DISK)
        self.assertEqual(disk["spec"]["resources"]["requests"]["storage"], "55955Mi")
        self.assertEqual(disk["metadata"]["ownerReferences"][0]["kind"], "Profile")
        self.assertEqual(self.k8s.get(STS)["spec"]["volumeClaimTemplates"], templates)

        volumes = {volume["name"]: volume for volume in pod_spec(self.k8s.get(STS))["volumes"]}
        self.assertEqual(volumes["vm-disk"]["persistentVolumeClaim"]["claimName"], "vmp-vm-disk")

    def test_the_key_pair_is_made_once_by_ssh_keygen(self):
        self.reconcile(VM_ON)
        secret = self.k8s.get(KEY)
        private = base64.b64decode(secret["data"]["id_ed25519"]).decode()
        public = base64.b64decode(secret["data"]["id_ed25519.pub"]).decode()
        self.assertTrue(private.startswith("-----BEGIN OPENSSH PRIVATE KEY-----"))
        self.assertTrue(public.startswith("ssh-ed25519 ") and public.rstrip().endswith("hardcode-vm-vmp"))

        self.reconcile({"vm": {"enabled": True, "cpus": 4}})
        self.assertEqual(self.k8s.get(KEY)["data"], secret["data"])

    def test_the_disk_grows_never_shrinks_and_says_so(self):
        self.reconcile(VM_ON)
        self.reconcile({"vm": {"enabled": True, "size": "80Gi"}})
        grown = manifests.vm_disk_size("80Gi")
        self.assertEqual(self.k8s.get(DISK)["spec"]["resources"]["requests"]["storage"], grown)

        status = self.reconcile({"vm": {"enabled": True, "size": "20Gi"}})
        self.assertEqual(self.k8s.get(DISK)["spec"]["resources"]["requests"]["storage"], grown)
        self.assertIn(f"the VM's disk volume stays at {grown}: a volume can't shrink", status["message"])

    def test_a_disk_that_cant_grow_is_said(self):
        self.reconcile(VM_ON)
        original = self.k8s.merge_patch

        def refuse(path, patch):
            if path == DISK:
                from hardcode_admin.k8s import ApiError

                raise ApiError(403, "only dynamically provisioned pvc can be resized")
            return original(path, patch)

        self.k8s.merge_patch = refuse
        status = self.reconcile({"vm": {"enabled": True, "size": "80Gi"}})
        self.assertIn(
            "the VM's disk volume stays at 55955Mi (its StorageClass may not allow growing it)", status["message"]
        )

    def test_off_keeps_the_disk_and_the_key_and_takes_its_configmap(self):
        self.reconcile(VM_ON)
        self.assertIsNotNone(self.k8s.get(VM_CONFIG))

        self.reconcile({})
        self.assertIsNone(self.k8s.get(VM_CONFIG))
        self.assertIsNotNone(self.k8s.get(DISK))
        self.assertIsNotNone(self.k8s.get(KEY))
        self.assertNotIn("vm", [each["name"] for each in pod_spec(self.k8s.get(STS))["containers"]])

    def test_suspended_keeps_the_disk_deleted_takes_it(self):
        self.reconcile(VM_ON)
        self.reconcile({**VM_ON, "suspended": True})
        self.assertIsNotNone(self.k8s.get(DISK))

        self.k8s.delete(f"{PROFILES}/vmp")
        self.assertIsNone(self.k8s.get(DISK))

    def test_the_status_says_the_vms_state_and_the_weakening(self):
        self.reconcile(VM_ON)
        pods = [ready_pod("vmp", "squid"), ready_pod("vmp", "coredns")]
        vscode = ready_pod("vmp", "vscode")
        vscode["status"]["containerStatuses"] = [
            {"name": "vscode", "ready": True, "state": {"running": {}}},
            {"name": "docker", "ready": True, "state": {"running": {}}},
            {"name": "vm", "ready": False, "state": {"running": {}}},
        ]
        vscode["status"]["conditions"] = [{"type": "Ready", "status": "False"}]
        vscode["metadata"]["annotations"] = {manifests.ANNOTATION_TOKEN_HASH: ""}
        self.k8s.pods = pods + [vscode]

        status = self.reconcile(VM_ON)
        self.assertEqual(status["weakened"], ["kvm"])
        self.assertEqual(status["vm"]["state"], "booting")
        self.assertIn("VM booting", status["message"])

    def vm_pod(self, container: str, ready: bool, log: str) -> None:
        """
        The profile's pods, its VS Code pod's VM sidecar running as
        *container*, *ready* or booting, with *log* the head of its log.
        """
        vscode = ready_pod("vmp", "vscode")
        vscode["status"]["containerStatuses"] = [
            {"name": "vscode", "ready": True, "state": {"running": {}}},
            {"name": "vm", "ready": ready, "state": {"running": {}}, "containerID": container},
        ]
        vscode["metadata"]["annotations"] = {manifests.ANNOTATION_TOKEN_HASH: ""}
        self.k8s.pods = [ready_pod("vmp", "squid"), ready_pod("vmp", "coredns"), vscode]
        self.k8s.logs_by_pod[f"{vscode['metadata']['name']}/vm"] = log

    def vm_log_reads(self) -> int:
        return len([read for read in self.k8s.log_reads if read["container"] == "vm"])

    def test_a_disk_smaller_than_asked_is_said(self):
        self.reconcile(VM_ON)
        self.vm_pod("containerd://one", True, DISK_LOG.format(size=49816529920, asked=FIFTY_GI))

        status = self.reconcile(VM_ON)
        self.assertEqual(status["vm"]["disk"], {"size": "46.4Gi", "asked": "50.0Gi"})
        self.assertIn("the VM's disk is 46.4Gi, not the 50.0Gi asked: its volume has no more room", status["message"])

        # The head of the log alone, once for the container.
        self.assertEqual(self.k8s.log_reads[-1]["limit"], 64 * 1024)
        self.reconcile(VM_ON)
        self.assertEqual(self.vm_log_reads(), 1)

        # A new container is read again: here with all of its disk.
        self.vm_pod("containerd://two", True, DISK_LOG.format(size=FIFTY_GI, asked=FIFTY_GI))
        status = self.reconcile(VM_ON)
        self.assertNotIn("disk", status["vm"])
        self.assertEqual(self.vm_log_reads(), 2)

    def test_a_disk_not_said_yet_is_read_for_until_the_guest_is_ready(self):
        self.reconcile(VM_ON)
        self.vm_pod("containerd://one", False, "[vm] first start: copying the cloud image\n")
        self.reconcile(VM_ON)
        self.reconcile(VM_ON)
        self.assertEqual(self.vm_log_reads(), 2, "booting: the line may come")

        # Ready without it (a log the kubelet rotated): not read again.
        self.vm_pod("containerd://one", True, "the guest's console\n")
        self.reconcile(VM_ON)
        status = self.reconcile(VM_ON)
        self.assertEqual(self.vm_log_reads(), 3)
        self.assertNotIn("disk", status["vm"])

    def test_a_sidecar_that_never_says_is_read_a_few_times(self):
        self.reconcile(VM_ON)
        self.vm_pod("containerd://one", False, "[vm] first start: copying the cloud image\n")
        for _ in range(VM_DISK_READS + 3):
            self.reconcile(VM_ON)

        self.assertEqual(self.vm_log_reads(), VM_DISK_READS)

    def test_what_the_guest_writes_is_never_the_disk_line(self):
        self.reconcile(VM_ON)
        own = "[vm] first start: copying the cloud image\n"
        forged = DISK_LOG.format(size=1073741824, asked=FIFTY_GI)
        heads = {
            "after the entrypoint's own line": own
            + DISK_LOG.format(size=FIFTY_GI, asked=FIFTY_GI)
            + "[vm] starting the VM: qemu\n"
            + forged
            + "SeaBIOS (version 1.17)\n"
            + forged,
            "in a head that is all the guest's (a rotated log)": "Ubuntu 26.04 LTS vm ttyS0\n" + forged,
            "with the entrypoint's line missing": own + "[vm] starting the VM: qemu\nSeaBIOS\n" + forged,
            "with 5000 digits": DISK_LOG.format(size="9" * 5000, asked=FIFTY_GI),
            "for another SIZE": DISK_LOG.format(size=1073741824, asked=2 * FIFTY_GI),
        }
        for number, (case, head) in enumerate(heads.items()):
            with self.subTest(case=case):
                self.vm_pod(f"containerd://{number}", True, head)
                status = self.reconcile(VM_ON)
                self.assertNotIn("disk", status["vm"])
                self.assertNotEqual(status["phase"], "Error", status["message"])

    def test_a_gone_profile_is_forgotten(self):
        self.reconcile(VM_ON)
        self.vm_pod("containerd://one", True, DISK_LOG.format(size=1073741824, asked=FIFTY_GI))
        self.reconcile(VM_ON)
        self.assertIn("vmp", self.operator._vm_disks)
        self.assertIn("vmp", self.operator._reconciled)

        self.operator._on_event("DELETED", self.k8s.get(f"{PROFILES}/vmp"))
        self.assertNotIn("vmp", self.operator._vm_disks)
        self.assertNotIn("vmp", self.operator._reconciled)

        # Found gone by a reconcile, the watch's DELETED missed.
        self.reconcile(VM_ON)
        self.assertIn("vmp", self.operator._vm_disks)
        self.k8s.delete(f"{PROFILES}/vmp")
        self.operator.reconcile_by_name("vmp")
        self.assertNotIn("vmp", self.operator._vm_disks)

    def test_what_a_status_leaves_out_is_removed(self):
        self.reconcile(VM_ON)
        self.vm_pod("containerd://one", True, DISK_LOG.format(size=1073741824, asked=FIFTY_GI))
        self.reconcile(VM_ON)
        stored = self.k8s.get(f"{PROFILES}/vmp")["status"]
        self.assertEqual((stored["weakened"], stored["vm"]["disk"]["size"]), (["kvm"], "1.0Gi"))

        # All of its disk: the disk's report goes, the VM's state stays.
        self.vm_pod("containerd://two", True, DISK_LOG.format(size=FIFTY_GI, asked=FIFTY_GI))
        self.reconcile(VM_ON)
        stored = self.k8s.get(f"{PROFILES}/vmp")["status"]
        self.assertEqual(stored["vm"], {"state": "ready", "message": "the guest's SSH server answers (ssh vm)"})

        # The VM off: neither its state nor the weakening stays behind.
        self.reconcile({})
        stored = self.k8s.get(f"{PROFILES}/vmp")["status"]
        self.assertNotIn("vm", stored)
        self.assertNotIn("weakened", stored)

    def test_no_node_offering_kvm_is_said_in_words(self):
        self.reconcile(VM_ON)
        unscheduled = {
            "metadata": {
                "name": "vmp-vscode-0",
                "labels": {manifests.LABEL_PROFILE: "vmp", manifests.LABEL_COMPONENT: "vscode"},
            },
            "status": {
                "phase": "Pending",
                "conditions": [
                    {
                        "type": "PodScheduled",
                        "status": "False",
                        "message": f"0/1 nodes are available: 1 Insufficient {manifests.KVM_RESOURCE}.",
                    }
                ],
            },
        }
        self.k8s.pods = [unscheduled]

        status = self.reconcile(VM_ON)
        self.assertEqual(status["phase"], "Pending")
        self.assertIn("no node offers KVM", status["message"])

    def test_a_vm_without_kvm_to_give_is_an_error_and_says_why(self):
        operator = Operator(self.k8s, defaults(NO_PLUGIN))
        self.k8s.create(PROFILES, profile("vmp", VM_ON))
        status = operator.reconcile(self.k8s.get(f"{PROFILES}/vmp"))

        self.assertEqual(status["phase"], "Error")
        self.assertIn(f"VM not started: {manifests.VM_NO_KVM}", status["message"])
        self.assertIsNone(self.k8s.get(DISK))
        self.assertNotIn("weakened", status)

    def test_a_device_without_the_plugin_is_an_error(self):
        operator = Operator(self.k8s, defaults(NO_PLUGIN))
        self.k8s.create(PROFILES, profile("vmp", {"devices": ["kvm"]}))
        status = operator.reconcile(self.k8s.get(f"{PROFILES}/vmp"))
        self.assertIn(f"device kvm not given: {manifests.DEVICE_NO_PLUGIN}", status["message"])

    def test_the_privileged_fallback_is_said_in_the_status(self):
        operator = Operator(self.k8s, defaults(FALLBACK))
        self.k8s.create(PROFILES, profile("vmp", VM_ON))
        status = operator.reconcile(self.k8s.get(f"{PROFILES}/vmp"))
        self.assertEqual(status["weakened"], ["kvm (privileged)"])


class ApiTests(MemberTestCase):
    """
    The admin's API: only admins switch a VM or a device on, members see it.
    """

    def setUp(self):
        super().setUp()
        self.app = create_app(
            self.k8s,
            self.users,
            defaults(PLUGIN),
            cookie_secure="never",
            template_allowlist=TEMPLATE,
            clock=lambda: self.now[0],
        )
        self.app.testing = True
        self.admin = self.signed_in(ROOT)
        self.profile("team-a")

    def test_an_admin_switches_the_vm_on_and_vscode_restarts(self):
        answer = self.admin.patch("/api/profiles/team-a", json={"vm": {"enabled": True, "cpus": 4}})
        self.assertEqual(answer.status_code, 200, answer.json)
        self.assertEqual(answer.json["restarts"], ["vscode"])
        self.assertEqual(answer.json["weakened"], ["kvm"])
        self.assertEqual(self.stored_spec("team-a")["vm"], {"enabled": True, "cpus": 4})

        # Merged into its own, as the other blocks are.
        self.admin.patch("/api/profiles/team-a", json={"vm": {"memory": "8Gi"}})
        self.assertEqual(self.stored_spec("team-a")["vm"], {"enabled": True, "cpus": 4, "memory": "8Gi"})

    def test_a_member_cant_switch_either_but_sees_both(self):
        member = self.member()
        self.assertEqual(self.admin.patch("/api/profiles/team-a", json={"owner": MEMBER_EMAIL}).status_code, 200)
        for body in ({"vm": {"enabled": True}}, {"devices": ["kvm"]}):
            with self.subTest(body=body):
                refused = member.patch("/api/profiles/team-a", json=body)
                self.assertEqual(refused.status_code, 403)
                self.assertIn("only an admin can change", refused.json["error"])

        shown = member.get("/api/profiles/team-a").json
        self.assertEqual(shown["vm"]["effective"]["enabled"], False)
        self.assertEqual(shown["vm"]["warning"], manifests.KVM_WARNING)
        self.assertEqual(shown["vm"]["restarts"], manifests.VM_RESTARTS)
        self.assertTrue(shown["devices"]["available"])

    def test_a_members_copy_has_neither(self):
        member = self.member(profiles=2)
        self.profile("mine", owner=MEMBER_EMAIL)
        self.admin.patch("/api/profiles/mine", json={"vm": {"enabled": True}, "devices": ["kvm"]})

        self.assertEqual(member.post("/api/profiles", json={"name": "copy", "from": "mine"}).status_code, 201)

        copied = self.stored_spec("copy")
        self.assertNotIn("vm", copied)
        self.assertNotIn("devices", copied)
        self.assertEqual(member.get("/api/profiles/copy").json["weakened"], [])

    def test_an_admins_copy_has_neither_until_switched_on(self):
        self.admin.patch("/api/profiles/team-a", json={"vm": {"enabled": True, "cpus": 4}, "devices": ["kvm"]})

        copy = self.admin.post("/api/profiles", json={"name": "team-b", "from": "team-a"})
        self.assertEqual(copy.status_code, 201, copy.json)

        copied = self.stored_spec("team-b")
        self.assertNotIn("vm", copied)
        self.assertNotIn("devices", copied)
        self.assertEqual(copy.json["weakened"], [])

        # Switched on afterwards, as any profile is.
        switched = self.admin.patch("/api/profiles/team-b", json={"vm": {"enabled": True}})
        self.assertEqual((switched.status_code, switched.json["weakened"]), (200, ["kvm"]))

    def test_what_is_refused(self):
        refused = {
            "vm: an object": {"vm": "on"},
            "vm: a field it doesn't have": {"vm": {"privileged": True}},
            "vm.enabled is true or false": {"vm": {"enabled": "yes"}},
            "vm.cpus is a whole number": {"vm": {"cpus": 0}},
            "vm.memory is a size": {"vm": {"memory": "256Mi"}},
            "vm.size is a size": {"vm": {"size": "lots"}},
            "devices: a list of kvm": {"devices": ["gpu"]},
        }
        for case, body in refused.items():
            with self.subTest(case=case):
                answer = self.admin.patch("/api/profiles/team-a", json=body)
                self.assertEqual(answer.status_code, 400, answer.json)

    def test_without_kvm_neither_is_offered(self):
        app = create_app(
            self.k8s,
            self.users,
            defaults(NO_PLUGIN),
            cookie_secure="never",
            template_allowlist=TEMPLATE,
            clock=lambda: self.now[0],
        )
        app.testing = True
        self.app = app
        admin = self.signed_in(ROOT)

        vm = admin.patch("/api/profiles/team-a", json={"vm": {"enabled": True}})
        self.assertEqual(vm.status_code, 400)
        self.assertIn(manifests.VM_NO_KVM, vm.json["error"])

        device = admin.patch("/api/profiles/team-a", json={"devices": ["kvm"]})
        self.assertEqual(device.status_code, 400)
        self.assertIn(manifests.DEVICE_NO_PLUGIN, device.json["error"])

        shown = admin.get("/api/profiles/team-a").json
        self.assertFalse(shown["vm"]["available"])
        self.assertEqual(shown["vm"]["unavailable"], manifests.VM_NO_KVM)
        self.assertFalse(shown["devices"]["available"])

    def test_the_fallback_without_the_nodes_group_isnt_offered(self):
        app = create_app(
            self.k8s,
            self.users,
            defaults({"kvm": {"devicePlugin": False}, "vm": {"privileged": True}}),
            cookie_secure="never",
            template_allowlist=TEMPLATE,
            clock=lambda: self.now[0],
        )
        app.testing = True
        self.app = app
        admin = self.signed_in(ROOT)

        vm = admin.patch("/api/profiles/team-a", json={"vm": {"enabled": True}})
        self.assertEqual(vm.status_code, 400)
        self.assertIn(manifests.VM_NO_GROUP, vm.json["error"])
        self.assertEqual(admin.get("/api/profiles/team-a").json["vm"]["unavailable"], manifests.VM_NO_GROUP)

    def test_a_forward_on_the_vms_ssh_port_is_refused(self):
        app = create_app(
            self.k8s,
            self.users,
            defaults(PLUGIN, forwardHostTemplate="{forward}-{name}.dev.example.com"),
            cookie_secure="never",
            template_allowlist=TEMPLATE,
            clock=lambda: self.now[0],
        )
        app.testing = True
        self.app = app
        admin = self.signed_in(ROOT)

        refused = admin.post("/api/profiles/team-a/forwards", json={"op": "add", "name": "ssh", "port": 2222})
        self.assertEqual(refused.status_code, 400)
        self.assertIn("2222 is the VM's SSH", refused.json["error"])


if __name__ == "__main__":
    unittest.main()
