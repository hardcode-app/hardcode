"""
The HTTP API end to end, with Flask's test client: sign-in with TOTP
enrolment, revocation, the second-factor and password limits, the idle
timeout, cross-site refusals, profiles (names, deletion), languages and
extensions (and how far a VS Code container has got with installing them),
allowlist edits (single, the cluster's shared list, and racing each other),
forwards (a profile's and the shared list's), settings, admins, and signing
out.
"""

import base64
import dataclasses
import json
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from hardcode_admin import manifests, operator, shared, totp, web
from hardcode_admin.auth import ADMIN, MEMBER, Sessions, StoreConflict, Users
from hardcode_admin.web import (
    ACCOUNT_CODE_ATTEMPTS,
    MAX_BODY_BYTES,
    MAX_CODE_ATTEMPTS,
    MAX_EXTENSIONS,
    MAX_FORWARDS,
    MAX_PACKAGES,
    SecretStore,
    create_app,
    extension_status_from_log,
    qr_data_url,
)
from hardcode_cli import langs, packages

from .helpers import FakeK8s, MemoryStore, chart_defaults, policy_changed

try:
    import yaml
except ImportError:  # pragma: no cover - the build image has PyYAML
    yaml = None

REPO = Path(__file__).resolve().parent.parent.parent
TEMPLATE = str(REPO / "template" / "allowlist.txt")
CRD = REPO / "helm" / "hardcode" / "crds" / "profiles.hardcode-app.github.io.yaml"
JSON = {"Content-Type": "application/json"}
POLL = {"X-HardCode-Poll": "1"}
PROFILE_PATH = "/apis/hardcode-app.github.io/v1alpha1/namespaces/test/profiles"

ROOT = "root@example.com"
ROOT_PASSWORD = "bootstrap-password"
SECOND = "second@example.com"
SECOND_PASSWORD = "a-long-enough-password"

# The chart's forwardHostTemplate.
FORWARD_TEMPLATE = "{forward}-{name}.dev.example.com"


class WebTests(unittest.TestCase):
    def setUp(self):
        self.k8s = FakeK8s()
        self.users = Users(MemoryStore())
        self.users.add(ROOT, ROOT_PASSWORD, ADMIN)
        self.now = [1_700_000_000.0]

        self.app = create_app(
            self.k8s,
            self.users,
            {"image": "img:1"},
            cookie_secure="never",
            template_allowlist=TEMPLATE,
            clock=lambda: self.now[0],
            trusted_proxies=["10.0.0.0/8"],
        )
        self.app.testing = True
        self.client = self.app.test_client()

    # -- helpers ---------------------------------------------------------------

    def code(self, email=ROOT):
        """
        The account's current TOTP code, as its authenticator app would show it.
        """
        return totp.totp(self.users.find(email)["totpSecret"], self.now[0])

    def login(self, email=ROOT, password=ROOT_PASSWORD, client=None, **options):
        """
        The password step of signing in.
        """
        return (client or self.client).post("/api/login", json={"email": email, "password": password}, **options)

    def sign_in(self, client=None, email=ROOT, password=ROOT_PASSWORD):
        """
        Both steps of signing in, in a fresh time step (a code is good once).
        """
        client = client or self.client
        self.now[0] += 30

        self.assertEqual(self.login(email, password, client).status_code, 200)
        self.assertEqual(client.post("/api/totp", json={"code": self.code(email)}).status_code, 200)

    def add_second_admin(self):
        """
        A second admin, already enrolled in TOTP, signed in on a client of its own.
        """
        self.users.add(SECOND, SECOND_PASSWORD, ADMIN, must_enrol=False)
        other = self.app.test_client()
        self.sign_in(other, SECOND, SECOND_PASSWORD)
        return other

    def stored_spec(self, name):
        return self.k8s.get(f"{PROFILE_PATH}/{name}")["spec"]

    def allowlist_of(self, name, client=None):
        return (client or self.client).get(f"/api/profiles/{name}").json["allowlist"]

    def entry(self, profile, name, flag=None):
        """
        One entry of a profile's allowlist, as the API shows it.
        """
        for entry in self.allowlist_of(profile):
            if entry["entry"] == name and (flag is None or entry["flag"] == flag):
                return entry
        return None

    def provided_languages(self, name, client=None):
        """
        The languages whose entries a profile's allowlist has, as the API
        (*client*'s, or the test's own) shows it.
        """
        entries = self.allowlist_of(name, client)
        return sorted({entry["language"] for entry in entries if entry["provided"] and entry["language"]})

    def extension(self, name, op, extension_id):
        """
        One edit of a profile's own extensions.
        """
        return self.client.post(f"/api/profiles/{name}/extensions", json={"op": op, "id": extension_id})

    def packages(self, name, op, *names):
        """
        One edit of a profile's own Ubuntu packages.
        """
        return self.client.post(f"/api/profiles/{name}/packages", json={"op": op, "names": list(names)})

    # -- signing in ------------------------------------------------------------

    def test_login_and_enrolment(self):
        self.assertEqual(self.client.get("/api/profiles").status_code, 401)
        self.assertEqual(self.login(password="nope").status_code, 401)
        self.assertEqual(self.client.post("/api/login", data="x", content_type="text/plain").status_code, 415)

        response = self.login()
        self.assertEqual(response.json["next"], "enrol")
        self.assertTrue(response.json["otpauth"].startswith("otpauth://totp/HardCode:root%40example.com"))
        self.assertIn("hc_session=", response.headers.get("Set-Cookie", ""))
        self.assertEqual(self.client.get("/api/profiles").status_code, 401, "password alone is not enough")

        self.assertEqual(self.client.post("/api/totp", json={"code": "000000"}).status_code, 401)
        self.assertEqual(self.client.post("/api/totp", json={"code": self.code()}).status_code, 200)
        self.assertTrue(self.users.find(ROOT)["totpEnrolled"])
        self.assertEqual(
            self.client.get("/api/me").json,
            {
                "email": ROOT,
                "namespace": "test",
                "role": "admin",
                "rights": None,
                "mail": False,
                "vscodeHostTemplate": "",
                "forwardHostTemplate": "",
                "declarative": False,
                "accessOptions": [],
                "accessDefault": "",
                "egressOptions": [],
                "crdProblem": "",
            },
        )

        self.assertEqual(self.login().json, {"next": "totp"}, "enrolled users just enter a code")

        self.assertEqual(self.client.post("/api/logout", json={}).status_code, 200)
        self.assertIsNone(self.client.get("/api/me").json)
        self.assertEqual(self.client.get("/api/profiles").status_code, 401)

    def test_a_code_is_accepted_once(self):
        self.sign_in()
        code = self.code()
        self.client.post("/api/logout", json={})

        self.login()
        replay = self.client.post("/api/totp", json={"code": code})
        self.assertEqual(replay.status_code, 401, "replay of the code that just signed in")

        self.now[0] += 30
        self.assertEqual(self.client.post("/api/totp", json={"code": self.code()}).status_code, 200)

    def test_second_factor_attempts_are_limited(self):
        self.login()

        for _ in range(MAX_CODE_ATTEMPTS - 1):
            self.assertEqual(self.client.post("/api/totp", json={"code": "000000"}).json["error"], "wrong code")
        self.assertIn("too many", self.client.post("/api/totp", json={"code": "000000"}).json["error"])

        self.assertEqual(
            self.client.post("/api/totp", json={"code": self.code()}).json["error"],
            "sign in first",
            "the challenge is gone",
        )
        self.assertEqual(self.login().status_code, 200, "the password stage isn't locked by code guesses")

    def test_the_code_budget_spans_challenges(self):
        self.users.add("enrolled@example.com", SECOND_PASSWORD, ADMIN, must_enrol=False)

        rounds = ACCOUNT_CODE_ATTEMPTS // MAX_CODE_ATTEMPTS
        for _ in range(rounds):
            self.assertEqual(self.login("enrolled@example.com", SECOND_PASSWORD).status_code, 200)
            for _ in range(MAX_CODE_ATTEMPTS):
                self.assertEqual(self.client.post("/api/totp", json={"code": "000000"}).status_code, 401)

        self.assertEqual(
            self.login("enrolled@example.com", SECOND_PASSWORD).status_code,
            200,
            "the password step is not what is limited",
        )

        self.now[0] += 30
        response = self.client.post("/api/totp", json={"code": self.code("enrolled@example.com")})
        self.assertEqual(
            response.status_code,
            429,
            "a new challenge doesn't buy more guesses: the budget is the account's",
        )
        self.assertEqual(self.client.get("/api/me").json, None, "and that session is gone")

        other = self.app.test_client()
        self.assertEqual(self.login("enrolled@example.com", SECOND_PASSWORD, other).status_code, 200)
        self.assertEqual(
            other.post("/api/totp", json={"code": self.code("enrolled@example.com")}).status_code,
            429,
            "from another client too",
        )

    def test_login_throttle_keys_on_the_canonical_address(self):
        for _ in range(8):
            self.login(password="nope")

        self.assertEqual(self.login().status_code, 429)
        self.assertEqual(
            self.login("  Root@Example.com ").status_code,
            429,
            "whitespace and case don't buy a new bucket",
        )
        self.assertEqual(
            self.login(headers={"X-Forwarded-For": "203.0.113.9"}).status_code,
            429,
            "the test client's 127.0.0.1 isn't a trusted proxy, so the header is ignored",
        )
        self.assertEqual(
            self.login(
                environ_base={"REMOTE_ADDR": "10.1.2.3"},
                headers={"X-Forwarded-For": "203.0.113.9"},
            ).status_code,
            200,
            "a trusted proxy's header is believed",
        )

    def test_a_proxy_that_appends_doesnt_let_the_client_pick_its_address(self):
        # The proxy adds the address it saw to whatever X-Forwarded-For the
        # client sent: the left of the header is the client's to write.
        def from_client(claimed):
            return self.login(
                password="nope",
                environ_base={"REMOTE_ADDR": "10.0.0.2"},
                headers={"X-Forwarded-For": f"{claimed}, 203.0.113.10"},
            )

        for number in range(8):
            from_client(f"198.51.100.{number + 1}")

        self.assertEqual(from_client("198.51.100.99").status_code, 429, "the same client, whatever it claims")

    def test_the_client_is_the_first_address_no_trusted_proxy_added(self):
        # Two proxies of ours: the load balancer (10.0.0.5) added the client,
        # the Ingress controller (10.0.0.2) added the load balancer.
        for _ in range(8):
            self.login(
                password="nope",
                environ_base={"REMOTE_ADDR": "10.0.0.2"},
                headers={"X-Forwarded-For": "198.51.100.1, 203.0.113.10, 10.0.0.5"},
            )

        blocked = self.login(
            environ_base={"REMOTE_ADDR": "10.0.0.2"},
            headers={"X-Forwarded-For": "203.0.113.10, 10.0.0.5"},
        )
        other = self.login(
            environ_base={"REMOTE_ADDR": "10.0.0.2"},
            headers={"X-Forwarded-For": "203.0.113.11, 10.0.0.5"},
        )
        self.assertEqual((blocked.status_code, other.status_code), (429, 200))

    def test_unknown_and_known_addresses_cost_the_same_password_check(self):
        with mock.patch.object(web, "check_password", wraps=web.check_password) as checks:
            self.login("nobody@example.com", "whatever-this-is")
            self.assertEqual(checks.call_count, 1, "an unknown address still runs scrypt")

            self.login(ROOT, "whatever-this-is")
            self.assertEqual(checks.call_count, 2)

    def test_account_level_throttle(self):
        # Forty wrong passwords, each from a different address behind a
        # different trusted proxy.
        for number in range(40):
            self.login(
                password="nope",
                environ_base={"REMOTE_ADDR": f"10.9.{number // 250}.{number % 250 + 1}"},
                headers={"X-Forwarded-For": f"198.51.100.{number + 1}"},
            )

        self.assertEqual(
            self.login(environ_base={"REMOTE_ADDR": "10.8.8.8"}).status_code,
            429,
            "forty failures from forty addresses still lock the account for the window",
        )

    def test_the_pages_refresh_does_not_hold_off_the_idle_timeout(self):
        # An app whose sessions run on the test's clock.
        app = create_app(
            self.k8s,
            self.users,
            cookie_secure="never",
            template_allowlist=TEMPLATE,
            sessions=Sessions(clock=lambda: self.now[0]),
            clock=lambda: self.now[0],
        )
        client = app.test_client()
        idle = Sessions().idle

        # Nothing but the page's refresh since signing in.
        self.sign_in(client)
        self.now[0] += idle - 600
        self.assertEqual(client.get("/api/profiles", headers=POLL).status_code, 200)
        self.now[0] += 601
        self.assertEqual(
            client.get("/api/profiles", headers=POLL).status_code,
            401,
            "an open tab nobody uses times out",
        )

        # Someone using the page in between keeps the session.
        self.sign_in(client)
        self.now[0] += idle - 600
        self.assertEqual(client.get("/api/profiles").status_code, 200)
        self.now[0] += 601
        self.assertEqual(client.get("/api/profiles", headers=POLL).status_code, 200)

    # -- revocation ------------------------------------------------------------

    def test_removed_admins_lose_their_sessions(self):
        other = self.add_second_admin()
        self.assertEqual(other.get("/api/profiles").status_code, 200)

        self.sign_in()
        self.assertEqual(self.client.delete("/api/users/second%40example.com", headers=JSON).status_code, 200)

        self.assertEqual(other.get("/api/profiles").status_code, 401)
        self.assertEqual(other.post("/api/profiles", json={"name": "sneaky"}).status_code, 401)
        self.assertIsNone(other.get("/api/me").json)

    def test_password_change_and_totp_reset_revoke_other_sessions(self):
        other = self.add_second_admin()
        self.sign_in()

        changed = self.client.post(
            "/api/users/second%40example.com/password", json={"password": "another-long-password"}
        )
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(other.get("/api/profiles").status_code, 401, "the old session is gone")

        self.sign_in(other, SECOND, "another-long-password")
        self.assertEqual(other.get("/api/profiles").status_code, 200)

        self.assertEqual(self.client.post("/api/users/second%40example.com/reset-totp", json={}).status_code, 200)
        self.assertEqual(other.get("/api/profiles").status_code, 401)

        changed = self.client.post("/api/users/root%40example.com/password", json={"password": "my-own-new-password"})
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(
            self.client.get("/api/profiles").status_code,
            200,
            "changing your own password keeps your session",
        )

        self.assertEqual(self.client.post("/api/users/root%40example.com/reset-totp", json={}).status_code, 200)
        self.assertEqual(
            self.client.get("/api/profiles").status_code,
            401,
            "resetting your own 2FA signs you out to enrol again",
        )

    # -- cross-site requests ---------------------------------------------------

    def test_auto_marks_the_cookie_secure_for_https(self):
        app = create_app(self.k8s, self.users, {"image": "img:1"}, cookie_secure="auto", template_allowlist=TEMPLATE)
        body = {"email": ROOT, "password": ROOT_PASSWORD}

        def cookie(**options) -> str:
            return app.test_client().post("/api/login", json=body, **options).headers.get("Set-Cookie", "")

        self.assertIn("Secure", cookie(base_url="https://admin.example.com"), "HTTPS to the admin itself")
        self.assertIn("Secure", cookie(headers={"X-Forwarded-Proto": "https"}), "HTTPS to the proxy in front of it")
        self.assertNotIn("Secure", cookie(), "plain HTTP, a port-forward")

    def test_request_bodies_are_capped(self):
        # Anyone who can reach the sign-in page could otherwise have the
        # admin read and parse as much as they send.
        huge = json.dumps({"email": "x" * MAX_BODY_BYTES, "password": "not this one"})
        refused = self.client.post("/api/login", data=huge, headers=JSON)
        self.assertEqual(refused.status_code, 413)
        self.assertIn("too large: at most 1024 KiB", refused.json["error"])

        # Refused on the length a request declares, before any of it is read.
        declared = self.client.post(
            "/api/login",
            data="{}",
            headers=JSON,
            environ_overrides={"CONTENT_LENGTH": str(1 << 30)},
        )
        self.assertEqual(declared.status_code, 413)

        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})

        entries = "a.example.com\n"
        too_many = self.client.patch(
            "/api/profiles/team-a", json={"allowlist": entries * (MAX_BODY_BYTES // len(entries))}
        )
        self.assertEqual(too_many.status_code, 413, "signed in too")

        thousand = self.client.patch("/api/profiles/team-a", json={"allowlist": entries * 1000})
        self.assertEqual(thousand.status_code, 200, "an allowlist of a thousand entries is well within it")

    def test_writes_need_json_and_the_same_origin(self):
        self.sign_in()

        def create(headers):
            return self.client.post("/api/profiles", json={"name": "x"}, headers=headers).status_code

        self.assertEqual(
            self.client.post(
                "/api/users/root%40example.com/reset-totp", data="", content_type="text/plain"
            ).status_code,
            415,
        )
        self.assertEqual(
            self.client.delete("/api/profiles/nope").status_code,
            415,
            "even a bodiless write names the content type",
        )

        self.assertEqual(create({"Origin": "http://evil.example"}), 403)
        self.assertEqual(create({"Origin": "http://sandbox.localhost"}), 403, "a sibling origin is still foreign")
        self.assertEqual(create({"Sec-Fetch-Site": "same-site"}), 403)
        self.assertEqual(create({"Origin": "http://localhost", "Sec-Fetch-Site": "same-origin"}), 201)

        self.assertEqual(
            self.client.get("/api/profiles", headers={"Origin": "http://evil.example"}).status_code,
            200,
            "reads aren't the concern",
        )

    # -- profiles --------------------------------------------------------------

    def test_profiles_and_allowlists(self):
        self.sign_in()

        # Creating, and copying.
        self.assertEqual(self.client.get("/api/profiles").json, [])
        self.assertEqual(self.client.post("/api/profiles", json={"name": "Bad Name"}).status_code, 400)

        response = self.client.post("/api/profiles", json={"name": "team-a", "vscodeHost": "a.example.com"})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["name"], "team-a")
        self.assertGreater(response.json["entries"], 50, "the template allowlist")
        self.assertEqual(self.client.post("/api/profiles", json={"name": "team-a"}).status_code, 409)

        response = self.client.post("/api/profiles", json={"name": "team-b", "from": "team-a", "image": "img:old"})
        self.assertEqual((response.status_code, response.json["image"]), (201, "img:old"))
        self.assertEqual(response.json["vscodeHost"], "", "a copy doesn't take the source's Ingress host")
        self.assertEqual(
            response.json["entries"],
            self.client.get("/api/profiles/team-a").json["entries"],
            "but does take its allowlist",
        )
        self.assertEqual(len(self.client.get("/api/profiles").json), 2)
        self.assertEqual(self.client.get("/api/profiles/nope").status_code, 404)

        # One profile's allowlist.
        def edit(body):
            return self.client.post("/api/profiles/team-a/allowlist", json=body)

        self.assertEqual(
            edit({"op": "add", "entry": "github.com/ourcompany", "flag": "rw"}).json, policy_changed(self.now[0])
        )

        detail = self.client.get("/api/profiles/team-a").json
        entry = self.entry("team-a", "github.com/ourcompany")
        self.assertEqual((entry["flag"], entry["enabled"], entry["kind"]), ("rw", True, "path"))
        self.assertEqual(detail["access"]["url"], f"https://a.example.com/?tkn={detail['access']['token']}")

        self.assertEqual(edit({"op": "add", "entry": "com"}).status_code, 400)
        self.assertEqual(edit({"op": "bogus", "entry": "x.org"}).status_code, 400)
        self.assertEqual(edit({"op": "add"}).status_code, 400)
        self.assertEqual(edit(["not", "an", "object"]).status_code, 400)

        edit({"op": "disable", "entry": "github.com/ourcompany"})
        self.assertFalse(self.entry("team-a", "github.com/ourcompany")["enabled"])
        edit({"op": "remove", "entry": "github.com/ourcompany"})
        self.assertIsNone(self.entry("team-a", "github.com/ourcompany"))

        # Settings, and the whole allowlist as text.
        response = self.client.patch(
            "/api/profiles/team-b",
            json={"suspended": True, "image": "img:new", "home": {"size": "50Gi"}, "ignored": 1},
        )
        self.assertEqual((response.json["suspended"], response.json["image"]), (True, "img:new"))
        self.assertIs(
            self.client.patch("/api/profiles/team-b", json={"suspended": 0}).json["suspended"],
            False,
            "coerced to a boolean",
        )

        self.assertEqual(self.client.patch("/api/profiles/team-b", json={"allowlist": "com\n"}).status_code, 400)
        self.assertEqual(
            self.client.patch("/api/profiles/team-b", json={"allowlist": "pypi.org\nexample.com"}).status_code,
            200,
        )
        self.assertEqual(
            self.stored_spec("team-b")["allowlist"],
            "pypi.org\nexample.com\n",
            "text edits end with a newline",
        )

        # Deleting.
        self.assertEqual(self.client.delete("/api/profiles/team-b", headers=JSON).status_code, 200)
        self.assertEqual(self.client.get("/api/profiles/team-b").status_code, 404)

        self.assertEqual(self.client.get("/api/template").json["allowlist"], Path(TEMPLATE).read_text(encoding="utf-8"))

    def test_empty_image_means_inherit(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a", "image": "img:mine"})

        response = self.client.patch("/api/profiles/team-a", json={"image": "", "vscodeHost": " "})

        self.assertEqual(response.json["image"], "img:1", "the operator's default again")
        self.assertNotIn("image", self.stored_spec("team-a"))
        self.assertNotIn("vscodeHost", self.stored_spec("team-a"))

    def test_racing_allowlist_edits_both_survive(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})
        self.client.post("/api/profiles/team-a/allowlist", json={"op": "add", "entry": "old.example"})

        def someone_else_adds_first(patched_path, patch):
            # Another admin's edit lands between our read and our write.
            self.k8s.before_patch = None
            current = self.stored_spec("team-a")["allowlist"]
            self.k8s.merge_patch(f"{PROFILE_PATH}/team-a", {"spec": {"allowlist": current + "new.example\n"}})

        self.k8s.before_patch = someone_else_adds_first
        response = self.client.post("/api/profiles/team-a/allowlist", json={"op": "disable", "entry": "old.example"})
        self.assertEqual(response.json, policy_changed(self.now[0]))

        enabled = {entry["entry"]: entry["enabled"] for entry in self.allowlist_of("team-a")}
        self.assertEqual(
            (enabled["old.example"], enabled["new.example"]),
            (False, True),
            "the revocation stuck and the other edit wasn't lost",
        )

    def test_an_editor_opened_before_a_change_cannot_overwrite_it(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})
        self.client.post("/api/profiles/team-a/allowlist", json={"op": "add", "entry": "github.com", "flag": "ssh"})

        # A opens the text editor; then B revokes the SSH entry.
        opened = self.client.get("/api/profiles/team-a").json
        self.assertTrue(opened["version"])
        self.client.post("/api/profiles/team-a/allowlist", json={"op": "disable", "entry": "github.com", "flag": "ssh"})

        response = self.client.patch(
            "/api/profiles/team-a",
            json={"allowlist": opened["spec"]["allowlist"] + "new.example\n", "version": opened["version"]},
        )
        self.assertEqual(response.status_code, 409, "A's save is refused: the text it edited is stale")
        self.assertIn("since you opened it", response.json["error"])
        self.assertFalse(self.entry("team-a", "github.com", flag="ssh")["enabled"], "the revocation stands")

        fresh = self.client.get("/api/profiles/team-a").json
        response = self.client.patch("/api/profiles/team-a", json={"suspended": True, "version": fresh["version"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.client.patch("/api/profiles/team-a", json={"suspended": False}).status_code,
            200,
            "without a version, a single-field change still goes through",
        )

    def test_host_names_are_validated(self):
        self.sign_in()

        bad = self.client.post("/api/profiles", json={"name": "team-a", "vscodeHost": "https://bad.example"})
        self.assertEqual(bad.status_code, 400)

        good = self.client.post("/api/profiles", json={"name": "team-a", "vscodeHost": "Team-A.Code.Example.com"})
        self.assertEqual(good.json["vscodeHost"], "team-a.code.example.com")

        self.assertEqual(
            self.client.patch("/api/profiles/team-a", json={"vscodeHost": "no host/with/path"}).status_code,
            400,
        )
        self.assertEqual(self.client.patch("/api/profiles/team-a", json={"vscodeHost": ""}).json["vscodeHost"], "")
        self.assertEqual(self.client.get("/api/me").json["vscodeHostTemplate"], "", "no template: as before")

    def test_with_the_charts_host_template_the_name_makes_the_host(self):
        self.with_chart(vscodeHostTemplate="hardcode-{name}.example.com")

        self.assertEqual(self.client.get("/api/me").json["vscodeHostTemplate"], "hardcode-{name}.example.com")
        self.assertEqual(self.client.get("/api/profiles/team-a").json["vscodeHost"], "hardcode-team-a.example.com")

        # A host of the profile's own is the template's to give: refused at
        # creation and afterwards, though clearing one stays possible.
        created = self.client.post("/api/profiles", json={"name": "team-b", "vscodeHost": "intranet.example.com"})
        self.assertEqual(created.status_code, 400)
        self.assertEqual(created.json["error"], web.HOST_FROM_TEMPLATE)

        changed = self.client.patch("/api/profiles/team-a", json={"vscodeHost": "intranet.example.com"})
        self.assertEqual((changed.status_code, changed.json["error"]), (400, web.HOST_FROM_TEMPLATE))
        self.assertEqual(self.client.patch("/api/profiles/team-a", json={"vscodeHost": ""}).status_code, 200)

    def test_a_name_too_long_for_the_host_template_is_refused(self):
        # A 32 character name's first part would be 73 characters.
        self.with_chart(vscodeHostTemplate="{name}-" + "x" * 40 + ".example.com")
        name = "a" * 32

        refused = self.client.post("/api/profiles", json={"name": name})
        self.assertEqual(refused.status_code, 400)
        self.assertIn(f"would be {name}-{'x' * 40}.example.com, which isn't a host name", refused.json["error"])
        self.assertIn("choose a shorter name", refused.json["error"])
        self.assertIsNone(self.k8s.get(f"{PROFILE_PATH}/{name}"))

    def test_a_name_whose_host_another_ingress_serves_is_refused(self):
        self.with_chart(vscodeHostTemplate="hardcode-{name}.example.com")
        self.k8s.create(
            "/apis/networking.k8s.io/v1/namespaces/test/ingresses",
            {
                "apiVersion": "networking.k8s.io/v1",
                "kind": "Ingress",
                "metadata": {"name": "hc-hardcode-admin", "namespace": "test"},
                "spec": {"rules": [{"host": "hardcode-admin.example.com"}]},
            },
        )

        refused = self.client.post("/api/profiles", json={"name": "admin"})
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(
            refused.json["error"],
            "name: this cluster's VS Code host for admin would be hardcode-admin.example.com, which is already "
            "the host of the Ingress hc-hardcode-admin; choose another name",
        )
        self.assertIsNone(self.k8s.get(f"{PROFILE_PATH}/admin"))

        # One whose host another Ingress took since has no address of its own.
        access = self.client.get("/api/profiles/team-a").json["access"]
        self.assertEqual((access["host"], access["hostTaken"]), ("hardcode-team-a.example.com", ""))

        self.k8s.create(
            "/apis/networking.k8s.io/v1/namespaces/test/ingresses",
            {
                "apiVersion": "networking.k8s.io/v1",
                "kind": "Ingress",
                "metadata": {"name": "theirs", "namespace": "test"},
                "spec": {"rules": [{"host": "hardcode-team-a.example.com"}]},
            },
        )
        access = self.client.get("/api/profiles/team-a").json["access"]
        self.assertEqual(access["host"], "")
        self.assertEqual(access["hostTaken"], "hardcode-team-a.example.com is already the host of the Ingress theirs")
        self.assertTrue(access["url"].startswith("http://localhost:8000/"), "reached with a port-forward")

    def test_without_the_template_any_host_is_as_before(self):
        self.sign_in()
        self.k8s.create(
            "/apis/networking.k8s.io/v1/namespaces/test/ingresses",
            {
                "apiVersion": "networking.k8s.io/v1",
                "kind": "Ingress",
                "metadata": {"name": "theirs", "namespace": "test"},
                "spec": {"rules": [{"host": "shared.example.com"}]},
            },
        )

        created = self.client.post("/api/profiles", json={"name": "team-a", "vscodeHost": "shared.example.com"})
        self.assertEqual((created.status_code, created.json["vscodeHost"]), (201, "shared.example.com"))
        self.assertEqual(self.client.get("/api/profiles/team-a").json["access"]["host"], "shared.example.com")

    def test_stale_settings_are_refused(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})

        def someone_else_changes_the_image(patched_path, patch):
            self.k8s.before_patch = None
            self.k8s.merge_patch(f"{PROFILE_PATH}/team-a", {"spec": {"image": "img:other"}})

        self.k8s.before_patch = someone_else_changes_the_image
        response = self.client.patch("/api/profiles/team-a", json={"suspended": True})

        self.assertEqual(response.status_code, 409)
        self.assertIn("changed meanwhile", response.json["error"])

    def test_a_status_write_does_not_make_an_open_editor_stale(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})
        opened = self.client.get("/api/profiles/team-a").json

        # The operator reports on the profile meanwhile, as it does all the time.
        self.k8s.merge_patch(f"{PROFILE_PATH}/team-a/status", {"status": {"phase": "Ready"}})

        response = self.client.patch(
            "/api/profiles/team-a",
            json={"allowlist": "pypi.org\n", "version": opened["version"]},
        )
        self.assertEqual(response.status_code, 200, "a status write isn't a change to what was being edited")

        response = self.client.patch("/api/profiles/team-a", json={"suspended": True, "version": opened["version"]})
        self.assertEqual(response.status_code, 409, "a spec change (the save above) is")
        self.assertIn("since you opened it", response.json["error"])

    def test_volume_sizes_are_validated(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})

        def settings(body):
            return self.client.patch("/api/profiles/team-a", json=body)

        response = settings({"home": {"size": "50GB"}})
        self.assertEqual(response.status_code, 400, "the operator couldn't compare it, and the profile would fail")
        self.assertEqual(response.json["error"], "home size: a size such as 20Gi or 500Mi")
        self.assertNotIn("home", self.stored_spec("team-a"))

        self.assertEqual(settings({"docker": {"enabled": True, "size": "lots"}}).status_code, 400)
        self.assertEqual(settings({"shared": {"size": "5 Gi"}}).status_code, 400)

        self.assertEqual(settings({"home": {"size": " 50Gi "}}).status_code, 200)
        self.assertEqual(self.stored_spec("team-a")["home"], {"size": "50Gi"})
        self.assertEqual(settings({"home": {"size": ""}}).status_code, 200, "empty means inherit")

    def test_names_start_with_a_letter(self):
        self.sign_in()

        response = self.client.post("/api/profiles", json={"name": "1team"})
        self.assertEqual(response.status_code, 400, "its Services (1team-dns, ...) couldn't be created")
        self.assertIn("starting with a letter", response.json["error"])
        self.assertEqual(self.client.post("/api/profiles", json={"name": "team-1"}).status_code, 201)

        self.assertIn(
            f"matches('{web.NAME_OK.pattern}')",
            CRD.read_text(encoding="utf-8"),
            "the CRD refuses the names the admin refuses",
        )

    def test_a_profile_being_deleted_says_so(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})
        self.k8s.merge_patch(f"{PROFILE_PATH}/team-a/status", {"status": {"phase": "Ready"}})

        # Kubernetes marks it, and keeps it until everything it owned is gone.
        self.k8s.store[f"{PROFILE_PATH}/team-a"]["metadata"]["deletionTimestamp"] = "2026-10-10T00:00:00Z"

        self.assertEqual(self.client.get("/api/profiles").json[0]["phase"], "Deleting", "not the Ready it last had")
        self.assertEqual(self.client.get("/api/profiles/team-a").json["phase"], "Deleting")

        response = self.client.post("/api/profiles", json={"name": "team-a"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["error"], "profile 'team-a' is still being deleted; try again in a moment")

    def test_blocked_traffic(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})
        self.assertEqual(self.client.get("/api/profiles/team-a/blocked").json, [])

        squid_pod = {
            "metadata": {
                "name": "team-a-squid-1",
                "labels": {"hardcode-app.github.io/profile": "team-a", "hardcode-app.github.io/component": "squid"},
            },
            "status": {},
        }
        self.k8s.pods = [squid_pod]
        self.k8s.logs_by_pod["team-a-squid-1/squid"] = (
            "1 0 10.0.0.1 TCP_DENIED/403 1 GET https://example.com/x - HIER_NONE/- -\n"
        )

        items = self.client.get("/api/profiles/team-a/blocked?since=2h").json

        self.assertEqual((items[0]["host"], items[0]["count"]), ("example.com", 1))

    # -- languages and extensions ----------------------------------------------

    def test_the_catalogue(self):
        self.sign_in()
        catalogue = self.client.get("/api/languages").json

        self.assertEqual([entry["key"] for entry in catalogue], list(langs.LANGS))
        python = catalogue[0]
        self.assertEqual((python["name"], python["kind"]), ("Python", "language"))
        self.assertIn("pypi.org", python["domains"])
        self.assertIn("ms-python.python", python["extensions"])
        self.assertNotIn("enabled", python, "whether it is on is each profile's own")

    def test_a_profile_shows_its_languages_and_extensions(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})
        self.assertNotIn("languages", self.stored_spec("team-a"), "none of its own: every one")

        detail = self.client.get("/api/profiles/team-a").json

        self.assertEqual([lang["key"] for lang in detail["languages"]], list(langs.LANGS))
        self.assertTrue(all(lang["enabled"] for lang in detail["languages"]))
        self.assertEqual(detail["extensions"], langs.extension_sources(list(langs.LANGS), []))
        self.assertEqual(self.entry("team-a", "pypi.org")["language"], "python")
        self.assertEqual(
            self.entry("team-a", "api.anthropic.com")["language"], "claude_cli", "the coding agent's block"
        )
        self.assertEqual(
            self.entry("team-a", "update.code.visualstudio.com")["language"], "", "not in a language block"
        )

        self.assertEqual(self.client.get("/api/profiles").json[0]["languages"], list(langs.LANGS))

    def test_new_languages_bring_their_entries(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})
        self.client.post("/api/profiles/team-a/allowlist", json={"op": "add", "entry": "github.com/ourcompany"})
        self.client.post("/api/profiles/team-a/allowlist", json={"op": "disable", "entry": "crates.io"})
        own = self.stored_spec("team-a")["allowlist"]

        patches = len(self.k8s.patched)
        response = self.client.patch("/api/profiles/team-a", json={"languages": ["js", "python", "docker"]})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["languages"], ["python", "node", "docker"], "normalised, in catalogue order")
        self.assertEqual(len(self.k8s.patched) - patches, 1, "one write")

        spec = self.stored_spec("team-a")
        self.assertEqual(spec["languages"], ["python", "node", "docker"])
        self.assertEqual(spec["allowlist"], own, "the profile's own allowlist isn't touched")
        self.assertEqual(self.provided_languages("team-a"), ["node", "python"])
        self.assertIsNotNone(self.entry("team-a", "github.com/ourcompany"), "entries of your own stay")

        # Back on: its entries come back, one switched off still off.
        self.client.patch("/api/profiles/team-a", json={"languages": ["python", "node", "rust"]})
        self.assertEqual(self.provided_languages("team-a"), ["node", "python", "rust"])
        self.assertTrue(self.entry("team-a", "static.crates.io")["enabled"])
        self.assertFalse(self.entry("team-a", "crates.io")["enabled"])

        # None at all.
        self.client.patch("/api/profiles/team-a", json={"languages": []})
        self.assertEqual((self.stored_spec("team-a")["languages"], self.provided_languages("team-a")), ([], []))

    def test_provided_entries_are_switched_not_deleted(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a", "languages": ["rust"]})
        self.client.post("/api/profiles", json={"name": "team-b", "languages": ["rust"]})

        vscode = self.entry("team-a", "update.code.visualstudio.com")
        self.assertEqual((vscode["provided"], vscode["source"], vscode["section"]), (True, "vscode", "VS Code"))

        response = self.client.post("/api/profiles/team-a/allowlist", json={"op": "disable", "entry": "crates.io"})
        self.assertEqual((response.status_code, response.json), (200, policy_changed(self.now[0])))
        self.assertIn("\noff crates.io\n", self.stored_spec("team-a")["allowlist"])
        self.assertFalse(self.entry("team-a", "crates.io")["enabled"])

        response = self.client.post("/api/profiles/team-a/allowlist", json={"op": "remove", "entry": "crates.io"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("comes with Rust and can't be deleted", response.json["error"])

        added = self.client.post("/api/profiles/team-a/allowlist", json={"op": "add", "entry": "crates.io"})
        self.assertEqual(added.json, policy_changed(self.now[0]), "adding it switches it back on")
        self.assertTrue(self.entry("team-a", "crates.io")["enabled"])

        self.assertTrue(self.entry("team-b", "crates.io")["enabled"], "another profile is left alone")

    def test_new_languages_survive_a_concurrent_allowlist_edit(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})

        def someone_else_adds_first(patched_path, patch):
            # Another admin's allowlist edit lands between our read and our write.
            self.k8s.before_patch = None
            current = self.stored_spec("team-a")["allowlist"]
            self.k8s.merge_patch(f"{PROFILE_PATH}/team-a", {"spec": {"allowlist": current + "new.example\n"}})

        self.k8s.before_patch = someone_else_adds_first
        response = self.client.patch("/api/profiles/team-a", json={"languages": ["go"]})

        self.assertEqual(response.status_code, 200, "made again on top of the other edit")
        self.assertEqual(self.provided_languages("team-a"), ["go"])
        self.assertIsNotNone(self.entry("team-a", "new.example"), "and the other edit wasn't lost")

    def test_languages_are_checked(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})

        response = self.client.patch("/api/profiles/team-a", json={"languages": ["python", "cobol"]})
        self.assertEqual(response.status_code, 400)
        self.assertIn("unknown language 'cobol'. One of: python,", response.json["error"])

        response = self.client.patch("/api/profiles/team-a", json={"languages": "python"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("a list of language keys", response.json["error"])
        self.assertNotIn("languages", self.stored_spec("team-a"), "nothing was written")

        opened = self.client.get("/api/profiles/team-a").json
        self.client.post("/api/profiles/team-a/allowlist", json={"op": "add", "entry": "new.example"})
        response = self.client.patch("/api/profiles/team-a", json={"languages": ["go"], "version": opened["version"]})
        self.assertEqual(response.status_code, 409, "a version names what the change was made on")

    def test_creating_with_languages(self):
        self.sign_in()
        template = Path(TEMPLATE).read_text(encoding="utf-8")

        response = self.client.post("/api/profiles", json={"name": "team-a", "languages": ["go", "docker"]})
        self.assertEqual((response.status_code, response.json["languages"]), (201, ["go", "docker"]))
        self.assertEqual(self.provided_languages("team-a"), ["go"])
        self.assertEqual(self.stored_spec("team-a")["allowlist"], template, "the provided entries aren't stored")

        # A copy keeps its source's languages and allowlist, unless it is
        # given languages of its own.
        self.client.post("/api/profiles/team-a/allowlist", json={"op": "add", "entry": "github.com/ourcompany"})
        self.client.post("/api/profiles", json={"name": "team-b", "from": "team-a"})
        self.assertEqual(self.stored_spec("team-b")["languages"], ["go", "docker"])
        self.assertEqual(self.stored_spec("team-b")["allowlist"], self.stored_spec("team-a")["allowlist"])

        self.client.post("/api/profiles", json={"name": "team-c", "from": "team-a", "languages": ["python"]})
        self.assertEqual(self.stored_spec("team-c")["languages"], ["python"])
        self.assertEqual(self.provided_languages("team-c"), ["python"])
        self.assertIsNotNone(self.entry("team-c", "github.com/ourcompany"), "the copied entries stay")

        # From the template without languages: none of its own, every block.
        self.client.post("/api/profiles", json={"name": "team-d"})
        self.assertNotIn("languages", self.stored_spec("team-d"))
        self.assertEqual(self.stored_spec("team-d")["allowlist"], template)

        self.assertEqual(
            self.client.post("/api/profiles", json={"name": "team-e", "languages": ["x"]}).status_code, 400
        )
        self.assertIsNone(self.k8s.get(f"{PROFILE_PATH}/team-e"))

    def test_a_template_profile_follows_the_charts_default_languages(self):
        app = create_app(
            self.k8s,
            self.users,
            {"languages": ["rust"]},
            cookie_secure="never",
            template_allowlist=TEMPLATE,
            clock=lambda: self.now[0],
        )
        client = app.test_client()
        self.sign_in(client)

        client.post("/api/profiles", json={"name": "team-a"})

        self.assertNotIn("languages", self.stored_spec("team-a"), "it keeps inheriting the default")
        self.assertEqual(self.provided_languages("team-a", client), ["rust"], "and its allowlist opens what that needs")
        self.assertEqual(client.get("/api/profiles").json[0]["languages"], ["rust"])

    def test_extensions(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a", "languages": ["python"]})

        response = self.extension("team-a", "add", "EAmodio.GitLens")
        self.assertEqual(response.json, {"changed": True, "message": "added extension eamodio.gitlens"})
        self.assertEqual(self.stored_spec("team-a")["extensions"], ["eamodio.gitlens"])
        self.assertEqual(self.extension("team-a", "add", "eamodio.gitlens").json["changed"], False)

        # What the VS Code container gets anyway.
        response = self.extension("team-a", "add", "ms-python.python")
        self.assertEqual(response.json, {"changed": False, "message": "ms-python.python already comes with Python"})
        response = self.extension("team-a", "add", "redhat.vscode-yaml")
        self.assertEqual(response.json["message"], "redhat.vscode-yaml already comes with every VS Code container")

        response = self.extension("team-a", "remove", "ms-python.python")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json["error"],
            "ms-python.python comes with Python; switch that off in Languages / Tools to remove it",
        )
        self.assertEqual(self.extension("team-a", "remove", "nobody.here").status_code, 400)

        # A language that is off brings nothing: its extension is the profile's own to add.
        self.assertEqual(self.extension("team-a", "add", "golang.go").json["changed"], True)

        detail = self.client.get("/api/profiles/team-a").json
        custom = [row["id"] for row in detail["extensions"] if row["source"] == "custom"]
        self.assertEqual(custom, ["eamodio.gitlens", "golang.go"])

        self.assertEqual(self.extension("team-a", "remove", "eamodio.gitlens").json["changed"], True)
        self.assertEqual(self.extension("team-a", "remove", "golang.go").json["changed"], True)
        self.assertNotIn("extensions", self.stored_spec("team-a"), "none of its own left")

    def test_a_new_vscode_token(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})
        secret_path = "/api/v1/namespaces/test/secrets/team-a-vscode-token"

        # The operator hasn't made the token yet.
        self.assertEqual(self.client.post("/api/profiles/team-a/token", json={}).status_code, 409)

        # The token Secret as the operator makes it: the profile owns it.
        old = base64.b64encode(b"old-token").decode()
        owner = {"kind": "Profile", "name": "team-a", "uid": self.k8s.get(f"{PROFILE_PATH}/team-a")["metadata"]["uid"]}
        self.k8s.create(
            "/api/v1/namespaces/test/secrets",
            {"metadata": {"name": "team-a-vscode-token", "ownerReferences": [owner]}, "data": {"token": old}},
        )

        response = self.client.post("/api/profiles/team-a/token", json={})
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(
            (response.json["restarts"], response.json["due"]),
            (["vscode"], self.now[0] + operator.QUIET_SECONDS),
            "VS Code restarts with it, a few seconds later",
        )
        new = self.k8s.get(secret_path)["data"]["token"]
        self.assertNotEqual(new, old)
        self.assertGreaterEqual(len(base64.b64decode(new)), 24)

        # A token the spec fixes is changed there, not here.
        self.client.patch("/api/profiles/team-a", json={})
        self.k8s.merge_patch(f"{PROFILE_PATH}/team-a", {"spec": {"vscodeToken": "fixed-one"}})
        refused = self.client.post("/api/profiles/team-a/token", json={})
        self.assertEqual(refused.status_code, 400)
        self.assertIn("fixed in its spec", refused.json["error"])

    def test_a_change_says_what_restarts_and_when(self):
        app = create_app(
            self.k8s,
            self.users,
            chart_defaults({"image": "img:1"}),
            cookie_secure="never",
            template_allowlist=TEMPLATE,
            clock=lambda: self.now[0],
        )
        app.testing = True
        self.client = app.test_client()
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})

        packages = self.client.post("/api/profiles/team-a/packages", json={"op": "add", "names": ["jq"]}).json
        self.assertEqual((packages["restarts"], packages["due"]), (["vscode"], self.now[0] + operator.QUIET_SECONDS))

        extensions = self.client.post("/api/profiles/team-a/extensions", json={"op": "add", "id": "me.mine"}).json
        self.assertNotIn("restarts", extensions, "the running VS Code container takes them by itself")

        settings = self.client.patch("/api/profiles/team-a", json={"allowlist": "pypi.org\n"}).json
        self.assertEqual(settings["restarts"], ["squid", "coredns"])

        # Suspended, VS Code has no pod to restart.
        self.client.patch("/api/profiles/team-a", json={"suspended": True})
        removed = self.client.post("/api/profiles/team-a/packages", json={"op": "remove", "names": ["jq"]}).json
        self.assertNotIn("restarts", removed)

    def with_chart(self, **overrides):
        """
        The API with the chart's profileDefaults (*overrides* merged in), as
        the operator is given them, signed in, and a profile team-a.
        """
        app = create_app(
            self.k8s,
            self.users,
            chart_defaults({"image": "img:1", **overrides}),
            cookie_secure="never",
            template_allowlist=TEMPLATE,
            clock=lambda: self.now[0],
        )
        app.testing = True
        self.client = app.test_client()
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})

    def memory_limit(self, **asked):
        """
        A PATCH of team-a's memory limits.
        """
        return self.client.patch("/api/profiles/team-a", json={"memoryLimit": asked})

    # -- forwards --------------------------------------------------------------

    def forward(self, name, op, forward, port=None, client=None):
        """
        One forward edit of a profile's.
        """
        return (client or self.client).post(
            f"/api/profiles/{name}/forwards", json={"op": op, "name": forward, "port": port}
        )

    def shown_forwards(self, name, client=None):
        """
        A profile's forwards, as its page shows them: name, port, source and URL.
        """
        forwards = (client or self.client).get(f"/api/profiles/{name}").json["forwards"]

        return [(forward["name"], forward["port"], forward["source"], forward["url"]) for forward in forwards]

    def test_forwards_are_added_moved_and_removed(self):
        self.with_chart(forwardHostTemplate=FORWARD_TEMPLATE, forwards=[{"name": "app", "port": 3000}])
        self.assertEqual(self.client.get("/api/me").json["forwardHostTemplate"], FORWARD_TEMPLATE)

        added = self.forward("team-a", "add", "django", 9000)
        self.assertEqual(
            added.json,
            {"changed": True, "message": "added forward django on port 9000: https://django-team-a.dev.example.com/"},
        )
        self.assertEqual(self.stored_spec("team-a")["forwards"], [{"name": "django", "port": 9000}])
        self.assertEqual(
            self.shown_forwards("team-a"),
            [
                ("app", 3000, "chart", "https://app-team-a.dev.example.com/"),
                ("django", 9000, "profile", "https://django-team-a.dev.example.com/"),
            ],
        )

        shown = self.client.get("/api/profiles/team-a").json["forwards"][1]
        self.assertEqual(shown["portForward"], "kubectl -n test port-forward pod/team-a-vscode-0 9000:9000")
        self.assertEqual(shown["problem"], "")

        # The same again changes nothing; another port moves it.
        self.assertEqual(self.forward("team-a", "add", "django", 9000).json["changed"], False)
        self.assertEqual(self.forward("team-a", "add", "django", "9001").json["changed"], True, "digits will do")
        self.assertEqual(self.stored_spec("team-a")["forwards"], [{"name": "django", "port": 9001}])

        # The chart's forward is moved by an entry of the profile's own, and
        # back by taking it away; it can't be removed, but it can be
        # switched off, and back on.
        self.forward("team-a", "add", "app", 3001)
        self.assertEqual(
            self.shown_forwards("team-a")[0], ("app", 3001, "chart", "https://app-team-a.dev.example.com/")
        )
        back = self.forward("team-a", "remove", "app")
        self.assertEqual(
            back.json["message"], "forward app is back on port 3000 (the chart's profileDefaults.forwards)"
        )
        self.assertEqual(self.stored_spec("team-a")["forwards"], [{"name": "django", "port": 9001}])

        refused = self.forward("team-a", "remove", "app")
        self.assertEqual(refused.status_code, 400)
        self.assertIn(
            "app comes with every profile (the chart's profileDefaults.forwards): switch it off", refused.json["error"]
        )

        self.assertEqual(self.forward("team-a", "disable", "app").json["message"], "switched forward app off")
        self.assertEqual(self.stored_spec("team-a")["forwards"][-1], {"name": "app", "enabled": False})
        self.assertEqual(self.shown_forwards("team-a")[0], ("app", 3000, "chart", ""), "not served")
        self.assertEqual(self.forward("team-a", "disable", "app").json["changed"], False)
        self.assertEqual(self.forward("team-a", "enable", "app").json["changed"], True)
        self.assertEqual(
            self.shown_forwards("team-a")[0], ("app", 3000, "chart", "https://app-team-a.dev.example.com/")
        )

        own = self.forward("team-a", "disable", "django")
        self.assertEqual((own.status_code, own.json["error"]), (400, "django is this profile's own: remove it instead"))

        self.assertEqual(self.forward("team-a", "remove", "django").json["changed"], True)
        self.assertNotIn("forwards", self.stored_spec("team-a"), "no forwards of its own")
        self.assertEqual(self.forward("team-a", "remove", "django").status_code, 400)

        # Nothing a forward changes restarts anything.
        self.assertNotIn("restarts", self.forward("team-a", "add", "web", 3000).json)

    def test_forwards_are_checked(self):
        self.with_chart(forwardHostTemplate=FORWARD_TEMPLATE, vscodeHostTemplate="hardcode-{name}.dev.example.com")

        refusals = {
            ("add", "django", 8000): "port: 8000 is VS Code's own",
            ("add", "django", 2376): "port: 2376 is the Docker daemon's TLS API",
            ("add", "django", 0): "port: a number from 1 to 65535",
            ("add", "django", 70000): "port: a number from 1 to 65535",
            ("add", "django", "http"): "port: a number from 1 to 65535",
            ("add", "9lives", 9000): f"name: {manifests.FORWARD_NAME_RULE}",
            ("add", "web_app", 9000): f"name: {manifests.FORWARD_NAME_RULE}",
            ("bogus", "django", 9000): "op must be add, remove, enable or disable",
        }
        for (op, name, port), error in refusals.items():
            response = self.forward("team-a", op, name, port)
            self.assertEqual((response.status_code, response.json["error"]), (400, error), (op, name, port))

        # A host that isn't one: its first part would be 64 characters.
        too_long = self.forward("team-a", "add", "x" * 57, 9000)
        self.assertEqual(too_long.status_code, 400)
        self.assertIn(f"would be {'x' * 57}-team-a.dev.example.com, which isn't a host name", too_long.json["error"])

        # A host that is somebody's: a VS Code host, this profile's own or
        # another's, or another profile's forward, whichever is older.
        self.assertIn(
            "hardcode-team-a.dev.example.com is already this profile's VS Code host",
            self.forward("team-a", "add", "hardcode", 9000).json["error"],
        )

        self.client.post("/api/profiles", json={"name": "b-c"})
        self.client.post("/api/profiles", json={"name": "c"})
        self.assertEqual(self.forward("b-c", "add", "a", 3000).status_code, 200)

        taken = self.forward("c", "add", "a-b", 4000)
        self.assertEqual(taken.status_code, 409)
        self.assertEqual(
            taken.json["error"],
            "name: a-b-c.dev.example.com is already the host of profile b-c's forward a; choose another name",
        )

        self.assertEqual(self.stored_spec("team-a").get("forwards"), None, "nothing refused was written")

    def test_a_profile_has_only_so_many_forwards_of_its_own(self):
        self.with_chart(forwardHostTemplate=FORWARD_TEMPLATE)
        own = [{"name": f"web{number}", "port": 3000 + number} for number in range(MAX_FORWARDS)]
        self.k8s.merge_patch(f"{PROFILE_PATH}/team-a", {"spec": {"forwards": own}})

        refused = self.forward("team-a", "add", "one-more", 9000)
        self.assertEqual(refused.status_code, 400)
        self.assertIn(f"at most {MAX_FORWARDS} forwards", refused.json["error"])
        self.assertEqual(self.forward("team-a", "add", "web0", 4000).status_code, 200, "moving one is fine")

    def test_without_the_template_no_forward_is_added(self):
        self.with_chart()
        self.k8s.merge_patch(f"{PROFILE_PATH}/team-a", {"spec": {"forwards": [{"name": "django", "port": 9000}]}})

        refused = self.forward("team-a", "add", "web", 3000)
        self.assertEqual((refused.status_code, refused.json["error"]), (400, manifests.FORWARDS_OFF))

        self.assertEqual(self.shown_forwards("team-a"), [("django", 9000, "profile", "")], "shown, not served")
        self.assertEqual(
            self.forward("team-a", "remove", "django").json["changed"], True, "taking one away still works"
        )
        self.assertEqual(self.client.get("/api/me").json["forwardHostTemplate"], "")

    def shared_forward(self, op, name, port=None):
        """
        One edit of the cluster's shared forwards.
        """
        return self.client.post("/api/shared/forwards", json={"op": op, "name": name, "port": port})

    def test_a_shared_forward_reaches_every_profile_those_made_later_too(self):
        reconciles = []
        app = create_app(
            self.k8s,
            self.users,
            chart_defaults({"image": "img:1", "forwardHostTemplate": FORWARD_TEMPLATE}),
            cookie_secure="never",
            template_allowlist=TEMPLATE,
            clock=lambda: self.now[0],
            on_shared_change=lambda: reconciles.append("all"),
        )
        app.testing = True
        self.client = app.test_client()
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})
        self.client.post("/api/profiles", json={"name": "team-b"})
        self.forward("team-b", "add", "web", 3001)

        added = self.shared_forward("add", "web", 3000)
        self.assertEqual(
            added.json,
            {
                "changed": True,
                "message": "added shared forward web on port 3000",
                "profiles": {
                    "team-a": "https://web-team-a.dev.example.com/",
                    "team-b": "https://web-team-b.dev.example.com/ (on its own port 3001)",
                },
            },
        )
        self.assertEqual(reconciles, ["all"], "every profile is reconciled at once")

        # Kept in the cluster's ConfigMap, not copied into the profiles.
        config_map = self.k8s.get(f"/api/v1/namespaces/test/configmaps/{shared.NAME}")
        self.assertEqual(json.loads(config_map["data"][shared.FORWARDS]), [{"name": "web", "port": 3000}])
        self.assertNotIn("forwards", self.stored_spec("team-a"))
        self.assertEqual(self.client.get("/api/shared").json["forwards"], [{"name": "web", "port": 3000}])

        # A profile made afterwards has it.
        self.client.post("/api/profiles", json={"name": "team-c"})
        self.assertEqual(
            self.shown_forwards("team-c"),
            [("web", 3000, "shared", "https://web-team-c.dev.example.com/")],
        )

        # One profile switches it off; the others keep it.
        self.assertEqual(self.forward("team-c", "disable", "web").json["changed"], True)
        self.assertEqual(self.shown_forwards("team-c"), [("web", 3000, "shared", "")])
        self.assertEqual(
            self.shown_forwards("team-a"), [("web", 3000, "shared", "https://web-team-a.dev.example.com/")]
        )

        # Moved, and taken away.
        self.assertEqual(self.shared_forward("add", "web", 3000).json["changed"], False)
        self.assertEqual(
            self.shared_forward("add", "web", 3002).json["message"], "shared forward web moved to port 3002"
        )
        self.assertEqual(
            self.shared_forward("remove", "web").json,
            {"changed": True, "message": "removed shared forward web", "profiles": {}},
        )
        self.assertEqual(self.shown_forwards("team-a"), [])
        self.assertEqual(self.shared_forward("remove", "web").status_code, 400)
        self.assertEqual(len(reconciles), 3)

    def shared_entry(self, op, entry, flag=""):
        """
        One edit of the cluster's shared allowlist entries.
        """
        return self.client.post("/api/shared/allowlist", json={"op": op, "entry": entry, "flag": flag})

    def test_a_shared_entry_reaches_every_profile_those_made_later_too(self):
        reconciles = []
        app = create_app(
            self.k8s,
            self.users,
            {"image": "img:1"},
            cookie_secure="never",
            template_allowlist=TEMPLATE,
            clock=lambda: self.now[0],
            on_shared_change=lambda: reconciles.append("all"),
        )
        app.testing = True
        self.client = app.test_client()
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})
        entries_before = self.client.get("/api/profiles/team-a").json["entries"]

        added = self.shared_entry("add", "Artifacts.Example.com")
        self.assertEqual(
            added.json,
            policy_changed(self.now[0], message="allowed artifacts.example.com on every profile"),
            "every profile's proxy restarts with it",
        )
        self.assertEqual(reconciles, ["all"], "every profile is reconciled at once")

        # Kept in the cluster's ConfigMap, not copied into the profiles.
        config_map = self.k8s.get(f"/api/v1/namespaces/test/configmaps/{shared.NAME}")
        self.assertEqual(config_map["data"][shared.ALLOWLIST], "artifacts.example.com\n")
        self.assertNotIn("artifacts.example.com", self.stored_spec("team-a")["allowlist"])

        entry = self.entry("team-a", "artifacts.example.com")
        self.assertEqual(
            (entry["source"], entry["section"], entry["provided"], entry["enabled"]),
            ("shared", "Shared", True, True),
        )
        self.assertEqual(self.client.get("/api/profiles/team-a").json["entries"], entries_before + 1)
        self.assertEqual(
            [(item["entry"], item["flag"]) for item in self.client.get("/api/shared").json["allowlist"]],
            [("artifacts.example.com", "")],
        )

        # A profile made afterwards has it, and switches it off on its own.
        self.client.post("/api/profiles", json={"name": "team-b"})
        self.assertTrue(self.entry("team-b", "artifacts.example.com")["enabled"])

        self.client.post("/api/profiles/team-b/allowlist", json={"op": "disable", "entry": "artifacts.example.com"})
        self.assertIn("\noff artifacts.example.com\n", self.stored_spec("team-b")["allowlist"])
        self.assertFalse(self.entry("team-b", "artifacts.example.com")["enabled"])
        self.assertTrue(self.entry("team-a", "artifacts.example.com")["enabled"])

        refused = self.client.post(
            "/api/profiles/team-a/allowlist", json={"op": "remove", "entry": "artifacts.example.com"}
        )
        self.assertEqual(refused.status_code, 400)
        self.assertIn("comes with Shared and can't be deleted: switch it off instead", refused.json["error"])

        # The same again, one of HardCode's, a new access, and taken away.
        self.assertEqual(
            self.shared_entry("add", "artifacts.example.com").json,
            {"changed": False, "message": "artifacts.example.com is already allowed on every profile"},
        )
        self.assertEqual(
            self.shared_entry("add", "update.code.visualstudio.com").json,
            {
                "changed": False,
                "message": "update.code.visualstudio.com is already allowed: every profile has it (VS Code)",
            },
        )
        self.assertEqual(self.shared_entry("add", "artifacts.example.com", "rw").json["changed"], True)
        self.assertEqual(self.entry("team-a", "artifacts.example.com")["flag"], "rw")

        removed = self.shared_entry("remove", "artifacts.example.com")
        self.assertEqual(removed.json["message"], "removed artifacts.example.com from every profile")
        self.assertIsNone(self.entry("team-a", "artifacts.example.com"))
        self.assertEqual(len(reconciles), 3)

    def test_shared_entries_are_checked(self):
        self.with_chart()

        for body in (
            {"op": "add", "entry": "com"},
            {"op": "enable", "entry": "x.org"},
            {"op": "add", "entry": "x.org", "flag": "bogus"},
            {"op": "remove", "entry": "nowhere.example"},
        ):
            self.assertEqual(self.client.post("/api/shared/allowlist", json=body).status_code, 400, body)

        self.assertIsNone(self.k8s.get(f"/api/v1/namespaces/test/configmaps/{shared.NAME}"), "nothing was written")

    def test_shared_forwards_are_checked(self):
        self.with_chart(forwardHostTemplate=FORWARD_TEMPLATE)

        for body, error in (
            ({"op": "add", "name": "web", "port": 8000}, "port: 8000 is VS Code's own"),
            ({"op": "add", "name": "Web!", "port": 3000}, f"name: {manifests.FORWARD_NAME_RULE}"),
            ({"op": "disable", "name": "web"}, "op must be add or remove"),
        ):
            response = self.client.post("/api/shared/forwards", json=body)
            self.assertEqual((response.status_code, response.json["error"]), (400, error), body)

        # A name no profile could have a host for: 62 characters and "-a".
        too_long = self.shared_forward("add", "x" * 62, 3000)
        self.assertEqual(too_long.status_code, 400)
        self.assertIn("even for a profile called a", too_long.json["error"])

        self.assertIsNone(self.k8s.get(f"/api/v1/namespaces/test/configmaps/{shared.NAME}"), "nothing was written")

    def test_a_shared_edit_made_on_a_stale_list_is_made_again(self):
        self.with_chart(forwardHostTemplate=FORWARD_TEMPLATE)
        self.shared_forward("add", "web", 3000)

        def someone_else_adds_first(patched_path, patch):
            if patched_path.endswith(f"/configmaps/{shared.NAME}"):
                self.k8s.before_patch = None
                listed = shared.read(self.k8s, "test")
                shared.write(
                    self.k8s,
                    "test",
                    dataclasses.replace(listed, forwards=[*listed.forwards, {"name": "api", "port": 9000}]),
                )

        self.k8s.before_patch = someone_else_adds_first
        self.assertEqual(self.shared_forward("add", "docs", 8080).status_code, 200)
        self.assertEqual(
            [item["name"] for item in self.client.get("/api/shared").json["forwards"]],
            ["web", "api", "docs"],
            "both edits survive",
        )

    def test_forwards_are_an_admins_and_their_members_see_them(self):
        self.with_chart(forwardHostTemplate=FORWARD_TEMPLATE)
        self.forward("team-a", "add", "django", 9000)

        self.users.add("member@example.com", SECOND_PASSWORD, MEMBER, must_enrol=False)
        self.client.patch("/api/profiles/team-a", json={"owner": "member@example.com"})
        member = self.client.application.test_client()
        self.sign_in(member, "member@example.com", SECOND_PASSWORD)

        self.assertEqual(
            self.shown_forwards("team-a", member),
            [("django", 9000, "profile", "https://django-team-a.dev.example.com/")],
            "a member sees their profile's forwards and addresses",
        )

        attempts = [
            self.forward("team-a", "add", "web", 3000, client=member),
            self.forward("team-a", "remove", "django", client=member),
            self.forward("team-a", "disable", "django", client=member),
            member.post("/api/shared/forwards", json={"op": "add", "name": "web", "port": 3000}),
            member.get("/api/shared"),
        ]
        self.assertEqual([attempt.status_code for attempt in attempts], [403] * 5)
        self.assertEqual(self.stored_spec("team-a")["forwards"], [{"name": "django", "port": 9000}])

    def test_a_name_too_long_for_a_forwards_host_is_refused(self):
        # A chart's forward web: a 32 character name's first part would be 64.
        self.with_chart(
            forwardHostTemplate="{forward}-{name}-" + "x" * 27 + ".example.com",
            forwards=[{"name": "web", "port": 3000}],
        )
        name = "a" * 32

        refused = self.client.post("/api/profiles", json={"name": name})
        self.assertEqual(refused.status_code, 400)
        self.assertIn(f"this cluster's host for forward web of {name} would be", refused.json["error"])
        self.assertIn("choose a shorter name", refused.json["error"])
        self.assertIsNone(self.k8s.get(f"{PROFILE_PATH}/{name}"))

    def test_the_charts_shared_volume_is_every_profiles(self):
        self.with_chart(shared={"size": "50Gi", "storageClass": "fast"})
        shared.write(self.k8s, "test", shared.Shared(allowlist="a.example.com\n"))

        effective = self.client.get("/api/profiles/team-a").json["spec"]["effective"]
        self.assertEqual(effective["shared"], {"size": "50Gi", "storageClass": "fast"})

    def test_a_memory_limit_keeps_the_rest_of_the_containers_resources(self):
        self.with_chart()
        shown = self.client.get("/api/profiles/team-a").json
        self.assertTrue(shown["builtInResources"])
        self.assertEqual(shown["spec"]["effective"]["resources"]["limits"]["memory"], "8Gi")

        # No block of its own: the one it has now, the chart's, with the new limit.
        answer = self.memory_limit(vscode="16Gi").json
        self.assertEqual((answer["restarts"], answer["due"]), (["vscode"], self.now[0] + operator.QUIET_SECONDS))
        self.assertEqual(
            self.stored_spec("team-a")["resources"],
            {"requests": {"cpu": "250m", "memory": "1Gi"}, "limits": {"memory": "16Gi"}},
            "the requests stay: a limit alone would be taken for the request",
        )

        answer = self.memory_limit(docker="6Gi").json
        self.assertEqual(answer["restarts"], ["vscode"], "the sidecar is in the VS Code pod")
        self.assertEqual(
            self.stored_spec("team-a")["dockerResources"],
            {"requests": {"cpu": "100m", "memory": "256Mi"}, "limits": {"memory": "6Gi"}},
        )

        # A block of its own: only its memory limit changes.
        own = {"requests": {"cpu": "2"}, "limits": {"cpu": "4", "memory": "8Gi"}}
        self.k8s.merge_patch(f"{PROFILE_PATH}/team-a", {"spec": {"resources": None}})
        self.k8s.merge_patch(f"{PROFILE_PATH}/team-a", {"spec": {"resources": own}})
        self.memory_limit(vscode="12Gi")
        self.assertEqual(
            self.stored_spec("team-a")["resources"],
            {"requests": {"cpu": "2"}, "limits": {"cpu": "4", "memory": "12Gi"}},
        )

        unchanged = self.memory_limit(vscode="12288Mi").json
        self.assertNotIn("restarts", unchanged, "the same limit, said another way, changes nothing")

    def test_a_memory_limit_is_checked(self):
        self.with_chart()
        self.k8s.merge_patch(f"{PROFILE_PATH}/team-a", {"spec": {"dockerResources": {"requests": {"memory": "2Gi"}}}})

        for asked, why in (
            ({"vscode": None}, "the cluster's chart gives every container a memory limit"),
            ({"vscode": ""}, "the cluster's chart gives every container a memory limit"),
            ({"vscode": "lots"}, "a size such as 16Gi"),
            ({"vscode": "100Mi"}, "at least 512Mi"),
            ({"docker": "1Gi"}, "1Gi is less than the 2Gi it asks for"),
            ({"squid": "1Gi"}, "memoryLimit:"),
        ):
            response = self.memory_limit(**asked)
            self.assertEqual(response.status_code, 400, asked)
            self.assertIn(why, response.json["error"])

        both = self.client.patch("/api/profiles/team-a", json={"memoryLimit": {"vscode": "16Gi"}, "resources": {}})
        self.assertEqual(both.status_code, 400)
        self.assertIn("resources and memoryLimit.vscode: change one or the other", both.json["error"])
        self.assertNotIn("resources", self.stored_spec("team-a"))

    def test_no_memory_limit_where_the_chart_switched_its_own_off(self):
        self.with_chart(builtInResources=False)
        self.assertFalse(self.client.get("/api/profiles/team-a").json["builtInResources"])

        answer = self.memory_limit(vscode=None).json
        self.assertEqual(answer["restarts"], ["vscode"])
        self.assertEqual(
            self.stored_spec("team-a")["resources"],
            {"requests": {"cpu": "250m", "memory": "1Gi"}, "limits": {}},
            "the chart's block, without its memory limit",
        )
        effective = self.client.get("/api/profiles/team-a").json["spec"]["effective"]["resources"]
        self.assertNotIn("memory", effective["limits"])

        self.assertNotIn("restarts", self.memory_limit(vscode=None).json, "none already")

        self.memory_limit(vscode="8Gi")
        self.assertEqual(self.stored_spec("team-a")["resources"]["limits"], {"memory": "8Gi"})

    def prune_hours(self, hours):
        """
        A PATCH of team-a's Docker clean-up: after *hours*, 0 for never,
        None for the chart's.
        """
        return self.client.patch("/api/profiles/team-a", json={"docker": {"pruneHours": hours}})

    def test_the_docker_clean_up_is_the_charts_until_a_profile_has_its_own(self):
        self.with_chart()
        self.assertEqual(
            self.client.get("/api/profiles/team-a").json["prune"],
            {"hours": 24, "default": 24, "words": "Clean up unused Docker images and build cache after 24 hours"},
            "the chart's values.yaml has 24",
        )

        answer = self.prune_hours(0).json
        self.assertEqual(answer["restarts"], ["vscode"], "the sidecar is in the VS Code pod")
        self.assertEqual(self.stored_spec("team-a")["docker"], {"pruneHours": 0})

        shown = self.client.get("/api/profiles/team-a").json
        self.assertEqual(
            shown["prune"],
            {"hours": 0, "default": 24, "words": "Unused Docker images and build cache are kept"},
        )
        self.assertEqual(shown["spec"]["effective"]["docker"]["pruneHours"], 0)

        for hours in (1, 8760):
            self.assertEqual(self.prune_hours(hours).status_code, 200, hours)
            self.assertEqual(self.stored_spec("team-a")["docker"]["pruneHours"], hours)

        # JSON has one kind of number: 24.0 is 24, stored as the integer the CRD takes.
        self.assertEqual(self.prune_hours(24.0).status_code, 200)
        self.assertIs(type(self.stored_spec("team-a")["docker"]["pruneHours"]), int)

        answer = self.prune_hours(None).json
        self.assertNotIn("restarts", answer, "the chart's is the same 24 hours")
        self.assertNotIn("pruneHours", self.stored_spec("team-a")["docker"], "null goes back to the chart's")
        self.assertEqual(self.client.get("/api/profiles/team-a").json["prune"]["hours"], 24)

    def test_without_the_charts_clean_up_a_profile_has_none(self):
        self.with_chart(docker={"pruneHours": None})
        prune = self.client.get("/api/profiles/team-a").json["prune"]
        self.assertEqual((prune["hours"], prune["default"]), (0, 0))

        self.prune_hours(12)
        prune = self.client.get("/api/profiles/team-a").json["prune"]
        self.assertEqual((prune["hours"], prune["default"]), (12, 0))
        self.assertEqual(prune["words"], "Clean up unused Docker images and build cache after 12 hours")

    def test_docker_clean_up_hours_are_checked(self):
        self.with_chart()
        self.prune_hours(48)

        for hours in (-1, 8761, 1.5, "24", "off", True, [24], {}):
            response = self.prune_hours(hours)
            self.assertEqual(response.status_code, 400, hours)
            self.assertEqual(response.json["error"], web.PRUNE_HOURS_RULE)
            self.assertIn("a whole number from 1 to 8760, 0 for never", response.json["error"])

        self.assertEqual(self.stored_spec("team-a")["docker"], {"pruneHours": 48}, "nothing refused was kept")

    def test_one_docker_setting_keeps_the_others(self):
        self.with_chart()
        self.prune_hours(48)

        # As the Settings tab sends the sidecar's box alone.
        self.client.patch("/api/profiles/team-a", json={"docker": {"enabled": False}})
        self.assertEqual(self.stored_spec("team-a")["docker"], {"pruneHours": 48, "enabled": False})

        self.prune_hours(12)
        self.assertEqual(self.stored_spec("team-a")["docker"], {"pruneHours": 12, "enabled": False})

        self.client.patch("/api/profiles/team-a", json={"docker": {"enabled": True, "pruneHours": 0}})
        self.assertEqual(self.stored_spec("team-a")["docker"], {"pruneHours": 0, "enabled": True})

        self.prune_hours(None)
        self.assertEqual(self.stored_spec("team-a")["docker"], {"enabled": True})

    def test_extensions_are_checked(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})

        response = self.extension("team-a", "add", "not an id")
        self.assertEqual(response.status_code, 400)
        self.assertIn("is not an extension id (publisher.name", response.json["error"])

        self.assertEqual(self.extension("team-a", "bogus", "eamodio.gitlens").status_code, 400)
        self.assertEqual(self.extension("nobody", "add", "eamodio.gitlens").status_code, 404)

        many = [f"publisher.extension-{number}" for number in range(MAX_EXTENSIONS)]
        self.k8s.merge_patch(f"{PROFILE_PATH}/team-a", {"spec": {"extensions": many}})
        response = self.extension("team-a", "add", "eamodio.gitlens")
        self.assertEqual(response.status_code, 400)
        self.assertIn(f"at most {MAX_EXTENSIONS} extensions", response.json["error"])

    def test_packages(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})
        self.assertEqual(self.client.get("/api/profiles/team-a").json["packages"], [])

        response = self.packages("team-a", "add", "jq", "postgresql-client", "jq")
        self.assertEqual(response.json["changed"], True)
        self.assertTrue(response.json["message"].startswith("added packages jq postgresql-client; the VS Code"))
        self.assertEqual(self.stored_spec("team-a")["packages"], ["jq", "postgresql-client"])
        self.assertEqual(self.client.get("/api/profiles/team-a").json["packages"], ["jq", "postgresql-client"])

        response = self.packages("team-a", "add", "jq")
        self.assertEqual(response.json, {"changed": False, "message": "already added: jq"})

        response = self.packages("team-a", "remove", "tree")
        self.assertEqual(response.status_code, 400)
        self.assertIn("not one of this profile's packages: tree", response.json["error"])

        self.assertEqual(self.packages("team-a", "remove", "jq").json["changed"], True)
        self.assertEqual(self.stored_spec("team-a")["packages"], ["postgresql-client"])
        self.assertEqual(self.packages("team-a", "remove", "postgresql-client").json["changed"], True)
        self.assertNotIn("packages", self.stored_spec("team-a"), "none of its own left")

    def test_packages_are_checked(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})

        for names in (["Not_A_Package"], ["jq; rm -rf /"], ["-jq"]):
            response = self.packages("team-a", "add", *names)
            self.assertEqual(response.status_code, 400, names)
            self.assertIn("is not an Ubuntu package name", response.json["error"])

        self.assertEqual(self.packages("team-a", "add").status_code, 400, "no names")
        response = self.client.post("/api/profiles/team-a/packages", json={"op": "add", "names": "jq"})
        self.assertEqual(response.status_code, 400, "a list, not a string")
        self.assertEqual(self.packages("team-a", "bogus", "jq").status_code, 400)
        self.assertEqual(self.packages("nobody", "add", "jq").status_code, 404)
        self.assertNotIn("packages", self.stored_spec("team-a"), "nothing was written")

        many = [f"package-{number}" for number in range(MAX_PACKAGES)]
        self.k8s.merge_patch(f"{PROFILE_PATH}/team-a", {"spec": {"packages": many}})
        response = self.packages("team-a", "add", "jq")
        self.assertEqual(response.status_code, 400)
        self.assertIn(f"at most {MAX_PACKAGES} packages", response.json["error"])

    def test_racing_extension_edits_both_survive(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})

        def someone_else_adds_first(patched_path, patch):
            self.k8s.before_patch = None
            self.k8s.merge_patch(f"{PROFILE_PATH}/team-a", {"spec": {"extensions": ["theirs.one"]}})

        self.k8s.before_patch = someone_else_adds_first
        self.assertEqual(self.extension("team-a", "add", "mine.one").json["changed"], True)

        self.assertEqual(self.stored_spec("team-a")["extensions"], ["theirs.one", "mine.one"])

    def test_a_profile_shows_how_far_its_extensions_have_got(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})

        self.assertIsNone(
            self.client.get("/api/profiles/team-a").json["extensionStatus"],
            "no pod, or nothing logged yet",
        )

        self.k8s.logs_by_pod["team-a-vscode-0/vscode"] = (
            "[vscode] VS Code: http://localhost:8000/?tkn=x\n"
            "[vscode] extensions: 3 of 12 installed, installing 9\n"
            "[vscode] installed VS Code extension ms-python.python\n"
            "[vscode] installed VS Code extension golang.go\n"
        )
        status = self.client.get("/api/profiles/team-a").json["extensionStatus"]

        self.assertEqual(
            status,
            {"state": "installing", "installed": 5, "total": 12, "refused": 0, "failed": 0, "reasons": {}},
        )
        self.assertEqual(
            self.k8s.log_reads[-1],
            {"pod": "team-a-vscode-0", "container": "vscode", "since": None, "tail": web.EXTENSION_LOG_LINES},
            "the StatefulSet's pod, by name, and only the end of its log",
        )

    def test_only_the_end_of_the_log_is_read_for_the_extensions(self):
        self.sign_in()
        self.client.post("/api/profiles", json={"name": "team-a"})

        chatter = "[2026-10-11 09:00:01] info something VS Code said\n" * web.EXTENSION_LOG_LINES
        self.k8s.logs_by_pod["team-a-vscode-0/vscode"] = "[vscode] extensions: 12 of 12 installed\n" + chatter

        self.assertIsNone(self.client.get("/api/profiles/team-a").json["extensionStatus"])

    @unittest.skipUnless(yaml, "needs PyYAML")
    def test_the_crd_knows_the_languages_extensions_and_packages(self):
        crd = yaml.safe_load(CRD.read_text(encoding="utf-8"))
        spec = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"]

        self.assertEqual(spec["languages"]["items"]["enum"], list(langs.LANGS), "the catalogue's keys, in its order")
        self.assertEqual(spec["extensions"]["items"]["pattern"], langs.EXTENSION_ID.pattern)
        self.assertEqual(spec["extensions"]["maxItems"], MAX_EXTENSIONS)
        self.assertEqual(spec["packages"]["items"]["pattern"], packages.PACKAGE_NAME.pattern, "Debian's rule")
        self.assertEqual(spec["packages"]["maxItems"], MAX_PACKAGES)

    @unittest.skipUnless(yaml, "needs PyYAML")
    def test_the_crd_knows_the_forwards(self):
        crd = yaml.safe_load(CRD.read_text(encoding="utf-8"))
        forwards = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"][
            "forwards"
        ]
        item = forwards["items"]["properties"]

        self.assertEqual(item["name"]["pattern"], manifests.FORWARD_NAME.pattern)
        self.assertEqual((item["port"]["minimum"], item["port"]["maximum"]), (1, 65535))
        self.assertEqual(forwards["maxItems"], MAX_FORWARDS)
        self.assertEqual(forwards["x-kubernetes-list-map-keys"], ["name"], "a name once in a profile's list")
        self.assertEqual(
            (forwards["items"]["required"], item["enabled"]["type"]),
            (["name"], "boolean"),
            "a port, or enabled: false for one every profile has",
        )

    @unittest.skipUnless(yaml, "needs PyYAML")
    def test_the_crd_knows_the_access_options_names(self):
        crd = yaml.safe_load(CRD.read_text(encoding="utf-8"))
        access = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"]["access"]

        self.assertEqual(access["pattern"], f"^$|{manifests.ACCESS_OPTION_NAME.pattern}", "empty, or an option's name")

    @unittest.skipUnless(yaml, "needs PyYAML")
    def test_the_crd_knows_the_secrets_names(self):
        crd = yaml.safe_load(CRD.read_text(encoding="utf-8"))
        env_from = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"][
            "envFrom"
        ]
        secret = env_from["items"]["properties"]["secret"]

        self.assertEqual(secret["pattern"], manifests.SECRET_NAME.pattern)
        self.assertEqual(secret["maxLength"], manifests.SECRET_NAME_MAX)
        self.assertEqual(env_from["maxItems"], web.MAX_ENV_FROM)
        self.assertEqual(env_from["x-kubernetes-list-map-keys"], ["secret"], "a Secret once in a profile's list")
        self.assertEqual(list(env_from["items"]["properties"]), ["secret"], "a name, nothing else")

    @unittest.skipUnless(yaml, "needs PyYAML")
    def test_the_crd_knows_the_setup_script(self):
        crd = yaml.safe_load(CRD.read_text(encoding="utf-8"))
        version = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]
        setup = version["spec"]["properties"]["setup"]

        self.assertEqual((setup["type"], setup["maxLength"]), ("string", manifests.SETUP_MAX))
        self.assertEqual(
            list(version["status"]["properties"]["setup"]["properties"]), ["result", "message", "startedAt"]
        )

    @unittest.skipUnless(yaml, "needs PyYAML")
    def test_the_crd_is_the_group_the_operator_uses(self):
        crd = yaml.safe_load(CRD.read_text(encoding="utf-8"))

        self.assertEqual(crd["spec"]["group"], manifests.GROUP)
        self.assertEqual(crd["metadata"]["name"], f"profiles.{manifests.GROUP}")
        self.assertEqual(CRD.name, f"profiles.{manifests.GROUP}.yaml")
        self.assertEqual([version["name"] for version in crd["spec"]["versions"]], [manifests.VERSION])

    # -- admins ----------------------------------------------------------------

    def test_users(self):
        self.sign_in()

        self.assertEqual(self.client.post("/api/users", json={"email": SECOND, "password": "short"}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/users", json={"email": SECOND, "password": SECOND_PASSWORD}).status_code,
            201,
        )
        self.assertEqual(len(self.client.get("/api/users").json), 2)

        self.assertEqual(self.client.post("/api/users/second%40example.com/reset-totp", json={}).status_code, 200)
        changed = self.client.post(
            "/api/users/second%40example.com/password", json={"password": "another-long-password"}
        )
        self.assertEqual(changed.status_code, 200)

        self.assertEqual(self.client.delete("/api/users/second%40example.com", headers=JSON).status_code, 200)
        self.assertEqual(
            self.client.delete("/api/users/root%40example.com", headers=JSON).status_code,
            400,
            "the last admin stays",
        )

    # -- the page, and the store -----------------------------------------------

    def test_static_and_health(self):
        self.assertEqual(self.client.get("/healthz").json, {"ok": True})

        with self.client.get("/") as page:
            self.assertEqual(page.status_code, 200)
            self.assertIn("frame-ancestors 'none'", page.headers["Content-Security-Policy"])
            self.assertEqual(page.headers["X-Frame-Options"], "DENY")

        for path in ("/app.js", "/admin.css", "/base.css", "/icon.png"):
            with self.client.get(path) as response:
                self.assertEqual(response.status_code, 200, path)

    def test_the_page_checks_package_names_as_the_api_does(self):
        # The Languages tab's Ubuntu packages card says at once that a name
        # isn't one, by the rule the API (and the CRD) refuse it with.
        with self.client.get("/app.js") as response:
            script = response.get_data(as_text=True)

        self.assertIn(f"const PACKAGE_NAME = /{packages.PACKAGE_NAME.pattern}/;", script)
        self.assertIn("api('POST', profilePath('/packages'), { op, names })", script)

    def test_qr_and_secret_store(self):
        url = qr_data_url("otpauth://totp/x")
        self.assertTrue(url is None or url.startswith("data:image/svg+xml;base64,"))

        store = SecretStore(self.k8s, "users")
        users, version = store.load()
        self.assertEqual((users, version), ([], None))

        store.save([{"email": "a@b.co"}], version)
        users, version = store.load()
        self.assertEqual(users, [{"email": "a@b.co"}])
        self.assertIn("/api/v1/namespaces/test/secrets/users", self.k8s.store)

        # The version belongs to the snapshot: a later read through the same
        # store doesn't rescue a stale write.
        _, newer_version = store.load()
        store.save([{"email": "a@b.co"}, {"email": "c@d.co"}], newer_version)

        with self.assertRaises(StoreConflict):
            store.save([{"email": "a@b.co"}, {"email": "x@y.co"}], version)
        self.assertEqual([user["email"] for user in store.load()[0]], ["a@b.co", "c@d.co"], "the loser reloads")


class LanWebTests(unittest.TestCase):
    """
    A profile's On your network card: names let reach an address on the
    network, given with their address, as the admin's pod can't look them
    up there. The names are looked up only on Check, never on the view the
    page refreshes every ten seconds.
    """

    def setUp(self):
        self.k8s = FakeK8s()
        self.users = Users(MemoryStore())
        self.users.add(ROOT, ROOT_PASSWORD, ADMIN, must_enrol=False)
        self.now = [1_700_000_000.0]
        self.looked_up = {"gitlab.example.com": ["192.168.71.200"], "moved.example.com": ["10.0.0.9"]}

        # The names asked about, and those whose lookup hangs until the test
        # lets it go (as one the cluster's DNS never answers would).
        self.asked = []
        self.hanging = set()
        self.release = threading.Event()
        self.addCleanup(self.release.set)

        self.client = self.signed_in({"image": "img:1", "lan": {"enabled": True, "clusterRanges": ["10.244.0.0/16"]}})
        self.assertEqual(self.client.post("/api/profiles", json={"name": "team-a"}).status_code, 201)

    def signed_in(self, defaults):
        """
        A client of an admin with the chart's *defaults*, signed in.
        """
        app = create_app(
            self.k8s,
            self.users,
            defaults,
            cookie_secure="never",
            template_allowlist=TEMPLATE,
            clock=lambda: self.now[0],
            resolve=self.resolve,
        )
        app.testing = True
        client = app.test_client()

        self.now[0] += 30
        client.post("/api/login", json={"email": ROOT, "password": ROOT_PASSWORD})
        code = totp.totp(self.users.find(ROOT)["totpSecret"], self.now[0])
        self.assertEqual(client.post("/api/totp", json={"code": code}).status_code, 200)

        return client

    def resolve(self, name):
        """
        The pod's name lookups, from ``looked_up``; one of ``hanging`` waits
        for ``release`` first.
        """
        self.asked.append(name)
        if name in self.hanging:
            self.release.wait(10)

        return list(self.looked_up.get(name, []))

    def lan(self, **body):
        return self.client.post("/api/profiles/team-a/lan", json=body)

    def card(self):
        return self.client.get("/api/profiles/team-a").json["lan"]

    def check(self):
        return self.client.post("/api/profiles/team-a/lan/check", json={})

    def test_add_list_move_and_remove(self):
        added = self.lan(op="add", name="GitLab.example.com", address="192.168.71.200")
        self.assertEqual(
            added.json,
            policy_changed(self.now[0], message="gitlab.example.com may reach 192.168.71.200 on your network"),
        )

        self.lan(op="add", name="moved.example.com", address="10.0.0.8")
        card = self.card()
        self.assertTrue(card["enabled"])
        self.assertEqual(card["off"], "")
        self.assertEqual(
            [(pin["name"], pin["address"], pin["state"], pin["ignored"]) for pin in card["pins"]],
            [
                ("gitlab.example.com", "192.168.71.200", "unchecked", ""),
                ("moved.example.com", "10.0.0.8", "unchecked", ""),
            ],
        )

        checked = self.check()
        self.assertEqual(checked.status_code, 200)
        self.assertEqual(
            [(pin["name"], pin["state"], pin["resolves"]) for pin in checked.json["pins"]],
            [("gitlab.example.com", "ok", ["192.168.71.200"]), ("moved.example.com", "moved", ["10.0.0.9"])],
        )

        moved = self.lan(op="add", name="moved.example.com", address="10.0.0.9")
        self.assertEqual(moved.json["message"], "moved moved.example.com on your network: 10.0.0.8 -> 10.0.0.9")

        removed = self.lan(op="remove", name="gitlab.example.com")
        self.assertEqual(removed.json["message"], "gitlab.example.com no longer reaches your network")
        self.assertEqual([pin["name"] for pin in self.card()["pins"]], ["moved.example.com"])

        spec = self.k8s.get(f"{PROFILE_PATH}/team-a")["spec"]
        self.assertIn("lan moved.example.com 10.0.0.9", spec["allowlist"])

    def test_refused_like_the_proxy_and_the_operator_would(self):
        for body, why in (
            ({"op": "add", "name": "metadata.example.com", "address": "169.254.169.254"}, "can't be pinned"),
            ({"op": "add", "name": "public.example.com", "address": "8.8.8.8"}, "isn't on your network"),
            ({"op": "add", "name": ".example.com", "address": "10.0.0.1"}, "only an exact name"),
            ({"op": "add", "name": "pods.example.com", "address": "10.244.0.7"}, "pod or service ranges"),
            ({"op": "pin", "name": "x.example.com", "address": "10.0.0.1"}, "op must be add or remove"),
            ({"op": "add", "address": "10.0.0.1"}, "name is required"),
        ):
            response = self.lan(**body)
            self.assertEqual(response.status_code, 400, body)
            self.assertIn(why, response.json["error"], body)

        self.assertEqual(self.card()["pins"], [])

    def test_the_card_says_when_the_cluster_ignores_pins(self):
        self.lan(op="add", name="gitlab.example.com", address="192.168.71.200")

        card = self.signed_in({"image": "img:1"}).get("/api/profiles/team-a").json["lan"]

        self.assertFalse(card["enabled"])
        self.assertEqual(card["off"], manifests.LAN_OFF)
        self.assertEqual(card["pins"][0]["ignored"], manifests.LAN_OFF)

    def test_without_the_clusters_ranges_every_pin_is_ignored(self):
        self.lan(op="add", name="gitlab.example.com", address="192.168.71.200")

        client = self.signed_in({"image": "img:1", "lan": {"enabled": True, "clusterRanges": []}})
        card = client.get("/api/profiles/team-a").json["lan"]

        self.assertTrue(card["enabled"])
        self.assertEqual(card["off"], manifests.LAN_NO_CLUSTER_RANGES)
        self.assertIn(
            "list the cluster's pod and service ranges in profileDefaults.lan.clusterRanges first", card["off"]
        )
        self.assertEqual(card["pins"][0]["ignored"], manifests.LAN_NO_CLUSTER_RANGES)

    def test_the_admin_never_tests_for_this_computer(self):
        with mock.patch("socket.socket", side_effect=AssertionError("a bind test")) as tested:
            self.assertEqual(self.lan(op="add", name="nas.example.com", address="192.168.1.5").status_code, 200)
            self.card()
            self.check()

        tested.assert_not_called()

    def test_the_polled_view_looks_nothing_up(self):
        self.lan(op="add", name="gitlab.example.com", address="192.168.71.200")

        for _ in range(3):
            self.client.get("/api/profiles/team-a", headers=POLL)
            self.client.get("/api/profiles")

        self.assertEqual(self.asked, [])

    def test_check_answers_by_its_deadline_whatever_a_lookup_does(self):
        self.lan(op="add", name="gitlab.example.com", address="192.168.71.200")
        self.lan(op="add", name="hangs.example.com", address="10.0.0.5")
        self.looked_up["hangs.example.com"] = ["10.0.0.5"]
        self.hanging.add("hangs.example.com")

        with mock.patch.object(web, "LAN_CHECK_SECONDS", 0.3):
            started = time.monotonic()
            checked = self.check()
            took = time.monotonic() - started

        self.assertEqual(checked.status_code, 200)
        self.assertLess(took, 3, "the hung lookup didn't hold the request")
        self.assertEqual(
            {pin["name"]: (pin["state"], pin["resolves"]) for pin in checked.json["pins"]},
            {"gitlab.example.com": ("ok", ["192.168.71.200"]), "hangs.example.com": ("unresolved", [])},
        )
        self.assertEqual(sorted(self.asked), ["gitlab.example.com", "hangs.example.com"])

    def test_check_is_for_admins_only_and_needs_the_page(self):
        anonymous = self.signed_in({"image": "img:1"})
        anonymous.post("/api/logout", json={})

        self.assertEqual(anonymous.post("/api/profiles/team-a/lan/check", json={}).status_code, 401)
        self.assertEqual(self.client.post("/api/profiles/team-a/lan/check", data="{}").status_code, 415)
        self.assertEqual(self.client.post("/api/profiles/nobody/lan/check", json={}).status_code, 404)
        self.assertEqual(self.asked, [])


class ExtensionStatusTests(unittest.TestCase):
    """
    How far a VS Code container has got with its extensions, read from the
    lines images/vscode/sync-extensions.sh logs.
    """

    def status(self, *lines):
        """
        The status read from a log of these lines.
        """
        return extension_status_from_log("".join(f"{line}\n" for line in lines))

    def test_nothing_logged_yet(self):
        self.assertIsNone(extension_status_from_log(""))
        self.assertIsNone(self.status("[vscode] VS Code: http://localhost:8000/?tkn=x", "Web UI available at …"))

    def test_a_pass_that_is_installing_counts_as_it_goes(self):
        status = self.status(
            "[vscode] extensions: 3 of 12 installed, installing 9",
            "[vscode] installed VS Code extension ms-python.python",
            "[2026-10-11 09:00:01] info something VS Code said",
            "[vscode] installed VS Code extension golang.go",
            "[vscode] WARNING: VS Code extension some.one refused: its publisher, or one it pulls in, "
            "has no verified domain",
            "[vscode] WARNING: VS Code extension other.one couldn't be installed or checked: "
            "not found on the Marketplace: vscode.retired",
            "[vscode] installed VS Code extension eamodio.gitlens",
        )

        self.assertEqual(
            status,
            {
                "state": "installing",
                "installed": 6,
                "total": 12,
                "refused": 1,
                "failed": 1,
                "reasons": {"other.one": "not found on the Marketplace: vscode.retired"},
            },
        )

    def test_a_finished_pass_says_what_it_left(self):
        self.assertEqual(
            self.status("[vscode] extensions: 12 of 12 installed"),
            {"state": "done", "installed": 12, "total": 12, "refused": 0, "failed": 0, "reasons": {}},
        )
        self.assertEqual(
            self.status("[vscode] extensions: 11 of 11 installed, 1 refused"),
            {"state": "done", "installed": 11, "total": 11, "refused": 1, "failed": 0, "reasons": {}},
        )

    def test_a_finished_pass_names_what_it_tries_again_and_why(self):
        # Each reason is logged once, and again only when it changes, so
        # the one that counts may be passes back; one further back than the
        # log read is unknown.
        status = self.status(
            "[vscode] extensions: 8 of 11 installed, installing 3",
            "[vscode] WARNING: VS Code extension other.one couldn't be installed or checked: "
            "curl: (7) Failed to connect to marketplace.visualstudio.com",
            "[vscode] WARNING: VS Code extension third.one couldn't be installed or checked: "
            "Extension 'gone.dep' not found.",
            "[vscode] installed VS Code extension eamodio.gitlens",
            "[vscode] extensions: 9 of 11 installed, 2 refused, 2 to try again (other.one, third.one)",
            "[vscode] extensions: 9 of 11 installed, installing 1",
            "[vscode] WARNING: VS Code extension other.one couldn't be installed or checked: "
            "not found on the Marketplace: vscode.retired",
            "[vscode] extensions: 9 of 11 installed, 2 refused, 2 to try again (lost.one, other.one)",
        )

        self.assertEqual(
            status,
            {
                "state": "done",
                "installed": 9,
                "total": 11,
                "refused": 2,
                "failed": 2,
                "reasons": {"lost.one": None, "other.one": "not found on the Marketplace: vscode.retired"},
            },
        )

    def test_what_isnt_an_extension_or_too_long_isnt_taken(self):
        # Anything in the VS Code container can write to its log.
        status = self.status(
            "[vscode] WARNING: VS Code extension Not/One couldn't be installed or checked: why",
            "[vscode] WARNING: VS Code extension long.one couldn't be installed or checked: " + "x" * 5000,
            "[vscode] extensions: 9 of 11 installed, 2 to try again (long.one, Not/One)",
        )

        self.assertEqual(status["reasons"], {"long.one": "x" * web.EXTENSION_REASON_LENGTH})

    def test_the_latest_pass_counts(self):
        status = self.status(
            "[vscode] extensions: 0 of 10 installed, installing 10",
            "[vscode] installed VS Code extension ms-python.python",
            "[vscode] extensions: 9 of 10 installed, 1 to try again (other.one)",
            "[vscode] extensions: 9 of 11 installed, installing 2",
            "[vscode] removing VS Code extension golang.go (not wanted by the profile any more)",
            "[vscode] installed VS Code extension eamodio.gitlens",
        )
        self.assertEqual(
            status,
            {"state": "installing", "installed": 10, "total": 11, "refused": 0, "failed": 0, "reasons": {}},
        )

        status = self.status(
            "[vscode] extensions: 9 of 11 installed, installing 2",
            "[vscode] installed VS Code extension eamodio.gitlens",
            "[vscode] extensions: 10 of 11 installed, 1 to try again (other.one)",
        )
        self.assertEqual(
            status,
            {"state": "done", "installed": 10, "total": 11, "refused": 0, "failed": 1, "reasons": {"other.one": None}},
        )


if __name__ == "__main__":
    unittest.main()
