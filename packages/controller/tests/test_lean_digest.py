"""The digest of a Lean group's inputs: what moves it, what does not, and when there is none."""

import ast
import dataclasses
import hashlib
import inspect
import json
import sys
import tempfile
import textwrap
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from lean_fake import GOOD, FakeSandbox, Script, built, make_plan
from lean_support import lean

from relay_controller import (
    check_result,
    container,
    container_start,
    container_variables,
    lean_cache,
    lean_checks,
    lean_container,
    lean_digest,
    lean_limits,
    lean_steps,
    sandbox_memory,
    sandbox_tree,
    scratch_watch,
)
from relay_controller.check_result import Executed
from relay_controller.container import DockerSandbox, SandboxError
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.dockerio import docker
from relay_controller.environments import Sandboxes
from relay_controller.feedback import failures
from relay_controller.lean_checks import run_all_checks
from relay_controller.lean_digest import Observed, input_digest
from relay_domain import lean_imports, lean_scan
from relay_domain.acceptance import LEAN_ADAPTERS, CheckAdapter, CheckDefinition, CheckOutcome
from relay_domain.lean_imports import held_landing, module_path
from relay_domain.states import AttemptState
from relay_domain.tasks import AttemptRecord, CheckRecord

IMAGE_A = "sha256:" + "a" * 64
IMAGE_B = "sha256:" + "b" * 64
DEFS = "import Mathlib\n\ndef double (n : Nat) : Nat := n + n\n"
STATEMENT = "import Lib.Defs\n\ntheorem one : double 1 = 2 := by\n  sorry\n"
PROOF = "import Lib.Defs\nimport Lib.One\n\ntheorem t : True := trivial\n"
ONE = "import Lib.Defs\n\ntheorem one : double 1 = 2 := by\n  sorry\n"
ONE_PROVED = "import Lib.Defs\n\ntheorem one : double 1 = 2 := by\n  rfl\n"
TWO = "import Lib.Defs\n\ntheorem two : double 2 = 4 := by\n  sorry\n"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class Case:
    """One task's proof, its project files and its checks, each field an input of the group."""

    proof: str = PROOF
    proof_file: str = "Proofs/A.lean"
    defs: str = DEFS
    defs_path: str = "Lib/Defs.lean"
    one: str = ONE_PROVED
    statement: str = STATEMENT
    trusted_one: str = ONE
    other_modules: Mapping[str, str] = field(default_factory=lambda: {"Lib/Two.lean": TWO})
    trust_image: str | None = IMAGE_A
    build_image: str | None = IMAGE_A
    verify_image: str | None = IMAGE_A
    memory: str = "10g"
    build_seconds: int = 600
    verify_seconds: int = 900
    axioms: tuple[str, ...] = ("propext",)
    version: int = 1
    modules: tuple[str, str] = ("Lib.Defs", "Lib.One")
    environment: str = "lean@4.36.0"
    challenge_seconds: int = 700
    axioms_seconds: int = 800
    extra_upstream: tuple[tuple[str, str, str], ...] = ()


def definitions(case: Case, name: str = "a") -> list[CheckDefinition]:
    paths = {"Lib.Defs": case.defs_path, "Lib.One": "Lib/One.lean"}
    pins = {"Lib.Defs": (case.defs, None), "Lib.One": (case.trusted_one, "one")}
    upstream: list[dict[str, Any]] = [
        {"module": m, "path": paths[m], "sha256": sha(pins[m][0])}
        | ({"owner": pins[m][1]} if pins[m][1] else {})
        for m in case.modules
    ]
    for module, path, trusted in case.extra_upstream:
        upstream.append({"module": module, "path": path, "sha256": sha(trusted), "owner": "a"})
    base = {"proof_file": case.proof_file, "environment": case.environment}
    return [
        lean("lean_build", case.build_seconds, id=f"{name}-build", **base),
        lean(
            "lean_challenge",
            case.challenge_seconds,
            id=f"{name}-challenge",
            target="t/A.lean",
            target_sha256=sha(case.statement),
            upstream=upstream,
            version=case.version,
            **base,
        ),
        lean(
            "lean_axioms",
            case.axioms_seconds,
            id=f"{name}-axioms",
            allowed_axioms=list(case.axioms),
            **base,
        ),
        lean("lean_recheck", case.verify_seconds, id=f"{name}-recheck", **base),
    ]


def write(root: Path, files: Mapping[str, str]) -> None:
    for relative, text in files.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(text)


def tree_of(parent: Path, case: Case) -> Path:
    root = Path(tempfile.mkdtemp(dir=parent))
    write(
        root,
        {
            case.proof_file: case.proof,
            case.defs_path: case.defs,
            "Lib/One.lean": case.one,
            **case.other_modules,
        },
    )
    return root


def held_of(parent: Path, case: Case, name: str = "a") -> dict[str, dict[str, Path]]:
    root = Path(tempfile.mkdtemp(dir=parent))
    write(root, {"target": case.statement, "defs": case.defs, "one": case.trusted_one})
    landing = {
        "t/A.lean": root / "target",
        held_landing("Lib.Defs"): root / "defs",
        held_landing("Lib.One"): root / "one",
    }
    for index, (module, _, trusted) in enumerate(case.extra_upstream):
        write(root, {f"extra-{index}": trusted})
        landing[held_landing(module)] = root / f"extra-{index}"
    return {f"{name}-challenge": landing}


def sandbox_of(case: Case) -> FakeSandbox:
    verify = Script(writes={"verdict.txt": GOOD.encode()}, image=case.verify_image)
    trust = Script(writes={"targets.json": b'[["t"]]'}, image=case.trust_image)
    sandbox = FakeSandbox(built(image=case.build_image), verify, trust)
    sandbox.memory = case.memory
    return sandbox


def runner_of(sandbox: Any, environment: str = "lean@4.36.0") -> ContainerRunner:
    boxes = Sandboxes()
    boxes._built[environment] = sandbox
    return ContainerRunner(boxes)


def run(parent: Path, case: Case, sandbox: Any = None) -> dict[str, CheckRecord]:
    sandbox = sandbox or sandbox_of(case)
    records = run_all_checks(
        definitions(case),
        tree_of(parent, case),
        "c" * 40,
        Path(tempfile.mkdtemp(dir=parent)),
        "evidence",
        runner_of(sandbox, case.environment),
        held_of(parent, case),
    )
    return {record.check_id: record for record in records}


def digest(parent: Path, case: Case) -> str | None:
    return run(parent, case)["a-challenge"].input_digest


BASE = Case()

EACH_INPUT = {
    "the proof's bytes": Case(proof=PROOF + "-- changed\n"),
    "the proof's path": Case(proof_file="Proofs/B.lean"),
    "a candidate upstream file's bytes": Case(one=ONE_PROVED + "-- changed\n"),
    "a candidate upstream file's path": Case(
        defs_path="vendor/Lib/Defs.lean",
    ),
    "a pinned upstream file's bytes, on both sides": Case(defs=DEFS + "-- changed\n"),
    "the trusted statement": Case(statement=STATEMENT + "-- changed\n"),
    "a trusted upstream file": Case(trusted_one=ONE + "-- changed\n"),
    "the upstream module order": Case(modules=("Lib.One", "Lib.Defs")),
    "the trust image": Case(trust_image=IMAGE_B),
    "the build image": Case(build_image=IMAGE_B),
    "the verify image": Case(verify_image=IMAGE_B),
    "the memory limit": Case(memory="4g"),
    "the build timeout": Case(build_seconds=601),
    "the verify timeout": Case(verify_seconds=901),
    "the allowed axioms": Case(axioms=("propext", "Quot.sound")),
    "a check's version": Case(version=2),
    "the environment": Case(environment="lean@9.9.9"),
    "the challenge's timeout": Case(challenge_seconds=701),
    "the axioms check's timeout": Case(axioms_seconds=801),
}


def test_the_digest_is_stable_for_unchanged_inputs(tmp_path: Path) -> None:
    first = digest(tmp_path, BASE)
    assert first is not None
    assert len(first) == 64
    assert digest(tmp_path, BASE) == first


@pytest.mark.parametrize("changed", EACH_INPUT.values(), ids=EACH_INPUT.keys())
def test_each_input_changed_alone_changes_the_digest(tmp_path: Path, changed: Case) -> None:
    before = digest(tmp_path, BASE)
    after = digest(tmp_path, changed)
    assert before is not None
    assert after is not None
    assert after != before


def test_every_check_of_the_group_carries_the_same_digest(tmp_path: Path) -> None:
    records = run(tmp_path, BASE)
    assert len({record.input_digest for record in records.values()}) == 1
    assert next(iter(records.values())).input_digest is not None


def test_swapped_file_contents_change_the_digest(tmp_path: Path) -> None:
    swapped = Case(proof=ONE_PROVED, one=PROOF)
    assert digest(tmp_path, swapped) != digest(tmp_path, BASE)


def test_files_unrelated_to_the_proof_do_not_change_the_digest(tmp_path: Path) -> None:
    other = Case(other_modules={"Lib/Two.lean": TWO + "-- changed\n", "Lib/Three.lean": TWO})
    assert digest(tmp_path, other) == digest(tmp_path, BASE)


def test_a_combined_tree_of_several_tasks_gives_a_task_its_own_digest(tmp_path: Path) -> None:
    alone = digest(tmp_path, BASE)
    sibling = Case(
        proof="import Lib.Defs\n\ntheorem u : True := trivial\n",
        proof_file="Proofs/B.lean",
        other_modules={"Lib/Two.lean": TWO + "-- proved\n"},
    )
    both = definitions(BASE) + definitions(sibling, "b")
    owners = {item.id: item.id.split("-")[0] for item in both}
    tree = tree_of(tmp_path, BASE)
    write(tree, {"Proofs/B.lean": sibling.proof, "Lib/Two.lean": TWO + "-- proved\n"})
    held = held_of(tmp_path, BASE) | held_of(tmp_path, sibling, "b")
    records = run_all_checks(
        both,
        tree,
        "c" * 40,
        tmp_path / "combined",
        "evidence",
        runner_of(sandbox_of(BASE)),
        held,
        owners=owners,
    )
    found = {record.check_id: record.input_digest for record in records}
    assert found["a-challenge"] == alone
    assert found["b-challenge"] is not None
    assert found["b-challenge"] != alone


def combined(parent: Path, first: Case, second: Case) -> dict[str, str | None]:
    """The digests of two tasks checked together in one tree, `second` importing `first`'s proof."""
    both = definitions(first) + definitions(second, "b")
    owners = {item.id: item.id.split("-")[0] for item in both}
    tree = tree_of(parent, first)
    write(tree, {second.proof_file: second.proof})
    records = run_all_checks(
        both,
        tree,
        "c" * 40,
        Path(tempfile.mkdtemp(dir=parent)),
        "evidence",
        runner_of(sandbox_of(first)),
        held_of(parent, first) | held_of(parent, second, "b"),
        owners=owners,
    )
    return {record.check_id: record.input_digest for record in records}


def test_a_task_whose_proof_file_is_another_tasks_upstream_file(tmp_path: Path) -> None:
    importing = Case(
        proof="import Proofs.A\n\ntheorem u : True := trivial\n",
        proof_file="Proofs/B.lean",
        extra_upstream=(("Proofs.A", "Proofs/A.lean", STATEMENT),),
    )
    alone = digest(tmp_path, BASE)
    found = combined(tmp_path, BASE, importing)
    assert found["a-challenge"] == alone
    assert found["b-challenge"] is not None
    changed = combined(tmp_path, dataclasses.replace(BASE, proof=PROOF + "-- changed\n"), importing)
    assert changed["a-challenge"] != alone
    assert changed["b-challenge"] not in (None, found["b-challenge"])


def test_an_upstream_module_that_differs_in_the_combined_tree_changes_the_digest(
    tmp_path: Path,
) -> None:
    alone = digest(tmp_path, BASE)
    combined = digest(tmp_path, Case(one=ONE_PROVED.replace("rfl", "simp")))
    assert combined is not None
    assert combined != alone


def test_the_digest_uses_the_bytes_each_container_read_when_it_ran(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mounted: list[dict[str, bytes]] = []
    originals: list[Observed] = []

    class Reading(FakeSandbox):
        def run_finished(self, argv: Any, tree: Any, **kwargs: Any) -> Finished:
            mounted.append({n: p.read_bytes() for n, p in kwargs["files"].items() if p.is_file()})
            return super().run_finished(argv, tree, **kwargs)

    real = lean_container.LeanContainers._digest

    def spy(self: Any, observed: Observed, *rest: Any) -> Any:
        originals.append(observed)
        return real(self, observed, *rest)

    monkeypatch.setattr(lean_container.LeanContainers, "_digest", spy)
    verify = Script(writes={"verdict.txt": GOOD.encode()}, image=IMAGE_A)
    sandbox = Reading(built(image=IMAGE_A), verify)
    tree = tree_of(tmp_path, BASE)
    held = held_of(tmp_path, BASE)
    run_all_checks(
        definitions(BASE),
        tree,
        "c" * 40,
        tmp_path / "run",
        "evidence",
        runner_of(sandbox),
        held,
    )
    sources = {
        "Proof.lean": tree / "Proofs/A.lean",
        "Trusted.lean": held["a-challenge"]["t/A.lean"],
        "trusted-0.lean": held["a-challenge"][held_landing("Lib.Defs")],
        "trusted-1.lean": held["a-challenge"][held_landing("Lib.One")],
    }
    (observed,) = originals
    assert len(mounted) == 3
    checked = 0
    for call, seen in zip(sandbox.calls, mounted, strict=True):
        for name, staged in observed.files.items():
            if name in seen:
                assert staged.sha256 == hashlib.sha256(seen[name]).hexdigest()
                checked += 1
        for name, original in sources.items():
            if name in call["files"]:
                assert call["files"][name] != original
                assert seen[name] == original.read_bytes()
    assert checked == 8


@pytest.mark.parametrize(
    "case",
    [Case(trust_image=None), Case(build_image=None), Case(verify_image=None)],
    ids=["no trust image id", "no build image id", "no verify image id"],
)
def test_an_unknown_image_leaves_no_digest_and_the_same_outcomes(
    tmp_path: Path, case: Case
) -> None:
    records = run(tmp_path, case)
    known = run(tmp_path, BASE)
    assert {r.input_digest for r in records.values()} == {None}
    assert {k: v.outcome for k, v in records.items()} == {k: v.outcome for k, v in known.items()}


def test_a_sandbox_that_cannot_say_its_settings_leaves_no_digest(tmp_path: Path) -> None:
    class Silent(FakeSandbox):
        def settings(self) -> dict[str, object]:
            raise RuntimeError("no settings")

    case = BASE
    verify = Script(writes={"verdict.txt": GOOD.encode()}, image=IMAGE_A)
    records = run(tmp_path, case, Silent(built(image=IMAGE_A), verify))
    assert {r.input_digest for r in records.values()} == {None}
    assert all(r.outcome is CheckOutcome.PASSED for r in records.values())


def test_a_build_that_never_reaches_the_verify_step_has_no_digest(tmp_path: Path) -> None:
    sandbox = FakeSandbox(Script(status=20, image=IMAGE_A))
    records = run(tmp_path, BASE, sandbox)
    assert records["a-build"].outcome is CheckOutcome.FAILED
    assert {r.input_digest for r in records.values()} == {None}


ALL_FOUR = [
    lean("lean_build", 100),
    lean("lean_challenge", 200),
    lean("lean_axioms", 300, allowed_axioms=["propext"]),
    lean("lean_recheck", 400),
]


def run_containers(tmp_path: Path, boxes: type, sandbox: Any = None) -> dict[str, Any]:
    root = Path(tempfile.mkdtemp(dir=tmp_path))
    tree = root / "tree"
    write(tree, {"Proofs/A.lean": PROOF})
    trusted = root / "trusted.lean"
    trusted.write_text(STATEMENT)
    logs = {item.id: root / f"{item.id}.log" for item in ALL_FOUR}
    sandbox = sandbox or FakeSandbox(
        built(image=IMAGE_A), Script(writes={"verdict.txt": GOOD.encode()}, image=IMAGE_A)
    )
    plan = make_plan()
    return boxes(sandbox).run(plan, ALL_FOUR, tree, trusted, logs)  # type: ignore[no-any-return]


def test_a_container_given_a_file_nobody_staged_leaves_no_digest(tmp_path: Path) -> None:
    class Stray(lean_container.LeanContainers):
        def _step(self, argv: Any, root: Path, name: str, files: Any, *rest: Any) -> Any:
            stray = root / "stray.lean"
            stray.write_text("theorem x : True := trivial\n")
            return super()._step(argv, root, name, {**files, "stray.lean": stray}, *rest)

    plain = run_containers(tmp_path, lean_container.LeanContainers)
    assert {done.digest for done in plain.values()} != {None}
    assert len({done.digest for done in plain.values()}) == 1
    strayed = run_containers(tmp_path, Stray)
    assert {done.digest for done in strayed.values()} == {None}
    assert {k: v.outcome for k, v in strayed.items()} == {k: v.outcome for k, v in plain.items()}


@pytest.mark.parametrize("name", ["Proof.lean", "Trusted.lean"])
def test_a_staged_name_mounted_from_another_path_leaves_no_digest(
    tmp_path: Path, name: str
) -> None:
    class Elsewhere(lean_container.LeanContainers):
        def _step(self, argv: Any, root: Path, step: str, files: Any, *rest: Any) -> Any:
            if name not in files:
                return super()._step(argv, root, step, files, *rest)
            other = root / f"other-{name}"
            other.write_bytes(files[name].read_bytes())
            return super()._step(argv, root, step, {**files, name: other}, *rest)

    found = run_containers(tmp_path, Elsewhere)
    assert {done.digest for done in found.values()} == {None}


def fully_observed(
    *,
    files: Mapping[str, tuple[tuple[str, ...], bytes]] | None = None,
    argv: tuple[str, ...] = ("driver", "build"),
    env: Mapping[str, str] | None = None,
    seconds: float = 600,
    mounts: tuple[str, ...] | None = None,
    image: str = IMAGE_A,
) -> Observed:
    """An Observed for the plan without upstream files, every field of it settable."""
    held = {
        lean_digest.PROOF: (("Proofs/A.lean",), b"proof"),
        lean_digest.TRUSTED: (("t/A.lean",), b"statement"),
    } | dict(files or {})
    observed = Observed()
    for name, (labels, data) in held.items():
        observed.stage(name, Path(name), data, *labels)
    names = mounts if mounts is not None else tuple(held)
    for step in lean_digest.STEPS:
        observed.mounted(
            step,
            (*argv[:-1], step),
            env or {"LANG": "C.UTF-8"},
            seconds,
            {name: Path(name) for name in names},
        )
        observed.ran(step, image)
    return observed


def digest_observed(observed: Observed, **settings: object) -> str | None:
    plan = make_plan()
    return input_digest(observed, plan, [plan.challenge], settings)


OBSERVED_CHANGES: dict[str, Any] = {
    "a file's bytes": {"files": {lean_digest.PROOF: (("Proofs/A.lean",), b"other")}},
    "a file's label": {"files": {lean_digest.PROOF: (("Proofs/B.lean",), b"proof")}},
    "a label shifted across two": {"files": {lean_digest.PROOF: (("Proofs", "/A.lean"), b"proof")}},
    "a container's command": {"argv": ("driver2", "build")},
    "a container's environment": {"env": {"LANG": "C"}},
    "a container's time limit": {"seconds": 601},
    "a container's mounts": {"mounts": (lean_digest.PROOF,)},
    "a container's image": {"image": IMAGE_B},
}


@pytest.mark.parametrize("changes", OBSERVED_CHANGES.values(), ids=OBSERVED_CHANGES.keys())
def test_every_field_of_what_was_observed_is_in_the_digest(changes: dict[str, Any]) -> None:
    base = digest_observed(fully_observed())
    assert base is not None
    assert digest_observed(fully_observed(**changes)) != base


def test_the_settings_are_in_the_digest() -> None:
    base = digest_observed(fully_observed(), sandbox={"memory": "1g"})
    assert digest_observed(fully_observed(), sandbox={"memory": "2g"}) != base
    assert digest_observed(fully_observed(), sandbox={"memory": "1g"}, limits={}) != base


def test_bytes_moved_between_files_change_the_digest() -> None:
    def moved(proof: bytes, trusted: bytes) -> str | None:
        return digest_observed(
            fully_observed(
                files={
                    lean_digest.PROOF: (("p",), proof),
                    lean_digest.TRUSTED: (("t",), trusted),
                }
            )
        )

    base = moved(b"xy", b"z")
    assert base is not None
    assert moved(b"x", b"yz") != base
    assert moved(b"z", b"xy") != base


def test_the_digest_is_none_unless_every_expected_file_was_staged() -> None:
    observed = Observed()
    observed.stage(lean_digest.PROOF, Path("p"), b"x", "p")
    for step in lean_digest.STEPS:
        observed.mounted(step, [step], {}, 1, {})
        observed.ran(step, IMAGE_A)
    assert digest_observed(observed) is None


class Imaged(FakeSandbox):
    def image_id(self) -> str | None:
        return IMAGE_A


def run_deciding(tmp_path: Path, decide: Any) -> tuple[Imaged, dict[str, Any]]:
    sandbox = Imaged(
        built(image=IMAGE_A), Script(writes={"verdict.txt": GOOD.encode()}, image=IMAGE_A)
    )
    root = Path(tempfile.mkdtemp(dir=tmp_path))
    tree = root / "tree"
    write(tree, {"Proofs/A.lean": PROOF})
    trusted = root / "trusted.lean"
    trusted.write_text(STATEMENT)
    logs = {item.id: root / f"{item.id}.log" for item in ALL_FOUR}
    found = lean_container.LeanContainers(sandbox).run(  # type: ignore[arg-type]
        make_plan(), ALL_FOUR, tree, trusted, logs, decide
    )
    return sandbox, found


def test_the_digest_asked_for_before_the_run_is_the_one_the_run_records(tmp_path: Path) -> None:
    asked: list[str | None] = []

    def decide(digest: str | None) -> None:
        asked.append(digest)

    sandbox, found = run_deciding(tmp_path, decide)
    assert len(sandbox.calls) == 3
    (before,) = asked
    assert before is not None
    assert {done.digest for done in found.values()} == {before}


def test_the_run_after_a_refusal_mounts_the_copies_staged_for_the_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged = []
    for name in ("_stage_trusted", "_stage_candidate"):
        real = getattr(lean_container, name)

        def counted(*args: Any, real: Any = real, name: str = name) -> Any:
            staged.append(name)
            return real(*args)

        monkeypatch.setattr(lean_container, name, counted)
    run_deciding(tmp_path, lambda digest: None)
    assert staged == ["_stage_trusted", "_stage_candidate"]


def test_results_that_stand_start_no_container_and_write_no_log(tmp_path: Path) -> None:
    standing = {item.id: Executed(CheckOutcome.PASSED, 0, "kept") for item in ALL_FOUR}
    sandbox, found = run_deciding(tmp_path, lambda digest: standing)
    assert sandbox.calls == []
    assert found == standing


def test_a_decision_that_fails_runs_the_containers(tmp_path: Path) -> None:
    def broken(digest: str | None) -> None:
        raise RuntimeError("no")

    sandbox, found = run_deciding(tmp_path, broken)
    assert len(sandbox.calls) == 3
    assert {done.outcome for done in found.values()} == {CheckOutcome.PASSED}


def test_records_stored_without_a_digest_still_load() -> None:
    old = (
        '{"check_id":"a-build","version":1,"adapter":"lean_build","outcome":"passed",'
        '"commit":"' + "c" * 40 + '"}'
    )
    assert CheckRecord.model_validate_json(old).input_digest is None


def test_the_digest_never_reaches_the_feedback_a_worker_reads(tmp_path: Path) -> None:
    record = run(tmp_path, BASE)["a-challenge"]
    failing = record.model_copy(update={"outcome": CheckOutcome.FAILED, "detail": "statement"})
    attempt = AttemptRecord(
        schema_version="1.0",
        run_id="run-0001",
        task_id="a",
        attempt_id="a-1",
        number=1,
        input_revision="a" * 64,
        state=AttemptState.CLAIMED,
        version=0,
        holder="w",
        fencing_token=1,
        base_commit="1" * 40,
        checks=(failing,),
        updated_at=datetime(2026, 11, 25, 12, 0, tzinfo=UTC),
    )
    assert failing.input_digest is not None
    shown = failures(attempt, for_worker=True)
    assert failing.input_digest not in repr(shown)


def test_a_finished_container_reports_the_image_it_was_created_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake(*args: str, **kwargs: Any) -> str:
        return f"{IMAGE_A}\n" if "{{.Image}}" in args else "exited 0 false "

    monkeypatch.setattr(container_start, "docker", fake)
    assert container_start._finished("name") == Finished(0, False, IMAGE_A)


@pytest.mark.parametrize("answer", ["", "relay-lean:latest", "sha256:abc"])
def test_an_image_that_is_not_a_content_id_is_not_reported(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    monkeypatch.setattr(container_start, "docker", lambda *args, **kwargs: answer)
    assert container_start._image("name") is None


def test_a_container_whose_image_lookup_fails_still_reports_how_it_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*args: str, **kwargs: Any) -> str:
        if "{{.Image}}" in args:
            raise SandboxError("docker inspect failed")
        return "exited 0 false "

    monkeypatch.setattr(container_start, "docker", broken)
    assert container_start._finished("name") == Finished(0, False, None)


SANDBOX_SETTINGS: dict[str, Any] = {
    "memory": {"memory": "1g"},
    "tmp_size": {"tmp_size": "1m"},
    "home_size": {"home_size": "1m"},
    "pids_limit": {"pids_limit": 1},
    "max_bytes": {"max_bytes": 1},
    "max_entries": {"max_entries": 1},
    "max_log_bytes": {"max_log_bytes": 1},
    "variables": {"variables": {"A": "1"}},
    "setup": {"setup": ("true",)},
    "setup_seconds": {"setup_seconds": 1},
    "discard": {"discard": ("x",)},
}


class Standing(DockerSandbox):
    """A real sandbox object whose containers are the scripted ones."""

    def __init__(self, **options: Any) -> None:
        super().__init__("img", **options)
        verify = Script(writes={"verdict.txt": GOOD.encode()}, image=IMAGE_A)
        self.scripted = FakeSandbox(built(image=IMAGE_A), verify)

    def run_finished(self, *args: Any, **kwargs: Any) -> Finished:
        return self.scripted.run_finished(*args, **kwargs)


def standing_digest(tmp_path: Path, **options: Any) -> str | None:
    found = run_containers(tmp_path, lean_container.LeanContainers, Standing(**options))
    digest: str | None = next(iter(found.values())).digest
    return digest


@pytest.fixture(autouse=True)
def roomy_machine(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A machine that gives every container its environment's own figure, so the digest holds
    what the settings say and not what this machine can spare."""
    meminfo = tmp_path_factory.mktemp("machine") / "meminfo"
    meminfo.write_text("MemTotal: 134217728 kB\n", encoding="ascii")
    monkeypatch.setattr(sandbox_memory, "MEMINFO", meminfo)


@pytest.mark.parametrize("options", SANDBOX_SETTINGS.values(), ids=SANDBOX_SETTINGS.keys())
def test_every_setting_of_the_sandbox_changes_the_digest(
    tmp_path: Path, options: dict[str, Any]
) -> None:
    base = standing_digest(tmp_path)
    assert base is not None
    assert standing_digest(tmp_path, **options) != base


def test_a_lean_group_checked_at_five_gigabytes_has_another_digest_than_at_ten(
    tmp_path: Path,
) -> None:
    five = standing_digest(tmp_path, memory="5g")
    ten = standing_digest(tmp_path, memory="10g")
    assert five is not None
    assert five != ten


@pytest.mark.parametrize("key", sorted(lean_container.LIMITS))
def test_every_size_limit_changes_the_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    base = standing_digest(tmp_path)
    monkeypatch.setitem(lean_container.LIMITS, key, lean_container.LIMITS[key] + 1)
    assert standing_digest(tmp_path) != base


def test_the_container_environment_and_command_change_the_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = standing_digest(tmp_path)
    monkeypatch.setitem(lean_container.ENVIRONMENT, "LANG", "C")
    changed_environment = standing_digest(tmp_path)
    monkeypatch.undo()
    monkeypatch.setattr(lean_container, "DRIVER", [*lean_container.DRIVER[:-1], "/other.py"])
    changed_command = standing_digest(tmp_path)
    assert None not in (base, changed_environment, changed_command)
    assert len({base, changed_environment, changed_command}) == 3


def _normal(source: str) -> str:
    """The structure of `source` with no docstrings, comments, formatting or line numbers,
    walked by hand so the text does not depend on how a Python version prints its tree."""
    tree = ast.parse(textwrap.dedent(source))
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(body, list) and body and isinstance(node, DOCUMENTED):
            first = body[0]
            text = isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
            if text and isinstance(first.value.value, str):
                body[:] = body[1:] or [ast.Pass()]

    def walk(node: object) -> object:
        if isinstance(node, ast.AST):
            fields = {
                name: walk(value)
                for name, value in ast.iter_fields(node)
                if value is not None and value != []
            }
            return [type(node).__name__, fields]
        if isinstance(node, list):
            return [walk(item) for item in node]
        return repr(node)

    return json.dumps(walk(tree), sort_keys=True)


DOCUMENTED = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
PINNED_MODULES = (
    lean_steps,
    lean_cache,
    lean_container,
    lean_digest,
    lean_limits,
    lean_scan,
    lean_checks,
    check_result,
    container,
    container_start,
    container_variables,
    sandbox_tree,
    scratch_watch,
)
PINNED_FUNCTIONS = (docker, module_path, held_landing)
SOURCES_PINNED = {
    1: "97f934674ad61d0ce49306b84d11214cb78aee535739d8609984ffc14e2d0c79",
    2: "300417e77edb189832cbbbc756ffdcfe40d9a29bbbb48e6301c1fc6059d8f4c3",
    3: "0e2c3218e35590dc92944b5a6b2c9adb11edf075b7ee7c5d714fd36ceb380a3e",
    4: "253145817dabfd8bf409cf0e07a0188915af827421f7ac27f120e165218b9636",
    5: "748cdae1d7d96d0a757c07a1649b47b4c14866143e7c4c553e0fc31418c639be",
    6: "8757acef54456a9ec99fceb2988beac05de2ba88566eb9df66cab19c0e53db43",
    7: "5441b9af8bf8e352a1b04eac3198f58431b18ef8718cc342e1760a376786e3fa",
    8: "0b1f34e062d705f38982ae8ce836ea882f1f4f5f4c089128e81ff068b1bf7c44",
    9: "fe5deceae28c4481ff237d0aa031289e5d29927f048630757b4da57ac7cad2fd",
    10: "e2dde5163cbf706683283bd0383d664281d7be1bb5ce3090cd621abe5ff95c5c",
    11: "f650bf0ac58d3fec43fee4521016b1d1c8ee2cfab005797b48e19d2a74d2d88f",
}


def _sources() -> str:
    parts = [_normal(inspect.getsource(module)) for module in PINNED_MODULES]
    parts += [_normal(inspect.getsource(function)) for function in PINNED_FUNCTIONS]
    parts += [
        repr(sorted(LEAN_ADAPTERS, key=str)),
        repr(
            [
                (n, getattr(lean_imports, n))
                for n in sorted(vars(lean_imports))
                if n.startswith("MAX_")
            ]
        ),
        repr([(member.name, member.value) for member in CheckAdapter]),
    ]
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


@pytest.mark.skipif(sys.version_info[:2] != (3, 12), reason="the pinned hash is of the 3.12 tree")
def test_a_change_to_what_decides_a_verdict_comes_with_a_new_digest_format() -> None:
    found = _sources()
    assert SOURCES_PINNED.get(lean_digest.FORMAT) == found, (
        "Code that decides a Lean verdict, or the digest itself, has changed. A digest recorded "
        "before this change may no longer stand for the same verification, and a later run that "
        "reuses a passed result on a matching digest would accept a proof nobody checked. "
        "Read the diff for what it does to a verdict. If it can change one, raise "
        "lean_digest.FORMAT by one and add this hash under the new number in SOURCES_PINNED: "
        f"{found}. Only a change that cannot touch a verdict may keep the number, and then the "
        "existing hash is replaced; say why in the commit."
    )


@pytest.mark.parametrize(
    ("step", "name"),
    [("trust", "Targets.json"), ("trust", "trusted-oleans"), ("build", "trusted-oleans")],
)
def test_a_file_a_step_was_given_that_is_derived_only_for_a_later_step_is_unaccounted(
    step: str, name: str
) -> None:
    observed = Observed()
    observed.mounted(step, [step], {}, 1, {name: Path(name)}, derived=lean_container.DERIVED[step])
    assert observed.unaccounted


@pytest.mark.parametrize(
    ("step", "name"),
    [("build", "Targets.json"), ("verify", "trusted-oleans"), ("verify", "proof.export")],
)
def test_a_file_derived_for_the_step_that_mounts_it_is_accounted(step: str, name: str) -> None:
    observed = Observed()
    observed.mounted(step, [step], {}, 1, {name: Path(name)}, derived=lean_container.DERIVED[step])
    assert not observed.unaccounted
