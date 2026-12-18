"""A machine the controller loop runs on: a store, a real bare remote, and a fake GitHub."""

import json
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fake_github import APP_ID, FakeGitHub, Reply, private_pem
from slice_support import GOOD, SLICE, T0, init_repo, submit_local_slice

from relay_controller.autopublish import AutoPublisher
from relay_controller.loop import run_loop
from relay_controller.notices import Notice
from relay_controller.scripted import Script, ScriptedWorker
from relay_controller.worker import Assignment, Worker
from relay_controller.workspace import Workspace
from relay_domain.events import Event
from relay_domain.running_slots import RunningSlot
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_publish.publish import WORKSPACE_REPOSITORY, branch_name
from relay_store.backend import Backend, file_backend
from relay_store.local import LocalStore
from relay_store.records import every_run
from repo_fixture import Repo

START = datetime(2026, 11, 25, 13, 0, tzinfo=UTC)
Manifest = Callable[[dict[str, Any]], None]


def slot_of(run: RunRecord, at: datetime = START, limit: float = 3600.0) -> RunningSlot:
    """The slot record of a carry of `run` that began at `at`."""
    return RunningSlot(run_id=run.run_id, step="carry", started_at=at, limit_seconds=limit)


class Wall:
    """Time that moves only when the loop sleeps, a worker works, or a test jumps it."""

    def __init__(self) -> None:
        self.now = START
        self.slept: list[float] = []

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += timedelta(seconds=seconds)

    def jump(self, by: timedelta) -> None:
        self.now += by


class Heard:
    def __init__(self) -> None:
        self.notices: list[Notice] = []

    def notify(self, notice: Notice) -> None:
        self.notices.append(notice)


class Heads(FakeGitHub):
    """A fake GitHub whose pull requests point at the commit the bare remote holds."""

    def __init__(self, remote: Path) -> None:
        super().__init__()
        self.remote = remote
        self.deny: list[Reply] = []

    def _create(self, handler: Any, repository: str, body: Any) -> None:
        if self.deny:
            refusal = self.deny.pop(0)
            payload: dict[str, Any] = {"message": refusal.message}
            if refusal.errors:
                payload["errors"] = refusal.errors
            self._send(handler, refusal.status, payload, refusal.headers)
            return
        head = subprocess.run(
            ["git", "-C", str(self.remote), "rev-parse", f"refs/heads/{body['head']}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.plant(repository, body["head"], body["base"], "open", head)
        self._send(handler, 201, self._item(self.pulls[-1]))


class Counting(ScriptedWorker):
    """Plays the script, and takes a second of the wall for each attempt so events have an order."""

    def __init__(self, workspace: Workspace, script: Script, wall: Wall) -> None:
        super().__init__(script, workspace.commit_all)
        self.wall = wall

    def work(self, assignment: Assignment) -> Any:
        self.wall.jump(timedelta(seconds=1))
        return super().work(assignment)


@dataclass
class Shop:
    root: Path
    backend: Backend
    repo: Repo
    remote: Path
    github: Heads
    wall: Wall = field(default_factory=Wall)
    heard: Heard = field(default_factory=Heard)
    script: Script = GOOD
    script_path: Path = SLICE / "script.json"
    sessions: list[AutoPublisher] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.publisher = AutoPublisher(self.backend, self.wall, self.wall.sleep, str(self.remote))
        self.sessions.append(self.publisher)

    @property
    def records(self) -> LocalStore:
        records = self.backend.records
        assert isinstance(records, LocalStore)
        return records

    def worker(self, workspace: Workspace) -> Worker:
        return Counting(workspace, self.script, self.wall)

    def submit(
        self, name: str, manifest: Manifest | None = None, at: datetime | None = None
    ) -> str:
        """Submit the local-slice handoff, made different from the others by `name`."""

        def alter(run: dict[str, Any]) -> None:
            run["project_id"] = "slice-" + name.replace(" ", "-")
            if manifest is not None:
                manifest(run)

        return submit_local_slice(self.repo, self.records, alter, at=at or T0)

    def loop(
        self,
        stop: Callable[[], bool] = lambda: False,
        once: bool = True,
        make_worker: Callable[[Workspace], Worker] | None = None,
        **options: Any,
    ) -> int:
        return run_loop(
            self.backend,
            make_worker or self.worker,
            publisher=options.pop("publisher", self.publisher),
            clock=self.wall,
            sleep=self.wall.sleep,
            notifier=self.heard,
            stop=stop,
            once=once,
            scripted=options.pop("scripted", True),
            say=options.pop("say", lambda line: None),
            **options,
        )

    def cycles(self, count: int, **options: Any) -> None:
        """Run `count` cycles in one go, sleeping between them, as the running loop does."""
        beat = self.root / "loop" / "heartbeat.json"
        beat.unlink(missing_ok=True)

        def done() -> bool:
            return beat.exists() and json.loads(beat.read_text())["cycle"] >= count

        assert self.loop(stop=done, once=False, **options) == 0

    def until(self, done: Callable[[], bool], limit: int = 60, **options: Any) -> int:
        """Run single cycles until `done()`; fails if it takes more than `limit`."""
        for cycle in range(1, limit + 1):
            self.loop(**options)
            if done():
                return cycle
        raise AssertionError(f"not done after {limit} cycles: {self.states()}")

    def states(self) -> dict[str, RunState]:
        return {run.run_id: run.state for run in self.runs()}

    def runs(self) -> list[Any]:
        return list(every_run(self.records))

    def state(self, run_id: str) -> RunState:
        return self.records.run(run_id).state

    def events(self, run_id: str) -> tuple[Event, ...]:
        return self.records.events(run_id)

    def pulls(self, run_id: str | None = None) -> list[dict[str, Any]]:
        found = list(self.github.pulls)
        if run_id is None:
            return found
        return [pull for pull in found if pull["branch"] == branch_name(run_id)]

    def pushed(self, run_id: str) -> str | None:
        done = subprocess.run(
            ["git", "-C", str(self.remote), "rev-parse", "--verify", "-q", branch_name(run_id)],
            capture_output=True,
            text=True,
            check=False,
        )
        return done.stdout.strip() or None

    def holds_workspace(self, run_id: str) -> bool:
        return (self.backend.scratch.workspace(run_id) / WORKSPACE_REPOSITORY).is_dir()

    def close(self) -> None:
        for publisher in self.sessions:
            publisher.close()
        self.github.stop()


def make_shop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Shop:
    repo = init_repo(tmp_path / "project")
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(remote)], check=True)
    repo.git("push", "--quiet", str(remote), "HEAD:refs/heads/main")
    github = Heads(remote)
    github.installed.add("OWNER/REPO")
    github.start()
    key = tmp_path / "app.pem"
    key.write_bytes(private_pem(github.key))
    key.chmod(0o600)
    monkeypatch.setenv("RELAY_GITHUB_APP_ID", APP_ID)
    monkeypatch.setenv("RELAY_GITHUB_APP_KEY_FILE", str(key))
    monkeypatch.setenv("RELAY_GITHUB_API", github.url)
    return Shop(tmp_path / "store", file_backend(tmp_path / "store"), repo, remote, github)


@pytest.fixture
def shop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Shop]:
    shop = make_shop(tmp_path, monkeypatch)
    try:
        yield shop
    finally:
        shop.close()
