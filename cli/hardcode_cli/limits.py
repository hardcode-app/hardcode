"""
A profile's limits: how much memory, and how many processes, its VS Code
container and the Docker daemon beside it may use.

They are four settings in the profile's ``.env``, which compose.yaml gives
each container as its ``mem_limit`` and ``memswap_limit`` (the same value,
so there is no swap on top) and its ``pids_limit``: ``VSCODE_MEMORY`` and
``VSCODE_PIDS`` for the VS Code container, ``DOCKER_MEMORY`` and
``DOCKER_PIDS`` for the Docker daemon, whose containers count against its
own. Unset, a limit is compose.yaml's default; set to the default, it is
unset again, as a profile stores only what differs.

A memory limit can be switched off. Compose takes ``0`` as none: it leaves
``mem_limit`` and ``memswap_limit`` out, and Docker records 0, no limit
(``-1``, which Docker takes for unlimited swap, Compose refuses as a size).
That weakens the sandbox, as a device of the computer does: code in it can
then take all of this computer's memory. So it is asked for by name
(``none``), never by a number, and the command asks before writing it. A
process limit always stays.

Only on Compose: on Kubernetes the memory limits are the Profile's resources
blocks, and a pod has no process limit per container.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

# What compose.yaml takes as no memory limit, and the word that asks for it.
NO_LIMIT = "0"
NONE = "none"

MIB = 1024**2
GIB = 1024**3

# The smallest memory limit: below it, VS Code's server, or the Docker
# daemon with containerd, is killed as it starts, and a slip of the finger
# (8m for 8g) would leave a container that dies at every start.
MIN_MEMORY = 512 * MIB
MIN_MEMORY_TEXT = "512m"

# The fewest processes: every thread counts as one, and a VS Code container
# (its server, the extension host, a language server, a terminal) or a
# Docker daemon (dockerd, containerd and their threads) runs a few hundred
# before any work starts. The most is Linux's own ceiling (pid_max can't go
# higher): a limit above it would be no limit at all, which a process limit
# never is.
MIN_PROCESSES = 512
MAX_PROCESSES = 4194304

# A size as Docker reads one: a number, a unit (bytes without one) in powers
# of 1024, and an optional "i" and "b" ("16g", "16G", "16GiB", "1.5g").
SIZE = re.compile(r"^(\d+(?:\.\d+)?) ?([kmgtp]?)i?b?$", re.IGNORECASE)
UNITS = {"": 1, "k": 1024, "m": MIB, "g": GIB, "t": 1024**4, "p": 1024**5}

# What switching a memory limit off gives code in the sandbox, said before
# it is done.
WARNING = (
    "Without a memory limit, code in the sandbox can use all of your computer's memory: a runaway build, a "
    "program that leaks, or code that means harm can slow your computer to a crawl, and your own programs are "
    "the ones killed when the memory runs out. With a limit, only the sandbox's programs are."
)


class LimitError(ValueError):
    """
    A limit that isn't one, or a container that has none.
    """


@dataclass(frozen=True)
class Container:
    """
    A container with limits of its own: its key (``vscode``, ``docker``),
    its name as the command says it, and its two settings in the ``.env``.
    """

    key: str
    name: str
    memory_key: str
    processes_key: str


CONTAINERS = (
    Container(key="vscode", name="VS Code container", memory_key="VSCODE_MEMORY", processes_key="VSCODE_PIDS"),
    Container(key="docker", name="Docker daemon", memory_key="DOCKER_MEMORY", processes_key="DOCKER_PIDS"),
)

BY_KEY = {container.key: container for container in CONTAINERS}
KEYS = tuple(container.key for container in CONTAINERS)

# Every setting the limits are, for what goes back when a change can't be made.
ENV_KEYS = tuple(key for container in CONTAINERS for key in (container.memory_key, container.processes_key))
MEMORY_KEYS = tuple(container.memory_key for container in CONTAINERS)


def check_container(name: str) -> Container:
    """
    The container *name* (spaces and case aside) names; an error when it
    has no limits.
    """
    key = name.strip().lower()
    if key not in BY_KEY:
        raise LimitError(f"'{name}' has no limits of its own: {' or '.join(KEYS)}")

    return BY_KEY[key]


def memory_bytes(text: str) -> Optional[int]:
    """
    The size a memory setting says, in bytes, read as Docker reads it; 0 is
    no limit. ``None`` when it isn't a size.
    """
    match = SIZE.match(text.strip())
    if not match:
        return None

    number, unit = match.groups()
    return int(float(number) * UNITS[unit.lower()])


def unlimited(text: str) -> bool:
    """
    Whether a memory setting says there is no limit.
    """
    return memory_bytes(text) == 0


def size_text(size: int) -> str:
    """
    A size the way a profile's ``.env`` writes it: in gigabytes when it is
    a whole number of them, else in megabytes.
    """
    if size % GIB == 0:
        return f"{size // GIB}g"

    return f"{size // MIB}m"


def check_memory(text: str) -> str:
    """
    The setting to write for a memory limit asked for as *text*: ``none``
    is no limit (``NO_LIMIT``); a size is written in megabytes or gigabytes
    (``16GiB`` is ``16g``). An error for anything else, a size smaller than
    ``MIN_MEMORY`` included, ``0`` too: no limit is asked for by name.
    """
    asked = text.strip()
    if asked.lower() == NONE:
        return NO_LIMIT

    size = memory_bytes(asked)
    rule = f"a size such as {MIN_MEMORY_TEXT} or 16g, at least {MIN_MEMORY_TEXT}; or {NONE}, for no limit"

    if size is None:
        raise LimitError(f"'{text}' is not a memory size: {rule}")
    if size < MIN_MEMORY:
        raise LimitError(f"{asked} is too little memory for a container to start in: {rule}")
    if size % MIB:
        raise LimitError(f"{asked} isn't a whole number of megabytes: {rule}")

    return size_text(size)


def check_processes(text: str) -> str:
    """
    The setting to write for a process limit asked for as *text*: a whole
    number from ``MIN_PROCESSES`` to ``MAX_PROCESSES``. A process limit is
    never switched off.
    """
    asked = text.strip()
    rule = f"a whole number from {MIN_PROCESSES} to {MAX_PROCESSES}; a container always has a process limit"

    if not asked.isdigit():
        raise LimitError(f"'{text}' is not a number of processes: {rule}")
    if not MIN_PROCESSES <= int(asked) <= MAX_PROCESSES:
        raise LimitError(f"{asked} processes: {rule}")

    return str(int(asked))


def same_memory(first: str, second: str) -> bool:
    """
    Whether two memory settings say the same size (``8g`` and ``8192m``),
    or the same words when either isn't a size.
    """
    sizes = (memory_bytes(first), memory_bytes(second))
    if None in sizes:
        return first.strip() == second.strip()

    return sizes[0] == sizes[1]


def same_processes(first: str, second: str) -> bool:
    """
    Whether two process settings say the same number.
    """
    if first.strip().isdigit() and second.strip().isdigit():
        return int(first) == int(second)

    return first.strip() == second.strip()


def memory_words(text: str) -> str:
    """
    A memory setting as the command says it: ``16g``, or ``no memory limit``.
    """
    return "no memory limit" if unlimited(text) else f"{text} of memory"


def state(container: Container, env: dict[str, str], defaults: dict[str, str]) -> dict:
    """
    One container's limits, for ``hardcode limits`` and the app: its key
    and name; ``memory`` as the profile has it (compose.yaml's default when
    it doesn't say), ``none`` for no limit, with ``memoryBytes`` (``None``
    for no limit, or a setting that isn't a size) and ``unlimited``; its
    ``processes``; and compose.yaml's defaults for both.
    """
    memory_default = defaults.get(container.memory_key, "")
    processes_default = defaults.get(container.processes_key, "")

    memory = env.get(container.memory_key) or memory_default
    processes = env.get(container.processes_key) or processes_default
    none = unlimited(memory)

    return {
        "key": container.key,
        "name": container.name,
        "memory": NONE if none else memory,
        "memoryBytes": None if none else memory_bytes(memory),
        "unlimited": none,
        "processes": processes,
        "memoryDefault": memory_default,
        "processesDefault": processes_default,
    }


def states(env: dict[str, str], defaults: dict[str, str]) -> list[dict]:
    """
    Every container's limits (``state``), the VS Code container's first.
    """
    return [state(container, env, defaults) for container in CONTAINERS]


def gib_text(size: int) -> str:
    """
    A size in gibibytes, as people read one: ``61.1 GiB``.
    """
    return f"{size / GIB:.1f} GiB"
