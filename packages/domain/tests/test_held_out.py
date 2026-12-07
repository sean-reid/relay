from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.acceptance import AcceptanceManifest, CheckDefinition
from relay_domain.bundle import BundleFile
from relay_domain.held_out import held_out_problems, landings
from relay_domain.manifest import RunManifest

BASE: dict[str, Any] = {
    "id": "hidden",
    "adapter": "command",
    "version": 1,
    "environment": "shell@project",
    "argv": ["sh", "run.sh"],
    "timeout_seconds": 30,
}


def test_a_command_check_may_hold_out_a_directory_with_a_pattern() -> None:
    check = CheckDefinition.model_validate(
        BASE | {"held_out": "heldout/iso-tests", "feedback_pattern": r"FAILED \S+"}
    )
    assert (check.held_out, check.feedback_pattern) == ("heldout/iso-tests", r"FAILED \S+")


def test_showing_feedback_output_is_off_unless_a_manifest_says_so() -> None:
    plain = CheckDefinition.model_validate(
        BASE | {"held_out": "heldout/iso-tests", "feedback_pattern": "x"}
    )
    assert plain.feedback_shows_output is False
    opted = CheckDefinition.model_validate(
        BASE
        | {"held_out": "heldout/iso-tests", "feedback_pattern": "x", "feedback_shows_output": True}
    )
    assert opted.feedback_shows_output is True


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"adapter": "lean_build", "held_out": "heldout"}, "is not a command or challenge"),
        ({"feedback_pattern": "x"}, "feedback pattern without held-out files"),
        ({"held_out": "heldout", "feedback_shows_output": True}, "without a feedback pattern"),
        ({"held_out": "heldout", "feedback_pattern": "(x"}, "does not compile"),
        ({"held_out": "../heldout"}, "'..'"),
        ({"held_out": "/heldout"}, "not relative"),
        ({"held_out": "heldout/*"}, "single file"),
    ],
)
def test_a_held_out_check_is_refused_when_it_is_malformed(
    fields: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        CheckDefinition.model_validate(BASE | fields)


def bundle(*paths: str) -> list[BundleFile]:
    return [BundleFile(path=path, sha256="a" * 64, size=1) for path in paths]


def test_landings_follow_the_directory_name_whatever_its_case() -> None:
    check = CheckDefinition.model_validate(BASE | {"held_out": "HeldOut/Iso"})
    found = landings(check, bundle("heldout/iso/tests/a.py", "heldout/isolated/b.py", "x.txt"))
    assert list(found) == ["tests/a.py"]


def test_two_files_in_one_directory_that_differ_only_by_case_are_a_problem(
    run_data: dict[str, Any],
) -> None:
    manifest = RunManifest.model_validate(run_data)
    acceptance = AcceptanceManifest.model_validate(
        {"schema_version": "1.0", "checks": [BASE | {"held_out": "heldout"}]}
    )
    found = held_out_problems(manifest, acceptance, bundle("heldout/Test.py", "heldout/test.py"))
    assert found == ["check hidden holds out Test.py and test.py, which differ only by case"]


@pytest.mark.parametrize("spelling", ["./other.py", "././other.py", "x/../other.py", "Other.PY"])
def test_a_check_that_runs_its_own_file_by_any_spelling_is_a_problem(
    run_data: dict[str, Any], spelling: str
) -> None:
    manifest = RunManifest.model_validate(run_data)
    check = BASE | {"held_out": "heldout", "argv": [spelling]}
    acceptance = AcceptanceManifest.model_validate({"schema_version": "1.0", "checks": [check]})
    found = held_out_problems(manifest, acceptance, bundle("heldout/other.py"))
    assert [item.split(",")[0] for item in found] == [f"check hidden runs {spelling}"]


def test_a_check_that_runs_a_double_slash_path_to_its_own_file_is_a_problem(
    run_data: dict[str, Any],
) -> None:
    manifest = RunManifest.model_validate(run_data)
    check = BASE | {"held_out": "heldout", "argv": ["tests//other.py"]}
    acceptance = AcceptanceManifest.model_validate({"schema_version": "1.0", "checks": [check]})
    assert len(held_out_problems(manifest, acceptance, bundle("heldout/tests/other.py"))) == 1


def test_a_check_that_runs_its_own_held_out_file_is_a_problem(run_data: dict[str, Any]) -> None:
    manifest = RunManifest.model_validate(run_data)
    check = BASE | {"held_out": "heldout", "argv": ["heldout-run"]}
    acceptance = AcceptanceManifest.model_validate({"schema_version": "1.0", "checks": [check]})
    assert held_out_problems(manifest, acceptance, bundle("heldout/other.py")) == []
    check["argv"] = ["Other.py"]
    acceptance = AcceptanceManifest.model_validate({"schema_version": "1.0", "checks": [check]})
    assert held_out_problems(manifest, acceptance, bundle("heldout/other.py")) == [
        "check hidden runs Other.py, one of its own held-out files; "
        "a held-out script must be run through an interpreter"
    ]
