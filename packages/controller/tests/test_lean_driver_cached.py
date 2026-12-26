"""How the container driver takes compiled project modules from the controller instead of
compiling them, with the compiler replaced."""

import json
from pathlib import Path
from typing import Any

import pytest
from lean_driver_support import driver as driver
from lean_driver_support import give_targets

MODULES = ["Lib.Defs", "Lib.A", "Lib.B"]


def provide(driver: Any, cached: Any = None, files: tuple[int, ...] = ()) -> None:
    (driver.IN / "Upstream.json").write_text(json.dumps(MODULES))
    for index, module in enumerate(MODULES):
        (driver.IN / f"trusted-{index}.lean").write_text(f"-- trusted {module}\n")
        (driver.IN / f"cand-{index}.lean").write_text(f"-- candidate {module}\n")
    for index in files:
        (driver.IN / f"cached-{index}.olean").write_bytes(f"olean {index}".encode())
    if cached is not None:
        (driver.IN / "Cached.json").write_text(
            cached if isinstance(cached, str) else json.dumps(cached)
        )


def compiling(driver: Any, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    def compile_(root: Path, module: str, budget: Any = None, quiet: bool = False) -> bool:
        seen.append(module)
        (root / (module.replace(".", "/") + ".olean")).write_text(f"compiled {module}")
        return True

    monkeypatch.setattr(driver, "_compile", compile_)
    monkeypatch.setattr(driver, "_targets", lambda root, budget=None: [["t"]])
    return seen


def test_without_a_list_no_module_is_cached(driver: Any) -> None:
    provide(driver)
    assert driver._hits(MODULES) == set()


def test_the_listed_modules_whose_files_are_mounted_are_hits(driver: Any) -> None:
    provide(driver, [0, 2], files=(0, 2))
    assert driver._hits(MODULES) == {0, 2}


@pytest.mark.parametrize(
    ("cached", "files"),
    [
        ([0, 0], (0,)),
        ([3], (3,)),
        ([-1], ()),
        ([1], ()),
        ([0, 1], (0,)),
        ([True], (1,)),
        (["0"], (0,)),
        ([0.5], ()),
        ({"0": 1}, (0,)),
        ("not json", ()),
        ("0", (0,)),
    ],
)
def test_a_list_that_is_not_distinct_indices_with_their_files_is_refused(
    driver: Any, cached: Any, files: tuple[int, ...]
) -> None:
    provide(driver, cached, files=files)
    assert driver._hits(MODULES) is None


def test_a_hit_is_copied_where_the_compiler_leaves_its_file(driver: Any, tmp_path: Path) -> None:
    provide(driver, [1], files=(1,))
    root = tmp_path / "root"
    root.mkdir()
    assert driver._place(root, MODULES, {1})
    assert (root / "Lib/A.olean").read_bytes() == b"olean 1"
    assert not (root / "Lib/Defs.olean").exists()


def test_a_file_that_cannot_be_copied_is_a_failed_placement(driver: Any, tmp_path: Path) -> None:
    provide(driver, [1], files=(1,))
    root = tmp_path / "root"
    root.mkdir()
    (root / "Lib").write_text("a file where a directory goes")
    assert not driver._place(root, MODULES, {1})


def test_the_trust_step_compiles_only_the_modules_that_are_not_hits(
    driver: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    provide(driver, [0, 1], files=(0, 1))
    (driver.IN / "Trusted.lean").write_text("-- target\n")
    seen = compiling(driver, monkeypatch)
    assert driver.trust(60) == 0
    assert seen == ["Lib.B", "Trusted.Target"]
    olean = driver.OUT / "oleans"
    assert (olean / "Lib/Defs.olean").read_bytes() == b"olean 0"
    assert (olean / "Lib/A.olean").read_bytes() == b"olean 1"
    assert (olean / "Lib/B.olean").read_text() == "compiled Lib.B"


@pytest.mark.parametrize("bad", [[0, 0], [7], "nonsense"])
def test_the_trust_step_stops_on_a_bad_list_and_compiles_nothing(
    driver: Any, monkeypatch: pytest.MonkeyPatch, bad: Any
) -> None:
    provide(driver, bad, files=(0,))
    (driver.IN / "Trusted.lean").write_text("-- target\n")
    seen = compiling(driver, monkeypatch)
    assert driver.trust(60) == driver.EXIT_TRUSTED_UNUSABLE
    assert seen == []


def test_the_build_compiles_the_modules_that_are_not_hits_and_the_proof(
    driver: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    provide(driver, [0], files=(0,))
    give_targets(driver, [["t"]])
    (driver.IN / "Proof.lean").write_text("-- proof\n")
    seen = compiling(driver, monkeypatch)
    monkeypatch.setattr(driver, "_export", lambda *args, **kwargs: True)
    (driver.OUT / "proof.export").write_text("{}\n")
    driver.build()
    assert seen == ["Lib.A", "Lib.B", "Trusted.Target"]


@pytest.mark.parametrize("bad", [[0, 0], [9], "nonsense"])
def test_the_build_stops_on_a_bad_list_before_the_candidates_code_runs(
    driver: Any, monkeypatch: pytest.MonkeyPatch, bad: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    provide(driver, bad, files=(0,))
    give_targets(driver, [["t"]])
    (driver.IN / "Proof.lean").write_text("-- proof\n")
    seen = compiling(driver, monkeypatch)
    assert driver.build() == driver.EXIT_TRUSTED_UNUSABLE
    assert seen == []
    assert driver.PHASE_LINE not in capsys.readouterr().err


def test_the_warm_step_compiles_the_misses_and_leaves_only_the_project_modules(
    driver: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    provide(driver, [1], files=(1,))
    seen = compiling(driver, monkeypatch)
    assert driver.warm(60) == 0
    assert seen == ["Lib.Defs", "Lib.B"]
    olean = driver.OUT / "oleans"
    assert sorted(p.relative_to(olean).as_posix() for p in olean.rglob("*") if p.is_file()) == [
        "Lib/A.olean",
        "Lib/B.olean",
        "Lib/Defs.olean",
    ]
    assert not (driver.OUT / "targets.json").exists()


@pytest.mark.parametrize("bad", [[0, 0], [9], "nonsense"])
def test_the_warm_step_stops_on_a_bad_list(
    driver: Any, monkeypatch: pytest.MonkeyPatch, bad: Any
) -> None:
    provide(driver, bad, files=(0,))
    seen = compiling(driver, monkeypatch)
    assert driver.warm(60) == driver.EXIT_TRUSTED_UNUSABLE
    assert seen == []


def test_the_warm_step_stops_when_a_module_does_not_compile(
    driver: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    provide(driver)
    monkeypatch.setattr(driver, "_compile", lambda *args, **kwargs: False)
    assert driver.warm(60) == driver.EXIT_TRUSTED_UNUSABLE
    assert not (driver.OUT / "oleans").exists()


def test_the_warm_step_is_a_command_of_the_driver(
    driver: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(driver, "warm", lambda seconds: seconds)
    assert driver.main(["warm", "12"]) == 12
    assert driver.main(["warm"]) == 2
