"""What an attempt that ends in an interrupt tells the one that asked for it, read through the real
attempter with a worker that writes its evidence and is interrupted."""

import contextlib
import json
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from relay_controller.vet_attack import Tried, attached
from relay_controller.worker import Assignment
from relay_domain.manifest import Task, TaskKind
from relay_store.evidence import evidence_stem
from relay_worker import statement_attempts


def assignment(tmp_path: Path) -> Assignment:
    task = Task(
        id="clamp-wrong-1",
        kind=TaskKind.CODE,
        environment="shell@project",
        goal="Write it.",
        writable_paths=("src/**",),
        model_budget_usd=Decimal("0.10"),
        route_policy="small-code@1",
        acceptance_checks=("exact",),
    )
    return Assignment(
        run_id="vet-wrong-1",
        task=task,
        attempt_id="clamp-wrong-1-1",
        number=1,
        route_policy="small-code@1",
        rung=0,
        base_commit="a" * 40,
        tree=tmp_path,
        brief="x",
    )


def interrupted(
    facts: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Tried | None:
    class Worker:
        def __init__(self, *_: object, evidence_dir: Path, **__: object) -> None:
            self.evidence = evidence_dir

        def work(self, given: Assignment) -> object:
            stem = evidence_stem(self.evidence, given.run_id, given.task.id, given.attempt_id)
            stem.parent.mkdir(parents=True, exist_ok=True)
            stem.with_name(f"{stem.name}.json").write_text(json.dumps(facts))
            raise KeyboardInterrupt

    @contextlib.contextmanager
    def serving(**_: object) -> Iterator[object]:
        yield object()

    monkeypatch.setattr(statement_attempts, "refuse_unless_configured", lambda *_: None)
    monkeypatch.setattr(statement_attempts, "serving", serving)
    monkeypatch.setattr(statement_attempts, "bind_address", lambda: "127.0.0.1")
    monkeypatch.setattr(statement_attempts, "SdkWorker", Worker)
    with (
        statement_attempts.attempter(
            lambda *_: "c" * 40,
            object(),  # type: ignore[arg-type]
            object(),  # type: ignore[arg-type]
            spend_usd=Decimal("0.40"),
            turns=5,
            attempts=1,
        ) as attempt,
        pytest.raises(KeyboardInterrupt) as raised,
    ):
        attempt(assignment(tmp_path))
    return attached(raised.value)


def test_an_interrupted_attempt_hands_back_its_settled_spend_and_turns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    found = interrupted({"ledger_nanos": 30_000_000, "turns": 4}, monkeypatch, tmp_path)
    assert found == Tried(None, 4, Decimal("0.03"), "interrupted", False)


def test_an_interrupted_attempt_with_only_a_hold_counts_the_hold_as_an_estimate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    found = interrupted({"held_nanos": 100_000_000}, monkeypatch, tmp_path)
    assert found == Tried(None, 0, Decimal("0.10"), "interrupted", True)
