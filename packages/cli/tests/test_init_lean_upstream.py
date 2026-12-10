"""`init` derives the project files a proof file imports, and refuses what it cannot pin."""

import hashlib
from pathlib import Path
from typing import Any

import pytest
from test_init import origin as origin
from test_init import run_init
from test_init_lean import CHECK_ANY, acceptance_of, proof_task

from relay_cli.init_lean import case_collisions
from relay_cli.prepare import prepare
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.lean_imports import HeaderError, UpstreamFile, header_imports
from relay_domain.loading import load_json
from repo_fixture import Repo

DEFS = "import Mathlib\n\ndef double (n : Nat) : Nat := n + n\n"
ONE = "import Lib.Defs\n\ntheorem one (n : Nat) : double n = n + n := by\n  sorry\n"
TWO = "import Lib.Defs\nimport Lib.One\n\ntheorem two (n : Nat) : double n = n + n := by\n  sorry\n"
THREE = "import Lib.Two\n\ntheorem three (n : Nat) : double n = n + n := by\n  sorry\n"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def project(origin: Repo, files: dict[str, str]) -> Repo:
    for path, text in files.items():
        origin.write(path, text)
    origin.commit("add the project")
    return origin


def chain(origin: Repo) -> Repo:
    return project(
        origin,
        {"Lib/Defs.lean": DEFS, "Lib/One.lean": ONE, "Lib/Two.lean": TWO, "Lib/Three.lean": THREE},
    )


def tasks(**two: Any) -> list[dict[str, Any]]:
    return [
        proof_task("one", proof_file="Lib/One.lean", theorem="one"),
        proof_task("two", proof_file="Lib/Two.lean", theorem="two", depends_on=["one"], **two),
        proof_task("three", proof_file="Lib/Three.lean", theorem="three", depends_on=["two"]),
    ]


def refused(tmp_path: Path, repo: Repo, items: list[dict[str, Any]]) -> list[str]:
    out, result = run_init(tmp_path, repo, tasks=items, checks=[CHECK_ANY])
    assert not out.exists()
    return result.problems


def test_each_import_is_a_fixed_file_or_the_proof_file_of_a_task_it_depends_on(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, chain(origin), tasks=tasks(), checks=[CHECK_ANY])
    assert result.problems == []
    checks = acceptance_of(out)
    assert "upstream" not in checks["one-builds"]
    assert checks["one-statement"]["upstream"] == [
        {"module": "Lib.Defs", "path": "Lib/Defs.lean", "sha256": sha(DEFS)}
    ]
    assert checks["two-statement"]["upstream"] == [
        {"module": "Lib.Defs", "path": "Lib/Defs.lean", "sha256": sha(DEFS)},
        {"module": "Lib.One", "path": "Lib/One.lean", "sha256": sha(ONE), "owner": "one"},
    ]
    assert checks["three-statement"]["upstream"] == [
        {"module": "Lib.Defs", "path": "Lib/Defs.lean", "sha256": sha(DEFS)},
        {"module": "Lib.One", "path": "Lib/One.lean", "sha256": sha(ONE), "owner": "one"},
        {"module": "Lib.Two", "path": "Lib/Two.lean", "sha256": sha(TWO), "owner": "two"},
    ]
    held = out / "heldout/three/trusted/upstream/Lib"
    assert (held / "Defs.lean").read_text() == DEFS
    assert (held / "One.lean").read_text() == ONE
    assert (held / "Two.lean").read_text() == TWO
    assert not (out / "heldout/one/trusted/upstream/Lib/One.lean").exists()


def test_the_derived_list_is_accepted_by_the_contract_and_prepare(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, chain(origin), tasks=tasks(), checks=[CHECK_ANY])
    assert result.problems == []
    parsed = AcceptanceManifest.model_validate(load_json((out / "acceptance.json").read_text()))
    upstream = parsed.check("three-statement").upstream
    assert [item.module for item in upstream] == ["Lib.Defs", "Lib.One", "Lib.Two"]
    assert prepare(out, origin.root).ready


def test_a_library_import_is_not_an_upstream_file(origin: Repo, tmp_path: Path) -> None:
    text = (
        "import Mathlib.Tactic\nimport Batteries.Data.List.Basic\nimport Lean\n"
        + ONE.split("\n", 2)[2]
    )
    repo = project(origin, {"Lib/One.lean": text})
    out, result = run_init(
        tmp_path,
        repo,
        tasks=[proof_task("one", proof_file="Lib/One.lean", theorem="one")],
        checks=[CHECK_ANY],
    )
    assert result.problems == []
    assert "upstream" not in acceptance_of(out)["one-statement"]


def test_a_task_that_imports_a_proof_file_it_does_not_depend_on_is_refused(
    origin: Repo, tmp_path: Path
) -> None:
    items = tasks()
    items[1].pop("depends_on")
    assert refused(tmp_path, chain(origin), items) == [
        "task two: Lib/Two.lean imports Lib.One, the proof file of task one, which task two "
        "does not depend on",
        "task three: Lib/Two.lean imports Lib.One, the proof file of task one, which task "
        "three does not depend on",
    ]


def test_a_dependency_through_another_task_is_enough(origin: Repo, tmp_path: Path) -> None:
    text = "import Lib.One\n\ntheorem three (n : Nat) : double n = n + n := by\n  sorry\n"
    repo = project(
        origin,
        {"Lib/Defs.lean": DEFS, "Lib/One.lean": ONE, "Lib/Two.lean": TWO, "Lib/Three.lean": text},
    )
    _, result = run_init(tmp_path, repo, tasks=tasks(), checks=[CHECK_ANY])
    assert result.problems == []


def test_an_import_that_is_no_library_and_no_file_is_refused(origin: Repo, tmp_path: Path) -> None:
    repo = project(
        origin, {"Lib/One.lean": ONE.replace("Lib.Defs", "Lib.Missing"), "Lib/Defs.lean": DEFS}
    )
    items = [proof_task("one", proof_file="Lib/One.lean", theorem="one")]
    assert refused(tmp_path, repo, items) == [
        "task one: Lib/One.lean imports Lib.Missing, which is neither a library of the Lean "
        "image nor the file Lib/Missing.lean at HEAD"
    ]


def test_an_import_inside_a_fixed_file_is_followed(origin: Repo, tmp_path: Path) -> None:
    repo = project(
        origin,
        {"Lib/Defs.lean": "import Lib.Gone\n" + DEFS, "Lib/One.lean": ONE},
    )
    items = [proof_task("one", proof_file="Lib/One.lean", theorem="one")]
    assert refused(tmp_path, repo, items) == [
        "task one: Lib/Defs.lean imports Lib.Gone, which is neither a library of the Lean "
        "image nor the file Lib/Gone.lean at HEAD"
    ]


def test_a_file_a_task_may_write_that_is_not_a_proof_file_cannot_be_pinned(
    origin: Repo, tmp_path: Path
) -> None:
    items = [
        proof_task("one", proof_file="Lib/One.lean", theorem="one"),
        {
            "id": "api",
            "kind": "code",
            "goal": "Edit the definitions.",
            "writable_paths": ["Lib/Defs.lean"],
            "checks": ["other"],
        },
    ]
    assert refused(tmp_path, chain(origin), items) == [
        "task one: Lib/One.lean imports Lib.Defs, a file task api may write that is not a proof "
        "file, so it can be neither pinned nor owned"
    ]


def test_a_task_that_may_write_its_own_upstream_file_cannot_pin_it(
    origin: Repo, tmp_path: Path
) -> None:
    items = [proof_task("one", proof_file="Lib/One.lean", theorem="one", writable_paths=["Lib/**"])]
    (problem,) = refused(tmp_path, chain(origin), items)
    assert "a file task one may write" in problem


def test_a_file_that_shadows_a_library_is_refused(origin: Repo, tmp_path: Path) -> None:
    repo = project(
        origin,
        {
            "Mathlib/Extra.lean": DEFS,
            "Lib/One.lean": "import Mathlib.Extra\n" + ONE.split("\n", 1)[1],
        },
    )
    items = [proof_task("one", proof_file="Lib/One.lean", theorem="one")]
    assert refused(tmp_path, repo, items) == [
        "task one: Lib/One.lean imports Mathlib.Extra, a name a project module cannot have"
    ]


@pytest.mark.parametrize("root", ["LakeMain", "LeanChecker", "LeanExport", "LeanIR", "Leanc"])
def test_a_file_under_a_root_only_the_toolchain_has_is_refused_as_a_shadow_too(
    origin: Repo, tmp_path: Path, root: str
) -> None:
    repo = project(
        origin,
        {
            f"{root}/Extra.lean": DEFS,
            "Lib/One.lean": f"import {root}.Extra\n" + ONE.split("\n", 1)[1],
        },
    )
    items = [proof_task("one", proof_file="Lib/One.lean", theorem="one")]
    assert refused(tmp_path, repo, items) == [
        f"task one: Lib/One.lean imports {root}.Extra, a name a project module cannot have"
    ]


def test_an_import_written_in_guillemets_is_the_module_it_names(
    origin: Repo, tmp_path: Path
) -> None:
    repo = project(
        origin,
        {
            "Lib/Defs.lean": DEFS,
            "Lib/One.lean": ONE.replace("import Lib.Defs", "import «Lib».«Defs»"),
        },
    )
    items = [proof_task("one", proof_file="Lib/One.lean", theorem="one")]
    out, result = run_init(tmp_path, repo, tasks=items, checks=[CHECK_ANY])
    assert result.problems == []
    assert acceptance_of(out)["one-statement"]["upstream"] == [
        {"module": "Lib.Defs", "path": "Lib/Defs.lean", "sha256": sha(DEFS)}
    ]


def test_a_module_name_with_a_letter_the_build_cannot_lay_out_is_refused_where_it_is_read(
    origin: Repo, tmp_path: Path
) -> None:
    repo = project(
        origin,
        {
            "Lib/Ä.lean": DEFS,
            "Lib/One.lean": ONE.replace("Lib.Defs", "Lib.Ä"),
        },
    )
    items = [proof_task("one", proof_file="Lib/One.lean", theorem="one")]
    assert refused(tmp_path, repo, items) == [
        "task one: Lib/One.lean line 1: an import names a module that is not a plain name"
    ]


def test_a_module_in_a_directory_the_build_keeps_is_refused(origin: Repo, tmp_path: Path) -> None:
    repo = project(
        origin,
        {"Cand/Defs.lean": DEFS, "Lib/One.lean": ONE.replace("Lib.Defs", "Cand.Defs")},
    )
    items = [proof_task("one", proof_file="Lib/One.lean", theorem="one")]
    assert refused(tmp_path, repo, items) == [
        "task one: Lib/One.lean imports Cand.Defs, a name a project module cannot have"
    ]


def test_a_cycle_is_refused(origin: Repo, tmp_path: Path) -> None:
    repo = project(
        origin,
        {
            "Lib/One.lean": ONE,
            "Lib/Defs.lean": "import Lib.Back\n" + DEFS,
            "Lib/Back.lean": "import Lib.Defs\n",
        },
    )
    items = [proof_task("one", proof_file="Lib/One.lean", theorem="one")]
    (problem,) = refused(tmp_path, repo, items)
    assert "imports Lib.Defs, which imports it back" in problem


def test_a_proof_file_that_imports_itself_is_refused(origin: Repo, tmp_path: Path) -> None:
    repo = project(origin, {"Lib/One.lean": ONE.replace("Lib.Defs", "Lib.One")})
    items = [proof_task("one", proof_file="Lib/One.lean", theorem="one")]
    assert refused(tmp_path, repo, items) == [
        "task one: Lib/One.lean imports Lib.One, which is its own proof file"
    ]


def test_a_quoted_module_name_that_is_not_plain_is_refused_not_skipped(
    origin: Repo, tmp_path: Path
) -> None:
    repo = project(origin, {"Lib/One.lean": "import «Lib.x».Defs\n" + ONE.split("\n", 1)[1]})
    items = [proof_task("one", proof_file="Lib/One.lean", theorem="one")]
    assert refused(tmp_path, repo, items) == [
        "task one: Lib/One.lean line 1: an import names a module that is not a plain name"
    ]


def test_the_module_is_found_under_the_directory_of_the_lakefile(
    origin: Repo, tmp_path: Path
) -> None:
    repo = project(
        origin,
        {
            "lean/lakefile.toml": 'name = "p"\n',
            "lean/Lib/Defs.lean": DEFS,
            "lean/Lib/One.lean": ONE,
        },
    )
    out, result = run_init(
        tmp_path,
        repo,
        tasks=[proof_task("one", proof_file="lean/Lib/One.lean", theorem="one")],
        checks=[CHECK_ANY],
    )
    assert result.problems == []
    assert acceptance_of(out)["one-statement"]["upstream"] == [
        {"module": "Lib.Defs", "path": "lean/Lib/Defs.lean", "sha256": sha(DEFS)}
    ]
    assert (out / "heldout/one/trusted/upstream/Lib/Defs.lean").read_text() == DEFS


def test_a_symlinked_upstream_file_is_not_a_file_at_head(origin: Repo, tmp_path: Path) -> None:
    origin.write("Real.lean", DEFS)
    (origin.root / "Lib").mkdir()
    (origin.root / "Lib/Defs.lean").symlink_to("../Real.lean")
    origin.write("Lib/One.lean", ONE)
    origin.commit("link the definitions")
    items = [proof_task("one", proof_file="Lib/One.lean", theorem="one")]
    assert refused(tmp_path, origin, items) == [
        "task one: Lib/One.lean imports Lib.Defs, whose file Lib/Defs.lean cannot be read at HEAD"
    ]


def test_more_upstream_files_than_the_cap_are_refused(origin: Repo, tmp_path: Path) -> None:
    files = {f"Lib/M{n}.lean": "import Mathlib\n" for n in range(65)}
    files["Lib/One.lean"] = "".join(f"import Lib.M{n}\n" for n in range(65)) + ONE.split("\n", 1)[1]
    items = [proof_task("one", proof_file="Lib/One.lean", theorem="one")]
    assert refused(tmp_path, project(origin, files), items) == [
        "task one: its proof file has more than 64 upstream files"
    ]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import Mathlib\nimport Lib.A\n", ["Mathlib", "Lib.A"]),
        (
            "/- import Hidden -/\n-- import Hidden\nimport Lib.A\n\ntheorem x : True := trivial",
            ["Lib.A"],
        ),
        ("module\nprelude\nimport Init.Core\n", ["Init.Core"]),
        ("public import Lib.A\nmeta import Lib.B\nimport all Lib.C\n", ["Lib.A", "Lib.B", "Lib.C"]),
        ("/- a /- nested -/ comment -/\nimport Lib.A\n", ["Lib.A"]),
        ("theorem x : True := trivial\nimport Lib.Late\n", []),
        ("", []),
        ("import «Lib».A\nimport «Lib».«B»\nimport Lib.«C»\n", ["Lib.A", "Lib.B", "Lib.C"]),
    ],
)
def test_the_header_reader(source: str, expected: list[str]) -> None:
    assert header_imports(source) == expected


@pytest.mark.parametrize("name", ["Mathlib.Foo'", "Batteries.Data.List'", "Mathlib.Λ.Basic"])
def test_a_library_module_may_use_any_identifier_the_library_does(name: str) -> None:
    assert header_imports(f"import Lib.A\nimport {name}\n") == ["Lib.A", name]


def test_modules_that_differ_only_in_case_collide() -> None:
    assert case_collisions(["Lib.A", "Lib.B", "Lib.a"]) == [("Lib.A", "Lib.a")]
    assert case_collisions(["Lib.A", "Lib.A", "Lib.B"]) == []
    assert case_collisions(["trusted.Target", "CAND.X", "Cand", "Trusted.Y"]) == [
        ("Trusted", "trusted.Target"),
        ("Cand", "CAND.X"),
    ]


@pytest.mark.parametrize(("root", "reserved"), [("trusted", "Trusted"), ("CAND", "Cand")])
def test_a_module_under_a_reserved_root_in_other_letters_is_refused_by_init(
    origin: Repo, tmp_path: Path, root: str, reserved: str
) -> None:
    repo = project(
        origin,
        {
            f"{root}/X.lean": DEFS,
            "Lib/One.lean": f"import {root}.X\n" + ONE.split("\n", 1)[1],
        },
    )
    items = [proof_task("one", proof_file="Lib/One.lean", theorem="one")]
    assert refused(tmp_path, repo, items) == [
        f"task one: its upstream modules {reserved} and {root}.X differ only in case"
    ]


@pytest.mark.parametrize(
    "name",
    [
        "«Lib A».B",
        "«Lib.A»",
        "«»",
        "«Lib",
        "Lib».A",
        "Lib.Ä",
        "Ä",
        "Libé.A",
        "Lib.Foo'",
        "Lib'.A",
        "Λ",
    ],
)
def test_the_reader_stops_at_an_import_it_cannot_read(name: str) -> None:
    with pytest.raises(HeaderError, match="line 2: an import names a module that is not a plain"):
        header_imports(f"import Lib.A\nimport {name}\n")


@pytest.mark.parametrize(
    ("source", "line", "reason"),
    [
        ("\ufeffimport Lib.A\n", 1, "byte-order mark"),
        ("import Lib.A!\n", 1, "not a plain name"),
        ("import Lib.A?\n", 1, "not a plain name"),
        ("import Lib.A\nimport Lib.B.\n", 2, "not a plain name"),
        ("/-! doc -/\nimport Lib.A\n", 2, "follows a documentation comment"),
        ("/-- doc -/\n\nimport Lib.A\n", 3, "follows a documentation comment"),
        ("import Lib.A\n/-!\nmore\n-/\nimport Lib.B\n", 5, "follows a documentation comment"),
    ],
)
def test_a_header_lean_would_refuse_or_the_reader_cannot_read_is_refused_with_its_line(
    source: str, line: int, reason: str
) -> None:
    with pytest.raises(HeaderError, match=reason) as caught:
        header_imports(source)
    assert caught.value.line == line


@pytest.mark.parametrize(
    "source",
    [
        "/-- doc -/\ntheorem x : True := trivial\n",
        "import Lib.A\n/-! module doc -/\ntheorem x : True := trivial\n",
        "\n-- c\n\n/- b\n-/\nimport Lib.A\n",
        "import Lib.A import Lib.B\n",
    ],
)
def test_the_headers_lean_accepts_are_read(source: str) -> None:
    header_imports(source)


def test_an_unreadable_header_in_a_proof_file_is_refused_by_init_with_its_file_and_line(
    origin: Repo, tmp_path: Path
) -> None:
    repo = project(origin, {"Lib/One.lean": "\n-- x\nimport Lib.Defs!\n" + ONE.split("\n", 1)[1]})
    items = [proof_task("one", proof_file="Lib/One.lean", theorem="one")]
    assert refused(tmp_path, repo, items) == [
        "task one: Lib/One.lean line 3: an import names a module that is not a plain name"
    ]


def test_an_upstream_entry_must_be_the_file_of_its_module() -> None:
    good = {"module": "Lib.A", "path": "Lib/A.lean", "sha256": "a" * 64}
    assert UpstreamFile.model_validate(good).owner is None
    assert UpstreamFile.model_validate(good | {"path": "src/Lib/A.lean"})
    for bad in (
        {"path": "Lib/B.lean"},
        {"path": "XLib/A.lean"},
        {"module": "Cand.A", "path": "Cand/A.lean"},
        {"module": "Trusted.A", "path": "Trusted/A.lean"},
        {"module": "Lib..A", "path": "Lib/A.lean"},
        {"module": "Lib.A/../B", "path": "Lib/A.lean"},
    ):
        with pytest.raises(ValueError, match=r"upstream|module"):
            UpstreamFile.model_validate(good | bad)
