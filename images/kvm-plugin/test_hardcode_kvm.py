"""
Unit tests for the KVM device plugin (hardcode_kvm): the rule that decides
whether a node's /dev/kvm is advertised, the probe's report, the list the
kubelet is sent, and what Allocate gives a container.

They need grpcio, protobuf and the API's generated code, so they run in the
plugin's image, with this folder mounted (tests/vm.py):

    python3 -m unittest discover -s images/kvm-plugin -t images/kvm-plugin

The round trip with a kubelet, over Unix sockets, is tests/vm.py's, with
tests/fixtures/fake_kubelet.py.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path

import api_pb2
import grpc

from hardcode_kvm import node, plugin

# The kvm group of a made-up node.
GROUP = 108


def kvm(gid: int = GROUP, mode: int = 0o660, major: int = 10, minor: int = 232) -> node.Facts:
    """
    The facts of a node's /dev/kvm: KVM's device, of group *gid*, *mode*.
    """
    return node.Facts(exists=True, character=True, major=major, minor=minor, gid=gid, mode=mode)


def stat_result(mode: int, rdev: int = 0, gid: int = 0) -> os.stat_result:
    """
    What os.lstat would answer for a file of *mode* (type and permissions),
    device *rdev* and group *gid*.
    """
    # st_mode, st_ino, st_dev, st_nlink, st_uid, st_gid, st_size, the three
    # times; then the named fields, st_rdev among them.
    fields = [mode, 1, 1, 1, 0, gid, 0, 0, 0, 0]
    return os.stat_result(fields, {"st_rdev": rdev})


class Rule(unittest.TestCase):
    """
    node.judge: when a node's /dev/kvm is advertised.
    """

    def test_kvm_of_the_group_read_write_for_it_is_advertised(self):
        verdict = node.judge(kvm(), GROUP)
        self.assertTrue(verdict.advertise)
        self.assertIn("mode 0660", verdict.reason)

    def test_a_device_anyone_may_use_is_advertised_too(self):
        self.assertTrue(node.judge(kvm(mode=0o666), GROUP).advertise)

    def test_no_device_is_not_and_says_why(self):
        verdict = node.judge(node.Facts(exists=False), GROUP)
        self.assertFalse(verdict.advertise)
        self.assertIn("this node has no /dev/kvm", verdict.reason)

    def test_another_group_is_not_and_says_which(self):
        verdict = node.judge(kvm(gid=36), GROUP)
        self.assertFalse(verdict.advertise)
        self.assertIn("belongs to group 36, not to kvm.group (108)", verdict.reason)
        self.assertIn("stat -c %g /dev/kvm", verdict.reason)

    def test_no_group_read_write_is_not(self):
        for mode in (0o600, 0o640, 0o620, 0o606):
            with self.subTest(mode=oct(mode)):
                verdict = node.judge(kvm(mode=mode), GROUP)
                self.assertFalse(verdict.advertise)
                self.assertIn(f"isn't read-write for its group (mode {mode:04o}", verdict.reason)

    def test_another_device_at_that_path_is_not(self):
        verdict = node.judge(kvm(major=1, minor=3), GROUP)
        self.assertFalse(verdict.advertise)
        self.assertIn("device 1:3, not KVM's (10:232)", verdict.reason)

    def test_not_a_character_device_is_not(self):
        facts = node.Facts(exists=True, character=False, gid=GROUP, mode=0o660)
        self.assertIn("isn't a character device", node.judge(facts, GROUP).reason)

    def test_a_stat_that_failed_is_not(self):
        facts = node.Facts(exists=False, error="Permission denied (/host/dev/kvm)")
        verdict = node.judge(facts, GROUP)
        self.assertFalse(verdict.advertise)
        self.assertIn("can't be looked at: Permission denied", verdict.reason)


class Looking(unittest.TestCase):
    """
    node.Facts.of: what stat says, read.
    """

    def test_a_character_device(self):
        rdev = os.makedev(10, 232)
        facts = node.Facts.of(Path("/host/dev/kvm"), lambda path: stat_result(stat.S_IFCHR | 0o660, rdev, GROUP))
        self.assertEqual(facts, kvm())

    def test_missing(self):
        def missing(path):
            raise FileNotFoundError(2, "No such file or directory", str(path))

        self.assertEqual(node.Facts.of(Path("/host/dev/kvm"), missing), node.Facts(exists=False))

    def test_unreadable(self):
        def refused(path):
            raise PermissionError(13, "Permission denied", str(path))

        facts = node.Facts.of(Path("/host/dev/kvm"), refused)
        self.assertFalse(facts.exists)
        self.assertEqual(facts.error, "Permission denied (/host/dev/kvm)")

    def test_a_symbolic_link_is_not_followed(self):
        with tempfile.TemporaryDirectory() as directory:
            link = Path(directory) / "kvm"
            link.symlink_to("/dev/null")
            facts = node.Facts.of(link)

        self.assertTrue(facts.exists)
        self.assertFalse(facts.character)

    def test_the_real_dev_null(self):
        facts = node.Facts.of(Path("/dev/null"))
        self.assertEqual((facts.character, facts.major, facts.minor), (True, 1, 3))


class Report(unittest.TestCase):
    """
    The probe's report, written and read back.
    """

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "node.json"

    def tearDown(self):
        self.directory.cleanup()

    def test_a_fresh_report_is_judged(self):
        node.write_report(self.path, kvm(), 1000.0)
        self.assertTrue(node.read_report(self.path, GROUP, 1005.0).advertise)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o644)
        self.assertEqual(list(Path(self.directory.name).iterdir()), [self.path])

    def test_judged_with_the_plugins_group(self):
        node.write_report(self.path, kvm(gid=36), 1000.0)
        self.assertFalse(node.read_report(self.path, GROUP, 1000.0).advertise)

    def test_a_stale_report_advertises_nothing(self):
        node.write_report(self.path, kvm(), 1000.0)
        verdict = node.read_report(self.path, GROUP, 1000.0 + node.STALE_AFTER + 1)
        self.assertFalse(verdict.advertise)
        self.assertIn("hasn't reported for more than 30 seconds", verdict.reason)

    def test_no_report_yet(self):
        verdict = node.read_report(self.path, GROUP, 1000.0)
        self.assertFalse(verdict.advertise)
        self.assertIn("hasn't reported", verdict.reason)

    def test_a_broken_report(self):
        self.path.write_text("{half", encoding="utf-8")
        self.assertIn("can't be read", node.read_report(self.path, GROUP, 1000.0).reason)

        self.path.write_text('{"checked": 1000, "colour": "blue"}', encoding="utf-8")
        self.assertIn("isn't one", node.read_report(self.path, GROUP, 1000.0).reason)

    def write(self, **changes) -> None:
        """
        A report as the probe writes it, of a usable /dev/kvm checked at
        1000, with *changes*.
        """
        report = {"checked": 1000.0, **{key: value for key, value in vars(kvm()).items()}, **changes}
        self.path.write_text(json.dumps(report), encoding="utf-8")

    def test_a_field_of_the_wrong_type_advertises_nothing(self):
        wrong = {
            "exists": "yes",
            "character": 1,
            "major": "10",
            "minor": 232.0,
            "gid": True,
            "mode": "0660",
            "error": None,
            "checked": "now",
        }
        for name, value in wrong.items():
            with self.subTest(field=name):
                self.write(**{name: value})
                verdict = node.read_report(self.path, GROUP, 1000.0)
                self.assertFalse(verdict.advertise)
                self.assertIn("isn't one", verdict.reason)

    def test_a_time_that_isnt_one_advertises_nothing(self):
        for checked in ("NaN", "Infinity"):
            with self.subTest(checked=checked):
                self.path.write_text('{"checked": %s, "exists": false}' % checked, encoding="utf-8")
                self.assertFalse(node.read_report(self.path, GROUP, 1000.0).advertise)

    def test_a_report_that_isnt_an_object_or_lacks_a_field_advertises_nothing(self):
        self.path.write_text("[1, 2]", encoding="utf-8")
        self.assertIn("not an object", node.read_report(self.path, GROUP, 1000.0).reason)

        self.path.write_text('{"checked": 1000, "exists": true}', encoding="utf-8")
        self.assertIn("isn't one", node.read_report(self.path, GROUP, 1000.0).reason)

    def test_a_report_from_the_future_advertises_nothing(self):
        self.write(checked=1000.0 + node.FUTURE_TOLERANCE + 1)
        verdict = node.read_report(self.path, GROUP, 1000.0)
        self.assertFalse(verdict.advertise)
        self.assertIn("dated in the future", verdict.reason)

        self.write(checked=1002.0)
        self.assertTrue(node.read_report(self.path, GROUP, 1000.0).advertise)

    def test_the_probe_writes_each_look_and_logs_each_change(self):
        seen = [stat_result(stat.S_IFCHR | 0o660, os.makedev(10, 232), GROUP)] * 2
        seen.append(stat_result(stat.S_IFCHR | 0o600, os.makedev(10, 232), GROUP))
        logged = []
        clock = iter([1000.0, 1010.0, 1020.0])

        node.probe(
            Path("/host/dev/kvm"),
            self.path,
            look=lambda path: seen.pop(0),
            clock=lambda: next(clock),
            sleep=lambda seconds: None,
            log=logged.append,
            rounds=3,
        )

        self.assertEqual(
            logged,
            [
                "probe: /dev/kvm is device 10:232, group 108, mode 0660",
                "probe: /dev/kvm is device 10:232, group 108, mode 0600",
            ],
        )
        self.assertIn("isn't read-write for its group", node.read_report(self.path, GROUP, 1020.0).reason)


class DeviceList(unittest.TestCase):
    """
    plugin.Devices: the list the kubelet is sent, and its changes.
    """

    def test_all_while_advertised_none_otherwise(self):
        devices = plugin.Devices(3)
        self.assertEqual(devices.snapshot()[1], [])

        self.assertTrue(devices.update(node.Verdict(True, "fine")))
        self.assertEqual(devices.snapshot()[1], ["kvm-0", "kvm-1", "kvm-2"])

    def test_a_new_reason_is_a_change_but_not_a_new_list(self):
        devices = plugin.Devices(2)
        devices.update(node.Verdict(False, "no /dev/kvm"))
        version = devices.snapshot()[0]

        self.assertTrue(devices.update(node.Verdict(False, "another group")))
        self.assertFalse(devices.update(node.Verdict(False, "another group")))
        self.assertEqual(devices.snapshot()[0], version)

    def test_a_waiting_stream_wakes_for_a_new_list(self):
        devices = plugin.Devices(2)
        version = devices.snapshot()[0]
        woken = []

        waiter = threading.Thread(target=lambda: woken.append(devices.wait(version, 5)))
        waiter.start()
        devices.update(node.Verdict(True, "fine"))
        waiter.join(5)

        self.assertEqual(woken, [(version + 1, ["kvm-0", "kvm-1"])])
        self.assertIsNone(devices.wait(version + 1, 0.05))

    def test_closing_wakes_the_streams(self):
        devices = plugin.Devices(1)
        devices.close()
        self.assertIsNone(devices.wait(devices.snapshot()[0], 5))
        self.assertTrue(devices.closed)


class Watching(unittest.TestCase):
    """
    plugin.Streams: whether the kubelet watches the list, and since when it
    hasn't.
    """

    def test_unwatched_since_the_last_stream_ended(self):
        now = [100.0]
        streams = plugin.Streams(lambda: now[0])
        self.assertEqual(streams.unwatched_since(), 100.0)

        streams.opened()
        streams.opened()
        now[0] = 150.0
        streams.closed()
        self.assertIsNone(streams.unwatched_since())

        now[0] = 160.0
        streams.closed()
        self.assertEqual(streams.unwatched_since(), 160.0)

    def test_a_stream_counts_while_it_runs(self):
        devices = plugin.Devices(1)
        streams = plugin.Streams(lambda: 0.0)
        stream = plugin.DevicePluginService(devices, streams).ListAndWatch(api_pb2.Empty(), FakeContext(looks=100))

        next(stream)
        self.assertIsNone(streams.unwatched_since())

        devices.close()
        self.assertEqual(list(stream), [])
        self.assertEqual(streams.unwatched_since(), 0.0)


class Backoff(unittest.TestCase):
    """
    plugin.unwatched_grace: how long a kubelet that doesn't watch is given.
    """

    def test_doubling_up_to_a_minute(self):
        self.assertEqual([plugin.unwatched_grace(count) for count in range(6)], [10, 20, 40, 60, 60, 60])


class FakeContext:
    """
    A gRPC call's context that stays active for a number of looks.
    """

    def __init__(self, looks: int):
        self.looks = looks

    def is_active(self) -> bool:
        self.looks -= 1
        return self.looks >= 0


class Service(unittest.TestCase):
    """
    What the kubelet gets from each call.
    """

    def setUp(self):
        self.devices = plugin.Devices(3)
        self.devices.update(node.Verdict(True, "fine"))
        self.service = plugin.DevicePluginService(self.devices)

    def request(self, *containers: list[str]) -> api_pb2.AllocateRequest:
        """
        An Allocate request with a container asking for each list of IDs.
        """
        return api_pb2.AllocateRequest(
            container_requests=[api_pb2.ContainerAllocateRequest(devices_ids=ids) for ids in containers]
        )

    def test_options_need_neither_optional_call(self):
        options = self.service.GetDevicePluginOptions(api_pb2.Empty(), None)
        self.assertFalse(options.pre_start_required)
        self.assertFalse(options.get_preferred_allocation_available)

    def test_each_container_gets_dev_kvm_read_write_and_nothing_else(self):
        answer = plugin.allocate(self.request(["kvm-0"], ["kvm-1", "kvm-2"]), self.devices)

        self.assertEqual(len(answer.container_responses), 2)
        for container in answer.container_responses:
            self.assertEqual(
                [(spec.container_path, spec.host_path, spec.permissions) for spec in container.devices],
                [("/dev/kvm", "/dev/kvm", "rw")],
            )
            self.assertEqual(len(container.mounts), 0)
            self.assertEqual(len(container.envs), 0)
            self.assertEqual(len(container.annotations), 0)
            self.assertEqual(len(container.cdi_devices), 0)

    def test_an_unknown_device_is_refused(self):
        with self.assertRaises(plugin.Refused) as refused:
            plugin.allocate(self.request(["kvm-0"], ["gpu-0"]), self.devices)

        self.assertEqual(refused.exception.code, grpc.StatusCode.INVALID_ARGUMENT)
        self.assertIn("no such device: gpu-0 (this plugin has kvm-0 to kvm-2)", refused.exception.message)

    def test_nothing_is_given_while_nothing_is_advertised(self):
        self.devices.update(node.Verdict(False, "this node has no /dev/kvm"))

        with self.assertRaises(plugin.Refused) as refused:
            plugin.allocate(self.request(["kvm-0"]), self.devices)

        self.assertEqual(refused.exception.code, grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("can't give KVM to containers now: this node has no /dev/kvm", refused.exception.message)

    def test_the_list_then_each_change(self):
        stream = self.service.ListAndWatch(api_pb2.Empty(), FakeContext(looks=10))
        first = next(stream)
        self.assertEqual([(device.ID, device.health) for device in first.devices][:1], [("kvm-0", "Healthy")])
        self.assertEqual(len(first.devices), 3)

        self.devices.update(node.Verdict(False, "gone"))
        self.assertEqual(len(next(stream).devices), 0)

    def test_the_stream_ends_with_the_plugin(self):
        stream = self.service.ListAndWatch(api_pb2.Empty(), FakeContext(looks=100))
        next(stream)
        self.devices.close()
        self.assertEqual(list(stream), [])

    def test_a_preferred_allocation(self):
        request = api_pb2.PreferredAllocationRequest(
            container_requests=[
                api_pb2.ContainerPreferredAllocationRequest(
                    available_deviceIDs=["kvm-0", "kvm-1", "kvm-2"],
                    must_include_deviceIDs=["kvm-2"],
                    allocation_size=2,
                )
            ]
        )
        answer = self.service.GetPreferredAllocation(request, None)
        self.assertEqual(list(answer.container_responses[0].deviceIDs), ["kvm-2", "kvm-0"])

    def test_nothing_to_do_before_a_container_starts(self):
        answer = self.service.PreStartContainer(api_pb2.PreStartContainerRequest(devices_ids=["kvm-0"]), None)
        self.assertEqual(answer, api_pb2.PreStartContainerResponse())


class Registering(unittest.TestCase):
    """
    plugin.Plugin without a kubelet: it says so once, and keeps trying.
    """

    def test_no_kubelet_is_said_once_and_tried_again_later(self):
        with tempfile.TemporaryDirectory() as directory:
            logged = []
            now = [1000.0]
            report = Path(directory) / "node.json"
            node.write_report(report, node.Facts(exists=False), 1000.0)

            running = plugin.Plugin(Path(directory), GROUP, 2, report, log=logged.append, clock=lambda: now[0])
            running.tick()
            now[0] += 1
            running.tick()
            now[0] += plugin.RETRY
            running.tick()

            self.assertEqual(
                logged[0],
                "advertising none: this node has no /dev/kvm (virtualisation is off in "
                "its firmware, or the kvm_intel or kvm_amd module isn't loaded)",
            )
            self.assertEqual(len(logged), 2, logged)
            self.assertIn("can't register with the kubelet: ", logged[1])
            self.assertIn("the kubelet's socket isn't there", logged[1])
            self.assertIsNone(running.server)
            self.assertFalse((Path(directory) / plugin.ENDPOINT).exists())


if __name__ == "__main__":
    unittest.main()
