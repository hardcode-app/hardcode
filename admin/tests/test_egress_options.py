"""
The chart's egress options (profileDefaults.egress): direct paths from a
profile's VS Code pod to services in the cluster, not through the proxy.
What a profile with one renders into (one more egress rule in the VS Code
pod's NetworkPolicy, and its names in CoreDNS's own configuration), what
the operator says of one the chart no longer has, and how an admin picks
them and a member sees them, through the API.
"""

import copy
import unittest

from hardcode_admin import manifests
from hardcode_admin.operator import Operator, profiles_path
from hardcode_admin.web import MAX_EGRESS, create_app

from .helpers import FakeK8s, chart_defaults, profile, ready_pod
from .test_members import MEMBER_EMAIL, PROFILE_PATH, ROOT, TEMPLATE, MemberTestCase

PROFILES = profiles_path("test")
DEPLOYMENTS = "/apis/apps/v1/namespaces/test/deployments"
CONFIGMAPS = "/api/v1/namespaces/test/configmaps"
NETWORK_POLICIES = "/apis/networking.k8s.io/v1/namespaces/test/networkpolicies"

# The peers of the request's example: SQL Server's pods in its namespace.
MSSQL_PEERS = [
    {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "mssql"}},
        "podSelector": {"matchLabels": {"app": "mssql"}},
    }
]

# The chart's egress options: SQL Server, and a cache with a port range
# whose name SQL Server's option lists too.
OPTIONS = {
    "mssql": {
        "description": "The dev cluster's SQL Server",
        "to": MSSQL_PEERS,
        "ports": [{"port": 1433, "protocol": "TCP"}],
        "names": ["mssql.mssql.svc.cluster.local"],
    },
    "cache": {
        "to": [{"podSelector": {"matchExpressions": [{"key": "app", "operator": "In", "values": ["redis"]}]}}],
        "ports": [{"port": 6379, "endPort": 6380}],
        "names": ["redis.cache.svc.cluster.local", "mssql.mssql.svc.cluster.local"],
    },
}

# The name SQL Server's option answers, and the Corefile block for it.
MSSQL_NAME = "mssql.mssql.svc.cluster.local"

CTX = {"dnsClusterIP": "10.96.0.5", "caCert": "CERT", "allowlistHash": "h", "tokenHash": "t"}


def chart(options=None, **more) -> dict:
    """
    The chart's profileDefaults with egress *options* (``OPTIONS`` by
    default).
    """
    return chart_defaults({"image": "img:1", "egress": {"options": OPTIONS if options is None else options}, **more})


def rendered(spec: dict, defaults: dict) -> dict:
    """
    What a profile ryan with *spec* renders into, by kind and name.
    """
    objects = manifests.render(profile("ryan", spec), defaults, CTX)

    return {f"{obj['kind']}/{obj['metadata']['name']}": obj for obj in objects}


def server_blocks(corefile: str) -> list[str]:
    """
    The zones of the server blocks in a CoreDNS file: each line that opens
    one (``<zone> {``).
    """
    return [line.split()[0] for line in corefile.splitlines() if line.endswith(" {") and not line.startswith(" ")]


class OptionTests(unittest.TestCase):
    """
    What the chart's egress options are, and which a profile gets.
    """

    def test_the_charts_options_by_name_with_their_ports_as_policy_has_them(self):
        options = manifests.egress_options(chart())

        self.assertEqual(list(options), ["mssql", "cache"])
        self.assertEqual(options["mssql"].description, "The dev cluster's SQL Server")
        self.assertEqual(options["mssql"].ports, [{"port": 1433, "protocol": "TCP"}])
        self.assertEqual(
            options["cache"].ports, [{"port": 6379, "protocol": "TCP", "endPort": 6380}], "TCP unless said"
        )
        self.assertEqual(options["mssql"].to, MSSQL_PEERS)

    def test_none_without_any(self):
        self.assertEqual(manifests.egress_options(chart_defaults({"image": "img:1"})), {})
        self.assertEqual(manifests.egress_options({}), {})

    def test_a_profile_gets_those_it_names_in_its_order(self):
        found, left_out = manifests.effective_egress({"egress": ["cache", "mssql", "cache"]}, chart())

        self.assertEqual([option.name for option in found], ["cache", "mssql"])
        self.assertEqual(left_out, {})

    def test_one_the_chart_no_longer_has_is_left_out_saying_why(self):
        found, left_out = manifests.effective_egress({"egress": ["mssql", "gone"]}, chart())

        self.assertEqual([option.name for option in found], ["mssql"])
        self.assertEqual(left_out, {"gone": "it isn't one of the chart's (profileDefaults.egress.options)"})
        self.assertEqual(
            manifests.egress_left_out_report(left_out),
            ["egress option gone left out: it isn't one of the chart's (profileDefaults.egress.options)"],
        )

    def test_one_the_chart_would_refuse_is_left_out_saying_why(self):
        options = {**OPTIONS, "open": {"to": [{"ipBlock": {"cidr": "10.0.0.5/32"}}], "ports": [{"port": 1433}]}}

        found, left_out = manifests.effective_egress({"egress": ["open"]}, chart(options))

        self.assertEqual(found, [])
        self.assertIn("a peer can't be an ipBlock", left_out["open"])
        self.assertNotIn("open", manifests.egress_options(chart(options)))

    def test_every_one_is_left_out_while_the_settings_are_wrong(self):
        wrong = chart_defaults({"image": "img:1", "egress": {"option": OPTIONS}})

        found, left_out = manifests.effective_egress({"egress": ["mssql", "cache"]}, wrong)

        self.assertEqual(found, [])
        self.assertEqual(set(left_out), {"mssql", "cache"})
        self.assertIn("profileDefaults.egress has option, which isn't options", left_out["mssql"])

    def test_the_effective_spec_names_them_and_never_their_peers(self):
        spec = manifests.effective_spec(profile("ryan", {"egress": ["mssql", "gone"]}), chart())

        self.assertEqual(spec["egress"], ["mssql"])
        self.assertEqual(len(spec["egressProblems"]), 1)
        self.assertNotIn("kubernetes.io/metadata.name", str(spec))


class OptionProblemTests(unittest.TestCase):
    """
    What makes an option one the chart refuses, and the operator leaves
    out (``manifests.egress_option_problem``). tests/helm.py checks that the
    chart agrees on the same samples.
    """

    def problem(self, **changes) -> str:
        """
        What is wrong with SQL Server's option with *changes* (None takes a
        key away).
        """
        settings = copy.deepcopy(OPTIONS["mssql"])
        for key, value in changes.items():
            if value is None:
                settings.pop(key, None)
            else:
                settings[key] = value

        return manifests.egress_option_problem("mssql", settings)

    def test_the_requests_example_is_fine(self):
        self.assertEqual(self.problem(), "")
        self.assertEqual(self.problem(names=None, description=None), "", "names and a description are optional")

    def test_an_ip_block_is_refused(self):
        self.assertIn("a peer can't be an ipBlock", self.problem(to=[{"ipBlock": {"cidr": "10.96.0.12/32"}}]))
        mixed = [{**MSSQL_PEERS[0], "ipBlock": {"cidr": "10.0.0.0/8"}}]
        self.assertIn("a peer can't be an ipBlock", self.problem(to=mixed))

    def test_ports_are_required_and_each_names_one(self):
        self.assertIn("needs ports", self.problem(ports=None))
        self.assertIn("needs ports", self.problem(ports=[]))
        self.assertIn("each has a port", self.problem(ports=[{"protocol": "TCP"}]), "no port is every port")
        self.assertIn("each has a port", self.problem(ports=[{"port": "1433"}]))
        self.assertIn("each has a port", self.problem(ports=[{"port": 0}]))
        self.assertIn("each has a port", self.problem(ports=[{"port": 1433.5}]))
        self.assertIn("each has a port", self.problem(ports=[{"port": True}]))
        self.assertIn("protocol is TCP, UDP or SCTP", self.problem(ports=[{"port": 1433, "protocol": "tcp"}]))
        self.assertIn("endPort is a number", self.problem(ports=[{"port": 1433, "endPort": 1000}]))
        self.assertIn("not name", self.problem(ports=[{"port": 1433, "name": "sql"}]))
        self.assertEqual(self.problem(ports=[{"port": 1433.0, "protocol": "UDP", "endPort": 1434}]), "")

    def test_names_are_exact(self):
        self.assertIn("no wildcards", self.problem(names=["*.mssql.svc.cluster.local"]))
        self.assertIn("no wildcards", self.problem(names=[".mssql.svc.cluster.local"]))
        self.assertIn("isn't an exact DNS name", self.problem(names=["mssql"]), "one part is no full name")
        self.assertIn("isn't an exact DNS name", self.problem(names=["MSSQL.example.com"]))
        self.assertIn("isn't an exact DNS name", self.problem(names=["mssql.example.com."]))
        self.assertIn("an address isn't a name", self.problem(names=["10.96.0.12"]))
        self.assertIn("names is a list", self.problem(names=MSSQL_NAME))

        # The whole of it, as the chart's check: a newline after it would
        # end up in CoreDNS's configuration.
        self.assertIn("isn't an exact DNS name", self.problem(names=[MSSQL_NAME + "\n"]))

    def test_peers_are_selectors_that_select_by_labels(self):
        self.assertIn("needs to:", self.problem(to=None))
        self.assertIn("needs to:", self.problem(to=[]))
        self.assertIn("each peer has", self.problem(to=[{}]))
        self.assertIn("not namespace", self.problem(to=[{"namespace": "mssql"}]))
        self.assertIn("empty selectors alone", self.problem(to=[{"podSelector": {}}]), "the other profiles' pods")
        self.assertIn("empty selectors alone", self.problem(to=[{"namespaceSelector": {}}]), "the whole cluster")
        self.assertIn("not matchFields", self.problem(to=[{"podSelector": {"matchFields": {"a": "b"}}}]))
        self.assertIn("map of labels", self.problem(to=[{"podSelector": {"matchLabels": {"app": 5}}}]))
        operator = [{"podSelector": {"matchExpressions": [{"key": "app", "operator": "Is"}]}}]
        self.assertIn("an operator", self.problem(to=operator))

        # A namespace's every pod, or one label's pods in every namespace.
        whole_namespace = [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "mssql"}}}]
        self.assertEqual(self.problem(to=whole_namespace), "")
        anywhere = [{"namespaceSelector": {}, "podSelector": {"matchLabels": {"app": "mssql"}}}]
        self.assertEqual(self.problem(to=anywhere), "")

    def test_selectors_are_ones_the_api_server_takes(self):
        def peer(**selector) -> list:
            """
            One peer: the mssql namespace, and the pods *selector* selects.
            """
            return [{"namespaceSelector": MSSQL_PEERS[0]["namespaceSelector"], "podSelector": selector}]

        def expression(**fields) -> list:
            return peer(matchExpressions=[fields])

        # A NetworkPolicy the API server refuses would hold up the
        # profile's whole reconcile.
        self.assertIn("isn't a label's value", self.problem(to=peer(matchLabels={"app": "my app"})))
        self.assertIn("isn't a label's value", self.problem(to=peer(matchLabels={"app": "-mssql"})))
        self.assertIn("isn't a label's value", self.problem(to=peer(matchLabels={"app": "a" * 64})))
        self.assertIn("isn't a label's key", self.problem(to=peer(matchLabels={"": "mssql"})))
        self.assertIn("isn't a label's key", self.problem(to=peer(matchLabels={"Example.com/app": "mssql"})))
        self.assertIn("isn't a label's key", self.problem(to=peer(matchLabels={"a/b/app": "mssql"})))
        self.assertIn("isn't a label's key", self.problem(to=peer(matchLabels={"/app": "mssql"})))
        self.assertIn("isn't a label's key", self.problem(to=expression(key="", operator="Exists")))
        self.assertIn("need values", self.problem(to=expression(key="app", operator="In")))
        self.assertIn("need values", self.problem(to=expression(key="app", operator="NotIn", values=[])))
        self.assertIn("take no values", self.problem(to=expression(key="app", operator="Exists", values=["a"])))
        self.assertIn("isn't a label's value", self.problem(to=expression(key="app", operator="In", values=["a b"])))

        # As they are written, prefixes, dots and empty values included.
        fine = [
            peer(matchLabels={"app.kubernetes.io/name": "mssql", "tier": ""}),
            peer(matchLabels={"app": "Ms_SQL.2022"}),
            expression(key="example.com/role", operator="In", values=["primary", ""]),
            expression(key="app", operator="DoesNotExist", values=[]),
        ]
        for to in fine:
            self.assertEqual(self.problem(to=to), "", to)

    def test_an_option_has_nothing_else(self):
        self.assertIn("has hosts", self.problem(hosts=["a"]))
        self.assertIn("description is text", self.problem(description=5))
        self.assertIn("isn't an option's name", manifests.egress_option_problem("SQL", OPTIONS["mssql"]))
        self.assertIn("isn't an option's name", manifests.egress_option_problem("mssql\n", OPTIONS["mssql"]))
        self.assertIn("is a map", manifests.egress_option_problem("mssql", None))


class RenderTests(unittest.TestCase):
    """
    What an egress option adds to what a profile renders into: one rule in
    the VS Code pod's policy, and its names in CoreDNS's configuration;
    nothing else, and nothing at all without one.
    """

    def test_without_one_everything_is_as_without_options(self):
        plain = rendered({}, chart_defaults({"image": "img:1"}))
        offered = rendered({}, chart())
        named_gone = rendered({"egress": ["gone"]}, chart())

        self.assertEqual(plain, offered, "options the profile doesn't name change nothing")
        self.assertEqual(plain, named_gone, "nor does one the chart doesn't have")

        policy = plain["NetworkPolicy/ryan-vscode"]["spec"]["egress"]
        self.assertEqual(len(policy), 2, "its squid and its DNS")

        direct = plain["ConfigMap/ryan-coredns"]["data"][manifests.COREDNS_DIRECT]
        self.assertEqual(server_blocks(direct), [], "no name answered")

    def test_an_option_adds_exactly_its_rule_and_its_names(self):
        before = rendered({}, chart())
        after = rendered({"egress": ["mssql"]}, chart())

        changed = sorted(key for key in before if before[key] != after[key])
        self.assertEqual(changed, ["ConfigMap/ryan-coredns", "NetworkPolicy/ryan-vscode"])
        self.assertEqual(set(before), set(after), "no object more or fewer")

        rules_before = before["NetworkPolicy/ryan-vscode"]["spec"]["egress"]
        rules_after = after["NetworkPolicy/ryan-vscode"]["spec"]["egress"]
        self.assertEqual(
            rules_after, [*rules_before, {"to": MSSQL_PEERS, "ports": [{"port": 1433, "protocol": "TCP"}]}]
        )

        # Everything else in the policy as it was: who may reach the pod,
        # and which pods it is.
        without_egress = {**after["NetworkPolicy/ryan-vscode"]["spec"], "egress": rules_before}
        self.assertEqual(without_egress, before["NetworkPolicy/ryan-vscode"]["spec"])

        direct = after["ConfigMap/ryan-coredns"]["data"][manifests.COREDNS_DIRECT]
        self.assertEqual(server_blocks(direct), [MSSQL_NAME], "that name and nothing new besides")
        self.assertIn("forward . /etc/resolv.conf", direct, "from the cluster's DNS")
        self.assertIn(r'match "^(?:[^.]+\.)+mssql\.mssql\.svc\.cluster\.local\.$"', direct, "names under it refused")
        self.assertEqual(
            before["ConfigMap/ryan-coredns"]["data"][manifests.COREDNS_TOP],
            after["ConfigMap/ryan-coredns"]["data"][manifests.COREDNS_TOP],
        )

    def test_squid_and_its_policy_never_change(self):
        before = rendered({}, chart())
        after = rendered({"egress": ["mssql", "cache"]}, chart())

        for key in ("NetworkPolicy/ryan-squid", "NetworkPolicy/ryan-coredns", "Deployment/ryan-squid"):
            self.assertEqual(before[key], after[key], key)

    def test_two_options_two_rules_and_each_name_once(self):
        after = rendered({"egress": ["mssql", "cache"]}, chart())

        rules = after["NetworkPolicy/ryan-vscode"]["spec"]["egress"][2:]
        self.assertEqual([rule["ports"][0]["port"] for rule in rules], [1433, 6379])

        direct = after["ConfigMap/ryan-coredns"]["data"][manifests.COREDNS_DIRECT]
        self.assertEqual(server_blocks(direct), [MSSQL_NAME, "redis.cache.svc.cluster.local"])

    def test_a_name_the_allowlist_answers_is_left_to_it(self):
        # CoreDNS refuses two server blocks for one zone: the allowlist's
        # zone (the name, or a name above it) answers it anyway.
        for allowlisted in (MSSQL_NAME, ".svc.cluster.local", "mssql.mssql.svc.cluster.local:1433 ssh"):
            with self.subTest(allowlisted=allowlisted):
                after = rendered({"egress": ["mssql"], "allowlist": f"{allowlisted}\n"}, chart())

                direct = after["ConfigMap/ryan-coredns"]["data"][manifests.COREDNS_DIRECT]
                self.assertEqual(server_blocks(direct), [])

        # One switched off is no zone.
        after = rendered({"egress": ["mssql"], "allowlist": f"# {MSSQL_NAME}\n"}, chart())
        direct = after["ConfigMap/ryan-coredns"]["data"][manifests.COREDNS_DIRECT]
        self.assertEqual(server_blocks(direct), [MSSQL_NAME])

    def test_the_proxys_own_name_is_left_out(self):
        options = {"self": {**OPTIONS["mssql"], "names": ["ryan-squid.test.svc.cluster.local"]}}

        after = rendered({"egress": ["self"]}, chart(options))

        direct = after["ConfigMap/ryan-coredns"]["data"][manifests.COREDNS_DIRECT]
        self.assertEqual(server_blocks(direct), [])

    def test_coredns_starts_from_its_own_configuration(self):
        after = rendered({}, chart())
        deployment = after["Deployment/ryan-coredns"]["spec"]["template"]["spec"]
        coredns = deployment["containers"][0]

        self.assertEqual(coredns["args"], ["-conf", "/etc/hardcode/coredns/Corefile"])
        self.assertIn({"name": "coredns-config", "configMap": {"name": "ryan-coredns"}}, deployment["volumes"])
        self.assertIn(
            {"name": "coredns-config", "mountPath": "/etc/hardcode/coredns", "readOnly": True},
            coredns["volumeMounts"],
        )
        self.assertNotIn("subPath", str(coredns["volumeMounts"]), "a directory, which the kubelet keeps up to date")

        top = after["ConfigMap/ryan-coredns"]["data"][manifests.COREDNS_TOP]
        self.assertEqual(
            [line for line in top.splitlines() if not line.startswith("#")],
            ["import /etc/coredns/Corefile", "import /etc/hardcode/coredns/direct.server"],
        )

    def test_a_change_restarts_nothing(self):
        before = profile("ryan")
        after = profile("ryan", {"egress": ["mssql", "cache"]})

        self.assertEqual(manifests.restarts(before, after, chart()), [])
        self.assertEqual(manifests.restarts(after, before, chart()), [], "and taking them away")

        removed = chart({"cache": OPTIONS["cache"]})
        self.assertEqual(manifests.restarts(after, after, removed), [], "nor the chart dropping one")

    def test_without_the_policies_there_is_no_rule(self):
        defaults = chart(networkPolicy={"enabled": False})

        after = rendered({"egress": ["mssql"]}, defaults)

        self.assertFalse([key for key in after if key.startswith("NetworkPolicy/")])


class OperatorEgressTests(unittest.TestCase):
    """
    The operator's status of a profile with egress options: which it has,
    and which it names but doesn't get.
    """

    def setUp(self):
        self.k8s = FakeK8s()

    def reconciled(self, spec: dict, defaults=None) -> dict:
        """
        The status of a profile ryan with *spec*, reconciled with ready pods.
        """
        operator = Operator(self.k8s, defaults or chart())
        self.k8s.create(PROFILES, profile("ryan", spec))
        operator.reconcile(self.k8s.get(f"{PROFILES}/ryan"))

        self.k8s.pods = []
        for component in ("vscode", "squid", "coredns"):
            pod = ready_pod("ryan", component)
            if component == "vscode":
                template = self.k8s.get("/apis/apps/v1/namespaces/test/statefulsets/ryan-vscode")
            else:
                template = self.k8s.get(f"{DEPLOYMENTS}/ryan-{component}")
            pod["metadata"]["annotations"] = dict(template["spec"]["template"]["metadata"].get("annotations") or {})
            self.k8s.pods.append(pod)

        return operator.reconcile(self.k8s.get(f"{PROFILES}/ryan"))

    def test_its_options_are_in_its_status(self):
        status = self.reconciled({"egress": ["mssql"]})

        self.assertEqual(status["phase"], "Ready")
        self.assertEqual(status["direct"], ["mssql"])
        self.assertEqual(status["message"], "")

        policy = self.k8s.get(f"{NETWORK_POLICIES}/ryan-vscode")
        self.assertEqual(policy["spec"]["egress"][-1]["to"], MSSQL_PEERS)

        config = self.k8s.get(f"{CONFIGMAPS}/ryan-coredns")
        self.assertEqual(server_blocks(config["data"][manifests.COREDNS_DIRECT]), [MSSQL_NAME])

    def test_without_any_the_status_is_as_before(self):
        status = self.reconciled({})

        self.assertNotIn("direct", status)
        self.assertEqual((status["phase"], status["message"]), ("Ready", ""))

    def test_one_the_chart_no_longer_has_is_left_out_and_said(self):
        status = self.reconciled({"egress": ["mssql", "gone"]})

        self.assertEqual(status["phase"], "Ready", "leaving it out is safe: nothing is held up")
        self.assertEqual(status["direct"], ["mssql"])
        self.assertEqual(
            status["message"],
            "egress option gone left out: it isn't one of the chart's (profileDefaults.egress.options)",
        )

    def test_taking_them_away_takes_direct_out_of_the_stored_status(self):
        self.reconciled({"egress": ["mssql"]})
        self.assertEqual(self.k8s.get(f"{PROFILES}/ryan")["status"]["direct"], ["mssql"])

        self.k8s.merge_patch(f"{PROFILES}/ryan", {"spec": {"egress": None}})
        operator = Operator(self.k8s, chart())
        operator.reconcile(self.k8s.get(f"{PROFILES}/ryan"))
        self.assertNotIn(
            "direct", self.k8s.get(f"{PROFILES}/ryan")["status"], "a merge patch keeps what it doesn't name"
        )

        # The stored status is the new one, so the next pass writes nothing.
        self.k8s.patched.clear()
        operator.reconcile(self.k8s.get(f"{PROFILES}/ryan"))
        self.assertNotIn(f"{PROFILES}/ryan/status", self.k8s.patched)

    def test_removing_an_option_from_the_chart_takes_its_path_away(self):
        self.reconciled({"egress": ["mssql"]})

        operator = Operator(self.k8s, chart({"cache": OPTIONS["cache"]}))
        status = operator.reconcile(self.k8s.get(f"{PROFILES}/ryan"))

        self.assertNotIn("direct", status)
        self.assertIn("egress option mssql left out", status["message"])
        self.assertEqual(len(self.k8s.get(f"{NETWORK_POLICIES}/ryan-vscode")["spec"]["egress"]), 2)
        self.assertEqual(
            server_blocks(self.k8s.get(f"{CONFIGMAPS}/ryan-coredns")["data"][manifests.COREDNS_DIRECT]), []
        )


class EgressApiTestCase(MemberTestCase):
    """
    The admin with the chart's egress options.
    """

    def setUp(self):
        super().setUp()

        self.app = create_app(
            self.k8s,
            self.users,
            chart(),
            cookie_secure="never",
            template_allowlist=TEMPLATE,
            clock=lambda: self.now[0],
        )
        self.app.testing = True
        self.admin = self.signed_in(ROOT)


class EgressApiTests(EgressApiTestCase):
    """
    A profile's egress options, as an admin picks them and a member sees
    them.
    """

    MSSQL_VIEW = {
        "name": "mssql",
        "description": "The dev cluster's SQL Server",
        "names": [MSSQL_NAME],
        "ports": [{"port": 1433, "protocol": "TCP"}],
    }

    def test_an_admin_is_told_the_options_a_member_isnt(self):
        options = self.admin.get("/api/me").json["egressOptions"]

        self.assertEqual([option["name"] for option in options], ["mssql", "cache"])
        self.assertEqual(options[0], self.MSSQL_VIEW)
        self.assertNotIn("to", options[0], "never the peers")

        self.assertIsNone(self.member().get("/api/me").json["egressOptions"])

    def test_an_admin_picks_them_and_clears_them(self):
        self.profile("team-a")

        picked = self.admin.patch("/api/profiles/team-a", json={"egress": ["mssql", "cache"]})
        self.assertEqual(picked.status_code, 200, picked.json)
        self.assertEqual(self.stored_spec("team-a")["egress"], ["mssql", "cache"])
        self.assertEqual(picked.json["direct"], ["mssql", "cache"])
        self.assertNotIn("restarts", picked.json, "a change restarts nothing")

        shown = self.admin.get("/api/profiles/team-a").json
        self.assertEqual(shown["egress"][0], {**self.MSSQL_VIEW, "problem": ""})

        cleared = self.admin.patch("/api/profiles/team-a", json={"egress": []})
        self.assertEqual(cleared.status_code, 200)
        self.assertNotIn("egress", self.stored_spec("team-a"))

    def test_a_name_the_chart_doesnt_have_is_refused(self):
        self.profile("team-a")

        refused = self.admin.patch("/api/profiles/team-a", json={"egress": ["mssql", "postgres"]})
        self.assertEqual(refused.status_code, 400)
        self.assertIn("postgres isn't one of this cluster's egress options", refused.json["error"])
        self.assertNotIn("egress", self.stored_spec("team-a"))

        for wrong in ("mssql", [5], {"mssql": True}):
            self.assertEqual(self.admin.patch("/api/profiles/team-a", json={"egress": wrong}).status_code, 400)

        too_many = self.admin.patch("/api/profiles/team-a", json={"egress": ["mssql"] * (MAX_EGRESS + 1)})
        self.assertEqual(too_many.status_code, 400)

        made = self.admin.post("/api/profiles", json={"name": "team-b", "egress": ["postgres"]})
        self.assertEqual(made.status_code, 400)
        self.assertIsNone(self.k8s.get(f"{PROFILE_PATH}/team-b"))

    def test_an_admin_makes_a_profile_with_them_and_a_copy_takes_none(self):
        self.profile("team-a", egress=["mssql"])
        self.assertEqual(self.stored_spec("team-a")["egress"], ["mssql"])

        copied = self.admin.post("/api/profiles", json={"name": "team-b", "from": "team-a"})
        self.assertEqual(copied.status_code, 201, copied.json)
        self.assertNotIn("egress", self.stored_spec("team-b"), "only what the dialog chose")

        chosen = self.admin.post("/api/profiles", json={"name": "team-c", "from": "team-a", "egress": ["cache"]})
        self.assertEqual(chosen.status_code, 201)
        self.assertEqual(self.stored_spec("team-c")["egress"], ["cache"])

    def test_saving_keeps_one_the_chart_no_longer_has_until_it_is_unticked(self):
        self.profile("team-a", egress=["mssql"])
        self.k8s.merge_patch(f"{PROFILE_PATH}/team-a", {"spec": {"egress": ["mssql", "gone"]}})

        # The settings send every box ticked, the left-out one's too.
        saved = self.admin.patch("/api/profiles/team-a", json={"egress": ["mssql", "gone", "cache"]})
        self.assertEqual(saved.status_code, 200, saved.json)
        self.assertEqual(self.stored_spec("team-a")["egress"], ["mssql", "gone", "cache"])

        # Only one the profile names already: another the chart doesn't have is refused.
        refused = self.admin.patch("/api/profiles/team-a", json={"egress": ["gone", "postgres"]})
        self.assertEqual(refused.status_code, 400)
        self.assertIn("postgres isn't one of this cluster's egress options", refused.json["error"])

        unticked = self.admin.patch("/api/profiles/team-a", json={"egress": ["cache"]})
        self.assertEqual(unticked.status_code, 200)
        self.assertEqual(self.stored_spec("team-a")["egress"], ["cache"])

        # Gone once unticked: it can't be ticked again.
        again = self.admin.patch("/api/profiles/team-a", json={"egress": ["cache", "gone"]})
        self.assertEqual(again.status_code, 400)

    def test_a_member_cant_set_them(self):
        member = self.member(profiles=3)
        self.profile("team-a", owner=MEMBER_EMAIL)

        refused = member.patch("/api/profiles/team-a", json={"egress": ["mssql"]})
        self.assertEqual(refused.status_code, 403)
        self.assertIn("only an admin can change egress", refused.json["error"])

        made = member.post("/api/profiles", json={"name": "mine", "egress": ["mssql"]})
        self.assertEqual(made.status_code, 403)
        self.assertIn("only an admin can set the egress options", made.json["error"])
        self.assertIsNone(self.k8s.get(f"{PROFILE_PATH}/mine"))

    def test_a_member_sees_the_descriptions_never_the_peers(self):
        member = self.member()
        self.profile("team-a", owner=MEMBER_EMAIL, egress=["mssql"])

        shown = member.get("/api/profiles/team-a").json
        self.assertEqual(shown["egress"], [{**self.MSSQL_VIEW, "problem": ""}])
        self.assertNotIn("kubernetes.io/metadata.name", str(shown))

        listed = member.get("/api/profiles").json
        self.assertEqual(listed[0]["direct"], ["mssql"])

    def test_a_copy_of_a_members_keeps_none(self):
        member = self.member(profiles=3)
        self.profile("team-a", owner=MEMBER_EMAIL, egress=["mssql"])

        copied = member.post("/api/profiles", json={"name": "team-b", "from": "team-a"})
        self.assertEqual(copied.status_code, 201, copied.json)
        self.assertNotIn("egress", self.stored_spec("team-b"))

    def test_one_the_chart_no_longer_has_is_shown_left_out(self):
        self.profile("team-a", egress=["mssql"])
        self.k8s.merge_patch(f"{PROFILE_PATH}/team-a", {"spec": {"egress": ["mssql", "gone"]}})

        shown = self.admin.get("/api/profiles/team-a").json
        self.assertEqual(
            shown["egress"][1],
            {
                "name": "gone",
                "description": "",
                "names": [],
                "ports": [],
                "problem": "it isn't one of the chart's (profileDefaults.egress.options)",
            },
        )
        self.assertEqual(shown["direct"], ["mssql"])

    def test_a_crd_without_egress_is_said(self):
        self.profile("team-a")
        self.k8s.profile_crd_lacks = {"egress"}

        refused = self.admin.patch("/api/profiles/team-a", json={"egress": ["mssql"]})
        self.assertEqual(refused.status_code, 500)
        self.assertIn("it has no spec.egress", refused.json["error"])

        made = self.admin.post("/api/profiles", json={"name": "team-b", "egress": ["mssql"]})
        self.assertEqual(made.status_code, 500)
        self.assertIn("it has no spec.egress", made.json["error"])


class EgressMaxTests(unittest.TestCase):
    """
    The admin's MAX_EGRESS is the CRD's maxItems on spec.egress, and its
    pattern the chart's rule for an option's name.
    """

    def test_they_agree(self):
        import yaml

        from .helpers import VALUES

        crd = yaml.safe_load(
            (VALUES.parent / "crds" / "profiles.hardcode-app.github.io.yaml").read_text(encoding="utf-8"),
        )
        spec = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"]

        self.assertEqual(spec["egress"]["maxItems"], MAX_EGRESS)
        self.assertEqual(spec["egress"]["items"]["pattern"], manifests.EGRESS_OPTION_NAME.pattern)


if __name__ == "__main__":
    unittest.main()
