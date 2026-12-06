"""An environment's setup and discard paths through the real sandbox, on the Python image."""

import shutil
from pathlib import Path

import pytest
from check_support import definition, sh
from sandbox_fixtures import leftovers, snapshot

from relay_controller.check_result import Fault
from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox, RefusedError, SetupError
from relay_controller.container_checks import ContainerRunner
from relay_domain.acceptance import CheckOutcome

pytestmark = pytest.mark.docker

COMMIT = "b" * 40
DISCARD = ("**/node_modules/**",)
INSTALL = (
    "mkdir -p node_modules/.bin sub/node_modules; "
    "i=0; while [ $i -lt 200 ]; do echo x > node_modules/f$i.js; i=$((i+1)); done; "
    "ln -s ../f0.js node_modules/.bin/tool; ln node_modules/f1.js node_modules/hard.js; "
    "echo y > sub/node_modules/g.js; echo ready > made.txt"
)


def box(docker_image: str, setup: str, **options: object) -> DockerSandbox:
    return DockerSandbox(docker_image, setup=("sh", "-c", setup), **options)  # type: ignore[arg-type]


def attempt(sandbox: DockerSandbox, tree: Path, tmp_path: Path, script: str) -> int | None:
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    return sandbox.run(
        ["sh", "-c", script],
        tree,
        env={},
        files={},
        out=out,
        gateway_port=None,
        timeout_seconds=60,
        log=tmp_path / "log",
    )


def test_the_setup_runs_before_the_attempt_in_the_tree_the_attempt_uses(
    docker_image: str, tree: Path, tmp_path: Path
) -> None:
    sandbox = box(docker_image, INSTALL, discard=DISCARD)
    status = attempt(sandbox, tree, tmp_path, "cat made.txt; ls node_modules | wc -l; id -u")
    assert status == 0
    lines = (tmp_path / "log").read_text().split()
    assert lines[:2] == ["ready", "201"]
    assert (tree / "made.txt").read_text() == "ready\n"
    assert leftovers() == []


def test_what_the_setup_put_under_node_modules_is_not_merged_counted_or_refused(
    docker_image: str, tree: Path, tmp_path: Path
) -> None:
    sandbox = box(docker_image, INSTALL, discard=DISCARD, max_entries=20)
    assert attempt(sandbox, tree, tmp_path, "echo changed > src/api.txt") == 0
    assert sorted(path.name for path in tree.iterdir()) == [
        ".git",
        "README.md",
        "link",
        "made.txt",
        "run.sh",
        "src",
        "sub",
    ]
    assert list((tree / "sub").iterdir()) == []
    assert (tree / "src" / "api.txt").read_text() == "changed\n"


def test_without_discard_paths_the_same_setup_loses_the_attempt(
    docker_image: str, tree: Path, tmp_path: Path
) -> None:
    before = snapshot(tree)
    sandbox = box(docker_image, INSTALL, max_entries=20)
    with pytest.raises(RefusedError):
        attempt(sandbox, tree, tmp_path, "true")
    assert snapshot(tree) == before


def test_the_attempt_still_counts_what_it_adds_outside_the_discarded_paths(
    docker_image: str, tree: Path, tmp_path: Path
) -> None:
    before = snapshot(tree)
    sandbox = box(docker_image, INSTALL, discard=DISCARD, max_entries=20)
    script = "i=0; while [ $i -lt 40 ]; do : > n$i; i=$((i+1)); done"
    with pytest.raises(RefusedError, match="the copy holds more than 20 entries"):
        attempt(sandbox, tree, tmp_path, script)
    assert snapshot(tree) == before


def test_a_setup_that_fails_ends_the_attempt_before_it_starts_and_says_why(
    docker_image: str, tree: Path, tmp_path: Path
) -> None:
    before = snapshot(tree)
    sandbox = box(docker_image, "echo first; echo 'no such package' >&2; exit 7")
    with pytest.raises(SetupError, match=r"^setup exited with status 7: first \| no such package$"):
        attempt(sandbox, tree, tmp_path, "touch ran")
    assert snapshot(tree) == before
    assert not (tmp_path / "log").exists() or "ran" not in (tmp_path / "log").read_text()
    assert leftovers() == []


def test_a_setup_that_runs_too_long_is_stopped(
    docker_image: str, tree: Path, tmp_path: Path
) -> None:
    sandbox = box(docker_image, "sleep 60", setup_seconds=2)
    with pytest.raises(SetupError, match="setup timed out after 2 seconds"):
        attempt(sandbox, tree, tmp_path, "true")
    assert leftovers() == []


def test_a_setup_has_no_network_and_the_fixed_path(
    docker_image: str, tree: Path, tmp_path: Path
) -> None:
    probe = (
        'test "$PATH" = /usr/local/bin:/usr/bin:/bin; '
        "python -c \"import socket; socket.create_connection(('1.1.1.1', 53), 3)\" 2>/dev/null "
        "&& exit 9; exit 0"
    )
    assert attempt(box(docker_image, probe), tree, tmp_path, "true") == 0


def exported(tmp_path: Path) -> Path:
    path = tmp_path / "export"
    path.mkdir(parents=True)
    (path / "present.txt").write_text("here\n")
    return path


def test_the_setup_runs_before_each_check_in_that_check_own_copy(
    docker_image: str, tmp_path: Path
) -> None:
    sandbox = box(docker_image, "echo setup >> setups.txt; echo ready > made.txt")
    runner = ContainerRunner(sandbox)
    tree = exported(tmp_path)
    for name in ("one", "two"):
        record = run_check(
            sh("test $(cat setups.txt) = setup && test -f made.txt", id=name),
            tree,
            COMMIT,
            tmp_path / "run",
            "evidence",
            runner,
        )
        assert record.outcome is CheckOutcome.PASSED, record
    assert sorted(path.name for path in tree.iterdir()) == ["present.txt"]


def test_a_held_out_file_is_laid_over_before_the_setup_reads_the_tree(
    docker_image: str, tmp_path: Path
) -> None:
    sandbox = box(docker_image, "cat held/h.txt > seen.txt")
    source = tmp_path / "h.txt"
    source.write_text("hidden\n")
    record = run_check(
        sh("test $(cat seen.txt) = hidden", id="held", held_out="held"),
        exported(tmp_path),
        COMMIT,
        tmp_path / "run",
        "evidence",
        ContainerRunner(sandbox),
        {"held": {"held/h.txt": source}},
    )
    assert record.outcome is CheckOutcome.PASSED


def failing_setup(docker_image: str) -> ContainerRunner:
    return ContainerRunner(box(docker_image, "echo 'lockfile is out of sync' >&2; exit 1"))


def test_a_setup_that_fails_before_a_check_is_an_environment_error_the_candidate_is_not_blamed_for(
    docker_image: str, tmp_path: Path
) -> None:
    record = run_check(
        sh("true"),
        exported(tmp_path),
        COMMIT,
        tmp_path / "run",
        "evidence",
        failing_setup(docker_image),
    )
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert record.detail == "setup exited with status 1: lockfile is out of sync"
    assert record.output is not None
    log = (tmp_path / "run" / record.output).read_text()
    assert log == "relay: setup exited with status 1: lockfile is out of sync\n"


def test_a_setup_that_fails_on_what_the_candidate_changed_fails_the_check(
    docker_image: str, tmp_path: Path
) -> None:
    record = run_check(
        sh("true"),
        exported(tmp_path),
        COMMIT,
        tmp_path / "run",
        "evidence",
        failing_setup(docker_image),
        candidate_setup=True,
    )
    assert record.outcome is CheckOutcome.FAILED
    assert (
        record.detail
        == "unit could not be set up: setup exited with status 1: lockfile is out of sync"
    )


def test_a_held_out_check_tells_the_worker_only_that_its_setup_failed(
    docker_image: str, tmp_path: Path
) -> None:
    source = tmp_path / "h.txt"
    source.write_text("hidden\n")
    for blame, outcome in ((False, CheckOutcome.ENVIRONMENT_ERROR), (True, CheckOutcome.FAILED)):
        record = run_check(
            definition("true", id="held", held_out="held"),
            exported(tmp_path / str(blame)),
            COMMIT,
            tmp_path / "run",
            "evidence",
            failing_setup(docker_image),
            {"held": {"held/h.txt": source}},
            candidate_setup=blame,
        )
        assert record.outcome is outcome
        assert record.detail == "held-out check held could not be set up"
        assert "lockfile" not in record.detail
    assert Fault.SETUP.value == "setup"


def test_a_check_still_runs_on_its_own_copy_when_the_environment_has_no_setup(
    docker_image: str, tmp_path: Path
) -> None:
    tree = exported(tmp_path)
    record = run_check(
        sh("echo scribble > present.txt"),
        tree,
        COMMIT,
        tmp_path / "run",
        "evidence",
        ContainerRunner(DockerSandbox(docker_image)),
    )
    assert record.outcome is CheckOutcome.PASSED
    assert (tree / "present.txt").read_text() == "here\n"
    shutil.rmtree(tmp_path / "run")
