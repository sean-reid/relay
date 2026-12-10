"""relay-worker end to end: the real agent CLI in the real container, the real gateway,
the scripted provider. Nothing here reaches the real provider."""

import fcntl
import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sandbox_fixtures import leftovers, named_leftovers
from sandbox_fixtures import net_mode as net_mode
from scripted import agent_answers
from slice_support import show
from typer.testing import CliRunner

from bundle_fixture import file_evidence, seam
from relay_cli.main import app
from relay_controller.container import DockerSandbox
from relay_controller.container_start import start
from relay_domain.catalog import load_catalog
from relay_domain.control import Wanted
from relay_domain.cost import settled_nanos
from relay_domain.events import Actor, ActorKind
from relay_domain.money import format_usd, from_nanos
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_domain.usage import normalize
from relay_gateway.fake_provider import USAGE, FakeUpstream
from relay_gateway.serve import run_app
from relay_store.local import LocalStore
from relay_store.local_control import LocalControl
from relay_worker.main import main
from relay_worker.run import Overrides, work_run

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
# One request of the fake provider priced by hand from the sonnet rates in the catalog: 16 input
# tokens at 2.00 USD per million, 4508 cache-write tokens at 2.50, and 42 output tokens at 10.00.
ONE_REQUEST = (
    Decimal(16) * Decimal("2.00") / 10**6
    + Decimal(4508) * Decimal("2.50") / 10**6
    + Decimal(42) * Decimal("10.00") / 10**6
)
SMALL = Overrides(max_output_tokens=1000).apply()
SECRET = "sk-ant-provider-secret-for-tests"
OWNER = Actor(kind=ActorKind.OWNER, id="owner-1")


@pytest.fixture
def provider(
    docker_image: str, net_mode: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[FakeUpstream, str]]:
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", SECRET)
    fake = FakeUpstream()
    fake.responder = agent_answers(WRITE_REACH, REPORT)
    with run_app(fake.app) as port:
        yield fake, f"http://127.0.0.1:{port}"
    assert left_behind() == []


def left_behind() -> list[str]:
    return [*leftovers(), *named_leftovers()]


def evidence_files(store: LocalStore, run_id: str) -> list[dict[str, Any]]:
    directory = store.scratch.run_directory(run_id) / "evidence"
    return [json.loads(path.read_text()) for path in sorted(directory.rglob("*.json"))]


@pytest.fixture
def container_calls(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    calls: dict[str, Any] = {"agent": 0, "check": 0, "assignments": [], "envs": []}
    agent, check = DockerSandbox.run, DockerSandbox.run_in_place

    def counting_run(self: DockerSandbox, *args: Any, **kwargs: Any) -> int | None:
        calls["agent"] += 1
        calls["envs"].append(dict(kwargs["env"]))
        calls["assignments"].append(json.loads(kwargs["files"]["assignment.json"].read_text()))
        return agent(self, *args, **kwargs)

    def counting_check(self: DockerSandbox, *args: Any, **kwargs: Any) -> Any:
        calls["check"] += 1
        return check(self, *args, **kwargs)

    monkeypatch.setattr(DockerSandbox, "run", counting_run)
    monkeypatch.setattr(DockerSandbox, "run_in_place", counting_check)
    return calls


def command(store: LocalStore, run_id: str, api_base: str, *flags: str, month: str = "50") -> int:
    argv = ["run", run_id, "--store", str(store.root), "--month-limit-usd", month]
    return main([*argv, "--provider-base", api_base, *flags])


def test_a_run_is_worked_by_the_real_agent_in_a_container(
    provider: tuple[FakeUpstream, str],
    store: LocalStore,
    submit_one: Callable[..., str],
    container_calls: dict[str, Any],
) -> None:
    fake, api_base = provider
    run_id = submit_one()
    record = work_run(
        *seam(store),
        run_id,
        evidence=file_evidence(store),
        month_limit_usd=Decimal("50.00"),
        api_base=api_base,
    )

    assert record.state is RunState.PUBLISHING
    (attempt,) = store.attempts(run_id, "api")
    assert attempt.state is AttemptState.ACCEPTED
    assert attempt.result is not None
    commit = attempt.result.candidate_commit
    assert commit is not None
    assert show(store, run_id, f"{commit}:src/api.txt") == (
        "reach lists every state reachable from start\n"
    )

    assert (container_calls["agent"], container_calls["check"]) == (1, 2)
    (check,) = attempt.checks
    assert check.check_id == "api-has-reach"
    log = store.scratch.run_directory(run_id) / "tasks/api/attempts/1/checks/api-has-reach.log"
    assert log.is_file()

    sent = fake.sent()
    assert len(sent) == 2
    assert {request["headers"]["x-api-key"] for request in sent} == {SECRET}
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
    assert (
        command(store, run_id, provider[1], "--effort", "low", "--max-output-tokens", "4000") == 1
    )
    sent = provider[0].sent()
    assert len(sent) == 2
    for request in sent:
        assert request["body"]["output_config"]["effort"] == "low"
        assert request["body"]["max_tokens"] == 4000
    (attempt,) = store.attempts(run_id, "api")
    assert attempt.state is AttemptState.REJECTED
    assert attempt.detail == "src/api.txt is protected by check api-has-reach"
    (evidence,) = evidence_files(store, run_id)
    assert evidence["outcome"] == "candidate"
    assert evidence["ledger_nanos"] == 2 * EACH
    captured = capsys.readouterr()
    assert f"the provider key will be sent to {provider[1]}\n" in captured.err
    lines = captured.out.splitlines()
    assert lines[0] == f"run {run_id}  {store.run(run_id).state.value}"
    assert lines[1].startswith(f"api  attempt 1  {MODEL}  low  candidate  turns ")
    assert f"  requests 2  tokens {2 * normalize(USAGE).prompt_tokens} in {2 * 42} out" in lines[1]
    assert lines[1].endswith(
        f"  ${format_usd(from_nanos(2 * EACH))}"
        "  rejected: src/api.txt is protected by check api-has-reach"
    )


def test_the_flags_reach_the_agent_and_its_environment_is_the_sandboxs_own(
    provider: tuple[FakeUpstream, str],
    store: LocalStore,
    submit_one: Callable[..., str],
    container_calls: dict[str, Any],
) -> None:
    fake, api_base = provider
    fake.responder = agent_answers(f"{WRITE_REACH}; env > src/env.txt", REPORT)
    run_id = submit_one()
    flags = ["--model", "claude-opus-5-5", "--effort", "low", "--max-turns", "7"]
    assert command(store, run_id, api_base, *flags, "--max-output-tokens", "4000") == 0

    (assignment,) = container_calls["assignments"]
    assert (assignment["model"], assignment["effort"]) == ("claude-opus-5-5", "low")
    assert (assignment["max_turns"], assignment["max_output_tokens"]) == (7, 4000)
    sent = fake.sent()
    assert sent
    assert {request["body"]["model"] for request in sent} == {"claude-opus-5-5"}
    assert {request["body"]["max_tokens"] for request in sent} == {4000}
    (evidence,) = evidence_files(store, run_id)
    assert (evidence["model"], evidence["effort"], evidence["max_turns"]) == (
        "claude-opus-5-5",
        "low",
        7,
    )

    (passed,) = container_calls["envs"]
    assert passed == {}
    (attempt,) = store.attempts(run_id, "api")
    assert attempt.result is not None
    commit = attempt.result.candidate_commit
    assert commit is not None
    inside = show(store, run_id, f"{commit}:src/env.txt")
    names = {line.split("=", 1)[0] for line in inside.splitlines() if "=" in line}
    assert "RELAY_PROVIDER_API_KEY" not in names
    assert not {"RELAY_ATTEMPT_KEY", "ANTHROPIC_AUTH_TOKEN"} & names
    assert not {"USER", "LOGNAME", "TMPDIR", "SSH_AUTH_SOCK", "XPC_SERVICE_NAME"} & names
    assert "ANTHROPIC_API_KEY=" in inside.splitlines()
    assert SECRET not in inside
    assert str(Path.home()) not in inside
    assert {"HOME=/home/sandbox", "RELAY_IN=/relay/in"} <= set(inside.splitlines())


def interrupt_when_the_agent_has_asked(
    fake: FakeUpstream, monkeypatch: pytest.MonkeyPatch
) -> list[threading.Thread]:
    """Replace the container wait so Ctrl-C arrives while the container is really running."""
    runs: list[threading.Thread] = []

    def interrupt(*args: Any, **kwargs: Any) -> Any:
        def wait() -> None:
            try:
                start(*args, **kwargs)
            except Exception:
                return

        runs.append(threading.Thread(target=wait, daemon=True))
        runs[-1].start()
        deadline = time.monotonic() + 120
        while not fake.sent():
            assert time.monotonic() < deadline, "the agent never reached the provider"
            time.sleep(0.02)
        raise KeyboardInterrupt

    monkeypatch.setattr("relay_controller.container.start", interrupt)
    return runs


def test_an_interrupt_while_the_container_runs_records_the_spend_and_cleans_up(
    provider: tuple[FakeUpstream, str],
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, api_base = provider
    runs = interrupt_when_the_agent_has_asked(fake, monkeypatch)
    run_id = submit_one()
    with pytest.raises(KeyboardInterrupt):
        work_run(
            *seam(store),
            run_id,
            evidence=file_evidence(store),
            month_limit_usd=Decimal("50.00"),
            api_base=api_base,
        )
    for thread in runs:
        thread.join(60)
    assert left_behind() == []
    (evidence,) = evidence_files(store, run_id)
    assert evidence["outcome"] == "interrupted"
    assert evidence["requests"] >= 1
    assert evidence["ledger_nanos"] + evidence["held_nanos"] >= EACH
    assert evidence["month"]
    assert store.run(run_id).state is RunState.RUNNING


def test_an_interrupt_with_a_request_in_flight_is_charged_at_least_its_reservation(
    provider: tuple[FakeUpstream, str],
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, api_base = provider
    release = threading.Event()
    answer = agent_answers(WRITE_REACH, REPORT)

    def hold(body: dict[str, Any]) -> Any:
        release.wait(120)
        return answer(body)

    fake.responder = hold
    runs = interrupt_when_the_agent_has_asked(fake, monkeypatch)
    run_id = submit_one()
    try:
        with pytest.raises(KeyboardInterrupt):
            work_run(
                *seam(store),
                run_id,
                evidence=file_evidence(store),
                month_limit_usd=Decimal("0.03"),
                routes=SMALL,
                api_base=api_base,
            )
    finally:
        release.set()
    for thread in runs:
        thread.join(60)
    monkeypatch.undo()
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", SECRET)
    assert left_behind() == []
    (evidence,) = evidence_files(store, run_id)
    assert evidence["outcome"] == "interrupted"
    assert evidence["unresolved"] == 1
    # 4524 counted prompt tokens at 2.50 per million plus 1000 output tokens at 10.00.
    reservation = 21_310_000
    assert evidence["ledger_nanos"] + evidence["held_nanos"] >= reservation

    asked = len(fake.sent())
    record = work_run(
        *seam(store),
        run_id,
        evidence=file_evidence(store),
        month_limit_usd=Decimal("0.03"),
        routes=SMALL,
        api_base=api_base,
    )
    assert record.state is RunState.RUNNING
    assert len(fake.sent()) == asked
    *_, last = store.attempts(run_id, "api")
    assert (last.state, last.failure_category) == (
        AttemptState.CANCELLED,
        FailureCategory.INFRASTRUCTURE,
    )
    assert "the limit for" in last.detail
    (task,) = store.tasks(run_id)
    assert (task.state, task.semantic_attempts) == (TaskState.READY, 0)


def leave_a_killed_attempt(
    api_base: str,
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[str, str]:
    """Run until the agent would start, with the evidence swap failing from the second write on,
    as if the process had been killed there. Returns the run and the first evidence file."""
    swaps: list[str] = []
    swap = os.replace

    def only_the_first(source: Any, target: Any) -> None:
        if "/evidence/" in str(target):
            if swaps:
                raise OSError("the process was killed here")
            swaps.append(str(target))
        swap(source, target)

    def die(self: DockerSandbox, *args: Any, **kwargs: Any) -> int | None:
        raise KeyboardInterrupt

    monkeypatch.setattr(DockerSandbox, "run", die)
    monkeypatch.setattr("relay_worker.sdk_worker.os.replace", only_the_first)
    run_id = submit_one()
    with pytest.raises(KeyboardInterrupt):
        work_run(
            *seam(store),
            run_id,
            evidence=file_evidence(store),
            month_limit_usd=Decimal("50"),
            routes=SMALL,
            api_base=api_base,
        )
    monkeypatch.undo()
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", SECRET)
    (left,) = evidence_files(store, run_id)
    assert (left["outcome"], left["ledger_nanos"], left["held_nanos"]) == (
        "crashed",
        0,
        1_000_000_000,
    )
    return run_id, swaps[0]


def test_a_provisional_file_with_no_journal_blocks_its_task_and_says_why(
    provider: tuple[FakeUpstream, str],
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, api_base = provider
    run_id, first = leave_a_killed_attempt(api_base, store, submit_one, monkeypatch)
    for journal in store.scratch.run_directory(run_id).rglob("*.requests.jsonl"):
        journal.unlink()

    warnings: list[str] = []
    record = work_run(
        *seam(store),
        run_id,
        evidence=file_evidence(store),
        month_limit_usd=Decimal("50"),
        routes=SMALL,
        api_base=api_base,
        warn=warnings.append,
    )
    (provisional,) = [w for w in warnings if "did not finish" in w]
    assert provisional.endswith(
        "attempt api-1 of task api did not finish, so its whole limit of $1.00 is counted"
    )
    assert provisional.startswith(first)
    assert any("has no request journal" in w for w in warnings)
    assert record.state is RunState.FAILED
    assert fake.sent() == []
    *_, last = store.attempts(run_id, "api")
    assert last.detail.endswith(
        "the model budget ran out: the task's budget has a limit of 1.00 USD"
    )
    newest = evidence_files(store, run_id)[-1]
    assert (newest["outcome"], newest["refusal_reason"]) == ("out_of_funds", "funds")
    assert left_behind() == []


def test_a_provisional_file_with_a_journal_is_recovered_and_its_task_goes_on(
    provider: tuple[FakeUpstream, str],
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, api_base = provider
    run_id, first = leave_a_killed_attempt(api_base, store, submit_one, monkeypatch)

    warnings: list[str] = []
    record = work_run(
        *seam(store),
        run_id,
        evidence=file_evidence(store),
        month_limit_usd=Decimal("50"),
        routes=SMALL,
        api_base=api_base,
        warn=warnings.append,
    )
    assert [w for w in warnings if "did not finish" in w] == []
    (recovered,) = [w for w in warnings if w.startswith("recovered ")]
    assert first in recovered
    assert record.state is RunState.PUBLISHING
    assert len(fake.sent()) == 2
    killed, *later = sorted(evidence_files(store, run_id), key=lambda item: item["number"])
    assert (killed["attempt_id"], killed["outcome"]) == ("api-1", "crashed")
    assert (killed["ledger_nanos"], killed["held_nanos"], killed["requests"]) == (0, 0, 0)
    assert killed["drained"] is True
    assert [item["outcome"] for item in later] == ["candidate"]
    assert left_behind() == []


def test_a_second_invocation_counts_what_an_interrupted_one_spent(
    provider: tuple[FakeUpstream, str],
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, api_base = provider
    runs = interrupt_when_the_agent_has_asked(fake, monkeypatch)
    run_id = submit_one()
    with pytest.raises(KeyboardInterrupt):
        work_run(
            *seam(store),
            run_id,
            evidence=file_evidence(store),
            month_limit_usd=Decimal("0.022"),
            routes=SMALL,
            api_base=api_base,
        )
    for thread in runs:
        thread.join(60)
    monkeypatch.undo()
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", SECRET)
    asked = len(fake.sent())

    record = work_run(
        *seam(store),
        run_id,
        evidence=file_evidence(store),
        month_limit_usd=Decimal("0.022"),
        routes=SMALL,
        api_base=api_base,
    )
    assert record.state is RunState.RUNNING
    assert len(fake.sent()) == asked
    *_, last = store.attempts(run_id, "api")
    assert last.state is AttemptState.CANCELLED
    assert "the limit for" in last.detail
    (task,) = store.tasks(run_id)
    assert task.state is TaskState.READY
    assert left_behind() == []


@pytest.mark.parametrize("scope", ["month", "run", "task"])
def test_a_limit_below_two_requests_ends_the_attempt_and_names_its_scope(
    scope: str,
    provider: tuple[FakeUpstream, str],
    store: LocalStore,
    submit_one: Callable[..., str],
) -> None:
    def small_run(manifest: dict[str, Any]) -> None:
        manifest["budget"] |= {
            "model_usd": "0.023",
            "verification_model_reserve_usd": "0.001",
            "total_usd": "1.023",
        }
        manifest["tasks"][0]["model_budget_usd"] = "0.022"

    def small_task(manifest: dict[str, Any]) -> None:
        manifest["tasks"][0]["model_budget_usd"] = "0.022"

    fake, api_base = provider
    month = Decimal("0.022") if scope == "month" else Decimal("50")
    manifest = {"month": None, "run": small_run, "task": small_task}[scope]
    run_id = submit_one(manifest=manifest, unfunded=scope != "month")
    record = work_run(
        *seam(store),
        run_id,
        evidence=file_evidence(store),
        month_limit_usd=month,
        routes=SMALL,
        api_base=api_base,
    )

    assert record.state is (RunState.RUNNING if scope == "month" else RunState.FAILED)
    assert len(fake.sent()) == 1
    named, words, limit = {
        "month": ("month:", "the month's budget", "0.022"),
        "run": (f"run:{run_id}", "the run's budget", "0.023"),
        "task": (f"task:{run_id}/api", "the task's budget", "0.022"),
    }[scope]
    (attempt,) = store.attempts(run_id, "api")
    if scope == "month":
        assert attempt.state is AttemptState.CANCELLED
        assert "the limit for" in attempt.detail
    else:
        assert f"the model budget ran out: {words} has a limit of {limit} USD" in attempt.detail
    (evidence,) = evidence_files(store, run_id)
    assert evidence["outcome"] == ("month_closed" if scope == "month" else "out_of_funds")
    assert evidence["requests"] == 1
    assert evidence["ledger_usd"] == str(ONE_REQUEST) == "0.011722"
    assert evidence["refusal_reason"] == "funds"
    assert evidence["refusal_scope"].startswith(named)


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
        work_run(
            *seam(store),
            run_id,
            evidence=file_evidence(store),
            month_limit_usd=Decimal("50.00"),
            api_base=provider[1],
        )
    assert left_behind() == []
    assert store.run(run_id).state is RunState.RUNNING

    record = work_run(
        *seam(store),
        run_id,
        evidence=file_evidence(store),
        month_limit_usd=Decimal("50.00"),
        api_base=provider[1],
    )
    assert record.state is RunState.PUBLISHING
    assert left_behind() == []


def test_a_run_that_is_already_being_carried_is_refused(
    provider: tuple[FakeUpstream, str],
    store: LocalStore,
    submit_one: Callable[..., str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = submit_one()
    with (store.scratch.run_directory(run_id) / "controller.lock").open("ab") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert command(store, run_id, provider[1]) == 2
    assert f"run {run_id} is already being carried" in capsys.readouterr().err
    assert provider[0].sent() == []
    assert store.run(run_id).state is RunState.QUEUED


@pytest.mark.parametrize(
    ("wanted", "state"),
    [(Wanted.PAUSED, RunState.PAUSED), (Wanted.CANCELLED, RunState.CANCELLED)],
)
def test_a_request_asked_before_the_command_is_applied_and_nothing_is_worked(
    provider: tuple[FakeUpstream, str],
    store: LocalStore,
    submit_one: Callable[..., str],
    container_calls: dict[str, Any],
    wanted: Wanted,
    state: RunState,
) -> None:
    fake, api_base = provider
    run_id = submit_one()
    LocalControl(store).request(run_id, wanted, OWNER, store.run(run_id).submitted_at)

    assert command(store, run_id, api_base) == 0

    assert store.run(run_id).state is state
    assert container_calls["agent"] == 0
    assert store.attempts(run_id, "api") == ()
    assert fake.requests == []
