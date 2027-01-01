"""What the watch on a container's scratch space measures, and when it says stop."""

import contextlib
import os
import shutil
import threading
import time
from collections import namedtuple
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from relay_controller import sandbox_usage, scratch_watch
from relay_controller.sandbox_tree import Limits
from relay_controller.scratch_watch import (
    MAX_FILES,
    MAX_INSTALLED_BYTES,
    Measured,
    ScratchWatch,
    Watched,
    allowance,
    measure,
    unlinked,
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


def test_only_what_is_on_the_disk_counts_while_a_container_runs(tmp_path: Path) -> None:
    with (tmp_path / "sparse").open("wb") as handle:
        handle.truncate(1 << 34)
    assert measure(tmp_path).size < MIB
    watched = watch(tmp_path)
    assert not watched.check()
    watched.finish()
    assert watched.overfilled == ""


def test_a_directory_renamed_during_a_walk_is_counted_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "modules").mkdir()
    (tmp_path / "b" / "modules" / "big").write_bytes(b"x" * MIB)
    real = os.scandir

    @contextlib.contextmanager
    def moving(opened: int) -> Iterator[list[os.DirEntry[str]]]:
        here = os.fstat(opened).st_ino
        with real(opened) as entries:
            # By name, so that "b" is popped before "a" on every filesystem.
            yield sorted(entries, key=lambda entry: entry.name)
        # "a" is walked after "b" has been, and the modules arrive in it in between.
        if here == (tmp_path / "b" / "modules").stat().st_ino and not (tmp_path / "a/m").exists():
            (tmp_path / "b" / "modules").rename(tmp_path / "a" / "m")

    monkeypatch.setattr(os, "scandir", moving)
    found = measure(tmp_path)
    assert (tmp_path / "a" / "m" / "big").exists()
    assert MIB <= found.size < 2 * MIB


def test_one_walk_over_the_limit_does_not_stop_a_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    watched = watch(tmp_path)
    real = scratch_watch.measure
    said = [Measured(8 * MIB, 1, frozenset())]
    monkeypatch.setattr(scratch_watch, "measure", lambda *args: said.pop() if said else real(*args))
    assert not watched.check()
    assert watched.overfilled == ""


def test_deleted_files_a_process_holds_open_are_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "work"
    folder.mkdir()
    cgroup = tmp_path / "cgroup"
    cgroup.mkdir()
    (cgroup / "cgroup.procs").write_text("7\n8\n")
    descriptors = tmp_path / "proc" / "7" / "fd"
    descriptors.mkdir(parents=True)
    monkeypatch.setattr(scratch_watch, "PROC", tmp_path / "proc")
    held = os.open(folder / "gone", os.O_RDWR | os.O_CREAT)
    try:
        os.write(held, b"x" * (3 * MIB))
        (folder / "gone").unlink()
        (descriptors / "3").symlink_to(f"/dev/fd/{held}")
        (descriptors / "4").symlink_to(f"/dev/fd/{held}")
        monkeypatch.setattr(os, "readlink", lambda path: "/work/gone (deleted)")
        assert unlinked(cgroup, ["/work"], 100)["/work"] >= 3 * MIB
        assert unlinked(cgroup, ["/work"], 100)["/work"] < 4 * MIB
        assert unlinked(cgroup, ["/relay/out"], 100) == {"/relay/out": 0}
        watched = watch(folder)
        watched.follow([cgroup])
        assert watched.check()
    finally:
        os.close(held)
    assert watched.overfilled == "it wrote over 1 MiB to /work (3 MiB reached)"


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


def test_a_directory_closed_for_a_moment_does_not_stop_the_container(tmp_path: Path) -> None:
    if os.getuid() == 0:
        pytest.skip("root reads every directory")
    watched = watch(tmp_path)
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    hidden.chmod(0)
    try:
        for _ in range(3):
            watched._due = 0
            assert not watched.check()
        time.sleep(1)
        watched._due = 0
        assert not watched.check()
    finally:
        hidden.chmod(0o755)


def test_a_directory_closed_to_the_host_for_long_stops_the_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.getuid() == 0:
        pytest.skip("root reads every directory")
    assert scratch_watch.UNREAD_SECONDS >= 10
    monkeypatch.setattr(scratch_watch, "UNREAD_SECONDS", 0.05)
    watched = watch(tmp_path)
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    hidden.chmod(0)
    try:
        assert not watched.check()
        time.sleep(0.1)
        watched._due = 0
        assert watched.check()
    finally:
        hidden.chmod(0o755)
    assert "cannot be read" in watched.overfilled


def two_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free: list[int]
) -> tuple[ScratchWatch, ScratchWatch]:
    """Two watched containers that wrote 1 MiB and 3 MiB since the disk had `free` bytes."""
    disk(monkeypatch, free)
    monkeypatch.setattr(scratch_watch, "_spared_until", 0.0)
    monkeypatch.setattr(scratch_watch, "_short_since", {})
    small, large = tmp_path / "small", tmp_path / "large"
    small.mkdir()
    large.mkdir()
    first = watch(small, size=100 * MIB, reserve=2 * MIB)
    second = watch(large, size=100 * MIB, reserve=2 * MIB)
    (small / "a").write_bytes(b"x" * MIB)
    (large / "a").write_bytes(b"x" * (3 * MIB))
    first._walk()
    second._walk()
    return first, second


def test_a_short_disk_stops_only_the_container_that_grew_the_most(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    free = [5 * MIB]
    first, second = two_writers(tmp_path, monkeypatch, free)
    scratch_watch._running.update((first, second))
    try:
        free[0] = MIB
        assert not first.check()
        assert second.check()
        assert not first.check()
    finally:
        scratch_watch._running.difference_update((first, second))
    assert second.crowded == "the disk had under 2 MiB free"
    assert not second.unattributed
    assert second.overfilled == first.crowded == ""


def test_a_disk_that_fell_by_more_than_was_seen_written_picks_no_victim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    free = [500 * MIB]
    first, second = two_writers(tmp_path, monkeypatch, free)
    scratch_watch._running.update((first, second))
    try:
        free[0] = MIB
        assert not first.check()
        assert second.check()
        assert first.check()
    finally:
        scratch_watch._running.difference_update((first, second))
    assert first.unattributed
    assert second.unattributed


def test_no_verdict_is_given_on_a_figure_from_before_the_shortage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    free = [12 * MIB]
    first, second = two_writers(tmp_path, monkeypatch, free)
    scratch_watch._running.update((first, second))
    try:
        (tmp_path / "large" / "more").write_bytes(b"x" * (4 * MIB))
        free[0] = MIB
        assert not first.check()
        assert second.check()
    finally:
        scratch_watch._running.difference_update((first, second))
    assert not second.unattributed


def test_a_disk_already_short_when_the_container_started_is_nobodys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    free = [MIB]
    disk(monkeypatch, free)
    monkeypatch.setattr(scratch_watch, "_spared_until", 0.0)
    monkeypatch.setattr(scratch_watch, "_short_since", {})
    watched = watch(tmp_path, size=100 * MIB, reserve=2 * MIB)
    (tmp_path / "a").write_bytes(b"x" * MIB)
    free[0] = MIB // 2
    assert watched.check()
    assert watched.unattributed


def test_space_taken_before_the_biggest_writer_started_does_not_excuse_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    free = [100 * MIB]
    disk(monkeypatch, free)
    monkeypatch.setattr(scratch_watch, "_spared_until", 0.0)
    monkeypatch.setattr(scratch_watch, "_short_since", {})
    old, hog = tmp_path / "old", tmp_path / "hog"
    old.mkdir()
    hog.mkdir()
    first = watch(old, size=100 * MIB, reserve=2 * MIB)
    free[0] = 20 * MIB
    second = watch(hog, size=100 * MIB, reserve=2 * MIB)
    (hog / "big").write_bytes(b"x" * (15 * MIB))
    first._walk()
    second._walk()
    scratch_watch._running.update((first, second))
    try:
        free[0] = MIB
        assert not first.check()
        assert second.check()
    finally:
        scratch_watch._running.difference_update((first, second))
    assert not second.unattributed


def test_a_missing_cgroup_is_said_once_on_a_host_that_has_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "cgroup"
    root.mkdir()
    (root / "cgroup.controllers").touch()
    monkeypatch.setattr(sandbox_usage, "CGROUP_ROOT", root)
    monkeypatch.setattr(scratch_watch, "CGROUP_SECONDS", 0.0)
    monkeypatch.setattr(scratch_watch, "_warned", False)
    folder = tmp_path / "work"
    folder.mkdir()
    for _ in range(2):
        watched = watch(folder)
        watched.follow([root / "missing"])
        watched.check()
        watched.finish()
    said = capsys.readouterr().err
    assert said.count("are not counted: no cgroup was found") == 1


def test_descriptors_that_may_not_be_read_are_said(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "cgroup.procs").write_text("7\n")
    monkeypatch.setattr(scratch_watch, "_warned", False)
    real = os.scandir

    def refused(path: Any) -> Any:
        if str(path).endswith("fd"):
            raise PermissionError
        return real(path)

    monkeypatch.setattr(os, "scandir", refused)
    assert unlinked(tmp_path, ["/work"], 10) == {"/work": 0}
    assert "descriptors cannot be read" in capsys.readouterr().err


def test_what_a_capped_mount_already_held_is_not_its_growth(tmp_path: Path) -> None:
    (tmp_path / "kept").write_bytes(b"x" * (3 * MIB))
    watched = watch(tmp_path, size=100 * MIB)
    watched.check()
    assert watched.grown == 0


def test_the_reserve_and_interval_are_read_when_a_watch_is_made(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scratch_watch, "DISK_RESERVE", 123)
    monkeypatch.setattr(scratch_watch, "INTERVAL_SECONDS", 4.0)
    assert (Watched({}).reserve, Watched({}).interval) == (123, 4.0)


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


def test_a_closed_directory_is_the_same_one_after_a_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.getuid() == 0:
        pytest.skip("root reads every directory")
    monkeypatch.setattr(scratch_watch, "UNREAD_SECONDS", 0.05)
    watched = watch(tmp_path)
    (tmp_path / "hidden").mkdir()
    (tmp_path / "hidden").chmod(0)
    assert not watched.check()
    (tmp_path / "hidden").rename(tmp_path / "moved")
    time.sleep(0.1)
    watched._due = 0
    assert watched.check()
    (tmp_path / "moved").chmod(0o755)


@pytest.mark.parametrize(("written", "nobody"), [(MIB, True), (3 * MIB, False)])
def test_a_disk_near_its_floor_blames_only_a_container_that_wrote_a_quarter_of_the_reserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: int, nobody: bool
) -> None:
    free = [9 * MIB]
    disk(monkeypatch, free)
    monkeypatch.setattr(scratch_watch, "_running", set())
    monkeypatch.setattr(scratch_watch, "_short_since", {})
    monkeypatch.setattr(scratch_watch, "_spared_until", 0.0)
    watched = watch(tmp_path, size=100 * MIB, reserve=8 * MIB)
    (tmp_path / "a").write_bytes(b"x" * written)
    free[0] = 8 * MIB - MIB // 2
    assert watched.check()
    assert watched.unattributed is nobody
