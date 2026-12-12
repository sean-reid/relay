"""The tofu ecosystem against the real registry: the locked provider downloads, is checked against
the lock, and tofu init reads it offline in the real sandbox. It downloads about 6 MB."""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from deps_support import MapSource
from sandbox_fixtures import leftovers, remove_leftovers
from tofu_support import MIRROR_CONFIG, TOFU, null_lock

from relay_controller.deps import Dependencies
from relay_controller.deps_tofu import LOCK, package_hashes
from relay_controller.deps_types import DependencyError
from relay_controller.environments import Sandboxes

pytestmark = pytest.mark.docker

TEST = (
    'mock_provider "null" {}\n\nrun "marker" {\n  command = plan\n\n  assert {\n'
    '    condition     = null_resource.marker.triggers.a == "b"\n'
    '    error_message = "the marker lost its trigger"\n  }\n}\n'
)
MODULE = (
    MIRROR_CONFIG + 'resource "null_resource" "marker" {\n  triggers = {\n    a = "b"\n  }\n}\n'
)


@pytest.fixture(autouse=True)
def clean() -> Iterator[None]:
    before = set(leftovers())
    yield
    found = [item for item in leftovers() if item not in before]
    remove_leftovers()
    assert found == []


def project(tmp_path: Path, lock: bytes) -> Path:
    tree = tmp_path / "tree"
    (tree / "tests").mkdir(parents=True)
    (tree / "main.tf").write_text(MODULE)
    (tree / "tests" / "marker.tftest.hcl").write_text(TEST)
    (tree / LOCK).write_bytes(lock)
    return tree


def test_the_locked_provider_downloads_checks_against_the_lock_and_inits_offline(
    tmp_path: Path,
) -> None:
    lock = null_lock()
    sandboxes = Sandboxes()
    with Dependencies(tmp_path / "cache").prepare(
        sandboxes, MapSource({LOCK: lock}), [TOFU]
    ) as found:
        installed = found[TOFU]
        assert installed.count == 1
        packages = sorted((installed.path / "mirror").rglob("*.zip"))
        assert [p.relative_to(installed.path / "mirror").parts[:3] for p in packages] == [
            ("registry.opentofu.org", "hashicorp", "null")
        ]
        recorded = set(re.findall(r'"((?:h1|zh):[^"]+)"', lock.decode()))
        assert set(package_hashes(packages[0])) <= recorded
        tree = project(tmp_path, lock)
        (tmp_path / "out").mkdir()
        log = tmp_path / "log"
        script = (
            "python -c \"import socket; socket.create_connection(('registry.opentofu.org', 443), 5)\""
            " 2>/dev/null && exit 9; "
            "tofu init -backend=false -input=false && cmp .terraform.lock.hcl /tmp/before && "
            "tofu validate && tofu test"
        )
        status = (
            sandboxes.get(TOFU)
            .with_dependencies(installed)
            .run(
                ["sh", "-c", f"cp {LOCK} /tmp/before; {script}"],
                tree,
                env={},
                files={},
                out=tmp_path / "out",
                gateway_port=None,
                timeout_seconds=300,
                log=log,
            )
        )
    assert status == 0, log.read_text()
    assert "1 passed, 0 failed" in log.read_text()


def corrupt(lock: bytes) -> bytes:
    return re.sub(rb'"(h1|zh):([0-9a-f]|[A-Za-z0-9+/])', rb'"\1:0', lock)


def test_a_lock_whose_hashes_do_not_match_the_package_is_refused_before_anything_installs(
    tmp_path: Path,
) -> None:
    lock = corrupt(null_lock())
    assert lock != null_lock()
    deps = Dependencies(tmp_path / "cache")
    with (
        pytest.raises(DependencyError, match=r"does not match any hash in \.terraform\.lock\.hcl"),
        deps.prepare(Sandboxes(), MapSource({LOCK: lock}), [TOFU]),
    ):
        pass
    assert not list((tmp_path / "cache").rglob("*.zip"))


def test_a_committed_mirror_is_used_as_it_is_and_nothing_is_downloaded(tmp_path: Path) -> None:
    said: list[str] = []
    deps = Dependencies(tmp_path / "cache", say=said.append)
    source = MapSource({LOCK: null_lock()}, directories=(".tofu-mirror",))
    with deps.prepare(Sandboxes(), source, [TOFU]) as found:
        assert found == {}
    assert said
    assert ".tofu-mirror is committed" in said[0]
