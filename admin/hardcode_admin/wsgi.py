"""
The process: the operator in a thread, and the Flask app for gunicorn.

Configured through the environment:

    K8S_NAMESPACE           the namespace to manage (default: the service account's)
    ADMIN_EMAIL             the first admin, created only while there are no
    ADMIN_PASSWORD          accounts at all
    PROFILE_DEFAULTS_JSON   the defaults every Profile inherits
    USERS_SECRET            the Secret holding the accounts (default hardcode-admin-users)
    COOKIE_SECURE           auto | always | never
    TRUSTED_PROXIES         addresses or CIDRs whose X-Forwarded-For is believed
    ADMIN_URL               the portal's address, for the links in the admins' emails
    SMTP_HOST, SMTP_PORT,   where members' requests are emailed to the admins
    SMTP_TLS, SMTP_FROM,    from (mail.settings_from); without SMTP_HOST, they
    SMTP_USERNAME,          are only shown in the portal
    SMTP_PASSWORD
    DECLARATIVE=1           the chart's values are the only source of a
                            profile's configuration: the admin writes no
                            Profile's spec and no shared list, and the
                            operator ignores the cluster's shared list
    RELEASE_NAME            the chart's Helm release, whose profiles are in
                            the deployment's values (declarative mode says
                            so of the others)
    KVM_DEVICE_PLUGIN=1     the chart's KVM device plugin runs on the nodes
                            (kvm.devicePlugin.enabled)
    KVM_GROUP               the gid that owns /dev/kvm on the nodes (kvm.group);
                            empty for none
    OPERATOR=0, ADMIN=0     run only one half
"""

from __future__ import annotations

import json
import logging
import os

from flask import Flask

from .auth import ADMIN, Users
from .k8s import K8s
from .mail import Mailer, settings_from
from .operator import Operator
from .web import SecretStore, create_app

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("hardcode.admin")


def portal_url(environment: dict) -> str:
    """
    The portal's address from ``ADMIN_URL``, for the links in the admins'
    emails: ``http://`` or ``https://`` and a host, without a final slash;
    ``""`` when it isn't set.
    """
    url = environment.get("ADMIN_URL", "").strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        raise ValueError(f"ADMIN_URL is the portal's address, starting with https://, not {url!r}")

    return url


def kvm_settings(environment: dict) -> dict:
    """
    The chart's KVM settings from ``KVM_DEVICE_PLUGIN`` and ``KVM_GROUP``, as
    the operator and the admin read them in the defaults (``kvm``:
    manifests.kvm_settings): whether the device plugin runs, and the gid
    that owns /dev/kvm on the nodes (None for none). A group that isn't a
    whole number above 0 is refused: the chart checks it, and a wrong one
    would give pods another group.
    """
    group = environment.get("KVM_GROUP", "").strip()
    if group and not (group.isdigit() and int(group) > 0):
        raise ValueError(f"KVM_GROUP is the gid that owns /dev/kvm on the nodes, a whole number from 1, not {group!r}")

    return {"devicePlugin": environment.get("KVM_DEVICE_PLUGIN", "0") == "1", "group": int(group) if group else None}


def build(env: dict | None = None) -> Flask:
    """
    Start the operator (unless switched off) and return the web app.

    With the admin switched off, the app is a bare health check, for the
    probes of an operator-only deployment.
    """
    environment = dict(os.environ if env is None else env)
    k8s = K8s(env=environment)

    defaults_json = environment.get("PROFILE_DEFAULTS_JSON")
    defaults = json.loads(defaults_json) if defaults_json else {}
    defaults["kvm"] = kvm_settings(environment)
    declarative = environment.get("DECLARATIVE", "0") == "1"
    release = environment.get("RELEASE_NAME", "")

    users = Users(SecretStore(k8s, environment.get("USERS_SECRET", "hardcode-admin-users")))

    email, password = environment.get("ADMIN_EMAIL"), environment.get("ADMIN_PASSWORD")
    if not users.list() and email and password:
        users.add(email, password, ADMIN)
        log.info("created the first admin %s (TOTP enrolment at first sign-in)", email)

    # A change of the cluster's shared list reaches every profile: with the
    # operator here, the admin has it reconcile them all at once; without,
    # its own resync does within a minute.
    operator = None
    if environment.get("OPERATOR", "1") != "0":
        operator = Operator(k8s, defaults, declarative=declarative, release=release)
        operator.start()

    if environment.get("ADMIN", "1") != "0":
        return create_app(
            k8s,
            users,
            defaults,
            environment.get("COOKIE_SECURE", "auto"),
            trusted_proxies=environment.get("TRUSTED_PROXIES", "").split(","),
            mailer=Mailer(settings_from(environment)),
            portal_url=portal_url(environment),
            on_shared_change=operator.resync_all if operator else None,
            declarative=declarative,
            release=release,
            crd_problem=(lambda: operator.crd_problem) if operator else None,
        )

    health_only = Flask("hardcode_admin_operator_only")
    health_only.add_url_rule("/healthz", "healthz", lambda: {"ok": True})
    return health_only


app = build()
