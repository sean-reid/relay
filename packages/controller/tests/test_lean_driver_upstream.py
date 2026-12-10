"""How the container driver lays out and compiles project modules, with the compiler replaced."""

import json
from pathlib import Path
from typing import Any

import pytest
from lean_driver_support import driver as driver
from lean_driver_support import give_targets

from relay_controller import lean_steps
from relay_domain.lean_imports import MODULE_PATTERN


def write_list(driver: Any, modules: Any) -> None:
    (driver.IN / "Upstream.json").write_text(json.dumps(modules))


def provide(driver: Any, modules: list[str], trusted: bool = True, candidate: bool = True) -> None:
    write_list(driver, modules)
    for index, module in enumerate(modules):
        if trusted:
            (driver.IN / f"trusted-{index}.lean").write_text(f"-- trusted {module}\n")
        if candidate:
            (driver.IN / f"cand-{index}.lean").write_text(f"-- candidate {module}\n")


def test_without_a_list_there_are_no_modules(driver: Any) -> None:
    assert driver._modules() == []


def test_a_list_of_distinct_module_names_is_read_in_order(driver: Any) -> None:
    write_list(driver, ["Lib.Defs", "Lib.A", "Other_1.B"])
    assert driver._modules() == ["Lib.Defs", "Lib.A", "Other_1.B"]


@pytest.mark.parametrize(
    "bad",
    [
        {"Lib.A": 1},
        "Lib.A",
        [1],
        [["Lib.A"]],
        [""],
        ["../Lib.A"],
        ["Lib/A"],
        ["Lib..A"],
        ["Lib.A."],
        ["1Lib"],
        ["Lib.A b"],
        ["Lib.A\n"],
        ["Lib.«A»"],
        ["Lib.Ä"],
        ["Cand.Proof"],
        ["Trusted.Target"],
        ["Trusted"],
        ["trusted.Target"],
        ["CAND.X"],
        ["Lib.A", "Lib.a"],
        ["Lib.A", "Lib.A"],
        [f"M{n}" for n in range(65)],
    ],
)
def test_a_list_that_is_not_distinct_plain_module_names_is_refused(driver: Any, bad: Any) -> None:
    write_list(driver, bad)
    assert driver._modules() is None


def test_the_driver_reads_a_module_name_by_the_rule_init_reads_it(driver: Any) -> None:
    assert driver.MODULE.pattern == MODULE_PATTERN


def test_a_list_that_is_not_json_is_refused(driver: Any) -> None:
    (driver.IN / "Upstream.json").write_text("[")
    assert driver._modules() is None


def test_sixty_four_modules_are_allowed(driver: Any) -> None:
    write_list(driver, [f"M{n}" for n in range(64)])
    assert len(driver._modules()) == 64


def test_each_module_is_laid_under_its_own_name_from_the_files_of_its_side(
    driver: Any, tmp_path: Path
) -> None:
    provide(driver, ["Lib.Defs", "Lib.Deep.A"])
    root = tmp_path / "root"
    root.mkdir()
    assert driver._lay(root, ["Lib.Defs", "Lib.Deep.A"], "trusted")
    assert (root / "Lib/Defs.lean").read_text() == "-- trusted Lib.Defs\n"
    assert (root / "Lib/Deep/A.lean").read_text() == "-- trusted Lib.Deep.A\n"
    other = tmp_path / "other"
    other.mkdir()
    assert driver._lay(other, ["Lib.Defs", "Lib.Deep.A"], "cand")
    assert (other / "Lib/Defs.lean").read_text() == "-- candidate Lib.Defs\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["in", "other", "out", "root"]


def test_a_missing_input_file_is_a_failed_layout(driver: Any, tmp_path: Path) -> None:
    provide(driver, ["Lib.Defs"], candidate=False)
    assert not driver._lay(tmp_path, ["Lib.Defs"], "cand")


def record(driver: Any, monkeypatch: pytest.MonkeyPatch, fail: str | None = None) -> list[Any]:
    seen: list[Any] = []

    def compile_(root: Path, module: str, budget: Any = None, quiet: bool = False) -> bool:
        path = root / (module.replace(".", "/") + ".lean")
        seen.append((root.name, module, quiet, path.read_text() if path.exists() else None))
        return module != fail

    monkeypatch.setattr(driver, "_compile", compile_)
    monkeypatch.setattr(driver, "_targets", lambda root, budget=None: [["t"]])
    return seen


def test_the_trusted_side_compiles_its_copies_quietly_before_the_trusted_file(
    driver: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    provide(driver, ["Lib.Defs", "Lib.A"])
    (driver.IN / "Trusted.lean").write_text("-- target\n")
    seen = record(driver, monkeypatch)
    root = tmp_path / "trusted"
    root.mkdir()
    assert driver._trusted(root) == [["t"]]
    assert seen == [
        ("trusted", "Lib.Defs", True, "-- trusted Lib.Defs\n"),
        ("trusted", "Lib.A", True, "-- trusted Lib.A\n"),
        ("trusted", "Trusted.Target", True, "-- target\n"),
    ]


def test_a_trusted_copy_that_does_not_compile_makes_the_trusted_side_unusable(
    driver: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    provide(driver, ["Lib.Defs", "Lib.A"])
    (driver.IN / "Trusted.lean").write_text("-- target\n")
    seen = record(driver, monkeypatch, fail="Lib.Defs")
    root = tmp_path / "trusted"
    root.mkdir()
    assert driver._trusted(root) is None
    assert [item[1] for item in seen] == ["Lib.Defs"]


def test_a_list_the_driver_cannot_read_makes_the_trusted_side_unusable(
    driver: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    write_list(driver, ["Cand.Proof"])
    (driver.IN / "Trusted.lean").write_text("-- target\n")
    give_targets(driver, [["t"]])
    seen = record(driver, monkeypatch)
    assert driver._trusted(tmp_path) is None
    assert driver.build() == driver.EXIT_TRUSTED_UNUSABLE
    assert seen == []


def compiled_copies(driver: Any, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """A compile that leaves each module's olean holding the source it was given."""
    seen = record(driver, monkeypatch)
    inner = driver._compile

    def compile_(root: Path, module: str, budget: Any = None, quiet: bool = False) -> bool:
        inner(root, module, budget, quiet)
        path = root / module.replace(".", "/")
        path.with_suffix(".olean").write_text(path.with_suffix(".lean").read_text())
        return True

    monkeypatch.setattr(driver, "_compile", compile_)
    return seen


def test_the_trust_step_leaves_the_targets_and_each_trusted_module_compiled(
    driver: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    provide(driver, ["Lib.Defs", "Lib.Deep.A"], candidate=False)
    (driver.IN / "Trusted.lean").write_text("-- target\n")
    seen = compiled_copies(driver, monkeypatch)
    assert driver.trust(60) == 0
    assert all(item[0].startswith("trust-") for item in seen)
    assert [item[1] for item in seen] == ["Lib.Defs", "Lib.Deep.A", "Trusted.Target"]
    assert json.loads((driver.OUT / "targets.json").read_text()) == [["t"]]
    olean = driver.OUT / "oleans"
    assert sorted(p.relative_to(olean).as_posix() for p in olean.rglob("*") if p.is_file()) == [
        "Lib/Deep/A.olean",
        "Lib/Defs.olean",
        "Trusted/Target.olean",
    ]
    assert (olean / "Lib/Defs.olean").read_text() == "-- trusted Lib.Defs\n"
    assert not list(driver.OUT.rglob("*.lean"))


def test_the_trust_step_leaves_nothing_when_a_module_does_not_compile(
    driver: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    provide(driver, ["Lib.Defs"], candidate=False)
    (driver.IN / "Trusted.lean").write_text("-- target\n")
    record(driver, monkeypatch, fail="Lib.Defs")
    assert driver.trust(60) == driver.EXIT_TRUSTED_UNUSABLE
    assert list(driver.OUT.iterdir()) == []


@pytest.mark.parametrize("text", ["", "[", "{}", "[]", '[["a.b"]]', '[[""]]', '"Nat"', "[1]"])
def test_a_target_list_that_is_not_a_list_of_plain_names_is_the_trusted_sides_fault(
    driver: Any, text: str
) -> None:
    (driver.IN / "Targets.json").write_text(text)
    (driver.IN / "Proof.lean").write_text("")
    assert driver.build() == driver.EXIT_TRUSTED_UNUSABLE
    assert driver.verify(60, []) == driver.EXIT_TRUSTED_UNUSABLE


def test_the_verify_step_has_no_trusted_modules_without_the_directory_the_trust_step_wrote(
    driver: Any,
) -> None:
    (driver.IN / "Targets.json").write_text('[["t"]]')
    assert driver.verify(60, []) == driver.EXIT_TRUSTED_UNUSABLE


def test_the_verify_step_exports_from_a_copy_of_the_compiled_trusted_modules(
    driver: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    give_targets(driver, [["t"]])
    (driver.IN / "trusted-oleans" / "Lib").mkdir()
    (driver.IN / "trusted-oleans" / "Lib" / "Defs.olean").write_text("compiled")
    (driver.IN / "proof.export").write_text("")
    seen: list[tuple[str, str]] = []

    def export(root: Path, module: str, names: Any, destination: Path, *a: Any, **k: Any) -> bool:
        seen.append((str(root), (root / "Lib" / "Defs.olean").read_text()))
        return False

    monkeypatch.setattr(driver, "_export", export)
    assert driver.verify(60, []) == driver.EXIT_TRUSTED_UNUSABLE
    assert [text for _, text in seen] == ["compiled"]
    assert seen[0][0] != str(driver.IN / "trusted-oleans")


def test_the_build_compiles_only_the_candidates_modules_after_the_marker_in_a_root_of_their_own(
    driver: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    provide(driver, ["Lib.Defs", "Lib.A"], trusted=False)
    give_targets(driver, [["t"]])
    (driver.IN / "Proof.lean").write_text("-- proof\n")
    seen = record(driver, monkeypatch)
    after_marker: list[bool] = []
    printed = [""]
    inner = driver._compile

    def compile_(root: Path, module: str, budget: Any = None, quiet: bool = False) -> bool:
        printed[0] += capsys.readouterr().err
        after_marker.append(lean_steps.PHASE_LINE in printed[0])
        return inner(root, module, budget, quiet)  # type: ignore[no-any-return]

    monkeypatch.setattr(driver, "_compile", compile_)
    driver.build()
    assert seen == [
        ("candidate", "Lib.Defs", False, "-- candidate Lib.Defs\n"),
        ("candidate", "Lib.A", False, "-- candidate Lib.A\n"),
        ("candidate", "Trusted.Target", False, "-- proof\n"),
    ]
    assert after_marker == [True] * 3


def test_the_candidates_export_is_of_the_module_name_the_trusted_file_has_in_its_own_root(
    driver: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    provide(driver, ["Lib.Defs"], trusted=False)
    give_targets(driver, [["t"]])
    (driver.IN / "Proof.lean").write_text("-- proof\n")
    seen = record(driver, monkeypatch)
    exported: list[tuple[str, str, str]] = []

    def export(
        root: Path, module: str, names: Any, destination: Path, *rest: Any, **more: Any
    ) -> bool:
        exported.append((root.name, module, (root / "Trusted" / "Target.lean").read_text()))
        destination.write_text("")
        return True

    monkeypatch.setattr(driver, "_export", export)
    assert driver.build() == 0
    assert exported == [("candidate", "Trusted.Target", "-- proof\n")]
    assert {root for root, _, _, _ in seen} == {"candidate"}


def test_a_candidate_module_that_does_not_compile_stops_the_build_before_the_proof(
    driver: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    provide(driver, ["Lib.Defs", "Lib.A"], trusted=False)
    give_targets(driver, [["t"]])
    (driver.IN / "Proof.lean").write_text("-- proof\n")
    compiled: list[tuple[str, str]] = []

    def compile_(root: Path, module: str, budget: Any = None, quiet: bool = False) -> bool:
        compiled.append((root.name, module))
        return not (root.name == "candidate" and module == "Lib.A")

    monkeypatch.setattr(driver, "_compile", compile_)
    monkeypatch.setattr(driver, "_targets", lambda root, budget=None: [["t"]])
    assert driver.build() == driver.EXIT_COMPILE_FAILED
    assert compiled[-2:] == [("candidate", "Lib.Defs"), ("candidate", "Lib.A")]
    assert ("candidate", "Trusted.Target") not in compiled


def test_a_candidate_file_missing_from_the_input_is_the_images_fault(
    driver: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    provide(driver, ["Lib.Defs"], trusted=False, candidate=False)
    give_targets(driver, [["t"]])
    (driver.IN / "Proof.lean").write_text("-- proof\n")
    seen = record(driver, monkeypatch)
    assert driver.build() == driver.EXIT_TRUSTED_UNUSABLE
    assert seen == []


def test_a_module_under_a_root_the_images_libraries_hold_is_refused(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    libs, core = tmp_path / "libs", tmp_path / "core"
    (libs / "pkg" / "Mathlib").mkdir(parents=True)
    (libs / "pkg" / "Mathlib.olean").write_text("")
    (libs / "other" / "Aesop").mkdir(parents=True)
    core.mkdir()
    (core / "Init.olean").write_text("")
    (core / "Init.olean.server").write_text("")
    (core / "Std").mkdir()
    monkeypatch.setattr(driver, "LIBRARIES", (str(libs), str(core)))
    assert driver._library_roots() == {
        "Mathlib",
        "Aesop",
        "Init",
        "Init.olean.server",
        "Std",
    }
    for module in ("Mathlib.Extra", "Aesop.X", "Init.Foo", "Std.A", "Mathlib"):
        write_list(driver, ["Lib.Defs", module])
        assert driver._modules() is None
    write_list(driver, ["Lib.Defs", "Lib.Mathlib", "Other.Std"])
    assert driver._modules() == ["Lib.Defs", "Lib.Mathlib", "Other.Std"]


def test_a_library_root_is_a_refusal_before_anything_is_compiled(
    driver: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    libs = tmp_path / "libs"
    (libs / "pkg" / "Mathlib").mkdir(parents=True)
    monkeypatch.setattr(driver, "LIBRARIES", (str(libs), str(tmp_path / "none")))
    provide(driver, ["Mathlib.Extra"])
    give_targets(driver, [["t"]])
    (driver.IN / "Proof.lean").write_text("-- proof\n")
    seen = record(driver, monkeypatch)
    assert driver.build() == driver.EXIT_TRUSTED_UNUSABLE
    assert seen == []
