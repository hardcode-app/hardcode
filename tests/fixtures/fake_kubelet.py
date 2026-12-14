#!/usr/bin/env python3
"""
A kubelet, as far as a device plugin sees one, and the node's /dev/kvm as
the plugin's probe would report it: tests/vm.py runs this in the KVM
plugin's image (which has gRPC and the API's code), beside the plugin's
real ``serve``, sharing the device-plugin directory and the report.

    fake_kubelet.py DIRECTORY REPORT GROUP

It serves the kubelet's Registration on DIRECTORY/kubelet.sock, writes
REPORT as the probe would (fresh every second, of group GROUP), and goes
through a device plugin's life with the plugin that registers, printing a
JSON line for each thing it sees:

1. the registration; the plugin's options; its first list;
2. an Allocate for one container, for two, and for an unknown device;
3. the node's /dev/kvm going (the report says so): the new, empty list, and
   an Allocate refused; then back again;
4. the kubelet no longer watching the list, without restarting (its stream
   closed, its socket as it was): the plugin registering again, and the
   list;
5. a kubelet restart, as the kubelet does it: every socket in the directory
   removed and its own made anew; the registration again, and the list;
6. a kubelet that takes registrations and doesn't watch: the time of three
   registrations in a row, the plugin asking less and less often; then
   the list, which ends that.

Then {"event": "done"}, exit 0; anything that doesn't happen in time is
{"event": "timeout", ...}, exit 1.
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
from concurrent import futures
from pathlib import Path

import api_pb2
import api_pb2_grpc
import grpc

# How long each step may take.
WAIT = 30.0


def say(event: str, **facts) -> None:
    """
    One line of what was seen.
    """
    print(json.dumps({"event": event, **facts}), flush=True)


def give_up(waiting_for: str) -> None:
    """
    Something didn't happen in time: say what, and stop.
    """
    say("timeout", waiting_for=waiting_for)
    os._exit(1)


class Node:
    """
    The node's /dev/kvm, as the probe's report has it, written every second
    so that it stays fresh.
    """

    def __init__(self, report: Path, group: int):
        self.report = report
        self.group = group
        self.present = True
        threading.Thread(target=self.keep_writing, daemon=True).start()

    def facts(self) -> dict:
        """
        The report's facts, every field as the probe writes them: KVM's
        device of the group, 0660; or none.
        """
        if not self.present:
            return {"exists": False, "character": False, "major": 0, "minor": 0, "gid": -1, "mode": 0, "error": ""}

        return {
            "exists": True,
            "character": True,
            "major": 10,
            "minor": 232,
            "gid": self.group,
            "mode": 0o660,
            "error": "",
        }

    def write(self) -> None:
        """
        The report, as the probe writes it: beside it, then moved over it.
        """
        partial = self.report.with_name(self.report.name + ".partial")
        partial.write_text(json.dumps({"checked": time.time(), **self.facts()}), encoding="utf-8")
        os.chmod(partial, 0o644)
        os.replace(partial, self.report)

    def keep_writing(self) -> None:
        """
        Write the report every second, as long as this runs.
        """
        while True:
            self.write()
            time.sleep(1)


class Registration(api_pb2_grpc.RegistrationServicer):
    """
    The kubelet's registration service: each request is queued.
    """

    def __init__(self):
        self.requests: queue.Queue = queue.Queue()

    def Register(self, request, context):
        self.requests.put(request)
        return api_pb2.Empty()


class Kubelet:
    """
    The kubelet's side: its socket, and its connection to the plugin.
    """

    def __init__(self, directory: Path):
        self.directory = directory
        self.server = None
        self.registration = None

    def start(self) -> None:
        """
        Serve Registration on kubelet.sock.
        """
        self.registration = Registration()
        self.server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
        api_pb2_grpc.add_RegistrationServicer_to_server(self.registration, self.server)
        self.server.add_insecure_port(f"unix://{self.directory / 'kubelet.sock'}")
        self.server.start()

    def restart(self) -> None:
        """
        As the kubelet restarts: stop, remove every socket in the directory
        (the plugin's among them), start again.
        """
        self.server.stop(grace=0).wait()
        for path in self.directory.iterdir():
            if path.is_socket():
                path.unlink()
        self.start()

    def registered(self, wait: float = WAIT) -> api_pb2.RegisterRequest:
        """
        The next registration, said, with when it came (seconds on this
        process's clock).
        """
        try:
            request = self.registration.requests.get(timeout=wait)
        except queue.Empty:
            give_up("a registration")

        say(
            "registered",
            at=round(time.monotonic(), 1),
            version=request.version,
            endpoint=request.endpoint,
            resource=request.resource_name,
            options={
                "pre_start_required": request.options.pre_start_required,
                "get_preferred_allocation_available": request.options.get_preferred_allocation_available,
            },
        )
        return request


class Plugin:
    """
    The plugin, as the kubelet calls it: its options, its list as it
    changes, and Allocate.
    """

    def __init__(self, socket: Path):
        self.channel = grpc.insecure_channel(f"unix://{socket}")
        self.stub = api_pb2_grpc.DevicePluginStub(self.channel)
        self.lists: queue.Queue = queue.Queue()
        threading.Thread(target=self.watch, daemon=True).start()

    def watch(self) -> None:
        """
        Queue each list the plugin sends, until it hangs up.
        """
        try:
            for answer in self.stub.ListAndWatch(api_pb2.Empty()):
                self.lists.put([(device.ID, device.health) for device in answer.devices])
        except grpc.RpcError:
            self.lists.put(None)

    def options(self) -> None:
        """
        The plugin's options, said.
        """
        options = self.stub.GetDevicePluginOptions(api_pb2.Empty(), timeout=WAIT)
        say(
            "options",
            pre_start_required=options.pre_start_required,
            get_preferred_allocation_available=options.get_preferred_allocation_available,
        )

    def next_list(self, step: str) -> None:
        """
        The next list the plugin sends, said.
        """
        try:
            devices = self.lists.get(timeout=WAIT)
        except queue.Empty:
            give_up(f"a list ({step})")

        say("devices", step=step, devices=devices)

    def allocate(self, step: str, *containers: list[str]) -> None:
        """
        An Allocate with a container asking for each list of IDs: what
        each container gets, or the refusal, said.
        """
        request = api_pb2.AllocateRequest(
            container_requests=[api_pb2.ContainerAllocateRequest(devices_ids=ids) for ids in containers]
        )

        try:
            answer = self.stub.Allocate(request, timeout=WAIT)
        except grpc.RpcError as error:
            say("refused", step=step, code=error.code().name, details=error.details())
            return

        given = []
        for container in answer.container_responses:
            given.append(
                {
                    "devices": [[spec.container_path, spec.host_path, spec.permissions] for spec in container.devices],
                    "mounts": len(container.mounts),
                    "envs": len(container.envs),
                    "annotations": len(container.annotations),
                    "cdi_devices": len(container.cdi_devices),
                }
            )
        say("allocated", step=step, containers=given)

    def close(self) -> None:
        """
        Hang up.
        """
        self.channel.close()


def main(directory: Path, report: Path, group: int) -> int:
    """
    The plugin's life, step by step (the module's docstring).
    """
    world = Node(report, group)
    kubelet = Kubelet(directory)
    kubelet.start()

    request = kubelet.registered()
    plugin = Plugin(directory / request.endpoint)
    plugin.options()
    plugin.next_list("first")

    plugin.allocate("one container", ["kvm-0"])
    plugin.allocate("two containers", ["kvm-1"], ["kvm-2"])
    plugin.allocate("unknown", ["gpu-0"])

    world.present = False
    world.write()
    plugin.next_list("kvm gone")
    plugin.allocate("kvm gone", ["kvm-0"])

    world.present = True
    world.write()
    plugin.next_list("kvm back")

    plugin.close()
    request = kubelet.registered()
    plugin = Plugin(directory / request.endpoint)
    plugin.next_list("after the watch was dropped")

    plugin.close()
    kubelet.restart()
    request = kubelet.registered()
    plugin = Plugin(directory / request.endpoint)
    plugin.next_list("after the restart")

    # Watching no more, and not watching again after the registrations
    # that follow: 10, 20 and 40 seconds apart, the plugin backing off.
    plugin.close()
    say("unwatched", at=round(time.monotonic(), 1))
    for _ in range(3):
        request = kubelet.registered(wait=90)
    plugin = Plugin(directory / request.endpoint)
    plugin.next_list("after backing off")
    plugin.close()

    say("done")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])))
