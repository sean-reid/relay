"""The warm step at the start of a run: which plans it asks for, and that nothing it does stops
the run."""

import json
import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from lean_cache_support import Compiling, held
from lean_reuse_support import Lean, carried, submitted
from lean_support import lean

from relay_controller.container_checks import ContainerRunner
from relay_controller.crashes import DiskFullError
from relay_controller.environments import Sandboxes
from relay_controller.lean_cache import WARM_SECONDS, LeanCache
from relay_controller.lean_checks import warm_lean
from relay_controller.lean_container import LeanContainers
from relay_controller.lean_steps import Plan
from relay_domain.acceptance import CheckDefinition
from relay_domain.lean_imports import held_landing
from relay_store.local import LocalStore
from repo_fixture import Repo


class Warmer:
    def __init__(self, fail: Exception | None = None) -> None:
        self.asked: list[int] = []
        self.fail = fail

    def warm(self, plan: Plan, left: Callable[[], float]) -> int:
        self.asked.append(len(plan.trusted_upstream))
        if self.fail is not None:
            raise self.fail
        return len(plan.trusted_upstream)


def two_proofs(tmp_path: Path) -> tuple[list[CheckDefinition], dict[str, dict[str, Path]]]:
    """A proof that imports three modules and one that imports the first two."""
    long, short = held(tmp_path / "long"), held(tmp_path / "short")
    checks: list[CheckDefinition] = []
    files: dict[str, dict[str, Path]] = {}
    for name, task, count in (("a", short, 2), ("b", long, 3)):
        upstream = task.plan.challenge.upstream[:count]
        for item in task.checks:
            fields: dict[str, Any] = {
                "id": f"{name}-{item.adapter.value.replace('_', '-')}",
                "proof_file": f"{name}.lean",
            }
            if item.adapter.value == "lean_challenge":
                fields["upstream"] = [entry.model_dump(mode="json") for entry in upstream]
            checks.append(
                lean(
                    item.adapter.value,
                    item.timeout_seconds,
                    **fields,
                    **(
                        {"allowed_axioms": ["propext"]}
                        if item.adapter.value == "lean_axioms"
                        else {}
                    ),
                )
            )
        files[f"{name}-lean-challenge"] = {
            held_landing(entry.module): path
            for entry, path in zip(upstream, task.plan.trusted_upstream, strict=False)
        }
        files[f"{name}-lean-challenge"]["t/A.lean"] = task.trusted
    return checks, files


def test_the_longest_chain_is_asked_for_first_and_each_plan_once(tmp_path: Path) -> None:
    checks, files = two_proofs(tmp_path)
    warmer = Warmer()
    assert warm_lean(checks, warmer, files) == 5
    assert warmer.asked == [3, 2]


def test_a_runner_that_cannot_warm_is_left_alone(tmp_path: Path) -> None:
    checks, files = two_proofs(tmp_path)
    assert warm_lean(checks, object(), files) == 0


def test_a_proof_whose_trusted_copies_are_missing_is_not_warmed(tmp_path: Path) -> None:
    checks, _ = two_proofs(tmp_path)
    warmer = Warmer()
    assert warm_lean(checks, warmer, {}) == 0
    assert warmer.asked == []


def test_a_failure_of_the_warm_step_goes_to_the_log_and_not_to_the_run(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    checks, files = two_proofs(tmp_path)
    warmer = Warmer(RuntimeError("anything"))
    with caplog.at_level(logging.WARNING, logger="relay.lean-cache"):
        assert warm_lean(checks, warmer, files) == 0
    assert "the warm step failed" in caplog.text


def test_a_full_disk_is_the_runs_to_handle(tmp_path: Path) -> None:
    checks, files = two_proofs(tmp_path)
    with pytest.raises(DiskFullError):
        warm_lean(checks, Warmer(DiskFullError("full")), files)


def test_the_stop_is_asked_before_each_plan(tmp_path: Path) -> None:
    checks, files = two_proofs(tmp_path)
    warmer = Warmer()
    asked: list[int] = []

    def stop() -> bool:
        asked.append(len(warmer.asked))
        return len(warmer.asked) == 1

    assert warm_lean(checks, warmer, files, stop=stop) == 3
    assert asked == [0, 1]
    assert warmer.asked == [3]


def runner_over(sandbox: Compiling, cache: LeanCache | None) -> ContainerRunner:
    boxes = Sandboxes()
    boxes._built["lean@4.36.0"] = sandbox
    return ContainerRunner(boxes, cache)


def test_the_container_runner_warms_through_its_cache(tmp_path: Path) -> None:
    task = held(tmp_path)
    sandbox = Compiling()
    runner = runner_over(sandbox, LeanCache(tmp_path / "cache"))
    assert runner.warm(task.plan) == 3
    assert runner.warm(task.plan) == 0
    assert runner_over(Compiling(), None).warm(task.plan) == 0


def test_a_sandbox_that_fails_does_not_fail_the_runners_warm_step(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class Broken(Compiling):
        def image_id(self) -> str | None:
            raise RuntimeError("docker is not answering")

    with caplog.at_level(logging.WARNING, logger="relay.lean-cache"):
        assert runner_over(Broken(), LeanCache(tmp_path / "cache")).warm(held(tmp_path).plan) == 0
    assert "the warm step failed" in caplog.text


def test_a_run_warms_the_chains_of_its_proofs_once_before_its_tasks_start(
    tmp_path: Path, store: LocalStore, repo: Repo, clock: Callable[[], datetime]
) -> None:
    run_id = submitted(tmp_path, repo, store)
    sandbox = Lean()
    carried(store, run_id, clock, sandbox)
    assert sandbox.warms > 0


def test_the_seconds_a_plan_is_given_are_capped_and_end_when_the_run_stops(tmp_path: Path) -> None:
    checks, files = two_proofs(tmp_path)
    given: list[float] = []
    stopped = [False]

    class Timing(Warmer):
        def warm(self, plan: Plan, left: Callable[[], float]) -> int:
            given.append(left())
            stopped[0] = True
            given.append(left())
            stopped[0] = False
            return 0

    warm_lean(checks, Timing(), files, stop=lambda: stopped[0])
    assert 0 < given[0] <= WARM_SECONDS
    assert given[1] == 0


def test_an_entry_a_run_finds_wrong_reaches_the_notifier_with_the_run_and_task(
    tmp_path: Path,
    store: LocalStore,
    repo: Repo,
    clock: Callable[[], datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Drifting(Lean):
        def run_finished(self, argv: Any, tree: Path, **kwargs: Any) -> Any:
            found = super().run_finished(argv, tree, **kwargs)
            if argv[3] == "warm" and self.warms > 1:
                for made in (kwargs["out"] / "oleans").rglob("*.olean"):
                    made.write_bytes(made.read_bytes() + b"drift")
            return found

    monkeypatch.setattr(LeanCache, "sampled", lambda self: True)
    run_id = submitted(tmp_path, repo, store)
    carried(store, run_id, clock, Drifting())
    (notices,) = tmp_path.rglob("notices.jsonl")
    said = [json.loads(line) for line in notices.read_text().splitlines()]
    wrong = [item for item in said if "differs from a fresh compile" in item["reason"]]
    assert wrong
    assert {item["run_id"] for item in wrong} == {run_id}
    assert wrong[0]["task_id"]


def test_a_carry_whose_checks_are_sampled_more_than_once_runs_one_audit(
    tmp_path: Path,
    store: LocalStore,
    repo: Repo,
    clock: Callable[[], datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sampled: list[int] = []
    audited: list[int] = []
    real = LeanContainers.audit

    def audit(self: LeanContainers, prepared: Any, chain: Any, root: Path, used: Any) -> list[str]:
        before = sandbox.warms
        found = real(self, prepared, chain, root, used)
        audited.append(sandbox.warms - before)
        return found

    def sample(self: LeanCache) -> bool:
        sampled.append(1)
        return True

    monkeypatch.setattr(LeanCache, "sampled", sample)
    monkeypatch.setattr(LeanContainers, "audit", audit)
    sandbox = Lean()
    run_id = submitted(tmp_path, repo, store)
    carried(store, run_id, clock, sandbox)
    assert len(sampled) > 1
    assert len(audited) == 1
    assert audited[0] > 0
