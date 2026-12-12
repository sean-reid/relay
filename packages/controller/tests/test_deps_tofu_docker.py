"""The tofu ecosystem through the real proxy and the real sandbox against a local registry, and with
RELAY_REAL_TOFU_REGISTRY=1 against the real one, which downloads about 6 MB."""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from deps_support import MapSource
from sandbox_fixtures import leftovers, remove_leftovers
from tofu_registry import GITHUB, REGISTRY, STRANGER, registry
from tofu_support import (
    MIRROR_CONFIG,
    NULL_RESOURCE,
    REAL,
    TOFU,
    fake_lock,
    fake_package,
    null_lock,
)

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


@REAL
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


@REAL
def test_a_real_lock_whose_hashes_do_not_match_the_package_is_refused_before_anything_installs(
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
    source = MapSource({LOCK: fake_lock()}, directories=(".tofu-mirror",))
    with deps.prepare(Sandboxes(), source, [TOFU]) as found:
        assert found == {}
    assert said
    assert ".tofu-mirror is committed" in said[0]


def run_init(
    tmp_path: Path, sandboxes: Sandboxes, installed: object, lock: bytes
) -> tuple[int | None, str]:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "main.tf").write_text(MIRROR_CONFIG + NULL_RESOURCE)
    (tree / LOCK).write_bytes(lock)
    (tmp_path / "out").mkdir()
    log = tmp_path / "log"
    script = (
        "python -c \"import socket; socket.create_connection(('registry.opentofu.org', 443), 5)\" "
        "2>/dev/null && exit 9; cp .terraform.lock.hcl /tmp/before; "
        "tofu init -backend=false -input=false && cmp .terraform.lock.hcl /tmp/before"
    )
    status = (
        sandboxes.get(TOFU)
        .with_dependencies(installed)  # type: ignore[arg-type]
        .run(
            ["sh", "-c", script],
            tree,
            env={},
            files={},
            out=tmp_path / "out",
            gateway_port=None,
            timeout_seconds=300,
            log=log,
        )
    )
    return status, log.read_text()


def prepare(tmp_path: Path, served: object, lock: bytes):  # type: ignore[no-untyped-def]
    deps = Dependencies(tmp_path / "cache", egress={"tofu": served.egress()})  # type: ignore[attr-defined]
    return deps.prepare(Sandboxes(), MapSource({LOCK: lock}), [TOFU])


@pytest.mark.parametrize("relative", [False, True], ids=["redirected", "relative-url"])
def test_a_package_downloads_through_the_redirect_is_checked_and_inits_offline(
    tmp_path: Path, relative: bool
) -> None:
    package = fake_package()
    with registry(tmp_path / "srv", package) as served:
        served.relative = relative
        with prepare(tmp_path, served, fake_lock(package)) as found:
            installed = found[TOFU]
            assert installed.count == 1
            names = sorted(p.name for p in (installed.path / "mirror").rglob("*.zip"))
            assert len(names) == 1
            assert (
                installed.path / "mirror" / REGISTRY / "hashicorp" / "null" / names[0]
            ).read_bytes() == package
            assert (installed.path / "tofu.tfrc").is_file()
            status, log = run_init(tmp_path, Sandboxes(), installed, fake_lock(package))
        assert status == 0, log
        seen = {item.split("/")[0] for item in served.served}
        assert seen == (
            {REGISTRY} if relative else {REGISTRY, GITHUB, "release-assets.githubusercontent.com"}
        )


def test_a_lock_whose_hashes_do_not_match_the_downloaded_package_installs_nothing(
    tmp_path: Path,
) -> None:
    package = fake_package()
    wrong = (
        'provider "registry.opentofu.org/hashicorp/null" {\n  version = "3.3.2"\n  hashes = [\n'
        '    "h1:' + "A" * 43 + '=",\n    "zh:' + "0" * 64 + '",\n  ]\n}\n'
    ).encode()
    with (
        registry(tmp_path / "srv", package) as served,
        pytest.raises(DependencyError, match=r"does not match any hash in \.terraform\.lock\.hcl"),
        prepare(tmp_path, served, wrong),
    ):
        pass
    assert not list((tmp_path / "cache").rglob("*.zip"))


def test_a_lock_made_on_a_mac_asks_for_the_linux_platforms(tmp_path: Path) -> None:
    package = fake_package()
    darwin = (
        'provider "registry.opentofu.org/hashicorp/null" {\n  version = "3.3.2"\n'
        '  hashes = [\n    "h1:' + "A" * 43 + '=",\n  ]\n}\n'
    ).encode()
    with (
        registry(tmp_path / "srv", package) as served,
        pytest.raises(
            DependencyError,
            match=r"the lock records no hash for linux_\w+; run `tofu providers lock",
        ),
        prepare(tmp_path, served, darwin),
    ):
        pass


def test_a_package_that_does_not_match_the_registrys_checksum_is_refused(tmp_path: Path) -> None:
    package = fake_package()
    with (
        registry(tmp_path / "srv", package, shasum="0" * 64) as served,
        pytest.raises(DependencyError, match="does not match the checksum its registry gave"),
        prepare(tmp_path, served, fake_lock(package)),
    ):
        pass


def test_a_redirect_to_a_host_off_the_list_is_refused_by_the_proxy(tmp_path: Path) -> None:
    package = fake_package()
    with registry(tmp_path / "srv", package) as served:
        served.redirect_to = STRANGER
        with (
            pytest.raises(DependencyError, match="host the proxy refused"),
            prepare(tmp_path, served, fake_lock(package)),
        ):
            pass
        assert not any(item.startswith(STRANGER) for item in served.served)
