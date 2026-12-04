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
        ({"os": "ok"}, HostUpdate.UNKNOWN),
        ({"code": "failed"}, HostUpdate.CODE_FAILED),
        ({"os": "something else", "code": ""}, HostUpdate.UNKNOWN),
        ({}, HostUpdate.UNKNOWN),
        ({"os": "failed"}, HostUpdate.OS_FAILED),
    ],
)
def test_the_result_files_say_which_update_failed(
    tmp_path: Path, results: dict[str, str], expected: HostUpdate
) -> None:
    found, told = read(tmp_path, **results)
    assert found is expected
    assert len(told) == 2 - sum(result == "ok" for result in results.values())


def test_a_file_that_says_nothing_is_told_with_its_name_and_why_and_the_record_says_unknown(
    tmp_path: Path,
) -> None:
    told: list[str] = []
    environ = {RUN_DIRECTORY_VARIABLE: str(tmp_path / "gone")}
    assert host_update_of(environ, told.append) is HostUpdate.UNKNOWN
    assert told == [
        f"loop: {tmp_path / 'gone' / 'update-os.result'} is missing, "
        "so whether the os update failed is not known",
        f"loop: {tmp_path / 'gone' / 'update-code.result'} is missing, "
        "so whether the code update failed is not known",
    ]


def test_a_file_the_worker_may_not_read_is_told_as_permission_denied(tmp_path: Path) -> None:
    (tmp_path / "update-os.result").write_text("ok\n")
    locked = tmp_path / "update-code.result"
    locked.write_text("failed\n")
    locked.chmod(0)
    told: list[str] = []
    try:
        found = host_update_of({RUN_DIRECTORY_VARIABLE: str(tmp_path)}, told.append)
        assert found is HostUpdate.UNKNOWN
    finally:
        locked.chmod(0o600)
    assert told == [
        f"loop: {locked} is permission denied, so whether the code update failed is not known"
    ]


def test_a_result_that_is_a_directory_or_not_text_is_unknown_and_not_a_failure(
    tmp_path: Path,
) -> None:
    (tmp_path / "update-os.result").mkdir()
    (tmp_path / "update-code.result").write_bytes(b"\xff\xfe")
    told: list[str] = []
    found = host_update_of({RUN_DIRECTORY_VARIABLE: str(tmp_path)}, told.append)
    assert found is HostUpdate.UNKNOWN
    assert len(told) == 2
