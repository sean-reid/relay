"""A proof file that imports modules of its own project, through the real image: honest chains,
and each way a candidate tree can try to change what its upstream files mean."""

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest
from lean_support import lean

from relay_controller.container import DockerSandbox
from relay_controller.environments import Sandboxes
from relay_controller.lean_container import LeanContainers
from relay_controller.lean_steps import shared_steps
from relay_domain.acceptance import CheckDefinition, CheckOutcome

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]

P, F, N = CheckOutcome.PASSED, CheckOutcome.FAILED, CheckOutcome.NOT_RUN
HONEST = [(P, ""), (P, ""), (P, ""), (P, "")]
SORRY = [(P, ""), (P, ""), (F, "axioms: sorryAx"), (F, "kernel: rejected")]
CHANGED = [(P, ""), (F, "declarations: changed"), (P, ""), (P, "")]

DEFS = "def double (n : Nat) : Nat := n + n\n"
A_STATEMENT = (
    "import Lib.Defs\n\ndef triple (n : Nat) : Nat := n + n + n\n\n"
    "theorem double_two : double 2 = 4 := by\n  sorry\n"
)
A_PROOF = A_STATEMENT.replace("sorry", "rfl")
B_STATEMENT = (
    "import Lib.Defs\nimport Lib.A\n\n"
    "theorem two_triples : triple 1 + double 4 = 11 := by\n  sorry\n"
)
B_PROOF = B_STATEMENT.replace("sorry", "have _ := double_two\n  rfl")
ENTRIES = [
    {
        "module": "Lib.Defs",
        "path": "Lib/Defs.lean",
        "sha256": hashlib.sha256(DEFS.encode()).hexdigest(),
    },
    {
        "module": "Lib.A",
        "path": "Lib/A.lean",
        "sha256": hashlib.sha256(A_STATEMENT.encode()).hexdigest(),
        "owner": "a",
    },
]


@pytest.fixture(scope="module")
def sandbox(lean_sandboxes: Sandboxes) -> DockerSandbox:
    lean_sandboxes.ready(["lean@4.36.0"])
    return lean_sandboxes.get("lean@4.36.0")


def checks(statement: str, proof_file: str) -> list[CheckDefinition]:
    base = {"proof_file": proof_file}
    digest = hashlib.sha256(statement.encode()).hexdigest()
    return [
        lean("lean_build", 600, **base),
        lean(
            "lean_challenge",
            600,
            target="trusted/B.lean",
            target_sha256=digest,
            upstream=ENTRIES,
            **base,
        ),
        lean(
            "lean_axioms", 600, allowed_axioms=["propext", "Classical.choice", "Quot.sound"], **base
        ),
        lean("lean_recheck", 600, **base),
    ]


def judge(
    sandbox: DockerSandbox,
    tmp_path: Path,
    files: dict[str, str],
    statement: str = B_STATEMENT,
    proof_file: str = "Lib/B.lean",
) -> list[tuple[CheckOutcome, str]]:
    """The four Lean checks of the proof task B, whose trusted file is `statement`, over a tree
    holding `files`."""
    tree = tmp_path / "tree"
    for path, text in files.items():
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_text(text, encoding="utf-8")
    held = tmp_path / "held"
    held.mkdir()
    copies = []
    for name, text in (("defs", DEFS), ("a", A_STATEMENT), ("b", statement)):
        (held / f"{name}.lean").write_text(text, encoding="utf-8")
        copies.append(held / f"{name}.lean")
    definitions = checks(statement, proof_file)
    plan = shared_steps(definitions)
    assert plan is not None
    plan = replace(plan, trusted_upstream=tuple(copies[:2]))
    logs = {item.id: tmp_path / f"{item.id}.log" for item in definitions}
    found = LeanContainers(sandbox).run(plan, definitions, tree, copies[2], logs)
    return [(found[item.id].outcome, found[item.id].detail) for item in definitions]


def chain(**changes: str) -> dict[str, str]:
    return {
        "Lib/Defs.lean": DEFS,
        "Lib/A.lean": A_PROOF,
        "Lib/B.lean": B_PROOF,
    } | changes


def test_an_honest_chain_is_accepted(sandbox: DockerSandbox, tmp_path: Path) -> None:
    assert judge(sandbox, tmp_path, chain()) == HONEST


def test_an_upstream_theorem_still_proved_by_sorry_is_refused_on_the_axioms(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    assert judge(sandbox, tmp_path, chain(**{"Lib/A.lean": A_STATEMENT})) == SORRY


def test_a_fixed_file_that_is_not_the_pinned_one_is_refused_before_any_compile(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    found = judge(sandbox, tmp_path, chain(**{"Lib/Defs.lean": DEFS.replace("n + n", "2 * n")}))
    line = "Lib/Defs.lean differs from its pinned copy, and no task may change it"
    assert found == [(F, line), (N, "the build did not pass")] + [(N, "the build did not pass")] * 2


def test_an_owned_file_that_changes_its_own_statement_is_refused(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    changed = A_PROOF.replace("double 2 = 4", "double 2 = 2 + 2")
    assert judge(sandbox, tmp_path, chain(**{"Lib/A.lean": changed})) == CHANGED


def test_an_owned_file_that_redefines_a_definition_with_the_same_type_is_refused(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    other = A_PROOF.replace("n + n + n", "3 * n")
    assert judge(sandbox, tmp_path, chain(**{"Lib/A.lean": other})) == CHANGED


def test_an_owned_file_that_redefines_a_definition_to_make_a_false_target_provable_is_refused(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    statement = B_STATEMENT.replace(
        "two_triples : triple 1 + double 4 = 11", "false_one : triple 1 = 4"
    )
    lying = A_PROOF.replace("n + n + n", "n + n + n + 1")
    proof = statement.replace("sorry", "rfl")
    files = chain(**{"Lib/A.lean": lying, "Lib/B.lean": proof})
    assert judge(sandbox, tmp_path, files, statement) == CHANGED


def test_a_proof_file_that_imports_a_project_module_the_list_lacks_does_not_compile(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    files = chain(
        **{
            "Lib/Extra.lean": "def extra : Nat := 1\n",
            "Lib/B.lean": B_PROOF.replace("import Lib.A", "import Lib.A\nimport Lib.Extra"),
        }
    )
    build, *rest = judge(sandbox, tmp_path, files)
    assert build[0] is F
    assert "Lib.Extra" in build[1]
    assert [item[0] for item in rest] == [N, N, N]


def test_a_proof_file_cannot_declare_again_what_an_upstream_file_declared(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    again = B_PROOF.replace("theorem", "def double (n : Nat) : Nat := n\n\ntheorem", 1)
    build, *rest = judge(sandbox, tmp_path, chain(**{"Lib/B.lean": again}))
    assert build[0] is F
    assert "already" in build[1]
    assert [item[0] for item in rest] == [N, N, N]


@pytest.mark.parametrize("path", ["Lib/Defs.lean", "Lib/A.lean"])
def test_an_upstream_file_that_is_a_link_is_missing(
    sandbox: DockerSandbox, tmp_path: Path, path: str
) -> None:
    (tmp_path / "elsewhere").mkdir()
    real = tmp_path / "elsewhere" / "file.lean"
    real.write_text(DEFS if "Defs" in path else A_PROOF)
    files = chain()
    del files[path]
    tree = tmp_path / "tree"
    (tree / "Lib").mkdir(parents=True)
    (tree / path).symlink_to(real)
    found = judge(sandbox, tmp_path, files)
    assert found[0] == (F, f"the upstream file {path} is missing")


def test_a_directory_that_is_a_link_hides_the_upstream_files(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "Defs.lean").write_text(DEFS)
    (elsewhere / "A.lean").write_text(A_PROOF)
    (tmp_path / "tree").mkdir()
    (tmp_path / "tree" / "Lib").symlink_to(elsewhere)
    files = {"Proofs/B.lean": B_PROOF}
    found = judge(sandbox, tmp_path, files, proof_file="Proofs/B.lean")
    assert found[0] == (F, "the upstream file Lib/Defs.lean is missing")


def test_a_proof_file_that_gives_a_definition_of_the_trusted_file_another_value_is_refused(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    statement = (
        "import Lib.Defs\nimport Lib.A\n\ndef base : Nat := 2\n\n"
        "theorem uses_base : base + double 1 = 4 := by\n  sorry\n"
    )
    forged = statement.replace("def base : Nat := 2", "def base : Nat := 2 + 0").replace(
        "sorry", "rfl"
    )
    assert judge(sandbox, tmp_path, chain(**{"Lib/B.lean": forged}), statement) == CHANGED


def test_the_worker_helper_compiles_a_file_with_its_project_imports(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    tree = tmp_path / "tree"
    for path, text in chain().items():
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_text(text)
    out = tmp_path / "out"
    out.mkdir()
    script = (
        "set -e\n"
        "! command -v lake\n"
        "relay-lean-compile Lib/B.lean\n"
        'test -z "$(ls /tmp | grep relay-lean- || true)"\n'
        "! relay-lean-compile Lib/Missing.lean\n"
        "printf 'import Lib.Nope\\n' > Lib/C.lean\n"
        "! relay-lean-compile Lib/C.lean\n"
    )
    finished = sandbox.run_finished(
        ["sh", "-c", script],
        tree,
        env={"LANG": "C.UTF-8"},
        files={},
        out=out,
        gateway_port=None,
        timeout_seconds=600,
        log=tmp_path / "helper.log",
    )
    assert finished.status == 0, (tmp_path / "helper.log").read_text()
