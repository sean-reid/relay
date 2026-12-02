"""One loop carries tasks of different route policies, each on its own model."""

from pathlib import Path
from typing import Any

import pytest
from loop_cycles import MIDMONTH, cycles, mid_machine
from slice_support import init_repo, submit_local_slice

from relay_gateway.fake_provider import FakeUpstream
from relay_store.local import LocalStore
from relay_worker.sdk_worker import DEFAULT_ROUTES


def test_one_loop_keeps_two_tiers_apart_as_the_provider_saw_them(
    store: LocalStore,
    upstream: tuple[FakeUpstream, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    machine = mid_machine(store, upstream, monkeypatch)

    def two_tiers(run: dict[str, Any]) -> None:
        run["tasks"] = run["tasks"][:2]
        run["tasks"][0]["route_policy"] = "small-code@1"
        run["tasks"][1]["route_policy"] = "top-code@1"

    def their_checks(checks: dict[str, Any]) -> None:
        checks["checks"] = checks["checks"][:2]

    run_id = submit_local_slice(
        init_repo(tmp_path / "project"), store, two_tiers, their_checks, MIDMONTH
    )
    cycles(machine, 4, routes=DEFAULT_ROUTES)

    assert len(machine.gateways) == 1
    assert machine.worked() == [run_id, run_id]
    assert [request["body"]["model"] for request in machine.fake.sent()] == [
        "claude-haiku-5-5",
        "claude-opus-5-5",
    ]
    assert [
        (record["task_id"], record["model"], record["effort"])
        for record in machine.evidence(run_id)
    ] == [("api", "claude-haiku-5-5", "medium"), ("cli", "claude-opus-5-5", "high")]
