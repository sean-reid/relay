"""Crates installed from a Cargo.lock into real containers, from a stand-in for static.crates.io
through the proxy: what is mounted, what runs, and what the cache does."""

import tarfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from check_support import definition
from crates_box import ENV, Box, Crate, box, crate, lock, project
from sandbox_fixtures import leftovers, remove_leftovers

from relay_controller import deps_crates
from relay_controller.checks import run_check
from relay_controller.container_checks import ContainerRunner
from relay_controller.deps_build import Builder
from relay_controller.deps_types import DependencyError, DependencyOutageError, Step
from relay_domain.acceptance import CheckOutcome

pytestmark = pytest.mark.docker

DEMO = crate("demo-dep", needs=("leaf",))
LEAF = crate("leaf", "1.2.0", answer=7)
TEST = definition("cargo", "test", environment=ENV, timeout_seconds=300)


@pytest.fixture(autouse=True)
def clean() -> Iterator[None]:
    before = set(leftovers())
    yield
    found = [item for item in leftovers() if item not in before]
    remove_leftovers()
    assert found == []


@pytest.fixture
def one(tmp_path: Path) -> Iterator[tuple[Box, dict[str, bytes]]]:
    with box(tmp_path, (DEMO, LEAF)) as ready:
        yield ready, project(DEMO, LEAF, needs=("demo-dep",))


def test_an_attempt_and_a_check_build_and_test_on_the_same_install(
    one: tuple[Box, dict[str, bytes]], tmp_path: Path
) -> None:
    ready, files = one
    run_dir = tmp_path / "runs"
    run_dir.mkdir()
    tree = tmp_path / "check-tree"
    tree.mkdir()
    for name, data in files.items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_bytes(data)
    with ready.prepare(files) as found:
        installed = found[ENV]
        log = ready.run(
            found[ENV], "cargo test 2>&1 | grep -E 'test result|error'; echo PATH=$PATH", files
        )
        record = run_check(
            TEST,
            tree,
            "b" * 40,
            run_dir,
            "evidence",
            ContainerRunner(ready.sandboxes).bound(found),
        )
    text = (run_dir / "evidence" / "unit.log").read_bytes().decode()
    assert "test result: ok. 1 passed" in log
    assert not log.split("PATH=")[1].startswith(":")
    assert record.outcome is CheckOutcome.PASSED
    assert text.startswith(installed.line() + "\n")
    assert installed.count == 2
    assert sorted(ready.served.paths) == [
        "/crates/demo-dep/demo-dep-1.0.0.crate",
        "/crates/leaf/leaf-1.2.0.crate",
    ]


def test_the_install_is_read_only_and_cargo_writes_only_to_the_sandbox(
    one: tuple[Box, dict[str, bytes]],
) -> None:
    ready, files = one
    with ready.prepare(files) as found:
        before = ready.deps.cache.read(found[ENV].key)
        log = ready.run(
            found[ENV],
            "touch /.cargo/new 2>&1; echo x >> /.cargo/vendor/leaf-1.2.0/src/lib.rs 2>&1; "
            "rm -rf /.cargo/vendor 2>&1; cargo build 2>&1 | tail -1; ls /home/sandbox/.cargo",
            files,
        )
        after = ready.deps.cache.read(found[ENV].key)
    assert log.count("Read-only file system") >= 3
    assert "Finished" in log
    assert before == after


def test_the_crates_are_the_same_whatever_an_attempt_writes_to_the_lock(
    one: tuple[Box, dict[str, bytes]], tmp_path: Path
) -> None:
    ready, files = one
    with ready.prepare(files) as found:
        log = ready.run(
            found[ENV],
            "printf 'garbage' > Cargo.lock; printf '[package]' > Cargo.toml; "
            "mkdir -p .cargo; printf '[source.crates-io]\\nreplace-with = \"x\"\\n' "
            "> .cargo/config.toml; cargo build 2>&1 | tail -3",
            files,
        )
    assert "Finished" not in log
    with ready.prepare(files) as again:
        assert again[ENV].key == found[ENV].key
    assert len(list((tmp_path / "cache" / "entries").iterdir())) == 1


def test_a_second_run_uses_the_cache_and_downloads_nothing(
    one: tuple[Box, dict[str, bytes]],
) -> None:
    ready, files = one
    with ready.prepare(files) as first:
        count = len(ready.served.paths)
        with ready.prepare(files) as second:
            assert second[ENV].path == first[ENV].path
    assert count == len(ready.served.paths) == 2


def test_a_committed_vendor_directory_with_its_config_works_as_it_does_today(
    tmp_path: Path,
) -> None:
    with box(tmp_path, (DEMO, LEAF)) as ready:
        files = project(DEMO, LEAF, needs=("demo-dep",))
        vendor = tmp_path / "committed"
        vendor.mkdir()
        listing = tmp_path / "list"
        listing.write_text(
            "".join(f"{c.name} {c.version} sha256:{c.digest}\n" for c in (DEMO, LEAF))
        )
        crates = tmp_path / "crates"
        crates.mkdir()
        for item in (DEMO, LEAF):
            (crates / item.file).write_bytes(item.data)
        assert deps_crates.install(str(listing), str(crates), str(vendor)) == 0
        for path in sorted((vendor / "vendor").rglob("*")):
            if path.is_file():
                files[f"vendor/{path.relative_to(vendor / 'vendor')}"] = path.read_bytes()
        files[".cargo/config.toml"] = (
            b'[source.crates-io]\nreplace-with = "vendored"\n'
            b'[source.vendored]\ndirectory = "vendor"\n'
        )
        with ready.prepare(files, directories=("vendor",)) as found:
            assert found == {}
            log = ready.run(None, "cargo test 2>&1 | grep -E 'test result|error'", files)
        assert ready.served.paths == []
    assert "test result: ok. 1 passed" in log


def test_a_repository_with_no_packages_is_unchanged(tmp_path: Path) -> None:
    files = {
        "Cargo.toml": b'[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n',
        "Cargo.lock": lock(),
        "src/lib.rs": b"#[test]\nfn t() { assert_eq!(1 + 1, 2); }\n",
    }
    with box(tmp_path, ()) as ready, ready.prepare(files) as found:
        assert found == {}
        log = ready.run(None, "cargo test 2>&1 | grep -E 'test result|error'", files)
        assert ready.served.paths == []
    assert "test result: ok. 1 passed" in log


def test_a_repository_with_no_lock_is_unchanged(tmp_path: Path) -> None:
    files = {
        "Cargo.toml": b'[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": b"#[test]\nfn t() {}\n",
    }
    with box(tmp_path, ()) as ready, ready.prepare(files) as found:
        assert found == {}
        assert ready.served.paths == []


@pytest.mark.parametrize("flipped", ["demo-dep", "leaf"])
def test_a_crate_that_differs_from_the_lock_is_refused_by_name_and_nothing_is_kept(
    one: tuple[Box, dict[str, bytes]], tmp_path: Path, flipped: str
) -> None:
    ready, files = one
    ready.served.tampered.add(flipped)
    version = {"demo-dep": "1.0.0", "leaf": "1.2.0"}[flipped]
    with (
        pytest.raises(DependencyError, match=rf"{flipped} {version} does not match the checksum"),
        ready.prepare(files),
    ):
        pass
    entries = tmp_path / "cache" / "entries"
    assert not entries.exists() or list(entries.iterdir()) == []


def test_a_crate_the_registry_does_not_have_is_refused_by_name(
    tmp_path: Path,
) -> None:
    with box(tmp_path, (LEAF,)) as ready:
        files = project(DEMO, LEAF, needs=("demo-dep",))
        with (
            pytest.raises(DependencyError, match=r"demo-dep 1\.0\.0 is not on crates\.io"),
            ready.prepare(files),
        ):
            pass


def test_a_registry_that_is_away_is_an_outage_and_not_the_authors_fault(
    one: tuple[Box, dict[str, bytes]],
) -> None:
    ready, files = one
    ready.served.status = 503
    with pytest.raises(DependencyOutageError, match="503"), ready.prepare(files):
        pass


def hostile(**entry: tarfile.TarInfo) -> Crate:
    return crate("evil", entries={k.replace("__", "/"): v for k, v in entry.items()})


def test_a_crate_with_a_link_in_it_is_refused_by_name_before_anything_is_mounted(
    tmp_path: Path,
) -> None:
    link = tarfile.TarInfo("evil-1.0.0/src/link")
    link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
    bad = hostile(src__link=link)
    with box(tmp_path, (bad,)) as ready:
        files = project(bad)
        with (
            pytest.raises(DependencyError, match=r"evil 1\.0\.0 has .*link.*not a file"),
            ready.prepare(files),
        ):
            pass
        assert not any((tmp_path / "cache").rglob("passwd"))


def test_a_crate_with_a_path_outside_itself_cannot_write_beside_the_install(
    tmp_path: Path,
) -> None:
    info = tarfile.TarInfo("evil-1.0.0/../../escaped")
    bad = crate("evil", entries={"../../escaped": info})
    with box(tmp_path, (bad,)) as ready:
        with (
            pytest.raises(DependencyError, match=r"outside evil-1\.0\.0"),
            ready.prepare(project(bad)),
        ):
            pass
        assert not any(tmp_path.rglob("escaped"))


def test_a_workspace_with_a_path_dependency_inside_the_repository_builds_and_tests(
    tmp_path: Path,
) -> None:
    with box(tmp_path, (DEMO, LEAF)) as ready:
        files = project(DEMO, LEAF, needs=("demo-dep",))
        files["Cargo.toml"] += (
            b'inner = { path = "crates/inner" }\n[workspace]\nmembers = ["crates/inner"]\n'
        )
        files["Cargo.lock"] = (
            files["Cargo.lock"].replace(
                b'dependencies = ["demo-dep"]', b'dependencies = ["demo-dep", "inner"]', 1
            )
            + b'\n[[package]]\nname = "inner"\nversion = "0.1.0"\ndependencies = ["leaf"]\n'
        )
        files["crates/inner/Cargo.toml"] = (
            b'[package]\nname = "inner"\nversion = "0.1.0"\nedition = "2021"\n'
            b'[dependencies]\nleaf = "1"\n'
        )
        files["crates/inner/src/lib.rs"] = (
            b"pub fn seven() -> u32 { leaf::answer() }\n"
            b"#[test]\nfn is_seven() { assert_eq!(seven(), 7); }\n"
        )
        files["src/lib.rs"] += b"#[test]\nfn path_dep() { assert_eq!(inner::seven(), 7); }\n"
        with ready.prepare(files) as found:
            log = ready.run(found[ENV], "cargo test --workspace 2>&1 | grep 'test result'", files)
    assert log.count("test result: ok") >= 2
    assert sorted(ready.served.paths) == [
        "/crates/demo-dep/demo-dep-1.0.0.crate",
        "/crates/leaf/leaf-1.2.0.crate",
    ]


def test_a_repo_cargo_config_never_reaches_the_fetch_or_install_and_its_wrapper_runs_in_the_attempt(
    one: tuple[Box, dict[str, bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    ready, files = one
    files[".cargo/config.toml"] = (
        b'[build]\nrustc-wrapper = "/work/tools/wrap.sh"\n'
        b'[target.aarch64-unknown-linux-gnu]\nlinker = "cc"\n'
    )
    files["tools/wrap.sh"] = b'#!/bin/sh\necho ran >> /tmp/wrapper.log\nexec "$@"\n'
    seen: list[tuple[str, Step, tuple[str, ...]]] = []
    original = Builder._run

    def watch(self: Builder, phase: str, step, mounts, *rest, **more):  # type: ignore[no-untyped-def]
        seen.append((phase, step, tuple(m.target for m in mounts)))
        return original(self, phase, step, mounts, *rest, **more)

    monkeypatch.setattr(Builder, "_run", watch)
    with ready.prepare(files) as found:
        log = ready.run(
            found[ENV],
            "chmod +x tools/wrap.sh; cargo test 2>&1 | grep 'test result'; "
            "echo wrapper=$(wc -l < /tmp/wrapper.log)",
            files,
        )
    phases = {phase for phase, _, _ in seen}
    assert {"the fetch", "the install"} <= phases
    for _phase, step, destinations in seen:
        assert sorted(step.files) == ["crates.txt", "deps_crates.py"]
        assert step.argv[:2] == ("python", "-I")
        assert not any(d.startswith("/work") for d in destinations)
        every = b"".join(step.files.values()) + repr((step.argv, dict(step.env))).encode()
        assert b"wrap.sh" not in every
        assert b"rustc-wrapper" not in every
    assert "test result: ok" in log
    assert int(log.split("wrapper=")[1]) > 0


def test_a_build_script_that_needs_a_system_library_fails_in_the_attempt_with_cargos_message(
    tmp_path: Path,
) -> None:
    needing = crate(
        "needs-lib",
        build='fn main() { println!("cargo:rustc-link-lib=nosuchlib"); }\n',
    )
    with box(tmp_path, (needing,)) as ready:
        files = project(needing)
        files["src/lib.rs"] = b"pub fn f() { needs_lib::answer(); }\n"
        with ready.prepare(files) as found:
            log = ready.run(found[ENV], "cargo test 2>&1 | tail -12", files)
    assert "unable to find library -lnosuchlib" in log or "cannot find -lnosuchlib" in log
