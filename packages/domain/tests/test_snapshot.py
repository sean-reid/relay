from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.acceptance import (
    AcceptanceManifest,
    CheckAdapter,
    CheckDefinition,
    bundle_warnings,
)
from relay_domain.bundle import BundleFile
from relay_domain.hashing import canonical_json
from relay_domain.held_out import held_out_problems
from relay_domain.manifest import RunManifest
from relay_domain.opening import HELD_OUT_ARGV, withheld
from relay_domain.snapshot import SnapshotDiffError, expected_outputs, parse

NAMES = ("stdout", "out/report.txt")
BASE = b"alpha 1\nbeta 2\ngamma 3\n"
DIFF = b"--- stdout\n+++ stdout\n@@ -2 +2 @@\n-beta 2\n+beta 20\n"
CHECK: dict[str, Any] = {
    "id": "table",
    "adapter": "snapshot",
    "version": 1,
    "environment": "shell@project",
    "argv": ["python3", "report.py"],
    "timeout_seconds": 30,
    "expected_diff": "table.diff",
}


def changed(diff: bytes, base: bytes | None = BASE) -> bytes | None:
    return expected_outputs({"stdout": base}, diff, ("stdout",))["stdout"]


def test_a_diff_changes_only_the_lines_it_names() -> None:
    assert changed(DIFF) == b"alpha 1\nbeta 20\ngamma 3\n"


def test_an_output_the_diff_leaves_alone_is_expected_as_it_was() -> None:
    found = expected_outputs({"stdout": BASE, "out/report.txt": b"x"}, DIFF, NAMES)
    assert found == {"stdout": b"alpha 1\nbeta 20\ngamma 3\n", "out/report.txt": b"x\n"}


def test_a_missing_final_newline_is_the_one_thing_not_held_against_an_output() -> None:
    assert changed(DIFF, b"alpha 1\nbeta 2\ngamma 3") == b"alpha 1\nbeta 20\ngamma 3\n"
    assert changed(b"--- stdout\n+++ stdout\n@@ -0,0 +1 @@\n+first\n", b"") == b"first\n"


def test_git_style_headers_prefixes_and_timestamps_are_read() -> None:
    diff = (
        b"diff --git a/out/report.txt b/out/report.txt\nindex 1..2 100644\n"
        b"--- a/out/report.txt\t2026-01-01 00:00:00\n+++ b/out/report.txt\t2026-01-02\n"
        b"@@ -1 +1,2 @@\n x\n+y\n"
    )
    assert expected_outputs({"stdout": b"", "out/report.txt": b"x\n"}, diff, NAMES) == {
        "stdout": b"",
        "out/report.txt": b"x\ny\n",
    }


def test_a_file_is_created_or_deleted_through_dev_null() -> None:
    made = b"--- /dev/null\n+++ out/report.txt\n@@ -0,0 +1 @@\n+new\n"
    assert (
        expected_outputs({"stdout": b"", "out/report.txt": None}, made, NAMES)["out/report.txt"]
        == b"new\n"
    )
    gone = b"--- out/report.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-new\n"
    assert (
        expected_outputs({"stdout": b"", "out/report.txt": b"new\n"}, gone, NAMES)["out/report.txt"]
        is None
    )


@pytest.mark.parametrize(
    ("diff", "base", "message"),
    [
        (b"--- stdout\n+++ stdout\n@@ -2 +2 @@\n-beta 3\n+beta 20\n", BASE, "does not match"),
        (b"--- stdout\n+++ stdout\n@@ -9 +9 @@\n-beta 2\n+beta 20\n", BASE, "out of place"),
        (b"--- stdout\n+++ stdout\n@@ -2 +2 @@\n-beta 2\n+x\n", b"", "out of place"),
        (b"--- elsewhere\n+++ elsewhere\n@@ -1 +1 @@\n-a\n+b\n", BASE, "neither stdout"),
        (b"--- stdout\n+++ stdout\n", BASE, "has no hunk"),
        (b"--- stdout\n+++ stdout\n@@ -1,2 +1 @@\n-alpha 1\n", BASE, "ends early"),
        (b"--- stdout\n+++ stdout\n@@ -1 +1,2 @@\n-alpha 1\n+a\n-beta 2\n", BASE, "wrong counts"),
        (b"--- stdout\n+++ stdout\n@@ -1 +1 @@\n-alpha 1\n+a\n+b\n", BASE, "not a file header"),
        (b"just text\n", BASE, "not a file header"),
        (b"--- /dev/null\n+++ stdout\n@@ -0,0 +1 @@\n+x\n", BASE, "base output has"),
        (b"", BASE, "no section"),
    ],
)
def test_a_diff_that_does_not_apply_exactly_is_refused(
    diff: bytes, base: bytes, message: str
) -> None:
    with pytest.raises(SnapshotDiffError, match=message):
        changed(diff, base)


def test_a_section_for_one_output_twice_is_refused() -> None:
    with pytest.raises(SnapshotDiffError, match="two sections"):
        parse(DIFF + DIFF, NAMES)


def test_a_snapshot_check_is_defined_by_its_command_and_expected_diff() -> None:
    check = CheckDefinition.model_validate(CHECK | {"snapshot_files": ["out/report.txt"]})
    assert (check.adapter, check.expected_diff, check.snapshot_files) == (
        CheckAdapter.SNAPSHOT,
        "table.diff",
        ("out/report.txt",),
    )


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"expected_diff": None}, "needs an expected_diff"),
        ({"snapshot_files": ["stdout"]}, "lists stdout"),
        ({"snapshot_files": ["a", "a"]}, "twice"),
        ({"snapshot_files": ["table.diff"]}, "lists stdout or its expected diff"),
        ({"regression_guard": True}, "not a command check"),
        ({"expected_failure": "boom"}, "cannot expect a failure"),
        ({"normalize": ["x"]}, "not a command check"),
        ({"argv": []}, "no argv"),
        ({"adapter": "command"}, "not a snapshot"),
    ],
)
def test_a_malformed_snapshot_check_is_refused(fields: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        CheckDefinition.model_validate(CHECK | fields)


def test_a_snapshot_check_needs_schema_version_1_2() -> None:
    document: dict[str, Any] = {"schema_version": "1.1", "checks": [CHECK]}
    with pytest.raises(ValidationError, match=r"needs schema_version 1\.2"):
        AcceptanceManifest.model_validate(document)
    assert AcceptanceManifest.model_validate(document | {"schema_version": "1.2"})


def test_a_later_schema_version_is_called_newer() -> None:
    with pytest.raises(ValidationError, match="newer format"):
        AcceptanceManifest.model_validate({"schema_version": "1.3", "checks": [CHECK]})


def test_a_check_that_is_not_a_snapshot_serializes_as_it_did_before() -> None:
    plain = CheckDefinition.model_validate(CHECK | {"adapter": "command", "expected_diff": None})
    dumped = plain.model_dump(mode="json")
    assert "expected_diff" not in dumped
    assert "snapshot_files" not in dumped
    assert b"snapshot_files" not in canonical_json(plain)
    assert "expected_diff" in CheckDefinition.model_validate(CHECK).model_dump(mode="json")


def test_a_snapshot_check_that_does_not_protect_its_files_is_warned_about(
    run_data: dict[str, Any],
) -> None:
    manifest = RunManifest.model_validate(run_data)
    check = CHECK | {"snapshot_files": ["out/report.txt"], "protected_paths": ["table.diff"]}
    acceptance = AcceptanceManifest.model_validate({"schema_version": "1.2", "checks": [check]})
    assert [w for w in bundle_warnings(manifest, acceptance) if "snapshot" in w] == [
        "snapshot check table does not protect out/report.txt, so a task may rewrite what it "
        "is judged against"
    ]


def held(*paths: str) -> list[BundleFile]:
    return [BundleFile(path=path, sha256="a" * 64, size=1) for path in paths]


def test_a_held_out_snapshot_check_holds_out_its_expected_diff(run_data: dict[str, Any]) -> None:
    manifest = RunManifest.model_validate(run_data)
    check = CHECK | {"held_out": "heldout/table"}
    acceptance = AcceptanceManifest.model_validate({"schema_version": "1.2", "checks": [check]})
    assert held_out_problems(manifest, acceptance, held("heldout/table/table.diff")) == []
    assert held_out_problems(manifest, acceptance, held("heldout/table/other.txt")) == [
        "snapshot check table holds out files but not its expected diff table.diff"
    ]


def test_a_held_out_snapshot_check_shows_a_person_neither_its_command_nor_its_diff() -> None:
    check = CheckDefinition.model_validate(
        CHECK | {"held_out": "heldout/table", "snapshot_files": ["out/report.txt"]}
    )
    shown = withheld(check)
    assert (shown.argv, shown.expected_diff, shown.snapshot_files) == (
        (HELD_OUT_ARGV,),
        HELD_OUT_ARGV,
        (),
    )
