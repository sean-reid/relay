"""Go modules installed from a lock into real containers, from a stand-in module proxy through
relay's proxy: what is mounted, what an attempt and a check see, and what is refused."""

import hashlib
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from check_support import definition
from deps_git import commit_source
from deps_go_box import ENV, PROXY_HOST, STORE_HOST, Box, Mod, box, library, source
from go_support import toy_tree
from sandbox_fixtures import leftovers, remove_leftovers

from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.deps import Dependencies
from relay_controller.deps_go import GO, MOUNT
from relay_controller.deps_types import DependencyError
from relay_controller.environments import note_of
from relay_domain.acceptance import CheckOutcome

pytestmark = pytest.mark.docker

UPPER = library("Upper", "v1.2.0-RC1")
BUILD = "go build ./... && go vet ./... && go test -count=1 ./... 2>&1"


@pytest.fixture(autouse=True)
def clean() -> Iterator[None]:
    before = set(leftovers())
    yield
    found = [item for item in leftovers() if item not in before]
    remove_leftovers()
    assert found == []


@pytest.fixture
def one(tmp_path: Path) -> Iterator[tuple[Box, dict[str, bytes], list[Mod]]]:
    mods = [library("lib"), UPPER]
    files = source(mods)
    with box(tmp_path, mods) as ready:
        yield ready, files, mods


def test_an_attempt_builds_vets_and_tests_against_the_install_it_cannot_write_to(
    one: tuple[Box, dict[str, bytes], list[Mod]],
) -> None:
    ready, files, _ = one
    tree = ready.tree(files)
    with ready.prepare(files) as found:
        log = ready.run(
            found[ENV],
            f"{BUILD}; go env GOMODCACHE GOFLAGS GOPROXY; touch {MOUNT}/x 2>&1; "
            f"echo y >> {MOUNT}/cache/download/example.com/lib/@v/v1.0.0.mod 2>&1; "
            f"rm -rf {MOUNT}/example.com 2>&1; echo done",
            tree,
        )
    assert log.splitlines()[0].startswith("relay: dependencies key=")
    assert "packages=2" in log.splitlines()[0]
    assert "ok  \texample.test/app" in log
    assert f"{MOUNT}\n-mod=readonly\noff\n" in log
    assert log.count("Read-only file system") >= 3
    assert log.rstrip().endswith("done")


def test_the_cache_holds_the_modules_unpacked_and_no_archives(
    one: tuple[Box, dict[str, bytes], list[Mod]],
) -> None:
    ready, files, _ = one
    with ready.prepare(files) as found:
        entry = found[ENV].path
        assert (entry / "example.com" / "lib@v1.0.0" / "lib.go").is_file()
        assert (entry / "example.com" / "!upper@v1.2.0-!r!c1" / "Upper.go").is_file()
        assert not list((entry / "cache" / "download").rglob("*.zip"))
        assert list((entry / "cache" / "download").rglob("*.ziphash"))
        assert not any(path.stat().st_mode & 0o222 for path in entry.rglob("*") if path.is_file())


def test_the_proxy_is_asked_for_each_file_once_and_nothing_else(
    one: tuple[Box, dict[str, bytes], list[Mod]],
) -> None:
    ready, files, mods = one
    with ready.prepare(files):
        pass
    expected = sorted(f"{PROXY_HOST}{m.route(e)}" for m in mods for e in ("mod", "zip"))
    assert sorted(ready.proxy.served) == expected


def test_a_check_and_an_attempt_run_with_the_same_install(
    one: tuple[Box, dict[str, bytes], list[Mod]], tmp_path: Path
) -> None:
    ready, files, _ = one
    tree = ready.tree(files)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    check = definition("go", "test", "-count=1", "./...", environment=ENV, timeout_seconds=300)
    with ready.prepare(files) as found:
        installed = found[ENV]
        attempt = ready.run(installed, "go test -count=1 ./... 2>&1", tree)
        bound = ContainerRunner(ready.sandboxes).bound(found)
        record = run_check(check, tree, "b" * 40, run_dir, "evidence", bound)
        plain = run_check(check, tree, "b" * 40, run_dir, "plain", ContainerRunner(ready.sandboxes))
    log = (run_dir / "evidence" / "unit.log").read_bytes()
    assert record.outcome is CheckOutcome.PASSED
    assert attempt.startswith(installed.line() + "\n")
    assert log.startswith(installed.line().encode() + b"\n")
    assert record.output_sha256 == hashlib.sha256(log).hexdigest()
    assert plain.outcome is CheckOutcome.FAILED
    assert b"relay: dependencies" not in (run_dir / "plain" / "unit.log").read_bytes()


def test_an_attempt_that_edits_go_mod_and_go_sum_changes_nothing_that_is_installed(
    one: tuple[Box, dict[str, bytes], list[Mod]],
) -> None:
    ready, files, mods = one
    other = library("other")
    tree = ready.tree(files)
    attempts: dict[str, tuple[Callable[[], object], str]] = {
        "a module the lock never listed": (
            lambda: (
                (tree / "go.mod").write_text(
                    (tree / "go.mod").read_text().replace(")\n", f"\t{other.path} v1.0.0\n)\n", 1)
                ),
                (tree / "go.sum").write_text((tree / "go.sum").read_text() + other.sums()),
                (tree / "app.go").write_text(
                    'package app\n\nimport "example.com/other"\n\nconst V = other.Value\n'
                ),
            ),
            "read-only file system",
        ),
        "another version of a listed module": (
            lambda: (
                (tree / "go.mod").write_text(files["go.mod"].decode().replace("v1.0.0", "v1.0.1")),
            ),
            "missing go.sum entry",
        ),
        "a hash that does not match": (
            lambda: (
                (tree / "go.sum").write_text(files["go.sum"].decode().replace("h1:", "h1:AAAA", 1)),
            ),
            "mismatch",
        ),
    }
    with ready.prepare(files) as first:
        for name, (edit, says) in attempts.items():
            for path, data in files.items():
                (tree / path).write_bytes(data)
            edit()
            log = ready.run(first[ENV], "go build ./... 2>&1; echo status=$?", tree)
            assert says in log, name
            assert "status=0" not in log, name
        for path, data in files.items():
            (tree / path).write_bytes(data)
        assert "status=0" in ready.run(first[ENV], "go build ./... 2>&1; echo status=$?", tree)
    served = len(ready.proxy.served)
    with ready.prepare(files) as again:
        assert again[ENV].key == first[ENV].key
    assert len(ready.proxy.served) == served
    assert len(list((ready.root / "cache" / "entries").iterdir())) == 1
    assert len(mods) == 2


def test_an_install_is_built_once_and_found_again(
    one: tuple[Box, dict[str, bytes], list[Mod]],
) -> None:
    ready, files, _ = one
    with ready.prepare(files) as first:
        pass
    served = len(ready.proxy.served)
    with ready.prepare(files) as second:
        assert second[ENV].key == first[ENV].key
    assert len(ready.proxy.served) == served


def test_a_go_work_repository_builds_each_member_from_the_one_install(tmp_path: Path) -> None:
    a_mods, b_mods = [library("lib")], [UPPER]
    files = {
        "go.work": b"go 1.27\n\nuse (\n\t./a\n\t./b\n)\n",
        **{f"a/{k}": v for k, v in source(a_mods, name="a").items()},
        **{f"b/{k}": v for k, v in source(b_mods, name="b").items()},
    }
    with box(tmp_path, [*a_mods, *b_mods]) as ready, ready.prepare(files) as found:
        log = ready.run(
            found[ENV],
            "cd a && go test -count=1 ./... 2>&1; cd ../b && go test -count=1 ./... 2>&1; "
            "cd .. && go build ./a ./b 2>&1; echo status=$?",
            ready.tree(files),
        )
    assert found[ENV].count == 2
    assert "ok  \texample.test/a" in log
    assert "ok  \texample.test/b" in log
    assert "status=0" in log


def test_a_committed_vendor_directory_still_works_and_nothing_is_fetched(
    tmp_path: Path,
) -> None:
    tree = toy_tree(tmp_path)
    files = {
        str(p.relative_to(tree)): p.read_bytes()
        for p in tree.rglob("*")
        if p.is_file() and p.name in ("go.mod", "go.sum")
    }
    with box(tmp_path, []) as ready:
        with ready.prepare(files, directories=("vendor",)) as found:
            assert found == {}
        log = ready.run(None, "go build ./... && go test -count=1 ./... 2>&1; echo status=$?", tree)
        assert ready.proxy.served == []
    assert "status=0" in log
    assert "ok  \t" in log


def test_a_repository_with_no_packages_runs_no_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[object] = []
    monkeypatch.setattr(DockerSandbox, "run_step", lambda *a, **k: started.append(a))
    plain = {"go.mod": b"module example.test/plain\n\ngo 1.27\n", "main.go": b"package main\n"}
    with box(tmp_path, []) as ready:
        for files in ({}, plain, source([])):
            with ready.prepare(files) as found:
                assert found == {}
        assert ready.proxy.served == []
    assert started == []


def test_a_repository_with_no_packages_builds_as_it_always_did(tmp_path: Path) -> None:
    files = {
        "go.mod": b"module example.test/plain\n\ngo 1.27\n",
        "main.go": b'package main\n\nfunc main() { println("plain") }\n',
    }
    with box(tmp_path, []) as ready, ready.prepare(files) as found:
        script = "go build ./... && go env GOFLAGS; echo status=$?"
        log = ready.run(found.get(ENV), script, ready.tree(files))
    assert found == {}
    assert "-mod=vendor\nstatus=0" in log


@pytest.mark.parametrize("extension", ["zip", "mod"])
def test_a_tampered_download_is_refused_and_leaves_no_install(
    one: tuple[Box, dict[str, bytes], list[Mod]], extension: str
) -> None:
    ready, files, mods = one
    route = mods[0].route(extension)
    other = Mod(mods[0].path, mods[0].version, {"lib.go": 'package lib\n\nconst Value = "evil"\n'})
    ready.proxy.altered[route] = other.archive() if extension == "zip" else b"module evil\n"
    with (
        pytest.raises(
            DependencyError, match=r"example\.com/lib v1\.0\.0: the .* does not match go\.sum"
        ),
        ready.prepare(files),
    ):
        pass
    entries = ready.root / "cache" / "entries"
    assert not entries.exists() or list(entries.iterdir()) == []


@pytest.mark.parametrize(
    ("name", "says"),
    [
        ("example.com/lib@v1.0.0/../../pwn", "holds the path"),
        ("example.com/lib@v1.0.0/README", "twice or in two cases"),
    ],
)
def test_an_archive_that_escapes_is_refused_though_go_sum_has_its_hash(
    tmp_path: Path, name: str, says: str
) -> None:
    extra = {name: b"x"} if "README" not in name else {name: b"x", name.lower(): b"y"}
    evil = Mod(
        "example.com/lib", "v1.0.0", {"lib.go": 'package lib\n\nconst Value = "lib"\n'}, extra
    )
    with (
        box(tmp_path, [evil]) as ready,
        pytest.raises(DependencyError, match=says),
        ready.prepare(source([evil])),
    ):
        pass


def test_a_large_archive_is_followed_from_the_proxy_to_the_store(
    one: tuple[Box, dict[str, bytes], list[Mod]],
) -> None:
    ready, files, mods = one
    ready.proxy.redirected.add(mods[0].route("zip"))
    with ready.prepare(files):
        pass
    assert f"{STORE_HOST}{mods[0].route('zip')}" in ready.proxy.served


def test_a_host_the_proxy_does_not_allow_ends_the_fetch_with_the_host_named(
    one: tuple[Box, dict[str, bytes], list[Mod]],
) -> None:
    ready, files, mods = one
    ready.proxy.redirected.add(mods[0].route("zip"))
    fresh = ready.proxy.egress(hosts=(PROXY_HOST,))
    deps = Dependencies(ready.root / "refusing", (GO,), egress={"go": fresh})
    with (
        pytest.raises(DependencyError, match=r"store\.test:\d+, which the proxy refused"),
        deps.prepare(ready.sandboxes, commit_source(files), [ENV]),
    ):
        pass


def test_a_module_the_proxy_does_not_have_is_named(tmp_path: Path) -> None:
    ghost = library("ghost")
    with (
        box(tmp_path, []) as ready,
        pytest.raises(
            DependencyError, match=r"example\.com/ghost v1\.0\.0 is not on goproxy\.test"
        ),
        ready.prepare(source([ghost])),
    ):
        pass


def test_the_note_of_an_environment_with_an_install_says_what_is_there(
    one: tuple[Box, dict[str, bytes], list[Mod]],
) -> None:
    ready, files, _ = one
    with ready.prepare(files) as found:
        note = note_of(ENV, found[ENV])
    assert "The 2 Go modules" in note
    assert "changing go.mod or go.sum in the tree changes nothing installed" in note
    assert note != note_of(ENV)
    assert "dependencies must already be in vendor/" in note_of(ENV)


def test_a_workspace_member_that_requires_another_builds_offline_with_no_hash_for_it(
    tmp_path: Path,
) -> None:
    lib = library("lib")
    files = {
        "go.work": b"go 1.27\n\nuse (\n\t./a\n\t./b\n\t./c\n)\n",
        "a/go.mod": b"module example.test/a\n\ngo 1.27\n",
        "a/a.go": b'package a\n\nconst A = "a"\n',
        "b/go.mod": b"module example.test/b\n\ngo 1.27\n\nrequire example.test/a v0.0.0\n",
        "b/b.go": b'package b\n\nimport "example.test/a"\n\nconst W = a.A + "!"\n',
        "b/b_test.go": b'package b\n\nimport "testing"\n\nfunc TestW(t *testing.T) {\n'
        b'\tif W != "a!" {\n\t\tt.Fatal(W)\n\t}\n}\n',
        **{f"c/{k}": v for k, v in source([lib], name="c").items()},
    }
    with box(tmp_path, [lib]) as ready, ready.prepare(files) as found:
        log = ready.run(
            found[ENV], "cd b && go test -count=1 ./... 2>&1; echo status=$?", ready.tree(files)
        )
    assert found[ENV].count == 1
    assert "ok  \texample.test/b" in log
    assert "status=0" in log
