"""Dependencies installed from a lock into real containers, from a stand-in index through the
proxy: what is mounted, what runs, and what the cache does."""

import contextlib
import hashlib
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from check_support import definition
from deps_box import ENV, Box, box, indexed, project, simple
from deps_support import PYPROJECT, MapSource, lock, wheel
from sandbox_fixtures import leftovers, remove_leftovers

from relay_controller.checks import run_check
from relay_controller.container_checks import ContainerRunner
from relay_controller.deps_cache import TREE
from relay_controller.deps_python import PYTHON, VENV
from relay_controller.environments import note_of
from relay_domain.acceptance import CheckOutcome

pytestmark = pytest.mark.docker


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


def test_an_install_is_mounted_read_only_and_its_programs_come_first(
    one: tuple[Box, dict[str, bytes]],
) -> None:
    ready, files = one
    with ready.prepare(files) as found:
        log = ready.run(
            found[ENV],
            "which python pytest; python -c 'import relaytest_pkg as m; print(m.VALUE)'; "
            "pytest --version; echo $VIRTUAL_ENV; echo $PATH",
        )
    assert f"{VENV}/bin/python" in log
    assert f"{VENV}/bin/pytest" in log
    assert "relaytest_pkg" in log
    assert "pytest 9.2.0" in log
    assert f"{VENV}/bin:/usr/local/bin" in log
    assert log.splitlines()[0].startswith("relay: dependencies key=")


def test_the_environment_holds_only_what_the_lock_lists(one: tuple[Box, dict[str, bytes]]) -> None:
    ready, files = one
    with ready.prepare(files) as found:
        log = ready.run(
            found[ENV],
            "python -c 'import claude_agent_sdk' 2>&1 | tail -1; "
            "python -c 'import pluggy; print(pluggy.__file__)'; "
            "python -c 'import sys; print(sys.prefix, sys.path)'",
        )
    assert "ModuleNotFoundError: No module named 'claude_agent_sdk'" in log
    assert f"{VENV}/lib/python3.12/site-packages/pluggy" in log
    assert "/usr/local/lib/python3.12/site-packages" not in log


def test_a_sandbox_cannot_write_to_the_install(one: tuple[Box, dict[str, bytes]]) -> None:
    ready, files = one
    with ready.prepare(files) as found:
        entry = found[ENV].path
        before = ready.deps.cache.read(found[ENV].key)
        log = ready.run(
            found[ENV],
            f"touch {VENV}/new 2>&1; "
            f"echo x >> {VENV}/lib/python3.12/site-packages/relaytest_pkg/__init__.py 2>&1; "
            f"rm -rf {VENV}/bin 2>&1; chmod 777 {VENV} 2>&1; "
            f"mount -o remount,rw {VENV} 2>&1; echo done",
        )
        after = ready.deps.cache.read(found[ENV].key)
    assert log.count("Read-only file system") >= 3
    assert before == after
    assert (entry / "bin" / "python").is_symlink()
    assert "VALUE" in (entry / "lib/python3.12/site-packages/relaytest_pkg/__init__.py").read_text()


def test_the_packages_are_the_same_whatever_an_attempt_writes_to_the_lock(
    one: tuple[Box, dict[str, bytes]], tmp_path: Path
) -> None:
    ready, files = one
    tree = tmp_path / "attempt"
    tree.mkdir()
    for name, data in files.items():
        (tree / name).write_bytes(data)
    with ready.prepare(files) as found:
        log = ready.run(
            found[ENV],
            "printf 'garbage' > uv.lock; printf '[project]' > pyproject.toml; "
            "echo 'evil==1 --hash=sha256:00' > requirements.txt; "
            "python -c 'import relaytest_pkg; print(1)'; python -c 'import evil' 2>&1 | tail -1",
            tree,
        )
    assert "ModuleNotFoundError: No module named 'evil'" in log
    assert (tree / "uv.lock").read_text() == "garbage"
    with ready.prepare(files) as again:
        assert again[ENV].key == found[ENV].key
    assert len(list((tmp_path / "cache" / "entries").iterdir())) == 1


def test_the_pth_file_of_a_package_runs_in_the_project_python_and_not_in_the_runner(
    docker_image: str, tmp_path: Path
) -> None:
    marker = "import os; open('/tmp/pth-ran', 'w').write('1')"
    built = wheel(
        "evilpkg",
        files={
            "evil.pth": marker + "\n",
            "sitecustomize.py": "open('/tmp/site-ran', 'w').write('1')\n",
        },
    )
    with box(docker_image, tmp_path, indexed(built)) as ready:
        files = project(evilpkg=built)
        with ready.prepare(files) as found:
            project_python = ready.run(
                found[ENV], "python -c 'pass'; ls /tmp | sort | tr '\\n' ' '"
            )
            runner = ready.run(
                found[ENV],
                "/usr/local/bin/python -I -c 'import sys, os; print(sys.prefix, "
                'sorted(os.listdir("/tmp")))\'',
            )
    assert "pth-ran" in project_python
    assert "pth-ran" not in runner
    assert "site-ran" not in runner
    assert "/opt/relay-venv" not in runner.splitlines()[-1]


def test_nothing_runs_while_the_install_is_built(docker_image: str, tmp_path: Path) -> None:
    built = wheel(
        "evilpkg",
        files={
            "evil.pth": "import os; open('/opt/relay-venv/ran', 'w').write('1')\n",
            "sitecustomize.py": "open('/opt/relay-venv/site-ran', 'w').write('1')\n",
        },
    )
    with (
        box(docker_image, tmp_path, indexed(built)) as ready,
        ready.prepare(project(evilpkg=built)) as found,
    ):
        tree = found[ENV].path
        assert (tree / "lib/python3.12/site-packages/evil.pth").is_file()
        assert not (tree / "ran").exists()
        assert not (tree / "site-ran").exists()


def test_pytest_comes_from_the_image_when_the_lock_has_none(
    one: tuple[Box, dict[str, bytes]],
) -> None:
    ready, files = one
    with ready.prepare(files) as found:
        log = ready.run(
            found[ENV],
            "pytest --version; python -m pip --version 2>&1 | tail -1; ls $VIRTUAL_ENV/bin",
        )
    assert "pytest 9.2.0" in log
    assert "pytest" in log.split("pip")[-1]


def test_a_package_that_conflicts_with_the_added_pytest_is_a_plain_error(
    docker_image: str, tmp_path: Path
) -> None:
    from relay_controller.deps_types import DependencyError

    old = wheel("pluggy", "0.13.1")
    with box(docker_image, tmp_path, indexed(old)) as ready:
        with (
            pytest.raises(DependencyError, match=r"conflict.*pytest relay adds"),
            ready.prepare(project(pluggy=old)),
        ):
            pass
        assert not list((tmp_path / "cache" / "entries").iterdir())


def test_a_lock_with_pytest_uses_its_own(docker_image: str, tmp_path: Path) -> None:
    mine = wheel("pytest", "8.0.0")
    with (
        box(docker_image, tmp_path, indexed(mine)) as ready,
        ready.prepare(project(pytest=mine)) as found,
    ):
        assert "pytest" in ready.run(found[ENV], "python -c 'import pytest; print(pytest.VALUE)'")
        assert found[ENV].count == 1


def test_an_install_is_built_once_and_found_again(one: tuple[Box, dict[str, bytes]]) -> None:
    ready, files = one
    with ready.prepare(files) as first:
        pass
    served = len(ready.index.served)
    with ready.prepare(files) as second:
        assert second[ENV].key == first[ENV].key
    assert len(ready.index.served) == served


def test_a_damaged_entry_is_built_again(one: tuple[Box, dict[str, bytes]]) -> None:
    ready, files = one
    with ready.prepare(files) as first:
        path = first[ENV].path / "lib/python3.12/site-packages/relaytest_pkg/__init__.py"
        path.parent.chmod(0o755)
        path.chmod(0o644)
        path.write_text("VALUE = 'tampered'\n")
    served = len(ready.index.served)
    fresh = ready.another()
    with fresh.prepare(ready.sandboxes, MapSource(files), [ENV]) as second:
        log = ready.run(second[ENV], "python -c 'import relaytest_pkg; print(relaytest_pkg.VALUE)'")
    assert "tampered" not in log
    assert len(ready.index.served) > served


def test_two_builders_of_one_lock_fetch_it_once(one: tuple[Box, dict[str, bytes]]) -> None:
    ready, files = one
    keys: list[str] = []
    gate = threading.Barrier(2)

    def build(deps: object) -> None:
        gate.wait()
        with deps.prepare(ready.sandboxes, MapSource(files), [ENV]) as found:  # type: ignore[attr-defined]
            keys.append(found[ENV].key)

    threads = [
        threading.Thread(target=build, args=(item,)) for item in (ready.another(), ready.another())
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(300)
    assert len(set(keys)) == 1
    assert len(keys) == 2
    assert [p for p in ready.index.served if p.startswith("/packages/")] == [
        "/packages/relaytest_pkg-1.0-py3-none-any.whl"
    ]


def test_a_repo_without_a_lock_runs_no_container(
    docker_image: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[object] = []
    from relay_controller.container import DockerSandbox

    monkeypatch.setattr(DockerSandbox, "run_step", lambda *a, **k: started.append(a))
    with box(docker_image, tmp_path, {}) as ready:
        for files in ({}, {"pyproject.toml": b"[project]\n"}, {"requirements.txt": b"pytest\n"}):
            with ready.prepare(files) as found:
                assert found == {}
    assert started == []


def test_a_lock_that_lists_nothing_installs_nothing(docker_image: str, tmp_path: Path) -> None:
    with box(docker_image, tmp_path, {}) as ready:
        with ready.prepare(project()) as found:
            assert found == {}
        assert ready.index.served == []
        with contextlib.suppress(FileNotFoundError):
            assert not any((tmp_path / "cache" / "entries").glob(f"*/{TREE}"))


def test_a_check_and_its_record_say_which_install_it_ran_with(
    one: tuple[Box, dict[str, bytes]], tmp_path: Path
) -> None:
    ready, files = one
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    tree = tmp_path / "check-tree"
    tree.mkdir()
    check = definition("python", "-c", "import relaytest_pkg")
    with ready.prepare(files) as found:
        installed = found[ENV]
        bound = ContainerRunner(ready.sandboxes).bound(found)
        record = run_check(check, tree, "b" * 40, run_dir, "evidence", bound)
        plain = run_check(check, tree, "b" * 40, run_dir, "plain", ContainerRunner(ready.sandboxes))
    log = (run_dir / "evidence" / "unit.log").read_bytes()
    assert record.outcome is CheckOutcome.PASSED
    assert log.startswith(installed.line().encode() + b"\n")
    assert record.output_sha256 == hashlib.sha256(log).hexdigest()
    assert installed.key in log.decode()
    assert installed.digest in log.decode()
    assert plain.outcome is CheckOutcome.FAILED
    assert b"relay: dependencies" not in (run_dir / "plain" / "unit.log").read_bytes()


def test_the_settings_of_a_sandbox_change_only_when_an_install_is_mounted(
    one: tuple[Box, dict[str, bytes]],
) -> None:
    ready, files = one
    plain = ready.sandboxes.get(ENV).settings()
    assert "dependencies" not in plain
    with ready.prepare(files) as found:
        mounted = ready.sandboxes.get(ENV).with_dependencies(found[ENV]).settings()
    assert mounted == {**plain, "dependencies": {"key": found[ENV].key, "list": found[ENV].digest}}


def test_the_note_of_an_environment_with_an_install_says_what_is_there(
    one: tuple[Box, dict[str, bytes]],
) -> None:
    ready, files = one
    with ready.prepare(files) as found:
        note = note_of(ENV, found[ENV])
    assert "the 1 packages" in note
    assert (
        "changing uv.lock, requirements.txt or pyproject.toml in the tree changes nothing" in note
    )
    assert note != note_of(ENV)
    assert "nothing can be installed or fetched" in note_of(ENV)


def test_a_mount_at_the_root_of_a_read_only_image_works(docker_image: str, tmp_path: Path) -> None:
    from dataclasses import replace

    from relay_controller.container import DockerSandbox
    from relay_controller.deps_python import PYTHON
    from relay_controller.deps_types import Installed

    tree = tmp_path / "cargo"
    (tree / "bin").mkdir(parents=True)
    (tree / "bin" / "tool").write_text("#!/bin/sh\necho from-the-mount\n")
    (tree / "bin" / "tool").chmod(0o755)
    ecosystem = replace(PYTHON, mount="/.cargo", variables={"CARGO_HOME": "/.cargo"})
    installed = Installed(ecosystem, "k" * 64, "d" * 64, 1, tree, "i" * 64)
    sandbox = DockerSandbox(docker_image).with_dependencies(installed)
    out, work, log = tmp_path / "out", tmp_path / "work", tmp_path / "log"
    for path in (out, work):
        path.mkdir()
    sandbox.run(
        ["sh", "-c", "tool; echo $CARGO_HOME; touch /.cargo/x 2>&1; ls -d /.cargo"],
        work,
        env={},
        files={},
        out=out,
        gateway_port=None,
        timeout_seconds=60,
        log=log,
    )
    text = log.read_text()
    assert "from-the-mount" in text
    assert "Read-only file system" in text
    assert "/.cargo\n" in text


def test_the_count_in_the_evidence_is_what_was_fetched_for_this_platform(
    docker_image: str, tmp_path: Path
) -> None:
    here, windows = wheel("relaytest_pkg"), wheel("winonly")
    files = {
        "uv.lock": lock(
            {"relaytest-pkg": here, "winonly": windows},
            markers={"winonly": "sys_platform == 'win32'"},
        ),
        "pyproject.toml": PYPROJECT,
    }
    with (
        box(docker_image, tmp_path, indexed(here, windows)) as ready,
        ready.prepare(files) as found,
    ):
        assert found[ENV].count == 1
        assert "packages=1" in found[ENV].line()
        assert [p for p in ready.index.served if p.startswith("/packages/")] == [
            "/packages/relaytest_pkg-1.0-py3-none-any.whl"
        ]


def test_the_lock_of_a_uv_workspace_is_read_from_the_root_manifest_alone(
    docker_image: str,
) -> None:
    from relay_controller.container import DockerSandbox
    from relay_controller.deps_build import Builder
    from relay_controller.deps_python import choose

    root = Path(__file__).parents[3]
    files = {name: (root / name).read_bytes() for name in ("uv.lock", "pyproject.toml")}
    chosen = choose(files, lambda path: False)
    assert chosen is not None
    resolved = Builder(DockerSandbox(docker_image), PYTHON).resolved(chosen)
    assert {"fastapi", "pytest", "pydantic"} <= resolved.names
    assert not {name for name in resolved.names if name.startswith("relay-")}
    assert resolved.count > 100
