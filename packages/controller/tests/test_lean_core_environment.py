"""lean@4.37.0 is the Lean image built without Mathlib, and lean@4.36.0 is what it was."""

import argparse
import re
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from relay_cli.main import app
from relay_controller import dockerio
from relay_controller.dockerio import IMAGES, build_image, image_tag
from relay_controller.environments import ENVIRONMENTS, environment
from relay_controller.grade_main import add_grade_options
from relay_domain.environments import (
    ENVIRONMENT_NAMES,
    LEAN,
    LEAN_CORE,
    LEAN_CORE_VERSION,
    LEAN_ENVIRONMENTS,
    LEAN_VERSION,
    environment_problem,
)

DOCKERFILE = IMAGES / "lean" / "Dockerfile"
HEX = re.compile(r"[0-9a-f]{64}")


def test_both_are_lean_environments_and_only_the_one_with_mathlib_runs_proofs() -> None:
    assert LEAN_ENVIRONMENTS == (LEAN, LEAN_CORE)
    assert (f"lean@{LEAN_VERSION}", f"lean@{LEAN_CORE_VERSION}") == (LEAN, LEAN_CORE)
    for name in ENVIRONMENT_NAMES:
        found = environment_problem(name, "check c", lean=True)
        assert (found is None) is (name == LEAN)
    assert environment_problem(LEAN_CORE, "check c") is None
    assert environment_problem(LEAN_CORE, "check c", lean=True) == (
        "check c is for a proof, which runs in lean@4.36.0, not lean@4.37.0"
    )


def test_the_new_environment_is_the_lean_directory_with_its_own_arguments() -> None:
    old, new = environment(LEAN), environment(LEAN_CORE)
    assert new.image_dir == old.image_dir == IMAGES / "lean"
    assert dict(old.build_args) == {}
    assert dict(new.build_args) == {
        "LEAN_VERSION": LEAN_CORE_VERSION,
        "LEAN_SHA256_X86_64": new.build_args["LEAN_SHA256_X86_64"],
        "LEAN_SHA256_AARCH64": new.build_args["LEAN_SHA256_AARCH64"],
        "LIBS": "bare",
    }
    assert all(HEX.fullmatch(new.build_args[key]) for key in new.build_args if "SHA256" in key)
    assert (new.memory, new.tmp_size, new.home_size) == (old.memory, old.tmp_size, old.home_size)
    assert new.max_output_bytes == old.max_output_bytes


def test_every_build_argument_is_one_the_dockerfile_declares() -> None:
    declared = set(re.findall(r"^ARG (\w+)", DOCKERFILE.read_text(), re.MULTILINE))
    assert set(environment(LEAN_CORE).build_args) <= declared


def test_the_two_images_cannot_be_confused() -> None:
    old, new = environment(LEAN), environment(LEAN_CORE)
    assert old.image_name != new.image_name
    assert old.tag != new.tag
    assert old.tag.split(":")[1] != new.tag.split(":")[1]
    assert old.repository == "lean"
    assert new.repository != old.repository
    assert len({spec.repository for spec in ENVIRONMENTS.values()}) == len(ENVIRONMENTS)


def test_the_old_lean_tag_is_still_the_hash_of_the_files_alone() -> None:
    spec = environment(LEAN)
    assert spec.tag == image_tag(DOCKERFILE, spec.image_name)
    assert spec.tag == image_tag(DOCKERFILE, spec.image_name, {})


def test_the_tag_of_another_tree_is_computed_from_that_trees_arguments(tmp_path: Path) -> None:
    spec = environment(LEAN_CORE)
    shutil.copytree(IMAGES / "lean", tmp_path / "lean")
    shutil.copytree(IMAGES / "lean-core", tmp_path / "lean-core")
    assert spec.tag_in(tmp_path) == spec.tag
    held = tmp_path / "lean-core" / "build-args"
    held.write_text(held.read_text().replace("4.37.0", "4.36.9"))
    assert spec.tag_in(tmp_path) != spec.tag


def test_a_build_argument_changes_the_tag_and_so_does_each_value_of_it() -> None:
    base = image_tag(DOCKERFILE, "relay-x")
    one = image_tag(DOCKERFILE, "relay-x", {"LIBS": "bare"})
    two = image_tag(DOCKERFILE, "relay-x", {"LIBS": "full"})
    assert len({base, one, two}) == 3
    assert one == image_tag(DOCKERFILE, "relay-x", {"LIBS": "bare"})
    assert image_tag(DOCKERFILE, "relay-x", {"A": "1", "B": "2"}) == image_tag(
        DOCKERFILE, "relay-x", {"B": "2", "A": "1"}
    )


def test_the_build_passes_each_argument_to_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []

    def fake(*args: str, check: bool = True, timeout: float | None = None) -> str:
        calls.append(args)
        return ""

    monkeypatch.setattr(dockerio, "docker", fake)
    tag = build_image(DOCKERFILE, "relay-x", 5, {"LIBS": "bare", "LEAN_VERSION": "4.37.0"})
    (build,) = [call for call in calls if call[0] == "build"]
    assert "--build-arg=LEAN_VERSION=4.37.0" in build
    assert "--build-arg=LIBS=bare" in build
    assert build[build.index("--tag") + 1] == tag


@pytest.mark.parametrize(
    ("value", "passed"), [("docker.io/library", True), ("", False), (None, False)]
)
def test_the_build_takes_the_base_registry_from_the_environment_only_when_it_names_one(
    monkeypatch: pytest.MonkeyPatch, value: str | None, passed: bool
) -> None:
    calls: list[tuple[str, ...]] = []

    def fake(*args: str, check: bool = True, timeout: float | None = None) -> str:
        calls.append(args)
        return ""

    monkeypatch.setattr(dockerio, "docker", fake)
    if value is None:
        monkeypatch.delenv("RELAY_BASE_REGISTRY", raising=False)
    else:
        monkeypatch.setenv("RELAY_BASE_REGISTRY", value)
    build_image(DOCKERFILE, "relay-x", 5, {"LIBS": "bare"})
    (build,) = [call for call in calls if call[0] == "build"]
    assert ("--build-arg=RELAY_BASE_REGISTRY" in build) is passed
    assert not [word for word in build if word.startswith("--build-arg=RELAY_BASE_REGISTRY=")]


def test_the_note_says_which_lean_and_whether_mathlib_is_there() -> None:
    old, new = environment(LEAN).note, environment(LEAN_CORE).note
    assert old.startswith("Lean 4.36.0 with Mathlib.")
    assert new.startswith("Lean 4.37.0 with no Mathlib")
    assert "Mathlib" not in new.replace("no Mathlib", "")
    assert "4.36" not in new
    assert "4.37" not in old
    for sentence in ("lake is not on PATH", "relay-lean-test FILE...", "relay-lean-compile FILE"):
        assert sentence in old
        assert sentence in new
    assert old.split("project imports. ", 1)[1] == new.split("project imports. ", 1)[1]


def test_grading_never_offers_a_lean_environment() -> None:
    parser = argparse.ArgumentParser()
    add_grade_options(parser)
    (choices,) = [list(a.choices or ()) for a in parser._actions if a.dest == "environment"]
    assert choices
    assert not set(LEAN_ENVIRONMENTS) & set(choices)


def test_the_help_names_both_lean_versions() -> None:
    text = " ".join(CliRunner().invoke(app, ["init", "--help"]).output.split())
    assert "lean@4.36.0" in text
    assert "lean@4.37.0 runs Lean 4.37.0 with no Mathlib" in text
