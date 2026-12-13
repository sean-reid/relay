"""A carried task runs again when the lock its run installed changed, through a real install."""

import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from carry_support import again, record_of
from control_support import playing
from deps_support import PYPROJECT, index, lock, wheel
from question_support import Ticking
from sandbox_fixtures import leftovers, remove_leftovers
from slice_support import GOOD, init_repo, submit_slice_to

from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.deps import Dependencies
from relay_controller.environments import Sandboxes
from relay_controller.local import carry
from relay_domain.states import RunState, TaskState
from relay_store.backend import Backend, file_backend
from repo_fixture import Repo

pytestmark = pytest.mark.docker

IMPORTS = 'python -c "import relaytest_pkg" && "$@"'
TASKS = ["api", "cli", "guide"]


@pytest.fixture(autouse=True)
def clean() -> Iterator[None]:
    before = set(leftovers())
    yield
    found = [item for item in leftovers() if item not in before]
    remove_leftovers()
    assert found == []


def importing(checks: dict[str, Any]) -> None:
    for check in checks["checks"]:
        check["argv"] = ["sh", "-c", IMPORTS, "sh", *check["argv"]]


class Project:
    def __init__(self, tmp_path: Path, image: str, served: Any, wheels: list[Any]) -> None:
        self.wheels = wheels
        self.served = served
        self.image = image
        self.backend: Backend = file_backend(tmp_path / "store")
        self.repo: Repo = init_repo(tmp_path / "project")
        self.repo.write("pyproject.toml", PYPROJECT)
        self.clock = Ticking()
        self.cache = tmp_path / "cache"
        self.locked(0)

    def locked(self, which: int) -> None:
        self.repo.write("uv.lock", lock({"relaytest-pkg": self.wheels[which]}))
        self.repo.commit(f"lock {which}")

    def submit(self, from_run: str | None = None) -> str:
        if from_run is None:
            return submit_slice_to(
                self.repo, self.backend.records, self.backend.inputs, acceptance=importing
            )
        return again(self.backend, self.repo, from_run, acceptance=importing)

    def work(self, run_id: str, image: str | None = None) -> list[str]:
        sandboxes = Sandboxes(DockerSandbox(image or self.image))
        deps = Dependencies(self.cache, egress={"python": self.served.egress()})
        seen: list[str] = []
        done = carry(
            self.backend.records,
            self.backend.inputs,
            self.backend.scratch,
            run_id,
            playing(seen, GOOD),
            self.clock,
            evidence=self.backend.evidence,
            bundles=self.backend.bundles,
            runner=ContainerRunner(sandboxes),
            dependencies=lambda source, names: deps.prepare(sandboxes, source, names),
        )
        assert done.state is RunState.PUBLISHING, seen
        return sorted(seen)

    def digests(self, run_id: str) -> set[str | None]:
        """What the checks that accepted each task recorded, whether the run ran them or took
        the task over."""
        found: set[str | None] = set()
        for task in self.backend.records.tasks(run_id):
            if task.carried is not None:
                found |= {check.dependency_digest for check in task.carried.checks}
                continue
            for attempt in self.backend.records.attempts(run_id, task.task_id):
                found |= {check.dependency_digest for check in attempt.checks}
        return found


@pytest.fixture
def project(tmp_path: Path, docker_image: str) -> Iterator[Project]:
    built = [wheel("relaytest_pkg", "1.0"), wheel("relaytest_pkg", "2.0")]
    with index(tmp_path, {"relaytest-pkg": dict(built)}) as served:
        yield Project(tmp_path, docker_image, served, built)


@pytest.fixture
def derived(docker_image: str) -> Iterator[str]:
    """An image with the same contents as the sandbox image under another id."""
    name = f"relay-test-derived-{uuid.uuid4().hex[:12]}"
    subprocess.run(
        ["docker", "build", "-q", "-t", name, "-"],
        input=f"FROM {docker_image}\nLABEL relay-test={name}\n",
        text=True,
        check=True,
        capture_output=True,
    )
    yield name
    subprocess.run(["docker", "rmi", "-f", name], check=False, capture_output=True)


def test_a_task_carries_when_its_run_installed_the_same_lock(project: Project) -> None:
    earlier = project.submit()
    assert project.work(earlier) == [f"{name}-1" for name in TASKS]
    (recorded,) = project.digests(earlier)
    assert recorded is not None

    later = project.submit(earlier)

    assert project.work(later) == []
    assert project.digests(later) == {recorded}
    assert {task.state for task in project.backend.records.tasks(later)} == {TaskState.ACCEPTED}


def test_a_changed_lock_reopens_every_carried_task(
    project: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    earlier = project.submit()
    project.work(earlier)
    (before,) = project.digests(earlier)
    project.locked(1)
    later = project.submit(earlier)
    assert [item.id for item in record_of(project.backend, later).carried] == TASKS

    assert project.work(later) == [f"{name}-1" for name in TASKS]

    said = capsys.readouterr().err
    assert "task api is not carried" in said
    assert "dependencies changed in environment" in said
    (after,) = project.digests(later)
    assert after is not None
    assert after != before
    tasks = project.backend.records.tasks(later)
    assert all(task.carried is None for task in tasks)


def test_a_new_image_with_the_same_lock_still_carries(project: Project, derived: str) -> None:
    earlier = project.submit()
    project.work(earlier)
    later = project.submit(earlier)

    assert project.work(later, derived) == []
    assert project.digests(later) == project.digests(earlier)


def test_a_change_to_pyproject_alone_still_carries(project: Project) -> None:
    earlier = project.submit()
    project.work(earlier)
    project.repo.write("pyproject.toml", PYPROJECT + b"\n[tool.example]\nkey = 1\n")
    project.repo.commit("edit the manifest")
    later = project.submit(earlier)

    assert project.work(later) == []
    assert project.digests(later) == project.digests(earlier)
