#!/usr/bin/env python3
"""
qemu-system-x86_64 for tests/vm.py's real boot where there is no KVM, and
only when asked for (VM_BOOT_TCG=1): mounted in the VM image ahead of the
real one on PATH (/usr/local/bin/qemu-system-x86_64), it runs the real
qemu with the entrypoint's command line as it is, but for the two things
that need KVM: -enable-kvm becomes TCG, qemu's own emulator, and -cpu host
the CPU TCG emulates best (max). The image and its entrypoint know nothing
of this: in production, qemu runs with KVM or not at all.
"""

from __future__ import annotations

import os
import sys

# The real qemu, where the archive puts it.
QEMU = "/usr/bin/qemu-system-x86_64"


def translated(arguments: list[str]) -> list[str]:
    """
    *arguments* with TCG for KVM.
    """
    result = []

    for argument in arguments:
        if argument == "-enable-kvm":
            result += ["-accel", "tcg"]
        else:
            result.append(argument)

    cpu = result.index("-cpu")
    if result[cpu + 1] == "host":
        result[cpu + 1] = "max"

    return result


if __name__ == "__main__":
    command = translated(sys.argv[1:])
    print("qemu (TCG, for the test): " + " ".join(command), flush=True)
    os.execv(QEMU, [QEMU, *command])
