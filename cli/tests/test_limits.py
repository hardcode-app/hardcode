"""
Tests for a profile's memory and process limits (hardcode_cli.limits): how
a limit is read and checked, the operation that changes one, and the
commands.
"""

import json
import re
import unittest

from hardcode_cli import applier, envfile, limits, profiles
from hardcode_cli.limits import LimitError
from hardcode_cli.ops import Ops

from .helpers import REPO, FakeRunner, HomeTestCase, fake_host
from .test_cli import CliTestCase

GIB = 1024**3


def never_asked(container: limits.Container) -> bool:
    """
    A question that must not be asked.
    """
    raise AssertionError(f"asked about the {container.name}")


class LimitTests(unittest.TestCase):
    """
    The containers, and how a limit is read and checked.
    """

    def test_two_containers_with_two_settings_each(self):
        self.assertEqual(limits.KEYS, ("vscode", "docker"))
        self.assertEqual(limits.ENV_KEYS, ("VSCODE_MEMORY", "VSCODE_PIDS", "DOCKER_MEMORY", "DOCKER_PIDS"))
        self.assertEqual(limits.check_container(" Docker ").memory_key, "DOCKER_MEMORY")

        with self.assertRaisesRegex(LimitError, "'squid' has no limits of its own: vscode or docker"):
            limits.check_container("squid")

    def test_compose_yaml_gives_each_container_its_settings(self):
        text = (REPO / "compose.yaml").read_text(encoding="utf-8")

        for container in limits.CONTAINERS:
            block = text.split(f"\n  {container.key}:\n", 1)[1].split("\n  # ", 1)[0]
            memory = re.escape(container.memory_key)

            self.assertRegex(block, rf"\n    mem_limit: \$\{{{memory}:-\w+\}}\n", container.key)
            self.assertRegex(block, rf"\n    memswap_limit: \$\{{{memory}:-\w+\}}\n", "no swap on top")
            self.assertRegex(block, rf"\n    pids_limit: \$\{{{re.escape(container.processes_key)}:-\d+\}}\n")

    def test_the_templates_env_says_how_to_switch_a_memory_limit_off(self):
        text = (REPO / "template" / ".env").read_text(encoding="utf-8")
        section = text.split("# --- Limits", 1)[1].split("# --- Network", 1)[0]

        self.assertIn('"0" is no memory limit', section)
        self.assertIn("hardcode limit", section)

    def test_sizes_are_read_as_docker_reads_them(self):
        self.assertEqual(limits.memory_bytes("8g"), 8 * GIB)
        self.assertEqual(limits.memory_bytes("8G"), 8 * GIB)
        self.assertEqual(limits.memory_bytes("8GiB"), 8 * GIB)
        self.assertEqual(limits.memory_bytes("1536m"), 1536 * 1024**2)
        self.assertEqual(limits.memory_bytes("1.5g"), 1536 * 1024**2)
        self.assertEqual(limits.memory_bytes("512"), 512, "no unit: bytes")
        self.assertEqual(limits.memory_bytes("0"), 0)
        self.assertIsNone(limits.memory_bytes("lots"))
        self.assertIsNone(limits.memory_bytes("-1"))

        self.assertTrue(limits.unlimited("0"))
        self.assertTrue(limits.unlimited("0g"))
        self.assertFalse(limits.unlimited("8g"))
        self.assertFalse(limits.unlimited(""))

    def test_a_memory_limit_is_a_size_or_none(self):
        self.assertEqual(limits.check_memory("16g"), "16g")
        self.assertEqual(limits.check_memory(" 16GiB "), "16g")
        self.assertEqual(limits.check_memory("1536m"), "1536m")
        self.assertEqual(limits.check_memory("1.5g"), "1536m")
        self.assertEqual(limits.check_memory("2048M"), "2g")
        self.assertEqual(limits.check_memory("512m"), "512m", "the smallest")
        self.assertEqual(limits.check_memory("None"), limits.NO_LIMIT)

        for asked, why in (
            ("lots", "is not a memory size"),
            ("-1", "is not a memory size"),
            ("511m", "too little memory"),
            ("8m", "too little memory"),
            ("8192", "too little memory"),
            ("0", "too little memory"),
            ("1000.5m", "isn't a whole number of megabytes"),
        ):
            with self.assertRaisesRegex(LimitError, why):
                limits.check_memory(asked)

        with self.assertRaisesRegex(LimitError, "or none, for no limit"):
            limits.check_memory("0")

    def test_a_process_limit_is_a_number_and_always_there(self):
        self.assertEqual(limits.check_processes("512"), "512")
        self.assertEqual(limits.check_processes(" 08192 "), "8192")
        self.assertEqual(limits.check_processes("4194304"), "4194304")

        for asked in ("511", "0", "4194305", "-1", "none", "lots", "1e4"):
            with self.assertRaisesRegex(LimitError, "a container always has a process limit"):
                limits.check_processes(asked)

    def test_the_same_limit_said_two_ways(self):
        self.assertTrue(limits.same_memory("8g", "8192m"))
        self.assertTrue(limits.same_memory("0", "0g"))
        self.assertFalse(limits.same_memory("8g", "4g"))
        self.assertTrue(limits.same_processes("4096", "04096"))
        self.assertFalse(limits.same_processes("4096", "2048"))

    def test_each_containers_state(self):
        defaults = {"VSCODE_MEMORY": "8g", "VSCODE_PIDS": "4096", "DOCKER_MEMORY": "4g", "DOCKER_PIDS": "2048"}

        rows = limits.states({"VSCODE_MEMORY": "16g", "DOCKER_MEMORY": "0"}, defaults)

        self.assertEqual(
            rows[0],
            {
                "key": "vscode",
                "name": "VS Code container",
                "memory": "16g",
                "memoryBytes": 16 * GIB,
                "unlimited": False,
                "processes": "4096",
                "memoryDefault": "8g",
                "processesDefault": "4096",
            },
        )
        self.assertEqual((rows[1]["memory"], rows[1]["memoryBytes"], rows[1]["unlimited"]), ("none", None, True))
        self.assertEqual(rows[1]["processes"], "2048", "compose.yaml's default")

    def test_sizes_in_words(self):
        self.assertEqual(limits.size_text(16 * GIB), "16g")
        self.assertEqual(limits.size_text(1536 * 1024**2), "1536m")
        self.assertEqual(limits.gib_text(65649123328), "61.1 GiB")
        self.assertEqual(limits.memory_words("8g"), "8g of memory")
        self.assertEqual(limits.memory_words("0"), "no memory limit")


class OpsTests(HomeTestCase):
    """
    The operation that changes a container's limits, with ``docker compose``
    faked.
    """

    def ops(self, running=False, name="default"):
        """
        Operations on profile *name* (created when missing); the start of an
        applier is only noted in ``self.appliers``.
        """
        if not profiles.exists(self.root, name):
            profiles.create(self.root, name, languages=[])

        self.runner = FakeRunner(running=running)
        self.appliers = []
        return Ops(
            self.root,
            profiles.get(self.root, name),
            runner=self.runner,
            docker="docker",
            sleep=lambda _: None,
            host=fake_host(),
            start_applier=lambda root, profile: self.appliers.append(profile.name),
            clock=lambda: 1000.0,
        )

    def stored(self, ops):
        """
        The limits the profile's .env sets: only what differs from compose.yaml's.
        """
        env = envfile.read(ops.profile.env_file)
        return {key: env[key] for key in limits.ENV_KEYS if key in env}

    def test_a_stopped_profile_takes_them_at_its_next_start(self):
        ops = self.ops()

        result = ops.set_limits("vscode", "16g", "8192", never_asked)

        self.assertEqual(result.message, "VS Code container: 16g of memory, 8192 processes")
        self.assertEqual((result.changed, result.applied, result.restarts), (True, False, []))
        self.assertEqual(self.stored(ops), {"VSCODE_MEMORY": "16g", "VSCODE_PIDS": "8192"})
        self.assertEqual(self.appliers, [])

    def test_a_running_container_is_recreated_a_few_seconds_later(self):
        ops = self.ops(running=True)

        result = ops.set_limits("vscode", "16g", None, never_asked)

        self.assertEqual((result.applied, result.restarts, result.due), (True, ["vscode"], 1005.0))
        self.assertEqual(self.appliers, ["default"])
        self.assertEqual(self.runner.commands(" up -d"), [], "not yet")

        ops.apply_waiting(now=True)
        self.assertEqual(
            [command.split(" up ", 1)[1] for command in self.runner.commands(" up ")],
            ["-d --no-deps vscode"],
            "the VS Code container alone",
        )

    def test_the_docker_daemons_recreate_it_alone(self):
        ops = self.ops(running=True)

        result = ops.set_limits("docker", None, "4096", never_asked)

        self.assertEqual((result.message, result.restarts), ("Docker daemon: 4g of memory, 4096 processes", ["docker"]))
        ops.apply_waiting(now=True)
        self.assertEqual(
            [command.split(" up ", 1)[1] for command in self.runner.commands(" up ")],
            ["-d --no-deps docker"],
        )

    def test_the_docker_daemons_while_it_is_off(self):
        ops = self.ops(running=True)
        ops.set_docker(False)
        ops.apply_waiting(now=True)
        self.appliers.clear()

        result = ops.set_limits("docker", "8g", None, never_asked)

        self.assertEqual(
            result.message,
            "Docker daemon: 8g of memory, 2048 processes (the Docker daemon is off: it has them when switched on)",
        )
        self.assertEqual((result.applied, result.restarts, self.appliers), (None, [], []))
        self.assertEqual(self.stored(ops), {"DOCKER_MEMORY": "8g"})

    def test_the_default_is_unset(self):
        ops = self.ops()
        ops.set_limits("vscode", "16g", "8192", never_asked)

        result = ops.set_limits("vscode", "8192m", "4096", never_asked)

        self.assertTrue(result.changed)
        self.assertEqual(self.stored(ops), {}, "8192m is compose.yaml's 8g: the profile stores only what differs")

    def test_what_is_so_already_changes_nothing(self):
        ops = self.ops(running=True)

        result = ops.set_limits("vscode", "8g", "4096", never_asked)

        self.assertEqual(
            (result.message, result.changed, result.restarts),
            ("the VS Code container has 8g of memory, 4096 processes already", False, []),
        )
        self.assertFalse(ops.profile.changes_file.exists(), "nothing waits")

    def test_nothing_to_change_is_refused(self):
        with self.assertRaisesRegex(LimitError, "say which limit to change: hardcode limit docker --memory SIZE"):
            self.ops().set_limits("docker", None, None, never_asked)

    def test_a_limit_that_isnt_one_writes_nothing(self):
        ops = self.ops()
        ops.set_limits("vscode", "16g", None, never_asked)

        with self.assertRaisesRegex(LimitError, "too little memory"):
            ops.set_limits("vscode", "8m", "8192", never_asked)

        self.assertEqual(self.stored(ops), {"VSCODE_MEMORY": "16g"}, "nothing of it, the process limit included")

    def test_no_memory_limit_asks_first(self):
        ops = self.ops(running=True)
        asked = []

        result = ops.set_limits("docker", "none", None, lambda container: asked.append(container.key) or True)

        self.assertEqual(asked, ["docker"])
        self.assertEqual(
            (result.message, result.restarts), ("Docker daemon: no memory limit, 2048 processes", ["docker"])
        )
        self.assertEqual(self.stored(ops), {"DOCKER_MEMORY": "0"}, "what compose.yaml takes as no limit")
        self.assertEqual([row["unlimited"] for row in ops.limits()["containers"]], [False, True])

        # Already so, or a limit back: nothing is asked.
        self.assertFalse(ops.set_limits("docker", "none", None, never_asked).changed)
        ops.set_limits("docker", "6g", None, never_asked)
        self.assertEqual(self.stored(ops), {"DOCKER_MEMORY": "6g"})
        self.assertEqual([row["unlimited"] for row in ops.limits()["containers"]], [False, False])

    def test_a_no_keeps_the_limit(self):
        ops = self.ops()

        result = ops.set_limits("vscode", "none", "8192", lambda _: False)

        self.assertEqual((result.message, result.changed), ("the VS Code container keeps its memory limit", False))
        self.assertEqual(self.stored(ops), {}, "the process limit given with it isn't written either")

    def test_a_change_the_container_cannot_take_is_undone(self):
        ops = self.ops(running=True)
        ops.set_limits("vscode", "12g", None, never_asked)
        ops.apply_waiting(now=True)

        self.runner.fail_on.add("up -d --no-deps vscode")
        ops.set_limits("vscode", "16g", "8192", never_asked)
        made = ops.apply_waiting(now=True)

        self.assertEqual(made.undone, ["VS Code container: 16g of memory, 8192 processes"])
        self.assertEqual(self.stored(ops), {"VSCODE_MEMORY": "12g"}, "what it was before: the process limit unset")
        self.assertIn("couldn't make the changes, so they were undone", applier.log(ops.profile))

    def test_the_limits_and_this_computers_memory(self):
        ops = self.ops()
        ops.set_limits("docker", "none", None, lambda _: True)

        found = ops.limits()

        self.assertEqual([row["key"] for row in found["containers"]], ["vscode", "docker"])
        self.assertEqual(found["containers"][1]["memory"], "none")
        self.assertEqual(found["memory"], 16 * GIB)
        self.assertEqual(found["minimum"], {"memory": "512m", "processes": 512})
        self.assertEqual(found["warning"], limits.WARNING)
        self.assertTrue(self.runner.commands("info --format {{json .MemTotal}}"))

    def test_this_computers_memory_when_docker_cant_say(self):
        ops = self.ops()

        self.runner.runtimes = None
        self.assertIsNone(ops.memory_total(), "no daemon")

        self.runner.runtimes = {}
        for answer in ("not a number", -1, True, 0):
            self.runner.memory = answer
            self.assertIsNone(ops.memory_total(), answer)

    def test_a_copy_keeps_its_sources_limits_but_not_no_memory_limit(self):
        ops = self.ops()
        ops.set_limits("vscode", "none", "8192", lambda _: True)
        ops.set_limits("docker", "6g", None, never_asked)

        profiles.create(self.root, "copy", source="default")
        copy = profiles.get(self.root, "copy")

        self.assertEqual(
            {key: value for key, value in envfile.read(copy.env_file).items() if key in limits.ENV_KEYS},
            {"VSCODE_PIDS": "8192", "DOCKER_MEMORY": "6g"},
            "no memory limit weakens the sandbox: one profile's choice isn't another's",
        )


class CliTests(CliTestCase):
    """
    ``hardcode limits`` and ``hardcode limit``, end to end with docker
    compose faked.
    """

    QUESTION = "Take the Docker daemon's memory limit away for profile 'default'? [y/N] "

    def stored(self):
        """
        The limits the default profile's .env sets.
        """
        env = envfile.read(profiles.get(self.root, "default").env_file)
        return {key: env[key] for key in limits.ENV_KEYS if key in env}

    def test_limits_lists_both_containers_and_this_computers_memory(self):
        code, out, _ = self.run_cli("limits")

        self.assertEqual(code, 0)
        self.assertEqual(
            out,
            "        memory            processes\n"
            "vscode  8g (default)      4096 (default)\n"
            "docker  4g (default)      2048 (default)\n"
            "\n"
            "this computer's Docker has 16.0 GiB of memory",
        )

    def test_limits_says_which_have_no_memory_limit_and_how_to_put_one_back(self):
        self.run_cli("limit", "docker", "--memory", "none", "--processes", "1024", "--yes")
        self.run_cli("docker", "off")

        _, out, _ = self.run_cli("limits")

        self.assertIn("docker  no limit          1024   (off: it has them when switched on)\n", out)
        self.assertIn(
            "no memory limit on the Docker daemon, which weakens the sandbox (hardcode -p default limit docker "
            "--memory 4g puts one back)",
            out,
        )

    def test_limits_marks_a_default_written_another_way(self):
        envfile.set_value(profiles.get(self.root, "default").env_file, "VSCODE_MEMORY", "8192m")

        _, out, _ = self.run_cli("limits")

        self.assertIn("vscode  8192m (default)   4096 (default)\n", out)

    def test_limits_as_json(self):
        code, out, _ = self.run_cli("--json", "limits")
        found = json.loads(out)

        self.assertEqual(code, 0)
        self.assertEqual(sorted(found), ["containers", "memory", "minimum", "warning"])
        self.assertEqual(found["memory"], 16 * GIB)
        self.assertEqual(
            sorted(found["containers"][0]),
            ["key", "memory", "memoryBytes", "memoryDefault", "name", "processes", "processesDefault", "unlimited"],
        )

    def test_limit_writes_the_env(self):
        code, out, _ = self.run_cli("limit", "vscode", "--memory", "16G", "--processes", "8192")

        self.assertEqual(code, 0)
        self.assertEqual(
            out,
            "VS Code container: 16g of memory, 8192 processes (profile 'default' isn't running; applies when it starts)",
        )
        self.assertEqual(self.stored(), {"VSCODE_MEMORY": "16g", "VSCODE_PIDS": "8192"})

    def test_a_running_container_restarts_with_it(self):
        code, out, _ = self.run_cli("--json", "limit", "vscode", "--memory", "16g", running=True)
        result = json.loads(out)["results"][0]

        self.assertEqual(code, 0)
        self.assertEqual((result["applied"], result["restarts"]), (True, ["vscode"]))
        self.assertTrue(result["due"])
        self.assertEqual(self.appliers, ["default"])

    def test_no_memory_limit_asks_on_a_terminal_after_the_warning(self):
        code, out, err = self.run_cli("limit", "docker", "--memory", "none", answers=["y"])

        self.assertEqual((code, self.asked), (0, [self.QUESTION]))
        self.assertIn(
            f"No memory limit on profile 'default''s Docker daemon weakens its sandbox. {limits.WARNING}", err
        )
        self.assertTrue(out.startswith("Docker daemon: no memory limit, 2048 processes"))
        self.assertEqual(self.stored(), {"DOCKER_MEMORY": "0"})

    def test_a_no_on_a_terminal_keeps_the_limit(self):
        code, out, _ = self.run_cli("limit", "docker", "--memory", "none", answers=["n"])

        self.assertEqual((code, out), (1, "the Docker daemon keeps its memory limit"))
        self.assertEqual(self.stored(), {})

    def test_without_a_terminal_no_memory_limit_needs_yes(self):
        for argv in (["limit", "vscode", "--memory", "none"], ["--json", "limit", "vscode", "--memory", "none"]):
            code, out, err = self.run_cli(*argv)

            self.assertEqual((code, out), (1, ""), argv)
            self.assertIn("no memory limit on the VS Code container weakens the sandbox, and there is no terminal", err)
            self.assertIn("hardcode -p default limit vscode --memory none --yes", err)
            self.assertEqual(self.stored(), {})

        code, out, _ = self.run_cli("--json", "limit", "vscode", "--memory", "none", "--yes")
        self.assertEqual((code, json.loads(out)["results"][0]["changed"]), (0, True))
        self.assertEqual(self.stored(), {"VSCODE_MEMORY": "0"})

    def test_a_limit_back_asks_nothing(self):
        self.run_cli("limit", "vscode", "--memory", "none", "--yes")

        code, _, _ = self.run_cli("limit", "vscode", "--memory", "8g", answers=[])

        self.assertEqual((code, self.asked, self.stored()), (0, [], {}))

    def test_a_limit_that_isnt_one_is_refused(self):
        code, _, err = self.run_cli("limit", "vscode", "--memory", "8m")
        self.assertEqual(code, 1)
        self.assertIn("error: 8m is too little memory for a container to start in", err)

        code, _, err = self.run_cli("limit", "docker", "--processes", "none")
        self.assertEqual(code, 1)
        self.assertIn("a container always has a process limit", err)

        code, _, err = self.run_cli("limit", "docker")
        self.assertEqual(code, 1)
        self.assertIn("say which limit to change", err)

    def test_one_profile_at_a_time(self):
        code, _, err = self.run_cli("--all", "limit", "vscode", "--memory", "16g")

        self.assertEqual(code, 2)
        self.assertIn("--all isn't supported for 'limit'", err)

    def test_show_says_them(self):
        self.assertIn(
            "limits:    vscode 8g of memory, 4096 processes; docker 4g of memory, 2048 processes",
            self.run_cli("show")[1],
        )

        self.run_cli("limit", "vscode", "--memory", "none", "--yes")
        self.assertIn(
            "limits:    vscode no memory limit (weakens the sandbox), 4096 processes;", self.run_cli("show")[1]
        )

        found = json.loads(self.run_cli("--json", "show")[1])["limits"]
        self.assertEqual((found["containers"][0]["unlimited"], found["memory"]), (True, 16 * GIB))


if __name__ == "__main__":
    unittest.main()
