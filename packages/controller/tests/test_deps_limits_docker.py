"""A fetch or an install that writes too much, runs out of memory or time, or is asked for again
and again, in real containers."""

import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from deps_box import ENV, Box, box, indexed, simple
from deps_support import MapSource
from sandbox_fixtures import leftovers, remove_leftovers

from relay_controller import deps_build
from relay_controller.deps import Dependencies
from relay_controller.deps_python import PYTHON
from relay_controller.deps_types import (
    DependencyError,
    DependencyOutageError,
    DependencyTimeoutError,
    Resolved,
    Step,
)

pytestmark = pytest.mark.docker

SLEEP = "sleep 300"


@pytest.fixture(autouse=True)
def clean() -> Iterator[None]:
    before = set(leftovers())
    yield
    found = [item for item in leftovers() if item not in before]
    remove_leftovers()
    assert found == []


@pytest.fixture
def one(docker_image: str, tmp_path: Path) -> Iterator[tuple[Box, dict[str, bytes]]]:
    built, files = simple()
    with box(docker_image, tmp_path, indexed(built)) as ready:
        yield ready, files


def installing(script: str) -> Callable[[Resolved], Step]:
    return lambda resolved: Step(("sh", "-c", script))


def refused_with(
    ready: Box, files: dict[str, bytes], **hooks: object
) -> tuple[DependencyError | DependencyOutageError, float]:
    ecosystem = replace(PYTHON, **hooks)  # type: ignore[arg-type]
    deps = Dependencies(ready.root / "other", [ecosystem], {"python": ready.index.egress()})
    started = time.monotonic()
    with (
        pytest.raises((DependencyError, DependencyOutageError)) as caught,
        deps.prepare(ready.sandboxes, MapSource(files), [ENV]),
    ):
        pass
    found = caught.value
    assert isinstance(found, DependencyError | DependencyOutageError)
    return found, time.monotonic() - started


def test_an_install_that_writes_past_the_size_limit_is_killed_while_it_writes(
    one: tuple[Box, dict[str, bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    ready, files = one
    monkeypatch.setattr(deps_build, "MAX_INSTALLED_BYTES", 30 << 20)
    monkeypatch.setattr(deps_build, "POLL_SECONDS", 0.2)
    script = f"dd if=/dev/zero of=/opt/relay-venv/big bs=1M count=200 2>/dev/null; {SLEEP}"
    error, seconds = refused_with(ready, files, install=installing(script))
    assert "the install was stopped: it wrote over 30 MiB" in str(error)
    assert seconds < 90


def test_an_install_that_writes_too_many_files_is_killed_while_it_writes(
    one: tuple[Box, dict[str, bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    ready, files = one
    monkeypatch.setattr(deps_build, "MAX_FILES", 300)
    monkeypatch.setattr(deps_build, "POLL_SECONDS", 0.2)
    script = "i=0; while [ $i -lt 5000 ]; do : > /opt/relay-venv/f$i; i=$((i+1)); done; " + SLEEP
    error, seconds = refused_with(ready, files, install=installing(script))
    assert "the install was stopped: it wrote over 300 files and directories" in str(error)
    assert seconds < 90


def test_a_fetch_that_writes_past_the_size_limit_is_killed_while_it_writes(
    one: tuple[Box, dict[str, bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    ready, files = one
    monkeypatch.setattr(deps_build, "MAX_FETCH_BYTES", 30 << 20)
    monkeypatch.setattr(deps_build, "POLL_SECONDS", 0.2)
    script = f"dd if=/dev/zero of=/relay/fetched/big.whl bs=1M count=200 2>/dev/null; {SLEEP}"
    error, seconds = refused_with(ready, files, fetch=installing(script))
    assert "the fetch was stopped: it wrote over 30 MiB" in str(error)
    assert seconds < 90


def test_a_build_that_leaves_the_disk_under_its_reserve_is_stopped(
    one: tuple[Box, dict[str, bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    ready, files = one
    monkeypatch.setattr(deps_build, "DISK_RESERVE", 1 << 60)
    monkeypatch.setattr(deps_build, "POLL_SECONDS", 0.2)
    error, seconds = refused_with(ready, files, install=installing(SLEEP))
    assert isinstance(error, DependencyOutageError)
    assert "was stopped: the disk had under" in str(error)
    assert seconds < 90


def test_an_install_that_runs_out_of_memory_is_an_author_error_at_once(
    one: tuple[Box, dict[str, bytes]],
) -> None:
    ready, files = one
    script = "python -c 'x = bytearray(b\"x\") * (3 << 30); print(len(x))'"
    error, _ = refused_with(ready, files, install=installing(script))
    assert "the install was killed by the memory limit" in str(error)


def test_a_fetch_that_times_out_is_an_outage_that_the_third_time_is_the_authors(
    one: tuple[Box, dict[str, bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    ready, files = one
    monkeypatch.setattr(deps_build, "FETCH_SECONDS", 2)
    ecosystem = replace(PYTHON, fetch=installing(SLEEP))
    deps = Dependencies(ready.root / "other", [ecosystem], {"python": ready.index.egress()})

    def attempt() -> None:
        with deps.prepare(ready.sandboxes, MapSource(files), [ENV]):
            pass

    for _ in range(2):
        with pytest.raises(DependencyTimeoutError) as caught:
            attempt()
        assert caught.value.network
        assert "the packages could not be downloaded from pypi.org" in caught.value.notice()
    with pytest.raises(DependencyError, match="timed out 3 times in a row") as author:
        attempt()
    assert not isinstance(author.value, DependencyOutageError)


def test_a_wheel_that_expands_enormously_is_refused_before_the_install(
    docker_image: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import zipfile

    from deps_box import project

    from relay_controller import deps_python

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("bomb/zeros.bin", b"\0" * (40 << 20))
        archive.writestr(
            "bomb-1.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: bomb\nVersion: 1.0\n"
        )
        archive.writestr(
            "bomb-1.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr("bomb-1.0.dist-info/RECORD", "")
    name, data = "bomb-1.0-py3-none-any.whl", buffer.getvalue()
    assert len(data) < 1 << 20
    monkeypatch.setattr(deps_python, "MAX_UNPACKED", 10 << 20)
    ran: list[str] = []
    real = deps_build.Builder._install

    def spy(self: deps_build.Builder, *args: object) -> None:
        ran.append("install")
        real(self, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(deps_build.Builder, "_install", spy)
    with box(docker_image, tmp_path, indexed((name, data))) as ready:
        error, _ = refused_with(ready, project(bomb=(name, data)))
    assert "unpack to over 10 MiB" in str(error)
    assert "bomb-1.0-py3-none-any.whl" in str(error)
    assert ran == []
