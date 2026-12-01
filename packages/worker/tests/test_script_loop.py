"""relay-worker loop with a script: the worker's own start and holds, and no gateway or key."""

import fcntl
from decimal import Decimal

import pytest
from loop_cycles import month_notices
from loop_harness import KEY, Machine, states
from loop_harness import machine as machine
from loop_harness import submit as submit
from loop_harness import two_runs as two_runs
from slice_support import GOOD
from spend_support import leave

from relay_domain.states import AttemptState, RunState
from relay_store.local import LocalStore
from relay_worker.month_hold import month_reason
from relay_worker.run import RefusedError
from relay_worker.scripted_attempts import STARTED


def scripted(machine: Machine, **options: object) -> int:
    return machine.run(script=GOOD, api_base=None, **options)


def written(store: LocalStore) -> str:
    """Every file the worker left under the store's scratch directory, as text."""
    return "\n".join(
        path.read_text(errors="replace")
        for path in sorted(store.scratch.root.rglob("*"))
        if path.is_file() and ".git" not in path.parts
    )


def test_a_scripted_loop_carries_two_runs_and_starts_no_gateway(
    machine: Machine, two_runs: tuple[str, str]
) -> None:
    assert scripted(machine) == 0
    assert states(machine, *two_runs) == [RunState.PUBLISHING, RunState.PUBLISHING]
    for run_id in two_runs:
        assert machine.store.attempts(run_id, "api")[-1].state is AttemptState.ACCEPTED
    assert machine.order == [
        "_one_invocation",
        "sweep",
        "recover_attempts",
        "upload_missing",
        "run_loop",
    ]
    assert machine.gateways == []
    assert machine.sandbox.calls == []
    assert machine.fake.requests == []


def test_the_start_says_the_loop_is_scripted_and_names_no_provider(machine: Machine) -> None:
    scripted(machine)
    assert machine.said[0] == STARTED
    assert not any("provider" in line for line in machine.said)


def test_an_attempt_leaves_an_evidence_record_of_zero_cost_marked_scripted(
    machine: Machine, two_runs: tuple[str, str]
) -> None:
    scripted(machine)
    for run_id in two_runs:
        (record,) = machine.evidence(run_id)
        assert (record["model"], record["effort"]) == ("scripted", "scripted")
        assert record["outcome"] == "candidate"
        assert record["month"] == "2026-11"
        assert record["ledger_nanos"] == record["held_nanos"] == 0
        assert record["ledger_usd"] == record["held_usd"] == "0.00"
        assert record["requests"] == record["input_tokens"] == record["output_tokens"] == 0
        result = machine.store.attempts(run_id, "api")[-1].result
        assert result is not None
        assert record["commit"] == result.candidate_commit
        summary = machine.store.summaries([run_id])[run_id]
        assert Decimal(summary.settled_usd) == 0


def test_a_missing_provider_key_is_no_refusal_with_a_script_and_still_is_without_one(
    machine: Machine, two_runs: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RELAY_PROVIDER_API_KEY")
    assert scripted(machine) == 0
    with pytest.raises(RefusedError, match="RELAY_PROVIDER_API_KEY is not set"):
        machine.run()


def test_a_provider_key_in_the_environment_is_not_used_or_written(
    machine: Machine, two_runs: tuple[str, str]
) -> None:
    assert scripted(machine) == 0
    assert machine.gateways == []
    assert machine.fake.requests == []
    assert KEY not in written(machine.store)
    assert not any(KEY in line for line in machine.said)


def test_the_month_hold_still_holds_every_run_when_the_store_already_spent_the_limit(
    machine: Machine, two_runs: tuple[str, str]
) -> None:
    leave(machine.store, "run-earlier", "api", 1, settled=60_000_000, month="2026-11")
    assert scripted(machine, month_limit_usd=Decimal("0.05")) == 0
    assert states(machine, *two_runs) == [RunState.QUEUED, RunState.QUEUED]
    assert any(month_reason("2026-11") in line for line in machine.said)
    assert month_notices(machine) != []


def test_a_second_worker_on_the_store_is_refused_while_a_scripted_one_holds_it(
    machine: Machine, two_runs: tuple[str, str]
) -> None:
    with machine.store.scratch.worker_lock().open("ab") as file:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RefusedError, match="another relay-worker is already working"):
            scripted(machine)
