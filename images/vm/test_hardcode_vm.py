"""
Unit tests for the VM sidecar's entrypoint (hardcode_vm.py): its settings,
the disk's decisions, the seed, qemu's command line, the shutdown and the
readiness check, with stand-ins for qemu-img, the volume and qemu.

Standard library only: tests/vm.py runs them on the build image's Python
and in the VM image, and runs the entrypoint itself there, with the real
qemu-img and cloud-localds and a fake qemu (tests/fixtures/fake_qemu.py).

    python3 -m unittest discover -s images/vm -t images/vm
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import hardcode_vm as vm

CERTIFICATE = "-----BEGIN CERTIFICATE-----\nMIIBfake\n-----END CERTIFICATE-----"
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyFakeKeyFakeKeyFakeKeyFakeKeyFakeKe hardcode-vm"

# A key whose comment has a character beyond the BMP (an emoji), and one
# whose comment has characters YAML can't take as they are (NEL, which it
# reads as a line break, a C1 control, a line separator).
WIDE_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIWideWideWideWideWideWideWideWideWideWide dev \U0001f511 laptop"
CONTROL_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIControlControlControlControlControl dev \x85\x9b\u2028"
PROXY = "http://team-a-squid.sandbox.svc.cluster.local:3128"


def settings(**changes) -> vm.Settings:
    """
    Settings as a pod would give them, with *changes* (environment names).
    """
    environment = {"CPUS": "2", "MEMORY": "4Gi", "SIZE": "50Gi", "PROXY_URL": PROXY, **changes}
    return vm.Settings.from_environment(environment)


class Reading(unittest.TestCase):
    """
    The settings, from the environment.
    """

    def test_kubernetes_quantities(self):
        self.assertEqual(vm.quantity("SIZE", "50Gi"), 50 * vm.GiB)
        self.assertEqual(vm.quantity("SIZE", "1.5Gi"), 3 * vm.GiB // 2)
        self.assertEqual(vm.quantity("MEMORY", "512M"), 512 * 1000**2)
        self.assertEqual(vm.quantity("MEMORY", "1073741824"), vm.GiB)

    def test_the_settings(self):
        read = settings(SHUTDOWN_SECONDS="60")
        self.assertEqual((read.cpus, read.memory, read.size), (2, 4 * vm.GiB, 50 * vm.GiB))
        self.assertEqual((read.proxy, read.shutdown_seconds), (PROXY, 60))

    def test_what_is_refused(self):
        refused = {
            "CPUS": ("0", "CPUS is a whole number"),
            "MEMORY": ("256Mi", "MEMORY is at least 512Mi"),
            "SIZE": ("fifty", "SIZE is a size such as"),
            "PROXY_URL": ("squid:3128; rm -rf /", "PROXY_URL is the profile's proxy"),
            "SHUTDOWN_SECONDS": ("-1", "SHUTDOWN_SECONDS is a whole number"),
        }
        for name, (value, message) in refused.items():
            with self.subTest(name=name):
                with self.assertRaises(vm.Fatal) as refusal:
                    settings(**{name: value})
                self.assertIn(message, str(refusal.exception))
                self.assertEqual(refusal.exception.code, vm.EXIT_SETTINGS)

    def test_no_proxy_is_refused(self):
        with self.assertRaises(vm.Fatal):
            vm.Settings.from_environment({"CPUS": "1"})


class FakeQemuImg:
    """
    qemu-img's info and resize, on a table of sizes; *answer*, when given,
    is what info says instead.
    """

    def __init__(self, sizes: dict, answer: str = ""):
        self.sizes = sizes
        self.answer = answer
        self.calls = []

    def __call__(self, command, **options):
        self.calls.append(command)

        if command[1] == "info":
            answer = self.answer or json.dumps({"virtual-size": self.sizes[command[-1]], "format": "qcow2"})
            return subprocess.CompletedProcess(command, 0, answer, "")

        self.sizes[command[-2]] = int(command[-1])
        return subprocess.CompletedProcess(command, 0, "", "")


class Volume:
    """
    os.statvfs's answer for a volume with *free* bytes free.
    """

    def __init__(self, free: int):
        self.free = free

    def __call__(self, path):
        return os.statvfs_result((4096, 4096, 0, 0, self.free // 4096, 0, 0, 0, 0, 255))


class Disk(unittest.TestCase):
    """
    prepare_disk's decisions: copy, grow, keep, never shrink, and keep to
    what the volume holds.
    """

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        root = Path(self.folder.name)
        (root / "volume").mkdir()
        (root / "cloud.img").write_bytes(b"qcow2 stand-in")
        self.paths = vm.Paths(baked=root / "cloud.img", volume=root / "volume", runtime=root)

    def tearDown(self):
        self.folder.cleanup()

    def prepare(
        self,
        size: str,
        existing: int = 0,
        free: int = 1024 * vm.GiB,
        durable=vm.sync,
    ) -> tuple[int, FakeQemuImg]:
        """
        prepare_disk with SIZE *size*, a disk of *existing* bytes already
        there (none when 0), and *free* bytes free on the volume.
        """
        sizes = {str(self.paths.partial_disk): 3 * vm.GiB}
        if existing:
            self.paths.disk.write_bytes(b"disk")
            sizes[str(self.paths.disk)] = existing

        qemu_img = FakeQemuImg(sizes)
        made = vm.prepare_disk(self.paths, settings(SIZE=size), qemu_img, Volume(free), durable)
        return made, qemu_img

    def test_the_first_start_copies_the_image_and_resizes_it(self):
        made, qemu_img = self.prepare("50Gi")
        self.assertEqual(made, 50 * vm.GiB)
        self.assertEqual(self.paths.disk.read_bytes(), b"qcow2 stand-in")
        self.assertFalse(self.paths.partial_disk.exists())
        self.assertEqual(
            qemu_img.calls[-1],
            ["qemu-img", "resize", "--format=qcow2", str(self.paths.partial_disk), str(50 * vm.GiB)],
        )

    def test_an_unchanged_size_is_left_alone(self):
        made, qemu_img = self.prepare("50Gi", existing=50 * vm.GiB)
        self.assertEqual(made, 50 * vm.GiB)
        self.assertEqual([call[1] for call in qemu_img.calls], ["info"])

    def test_a_larger_size_grows_it(self):
        made, qemu_img = self.prepare("80Gi", existing=50 * vm.GiB)
        self.assertEqual(made, 80 * vm.GiB)
        self.assertEqual(qemu_img.calls[-1][-2:], [str(self.paths.disk), str(80 * vm.GiB)])

    def test_a_smaller_size_never_shrinks_it(self):
        made, qemu_img = self.prepare("20Gi", existing=50 * vm.GiB)
        self.assertEqual(made, 50 * vm.GiB)
        self.assertEqual([call[1] for call in qemu_img.calls], ["info"])

    def test_it_is_kept_to_what_the_volume_holds(self):
        made, _ = self.prepare("50Gi", free=10 * vm.GiB)
        self.assertLess(made, 10 * vm.GiB)
        self.assertGreater(made, 9 * vm.GiB)
        self.assertEqual(made % vm.MiB, 0)

    def test_the_log_says_how_big_the_disk_is_and_how_big_size_asks(self):
        # The line the operator reads (operator.vm_disk_from_log).
        cases = {
            "kept to the volume": ("50Gi", 10 * vm.GiB, 0, 50 * vm.GiB),
            "as asked": ("50Gi", 1024 * vm.GiB, 50 * vm.GiB, 50 * vm.GiB),
            "SIZE in decimal units, to the MiB": ("50G", 1024 * vm.GiB, 0, 50 * 10**9 // vm.MiB * vm.MiB),
        }
        for case, (size, free, existing, asked) in cases.items():
            with self.subTest(case=case):
                # Each case on a volume of its own: no disk the last one made.
                self.paths.disk.unlink(missing_ok=True)

                said = io.StringIO()
                with contextlib.redirect_stdout(said):
                    made, _ = self.prepare(size, existing=existing, free=free)

                line = said.getvalue().splitlines()[-1]
                self.assertEqual(
                    line,
                    f"[vm] the guest's disk: {made} bytes ({vm.gib(made)}), "
                    f"SIZE asks for {asked} bytes ({vm.gib(asked)})",
                )

    def test_a_half_made_disk_is_made_again(self):
        self.paths.partial_disk.write_bytes(b"half")
        self.prepare("50Gi")
        self.assertEqual(self.paths.disk.read_bytes(), b"qcow2 stand-in")

    def test_the_first_disk_is_durable_before_it_has_its_name(self):
        synced = []

        def durable(path):
            synced.append((path, self.paths.disk.exists()))
            vm.sync(path)

        self.prepare("50Gi", durable=durable)
        self.assertEqual(
            synced,
            [
                (self.paths.partial_disk, False),
                (self.paths.partial_disk, False),
                (self.paths.volume, True),
            ],
        )

    def test_a_grown_disk_is_synced(self):
        synced = []
        self.prepare("80Gi", existing=50 * vm.GiB, durable=synced.append)
        self.assertEqual(synced, [self.paths.disk])

    def test_qemu_img_reads_the_disk_as_qcow2_only(self):
        _, qemu_img = self.prepare("50Gi", existing=50 * vm.GiB)
        self.assertEqual(qemu_img.calls[0][:4], ["qemu-img", "info", "--format=qcow2", "--output=json"])

    def test_a_disk_qemu_img_refuses_is_said(self):
        self.paths.disk.write_bytes(b"not qcow2")

        def refuses(command, **options):
            return subprocess.CompletedProcess(command, 1, "", "Image is not in qcow2 format")

        with self.assertRaises(vm.Fatal) as refusal:
            vm.prepare_disk(self.paths, settings(), refuses, Volume(vm.GiB))
        self.assertEqual(refusal.exception.code, vm.EXIT_IO)
        self.assertIn("as the VM's qcow2 disk: Image is not in qcow2 format", str(refusal.exception))

    def test_an_answer_qemu_img_shouldnt_give_is_said(self):
        self.paths.disk.write_bytes(b"disk")
        for answer in ("not json", '{"format": "qcow2"}', '{"virtual-size": "big"}'):
            with self.subTest(answer=answer):
                with self.assertRaises(vm.Fatal) as refusal:
                    vm.prepare_disk(self.paths, settings(), FakeQemuImg({}, answer), Volume(vm.GiB))
                self.assertEqual(refusal.exception.code, vm.EXIT_IO)
                self.assertIn("can't be read", str(refusal.exception))

    def test_a_copy_that_fails_is_said(self):
        self.paths.baked.unlink()
        with self.assertRaises(vm.Fatal) as refusal:
            self.prepare("50Gi")
        self.assertEqual(refusal.exception.code, vm.EXIT_IO)
        self.assertIn("can't be copied to the disk's volume", str(refusal.exception))

    def test_a_volume_that_cant_be_looked_at_is_said(self):
        def full(path):
            raise OSError(5, "Input/output error")

        self.paths.disk.write_bytes(b"disk")
        with self.assertRaises(vm.Fatal) as refusal:
            vm.prepare_disk(self.paths, settings(), FakeQemuImg({str(self.paths.disk): vm.GiB}), full)
        self.assertEqual(refusal.exception.code, vm.EXIT_IO)
        self.assertIn("can't be looked at: Input/output error", str(refusal.exception))


class Seed(unittest.TestCase):
    """
    The seed's user-data and meta-data.
    """

    def setUp(self):
        user_data, meta_data = vm.seed_files([KEY], [CERTIFICATE + "\n"], PROXY)
        self.user_data = user_data
        self.config = json.loads(user_data.split("\n", 1)[1])
        self.meta = json.loads(meta_data)

    def test_it_is_cloud_config(self):
        self.assertTrue(self.user_data.startswith("#cloud-config\n"))

    def test_the_user_dev_with_the_key_and_no_password(self):
        user = self.config["users"][0]
        self.assertEqual(len(self.config["users"]), 1)
        self.assertEqual((user["name"], user["ssh_authorized_keys"], user["lock_passwd"]), ("dev", [KEY], True))
        self.assertEqual(user["sudo"], "ALL=(ALL) NOPASSWD:ALL")
        self.assertFalse(self.config["ssh_pwauth"])
        self.assertTrue(self.config["disable_root"])

    def test_the_proxy_ca_trusted(self):
        self.assertEqual(self.config["ca_certs"], {"trusted": [CERTIFICATE + "\n"]})

    def test_apt_through_the_proxy_to_the_mirrors_every_profile_has(self):
        apt = self.config["apt"]
        self.assertEqual((apt["http_proxy"], apt["https_proxy"]), (PROXY, PROXY))
        self.assertEqual(apt["primary"][0]["uri"], "http://archive.ubuntu.com/ubuntu")
        self.assertEqual(apt["security"][0]["uri"], "http://security.ubuntu.com/ubuntu")

    def test_everything_else_through_the_proxy(self):
        files = {item["path"]: item["content"] for item in self.config["write_files"]}
        environment = files["/etc/environment"]
        self.assertIn(f'https_proxy="{PROXY}"\n', environment)
        self.assertIn('no_proxy="localhost,127.0.0.1,::1"\n', environment)
        self.assertTrue(environment.startswith('PATH="/usr/local/sbin:'))
        self.assertIn(f'"HTTPS_PROXY={PROXY}"', files["/etc/systemd/system.conf.d/90-hardcode-proxy.conf"])

    def test_authorized_keys_are_exactly_the_keys_at_every_boot(self):
        command = self.config["bootcmd"][0]
        self.assertEqual(command[:2], ["sh", "-c"])
        self.assertEqual(command[2], vm.AUTHORIZED_KEYS_SCRIPT)
        self.assertEqual(command[3:], ["hardcode-authorized-keys", KEY])
        self.assertIn('install -m 0600 -o dev -g "$(id -gn dev)"', vm.AUTHORIZED_KEYS_SCRIPT)
        self.assertNotIn(KEY, vm.AUTHORIZED_KEYS_SCRIPT)

    def test_characters_beyond_ascii_are_written_as_they_are(self):
        user_data, _ = vm.seed_files([WIDE_KEY], [CERTIFICATE + "\n"], PROXY)
        self.assertIn("\U0001f511 laptop", user_data)
        self.assertNotIn("\\ud83d", user_data)
        self.assertEqual(json.loads(user_data.split("\n", 1)[1])["users"][0]["ssh_authorized_keys"], [WIDE_KEY])

    def test_characters_yaml_cant_take_stay_escaped(self):
        user_data, _ = vm.seed_files([CONTROL_KEY], [CERTIFICATE + "\n"], PROXY)
        self.assertIn("dev \\u0085\\u009b\\u2028", user_data)
        self.assertNotIn("\x85", user_data)
        self.assertEqual(json.loads(user_data.split("\n", 1)[1])["users"][0]["ssh_authorized_keys"], [CONTROL_KEY])

    def test_the_partition_grows_and_host_keys_stay(self):
        self.assertEqual(self.config["growpart"], {"mode": "auto", "devices": ["/"]})
        self.assertFalse(self.config["ssh_deletekeys"])

    def test_the_instance_changes_with_the_settings(self):
        again = json.loads(vm.seed_files([KEY], [CERTIFICATE + "\n"], PROXY)[1])
        other = json.loads(vm.seed_files([KEY], [CERTIFICATE + "\n"], "http://other:3128")[1])
        self.assertEqual(self.meta["instance-id"], again["instance-id"])
        self.assertNotEqual(self.meta["instance-id"], other["instance-id"])
        self.assertEqual(self.meta["local-hostname"], "vm")

    def test_keys_and_certificates_are_read(self):
        with tempfile.TemporaryDirectory() as folder:
            keys = Path(folder) / "authorized_keys"
            keys.write_text(f"# the profile's\n\n{KEY}\n", encoding="utf-8")
            ca = Path(folder) / "ca.pem"
            ca.write_text(f"{CERTIFICATE}\n{CERTIFICATE}\n", encoding="utf-8")

            self.assertEqual(vm.read_keys(keys), [KEY])
            self.assertEqual(vm.read_certificates(ca), [CERTIFICATE + "\n"] * 2)

            keys.write_text("# nothing\n", encoding="utf-8")
            with self.assertRaises(vm.Fatal):
                vm.read_keys(keys)
            with self.assertRaises(vm.Fatal):
                vm.read_certificates(Path(folder) / "missing.pem")

    def test_files_that_arent_utf8_are_said(self):
        with tempfile.TemporaryDirectory() as folder:
            latin = Path(folder) / "latin-1"
            latin.write_bytes(b"ssh-ed25519 AAAA caf\xe9\n")

            for read in (vm.read_keys, vm.read_certificates):
                with self.subTest(read=read.__name__):
                    with self.assertRaises(vm.Fatal) as refusal:
                        read(latin)
                    self.assertEqual(refusal.exception.code, vm.EXIT_SETTINGS)
                    self.assertIn("isn't UTF-8 text", str(refusal.exception))


class Qemu(unittest.TestCase):
    """
    qemu's command line.
    """

    def test_kvm_the_drives_and_the_network(self):
        command = vm.qemu_command(vm.Paths(), settings(CPUS="4", MEMORY="6Gi"))
        text = " ".join(command)

        self.assertEqual(command[0], "qemu-system-x86_64")
        self.assertIn("-enable-kvm -machine q35 -cpu host -smp 4 -m 6144M", text)
        self.assertIn("-display none -serial stdio -monitor none", text)
        self.assertIn("-drive file=/var/lib/hardcode-vm/disk.qcow2,format=qcow2,if=virtio,discard=unmap", text)
        self.assertIn("-drive file=/run/hardcode-vm/seed.img,format=raw,if=virtio,readonly=on", text)
        self.assertIn("-netdev user,id=net0,hostfwd=tcp:127.0.0.1:2222-:22", text)
        self.assertIn("-qmp unix:/run/hardcode-vm/qmp.sock,server=on,wait=off", text)
        self.assertIn(
            "-sandbox on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny",
            text,
        )


class Kvm(unittest.TestCase):
    """
    check_kvm: what the pod lacks, said.
    """

    def test_no_device(self):
        with self.assertRaises(vm.Fatal) as refusal:
            vm.check_kvm(Path("/nonexistent/kvm"))
        self.assertEqual(refusal.exception.code, vm.EXIT_KVM)
        self.assertIn("neither KVM from the device plugin", str(refusal.exception))

    def test_no_group(self):
        def refused(path, flags):
            raise PermissionError(13, "Permission denied", path)

        with self.assertRaises(vm.Fatal) as refusal:
            vm.check_kvm(Path("/dev/null"), refused)
        self.assertIn("needs kvm.group", str(refusal.exception))

    def test_a_device_that_opens(self):
        vm.check_kvm(Path("/dev/null"))


class FakeProcess:
    """
    A qemu that ends when told to, or never.
    """

    def __init__(self, ends: threading.Event):
        self.ends = ends
        self.signals = []

    def wait(self, timeout=None):
        if self.ends.wait(timeout if timeout is not None else 60):
            return 0
        raise subprocess.TimeoutExpired("qemu", timeout)

    def terminate(self):
        self.signals.append("TERM")
        self.ends.set()

    def kill(self):
        self.signals.append("KILL")
        self.ends.set()


class Shutdown(unittest.TestCase):
    """
    Supervisor: SIGTERM asks the guest to shut down, and waits for it.
    """

    def supervise(self, hears: int, failures: int = 0) -> tuple[int, list, FakeProcess]:
        """
        Run the supervisor, stop it, and see what it did: the guest shuts
        down at the *hears*-th system_powerdown (never at 0), and QMP fails
        the first *failures* times.
        """
        ends = threading.Event()
        process = FakeProcess(ends)
        asked = []

        def ask(path, command):
            asked.append(command)
            if len(asked) <= failures:
                raise ConnectionRefusedError(111, "Connection refused")
            if hears and len(asked) - failures >= hears:
                ends.set()
            return {"return": {}}

        supervisor = vm.Supervisor(
            ["qemu"],
            Path("/qmp"),
            1,
            popen=lambda *a, **k: process,
            ask=ask,
            powerdown_every=0.05,
        )
        supervisor.stopping.set()
        return supervisor.run(), asked, process

    def test_a_clean_shutdown(self):
        code, asked, process = self.supervise(hears=1)
        self.assertEqual((code, asked, process.signals), (0, ["system_powerdown"], []))

    def test_a_guest_that_doesnt_hear_the_first_is_asked_again(self):
        code, asked, process = self.supervise(hears=3)
        self.assertEqual((code, asked, process.signals), (0, ["system_powerdown"] * 3, []))

    def test_a_qmp_that_isnt_there_yet_is_asked_again(self):
        code, asked, process = self.supervise(hears=1, failures=2)
        self.assertEqual((code, len(asked), process.signals), (0, 3, []))

    def test_a_guest_that_takes_too_long_is_stopped(self):
        code, asked, process = self.supervise(hears=0)
        self.assertEqual((code, process.signals), (vm.EXIT_STOPPED, ["TERM"]))
        self.assertGreater(len(asked), 2)
        self.assertEqual(set(asked), {"system_powerdown"})


class Stopping(unittest.TestCase):
    """
    main: why the VM didn't start, said in words and in
    /dev/termination-log, with an exit code off qemu's own.
    """

    def test_exit_codes_are_off_qemus(self):
        codes = {vm.EXIT_SETTINGS, vm.EXIT_KVM, vm.EXIT_IO, vm.EXIT_STOPPED}
        self.assertEqual(len(codes), 4)
        self.assertFalse(codes & {0, 1})

    def test_a_failure_without_words_of_its_own_is_said_all_the_same(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "volume").mkdir()
            (root / "run").mkdir()
            (root / "cloud.img").write_bytes(b"not a qcow2")
            (root / "termination-log").write_text("", encoding="utf-8")
            paths = vm.Paths(
                baked=root / "cloud.img",
                volume=root / "volume",
                runtime=root / "run",
                kvm=Path("/dev/null"),
                termination_log=root / "termination-log",
            )

            # qemu-img isn't on the build image's PATH (an OSError of its
            # own), and in the VM image it refuses the stand-in (a Fatal):
            # either way, words and the same exit code.
            environment = {"PROXY_URL": PROXY, "PATH": os.environ.get("PATH", "")}
            with mock.patch.dict(os.environ, environment, clear=True):
                code = vm.main([], paths)

            said = (root / "termination-log").read_text(encoding="utf-8")

        self.assertEqual(code, vm.EXIT_IO)
        self.assertTrue(said.strip(), said)
        self.assertNotIn("Traceback", said)


class Readiness(unittest.TestCase):
    """
    ready: the guest's banner, not an open port.
    """

    def serve(self, banner: bytes) -> int:
        """
        A server on the loopback that answers each connection with
        *banner* and closes it; its port.
        """
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen()
        self.addCleanup(server.close)

        def answer():
            connection, _ = server.accept()
            with connection:
                connection.sendall(banner)

        threading.Thread(target=answer, daemon=True).start()
        return server.getsockname()[1]

    def test_an_ssh_banner_is_ready(self):
        answered, said = vm.ready(port=self.serve(b"SSH-2.0-OpenSSH_10.0\r\n"), timeout=2)
        self.assertTrue(answered, said)

    def test_a_port_that_closes_is_not(self):
        answered, said = vm.ready(port=self.serve(b""), timeout=2)
        self.assertFalse(answered)
        self.assertIn("no SSH server answered", said)

    def test_a_port_that_says_nothing_is_not(self):
        port = self.serve(b"")
        socket.create_connection(("127.0.0.1", port)).close()
        answered, _ = vm.ready(port=port, timeout=1)
        self.assertFalse(answered)


if __name__ == "__main__":
    unittest.main()
