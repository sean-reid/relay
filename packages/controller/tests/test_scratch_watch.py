"""What the watch on a container's scratch space measures, and when it says stop."""

import os
import shutil
import threading
from collections import namedtuple
from pathlib import Path

import pytest

from relay_controller import scratch_watch
from relay_controller.sandbox_tree import Limits
from relay_controller.scratch_watch import (
    MAX_FILES,
    MAX_INSTALLED_BYTES,
    ScratchWatch,
    Watched,
    allowance,
    measure,
    watching,
)

MIB = 1 << 20
Usage = namedtuple("Usage", "total used free")


def watch(folder: Path, size: int = MIB, entries: int = 10, reserve: int = 0) -> ScratchWatch:
    watched = Watched({folder: Limits(size, entries)}, reserve, 0.01)
    return ScratchWatch([(folder, "/work")], Limits(size, entries), watched)


def disk(monkeypatch: pytest.MonkeyPatch, free: list[int]) -> None:
    monkeypatch.setattr(shutil, "disk_usage", lambda path: Usage(1 << 40, 0, free[0]))


def test_a_link_out_of_the_folder_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "big").write_bytes(b"x" * (4 * MIB))
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "directory").symlink_to(outside, target_is_directory=True)
    (folder / "file").symlink_to(outside / "big")
    found = measure(folder)
    assert (found.size, found.entries) == (0, 2)


def test_files_that_vanish_while_it_walks_are_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "gone").mkdir()
    (tmp_path / "gone" / "file").write_bytes(b"x")
    (tmp_path / "stays").write_bytes(b"x" * 100)
    real = os.open

    def vanishing(path: str, flags: int, *, dir_fd: int | None = None) -> int:
        if path == str(tmp_path / "gone"):
            monkeypatch.setattr(os, "open", real)
            shutil.rmtree(path)
        return real(path, flags, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", vanishing)
    found = measure(tmp_path)
    assert found.entries == 2
    assert 100 <= found.size < 64 * 1024
    assert found.unread == frozenset()


def test_a_sparse_file_counts_at_the_size_the_check_after_the_exit_reads(tmp_path: Path) -> None:
    with (tmp_path / "sparse").open("wb") as handle:
        handle.truncate(1 << 34)
    assert measure(tmp_path).size == 1 << 34


def test_an_explosion_of_entries_stops_the_walk_at_the_limit(tmp_path: Path) -> None:
    for index in range(500):
        (tmp_path / str(index)).touch()
    assert measure(tmp_path, max_entries=20).entries == 21
    watched = watch(tmp_path / "empty", entries=20)
    (tmp_path / "empty").mkdir()
    for index in range(30):
        (tmp_path / "empty" / str(index)).touch()
    assert watched.check()
    assert watched.overfilled == ("it wrote over 20 files and directories to /work (21 reached)")


def test_what_the_folder_started_with_is_not_counted(tmp_path: Path) -> None:
    (tmp_path / "there").write_bytes(b"x" * (8 * MIB))
    watched = ScratchWatch([(tmp_path, "/work")], Limits(MIB, 10), Watched({}, 0))
    watched.finish()
    assert watched.overfilled == ""


def test_the_allowance_is_twice_the_limit_and_never_under_an_install() -> None:
    assert allowance(Limits(256 * MIB, 20_000)) == Limits(MAX_INSTALLED_BYTES, MAX_FILES)
    assert allowance(Limits(2048 * MIB, 20_000)).max_bytes == 4096 * MIB


def test_a_directory_closed_to_the_host_for_two_walks_stops_the_container(
    tmp_path: Path,
) -> None:
    if os.getuid() == 0:
        pytest.skip("root reads every directory")
    watched = watch(tmp_path)
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    hidden.chmod(0)
    try:
        assert not watched.check()
        watched._due = 0
        assert watched.check()
    finally:
        hidden.chmod(0o755)
    assert "cannot be read" in watched.overfilled


def test_a_short_disk_stops_only_the_container_that_grew_the_most(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    free = [1 << 40]
    disk(monkeypatch, free)
    monkeypatch.setattr(scratch_watch, "_spared_until", 0.0)
    small, large = tmp_path / "small", tmp_path / "large"
    small.mkdir()
    large.mkdir()
    first = watch(small, size=100 * MIB, reserve=2 * MIB)
    second = watch(large, size=100 * MIB, reserve=2 * MIB)
    (small / "a").write_bytes(b"x" * MIB)
    (large / "a").write_bytes(b"x" * (3 * MIB))
    with watching(first, lambda: None), watching(second, lambda: None):
        first._walk()
        second._walk()
        free[0] = MIB
        assert not first.check()
        assert second.check()
        assert not first.check()
    assert second.crowded == "the disk had under 2 MiB free"
    assert second.overfilled == first.crowded == ""


def test_the_watch_thread_ends_however_the_body_ends(tmp_path: Path) -> None:
    def alive() -> list[str]:
        return [t.name for t in threading.enumerate() if t.name == "relay-scratch-watch"]

    def fail(error: type[BaseException]) -> None:
        with watching(watch(tmp_path), lambda: None):
            assert alive()
            raise error

    for error in (RuntimeError, KeyboardInterrupt):
        with pytest.raises(error):
            fail(error)
        assert alive() == []
    assert scratch_watch._running == set()


def test_a_file_with_two_names_is_counted_once(tmp_path: Path) -> None:
    (tmp_path / "one").write_bytes(b"x" * MIB)
    os.link(tmp_path / "one", tmp_path / "two")
    found = measure(tmp_path)
    assert (found.size, found.entries) == (MIB, 2)


def test_what_was_hidden_in_a_closed_directory_is_counted_after_the_exit(tmp_path: Path) -> None:
    if os.getuid() == 0:
        pytest.skip("root reads every directory")
    watched = watch(tmp_path)
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "big").write_bytes(b"x" * (2 * MIB))
    hidden.chmod(0)
    watched.finish()
    assert watched.overfilled == "it wrote over 1 MiB to /work (2 MiB reached)"


def test_a_closed_directory_is_the_same_one_after_a_rename(tmp_path: Path) -> None:
    if os.getuid() == 0:
        pytest.skip("root reads every directory")
    watched = watch(tmp_path)
    (tmp_path / "hidden").mkdir()
    (tmp_path / "hidden").chmod(0)
    assert not watched.check()
    (tmp_path / "hidden").rename(tmp_path / "moved")
    watched._due = 0
    assert watched.check()
    (tmp_path / "moved").chmod(0o755)
