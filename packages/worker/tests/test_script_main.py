"""relay-worker's `--script` option through `relay_worker.main.main`."""

import contextlib
from collections.abc import Callable
from typing import Any

import pytest
from loop_harness import KEY, Machine, states
from loop_harness import machine as machine
from loop_harness import submit as submit
from loop_harness import two_runs as two_runs
from slice_support import SLICE

from relay_controller.checks import LOCAL
from relay_controller.environments import Sandboxes
from relay_controller.scripted import Script
from relay_domain.states import RunState
from relay_gateway.serve import serving as real_serving
from relay_worker import loop_main
from relay_worker import run as run_module
from relay_worker.main import main
from relay_worker.scripted_attempts import STARTED

SCRIPT = str(SLICE / "script.json")
MODEL_OPTIONS = [
    ["--model", "claude-sonnet-5-5"],
    ["--effort", "low"],
    ["--max-turns", "3"],
    ["--max-output-tokens", "1000"],
    ["--provider-base", "http://127.0.0.1:9"],
]


def argv(machine: Machine, command: str, *more: str, target: str | None = None) -> list[str]:
    head = [command] if target is None else [command, target]
    return [*head, "--store", str(machine.store.root), "--month-limit-usd", "50", *more]


@pytest.fixture
def reached(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The options `main` hands the loop, which then works in process on the machine's clock."""
    seen: list[dict[str, Any]] = []
    real = loop_main.work_loop

    def work(backend: Any, **options: Any) -> int:
        seen.append(options)
        return real(
            backend,
            **{
                **options,
                "clock": machine.clock,
                "sleep": machine.clock.sleep,
                "sandboxes": Sandboxes(machine.sandbox),
                "runner": LOCAL,
                "warn": machine.said.append,
                "once": True,
            },
        )

    monkeypatch.setattr("relay_worker.main.work_loop", work)
    return seen


@pytest.fixture
def one_shot(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """`relay-worker run` in process: Docker answers, the checks run on this machine, and a
    gateway, if one were started, would be recorded."""
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(run_module, "available", lambda: True)
    monkeypatch.setattr(run_module, "bind_address", lambda: "127.0.0.1")
    monkeypatch.setattr(run_module, "build_image", lambda: "relay-python:test")
    monkeypatch.setattr(run_module, "DockerSandbox", lambda image: object())
    monkeypatch.setattr(run_module, "ContainerRunner", lambda sandboxes: LOCAL)
    real = real_serving

    @contextlib.contextmanager
    def serving(**options: Any) -> Any:
        seen.append(options)
        with real(**options) as handle:
            yield handle

    monkeypatch.setattr(run_module, "serving", serving)
    return seen


def test_loop_script_reaches_the_loop_with_the_script_and_no_gateway(
    machine: Machine, reached: list[dict[str, Any]], two_runs: tuple[str, str]
) -> None:
    assert main(argv(machine, "loop", "--script", SCRIPT)) == 0
    (options,) = reached
    assert isinstance(options["script"], Script)
    assert options["api_base"] is None
    assert machine.said[0] == STARTED
    assert machine.gateways == []
    assert states(machine, *two_runs) == [RunState.PUBLISHING, RunState.PUBLISHING]


def test_loop_without_a_script_still_needs_the_key_and_starts_a_gateway(
    machine: Machine,
    reached: list[dict[str, Any]],
    two_runs: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RELAY_PROVIDER_API_KEY")
    assert main(argv(machine, "loop")) == 2
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", KEY)
    assert main(argv(machine, "loop", "--provider-base", machine.api_base)) == 0
    assert reached[-1]["script"] is None
    assert len(machine.gateways) == 1


def test_loop_script_runs_with_no_key_set(
    machine: Machine,
    reached: list[dict[str, Any]],
    two_runs: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RELAY_PROVIDER_API_KEY")
    assert main(argv(machine, "loop", "--script", SCRIPT)) == 0
    assert states(machine, *two_runs) == [RunState.PUBLISHING, RunState.PUBLISHING]


def test_run_script_reaches_the_run_with_the_script_and_no_gateway(
    machine: Machine,
    one_shot: list[dict[str, Any]],
    submit: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("RELAY_PROVIDER_API_KEY")
    run_id = submit("one")
    assert main(argv(machine, "run", "--script", SCRIPT, target=run_id)) == 0
    assert one_shot == []
    captured = capsys.readouterr()
    assert STARTED in captured.err
    assert f"run {run_id}  publishing" in captured.out
    assert states(machine, run_id) == [RunState.PUBLISHING]


def test_run_with_a_key_set_does_not_use_it(
    machine: Machine,
    one_shot: list[dict[str, Any]],
    submit: Callable[..., str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = submit("one")
    assert main(argv(machine, "run", "--script", SCRIPT, target=run_id)) == 0
    assert one_shot == []
    assert KEY not in capsys.readouterr().err
    assert machine.fake.requests == []


def test_run_without_a_script_and_without_the_key_is_still_refused(
    machine: Machine,
    one_shot: list[dict[str, Any]],
    submit: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("RELAY_PROVIDER_API_KEY")
    run_id = submit("one")
    assert main(argv(machine, "run", "--script", SCRIPT, target=run_id)) == 0
    assert main(argv(machine, "run", target=run_id)) == 2
    assert "RELAY_PROVIDER_API_KEY is not set" in capsys.readouterr().err


@pytest.mark.parametrize("option", MODEL_OPTIONS, ids=lambda option: option[0])
@pytest.mark.parametrize("command", ["loop", "run"])
def test_a_script_is_refused_with_each_model_option(
    machine: Machine,
    reached: list[dict[str, Any]],
    one_shot: list[dict[str, Any]],
    submit: Callable[..., str],
    capsys: pytest.CaptureFixture[str],
    command: str,
    option: list[str],
) -> None:
    run_id = submit("one")
    target = run_id if command == "run" else None
    assert main(argv(machine, command, "--script", SCRIPT, *option, target=target)) == 2
    said = capsys.readouterr().err.strip()
    assert said == f"--script calls no model, so it cannot be combined with {option[0]}"
    assert reached == []
    assert one_shot == []
    assert states(machine, run_id) == [RunState.QUEUED]


def test_a_script_that_cannot_be_read_is_refused_with_two(
    machine: Machine,
    reached: list[dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> None:
    (tmp_path / "bad.json").write_text("{")
    assert main(argv(machine, "loop", "--script", str(tmp_path / "bad.json"))) == 2
    assert capsys.readouterr().err.startswith("bad.json: ")
    assert reached == []
