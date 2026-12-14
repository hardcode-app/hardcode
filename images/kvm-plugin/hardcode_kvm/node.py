"""
The node's /dev/kvm: what the probe sees of it, the file it reports that in,
and the rule that decides whether the plugin advertises KVM on this node.

The rule: /dev/kvm exists, is KVM's character device (10:232), belongs to
the group the chart names (kvm.group) and is read-write for that group.
Pods that use KVM get that group as a supplementary group, and run qemu as
an unprivileged user: on a node where any of this isn't so, their qemu
couldn't open the device, so the plugin advertises nothing there and the
scheduler places them elsewhere.

Standard library only: the probe imports nothing else.
"""

from __future__ import annotations

import json
import math
import os
import stat
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Optional

# KVM's device: a misc device, whose minor number the kernel fixes.
KVM_MAJOR = 10
KVM_MINOR = 232

# The read and write bits for a file's group.
GROUP_READ_WRITE = stat.S_IRGRP | stat.S_IWGRP

# How often the probe looks, and how old its report may get before the
# plugin stops believing it: three missed looks.
PROBE_INTERVAL = 10.0
STALE_AFTER = 3 * PROBE_INTERVAL

# How far ahead of the plugin's clock a report may be dated: the two
# containers share the node's clock, so a report from further ahead is
# broken, or not the probe's.
FUTURE_TOLERANCE = 5.0

# A report's fields, and what each must be: bool is bool here, never an int.
REPORT_FIELDS = {
    "exists": bool,
    "character": bool,
    "major": int,
    "minor": int,
    "gid": int,
    "mode": int,
    "error": str,
}


@dataclass(frozen=True)
class Facts:
    """
    What stat says of the node's /dev/kvm, as the probe saw it.

    ``exists`` is False when there is none; ``error`` holds why stat failed
    for any other reason. The rest describe the file when there is one:
    whether it is a character device, its device numbers, its group and
    its permission bits.
    """

    exists: bool
    character: bool = False
    major: int = 0
    minor: int = 0
    gid: int = -1
    mode: int = 0
    error: str = ""

    @classmethod
    def of(cls, path: Path, look: Callable[[Path], os.stat_result] = os.lstat) -> "Facts":
        """
        The facts about *path*, looked at with *look* (lstat: a symbolic
        link at /dev/kvm is a link, not the device, to the rule).
        """
        try:
            found = look(path)
        except FileNotFoundError:
            return cls(exists=False)
        except OSError as error:
            return cls(exists=False, error=f"{error.strerror or error} ({path})")

        character = stat.S_ISCHR(found.st_mode)

        return cls(
            exists=True,
            character=character,
            major=os.major(found.st_rdev) if character else 0,
            minor=os.minor(found.st_rdev) if character else 0,
            gid=found.st_gid,
            mode=stat.S_IMODE(found.st_mode),
        )


@dataclass(frozen=True)
class Verdict:
    """
    Whether the plugin advertises KVM on this node, and why, in words for
    its log.
    """

    advertise: bool
    reason: str


def judge(facts: Facts, group: int) -> Verdict:
    """
    The rule: whether a node whose /dev/kvm is as *facts* say can give KVM
    to unprivileged containers that have *group* as a supplementary group.
    """
    if facts.error:
        return Verdict(False, f"the node's /dev/kvm can't be looked at: {facts.error}")

    if not facts.exists:
        return Verdict(
            False,
            "this node has no /dev/kvm (virtualisation is off in its firmware, "
            "or the kvm_intel or kvm_amd module isn't loaded)",
        )

    if not facts.character:
        return Verdict(False, "the node's /dev/kvm isn't a character device")

    if (facts.major, facts.minor) != (KVM_MAJOR, KVM_MINOR):
        return Verdict(
            False,
            f"the node's /dev/kvm is device {facts.major}:{facts.minor}, not KVM's ({KVM_MAJOR}:{KVM_MINOR})",
        )

    if facts.gid != group:
        return Verdict(
            False,
            f"the node's /dev/kvm belongs to group {facts.gid}, not to kvm.group ({group}): "
            "set kvm.group to the gid that owns /dev/kvm on the nodes (stat -c %g /dev/kvm)",
        )

    if facts.mode & GROUP_READ_WRITE != GROUP_READ_WRITE:
        return Verdict(
            False,
            f"the node's /dev/kvm isn't read-write for its group (mode {facts.mode:04o}; "
            "the usual udev rule makes it 0660)",
        )

    return Verdict(
        True,
        f"the node's /dev/kvm is KVM's device, of group {group}, read-write for that group (mode {facts.mode:04o})",
    )


# ---------------------------------------------------------------------------
# The probe's report: a small JSON file the two containers share
# ---------------------------------------------------------------------------


def write_report(path: Path, facts: Facts, now: float) -> None:
    """
    Write *facts* to *path*, with when they were seen: to a file beside it
    first, then moved over it, so the plugin never reads half a report.
    """
    report = {"checked": now, **asdict(facts)}
    partial = path.with_name(path.name + ".partial")

    partial.write_text(json.dumps(report) + "\n", encoding="utf-8")
    os.chmod(partial, 0o644)
    os.replace(partial, path)


def read_report(path: Path, group: int, now: float, stale_after: float = STALE_AFTER) -> Verdict:
    """
    The verdict on the probe's last report at *path*. None, one that can't
    be read, one whose fields aren't what the probe writes (each of its
    type), one dated in the future, or one older than *stale_after*
    seconds: each advertises nothing, since the node may have changed
    since, and none of them stops the plugin.
    """
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Verdict(False, "the probe hasn't reported on the node's /dev/kvm yet")
    except (OSError, ValueError) as error:
        return Verdict(False, f"the probe's report ({path}) can't be read: {error}")

    problem = report_problem(report)
    if problem:
        return Verdict(False, f"the probe's report ({path}) isn't one: {problem}")

    # Without the age in the words: the log says each reason once.
    checked = report["checked"]
    if checked - now > FUTURE_TOLERANCE:
        return Verdict(False, "the probe's report is dated in the future: it can't be trusted")
    if now - checked > stale_after:
        return Verdict(False, f"the probe hasn't reported for more than {stale_after:.0f} seconds: it may have stopped")

    facts = Facts(**{name: report[name] for name in REPORT_FIELDS})
    return judge(facts, group)


def report_problem(report: object) -> str:
    """
    What is wrong with a report as read, in words; "" when nothing is: an
    object with a finite time ("checked") and each of REPORT_FIELDS, of its
    type, and nothing else.
    """
    if not isinstance(report, dict):
        return f"it is {type(report).__name__}, not an object"

    checked = report.get("checked")
    if isinstance(checked, bool) or not isinstance(checked, (int, float)) or not math.isfinite(checked):
        return f"its time is {checked!r}"

    fields = set(report) - {"checked"}
    if fields != set(REPORT_FIELDS):
        return f"it has {sorted(fields)}, not {sorted(REPORT_FIELDS)}"

    for name, kind in REPORT_FIELDS.items():
        if type(report[name]) is not kind:
            return f"its {name} is {report[name]!r}, not a {kind.__name__}"

    return ""


def probe(
    device: Path,
    report: Path,
    interval: float = PROBE_INTERVAL,
    look: Callable[[Path], os.stat_result] = os.lstat,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = print,
    rounds: Optional[int] = None,
) -> None:
    """
    Look at *device* every *interval* seconds and write what was seen to
    *report*; say so in the log when it changes. Forever, or *rounds*
    times.
    """
    last: Optional[Facts] = None
    done = 0

    while rounds is None or done < rounds:
        facts = Facts.of(device, look)
        write_report(report, facts, clock())

        if facts != last:
            log(f"probe: {describe(facts)}")
            last = facts

        done += 1
        if rounds is None or done < rounds:
            sleep(interval)


def describe(facts: Facts) -> str:
    """
    *facts* in a line for the probe's log.
    """
    if facts.error:
        return f"can't look at /dev/kvm: {facts.error}"
    if not facts.exists:
        return "no /dev/kvm"
    if not facts.character:
        return f"/dev/kvm is there, not a character device, group {facts.gid}, mode {facts.mode:04o}"

    return f"/dev/kvm is device {facts.major}:{facts.minor}, group {facts.gid}, mode {facts.mode:04o}"
