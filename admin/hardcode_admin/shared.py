"""
The cluster's shared list: what every profile on the cluster has, those
made later included, besides its own and the chart's.

It is one ConfigMap in the release's namespace, ``hardcode-shared``, which
the admin makes the first time an admin writes to it (``helm upgrade``
never resets it, as Helm doesn't own it), with the shared forwards as a
JSON list of ``{name, port}`` under ``forwards.json``. Nothing of it is
copied into the profiles: the operator reads it as it reconciles each one
(``with_shared`` puts it beside the chart's profileDefaults, as every
profile inherits both), and a profile switches one of its forwards off
with an entry of its own.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Optional

from . import manifests
from .k8s import ApiError, K8s

NAME = "hardcode-shared"
FORWARDS = "forwards.json"

# The labels it is made with: the admin's, as the accounts' Secret has.
LABELS = {"app.kubernetes.io/name": "hardcode-admin"}


@dataclass
class Shared:
    """
    The shared list as the ConfigMap has it: the ``forwards`` (each a dict
    with a ``name`` and a ``port``, as written), the ConfigMap's
    ``version`` (``None`` while there is none), and ``problem``: what keeps
    a part of it from being read (that part counts as empty meanwhile, so
    that nothing it can't make sense of is served).
    """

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
    text = data.get(FORWARDS) or "[]"

    try:
        forwards: Any = json.loads(text)
    except ValueError:
        forwards = None

    if not isinstance(forwards, list) or not all(isinstance(item, dict) for item in forwards):
        problem = f"the ConfigMap {NAME}'s {FORWARDS} isn't a JSON list of {{name, port}}: no shared forward is served"
        return Shared(version=version, problem=problem)

    return Shared(forwards=forwards, version=version)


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
    data = {FORWARDS: json.dumps(shared.forwards)}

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
    return {**(defaults or {}), manifests.SHARED: {"forwards": list(shared.forwards)}}


def is_conflict(error: ApiError) -> bool:
    """
    Whether a write was refused because the ConfigMap moved meanwhile, or
    was made by another write: worth reading again and redoing.
    """
    return error.status == 409
