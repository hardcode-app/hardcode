"""
The plugin's command line: its two processes, each in a container of its
own (helm/hardcode/templates/kvm-plugin.yaml).

    python3 -m hardcode_kvm serve --group GID [--count N] [--directory DIR] [--report FILE]
        the device plugin: as root, with no capabilities, the kubelet's
        device-plugin directory at DIR (/var/lib/kubelet/device-plugins)
    python3 -m hardcode_kvm probe [--device PATH] [--report FILE] [--interval SECONDS]
        the probe: as an unprivileged user, the node's /dev read-only, its
        kvm at PATH (/host/dev/kvm)

Both share the report, FILE (/run/hardcode-kvm/node.json): the probe
writes it, the plugin reads it.
"""

from __future__ import annotations

import argparse
import signal
import sys
import threading
from pathlib import Path

from hardcode_kvm import node

DIRECTORY = Path("/var/lib/kubelet/device-plugins")
REPORT = Path("/run/hardcode-kvm/node.json")
DEVICE = Path("/host/dev/kvm")

# How many containers on a node may have /dev/kvm at once, at most: the
# kubelet is sent the whole list each time it changes.
MAX_COUNT = 1000


def log(message: str) -> None:
    """
    A line in the container's log.
    """
    print(message, flush=True)


def whole_number(low: int, high: int, what: str):
    """
    An argparse type: a whole number from *low* to *high*, called *what*
    when it isn't one.
    """

    def parse(text: str) -> int:
        if not text.isdigit() or not low <= int(text) <= high:
            raise argparse.ArgumentTypeError(f"{what} is a whole number from {low} to {high}, not {text!r}")
        return int(text)

    return parse


def arguments(argv: list[str]) -> argparse.Namespace:
    """
    The command line, read.
    """
    parser = argparse.ArgumentParser(prog="hardcode_kvm", description="HardCode's KVM device plugin.")
    commands = parser.add_subparsers(dest="command", required=True)

    serve = commands.add_parser("serve", help="the device plugin the kubelet talks to")
    serve.add_argument(
        "--group",
        required=True,
        type=whole_number(1, 4294967294, "the group (kvm.group)"),
        help="the gid that must own the node's /dev/kvm, group read-write (kvm.group); not 0, root's",
    )
    serve.add_argument(
        "--count",
        default=100,
        type=whole_number(1, MAX_COUNT, "the count"),
        help="how many containers on the node may have /dev/kvm at once",
    )
    serve.add_argument("--directory", type=Path, default=DIRECTORY, help="the kubelet's device-plugin directory")
    serve.add_argument("--report", type=Path, default=REPORT, help="the probe's report")

    probe = commands.add_parser("probe", help="look at the node's /dev/kvm and report what is there")
    probe.add_argument("--device", type=Path, default=DEVICE, help="the node's /dev/kvm, seen through its /dev")
    probe.add_argument("--report", type=Path, default=REPORT, help="where to write the report")
    probe.add_argument(
        "--interval",
        default=int(node.PROBE_INTERVAL),
        type=whole_number(1, 60, "the interval"),
        help="seconds between looks",
    )

    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    """
    Run the process the command line names until SIGTERM.
    """
    chosen = arguments(argv)

    if chosen.command == "probe":
        # PID 1 ignores SIGTERM unless it says otherwise: stop between looks.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        log(f"probe: looking at {chosen.device} every {chosen.interval} seconds, reporting to {chosen.report}")
        node.probe(chosen.device, chosen.report, float(chosen.interval), log=log)
        return 0

    # Imported here: the probe doesn't load gRPC.
    from hardcode_kvm import plugin

    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())

    log(
        f"serving {plugin.RESOURCE}: {chosen.count} devices while the node's /dev/kvm belongs to group "
        f"{chosen.group}, read-write for it; the kubelet's directory is {chosen.directory}"
    )
    plugin.Plugin(chosen.directory, chosen.group, chosen.count, chosen.report, log=log).run(stopping)
    log("stopped")

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
