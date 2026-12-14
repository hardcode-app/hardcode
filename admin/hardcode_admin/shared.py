"""
The cluster's shared list: what every profile on the cluster has, those
made later included, besides its own and the chart's.

While the chart's ``admin.declarative`` is on, the chart's values are the
only source of a profile's configuration: the admin writes nothing here,
and the operator and the admin read the list as empty (``Shared()``),
whatever the ConfigMap holds.

It is one ConfigMap in the release's namespace, ``hardcode-shared``, which
the admin makes the first time an admin writes to it (``helm upgrade``
never resets it, as Helm doesn't own it), with the shared allowlist
entries under ``allowlist.txt`` (in the allowlist's own form) and the
shared forwards as a JSON list of ``{name, port}`` under ``forwards.json``.
Nothing of it is copied into the profiles: the operator reads it as it
reconciles each one (``with_shared`` puts it beside the chart's
profileDefaults, as every profile inherits both), and a profile switches
one of its entries off with an ``off`` line, as it does one HardCode
provides, and one of its forwards with an entry of its own.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Optional

from hardcode_cli import allowlist

from . import manifests
from .k8s import ApiError, K8s

NAME = "hardcode-shared"
ALLOWLIST = "allowlist.txt"
FORWARDS = "forwards.json"

# The labels it is made with: the admin's, as the accounts' Secret has.
LABELS = {"app.kubernetes.io/name": "hardcode-admin"}


@dataclass
class Shared:
    """
    The shared list as the ConfigMap has it: the ``allowlist`` (its text),
    the ``forwards`` (each a dict with a ``name`` and a ``port``, as
    written), the ConfigMap's ``version`` (``None`` while there is none),
    and ``problem``: what keeps a part of it from being read (that part
    counts as empty meanwhile, so that nothing it can't make sense of is
    served).
    """

    allowlist: str = ""
    forwards: list[dict] = field(default_factory=list)
    version: Optional[str] = None
    problem: str = ""


def path(namespace: str) -> str:
    """
    The REST path of the ConfigMap in *namespace*.
    """
    return f"/api/v1/namespaces/{namespace}/configmaps/{NAME}"


def from_config_map(config_map: Optional[dict]) -> Shared:
    """
    The shared list a ConfigMap holds; an empty one without it.

    Forwards that aren't a JSON list of objects (an edit with kubectl gone
    wrong) are none, and ``problem`` says so: a list nobody can read is
    better served as nothing than guessed at.
    """
    if not config_map:
        return Shared()

    data = config_map.get("data") or {}
    version = (config_map.get("metadata") or {}).get("resourceVersion")
    entries = str(data.get(ALLOWLIST) or "")
    text = data.get(FORWARDS) or "[]"

    try:
        forwards: Any = json.loads(text)
    except ValueError:
        forwards = None

    if not isinstance(forwards, list) or not all(isinstance(item, dict) for item in forwards):
        problem = f"the ConfigMap {NAME}'s {FORWARDS} isn't a JSON list of {{name, port}}: no shared forward is served"
        return Shared(allowlist=entries, version=version, problem=problem)

    return Shared(allowlist=entries, forwards=forwards, version=version)


def read(k8s: K8s, namespace: str) -> Shared:
    """
    The shared list of *namespace*, as it is now.
    """
    return from_config_map(k8s.get(path(namespace)))


def write(k8s: K8s, namespace: str, shared: Shared) -> None:
    """
    Write *shared* as its new content, on the version it was read at: the
    ConfigMap is made when there was none, and refused (``ApiError`` 409)
    when somebody else wrote it, or made it, meanwhile.
    """
    data = {ALLOWLIST: shared.allowlist, FORWARDS: json.dumps(shared.forwards)}

    if shared.version is None:
        config_map = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": NAME, "namespace": namespace, "labels": dict(LABELS)},
            "data": data,
        }

        k8s.create(f"/api/v1/namespaces/{namespace}/configmaps", config_map)
        return

    k8s.merge_patch(path(namespace), {"metadata": {"resourceVersion": shared.version}, "data": data})


def with_shared(defaults: Optional[dict], shared: Shared) -> dict:
    """
    The chart's profileDefaults (*defaults*) with the shared list in them,
    under ``manifests.SHARED``: everything every profile inherits, as
    ``manifests.effective_spec`` takes it.
    """
    inherited = {"allowlist": shared.allowlist, "forwards": list(shared.forwards)}

    return {**(defaults or {}), manifests.SHARED: inherited}


def is_conflict(error: ApiError) -> bool:
    """
    Whether a write was refused because the ConfigMap moved meanwhile, or
    was made by another write: worth reading again and redoing.
    """
    return error.status == 409


def _allow_one(text: str, entry: str, flag: str, chart: str) -> tuple[str, str]:
    """
    The shared list's *text* with one entry allowed with *flag*, and what
    to say about it: added at the end, or given the access asked for in
    place. One every profile has already, with as much access, from
    HardCode or from the chart's shared list (*chart*), is nothing to add.
    """
    entry = allowlist.canonical(entry, flag)
    shown = entry + (f" ({flag})" if flag else "")
    ssh = flag == "ssh"

    problem = allowlist.validate(entry, flag)
    if problem:
        raise allowlist.AllowlistError(problem)

    # HardCode's own blocks every profile has (no language's), and the
    # chart's shared list.
    chart_list = allowlist.SharedList(chart, allowlist.CHART, allowlist.CHART_SECTION)
    everyone = [item for item in allowlist.providers([], entry, ssh, [chart_list]) if item.flag in (flag, "rw")]
    if everyone:
        return text, f"{shown} is already allowed: every profile has it ({everyone[0].section})"

    lines = text.splitlines()
    line = allowlist.format_entry(entry, flag)
    existing = allowlist.find(text, entry, ssh)

    if existing and existing[0].enabled and existing[0].flag == flag:
        return text, f"{shown} is already allowed on every profile"

    if existing:
        lines[existing[0].line] = line
    else:
        lines.append(line)

    return "\n".join(lines) + "\n", f"allowed {shown} on every profile"


def _remove_one(text: str, entry: str, flag: str) -> tuple[str, str]:
    """
    The shared list's *text* without one entry (its HTTPS form, or with
    *flag* ssh its SSH form), and what to say about it.
    """
    ssh = flag == "ssh"
    shown = allowlist.canonical(entry) + (" (ssh)" if ssh else "")

    after = allowlist.remove_entry(text, entry, ssh=ssh)
    if after == text:
        raise allowlist.AllowlistError(f"{shown} isn't one of the shared entries")

    return after, f"removed {shown} from every profile"


def edit_allowlist(text: str, op: str, entry: str, flag: str, chart: str = "") -> tuple[str, str]:
    """
    The shared list's allowlist *text* after one edit (``op`` ``add``,
    with *flag*, or ``remove``), and what to say about it; the text is
    unchanged when there is nothing to do. ``github:OWNER/REPO`` stands for
    its two entries, as in a profile's. ``AllowlistError`` for an entry
    that isn't one, or one to remove that isn't there. *chart* is the
    chart's shared list (``profileDefaults.sharedAllowlist``), whose
    entries every profile has already.
    """

    def edit(current: str, one: str, access: str) -> tuple[str, str]:
        if op == "add":
            return _allow_one(current, one, access, chart)
        return _remove_one(current, one, access)

    entries = allowlist.github_entries(entry)
    if entries is None:
        return edit(text, entry, flag)

    if flag == "ssh":
        raise allowlist.AllowlistError("github: is git and GitHub's API over HTTPS: read-only, or rw to push")

    messages = []
    for one in entries:
        text, message = edit(text, one, flag)
        messages.append(message)

    return text, "; ".join(messages)
