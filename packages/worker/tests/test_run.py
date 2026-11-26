"""relay-worker's refusals and route overrides, with no Docker."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from scripted import ScriptedSandbox, writes
from slice_support import scripted

from relay_controller.local import carry
from relay_domain.manifest import RunManifest
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_gateway.serve import Serving
from relay_store.local import LocalStore
from relay_worker import DEFAULT_ROUTES, RouteError, SdkWorker
from relay_worker.main import main
from relay_worker.run import Overrides, RefusedError, work_run

LIMIT = Decimal("50.00")
T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


@pytest.fixture
def ready(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("relay_worker.run.available", lambda: True)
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
        work_run(store, run_id, month_limit_usd=LIMIT)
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
    carry(store, run_id, scripted(), lambda: T0 + timedelta(seconds=next(ticks)))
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

    def record_options(given: LocalStore, reference: str, **options: Any) -> RunRecord:
        seen.update(options, reference=reference)
        return given.run(reference)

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
