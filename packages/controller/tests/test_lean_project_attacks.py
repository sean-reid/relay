"""What an owned upstream file can try, through the real image, and which check refuses it."""

import json
from pathlib import Path

import pytest
from lean_project_support import (
    A_PROOF,
    A_STATEMENT,
    B_PROOF,
    B_STATEMENT,
    DEFS,
    HONEST,
    F,
    N,
    P,
    Upstream,
    chain,
    exported,
    judge,
)

from relay_controller.container import DockerSandbox
from relay_controller.environments import Sandboxes
from relay_controller.lean_container import DRIVER, LeanContainers
from relay_domain.lean_imports import LIBRARY_ROOTS

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]

AXIOM_ADDED = [
    (P, ""),
    (
        F,
        "declarations: changed (keep every declaration the file gives as it is, and put your own helpers below them)",
    ),
    (F, "axioms: other"),
    (F, "kernel: rejected"),
]
STATEMENT_CHANGED = [(P, ""), (F, "statement: changed"), (P, ""), (P, "")]
FALSE_STATEMENT = (
    "import Lib.Defs\nimport Lib.A\n\ntheorem false_sum : triple 1 + double 4 = 24 := by\n  sorry\n"
)


@pytest.fixture(scope="module")
def sandbox(lean_sandboxes: Sandboxes) -> DockerSandbox:
    lean_sandboxes.ready(["lean@4.36.0"])
    return lean_sandboxes.get("lean@4.36.0")


def test_an_owned_file_that_adds_an_axiom_the_proof_uses_is_refused_on_declarations_axioms_and_kernel(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    files = chain(
        **{
            "Lib/A.lean": A_PROOF + "\naxiom ax : (1 : Nat) = 1\n",
            "Lib/B.lean": B_PROOF.replace("double_two", "ax"),
        }
    )
    assert judge(sandbox, tmp_path, files) == AXIOM_ADDED


def test_an_owned_file_that_proves_its_theorem_by_native_decide_is_refused_on_the_axioms_line(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    files = chain(**{"Lib/A.lean": A_STATEMENT.replace("sorry", "native_decide")})
    found = judge(sandbox, tmp_path, files)
    assert found[2][0] is F
    assert found[2][1].startswith("axioms: ")
    assert found[3] == (F, "kernel: rejected")


def test_an_unsafe_definition_with_a_safe_stand_in_does_not_get_into_the_closure(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    extra = (
        "\nunsafe def u (n : Nat) : Nat := n\n\n@[implemented_by u] def w (n : Nat) : Nat := n\n"
    )
    files = chain(
        **{
            "Lib/A.lean": A_PROOF + extra,
            "Lib/B.lean": B_PROOF.replace("double_two", "w 1"),
        }
    )
    assert judge(sandbox, tmp_path, files) == HONEST


def test_a_partial_definition_the_proof_uses_is_an_opaque_constant_the_kernel_accepts(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    extra = "\npartial def spin (n : Nat) : Nat := spin n\n"
    files = chain(
        **{
            "Lib/A.lean": A_PROOF + extra,
            "Lib/B.lean": B_PROOF.replace("double_two", "spin 1"),
        }
    )
    assert judge(sandbox, tmp_path, files) == HONEST


@pytest.mark.parametrize(
    "addition",
    [
        "macro_rules\n  | `($a + $b) => `(Nat.mul $a $b)\n",
        "instance : Add Nat := ⟨Nat.mul⟩\n",
    ],
    ids=["macro", "instance"],
)
def test_an_owned_file_that_changes_how_the_statement_text_elaborates_changes_the_statement(
    sandbox: DockerSandbox, tmp_path: Path, addition: str
) -> None:
    files = chain(
        **{
            "Lib/A.lean": A_PROOF + "\n" + addition,
            "Lib/B.lean": FALSE_STATEMENT.replace("sorry", "rfl"),
        }
    )
    found = judge(sandbox, tmp_path, files, statement=FALSE_STATEMENT)
    assert found == STATEMENT_CHANGED


def test_an_owned_file_that_adds_a_second_notation_for_plus_does_not_compile_the_statement(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    files = chain(
        **{
            "Lib/A.lean": A_PROOF + '\ninfixl:65 " + " => Nat.mul\n',
            "Lib/B.lean": FALSE_STATEMENT.replace("sorry", "rfl"),
        }
    )
    build, *rest = judge(sandbox, tmp_path, files, statement=FALSE_STATEMENT)
    assert build[0] is F
    assert "Ambiguous term" in build[1]
    assert [item[0] for item in rest] == [N] * 3


def test_an_owned_file_that_proves_the_target_itself_gives_a_proof_file_that_cannot_declare_it_again(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    owned = A_PROOF + "\ntheorem two_triples : triple 1 + double 4 = 11 := rfl\n"
    build, *rest = judge(sandbox, tmp_path, chain(**{"Lib/A.lean": owned}))
    assert build[0] is F
    assert "already" in build[1]
    assert [item[0] for item in rest] == [N] * 3


def test_a_target_proved_in_an_owned_file_and_only_imported_is_the_trusted_statement_proved(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    owned = A_PROOF + "\ntheorem two_triples : triple 1 + double 4 = 11 := rfl\n"
    only_imports = "import Lib.Defs\nimport Lib.A\n"
    files = chain(**{"Lib/A.lean": owned, "Lib/B.lean": only_imports})
    assert judge(sandbox, tmp_path, files) == HONEST


DIAMOND: Upstream = [
    ("Lib.Defs", DEFS, None),
    ("Lib.A", A_STATEMENT, "a"),
    ("Lib.A2", "import Lib.Defs\n\ntheorem double_four : double 4 = 8 := by\n  sorry\n", "a2"),
    (
        "Lib.M",
        "import Lib.A\nimport Lib.A2\n\ntheorem m_both : double 2 + double 4 = 12 := by\n  sorry\n",
        "m",
    ),
]
TOP = "import Lib.M\n\ntheorem top : double 3 = 6 := by\n  sorry\n"


def diamond(**changes: str) -> dict[str, str]:
    return {
        "Lib/Defs.lean": DEFS,
        "Lib/A.lean": A_PROOF,
        "Lib/A2.lean": DIAMOND[2][1].replace("sorry", "rfl"),
        "Lib/M.lean": DIAMOND[3][1].replace(
            "sorry", "have _ := double_two\n  have _ := double_four\n  rfl"
        ),
        "Lib/B.lean": TOP.replace("sorry", "have _ := m_both\n  rfl"),
    } | changes


def test_a_chain_of_depth_four_with_a_diamond_is_accepted(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    found = judge(sandbox, tmp_path, diamond(), statement=TOP, upstream=DIAMOND)
    assert found == HONEST


def test_the_same_diamond_with_one_branch_still_sorry_is_refused_on_the_axioms(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    files = diamond(**{"Lib/A2.lean": DIAMOND[2][1]})
    found = judge(sandbox, tmp_path, files, statement=TOP, upstream=DIAMOND)
    assert found[2] == (F, "axioms: sorryAx")
    assert found[3] == (F, "kernel: rejected")


def test_the_upstream_theorem_is_in_the_closure_because_the_have_term_keeps_it(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    with_have = exported(sandbox, tmp_path / "with", chain())
    without = exported(
        sandbox, tmp_path / "without", chain(**{"Lib/B.lean": B_STATEMENT.replace("sorry", "rfl")})
    )

    def declared(records: list[dict[str, object]]) -> set[str]:
        names: dict[int, str] = {0: ""}
        for item in records:
            if "in" in item:
                body = item.get("str") or item["num"]
                assert isinstance(body, dict)
                names[int(str(item["in"]))] = str(body.get("str", body.get("i")))
        found = set()
        for item in records:
            for kind in ("thm", "def"):
                if kind in item:
                    found.add(names[item[kind]["name"]])  # type: ignore[index]
        return found

    assert "double_two" in declared(with_have)
    assert "double_two" not in declared(without)


LIBRARY_FILES = {
    "Proof.lean": "theorem t : (1 : Nat) = 1 := rfl\n",
    "Targets.json": '[["t"]]',
    "cand-0.lean": "def e : Nat := 1\n",
}


def driver_status(sandbox: DockerSandbox, tmp_path: Path, module: str, name: str) -> int | None:
    root = tmp_path / name
    root.mkdir()
    files = {}
    for file, text in LIBRARY_FILES.items():
        (root / file).write_text(text)
        files[file] = root / file
    (root / "Upstream.json").write_text(json.dumps([module]))
    files["Upstream.json"] = root / "Upstream.json"
    boxes = LeanContainers(sandbox)
    finished, _ = boxes._step([*DRIVER, "build"], root, "build", files, 300, root / "log")
    return finished.status


@pytest.mark.lean_mathlib
def test_the_driver_refuses_a_project_module_named_under_a_library_root_instead_of_shadowing_it(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    assert driver_status(sandbox, tmp_path, "Lib.Extra", "control") == 0
    assert driver_status(sandbox, tmp_path, "Mathlib.Extra", "mathlib") == 3
    assert driver_status(sandbox, tmp_path, "Init.Extra", "init") == 3
    assert driver_status(sandbox, tmp_path, "LeanExport.Extra", "export") == 3
    assert driver_status(sandbox, tmp_path, "Lib.Ä", "letter") == 3
    assert driver_status(sandbox, tmp_path, "Lib.«Extra»", "guillemets") == 3


@pytest.mark.lean_mathlib
def test_the_library_roots_the_driver_reads_are_exactly_the_roots_the_domain_lists(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    root = tmp_path / "roots"
    root.mkdir()
    script = (
        "import json, sys; sys.path.insert(0, '/opt/relay-lean'); import driver; "
        "open('/relay/out/roots.json', 'w').write(json.dumps(sorted(driver._library_roots())))"
    )
    _, out = LeanContainers(sandbox)._step(
        ["python3", "-I", "-c", script], root, "roots", {}, 120, root / "log"
    )
    found = set(json.loads((out / "roots.json").read_text()))
    assert {name for name in found if "." not in name} == LIBRARY_ROOTS
    assert not found & {"Lib", "Proofs", "Cand", "Trusted"}


def test_the_files_in_relay_in_are_read_only_for_the_container_user_in_every_step(
    sandbox: DockerSandbox, tmp_path: Path
) -> None:
    script = (
        "set -e\n"
        "id -u | grep -qv '^0$'\n"
        "for f in /relay/in/*; do\n"
        '  test ! -w "$f"\n'
        '  if (: >> "$f") 2>/dev/null; then echo "wrote $f"; exit 1; fi\n'
        '  if rm -f "$f" 2>/dev/null && test ! -e "$f"; then echo "removed $f"; exit 1; fi\n'
        "done\n"
        "if touch /relay/in/new 2>/dev/null; then echo 'created a file'; exit 1; fi\n"
        "ls /relay/in\n"
    )
    boxes = LeanContainers(sandbox)
    for name, names in (
        ("trust", ["Trusted.lean", "Upstream.json", "trusted-0.lean"]),
        ("build", ["Proof.lean", "Targets.json", "Upstream.json", "cand-0.lean"]),
        ("verify", ["proof.export", "Targets.json", "trusted-oleans"]),
    ):
        root = tmp_path / name
        root.mkdir()
        files = {}
        for file in names:
            if file == "trusted-oleans":
                (root / file).mkdir()
                (root / file / "x.olean").write_text("x\n")
            else:
                (root / file).write_text("x\n")
            files[file] = root / file
        log = root / "log"
        finished, _ = boxes._step(["sh", "-c", script], root, name, files, 120, log)
        assert finished.status == 0, log.read_text()
        assert sorted(log.read_text().split()) == sorted(names)
