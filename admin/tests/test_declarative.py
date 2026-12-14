"""
Declarative mode (the chart's admin.declarative), through the API with
Flask's test client: the chart's values are the only source of a profile's
configuration. Every write of a Profile's spec, and of the shared lists, is
refused, whoever asks; what writes no spec still works; a member's
allowlist edit that would open something is a request, which an admin adds
to the deployment's values (the lines it carries) and marks done; the
cluster's shared list (the ConfigMap hardcode-shared) reaches no profile;
and a profile the chart's release didn't make is marked.
"""

import base64
import re
import unittest

from hardcode_admin import manifests, shared
from hardcode_admin.auth import MEMBER
from hardcode_admin.mail import Mailer, SmtpSettings
from hardcode_admin.web import DECLARATIVE_REFUSAL, NO_ALLOWLIST_RIGHTS, SPEC_WRITES, create_app

from .helpers import FakeK8s, chart_defaults
from .test_members import JSON, MEMBER_EMAIL, PASSWORD, PORTAL, PROFILE_PATH, ROOT, TEMPLATE, MemberTestCase

SECRETS = "/api/v1/namespaces/test/secrets"

# The chart's profile, as Helm makes it: its own allowlist, a language whose
# entries it switches one of off, and its member.
CHART_ALLOWLIST = "pypi.org\noff crates.io\n"

# The chart's Helm release, and the annotation the chart gives the profiles
# it renders, whatever applies them.
RELEASE = "hc"
CHART_MADE = {manifests.ANNOTATION_RELEASE: RELEASE}

# The write routes under /api/ that write no Profile's spec and no shared
# list, which declarative mode leaves alone, each with why. Every other
# write route must be refused there: one added later that is neither
# refused nor listed here fails test_every_write_route_is_refused_or_writes_no_spec
# until someone decides which it is.
WRITES_NO_SPEC = {
    "login": "signing in",
    "second_factor": "signing in: the authenticator's code",
    "logout": "signing out",
    "rotate_token": "a new VS Code token: the profile's annotation and its token Secret, never its spec",
    "check_lan": "looks the profile's names on the network up, and writes nothing",
    "deny_request": "a member's request, kept in a Secret of its own",
    "done_request": "the same",
    "add_user": "the accounts",
    "patch_user": "the accounts",
    "remove_user": "the accounts",
    "reset_totp": "the accounts",
    "set_password": "the accounts",
}

# The write routes that write a profile's allowlist, which are refused as
# they would write it (patch_allowlist_text), so they need a body that
# would: an admin's edit always is; a member's that would open something
# becomes a request instead.
WRITES_THE_ALLOWLIST = {
    "edit_allowlist": {"op": "add", "entry": "example.com"},
    "edit_lan": {"op": "add", "name": "git.lan", "address": "192.168.1.20"},
}

# A sample for each argument the write routes' paths take.
ROUTE_ARGUMENTS = {"name": "team-a", "request_id": "r1", "email": "someone@example.com"}


class DeclarativeTestCase(MemberTestCase):
    """
    The admin in declarative mode, with a profile team-a the chart made for
    the member, and a member's request (``self.request``) when one is made.
    The chart has access options, forwards and a shared list of its own.
    """

    def setUp(self):
        super().setUp()

        self.defaults = chart_defaults(
            {
                "image": "img:1",
                "forwardHostTemplate": "{forward}-{name}.dev.example.com",
                "lan": {"enabled": True, "clusterRanges": ["10.244.0.0/16"]},
                "access": {"default": "", "options": {"developers": {"ingressAnnotations": {"auth": "team"}}}},
                "sharedAllowlist": "chart.example.com\n",
            }
        )
        settings = SmtpSettings("smtp.example.com", 587, "starttls", "hardcode@example.com")
        mailer = Mailer(settings, send=self.sent.extend, run=lambda job: job())

        self.k8s = FakeK8s()
        spec = {"allowlist": CHART_ALLOWLIST, "languages": ["rust"], "owner": MEMBER_EMAIL}
        metadata = {"name": "team-a", "namespace": "test", "annotations": dict(CHART_MADE)}
        self.k8s.create(PROFILE_PATH, {"metadata": metadata, "spec": spec})

        self.app = create_app(
            self.k8s,
            self.users,
            self.defaults,
            cookie_secure="never",
            template_allowlist=TEMPLATE,
            clock=lambda: self.now[0],
            mailer=mailer,
            portal_url=PORTAL,
            declarative=True,
            release=RELEASE,
        )
        self.app.testing = True
        self.admin = self.signed_in(ROOT)

    def stored(self):
        """
        Profile team-a as the API server has it.
        """
        return self.k8s.get(f"{PROFILE_PATH}/team-a")

    def assert_refused(self, response, what):
        """
        *response* is declarative mode's refusal, and team-a's spec is as
        the chart made it.
        """
        self.assertEqual((response.status_code, response.json), (403, {"error": DECLARATIVE_REFUSAL}), what)
        self.assertEqual(self.stored()["metadata"]["generation"], 1, f"{what}: the spec is as the chart made it")
        self.assertEqual(self.stored()["spec"]["allowlist"], CHART_ALLOWLIST)

    def ask(self, member, **body):
        """
        A member's allowlist edit of team-a, which becomes a request.
        """
        response = member.post("/api/profiles/team-a/allowlist", json={"op": "add", "flag": "", **body})
        self.assertEqual(response.status_code, 202, response.json)

        return response.json["request"]


class RefusedTests(DeclarativeTestCase):
    """
    Every endpoint that writes a Profile's spec, or a shared list, refuses
    an admin, and nothing is written.
    """

    def test_a_new_profile(self):
        self.assert_refused(self.admin.post("/api/profiles", json={"name": "team-b"}), "create")
        self.assertIsNone(self.k8s.get(f"{PROFILE_PATH}/team-b"))

    def test_editing_a_profiles_settings(self):
        self.assert_refused(self.admin.patch("/api/profiles/team-a", json={"image": "other:1"}), "edit")

    def test_suspending_a_profile(self):
        self.assert_refused(self.admin.patch("/api/profiles/team-a", json={"suspended": True}), "suspend")

    def test_giving_a_profile_to_someone(self):
        self.assert_refused(self.admin.patch("/api/profiles/team-a", json={"owner": ""}), "owner")

    def test_a_profiles_access_option(self):
        self.assert_refused(self.admin.patch("/api/profiles/team-a", json={"access": "developers"}), "access")

    def test_a_profiles_memory_limit(self):
        self.assert_refused(
            self.admin.patch("/api/profiles/team-a", json={"memoryLimit": {"vscode": "16Gi"}}), "memory limit"
        )

    def test_a_profiles_languages(self):
        self.assert_refused(self.admin.patch("/api/profiles/team-a", json={"languages": ["python"]}), "languages")

    def test_a_profiles_whole_allowlist(self):
        self.assert_refused(self.admin.patch("/api/profiles/team-a", json={"allowlist": "x.org\n"}), "allowlist")

    def test_deleting_a_profile(self):
        self.assert_refused(self.admin.delete("/api/profiles/team-a", headers=JSON), "delete")

    def test_a_profiles_extensions(self):
        response = self.admin.post("/api/profiles/team-a/extensions", json={"op": "add", "id": "eamodio.gitlens"})
        self.assert_refused(response, "extensions")

    def test_a_profiles_packages(self):
        response = self.admin.post("/api/profiles/team-a/packages", json={"op": "add", "names": ["jq"]})
        self.assert_refused(response, "packages")

    def test_an_admins_allowlist_edits(self):
        for body in (
            {"op": "add", "entry": "example.com"},
            {"op": "disable", "entry": "pypi.org"},
            {"op": "remove", "entry": "pypi.org"},
            {"op": "enable", "entry": "crates.io"},
        ):
            self.assert_refused(self.admin.post("/api/profiles/team-a/allowlist", json=body), body)

    def test_an_admins_names_on_the_network(self):
        body = {"op": "add", "name": "git.lan", "address": "192.168.1.20"}
        self.assert_refused(self.admin.post("/api/profiles/team-a/lan", json=body), "lan")

    def test_a_profiles_forwards(self):
        response = self.admin.post("/api/profiles/team-a/forwards", json={"op": "add", "name": "web", "port": 3000})
        self.assert_refused(response, "forwards")

    def test_the_shared_allowlist(self):
        response = self.admin.post("/api/shared/allowlist", json={"op": "add", "entry": "example.com"})
        self.assert_refused(response, "shared allowlist")
        self.assertIsNone(self.k8s.get(shared.path("test")), "no ConfigMap written")

    def test_the_shared_forwards(self):
        response = self.admin.post("/api/shared/forwards", json={"op": "add", "name": "docs", "port": 8080})
        self.assert_refused(response, "shared forwards")
        self.assertIsNone(self.k8s.get(shared.path("test")), "no ConfigMap written")

    def test_approving_a_request(self):
        request = self.ask(self.member(allowlist="ask"), entry="example.com")

        self.assert_refused(self.admin.post(f"/api/requests/{request['id']}/approve", json={}), "approve")
        self.assertEqual(self.admin.get("/api/requests").json[0]["state"], "pending", "still waiting")

    def test_a_member_is_refused_too(self):
        member = self.member(allowlist="edit", profiles=3)

        attempts = {
            "create": member.post("/api/profiles", json={"name": "mine"}),
            "suspend": member.patch("/api/profiles/team-a", json={"suspended": True}),
            "languages": member.patch("/api/profiles/team-a", json={"languages": []}),
            "delete": member.delete("/api/profiles/team-a", headers=JSON),
            "extensions": member.post("/api/profiles/team-a/extensions", json={"op": "add", "id": "eamodio.gitlens"}),
            "packages": member.post("/api/profiles/team-a/packages", json={"op": "add", "names": ["jq"]}),
            "switch off": member.post("/api/profiles/team-a/allowlist", json={"op": "disable", "entry": "pypi.org"}),
            "delete an entry": member.post(
                "/api/profiles/team-a/allowlist", json={"op": "remove", "entry": "pypi.org"}
            ),
        }

        for what, response in attempts.items():
            self.assert_refused(response, what)

    def test_every_write_route_is_refused_or_writes_no_spec(self):
        refused = set()

        for rule in self.app.url_map.iter_rules():
            methods = sorted(set(rule.methods) & {"POST", "PUT", "PATCH", "DELETE"})
            if not methods or not rule.rule.startswith("/api/") or rule.endpoint in WRITES_NO_SPEC:
                continue

            path = rule.rule
            for argument in rule.arguments:
                self.assertIn(argument, ROUTE_ARGUMENTS, f"a sample for <{argument}> of {rule.rule}")
                path = re.sub(rf"<(?:\w+:)?{argument}>", ROUTE_ARGUMENTS[argument], path)

            for method in methods:
                response = self.admin.open(path, method=method, json=WRITES_THE_ALLOWLIST.get(rule.endpoint, {}))
                self.assert_refused(response, f"{method} {rule.rule} ({rule.endpoint})")
                refused.add(rule.endpoint)

        self.assertEqual(refused, {*SPEC_WRITES, *WRITES_THE_ALLOWLIST}, "every route the admin refuses, and no other")

    def test_the_routes_that_write_no_spec_are_routes(self):
        for endpoint in WRITES_NO_SPEC:
            self.assertIn(endpoint, self.app.view_functions, "no name left of a route that has gone")

    def test_signed_out_is_signed_out_first(self):
        stranger = self.app.test_client()

        self.assertEqual(stranger.post("/api/profiles", json={"name": "team-b"}).status_code, 401)


class StillWorksTests(DeclarativeTestCase):
    """
    What writes no Profile's spec: reading, a new VS Code token, looking
    names up, blocked traffic, the accounts.
    """

    def test_reading(self):
        self.assertEqual([profile["name"] for profile in self.admin.get("/api/profiles").json], ["team-a"])

        shown = self.admin.get("/api/profiles/team-a").json
        self.assertEqual(shown["name"], "team-a")
        self.assertTrue(shown["access"]["portForward"].startswith("kubectl -n test port-forward"))

    def test_a_new_token_writes_no_spec(self):
        profile = self.stored()
        reference = {"kind": "Profile", "name": "team-a", "uid": profile["metadata"]["uid"]}
        token = base64.b64encode(b"old-token").decode()
        self.k8s.create(
            SECRETS,
            {"metadata": {"name": "team-a-vscode-token", "ownerReferences": [reference]}, "data": {"token": token}},
        )

        response = self.admin.post("/api/profiles/team-a/token", json={})

        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(self.stored()["metadata"]["generation"], 1, "the annotation isn't the spec")
        self.assertEqual(self.stored()["spec"], profile["spec"])
        self.assertIn(manifests.ANNOTATION_TOKEN_ROTATED, self.stored()["metadata"]["annotations"])

    def test_looking_names_up_and_blocked_traffic(self):
        self.assertEqual(self.admin.post("/api/profiles/team-a/lan/check", json={}).status_code, 200)
        self.assertEqual(self.admin.get("/api/profiles/team-a/blocked").status_code, 200)

    def test_the_accounts(self):
        added = self.admin.post("/api/users", json={"email": "new@example.com", "password": PASSWORD})
        self.assertEqual(added.status_code, 201)

        changed = self.admin.patch("/api/users/new@example.com", json={"role": MEMBER, "rights": {"profiles": 2}})
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(self.admin.post("/api/users/new@example.com/reset-totp", json={}).status_code, 200)
        self.assertEqual(self.admin.delete("/api/users/new@example.com", headers=JSON).status_code, 200)

    def test_the_page_is_told(self):
        me = self.admin.get("/api/me").json

        self.assertTrue(me["declarative"])
        self.assertTrue(self.member().get("/api/me").json["declarative"])


class RequestsTests(DeclarativeTestCase):
    """
    A member's allowlist edit that would open something is a request,
    whether their rights say ask or edit; an admin is shown the lines to
    add to the deployment's values, and marks it done, or declines it.
    """

    def test_a_member_who_could_edit_asks(self):
        member = self.member(allowlist="edit")

        request = self.ask(member, entry="registry.terraform.io", reason="our providers")

        self.assertEqual(request["state"], "pending")
        self.assertEqual(self.stored()["spec"]["allowlist"], CHART_ALLOWLIST, "nothing is applied")
        self.assertEqual(len(self.sent), 2, "every admin is emailed, as ever")
        self.assertIn("the line to add to the profile's allowlist", self.sent[0].get_content())

    def test_a_member_without_allowlist_rights_is_told_as_ever(self):
        response = self.member().post("/api/profiles/team-a/allowlist", json={"op": "add", "entry": "example.com"})

        self.assertEqual((response.status_code, response.json["error"]), (403, NO_ALLOWLIST_RIGHTS))

    def test_the_admin_is_shown_the_lines_to_add(self):
        member = self.member(allowlist="ask", rw=True, lan=True)
        self.ask(member, entry="Registry.Terraform.io")
        self.ask(member, entry="git.example.com/team", flag="rw")
        self.ask(member, op="enable", entry="crates.io")
        lan = member.post("/api/profiles/team-a/lan", json={"op": "add", "name": "git.lan", "address": "192.168.1.20"})
        self.assertEqual(lan.status_code, 202)

        lines = {request["entry"]: request["chartLines"] for request in self.admin.get("/api/requests").json}

        self.assertEqual(
            lines["registry.terraform.io"], {"add": ["registry.terraform.io"], "remove": [], "problem": ""}
        )
        self.assertEqual(lines["git.example.com/team"]["add"], ["git.example.com/team        rw"])
        self.assertEqual(lines["crates.io"], {"add": [], "remove": ["off crates.io"], "problem": ""})
        self.assertEqual(lines["git.lan"]["add"], ["lan git.lan 192.168.1.20"])

        # On the profile's page too; never to the member.
        waiting = self.admin.get("/api/profiles/team-a").json["requests"]
        self.assertEqual(len([request for request in waiting if "chartLines" in request]), 4)
        self.assertFalse([request for request in member.get("/api/requests").json if "chartLines" in request])

    def test_once_the_deployment_has_it_there_is_nothing_to_add(self):
        self.ask(self.member(allowlist="ask"), entry="registry.terraform.io")

        # The chart's values are changed and deployed: Helm writes the spec.
        allowlist = CHART_ALLOWLIST + "registry.terraform.io\n"
        self.k8s.merge_patch(f"{PROFILE_PATH}/team-a", {"spec": {"allowlist": allowlist}})

        lines = self.admin.get("/api/requests").json[0]["chartLines"]
        self.assertEqual(lines, {"add": [], "remove": [], "problem": ""})

    def test_done_then_the_member_sees_it_done(self):
        member = self.member(allowlist="ask")
        request = self.ask(member, entry="registry.terraform.io")

        done = self.admin.post(f"/api/requests/{request['id']}/done", json={})
        self.assertEqual(done.status_code, 200, done.json)
        self.assertEqual((done.json["request"]["state"], done.json["request"]["decidedBy"]), ("done", ROOT))
        self.assertEqual(self.stored()["spec"]["allowlist"], CHART_ALLOWLIST, "the deployment brings it, not this")

        self.assertEqual([item["state"] for item in member.get("/api/requests").json], ["done"])
        self.assertEqual(self.admin.post(f"/api/requests/{request['id']}/done", json={}).status_code, 409)

    def test_declined(self):
        request = self.ask(self.member(allowlist="ask"), entry="registry.terraform.io")

        declined = self.admin.post(f"/api/requests/{request['id']}/deny", json={})
        self.assertEqual((declined.status_code, declined.json["request"]["state"]), (200, "denied"))

    def test_only_an_admin_marks_one_done(self):
        member = self.member(allowlist="ask")
        request = self.ask(member, entry="registry.terraform.io")

        self.assertEqual(member.post(f"/api/requests/{request['id']}/done", json={}).status_code, 403)


class OutsideTheDeploymentTests(DeclarativeTestCase):
    """
    A profile the chart's release didn't make (in the admin UI or with
    kubectl, before the switch) still runs, and is marked so.
    """

    def test_one_the_release_didnt_make_is_marked(self):
        self.k8s.create(PROFILE_PATH, {"metadata": {"name": "older", "namespace": "test"}, "spec": {"allowlist": ""}})

        listed = {profile["name"]: profile["outsideDeployment"] for profile in self.admin.get("/api/profiles").json}
        self.assertEqual(listed, {"team-a": False, "older": True})
        self.assertTrue(self.admin.get("/api/profiles/older").json["outsideDeployment"])

    def test_helms_own_annotations_dont_count_another_releases_neither(self):
        # Applied by helm, with no annotation of the chart's: not this chart's
        # profiles[] (Argo CD and helm template | kubectl apply never write
        # Helm's, so they can't be what tells).
        helm = {"meta.helm.sh/release-name": RELEASE, "meta.helm.sh/release-namespace": "test"}
        other = {manifests.ANNOTATION_RELEASE: "another"}
        for name, annotations in (("helms", helm), ("others", other)):
            metadata = {"name": name, "namespace": "test", "annotations": annotations}
            self.k8s.create(PROFILE_PATH, {"metadata": metadata, "spec": {"allowlist": ""}})

            self.assertTrue(self.admin.get(f"/api/profiles/{name}").json["outsideDeployment"], name)


class SharedListIgnoredTests(DeclarativeTestCase):
    """
    The cluster's shared list (the ConfigMap hardcode-shared) reaches no
    profile, and the admin says it is ignored; the chart's is every
    profile's.
    """

    def share(self):
        listed = shared.Shared(allowlist="cluster.example.com\n", forwards=[{"name": "docs", "port": 8080}])
        shared.write(self.k8s, "test", listed)

    def test_its_entries_reach_no_profile(self):
        before = self.admin.get("/api/profiles/team-a").json
        self.share()
        after = self.admin.get("/api/profiles/team-a").json

        self.assertEqual(after["allowlist"], before["allowlist"])
        self.assertEqual(after["forwards"], before["forwards"])
        self.assertNotIn("cluster.example.com", [entry["entry"] for entry in after["allowlist"]])
        self.assertIn("chart.example.com", [entry["entry"] for entry in after["allowlist"]], "the chart's are")

    def test_the_admin_says_it_is_ignored(self):
        view = self.admin.get("/api/shared").json
        self.assertEqual((view["declarative"], view["ignored"]), (True, False), "no ConfigMap, nothing to say")

        self.share()
        view = self.admin.get("/api/shared").json
        self.assertEqual((view["declarative"], view["ignored"]), (True, True))
        self.assertEqual([entry["entry"] for entry in view["chartAllowlist"]], ["chart.example.com"])


class NotDeclarativeTests(MemberTestCase):
    """
    Without declarative mode, a request is approved, which makes the
    change: there is nothing to mark done, and no lines for a deployment.
    """

    def test_done_is_refused(self):
        member = self.member(allowlist="ask")
        self.profile("mine", owner=MEMBER_EMAIL)
        asked = member.post("/api/profiles/mine/allowlist", json={"op": "add", "entry": "example.com"})
        request = asked.json["request"]

        refused = self.admin.post(f"/api/requests/{request['id']}/done", json={})
        self.assertEqual(refused.status_code, 400)
        self.assertIn("approve it instead", refused.json["error"])

        self.assertNotIn("chartLines", self.admin.get("/api/requests").json[0])
        self.assertFalse(self.admin.get("/api/me").json["declarative"])

    def test_no_profile_is_marked_outside_the_deployment(self):
        self.profile("mine")

        self.assertFalse(self.admin.get("/api/profiles/mine").json["outsideDeployment"])


if __name__ == "__main__":
    unittest.main()
