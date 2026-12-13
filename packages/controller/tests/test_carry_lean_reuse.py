"""A Lean pass a carried attempt was accepted with is reused only under the digest and the
fingerprint it was recorded with."""

from lean_support import lean

from relay_controller.lean_reuse import Reuse, earlier_passes
from relay_domain.acceptance import AcceptanceManifest, CheckDefinition, CheckOutcome
from relay_domain.fingerprint import check_fingerprints
from relay_domain.tasks import CandidateRecord, CarriedFrom, CheckRecord, Integration

COMMIT = "1" * 40
HEAD = "2" * 40
DIGEST = "a" * 64


def setup() -> tuple[list[CheckDefinition], dict[str, str], CarriedFrom, CandidateRecord]:
    group = [lean("lean_build", 600, id="x-build"), lean("lean_challenge", 700, id="x-challenge")]
    prints = check_fingerprints(AcceptanceManifest(schema_version="1.0", checks=group), [])
    records = tuple(
        CheckRecord(
            check_id=item.id,
            version=1,
            adapter=item.adapter,
            outcome=CheckOutcome.PASSED,
            commit=COMMIT,
            input_digest=DIGEST,
            fingerprint=prints[item.id],
        )
        for item in group
    )
    origin = CarriedFrom(
        run_id="run-0000",
        task_id="x",
        attempt_id="x-1",
        commit=COMMIT,
        base_commit="3" * 40,
        fingerprint="c" * 64,
        check_fingerprints=prints,
        checks=records,
    )
    candidate = CandidateRecord(
        schema_version="1.0",
        run_id="run-0001",
        base_commit="3" * 40,
        head=HEAD,
        integrated=(
            Integration(task_id="x", attempt_id="x-1", candidate_commit=COMMIT, head=HEAD),
        ),
    )
    return group, prints, origin, candidate


def test_a_carried_task_stands_in_for_the_accepted_attempt_it_came_from() -> None:
    group, prints, origin, candidate = setup()
    taken = earlier_passes(lambda task: [], candidate, "run-0001", "f" * 64, {"x": origin})
    assert taken["x"].attempt_id == "x-1 of run run-0000"
    reuse = Reuse(taken, {"x-build": "x", "x-challenge": "x"}, prints)
    ask = reuse.for_group(group)
    assert ask(DIGEST) is not None
    assert ask("b" * 64) is None
    assert ask(None) is None
    found = ask(DIGEST)
    assert found is not None
    assert found["x-build"].reused
    assert found["x-build"].detail.startswith("reused from attempt x-1 of run run-0000")


def test_a_check_that_changed_since_the_carried_attempt_is_not_reused() -> None:
    group, prints, origin, candidate = setup()
    taken = earlier_passes(lambda task: [], candidate, "run-0001", "f" * 64, {"x": origin})
    changed = {**prints, "x-build": "d" * 64}
    assert (
        Reuse(taken, {"x-build": "x", "x-challenge": "x"}, changed).for_group(group)(DIGEST) is None
    )


def test_a_carried_commit_that_is_not_the_one_integrated_is_not_taken() -> None:
    _, _, origin, candidate = setup()
    moved = origin.model_copy(update={"commit": "9" * 40})
    assert earlier_passes(lambda task: [], candidate, "run-0001", "f" * 64, {"x": moved}) == {}


def test_a_task_that_is_not_carried_still_needs_an_attempt_of_this_run() -> None:
    _, _, _, candidate = setup()
    assert earlier_passes(lambda task: [], candidate, "run-0001", "f" * 64, {}) == {}
