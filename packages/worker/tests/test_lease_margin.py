"""An attempt's time limit ends before the lease the controller granted it."""

from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from loop_harness import Machine
from loop_harness import machine as machine
from loop_harness import submit as submit
from scripted import ScriptedSandbox

from bundle_fixture import file_evidence, seam
from relay_domain.states import AttemptState
from relay_store.local import LocalStore
from relay_worker import run as run_module
from relay_worker.attempt_time import attempt_seconds
from relay_worker.run import work_run

HOURS = 3600


@pytest.mark.parametrize(
    ("lease", "limit"),
    [(2 * HOURS, 2 * HOURS - 300), (HOURS, HOURS - 300), (600, 300), (400, 200), (100, 50), (1, 1)],
)
def test_the_limit_ends_five_minutes_before_the_lease_and_never_under_half_of_it(
    lease: int, limit: int
) -> None:
    assert attempt_seconds(lease) == limit
    assert limit >= lease / 2


def test_an_attempt_that_uses_all_its_time_is_accepted_inside_the_lease(
    machine: Machine, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    started = machine.clock.now
    limits: list[int] = []

    def uses_all_its_time(call: dict[str, Any]) -> None:
        limits.append(call["timeout_seconds"])
        machine.clock.jump(timedelta(seconds=call["timeout_seconds"]))

    machine.after_post = uses_all_its_time
    machine.run()
    assert limits == [attempt_seconds(HOURS)]
    assert machine.clock.now - started == timedelta(seconds=limits[0])
    assert machine.store.attempts(run_id, "api")[0].state is AttemptState.ACCEPTED


def test_the_same_attempt_without_the_margin_is_fenced(
    machine: Machine, submit: Callable[..., str]
) -> None:
    run_id = submit("one")

    def uses_the_whole_lease(call: dict[str, Any]) -> None:
        machine.clock.jump(timedelta(seconds=call["timeout_seconds"] + 300))

    machine.after_post = uses_the_whole_lease
    machine.run()
    assert machine.store.attempts(run_id, "api")[0].state is AttemptState.FENCED


def test_relay_worker_run_gives_its_attempts_the_same_margin(
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    upstream: tuple[Any, str],
) -> None:
    def stop(tree: Path, out: Path) -> int | None:
        raise KeyboardInterrupt

    sandbox = ScriptedSandbox(stop)
    monkeypatch.setattr(run_module, "available", lambda: True)
    monkeypatch.setattr(run_module, "bind_address", lambda: "127.0.0.1")
    monkeypatch.setattr(run_module, "build_image", lambda: "image")
    monkeypatch.setattr(run_module, "DockerSandbox", lambda image: sandbox)
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", "sk-ant-provider-secret-for-tests")
    run_id = submit_one(manifest=lambda run: run["execution"].update(max_attempt_hours=2))
    with pytest.raises(KeyboardInterrupt):
        work_run(
            *seam(store),
            run_id,
            evidence=file_evidence(store),
            month_limit_usd=Decimal("50"),
            api_base=upstream[1],
            warn=lambda line: None,
        )
    assert [call["timeout_seconds"] for call in sandbox.calls] == [2 * HOURS - 300]
