"""Removing the containers and networks a dead process left behind, found by label alone."""

from typing import NamedTuple

from relay_controller.dockerio import docker
from relay_controller.sandbox_labels import INSTANCE, SANDBOX, STORE

__all__ = ["Swept", "sweep"]

CONTAINERS = f'{{{{.ID}}}}\t{{{{.State}}}}\t{{{{.Label "{STORE}"}}}}\t{{{{.Label "{INSTANCE}"}}}}'
NETWORKS = f'{{{{.ID}}}}\t\t{{{{.Label "{STORE}"}}}}\t{{{{.Label "{INSTANCE}"}}}}'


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


def _list(*command: str, template: str) -> list[_Found]:
    filtered = (*command, "--filter", f"label={SANDBOX}=1", "--format", template)
    found = []
    for line in docker(*filtered).splitlines():
        if line:
            found.append(_Found(*[*line.split("\t"), "", "", "", ""][:4]))
    return found


def _removed(*command: str) -> int:
    """One when docker reports removing the object, none when it could not or it was gone."""
    return 1 if docker(*command, check=False).strip() else 0


def sweep(store_label: str, instance: str, *, all_states: bool) -> Swept:
    """Remove this store's leftover containers, then its leftover networks.

    With `all_states`, everything carrying `store_label` goes. Without it, objects of other
    instances of the store go, and so do this instance's containers that are not running.
    Objects of other stores stay. Objects labelled only as the sandbox's are counted, not removed.
    Raises SandboxError when docker cannot list; a removal that fails is skipped.
    """
    containers = _list("ps", "--all", template=CONTAINERS)
    networks = _list("network", "ls", template=NETWORKS)
    unlabelled = sum(1 for item in (*containers, *networks) if not item.store)

    def doomed(items: list[_Found]) -> list[str]:
        return [
            item.id
            for item in items
            if item.store == store_label
            and (all_states or item.instance != instance or item.state not in ("", "running"))
        ]

    gone = sum(_removed("rm", "--force", "--volumes", id) for id in doomed(containers))
    dropped = sum(_removed("network", "rm", id) for id in doomed(networks))
    return Swept(gone, dropped, unlabelled)
