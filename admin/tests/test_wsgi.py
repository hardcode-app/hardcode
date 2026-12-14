"""
The process as the chart configures it (hardcode_admin.wsgi): the
environment's DECLARATIVE and RELEASE_NAME reach both the admin and the
operator, so that a mistake in the wiring can't leave declarative mode off
without anyone noticing; and so do KVM_DEVICE_PLUGIN and KVM_GROUP, the
chart's KVM on the nodes. The Kubernetes API is the in-memory fake, and the
operator's threads aren't started.
"""

import importlib
import logging
import time
import unittest
from unittest import mock

from hardcode_admin import k8s as k8s_module
from hardcode_admin import operator as operator_module
from hardcode_admin import shared, totp
from hardcode_admin.auth import Users
from hardcode_admin.web import DECLARATIVE_REFUSAL, SecretStore

from .helpers import FakeK8s

ROOT = "root@example.com"
PASSWORD = "bootstrap-password"


def wsgi_module():
    """
    hardcode_admin.wsgi, imported with a fake Kubernetes API and without the
    operator's threads: importing it builds the app from the process's
    environment, as gunicorn does. The tests then build their own. Its
    logging set-up is left out, so that the rest of the tests' output
    stays as it was.
    """
    with mock.patch.object(k8s_module, "K8s", lambda env=None: FakeK8s()):
        with mock.patch.object(operator_module.Operator, "start"):
            with mock.patch.object(logging, "basicConfig"):
                return importlib.import_module("hardcode_admin.wsgi")


class EnvironmentTests(unittest.TestCase):
    """
    wsgi.build with the chart's environment: the app it serves and the
    operator it starts.
    """

    def setUp(self):
        self.wsgi = wsgi_module()

    def build(self, **environment):
        """
        The app wsgi.build makes of the chart's *environment* (with the
        bootstrap admin), and the operator it starts, on a cluster of its
        own (``self.k8s``) that has a shared list, which declarative mode
        ignores.
        """
        self.k8s = FakeK8s()
        shared.write(self.k8s, "test", shared.Shared(allowlist="cluster.example.com\n"))

        started = []

        class Recorded(operator_module.Operator):
            """
            The operator, kept for the test rather than started.
            """

            def start(self, resync_seconds: float = 60) -> None:
                started.append(self)

        base = {"K8S_NAMESPACE": "test", "ADMIN_EMAIL": ROOT, "ADMIN_PASSWORD": PASSWORD, "COOKIE_SECURE": "never"}

        with mock.patch.object(self.wsgi, "K8s", lambda env=None: self.k8s):
            with mock.patch.object(self.wsgi, "Operator", Recorded):
                app = self.wsgi.build({**base, **environment})

        self.assertEqual(len(started), 1, "the operator is started")
        return app, started[0]

    def signed_in(self, app):
        """
        A client of the bootstrap admin's, enrolled and signed in.
        """
        client = app.test_client()
        self.assertEqual(client.post("/api/login", json={"email": ROOT, "password": PASSWORD}).status_code, 200)

        secret = Users(SecretStore(self.k8s)).find(ROOT)["totpSecret"]
        self.assertEqual(client.post("/api/totp", json={"code": totp.totp(secret, time.time())}).status_code, 200)

        return client

    def share(self, client):
        """
        An admin's write of the cluster's shared list.
        """
        return client.post("/api/shared/allowlist", json={"op": "add", "entry": "example.com"})

    def test_declarative_reaches_the_admin_and_the_operator(self):
        app, operator = self.build(DECLARATIVE="1", RELEASE_NAME="hc")
        client = self.signed_in(app)

        refused = self.share(client)
        self.assertEqual((refused.status_code, refused.json["error"]), (403, DECLARATIVE_REFUSAL))
        self.assertTrue(client.get("/api/me").json["declarative"])

        self.assertTrue(operator.declarative)
        self.assertEqual(operator.shared_list("test"), shared.Shared(), "the ConfigMap is read as empty")
        self.assertEqual(operator.release, "hc")

    def test_without_it_the_admin_writes_and_the_operator_reads_the_shared_list(self):
        for environment in ({}, {"DECLARATIVE": "0"}):
            app, operator = self.build(**environment)
            client = self.signed_in(app)

            self.assertEqual(self.share(client).status_code, 200, environment)
            self.assertFalse(client.get("/api/me").json["declarative"], environment)

            self.assertFalse(operator.declarative, environment)
            self.assertIn("cluster.example.com", operator.shared_list("test").allowlist, environment)


class KvmTests(EnvironmentTests):
    """
    The chart's KVM settings, as the deployment hands them to the admin and
    the operator.
    """

    def test_the_plugin_and_the_group_reach_both(self):
        app, operator = self.build(KVM_DEVICE_PLUGIN="1", KVM_GROUP="108")
        self.assertEqual(operator.defaults["kvm"], {"devicePlugin": True, "group": 108})

        _, without = self.build()
        self.assertEqual(without.defaults["kvm"], {"devicePlugin": False, "group": None})

    def test_a_group_that_isnt_one_is_refused(self):
        for group in ("0", "kvm", "-1"):
            with self.subTest(group=group):
                with self.assertRaises(ValueError):
                    self.wsgi.kvm_settings({"KVM_GROUP": group})


if __name__ == "__main__":
    unittest.main()
