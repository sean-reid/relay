"""A run takes over the lemmas of a proof task an earlier run split, through the real stores and
controller and the real Lean image, and proves the rest."""

from pathlib import Path

import pytest
from carry_support import record_of
from control_support import playing
from lean_split_support import BIG, BIG_PROOF, script, submit_split_proof
from slice_support import Clock, metered, states

from relay_cli.carry import CarryFrom
from relay_controller.container_checks import ContainerRunner
from relay_controller.environments import Sandboxes
from relay_controller.local import carry
from relay_controller.scripted import Script, Step
from relay_domain.acceptance import CheckOutcome
from relay_domain.states import RunState, TaskState
from relay_store.backend import file_backend
from relay_store.local import LocalStore
from repo_fixture import Repo

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]

UNFINISHED = BIG + "-- to be proved\n"
IMPORTING = BIG_PROOF.replace("import Lib.Defs\n", "import Lib.Defs\nimport Proofs.Second\n")


def with_join(base: Script, *proofs: str) -> Script:
    steps = tuple(Step(write={"Proofs/Big.lean": text}) for text in proofs)
    return base.model_copy(update={"tasks": {**base.tasks, "big-join": steps}})


def test_a_proof_split_whose_join_failed_carries_its_proved_lemmas(
    repo: Repo, clock: Clock, lean_sandboxes: Sandboxes, tmp_path: Path
) -> None:
    backend = file_backend(tmp_path / "store")
    store = backend.records
    assert isinstance(store, LocalStore)
    earlier = submit_split_proof(repo, store, tmp_path)
    runner = ContainerRunner(lean_sandboxes)
    failed = carry(
        backend.records,
        backend.inputs,
        backend.scratch,
        earlier,
        metered(backend.evidence, with_join(script(), UNFINISHED, IMPORTING)),
        clock,
        evidence=backend.evidence,
        runner=runner,
        scripted=True,
    )
    assert failed.state is RunState.INCOMPLETE
    assert states(store, earlier) == {
        "big": TaskState.FAILED,
        "big-first": TaskState.ACCEPTED,
        "big-second": TaskState.ACCEPTED,
        "big-join": TaskState.FAILED,
    }

    run_id = submit_split_proof(
        repo, store, tmp_path, carry_from=CarryFrom(earlier, backend), name="again"
    )

    (split,) = record_of(backend, run_id).splits
    assert [item.id for item in split.carried] == ["big-first", "big-second"]
    assert [item.id for item in split.open] == ["big-join"]
    seen: list[str] = []
    done = carry(
        backend.records,
        backend.inputs,
        backend.scratch,
        run_id,
        playing(seen, with_join(script(), BIG_PROOF)),
        clock,
        evidence=backend.evidence,
        runner=runner,
        scripted=True,
    )

    assert seen == ["big-join-1"]
    assert done.state is RunState.PUBLISHING
    assert set(states(store, run_id).values()) == {TaskState.ACCEPTED}
    (decided,) = store.attempts(run_id, "big-join")
    assert [(c.check_id, c.outcome) for c in decided.checks] == [
        (f"big-{suffix}", CheckOutcome.PASSED)
        for suffix in ("builds", "statement", "axioms", "kernel")
    ]
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert [check.check_id for check in candidate.checks] == [
        f"big-{suffix}" for suffix in ("builds", "statement", "axioms", "kernel")
    ]
    assert {check.commit for check in candidate.checks} == {candidate.head}
    assert all(check.outcome is CheckOutcome.PASSED for check in candidate.checks)
