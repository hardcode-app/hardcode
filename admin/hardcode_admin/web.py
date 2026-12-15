"""
The admin API and its page (Flask).

Sign-in is a password and then a TOTP code. Signed in, an admin manages the
profiles: the languages and tools each is built around (which open the
allowlist entries HardCode provides for them and bring their VS Code
extensions), its own extensions and how far its VS Code container has got
with installing them, its own Ubuntu packages, its allowlist (its own
entries, and the provided ones it switches off), what its proxy refused,
its forwards, and who owns it; keeps the cluster's shared list, the
entries and forwards every profile has besides HardCode's and the
chart's, those made later too; manages the accounts, admins' and
members'; and approves or denies members' requests.

A member sees only the profiles they own (``spec.owner``), and another's is
404 to them, as if it weren't there. On their own they do the day-to-day
(suspend and resume, languages, extensions, packages, VS Code's address,
blocked traffic, delete, and create up to their limit), and what their
rights say with the allowlist: nothing, ask (each change that would let the
sandbox reach more waits for an admin), or edit. The image, the Docker
sidecar, the memory limits, the Ingress host, the forwards, the volumes, the
setup script and the rest of the settings, the shared list and the accounts
are an admin's:
a forward publishes a server in the sandbox, with no token, to whoever
reaches its host, and the shared list reaches every profile. So is a
profile's access option: which of the chart's named sets of Ingress
annotations its Ingresses get (``profileDefaults.access``), which a member
sees by its name or description, never its annotations. And so are its
egress options: the chart's direct paths to services in the cluster, not
through the proxy (``profileDefaults.egress``), which a member sees by
their descriptions, names and ports, never their peers.

In declarative mode (the chart's ``admin.declarative``) the chart's values
are the only source of a profile's configuration. Every write of a
Profile's spec, and of the shared lists, is refused (``SPEC_WRITES``,
``check_spec_write``), whoever asks; what doesn't write one stays (the
token, the status, blocked traffic, the accounts). A member's allowlist
edit that would open something becomes a request, as if they asked, and
an admin adds the request's line to the deployment's values
(``chart_lines``), then marks it done.
"""

from __future__ import annotations

import base64
import copy
import dataclasses
import ipaddress
import json
import os
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import wait as wait_for
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Sequence
from urllib.parse import urlsplit

from flask import Flask, g, has_request_context, jsonify, request, send_file
from werkzeug.exceptions import RequestEntityTooLarge

from hardcode_cli import allowlist, blocked, lan, langs, limits, packages, prune

from . import manifests, operator, shared, totp
from .approvals import APPROVED, DENIED, DONE, PENDING, ApprovalError, Approvals, NoSuchRequest
from .auth import (
    MEMBER,
    AuthError,
    Sessions,
    StoreConflict,
    Throttle,
    Users,
    canonical,
    check_password,
    hash_password,
    is_admin,
    rights_of,
)
from .k8s import ApiError, K8s
from .mail import Mailer
from .operator import profiles_path

WEB = Path(__file__).resolve().parent / "web"
REPO = Path(__file__).resolve().parent.parent.parent

# A profile's name: the CRD's rule. It starts with a letter because the
# operator names Services after it (<name>-dns, <name>-squid, ...), and a
# Service name is a DNS-1035 label. The CLI's local profiles may still start
# with a digit: Compose has no such limit.
NAME_OK = re.compile(r"^[a-z]([a-z0-9-]{0,30}[a-z0-9])?$")
NAME_RULE = "a-z, 0-9 and -, up to 32 characters, starting with a letter and not ending in -"

# What an Ingress host may be: dot-separated DNS labels, no scheme, path or port.
HOST_OK = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")

# Why a profile can't be given a host of its own while the chart's
# profileDefaults.vscodeHostTemplate names every profile's.
HOST_FROM_TEMPLATE = (
    "vscodeHost: this cluster names every profile's VS Code host itself (the chart's vscodeHostTemplate)"
)

OPS = ("add", "remove", "enable", "disable")
EXTENSION_OPS = ("add", "remove")
PACKAGE_OPS = ("add", "remove")
LAN_OPS = ("add", "remove")
FORWARD_OPS = ("add", "remove", "enable", "disable")
SHARED_FORWARD_OPS = ("add", "remove")
SHARED_ALLOWLIST_OPS = ("add", "remove")

# Where a forward every profile has comes from, in the words of the messages.
FORWARD_ORIGINS = {
    "chart": "the chart's profileDefaults.forwards",
    "shared": "the cluster's shared forwards, on All forwards",
}
SINCE = {"10m": 600, "30m": 1800, "2h": 7200, "24h": 86400}
WRITES = ("POST", "PUT", "PATCH", "DELETE")

# A profile's own VS Code extensions, at most: the CRD's maxItems on
# spec.extensions. Checked here first, so the answer is a 400 that says so
# rather than the API server's refusal.
MAX_EXTENSIONS = 100

# A profile's own Ubuntu packages, at most: the CRD's maxItems on
# spec.packages, checked here first for the same reason.
MAX_PACKAGES = 200

# A profile's own forwards, at most: the CRD's maxItems on spec.forwards.
# Each is an Ingress of its own.
MAX_FORWARDS = 20

# The Secrets a profile's VS Code container takes its environment from, at
# most: the CRD's maxItems on spec.envFrom.
MAX_ENV_FROM = 20

# A profile's egress options, at most: the CRD's maxItems on spec.egress.
MAX_EGRESS = 20

# The header the page's background refresh sends: such a request isn't
# activity, so it doesn't hold off the session's idle timeout.
POLL_HEADER = "X-HardCode-Poll"

# How much of the end of the VS Code container's log is read for how far its
# extensions have got: enough for a whole pass of the sync, between whatever
# VS Code itself logs, while staying a small read on every refresh.
EXTENSION_LOG_LINES = 1000

# The lines the VS Code container's extension sync logs
# (images/vscode/sync-extensions.sh). A pass that has something to install
# starts with "[vscode] extensions: 3 of 12 installed, installing 9", logs a
# line for each extension it installs or can't, and every pass ends with
# "[vscode] extensions: 11 of 12 installed", followed by ", 1 refused" and
# ", 1 to try again (a.b)" when there are any. Why one couldn't be
# installed or checked is logged once, and again only when it changes:
# "[vscode] WARNING: VS Code extension a.b couldn't be installed or
# checked: not found on the Marketplace: c.d".
EXTENSION_PROGRESS = re.compile(r"^\[vscode\] extensions: (\d+) of (\d+) installed(.*)$")
EXTENSION_INSTALLING = re.compile(r"^, installing \d+$")
EXTENSION_REFUSED_COUNT = re.compile(r", (\d+) refused")
EXTENSION_FAILED_COUNT = re.compile(r", (\d+) to try again")
EXTENSION_FAILED_NAMES = re.compile(r", \d+ to try again \(([^)]*)\)$")
EXTENSION_INSTALLED_LINE = re.compile(r"^\[vscode\] installed VS Code extension \S+$")
EXTENSION_REFUSED_LINE = re.compile(r"^\[vscode\] WARNING: VS Code extension \S+ refused:")
EXTENSION_FAILED_LINE = re.compile(
    r"^\[vscode\] WARNING: VS Code extension (\S+) couldn't be installed or checked: (.+)$",
)

# The longest reason the page is given for an extension that failed: the
# sync cuts its own at 300 characters, and anything in the container can
# write to its log.
EXTENSION_REASON_LENGTH = 1000

# The volumes whose size an edit may set: the operator compares their sizes,
# so each must be a Kubernetes quantity.
SIZED_VOLUMES = ("home", "shared", "docker")

# What docker.pruneHours takes, in the words of a refusal: the hours after
# which the Docker sidecar cleans up unused images and build cache
# (hardcode_cli.prune).
PRUNE_HOURS_RULE = (
    "docker.pruneHours: the hours after which unused Docker images and build cache are cleaned up, "
    f"a whole number from 1 to {prune.MAX_HOURS}, {prune.OFF} for never, or null for the cluster's default"
)

# Wrong second-factor codes before the challenge is thrown away.
MAX_CODE_ATTEMPTS = 5

# Wrong codes for one account across challenges, per throttle window: signing
# in with the password again doesn't buy more guesses.
ACCOUNT_CODE_ATTEMPTS = 15

# Wrong passwords for one account, from anywhere, per throttle window.
ACCOUNT_ATTEMPTS = 40

# Read-and-reapply attempts when a profile changed under an edit.
PATCH_RETRIES = 4

# The largest request body the API reads, signing in included: anyone who
# can reach the sign-in page could otherwise have the admin, and the operator
# in the same process, read and parse as much as they send, in a container
# of 256 MiB. The largest bodies there are, a profile's whole allowlist as
# text and its setup script (at most 65536 characters, 256 KiB as UTF-8),
# fit with room to spare; one Kubernetes object can't exceed 1.5 MiB.
MAX_BODY_BYTES = 1024 * 1024

# How long the On your network card's Check waits for its names' lookups,
# all of them together. The pod resolves names with the cluster's DNS,
# which often can't see them, and a lookup that gets no answer waits out
# the resolver's timeout: the request answers when this is up, with the
# names that didn't resolve in time unresolved.
LAN_CHECK_SECONDS = 2.0

# The lookups that run at once, for every Check together. One that hangs
# holds one of these threads until the resolver gives up, never a request
# thread, and gunicorn's request threads are few.
LAN_CHECK_LOOKUPS = 4

# What PATCH /api/profiles/<name> may change as given. It may change
# `languages` too, which is checked apart and brings the allowlist's language
# blocks with it.
EDITABLE_FIELDS = (
    "image",
    "suspended",
    "home",
    "shared",
    "docker",
    "resources",
    "env",
    "envFrom",
    "setup",
    "vscodeHost",
    "networkPolicy",
    "upstreamDNS",
    "extraVolumes",
    "extraVolumeMounts",
    "allowlist",
)

# The containers whose memory limit PATCH /api/profiles/<name> may change
# (``memoryLimit``), by the key it names them with: the resources block of
# theirs in a profile's spec, and their name. A pod has no process limit per
# container, so there is none to change.
MEMORY_LIMITS = {"vscode": ("resources", "VS Code container"), "docker": ("dockerResources", "Docker sidecar")}

# How a PATCH gives the VS Code container its environment from Secrets, and
# what a Secret's name is, as the refusals say.
ENV_FROM_SHAPE = "envFrom is a list of {secret: <name>}, a Secret in this namespace each"
SECRET_NAME_RULE = "a-z, 0-9, - and ., up to 253 characters, starting and ending with a letter or digit"

# What a PATCH gives a profile's setup script as, in the words of a refusal.
SETUP_SHAPE = "setup is the setup script, as text (bash), or empty or null for none"

# What a member may change with PATCH /api/profiles/<name> on a profile of
# theirs; everything else in EDITABLE_FIELDS, the memory limits and the
# owner are an admin's.
MEMBER_EDITABLE = ("suspended", "languages")

# What a member's copy of one of their profiles takes from it: what a member
# may change themselves. The rest (the image, the Docker sidecar, volumes,
# mounts, environment, ...) is the chart's defaults, as for a profile from
# the template: an admin's settings for one profile stay that profile's.
MEMBER_COPIED = ("allowlist", "languages", "extensions", "packages")

# What a member may not give a new profile, in the words of the refusal.
ADMIN_ONLY_ON_CREATE = {
    "image": "the image",
    "vscodeHost": "the VS Code host",
    "owner": "the owner",
    "access": "the access option",
    "egress": "the egress options",
}

# The endpoints (their views' names) that write a Profile's spec, or the
# cluster's shared lists, whoever asks: refused in declarative mode, where
# the chart's values are their only source. The allowlist's and the
# network's edits write the spec too, and are refused where they would
# (``patch_allowlist_text``): a member's that would open something becomes
# a request there instead.
SPEC_WRITES = (
    "create_profile",
    "patch_profile",
    "delete_profile",
    "edit_extensions",
    "edit_packages",
    "edit_forwards",
    "edit_shared_allowlist",
    "edit_shared_forwards",
    "approve_request",
)

# Why a write is refused in declarative mode.
DECLARATIVE_REFUSAL = (
    "this cluster's profiles are defined by its deployment (the chart's admin.declarative): "
    "change them in the chart's values"
)

# The pods a change of a profile's allowlist restarts: the proxy's and the
# DNS server's, with the policy.
POLICY_RESTARTS = list(operator.POLICY_COMPONENTS)

# The Secret holding the members' requests (approvals.py), beside the
# accounts' (``USERS_SECRET``).
REQUESTS_SECRET = "hardcode-admin-requests"

# Why a member's allowlist edit is refused, by what it needed.
NO_ALLOWLIST_RIGHTS = "an admin decides what this profile may reach: ask one to change it"
NOT_ALLOWED_TO_OPEN = {
    "rw": "your account can't allow read-write entries: ask an admin",
    "ssh": "your account can't allow ssh tunnels: ask an admin",
    "lan": "your account can't let names reach your network: ask an admin",
}

# A password hash for addresses that have no account: checking against it
# costs the same as a real check, so the response time doesn't tell which
# addresses exist.
DUMMY_USER = hash_password("the same work for an unknown address")

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'"
)


class HttpError(Exception):
    """
    A request to refuse, with the status and message to send back.
    """

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def qr_data_url(text: str) -> Optional[str]:
    """
    An SVG QR code of *text* as a data URL, when the qrcode package is installed.
    """
    try:
        import qrcode
        import qrcode.image.svg
    except ImportError:
        return None

    image = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=1)
    return "data:image/svg+xml;base64," + base64.b64encode(image.to_string()).decode()


class SecretStore:
    """
    A list kept as JSON in one Secret: the accounts (``users.json``), or the
    members' requests (``requests.json``).

    ``load`` returns the list with the resourceVersion it came from, and
    ``save`` names that version, so a write based on an older snapshot is
    refused (``StoreConflict``) rather than overwriting a newer one. Nothing is
    kept between calls: the version belongs to the snapshot, not to the store
    the threads share.
    """

    def __init__(self, k8s: K8s, name: str = "hardcode-admin-users", key: str = "users.json"):
        self.k8s = k8s
        self.name = name
        self.key = key
        self.path = f"/api/v1/namespaces/{k8s.namespace}/secrets/{name}"

    def load(self) -> tuple[list[dict], Optional[str]]:
        secret = self.k8s.get(self.path) or {}
        version = secret.get("metadata", {}).get("resourceVersion")
        data = secret.get("data", {}).get(self.key)

        items = json.loads(base64.b64decode(data)) if data else []
        return items, version

    def save(self, items: list[dict], version: Optional[str]) -> None:
        data = {self.key: base64.b64encode(json.dumps(items).encode()).decode()}

        try:
            if version is None:
                self.k8s.create(f"/api/v1/namespaces/{self.k8s.namespace}/secrets", self._new_secret(data))
            else:
                # Conditional on the version: refused with 409 if the Secret moved.
                self.k8s.merge_patch(self.path, {"metadata": {"resourceVersion": version}, "data": data})

        except ApiError as error:
            if error.status == 409:
                raise StoreConflict(str(error)) from error
            raise

    def _new_secret(self, data: dict) -> dict:
        return {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {
                "name": self.name,
                "namespace": self.k8s.namespace,
                "labels": {"app.kubernetes.io/name": "hardcode-admin"},
            },
            "data": data,
        }


def _template_allowlist(path: Optional[str]) -> str:
    """
    The template allowlist new profiles start from: the given file, the one
    ``$TEMPLATE_ALLOWLIST`` names, the image's copy, or the checkout's.
    """
    candidates = [
        path,
        os.environ.get("TEMPLATE_ALLOWLIST"),
        "/app/template-allowlist.txt",
        str(REPO / "template" / "allowlist.txt"),
    ]

    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate).read_text(encoding="utf-8")

    raise HttpError(500, "no template allowlist found")


def _with_newline(text: str) -> str:
    return text if not text or text.endswith("\n") else text + "\n"


def extension_status_from_log(log: str) -> Optional[dict]:
    """
    How far a VS Code container has got with its extensions, from its log;
    ``None`` when the log says nothing about them.

    The latest pass of the sync counts. Its ``state`` is ``installing`` or
    ``done``; ``installed`` of ``total`` wanted extensions are in place;
    ``refused`` were turned away (a publisher without a verified domain) and
    ``failed`` couldn't be installed or checked, and will be tried again;
    ``reasons`` says why each of those failed, by name: the reason the log
    gave last, or ``None`` when that is further back than the log read.

    A pass that is still installing said how many were in place when it
    started; each extension it has installed since adds one, and those it
    couldn't are counted as it goes, with their reasons.
    """
    lines = [line.strip() for line in log.splitlines()]
    starts = [index for index, line in enumerate(lines) if EXTENSION_PROGRESS.match(line)]

    if not starts:
        return None

    latest = starts[-1]
    progress = EXTENSION_PROGRESS.match(lines[latest])
    installed = int(progress.group(1))
    total = int(progress.group(2))
    rest = progress.group(3)

    if not EXTENSION_INSTALLING.match(rest):
        refused = EXTENSION_REFUSED_COUNT.search(rest)
        failed = EXTENSION_FAILED_COUNT.search(rest)

        # The pass names the ones to try again; why each failed was logged
        # when it first failed so, maybe passes ago.
        named = EXTENSION_FAILED_NAMES.search(rest)
        names = named.group(1).split(", ") if named else []
        known = _extension_failures(lines[:latest])

        return {
            "state": "done",
            "installed": installed,
            "total": total,
            "refused": int(refused.group(1)) if refused else 0,
            "failed": int(failed.group(1)) if failed else 0,
            "reasons": {name: known.get(name) for name in names if langs.EXTENSION_ID.match(name)},
        }

    since = lines[latest + 1 :]
    failures = _extension_failures(since)

    return {
        "state": "installing",
        "installed": installed + sum(1 for line in since if EXTENSION_INSTALLED_LINE.match(line)),
        "total": total,
        "refused": sum(1 for line in since if EXTENSION_REFUSED_LINE.match(line)),
        "failed": len(failures),
        "reasons": failures,
    }


def _extension_failures(lines: list[str]) -> dict[str, str]:
    """
    Why each extension the extension sync couldn't install or check failed,
    by name, from these lines of its log: the last reason each was logged
    with, cut to ``EXTENSION_REASON_LENGTH``.
    """
    failures = {}

    for line in lines:
        failure = EXTENSION_FAILED_LINE.match(line)
        if failure and langs.EXTENSION_ID.match(failure.group(1)):
            failures[failure.group(1)] = failure.group(2)[:EXTENSION_REASON_LENGTH]

    return failures


def catalogue_entry(lang: langs.Lang) -> dict:
    """
    One language or tool of the catalogue, as ``GET /api/languages`` shows
    it: what it is, what it opens and what it brings, but not whether it is
    on, which is each profile's own.
    """
    entry = langs.describe(lang, enabled=False)
    del entry["enabled"]

    return entry


def egress_option_view(option: manifests.EgressOption) -> dict:
    """
    One of the chart's egress options, as the page shows it: its name, its
    description, the names its profile's CoreDNS answers for it, and its
    ports (``{port, protocol}``, with ``endPort`` for a range). Never its
    peers, which select pods in the cluster by their labels.
    """
    return {
        "name": option.name,
        "description": option.description,
        "names": list(option.names),
        "ports": copy.deepcopy(option.ports),
    }


class AdminApi:
    """
    The routes of the admin, and what they share: the Kubernetes client, the
    accounts, the members' requests and the emails about them, the
    sessions and the sign-in throttles.
    """

    def __init__(
        self,
        k8s: K8s,
        users: Users,
        defaults: dict,
        cookie_secure: str,
        template_allowlist: Optional[str],
        sessions: Sessions,
        clock: Optional[Callable[[], float]],
        trusted_proxies: list[str],
        approvals: Approvals,
        mailer: Mailer,
        portal_url: str,
        resolve: lan.Resolver = lan.resolve,
        on_shared_change: Optional[Callable[[], None]] = None,
        declarative: bool = False,
        release: str = "",
        crd_problem: Optional[Callable[[], str]] = None,
    ):
        self.k8s = k8s
        self.users = users
        self.approvals = approvals
        self.mailer = mailer
        self.portal_url = portal_url.rstrip("/")
        self.chart_defaults = defaults
        self.on_shared_change = on_shared_change
        self.declarative = declarative
        self.release = release
        self.crd_problem = crd_problem or (lambda: "")
        self.cookie_secure = cookie_secure
        self.template_allowlist = template_allowlist
        self.sessions = sessions
        self.clock = clock
        self.resolve = resolve
        self.lookups = ThreadPoolExecutor(max_workers=LAN_CHECK_LOOKUPS, thread_name_prefix="lan-check")
        self.namespace = k8s.namespace

        # Failed sign-ins: per client address and account, per account from
        # anywhere, and wrong second-factor codes per account (which outlive
        # any one challenge).
        self.throttle = Throttle()
        self.account_throttle = Throttle(limit=ACCOUNT_ATTEMPTS)
        self.code_throttle = Throttle(limit=ACCOUNT_CODE_ATTEMPTS)

        self.trusted = [ipaddress.ip_network(network, strict=False) for network in trusted_proxies if network.strip()]

        # A member's new profile is counted and created under this lock, so
        # that two at once can't both take the last one their limit allows.
        # The admin runs one worker process: its threads share it.
        self._creating = threading.Lock()

        self.app = Flask("hardcode_admin", static_folder=None)
        self.app.config["JSON_SORT_KEYS"] = False
        self.app.config["MAX_CONTENT_LENGTH"] = MAX_BODY_BYTES
        self._register()

    def _register(self) -> None:
        app = self.app

        app.before_request(self.guard)
        app.after_request(self.headers)
        app.register_error_handler(HttpError, self.http_error)
        app.register_error_handler(AuthError, self.auth_error)
        app.register_error_handler(StoreConflict, self.store_conflict)
        app.register_error_handler(ApiError, self.api_error)
        app.register_error_handler(RequestEntityTooLarge, self.too_large)

        routes = [
            ("GET", "/healthz", self.healthz),
            ("GET", "/", self.index),
            ("GET", "/app.js", self.app_js),
            ("GET", "/admin.css", self.admin_css),
            ("GET", "/base.css", self.base_css),
            ("GET", "/icon.png", self.icon),
            # Signing in
            ("POST", "/api/login", self.login),
            ("POST", "/api/totp", self.second_factor),
            ("POST", "/api/logout", self.logout),
            ("GET", "/api/me", self.me),
            # Profiles
            ("GET", "/api/profiles", self.list_profiles),
            ("GET", "/api/template", self.template),
            ("GET", "/api/languages", self.languages),
            ("POST", "/api/profiles", self.create_profile),
            ("GET", "/api/profiles/<name>", self.show_profile),
            ("PATCH", "/api/profiles/<name>", self.patch_profile),
            ("DELETE", "/api/profiles/<name>", self.delete_profile),
            ("POST", "/api/profiles/<name>/extensions", self.edit_extensions),
            ("POST", "/api/profiles/<name>/packages", self.edit_packages),
            ("POST", "/api/profiles/<name>/token", self.rotate_token),
            ("POST", "/api/profiles/<name>/allowlist", self.edit_allowlist),
            ("POST", "/api/profiles/<name>/lan", self.edit_lan),
            ("POST", "/api/profiles/<name>/lan/check", self.check_lan),
            ("POST", "/api/profiles/<name>/forwards", self.edit_forwards),
            ("GET", "/api/shared", self.shared_view),
            ("POST", "/api/shared/allowlist", self.edit_shared_allowlist),
            ("POST", "/api/shared/forwards", self.edit_shared_forwards),
            ("GET", "/api/profiles/<name>/blocked", self.blocked_traffic),
            # Members' requests
            ("GET", "/api/requests", self.list_requests),
            ("POST", "/api/requests/<request_id>/approve", self.approve_request),
            ("POST", "/api/requests/<request_id>/deny", self.deny_request),
            ("POST", "/api/requests/<request_id>/done", self.done_request),
            # Accounts
            ("GET", "/api/users", self.list_users),
            ("POST", "/api/users", self.add_user),
            ("PATCH", "/api/users/<path:email>", self.patch_user),
            ("DELETE", "/api/users/<path:email>", self.remove_user),
            ("POST", "/api/users/<path:email>/reset-totp", self.reset_totp),
            ("POST", "/api/users/<path:email>/password", self.set_password),
        ]
        for method, rule, view in routes:
            app.add_url_rule(rule, view.__name__, view, methods=[method])

    # -- helpers ---------------------------------------------------------------

    @property
    def defaults(self) -> dict:
        """
        What every profile inherits: the chart's profileDefaults, with the
        cluster's shared list (``shared.with_shared``) as it is now: none
        in declarative mode, as the operator has it; and what the operator
        found keeps every profile from having an access option
        (``crd_problem``). The list is read once a request, so that a change
        of it, here or with kubectl, shows at the next; a write of it here
        forgets the copy (``forget_shared``).
        """
        if not has_request_context():
            return self.inherited()

        if "inherited" not in g:
            g.inherited = self.inherited()

        return g.inherited

    def inherited(self) -> dict:
        """
        What every profile inherits, as it is now (``defaults``, read once a
        request).
        """
        listed = shared.with_shared(self.chart_defaults, self.shared_list())

        return manifests.with_crd_problem(listed, self.crd_problem())

    def shared_list(self) -> shared.Shared:
        """
        The cluster's shared list as it is now; an empty one in declarative
        mode, whatever the ConfigMap holds.
        """
        if self.declarative:
            return shared.Shared()

        return shared.read(self.k8s, self.namespace)

    def shared_allowlists(self) -> list[allowlist.SharedList]:
        """
        The lists of entries every profile inherits besides HardCode's (the
        chart's, then the cluster's), as this request reads them
        (``defaults``).
        """
        return manifests.shared_allowlists(self.defaults)

    @staticmethod
    def forget_shared() -> None:
        """
        Forget the shared list read for this request, which a write of it
        has just made stale.
        """
        g.pop("inherited", None)

    def profile_path(self, name: str) -> str:
        return f"{profiles_path(self.namespace)}/{name}"

    def is_trusted(self, address: str) -> bool:
        """
        Whether *address* is one of the proxies we trust.
        """
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            return False

        return any(parsed in network for network in self.trusted)

    def client_ip(self) -> str:
        """
        The client's address: the peer's, or, when the peer is a proxy we
        trust, the last X-Forwarded-For address that no proxy of ours added.

        Each proxy appends the address it got the request from, so the header
        is read from the right: past our own proxies, the next address is the
        one ours saw. Anything left of it is whatever the client sent, and
        the client could pick a new address for every attempt.
        """
        peer = request.remote_addr or ""
        forwarded = request.headers.get("X-Forwarded-For", "")

        if not forwarded or not self.is_trusted(peer):
            return peer

        chain = [address.strip() for address in forwarded.split(",") if address.strip()]
        for address in reversed(chain):
            if not self.is_trusted(address):
                return address

        # Proxies of ours all the way: the first of them is the client.
        return chain[0] if chain else peer

    @staticmethod
    def body() -> dict:
        """
        The request's JSON object.
        """
        if not request.is_json:
            raise HttpError(415, "JSON body required")

        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise HttpError(400, "invalid JSON")

        return data

    def require(self, stage: str) -> dict:
        """
        The signed-in account, at least at *stage* ("password" or "full"), or 401.

        A session is only as good as the account it was made for: a removed
        account, or a changed credential (a new password, a TOTP reset),
        ends it.
        """
        session = g.session
        if session is None:
            raise HttpError(401, "sign in first" if stage == "password" else "sign in required")

        user = self.users.find(session.email)
        if user is None or int(user.get("sessionVersion", 0)) != session.version:
            self.sessions.destroy(g.session_id)
            g.session = None
            raise HttpError(401, "session revoked; sign in again")

        if stage == "full" and session.stage != "full":
            raise HttpError(401, "sign in required")

        return user

    def require_admin(self) -> dict:
        """
        The signed-in account, which must be an admin's: 403 for a member's.
        """
        user = self.require("full")
        if not is_admin(user):
            raise HttpError(403, "only an admin can do that")

        return user

    @staticmethod
    def owner_of(profile: dict) -> str:
        """
        The email of the account a profile belongs to; ``""`` for nobody's.
        """
        return canonical((profile.get("spec") or {}).get("owner"))

    def may_use(self, user: dict, profile: dict) -> bool:
        """
        Whether *user* may see and work on *profile*: an admin any, a member
        the ones they own.
        """
        return is_admin(user) or self.owner_of(profile) == user["email"]

    def check_use(self, user: dict, profile: dict) -> None:
        """
        Refuse (404) *profile* to *user* when they may not use it
        (``may_use``), as if it weren't there.
        """
        if not self.may_use(user, profile):
            raise HttpError(404, f"no profile '{profile['metadata']['name']}'")

    def own_profile(self, user: dict, name: str) -> dict:
        """
        A profile *user* may work on (``may_use``). Another's is 404 to a
        member, as if it weren't there.

        A write is made on the snapshot that was checked, conditionally on
        its version: one that finds the profile changed reads it again with
        this, so a profile given to someone else meanwhile is refused, not
        written.
        """
        profile = self.get_profile(name)
        self.check_use(user, profile)

        return profile

    def owner_email(self, value: object) -> Optional[str]:
        """
        A profile's owner from a request: an account's email, or ``None``
        when it is empty (nobody's).
        """
        address = canonical(value)
        if not address:
            return None

        if self.users.find(address) is None:
            raise HttpError(400, f"owner: there is no account {address}")

        return address

    def owned_profiles(self, email: str, profiles: Optional[list[dict]] = None) -> list[dict]:
        """
        The profiles the account *email* owns, those being deleted left out
        (they are going away); from *profiles* when given, or the cluster.
        """
        if profiles is None:
            profiles = self.k8s.list(profiles_path(self.namespace))

        return [
            profile
            for profile in profiles
            if self.owner_of(profile) == email and not profile["metadata"].get("deletionTimestamp")
        ]

    def check_profile_limit(self, user: dict) -> None:
        """
        Refuse (403) a new profile for a member who has as many as their
        rights allow.
        """
        limit = rights_of(user)["profiles"]
        owned = len(self.owned_profiles(user["email"]))

        if limit == 0:
            raise HttpError(403, "your account can't create profiles: ask an admin")
        if owned >= limit:
            raise HttpError(403, f"your account may have {limit} profiles, and has them: delete one, or ask an admin")

    @staticmethod
    def opened_by(
        before: str,
        after: str,
        languages: list[str],
        shared: Sequence[allowlist.SharedList] = (),
    ) -> set[str]:
        """
        What an edit of a profile's own allowlist from *before* to *after*
        would let its sandbox do that it couldn't: the access of each entry
        it would allow that wasn't allowed (``""`` read-only, ``rw``,
        ``ssh``), and ``lan`` for a name that may reach an address it
        couldn't. Empty for an edit that only takes something away.

        It compares what the proxy would be given, not what the edit asked
        for: switching on ``github:OWNER/REPO`` switches on whatever its
        entries are, which may be read-write. And it compares it under the
        profile's *languages* and under every language: a member may switch
        languages, so taking away an admin's ``off`` line for a provided
        entry opens that entry whether its language is on now or later. The
        entries of the cluster's *shared* lists count as provided ones:
        switching one back on opens it.
        """

        def allowed(text: str, languages_on: list[str]) -> set[tuple[str, str]]:
            entries = allowlist.effective(text, languages_on, shared)
            return {(entry.entry, entry.flag) for entry in entries if entry.enabled and not entry.invalid}

        def pinned(text: str) -> set[tuple[str, str]]:
            return {(pin.name, pin.address) for pin in allowlist.pins(text)}

        opened = set()

        for languages_on in (languages, list(langs.LANGS)):
            allowed_before = allowed(before, languages_on)

            for entry, flag in allowed(after, languages_on) - allowed_before:
                # Read-only where the same entry was read-write gives nothing new.
                if flag == "" and (entry, "rw") in allowed_before:
                    continue
                opened.add(flag)

        if pinned(after) - pinned(before):
            opened.add("lan")

        return opened

    @staticmethod
    def access_of(opened: set[str]) -> str:
        """
        The most a change that opens *opened* gives, as a request shows it:
        ``ssh``, ``rw`` or ``""``.
        """
        for access in ("ssh", "rw"):
            if access in opened:
                return access

        return ""

    @staticmethod
    def check_opening(rights: dict, opened: set[str]) -> None:
        """
        Refuse (403) an edit that would open what a member's *rights* don't
        let them: ``opened_by``'s answer.
        """
        for access, message in NOT_ALLOWED_TO_OPEN.items():
            if access in opened and not rights[access]:
                raise HttpError(403, message)

    def get_profile(self, name: str) -> dict:
        """
        A Profile by name; 400 for a bad name, 404 for a missing one.
        """
        if not NAME_OK.match(name or ""):
            raise HttpError(400, "invalid profile name")

        profile = self.k8s.get(self.profile_path(name))
        if not profile:
            raise HttpError(404, f"no profile '{name}'")

        return profile

    def summarise(self, profile: dict) -> dict:
        """
        A profile as the list of profiles shows it. ``outsideDeployment``
        marks, where the deployment defines the profiles, one the chart's
        release didn't render (``manifests.in_release``): made in the admin
        UI or with kubectl before the switch, it carries on running.
        ``access`` is the name of its own access option (``""`` for the
        chart's default), which a copy of it starts with in the page's
        dialog, and ``egress`` the names of its own egress options, as its
        spec has them. ``direct`` names those it has: each a path out of the
        sandbox the proxy doesn't see.
        """
        spec = manifests.effective_spec(profile, self.defaults)
        entries = allowlist.effective(spec["allowlist"], spec["languages"], self.shared_allowlists())
        enabled = [entry for entry in entries if entry.enabled]
        status = profile.get("status") or {}

        phase = status.get("phase", "Pending")
        message = status.get("message", "")

        # Deleting waits for everything the profile owns to go (a foreground
        # deletion), and the operator writes no status meanwhile: the last
        # one it wrote (often Ready) would say the opposite of what happens.
        if profile["metadata"].get("deletionTimestamp"):
            phase = "Deleting"
            message = "its pods, services and volumes are being removed"

        return {
            "name": profile["metadata"]["name"],
            "createdAt": profile["metadata"].get("creationTimestamp"),
            "image": spec["image"],
            "suspended": spec["suspended"],
            "phase": phase,
            "message": message,
            "languages": spec["languages"],
            "entries": len(enabled),
            "rw": sum(1 for entry in enabled if entry.flag == "rw"),
            "ssh": sum(1 for entry in enabled if entry.flag == "ssh"),
            "vscodeHost": spec["vscodeHost"],
            "owner": self.owner_of(profile),
            "outsideDeployment": self.declarative and not manifests.in_release(profile, self.release),
            "access": str((profile.get("spec") or {}).get("access") or ""),
            "egress": manifests.chosen_egress(profile.get("spec") or {}),
            "direct": spec["egress"],
        }

    def vscode_access(self, profile: dict) -> dict:
        """
        How to open a profile's VS Code: its token, its URL (through the
        Ingress, or a port-forward), and the port-forward command.

        Where the chart's vscodeHostTemplate gives it a host another Ingress
        in the namespace serves, it has no Ingress (the operator's
        ``vscode_host_taken``): its ``host`` is empty, its URL the
        port-forward's, and ``hostTaken`` says whose the host is. So it is
        with an access option it can't have (``manifests.access_option``),
        which ``accessProblem`` says.
        """
        names = manifests.Names(profile["metadata"]["name"])
        spec = manifests.effective_spec(profile, self.defaults)

        secret = self.k8s.get(f"/api/v1/namespaces/{self.namespace}/secrets/{names.token}") or {}
        encoded = secret.get("data", {}).get("token")
        token = base64.b64decode(encoded).decode() if encoded else ""

        host = spec["vscodeHost"]
        taken = ""
        if host and self.host_template():
            taken = manifests.vscode_host_taken(profile, self.defaults, self.ingresses())

        if taken or spec["accessProblem"]:
            host = ""

        if host:
            url = f"https://{host}/?tkn={token}"
        else:
            url = f"http://localhost:8000/?tkn={token}"

        return {
            "token": token,
            "url": url,
            "portForward": f"kubectl -n {self.namespace} port-forward svc/{names.vscode} 8000:8000",
            "host": host,
            "hostTaken": f"{spec['vscodeHost']} is already {taken}" if taken else "",
            "accessProblem": spec["accessProblem"],
        }

    def access_option_view(self, profile: dict) -> dict:
        """
        A profile's access option as its page shows it: its ``name`` (empty
        for none), its ``description``, ``own``: the name the profile
        gives itself (``spec.access``; empty for the chart's default), and
        ``problem``: what keeps it from having one, which leaves it no
        Ingress (``manifests.access_option``). Never the option's
        annotations: a member sees this.
        """
        spec = profile.get("spec") or {}
        option, problem = manifests.access_option(spec, self.defaults)

        return {
            "name": option.name if option else "",
            "description": option.description if option else "",
            "own": str(spec.get("access") or ""),
            "problem": problem,
        }

    def egress_view(self, profile: dict) -> list[dict]:
        """
        The egress options a profile names (``spec.egress``), as its page
        shows them, in its order: each it gets as ``egress_option_view``
        says it, with ``problem`` empty, and each it doesn't with
        ``problem`` saying why (``manifests.effective_egress``) and nothing
        else. Never an option's peers: a member sees this.
        """
        found, left_out = manifests.effective_egress(profile.get("spec") or {}, self.defaults)
        given = {option.name: option for option in found}

        views = []
        for name in manifests.chosen_egress(profile.get("spec") or {}):
            if name in given:
                views.append({**egress_option_view(given[name]), "problem": ""})
            else:
                views.append({"name": name, "description": "", "names": [], "ports": [], "problem": left_out[name]})

        return views

    @staticmethod
    def check_access_kept(asked: dict, written: dict) -> None:
        """
        Refuse (500) a write that gave a profile an access option (*asked*,
        its spec's part) the API server didn't keep (*written*, the object
        it answers with): its Profile CRD is older than the chart, and drops
        spec.access, so the profile would quietly get the default.
        """
        wanted = asked.get("access")
        kept = (written.get("spec") or {}).get("access")

        if wanted and kept != wanted:
            raise HttpError(500, f"access: {manifests.CRD_WITHOUT_ACCESS}; the profile was written without it")

    @staticmethod
    def check_env_from_kept(asked: dict, written: dict) -> None:
        """
        Refuse (500) a write that gave a profile Secrets for its VS Code
        container's environment (*asked*'s ``envFrom``) the API server
        didn't keep (*written*): its Profile CRD is older than the chart,
        and drops spec.envFrom, so the container would quietly go without
        them.
        """
        wanted = asked.get("envFrom")
        kept = (written.get("spec") or {}).get("envFrom")

        if wanted and kept != wanted:
            raise HttpError(500, f"envFrom: {manifests.CRD_WITHOUT_ENV_FROM}; the profile was written without it")

    @staticmethod
    def check_setup_kept(asked: dict, written: dict) -> None:
        """
        Refuse (500) a write that gave a profile a setup script (*asked*'s
        ``setup``) the API server didn't keep (*written*): its Profile CRD
        is older than the chart, and drops spec.setup, so the VS Code
        container would quietly start without running it.
        """
        wanted = asked.get("setup")
        kept = (written.get("spec") or {}).get("setup")

        if wanted and kept != wanted:
            raise HttpError(500, f"setup: {manifests.CRD_WITHOUT_SETUP}; the profile was written without it")

    @staticmethod
    def check_egress_kept(asked: dict, written: dict) -> None:
        """
        Refuse (500) a write that gave a profile egress options (*asked*'s
        ``egress``) the API server didn't keep (*written*): its Profile CRD
        is older than the chart, and drops spec.egress, so the profile
        would quietly be without them.
        """
        wanted = asked.get("egress")
        kept = (written.get("spec") or {}).get("egress")

        if wanted and kept != wanted:
            raise HttpError(500, f"egress: {manifests.CRD_WITHOUT_EGRESS}; the profile was written without it")

    def egress_names(self, value: object, kept: Sequence[str] = ()) -> Optional[list[str]]:
        """
        A profile's egress options from a request, as an admin picks them:
        a list of the chart's options by name, each once, in the order
        given; ``None``, which takes the field away, for an empty list or
        ``None``. 400 for anything else, or a name the chart doesn't have,
        but for one of *kept*, those the profile names already: the
        settings keep one the chart no longer has ticked (it is left out
        meanwhile) until an admin unticks it, and saving them changes
        nothing of it.
        """
        if value is None:
            return None
        if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
            raise HttpError(400, "egress is a list of this cluster's egress options, by name")
        if len(value) > MAX_EGRESS:
            raise HttpError(400, f"egress: at most {MAX_EGRESS} options")

        options = manifests.egress_options(self.chart_defaults)
        names = list(dict.fromkeys(name.strip() for name in value if name.strip()))

        for name in names:
            if name not in options and name not in kept:
                raise HttpError(
                    400,
                    f"egress: {name} isn't one of this cluster's egress options (the chart's profileDefaults.egress.options)",
                )

        return names or None

    def access_option_name(self, value: object) -> Optional[str]:
        """
        An access option's name from a request, as an admin picks it: one
        of the chart's options, or ``None`` when it is empty (the chart's
        default, or none). 400 for a name the chart doesn't have, which
        would leave the profile without Ingresses.
        """
        name = str(value or "").strip()
        if not name:
            return None

        if name not in manifests.access_options(self.chart_defaults):
            raise HttpError(
                400,
                f"access: {name} isn't one of this cluster's access options (the chart's profileDefaults.access.options)",
            )

        return name

    def extension_status(self, profile: dict) -> Optional[dict]:
        """
        How far a profile's VS Code container has got with its extensions
        (``extension_status_from_log``), from the end of its log; ``None``
        while it has no pod (suspended, or not created yet) or hasn't logged
        a pass yet.

        The pod is the StatefulSet's one, by name, so this is one small
        read, which the page's refresh can afford every time.
        """
        names = manifests.Names(profile["metadata"]["name"])
        log = self.k8s.logs(names.vscode_pod, "vscode", tail_lines=EXTENSION_LOG_LINES)

        return extension_status_from_log(log)

    def ingresses(self) -> list[dict]:
        """
        The namespace's Ingresses, as they are now.
        """
        return self.k8s.list(manifests.collection_path(self.namespace, manifests.OPTIONAL_KINDS["Ingress"], "Ingress"))

    def taken_hosts(self, profile: dict, all_forwards: bool) -> dict[str, str]:
        """
        The hosts *profile*'s forwards can't have (``manifests.taken_hosts``),
        from the namespace's profiles and Ingresses as they are now. With
        *all_forwards*, every other profile's forward hosts are taken, as an
        edit here is refused for a host anybody has; without, only those of
        the profiles made before it, as the operator decides.
        """
        profiles = self.k8s.list(profiles_path(self.namespace))

        return manifests.taken_hosts(profile, profiles, self.defaults, self.ingresses(), all_forwards)

    def forwards_view(self, profile: dict) -> list[dict]:
        """
        A profile's forwards, as its Forwards tab shows them: each one's
        ``name``, ``port``, ``source`` (``chart``, ``shared``, or ``profile``
        for one of its own), ``inheritedPort`` (the port an entry of its own
        replaces), ``enabled`` (false when it switched an inherited one
        off), ``host``, ``problem`` (why it isn't served, as the operator
        has it), ``url`` (empty when it isn't served, or the cluster serves
        no forwards), and ``portForward``: the kubectl command that reaches
        its port without an Ingress.

        The namespace's profiles and Ingresses are read only when a forward
        has a host to check.
        """
        forwards = manifests.effective_spec(profile, self.defaults)["forwards"]

        taken = {}
        if any(forward["host"] for forward in forwards):
            taken = self.taken_hosts(profile, all_forwards=False)

        pod = manifests.Names(profile["metadata"]["name"]).vscode_pod
        views = []

        for forward in manifests.forward_states(forwards, taken):
            served = forward["host"] and not forward["problem"]
            port = manifests.forward_port(forward["port"])

            port_forward = ""
            if port is not None:
                port_forward = f"kubectl -n {self.namespace} port-forward pod/{pod} {port}:{port}"

            url = f"https://{forward['host']}/" if served else ""
            views.append({**forward, "url": url, "portForward": port_forward})

        return views

    @staticmethod
    def check_op(data: dict) -> tuple[str, str, str]:
        """
        The operation, entry and flag of an allowlist edit, validated once up front.
        """
        op = data.get("op")
        entry = str(data.get("entry") or "").strip().lower()
        flag = str(data.get("flag") or "")

        if op not in OPS:
            raise HttpError(400, "op must be add, remove, enable or disable")
        if not entry:
            raise HttpError(400, "entry is required")
        if flag not in allowlist.FLAGS:
            raise HttpError(400, "flag must be rw, ssh or nothing")

        # github:OWNER/REPO is taken too: allow writes its two entries.
        if op == "add":
            problem = allowlist.allow_problem(entry, flag)
            if problem:
                raise HttpError(400, problem)

        return op, entry, flag

    def apply_op(self, text: str, data: dict, languages: list[str]) -> str:
        """
        One allowlist edit applied to a profile's own allowlist (*text*), in a
        profile with *languages*, with the CLI's rules: a provided entry (the
        cluster's shared ones included) is switched off and on with an
        ``off`` line, and can't be deleted.
        """
        op, entry, flag = self.check_op(data)
        ssh = flag == "ssh"
        inherited = self.shared_allowlists()

        try:
            if op == "add":
                return allowlist.allow(text, entry, flag, languages, inherited)[0]
            if op == "remove":
                return allowlist.delete(text, entry, ssh, languages, inherited)[0]
            return allowlist.switch(text, entry, op == "enable", ssh, languages, inherited)[0]

        except allowlist.AllowlistError as error:
            raise HttpError(400, str(error)) from error

    @staticmethod
    def host_name(value: object) -> str:
        """
        An Ingress host name from a form field; empty means none.
        """
        host = str(value or "").strip().lower()
        if host and not HOST_OK.match(host):
            raise HttpError(400, "vscodeHost: a host name such as team-a.code.example.com (no scheme, path or port)")

        return host

    def host_template(self) -> str:
        """
        The chart's profileDefaults.vscodeHostTemplate; empty without one.
        """
        return str((self.chart_defaults or {}).get("vscodeHostTemplate") or "")

    def forward_template(self) -> str:
        """
        The chart's profileDefaults.forwardHostTemplate; empty while the
        cluster serves no forwards.
        """
        return str((self.chart_defaults or {}).get("forwardHostTemplate") or "")

    def own_host(self, value: object) -> str:
        """
        A profile's own Ingress host from a form field (``host_name``),
        refused while the chart's template names every profile's; clearing
        it is always allowed.
        """
        host = self.host_name(value)
        if host and self.host_template():
            raise HttpError(400, HOST_FROM_TEMPLATE)

        return host

    @staticmethod
    def volume_size(volume: str, value: object) -> str:
        """
        A volume size from a form field, as a Kubernetes quantity.

        The operator compares sizes to grow volumes; one it can't read
        (``50GB``) would put the profile in Error, so it is refused here.
        """
        size = str(value).strip()
        if not manifests.is_quantity(size):
            raise HttpError(400, f"{volume} size: a size such as 20Gi or 500Mi")

        return size

    @staticmethod
    def prune_hours(value: object) -> Optional[int]:
        """
        After how many hours the Docker sidecar cleans up its daemon's
        unused images and build cache, from a request's
        ``docker.pruneHours``: a whole number from 0 (never) to
        ``prune.MAX_HOURS``, or ``None`` for the chart's default.

        The CRD takes a number: text, "24" too, is refused, and so is a
        bool. JSON has one kind of number, so 24.0 is 24.
        """
        if value is None:
            return None

        hours = None if isinstance(value, str) else prune.hours_value(value)
        if hours is None:
            raise HttpError(400, PRUNE_HOURS_RULE)

        return hours

    def prune_view(self, effective: dict) -> dict:
        """
        The Docker sidecar's clean-up of unused images and build cache, in
        the terms of the CLI's ``hardcode --json docker prune``: the
        ``hours`` in effect (0: never), the ``default`` a profile without
        hours of its own takes (the chart's
        ``profileDefaults.docker.pruneHours``), and the setting in
        ``words``, the same in the command, the app and here.
        """
        hours = effective["docker"]["pruneHours"]

        return {
            "hours": hours,
            "default": manifests.prune_hours({}, self.defaults),
            "words": prune.words(hours),
        }

    @staticmethod
    def versioned(profile: dict, patch: dict) -> dict:
        """
        *patch*, made conditional: the API server refuses it (409) if the
        profile changed since it was read.
        """
        version = profile["metadata"].get("resourceVersion")
        return {**patch, "metadata": {"resourceVersion": version}} if version else patch

    @staticmethod
    def check_version(profile: dict, data: dict) -> None:
        """
        Refuse (409) a whole-document edit made on an older spec.

        The text editor and the settings form name the spec's version (its
        generation) they were opened at. If the spec moved since, the form is
        stale and must be reloaded rather than overwrite what happened
        meanwhile. The operator's status writes don't move the generation,
        so they don't count.
        """
        opened_at = data.get("version")
        if opened_at and str(opened_at) != str(profile["metadata"].get("generation")):
            raise HttpError(409, "the profile changed since you opened it; reload and try again")

    @staticmethod
    def language_keys(value: object) -> list[str]:
        """
        The languages and tools a request names, as catalogue keys (``js`` is
        ``node``), in catalogue order and without repeats; 400 for anything
        else.
        """
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise HttpError(400, f"languages: a list of language keys, from: {', '.join(langs.LANGS)}")

        try:
            named = {langs.normalise(item) for item in value}
        except langs.LangError as error:
            raise HttpError(400, f"languages: {error}") from error

        return [key for key in langs.LANGS if key in named]

    def editable_spec(self, data: dict) -> dict:
        """
        The settings a PATCH may change, validated: the fields of
        EDITABLE_FIELDS that *data* has, with empty values meaning "inherit".
        """
        spec: dict = {key: data[key] for key in EDITABLE_FIELDS if key in data}

        if "suspended" in spec:
            spec["suspended"] = bool(spec["suspended"])

        # An empty image or host means "inherit": None removes the field.
        if "image" in spec:
            spec["image"] = str(spec["image"] or "").strip() or None
        if "vscodeHost" in spec:
            spec["vscodeHost"] = self.own_host(spec["vscodeHost"]) or None

        # An empty size means "inherit" too, and is left alone.
        for volume in SIZED_VOLUMES:
            settings = spec.get(volume)
            if isinstance(settings, dict) and settings.get("size"):
                settings["size"] = self.volume_size(volume, settings["size"])

        # The Docker sidecar's clean-up, merged into its block as the other
        # fields are: None removes the profile's own hours, and the chart's
        # apply again.
        docker = spec.get("docker")
        if isinstance(docker, dict) and "pruneHours" in docker:
            docker["pruneHours"] = self.prune_hours(docker["pruneHours"])

        # The Secrets the VS Code container takes its environment from, by
        # name: the operator checks each one's label, and nothing here
        # reads them.
        if "envFrom" in spec:
            spec["envFrom"] = self.env_from(spec["envFrom"])

        # The setup script, as bash will read it.
        if "setup" in spec:
            spec["setup"] = self.setup_script(spec["setup"])

        # The whole allowlist, as the text editor sends it: a github:OWNER/REPO
        # line is written as its two entries, as the form's Add writes them.
        if "allowlist" in spec:
            try:
                spec["allowlist"] = allowlist.expand_github(_with_newline(str(spec["allowlist"] or "")))
            except allowlist.AllowlistError as error:
                raise HttpError(400, f"invalid entry: {error}") from error

            invalid = next((entry for entry in allowlist.parse(spec["allowlist"]) if entry.invalid), None)
            if invalid:
                raise HttpError(400, f"invalid entry: {invalid.entry}")

        return spec

    @staticmethod
    def env_from(value: object) -> Optional[list[dict]]:
        """
        The Secrets a PATCH gives the VS Code container its environment
        from (``envFrom``), as the spec has them: a list of ``{secret:
        <name>}``, each a Secret's name, and each once; ``None``, which
        takes the field away, for an empty list or ``None``. 400 for
        anything else.

        The Secrets aren't looked at here, let alone read: the operator
        checks each one's label (``manifests.check_env_from_secret``) by
        its metadata alone.
        """
        if value is None:
            return None
        if not isinstance(value, list):
            raise HttpError(400, ENV_FROM_SHAPE)
        if len(value) > MAX_ENV_FROM:
            raise HttpError(400, f"envFrom: at most {MAX_ENV_FROM} Secrets")

        names: list[str] = []
        for item in value:
            if not isinstance(item, dict) or set(item) != {"secret"}:
                raise HttpError(400, ENV_FROM_SHAPE)

            name = item["secret"]
            if not manifests.is_secret_name(name):
                raise HttpError(400, f"envFrom: {json.dumps(name)} isn't a Secret's name: {SECRET_NAME_RULE}")
            if name in names:
                raise HttpError(400, f"envFrom names the Secret {name} twice")

            names.append(name)

        return [{"secret": name} for name in names] or None

    @staticmethod
    def setup_script(value: object) -> Optional[str]:
        """
        A profile's setup script from a PATCH (``setup``), as the spec keeps
        it: the text, with Windows' line endings made bash's (a carriage
        return would end every command's last word); ``None``, which takes
        the field away, for an empty or blank text or ``None``. 400 for
        anything but text, or for one longer than the CRD takes
        (``manifests.SETUP_MAX`` characters).
        """
        if value is None:
            return None
        if not isinstance(value, str):
            raise HttpError(400, SETUP_SHAPE)

        script = value.replace("\r\n", "\n")
        if not script.strip():
            return None
        if len(script) > manifests.SETUP_MAX:
            raise HttpError(400, f"setup: a setup script is at most {manifests.SETUP_MAX} characters")

        return script

    @staticmethod
    def memory_limits_asked(data: dict) -> dict:
        """
        The memory limits a PATCH asks for (``memoryLimit``): a container's
        key (``vscode``, ``docker``) and a size, or ``None`` for no limit;
        ``{}`` when it asks for none. 400 for anything else, and for one
        asked with the whole resources block it is in.
        """
        asked = data.get("memoryLimit")
        if asked is None:
            return {}

        if not isinstance(asked, dict) or not set(asked) <= set(MEMORY_LIMITS):
            raise HttpError(
                400, 'memoryLimit: {"vscode": a size such as 16Gi, or null for no limit; "docker": the same}'
            )

        for container in asked:
            key = MEMORY_LIMITS[container][0]
            if key in data:
                raise HttpError(400, f"{key} and memoryLimit.{container}: change one or the other")

        return asked

    def memory_limit(self, name: str, value: object, block: dict) -> Optional[str]:
        """
        A container's new memory limit, checked: a Kubernetes quantity of at
        least the CLI's smallest (``limits.MIN_MEMORY``) and no less than
        the memory the container asks for (its *block*'s request), which
        Kubernetes refuses; or ``None``, no limit, which only a chart that
        switched its built-in resources off allows (while they are on, the
        operator would put one back).
        """
        if value is None or str(value).strip() == "":
            if manifests.built_in_resources(self.defaults):
                raise HttpError(
                    400,
                    f"{name}: the cluster's chart gives every container a memory limit "
                    "(profileDefaults.builtInResources), so it can't have none",
                )
            return None

        size = str(value).strip()
        if not manifests.is_quantity(size):
            raise HttpError(400, f"{name}'s memory limit: a size such as 16Gi or 1536Mi")
        if manifests.quantity_bytes(size) < limits.MIN_MEMORY:
            raise HttpError(400, f"{name}'s memory limit: at least 512Mi, or the container can't start")

        request = self.block_memory(block, "requests")
        if request and manifests.quantity_bytes(size) < manifests.quantity_bytes(request):
            raise HttpError(
                400,
                f"{name}'s memory limit: {size} is less than the {request} it asks for (its memory request), "
                "which Kubernetes refuses",
            )

        return size

    def memory_limit_patch(self, profile: dict, asked: dict) -> dict:
        """
        The spec patch that gives the containers *asked* names
        (``memory_limits_asked``) their new memory limit, and nothing else.

        A profile with a resources block of its own has its memory limit
        changed in it, a JSON merge patch on ``limits.memory`` that keeps
        the rest of the block. One without gets one: the block its
        container has now (the chart's, or the operator's own), with the new
        limit. A limit alone would go without the requests the block had,
        and Kubernetes would take the limit for the request, so that a pod
        whose limit was raised could find no node with that much free.
        A container that has the limit asked for already is left out.
        """
        spec = profile.get("spec") or {}
        effective = manifests.effective_spec(profile, self.defaults)
        patch: dict = {}

        for container, value in asked.items():
            key, name = MEMORY_LIMITS[container]
            block = effective[key]
            limit = self.memory_limit(name, value, block)

            current = self.block_memory(block, "limits")
            if limit is None and current is None:
                continue
            if limit and current and manifests.quantity_bytes(limit) == manifests.quantity_bytes(current):
                continue

            if isinstance(spec.get(key), dict):
                patch[key] = {"limits": {"memory": limit}}
                continue

            own = copy.deepcopy(block)
            if not isinstance(own.get("limits"), dict):
                own["limits"] = {}

            if limit is None:
                own["limits"].pop("memory", None)
            else:
                own["limits"]["memory"] = limit

            patch[key] = own

        return patch

    @staticmethod
    def block_memory(block: dict, part: str) -> Optional[str]:
        """
        A resources block's memory request or limit (*part*: ``requests``,
        ``limits``); ``None`` when it has none, or one that isn't a quantity
        the operator can read.
        """
        values = block.get(part)
        memory = str(values.get("memory") or "") if isinstance(values, dict) else ""

        return memory if manifests.is_quantity(memory) else None

    @staticmethod
    def extension_edit(op: str, extension_id: str, spec: dict) -> tuple[Optional[list[str]], str]:
        """
        A profile's own extensions after one edit, and what to say about it;
        ``None`` instead of the list when nothing changes.

        Adding one the VS Code container already gets (every one's, or one of
        its languages') changes nothing. Removing one of those is refused:
        switching the language off is what removes it. The words are the
        CLI's.
        """
        extras = spec["extensions"]
        provider = langs.provider(extension_id, spec["languages"])

        if op == "add":
            if provider:
                return None, f"{extension_id} already comes with {provider}"
            if extension_id in extras:
                return None, f"{extension_id} is already added"
            if len(extras) >= MAX_EXTENSIONS:
                raise HttpError(400, f"a profile has at most {MAX_EXTENSIONS} extensions of its own; remove one first")

            return [*extras, extension_id], f"added extension {extension_id}"

        if extension_id in extras:
            return [extra for extra in extras if extra != extension_id], f"removed extension {extension_id}"

        refusal = langs.removal_refusal(extension_id, spec["languages"])
        raise HttpError(400, refusal or f"{extension_id} isn't one of this profile's extensions")

    def languages_of(self, profile: dict) -> list[str]:
        """
        The languages and tools a profile has on: its own, or the defaults.
        """
        return manifests.effective_languages(profile.get("spec") or {}, self.defaults)

    @staticmethod
    def bad_forward_host(profile: str, forward: str, host: str, problem: str) -> HttpError:
        """
        The refusal (400) of a forward whose host, as the chart's
        forwardHostTemplate makes it, isn't a host name.
        """
        return HttpError(
            400,
            f"name: this cluster's host for forward {forward} of {profile} would be {host}, "
            f"which isn't a host name ({problem}); choose a shorter name",
        )

    def check_forward_hosts(self, profile: dict) -> None:
        """
        Refuse (400) a new *profile* whose name the chart's
        forwardHostTemplate makes no host name of, for a forward it would
        have: the chart's, or an admin's copy's.
        """
        template = self.forward_template()
        if not template:
            return

        name = profile["metadata"]["name"]
        for forward in manifests.effective_forwards(profile, self.defaults):
            if not manifests.FORWARD_NAME.match(forward["name"]):
                continue

            host, problem = manifests.templated_host(template, name, forward["name"])
            if problem:
                raise self.bad_forward_host(name, forward["name"], host, problem)

    def check_forward_op(self, data: dict, ops: tuple[str, ...]) -> tuple[str, str, Optional[int]]:
        """
        The operation, the forward's name and its port of a forward edit,
        validated once up front: one of *ops*, a forward's name, and to add
        one, a port a forward may have, on a cluster that serves forwards.
        The port is ``None`` for anything but ``add``.
        """
        op = data.get("op")
        forward = str(data.get("name") or "").strip().lower()

        if op not in ops:
            listed = ", ".join(ops[:-1])
            raise HttpError(400, f"op must be {listed} or {ops[-1]}")
        if not manifests.FORWARD_NAME.match(forward):
            raise HttpError(400, f"name: {manifests.FORWARD_NAME_RULE}")

        if op != "add":
            return op, forward, None

        if not self.forward_template():
            raise HttpError(400, manifests.FORWARDS_OFF)

        port = manifests.forward_port(data.get("port"))
        if port is None:
            raise HttpError(400, "port: a number from 1 to 65535")
        if port in manifests.RESERVED_PORTS:
            raise HttpError(400, f"port: {port} is {manifests.RESERVED_PORTS[port]}")

        return op, forward, port

    def checked_forward_url(self, profile: dict, forward: str) -> str:
        """
        The address the forward called *forward* of *profile* gets, once its
        host is checked: a host name, and nobody else's (another profile's
        VS Code host or forward, another Ingress in the namespace). Refused
        here, where the admin sees it, rather than only in the profile's
        status.
        """
        name = profile["metadata"]["name"]

        host, problem = manifests.templated_host(self.forward_template(), name, forward)
        if problem:
            raise self.bad_forward_host(name, forward, host, problem)

        taken = self.taken_hosts(profile, all_forwards=True)
        if host in taken:
            raise HttpError(409, f"name: {host} is already {taken[host]}; choose another name")

        return f"https://{host}/"

    def forward_edit(
        self,
        op: str,
        forward: str,
        port: Optional[int],
        profile: dict,
    ) -> tuple[Optional[list[dict]], str]:
        """
        A profile's own forwards (``spec.forwards``) after one edit, and what
        to say about it; ``None`` instead of the list when nothing changes.

        ``add`` gives a forward a port: a new one of the profile's own, or
        one it inherits (the chart's, or the cluster's shared list's) moved
        by an entry of the profile's, and back to the inherited port by
        taking that entry away. ``disable`` switches an inherited one off
        (``{name, enabled: false}``), and ``enable`` back on. ``remove`` takes
        one of the profile's own away, or its entry for an inherited one;
        an inherited one itself is switched off, not removed. Adding or
        switching one on checks its host (``checked_forward_url``).
        """
        spec = profile.get("spec") or {}
        own = [dict(item) for item in spec.get("forwards") or [] if isinstance(item, dict)]
        mine = next((item for item in own if item.get("name") == forward), None)
        others = [item for item in own if item.get("name") != forward]

        effective = manifests.effective_spec(profile, self.defaults)["forwards"]
        current = next((item for item in effective if item["name"] == forward), None)

        # The forward this profile inherits by the name, if any: its port,
        # and where it comes from, in words.
        inherited = next(
            (item for item in manifests.inherited_forwards(self.defaults) if item["name"] == forward), None
        )
        inherited_port = manifests.forward_port(inherited["port"]) if inherited else None
        origin = FORWARD_ORIGINS[inherited["source"]] if inherited else ""
        switched_off = bool(mine and mine.get("enabled") is False)

        if op == "remove":
            if mine is None and inherited:
                raise HttpError(400, f"{forward} comes with every profile ({origin}): switch it off instead")
            if mine is None:
                raise HttpError(400, f"{forward} isn't one of this profile's forwards")
            if inherited and switched_off:
                return others, f"switched forward {forward} back on, on port {inherited_port}"
            if inherited:
                return others, f"forward {forward} is back on port {inherited_port} ({origin})"

            return others, f"removed forward {forward}"

        if op in ("enable", "disable") and not inherited:
            if current:
                raise HttpError(400, f"{forward} is this profile's own: remove it instead")
            raise HttpError(400, f"{forward} isn't one of this profile's forwards")

        if op == "disable":
            if switched_off:
                return None, f"forward {forward} is already switched off"

            updated = [*others, {"name": forward, "enabled": False}]
            return updated, f"switched forward {forward} off"

        if op == "enable":
            if not switched_off:
                return None, f"forward {forward} is already on"

            url = self.checked_forward_url(profile, forward)
            return others, f"switched forward {forward} back on: {url}"

        if current and current["enabled"] and current["port"] == port:
            return None, f"forward {forward} is already on port {port}"

        url = self.checked_forward_url(profile, forward)

        if inherited and port == inherited_port:
            return others, f"forward {forward} is back on port {port} ({origin}): {url}"

        if mine is None and len(own) >= MAX_FORWARDS:
            raise HttpError(400, f"a profile has at most {MAX_FORWARDS} forwards of its own; remove one first")

        # An entry of its own keeps its place in the list; a new one goes last.
        entry = {"name": forward, "port": port}
        if mine is None:
            updated = [*own, entry]
        else:
            updated = [entry if item.get("name") == forward else item for item in own]

        if current:
            return updated, f"forward {forward} moved to port {port}: {url}"

        return updated, f"added forward {forward} on port {port}: {url}"

    def patch_forwards(self, name: str, op: str, forward: str, port: Optional[int]) -> tuple[bool, str]:
        """
        One forward edit (``forward_edit``) made on a profile: whether
        anything changed, and what to say about it. Read, edit, and write
        conditionally on the version read; when another edit landed in
        between, read again and edit on top of it.
        """
        for attempt in range(PATCH_RETRIES):
            profile = self.get_profile(name)

            updated, message = self.forward_edit(op, forward, port, profile)
            if updated is None:
                return False, message

            # None removes the field: a profile with no forwards of its own.
            patch = {"spec": {"forwards": updated or None}}

            try:
                self.k8s.merge_patch(self.profile_path(name), self.versioned(profile, patch))
                return True, message
            except ApiError as error:
                if error.status != 409 or attempt == PATCH_RETRIES - 1:
                    raise

        raise HttpError(409, "the profile changed meanwhile; try again")  # pragma: no cover

    def patch_allowlist(self, name: str, data: dict, check: Optional[Callable[[dict], None]] = None) -> bool:
        """
        Apply one edit to a profile's allowlist; whether anything changed.
        *check* is ``patch_allowlist_text``'s.
        """
        return self.patch_allowlist_text(
            name,
            lambda current, profile: self.apply_op(current, data, self.languages_of(profile)),
            check,
        )

    def member_edit(
        self,
        user: dict,
        profile: dict,
        edit: Callable[[str, dict], str],
        change: dict,
        reason: object,
    ) -> tuple[dict, int]:
        """
        A member's edit of a profile's own allowlist (*edit*, as
        ``patch_allowlist_text`` takes it), as their rights have it: the
        answer, and its status.

        With no allowlist rights, it is refused. An edit that would let the
        sandbox do more (``opened_by``) needs the right to each thing it
        opens; with ``edit`` it is made, and with ``ask`` it becomes a
        request (*change*: what an admin's approval does), unless it would
        change nothing. One that only takes something away is made.

        In declarative mode nothing is made: an edit that would open
        something becomes a request with either right, and any other is
        refused (``patch_allowlist_text``).
        """
        rights = rights_of(user)
        if rights["allowlist"] == "none":
            raise HttpError(403, NO_ALLOWLIST_RIGHTS)

        name = profile["metadata"]["name"]

        current = (profile.get("spec") or {}).get("allowlist") or ""
        updated = edit(current, profile)
        opened = self.opened_by(current, updated, self.languages_of(profile), self.shared_allowlists())
        self.check_opening(rights, opened)

        if updated == current:
            return {"changed": False}, 200

        if opened and (rights["allowlist"] == "ask" or self.declarative):
            return self.ask(user, {**change, "profile": name, "access": self.access_of(opened)}, reason)

        def checked(latest_text: str, latest: dict) -> str:
            # The edit is made on the text as it is by then, which another
            # edit may have moved on: checked again on that.
            made = edit(latest_text, latest)
            opens = self.opened_by(latest_text, made, self.languages_of(latest), self.shared_allowlists())
            self.check_opening(rights, opens)

            if opens and rights["allowlist"] == "ask":
                raise HttpError(409, "the allowlist changed meanwhile; try again")

            return made

        return {"changed": self.patch_allowlist_text(name, checked, lambda latest: self.check_use(user, latest))}, 200

    def ask(self, user: dict, change: dict, reason: object) -> tuple[dict, int]:
        """
        A member's request for *change*, made (or the one waiting for the
        same change), with an email to every admin about a new one: the
        answer, and its status (202: accepted, for an admin to decide).
        """
        try:
            request, new = self.approvals.ask({**change, "by": user["email"]}, str(reason or ""))
        except ApprovalError as error:
            raise HttpError(400, str(error)) from error

        if new:
            admins = [admin["email"] for admin in self.users.admins()]
            self.mailer.request_made(request, admins, self.portal_url, self.declarative)

        return {"changed": False, "requested": True, "request": request}, 202

    def patch_allowlist_text(
        self,
        name: str,
        edit: Callable[[str, dict], str],
        check: Optional[Callable[[dict], None]] = None,
    ) -> bool:
        """
        Apply *edit* (given the allowlist's text and the profile) to a
        profile's allowlist; whether anything changed. *check*, when given,
        refuses a snapshot the edit mustn't be made on (by raising): every
        snapshot read is checked, the one the write is made on included.

        Read, edit, and write conditionally on the version read. If another
        edit landed in between, read again and apply ours on top of it, so
        neither is lost. In declarative mode an edit that would change the
        allowlist is refused (``check_spec_write``): every edit of a
        profile's allowlist is made here.
        """
        for attempt in range(PATCH_RETRIES):
            profile = self.get_profile(name)
            if check:
                check(profile)

            current = (profile.get("spec") or {}).get("allowlist") or ""

            updated = edit(current, profile)
            if updated == current:
                return False

            self.check_spec_write()

            try:
                self.k8s.merge_patch(self.profile_path(name), self.versioned(profile, {"spec": {"allowlist": updated}}))
                return True
            except ApiError as error:
                if error.status != 409 or attempt == PATCH_RETRIES - 1:
                    raise

        return False  # pragma: no cover - the loop returns or raises

    def restarting(self, restarts: list[str], profile: Optional[dict] = None) -> dict:
        """
        What the answer to a change says of the pods it restarts: the
        components (*restarts*), and when, ``operator.QUIET_SECONDS`` from
        now, in seconds since the epoch as the page's clock counts them (the
        operator holds every change that long after the last); nothing when
        none does. Not VS Code while *profile* is suspended: it has no pod.
        """
        if profile is not None and manifests.effective_spec(profile, self.defaults)["suspended"]:
            restarts = [component for component in restarts if component != "vscode"]

        if not restarts:
            return {}

        now = self.clock() if self.clock else time.time()
        return {"restarts": restarts, "due": now + operator.QUIET_SECONDS}

    def respond(self, payload: Any, status: int = 200, cookie: Optional[str] = None):
        """
        A JSON response; with *cookie*, the session cookie set (or, when it
        is empty, deleted).
        """
        response = jsonify(payload)
        response.status_code = status

        if cookie is not None:
            # HTTPS to the admin itself, or to a proxy in front of it that
            # says so (X-Forwarded-Proto).
            over_https = request.is_secure or request.headers.get("X-Forwarded-Proto") == "https"
            secure = self.cookie_secure == "always" or (self.cookie_secure == "auto" and over_https)

            if cookie:
                response.set_cookie("hc_session", cookie, httponly=True, samesite="Strict", secure=secure, path="/")
            else:
                response.delete_cookie("hc_session", path="/")

        return response

    # -- plumbing --------------------------------------------------------------

    def guard(self) -> None:
        """
        Before every request: find the session, and refuse writes that don't
        come from the admin's own page.
        """
        # The page's background refresh doesn't count as activity: a tab left
        # open still reaches the idle timeout.
        polled = request.headers.get(POLL_HEADER) == "1"

        g.session_id = request.cookies.get("hc_session", "")
        g.session = self.sessions.get(g.session_id, touch=not polled)
        g.ip = self.client_ip()

        if request.method not in WRITES or not request.path.startswith("/api/"):
            return

        # Writes come from this page only: the same origin, and a JSON body,
        # which a plain HTML form can't send. (SameSite cookies alone don't
        # keep out a sibling subdomain, which a sandbox's Ingress may well be.)
        origin = request.headers.get("Origin")
        if origin and urlsplit(origin).netloc.lower() != request.host.lower():
            raise HttpError(403, "cross-origin request refused")

        if request.headers.get("Sec-Fetch-Site", "").lower() in ("cross-site", "same-site"):
            raise HttpError(403, "cross-site request refused")

        if not request.is_json:
            raise HttpError(415, "JSON body required")

        # In declarative mode, a write of a profile's spec or of the shared
        # lists is refused whoever asks, once they are signed in.
        if self.declarative and request.endpoint in SPEC_WRITES:
            self.require("full")
            self.check_spec_write()

    def check_spec_write(self) -> None:
        """
        Refuse (403) a write of a Profile's spec, or of the cluster's shared
        lists, in declarative mode: the chart's values are their only
        source, and a write here would last until the next deploy put the
        chart's back, or, for a field the chart doesn't give, for ever.
        """
        if self.declarative:
            raise HttpError(403, DECLARATIVE_REFUSAL)

    @staticmethod
    def headers(response):
        """
        After every request: no caching of API answers, and a page that can't
        be framed or load anything from elsewhere.
        """
        response.headers["Cache-Control"] = "no-store" if request.path.startswith("/api/") else "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"

        if response.mimetype == "text/html":
            response.headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
            response.headers["X-Frame-Options"] = "DENY"

        return response

    def http_error(self, error: HttpError):
        return self.respond({"error": str(error)}, error.status)

    def auth_error(self, error: AuthError):
        return self.respond({"error": str(error)}, 400)

    def store_conflict(self, error: StoreConflict):
        return self.respond({"error": "the admin list changed meanwhile; try again"}, 409)

    def too_large(self, error: RequestEntityTooLarge):
        """
        A request body over ``MAX_BODY_BYTES``, refused before it is read.
        """
        limit = MAX_BODY_BYTES // 1024
        return self.respond({"error": f"the request is too large: at most {limit} KiB"}, 413)

    def api_error(self, error: ApiError):
        """
        A Kubernetes API failure: a conflict is the client's to retry, anything
        else is ours, and logged.
        """
        status = 409 if error.status == 409 else 500
        if status == 500:
            self.app.logger.error("%s %s: %s", request.method, request.path, error)

        return self.respond({"error": str(error)}, status)

    # -- the page --------------------------------------------------------------

    def healthz(self):
        return self.respond({"ok": True})

    def index(self):
        return send_file(WEB / "index.html")

    def app_js(self):
        return send_file(WEB / "app.js")

    def admin_css(self):
        return send_file(WEB / "admin.css")

    def base_css(self):
        """
        The desktop app's stylesheet, which the admin page shares: copied into
        the image, or straight from the checkout.
        """
        copied = WEB / "base.css"
        return send_file(copied if copied.exists() else REPO / "app" / "src" / "styles.css")

    def icon(self):
        copied = WEB / "icon.png"
        return send_file(copied if copied.exists() else REPO / "assets" / "hardcode-128.png")

    # -- signing in ------------------------------------------------------------

    def login(self):
        """
        The first factor: email and password. Answers with what comes next,
        a code or (the first time) TOTP enrolment.
        """
        data = self.body()
        email = canonical(data.get("email"))
        password = str(data.get("password") or "")
        key = f"{g.ip}|{email}"

        if self.throttle.blocked(key) or self.account_throttle.blocked(email):
            raise HttpError(429, "too many attempts; try again later")

        user = self.users.find(email)

        # The check runs before the existence test: an unknown address costs
        # the same scrypt as a wrong password, so the response time doesn't
        # say which addresses exist.
        matched = check_password(password, user or DUMMY_USER)
        if not user or not matched:
            self.throttle.fail(key)
            self.account_throttle.fail(email)
            raise HttpError(401, "wrong email or password")

        self.throttle.clear(key)
        self.account_throttle.clear(email)

        session_id = self.sessions.create(user["email"], "password", int(user.get("sessionVersion", 0)))

        payload: dict = {"next": "totp" if user.get("totpEnrolled") else "enrol"}
        if not user.get("totpEnrolled"):
            url = totp.otpauth_url(user["totpSecret"], user["email"])
            payload.update(otpauth=url, secret=user["totpSecret"], qr=qr_data_url(url))

        return self.respond(payload, cookie=session_id)

    def second_factor(self):
        """
        The second factor: a TOTP code, good once.
        """
        user = self.require("password")
        email = user["email"]

        if self.code_throttle.blocked(email):
            self.sessions.destroy(g.session_id)
            raise HttpError(429, "too many wrong codes for this account; try again later")

        now = self.clock() if self.clock else None
        step = totp.matching_step(user["totpSecret"], str(self.body().get("code") or ""), now)

        if step is not None:
            try:
                # Checked and recorded in one write: a code is good once
                # (RFC 6238, section 5.2), even when two requests carry it at
                # the same moment.
                self.users.consume_totp_step(email, step, g.session.version)
            except AuthError:
                step = None

        if step is None:
            self.code_throttle.fail(email)

            if self.sessions.fail(g.session_id) >= MAX_CODE_ATTEMPTS:
                self.sessions.destroy(g.session_id)
                raise HttpError(401, "too many wrong codes; sign in again")

            raise HttpError(401, "wrong code")

        self.code_throttle.clear(email)
        self.sessions.upgrade(g.session_id, "full")

        return self.respond({"ok": True, "email": email})

    def logout(self):
        self.sessions.destroy(g.session_id)
        return self.respond({"ok": True}, cookie="")

    def me(self):
        """
        Who is signed in, and as what; ``null`` when nobody is. A member's
        rights come with it, and for everyone whether new requests are
        emailed to the admins, the chart's vscodeHostTemplate (empty
        without one), which names every profile's VS Code host, its
        forwardHostTemplate, which names every forward's (empty: the
        cluster serves none), and whether the profiles are defined by the
        deployment (``declarative``). An admin's has the chart's access
        options (``accessOptions``: each one's name and description, never
        its annotations), the default one's name (``accessDefault``), what
        keeps every profile from having one (``crdProblem``: a CRD that
        can't keep spec.access; ``""`` when nothing does), and the chart's
        egress options (``egressOptions``: ``egress_option_view``'s, never
        their peers).
        """
        try:
            user = self.require("full")
        except HttpError:
            return self.respond(None)

        admin = is_admin(user)
        options = [
            {"name": option.name, "description": option.description}
            for option in manifests.access_options(self.chart_defaults).values()
        ]
        egress = [egress_option_view(option) for option in manifests.egress_options(self.chart_defaults).values()]

        return self.respond(
            {
                "email": user["email"],
                "namespace": self.namespace,
                "role": "admin" if admin else MEMBER,
                "rights": None if admin else rights_of(user),
                "mail": self.mailer.enabled,
                "vscodeHostTemplate": self.host_template(),
                "forwardHostTemplate": self.forward_template(),
                "declarative": self.declarative,
                "accessOptions": options if admin else None,
                "accessDefault": manifests.access_default(self.chart_defaults) if admin else None,
                "crdProblem": self.crd_problem() if admin else None,
                "egressOptions": egress if admin else None,
            }
        )

    # -- profiles --------------------------------------------------------------

    def list_profiles(self):
        """
        The profiles: every one for an admin, a member's own for a member.
        """
        user = self.require("full")
        profiles = self.k8s.list(profiles_path(self.namespace))

        return self.respond([self.summarise(profile) for profile in profiles if self.may_use(user, profile)])

    def template(self):
        self.require("full")
        return self.respond({"allowlist": _template_allowlist(self.template_allowlist)})

    def languages(self):
        """
        The catalogue: every language a profile can be built around, then
        the tools, each with the allowlist entries it opens and the VS Code
        extensions it brings.
        """
        self.require("full")
        return self.respond([catalogue_entry(lang) for lang in langs.CATALOGUE])

    def create_profile(self):
        """
        A new profile: from the template, or a copy of another profile.

        With ``languages``, the profile is built around those. Without, a
        copy keeps its source's, and a profile from the template has none of
        its own: it gets the chart's default, or every one. Its allowlist is
        the template's, or the copy's: the profile's own entries, and the
        provided ones it switches off; the provided entries follow its
        languages by themselves.

        An admin may give it an ``owner``, an account's email, an
        ``access`` option (``access_option_name``) and ``egress`` options
        (``egress_names``); a copy never takes its source's, so that an
        empty choice is the chart's default, as the dialog says, and its
        direct paths are the ones the dialog shows chosen, nor its
        ``envFrom``, whose Secrets are labelled for the source alone; it
        takes the rest of its source's spec, its ``setup`` script
        included. A member's is their own, and only as many as their
        rights allow; they copy only their own profiles, and only what they
        may set themselves (``MEMBER_COPIED``: not the setup script), and
        can't give it an image, a host, an owner, an access option or
        egress options.

        With the chart's host templates, a name they make no host name of is
        refused: its VS Code host, or a forward's it would have (the chart's,
        or an admin's copy's); and one whose VS Code host another Ingress in
        the namespace serves (409).
        """
        user = self.require("full")
        admin = is_admin(user)
        data = self.body()

        if not admin:
            for field, words in ADMIN_ONLY_ON_CREATE.items():
                if data.get(field):
                    raise HttpError(403, f"only an admin can set {words}")

        name = str(data.get("name") or "").strip().lower()
        if not NAME_OK.match(name):
            raise HttpError(400, f"name: {NAME_RULE}")

        # With the chart's host template, the name makes the VS Code host:
        # one it makes no host of, or one another Ingress in the namespace
        # serves (the admin's own, say), would leave the profile without an
        # Ingress.
        if self.host_template():
            host, problem = manifests.templated_host(self.host_template(), name)
            if problem:
                raise HttpError(
                    400,
                    f"name: this cluster's VS Code host for {name} would be {host}, which isn't a host name "
                    f"({problem}); choose a shorter name",
                )

            named = {"metadata": {"name": name}, "spec": {}}
            whose = manifests.vscode_host_taken(named, self.chart_defaults, self.ingresses())
            if whose:
                raise HttpError(
                    409,
                    f"name: this cluster's VS Code host for {name} would be {host}, which is already {whose}; "
                    "choose another name",
                )

        chosen = data.get("languages")
        languages = self.language_keys(chosen) if chosen is not None else None

        owner = self.owner_email(data.get("owner")) if admin else user["email"]
        access = self.access_option_name(data.get("access")) if admin else None
        egress = self.egress_names(data.get("egress")) if admin else None
        source = self.own_profile(user, str(data["from"])) if data.get("from") else None

        # Counted and created under one lock: two of a member's at once
        # can't both take the last profile their rights allow.
        with self._creating:
            if not admin:
                self.check_profile_limit(user)

            # A profile being deleted still exists until everything it owned
            # is gone; the name is free again in a moment, not taken.
            existing = self.k8s.get(self.profile_path(name))
            if existing and existing["metadata"].get("deletionTimestamp"):
                raise HttpError(409, f"profile '{name}' is still being deleted; try again in a moment")
            if existing:
                raise HttpError(409, f"profile '{name}' already exists")

            spec: dict = {"allowlist": _template_allowlist(self.template_allowlist)}
            if source and admin:
                spec = dict(source.get("spec") or {})

                # A copy gets an Ingress host, a connection token, an owner
                # and an access option of its own: who may reach it is
                # what the dialog chose, the cluster's default when empty.
                spec.pop("vscodeHost", None)
                spec.pop("vscodeToken", None)
                spec.pop("owner", None)
                spec.pop("access", None)
                spec.pop("egress", None)

                # Nor its source's Secrets: each is labelled for one
                # profile, and the copy could use none of them.
                spec.pop("envFrom", None)

            if source and not admin:
                source_spec = source.get("spec") or {}
                spec = {field: source_spec[field] for field in MEMBER_COPIED if field in source_spec}

            if data.get("image"):
                spec["image"] = str(data["image"])
            if data.get("vscodeHost"):
                spec["vscodeHost"] = self.own_host(data["vscodeHost"])
            if owner:
                spec["owner"] = owner
            if access:
                spec["access"] = access
            if egress:
                spec["egress"] = egress

            if languages is not None:
                spec["languages"] = languages

            profile = {
                "apiVersion": manifests.API_VERSION,
                "kind": "Profile",
                "metadata": {"name": name, "namespace": self.namespace},
                "spec": spec,
            }
            self.check_forward_hosts(profile)
            created = self.k8s.create(profiles_path(self.namespace), profile)

        self.check_access_kept(spec, created)
        self.check_egress_kept(spec, created)
        return self.respond(self.summarise(created), 201)

    def show_profile(self, name: str):
        """
        Everything about one profile, with the version of its spec it was
        read at, which a later whole-document edit names.

        The version is the generation, which only a spec change moves; the
        operator's status writes, which come and go all the time, don't make
        an open editor stale.

        Its ``languages`` are the whole catalogue, each marked on or off, its
        ``extensions`` every extension its VS Code container gets and why
        (those of the languages that are off too, marked so), and its
        ``extensionStatus`` how far the running VS Code container has got
        with installing them, and its ``packages`` its own Ubuntu packages,
        which the VS Code container installs as it starts. Its ``requests``
        are the members' requests for it still waiting for an admin: every
        one to an admin, a member's own to them. ``builtInResources`` says
        whether the chart gives every container a memory limit
        (``profileDefaults.builtInResources``): only without, a container
        may have none. Its ``forwards`` are ``forwards_view``'s. ``prune``
        is the Docker sidecar's clean-up of unused images and build cache,
        with the chart's default (``prune_view``). ``accessOption`` is
        ``access_option_view``'s, and ``egress`` ``egress_view``'s.
        """
        user = self.require("full")
        profile = self.own_profile(user, name)
        spec = manifests.effective_spec(profile, self.defaults)
        enabled = spec["languages"]
        entries = allowlist.as_dicts(allowlist.effective(spec["allowlist"], enabled, self.shared_allowlists()))

        waiting = [
            request
            for request in self.approvals.list()
            if request["profile"] == profile["metadata"]["name"]
            and request["state"] == PENDING
            and (is_admin(user) or request["by"] == user["email"])
        ]
        requests = self.request_views(waiting, [profile], with_lines=is_admin(user))

        return self.respond(
            {
                **self.summarise(profile),
                "languages": [langs.describe(lang, lang.key in enabled) for lang in langs.CATALOGUE],
                "extensions": langs.extension_sources(enabled, spec["extensions"]),
                "extensionStatus": self.extension_status(profile),
                "packages": spec["packages"],
                "spec": {**(profile.get("spec") or {}), "effective": spec},
                "status": profile.get("status") or {},
                "allowlist": entries,
                "lan": self.lan_view(profile),
                "access": self.vscode_access(profile),
                "accessOption": self.access_option_view(profile),
                "egress": self.egress_view(profile),
                "forwards": self.forwards_view(profile),
                "requests": requests,
                "builtInResources": manifests.built_in_resources(self.defaults),
                "prune": self.prune_view(spec),
                "version": profile["metadata"].get("generation"),
            }
        )

    def patch_profile(self, name: str):
        """
        Change a profile's settings, its languages, or its whole allowlist
        (its own entries and the provided ones it switches off; the provided
        entries follow the languages by themselves).

        A patch is made on the version just read. One of ``languages`` alone
        doesn't depend on what was read, so when something else lands in
        between (the operator's status writes do, all the time) it is made
        again; any other patch that loses such a race is refused.

        An admin may also give the profile an ``owner`` (an account's email;
        empty: nobody's) and an ``access`` option (``access_option_name``;
        empty: the chart's default), and its ``egress`` options
        (``egress_names``; empty: none), and change the VS Code container's
        and the Docker sidecar's memory limits (``memoryLimit``:
        ``memory_limit_patch``), the Secrets it takes environment
        variables from (``envFrom``: ``env_from``), and its setup script
        (``setup``: ``setup_script``). A member may change only
        ``MEMBER_EDITABLE``.
        """
        user = self.require("full")
        profile = self.own_profile(user, name)
        data = self.body()

        if not is_admin(user):
            fields = (*EDITABLE_FIELDS, "owner", "memoryLimit", "access", "egress")
            refused = [field for field in fields if field in data and field not in MEMBER_EDITABLE]
            if refused:
                raise HttpError(403, f"only an admin can change {', '.join(refused)}")

        spec = self.editable_spec(data)
        if "owner" in data:
            spec["owner"] = self.owner_email(data["owner"])
        if "access" in data:
            spec["access"] = self.access_option_name(data["access"])
        if "egress" in data:
            kept = manifests.chosen_egress(profile.get("spec") or {})
            spec["egress"] = self.egress_names(data["egress"], kept)

        chosen = data.get("languages")
        languages = self.language_keys(chosen) if chosen is not None else None
        memory = self.memory_limits_asked(data)

        # Only a patch that doesn't depend on what was read is made again.
        languages_only = languages is not None and not spec and not memory
        attempts = PATCH_RETRIES if languages_only else 1

        for attempt in range(attempts):
            profile = self.own_profile(user, name)
            self.check_version(profile, data)

            patch = dict(spec)
            if languages is not None:
                patch["languages"] = languages
            patch.update(self.memory_limit_patch(profile, memory))

            try:
                updated = self.k8s.merge_patch(self.profile_path(name), self.versioned(profile, {"spec": patch}))
                self.check_access_kept(patch, updated)
                self.check_env_from_kept(patch, updated)
                self.check_setup_kept(patch, updated)
                self.check_egress_kept(patch, updated)
                restarts = manifests.restarts(profile, updated, self.defaults)
                return self.respond({**self.summarise(updated), **self.restarting(restarts, updated)})
            except ApiError as error:
                if error.status != 409:
                    raise
                if attempt == attempts - 1:
                    raise HttpError(409, "the profile changed meanwhile; reload and try again") from error

        raise HttpError(409, "the profile changed meanwhile; reload and try again")  # pragma: no cover

    def delete_profile(self, name: str):
        """
        Delete a profile, and forget the requests still waiting for it.

        The deletion is conditional on the version of the profile that was
        checked to be the user's: one given to someone else meanwhile, or
        deleted and made again, is refused by the API server (409), read
        again and checked again. The operator's status writes move the
        version too, so a conflict is tried again a few times.
        """
        user = self.require("full")

        for attempt in range(PATCH_RETRIES):
            profile = self.own_profile(user, name)
            preconditions = {
                "uid": profile["metadata"].get("uid"),
                "resourceVersion": profile["metadata"].get("resourceVersion"),
            }

            try:
                self.k8s.delete(self.profile_path(name), preconditions=preconditions)
                break
            except ApiError as error:
                if error.status != 409 or attempt == PATCH_RETRIES - 1:
                    raise

        self.approvals.drop_profile(name)
        return self.respond({"ok": True})

    def edit_allowlist(self, name: str):
        """
        One edit of a profile's allowlist: an admin's is made, and a member's
        goes as their rights have it (``member_edit``); with ``reason``, what
        a request tells the admins.
        """
        user = self.require("full")
        profile = self.own_profile(user, name)
        data = self.body()

        if is_admin(user):
            changed = self.patch_allowlist(name, data)
            return self.respond({"changed": changed, **self.restarting(POLICY_RESTARTS if changed else [])})

        op, entry, flag = self.check_op(data)

        # Switching an entry on or off, the flag only says which of its
        # rules: its ssh one, or the other. Kept so, the same switch is the
        # same request whatever else is sent.
        if op != "add":
            flag = "ssh" if flag == "ssh" else ""

        change = {"kind": "entry", "op": op, "entry": entry, "flag": flag, "address": ""}

        def edit(current: str, latest: dict) -> str:
            return self.apply_op(current, data, self.languages_of(latest))

        payload, status = self.member_edit(user, profile, edit, change, data.get("reason"))
        return self.respond({**payload, **self.restarting(POLICY_RESTARTS if payload.get("changed") else [])}, status)

    def lan_view(self, profile: dict, answers: Optional[dict[str, list[str]]] = None) -> dict:
        """
        A profile's names on the network, as its On your network card shows
        them: whether the chart switches pins on (``enabled``), why the
        operator takes none of them when it doesn't (``off``,
        ``manifests.lan_off``; ``""`` when it does), and each pin
        (``manifests.effective_pins``) with what it resolves to from here
        (``resolves``) and its ``state``, as ``hardcode lan`` gives them.

        Nothing is looked up here: the page asks for the view every ten
        seconds. Without *answers* (each name's addresses, from
        ``check_lan``) every pin is ``unchecked``. The admin's pod resolves
        names with the cluster's DNS, which often can't see the network the
        address is on: a name that doesn't resolve here is ``unresolved``,
        not wrong.
        """
        spec = manifests.effective_spec(profile, self.defaults)
        pins = []

        for pin in spec["lan"]["pins"]:
            if answers is None:
                pins.append({**pin, "resolves": [], "state": "unchecked"})
                continue

            resolves = answers.get(pin["name"]) or []

            state = "ok" if pin["address"] in resolves else "moved"
            if not resolves:
                state = "unresolved"

            pins.append({**pin, "resolves": resolves, "state": state})

        return {"enabled": spec["lan"]["enabled"], "off": manifests.lan_off(spec["lan"]), "pins": pins}

    def resolve_all(self, names: list[str]) -> dict[str, list[str]]:
        """
        What each of *names* resolves to from here, looked up side by side
        (at most ``LAN_CHECK_LOOKUPS`` at once), waiting ``LAN_CHECK_SECONDS``
        for all of them together. A name whose lookup hasn't finished by
        then has no addresses: a lookup still waiting to start never does,
        and one that hangs carries on in its own thread, not this request's.
        """
        lookups = {name: self.lookups.submit(self.resolve, name) for name in dict.fromkeys(names)}
        finished, _ = wait_for(lookups.values(), timeout=LAN_CHECK_SECONDS)

        answers = {}
        for name, lookup in lookups.items():
            if lookup in finished:
                answers[name] = lookup.result()
            else:
                lookup.cancel()
                answers[name] = []

        return answers

    def check_lan(self, name: str):
        """
        Look a profile's names on the network up from here, with a short
        deadline for all of them together (``resolve_all``): the On your
        network card, with every pin's state.
        """
        user = self.require("full")
        profile = self.own_profile(user, name)

        spec = manifests.effective_spec(profile, self.defaults)
        answers = self.resolve_all([pin["name"] for pin in spec["lan"]["pins"]])

        return self.respond(self.lan_view(profile, answers))

    def edit_lan(self, name: str):
        """
        Let one name reach an address on the network (``op`` add, with
        ``name`` and ``address``), or stop it (``op`` remove), in a profile's
        allowlist. The admin's pod can't see the network the address is on,
        so the address is given, never looked up. A name pinned already is
        moved; an address in the cluster's own ranges is refused.

        A member's edit goes as their rights have it (``member_edit``): a
        new name, or a new address for one, needs their ``lan`` right.
        """
        user = self.require("full")
        profile = self.own_profile(user, name)
        data = self.body()

        op = data.get("op")
        if op not in LAN_OPS:
            raise HttpError(400, "op must be add or remove")

        pin = str(data.get("name") or "").strip().lower()
        address = str(data.get("address") or "").strip().lower()
        if not pin:
            raise HttpError(400, "name is required")

        messages: list[str] = []
        edit = self.lan_edit(op, pin, address, messages)

        if is_admin(user):
            changed = self.patch_allowlist_text(name, edit)
            restarting = self.restarting(POLICY_RESTARTS if changed else [])
            return self.respond({"changed": changed, "message": messages[-1] if messages else "", **restarting})

        change = {"kind": "lan", "op": op, "entry": pin, "flag": "", "address": address}
        payload, status = self.member_edit(user, profile, edit, change, data.get("reason"))
        restarting = self.restarting(POLICY_RESTARTS if payload.get("changed") else [])

        return self.respond({**payload, "message": messages[-1] if messages else "", **restarting}, status)

    def lan_edit(self, op: str, pin: str, address: str, messages: list[str]) -> Callable[[str, dict], str]:
        """
        The edit, as ``patch_allowlist_text`` takes it, that lets the name
        *pin* reach *address* (``op`` add) or stops it (``op`` remove); what
        it says about it is added to *messages*.
        """

        def edit(current: str, profile: dict) -> str:
            if op == "remove":
                updated, message = allowlist.remove_pin(current, pin)
                messages.append(message)
                return updated

            spec = manifests.effective_spec(profile, self.defaults)
            if lan.in_ranges(address, spec["lan"]["clusterRanges"]):
                raise HttpError(400, f"{address} is {manifests.LAN_CLUSTER}")

            try:
                updated, message = allowlist.add_pin(
                    current,
                    pin,
                    address,
                    lan.internal_ranges(spec["internalRanges"]),
                    manifests.CLUSTER_DEVNET,
                )
            except allowlist.AllowlistError as error:
                raise HttpError(400, str(error)) from error

            messages.append(message)
            return updated

        return edit

    def rotate_token(self, name: str):
        """
        Give a profile's VS Code a new connection token, so that every copy
        of the old one stops working.

        The token is the profile's token Secret, which the operator made; the
        profile records when a new one was last asked for
        (``manifests.ANNOTATION_TOKEN_ROTATED``), which the operator sees,
        and a few seconds later restarts VS Code with the new one, as with
        any change. A token the spec fixes (``vscodeToken``) is changed there
        instead.
        """
        user = self.require("full")
        names = manifests.Names(name)
        path = f"/api/v1/namespaces/{self.namespace}/secrets/{names.token}"

        for attempt in range(PATCH_RETRIES):
            profile = self.own_profile(user, name)

            if (profile.get("spec") or {}).get("vscodeToken"):
                raise HttpError(400, "this profile's token is fixed in its spec (vscodeToken): change it there")

            secret = self.k8s.get(path)
            if not secret:
                raise HttpError(409, "the profile has no token yet; the operator makes one as it brings the profile up")

            # The Secret of the profile that was checked, which owns it: not
            # one left by an earlier profile of the same name.
            owners = {reference.get("uid") for reference in secret["metadata"].get("ownerReferences") or []}
            if profile["metadata"].get("uid") not in owners:
                raise HttpError(409, "the profile's token isn't ready yet; try again in a moment")

            # The new token is asked for on the profile first, on the version
            # that was checked to be the user's: given to someone else
            # meanwhile, the write is refused, and the profile read and
            # checked again. The Secret is another object, which no write on
            # it could tie to the profile's owner; once this has been
            # written, the user had the right to ask.
            asked = {
                "metadata": {
                    "resourceVersion": profile["metadata"].get("resourceVersion"),
                    "annotations": {manifests.ANNOTATION_TOKEN_ROTATED: datetime.now(timezone.utc).isoformat()},
                },
            }

            try:
                self.k8s.merge_patch(self.profile_path(name), asked)
                break
            except ApiError as error:
                if error.status != 409 or attempt == PATCH_RETRIES - 1:
                    raise

        # The write names the Secret's version read, so one made again
        # meanwhile is refused.
        token = base64.b64encode(secrets.token_urlsafe(24).encode()).decode()
        self.k8s.merge_patch(path, self.versioned(secret, {"data": {"token": token}}))

        message = "new token; VS Code restarts with it in a few seconds"
        return self.respond({"message": message, **self.restarting(["vscode"], profile)})

    def edit_extensions(self, name: str):
        """
        Add one of a profile's own VS Code extensions, or remove one.

        The list is the profile's ``spec.extensions``. The operator writes the
        change into the VS Code container's extension list, and the running
        container installs or removes the extension in the background, with
        no restart. Read, edit, and write conditionally on the version read;
        when another edit landed in between, read again and edit on top of it.
        """
        user = self.require("full")
        self.own_profile(user, name)
        data = self.body()

        op = data.get("op")
        if op not in EXTENSION_OPS:
            raise HttpError(400, "op must be add or remove")

        try:
            extension_id = langs.normalise_extension(str(data.get("id") or ""))
        except langs.LangError as error:
            raise HttpError(400, str(error)) from error

        for attempt in range(PATCH_RETRIES):
            profile = self.own_profile(user, name)
            spec = manifests.effective_spec(profile, self.defaults)

            updated, message = self.extension_edit(op, extension_id, spec)
            if updated is None:
                return self.respond({"changed": False, "message": message})

            # None removes the field: a profile with no extensions of its own.
            patch = {"spec": {"extensions": updated or None}}

            try:
                after = self.k8s.merge_patch(self.profile_path(name), self.versioned(profile, patch))
                restarting = self.restarting(manifests.restarts(profile, after, self.defaults), after)
                return self.respond({"changed": True, "message": message, **restarting})
            except ApiError as error:
                if error.status != 409 or attempt == PATCH_RETRIES - 1:
                    raise

        raise HttpError(409, "the profile changed meanwhile; try again")  # pragma: no cover

    @staticmethod
    def package_names(value: object) -> list[str]:
        """
        The Ubuntu package names a request gives, checked with Debian's
        rule, in their order and without repeats; 400 for anything else.
        """
        if not isinstance(value, list) or not value or not all(isinstance(item, str) for item in value):
            raise HttpError(400, "names: a list of Ubuntu package names")

        try:
            return list(dict.fromkeys(packages.check(item) for item in value))
        except packages.PackageError as error:
            raise HttpError(400, str(error)) from error

    @staticmethod
    def package_edit(op: str, names: list[str], current: list[str]) -> tuple[Optional[list[str]], str]:
        """
        A profile's own Ubuntu packages after one edit of *names*, and what
        to say about it; ``None`` instead of the list when nothing changes.
        Removing one the profile doesn't have is refused, and nothing changes.
        """
        words = "package" if len(names) == 1 else "packages"
        restart = "the VS Code container restarts, and installs what it has as it starts"

        if op == "add":
            new = [name for name in names if name not in current]
            if not new:
                return None, f"already added: {packages.join(names)}"
            if len(current) + len(new) > MAX_PACKAGES:
                raise HttpError(400, f"a profile has at most {MAX_PACKAGES} packages of its own; remove some first")

            return [*current, *new], f"added {words} {packages.join(new)}; {restart}"

        missing = [name for name in names if name not in current]
        if missing:
            raise HttpError(400, f"not one of this profile's packages: {packages.join(missing)}")

        return [name for name in current if name not in names], f"removed {words} {packages.join(names)}; {restart}"

    def edit_packages(self, name: str):
        """
        Add Ubuntu packages of a profile's own, or remove them.

        The list is the profile's ``spec.packages``. The image is shared on
        Kubernetes, so the operator hands the list to the VS Code container,
        which installs the packages as it starts: a change restarts its
        pod. Read, edit, and write conditionally on the version read; when
        another edit landed in between, read again and edit on top of it.
        """
        user = self.require("full")
        self.own_profile(user, name)
        data = self.body()

        op = data.get("op")
        if op not in PACKAGE_OPS:
            raise HttpError(400, "op must be add or remove")

        names = self.package_names(data.get("names"))

        for attempt in range(PATCH_RETRIES):
            profile = self.own_profile(user, name)
            current = manifests.effective_spec(profile, self.defaults)["packages"]

            updated, message = self.package_edit(op, names, current)
            if updated is None:
                return self.respond({"changed": False, "message": message})

            # None removes the field: a profile with no packages of its own.
            patch = {"spec": {"packages": updated or None}}

            try:
                after = self.k8s.merge_patch(self.profile_path(name), self.versioned(profile, patch))
                restarting = self.restarting(manifests.restarts(profile, after, self.defaults), after)
                return self.respond({"changed": True, "message": message, **restarting})
            except ApiError as error:
                if error.status != 409 or attempt == PATCH_RETRIES - 1:
                    raise

        raise HttpError(409, "the profile changed meanwhile; try again")  # pragma: no cover

    def edit_forwards(self, name: str):
        """
        One edit of a profile's forwards (``forward_edit``): ``add`` one
        with its ``name`` and ``port`` (one it has already is moved to the
        port), ``remove`` one of its own, or switch one every profile has
        ``disable`` (off) or ``enable`` (back on).

        A forward is an admin's to give: it publishes a server in the
        sandbox, with no token, to whoever reaches its host, a way in that
        the allowlist doesn't cover. A member is refused (403), even on a
        profile of theirs; they see its forwards on its page.

        The edit goes into the profile's ``spec.forwards``. The operator
        makes the forward's Ingress, at the host the chart's
        forwardHostTemplate makes of its name and the profile's; nothing
        restarts.
        """
        self.require_admin()
        self.get_profile(name)

        op, forward, port = self.check_forward_op(self.body(), FORWARD_OPS)
        changed, message = self.patch_forwards(name, op, forward, port)

        return self.respond({"changed": changed, "message": message})

    def edit_shared_allowlist(self):
        """
        Allow an entry on every profile (``op`` add, with ``entry`` and
        ``flag``), or take one away (``op`` remove): the cluster's shared
        list, which every profile has, those made later too, beside its own
        entries and as it has HardCode's. A profile switches one off with an
        ``off`` line, and a member switches one back on as their rights let
        them switch one of HardCode's. Admins only.

        Every profile is reconciled at once (``on_shared_change``), and its
        proxy and DNS server restart with the list a few seconds later, as
        the answer's ``restarts`` and ``due`` say.
        """
        self.require_admin()
        data = self.body()

        if data.get("op") not in SHARED_ALLOWLIST_OPS:
            raise HttpError(400, "op must be add or remove")
        op, entry, flag = self.check_op(data)

        for attempt in range(PATCH_RETRIES):
            listed = shared.read(self.k8s, self.namespace)

            chart = manifests.shared_allowlists(self.chart_defaults)[0].text

            try:
                updated, message = shared.edit_allowlist(listed.allowlist, op, entry, flag, chart)
            except allowlist.AllowlistError as error:
                raise HttpError(400, str(error)) from error

            if updated == listed.allowlist:
                return self.respond({"changed": False, "message": message})

            try:
                shared.write(self.k8s, self.namespace, dataclasses.replace(listed, allowlist=updated))
                break
            except ApiError as error:
                if not shared.is_conflict(error) or attempt == PATCH_RETRIES - 1:
                    raise

        self.forget_shared()
        if self.on_shared_change:
            self.on_shared_change()

        return self.respond({"changed": True, "message": message, **self.restarting(POLICY_RESTARTS)})

    def shared_view(self):
        """
        The cluster's shared list, as the All allowlists and All forwards
        pages show it: its ``allowlist`` entries (as a profile's allowlist
        lists them), its ``forwards`` (``{name, port}``, in their order), the
        chart's (``chartAllowlist``, ``chartForwards``), which come before
        them, what of the chart's entries no profile is given
        (``chartProblems``), and ``problem``: what keeps a part of the
        ConfigMap from being read (``""`` when nothing does). Admins only,
        as only they change it.

        In declarative mode (``declarative``) the ConfigMap is ignored:
        ``ignored`` says whether there is one, which no profile gets.
        """
        self.require_admin()
        listed = shared.read(self.k8s, self.namespace)
        chart = manifests.shared_allowlists(self.chart_defaults)[0]

        def entries(value: object) -> list[dict]:
            return [{"name": item["name"], "port": item["port"]} for item in manifests.forward_entries(value)]

        return self.respond(
            {
                "allowlist": allowlist.as_dicts(allowlist.shared_entries(allowlist.SharedList(listed.allowlist))),
                "forwards": entries(listed.forwards),
                "chartAllowlist": allowlist.as_dicts(allowlist.shared_entries(chart)),
                "chartForwards": entries(self.chart_defaults.get("forwards")),
                "chartProblems": manifests.chart_allowlist_problems(self.chart_defaults),
                "problem": "" if self.declarative else listed.problem,
                "declarative": self.declarative,
                "ignored": self.declarative and listed.version is not None,
            }
        )

    def edit_shared_forwards(self):
        """
        Add a forward to the cluster's shared list (``op`` add, with its
        ``name`` and ``port``; one it has is moved to the port), or take one
        away (``op`` remove): every profile has it, those made later too,
        unless it switches it off. Admins only.

        The forward itself is checked first: its name, its port, and its
        host for the shortest name a profile can have. Whether a profile's
        host for it is a host name, and nobody else's, is that profile's:
        one it isn't served on says why in its status, and in the answer's
        ``profiles``, which says for each profile where it is served. Every
        profile is reconciled at once (``on_shared_change``).
        """
        self.require_admin()
        op, forward, port = self.check_forward_op(self.body(), SHARED_FORWARD_OPS)

        if op == "add":
            host, problem = manifests.templated_host(self.forward_template(), "a", forward)
            if problem:
                raise HttpError(
                    400,
                    f"name: this cluster's host for forward {forward} would be {host} even for a profile called a, "
                    f"which isn't a host name ({problem}); choose a shorter name",
                )

        for attempt in range(PATCH_RETRIES):
            listed = shared.read(self.k8s, self.namespace)

            updated, message = self.shared_forward_edit(op, forward, port, listed.forwards)
            if updated is None:
                return self.respond({"changed": False, "message": message})

            try:
                shared.write(self.k8s, self.namespace, dataclasses.replace(listed, forwards=updated))
                break
            except ApiError as error:
                if not shared.is_conflict(error) or attempt == PATCH_RETRIES - 1:
                    raise

        self.forget_shared()
        if self.on_shared_change:
            self.on_shared_change()

        served = self.shared_forward_results(forward) if op == "add" else {}
        return self.respond({"changed": True, "message": message, "profiles": served})

    @staticmethod
    def shared_forward_edit(
        op: str,
        forward: str,
        port: Optional[int],
        forwards: list[dict],
    ) -> tuple[Optional[list[dict]], str]:
        """
        The cluster's shared forwards after one edit, and what to say about
        it; ``None`` instead of the list when nothing changes.
        """
        listed = manifests.forward_entries(forwards)
        existing = next((item for item in listed if item["name"] == forward), None)
        others = [{"name": item["name"], "port": item["port"]} for item in listed if item["name"] != forward]

        if op == "remove":
            if existing is None:
                raise HttpError(400, f"{forward} isn't one of the shared forwards")

            return others, f"removed shared forward {forward}"

        if existing and manifests.forward_port(existing["port"]) == port:
            return None, f"shared forward {forward} is already on port {port}"

        # One that is there keeps its place in the list; a new one goes last.
        entry = {"name": forward, "port": port}
        if existing:
            updated = [
                entry if item["name"] == forward else {"name": item["name"], "port": item["port"]} for item in listed
            ]
            return updated, f"shared forward {forward} moved to port {port}"

        if len(listed) >= MAX_FORWARDS:
            raise HttpError(400, f"the cluster has at most {MAX_FORWARDS} shared forwards; remove one first")

        return [*others, entry], f"added shared forward {forward} on port {port}"

    def shared_forward_results(self, forward: str) -> dict[str, str]:
        """
        Where the shared forward called *forward* is served now, by profile,
        as the operator decides it: its address, ``on its own port …`` for a
        profile that gives it another port, ``switched off``, or ``not
        served: …`` and why.
        """
        profiles = self.k8s.list(profiles_path(self.namespace))
        ingresses = self.ingresses()
        results = {}

        for profile in profiles:
            forwards = manifests.effective_forwards(profile, self.defaults)
            state = next((item for item in forwards if item["name"] == forward), None)
            if state is None:
                continue

            name = profile["metadata"]["name"]
            if not state["enabled"]:
                results[name] = "switched off on this profile"
                continue

            taken = manifests.taken_hosts(profile, profiles, self.defaults, ingresses)
            state = manifests.forward_states([state], taken)[0]

            if state["problem"]:
                results[name] = f"not served: {state['problem']}"
            elif state["inheritedPort"] is not None:
                results[name] = f"https://{state['host']}/ (on its own port {state['port']})"
            else:
                results[name] = f"https://{state['host']}/"

        return results

    def blocked_traffic(self, name: str):
        """
        What a profile's squid and DNS filter refused recently, from their logs.
        """
        user = self.require("full")
        profile = self.own_profile(user, name)
        since = SINCE.get(request.args.get("since", "30m"), 1800)

        selector = f"{manifests.LABEL_PROFILE}={profile['metadata']['name']}"
        pods = self.k8s.list(f"/api/v1/namespaces/{self.namespace}/pods", {"labelSelector": selector})

        def pod_of(component: str) -> Optional[str]:
            for pod in pods:
                if pod["metadata"].get("labels", {}).get(manifests.LABEL_COMPONENT) == component:
                    return pod["metadata"]["name"]
            return None

        squid, dns = pod_of("squid"), pod_of("coredns")
        squid_log = self.k8s.logs(squid, "squid", since) if squid else ""
        dns_log = self.k8s.logs(dns, "coredns", since) if dns else ""

        return self.respond([item.as_dict() for item in blocked.parse(squid_log, dns_log)])

    # -- members' requests -----------------------------------------------------

    def request_views(self, requests: list[dict], profiles: list[dict], with_lines: bool = False) -> list[dict]:
        """
        *requests* as the pages show them, for *profiles* (those there are):
        ``profileGone`` marks one whose profile has been deleted since (by
        kubectl: the admin's own deletions forget them), and ``notTheirs``
        one whose profile now belongs to someone else. Either can only be
        denied. In declarative mode, *with_lines* (an admin's view) gives
        each one waiting its ``chartLines`` (``chart_lines``).
        """
        by_name = {profile["metadata"]["name"]: profile for profile in profiles}
        owners = {name: self.owner_of(profile) for name, profile in by_name.items()}
        views = []

        for asked in requests:
            view = {
                **asked,
                "profileGone": asked["profile"] not in owners,
                "notTheirs": asked["profile"] in owners and owners[asked["profile"]] != asked["by"],
            }

            if with_lines and self.declarative and asked["state"] == PENDING:
                view["chartLines"] = self.chart_lines(asked, by_name.get(asked["profile"]))

            views.append(view)

        return views

    def requested_edit(self, asked: dict) -> Callable[[str, dict], str]:
        """
        The edit a member's request (*asked*) asks for, as
        ``patch_allowlist_text`` takes it: its entry's, or its name's on the
        network.
        """
        if asked["kind"] == "lan":
            return self.lan_edit(asked["op"], asked["entry"], asked["address"], [])

        data = {"op": asked["op"], "entry": asked["entry"], "flag": asked["flag"]}

        def edit(current: str, profile: dict) -> str:
            return self.apply_op(current, data, self.languages_of(profile))

        return edit

    def chart_lines(self, asked: dict, profile: Optional[dict]) -> dict:
        """
        What an admin changes in the deployment's values for a member's
        request (*asked*), in declarative mode, where nothing is approved
        here: the lines to add to its profile's allowlist (``add``) and
        those to take out (``remove``, as when it switches an entry back
        on), as the edit an approval would make writes them
        (``allowlist.line_changes``) on the profile's allowlist as it is
        now. ``problem`` says why that edit can't be made, when it can't.
        Both lists empty: the allowlist has it already, and the request is
        done; or its profile has gone (*profile* ``None``).
        """
        lines: dict = {"add": [], "remove": [], "problem": ""}
        if profile is None:
            return lines

        current = (profile.get("spec") or {}).get("allowlist") or ""
        try:
            updated = self.requested_edit(asked)(current, profile)
        except HttpError as error:
            return {**lines, "problem": str(error)}

        added, removed = allowlist.line_changes(current, updated)

        return {**lines, "add": added, "remove": removed}

    def list_requests(self):
        """
        The members' requests (``request_views``): every one to an admin, a
        member's own to them; those waiting first, newest first, then those
        decided, the latest decision first.
        """
        user = self.require("full")

        visible = self.request_views(
            [request for request in self.approvals.list() if is_admin(user) or request["by"] == user["email"]],
            self.k8s.list(profiles_path(self.namespace)),
            with_lines=is_admin(user),
        )
        waiting = [request for request in visible if request["state"] == PENDING]
        decided = [request for request in visible if request["state"] != PENDING]

        waiting.sort(key=lambda request: request["createdAt"], reverse=True)
        decided.sort(key=lambda request: request["decidedAt"], reverse=True)

        return self.respond(waiting + decided)

    def decide(self, request_id: str, state: str, admin: dict) -> dict:
        """
        Mark a request approved, denied or done by *admin*: 404 when there
        is no such request, 409 when someone decided it already.
        """
        try:
            return self.approvals.decide(request_id, state, admin["email"])
        except NoSuchRequest as error:
            raise HttpError(404, str(error)) from error
        except ApprovalError as error:
            raise HttpError(409, str(error)) from error

    def approve_request(self, request_id: str):
        """
        Approve a member's request: the change it asks for is made, as an
        admin would make it. It is marked approved first, so that a second
        admin can't approve or deny it meanwhile, and pending again if the
        change can't be made (its profile has gone meanwhile, say).

        A request for a profile that has gone (404), or that no longer
        belongs to the member who asked (409), is refused before anything
        is marked: the admin was told it was for that member's profile.
        """
        admin = self.require_admin()

        asked = self.approvals.find(request_id)
        if asked is None:
            raise HttpError(404, "no such request")

        name = asked["profile"]
        profile = self.k8s.get(self.profile_path(name))
        if not profile:
            raise HttpError(404, f"profile '{name}' has been deleted: deny the request")
        if self.owner_of(profile) != asked["by"]:
            raise HttpError(409, f"{name} no longer belongs to {asked['by']}: deny the request")

        request = self.decide(request_id, APPROVED, admin)

        def still_theirs(latest: dict) -> None:
            # Checked again on the snapshot the change is made on: the
            # profile may have been given to someone else since.
            if self.owner_of(latest) != asked["by"]:
                raise HttpError(409, f"{name} no longer belongs to {asked['by']}: deny the request")

        try:
            changed = self.patch_allowlist_text(name, self.requested_edit(request), still_theirs)
        except (HttpError, ApiError):
            self.approvals.reopen(request_id)
            raise

        return self.respond(
            {"request": request, "changed": changed, **self.restarting(POLICY_RESTARTS if changed else [])}
        )

    def deny_request(self, request_id: str):
        """
        Deny a member's request: nothing changes, and they see it denied.
        """
        admin = self.require_admin()
        return self.respond({"request": self.decide(request_id, DENIED, admin)})

    def done_request(self, request_id: str):
        """
        Mark a member's request done, in declarative mode: an admin has
        added its line to the deployment's values (``chart_lines``), which
        the next deploy gives the profile. Nothing changes here. Refused
        (400) otherwise, where approving it makes the change.
        """
        admin = self.require_admin()
        if not self.declarative:
            raise HttpError(400, "an admin approves a request here, which makes the change: approve it instead")

        return self.respond({"request": self.decide(request_id, DONE, admin)})

    # -- accounts --------------------------------------------------------------

    def account_view(self, user: dict, profiles: list[dict]) -> dict:
        """
        An account as the People page shows it: its role, a member's rights,
        and how many of *profiles* it owns.
        """
        admin = is_admin(user)

        return {
            "email": user["email"],
            "role": "admin" if admin else MEMBER,
            "rights": rights_of(user),
            "profiles": len(self.owned_profiles(user["email"], profiles)),
            "totpEnrolled": bool(user.get("totpEnrolled")),
            "createdAt": user.get("createdAt"),
        }

    def list_users(self):
        self.require_admin()
        profiles = self.k8s.list(profiles_path(self.namespace))

        return self.respond([self.account_view(user, profiles) for user in self.users.list()])

    def add_user(self):
        """
        A new account: a member (with ``rights``, or ``RIGHTS``) unless
        ``role`` says admin.
        """
        self.require_admin()
        data = self.body()

        self.users.add(
            str(data.get("email") or ""),
            str(data.get("password") or ""),
            data.get("role") or MEMBER,
            data.get("rights"),
        )

        return self.respond({"ok": True}, 201)

    def patch_user(self, email: str):
        """
        Change an account's ``role``, or a member's ``rights``, or both:
        they apply at the account's next request. The last admin can't be
        made a member.
        """
        self.require_admin()
        data = self.body()

        user = self.users.set_role(email, data.get("role"), data.get("rights"))
        profiles = self.k8s.list(profiles_path(self.namespace))

        return self.respond(self.account_view(user, profiles))

    def remove_user(self, email: str):
        """
        Remove an account, ending its sessions. The profiles it owned stay,
        for an admin to give to someone else or delete.
        """
        self.require_admin()
        self.users.remove(email)
        self.sessions.revoke(email)

        return self.respond({"ok": True})

    def reset_totp(self, email: str):
        """
        Make an account enrol in TOTP again at the next sign-in (yourself included).
        """
        self.require_admin()
        self.users.reset_totp(email)
        self.sessions.revoke(email)

        return self.respond({"ok": True})

    def set_password(self, email: str):
        """
        Set an account's password, signing it out everywhere: an admin may
        set anyone's, a member only their own. Changing your own keeps this
        session.
        """
        me = self.require("full")
        if not is_admin(me) and canonical(email) != me["email"]:
            raise HttpError(403, "only an admin can do that")

        user = self.users.set_password(email, str(self.body().get("password") or ""))

        if user["email"] == me["email"]:
            g.session.version = user["sessionVersion"]
        else:
            self.sessions.revoke(email)

        return self.respond({"ok": True})


def create_app(
    k8s: K8s,
    users: Users,
    defaults: Optional[dict] = None,
    cookie_secure: str = "auto",
    template_allowlist: Optional[str] = None,
    sessions: Optional[Sessions] = None,
    clock: Optional[Callable[[], float]] = None,
    trusted_proxies: Optional[list[str]] = None,
    resolve: lan.Resolver = lan.resolve,
    approvals: Optional[Approvals] = None,
    mailer: Optional[Mailer] = None,
    portal_url: str = "",
    on_shared_change: Optional[Callable[[], None]] = None,
    declarative: bool = False,
    release: str = "",
    crd_problem: Optional[Callable[[], str]] = None,
) -> Flask:
    """
    The admin's Flask app.

    *cookie_secure* is ``auto`` (secure when the request came in over HTTPS),
    ``always`` or ``never``. *clock* stands in for the time in tests, and
    *trusted_proxies* lists the addresses or networks whose X-Forwarded-For
    is believed. *resolve* stands in for the pod's name lookups.

    The members' requests are kept in the ``REQUESTS_SECRET`` Secret unless
    *approvals* says otherwise; *mailer* emails the admins about new ones
    (none without), with links into the portal at *portal_url* (its address
    as the admins open it, ``https://admin.example.com``).
    *on_shared_change* is called after a write of the cluster's shared list,
    which reaches every profile: the operator, in the same process,
    reconciles all of them (``Operator.resync_all``); without it, its next
    resync does. *declarative* is the chart's ``admin.declarative``: the
    chart's values are the only source of a profile's configuration, and
    the profiles its Helm release, *release*, didn't make are marked.
    *crd_problem* says what keeps every profile from having an access
    option, as the operator found it (``Operator.crd_problem``).
    """
    api = AdminApi(
        k8s,
        users,
        defaults=defaults or {},
        cookie_secure=cookie_secure,
        template_allowlist=template_allowlist,
        sessions=sessions or Sessions(),
        clock=clock,
        trusted_proxies=trusted_proxies or [],
        approvals=approvals or Approvals(SecretStore(k8s, REQUESTS_SECRET, "requests.json")),
        mailer=mailer or Mailer(None),
        portal_url=portal_url,
        resolve=resolve,
        on_shared_change=on_shared_change,
        declarative=declarative,
        release=release,
        crd_problem=crd_problem,
    )
    return api.app
