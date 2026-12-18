"""The orphan sweep against a real Docker engine."""

import uuid
from collections.abc import Iterator

import pytest
from sandbox_fixtures import OWN_LABEL

from relay_controller.dockerio import docker
from relay_controller.orphans import remove_attempt, sweep
from relay_controller.sandbox_labels import ATTEMPT, INSTANCE, SANDBOX, STORE, attempting

ELSEWHERE = "2" * 32
OTHER = "b" * 16

pytestmark = pytest.mark.docker


@pytest.fixture
def made() -> Iterator[list[tuple[str, str]]]:
    """Every container and network a test creates, removed afterwards even when it fails."""
    items: list[tuple[str, str]] = []
    yield items
    for kind, name in items:
        if kind == "container":
            docker("rm", "--force", "--volumes", name, check=False)
        else:
            docker("network", "rm", name, check=False)


class Lab:
    def __init__(self, image: str, made: list[tuple[str, str]]) -> None:
        self.image, self.made = image, made
        self.store, self.instance = uuid.uuid4().hex[:16], uuid.uuid4().hex

    def container(
        self,
        *,
        store: str | None,
        instance: str | None,
        running: bool,
        attempt: str | None = None,
    ) -> str:
        name = f"relay-orphan-test-{uuid.uuid4().hex[:12]}"
        labels = [f"{SANDBOX}=1", OWN_LABEL]
        labels += [f"{STORE}={store}"] if store else []
        labels += [f"{INSTANCE}={instance}"] if instance else []
        labels += [f"{ATTEMPT}={attempt}"] if attempt else []
        self.made.append(("container", name))
        options = [item for label in labels for item in ("--label", label)]
        docker("create", "--name", name, *options, "--entrypoint", "sleep", self.image, "300")
        if running:
            docker("start", name)
        return name

    def network(self, *, store: str | None, instance: str | None) -> str:
        name = f"relay-orphan-test-{uuid.uuid4().hex[:12]}"
        labels = [f"{SANDBOX}=1", OWN_LABEL]
        labels += [f"{STORE}={store}"] if store else []
        labels += [f"{INSTANCE}={instance}"] if instance else []
        self.made.append(("network", name))
        docker("network", "create", *[i for label in labels for i in ("--label", label)], name)
        return name

    def containers(self) -> set[str]:
        return {n for kind, n in self.made if kind == "container" and exists(n)}

    def networks(self) -> set[str]:
        return {n for kind, n in self.made if kind == "network" and network_exists(n)}


def exists(name: str) -> bool:
    return bool(docker("ps", "--all", "--quiet", "--filter", f"name=^{name}$").strip())


def network_exists(name: str) -> bool:
    return bool(docker("network", "ls", "--quiet", "--filter", f"name=^{name}$").strip())


@pytest.fixture
def lab(docker_image: str, made: list[tuple[str, str]]) -> Lab:
    return Lab(docker_image, made)


def test_the_start_sweep_removes_everything_this_store_labelled_whoever_made_it(lab: Lab) -> None:
    other = lab.container(store=lab.store, instance=ELSEWHERE, running=False)
    mine = lab.container(store=lab.store, instance=lab.instance, running=True)
    net_other = lab.network(store=lab.store, instance=ELSEWHERE)
    net_mine = lab.network(store=lab.store, instance=lab.instance)
    swept = sweep(lab.store, lab.instance, all_states=True)
    assert (swept.containers, swept.networks) == (2, 2)
    assert not ({other, mine} & lab.containers())
    assert not ({net_other, net_mine} & lab.networks())


def test_a_container_of_another_instance_is_removed_even_while_running(lab: Lab) -> None:
    other = lab.container(store=lab.store, instance=ELSEWHERE, running=True)
    assert sweep(lab.store, lab.instance, all_states=False).containers == 1
    assert other not in lab.containers()


def test_another_stores_objects_survive_both_sweeps(lab: Lab) -> None:
    foreign = lab.container(store=OTHER, instance=ELSEWHERE, running=False)
    net = lab.network(store=OTHER, instance=ELSEWHERE)
    for everything in (False, True):
        swept = sweep(lab.store, lab.instance, all_states=everything)
        assert (swept.containers, swept.networks) == (0, 0)
    assert foreign in lab.containers()
    assert net in lab.networks()


def test_an_object_with_only_the_sandbox_label_is_counted_and_survives(lab: Lab) -> None:
    bare = lab.container(store=None, instance=None, running=False)
    net = lab.network(store=None, instance=None)
    for everything in (False, True):
        swept = sweep(lab.store, lab.instance, all_states=everything)
        assert (swept.containers, swept.networks) == (0, 0)
        assert swept.unlabelled >= 2
    assert bare in lab.containers()
    assert net in lab.networks()


def test_between_cycles_this_instances_running_container_survives_and_an_exited_one_goes(
    lab: Lab,
) -> None:
    running = lab.container(store=lab.store, instance=lab.instance, running=True)
    exited = lab.container(store=lab.store, instance=lab.instance, running=False)
    swept = sweep(lab.store, lab.instance, all_states=False)
    assert swept.containers == 1
    assert running in lab.containers()
    assert exited not in lab.containers()


def test_between_cycles_this_instances_network_survives_and_another_instances_goes(
    lab: Lab,
) -> None:
    mine = lab.network(store=lab.store, instance=lab.instance)
    other = lab.network(store=lab.store, instance=ELSEWHERE)
    assert sweep(lab.store, lab.instance, all_states=False).networks == 1
    assert mine in lab.networks()
    assert other not in lab.networks()


def test_a_second_sweep_finds_nothing_left(lab: Lab) -> None:
    lab.container(store=lab.store, instance=ELSEWHERE, running=False)
    lab.network(store=lab.store, instance=ELSEWHERE)
    assert sweep(lab.store, lab.instance, all_states=True)[:2] == (1, 1)
    assert sweep(lab.store, lab.instance, all_states=True)[:2] == (0, 0)


def test_removing_an_attempt_takes_its_containers_and_leaves_a_sibling(lab: Lab) -> None:
    key = f"run-{uuid.uuid4().hex[:8]}/api-1"
    mine = lab.container(store=lab.store, instance=lab.instance, running=True, attempt=key)
    sibling = lab.container(store=lab.store, instance=lab.instance, running=True, attempt=f"{key}0")
    assert remove_attempt(key) == 1
    assert mine not in lab.containers()
    assert sibling in lab.containers()


def test_the_sweep_reads_the_attempt_label_and_leaves_a_live_attempts_created_container(
    lab: Lab,
) -> None:
    live = f"run-{uuid.uuid4().hex[:8]}/api-1"
    kept = lab.container(store=lab.store, instance=lab.instance, running=False, attempt=live)
    stale = lab.container(
        store=lab.store, instance=lab.instance, running=False, attempt=f"{live}-old"
    )
    with attempting(live):
        assert sweep(lab.store, lab.instance, all_states=False).containers == 1
    assert kept in lab.containers()
    assert stale not in lab.containers()
