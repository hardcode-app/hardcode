#!/usr/bin/env python3
"""
The VM seed's authorized_keys command (its bootcmd), run for real as
cloud-init runs it, as root in an Ubuntu container: tests/vm.py runs this
in the build image with two seeds' user-data, the second with another key.

    authorized_keys_cases.py FIRST_USER_DATA SECOND_USER_DATA

It prints a JSON line for each case:

1. "before the user": the first seed's command on the first boot, before
   cloud-init has made the user: its exit code, and whether it wrote
   anything;
2. "first": the user made, the first seed's command: the file it leaves
   (its text, mode, owner) and the .ssh folder's mode and owner;
3. "rotated": a key added by hand and the second seed's command, as at a
   start after the profile's key changed: the file it leaves.
"""

from __future__ import annotations

import json
import os
import pwd
import stat
import subprocess
import sys
from pathlib import Path

USER = "dev"


def bootcmd(user_data: Path) -> list[str]:
    """
    The seed's first bootcmd, as an argument list (cloud-init quotes each
    argument into its script, which runs the same).
    """
    text = user_data.read_text(encoding="utf-8")
    return json.loads(text.split("\n", 1)[1])["bootcmd"][0]


def describe(path: Path) -> dict:
    """
    A file or folder's mode and owner, and a file's text.
    """
    found = path.stat()
    facts = {"mode": oct(stat.S_IMODE(found.st_mode)), "owner": pwd.getpwuid(found.st_uid).pw_name}
    if path.is_file():
        facts["text"] = path.read_text(encoding="utf-8")
    return facts


def main(first: Path, second: Path) -> int:
    """
    The three cases, in order.
    """
    home = Path("/home") / USER

    ran = subprocess.run(bootcmd(first))
    print(json.dumps({"case": "before the user", "exit": ran.returncode, "wrote": home.exists()}), flush=True)

    subprocess.run(["useradd", "--create-home", "--shell", "/bin/bash", USER], check=True)
    ran = subprocess.run(bootcmd(first))
    keys = home / ".ssh" / "authorized_keys"
    print(
        json.dumps({"case": "first", "exit": ran.returncode, "file": describe(keys), "folder": describe(keys.parent)}),
        flush=True,
    )

    with keys.open("a", encoding="utf-8") as file:
        file.write("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAddedByHand someone@elsewhere\n")
    os.chown(keys, 0, 0)
    ran = subprocess.run(bootcmd(second))
    print(json.dumps({"case": "rotated", "exit": ran.returncode, "file": describe(keys)}), flush=True)

    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2])))
