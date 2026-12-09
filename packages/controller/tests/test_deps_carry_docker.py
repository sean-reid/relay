"""A real run over a real lock: its checks, its combined verification and a resumed carry."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from deps_support import PYPROJECT, index, lock, wheel
from question_support import Ticking
from sandbox_fixtures import leftovers, remove_leftovers
from slice_support import GOOD, init_repo, submit_local_slice

from bundle_fixture import seam
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.deps import Dependencies
from relay_controller.deps_cache import Cache
from relay_controller.environments import Sandboxes
from relay_controller.local import carry
from relay_controller.scripted import ScriptedWorker
from relay_domain.states import RunState
from relay_store.local import LocalStore
from repo_fixture import Repo

pytestmark = pytest.mark.docker

IMPORTS = 'python -c "import relaytest_pkg" && "$@"'


@pytest.fixture(autouse=True)
def clean() -> Iterator[None]:
    before = set(leftovers())
    yield
    found = [item for item in leftovers() if item not in before]
    remove_leftovers()
    assert found == []


def importing(checks: dict[str, Any]) -> None:
    """Every check first imports the package the lock installs, then does what it did."""
    for check in checks["checks"]:
        check["argv"] = ["sh", "-c", IMPORTS, "sh", *check["argv"]]


class Project:
    def __init__(self, tmp_path: Path, docker_image: str, served: Any) -> None:
        built = wheel("relaytest_pkg")
        self.repo: Repo = init_repo(tmp_path / "project")
        self.repo.write("uv.lock", lock({"relaytest-pkg": built}))
        self.repo.write("pyproject.toml", PYPROJECT)
        self.repo.commit("add the lock")
        self.store = LocalStore(tmp_path / "store")
        self.run_id = submit_local_slice(self.repo, self.store, None, importing)
        self.cache = tmp_path / "cache"
        self.served = served
        self.sandboxes = Sandboxes(DockerSandbox(docker_image))
        self.clock = Ticking()

    def carry(self, **options: Any) -> Any:
        deps = Dependencies(self.cache, egress={"python": self.served.egress()})
        return carry(
            *seam(self.store),
            self.run_id,
            lambda workspace: ScriptedWorker(GOOD, workspace.commit_all),
            self.clock,
            runner=ContainerRunner(self.sandboxes),
            dependencies=lambda source, names: deps.prepare(self.sandboxes, source, names),
            **options,
        )

    def logs(self) -> list[Path]:
        return sorted((self.store.root / "runs" / self.run_id).rglob("*.log"))

    def entries(self) -> list[Path]:
        return sorted((self.cache / "entries").iterdir())

    def why(self) -> str:
        """What the run says about itself: its last events, each task's state and blocker, each
        attempt's detail, the notices, and what the index was asked for."""
        lines = [f"event: {e.rationale}" for e in self.store.events(self.run_id)[-6:]]
        for task in self.store.tasks(self.run_id):
            lines.append(f"task {task.task_id}: {task.state.value} {task.blocker!r}")
            for attempt in self.store.attempts(self.run_id, task.task_id):
                lines.append(
                    f"  attempt {attempt.number}: {attempt.state.value} {attempt.detail!r}"
                )
        notices = self.store.root / "loop" / "notices.jsonl"
        if notices.exists():
            lines.append(f"notices: {notices.read_text()[-600:]}")
        lines.append(f"index: {self.served.served}")
        return "\n".join(lines)


@pytest.fixture
def project(tmp_path: Path, docker_image: str) -> Iterator[Project]:
    built = wheel("relaytest_pkg")
    with index(tmp_path, {"relaytest-pkg": {built[0]: built[1]}}) as served:
        yield Project(tmp_path, docker_image, served)


def test_every_check_of_a_run_runs_with_the_install(project: Project) -> None:
    record = project.carry()
    assert record.state is RunState.PUBLISHING, project.why()
    logs = project.logs()
    assert len(logs) >= 4
    (entry,) = project.entries()
    for log in logs:
        assert log.read_bytes().startswith(
            f"relay: dependencies key={entry.name.split('.')[0]} list=".encode()
        ), log
    assert {log.parent.name for log in logs} >= {"checks", "combined"}


@pytest.mark.parametrize("how", ["pruned", "damaged"])
def test_a_resumed_run_whose_install_was_lost_builds_it_again_and_finishes(
    project: Project, how: str
) -> None:
    record = project.carry(pace=lambda _: True)
    assert record.state is RunState.RUNNING, project.why()
    (entry,) = project.entries()
    served = len(project.served.served)
    if how == "pruned":
        assert Cache(project.cache, max_bytes=0).prune() == 1
    else:
        path = entry / "tree/lib/python3.12/site-packages/relaytest_pkg/__init__.py"
        path.parent.chmod(0o755)
        path.chmod(0o644)
        path.write_text("VALUE = 'tampered'\n")
    for _ in range(10):
        record = project.carry(pace=lambda _: True)
        if record.state is not RunState.RUNNING:
            break
    assert record.state is RunState.PUBLISHING, project.why()
    assert len(project.served.served) > served
    (fresh,) = project.entries()
    assert (
        "tampered"
        not in (fresh / "tree/lib/python3.12/site-packages/relaytest_pkg/__init__.py").read_text()
    )
    for log in project.logs():
        assert b"relay: dependencies key=" in log.read_bytes()[:120]
