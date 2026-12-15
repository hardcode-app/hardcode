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
"""

from __future__ import annotations

import base64
import http.client
import logging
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

# What status.setup.message says while its result isn't known yet: the
# VS Code container is still starting (the script runs before VS Code), or
# it has started and its log couldn't be read, which the next pass tries
# again.
SETUP_STARTING = "the VS Code container is starting: the setup script runs before VS Code"
SETUP_NOT_READ = "VS Code has started; the container's log couldn't be read yet for how the setup script went"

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


def _vscode_container(pods: list[dict]) -> tuple[Optional[dict], Optional[dict]]:
    """
    The VS Code pod among *pods* (the profile's VS Code pods), one not on
    its way out, and the status of its ``vscode`` container; ``None`` for
    either that isn't there.
    """
    for pod in pods:
        if pod["metadata"].get("deletionTimestamp"):
            continue

        statuses = (pod.get("status") or {}).get("containerStatuses") or []
        container = next((status for status in statuses if status.get("name") == "vscode"), None)

        return pod, container

    return None, None


def _started_at(container: Optional[dict]) -> str:
    """
    When a container's status (*container*) says it started, while it runs;
    ``""`` otherwise.
    """
    running = ((container or {}).get("state") or {}).get("running") or {}

    return running.get("startedAt") or ""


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
    ):
        self.k8s = k8s
        self.defaults = defaults or {}
        self.openssl = openssl
        self.clock = clock
        self.declarative = declarative
        self.release = release
        self.stop = threading.Event()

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

        # Held while a VS Code container's log is read for how its setup
        # script went: one at a time, however many restart at once.
        self._setup_logs = threading.Lock()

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

        # An egress option the chart no longer has (or can't give) is left
        # out, which takes its path away: said, and nothing else held up.
        notes += spec["egressProblems"]

        ca_cert = self._proxy_ca(profile, names)
        token = self._vscode_token(profile, names, spec)

        # The Secrets the VS Code container takes its environment from
        # (spec.envFrom), by their metadata alone, once the operator's own
        # exist (they are never one of them). One the profile may not use,
        # or one that doesn't exist yet, leaves its VS Code pod as it is:
        # its StatefulSet isn't applied, whatever else changed, until each
        # exists, labelled for it, or is taken out. A new token waits too.
        secret_checks = self.check_env_from(profile, spec)
        hold_vscode = any(check.state != "ok" for check in secret_checks)
        errors += manifests.env_from_report(secret_checks)
        if hold_vscode and _token_asked(profile):
            errors.append(manifests.TOKEN_HELD)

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
            "vscodeHeld": hold_vscode,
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
            if obj["kind"] == "Ingress":
                continue
            if hold_vscode and obj["kind"] == "StatefulSet":
                continue

            # Held, the VS Code pod keeps the script it was given too: a
            # restart of its container runs that one, not a newer one. The
            # ConfigMap is written with the StatefulSet once it isn't,
            # before it in the same pass.
            if hold_vscode and obj["kind"] == "ConfigMap" and obj["metadata"]["name"] == names.setup:
                continue

            self.k8s.apply(manifests.path_for(obj), obj)

        # Held, a suspended profile is still stopped: no pod gives nothing away.
        if hold_vscode and spec["suspended"]:
            self.stop_held(profile, names, statefulset)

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
        self.prune_setup(profile, names, spec, hold_vscode)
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

    def check_env_from(self, profile: dict, spec: dict) -> list[manifests.SecretCheck]:
        """
        What the operator finds of each Secret the profile's spec.envFrom
        names (its effective *spec*'s ``envFrom``), as
        ``manifests.check_env_from_secret`` says it. Only their metadata is
        asked for (``K8s.get_metadata``): their data never reaches the
        operator.
        """
        name = profile["metadata"]["name"]
        namespace = profile["metadata"]["namespace"]
        checks = []

        for secret in spec["envFrom"]:
            found = self.k8s.get_metadata(f"/api/v1/namespaces/{namespace}/secrets/{secret}")
            checks.append(manifests.check_env_from_secret(name, secret, found))

        return checks

    def stop_held(self, profile: dict, names: manifests.Names, statefulset: Optional[dict]) -> None:
        """
        Scale the VS Code StatefulSet of a suspended profile to 0 while its
        spec.envFrom names a Secret it may not use, when the StatefulSet
        isn't already: the rest of it is left as it was (``reconcile``).
        """
        if not statefulset or (statefulset.get("spec") or {}).get("replicas") == 0:
            return

        namespace = profile["metadata"]["namespace"]
        path = f"/apis/apps/v1/namespaces/{namespace}/statefulsets/{names.vscode}"

        log.info("profile %s: suspended with its VS Code pod held: scaling it to 0", profile["metadata"]["name"])
        self.k8s.merge_patch(path, {"spec": {"replicas": 0}})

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

    def prune_setup(self, profile: dict, names: manifests.Names, spec: dict, held: bool) -> None:
        """
        Remove the setup script's ConfigMap once the profile (its effective
        *spec*) has no script, when it is the profile's own: by its name
        alone, never another ConfigMap that carries the profile's label.
        Not while the VS Code pod is *held*: its StatefulSet, which isn't
        applied then, may still mount it.
        """
        if spec["setup"] or held:
            return

        namespace = profile["metadata"]["namespace"]
        path = f"/api/v1/namespaces/{namespace}/configmaps/{names.setup}"
        found = self.k8s.get_metadata(path)
        if not found:
            return

        references = found["metadata"].get("ownerReferences") or []
        if any(reference.get("uid") == profile["metadata"].get("uid") for reference in references):
            log.info("profile %s: removing ConfigMap %s", profile["metadata"]["name"], names.setup)
            self.k8s.delete(path)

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
        With *ctx*'s ``vscodeHeld`` (its VS Code StatefulSet wasn't
        applied), a new token asked for isn't recorded as given. ``direct``
        names the egress options it has, while it has any: paths out of the
        sandbox the proxy doesn't see. ``setup`` says how its setup script
        went at its VS Code container's last start, while it has one
        (``setup_status``); one that failed, timed out or said nothing is an
        error too, as long as that container runs.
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

        # How the setup script went at the last start, said as an error
        # while the container it ran in is the one running: not once it
        # has stopped (suspended), when the status still keeps it.
        setup = self.setup_status(profile, spec, pods_of("vscode"))
        started = _started_at(_vscode_container(pods_of("vscode"))[1])
        if setup and started and setup.get("startedAt") == started:
            problem = manifests.setup_problem(setup)
            if problem:
                errors = [*(errors or []), problem]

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

            # A pod that is ready but on the old policy doesn't count, and says so.
            stale = [
                component
                for component in waiting
                if any(is_ready(pod) and not is_current(pod, component) for pod in pods_of(component))
            ]
            if stale:
                message += f"; {', '.join(stale)} still on the previous policy"

        said = (notes or []) + (errors or [])
        if said:
            message = "; ".join(([message] if message else []) + said)
        if errors:
            phase = "Error"

        # A new token asked for is recorded once VS Code has it: not while
        # its pod is held (reconcile), when it keeps the one it has.
        rotated = _token_rotated(profile)
        if ctx.get("vscodeHeld"):
            rotated = (profile.get("status") or {}).get("tokenRotatedAt", "")

        # The egress options it has, each a path the proxy doesn't see;
        # nothing at all without any, as before there were options.
        direct = {"direct": spec["egress"]} if spec["egress"] else {}

        # The setup script's last start; nothing without a script.
        setup_key = {"setup": setup} if setup else {}

        return {
            **direct,
            **setup_key,
            "observedGeneration": profile["metadata"].get("generation"),
            "phase": phase,
            "message": message,
            "dnsClusterIP": ctx["dnsClusterIP"],
            "proxyURL": f"http://{names.squid}.{namespace}.svc.cluster.local:3128",
            "vscodeService": names.vscode,
            "tokenSecret": names.token,
            # The new token last asked for, which VS Code was given with
            # this reconcile.
            "tokenRotatedAt": rotated,
        }

    def setup_status(self, profile: dict, spec: dict, pods: list[dict]) -> Optional[dict]:
        """
        The profile's ``status.setup``: how its setup script went at its VS
        Code container's last start (*pods*, its VS Code pods). ``None``,
        which takes the key away, while its effective *spec* has no script.

        ``result`` is ``done``, ``failed``, ``timedOut`` or ``unknown``
        (``manifests.setup_result``), or ``running`` while that isn't known
        yet; ``message`` the log's words for it; ``startedAt`` when the
        container started.

        The script runs before VS Code, so once the container is ready (VS
        Code answers) its log says how it went: it is read then, from its
        beginning, once per start, and later passes keep what was read. A
        log that can't be read is tried again at the next pass. While no
        VS Code container runs (suspended, or not started yet), or the one
        that runs was made before the profile had a script (its pod has no
        ``manifests.ANNOTATION_SETUP_HASH``), what the status said stays,
        but for ``running``: the container that was starting has gone
        without saying how it went, and the status says nothing.

        One profile's log is read at a time, and no more of it than
        ``manifests.SETUP_LOG_BYTES``: a change of the chart restarts every
        profile with a script at once, and the admin has 256 MiB.
        """
        if not spec["setup"]:
            return None

        previous = (profile.get("status") or {}).get("setup")
        if not isinstance(previous, dict):
            previous = None

        pod, container = _vscode_container(pods)
        started = _started_at(container)
        if not pod or not container or not started:
            if previous and previous.get("result") == manifests.SETUP_RUNNING:
                return None
            return previous

        # A pod made before the profile had a script (one held, or not
        # restarted yet) was given none, and its log has nothing to say.
        given = (pod["metadata"].get("annotations") or {}).get(manifests.ANNOTATION_SETUP_HASH)
        if not given:
            return previous

        known = previous and previous.get("startedAt") == started
        if known and previous.get("result") != manifests.SETUP_RUNNING:
            return previous

        if not container.get("ready"):
            return {"result": manifests.SETUP_RUNNING, "message": SETUP_STARTING, "startedAt": started}

        # The whole log from its start, up to the client's limit: the line
        # comes before VS Code's own, after whatever the packages and the
        # script printed. A read that fails mustn't fail the pass.
        name = profile["metadata"]["name"]
        try:
            with self._setup_logs:
                text = self.k8s.logs(pod["metadata"]["name"], "vscode", limit_bytes=manifests.SETUP_LOG_BYTES)
        except (ApiError, OSError, ValueError, http.client.HTTPException) as error:
            log.warning("profile %s: couldn't read the VS Code container's log for its setup script: %s", name, error)
            text = ""

        # The entrypoint always logs before VS Code starts: an empty log is
        # one that couldn't be read.
        if not text:
            return {"result": manifests.SETUP_RUNNING, "message": SETUP_NOT_READ, "startedAt": started}

        result = {**manifests.setup_result(text), "startedAt": started}
        if result["result"] != "done":
            log.warning("profile %s: setup script: %s", name, result["message"])

        return result

    def set_status(self, name: str, status: dict, previous: Optional[dict] = None) -> None:
        """
        Write the profile's status, unless nothing but the timestamp would
        change: every write is a watch event, and a reconcile that triggers
        itself never settles. A key of *previous* that *status* leaves out
        is removed.
        """
        if previous is not None and _without_timestamp(previous) == status:
            return

        stamped = {**status, "lastReconciled": datetime.now(timezone.utc).isoformat()}

        # A merge patch keeps what it doesn't name, so a key the new status
        # leaves out (direct, once a profile has no egress options) is
        # taken away by name; otherwise it would stay, and the status would
        # differ from the stored one, and be written again, every pass.
        dropped = {key: None for key in previous or {} if key not in stamped}

        path = f"{profiles_path(self.k8s.namespace)}/{name}/status"
        self.k8s.merge_patch(path, {"status": {**dropped, **stamped}})
