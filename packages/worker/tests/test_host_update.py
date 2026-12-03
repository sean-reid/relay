"""What the loop reads of the update units' result files."""

from pathlib import Path

import pytest

from relay_domain.lifecycle import HostUpdate
from relay_worker.host_update import RUN_DIRECTORY_VARIABLE, host_update_of


def read(directory: Path, **results: str) -> tuple[HostUpdate, list[str]]:
    for kind, result in results.items():
        (directory / f"update-{kind}.result").write_text(result + "\n")
    told: list[str] = []
    return host_update_of({RUN_DIRECTORY_VARIABLE: str(directory)}, told.append), told


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        ({"os": "ok", "code": "ok"}, HostUpdate.OK),
        ({"os": "failed", "code": "ok"}, HostUpdate.OS_FAILED),
        ({"os": "ok", "code": "failed"}, HostUpdate.CODE_FAILED),
        ({"os": "failed", "code": "failed"}, HostUpdate.CODE_FAILED),
        ({"os": "ok"}, HostUpdate.OK),
        ({"code": "failed"}, HostUpdate.CODE_FAILED),
        ({"os": "something else", "code": ""}, HostUpdate.OK),
        ({}, HostUpdate.OK),
    ],
)
def test_the_result_files_say_which_update_failed(
    tmp_path: Path, results: dict[str, str], expected: HostUpdate
) -> None:
    found, told = read(tmp_path, **results)
    assert found is expected
    assert len(told) == sum(result == "failed" for result in results.values())


def test_a_run_directory_that_is_not_there_or_unreadable_is_ok(tmp_path: Path) -> None:
    assert host_update_of({RUN_DIRECTORY_VARIABLE: str(tmp_path / "gone")}, print) is HostUpdate.OK
    (tmp_path / "update-os.result").mkdir()
    assert host_update_of({RUN_DIRECTORY_VARIABLE: str(tmp_path)}, print) is HostUpdate.OK
    (tmp_path / "update-code.result").write_bytes(b"\xff\xfe")
    assert host_update_of({RUN_DIRECTORY_VARIABLE: str(tmp_path)}, print) is HostUpdate.OK
