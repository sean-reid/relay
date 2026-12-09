"""The rust ecosystem against the real crates.io. It downloads about a megabyte, so it runs only
with RELAY_CRATES_IO_TESTS=1."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from crates_box import ENV
from deps_support import MapSource
from sandbox_fixtures import leftovers, remove_leftovers

from relay_controller.deps import Dependencies
from relay_controller.environments import Sandboxes

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(
        os.environ.get("RELAY_CRATES_IO_TESTS") != "1", reason="set RELAY_CRATES_IO_TESTS=1"
    ),
]

TOY = Path(__file__).parent / "support" / "crates_io_toy"


@pytest.fixture(autouse=True)
def clean() -> Iterator[None]:
    before = set(leftovers())
    yield
    found = [item for item in leftovers() if item not in before]
    remove_leftovers()
    assert found == []


def test_the_crates_of_a_real_lock_download_from_crates_io_and_build_offline(
    tmp_path: Path,
) -> None:
    files = {str(p.relative_to(TOY)): p.read_bytes() for p in TOY.rglob("*") if p.is_file()}
    sandboxes = Sandboxes()
    with Dependencies(tmp_path / "cache").prepare(sandboxes, MapSource(files), [ENV]) as found:
        assert found[ENV].count == 11
        tree = tmp_path / "tree"
        tree.mkdir()
        for name, data in files.items():
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            (tree / name).write_bytes(data)
        (tmp_path / "out").mkdir()
        log = tmp_path / "log"
        sandboxes.get(ENV).with_dependencies(found[ENV]).run(
            ["sh", "-c", "cargo test 2>&1 | tail -3"],
            tree,
            env={},
            files={},
            out=tmp_path / "out",
            gateway_port=None,
            timeout_seconds=300,
            log=log,
        )
    assert "test result: ok. 1 passed" in log.read_text()
