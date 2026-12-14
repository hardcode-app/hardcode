"""
Tests for the Docker daemon's clean-up of unused images and build cache
(hardcode_cli.prune): how the hours are read, the script the daemon starts
with (run for real, against stand-ins), compose.yaml's copy of it, the
operation that changes the setting, and the command.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from hardcode_cli import applier, envfile, profiles, prune
from hardcode_cli.ops import Ops
from hardcode_cli.prune import PruneError

from .helpers import REPO, FakeRunner, HomeTestCase, fake_host
from .test_cli import CliTestCase


def compose_service(name: str) -> str:
    """
    One service's lines of the checkout's compose.yaml.
    """
    text = (REPO / "compose.yaml").read_text(encoding="utf-8")
    return text.split(f"\n  {name}:\n", 1)[1].split("\n\n", 1)[0]


class HoursTests(unittest.TestCase):
    """
    How the hours are read and said.
    """

    def test_a_whole_number_of_hours_up_to_a_year(self):
        # Pairs, not a dict: 24 and 24.0, 1 and True, are one key to Python.
        cases = [
            (24, 24),
            (24.0, 24),
            ("24", 24),
            (" 6 ", 6),
            (0, 0),
            ("0", 0),
            (prune.MAX_HOURS, prune.MAX_HOURS),
            (prune.MAX_HOURS + 1, None),
            (-1, None),
            ("-1", None),
            (1.5, None),
            ("1.5", None),
            ("", None),
            (None, None),
            (True, None),
            ("off", None),
            ([24], None),
        ]

        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(prune.hours_value(value), expected)

    def test_asked_for_off_or_a_number(self):
        self.assertEqual(prune.check_hours("off"), prune.OFF)
        self.assertEqual(prune.check_hours(" OFF "), prune.OFF)
        self.assertEqual(prune.check_hours("0"), prune.OFF)
        self.assertEqual(prune.check_hours("48"), 48)

        for asked in ("never", "-5", "1.5", "8761", "", "24h"):
            with self.subTest(asked=asked):
                with self.assertRaises(PruneError) as caught:
                    prune.check_hours(asked)
                self.assertIn(f"from 1 to {prune.MAX_HOURS}, or off", str(caught.exception))

    def test_the_same_words_everywhere(self):
        self.assertEqual(prune.words(24), "Clean up unused Docker images and build cache after 24 hours")
        self.assertEqual(prune.words(1), "Clean up unused Docker images and build cache after 1 hour")
        self.assertEqual(prune.words(0), "Unused Docker images and build cache are kept")

    def test_the_setting_as_the_daemon_takes_it(self):
        defaults = {prune.ENV_KEY: "24"}

        # The .env's value, and what the daemon makes of it: unset and
        # empty are compose.yaml's default (its ${NAME:-default}), and
        # what isn't a number, written by hand, is off.
        cases = [
            ({}, 24),
            ({prune.ENV_KEY: ""}, 24),
            ({prune.ENV_KEY: "6"}, 6),
            ({prune.ENV_KEY: "0"}, 0),
            ({prune.ENV_KEY: "daily"}, 0),
        ]

        for env, hours in cases:
            with self.subTest(env=env):
                found = prune.state(env, defaults)
                self.assertEqual(
                    found,
                    {"hours": hours, "default": 24, "max": prune.MAX_HOURS, "words": prune.words(hours)},
                )


class ComposeTests(unittest.TestCase):
    """
    compose.yaml starts the Docker daemon with the script, the profile's
    hours, and tini reaping what its containers leave.
    """

    def test_compose_yaml_runs_the_same_script(self):
        service = compose_service("docker")

        # The entrypoint's lines, up to the service's next key, each $
        # written $$ for Compose: the script is a block, then its $0 and
        # the hours.
        entrypoint = service.split("\n    entrypoint:\n", 1)[1]
        lines = re.split(r"\n    (?=\S)", entrypoint, maxsplit=1)[0].splitlines()
        self.assertEqual(lines[:3], ["      - sh", "      - -c", "      - |"])

        block = []
        for line in lines[3:]:
            if line.startswith("      - "):
                break
            block.append(line.removeprefix("        "))

        script = "\n".join(block).strip("\n") + "\n"
        self.assertEqual(script.replace("$$", "$"), prune.SCRIPT, "the Kubernetes sidecar's script, as it is")
        self.assertNotIn("$", script.replace("$$", ""), "every $ escaped, or Compose would read it")

        rest = lines[3 + len(block) :]
        self.assertEqual(rest, ["      - docker-prune", f"      - ${{{prune.ENV_KEY}:-24}}"])

    def test_tini_is_a_subreaper(self):
        self.assertIn('\n      TINI_SUBREAPER: "1"\n', compose_service("docker"))

    def test_the_templates_env_says_what_it_removes_and_how_to_switch_it_off(self):
        text = (REPO / "template" / ".env").read_text(encoding="utf-8")
        section = text.split("# --- Docker daemon", 1)[1].split("# --- Devices", 1)[0]

        self.assertIn(f"#{prune.ENV_KEY}=24\n", section)
        self.assertIn("Never containers, volumes or networks", section)
        self.assertIn("0: never", section)
        self.assertIn("hardcode docker prune", section)


@unittest.skipUnless(shutil.which("sh") and os.name != "nt", "needs a POSIX shell")
class ScriptTests(unittest.TestCase):
    """
    The daemon's wrapper, run for real, with stand-ins for sleep, docker
    and the image's entrypoint on PATH.
    """

    # The loop's hour: over at once, and the third one fails, which ends
    # the loop.
    SLEEP = """#!/bin/sh
count=$(cat "$STUBS/sleeps" 2>/dev/null || echo 0)
count=$((count + 1))
echo "$count" > "$STUBS/sleeps"
[ "$count" -lt 3 ]
"""

    # Says how it was called; its first clean-up fails, as when the daemon
    # isn't up yet, and the rest say what docker does.
    DOCKER = """#!/bin/sh
echo "${DOCKER_HOST:-unset} $*" >> "$STUBS/docker-calls"
if [ ! -e "$STUBS/failed-once" ]; then
  touch "$STUBS/failed-once"
  echo "Cannot connect to the Docker daemon"
  exit 1
fi
if [ "$1" = image ]; then
  printf 'Deleted Images:\\nuntagged: alpine:3\\n\\nTotal reclaimed space: 1.5GB\\n'
else
  printf 'ID\\tRECLAIMABLE\\tSIZE\\nab12\\ttrue\\t12MB\\nTotal:\\t12MB\\n'
fi
"""

    ENTRYPOINT = """#!/bin/sh
echo "entrypoint with $# arguments"
"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.stubs = Path(self.tmp.name)

        for name, script in (
            ("sleep", self.SLEEP),
            ("docker", self.DOCKER),
            ("dockerd-entrypoint.sh", self.ENTRYPOINT),
        ):
            stub = self.stubs / name
            stub.write_text(script, encoding="utf-8")
            stub.chmod(0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, hours: str) -> subprocess.CompletedProcess:
        """
        The script with *hours*, as the daemon's container starts it. Its
        output is read to the end, which the loop holds open: this returns
        once the loop is over too.
        """
        environment = {key: value for key, value in os.environ.items() if key != "DOCKER_HOST"}
        environment.update({"PATH": f"{self.stubs}{os.pathsep}{os.environ['PATH']}", "STUBS": str(self.stubs)})

        return subprocess.run(
            ["sh", "-c", prune.SCRIPT, "docker-prune", hours],
            capture_output=True,
            text=True,
            env=environment,
            timeout=30,
        )

    def calls(self) -> list[str]:
        """
        How docker was called, a line each.
        """
        path = self.stubs / "docker-calls"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def test_every_hour_images_then_build_cache_through_the_daemons_socket(self):
        result = self.run_script("24")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("entrypoint with 0 arguments", result.stdout, "the image's entrypoint takes the shell's place")

        socket = "unix:///run/user/1000/docker.sock"
        images = f"{socket} image prune --all --force --filter until=24h"
        cache = f"{socket} builder prune --all --force --filter until=24h"
        self.assertEqual(self.calls(), [images, cache, images, cache], "twice in two hours, and nothing else")

        self.assertIn(
            "[prune] images: failed: Cannot connect to the Docker daemon", result.stderr, "a failure is logged"
        )
        self.assertIn("[prune] build cache unused for 24 hours removed: Total: 12MB", result.stdout)
        self.assertIn("[prune] images unused for 24 hours removed: Total reclaimed space: 1.5GB", result.stdout)

    def test_off_the_entrypoint_alone(self):
        for hours in ("0", "daily", ""):
            with self.subTest(hours=hours):
                result = self.run_script(hours)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("entrypoint with 0 arguments", result.stdout)
                self.assertEqual(self.calls(), [], "no clean-up")
                self.assertFalse((self.stubs / "sleeps").exists(), "and no loop")

        self.assertIn("[prune] off: 'daily' isn't a whole number of hours", self.run_script("daily").stderr)


class OpsTests(HomeTestCase):
    """
    The operation that changes the setting, with ``docker compose`` faked.
    """

    def ops(self, running=False):
        """
        Operations on the profile "default" (created when missing); the
        start of an applier is only noted in ``self.appliers``.
        """
        if not profiles.exists(self.root, "default"):
            profiles.create(self.root, "default", languages=[])

        self.runner = FakeRunner(running=running)
        self.appliers = []
        return Ops(
            self.root,
            profiles.get(self.root, "default"),
            runner=self.runner,
            docker="docker",
            sleep=lambda _: None,
            host=fake_host(),
            start_applier=lambda root, profile: self.appliers.append(profile.name),
            clock=lambda: 1000.0,
        )

    def stored(self, ops):
        """
        The setting in the profile's .env, None when it has the default.
        """
        return envfile.read(ops.profile.env_file).get(prune.ENV_KEY)

    def test_by_default_after_24_hours(self):
        ops = self.ops()

        self.assertEqual(ops.prune(), {"hours": 24, "default": 24, "max": prune.MAX_HOURS, "words": prune.words(24)})
        self.assertEqual(ops.state()["prune"]["hours"], 24)

    def test_a_stopped_profile_takes_it_at_its_next_start(self):
        ops = self.ops()

        result = ops.set_prune("12")

        self.assertEqual(result.message, "Clean up unused Docker images and build cache after 12 hours")
        self.assertEqual((result.changed, result.applied, result.restarts), (True, False, []))
        self.assertEqual(self.stored(ops), "12")
        self.assertEqual(self.appliers, [])

    def test_a_running_daemon_is_recreated_a_few_seconds_later(self):
        ops = self.ops(running=True)

        result = ops.set_prune("off")

        self.assertEqual(result.message, "Unused Docker images and build cache are kept")
        self.assertEqual((result.applied, result.restarts, result.due), (True, ["docker"], 1005.0))
        self.assertEqual(self.stored(ops), "0")

        ops.apply_waiting(now=True)
        self.assertEqual(
            [command.split(" up ", 1)[1] for command in self.runner.commands(" up ")],
            ["-d --no-deps docker"],
            "the Docker daemon alone",
        )

    def test_the_default_is_unset(self):
        ops = self.ops()
        ops.set_prune("6")

        ops.set_prune("24")

        self.assertIsNone(self.stored(ops), "a profile stores only what differs")

    def test_what_is_so_already_changes_nothing(self):
        ops = self.ops(running=True)

        result = ops.set_prune("24")

        self.assertEqual(
            (result.changed, result.message),
            (False, "Clean up unused Docker images and build cache after 24 hours already"),
        )
        self.assertEqual(self.appliers, [])

    def test_while_the_daemon_is_off_it_takes_it_when_switched_on(self):
        ops = self.ops(running=True)
        ops.set_docker(False)
        ops.apply_waiting(now=True)
        self.appliers.clear()

        result = ops.set_prune("off")

        self.assertEqual(
            result.message,
            "Unused Docker images and build cache are kept (the Docker daemon is off: it does when switched on)",
        )
        self.assertEqual((result.applied, result.restarts, self.appliers), (None, [], []))
        self.assertEqual(self.stored(ops), "0")

    def test_hours_that_arent_any_write_nothing(self):
        ops = self.ops()

        with self.assertRaises(PruneError):
            ops.set_prune("9000")

        self.assertIsNone(self.stored(ops))

    def test_a_change_the_daemon_cannot_take_is_undone(self):
        ops = self.ops(running=True)
        ops.set_prune("6")
        ops.apply_waiting(now=True)

        self.runner.fail_on.add("up -d --no-deps docker")
        ops.set_prune("off")
        made = ops.apply_waiting(now=True)

        self.assertEqual(made.undone, ["Unused Docker images and build cache are kept"])
        self.assertEqual(self.stored(ops), "6", "what it was before")
        self.assertIn("couldn't make the changes, so they were undone", applier.log(ops.profile))


class CliTests(CliTestCase):
    """
    ``hardcode docker prune``, end to end with docker compose faked.
    """

    def stored(self):
        """
        The setting in the default profile's .env.
        """
        return envfile.read(profiles.get(self.root, "default").env_file).get(prune.ENV_KEY)

    def test_without_hours_it_says_the_setting(self):
        code, out, _ = self.run_cli("docker", "prune")

        self.assertEqual(code, 0)
        self.assertEqual(
            out,
            "Clean up unused Docker images and build cache after 24 hours (the default)\n"
            f"hardcode docker prune HOURS (1 to {prune.MAX_HOURS}) or off changes it",
        )

    def test_as_json(self):
        self.run_cli("docker", "off")

        code, out, _ = self.run_cli("--json", "docker", "prune")

        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(out),
            {"hours": 24, "default": 24, "max": prune.MAX_HOURS, "words": prune.words(24), "docker": False},
        )

    def test_hours_write_the_env(self):
        code, out, _ = self.run_cli("docker", "prune", "48")

        self.assertEqual(code, 0)
        self.assertEqual(
            out,
            "Clean up unused Docker images and build cache after 48 hours "
            "(profile 'default' isn't running; applies when it starts)",
        )
        self.assertEqual(self.stored(), "48")

        _, out, _ = self.run_cli("docker", "prune")
        self.assertTrue(out.startswith("Clean up unused Docker images and build cache after 48 hours\n"), out)

    def test_off_on_a_running_profile_restarts_the_daemon(self):
        code, out, _ = self.run_cli("--json", "docker", "prune", "off", running=True)
        result = json.loads(out)["results"][0]

        self.assertEqual(code, 0)
        self.assertEqual((result["applied"], result["restarts"]), (True, ["docker"]))
        self.assertEqual(self.stored(), "0")

    def test_hours_that_arent_any_are_refused(self):
        code, _, err = self.run_cli("docker", "prune", "soon")

        self.assertEqual(code, 1)
        self.assertIn(f"'soon' isn't a whole number of hours from 1 to {prune.MAX_HOURS}, or off (0)", err)
        self.assertIsNone(self.stored())

    def test_on_and_off_take_nothing_more(self):
        code, _, err = self.run_cli("docker", "off", "24")

        self.assertEqual(code, 1)
        self.assertIn("docker off takes nothing more", err)

    def test_every_profile_at_once(self):
        self.run_cli("profile", "add", "other", "--lang", "")

        code, out, _ = self.run_cli("--all", "docker", "prune", "off")

        self.assertEqual(code, 0)
        self.assertIn("[default] Unused Docker images and build cache are kept", out)
        self.assertIn("[other] Unused Docker images and build cache are kept", out)

    def test_show_says_it(self):
        self.assertIn(
            "cleanup:   Clean up unused Docker images and build cache after 24 hours", self.run_cli("show")[1]
        )

        self.run_cli("docker", "prune", "off")
        found = json.loads(self.run_cli("--json", "show")[1])["prune"]
        self.assertEqual((found["hours"], found["default"]), (0, 24))


if __name__ == "__main__":
    unittest.main()
