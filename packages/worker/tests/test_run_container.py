"""relay-worker end to end: the real agent CLI in the real container, the real gateway,
the scripted provider. Nothing here reaches the real provider."""

import json
from collections.abc import Callable, Iterator
from decimal import Decimal
from typing import Any

import pytest
from sandbox_fixtures import leftovers
from scripted import agent_answers
from slice_support import show
from typer.testing import CliRunner

from relay_cli.main import app
from relay_controller.container import DockerSandbox
from relay_controller.container_start import start
from relay_controller.dockerio import docker
from relay_domain.money import format_usd, from_nanos
from relay_domain.states import AttemptState, RunState
from relay_gateway.catalog import load_catalog
from relay_gateway.cost import settled_nanos
from relay_gateway.fake_provider import USAGE, FakeUpstream
from relay_gateway.serve import run_app
from relay_gateway.usage import normalize
from relay_store.local import LocalStore
from relay_worker.main import main
from relay_worker.run import work_run

pytestmark = pytest.mark.docker

MODEL = "claude-sonnet-5-5"
REPORT = {
    "status": "candidate",
    "summary": "Described reach.",
    "checks_claimed": [],
    "uncertainties": [],
    "proposed_decisions": [],
    "next_context": "",
}
WRITE_REACH = "printf 'reach lists every state reachable from start\\n' > src/api.txt"
EACH = settled_nanos(normalize(USAGE), load_catalog().price(MODEL))


@pytest.fixture
def provider(
    docker_image: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[FakeUpstream, str]]:
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", "sk-ant-provider-secret-for-tests")
    fake = FakeUpstream()
    fake.responder = agent_answers(WRITE_REACH, REPORT)
    with run_app(fake.app) as port:
        yield fake, f"http://127.0.0.1:{port}"
    assert left_behind() == []


def left_behind() -> list[str]:
    names = docker("ps", "--all", "--filter", "name=relay-", "--format", "{{.Names}}")
    networks = docker("network", "ls", "--filter", "name=relay-", "--format", "{{.Name}}")
    return [*leftovers(), *names.split(), *networks.split()]


def evidence_files(store: LocalStore, run_id: str) -> list[dict[str, Any]]:
    directory = store.run_directory(run_id) / "evidence"
    return [json.loads(path.read_text()) for path in sorted(directory.rglob("*.json"))]


@pytest.fixture
def container_calls(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    calls = {"agent": 0, "check": 0}
    agent, check = DockerSandbox.run, DockerSandbox.run_in_place

    def counting_run(self: DockerSandbox, *args: Any, **kwargs: Any) -> int | None:
        calls["agent"] += 1
        return agent(self, *args, **kwargs)

    def counting_check(self: DockerSandbox, *args: Any, **kwargs: Any) -> Any:
        calls["check"] += 1
        return check(self, *args, **kwargs)

    monkeypatch.setattr(DockerSandbox, "run", counting_run)
    monkeypatch.setattr(DockerSandbox, "run_in_place", counting_check)
    return calls


def test_a_run_is_worked_by_the_real_agent_in_a_container(
    provider: tuple[FakeUpstream, str],
    store: LocalStore,
    submit_one: Callable[..., str],
    container_calls: dict[str, int],
) -> None:
    fake, api_base = provider
    run_id = submit_one()
    record = work_run(store, run_id, month_limit_usd=Decimal("50.00"), api_base=api_base)

    assert record.state is RunState.PUBLISHING
    (attempt,) = store.attempts(run_id, "api")
    assert attempt.state is AttemptState.ACCEPTED
    assert attempt.result is not None
    commit = attempt.result.candidate_commit
    assert commit is not None
    assert show(store, run_id, f"{commit}:src/api.txt") == (
        "reach lists every state reachable from start\n"
    )

    assert container_calls == {"agent": 1, "check": 2}
    (check,) = attempt.checks
    assert check.check_id == "api-has-reach"
    log = store.run_directory(run_id) / "tasks/api/attempts/1/checks/api-has-reach.log"
    assert log.is_file()

    sent = fake.sent()
    assert len(sent) == 2
    assert {request["headers"]["x-api-key"] for request in sent} == {
        "sk-ant-provider-secret-for-tests"
    }
    (evidence,) = evidence_files(store, run_id)
    assert evidence["outcome"] == "candidate"
    assert evidence["model"] == MODEL
    assert (evidence["requests"], evidence["refused"], evidence["unresolved"]) == (2, 0, 0)
    assert evidence["ledger_nanos"] == 2 * EACH
    assert evidence["exit_status"] == 0

    cost = f"${format_usd(from_nanos(2 * EACH))}"
    shown = CliRunner().invoke(app, ["report", run_id, "--store", str(store.root)])
    assert shown.exit_code == 0
    row = next(line for line in shown.output.splitlines() if line.startswith("| api-1 "))
    assert MODEL in row
    assert cost in row
    data = CliRunner().invoke(app, ["report", run_id, "--store", str(store.root), "--json"])
    (task,) = (t for t in json.loads(data.output)["tasks"] if t["attempts"])
    assert task["attempts"][0]["evidence"]["ledger_usd"] == format_usd(from_nanos(2 * EACH))


def test_a_candidate_that_touches_a_protected_path_is_refused_and_still_costs(
    provider: tuple[FakeUpstream, str],
    store: LocalStore,
    submit_one: Callable[..., str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    def protect(checks: dict[str, Any]) -> None:
        checks["checks"][0]["protected_paths"] = ["src/api.txt"]

    run_id = submit_one(protect)
    status = main(
        [
            "run",
            run_id,
            "--store",
            str(store.root),
            "--month-limit-usd",
            "50",
            "--provider-base",
            provider[1],
            "--effort",
            "low",
            "--max-output-tokens",
            "4000",
        ]
    )
    assert status == 1
    for request in provider[0].sent():
        assert request["body"]["output_config"]["effort"] == "low"
        assert request["body"]["max_tokens"] <= 4000
    (attempt,) = store.attempts(run_id, "api")
    assert attempt.state is AttemptState.REJECTED
    assert attempt.detail == "src/api.txt is protected by check api-has-reach"
    (evidence,) = evidence_files(store, run_id)
    assert evidence["outcome"] == "candidate"
    assert evidence["ledger_nanos"] == 2 * EACH
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == f"run {run_id}  {store.run(run_id).state.value}"
    assert lines[1].startswith(f"api  attempt 1  {MODEL}  low  candidate  turns ")
    assert f"  requests 2  tokens {2 * normalize(USAGE).prompt_tokens} in {2 * 42} out" in lines[1]
    assert lines[1].endswith(
        f"  ${format_usd(from_nanos(2 * EACH))}"
        "  rejected: src/api.txt is protected by check api-has-reach"
    )


def test_an_interrupted_run_leaves_nothing_behind_and_is_carried_again(
    provider: tuple[FakeUpstream, str],
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    interrupted: list[str] = []

    def interrupt(*args: Any, **kwargs: Any) -> Any:
        finished = start(*args, **kwargs)
        if not interrupted:
            interrupted.append(args[0])
            raise KeyboardInterrupt
        return finished

    monkeypatch.setattr("relay_controller.container.start", interrupt)
    run_id = submit_one()
    with pytest.raises(KeyboardInterrupt):
        work_run(store, run_id, month_limit_usd=Decimal("50.00"), api_base=provider[1])
    assert left_behind() == []
    assert store.run(run_id).state is RunState.RUNNING

    record = work_run(store, run_id, month_limit_usd=Decimal("50.00"), api_base=provider[1])
    assert record.state is RunState.PUBLISHING
    assert left_behind() == []
