"""relay-worker --script over the real python image: scripted attempts, real container checks."""

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from sandbox_fixtures import leftovers, named_leftovers
from slice_support import SLICE, show

from relay_controller.container import DockerSandbox, build_image
from relay_controller.environments import ENVIRONMENTS
from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.backend import file_backend
from relay_store.local import LocalStore
from relay_worker import loop_main
from relay_worker import run as run_module
from relay_worker.main import main
from relay_worker.scripted_attempts import STARTED

pytestmark = pytest.mark.docker

SCRIPT = str(SLICE / "script.json")
SECRET = "sk-ant-provider-secret-for-tests"
REACH = "reach(start) lists every state reachable from start\n"


@pytest.fixture
def calls(docker_image: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, int]]:
    """How often an agent and a check ran in a container, and how often a gateway started."""
    seen = {"agent": 0, "check": 0, "gateway": 0}
    agent, check = DockerSandbox.run, DockerSandbox.run_in_place

    def counting_run(self: DockerSandbox, *args: Any, **kwargs: Any) -> int | None:
        seen["agent"] += 1
        return agent(self, *args, **kwargs)

    def counting_check(self: DockerSandbox, *args: Any, **kwargs: Any) -> Any:
        seen["check"] += 1
        return check(self, *args, **kwargs)

    def no_gateway(**options: Any) -> Any:
        seen["gateway"] += 1
        raise AssertionError("a scripted run started a gateway")

    monkeypatch.setattr(DockerSandbox, "run", counting_run)
    monkeypatch.setattr(DockerSandbox, "run_in_place", counting_check)
    monkeypatch.setattr(run_module, "serving", no_gateway)
    monkeypatch.setattr(loop_main, "serving", no_gateway)
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", SECRET)
    yield seen
    assert [*leftovers(), *named_leftovers()] == []


def command(store: LocalStore, *words: str, script: str = SCRIPT) -> int:
    return main([*words, "--store", str(store.root), "--month-limit-usd", "50", "--script", script])


def evidence_files(store: LocalStore, run_id: str) -> list[dict[str, Any]]:
    directory = store.scratch.run_directory(run_id) / "evidence"
    return [json.loads(path.read_text()) for path in sorted(directory.rglob("*.json"))]


def wrong_script(tmp_path: Path) -> str:
    path = tmp_path / "wrong.json"
    step = {"write": {"src/api.txt": "nothing about it\n"}, "summary": "describe it"}
    path.write_text(json.dumps({"tasks": {"api": [step, step]}}))
    return str(path)


def test_a_scripted_run_is_accepted_with_its_checks_in_a_container_and_costs_nothing(
    store: LocalStore,
    submit_one: Callable[..., str],
    calls: dict[str, int],
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = submit_one()
    assert command(store, "run", run_id) == 0
    said = capsys.readouterr().err
    assert STARTED in said
    assert SECRET not in said
    record = store.run(run_id)
    assert record.state is RunState.PUBLISHING
    (attempt,) = store.attempts(run_id, "api")
    assert attempt.state is AttemptState.ACCEPTED
    assert attempt.result is not None
    assert attempt.result.candidate_commit is not None
    assert show(store, run_id, f"{attempt.result.candidate_commit}:src/api.txt") == REACH
    assert (calls["agent"], calls["gateway"]) == (0, 0)
    assert calls["check"] > 0
    (check,) = attempt.checks
    assert check.check_id == "api-has-reach"
    (evidence,) = evidence_files(store, run_id)
    assert (evidence["model"], evidence["effort"]) == ("scripted", "scripted")
    assert evidence["outcome"] == "candidate"
    assert evidence["ledger_nanos"] == evidence["held_nanos"] == 0
    assert evidence["requests"] == 0
    assert store.summaries([run_id])[run_id].settled_usd == 0


def test_a_wrong_script_step_fails_the_task_after_its_attempts(
    store: LocalStore,
    submit_one: Callable[..., str],
    calls: dict[str, int],
    tmp_path: Path,
) -> None:
    def twice(run: dict[str, Any]) -> None:
        run["execution"]["max_semantic_attempts_per_task"] = 2

    run_id = submit_one(manifest=twice)
    assert command(store, "run", run_id, script=wrong_script(tmp_path)) == 1
    assert store.run(run_id).state is RunState.FAILED
    attempts = store.attempts(run_id, "api")
    assert [attempt.state for attempt in attempts] == [AttemptState.REJECTED] * 2
    assert {task.task_id: task.state for task in store.tasks(run_id)}["api"] is TaskState.FAILED
    assert calls["check"] > 0
    assert calls["agent"] == calls["gateway"] == 0
    assert [e["ledger_nanos"] for e in evidence_files(store, run_id)] == [0, 0]


def test_a_scripted_loop_carries_two_queued_runs_once(
    store: LocalStore,
    submit_one: Callable[..., str],
    calls: dict[str, int],
) -> None:
    first = submit_one()
    second = submit_one(manifest=lambda run: run.update(project_id="second-project"))
    assert command(store, "loop", "--once") == 0
    assert [store.run(run_id).state for run_id in (first, second)] == [RunState.PUBLISHING] * 2
    for run_id in (first, second):
        (attempt,) = store.attempts(run_id, "api")
        assert attempt.state is AttemptState.ACCEPTED
        (evidence,) = evidence_files(store, run_id)
        assert evidence["model"] == "scripted"
        assert evidence["ledger_nanos"] == 0
    assert calls["agent"] == calls["gateway"] == 0
    assert calls["check"] >= 2


def test_a_scripted_loop_that_runs_out_of_work_exits_10_and_leaves_its_sleep(
    store: LocalStore,
    submit_one: Callable[..., str],
    calls: dict[str, int],
) -> None:
    def on_request(run: dict[str, Any]) -> None:
        run["policy"]["publication"] = "on_request"

    run_id = submit_one(manifest=on_request)
    status = command(store, "loop", "--interval", "1", "--exit-when-idle", "3")
    assert status == 10
    assert store.run(run_id).state is RunState.PUBLISHING
    (attempt,) = store.attempts(run_id, "api")
    assert attempt.state is AttemptState.ACCEPTED
    assert calls["check"] > 0
    record = file_backend(store.root).lifecycle.read()
    assert record is not None
    assert record.sleep is not None
    assert (record.sleep.status, record.sleep.wake_at, record.sleep.parked) == (10, None, ())
    assert record.beat is not None
    beat = json.loads((store.root / "loop" / "heartbeat.json").read_text())
    assert (beat["stopped"], beat["idle"]) == (True, True)


def test_the_images_command_finds_the_python_and_generic_images_present(
    docker_image: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delitem(ENVIRONMENTS, "lean@4.36.0")
    monkeypatch.delitem(ENVIRONMENTS, "go@1.27")
    monkeypatch.delitem(ENVIRONMENTS, "rust@1.100")
    monkeypatch.delitem(ENVIRONMENTS, "node@26")
    monkeypatch.delitem(ENVIRONMENTS, "ops@1")
    monkeypatch.delitem(ENVIRONMENTS, "tofu@1")
    generic = ENVIRONMENTS["generic@1"]
    built = build_image(generic.image_dir / "Dockerfile", generic.image_name, generic.build_seconds)
    assert main(["images", "build"]) == 0
    assert capsys.readouterr().out == f"{built} present\n{docker_image} present\n"
