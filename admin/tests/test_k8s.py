"""
Tests for the Kubernetes API client's credentials, its trust in the
cluster's CA, and its log reads (hardcode_admin.k8s).
"""

import http.server
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from hardcode_admin import k8s
from hardcode_admin.k8s import LOG_BYTES, K8s

# A cluster CA as MicroK8s makes it, with OpenSSL's default extensions for a
# CA: basic constraints and key identifiers, but no keyUsage, which Python's
# strict verification refuses. (A CA with no extensions at all isn't a CA to
# OpenSSL, strict or not.)
CA_CONFIG = """\
[req]
distinguished_name = name
[name]
[cluster_ca]
basicConstraints = critical, CA:TRUE
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always, issuer
"""

# The error Python's default context gives for that CA.
STRICT_ERROR = "CA cert does not include key usage extension"


class FakeResponse:
    """
    What ``urllib.request.urlopen`` returns, recording the request's
    Authorization header and URL.
    """

    status = 200

    def __init__(self, request, seen: dict):
        seen["authorization"] = request.get_header("Authorization")
        seen["url"] = request.full_url

    def read(self):
        return b"{}"

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class TokenTests(unittest.TestCase):
    def test_a_static_token_stays(self):
        client = K8s(env={"K8S_API": "http://127.0.0.1:8001", "K8S_TOKEN": "static", "K8S_NAMESPACE": "ns"})

        self.assertEqual((client.token, client.namespace, client.token_file), ("static", "ns", None))

    def test_the_service_account_token_is_read_as_the_kubelet_rotates_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            account = Path(tmp)
            (account / "token").write_text("old-token\n", encoding="utf-8")
            (account / "ca.crt").write_text("", encoding="utf-8")
            (account / "namespace").write_text("sandbox", encoding="utf-8")

            with (
                mock.patch.object(k8s, "SERVICE_ACCOUNT", account),
                mock.patch.object(k8s, "cluster_context", return_value=None),
            ):
                client = K8s(env={"KUBERNETES_SERVICE_HOST": "10.0.0.1"})
                self.assertEqual((client.token, client.namespace), ("old-token", "sandbox"))

                # The kubelet rewrites the file; a later mtime, whatever the
                # file system's clock resolution.
                (account / "token").write_text("rotated-token\n", encoding="utf-8")
                os.utime(account / "token", (1, 1 + 10**9))
                self.assertEqual(client.token, "rotated-token")

                seen: dict = {}
                with mock.patch("urllib.request.urlopen", side_effect=lambda request, **_: FakeResponse(request, seen)):
                    client.get("/api/v1/namespaces/sandbox/pods/x")

                self.assertEqual(
                    seen["authorization"],
                    "Bearer rotated-token",
                    "the request carries the token as it is now",
                )


def openssl(folder: Path, *arguments: str) -> None:
    """
    Run openssl in *folder*, failing the test with what it said if it fails.
    """
    result = subprocess.run(["openssl", *arguments], cwd=folder, capture_output=True, text=True)

    if result.returncode != 0:
        raise AssertionError(f"openssl {' '.join(arguments)}: {result.stderr}")


def make_certificates(folder: Path) -> None:
    """
    In *folder*: the cluster's CA (ca.crt), another CA (other.crt), and the
    API server's certificate for localhost, signed by the first (server.crt
    and server.key).
    """
    (folder / "ca.cnf").write_text(CA_CONFIG, encoding="utf-8")
    (folder / "server.ext").write_text("subjectAltName = DNS:localhost, IP:127.0.0.1\n", encoding="utf-8")
    new_key = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]

    for name in ("ca", "other"):
        openssl(
            folder,
            "req",
            "-x509",
            "-new",
            *new_key,
            "-keyout",
            f"{name}.key",
            "-out",
            f"{name}.crt",
            "-subj",
            f"/CN={name}",
            "-days",
            "1",
            "-config",
            "ca.cnf",
            "-extensions",
            "cluster_ca",
        )

    openssl(
        folder,
        "req",
        "-new",
        *new_key,
        "-keyout",
        "server.key",
        "-out",
        "server.csr",
        "-subj",
        "/CN=localhost",
        "-config",
        "ca.cnf",
    )
    openssl(
        folder,
        "x509",
        "-req",
        "-in",
        "server.csr",
        "-CA",
        "ca.crt",
        "-CAkey",
        "ca.key",
        "-set_serial",
        "2",
        "-days",
        "1",
        "-out",
        "server.crt",
        "-extfile",
        "server.ext",
    )


class EmptyObjectHandler(http.server.BaseHTTPRequestHandler):
    """
    An API server that answers every GET with an empty JSON object.
    """

    def do_GET(self):
        """
        ``{}``, as JSON.
        """
        body = b"{}"

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *arguments):
        """
        Nothing: the tests' results say what happened.
        """


@unittest.skipUnless(shutil.which("openssl"), "needs openssl")
class ClusterCaTests(unittest.TestCase):
    """
    The API server's certificate, from a cluster CA without keyUsage (as
    MicroK8s' is): trusted, as the cluster's own clients trust it, while
    any other CA's is still refused.
    """

    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.folder = Path(cls.temporary.name)
        make_certificates(cls.folder)

        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cls.folder / "server.crt", cls.folder / "server.key")

        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), EmptyObjectHandler)
        cls.server.socket = tls.wrap_socket(cls.server.socket, server_side=True)
        cls.url = f"https://localhost:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.temporary.cleanup()

    def setUp(self):
        # Straight to the server, whatever proxy the environment names.
        patcher = mock.patch.dict(os.environ, {"no_proxy": "*"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def client(self, ca_file: str) -> K8s:
        """
        A client for the test's server that trusts *ca_file* alone.
        """
        return K8s(base=self.url, token="token", ca_file=str(self.folder / ca_file), namespace="sandbox")

    def test_only_the_strict_checks_are_off(self):
        context = k8s.cluster_context(str(self.folder / "ca.crt"))

        self.assertFalse(context.verify_flags & ssl.VERIFY_X509_STRICT)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_python_on_its_own_refuses_this_ca(self):
        # The CA reproduces what the client guards against: Python's own
        # default context, strict from 3.13 on, refuses it.
        context = ssl.create_default_context(cafile=str(self.folder / "ca.crt"))
        if not context.verify_flags & ssl.VERIFY_X509_STRICT:
            self.skipTest("this Python doesn't verify strictly by default")

        with self.assertRaises(urllib.error.URLError) as raised:
            urllib.request.urlopen(self.url + "/version", context=context, timeout=10)

        self.assertIn(STRICT_ERROR, str(raised.exception.reason))

    def test_the_cluster_ca_is_trusted(self):
        self.assertEqual(self.client("ca.crt").request("GET", "/version"), (200, {}))

    def test_another_ca_is_refused(self):
        with self.assertRaises(urllib.error.URLError) as raised:
            self.client("other.crt").request("GET", "/version")

        self.assertIsInstance(raised.exception.reason, ssl.SSLCertVerificationError)


class LogTests(unittest.TestCase):
    """
    A container's log: what is asked of the API server for it.
    """

    def read(self, **options) -> str:
        """
        The URL a log read with *options* asks the API server for.
        """
        client = K8s(env={"K8S_API": "http://127.0.0.1:8001", "K8S_NAMESPACE": "ns"})
        seen: dict = {}

        with mock.patch("urllib.request.urlopen", side_effect=lambda request, **_: FakeResponse(request, seen)):
            client.logs("p-vscode-0", "vscode", **options)

        return seen["url"]

    def test_the_period_or_the_tail_is_what_is_asked_for(self):
        base = "http://127.0.0.1:8001/api/v1/namespaces/ns/pods/p-vscode-0/log?container=vscode"
        limit = f"limitBytes={LOG_BYTES}"

        self.assertEqual(self.read(since_seconds=600), f"{base}&sinceSeconds=600&{limit}")
        self.assertEqual(
            self.read(tail_lines=1000), f"{base}&tailLines=1000&{limit}", "the end of the log, however old"
        )
        self.assertEqual(self.read(), f"{base}&{limit}")

    def test_a_read_has_a_byte_limit(self):
        # The sandbox writes what squid logs just by making requests: however
        # the node rotates logs, a read never holds more than this.
        self.assertIn(f"&limitBytes={LOG_BYTES}", self.read(since_seconds=1800))
        self.assertLessEqual(LOG_BYTES, 16 * 1024 * 1024)

    def test_a_smaller_limit_may_be_asked_for(self):
        self.assertIn("&limitBytes=4096", self.read(limit_bytes=4096))

    def test_a_log_that_isnt_utf8_is_read_all_the_same(self):
        # Whatever the container wrote, a byte of Latin-1 or a character
        # cut by the byte limit: its bad bytes are replaced, never refused.
        client = K8s(env={"K8S_API": "http://127.0.0.1:8001", "K8S_NAMESPACE": "ns"})
        written = "[setup] café\n".encode("latin-1") + "[vscode] setup script: done in 1s\n".encode() + "é".encode()[:1]

        response = mock.MagicMock(status=200)
        response.read.return_value = written
        response.__enter__.return_value = response

        with mock.patch("urllib.request.urlopen", return_value=response):
            text = client.logs("p-vscode-0", "vscode")

        self.assertEqual(text, "[setup] caf\ufffd\n[vscode] setup script: done in 1s\n\ufffd")


class DryRunTests(unittest.TestCase):
    """
    A create made as a dry run: the API server is asked to store nothing.
    """

    def create(self, **options) -> dict:
        """
        The method and URL a create with *options* sends.
        """
        client = K8s(env={"K8S_API": "http://127.0.0.1:8001", "K8S_NAMESPACE": "ns"})
        seen: dict = {}

        def answer(request, **_):
            seen["method"] = request.get_method()
            return FakeResponse(request, seen)

        with mock.patch("urllib.request.urlopen", side_effect=answer):
            client.create("/apis/hardcode-app.github.io/v1alpha1/namespaces/ns/profiles", {"metadata": {}}, **options)

        return seen

    def test_a_dry_run_says_so(self):
        seen = self.create(dry_run=True)

        self.assertEqual(seen["method"], "POST")
        self.assertTrue(seen["url"].endswith("/profiles?dryRun=All"), seen["url"])

    def test_a_create_is_none(self):
        self.assertNotIn("dryRun", self.create()["url"])


class MetadataTests(unittest.TestCase):
    """
    An object's metadata alone (get_metadata), as the operator reads the
    Secrets a profile's spec.envFrom names: PartialObjectMetadata is asked
    for, and whatever else a server sends is dropped.
    """

    SECRET = "/api/v1/namespaces/ns/secrets/p-dev"

    def get_metadata(self, status: int, body: bytes) -> tuple[dict, object]:
        """
        What the request asked for, and what get_metadata gave, when the
        API server answers with *status* and *body*.
        """
        client = K8s(env={"K8S_API": "http://127.0.0.1:8001", "K8S_NAMESPACE": "ns"})
        seen: dict = {}

        def answer(request, **_):
            seen["accept"] = request.get_header("Accept")
            seen["method"] = request.get_method()
            response = FakeResponse(request, seen)
            response.status = status
            response.read = lambda: body
            return response

        with mock.patch("urllib.request.urlopen", side_effect=answer):
            return seen, client.get_metadata(self.SECRET)

    def test_only_the_metadata_is_asked_for(self):
        body = b'{"kind": "PartialObjectMetadata", "metadata": {"name": "p-dev", "labels": {"a": "b"}}}'
        seen, found = self.get_metadata(200, body)

        self.assertEqual(seen["method"], "GET")
        self.assertTrue(seen["accept"].startswith("application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1"))
        self.assertEqual(found, {"metadata": {"name": "p-dev", "labels": {"a": "b"}}})

    def test_whatever_else_comes_is_dropped(self):
        body = b'{"kind": "Secret", "metadata": {"name": "p-dev"}, "data": {"TOKEN": "c2VjcmV0"}}'

        self.assertEqual(self.get_metadata(200, body)[1], {"metadata": {"name": "p-dev"}})

    def test_none_for_a_missing_one(self):
        self.assertIsNone(self.get_metadata(404, b'{"kind": "Status"}')[1])


if __name__ == "__main__":
    unittest.main()
