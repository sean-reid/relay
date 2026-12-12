import errno
import re
import shutil
from collections import namedtuple
from pathlib import Path

import pytest
from check_support import sh

from relay_controller import copy_room
from relay_controller.check_result import held_out_sandbox_line, is_sandbox_failure
from relay_controller.checks import LocalRunner, run_check
from relay_controller.held_out import ShortOfRoomError, copied, laid_over
from relay_domain.acceptance import CheckOutcome

COMMIT = "a" * 40
Usage = namedtuple("Usage", "total used free")


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "work" / "relay-candidate-tree"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.txt").write_bytes(b"a" * 1000)
    (root / "b.txt").write_bytes(b"b" * 2000)
    (root / "link").symlink_to("b.txt")
    return root


class Boxed(LocalRunner):
    isolated = True


def small_disk(monkeypatch: pytest.MonkeyPatch, free: int) -> None:
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: Usage(10 << 30, 0, free))


def only_entries(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir())


def test_a_copy_that_does_not_fit_is_refused_naming_the_directory_and_both_figures(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    small_disk(monkeypatch, 1000)
    record = run_check(sh("touch ran"), tree, COMMIT, tmp_path / "run", "evidence")
    needed = copy_room.needed(copy_room.measure(tree))
    shortage = f"{tree.parent} has 1000 bytes free and the copy of the tree needs {needed} bytes"
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert record.detail == f"the sandbox failed: {shortage}"
    assert is_sandbox_failure(record.detail)
    assert record.output is not None
    assert shortage in (tmp_path / "run" / record.output).read_text()
    assert only_entries(tree.parent) == ["relay-candidate-tree"]
    assert not (tree / "ran").exists()


def test_a_held_out_check_the_room_stops_says_only_that_the_sandbox_failed(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    small_disk(monkeypatch, 1000)
    landing = tmp_path / "landing.txt"
    landing.write_text("hidden\n")
    record = run_check(
        sh("true", held_out="heldout"),
        tree,
        COMMIT,
        tmp_path / "run",
        "evidence",
        held_out={"unit": {"tests/hidden.txt": landing}},
    )
    assert record.detail == held_out_sandbox_line("unit")
    assert is_sandbox_failure(record.detail)


def test_a_copy_that_fits_exactly_the_need_is_made(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    small_disk(monkeypatch, copy_room.needed(copy_room.measure(tree)))
    with copied(tree) as copy:
        assert (copy / "b.txt").read_bytes() == b"b" * 2000


def test_a_disk_that_fills_during_the_copy_is_the_same_refusal(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(shutil, "copytree", full)
    with pytest.raises(ShortOfRoomError, match="bytes free and the copy of the tree needs"):
        copied(tree).__enter__()
    assert only_entries(tree.parent) == ["relay-candidate-tree"]


def test_a_normal_copy_is_unchanged_and_its_measure_reaches_the_log(
    tree: Path, tmp_path: Path
) -> None:
    record = run_check(
        sh("cat src/a.txt | wc -c; test -L link"), tree, COMMIT, tmp_path / "run", "e", Boxed()
    )
    assert (record.outcome, record.detail) == (CheckOutcome.PASSED, "")
    assert record.output is not None
    assert (tmp_path / "run" / record.output).read_text().strip() == "1000"
    log = (tmp_path / "run" / "e" / "unit.copy").read_text()
    found = re.search(
        r"^(\d+\.\d\d)s entries (\d+) bytes (\d+) free_before (\d+) "
        r"free_after (\d+) directory (.+)$",
        log,
        re.MULTILINE,
    )
    assert found is not None, log
    seconds, entries, size, before, after, directory = found.groups()
    assert (int(entries), int(size), directory) == (4, 3000, str(tree.parent))
    assert int(before) > 0
    assert int(after) > 0
    assert float(seconds) >= 0
    assert only_entries(tree.parent) == ["relay-candidate-tree"]


def test_a_laid_over_copy_reports_what_it_took(tree: Path, tmp_path: Path) -> None:
    extra = tmp_path / "extra.txt"
    extra.write_text("x")
    took: list[copy_room.Took] = []
    with laid_over(tree, {"tests/x.txt": extra}, took.append) as copy:
        assert (copy / "tests" / "x.txt").read_text() == "x"
    assert [(item.size.entries, item.size.bytes) for item in took] == [(4, 3000)]


def test_a_local_run_leaves_its_log_as_the_check_wrote_it(tree: Path, tmp_path: Path) -> None:
    record = run_check(sh("echo hello"), tree, COMMIT, tmp_path / "run", "e")
    assert record.output is not None
    assert (tmp_path / "run" / record.output).read_text() == "hello\n"
    assert not (tmp_path / "run" / "e" / "unit.copy").exists()
