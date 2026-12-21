"""`relay-controller prove` on a snapshot check: the command runs twice on the pinned commit, its
expected diff is applied to what it prints, and the diff has to change something."""

import json
import sys
from collections.abc import Callable
from typing import Any

import pytest
from prove_support import prepared, replace

from relay_controller.main import main
from repo_fixture import Repo

REPORT = "import pathlib\nfor row in pathlib.Path('rows.txt').read_text().splitlines():\n    print(row)\n"
ROWS = "alpha 1\nbeta 2\ngamma 3\n"
DIFF = "--- stdout\n+++ stdout\n@@ -2 +2 @@\n-beta 2\n+beta 20\n"
FILES = {"report.py": REPORT, "rows.txt": ROWS, "table.diff": DIFF}
GUARDED = ["report.py", "table.diff"]


def snapshot(files: dict[str, str], **fields: Any) -> Callable[[dict[str, Any]], None]:
    def edit(checks: dict[str, Any]) -> None:
        checks["schema_version"] = "1.2"
        replace(
            checks,
            "api-has-reach",
            **{
                "adapter": "snapshot",
                "argv": [sys.executable, "report.py"],
                "expected_diff": "table.diff",
            }
            | fields,
        )

    return edit


def prove(
    repo: Repo, capsys: pytest.CaptureFixture[str], files: dict[str, str], **fields: Any
) -> dict[str, Any]:
    directory = prepared(repo, acceptance=snapshot(files, **fields), files=files)
    main(["prove", str(directory), "--runner", "local", "--json"])
    document = json.loads(capsys.readouterr().out)
    found: dict[str, Any] = {c["id"]: c for t in document["tasks"] for c in t["checks"]}
    result: dict[str, Any] = found["api-has-reach"]
    return result


def test_a_snapshot_check_whose_expected_change_is_not_made_fails_now(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    found = prove(repo, capsys, FILES, protected_paths=GUARDED)
    assert found["classification"] == "fails"
    assert found["reason"] == "the pinned commit does not make the expected change yet"


def test_a_snapshot_check_is_adequate_when_protected_paths_cover_what_it_runs(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    found = prove(repo, capsys, FILES, protected_paths=GUARDED)
    assert found["strength"] == "adequate"
    assert found["kind"] == "snapshot"


def test_a_snapshot_check_is_weak_when_the_worker_may_rewrite_its_command(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {"src/report.py": REPORT, "rows.txt": ROWS, "table.diff": DIFF}
    found = prove(
        repo, capsys, files, argv=[sys.executable, "src/report.py"], protected_paths=["table.diff"]
    )
    assert found["strength"] == "weak"


def test_a_command_that_prints_a_different_thing_each_run_is_refused(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    files = FILES | {"report.py": REPORT + "import time\nprint(time.time_ns())\n"}
    found = prove(repo, capsys, files)
    assert found["classification"] == "wrong_reason"
    assert found["strength"] == "unproven"
    assert "not deterministic: stdout differs between two runs" in found["reason"]


def test_a_snapshot_file_that_changes_between_runs_is_refused(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    script = REPORT + "import random\npathlib.Path('stamp.txt').write_text(str(random.random()))\n"
    found = prove(repo, capsys, FILES | {"report.py": script}, snapshot_files=["stamp.txt"])
    assert found["classification"] == "wrong_reason"
    assert "stamp.txt differs between two runs" in found["reason"]


def test_a_diff_that_changes_nothing_is_refused(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    nothing = "--- stdout\n+++ stdout\n@@ -2 +2 @@\n-beta 2\n+beta 2\n"
    found = prove(repo, capsys, FILES | {"table.diff": nothing})
    assert found["classification"] == "wrong_reason"
    assert found["reason"] == "the expected diff changes nothing, so the check passes now"


def test_a_diff_that_does_not_apply_is_a_handoff_error(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    found = prove(repo, capsys, FILES | {"table.diff": DIFF.replace("-beta 2", "-beta 9")})
    assert found["classification"] == "wrong_reason"
    assert found["reason"].startswith("handoff error: hunk 1 of stdout")


def test_a_diff_with_no_hunk_is_a_handoff_error(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    found = prove(repo, capsys, FILES | {"table.diff": "--- stdout\n+++ stdout\n"})
    assert found["classification"] == "wrong_reason"
    assert "has no hunk" in found["reason"]
