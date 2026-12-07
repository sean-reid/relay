"""The digest of a Lean group's inputs: what moves it, what does not, and when there is none."""

import hashlib
import inspect
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from lean_fake import GOOD, FakeSandbox, Script, built, make_plan, runner_for
from lean_support import lean

from relay_controller import container_start, lean_container, lean_digest, lean_steps, sandbox_tree
from relay_controller.check_result import blamed
from relay_controller.container import DockerSandbox, SandboxError
from relay_controller.container_start import Finished
from relay_controller.feedback import failures
from relay_controller.lean_checks import run_all_checks
from relay_controller.lean_digest import Observed, input_digest
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.lean_imports import held_landing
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
    build_image: str | None = IMAGE_A
    verify_image: str | None = IMAGE_A
    memory: str = "10g"
    build_seconds: int = 600
    verify_seconds: int = 900
    axioms: tuple[str, ...] = ("propext",)
    version: int = 1
    modules: tuple[str, str] = ("Lib.Defs", "Lib.One")


def definitions(case: Case, name: str = "a") -> list[CheckDefinition]:
    paths = {"Lib.Defs": case.defs_path, "Lib.One": "Lib/One.lean"}
    pins = {"Lib.Defs": (case.defs, None), "Lib.One": (case.trusted_one, "one")}
    upstream: list[dict[str, Any]] = [
        {"module": m, "path": paths[m], "sha256": sha(pins[m][0])}
        | ({"owner": pins[m][1]} if pins[m][1] else {})
        for m in case.modules
    ]
    base = {"proof_file": case.proof_file}
    return [
        lean("lean_build", case.build_seconds, id=f"{name}-build", **base),
        lean(
            "lean_challenge",
            700,
            id=f"{name}-challenge",
            target="t/A.lean",
            target_sha256=sha(case.statement),
            upstream=upstream,
            version=case.version,
            **base,
        ),
        lean("lean_axioms", 800, id=f"{name}-axioms", allowed_axioms=list(case.axioms), **base),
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
    write(
        root,
        {"target": case.statement, "defs": case.defs, "one": case.trusted_one},
    )
    return {
        f"{name}-challenge": {
            "t/A.lean": root / "target",
            held_landing("Lib.Defs"): root / "defs",
            held_landing("Lib.One"): root / "one",
        }
    }


def sandbox_of(case: Case) -> FakeSandbox:
    verify = Script(writes={"verdict.txt": GOOD.encode()}, image=case.verify_image)
    sandbox = FakeSandbox(built(image=case.build_image), verify)
    sandbox.memory = case.memory
    return sandbox


def run(parent: Path, case: Case, sandbox: FakeSandbox | None = None) -> dict[str, CheckRecord]:
    sandbox = sandbox or sandbox_of(case)
    records = run_all_checks(
        definitions(case),
        tree_of(parent, case),
        "c" * 40,
        Path(tempfile.mkdtemp(dir=parent)),
        "evidence",
        runner_for(sandbox),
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
    "the build image": Case(build_image=IMAGE_B),
    "the verify image": Case(verify_image=IMAGE_B),
    "the memory limit": Case(memory="4g"),
    "the build timeout": Case(build_seconds=601),
    "the verify timeout": Case(verify_seconds=901),
    "the allowed axioms": Case(axioms=("propext", "Quot.sound")),
    "a check's version": Case(version=2),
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
        runner_for(sandbox_of(BASE)),
        held,
        owners=owners,
    )
    found = {record.check_id: record.input_digest for record in records}
    assert found["a-challenge"] == alone
    assert found["b-challenge"] is not None
    assert found["b-challenge"] != alone


def test_an_upstream_module_that_differs_in_the_combined_tree_changes_the_digest(
    tmp_path: Path,
) -> None:
    alone = digest(tmp_path, BASE)
    combined = digest(tmp_path, Case(one=ONE_PROVED.replace("rfl", "simp")))
    assert combined is not None
    assert combined != alone


def test_the_files_a_container_mounts_are_copies_of_the_bytes_that_were_hashed(
    tmp_path: Path,
) -> None:
    mounted: list[dict[str, bytes]] = []

    class Reading(FakeSandbox):
        def run_finished(self, argv: Any, tree: Any, **kwargs: Any) -> Finished:
            mounted.append({n: p.read_bytes() for n, p in kwargs["files"].items() if p.is_file()})
            return super().run_finished(argv, tree, **kwargs)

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
        runner_for(sandbox),
        held,
    )
    sources = {
        "Proof.lean": tree / "Proofs/A.lean",
        "Trusted.lean": held["a-challenge"]["t/A.lean"],
        "trusted-0.lean": held["a-challenge"][held_landing("Lib.Defs")],
        "trusted-1.lean": held["a-challenge"][held_landing("Lib.One")],
    }
    assert len(mounted) == 2
    for call, seen in zip(sandbox.calls, mounted, strict=True):
        for name, original in sources.items():
            if name in call["files"]:
                assert call["files"][name] != original
                assert seen[name] == original.read_bytes()


@pytest.mark.parametrize(
    "case",
    [Case(build_image=None), Case(verify_image=None)],
    ids=["no build image id", "no verify image id"],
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


def test_a_container_given_a_file_nobody_staged_leaves_no_digest(tmp_path: Path) -> None:
    class Extra(lean_container.LeanContainers):
        def _step(self, argv: Any, root: Path, name: str, files: Any, *rest: Any) -> Any:
            stray = root / "stray.lean"
            stray.write_text("theorem x : True := trivial\n")
            return super()._step(argv, root, name, {**files, "stray.lean": stray}, *rest)

    plan = make_plan()
    observed = Observed()
    sandbox = sandbox_of(BASE)
    tree = tree_of(tmp_path, BASE)
    root = Path(tempfile.mkdtemp(dir=tmp_path))
    trusted = root / "t.lean"
    trusted.write_text(STATEMENT)
    boxes = Extra(sandbox)  # type: ignore[arg-type]
    boxes.build(plan, tree, trusted, root, root / "build.log", observed)
    assert observed.unaccounted


def observed_for(plan: Any, **labels: tuple[str, bytes]) -> Observed:
    """An Observed holding the proof and trusted file, both containers run on IMAGE_A."""
    observed = Observed()
    for name, (label, data) in labels.items():
        observed.stage(name, Path(name), data, label)
    for step in lean_digest.STEPS:
        observed.mounted(step, ["driver", step], {"LANG": "C.UTF-8"}, 600, {})
        observed.ran(step, IMAGE_A)
    return observed


def test_bytes_moved_between_files_and_names_shifted_across_labels_change_the_digest() -> None:
    plan = make_plan()
    names = [lean_digest.PROOF, lean_digest.TRUSTED]

    def digest_of(proof: tuple[str, bytes], trusted: tuple[str, bytes]) -> str | None:
        observed = observed_for(plan, **{names[0]: proof, names[1]: trusted})
        return input_digest(observed, plan, [plan.challenge], {})

    base = digest_of(("p", b"xy"), ("t", b"z"))
    assert base is not None
    assert digest_of(("p", b"x"), ("t", b"yz")) != base
    assert digest_of(("p", b"z"), ("t", b"xy")) != base
    assert digest_of(("ab", b"xy"), ("c", b"z")) != digest_of(("a", b"xy"), ("bc", b"z"))


def test_the_digest_is_none_unless_every_expected_file_was_staged() -> None:
    plan = make_plan()
    observed = observed_for(plan, **{lean_digest.PROOF: ("p", b"x")})
    assert input_digest(observed, plan, [plan.challenge], {}) is None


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


def test_every_limit_of_a_sandbox_is_in_its_settings() -> None:
    base = DockerSandbox("img").settings()
    for change in (
        {"memory": "1g"},
        {"tmp_size": "1m"},
        {"home_size": "1m"},
        {"pids_limit": 1},
        {"max_bytes": 1},
        {"max_entries": 1},
        {"max_log_bytes": 1},
        {"variables": {"A": "1"}},
        {"setup": ("true",)},
        {"setup_seconds": 1},
        {"discard": ("x",)},
    ):
        assert DockerSandbox("img", **change).settings() != base, change


SOURCES_PINNED = {1: "a7f3e129fc24ab7bffb5293119ec7fc2b9d23b9e5f67ab7f50baac57bd8f641b"}


def _sources() -> str:
    parts = [
        inspect.getsource(module)
        for module in (lean_steps, lean_container, lean_digest, container_start)
    ]
    parts += [
        inspect.getsource(DockerSandbox.run_finished),
        inspect.getsource(DockerSandbox._launch),
        inspect.getsource(DockerSandbox._create),
        inspect.getsource(DockerSandbox.settings),
        inspect.getsource(sandbox_tree.check_output),
        inspect.getsource(blamed),
    ]
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def test_a_change_to_what_decides_a_verdict_comes_with_a_new_digest_format() -> None:
    assert SOURCES_PINNED.get(lean_digest.FORMAT) == _sources(), (
        "the controller code that decides a Lean verdict changed: bump lean_digest.FORMAT and "
        f"pin {_sources()} under the new number in SOURCES_PINNED"
    )
