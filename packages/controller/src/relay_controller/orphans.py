"""Removing the containers and networks a dead process left behind, found by label alone."""

import re
from typing import NamedTuple

from relay_controller.dockerio import SandboxError, docker
from relay_controller.sandbox_labels import ATTEMPT, INSTANCE, SANDBOX, STORE, live_attempts

__all__ = ["Swept", "remove_attempt", "remove_instance", "sweep"]

STORE_LABEL = re.compile("[0-9a-f]{16}")
LABELS = "\t".join(f'{{{{.Label "{label}"}}}}' for label in (STORE, INSTANCE, ATTEMPT))
CONTAINERS = f"{{{{.ID}}}}\t{{{{.State}}}}\t{LABELS}"
NETWORKS = f"{{{{.ID}}}}\t\t{LABELS}"


class Swept(NamedTuple):
    """What a sweep removed, and the sandbox objects with no store label it left alone."""

    containers: int
    networks: int
    unlabelled: int


class _Found(NamedTuple):
    id: str
    state: str
    store: str
    instance: str
    attempt: str


def _list(*command: str, template: str) -> list[_Found]:
    filtered = (*command, "--filter", f"label={SANDBOX}=1", "--format", template)
    found = []
    for line in docker(*filtered).splitlines():
        if line:
            found.append(_Found(*[*line.split("\t"), "", "", "", "", ""][:5]))
    return found


def _removed(*command: str) -> int:
    """One when docker reports removing the object, none when it could not or it was gone."""
    try:
        return 1 if docker(*command, check=False).strip() else 0
    except SandboxError:
        return 0


def sweep(store_label: str, instance: str, *, all_states: bool) -> Swept:
    """Remove this store's leftover containers, then its leftover networks.

    With `all_states`, everything carrying `store_label` goes. Without it, objects of other
    instances of the store go, and so do this instance's containers that are not running.
    Objects of other stores stay. Objects labelled only as the sandbox's are counted, not removed.
    Raises ValueError for a `store_label` that is not 16 hex digits or an empty `instance`, and
    SandboxError when docker cannot list; a removal that fails is skipped.

    Objects whose attempt label names an attempt running in this process stay: a live attempt
    passes through state `created`. With `all_states` the caller holds the store's worker lock,
    since running containers of other instances of the store are removed too.
    """
    if not STORE_LABEL.fullmatch(store_label) or not instance:
        raise ValueError("a sweep needs a 16 hex digit store label and a non-empty instance")
    containers = _list("ps", "--all", template=CONTAINERS)
    networks = _list("network", "ls", template=NETWORKS)
    unlabelled = sum(1 for item in (*containers, *networks) if not item.store)
    live = live_attempts()

    def doomed(items: list[_Found]) -> list[str]:
        return [
            item.id
            for item in items
            if item.store
            and item.store == store_label
            and item.attempt not in live
            and (all_states or item.instance != instance or item.state not in ("", "running"))
        ]

    gone = sum(_removed("rm", "--force", "--volumes", id) for id in doomed(containers))
    dropped = sum(_removed("network", "rm", id) for id in doomed(networks))
    return Swept(gone, dropped, unlabelled)


def remove_instance(store_label: str, instance: str) -> Swept:
    """Remove every container and network of this instance of the store, running or not.

    Instances of the same store keep theirs. Raises ValueError for a `store_label` that is not 16
    hex digits or an empty `instance`, and SandboxError when docker cannot list; a removal that
    fails is skipped.
    """
    if not STORE_LABEL.fullmatch(store_label) or not instance:
        raise ValueError("a removal needs a 16 hex digit store label and a non-empty instance")
    containers = _list("ps", "--all", template=CONTAINERS)
    networks = _list("network", "ls", template=NETWORKS)

    def ours(items: list[_Found]) -> list[str]:
        return [i.id for i in items if i.store == store_label and i.instance == instance]

    gone = sum(_removed("rm", "--force", "--volumes", id) for id in ours(containers))
    dropped = sum(_removed("network", "rm", id) for id in ours(networks))
    return Swept(gone, dropped, 0)


def remove_attempt(key: str) -> int:
    """Remove every container labelled with the attempt `key`, running or not; how many went.

    Removing them returns the sandbox call that started them. Raises ValueError for an empty
    `key` and SandboxError when docker cannot list; a removal that fails is skipped.
    """
    if not key:
        raise ValueError("a removal needs an attempt key")
    found = docker(
        *("ps", "--all", "--quiet"),
        *("--filter", f"label={SANDBOX}=1", "--filter", f"label={ATTEMPT}={key}"),
    )
    return sum(_removed("rm", "--force", "--volumes", id) for id in found.split())
