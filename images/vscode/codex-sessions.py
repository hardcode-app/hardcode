#!/usr/bin/env python3
"""
hardcode-codex-sessions [--all] [--json] [FOLDER]: the live Codex sessions
in this container, for Claude Code to message one with
``codex queue --thread <id> --message <text> --resume``.

By default, the sessions whose folder is FOLDER (the current folder),
inside it, or around it; with --all, every one; with --json, a JSON list
instead of a table. It exits 1, saying so, when there is none.

A session is live while its process holds the write lock on
``$CODEX_HOME/thread-writer-locks/<thread>.lock``. The lock files outlive
their sessions, so whether one is held comes from /proc/locks, not from
the file being there. A session's name, folder and model come from Codex's
newest state database (``$CODEX_HOME/state_<n>.sqlite``), read-only. One
that hasn't had a message yet has no row there, so its folder isn't known,
and it is listed only with --all.

These are Codex's own files, not an interface it promises: a Codex that
keeps them otherwise lists nothing here, and Claude starts a session of
its own (``codex exec``) instead. Standard library only, on the archive's
Python, which the image has wherever it has Codex.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

# A line of /proc/locks for a write lock that is held: "1: FLOCK ADVISORY
# WRITE 1234 fd:01:5678 0 EOF", whose fields after WRITE are the holder's
# pid (-1 for an open file description's lock), and the locked file's
# device, as its major and minor numbers in hex, and its inode. A process
# waiting for a lock has a line of its own, "1: -> FLOCK ...", which the
# ":" then the lock's kind, straight after the number, leaves out.
WRITE_LOCK = re.compile(r"^\s*\d+:\s+[A-Z]+\s.*?\bWRITE\s+(-?\d+)\s+([0-9a-f]+):([0-9a-f]+):(\d+)\s")

# Codex's state databases, one per version of their schema: the highest
# number is the one in use.
STATE_DATABASE = re.compile(r"^state_(\d+)\.sqlite$")

# The table's columns, in order, and what a session without a row in the
# database shows in place of its name.
COLUMNS = ("thread", "name", "cwd", "model", "client", "updated")
NO_MESSAGES_YET = "(no messages yet)"

# The longest name a table shows, for a session named by its first prompt.
NAME_LENGTH = 60


@dataclass
class Session:
    """
    One live Codex session: its thread's id, the pid holding its lock, and
    what the state database says of it (``None`` without a row there).
    """

    thread: str
    pid: int
    name: Optional[str] = None
    cwd: Optional[str] = None
    model: Optional[str] = None
    client: Optional[str] = None
    updated: Optional[str] = None
    updated_ms: Optional[int] = None


def held_write_locks(proc_locks: Path) -> dict[tuple[int, int], int]:
    """
    Every file a write lock is held on, by its (device, inode), with the
    pid holding it.
    """
    held = {}

    for line in proc_locks.read_text(encoding="utf-8").splitlines():
        found = WRITE_LOCK.search(line)
        if not found:
            continue

        device = os.makedev(int(found[2], 16), int(found[3], 16))
        held[(device, int(found[4]))] = int(found[1])

    return held


def live_threads(codex_home: Path, held: dict[tuple[int, int], int]) -> dict[str, int]:
    """
    The threads whose lock file in *codex_home* is held (*held*), by id,
    with the pid holding it.
    """
    live = {}

    for lock in sorted((codex_home / "thread-writer-locks").glob("*.lock")):
        try:
            status = lock.stat()
        except FileNotFoundError:
            continue

        pid = held.get((status.st_dev, status.st_ino))
        if pid is not None:
            live[lock.stem] = pid

    return live


def newest_state_database(codex_home: Path) -> Optional[Path]:
    """
    The state database Codex uses, the one with the highest number; ``None``
    when there is none.
    """
    numbered = []

    for path in codex_home.glob("state_*.sqlite"):
        found = STATE_DATABASE.match(path.name)
        if found:
            numbered.append((int(found[1]), path))

    return max(numbered)[1] if numbered else None


def thread_rows(database: Path, threads: list[str]) -> dict[str, sqlite3.Row]:
    """
    The state database's rows for *threads*, by id, read without writing
    anything (Codex may be writing it). None from a database Codex keeps
    otherwise (no such table, no such column): the sessions are known by
    their locks alone then.
    """
    marks = ",".join("?" * len(threads))
    query = (
        "select id, name, title, cwd, model, originator, source, updated_at_ms "
        f"from threads where id in ({marks})"
    )

    # A file URI, so that a ? or a # in the path is the path's, not SQLite's.
    uri = f"{database.resolve().as_uri()}?mode=ro"

    try:
        connection = sqlite3.connect(uri, uri=True, timeout=5)
    except sqlite3.Error:
        return {}

    connection.row_factory = sqlite3.Row
    try:
        return {row["id"]: row for row in connection.execute(query, threads)}
    except sqlite3.Error:
        return {}
    finally:
        connection.close()


def describe(thread: str, pid: int, row: Optional[sqlite3.Row]) -> Session:
    """
    A live session, with what its database *row* says of it, when there is one.
    """
    if row is None:
        return Session(thread, pid)

    # A session without a name of its own goes by its first prompt's first line.
    title = (row["title"] or "").splitlines()
    name = row["name"] or (title[0][:NAME_LENGTH] if title else None)

    updated = None
    if row["updated_at_ms"]:
        updated = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["updated_at_ms"] / 1000))

    return Session(
        thread,
        pid,
        name=name,
        cwd=row["cwd"],
        model=row["model"],
        client=row["originator"] or row["source"],
        updated=updated,
        updated_ms=row["updated_at_ms"],
    )


def related(cwd: Optional[str], folder: str) -> bool:
    """
    Whether a session in *cwd* is one for *folder*: the same, inside it,
    or around it, as paths (/ is around every folder). A session without
    a folder is no folder's.
    """
    if not cwd:
        return False

    return Path(cwd).is_relative_to(folder) or Path(folder).is_relative_to(cwd)


def live_sessions(codex_home: Path, folder: Optional[str], proc_locks: Path) -> list[Session]:
    """
    The live sessions for *folder* (every one for ``None``), the most
    recently active first.
    """
    live = live_threads(codex_home, held_write_locks(proc_locks))

    rows = {}
    database = newest_state_database(codex_home)
    if database and live:
        rows = thread_rows(database, list(live))

    sessions = []
    for thread, pid in live.items():
        row = rows.get(thread)

        # Without a row, its folder isn't known: only every session has it.
        if folder is not None and (row is None or not related(row["cwd"], folder)):
            continue

        sessions.append(describe(thread, pid, row))

    # By the time itself, to the millisecond; those that have never had a
    # message (no time) last.
    sessions.sort(key=lambda session: session.updated_ms or 0, reverse=True)

    return sessions


def shown(session: Session) -> dict:
    """
    What is shown of *session*: all of it but the time it sorts by.
    """
    values = asdict(session)
    values.pop("updated_ms")

    return values


def table(sessions: list[Session]) -> str:
    """
    *sessions* as a table, a column each of ``COLUMNS``, under their headings.
    """
    rows = [[column.upper() for column in COLUMNS]]

    for session in sessions:
        values = shown(session)
        cells = []
        for column in COLUMNS:
            value = values[column]
            if value is None:
                value = NO_MESSAGES_YET if column == "name" else "-"
            cells.append(str(value))
        rows.append(cells)

    widths = [max(len(row[index]) for row in rows) for index in range(len(COLUMNS))]
    lines = ["  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in rows]

    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    """
    List the live sessions, as the arguments ask.
    """
    parser = argparse.ArgumentParser(
        prog="hardcode-codex-sessions",
        description="The live Codex sessions, for Claude Code to message one.",
    )
    parser.add_argument("folder", nargs="?", help="sessions for this folder (default: the current one)")
    parser.add_argument("--all", action="store_true", help="every live session, wherever it runs")
    parser.add_argument("--json", action="store_true", help="a JSON list instead of a table")
    arguments = parser.parse_args(argv)

    if arguments.all and arguments.folder:
        parser.error("--all lists every session: give no folder with it")

    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    folder = None if arguments.all else os.path.realpath(arguments.folder or ".")
    sessions = live_sessions(codex_home, folder, Path("/proc/locks"))

    if arguments.json:
        print(json.dumps([shown(session) for session in sessions], indent=2))
        return 0

    if not sessions:
        where = f" for {folder}" if folder else ""
        print(f"No live Codex sessions{where}.", file=sys.stderr)
        return 1

    print(table(sessions))
    return 0


if __name__ == "__main__":
    sys.exit(main())
