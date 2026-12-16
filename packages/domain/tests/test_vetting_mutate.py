"""The record of mutations of a reference solution: what it refuses and what it says."""

from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.vetting_mutate import (
    Dropped,
    MutatedTask,
    Mutation,
    Omitted,
    mutate_flags,
    mutate_reading,
    omitted_flags,
    task_bytes,
    trimmed,
)


def mutation(label: str, outcome: str, by: str | None = None) -> Mutation:
    return Mutation.model_validate(
        {
            "label": label,
            "file": "src/clamp.py",
            "rule": "The result never exceeds the upper bound.",
            "outcome": outcome,
            "rejected_by": by,
            "diff": f"handoff.vet-mutate/clamp/{label}.diff",
        }
    )


def held(label: str, patch: str, cut: bool = False) -> Mutation:
    return Mutation.model_validate(
        {
            "label": label,
            "file": "src/clamp.py",
            "rule": "The result never exceeds the upper bound.",
            "outcome": "survived",
            "patch": patch,
            "patch_cut": cut,
        }
    )


def task(*found: Mutation, **fields: Any) -> MutatedTask:
    values: dict[str, Any] = {
        "task": "clamp",
        "key": "k",
        "inputs": "i",
        "model": "claude-opus-5-5",
        "limit_usd": Decimal("1.00"),
        "spent_usd": Decimal("0.10"),
        "max_mutations": 30,
        "task_seconds": 300,
        "mutation_seconds": 120,
        "proposed": len(found),
        "mutations": found,
    }
    return MutatedTask.model_validate(values | fields)


def test_only_a_rejected_mutation_names_the_check_that_rejected_it() -> None:
    with pytest.raises(ValidationError, match="only a rejected mutation"):
        mutation("mutation-1", "survived", "basic")
    with pytest.raises(ValidationError, match="only a rejected mutation"):
        mutation("mutation-1", "rejected")


def test_the_proposals_must_add_up_to_what_was_dropped_run_and_left() -> None:
    task(mutation("mutation-1", "survived"), proposed=4, dropped=Dropped(unquoted=2), not_run=1)
    with pytest.raises(ValidationError, match="do not add up"):
        task(mutation("mutation-1", "survived"), proposed=4, dropped=Dropped(unquoted=2))
    with pytest.raises(ValidationError, match="twice"):
        task(mutation("mutation-1", "survived"), mutation("mutation-1", "survived"))


def test_the_reading_counts_each_outcome() -> None:
    found = task(
        mutation("mutation-1", "survived"),
        mutation("mutation-2", "rejected", "basic"),
        mutation("mutation-3", "did_not_build"),
        mutation("mutation-4", "timed_out"),
    )
    assert mutate_reading(found) == (
        "4 mutations run, 1 rejected, 1 survived, 1 did not build, 1 timed out"
    )


def test_the_flags_name_each_survivor_a_limit_and_what_was_dropped() -> None:
    found = task(
        mutation("mutation-1", "survived"),
        mutation("mutation-2", "rejected", "basic"),
        proposed=6,
        dropped=Dropped(unquoted=1, ambiguous=1),
        not_run=2,
        cut="time",
    )
    assert mutate_flags(found, "/tmp/x") == [
        "task clamp: the mutation pass stopped at the time limit after 2 mutations and $0.10, "
        "2 proposed mutations were not run",
        "task clamp: 2 of 6 proposals dropped: 1 whose old text occurs more than once, "
        "1 whose rule is not in the brief or a context file",
        'task clamp: mutation-1 in src/clamp.py breaks "The result never exceeds the upper '
        'bound." and passes every check that counts, diff at '
        "/tmp/x/handoff.vet-mutate/clamp/mutation-1.diff",
    ]
    assert mutate_flags(task(mutation("mutation-1", "rejected", "basic"))) == []


def test_a_trimmed_record_keeps_the_outcomes_and_loses_detail_and_the_end_of_a_long_rule() -> None:
    long = Mutation.model_validate(
        {
            "label": "mutation-1",
            "file": "src/clamp.py",
            "rule": "x" * 250,
            "outcome": "errored",
            "detail": "check basic did not conclude",
        }
    )
    found = task(long)
    small = trimmed(found)
    assert [(item.outcome, item.detail, len(item.rule)) for item in small.mutations] == [
        ("errored", "", 100)
    ]
    assert len(small.model_dump_json()) < len(found.model_dump_json())


def test_a_task_left_out_is_named_with_its_reason() -> None:
    line = omitted_flags(Omitted(task="clamp", reason="the vetting record has no room"))
    assert line == "task clamp: no mutations in the record: the vetting record has no room"


def test_a_survivor_that_holds_its_diff_says_so_and_says_when_it_was_cut() -> None:
    whole = mutate_flags(task(held("mutation-1", "-a\n+b\n")))
    assert whole[-1].endswith("passes every check that counts, diff in the record")
    cut = mutate_flags(task(held("mutation-1", "-a\n+b\n", True)))
    assert cut[-1].endswith("diff in the record (cut short)")


def test_a_record_written_before_patches_and_dropped_quotes_still_loads() -> None:
    old = mutation("mutation-1", "survived")
    assert (old.patch, old.patch_cut) == (None, False)
    assert task(old).unquoted == ()
    assert mutate_flags(task(old))[-1].endswith("diff at handoff.vet-mutate/clamp/mutation-1.diff")


def test_a_trimmed_record_drops_the_quotes_it_kept() -> None:
    found = task(mutation("mutation-1", "survived"), proposed=3, dropped=Dropped(unquoted=2))
    found = found.model_copy(update={"unquoted": ("one", "two")})
    assert trimmed(found).unquoted == ()


def test_a_trimmed_record_cuts_a_long_patch_and_says_so_and_leaves_a_short_one() -> None:
    found = task(held("mutation-1", "x" * 1000), held("mutation-2", "-a\n+b\n"))
    first, second = trimmed(found).mutations
    assert (len(first.patch or ""), first.patch_cut) == (300, True)
    assert (second.patch, second.patch_cut) == ("-a\n+b\n", False)


def test_the_room_a_task_needs_covers_its_trimmed_patches() -> None:
    assert task_bytes(10) - task_bytes(0) >= 10 * (450 + 300)
