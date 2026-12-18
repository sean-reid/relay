"""Running the in-process loop for a number of cycles, in a month of its own, with small routes."""

import json
import os
import signal
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from loop_harness import Clock, Machine, make_machine
from slice_support import init_repo, submit_local_slice

from relay_domain.events import Actor, ActorKind
from relay_gateway.fake_provider import FakeUpstream
from relay_store.backend import Backend, file_backend
from relay_store.local import LocalStore
from relay_worker.models import Route

MIDMONTH = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
OWNER = Actor(kind=ActorKind.OWNER, id="sean")
SMALL = Route(model="claude-sonnet-5-5", effort="medium", max_output_tokens=1000, max_turns=60)
SMALL_ROUTES = {"standard-code@1": SMALL, "grounded-writing@1": SMALL}
# The fake provider settles one request at 11_722_000 nanodollars and reserves 21_310_000, and a
# route of 1000 output tokens needs 10_000_000 left in the month for the loop to start anything.
FUNDS_ONE_ATTEMPT = "0.0215"
FUNDS_ONE_REQUEST_AND_A_HALF = "0.03"


def backend_of(machine: Machine) -> Backend:
    return file_backend(machine.store.root)


def mid_machine(
    store: LocalStore, upstream: tuple[FakeUpstream, str], patch: pytest.MonkeyPatch
) -> Machine:
    return make_machine(store, upstream, patch, Clock(MIDMONTH))


def mid_submitter(tmp_path: Path, store: LocalStore) -> Callable[..., str]:
    repo = init_repo(tmp_path / "project")

    def named(name: str, task_budget_usd: str | None = None) -> str:
        def only_the_first(run: dict[str, Any]) -> None:
            run["project_id"] = f"loop-{name}"
            run["tasks"] = run["tasks"][:1]
            if task_budget_usd is not None:
                run["tasks"][0]["model_budget_usd"] = task_budget_usd

        def only_its_check(checks: dict[str, Any]) -> None:
            checks["checks"] = checks["checks"][:1]

        return submit_local_slice(
            repo,
            store,
            only_the_first,
            only_its_check,
            MIDMONTH,
            unfunded=task_budget_usd is not None,
        )

    return named


MOST_CLOCK_READS = 200_000


class Hot(BaseException):
    """Raised past the loop's own error handling, which would otherwise swallow it."""


def cycles(
    machine: Machine,
    count: int,
    each: Callable[[int], None] = lambda number: None,
    **options: Any,
) -> int:
    """Run the loop until it has slept `count` times, which is one cycle that did nothing each,
    calling `each` with the number of the sleep. A signal ends it the way Ctrl-C does, and a loop
    that reads the clock more than MOST_CLOCK_READS times without sleeping fails the test."""
    naps: list[float] = []
    reads = [0]

    def clock() -> datetime:
        reads[0] += 1
        if reads[0] > MOST_CLOCK_READS:
            raise Hot(f"the loop read the clock {MOST_CLOCK_READS} times without finishing")
        return machine.clock()

    def sleep(seconds: float) -> None:
        machine.clock.sleep(seconds)
        naps.append(seconds)
        each(len(naps))
        if len(naps) >= count:
            os.kill(os.getpid(), signal.SIGINT)

    settings: dict[str, Any] = {
        "once": False,
        "sleep": sleep,
        "interval": 60,
        "clock": clock,
        "routes": SMALL_ROUTES,
        **options,
    }
    return machine.run(**settings)


def notices(machine: Machine) -> list[dict[str, Any]]:
    path = machine.store.root / "loop" / "notices.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def month_notices(machine: Machine) -> list[dict[str, Any]]:
    """The notices about the month's limit; publishing may have noticed things of its own."""
    return [n for n in notices(machine) if n["reason"].startswith("the model spending limit")]


def questions(machine: Machine, *run_ids: str) -> list[Any]:
    return [q for run_id in run_ids for q in machine.store.questions(run_id)]
