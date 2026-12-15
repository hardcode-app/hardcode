#!/usr/bin/env python3
"""
Writes the data the documentation screenshots are rendered from:

    <stage>/app/fixture-data.json      for the desktop app's page
    <stage>/admin/fixture-data.json    for the admin UI

It is built with the real parsers, so the shapes match what the CLI and the
admin API return.
"""

import json
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "cli"), str(ROOT / "admin")]

from hardcode_admin import auth, manifests, shared, totp  # noqa: E402
from hardcode_cli import allowlist, blocked, devices, dockerfile, langs, limits, prune, stack  # noqa: E402

# A few refusals of each kind: repeated URLs, an upload, refused tunnels.
SQUID_LOG = """\
1759900000.123    0 172.31.253.10 TCP_DENIED/403 3942 GET https://api.github.com/repos/someone-else/tool - HIER_NONE/- text/html
1759900001.456    0 172.31.253.10 TCP_DENIED/403 3942 GET https://api.github.com/repos/someone-else/tool - HIER_NONE/- text/html
1759900002.789    0 172.31.253.10 TCP_DENIED/403 3942 GET https://api.github.com/repos/someone-else/tool - HIER_NONE/- text/html
1759900003.000    0 172.31.253.10 TCP_DENIED/403 3942 POST https://api.anthropic.com/v1/telemetry - HIER_NONE/- text/html
1759900004.000    0 172.31.253.10 TCP_DENIED/403 0 CONNECT registry.npmjs.org:443 - HIER_NONE/- -
1759900005.000    0 172.31.253.10 TCP_DENIED/403 0 CONNECT registry.npmjs.org:443 - HIER_NONE/- -
1759900006.000    0 172.31.253.12 TCP_DENIED/403 3942 PUT https://github.com/ourcompany/app.git/git-receive-pack - HIER_NONE/- text/html
1759900007.000    0 172.31.253.10 TCP_DENIED/403 3942 GET https://nas.ourcompany.example/ - HIER_NONE/- text/html internal-address
"""

DNS_LOG = """\
[INFO] 172.31.253.10:41234 BLOCKED A telemetry.example.net.
[INFO] 172.31.253.10:41235 BLOCKED AAAA telemetry.example.net.
[INFO] 172.31.253.12:52001 BLOCKED A updates.some-vendor.com.
"""

DEFAULTS = {
    "image": "ghcr.io/ourcompany/hardcode-vscode:1.4.0",
    "ingressClassName": "nginx",
    "ingressTLSSecret": "wildcard-code-tls",
    # The cluster takes names on your network, as the chart can say.
    "lan": {"enabled": True, "clusterRanges": ["10.244.0.0/16", "10.96.0.0/12"]},
    # It serves forwards, and every profile has the chart's app.
    "forwardHostTemplate": "{forward}-{name}.dev.example.com",
    "forwards": [{"name": "app", "port": 3000}],
    # The chart's own default for the Docker sidecar's clean-up.
    "docker": {"pruneHours": 24},
    # Who may reach a profile, as the ingress controller decides it (Traefik
    # middlewares): the whole team, unless a profile is its owner's alone.
    "access": {
        "default": "developers",
        "options": {
            "developers": {
                "description": "All developers",
                "ingressAnnotations": {
                    "traefik.ingress.kubernetes.io/router.middlewares": "hardcode-developers@kubernetescrd",
                },
            },
            "priya": {
                "description": "Priya only (her forwards: all developers)",
                "ingressAnnotations": {
                    "traefik.ingress.kubernetes.io/router.middlewares": "hardcode-developer-priya@kubernetescrd",
                },
                "forwardIngressAnnotations": {
                    "traefik.ingress.kubernetes.io/router.middlewares": "hardcode-developers@kubernetescrd",
                },
            },
        },
    },
    # Direct paths to services in the cluster: the dev SQL Server, which
    # team-a has, and the analytics database, which nobody has yet.
    "egress": {
        "options": {
            "mssql": {
                "description": "The dev cluster's SQL Server",
                "to": [
                    {
                        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "mssql"}},
                        "podSelector": {"matchLabels": {"app": "mssql"}},
                    },
                ],
                "ports": [{"port": 1433, "protocol": "TCP"}],
                "names": ["mssql.mssql.svc.cluster.local"],
            },
            "analytics": {
                "description": "The analytics PostgreSQL (read replica)",
                "to": [
                    {
                        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "analytics"}},
                        "podSelector": {"matchLabels": {"app": "postgres", "role": "replica"}},
                    },
                ],
                "ports": [{"port": 5432, "protocol": "TCP"}],
                "names": ["replica.analytics.svc.cluster.local"],
            },
        },
    },
    # The chart's shared list: the company's package mirror, which every
    # profile has from the deployment.
    "sharedAllowlist": "artifacts.ourcompany.example    # the company's package mirror\n",
}

# The cluster's shared list, which every profile has too, and what every
# profile inherits with it: the company's code analysis, and the Go docs,
# which the page adds to it.
SHARED_ALLOWLIST = "sonar.ourcompany.example    rw    # code analysis uploads\npkg.go.dev\n"
SHARED_FORWARDS = [{"name": "storybook", "port": 6006}, {"name": "docs", "port": 8080}]
INHERITED = shared.with_shared(DEFAULTS, shared.Shared(allowlist=SHARED_ALLOWLIST, forwards=SHARED_FORWARDS))

TOKEN = "k3Zb7Qp1xJ9vL2mN8rT4wY6aC0eF5gH"
TOTP_SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"

# The people: two admins, a member who asks for entries (read-write ones
# too) and owns team-a, and a newer member whose allowlist is the admins'.
MEMBER = "priya@example.com"
MEMBER_RIGHTS = {"profiles": 2, "allowlist": "ask", "rw": True, "ssh": False, "lan": False}
PEOPLE = [
    {
        "email": "you@example.com",
        "role": "admin",
        "rights": auth.RIGHTS,
        "profiles": 0,
        "totpEnrolled": True,
        "createdAt": "2026-06-01T09:00:00Z",
    },
    {
        "email": "sam@example.com",
        "role": "admin",
        "rights": auth.RIGHTS,
        "profiles": 0,
        "totpEnrolled": True,
        "createdAt": "2026-08-14T13:30:00Z",
    },
    {
        "email": MEMBER,
        "role": "member",
        "rights": MEMBER_RIGHTS,
        "profiles": 1,
        "totpEnrolled": True,
        "createdAt": "2026-09-12T07:55:00Z",
    },
    {
        "email": "lee@example.com",
        "role": "member",
        "rights": {**auth.RIGHTS, "profiles": 1},
        "profiles": 1,
        "totpEnrolled": False,
        "createdAt": "2026-10-07T16:45:00Z",
    },
]


def request(number: int, entry: str, access: str, reason: str, state: str = "pending", by: str = "") -> dict:
    """
    One of the member's requests for team-a, as GET /api/requests answers
    with it: waiting, or decided by *by*.
    """
    return {
        "id": f"r{number}Xk2pQ",
        "profile": "team-a",
        "by": MEMBER,
        "kind": "entry",
        "op": "add",
        "entry": entry,
        "flag": access,
        "access": access,
        "address": "",
        "reason": reason,
        "createdAt": f"2026-10-0{number}T10:15:00+00:00",
        "state": state,
        "decidedBy": by,
        "decidedAt": f"2026-10-0{number}T11:02:00+00:00" if by else "",
        "profileGone": False,
        "notTheirs": False,
    }


REQUESTS = [
    request(8, "pkg.go.dev", "", "the Go module docs"),
    request(7, "github.com/ourcompany/infra", "rw", "we push the deploy scripts there"),
    request(5, "docs.python.org", "", "the standard library's docs", "approved", "you@example.com"),
    request(3, "pastebin.com", "", "", "denied", "sam@example.com"),
]


def chart_lines(text: str, languages: list[str], asked: dict) -> dict:
    """
    What the Requests page shows an admin for a request waiting (*asked*)
    where the deployment defines the profiles: the lines for team-a's
    allowlist (its own, *text*) in the deployment's values, made as the
    admin's chart_lines makes them, without the cluster's shared list,
    which is ignored there.
    """
    inherited = manifests.shared_allowlists(shared.with_shared(DEFAULTS, shared.Shared()))
    after, _ = allowlist.allow(text, asked["entry"], asked["flag"], languages, inherited)
    added, removed = allowlist.line_changes(text, after)

    return {"add": added, "remove": removed, "problem": ""}


def declarative_requests(text: str, languages: list[str]) -> list[dict]:
    """
    The requests where the deployment defines the profiles: those waiting
    with their lines for the deployment (``chart_lines``), and one an admin
    has added to it, done.
    """
    found = []

    for item in REQUESTS:
        if item["state"] == "pending":
            found.append({**item, "chartLines": chart_lines(text, languages, item)})
        elif item["state"] == "approved":
            found.append({**item, "state": "done"})
        else:
            found.append(item)

    return found


# team-a's setup script: the team's own CLI (a made-up one, from a made-up
# company's server), one release, checked against its pinned sha256.
SETUP_SCRIPT = """# ourctl, the team's CLI: one release, checked against its pinned sha256.
ourctl_version=2.4.1
ourctl_sha256=6f2d0c8e1b5a49e3a7c4d9f0b2e8a1c35d7f9e0a4b6c8d2e1f3a5b7c9d0e2f41
folder="$HOME/.local/opt/ourctl-$ourctl_version"

if [ ! -x "$folder/ourctl" ]; then
  mkdir -p "$folder"
  curl -fsSL -o "$folder/ourctl.part" "https://artifacts.ourcompany.example/ourctl/$ourctl_version/ourctl-linux-amd64"
  echo "$ourctl_sha256  $folder/ourctl.part" | sha256sum --check --status
  chmod +x "$folder/ourctl.part"
  mv "$folder/ourctl.part" "$folder/ourctl"
fi

mkdir -p ~/.local/bin
ln -sfn "$folder/ourctl" ~/.local/bin/ourctl
"""


def profile_object(name: str, spec: dict, phase: str, message: str, created: str, dns_ip: str) -> dict:
    """
    A Profile as the API server would return it, status included.
    """
    return {
        "apiVersion": manifests.API_VERSION,
        "kind": "Profile",
        "metadata": {
            "name": name,
            "namespace": "sandbox",
            "uid": f"uid-{name}",
            "generation": 3,
            "creationTimestamp": created,
        },
        "spec": spec,
        "status": {
            "phase": phase,
            "message": message,
            "observedGeneration": 3,
            "dnsClusterIP": dns_ip,
            "proxyURL": f"http://{name}-squid.sandbox.svc.cluster.local:3128",
            "vscodeService": f"{name}-vscode",
            "tokenSecret": f"{name}-vscode-token",
            "lastReconciled": "2026-10-08T09:41:07+00:00",
        },
    }


def summarise(obj: dict) -> dict:
    """
    A profile as the admin's list of profiles shows it.
    """
    spec = manifests.effective_spec(obj, INHERITED)
    entries = allowlist.effective(spec["allowlist"], spec["languages"], manifests.shared_allowlists(INHERITED))
    enabled = [entry for entry in entries if entry.enabled]

    return {
        "name": obj["metadata"]["name"],
        "createdAt": obj["metadata"]["creationTimestamp"],
        "image": spec["image"],
        "suspended": spec["suspended"],
        "phase": obj["status"]["phase"],
        "message": obj["status"]["message"],
        "languages": spec["languages"],
        "entries": len(enabled),
        "rw": sum(1 for entry in enabled if entry.flag == "rw"),
        "ssh": sum(1 for entry in enabled if entry.flag == "ssh"),
        "vscodeHost": spec["vscodeHost"],
        "owner": obj["spec"].get("owner", ""),
        "egress": manifests.chosen_egress(obj["spec"]),
        "direct": spec["egress"],
    }


def egress_option_view(option: manifests.EgressOption) -> dict:
    """
    One of the chart's egress options as the admin API shows it (the
    admin's ``web.egress_option_view``, which needs Flask): never its peers.
    """
    return {"name": option.name, "description": option.description, "names": option.names, "ports": option.ports}


def device_host() -> devices.Host:
    """
    The computer the app's screenshots show: Linux, with /dev/kvm and an
    AMD or Intel GPU's /dev/dri, and nothing else.
    """
    nodes = {"/dev/kvm": stat.S_IFCHR, "/dev/dri": stat.S_IFDIR}

    def stat_of(path: str) -> SimpleNamespace:
        if path not in nodes:
            raise FileNotFoundError(path)
        return SimpleNamespace(st_mode=nodes[path] | 0o660, st_gid=0)

    return devices.Host(platform="linux", stat=stat_of, listdir=lambda path: [])


def enrolment_qr(otpauth: str):
    """
    The enrolment QR code, made in the admin image, where the qrcode package
    is. Without the image, the page shows the secret as text instead.
    """
    program = f"from hardcode_admin.web import qr_data_url; print(qr_data_url({otpauth!r}))"
    command = [
        "docker", "run", "--rm", "--memory", "512m",
        "-e", "PYTHONPATH=",
        "--entrypoint", "python3",
        "hardcode-admin:latest",
        "-c", program,
    ]  # fmt: skip

    try:
        output = subprocess.run(command, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None

    return output.stdout.strip() or None


def main(stage: Path) -> None:
    template = (ROOT / "template" / "allowlist.txt").read_text(encoding="utf-8")

    # The template with a few entries of the profile's own, of each kind,
    # and two provided ones it switches off.
    text = allowlist.add(template, "github.com/ourcompany", "rw")
    text = allowlist.add(text, "ssh.github.com:443", "ssh")
    text = allowlist.add(text, "docs.ourcompany.example")

    # A GitLab on the company's own network, with its address approved.
    text = allowlist.add(text, "gitlab.ourcompany.example:22222", "ssh")
    text, _ = allowlist.add_pin(text, "gitlab.ourcompany.example", "192.168.71.200")
    text = allowlist.switch_off(text, ".pkg.dev")
    text = allowlist.switch_off(text, "repo.yarnpkg.com")

    # In the admin's team-a, one of the cluster's shared entries switched off.
    team_a_text = allowlist.switch_off(text, "sonar.ourcompany.example")

    entries = allowlist.effective(text, langs.LANGS)
    blocked_items = [item.as_dict() for item in blocked.parse(SQUID_LOG, DNS_LOG)]

    # The desktop app: a profile built around Python, TypeScript and Go, with
    # two extensions of its own, and an image built with exactly those. The
    # second one's publisher has no verified domain: app-fixture.js has the
    # VS Code container refuse it.
    chosen = ["python", "node", "go", "build_essentials", "docker", "claude_cli", "codex_cli"]
    app_env = {lang.env_key: "true" if lang.key in chosen else "false" for lang in langs.CATALOGUE}

    app_langs = langs.enabled_in(app_env)
    for lang in app_langs:
        lang["inImage"] = lang["key"] in chosen

    # Two Ubuntu packages of its own, and Dockerfile steps that trust the
    # company's certificate authority, both in the image already.
    packages = ["postgresql-client", "graphviz"]
    steps = (
        "FROM hardcode\n"
        "USER root\n"
        "\n"
        "# Our own certificate authority, so our servers' certificates are trusted.\n"
        "COPY company-ca.crt /usr/local/share/ca-certificates/\n"
        "RUN update-ca-certificates\n"
        "\n"
        "USER dev\n"
    )
    image = {"built": True, "languages": chosen, "packages": packages, "dockerfile": "5d0c1f7a9e42"}
    folder = "/home/you/.config/hardcode/profiles/default/image"
    image_steps = {
        "profile": "default",
        "path": f"{folder}/Dockerfile",
        "folder": folder,
        "exists": True,
        "dockerfile": steps,
        "starter": dockerfile.STARTER,
        "digest": image["dockerfile"],
        "base": (ROOT / "images" / "vscode" / "Dockerfile").read_text(encoding="utf-8"),
        "basePath": "/home/you/.cache/hardcode/stack/0.1.0/images/vscode/Dockerfile",
        "image": image,
        "rebuildNeeded": False,
        "rebuildReasons": [],
    }

    # Its devices: all off, on a computer with KVM and a GPU, whose Docker
    # has no NVIDIA runtime.
    app_devices = devices.states([], device_host(), lambda: devices.Runtimes(("io.containerd.runc.v2", "runc")))

    # Its limits: more memory for the VS Code container than the default,
    # the rest as compose.yaml has them, on a computer with 32 GB, a little
    # of which its Docker doesn't see.
    app_limits = {
        "containers": limits.states({"VSCODE_MEMORY": "12g"}, stack.defaults()),
        "memory": 33485918208,
        "minimum": {"memory": limits.MIN_MEMORY_TEXT, "processes": limits.MIN_PROCESSES},
        "warning": limits.WARNING,
    }

    # Its Docker daemon cleans up unused images and build cache after
    # compose.yaml's default number of hours.
    app_prune = prune.state({}, stack.defaults())

    app_data = {
        "allowlist": allowlist.as_dicts(allowlist.effective(text, chosen)),
        "devices": app_devices,
        "limits": app_limits,
        "prune": app_prune,
        "langs": app_langs,
        "extensions": langs.extension_sources(chosen, ["eamodio.gitlens", "somedev.handy-snippets"]),
        "image": image,
        "packages": packages,
        "imageSteps": image_steps,
        "rebuildReasons": [],
        "rebuildNeeded": False,
        "blocked": blocked_items,
        "lan": [pin.as_dict() for pin in allowlist.pins(text)],
    }
    (stage / "app").mkdir(parents=True, exist_ok=True)
    (stage / "app" / "fixture-data.json").write_text(json.dumps(app_data), encoding="utf-8")

    # The admin: three profiles in different states, one of them in detail.
    # team-a is built around Python, TypeScript and Go, with two extensions of
    # its own, one of which Go brings anyway (it was added while Go was off);
    # team-b has no languages of its own, so it has all of them.
    team_a_languages = ["python", "node", "go", "build_essentials", "docker", "claude_cli", "codex_cli"]
    team_a = profile_object(
        "team-a",
        {
            "allowlist": team_a_text,
            "languages": team_a_languages,
            "extensions": ["eamodio.gitlens", "golang.go"],
            "vscodeHost": "team-a.code.example.com",
            "home": {"size": "50Gi"},
            "owner": MEMBER,
            # Its VS Code its owner's alone, its forwards the team's.
            "access": "priya",
            # A forward of its own, and the shared storybook switched off.
            "forwards": [{"name": "django", "port": 9000}, {"name": "storybook", "enabled": False}],
            # Its tokens from a Secret labelled for it.
            "envFrom": [{"secret": "team-a-dev"}],
            # The dev database, directly.
            "egress": ["mssql"],
            # The team's own CLI, which the Ubuntu archive doesn't have.
            "setup": SETUP_SCRIPT,
        },
        "Ready",
        "",
        "2026-09-12T08:00:00Z",
        "10.96.41.7",
    )
    team_a["status"]["setup"] = {
        "result": "done",
        "message": "done in 6s",
        "startedAt": "2026-10-08T09:38:52Z",
    }
    team_b = profile_object(
        "team-b",
        {"allowlist": template, "image": "ghcr.io/ourcompany/hardcode-vscode:1.3.2"},
        "Pending",
        "waiting for vscode (ContainerCreating)",
        "2026-10-01T15:20:00Z",
        "10.96.88.3",
    )
    research_languages = ["java", "build_essentials"]
    research = profile_object(
        "research",
        {
            "allowlist": template,
            "languages": research_languages,
            "suspended": True,
            "docker": {"enabled": False},
            "owner": "lee@example.com",
        },
        "Suspended",
        "vscode scaled to 0",
        "2026-07-30T11:05:00Z",
        "10.96.12.9",
    )

    # The shapes GET /api/profiles/<name> and GET /api/languages answer with.
    # team-a's VS Code container is part of the way through installing its
    # extensions, one of which it couldn't install.
    effective = manifests.effective_spec(team_a, INHERITED)
    wanted = langs.wanted_extensions(effective["languages"], effective["extensions"])
    detail = {
        **summarise(team_a),
        "languages": [langs.describe(lang, lang.key in effective["languages"]) for lang in langs.CATALOGUE],
        "extensions": langs.extension_sources(effective["languages"], effective["extensions"]),
        "extensionStatus": {
            "state": "installing",
            "installed": 9,
            "total": len(wanted),
            "refused": 0,
            "failed": 1,
            "reasons": {"eamodio.gitlens": "curl: (28) Connection timed out after 10002 milliseconds"},
        },
        "spec": {**team_a["spec"], "effective": effective},
        "status": team_a["status"],
        "allowlist": allowlist.as_dicts(
            allowlist.effective(effective["allowlist"], effective["languages"], manifests.shared_allowlists(INHERITED))
        ),
        "packages": ["postgresql-client"],
        "lan": {
            "enabled": effective["lan"]["enabled"],
            "pins": [{**pin, "resolves": [pin["address"]], "state": "ok"} for pin in effective["lan"]["pins"]],
        },
        "access": {
            "token": TOKEN,
            "url": f"https://team-a.code.example.com/?tkn={TOKEN}",
            "portForward": "kubectl -n sandbox port-forward svc/team-a-vscode 8000:8000",
            "host": "team-a.code.example.com",
            "hostTaken": "",
            "accessProblem": "",
        },
        "accessOption": {
            "name": "priya",
            "description": DEFAULTS["access"]["options"]["priya"]["description"],
            "own": "priya",
            "problem": "",
        },
        "egress": [
            {**egress_option_view(option), "problem": ""}
            for option in manifests.effective_egress(team_a["spec"], INHERITED)[0]
        ],
        "forwards": [
            {
                **forward,
                "url": f"https://{forward['host']}/" if forward["host"] else "",
                "portForward": f"kubectl -n sandbox port-forward pod/team-a-vscode-0 {forward['port']}:{forward['port']}",
            }
            for forward in manifests.forward_states(effective["forwards"], {})
        ],
        "requests": [item for item in REQUESTS if item["state"] == "pending"],
        "builtInResources": manifests.built_in_resources(DEFAULTS),
        "prune": {
            "hours": effective["docker"]["pruneHours"],
            "default": manifests.prune_hours({}, DEFAULTS),
            "words": prune.words(effective["docker"]["pruneHours"]),
        },
    }
    catalogue = [
        {key: value for key, value in langs.describe(lang, False).items() if key != "enabled"}
        for lang in langs.CATALOGUE
    ]

    otpauth = totp.otpauth_url(TOTP_SECRET, "you@example.com")
    qr = enrolment_qr(otpauth)

    admin_data = {
        "profiles": [summarise(obj) for obj in (team_a, team_b, research)],
        "profile": detail,
        "catalogue": catalogue,
        "blocked": blocked_items,
        "template": template,
        "users": PEOPLE,
        "requests": REQUESTS,
        "declarativeRequests": declarative_requests(team_a_text, team_a_languages),
        "accessOptions": [
            {"name": name, "description": option["description"]}
            for name, option in DEFAULTS["access"]["options"].items()
        ],
        "accessDefault": DEFAULTS["access"]["default"],
        "egressOptions": [egress_option_view(option) for option in manifests.egress_options(DEFAULTS).values()],
        "member": {"email": MEMBER, "rights": MEMBER_RIGHTS},
        "otpauth": otpauth,
        "secret": TOTP_SECRET,
        "qr": qr,
        "forwardHostTemplate": DEFAULTS["forwardHostTemplate"],
        "shared": {
            "allowlist": allowlist.as_dicts(allowlist.shared_entries(allowlist.SharedList(SHARED_ALLOWLIST))),
            "forwards": SHARED_FORWARDS,
            "chartAllowlist": allowlist.as_dicts(allowlist.shared_entries(manifests.shared_allowlists(DEFAULTS)[0])),
            "chartForwards": DEFAULTS["forwards"],
            "chartProblems": manifests.chart_allowlist_problems(DEFAULTS),
            "problem": "",
            "declarative": False,
            "ignored": False,
        },
        # What adding the Go docs to every profile answers with.
        "sharedEntryAdded": {
            "changed": True,
            "message": "allowed pkg.go.dev on every profile",
            "restarts": ["squid", "coredns"],
            "due": 0,
        },
        # What adding docs to every profile answers with, where it is served.
        "sharedForwardAdded": {
            "changed": True,
            "message": "added shared forward docs on port 8080",
            "profiles": {
                "team-a": "https://docs-team-a.dev.example.com/",
                "team-b": "https://docs-team-b.dev.example.com/",
                "research": "https://docs-research.dev.example.com/",
            },
        },
    }
    (stage / "admin").mkdir(parents=True, exist_ok=True)
    (stage / "admin" / "fixture-data.json").write_text(json.dumps(admin_data), encoding="utf-8")

    print(
        f"fixture data: {len(entries)} allowlist entries, {len(blocked_items)} blocked targets, "
        f"QR {'yes' if qr else 'no'}"
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
