"""
The chart's access options and its shared list, through the API with
Flask's test client: an admin picks a profile's access option from the
chart's (profileDefaults.access) and a member sees it, never its
annotations; a profile that names one the chart doesn't have is said to
have no Ingress; and the chart's shared entries (profileDefaults.
sharedAllowlist) are every profile's, switched off as HardCode's are.
"""

import json
import unittest

from hardcode_admin import manifests, shared
from hardcode_admin.web import create_app
from hardcode_cli import allowlist

from .helpers import chart_defaults
from .test_members import MEMBER_EMAIL, PROFILE_PATH, ROOT, TEMPLATE, MemberTestCase

# The chart's access options: one without annotations for forwards, and one
# with them. Their annotations, which nobody but the operator ever sees.
OPTIONS = {
    "developers": {
        "description": "All developers",
        "ingressAnnotations": {"router.middlewares": "secret-team-middleware@kubernetescrd"},
    },
    "ryan": {
        "ingressAnnotations": {"router.middlewares": "secret-ryan-middleware@kubernetescrd"},
        "forwardIngressAnnotations": {"router.middlewares": "secret-team-middleware@kubernetescrd"},
    },
}


class ChartTestCase(MemberTestCase):
    """
    The admin with the chart's profileDefaults: access options with a
    default, forwards served, and a shared list of the chart's.
    """

    CHART_ALLOWLIST = "chart.example.com\nnot an entry\n"

    def setUp(self):
        super().setUp()

        # The members' app, made again with the chart's profileDefaults.
        defaults = chart_defaults(
            {
                "image": "img:1",
                "vscodeHostTemplate": "hardcode-{name}.example.com",
                "forwardHostTemplate": "{forward}-{name}.dev.example.com",
                "access": {"default": "developers", "options": OPTIONS},
                "sharedAllowlist": self.CHART_ALLOWLIST,
            }
        )

        self.app = create_app(
            self.k8s,
            self.users,
            defaults,
            cookie_secure="never",
            template_allowlist=TEMPLATE,
            clock=lambda: self.now[0],
        )
        self.app.testing = True
        self.admin = self.signed_in(ROOT)


class AccessOptionTests(ChartTestCase):
    """
    A profile's access option, as an admin picks it and a member sees it.
    """

    def test_an_admin_is_told_the_options_a_member_isnt(self):
        me = self.admin.get("/api/me").json
        self.assertEqual(
            (me["accessOptions"], me["accessDefault"]),
            (
                [{"name": "developers", "description": "All developers"}, {"name": "ryan", "description": ""}],
                "developers",
            ),
        )

        member = self.member().get("/api/me").json
        self.assertEqual((member["accessOptions"], member["accessDefault"]), (None, None))

    def test_an_admin_picks_one_and_clears_it(self):
        self.profile("team-a")

        picked = self.admin.patch("/api/profiles/team-a", json={"access": "ryan"})
        self.assertEqual(picked.status_code, 200, picked.json)
        self.assertEqual(self.stored_spec("team-a")["access"], "ryan")
        self.assertEqual(
            self.admin.get("/api/profiles/team-a").json["accessOption"],
            {"name": "ryan", "description": "", "own": "ryan", "problem": ""},
        )

        cleared = self.admin.patch("/api/profiles/team-a", json={"access": ""})
        self.assertEqual(cleared.status_code, 200)
        self.assertNotIn("access", self.stored_spec("team-a"), "the chart's default again")
        self.assertEqual(
            self.admin.get("/api/profiles/team-a").json["accessOption"],
            {"name": "developers", "description": "All developers", "own": "", "problem": ""},
        )

    def test_a_name_the_chart_doesnt_have_is_refused(self):
        self.profile("team-a")

        refused = self.admin.patch("/api/profiles/team-a", json={"access": "priya"})
        self.assertEqual(refused.status_code, 400)
        self.assertIn("priya isn't one of this cluster's access options", refused.json["error"])
        self.assertNotIn("access", self.stored_spec("team-a"))

        made = self.admin.post("/api/profiles", json={"name": "team-b", "access": "priya"})
        self.assertEqual(made.status_code, 400)
        self.assertIsNone(self.k8s.get(f"{PROFILE_PATH}/team-b"))

    def test_an_admin_makes_a_profile_with_one(self):
        self.profile("team-a", access="ryan")

        self.assertEqual(self.stored_spec("team-a")["access"], "ryan")

    def test_a_copy_takes_the_option_chosen_for_it_not_its_sources(self):
        self.profile("team-a", access="ryan")

        self.profile("default-copy", **{"from": "team-a", "access": ""})
        self.assertNotIn("access", self.stored_spec("default-copy"), "the cluster's default, not ryan")

        self.profile("chosen-copy", **{"from": "team-a", "access": "developers"})
        self.assertEqual(self.stored_spec("chosen-copy")["access"], "developers")

    def test_an_option_the_crd_drops_is_an_error(self):
        self.profile("team-a")
        self.k8s.profile_crd_lacks = {"access"}

        dropped = self.admin.patch("/api/profiles/team-a", json={"access": "ryan"})
        self.assertEqual(dropped.status_code, 500)
        self.assertIn(
            "the cluster's Profile CRD is older than this chart (it has no spec.access)", dropped.json["error"]
        )

        made = self.admin.post("/api/profiles", json={"name": "team-b", "access": "ryan"})
        self.assertEqual(made.status_code, 500)
        self.assertIn("apply the chart's CRD with kubectl apply -f crds/", made.json["error"])

        cleared = self.admin.patch("/api/profiles/team-a", json={"access": ""})
        self.assertEqual(cleared.status_code, 200, "taking one away is no option to lose")

    def test_the_admins_are_told_what_the_operator_found(self):
        self.app = create_app(
            self.k8s,
            self.users,
            chart_defaults({"image": "img:1", "access": {"default": "developers", "options": OPTIONS}}),
            cookie_secure="never",
            template_allowlist=TEMPLATE,
            clock=lambda: self.now[0],
            crd_problem=lambda: manifests.CRD_WITHOUT_ACCESS,
        )
        self.app.testing = True
        self.admin = self.signed_in(ROOT)
        self.profile("team-a", vscodeHost="a.example.com")

        self.assertEqual(self.admin.get("/api/me").json["crdProblem"], manifests.CRD_WITHOUT_ACCESS)
        self.assertIsNone(self.member().get("/api/me").json["crdProblem"])

        shown = self.admin.get("/api/profiles/team-a").json
        self.assertEqual(shown["accessOption"]["problem"], manifests.CRD_WITHOUT_ACCESS)
        self.assertEqual(shown["access"]["host"], "", "no Ingress: a port-forward")

    def test_a_copy_dialog_knows_its_sources_option(self):
        self.profile("team-a", access="ryan")

        listed = {profile["name"]: profile["access"] for profile in self.admin.get("/api/profiles").json}
        self.assertEqual(listed, {"team-a": "ryan"})

    def test_a_member_sees_it_and_cant_change_it(self):
        member = self.member(profiles=2)
        self.profile("mine", owner=MEMBER_EMAIL, access="ryan")

        shown = member.get("/api/profiles/mine")
        self.assertEqual(shown.json["accessOption"]["name"], "ryan")
        self.assertNotIn("secret-", json.dumps(shown.json), "never an option's annotations")
        self.assertNotIn("secret-", json.dumps(member.get("/api/me").json))

        refused = member.patch("/api/profiles/mine", json={"access": "developers"})
        self.assertEqual((refused.status_code, refused.json["error"]), (403, "only an admin can change access"))

        made = member.post("/api/profiles", json={"name": "other", "access": "developers"})
        self.assertEqual((made.status_code, made.json["error"]), (403, "only an admin can set the access option"))

    def test_a_profile_naming_one_the_chart_doesnt_have_has_no_ingress(self):
        # Made with kubectl, or an option removed from the chart since.
        spec = {"allowlist": "pypi.org\n", "access": "priya", "forwards": [{"name": "web", "port": 3000}]}
        self.k8s.create(PROFILE_PATH, {"metadata": {"name": "team-a", "namespace": "test"}, "spec": spec})

        shown = self.admin.get("/api/profiles/team-a").json

        self.assertIn("priya isn't one of the chart's", shown["accessOption"]["problem"])
        self.assertEqual(shown["access"]["host"], "", "reached with a port-forward")
        self.assertTrue(shown["access"]["url"].startswith("http://localhost:8000/"))
        self.assertEqual(shown["access"]["accessProblem"], shown["accessOption"]["problem"])
        self.assertEqual(
            [(forward["name"], forward["url"], forward["problem"]) for forward in shown["forwards"]],
            [("web", "", shown["accessOption"]["problem"])],
        )


class ChartSharedListTests(ChartTestCase):
    """
    The chart's shared entries: every profile's, after HardCode's and
    before the cluster's shared list, switched off on a profile as
    HardCode's are, and shown on All allowlists as they are.
    """

    def test_every_profile_has_them_after_hardcodes_and_before_the_clusters(self):
        listed = shared.read(self.k8s, "test")
        shared.write(self.k8s, "test", shared.Shared(allowlist="cluster.example.com\n", version=listed.version))
        self.profile("team-a")

        entries = self.admin.get("/api/profiles/team-a").json["allowlist"]
        sources = [entry["source"] for entry in entries if entry["provided"]]

        self.assertEqual(sources[-2:], [allowlist.CHART, allowlist.SHARED])
        self.assertNotIn(allowlist.CHART, sources[: sources.index(allowlist.CHART)], "after every block")

        chart = next(entry for entry in entries if entry["entry"] == "chart.example.com")
        self.assertEqual((chart["section"], chart["provided"], chart["enabled"]), (allowlist.CHART_SECTION, True, True))
        wrong = next(entry for entry in entries if entry["entry"] == "not")
        self.assertEqual((wrong["source"], wrong["invalid"]), (allowlist.CHART, True), "listed, and never given")

    def test_a_profile_switches_one_off_and_cant_delete_it(self):
        self.profile("team-a")

        off = self.admin.post("/api/profiles/team-a/allowlist", json={"op": "disable", "entry": "chart.example.com"})
        self.assertEqual(off.status_code, 200)
        self.assertIn("off chart.example.com", self.own_lines("team-a"))

        refused = self.admin.post("/api/profiles/team-a/allowlist", json={"op": "remove", "entry": "chart.example.com"})
        self.assertEqual(refused.status_code, 400)
        self.assertIn(f"comes with {allowlist.CHART_SECTION}", refused.json["error"])

    def test_all_allowlists_shows_them_and_whats_wrong(self):
        view = self.admin.get("/api/shared").json

        self.assertEqual([entry["entry"] for entry in view["chartAllowlist"]], ["chart.example.com", "not"])
        self.assertEqual(
            view["chartProblems"],
            [
                "the chart's profileDefaults.sharedAllowlist: not an entry: not an allowlist entry, so no profile is given it"
            ],
        )
        self.assertEqual((view["declarative"], view["ignored"]), (False, False))

    def test_an_entry_the_chart_gives_every_profile_is_nothing_to_share(self):
        answer = self.admin.post("/api/shared/allowlist", json={"op": "add", "entry": "chart.example.com"})

        self.assertEqual(
            answer.json,
            {
                "changed": False,
                "message": f"chart.example.com is already allowed: every profile has it ({allowlist.CHART_SECTION})",
            },
        )


if __name__ == "__main__":
    unittest.main()
