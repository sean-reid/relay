"""What the controller hands the Lean containers for a proof that imports project files."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from lean_fake import FakeSandbox, built, make_plan, make_tree, make_trusted
from lean_support import lean

from relay_controller.check_result import Executed
from relay_controller.lean_checks import run_lean_checks, trusted_upstream
from relay_controller.lean_container import LeanContainers
from relay_controller.lean_steps import Ended, Plan, shared_steps
from relay_controller.prove import _import_problems, _upstream_problems
from relay_domain.acceptance import CheckDefinition, CheckOutcome

DEFS = "import Mathlib\n\ndef double (n : Nat) : Nat := n + n\n"
ONE = "import Lib.Defs\n\ntheorem one : double 1 = 2 := by\n  sorry\n"
ONE_PROVED = "import Lib.Defs\n\ntheorem one : double 1 = 2 := by\n  rfl\n"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


UPSTREAM = [
    {"module": "Lib.Defs", "path": "Lib/Defs.lean", "sha256": sha(DEFS)},
    {"module": "Lib.One", "path": "Lib/One.lean", "sha256": sha(ONE), "owner": "one"},
]


def plan_with(upstream: list[dict[str, str]] | None = None) -> Plan:
    found = shared_steps(
        [
            lean("lean_build", 600),
            lean("lean_challenge", 700, upstream=UPSTREAM if upstream is None else upstream),
            lean("lean_axioms", 800, allowed_axioms=["propext"]),
            lean("lean_recheck", 900),
        ]
    )
    assert found is not None
    return found


@pytest.fixture
def trusted_copies(tmp_path: Path) -> tuple[Path, ...]:
    held = tmp_path / "held"
    held.mkdir()
    (held / "defs.lean").write_text(DEFS)
    (held / "one.lean").write_text(ONE)
    return held / "defs.lean", held / "one.lean"


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = make_tree(tmp_path)
    (root / "Lib").mkdir()
    (root / "Lib/Defs.lean").write_text(DEFS)
    (root / "Lib/One.lean").write_text(ONE_PROVED)
    return root


def build(
    tmp_path: Path, plan: Plan, tree: Path, copies: Sequence[Path], sandbox: FakeSandbox
) -> Any:
    root = tmp_path / "scratch"
    root.mkdir(exist_ok=True)
    full = replace(plan, trusted_upstream=tuple(copies))
    return LeanContainers(sandbox).build(  # type: ignore[arg-type]
        full, tree, make_trusted(tmp_path), root, root / "build.log"
    )


def test_the_trust_container_gets_the_trusted_files_and_the_build_the_candidates(
    tmp_path: Path, tree: Path, trusted_copies: tuple[Path, ...]
) -> None:
    sandbox = FakeSandbox(built())
    export, step = build(tmp_path, plan_with(), tree, trusted_copies, sandbox)
    assert export is not None
    assert step.ended is Ended.PASSED
    trust, call = sandbox.calls
    assert sorted(trust["files"]) == [
        "Trusted.lean",
        "Upstream.json",
        "trusted-0.lean",
        "trusted-1.lean",
    ]
    assert trust["files"]["trusted-0.lean"] == trusted_copies[0]
    assert trust["files"]["trusted-1.lean"] == trusted_copies[1]
    files = call["files"]
    assert sorted(files) == [
        "Proof.lean",
        "Targets.json",
        "Upstream.json",
        "cand-0.lean",
        "cand-1.lean",
    ]
    assert json.loads(files["Upstream.json"].read_text()) == ["Lib.Defs", "Lib.One"]
    assert json.loads(files["Targets.json"].read_text()) == [["t"]]
    assert files["cand-0.lean"].read_text() == DEFS
    assert files["cand-1.lean"].read_text() == ONE_PROVED


def test_the_candidate_files_are_staged_copies_not_the_trees_own(
    tmp_path: Path, tree: Path, trusted_copies: tuple[Path, ...]
) -> None:
    sandbox = FakeSandbox(built())
    build(tmp_path, plan_with(), tree, trusted_copies, sandbox)
    for name in ("cand-0.lean", "cand-1.lean"):
        assert not sandbox.calls[1]["files"][name].is_relative_to(tree)


def test_the_verify_step_gets_only_what_the_trust_step_left(
    tmp_path: Path, trusted_copies: tuple[Path, ...]
) -> None:
    export = tmp_path / "proof.export"
    export.write_bytes(b"{}\n")
    sandbox = FakeSandbox(built())
    plan = replace(plan_with(), trusted_upstream=trusted_copies)
    LeanContainers(sandbox).verify(  # type: ignore[arg-type]
        plan, export, make_trusted(tmp_path), tmp_path, tmp_path / "v.log"
    )
    files = sandbox.calls[-1]["files"]
    assert sorted(files) == ["Targets.json", "proof.export", "trusted-oleans"]
    assert sandbox.calls[0]["step"] == "trust"


def test_a_proof_without_upstream_files_is_given_exactly_what_it_was_before(
    tmp_path: Path, tree: Path
) -> None:
    sandbox = FakeSandbox(built())
    build(tmp_path, plan_with([]), tree, [], sandbox)
    trust, call = sandbox.calls
    assert sorted(trust["files"]) == ["Trusted.lean"]
    assert sorted(call["files"]) == ["Proof.lean", "Targets.json"]


def test_a_fixed_file_that_is_not_the_pinned_one_ends_the_build_before_any_container(
    tmp_path: Path, tree: Path, trusted_copies: tuple[Path, ...]
) -> None:
    (tree / "Lib/Defs.lean").write_text(DEFS.replace("n + n", "n + n + 0"))
    sandbox = FakeSandbox(built())
    export, step = build(tmp_path, plan_with(), tree, trusted_copies, sandbox)
    assert export is None
    assert step.ended is Ended.FAILED
    assert step.detail == "Lib/Defs.lean differs from its pinned copy, and no task may change it"
    assert sandbox.calls == []


def test_an_owned_file_is_taken_as_the_tree_has_it(
    tmp_path: Path, tree: Path, trusted_copies: tuple[Path, ...]
) -> None:
    (tree / "Lib/One.lean").write_text("import Lib.Defs\n-- anything\n")
    sandbox = FakeSandbox(built())
    build(tmp_path, plan_with(), tree, trusted_copies, sandbox)
    assert sandbox.calls[1]["files"]["cand-1.lean"].read_text().endswith("-- anything\n")


@pytest.mark.parametrize("path", ["Lib/Defs.lean", "Lib/One.lean"])
def test_a_missing_upstream_file_ends_the_build(
    tmp_path: Path, tree: Path, trusted_copies: tuple[Path, ...], path: str
) -> None:
    (tree / path).unlink()
    sandbox = FakeSandbox(built())
    _, step = build(tmp_path, plan_with(), tree, trusted_copies, sandbox)
    assert (step.ended, step.detail) == (Ended.FAILED, f"the upstream file {path} is missing")
    assert sandbox.calls == []


def test_an_upstream_file_that_is_a_link_or_sits_behind_one_is_missing(
    tmp_path: Path, tree: Path, trusted_copies: tuple[Path, ...]
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "One.lean").write_text(ONE_PROVED)
    (tree / "Lib/One.lean").unlink()
    (tree / "Lib/One.lean").symlink_to(outside / "One.lean")
    sandbox = FakeSandbox(built())
    _, step = build(tmp_path, plan_with(), tree, trusted_copies, sandbox)
    assert step.detail == "the upstream file Lib/One.lean is missing"
    (tree / "Lib/One.lean").unlink()
    (tree / "Lib/Defs.lean").unlink()
    (tree / "Lib").rmdir()
    (tree / "Lib").symlink_to(outside)
    (outside / "Defs.lean").write_text(DEFS)
    _, step = build(tmp_path, plan_with(), tree, trusted_copies, sandbox)
    assert step.detail == "the upstream file Lib/Defs.lean is missing"
    assert sandbox.calls == []


def test_an_upstream_file_over_the_size_limit_ends_the_build(
    tmp_path: Path, tree: Path, trusted_copies: tuple[Path, ...]
) -> None:
    (tree / "Lib/One.lean").write_bytes(b"-" * ((1 << 20) + 1))
    sandbox = FakeSandbox(built())
    _, step = build(tmp_path, plan_with(), tree, trusted_copies, sandbox)
    assert step.detail == "the upstream file Lib/One.lean is too large"
    assert sandbox.calls == []


def test_an_owned_upstream_file_that_raises_a_compile_limit_ends_the_build(
    tmp_path: Path, tree: Path, trusted_copies: tuple[Path, ...]
) -> None:
    (tree / "Lib/One.lean").write_text("set_option maxRecDepth 9999999 in\ndef x := 1\n")
    sandbox = FakeSandbox(built())
    _, step = build(tmp_path, plan_with(), tree, trusted_copies, sandbox)
    assert step.ended is Ended.FAILED
    assert step.detail == (
        "the upstream file Lib/One.lean sets maxRecDepth to 9999999, above the limit of 200000"
    )
    assert sandbox.calls == []


def test_upstream_files_over_the_total_limit_end_the_build(
    tmp_path: Path, tree: Path, trusted_copies: tuple[Path, ...]
) -> None:
    many = [
        {"module": f"Lib.M{n}", "path": f"Lib/M{n}.lean", "sha256": "0" * 64, "owner": "one"}
        for n in range(17)
    ]
    for item in many:
        (tree / item["path"]).write_bytes(b"-" * ((1 << 20) - 1))
    sandbox = FakeSandbox(built())
    _, step = build(tmp_path, plan_with(many), tree, trusted_copies * 9, sandbox)
    assert step.ended is Ended.FAILED
    assert step.detail.endswith("is too large")
    assert sandbox.calls == []


def test_trusted_copies_that_are_not_those_of_the_list_are_refused(
    tmp_path: Path, tree: Path, trusted_copies: tuple[Path, ...]
) -> None:
    with pytest.raises(ValueError, match="trusted copies"):
        build(tmp_path, plan_with(), tree, trusted_copies[:1], FakeSandbox(built()))


def challenge_of(plan: Plan) -> CheckDefinition:
    return plan.challenge


def test_the_trusted_copies_are_found_by_landing_and_rehashed(
    tmp_path: Path, trusted_copies: tuple[Path, ...]
) -> None:
    challenge = challenge_of(plan_with())
    held = {
        challenge.id: {
            "trusted/upstream/Lib/Defs.lean": trusted_copies[0],
            "trusted/upstream/Lib/One.lean": trusted_copies[1],
        }
    }
    assert trusted_upstream(challenge, held) == trusted_copies
    assert trusted_upstream(replace_upstream(challenge, []), held) == ()


def replace_upstream(challenge: CheckDefinition, upstream: list[dict[str, str]]) -> Any:
    return CheckDefinition.model_validate(
        challenge.model_dump(mode="json") | {"upstream": upstream}
    )


def test_a_copy_that_changed_after_it_was_pinned_is_not_used(
    tmp_path: Path, trusted_copies: tuple[Path, ...]
) -> None:
    challenge = challenge_of(plan_with())
    held = {
        challenge.id: {
            "trusted/upstream/Lib/Defs.lean": trusted_copies[0],
            "trusted/upstream/Lib/One.lean": trusted_copies[1],
        }
    }
    trusted_copies[1].write_text(ONE_PROVED)
    assert trusted_upstream(challenge, held) is None


def test_a_missing_copy_or_an_oversize_one_is_not_used(
    tmp_path: Path, trusted_copies: tuple[Path, ...]
) -> None:
    challenge = challenge_of(plan_with())
    assert trusted_upstream(challenge, {challenge.id: {}}) is None
    assert trusted_upstream(challenge, None) is None
    big = tmp_path / "big.lean"
    big.write_bytes(b"-" * ((1 << 20) + 1))
    entry = {
        "module": "Lib.Big",
        "path": "Lib/Big.lean",
        "sha256": hashlib.sha256(big.read_bytes()).hexdigest(),
    }
    large = replace_upstream(challenge, [entry])
    assert trusted_upstream(large, {challenge.id: {"trusted/upstream/Lib/Big.lean": big}}) is None


class Spy:
    isolated = True

    def __init__(self) -> None:
        self.plans: list[Plan] = []

    def lean(
        self,
        plan: Plan,
        definitions: Sequence[CheckDefinition],
        tree: Path,
        trusted: Path,
        logs: Mapping[str, Path],
        reuse: Any = None,
    ) -> dict[str, Executed]:
        self.plans.append(plan)
        for log in logs.values():
            log.write_text("")
        return {d.id: Executed(CheckOutcome.PASSED, 0, "") for d in definitions}


def definitions_for(tmp_path: Path, copies: tuple[Path, ...]) -> tuple[list[CheckDefinition], Any]:
    target = tmp_path / "target.lean"
    target.write_text("theorem t : True := by\n  sorry\n")
    challenge = lean(
        "lean_challenge",
        700,
        target="t/A.lean",
        target_sha256=sha(target.read_text()),
        upstream=UPSTREAM,
    )
    held = {
        challenge.id: {
            "t/A.lean": target,
            "trusted/upstream/Lib/Defs.lean": copies[0],
            "trusted/upstream/Lib/One.lean": copies[1],
        }
    }
    checks = [
        lean("lean_build", 600),
        challenge,
        lean("lean_axioms", 800),
        lean("lean_recheck", 900),
    ]
    return checks, held


def run(tmp_path: Path, spy: Spy, checks: list[CheckDefinition], held: Any) -> Any:
    return run_lean_checks(
        checks,
        tmp_path,
        "c" * 40,
        tmp_path / "run",
        "evidence",
        spy,
        held,
    )


def test_the_runner_is_given_the_pinned_copies_in_the_plan(
    tmp_path: Path, trusted_copies: tuple[Path, ...]
) -> None:
    checks, held = definitions_for(tmp_path, trusted_copies)
    spy = Spy()
    records = run(tmp_path, spy, checks, held)
    assert {r.outcome for r in records} == {CheckOutcome.PASSED}
    assert spy.plans[0].trusted_upstream == trusted_copies


def test_a_changed_copy_is_an_environment_error_and_nothing_runs(
    tmp_path: Path, trusted_copies: tuple[Path, ...]
) -> None:
    checks, held = definitions_for(tmp_path, trusted_copies)
    trusted_copies[0].write_text(DEFS + "\n")
    spy = Spy()
    records = run(tmp_path, spy, checks, held)
    assert spy.plans == []
    assert {r.outcome for r in records} == {CheckOutcome.ENVIRONMENT_ERROR}
    assert {r.detail for r in records} == {"the trusted file was not available"}


def test_an_import_the_upstream_list_lacks_is_a_structure_problem() -> None:
    challenge = challenge_of(plan_with())
    source = "import Mathlib.Data.Nat.Basic\nimport Lib.Defs\nimport Lib.Extra\nimport Lean\n"
    assert _import_problems("Lib/Two.lean", challenge, source) == [
        "Lib/Two.lean imports Lib.Extra, which is not in the task's upstream list"
    ]
    assert _import_problems("Lib/Two.lean", challenge, "import «Lib».Defs\n") == []
    assert _import_problems("Lib/Two.lean", challenge, "import Mathlib.Foo'\n") == []
    assert _import_problems("Lib/Two.lean", challenge, "import «Lib x».Defs\n") == [
        "Lib/Two.lean line 1: an import names a module that is not a plain name"
    ]
    assert _import_problems("Lib/Two.lean", challenge, "import Lib.Defs\nimport Lib.One\n") == []


def test_the_plan_of_a_challenge_without_a_list_is_the_old_plan() -> None:
    plan = make_plan()
    assert plan.challenge.upstream == ()
    assert plan.trusted_upstream == ()


def test_an_upstream_file_missing_from_the_pinned_commit_or_a_changed_copy_is_a_structure_problem(
    tmp_path: Path, tree: Path, trusted_copies: tuple[Path, ...]
) -> None:
    challenge = challenge_of(plan_with())
    held = {
        challenge.id: {
            "trusted/upstream/Lib/Defs.lean": trusted_copies[0],
            "trusted/upstream/Lib/One.lean": trusted_copies[1],
        }
    }
    handoff: Any = SimpleNamespace(held_out=held)
    assert _upstream_problems(challenge, tree, handoff) == []
    (tree / "Lib/One.lean").unlink()
    trusted_copies[0].write_text("changed")
    assert _upstream_problems(challenge, tree, handoff) == [
        "the upstream file Lib/One.lean is not in the pinned commit",
        "the trusted upstream files are missing or changed",
    ]


def test_an_oversize_upstream_file_is_refused_without_being_read(
    tmp_path: Path, tree: Path, trusted_copies: tuple[Path, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    big = tree / "Lib/One.lean"
    big.write_bytes(b"-" * ((1 << 20) + 1))
    real = Path.read_bytes

    def guarded(self: Path) -> bytes:
        assert self != big, "the oversize file was read"
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", guarded)
    _, step = build(tmp_path, plan_with(), tree, trusted_copies, FakeSandbox(built()))
    assert step.detail == "the upstream file Lib/One.lean is too large"
