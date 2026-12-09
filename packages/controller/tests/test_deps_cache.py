import contextlib
import fcntl
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from relay_controller.deps_cache import MANIFEST, TREE, Cache, describe

KEY = "a" * 64
OTHER = "b" * 64
THIRD = "c" * 64


def builder(text: str = "x", size: int = 10) -> Callable[[Path], dict[str, Any]]:
    def build(work: Path) -> dict[str, Any]:
        tree = work / TREE
        (tree / "lib").mkdir(parents=True)
        (tree / "lib" / "mod.py").write_text(text)
        (tree / "bin").mkdir()
        (tree / "bin" / "tool").write_text("#!/bin/sh\n")
        (tree / "bin" / "tool").chmod(0o755)
        (tree / "bin" / "python").symlink_to("/usr/local/bin/python3.12")
        return {
            "empty": False,
            "digest": "d" * 64,
            "count": 1,
            "bytes": size,
            "files": describe(tree),
        }

    return build


def made(cache: Cache, key: str = KEY, **kwargs: Any) -> None:
    with contextlib.ExitStack() as stack:
        cache.acquire(stack, key, builder(**kwargs))


def test_a_built_entry_is_found_and_read_only(tmp_path: Path) -> None:
    cache = Cache(tmp_path)
    with contextlib.ExitStack() as stack:
        manifest = cache.acquire(stack, KEY, builder())
    assert manifest["count"] == 1
    tree = cache.entry(KEY) / TREE
    assert (tree / "lib" / "mod.py").read_text() == "x"
    for path in tree.rglob("*"):
        if not path.is_symlink():
            assert not path.stat().st_mode & 0o222, path
    assert (tree / "bin" / "tool").stat().st_mode & 0o111
    with pytest.raises(PermissionError):
        (tree / "lib" / "new.py").write_text("y")
    with pytest.raises(PermissionError):
        (tree / "lib" / "mod.py").write_text("y")


def test_an_entry_is_not_built_twice(tmp_path: Path) -> None:
    cache = Cache(tmp_path)
    calls: list[int] = []

    def build(work: Path) -> dict[str, Any]:
        calls.append(1)
        return builder()(work)

    for _ in range(3):
        with contextlib.ExitStack() as stack:
            cache.acquire(stack, KEY, build)
    assert calls == [1]


def test_two_builders_of_one_key_build_once(tmp_path: Path) -> None:
    calls: list[int] = []
    gate = threading.Barrier(2)

    def build(work: Path) -> dict[str, Any]:
        calls.append(1)
        time.sleep(0.5)
        return builder()(work)

    def run() -> None:
        cache = Cache(tmp_path)
        gate.wait()
        with contextlib.ExitStack() as stack:
            cache.acquire(stack, KEY, build)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert calls == [1]
    assert not list((tmp_path / "tmp").iterdir())


SLOW = """
import sys, time
from pathlib import Path
from relay_controller.deps_cache import Cache
cache = Cache(Path(sys.argv[1]))
def build(work):
    (work / "tree").mkdir()
    (work / "tree" / "half").write_text("partial")
    print("building", flush=True)
    time.sleep(60)
import contextlib
with contextlib.ExitStack() as stack:
    cache.acquire(stack, sys.argv[2], build)
"""


def test_a_builder_killed_midway_leaves_no_entry(tmp_path: Path) -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", SLOW, str(tmp_path), KEY], stdout=subprocess.PIPE, text=True
    )
    assert child.stdout is not None
    assert child.stdout.readline().strip() == "building"
    child.send_signal(signal.SIGKILL)
    child.wait()
    cache = Cache(tmp_path)
    assert not cache.entry(KEY).exists()
    assert list((tmp_path / "tmp").iterdir())
    with contextlib.ExitStack() as stack:
        assert cache.acquire(stack, KEY, builder())["count"] == 1
    assert not list((tmp_path / "tmp").iterdir())
    assert (cache.entry(KEY) / TREE / "lib" / "mod.py").read_text() == "x"


def test_pruning_removes_the_leftovers_of_a_killed_builder(tmp_path: Path) -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", SLOW, str(tmp_path), KEY], stdout=subprocess.PIPE, text=True
    )
    assert child.stdout is not None
    child.stdout.readline()
    child.send_signal(signal.SIGKILL)
    child.wait()
    cache = Cache(tmp_path)
    cache.prune()
    assert not list((tmp_path / "tmp").iterdir())


def test_a_build_that_fails_leaves_nothing(tmp_path: Path) -> None:
    cache = Cache(tmp_path)

    def build(work: Path) -> dict[str, Any]:
        (work / TREE).mkdir()
        raise RuntimeError("no")

    with pytest.raises(RuntimeError), contextlib.ExitStack() as stack:
        cache.acquire(stack, KEY, build)
    assert not cache.entry(KEY).exists()
    assert not list((tmp_path / "tmp").iterdir())


def damage_file(cache: Cache) -> Path:
    path = cache.entry(KEY) / TREE / "lib" / "mod.py"
    (cache.entry(KEY) / TREE / "lib").chmod(0o755)
    path.chmod(0o644)
    return path


@pytest.mark.parametrize("how", ["flip", "grow", "delete", "extra", "mode", "link", "manifest"])
def test_a_damaged_entry_is_taken_out_and_rebuilt(tmp_path: Path, how: str) -> None:
    made(Cache(tmp_path))
    fresh = Cache(tmp_path)
    path = damage_file(fresh)
    if how == "flip":
        stat = path.stat()
        path.write_text("y")
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    elif how == "grow":
        path.write_text("xxxx")
    elif how == "delete":
        path.unlink()
    elif how == "extra":
        (path.parent / "extra.py").write_text("import os")
    elif how == "mode":
        path.chmod(0o755)
    elif how == "link":
        link = fresh.entry(KEY) / TREE / "bin" / "python"
        (link.parent).chmod(0o755)
        link.unlink()
        link.symlink_to("/bin/sh")
    else:
        (fresh.entry(KEY) / MANIFEST).write_text("{")
    with fresh.using(KEY) as found:
        assert found is None
    assert not fresh.entry(KEY).exists()
    made(fresh)
    assert (fresh.entry(KEY) / TREE / "lib" / "mod.py").read_text() == "x"


def test_content_is_hashed_once_per_cache_object(tmp_path: Path) -> None:
    cache = Cache(tmp_path)
    made(cache)
    with cache.using(KEY) as found:
        assert found is not None
    path = damage_file(cache)
    stat = path.stat()
    path.write_text("y")
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    with cache.using(KEY) as found:
        assert found is not None
    with Cache(tmp_path).using(KEY) as found:
        assert found is None


def test_pruning_removes_the_longest_unused_first_and_never_one_in_use(tmp_path: Path) -> None:
    cache = Cache(tmp_path, max_bytes=25)
    for key, age in ((KEY, 300), (OTHER, 200), (THIRD, 100)):
        made(cache, key, size=10)
        stamp = time.time() - age
        os.utime(tmp_path / "locks" / f"{key}.use", (stamp, stamp))
    with cache.using(KEY) as held:
        assert held is not None
        removed = Cache(tmp_path, max_bytes=25).prune()
    assert removed == 1
    assert cache.entry(KEY).exists()
    assert not cache.entry(OTHER).exists()
    assert cache.entry(THIRD).exists()


def test_pruning_keeps_what_it_is_told_to(tmp_path: Path) -> None:
    cache = Cache(tmp_path, max_bytes=5)
    made(cache, KEY, size=10)
    assert cache.prune(frozenset({KEY})) == 0
    assert cache.entry(KEY).exists()
    assert cache.prune() == 1


def test_an_entry_built_by_another_format_is_not_used(tmp_path: Path) -> None:
    made(Cache(tmp_path))
    manifest = Cache(tmp_path).entry(KEY) / MANIFEST
    manifest.write_text(manifest.read_text().replace('"format": 1', '"format": 0'))
    with Cache(tmp_path).using(KEY) as found:
        assert found is None


@pytest.mark.parametrize(
    "manifest",
    [
        "[]",
        '"text"',
        "null",
        "7",
        f'{{"format": 1, "key": "{KEY}"}}',
        f'{{"format": 1, "key": "{KEY}", "files": []}}',
        f'{{"format": 1, "key": "{KEY}", "files": {{"lib": "x"}}}}',
        f'{{"format": 1, "key": "{KEY}", "files": {{"lib": ["f"]}}}}',
        f'{{"format": 1, "key": "{KEY}", "files": 3}}',
        "[" * 100_000,
    ],
)
def test_a_malformed_manifest_is_damage_and_not_a_crash(tmp_path: Path, manifest: str) -> None:
    made(Cache(tmp_path))
    (Cache(tmp_path).entry(KEY) / MANIFEST).write_text(manifest)
    with Cache(tmp_path).using(KEY) as found:
        assert found is None
    assert not Cache(tmp_path).entry(KEY).exists()
    made(Cache(tmp_path))
    assert (Cache(tmp_path).entry(KEY) / TREE / "lib" / "mod.py").read_text() == "x"


def test_a_damaged_entry_that_another_run_has_mounted_is_moved_and_not_deleted(
    tmp_path: Path,
) -> None:
    made(Cache(tmp_path))
    holder = Cache(tmp_path)
    with holder.using(KEY) as mine:
        assert mine is not None
        path = damage_file(holder)
        path.write_text("tampered")
        with Cache(tmp_path).using(KEY) as found:
            assert found is None
        moved = list((tmp_path / "trash").iterdir())
        assert len(moved) == 1
        assert (moved[0] / TREE / "lib" / "mod.py").read_text() == "tampered"
        Cache(tmp_path).prune()
        assert (moved[0] / TREE / "lib" / "mod.py").exists()
    Cache(tmp_path).prune()
    assert not list((tmp_path / "trash").iterdir())


def test_a_timeout_count_is_kept_beside_the_locks_and_cleared_by_a_success(tmp_path: Path) -> None:
    cache = Cache(tmp_path)
    assert [cache.timed_out(KEY, "the fetch timed out") for _ in range(3)] == [1, 2, 3]
    assert Cache(tmp_path).timed_out(KEY, "again") == 4
    cache.succeeded(KEY)
    assert Cache(tmp_path).timed_out(KEY, "again") == 1
    assert (tmp_path / "locks" / f"{KEY}.timeouts").exists()


def test_pruning_removes_the_lock_files_of_the_entries_it_removes_and_only_those(
    tmp_path: Path,
) -> None:
    cache = Cache(tmp_path, max_bytes=15)
    for key, age in ((KEY, 300), (OTHER, 100)):
        made(cache, key, size=10)
        cache.timed_out(key, "slow")
        stamp = time.time() - age
        os.utime(tmp_path / "locks" / f"{key}.use", (stamp, stamp))
    assert cache.prune() == 1
    locks = sorted(p.name for p in (tmp_path / "locks").iterdir())
    assert locks == sorted(f"{OTHER}.{kind}" for kind in ("build", "timeouts", "use"))


def test_a_lock_file_stays_while_a_run_uses_the_entry(tmp_path: Path) -> None:
    cache = Cache(tmp_path, max_bytes=5)
    made(cache, KEY, size=10)
    with cache.using(KEY) as held:
        assert held is not None
        assert cache.prune() == 0
        assert (tmp_path / "locks" / f"{KEY}.use").exists()


def test_a_prune_that_loses_a_race_for_an_entry_skips_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = Cache(tmp_path, max_bytes=5)
    for key in (KEY, OTHER):
        made(cache, key, size=10)
    real = Path.stat

    def gone(self: Path, **kwargs: Any) -> os.stat_result:
        if self.name.startswith(OTHER):
            raise FileNotFoundError(self.name)
        return real(self, **kwargs)

    monkeypatch.setattr(Path, "stat", gone)
    assert cache.prune() == 1
    monkeypatch.undo()
    assert not Cache(tmp_path).entry(KEY).exists()
    assert Cache(tmp_path).entry(OTHER).exists()


HOLDER = """
import sys, time
from pathlib import Path
from relay_controller.deps_cache import Cache
cache = Cache(Path(sys.argv[1]))
key, kind = sys.argv[2], sys.argv[3]
print("asking", flush=True)
if kind == "use":
    with cache.using(key):
        print("holding", flush=True)
        sys.stdin.readline()
else:
    with cache.building(key):
        print("holding", flush=True)
        sys.stdin.readline()
"""


def holder(tmp_path: Path, kind: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(tmp_path), KEY, kind],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )


@pytest.mark.parametrize("kind", ["use", "build"])
def test_a_lock_file_unlinked_under_a_waiting_process_still_excludes_it_from_the_next_taker(
    tmp_path: Path, kind: str
) -> None:
    cache = Cache(tmp_path)
    suffix = "use" if kind == "use" else "build"
    mode = fcntl.LOCK_EX
    child: subprocess.Popen[str] | None = None
    with cache._held(f"{KEY}.{suffix}", mode) as got:
        assert got
        child = holder(tmp_path, kind)
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "asking"
        time.sleep(1.0)
        (tmp_path / "locks" / f"{KEY}.{suffix}").unlink()
    try:
        assert child.stdout.readline().strip() == "holding"
        with cache._held(f"{KEY}.{suffix}", fcntl.LOCK_EX) as free:
            assert not free
    finally:
        assert child.stdin is not None
        child.stdin.write("\n")
        child.stdin.flush()
        child.wait(30)


def test_two_builders_in_two_processes_never_hold_a_build_lock_together_across_a_prune(
    tmp_path: Path,
) -> None:
    cache = Cache(tmp_path, max_bytes=5)
    made(cache, KEY, size=10)
    first = holder(tmp_path, "build")
    assert first.stdout is not None
    assert first.stdout.readline().strip() == "asking"
    assert first.stdout.readline().strip() == "holding"
    assert Cache(tmp_path, max_bytes=5).prune() == 1
    second = holder(tmp_path, "build")
    assert second.stdout is not None
    assert second.stdout.readline().strip() == "asking"
    time.sleep(1.0)
    assert second.poll() is None
    for child in (first, second):
        assert child.stdin is not None
    first.stdin.write("\n")  # type: ignore[union-attr]
    first.stdin.flush()  # type: ignore[union-attr]
    assert second.stdout.readline().strip() == "holding"
    second.stdin.write("\n")  # type: ignore[union-attr]
    second.stdin.flush()  # type: ignore[union-attr]
    first.wait(30)
    second.wait(30)


def test_pruning_makes_no_lock_files_for_keys_that_are_only_in_the_trash(tmp_path: Path) -> None:
    cache = Cache(tmp_path)
    made(cache, KEY)
    cache.discard(KEY)
    for path in (tmp_path / "locks").iterdir():
        path.unlink()
    assert list((tmp_path / "trash").iterdir())
    cache.prune()
    assert not list((tmp_path / "trash").iterdir())
    assert not list((tmp_path / "locks").iterdir())
