#!/usr/bin/env python3
"""
A command that only records that it ran: its name and arguments, one JSON
line appended to the file FAKE_CALLS names, then exit 0.

tests/images.py puts it on the PATH under the names of the commands the
VS Code container's entrypoint runs around the setup script
(hardcode-install-packages, hardcode-ssh-key, hardcode-sync-extensions,
code), to see in which order they run.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main() -> int:
    """
    Append this call to FAKE_CALLS.
    """
    record = {"name": Path(sys.argv[0]).name, "args": sys.argv[1:]}

    with open(os.environ["FAKE_CALLS"], "a", encoding="utf-8") as calls:
        calls.write(json.dumps(record) + "\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
