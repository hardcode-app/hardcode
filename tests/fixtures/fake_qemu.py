#!/usr/bin/env python3
"""
qemu-system-x86_64, as the VM sidecar's entrypoint sees it, without KVM or
a guest: tests/vm.py mounts it in the VM image ahead of the real one on
PATH (/usr/local/bin/qemu-system-x86_64).

It records its command line (as JSON, to FAKE_QEMU_RECORD), serves QMP on
the socket -qmp names, and listens where -netdev's hostfwd says, as
user-mode networking does: until the guest has booted
(FAKE_QEMU_BOOT_SECONDS after it starts) it takes each connection and
closes it again, as the guest refuses it; then it answers with an SSH
banner. It says on its output what it does.

The guest it pretends to run:

- FAKE_QEMU_POWER_OFF=1: powers itself off at once (qemu ends, 0);
- on QMP system_powerdown, shuts down a second later (qemu ends, 0), unless
  FAKE_QEMU_IGNORE_POWERDOWN=1, when it takes no notice; with
  FAKE_QEMU_POWERDOWN_AFTER=N, only the Nth is heard, as a guest still in
  its firmware doesn't hear the first;
- on SIGTERM, ends at once, as qemu does.
"""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import sys
import threading
import time

BANNER = b"SSH-2.0-OpenSSH_10.0 fake guest\r\n"


def say(text: str) -> None:
    """
    A line on qemu's output, which is the container's log.
    """
    print(f"fake qemu: {text}", flush=True)


def option(arguments: list[str], name: str) -> str:
    """
    The value after *name* on the command line, or "".
    """
    return arguments[arguments.index(name) + 1] if name in arguments else ""


class Guest:
    """
    What the guest makes of system_powerdown: it hears the Nth (*heard_at*,
    0 for never), and counts them.
    """

    def __init__(self, heard_at: int):
        self.heard_at = heard_at
        self.powerdowns = 0
        self.lock = threading.Lock()

    def powerdown(self) -> None:
        """
        One system_powerdown: the guest shuts down if it is the one it hears.
        """
        with self.lock:
            self.powerdowns += 1
            heard = self.heard_at and self.powerdowns == self.heard_at

        if heard:
            threading.Thread(target=power_off, daemon=True).start()


def serve_qmp(path: str, guest: Guest) -> None:
    """
    QMP on *path*: the greeting, then an answer to each command.
    """
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen()

    while True:
        connection, _ = server.accept()
        threading.Thread(target=answer_qmp, args=(connection, guest), daemon=True).start()


def answer_qmp(connection: socket.socket, guest: Guest) -> None:
    """
    One QMP client's commands, answered.
    """
    lines = connection.makefile("rb")
    connection.sendall(json.dumps({"QMP": {"version": {}, "capabilities": []}}).encode() + b"\n")

    for line in lines:
        command = json.loads(line).get("execute")
        say(f"QMP {command}")
        connection.sendall(json.dumps({"return": {}}).encode() + b"\n")

        if command == "system_powerdown":
            guest.powerdown()


def power_off() -> None:
    """
    The guest shuts down: a second, then qemu ends.
    """
    time.sleep(1)
    say("the guest powered off")
    os._exit(0)


def serve_ssh(host: str, port: int, booted_at: float) -> None:
    """
    The forwarded SSH port: closed at once until the guest has booted, then
    a banner.
    """
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((host, port))
    server.listen()

    while True:
        connection, _ = server.accept()
        with connection:
            if time.monotonic() >= booted_at:
                connection.sendall(BANNER)
                time.sleep(0.2)


def main(arguments: list[str]) -> int:
    """
    Record the command line, then be qemu until something ends it.
    """
    record = os.environ.get("FAKE_QEMU_RECORD")
    if record:
        with open(record, "w", encoding="utf-8") as file:
            json.dump(arguments, file)

    signal.signal(signal.SIGTERM, lambda *_: (say("terminated"), os._exit(0)))

    if os.environ.get("FAKE_QEMU_POWER_OFF") == "1":
        say("the guest powered off")
        return 0

    qmp = re.match(r"unix:([^,]+)", option(arguments, "-qmp"))
    forward = re.search(r"hostfwd=tcp:([0-9.]+):([0-9]+)-:22", option(arguments, "-netdev"))
    booted_at = time.monotonic() + float(os.environ.get("FAKE_QEMU_BOOT_SECONDS", "0"))
    heard_at = int(os.environ.get("FAKE_QEMU_POWERDOWN_AFTER", "1"))
    if os.environ.get("FAKE_QEMU_IGNORE_POWERDOWN") == "1":
        heard_at = 0

    threading.Thread(target=serve_qmp, args=(qmp.group(1), Guest(heard_at)), daemon=True).start()
    threading.Thread(target=serve_ssh, args=(forward.group(1), int(forward.group(2)), booted_at), daemon=True).start()
    say("running")

    while True:
        time.sleep(0.2)
        if time.monotonic() >= booted_at:
            say("the guest has booted")
            booted_at = float("inf")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
