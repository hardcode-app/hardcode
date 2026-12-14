#!/usr/bin/env python3
"""
A stand-in for ``date``, for tests/images.py: a clock the test sets, so
that the extension sync's waits between tries can be followed without
waiting them out.

``date +%s`` prints the seconds since the epoch written in the file
$FAKE_NOW_FILE; anything else is the real ``date``'s answer.
"""

import os
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    """
    Print the test's time for ``+%s``; hand anything else to the real date.
    """
    if argv == ["+%s"]:
        print(Path(os.environ["FAKE_NOW_FILE"]).read_text(encoding="utf-8").strip())
        return 0

    os.execv("/usr/bin/date", ["date", *argv])
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
