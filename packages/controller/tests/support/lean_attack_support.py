"""What the forged-export tests share: the image, the attack_plan, builds and the judge step."""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from lean_forge import Forge, read_records, write_records
from lean_support import PROOF_FILE, fixture_checks

from relay_controller.container import DockerSandbox
from relay_controller.environments import Sandboxes
from relay_controller.lean_container import LeanContainers
from relay_controller.lean_steps import Plan, Step, shared_steps

ALLOWED = ("propext", "Classical.choice", "Quot.sound")
EQ = "theorem two_eq : (2 : Nat) = 2 := by\n  sorry\n"
EQ_PROOF = "theorem two_eq : (2 : Nat) = 2 := rfl\n"
DECIDED = "theorem two_eq : (2 : Nat) = 2 := by\n  decide\n"
HELPED = (
    "theorem helper : (1 : Nat) = 1 := rfl\n\n"
    "theorem two_eq : (2 : Nat) = 2 := by\n  have _ := helper\n  rfl\n"
)
QUOT = "theorem quot_refl (r : Nat → Nat → Prop) (a : Nat) : Quot.mk r a = Quot.mk r a := by\n  sorry\n"
QUOT_PROOF = (
    "theorem quot_refl (r : Nat → Nat → Prop) (a : Nat) : Quot.mk r a = Quot.mk r a := rfl\n"
)
BIG = "def Q : Prop := 1 = 2\n\ntheorem q : Q := by\n  sorry\n"
BIG_FORGED = "def Q : Prop := 1 = 1\n\ntheorem q : Q := rfl\n"
OK = {
    "export": "ok",
    "kind": "ok",
    "statement": "ok",
    "declarations": "ok",
    "axioms": "ok",
    "kernel": "ok",
}
Verdict = dict[str, str]


@pytest.fixture(scope="module")
def attack_sandbox(lean_sandboxes: Sandboxes) -> DockerSandbox:
    return lean_sandboxes.get("lean@4.36.0")


@pytest.fixture(scope="module")
def attack_plan() -> Plan:
    found = shared_steps(fixture_checks(theorem=None))
    assert found is not None
    return replace(found, allowed_axioms=ALLOWED, build_seconds=300, verify_seconds=300)


@pytest.fixture(scope="module")
def exports(
    attack_sandbox: DockerSandbox, attack_plan: Plan, tmp_path_factory: pytest.TempPathFactory
) -> Callable[[str, str], Path]:
    """The export the exports container makes of `proof` against the trusted file `trusted`."""
    made: dict[tuple[str, str], Path] = {}

    def one(trusted: str, proof: str) -> Path:
        if (trusted, proof) not in made:
            root = tmp_path_factory.mktemp("built")
            tree = root / "tree"
            (tree / PROOF_FILE).parent.mkdir(parents=True)
            (tree / PROOF_FILE).write_text(proof, encoding="utf-8")
            source = root / "Trusted.lean"
            source.write_text(trusted, encoding="utf-8")
            export, step = LeanContainers(attack_sandbox).build(
                attack_plan, tree, source, root, root / "b.log"
            )
            assert export is not None, step
            made[(trusted, proof)] = export
        return made[(trusted, proof)]

    return one


@pytest.fixture
def judge(
    attack_sandbox: DockerSandbox, attack_plan: Plan, tmp_path: Path
) -> Callable[[str, Path], Verdict | None]:
    def run(trusted: str, export: Path) -> Verdict | None:
        source = tmp_path / "Trusted.lean"
        source.write_text(trusted, encoding="utf-8")
        step, verdict = LeanContainers(attack_sandbox).verify(
            attack_plan, export, source, tmp_path, tmp_path / "v.log"
        )
        assert step.ended.value == "passed", step
        print("VERDICT", verdict)
        return verdict

    return run


@pytest.fixture
def judged(
    attack_sandbox: DockerSandbox, attack_plan: Plan, tmp_path: Path
) -> Callable[[str, Path], tuple[Step, Verdict | None]]:
    """The verify step as it ended, for the tests that look at how it ended."""

    def run(trusted: str, export: Path) -> tuple[Step, Verdict | None]:
        source = tmp_path / "Trusted.lean"
        source.write_text(trusted, encoding="utf-8")
        return LeanContainers(attack_sandbox).verify(
            attack_plan, export, source, tmp_path, tmp_path / "v.log"
        )

    return run


def forged(tmp_path: Path, export: Path, edit: Callable[[Forge], None]) -> Path:
    forge = Forge(read_records(export))
    edit(forge)
    return write_records(tmp_path / "forged.export", forge.records)
