"""relay-worker's refusals and route overrides, with no Docker."""

import contextlib
import fcntl
import os
import signal
import threading
import types
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from held_out_support import submit_held_out
from scripted import ScriptedSandbox, writes
from slice_support import init_repo, metered, scripted

from bundle_fixture import file_evidence, seam
from relay_controller.candidate_scan import CandidateScan
from relay_controller.checks import LOCAL
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.environments import Sandboxes
from relay_controller.identity import CommitIdentity
from relay_controller.local import carry
from relay_controller.session import ControllerError, sealed
from relay_controller.worker import Assignment
from relay_controller.workspace import Workspace
from relay_domain.manifest import RunManifest
from relay_domain.runs import RunRecord
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_gateway.serve import Serving
from relay_store.evidence import FileEvidence
from relay_store.inputs import Inputs
from relay_store.local import LocalStore
from relay_store.records import Records
from relay_store.report import build
from relay_store.scratch import Scratch
from relay_worker import DEFAULT_ROUTES, RouteError, SdkWorker
from relay_worker.main import main
from relay_worker.models import Evidence
from relay_worker.run import Overrides, RefusedError, check_provider_base, work_run
from relay_worker.sdk_worker import FundsHeldError
from relay_worker.summary import attempt_lines

LIMIT = Decimal("50.00")
T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


@pytest.fixture
def ready(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("relay_worker.run.available", lambda: True)
    monkeypatch.setattr("relay_worker.run.bind_address", lambda: "172.17.0.1")
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", "sk-ant-provider-secret-for-tests")

    def no_image(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("the run was refused after the image was built")

    monkeypatch.setattr("relay_worker.run.build_image", no_image)


def untouched(store: LocalStore, run_id: str) -> tuple[RunState, int]:
    record = store.run(run_id)
    return record.state, record.version


def test_no_docker_refuses_before_the_run_is_touched(
    ready: None,
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("relay_worker.run.available", lambda: False)
    run_id = submit_one()
    before = untouched(store, run_id)
    with pytest.raises(RefusedError, match="Docker is not available"):
        work_run(*seam(store), run_id, evidence=file_evidence(store), month_limit_usd=LIMIT)
    status = main(["run", run_id, "--store", str(store.root), "--month-limit-usd", "5"])
    assert status == 2
    assert "Docker is not available" in capsys.readouterr().err
    assert untouched(store, run_id) == before


def test_no_provider_key_refuses_before_the_run_is_touched(
    ready: None,
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = submit_one()
    before = untouched(store, run_id)
    for value in (None, ""):
        if value is None:
            monkeypatch.delenv("RELAY_PROVIDER_API_KEY")
        else:
            monkeypatch.setenv("RELAY_PROVIDER_API_KEY", value)
        status = main(["run", run_id, "--store", str(store.root), "--month-limit-usd", "5"])
        assert status == 2
        assert "RELAY_PROVIDER_API_KEY is not set" in capsys.readouterr().err
    assert untouched(store, run_id) == before


def test_a_run_that_carry_would_not_work_is_refused(
    ready: None,
    store: LocalStore,
    submit_one: Callable[..., str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = submit_one()
    ticks = iter(range(100_000))
    carry(*seam(store), run_id, scripted(), lambda: T0 + timedelta(seconds=next(ticks)))
    assert store.run(run_id).state is RunState.PUBLISHING
    before = untouched(store, run_id)
    status = main(["run", run_id, "--store", str(store.root), "--month-limit-usd", "5"])
    assert status == 2
    assert f"run {run_id} is publishing; only queued, running, verifying can be worked" in (
        capsys.readouterr().err
    )
    assert untouched(store, run_id) == before


def test_an_unknown_run_is_refused(ready: None, store: LocalStore, capsys: Any) -> None:
    status = main(["run", "no-such-run", "--store", str(store.root), "--month-limit-usd", "5"])
    assert status == 2
    assert "no-such-run" in capsys.readouterr().err


@pytest.mark.parametrize("limit", ["0", "-3", "lots", "nan", "inf"])
def test_a_month_limit_that_is_not_a_positive_amount_is_refused(
    limit: str, store: LocalStore, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["run", "r", "--store", str(store.root), "--month-limit-usd", limit])
    assert stopped.value.code == 2
    assert "positive amount in USD" in capsys.readouterr().err


def test_overrides_replace_those_fields_of_every_route() -> None:
    routes = Overrides(model="m", effort="high", max_turns=7, max_output_tokens=900).apply()
    assert set(routes) == set(DEFAULT_ROUTES)
    for route in routes.values():
        assert (route.model, route.effort, route.max_turns, route.max_output_tokens) == (
            "m",
            "high",
            7,
            900,
        )

    kept = Overrides(effort="low").apply()
    for policy, route in kept.items():
        assert route == DEFAULT_ROUTES[policy].model_copy(update={"effort": "low"})
    assert Overrides().apply() == dict(DEFAULT_ROUTES)


def test_the_command_line_reaches_the_composition(
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: dict[str, Any] = {}

    def record_options(
        records: Records, inputs: Inputs, scratch: Scratch, run_id: str, **options: Any
    ) -> RunRecord:
        seen.update(options, reference=run_id)
        return records.run(run_id)

    monkeypatch.setattr("relay_worker.main.work_run", record_options)
    run_id = submit_one()
    argv = ["run", run_id, "--store", str(store.root), "--month-limit-usd", "5"]
    assert main(argv) == 1
    assert capsys.readouterr().out == f"run {run_id}  queued\n"
    assert seen["month_limit_usd"] == Decimal(5)
    assert seen["api_base"] is None
    assert seen["routes"] == dict(DEFAULT_ROUTES)

    main([*argv, "--model", "m", "--max-turns", "9", "--provider-base", "http://x"])
    assert seen["api_base"] == "http://x"
    assert {(route.model, route.max_turns) for route in seen["routes"].values()} == {("m", 9)}


def test_a_model_flag_overrides_the_route_of_a_top_tier_task(
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def record_options(
        records: Records, inputs: Inputs, scratch: Scratch, run_id: str, **options: Any
    ) -> RunRecord:
        seen.update(options)
        return records.run(run_id)

    def top_tier(run: dict[str, Any]) -> None:
        run["tasks"][0]["route_policy"] = "top-code@1"

    monkeypatch.setattr("relay_worker.main.work_run", record_options)
    run_id = submit_one(manifest=top_tier)
    argv = ["run", run_id, "--store", str(store.root), "--month-limit-usd", "5"]
    main([*argv, "--model", "m", "--effort", "low", "--max-turns", "9"])
    top = seen["routes"]["top-code@1"]
    assert (top.model, top.effort, top.max_turns) == ("m", "low", 9)
    assert top.max_output_tokens == DEFAULT_ROUTES["top-code@1"].max_output_tokens


def test_an_unknown_model_or_effort_is_refused_by_the_worker(
    gateway: Serving,
    manifest: RunManifest,
    commit: Callable[[Any, str], str],
    tmp_path: Any,
) -> None:
    def worker(overrides: Overrides) -> SdkWorker:
        return SdkWorker(
            ScriptedSandbox(writes()),
            gateway,
            commit,
            budget=manifest.budget,
            execution=manifest.execution,
            month_limit_usd=LIMIT,
            evidence_dir=tmp_path / "evidence",
            routes=overrides.apply(),
        )

    with pytest.raises(RouteError, match="not-a-model"):
        worker(Overrides(model="not-a-model"))
    with pytest.raises(RouteError, match="extreme"):
        worker(Overrides(effort="extreme"))
    worker(Overrides(model="claude-sonnet-5-5", effort="high"))


@pytest.mark.parametrize(
    "flags",
    [
        ["--model", "not-a-model"],
        ["--effort", "extreme"],
        ["--model", "claude-opus-5-5", "--effort", "none"],
    ],
)
def test_a_route_the_catalog_refuses_is_refused_before_anything_is_built(
    flags: list[str],
    ready: None,
    store: LocalStore,
    submit_one: Callable[..., str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = submit_one()
    before = untouched(store, run_id)
    status = main(["run", run_id, "--store", str(store.root), "--month-limit-usd", "5", *flags])
    assert status == 2
    assert "standard-code@1" in capsys.readouterr().err
    assert untouched(store, run_id) == before


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/v1",
        "http://10.0.0.5:8080",
        "http://172.17.0.2:8080",
        "http://127.0.0.1.evil.example",
        "http://localhost.evil.example",
        "http://localhost.",
        "http://172.17.0.1.evil.example",
        "http://127.1",
        "ftp://localhost",
        "https://user:secret@api.example.com",
        "https://",
        "localhost:9",
        "http://host:notaport",
    ],
)
def test_a_provider_base_that_would_leak_the_key_is_refused_before_anything_is_built(
    url: str,
    ready: None,
    store: LocalStore,
    submit_one: Callable[..., str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = submit_one()
    before = untouched(store, run_id)
    argv = ["run", run_id, "--store", str(store.root), "--month-limit-usd", "5"]
    assert main([*argv, "--provider-base", url]) == 2
    error = capsys.readouterr().err
    assert "sk-ant" not in error
    assert untouched(store, run_id) == before


@pytest.mark.parametrize(
    "url",
    [
        "https://api.example.com",
        "http://127.0.0.1:8123",
        "http://127.8.8.8",
        "http://localhost:8123",
        "HTTP://LOCALHOST:8080",
        "http://[::1]:8123",
        "http://172.17.0.1:8123",
    ],
)
def test_an_https_or_local_provider_base_is_accepted(url: str, ready: None) -> None:
    check_provider_base(url)


def test_a_provider_base_is_announced_on_stderr_before_the_image_is_built(
    ready: None,
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    def stop(*args: Any, **kwargs: Any) -> str:
        raise RefusedError("stopped at the build")

    monkeypatch.setattr("relay_worker.run.build_image", stop)
    with pytest.raises(RefusedError, match="stopped at the build"):
        work_run(
            *seam(store),
            submit_one(),
            evidence=file_evidence(store),
            month_limit_usd=LIMIT,
            api_base="http://127.0.0.1:8123",
            warn=seen.append,
        )
    assert seen == ["the provider key will be sent to http://127.0.0.1:8123"]


def test_interrupts_and_other_errors_end_the_command_cleanly(
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv = ["run", submit_one(), "--store", str(store.root), "--month-limit-usd", "5"]

    def interrupt(*args: Any, **kwargs: Any) -> RunRecord:
        raise KeyboardInterrupt

    def terminate(*args: Any, **kwargs: Any) -> RunRecord:
        os.kill(os.getpid(), signal.SIGTERM)
        raise AssertionError("the signal did not interrupt")

    def break_(*args: Any, **kwargs: Any) -> RunRecord:
        raise ZeroDivisionError("boom")

    before = signal.getsignal(signal.SIGTERM)
    for work, status in ((interrupt, 130), (terminate, 130), (break_, 2)):
        monkeypatch.setattr("relay_worker.main.work_run", work)
        assert main(argv) == status
        assert signal.getsignal(signal.SIGTERM) == before
    assert "boom" in capsys.readouterr().err


def test_a_summary_line_carries_no_control_characters_and_a_fifo_cannot_stall_it(
    store: LocalStore, submit_one: Callable[..., str]
) -> None:
    run_id = submit_one()
    record = store.run(run_id)
    store.create(
        TaskRecord(
            schema_version="1.0",
            run_id=run_id,
            task_id="api",
            input_revision=record.input_revision,
            state=TaskState.RUNNING,
            version=0,
            updated_at=T0,
        )
    )
    store.create(
        AttemptRecord(
            schema_version="1.0",
            run_id=run_id,
            task_id="api",
            attempt_id="api-1",
            number=1,
            input_revision=record.input_revision,
            state=AttemptState.CLAIMED,
            version=0,
            holder="local-worker",
            fencing_token=1,
            base_commit="1" * 40,
            detail="bad\x1b[31m‮ text\nnext line " + "x" * 1000,
            updated_at=T0,
        )
    )
    evidence = Evidence(
        run_id=run_id,
        task_id="api",
        attempt_id="api-1",
        number=1,
        model="m\x1b[0m\x07",
        effort="medium",
        max_output_tokens=1,
        max_turns=1,
        outcome="candidate",
    )
    directory = store.scratch.run_directory(run_id) / "evidence" / "ab"
    directory.mkdir(parents=True)
    (directory / "a.json").write_text(evidence.model_dump_json())
    os.mkfifo(directory / "pipe.json")
    (directory / "folder.json").mkdir()
    (line,) = attempt_lines(store, FileEvidence(store.scratch), run_id)
    assert line.isprintable()
    assert "\x1b" not in line
    assert "m[0m  medium" in line
    assert len(line) < 500
    assert line.endswith(
        "claimed: bad[31m text next line " + "x" * (300 - len("bad[31m text next line "))
    )


def test_evidence_that_cannot_be_read_refuses_the_run_unless_told_to_ignore_it(
    ready: None,
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def stop(*args: Any, **kwargs: Any) -> str:
        raise RefusedError("stopped at the build")

    monkeypatch.setattr("relay_worker.run.build_image", stop)
    run_id = submit_one()
    directory = store.scratch.run_directory(run_id) / "evidence" / "ab"
    directory.mkdir(parents=True)
    (directory / "torn.json").write_text("{")
    os.mkfifo(directory / "pipe.json")
    before = untouched(store, run_id)
    argv = ["run", run_id, "--store", str(store.root), "--month-limit-usd", "5"]

    assert main(argv) == 2
    error = capsys.readouterr().err
    assert "torn.json" in error
    assert "pipe.json" in error
    assert "--ignore-damaged-evidence" in error
    assert "stopped at the build" not in error
    assert untouched(store, run_id) == before

    assert main([*argv, "--ignore-damaged-evidence"]) == 2
    assert "stopped at the build" in capsys.readouterr().err


def test_a_second_invocation_in_the_same_store_is_refused_at_once(
    ready: None,
    store: LocalStore,
    submit_one: Callable[..., str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = submit_one()
    before = untouched(store, run_id)
    with (store.root / "worker.lock").open("ab") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        status = main(["run", run_id, "--store", str(store.root), "--month-limit-usd", "5"])
    assert status == 2
    assert f"another relay-worker is already working in {store.root}" in capsys.readouterr().err
    assert untouched(store, run_id) == before


def test_a_directory_that_cannot_be_listed_refuses_the_run(
    ready: None,
    store: LocalStore,
    submit_one: Callable[..., str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = submit_one()
    hidden = store.scratch.run_directory(run_id) / "evidence" / "ab"
    hidden.mkdir(parents=True)
    hidden.chmod(0)
    try:
        status = main(["run", run_id, "--store", str(store.root), "--month-limit-usd", "5"])
    finally:
        hidden.chmod(0o700)
    assert status == 2
    assert str(hidden) in capsys.readouterr().err


def test_the_terminate_handler_is_not_installed_off_the_main_thread(
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = submit_one()
    seen: list[Any] = []

    def look(
        records: Records, inputs: Inputs, scratch: Scratch, run_id: str, **options: Any
    ) -> RunRecord:
        seen.append(signal.getsignal(signal.SIGTERM))
        return records.run(run_id)

    monkeypatch.setattr("relay_worker.main.work_run", look)
    before = signal.getsignal(signal.SIGTERM)
    result: list[int] = []
    argv = ["run", run_id, "--store", str(store.root), "--month-limit-usd", "5"]
    thread = threading.Thread(target=lambda: result.append(main(argv)))
    thread.start()
    thread.join()
    assert result == [1]
    assert seen == [before]
    assert signal.getsignal(signal.SIGTERM) == before
    assert capsys.readouterr().err == ""


def free(store: LocalStore) -> bool:
    with (store.root / "worker.lock").open("ab") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


def test_the_store_lock_is_free_again_after_the_run_returns_and_after_it_raises(
    ready: None,
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Gateway:
        def seed(self, scope: str, nanos: int) -> None:
            assert free(store) is False

    @contextlib.contextmanager
    def serving(**options: Any) -> Iterator[Gateway]:
        yield Gateway()

    monkeypatch.setattr("relay_worker.run.build_image", lambda *a: "relay-python:test")
    monkeypatch.setattr("relay_worker.run.serving", serving)
    outcomes: list[Any] = [None, RuntimeError("the controller failed")]

    def carried(
        records: Records, inputs: Inputs, scratch: Scratch, run_id: str, *args: Any, **kwargs: Any
    ) -> RunRecord:
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome
        return records.run(run_id)

    monkeypatch.setattr("relay_worker.run.carry", carried)
    run_id = submit_one()
    assert (
        work_run(*seam(store), run_id, evidence=file_evidence(store), month_limit_usd=LIMIT).run_id
        == run_id
    )
    assert free(store)
    with pytest.raises(RuntimeError, match="controller failed"):
        work_run(*seam(store), run_id, evidence=file_evidence(store), month_limit_usd=LIMIT)
    assert free(store)


def test_work_run_hands_the_identity_to_carry(
    ready: None,
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def stop(*args: Any, **kwargs: Any) -> RunRecord:
        seen.update(kwargs)
        raise KeyboardInterrupt

    bot = CommitIdentity.parse("examplebot[bot] <12345+examplebot[bot]@users.noreply.github.com>")

    @contextlib.contextmanager
    def no_gateway(**kwargs: Any) -> Iterator[Any]:
        yield object()

    monkeypatch.setattr("relay_worker.run.serving", no_gateway)
    monkeypatch.setattr("relay_worker.run.make_sandboxes", lambda labels: Sandboxes(object()))
    monkeypatch.setattr("relay_worker.run.carry", stop)
    monkeypatch.setattr(
        "relay_worker.run.prior_spend", lambda *a: type("Seed", (), {"seed": lambda *b: None})()
    )
    with pytest.raises(KeyboardInterrupt):
        work_run(
            *seam(store),
            submit_one(),
            evidence=file_evidence(store),
            month_limit_usd=LIMIT,
            identity=bot,
        )
    assert seen["identity"] == bot


def test_the_candidate_scan_flag_and_variable_reach_work_run(
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[Any] = []

    def record_options(
        records: Records, inputs: Inputs, scratch: Scratch, run_id: str, **options: Any
    ) -> RunRecord:
        seen.append(options["candidate_scan"])
        return records.run(run_id)

    monkeypatch.setattr("relay_worker.main.work_run", record_options)
    monkeypatch.delenv("RELAY_CANDIDATE_SCAN", raising=False)
    argv = ["run", submit_one(), "--store", str(store.root), "--month-limit-usd", "5"]
    main(argv)
    main([*argv, "--candidate-scan", "scanner --strict 'two words'"])
    monkeypatch.setenv("RELAY_CANDIDATE_SCAN", "from-env")
    main(argv)
    assert seen[0] is None
    assert seen[1].command == ("scanner", "--strict", "two words")
    assert seen[2].command == ("from-env",)


def test_work_run_hands_the_candidate_scan_to_carry(
    ready: None,
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def stop(*args: Any, **kwargs: Any) -> RunRecord:
        seen.update(kwargs)
        raise KeyboardInterrupt

    @contextlib.contextmanager
    def no_gateway(**kwargs: Any) -> Iterator[Any]:
        yield object()

    monkeypatch.setattr("relay_worker.run.serving", no_gateway)
    monkeypatch.setattr("relay_worker.run.make_sandboxes", lambda labels: Sandboxes(object()))
    monkeypatch.setattr("relay_worker.run.carry", stop)
    monkeypatch.setattr(
        "relay_worker.run.prior_spend", lambda *a: type("Seed", (), {"seed": lambda *b: None})()
    )
    scan = CandidateScan(("scanner",))
    with pytest.raises(KeyboardInterrupt):
        work_run(
            *seam(store),
            submit_one(),
            evidence=file_evidence(store),
            month_limit_usd=LIMIT,
            candidate_scan=scan,
        )
    assert seen["candidate_scan"] == scan


def test_the_worker_names_the_cloud_variable_that_is_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("RELAY_STORE", raising=False)
    monkeypatch.delenv("RELAY_TABLE_NAME", raising=False)
    monkeypatch.setenv("RELAY_INPUTS_BUCKET", "bucket")
    assert main(["run", "abcdef01", "--month-limit-usd", "5"]) == 2
    assert "RELAY_TABLE_NAME is not set" in capsys.readouterr().err


def sdk_worker(
    sandbox: Any,
    gateway: Serving,
    manifest: RunManifest,
    commit: Callable[[Any, str], str],
    where: Any,
) -> SdkWorker:
    return SdkWorker(
        sandbox,
        gateway,
        commit,
        budget=manifest.budget,
        execution=manifest.execution,
        month_limit_usd=LIMIT,
        evidence_dir=where / "evidence",
    )


def test_work_run_builds_the_sdk_worker_and_the_container_runner_and_they_seal_the_run(
    ready: None,
    gateway: Serving,
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    seen: dict[str, Any] = {}

    def carried(*args: Any, **kwargs: Any) -> RunRecord:
        seen["worker"] = args[4](Workspace(tmp_path / "workspace", T0))
        seen.update(kwargs)
        return store.run(args[3])

    @contextlib.contextmanager
    def serve(**kwargs: Any) -> Iterator[Serving]:
        yield gateway

    monkeypatch.setattr("relay_worker.run.build_image", lambda *a: "image")
    monkeypatch.setattr("relay_worker.run.carry", carried)
    monkeypatch.setattr("relay_worker.run.serving", serve)
    monkeypatch.setattr(
        "relay_worker.run.prior_spend", lambda *a, **k: types.SimpleNamespace(seed=lambda g: None)
    )
    work_run(*seam(store), submit_one(), evidence=file_evidence(store), month_limit_usd=LIMIT)
    assert isinstance(seen["worker"]._inner, SdkWorker)
    assert isinstance(seen["runner"], ContainerRunner)
    assert sealed(seen["runner"], seen["worker"])
    assert "scripted" not in seen


def test_work_run_starts_nothing_more_once_funds_are_held_beside_an_attempt(
    ready: None,
    gateway: Serving,
    store: LocalStore,
    submit_one: Callable[..., str],
    assignment: Assignment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    capsys: Any,
) -> None:
    def held(self: SdkWorker, assignment: Assignment) -> None:
        raise FundsHeldError("the model budget ran out")

    paced: list[bool] = []

    def carried(*args: Any, **kwargs: Any) -> RunRecord:
        worker = args[4](Workspace(tmp_path / "workspace", T0))
        record = store.run(args[3])
        paced.append(kwargs["pace"](record))
        with pytest.raises(FundsHeldError):
            worker.work(assignment)
        paced.append(kwargs["pace"](record))
        return record

    @contextlib.contextmanager
    def serve(**kwargs: Any) -> Iterator[Serving]:
        yield gateway

    monkeypatch.setattr(SdkWorker, "work", held)
    monkeypatch.setattr("relay_worker.run.build_image", lambda *a: "image")
    monkeypatch.setattr("relay_worker.run.carry", carried)
    monkeypatch.setattr("relay_worker.run.serving", serve)
    monkeypatch.setattr(
        "relay_worker.run.prior_spend", lambda *a, **k: types.SimpleNamespace(seed=lambda g: None)
    )
    work_run(*seam(store), submit_one(), evidence=file_evidence(store), month_limit_usd=LIMIT)
    assert paced == [False, True]
    assert "run it again once those attempts have ended" in capsys.readouterr().err


def test_only_the_container_runner_with_the_sandboxed_sdk_worker_seal_a_run(
    gateway: Serving,
    manifest: RunManifest,
    commit: Callable[[Any, str], str],
    tmp_path: Any,
) -> None:
    real = DockerSandbox("image")
    sdk = sdk_worker(real, gateway, manifest, commit, tmp_path)
    fake = sdk_worker(ScriptedSandbox(writes()), gateway, manifest, commit, tmp_path)
    assert sealed(ContainerRunner(real), sdk)
    assert not sealed(ContainerRunner(real), fake)
    assert not sealed(LOCAL, sdk)


def test_a_local_runner_with_the_sdk_worker_is_refused_for_a_held_out_run(
    gateway: Serving,
    manifest: RunManifest,
    commit: Callable[[Any, str], str],
    tmp_path: Any,
    store: LocalStore,
) -> None:
    run_id = submit_held_out(init_repo(tmp_path / "project"), store)
    ticks = iter(range(100_000))

    def clock() -> datetime:
        return T0 + timedelta(seconds=next(ticks))

    with pytest.raises(ControllerError, match="held-out check api-held-out"):
        carry(
            *seam(store),
            run_id,
            lambda workspace: sdk_worker(
                DockerSandbox("image"), gateway, manifest, workspace.commit_all, tmp_path
            ),
            clock,
        )
    assert store.run(run_id).state is RunState.QUEUED


def test_the_summary_counts_evidence_that_lives_in_the_evidence_store_not_in_scratch(
    ready: None,
    gateway: Serving,
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    elsewhere = FileEvidence(Scratch(tmp_path / "elsewhere"))
    real_carry = carry

    def carried(*args: Any, **kwargs: Any) -> RunRecord:
        ticks = iter(range(1, 100_000))
        return real_carry(
            args[0],
            args[1],
            args[2],
            args[3],
            metered(kwargs.get("evidence") or file_evidence(store)),
            lambda: T0 + timedelta(seconds=next(ticks)),
            evidence=kwargs.get("evidence"),
        )

    @contextlib.contextmanager
    def serve(**kwargs: Any) -> Iterator[Serving]:
        yield gateway

    monkeypatch.setattr("relay_worker.run.build_image", lambda *a: "image")
    monkeypatch.setattr("relay_worker.run.carry", carried)
    monkeypatch.setattr("relay_worker.run.serving", serve)
    monkeypatch.setattr(
        "relay_worker.run.prior_spend", lambda *a, **k: types.SimpleNamespace(seed=lambda g: None)
    )
    run_id = submit_one()
    run = work_run(*seam(store), run_id, evidence=elsewhere, month_limit_usd=LIMIT)
    assert run.state is RunState.PUBLISHING
    assert list(file_evidence(store).read_all(run_id)) == []
    saved = store.summaries([run_id])[run_id]
    reported = build(store, store, elsewhere, run_id)
    costs = [
        Decimal(attempt["evidence"]["ledger_usd"])
        for task in reported["tasks"]
        for attempt in task["attempts"]
    ]
    assert saved.settled_usd == sum(costs, Decimal(0)) == Decimal("0.0125")


def test_work_run_writes_the_live_status_to_the_store(
    ready: None,
    gateway: Serving,
    store: LocalStore,
    submit_one: Callable[..., str],
    assignment: Assignment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    def carried(*args: Any, **kwargs: Any) -> RunRecord:
        worker = args[4](Workspace(tmp_path / "workspace", T0))
        worker.work(replace(assignment, run_id=args[3]))
        record: RunRecord = store.run(args[3])
        return record

    @contextlib.contextmanager
    def serve(**kwargs: Any) -> Iterator[Serving]:
        yield gateway

    monkeypatch.setattr("relay_worker.run.build_image", lambda *a: "image")
    monkeypatch.setattr(
        "relay_worker.run.make_sandboxes",
        lambda labels: Sandboxes(ScriptedSandbox(writes())),
    )
    monkeypatch.setattr("relay_worker.run.carry", carried)
    monkeypatch.setattr("relay_worker.run.serving", serve)
    monkeypatch.setattr(
        "relay_worker.run.prior_spend", lambda *a, **k: types.SimpleNamespace(seed=lambda g: None)
    )
    run_id = submit_one()
    work_run(*seam(store), run_id, evidence=file_evidence(store), month_limit_usd=LIMIT)
    assert [status.task_id for status in store.live(run_id)] == [assignment.task.id]
