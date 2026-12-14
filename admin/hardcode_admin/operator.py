"""
The operator: watches Profile objects and keeps their Kubernetes resources in
step with them, by server-side apply.

Deleting a Profile deletes everything it owns, its volumes included, through
owner references and the StatefulSet's retention policy.

A change of a profile restarts some of its pods (its allowlist, the proxy
and the DNS server; its settings, VS Code), so changes are gathered first,
as the command gathers them on one computer: the profile is reconciled once
it has gone ``QUIET_SECONDS`` without a change, and a change of the
allowlist made while the last one's restart is under way waits for that
restart to end, then as long again. Suspending or resuming a profile, and
making one, aren't held: they are a stop and a start.

In declarative mode (the chart's ``admin.declarative``) nothing outside
the chart shapes a profile: the operator reads no cluster's shared list
(the ConfigMap ``hardcode-shared``), and treats it as empty.

A profile with a VM gets a sidecar in its VS Code pod (manifests), and from
the operator its key pair (a Secret, made once with ssh-keygen) and its
disk (a PVC of its own, grown when its size grows, never shrunk, kept
while the profile is suspended or the VM off, deleted with the profile).
Its status says how the VM is (booting, ready or stopped, and why), and
when no node offers the pod KVM.
"""

from __future__ import annotations

import base64
import http.client
import logging
import re
import secrets
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from hardcode_cli import allowlist

from . import manifests, shared
from .k8s import ApiError, K8s

log = logging.getLogger("hardcode.operator")

# The component whose pods carry each hash: a pod is current only when its
# template's hash is this reconcile's.
HASH_ANNOTATIONS = {
    "squid": manifests.ANNOTATION_ALLOWLIST_HASH,
    "coredns": manifests.ANNOTATION_ALLOWLIST_HASH,
    "vscode": manifests.ANNOTATION_TOKEN_HASH,
}

# How long a profile's allowlist must go without a change before its proxy
# and DNS server are restarted with it; how often a restart under way is
# looked at again, and how long it is waited for at most (one that takes
# longer is stuck, and the change may be what puts it right).
QUIET_SECONDS = 5.0
ROLLOUT_POLL_SECONDS = 2.0
ROLLOUT_WAIT_SECONDS = 120.0

# The components an allowlist change restarts.
POLICY_COMPONENTS = ("squid", "coredns")

# The Profile the operator asks the API server to make in a dry run, to see
# whether the installed CRD keeps spec.access (check_crd): a name of the
# server's making, so that it is nobody's, and an option's name.
CRD_CHECK_NAME = "hardcode-crd-check-"
CRD_CHECK_OPTION = "crd-check"

# How the operator asks about its CRD, in a thread of its own from the
# moment it starts: at once, then again after 1, 2 and 4 seconds, then every
# 5, until an answer lands (an upgrade of the control plane or of a node
# that moved the operator can make the first asks fail). Each ask gives up
# after CRD_CHECK_TIMEOUT. None of it holds up start(): the gunicorn
# worker builds the app, operator included, as it imports it, and is
# killed and started again when that takes longer than its 30 second
# timeout; the liveness probe gives up on /healthz after about 60 seconds
# (every 20, three times). Starting the asks and returning takes no time.
CRD_CHECK_WAITS = (1.0, 2.0, 4.0)
CRD_RETRY_SECONDS = 5.0
CRD_CHECK_TIMEOUT = 5.0

# How long after it starts the operator holds every reconcile while it has
# no answer about its CRD: nothing is applied and nothing pruned, so that a
# blip as it starts takes no Ingress away. After it, a profile without an
# answer fails closed, and the asks carry on. Seven asks fit in it even
# when each takes its whole CRD_CHECK_TIMEOUT. It holds no request: the
# admin answers /healthz throughout.
CRD_HOLD_SECONDS = 60.0

# What every profile's status says while the operator hasn't asked about
# its CRD yet, should a reconcile get past the hold: closed until it has.
CRD_NOT_CHECKED_YET = (
    "the cluster's Profile CRD hasn't been checked for spec.access yet: no profile gets an Ingress until it has been"
)


def profiles_path(namespace: str) -> str:
    """
    The REST path of the Profiles in a namespace.
    """
    return f"/apis/{manifests.GROUP}/{manifests.VERSION}/namespaces/{namespace}/profiles"


def allowlist_hash(text: str) -> str:
    """
    A short fingerprint of a text, for pod template annotations.
    """
    return manifests.content_hash(text)


def generate_ca(name: str, openssl: str = "openssl") -> tuple[str, str]:
    """
    A new proxy CA for one profile: the certificate and the key.

    The parameters are the same as in images/squid/make-ca.sh.
    """
    with tempfile.TemporaryDirectory(prefix="hc-ca-") as directory:
        cert = Path(directory) / "ca.pem"
        key = Path(directory) / "ca.key"

        subprocess.run(
            [
                openssl, "req", "-x509",
                "-newkey", "rsa:3072", "-sha256", "-days", "3650", "-nodes",
                "-subj", f"/CN=HardCode proxy CA ({name})",
                "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                "-keyout", str(key),
                "-out", str(cert),
            ],
            check=True,
            capture_output=True,
        )  # fmt: skip

        return cert.read_text(encoding="utf-8"), key.read_text(encoding="utf-8")


def generate_ssh_key(comment: str, ssh_keygen: str = "ssh-keygen") -> tuple[str, str]:
    """
    A new key pair for one profile's VM, made by ssh-keygen (the archive's
    openssh-client): the private key, in OpenSSH's format, and the public
    key's line.
    """
    with tempfile.TemporaryDirectory(prefix="hc-vm-key-") as directory:
        key = Path(directory) / "id_ed25519"

        subprocess.run(
            [ssh_keygen, "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(key)],
            check=True,
            capture_output=True,
        )

        public = Path(f"{key}.pub")
        return key.read_text(encoding="utf-8"), public.read_text(encoding="utf-8")


def vm_state(pod: Optional[dict]) -> dict:
    """
    How the VM is, from its sidecar's status in the VS Code pod: ``state``
    booting (running, its guest's SSH not answering yet), ready, stopped
    (with ``message``: why, from its termination message, which the
    entrypoint writes, or Kubernetes' reason) or pending (the pod not
    running yet, or the sidecar waiting to start for the first time, as
    every start does: PodInitializing, ContainerCreating); and ``message``
    the words for it.
    """
    statuses = ((pod or {}).get("status") or {}).get("containerStatuses") or []
    status = next((item for item in statuses if item.get("name") == "vm"), None)
    if status is None:
        return {"state": "pending", "message": "the VS Code pod isn't running yet"}

    state = status.get("state") or {}
    if "running" in state:
        if status.get("ready"):
            return {"state": "ready", "message": "the guest's SSH server answers (ssh vm)"}
        return {"state": "booting", "message": "the guest is booting (its SSH server doesn't answer yet)"}

    # Why it stopped: what the entrypoint wrote to /dev/termination-log,
    # this time or, while it waits to start again, the last.
    stopped = state.get("terminated") or (status.get("lastState") or {}).get("terminated") or {}
    waiting = (state.get("waiting") or {}).get("reason", "")

    # Waiting, and never stopped: on its way to its first start.
    if not stopped:
        return {"state": "pending", "message": f"the VM's sidecar is waiting to start ({waiting or 'not running yet'})"}

    why = (stopped.get("message") or "").strip() or stopped.get("reason") or waiting or "not running"
    return {"state": "stopped", "message": why}


# The line the VM's sidecar logs about its disk at every start, before the
# guest's console (hardcode_vm.DISK_LINE; keep the two alike): whole numbers
# of bytes, ASCII digits and at most 20 of them, so that no line makes a
# number too large to work with; SIZE in whole MiB, as the entrypoint counts
# it. The entrypoint's own lines all start with ENTRYPOINT_LINE; the guest's
# console, which follows in the same log, is the guest's to write.
VM_DISK_LINE = re.compile(
    r"\[vm\] the guest's disk: (\d{1,20}) bytes \([^)]*\), SIZE asks for (\d{1,20}) bytes \([^)]*\)",
    re.ASCII,
)
ENTRYPOINT_LINE = "[vm] "
MIB = 1024 * 1024

# How much of the head of the sidecar's log is read for that line, and how
# many times for one container before the operator stops looking.
VM_LOG_HEAD_BYTES = 64 * 1024
VM_DISK_READS = 5


def vm_disk_from_log(text: str) -> Optional[tuple[int, int]]:
    """
    The guest's disk and what SIZE asked for, in bytes, from the head of the
    VM sidecar's log; None when the line isn't there.

    Only the entrypoint's own lines are read: the first line that is the
    disk line, among those before the first line that isn't the
    entrypoint's (the guest's console has begun), so that nothing the guest
    prints is taken for it. The guest still writes to the same log, and
    once the kubelet has rotated it the head is the guest's alone: what this
    finds is for the status's information, never acted on.
    """
    for line in text.splitlines():
        if not line.startswith(ENTRYPOINT_LINE):
            return None

        found = VM_DISK_LINE.fullmatch(line)
        if found is None:
            continue

        try:
            return int(found.group(1)), int(found.group(2))
        except ValueError:
            return None

    return None


def gibibytes(size: int) -> str:
    """
    *size* bytes as a quantity in GiB, to a tenth, for the status.
    """
    return f"{size / (1024**3):.1f}Gi"


def unschedulable_for_kvm(pod: Optional[dict]) -> bool:
    """
    Whether the scheduler can't place the pod for want of KVM: its
    PodScheduled condition false, naming the device plugin's resource.
    """
    for condition in ((pod or {}).get("status") or {}).get("conditions") or []:
        if condition.get("type") == "PodScheduled" and condition.get("status") == "False":
            return manifests.KVM_RESOURCE in (condition.get("message") or "")

    return False


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def _unb64(text: str) -> str:
    return base64.b64decode(text).decode()


def _status_only(obj: dict) -> bool:
    """
    Whether a watch event is for a change that didn't touch the spec,
    typically our own status write: the generation is the one already observed.
    """
    generation = obj.get("metadata", {}).get("generation")
    observed = (obj.get("status") or {}).get("observedGeneration")

    return generation is not None and generation == observed


def _token_rotated(obj: dict) -> str:
    """
    When a new VS Code token was last asked for, as the profile says
    (``manifests.ANNOTATION_TOKEN_ROTATED``); ``""`` when never.
    """
    annotations = obj.get("metadata", {}).get("annotations") or {}
    return annotations.get(manifests.ANNOTATION_TOKEN_ROTATED, "")


def _token_asked(obj: dict) -> bool:
    """
    Whether a new VS Code token was asked for that VS Code hasn't been
    given: the profile's annotation isn't the one its status records.
    """
    return _token_rotated(obj) != (obj.get("status") or {}).get("tokenRotatedAt", "")


def _without_timestamp(status: dict) -> dict:
    return {key: value for key, value in status.items() if key != "lastReconciled"}


# The status's keys that a profile has only some of the time (weakened, its
# VM, and the VM's disk while it is smaller than asked): a merge patch keeps
# what it doesn't name, so a key left out is written as null, which removes
# it.
OPTIONAL_STATUS = ("weakened", "vm")
OPTIONAL_VM_STATUS = ("disk",)


def _removing_left_out(status: dict) -> dict:
    """
    *status* as a merge patch that also removes the optional keys it leaves
    out (OPTIONAL_STATUS, OPTIONAL_VM_STATUS).
    """
    patch = dict(status)
    for key in OPTIONAL_STATUS:
        patch.setdefault(key, None)

    if isinstance(patch["vm"], dict):
        patch["vm"] = dict(patch["vm"])
        for key in OPTIONAL_VM_STATUS:
            patch["vm"].setdefault(key, None)

    return patch


@dataclass
class _VmDiskSaid:
    """
    What one container of a profile's VM sidecar said of its disk: the
    container (its containerID), the disk and SIZE in bytes (None until
    read, or when it didn't say), how many times its log was read, and
    whether to stop reading it (the line found, the guest ready without it,
    or VM_DISK_READS reads).
    """

    container: str
    said: Optional[tuple[int, int]] = None
    reads: int = 0
    settled: bool = False


@dataclass
class _Waiting:
    """
    A profile's changes that wait to be applied: what they add up to (its
    generation, the token asked for and the allowlist's hash), when that
    last changed (or the restart it waited for ended), and since when a
    restart under way has been waited for.
    """

    fingerprint: str
    since: float
    rollout_since: Optional[float] = None


class Operator:
    """
    Reconciles every Profile in the client's namespace, with the chart's
    profileDefaults (*defaults*); with *declarative*, without the cluster's
    shared list, and saying of each profile the Helm release *release*
    didn't make that it isn't in the deployment's values.
    """

    def __init__(
        self,
        k8s: K8s,
        defaults: Optional[dict] = None,
        openssl: str = "openssl",
        clock: Callable[[], float] = time.monotonic,
        declarative: bool = False,
        release: str = "",
        ssh_keygen: str = "ssh-keygen",
    ):
        self.k8s = k8s
        self.defaults = defaults or {}
        self.openssl = openssl
        self.ssh_keygen = ssh_keygen
        self.clock = clock
        self.declarative = declarative
        self.release = release
        self.stop = threading.Event()

        # What each profile's VM sidecar said of its disk as it started, by
        # profile (vm_disk_said): read from the head of its log a few times at
        # most for each container, which the kubelet may rotate away later.
        self._vm_disks: dict[str, _VmDiskSaid] = {}

        # What keeps every profile from having an access option, as
        # check_crd last found: a CRD that can't keep spec.access. Nothing
        # until it has looked. And the last definite answer the API server
        # gave (None until it has given one), which a check that fails
        # keeps.
        self.crd_problem = ""
        self._crd_answer: Optional[str] = None

        # Until when reconciles wait for that answer (begin_crd_wait; None:
        # they don't), and the profiles whose reconciles wait meanwhile.
        self._crd_deadline: Optional[float] = None
        self._held: set[str] = set()

        self._timers: dict[str, threading.Timer] = {}
        self._lock = threading.Lock()
        self._inflight: set[str] = set()
        self._waiting: dict[str, _Waiting] = {}

        # Each profile's spec as it was last reconciled, to tell a change of
        # its suspension alone; not known after the operator restarts.
        self._reconciled: dict[str, dict] = {}

    # -- lifecycle -------------------------------------------------------------

    def start(self, resync_seconds: float = 60) -> None:
        """
        Watch the Profiles in a background thread, and reconcile all of them
        every *resync_seconds*. The resync is also how pods becoming ready
        reach a profile's status.
        """
        namespace = self.k8s.namespace
        log.info("watching profiles in %s", namespace)

        # Before the first reconcile: a profile's Ingresses must never be
        # made with an access option the CRD has quietly dropped. The CRD
        # is asked about in the background, and reconciles wait for the
        # answer meanwhile.
        self.begin_crd_wait()

        watch = threading.Thread(
            target=self.k8s.watch,
            args=(profiles_path(namespace), self._on_event, self.stop),
            daemon=True,
            name="profile-watch",
        )
        resync = threading.Thread(
            target=self._resync_loop,
            args=(resync_seconds,),
            daemon=True,
            name="profile-resync",
        )
        watch.start()
        resync.start()

        if self.crd_unknown:
            threading.Thread(target=self._crd_check_loop, daemon=True, name="crd-check").start()

    def begin_crd_wait(self) -> None:
        """
        Make reconciles wait for an answer about the CRD (``check_crd``),
        for ``CRD_HOLD_SECONDS`` at most from now, while the chart has
        access options; until a check has been made, every profile is
        closed (``CRD_NOT_CHECKED_YET``). Nothing waits without options.
        """
        if not self.crd_unknown:
            return

        self.crd_problem = CRD_NOT_CHECKED_YET
        self._crd_deadline = self.clock() + CRD_HOLD_SECONDS

    def _crd_check_loop(self) -> None:
        """
        Ask about the CRD (``crd_check_step``) at once, then after each of
        ``CRD_CHECK_WAITS`` and every ``CRD_RETRY_SECONDS`` after them,
        until an answer lands. Whatever a step raises is logged, and the
        asks carry on.
        """
        waits = iter(CRD_CHECK_WAITS)

        while not self.stop.is_set():
            try:
                answered = self.crd_check_step()
            except Exception as error:  # noqa: BLE001 - one failed ask mustn't end the asking
                log.error("checking the Profile CRD: %s", error)
                answered = False

            if answered or self.stop.wait(next(waits, CRD_RETRY_SECONDS)):
                return

    def crd_check_step(self) -> bool:
        """
        One ask about the CRD while there is no answer (``check_crd``), and
        whether it got one. With one, the reconciles that waited go ahead
        (``release_held``), and every profile is queued, so that what the
        answer gives back comes back at once. Without one, once
        ``CRD_HOLD_SECONDS`` are up, they go ahead too, closed.
        """
        self.check_crd()

        if not self.crd_unknown:
            self.release_held()
            self.enqueue_all()
            return True

        if not self.holding():
            self.release_held()

        return False

    def holding(self) -> bool:
        """
        Whether reconciles wait for an answer about the CRD: the chart has
        access options, there has been no answer since the operator
        started, and ``CRD_HOLD_SECONDS`` aren't up (``begin_crd_wait``).
        """
        return self._crd_deadline is not None and self.crd_unknown and self.clock() < self._crd_deadline

    def release_held(self) -> None:
        """
        Queue the profiles whose reconciles waited for an answer about the
        CRD.
        """
        with self._lock:
            held = sorted(self._held)
            self._held.clear()

        for name in held:
            self.enqueue(name)

    def _resync_loop(self, interval: float) -> None:
        while not self.stop.wait(interval):
            try:
                self.resync_all()
            except Exception as error:  # noqa: BLE001 - one failed pass mustn't end the loop
                log.error("resync: %s", error)

    def resync_all(self) -> None:
        """
        Check the cluster's Profile CRD again (``check_crd``), so that one
        applied since clears what it found, then queue every Profile for a
        reconcile.
        """
        self.check_crd()
        self.enqueue_all()

    def enqueue_all(self) -> None:
        """
        Queue every Profile for a reconcile.
        """
        for profile in self.k8s.list(profiles_path(self.k8s.namespace)):
            self.enqueue(profile["metadata"]["name"])

    @property
    def crd_unknown(self) -> bool:
        """
        Whether the chart has access options and the operator has had no
        definite answer about its CRD since it started (``check_crd``), so
        that every profile is without Ingresses.
        """
        return bool(manifests.access_options(self.defaults)) and self._crd_answer is None

    def check_crd(self) -> str:
        """
        Whether the cluster's Profile CRD keeps a profile's access option
        (``spec.access``), while the chart has access options: what keeps
        every profile from having one (``crd_problem``), ``""`` when
        nothing does. Helm installs a chart's CRDs on the first install
        only, and an older CRD lets the API server drop ``spec.access`` as a
        profile is written, so that the profile would quietly get the
        default option, maybe a wider one.

        It asks the API server to create a Profile with an access option in
        a dry run (``dryRun=All``, with the create permission the operator
        has already): the answer is the Profile as it would be stored, after
        the schema's pruning, and nothing is stored. Without access options,
        nothing is asked, and nothing is kept from any profile.

        A check that fails (a timeout, an API server restarting, an
        admission webhook that refuses dry runs) is logged, and the last
        definite answer stands: a hiccup during a resync mustn't take every
        profile's Ingresses away, nor give them back. Only while there has
        been no definite answer since the operator started does a failed
        check fail every profile closed, saying it couldn't be checked, and
        it is asked again soon (``_crd_check_loop``) rather than at the
        next resync.
        """
        if not manifests.access_options(self.defaults):
            problem = ""
        else:
            problem = self._crd_problem_now()

        if problem != self.crd_problem:
            log.warning("profiles' access options: %s", problem or "the Profile CRD keeps spec.access again")

        self.crd_problem = problem
        return problem

    def _crd_problem_now(self) -> str:
        """
        What ``check_crd`` finds now: the API server's answer to its dry run
        (``_crd_answer_now``), or, when it can't be asked, the last definite
        answer, or with none yet a problem saying it couldn't be checked.
        """
        try:
            self._crd_answer = self._crd_answer_now()
        except (ApiError, OSError, http.client.HTTPException, ValueError) as error:
            log.warning("the Profile CRD couldn't be checked for spec.access: %s", error)

            if self._crd_answer is None:
                return (
                    f"the cluster's Profile CRD couldn't be checked for spec.access ({error}): "
                    "no profile gets an Ingress until it can be"
                )

        return self._crd_answer

    def _crd_answer_now(self) -> str:
        """
        The dry run ``check_crd`` makes, and what the API server's answer
        says: ``""`` when it kept the Profile's access option, and
        ``manifests.CRD_WITHOUT_ACCESS`` when it dropped it. ``ApiError``,
        ``OSError`` or ``http.client.HTTPException`` when it couldn't be
        asked, and ``ValueError`` when it answered with something that isn't
        a Profile (a body that isn't JSON, or isn't an object): neither is an
        answer.
        """
        namespace = self.k8s.namespace
        probe = {
            "apiVersion": manifests.API_VERSION,
            "kind": "Profile",
            "metadata": {"generateName": CRD_CHECK_NAME, "namespace": namespace},
            "spec": {"access": CRD_CHECK_OPTION},
        }

        made = self.k8s.create(profiles_path(namespace), probe, dry_run=True, timeout=CRD_CHECK_TIMEOUT)
        if not isinstance(made, dict):
            raise ValueError(f"the API server's answer isn't a Profile: {str(made)[:120]}")

        # Any object is an answer: one without spec.access (or without a
        # spec left at all) is the CRD's pruning, never a reason to keep a
        # better answer from before.
        spec = made.get("spec")
        kept = isinstance(spec, dict) and spec.get("access") == CRD_CHECK_OPTION

        return "" if kept else manifests.CRD_WITHOUT_ACCESS

    def _on_event(self, kind: str, obj: dict) -> None:
        name = obj.get("metadata", {}).get("name")
        if not name:
            return

        if kind == "DELETED":
            log.info("profile %s: deleted (garbage collection removes its resources)", name)
            self.forget(name)
            return

        # Our own status write echoing back; but not a new token asked for,
        # which is the profile's annotation, not its spec.
        if kind == "MODIFIED" and _status_only(obj) and not _token_asked(obj):
            return

        self.enqueue(name)

    def enqueue(self, name: str, delay: float = 0.3) -> None:
        """
        Reconcile *name* shortly. Events arriving within *delay* of each other
        coalesce into one reconcile.
        """
        with self._lock:
            timer = self._timers.pop(name, None)
            if timer:
                timer.cancel()

            timer = threading.Timer(delay, self.reconcile_by_name, args=(name,))
            timer.daemon = True
            self._timers[name] = timer
            timer.start()

    def reconcile_by_name(self, name: str) -> None:
        """
        Reconcile one Profile, one thread at a time, and record a failure in
        its status. While the operator waits for an answer about its CRD
        (``holding``), the profile waits too: nothing is applied or pruned,
        and it is queued again once there is one, or the wait is up.
        """
        with self._lock:
            # Decided under the lock that release_held takes, so that a
            # profile held as the answer lands is released with the others.
            if self.holding():
                self._held.add(name)
                return

            busy = name in self._inflight
            if not busy:
                self._inflight.add(name)

        if busy:
            # Another thread is on it. Look again once that one is done (from
            # outside the lock, since enqueue takes it too).
            self.enqueue(name, 2)
            return

        profile = None
        try:
            profile = self.k8s.get(f"{profiles_path(self.k8s.namespace)}/{name}")
            if profile and not profile["metadata"].get("deletionTimestamp"):
                hold = self.change_hold(profile)
                if hold:
                    self.enqueue(name, hold)
                else:
                    self.reconcile(profile)
            else:
                # Gone, or going: the watch's DELETED may have been missed.
                self.forget(name)

        except Exception as error:  # noqa: BLE001 - the failure is reported on the object
            log.error("profile %s: %s", name, error)
            self._report_failure(name, profile, error)

        finally:
            with self._lock:
                self._inflight.discard(name)

    def _report_failure(self, name: str, profile: Optional[dict], error: Exception) -> None:
        """
        Put a failed reconcile into the profile's status.

        The status carries the observed generation and is only written when
        it changed, so the error doesn't become an event that triggers itself
        again; the resync retries it.
        """
        previous = (profile or {}).get("status") or {}
        status = {
            **_without_timestamp(previous),
            "phase": "Error",
            "message": str(error),
            "observedGeneration": (profile or {}).get("metadata", {}).get("generation"),
        }

        try:
            self.set_status(name, status, previous=previous)
        except Exception:  # noqa: BLE001 - nothing more to do; the next resync tries again
            pass

    # -- gathering changes ---------------------------------------------------------

    def change_hold(self, profile: dict) -> float:
        """
        How many seconds to hold off reconciling *profile*, so that its pods
        are restarted once for a burst of changes; 0 to go ahead. Its status
        says what it waits for meanwhile.

        A change is anything the profile asks for that it hasn't been
        given: its spec edited (a generation not reconciled yet), a new VS
        Code token asked for (``manifests.ANNOTATION_TOKEN_ROTATED``), or a
        proxy allowlist other than its proxy's (after an update of HardCode,
        the entries it provides). It waits until those have gone
        ``QUIET_SECONDS`` without a change, and while the restart for the
        last allowlist is under way, then as long again. Not for a new
        profile, which has nothing running yet, nor for suspending or
        resuming one, which are a stop and a start. The whole reconcile
        waits: what the profile asks for is applied at once.
        """
        name = profile["metadata"]["name"]
        namespace = profile["metadata"]["namespace"]
        names = manifests.Names(name)
        spec = manifests.effective_spec(profile, self.inherited(namespace))

        wanted = spec["proxyAllowlist"]
        current = self.k8s.get(f"/api/v1/namespaces/{namespace}/configmaps/{names.allowlist}")
        given = ((current or {}).get("data") or {}).get("allowlist.txt")

        generation = profile["metadata"].get("generation")
        edited = generation != (profile.get("status") or {}).get("observedGeneration")
        token = _token_asked(profile)
        policy = given is not None and given != wanted

        held = given is not None and (edited or token or policy)
        if held and not token and not policy and self._suspension_only(name, spec):
            held = False

        if not held:
            self._waiting.pop(name, None)
            return 0

        # The wait starts again whenever what the profile asks for changes.
        now = self.clock()
        fingerprint = f"{generation}/{_token_rotated(profile)}/{allowlist_hash(wanted)}"
        waiting = self._waiting.get(name)
        if waiting is None or waiting.fingerprint != fingerprint:
            waiting = _Waiting(fingerprint, now)
            self._waiting[name] = waiting

        # A restart for the last allowlist, still under way: the wait starts
        # again once it is over, or has been waited for long enough.
        if policy and self._restarting(profile, allowlist_hash(given)):
            if waiting.rollout_since is None:
                waiting.rollout_since = now

            if now - waiting.rollout_since < ROLLOUT_WAIT_SECONDS:
                waiting.since = now
                self._say_waiting(profile, "changes wait for the proxy's restart to finish")
                return ROLLOUT_POLL_SECONDS
        else:
            waiting.rollout_since = None

        remaining = QUIET_SECONDS - (now - waiting.since)
        if remaining > 0:
            self._say_waiting(profile, "changes apply a few seconds after the last one")
            return remaining

        return 0

    def _suspension_only(self, name: str, spec: dict) -> bool:
        """
        Whether *spec* differs from the one last reconciled for the profile
        in whether it is suspended alone; not when that isn't known.
        """
        before = self._reconciled.get(name)
        if before is None:
            return False

        return {**before, "suspended": None} == {**spec, "suspended": None}

    def _restarting(self, profile: dict, given_hash: str) -> bool:
        """
        Whether the profile's proxy or DNS server is being restarted with
        the policy it was last given (*given_hash*): one of their pods is on
        another policy, on its way out, or not ready yet.
        """
        namespace = profile["metadata"]["namespace"]
        selector = f"{manifests.LABEL_PROFILE}={profile['metadata']['name']}"
        pods = self.k8s.list(f"/api/v1/namespaces/{namespace}/pods", {"labelSelector": selector})

        for pod in pods:
            labels = pod["metadata"].get("labels") or {}
            if labels.get(manifests.LABEL_COMPONENT) not in POLICY_COMPONENTS:
                continue

            annotations = pod["metadata"].get("annotations") or {}
            ready = any(
                condition.get("type") == "Ready" and condition.get("status") == "True"
                for condition in pod.get("status", {}).get("conditions", [])
            )
            if annotations.get(manifests.ANNOTATION_ALLOWLIST_HASH) != given_hash:
                return True
            if pod["metadata"].get("deletionTimestamp") or not ready:
                return True

        return False

    def _say_waiting(self, profile: dict, message: str) -> None:
        """
        Put what a held profile waits for in its status: Pending, as its
        policy isn't what its spec says yet. The generation observed stays
        the last one reconciled.
        """
        previous = profile.get("status") or {}
        status = {**_without_timestamp(previous), "phase": "Pending", "message": message}
        self.set_status(profile["metadata"]["name"], status, previous=previous)

    # -- reconcile -------------------------------------------------------------

    def ensure_secret(self, profile: dict, name: str, make_data: Callable[[], dict]) -> dict:
        """
        The profile's Secret called *name*, created from ``make_data()`` when
        it doesn't exist. An existing Secret is never regenerated.
        """
        namespace = profile["metadata"]["namespace"]

        existing = self.k8s.get(f"/api/v1/namespaces/{namespace}/secrets/{name}")
        if existing:
            return existing

        data = make_data()
        secret = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {
                "name": name,
                "namespace": namespace,
                "labels": manifests.labels(profile, "secret"),
                "ownerReferences": [manifests.owner_reference(profile)],
            },
            "data": {key: _b64(value) for key, value in data.items()},
        }

        return self.k8s.create(f"/api/v1/namespaces/{namespace}/secrets", secret)

    def _proxy_ca(self, profile: dict, names: manifests.Names) -> str:
        """
        The profile's proxy CA certificate, made the first time.
        """

        def new_ca() -> dict:
            cert, key = generate_ca(profile["metadata"]["name"], self.openssl)
            return {"ca.pem": cert, "ca.key": key}

        secret = self.ensure_secret(profile, names.proxy_ca, new_ca)
        return _unb64(secret["data"]["ca.pem"])

    def _vscode_token(self, profile: dict, names: manifests.Names, spec: dict) -> str:
        """
        The VS Code connection token: the one the spec fixes, or a random one
        made the first time.
        """
        fixed = spec["vscodeToken"]

        secret = self.ensure_secret(profile, names.token, lambda: {"token": fixed or secrets.token_urlsafe(24)})
        token = _unb64(secret["data"].get("token", ""))

        # A token set in the spec after the Secret was made replaces it.
        if fixed and token != fixed:
            path = f"/api/v1/namespaces/{profile['metadata']['namespace']}/secrets/{names.token}"
            self.k8s.merge_patch(path, {"data": {"token": _b64(fixed)}})
            token = fixed

        return token

    def _vm_key(self, profile: dict, names: manifests.Names) -> None:
        """
        The profile's VM key pair, made the first time its VM is on and
        never again: the guest's authorized_keys holds its public half.
        """

        def new_key() -> dict:
            private, public = generate_ssh_key(f"hardcode-vm-{profile['metadata']['name']}", self.ssh_keygen)
            return {"id_ed25519": private, "id_ed25519.pub": public}

        self.ensure_secret(profile, names.vm_key, new_key)

    def vm_disk(self, profile: dict, spec: dict) -> list[str]:
        """
        The VM's disk: its PVC made when there is none, grown when the size
        asks for more (where its StorageClass allows), never shrunk; what
        couldn't be done is said, as notes for the status.
        """
        wanted = manifests.vm_disk_claim(profile, spec)
        namespace = profile["metadata"]["namespace"]
        collection = f"/api/v1/namespaces/{namespace}/persistentvolumeclaims"
        path = f"{collection}/{wanted['metadata']['name']}"

        current = self.k8s.get(path)
        if not current:
            self.k8s.create(collection, wanted)
            log.info("profile %s: made the VM's disk %s", profile["metadata"]["name"], wanted["metadata"]["name"])
            return []

        notes = []
        size = wanted["spec"]["resources"]["requests"]["storage"]
        has = (current.get("spec") or {}).get("resources", {}).get("requests", {}).get("storage", "")

        storage_class = wanted["spec"].get("storageClassName")
        if storage_class and storage_class != (current.get("spec") or {}).get("storageClassName"):
            notes.append(f"the VM's disk keeps its StorageClass: a volume's can't change to {storage_class}")

        if not has or manifests.quantity_bytes(has) == manifests.quantity_bytes(size):
            return notes

        if manifests.quantity_bytes(size) < manifests.quantity_bytes(has):
            notes.append(f"the VM's disk volume stays at {has}: a volume can't shrink to {size}")
            return notes

        try:
            self.k8s.merge_patch(path, {"spec": {"resources": {"requests": {"storage": size}}}})
            log.info("profile %s: the VM's disk volume %s -> %s", profile["metadata"]["name"], has, size)
        except ApiError as error:
            notes.append(f"the VM's disk volume stays at {has} (its StorageClass may not allow growing it): {error}")

        return notes

    def reconcile(self, profile: dict) -> dict:
        """
        Bring one profile's resources in line with its spec, and return the
        status written for it.
        """
        name = profile["metadata"]["name"]
        namespace = profile["metadata"]["namespace"]
        names = manifests.Names(name)

        # What every profile has, the cluster's shared list included, as it
        # is now: a change of the list reaches every profile this way.
        listed = self.shared_list(namespace)
        defaults = manifests.with_crd_problem(shared.with_shared(self.defaults, listed), self.crd_problem)

        spec = manifests.effective_spec(profile, defaults)
        self._reconciled[name] = spec

        # A profile that can't have its access option has no Ingress at all
        # (manifests.access_option). Those it has go first, before anything
        # else in this pass can fail and leave them serving the people the
        # option no longer lets in.
        if spec["accessProblem"]:
            self.prune(profile, [], kinds=("Ingress",))

        # What the status says besides the pods: notes, and errors, which
        # are what the profile asked for that couldn't be made (and put it
        # in Error, though the rest of it runs).
        notes: list[str] = []
        errors: list[str] = []
        if listed.problem:
            notes.append(listed.problem)

        # Where the deployment defines the profiles, one it didn't make
        # still runs (made before the switch, or with kubectl): said, so
        # that someone moves it into the chart's values or deletes it.
        if self.declarative and not manifests.in_release(profile, self.release):
            notes.append(manifests.NOT_IN_DEPLOYMENT)

        # The lines of the chart's shared list no profile is given: the
        # chart can't check them, so every profile's status says so.
        notes += manifests.chart_allowlist_problems(self.defaults)

        ca_cert = self._proxy_ca(profile, names)
        token = self._vscode_token(profile, names, spec)

        # The VM: its key and its disk before its pod, which mounts them; or
        # why it has none. A device the profile asks for and can't have the
        # same.
        if spec["vm"]["kvm"]:
            self._vm_key(profile, names)
            notes += self.vm_disk(profile, spec)
        elif spec["vm"]["problem"]:
            errors.append(f"VM not started: {spec['vm']['problem']}")

        if spec["devicesProblem"]:
            errors.append(f"device {', '.join(spec['devices'])} not given: {spec['devicesProblem']}")

        # The DNS Service's address goes into the VS Code container's dnsConfig, so it is
        # looked up first. An existing StatefulSet's claim templates are kept
        # as they are, since they can't change.
        dns_path = f"/api/v1/namespaces/{namespace}/services/{names.dns}"
        dns_service = self.k8s.get(dns_path)
        statefulset = self.k8s.get(f"/apis/apps/v1/namespaces/{namespace}/statefulsets/{names.vscode}")

        self._log_allowlist_changes(name, namespace, names, spec["proxyAllowlist"])

        # The hosts somebody else has: the namespace's Ingresses are read
        # only when the profile has a host to check against them.
        ingresses = self.ingresses_to_check(namespace, spec)

        ctx = {
            "dnsClusterIP": dns_service["spec"].get("clusterIP") if dns_service else None,
            "caCert": ca_cert,
            "allowlistHash": allowlist_hash(spec["proxyAllowlist"]),
            "tokenHash": allowlist_hash(token),
            "existingClaims": (statefulset or {}).get("spec", {}).get("volumeClaimTemplates"),
            "takenHosts": self.taken_hosts(profile, spec, defaults, ingresses),
            "vscodeHostTaken": manifests.vscode_host_taken(profile, defaults, ingresses),
        }
        objects = manifests.render(profile, defaults, ctx)

        # The first time, create the DNS Service on its own to learn the
        # address Kubernetes gives it, then render again with that address.
        if not ctx["dnsClusterIP"]:
            service = next(obj for obj in objects if obj["kind"] == "Service" and obj["metadata"]["name"] == names.dns)
            self.k8s.apply(dns_path, service)
            ctx["dnsClusterIP"] = self.k8s.get(dns_path)["spec"]["clusterIP"]
            objects = manifests.render(profile, defaults, ctx)

        for obj in objects:
            if obj["kind"] != "Ingress":
                self.k8s.apply(manifests.path_for(obj), obj)

        # The Ingresses last, and each on its own: the API may refuse one for
        # reasons of its own (a host name it doesn't like), and that mustn't
        # stop the policies and pods above, or the other Ingresses, from
        # being applied.
        for obj in objects:
            if obj["kind"] != "Ingress":
                continue

            try:
                self.k8s.apply(manifests.path_for(obj), obj)
            except ApiError as error:
                forward = obj["metadata"]["labels"].get(manifests.LABEL_FORWARD)
                if forward:
                    errors.append(f"forward {forward} not served: its Ingress was refused: {error}")
                else:
                    errors.append(f"Ingress not applied: {error}")

        self.prune(profile, objects)
        notes += self.resize_claims(profile, names, spec)

        # With the chart's host template, the profile's own host is ignored
        # (a note), or its name makes no host at all, or one another Ingress
        # serves, and it has no Ingress (an error): its status says so.
        if spec["vscodeHostNote"] and spec["vscodeHost"]:
            notes.append(spec["vscodeHostNote"])
        elif spec["vscodeHostNote"]:
            errors.append(spec["vscodeHostNote"])

        if ctx["vscodeHostTaken"]:
            errors.append(
                f"Ingress not applied: its VS Code host {spec['vscodeHost']} is already {ctx['vscodeHostTaken']} "
                "(the chart's vscodeHostTemplate makes it of the profile's name)"
            )

        # An access option it can't have leaves it without any Ingress,
        # VS Code's and the forwards', said once for all of them.
        if spec["accessProblem"]:
            errors.append(f"Ingresses not applied: {spec['accessProblem']}")

        forward_notes, forward_errors = self.forward_report(spec, ctx["takenHosts"])
        notes += forward_notes
        errors += forward_errors

        status = self.observe(profile, names, ctx, notes, errors)
        self.set_status(name, status, previous=profile.get("status"))

        return status

    def shared_list(self, namespace: str) -> shared.Shared:
        """
        The cluster's shared list in *namespace*, as it is now; an empty
        one in declarative mode, whatever the ConfigMap holds.
        """
        if self.declarative:
            return shared.Shared()

        return shared.read(self.k8s, namespace)

    def inherited(self, namespace: str) -> dict:
        """
        What every profile in *namespace* inherits: the chart's
        profileDefaults, with the cluster's shared list as it is now
        (``shared.with_shared``, ``shared_list``), and what keeps every
        profile from having an access option (``crd_problem``).
        """
        inherited = shared.with_shared(self.defaults, self.shared_list(namespace))

        return manifests.with_crd_problem(inherited, self.crd_problem)

    def ingresses_to_check(self, namespace: str, spec: dict) -> list[dict]:
        """
        The namespace's Ingresses, when the profile (its effective *spec*)
        has a host to check against them: a VS Code host the chart's
        vscodeHostTemplate makes, or a forward's. None otherwise, without a
        look.
        """
        templated = bool(self.defaults.get("vscodeHostTemplate") and spec["vscodeHost"])
        if not templated and not any(forward["host"] for forward in spec["forwards"]):
            return []

        return self.k8s.list(manifests.collection_path(namespace, manifests.OPTIONAL_KINDS["Ingress"], "Ingress"))

    def taken_hosts(self, profile: dict, spec: dict, defaults: dict, ingresses: list[dict]) -> dict[str, str]:
        """
        The hosts the profile's forwards can't have (``manifests.taken_hosts``),
        from the namespace's profiles as they are now and its *ingresses*,
        and what every profile inherits (*defaults*, which gives the other
        profiles the shared forwards too); nothing is looked up for a
        profile with no forward to serve.
        """
        if not any(forward["host"] for forward in spec["forwards"]):
            return {}

        profiles = self.k8s.list(profiles_path(profile["metadata"]["namespace"]))

        return manifests.taken_hosts(profile, profiles, defaults, ingresses)

    def forward_report(self, spec: dict, taken: dict[str, str]) -> tuple[list[str], list[str]]:
        """
        What the profile's status says of its forwards: notes, and errors.

        While the cluster serves none (no forwardHostTemplate), a note names
        the profile's. Otherwise, each forward that can't be served is an
        error that says why: its name, its port, a host that isn't one, or
        one somebody else has (*taken*). It has no Ingress, and the rest of
        the profile runs. One the profile switched off is neither, and one
        its access option keeps from being served is said once, for all of
        them, with the VS Code Ingress (``reconcile``).
        """
        forwards = [forward for forward in spec["forwards"] if forward["enabled"]]
        if not forwards:
            return [], []

        if not self.defaults.get("forwardHostTemplate"):
            words = "forward" if len(forwards) == 1 else "forwards"
            listed = ", ".join(str(forward["name"]) for forward in forwards)
            return [f"{words} {listed} not served: {manifests.FORWARDS_OFF}"], []

        errors = [
            f"forward {forward['name']} not served: {forward['problem']}"
            for forward in manifests.forward_states(forwards, taken)
            if forward["problem"] and forward["problem"] != spec["accessProblem"]
        ]

        return [], errors

    def _log_allowlist_changes(self, name: str, namespace: str, names: manifests.Names, proxy_allowlist: str) -> None:
        """
        Log what the allowlist about to be applied changes, one line per
        entry: an edit, or, after an update of HardCode, the entries it
        provides that are new or gone. Nothing the first time.
        """
        current = self.k8s.get(f"/api/v1/namespaces/{namespace}/configmaps/{names.allowlist}")
        before = ((current or {}).get("data") or {}).get("allowlist.txt")
        if not before or before == proxy_allowlist:
            return

        for change in allowlist.changes(before, proxy_allowlist):
            log.info("profile %s: allowlist %s", name, change)

    def prune(self, profile: dict, desired: list[dict], kinds: Optional[tuple[str, ...]] = None) -> None:
        """
        Remove the optional objects this profile owns but no longer wants: an
        Ingress after its host name was cleared, a forward's Ingress after
        the forward went, the forwards' Service after the last of them,
        policies after they were switched off. Of the kinds *kinds* (every
        optional kind when ``None``).
        """
        name = profile["metadata"]["name"]
        namespace = profile["metadata"]["namespace"]
        uid = profile["metadata"].get("uid")
        wanted = {(obj["kind"], obj["metadata"]["name"]) for obj in desired}

        for kind, api_version in manifests.OPTIONAL_KINDS.items():
            if kinds is not None and kind not in kinds:
                continue

            collection = manifests.collection_path(namespace, api_version, kind)
            found = self.k8s.list(collection, {"labelSelector": f"{manifests.LABEL_PROFILE}={name}"})

            for obj in found:
                references = obj["metadata"].get("ownerReferences") or []
                owned = any(reference.get("uid") == uid for reference in references)

                if owned and (kind, obj["metadata"]["name"]) not in wanted:
                    log.info("profile %s: removing %s %s", name, kind, obj["metadata"]["name"])
                    stub = {"apiVersion": api_version, "kind": kind, "metadata": obj["metadata"]}
                    self.k8s.delete(manifests.path_for(stub))

    def resize_claims(self, profile: dict, names: manifests.Names, spec: dict) -> list[str]:
        """
        Grow existing volumes to the sizes the spec asks for, where the
        StorageClass allows expansion. A smaller size is reported, not
        applied: volumes can't shrink.
        """
        namespace = profile["metadata"]["namespace"]
        notes = []
        sizes = (
            ("home", spec["home"]["size"]),
            ("shared", spec["shared"]["size"]),
            ("docker-data", spec["docker"]["size"]),
        )

        for claim, size in sizes:
            path = f"/api/v1/namespaces/{namespace}/persistentvolumeclaims/{names.pvc(claim)}"
            pvc = self.k8s.get(path)
            if not pvc:
                continue

            current = pvc.get("spec", {}).get("resources", {}).get("requests", {}).get("storage", "")
            if not current or manifests.quantity_bytes(current) == manifests.quantity_bytes(size):
                continue

            if manifests.quantity_bytes(size) < manifests.quantity_bytes(current):
                notes.append(f"{claim} volume stays at {current}: volumes can't shrink to {size}")
                continue

            try:
                self.k8s.merge_patch(path, {"spec": {"resources": {"requests": {"storage": size}}}})
                log.info("profile %s: %s volume %s -> %s", profile["metadata"]["name"], claim, current, size)
            except ApiError as error:
                notes.append(f"{claim} volume stays at {current}: {error}")

        return notes

    def observe(
        self,
        profile: dict,
        names: manifests.Names,
        ctx: dict,
        notes: Optional[list[str]] = None,
        errors: Optional[list[str]] = None,
    ) -> dict:
        """
        The profile's status, from its pods: Ready, Pending (and on what),
        Suspended, or Error when something it asked for couldn't be applied
        (*errors*). Its message ends with the *notes* and the *errors*.
        """
        namespace = profile["metadata"]["namespace"]
        selector = f"{manifests.LABEL_PROFILE}={profile['metadata']['name']}"
        pods = self.k8s.list(f"/api/v1/namespaces/{namespace}/pods", {"labelSelector": selector})

        wanted_hashes = {
            "squid": ctx["allowlistHash"],
            "coredns": ctx["allowlistHash"],
            "vscode": ctx.get("tokenHash", ""),
        }

        def component_of(pod: dict) -> str:
            return pod["metadata"].get("labels", {}).get(manifests.LABEL_COMPONENT, "")

        def pods_of(component: str) -> list[dict]:
            return [pod for pod in pods if component_of(pod) == component]

        def is_ready(pod: dict) -> bool:
            # A VS Code pod with a VM is ready for the profile when all but
            # its VM's sidecar are: a booting guest isn't VS Code offline,
            # and the VM's state is said on its own.
            statuses = pod.get("status", {}).get("containerStatuses", [])
            if any(status.get("name") == "vm" for status in statuses):
                return all(status.get("ready") for status in statuses if status.get("name") != "vm")

            for condition in pod.get("status", {}).get("conditions", []):
                if condition.get("type") == "Ready":
                    return condition.get("status") == "True"
            return False

        def is_current(pod: dict, component: str) -> bool:
            # Running this reconcile's policy (or token), and not on its way out.
            annotations = pod["metadata"].get("annotations") or {}
            on_this_policy = annotations.get(HASH_ANNOTATIONS[component]) == wanted_hashes[component]
            return on_this_policy and not pod["metadata"].get("deletionTimestamp")

        def ready(component: str) -> bool:
            return any(is_ready(pod) and is_current(pod, component) for pod in pods_of(component))

        spec = manifests.effective_spec(profile, self.defaults)

        if spec["suspended"]:
            phase, message = "Suspended", "vscode scaled to 0"

        elif all(ready(component) for component in ("vscode", "squid", "coredns")):
            phase, message = "Ready", ""

        else:
            phase = "Pending"
            waiting = [component for component in ("vscode", "squid", "coredns") if not ready(component)]
            message = f"waiting for {', '.join(waiting)}"

            # Why the VS Code container is waiting, as Kubernetes puts it
            # (ImagePullBackOff and the like).
            vscode = next(iter(pods_of("vscode")), None)
            statuses = (vscode or {}).get("status", {}).get("containerStatuses", [])
            reasons = [
                status["state"]["waiting"]["reason"]
                for status in statuses
                if status.get("state", {}).get("waiting", {}).get("reason")
            ]
            if reasons:
                message += f" ({', '.join(reasons)})"

            # A pod the scheduler can't place for want of KVM, in words
            # rather than an event: none of the nodes offers it now.
            if unschedulable_for_kvm(vscode):
                message += f" (no node offers KVM: no node's device plugin advertises {manifests.KVM_RESOURCE} free)"

            # A pod that is ready but on the old policy doesn't count, and says so.
            stale = [
                component
                for component in waiting
                if any(is_ready(pod) and not is_current(pod, component) for pod in pods_of(component))
            ]
            if stale:
                message += f"; {', '.join(stale)} still on the previous policy"

        # The VM's own state, while it has a sidecar: booting, ready or
        # stopped (and why), apart from the profile's phase; and its disk,
        # when the volume had no room for all of it.
        vm = None
        if spec["vm"]["kvm"] and not spec["suspended"]:
            pod = next(iter(pods_of("vscode")), None)
            vm = vm_state(pod)
            if vm["state"] != "ready":
                message = "; ".join(part for part in (message, f"VM {vm['state']}: {vm['message']}") if part)

            # What the sidecar said, only for the SIZE the spec asks now (as
            # the entrypoint counts it, in whole MiB): a line for another is
            # an older start's, or not the entrypoint's.
            disk = self.vm_disk_said(profile["metadata"]["name"], pod, vm["state"])
            asked = int(manifests.quantity_bytes(spec["vm"]["size"])) // MIB * MIB
            if disk is not None and disk[1] == asked and disk[0] < asked:
                vm["disk"] = {"size": gibibytes(disk[0]), "asked": gibibytes(disk[1])}
                short = (
                    f"the VM's disk is {vm['disk']['size']}, not the {vm['disk']['asked']} asked: "
                    "its volume has no more room for it"
                )
                message = "; ".join(part for part in (message, short) if part)

        said = (notes or []) + (errors or [])
        if said:
            message = "; ".join(([message] if message else []) + said)
        if errors:
            phase = "Error"

        extra = {}
        if spec["weakened"]:
            extra["weakened"] = spec["weakened"]
        if vm is not None:
            extra["vm"] = vm

        return {
            "observedGeneration": profile["metadata"].get("generation"),
            "phase": phase,
            "message": message,
            "dnsClusterIP": ctx["dnsClusterIP"],
            "proxyURL": f"http://{names.squid}.{namespace}.svc.cluster.local:3128",
            "vscodeService": names.vscode,
            "tokenSecret": names.token,
            # The new token last asked for, which VS Code was given with
            # this reconcile.
            "tokenRotatedAt": _token_rotated(profile),
            **extra,
        }

    def vm_disk_said(self, name: str, pod: Optional[dict], state: str) -> Optional[tuple[int, int]]:
        """
        What the profile *name*'s running VM sidecar said of its disk as it
        started (``vm_disk_from_log``): the disk and SIZE, in bytes, or None
        when it hasn't said, or isn't running. Read from the head of its log
        on each pass until the line is there, the guest is ready, or it has
        been read VM_DISK_READS times; then not again for that container. A
        log that can't be read counts as one without the line.
        """
        statuses = ((pod or {}).get("status") or {}).get("containerStatuses") or []
        status = next((item for item in statuses if item.get("name") == "vm"), {})
        container = status.get("containerID") or ""
        if state not in ("booting", "ready") or not container:
            return None

        known = self._vm_disks.get(name)
        if known is None or known.container != container:
            known = _VmDiskSaid(container)
            self._vm_disks[name] = known

        if not known.settled:
            known.reads += 1
            try:
                head = self.k8s.logs(pod["metadata"]["name"], "vm", limit_bytes=VM_LOG_HEAD_BYTES)
            except (ApiError, OSError, http.client.HTTPException) as error:
                log.warning("profile %s: the VM sidecar's log can't be read: %s", name, error)
                head = ""

            known.said = vm_disk_from_log(head)
            known.settled = known.said is not None or state == "ready" or known.reads >= VM_DISK_READS

        return known.said

    def forget(self, name: str) -> None:
        """
        Drop what the operator keeps about the profile *name* between passes,
        once it has gone: the spec it last reconciled, the changes it waited
        on, and what its VM's sidecar said of its disk.
        """
        with self._lock:
            self._reconciled.pop(name, None)
            self._waiting.pop(name, None)
            self._vm_disks.pop(name, None)

    def set_status(self, name: str, status: dict, previous: Optional[dict] = None) -> None:
        """
        Write the profile's status, unless nothing but the timestamp would
        change: every write is a watch event, and a reconcile that triggers
        itself never settles.
        """
        if previous is not None and _without_timestamp(previous) == status:
            return

        stamped = {**_removing_left_out(status), "lastReconciled": datetime.now(timezone.utc).isoformat()}
        self.k8s.merge_patch(f"{profiles_path(self.k8s.namespace)}/{name}/status", {"status": stamped})
