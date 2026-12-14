"""
The device plugin the kubelet talks to (its device-plugin API, v1beta1):
a gRPC service on a Unix socket in the kubelet's device-plugin directory,
registered with the kubelet as the resource hardcode-app.github.io/kvm.

- It advertises ``count`` devices (kvm-0, kvm-1, ...) while the probe's
  report says the node's /dev/kvm can be used (node.judge), and none
  otherwise; when that changes, it says why in its log, once, and sends
  the kubelet the new list.
- Allocate gives each container that asked for one /dev/kvm, read-write,
  and nothing else: no mounts, no environment, no annotations. /dev/kvm is
  shared, so every device is the same one; ``count`` is how many containers
  on a node may have it at once.
- When the kubelet restarts, it removes every socket in the directory and
  makes its own anew: the plugin notices (its socket gone, or the kubelet's
  new) within a second, and starts again and registers again. When the
  kubelet stops watching the list without restarting, the plugin registers
  again after STREAM_GRACE seconds, which has the kubelet watch it afresh;
  a kubelet that takes the registration and still doesn't watch is asked
  again less and less often, up to once a minute, and the log says so
  once.
"""

from __future__ import annotations

import os
import threading
import time
from concurrent import futures
from pathlib import Path
from typing import Callable, Iterator, Optional

import api_pb2
import api_pb2_grpc
import grpc

from hardcode_kvm import node

# The resource pods ask for, and what the kubelet calls this API's version.
RESOURCE = "hardcode-app.github.io/kvm"
API_VERSION = "v1beta1"

# The plugin's socket, by its name in the kubelet's directory, and the
# kubelet's own there.
ENDPOINT = "hardcode-kvm.sock"
KUBELET_SOCKET = "kubelet.sock"

# The device every allocation gets, at the same path in the container.
DEVICE = "/dev/kvm"
HEALTHY = "Healthy"

# How often the plugin reads the probe's report and looks at the sockets;
# how long it waits between tries when the kubelet isn't there or refuses
# it; how long a registration may take.
TICK = 1.0
RETRY = 5.0
REGISTER_TIMEOUT = 10.0

# How long the plugin goes without the kubelet watching its list (no
# ListAndWatch stream open), after registering or after the last stream
# ended, before it registers again; doubled after each registration the
# kubelet doesn't follow with a watch, up to MAX_STREAM_GRACE.
STREAM_GRACE = 10.0
MAX_STREAM_GRACE = 60.0


def unwatched_grace(unanswered: int) -> float:
    """
    How long the plugin waits for the kubelet to watch the list after
    *unanswered* registrations in a row it hasn't followed with a watch:
    STREAM_GRACE, doubled each time, up to MAX_STREAM_GRACE.
    """
    return min(STREAM_GRACE * 2**unanswered, MAX_STREAM_GRACE)


class Refused(Exception):
    """
    An Allocate the plugin refuses: the gRPC status code, and why.
    """

    def __init__(self, code: grpc.StatusCode, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class Devices:
    """
    The devices the plugin advertises now: all of them while the node's
    /dev/kvm can be used, none otherwise, and the verdict that says which.
    Each ListAndWatch stream waits here for the list to change.
    """

    def __init__(self, count: int):
        self.ids = [f"kvm-{index}" for index in range(count)]
        self._condition = threading.Condition()
        self._verdict = node.Verdict(False, "the probe's report hasn't been read yet")
        self._version = 0
        self._closed = False

    def update(self, verdict: node.Verdict) -> bool:
        """
        Take the newest *verdict*; whether it differs from the last (its
        reason included, so the log can say each change once). The streams
        are woken only when the list itself changes.
        """
        with self._condition:
            if verdict == self._verdict:
                return False

            list_changes = verdict.advertise != self._verdict.advertise
            self._verdict = verdict

            if list_changes:
                self._version += 1
                self._condition.notify_all()

            return True

    def snapshot(self) -> tuple[int, list[str], node.Verdict]:
        """
        The list's version, the IDs advertised now, and the verdict.
        """
        with self._condition:
            advertised = list(self.ids) if self._verdict.advertise else []
            return self._version, advertised, self._verdict

    def wait(self, version: int, timeout: float) -> Optional[tuple[int, list[str]]]:
        """
        The list once it is newer than *version*, or None when *timeout*
        seconds pass first or the plugin is stopping.
        """
        with self._condition:
            self._condition.wait_for(lambda: self._version != version or self._closed, timeout)

            if self._closed or self._version == version:
                return None

            return self._version, list(self.ids) if self._verdict.advertise else []

    @property
    def closed(self) -> bool:
        """
        Whether the plugin is stopping.
        """
        with self._condition:
            return self._closed

    def close(self) -> None:
        """
        Wake every stream to end: the plugin is stopping.
        """
        with self._condition:
            self._closed = True
            self._condition.notify_all()


class Streams:
    """
    The kubelet's ListAndWatch streams: how many are open, and since when
    none has been.
    """

    def __init__(self, clock: Callable[[], float]):
        self.clock = clock
        self._lock = threading.Lock()
        self._open = 0
        self._since = clock()

    def opened(self) -> None:
        """
        A stream has begun.
        """
        with self._lock:
            self._open += 1

    def closed(self) -> None:
        """
        A stream has ended.
        """
        with self._lock:
            self._open -= 1
            if self._open == 0:
                self._since = self.clock()

    def unwatched_since(self) -> Optional[float]:
        """
        When the last stream ended, or None while one is open.
        """
        with self._lock:
            return None if self._open else self._since


def list_response(ids: list[str]) -> api_pb2.ListAndWatchResponse:
    """
    The list ListAndWatch sends: each ID, healthy.
    """
    return api_pb2.ListAndWatchResponse(devices=[api_pb2.Device(ID=device, health=HEALTHY) for device in ids])


def allocate(request: api_pb2.AllocateRequest, devices: Devices) -> api_pb2.AllocateResponse:
    """
    The answer to an Allocate: /dev/kvm, read-write, for each container
    that asked for devices, and nothing else. Refused for an ID the plugin
    doesn't have, and while it advertises none (the node's /dev/kvm went
    away or changed after the pod was placed).
    """
    _, advertised, verdict = devices.snapshot()
    responses = []

    for container in request.container_requests:
        unknown = [device for device in container.devices_ids if device not in devices.ids]
        if unknown:
            raise Refused(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"no such device: {', '.join(unknown)} (this plugin has kvm-0 to kvm-{len(devices.ids) - 1})",
            )

        if container.devices_ids and not advertised:
            raise Refused(
                grpc.StatusCode.FAILED_PRECONDITION,
                f"this node can't give KVM to containers now: {verdict.reason}",
            )

        # "rw": open it for reading and writing; never "m", which would let
        # the container make device files.
        given = []
        if container.devices_ids:
            given.append(api_pb2.DeviceSpec(container_path=DEVICE, host_path=DEVICE, permissions="rw"))

        responses.append(api_pb2.ContainerAllocateResponse(devices=given))

    return api_pb2.AllocateResponse(container_responses=responses)


def preferred(request: api_pb2.PreferredAllocationRequest) -> api_pb2.PreferredAllocationResponse:
    """
    A preferred allocation: the devices that must be in it, then the first
    available ones, up to the size asked for. The kubelet doesn't ask (the
    options say so): the devices are all the same one.
    """
    responses = []

    for container in request.container_requests:
        chosen = list(container.must_include_deviceIDs)
        for device in container.available_deviceIDs:
            if len(chosen) >= container.allocation_size:
                break
            if device not in chosen:
                chosen.append(device)

        responses.append(api_pb2.ContainerPreferredAllocationResponse(deviceIDs=chosen))

    return api_pb2.PreferredAllocationResponse(container_responses=responses)


class DevicePluginService(api_pb2_grpc.DevicePluginServicer):
    """
    The device-plugin service, as the kubelet calls it.
    """

    def __init__(self, devices: Devices, streams: Optional[Streams] = None):
        self.devices = devices
        self.streams = streams or Streams(time.time)

    def GetDevicePluginOptions(self, request, context) -> api_pb2.DevicePluginOptions:
        """
        Neither PreStartContainer nor GetPreferredAllocation is needed.
        """
        return api_pb2.DevicePluginOptions(pre_start_required=False, get_preferred_allocation_available=False)

    def ListAndWatch(self, request, context) -> Iterator[api_pb2.ListAndWatchResponse]:
        """
        The list now, then again each time it changes, until the kubelet
        hangs up or the plugin stops.
        """
        self.streams.opened()
        try:
            version, ids, _ = self.devices.snapshot()
            yield list_response(ids)

            while context.is_active() and not self.devices.closed:
                changed = self.devices.wait(version, TICK)
                if changed is None:
                    continue

                version, ids = changed
                yield list_response(ids)
        finally:
            self.streams.closed()

    def Allocate(self, request, context) -> api_pb2.AllocateResponse:
        """
        /dev/kvm for each container, or the refusal (allocate).
        """
        try:
            return allocate(request, self.devices)
        except Refused as refusal:
            context.abort(refusal.code, refusal.message)

    def GetPreferredAllocation(self, request, context) -> api_pb2.PreferredAllocationResponse:
        """
        See preferred.
        """
        return preferred(request)

    def PreStartContainer(self, request, context) -> api_pb2.PreStartContainerResponse:
        """
        Nothing to do before a container starts.
        """
        return api_pb2.PreStartContainerResponse()


def identity(path: Path) -> Optional[tuple[int, int, int]]:
    """
    What tells one socket file from another made at the same path later:
    its device, inode and change time; None when there is none.
    """
    try:
        found = os.stat(path)
    except FileNotFoundError:
        return None

    return found.st_dev, found.st_ino, found.st_ctime_ns


class Plugin:
    """
    The plugin's life: read the probe's report, keep the list in step with
    it, and stay registered with the kubelet, through its restarts.
    """

    def __init__(
        self,
        directory: Path,
        group: int,
        count: int,
        report: Path,
        log: Callable[[str], None] = print,
        clock: Callable[[], float] = time.time,
        stale_after: float = node.STALE_AFTER,
    ):
        self.directory = directory
        self.group = group
        self.report = report
        self.log = log
        self.clock = clock
        self.stale_after = stale_after

        self.devices = Devices(count)
        self.streams = Streams(clock)
        self.server: Optional[grpc.Server] = None
        self.registered_with: Optional[tuple[int, int, int]] = None
        self.registered_at = 0.0

        # Registrations in a row the kubelet hasn't followed with a watch:
        # the episode the log says once, and the backoff's count.
        self.unanswered = 0
        self.next_try = 0.0
        self.last_problem = ""

    @property
    def socket(self) -> Path:
        """
        The plugin's own socket.
        """
        return self.directory / ENDPOINT

    @property
    def kubelet_socket(self) -> Path:
        """
        The kubelet's registration socket.
        """
        return self.directory / KUBELET_SOCKET

    def run(self, stopping: threading.Event) -> None:
        """
        Tick every second until *stopping* is set; then end the streams,
        stop the service and remove its socket.
        """
        while not stopping.is_set():
            self.tick()
            stopping.wait(TICK)

        self.devices.close()
        self.stop_server()

        try:
            self.socket.unlink()
        except FileNotFoundError:
            pass

    def tick(self) -> None:
        """
        One look: the probe's report first, so a service that starts now
        sends the right list, then the registration.
        """
        verdict = node.read_report(self.report, self.group, self.clock(), self.stale_after)

        if self.devices.update(verdict):
            if verdict.advertise:
                self.log(f"advertising {len(self.devices.ids)} devices: {verdict.reason}")
            else:
                self.log(f"advertising none: {verdict.reason}")

        self.keep_registered()

    def keep_registered(self) -> None:
        """
        Register when the plugin isn't; again when the kubelet has
        restarted since, or hasn't watched the list for a while (watched).
        A refusal is said once and tried again every few seconds; a
        kubelet that keeps taking the registration without watching is
        said once, and asked less and less often.
        """
        if self.server is not None:
            if not (self.socket.exists() and identity(self.kubelet_socket) == self.registered_with):
                self.log("the kubelet has restarted (its socket is new, or this plugin's is gone): registering again")
                self.unanswered = 0
            elif self.watched():
                return
            else:
                self.unanswered += 1
                if self.unanswered == 1:
                    self.log(
                        f"the kubelet hasn't watched the list for {STREAM_GRACE:.0f} seconds: registering again, "
                        f"then less and less often (up to every {MAX_STREAM_GRACE:.0f} seconds) until it does"
                    )

            self.stop_server()

        if self.clock() < self.next_try:
            return

        try:
            self.start_server()
            self.registered_with = self.register()
        except (OSError, RuntimeError, grpc.RpcError) as error:
            problem = problem_of(error)
            if problem != self.last_problem:
                self.log(f"can't register with the kubelet: {problem}; trying again every {RETRY:.0f} seconds")
                self.last_problem = problem

            self.stop_server()
            self.next_try = self.clock() + RETRY
            return

        self.last_problem = ""
        self.registered_at = self.clock()

        # Within an episode, the first registration again is said, and the
        # rest aren't.
        if self.unanswered <= 1:
            self.log(f"registered with the kubelet as {RESOURCE}, at {self.socket}")

    def watched(self) -> bool:
        """
        Whether the kubelet watches the list: a stream open, or none for
        less than unwatched_grace since the registration or the last
        stream's end, whichever is later. A stream since the registration
        ends an episode of unanswered ones.
        """
        unwatched = self.streams.unwatched_since()
        if unwatched is None or unwatched > self.registered_at:
            self.unanswered = 0
        if unwatched is None:
            return True

        return self.clock() - max(unwatched, self.registered_at) < unwatched_grace(self.unanswered)

    def start_server(self) -> None:
        """
        Serve the device-plugin service on the plugin's socket, after
        removing one left from before (that name only: the directory is
        the kubelet's, and other plugins' sockets are in it).
        """
        if not self.kubelet_socket.exists():
            raise FileNotFoundError(2, "the kubelet's socket isn't there", str(self.kubelet_socket))

        try:
            self.socket.unlink()
        except FileNotFoundError:
            pass

        server = grpc.server(futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="kvm-plugin"))
        api_pb2_grpc.add_DevicePluginServicer_to_server(DevicePluginService(self.devices, self.streams), server)
        server.add_insecure_port(f"unix://{self.socket}")
        server.start()

        self.server = server

    def register(self) -> Optional[tuple[int, int, int]]:
        """
        Register with the kubelet; the identity of the socket it was
        registered through.
        """
        registered_with = identity(self.kubelet_socket)

        with grpc.insecure_channel(f"unix://{self.kubelet_socket}") as channel:
            registration = api_pb2_grpc.RegistrationStub(channel)
            registration.Register(
                api_pb2.RegisterRequest(
                    version=API_VERSION,
                    endpoint=ENDPOINT,
                    resource_name=RESOURCE,
                    options=api_pb2.DevicePluginOptions(),
                ),
                timeout=REGISTER_TIMEOUT,
            )

        return registered_with

    def stop_server(self) -> None:
        """
        Stop serving: the open streams end, and the kubelet sees the plugin
        go.
        """
        if self.server is not None:
            self.server.stop(grace=1).wait()
            self.server = None

        self.registered_with = None


def problem_of(error: Exception) -> str:
    """
    What went wrong, in words: a gRPC error's details, or an OS error's.
    """
    # The errors a call raises have code() and details(); grpc.RpcError
    # itself promises neither.
    if isinstance(error, grpc.RpcError) and hasattr(error, "code") and hasattr(error, "details"):
        return f"{error.code().name}: {error.details()}"

    return str(error)
