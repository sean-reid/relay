import errno
import hashlib
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from check_support import definition, sh

from relay_controller import checks
from relay_controller.checks import run_check, run_checks
from relay_domain.acceptance import CheckAdapter, CheckDefinition, CheckOutcome
from relay_domain.tasks import CheckRecord

COMMIT = "a" * 40
EVIDENCE = "tasks/api/attempts/1/checks"


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    path = tmp_path / "tree"
    path.mkdir()
    return path


@pytest.fixture
def run_dir(tmp_path: Path) -> Path:
    path = tmp_path / "run"
    path.mkdir()
    return path


def run(check: CheckDefinition, tree: Path, run_dir: Path, **options: Any) -> CheckRecord:
    return run_check(check, tree, COMMIT, run_dir, EVIDENCE, **options)


def wait_until_gone(pid: int) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)


def test_passing_command_records_log_and_hash(tree: Path, run_dir: Path) -> None:
    record = run(sh("echo hello"), tree, run_dir)
    assert record.outcome is CheckOutcome.PASSED
    assert record.exit_status == 0
    assert (record.check_id, record.version, record.commit) == ("unit", 2, COMMIT)
    assert record.adapter is CheckAdapter.COMMAND
    assert record.argv == ("sh", "-c", "echo hello")
    assert record.output == f"{EVIDENCE}/unit.log"
    log = run_dir / EVIDENCE / "unit.log"
    assert log.read_bytes() == b"hello\n"
    assert record.output_sha256 == hashlib.sha256(b"hello\n").hexdigest()


def test_failing_command_keeps_status_and_log(tree: Path, run_dir: Path) -> None:
    record = run(sh("echo nope; exit 3"), tree, run_dir)
    assert record.outcome is CheckOutcome.FAILED
    assert record.exit_status == 3
    assert (run_dir / str(record.output)).read_bytes() == b"nope\n"
    assert record.output_sha256 == hashlib.sha256(b"nope\n").hexdigest()


def test_stderr_lands_in_the_log(tree: Path, run_dir: Path) -> None:
    record = run(sh("echo out; echo err >&2"), tree, run_dir)
    text = (run_dir / str(record.output)).read_text()
    assert "out" in text
    assert "err" in text


def test_runs_in_the_tree_with_closed_stdin(tree: Path, run_dir: Path) -> None:
    record = run(sh("pwd -P; cat; echo done"), tree, run_dir)
    assert record.outcome is CheckOutcome.PASSED
    text = (run_dir / str(record.output)).read_text()
    shown, _, rest = text.partition("\n")
    assert rest == "done\n"
    assert Path(shown).parent == tree.parent.resolve()
    assert Path(shown) != tree.resolve()


def test_environment_is_exactly_what_a_check_needs(
    tree: Path, run_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELAY_SECRET", "leak")
    monkeypatch.setenv("HOME", str(tmp_path))
    record = run(definition("env"), tree, run_dir)
    lines = (run_dir / str(record.output)).read_text().splitlines()
    pairs = dict(line.split("=", 1) for line in lines if "=" in line)
    assert "RELAY_SECRET" not in pairs
    assert pairs["PATH"] == os.environ["PATH"]
    assert pairs["LANG"] == "C.UTF-8"
    assert pairs["HOME"] != str(tmp_path)
    assert {"PATH", "HOME", "LANG", "TMPDIR"} <= set(pairs)
    allowed = {"PATH", "HOME", "LANG", "TMPDIR", "GIT_CEILING_DIRECTORIES"}
    assert not set(pairs) - allowed - {"PWD", "SHLVL", "_", "OLDPWD"}


def test_home_is_empty_and_removed_afterwards(tree: Path, run_dir: Path) -> None:
    record = run(sh('ls -A "$HOME" | wc -l; echo "$HOME"'), tree, run_dir)
    count, home = (run_dir / str(record.output)).read_text().split("\n")[:2]
    assert count.strip() == "0"
    assert not Path(home).exists()


def test_tmpdir_is_private_empty_and_removed_afterwards(tree: Path, run_dir: Path) -> None:
    record = run(sh('ls -A "$TMPDIR" | wc -l; echo "$TMPDIR"; touch "$TMPDIR/x"'), tree, run_dir)
    count, scratch = (run_dir / str(record.output)).read_text().split("\n")[:2]
    assert count.strip() == "0"
    assert scratch != os.environ.get("TMPDIR", "/tmp")
    assert not Path(scratch).exists()


def test_a_check_does_not_find_a_repository_above_its_tree(
    tree: Path, run_dir: Path, tmp_path: Path
) -> None:
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    record = run(sh("git rev-parse --git-dir"), tree, run_dir)
    assert record.outcome is CheckOutcome.FAILED


def test_the_leader_is_not_reaped_before_its_group_is_killed(
    tree: Path, run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    killpg = os.killpg
    unreaped: list[bool] = []

    def watching(group: int, sig: int) -> None:
        try:
            os.kill(group, 0)
            unreaped.append(True)
        except ProcessLookupError:
            unreaped.append(False)
        killpg(group, sig)

    monkeypatch.setattr(os, "killpg", watching)
    assert run(sh("exit 0"), tree, run_dir).outcome is CheckOutcome.PASSED
    assert unreaped == [True]


def test_a_timed_out_check_rejects_the_candidate_and_kills_its_children(
    tree: Path, run_dir: Path
) -> None:
    script = f"sleep 30 & echo $! > {tree.parent}/child.pid; sleep 30"
    started = time.monotonic()
    record = run(sh(script, timeout_seconds=1), tree, run_dir)
    assert time.monotonic() - started < 5
    assert record.outcome is CheckOutcome.FAILED
    assert record.detail == f"{record.check_id} timed out after 1 second"
    assert record.output_sha256 is not None
    pid = int((tree.parent / "child.pid").read_text())
    wait_until_gone(pid)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_missing_program_is_environment_error(tree: Path, run_dir: Path) -> None:
    record = run(definition("relay-no-such-program"), tree, run_dir)
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert record.detail == (
        "could not start relay-no-such-program: it is not on the controller's PATH. "
        "The local runner resolves check programs on the PATH the controller was started with."
    )
    assert os.environ["PATH"] not in record.detail
    assert record.exit_status is None
    assert (run_dir / str(record.output)).read_bytes() == b""
    assert record.output_sha256 == hashlib.sha256(b"").hexdigest()


def test_a_check_whose_program_is_missing_from_the_tree_rejects_the_candidate(
    tree: Path, run_dir: Path
) -> None:
    record = run(definition("./relay-no-such-program"), tree, run_dir, candidate_program=True)
    assert record.outcome is CheckOutcome.FAILED
    assert record.detail == (
        f"{record.check_id} could not be started: its program is missing or not executable"
    )


def test_a_script_with_a_missing_interpreter_does_not_blame_the_path(
    tree: Path, run_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "relay-broken-script"
    script.write_text("#!/nonexistent-interpreter\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    record = run(definition("relay-broken-script"), tree, run_dir)
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert record.detail.startswith("could not start relay-broken-script: ")
    assert "not on the controller's PATH" not in record.detail


def test_a_missing_tree_does_not_blame_the_path(tmp_path: Path, run_dir: Path) -> None:
    record = run(sh("true"), tmp_path / "no-such-tree", run_dir)
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert record.detail == "check unit could not be run"
    assert "not on the controller's PATH" not in record.detail


def test_a_check_whose_program_in_the_tree_cannot_run_rejects_the_candidate(
    tree: Path, run_dir: Path
) -> None:
    (tree / "tool").write_text("echo hi\n")
    record = run(definition("./tool"), tree, run_dir, candidate_program=True)
    assert record.outcome is CheckOutcome.FAILED
    assert record.detail.endswith("its program is missing or not executable")


def test_a_program_the_candidate_does_not_control_stays_an_environment_error(
    tree: Path, run_dir: Path
) -> None:
    (tree / "tool").write_text("echo hi\n")
    for program in ("./tool", "./relay-no-such-program"):
        record = run(definition(program), tree, run_dir)
        assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR


def test_a_machine_error_starting_the_check_stays_an_environment_error(
    tree: Path, run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise OSError(errno.ENOMEM, "Cannot allocate memory", "./tool")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    record = run(definition("./tool"), tree, run_dir, candidate_program=True)
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR


def test_a_missing_working_directory_is_not_blamed_on_the_program(
    tmp_path: Path, run_dir: Path
) -> None:
    record = run(definition("./tool"), tmp_path / "no-such-tree", run_dir, candidate_program=True)
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR


def test_a_signal_the_caller_does_not_blame_on_the_candidate_stays_inconclusive(
    tree: Path, run_dir: Path
) -> None:
    record = run(sh("kill -KILL $$"), tree, run_dir, candidate_signals=False)
    assert record.outcome is CheckOutcome.INCONCLUSIVE
    assert record.detail == "killed by signal 9"


def test_other_adapters_are_not_run(tree: Path, run_dir: Path) -> None:
    check = definition("touch", "ran", adapter="lean_build", proof_file="A.lean")
    record = run(check, tree, run_dir)
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert record.detail == "no local verifier for the lean_build adapter"
    assert record.adapter is CheckAdapter.LEAN_BUILD
    assert record.output is None
    assert record.output_sha256 is None
    assert not (tree / "ran").exists()
    assert not (run_dir / EVIDENCE).exists()


def target_check(tree: Path, sha: str, path: str = "spec.txt") -> CheckDefinition:
    return sh(f"touch {tree.parent}/ran", target=path, target_sha256=sha)


def test_matching_target_runs(tree: Path, run_dir: Path) -> None:
    (tree / "spec.txt").write_bytes(b"spec")
    record = run(target_check(tree, hashlib.sha256(b"spec").hexdigest()), tree, run_dir)
    assert record.outcome is CheckOutcome.PASSED
    assert (tree.parent / "ran").exists()


def test_changed_target_fails_without_running(tree: Path, run_dir: Path) -> None:
    (tree / "spec.txt").write_bytes(b"edited")
    record = run(target_check(tree, hashlib.sha256(b"spec").hexdigest()), tree, run_dir)
    assert record.outcome is CheckOutcome.FAILED
    assert "missing or changed" in record.detail
    assert record.output is None
    assert not (tree.parent / "ran").exists()


def test_missing_target_fails_without_running(tree: Path, run_dir: Path) -> None:
    record = run(target_check(tree, hashlib.sha256(b"spec").hexdigest()), tree, run_dir)
    assert record.outcome is CheckOutcome.FAILED
    assert not (tree.parent / "ran").exists()
    assert not (run_dir / EVIDENCE).exists()


def test_symlinked_target_fails_without_running(tree: Path, run_dir: Path) -> None:
    (tree / "real.txt").write_bytes(b"spec")
    (tree / "spec.txt").symlink_to("real.txt")
    record = run(target_check(tree, hashlib.sha256(b"spec").hexdigest()), tree, run_dir)
    assert record.outcome is CheckOutcome.FAILED
    assert not (tree.parent / "ran").exists()


def test_required_outputs_present_passes(tree: Path, run_dir: Path) -> None:
    record = run(
        sh("mkdir out; echo x > out/a.txt", required_outputs=("out/a.txt",)), tree, run_dir
    )
    assert record.outcome is CheckOutcome.PASSED


def test_required_output_absent_fails_with_status_zero(tree: Path, run_dir: Path) -> None:
    check = sh("mkdir out; echo x > out/a.txt", required_outputs=("out/a.txt", "out/b.txt"))
    record = run(check, tree, run_dir)
    assert record.outcome is CheckOutcome.FAILED
    assert record.exit_status == 0
    assert "out/b.txt" in record.detail
    assert "out/a.txt" not in record.detail
    assert record.output_sha256 is not None


def test_required_output_directory_does_not_count(tree: Path, run_dir: Path) -> None:
    record = run(sh("mkdir out", required_outputs=("out",)), tree, run_dir)
    assert record.outcome is CheckOutcome.FAILED


def test_a_check_killed_by_a_signal_rejects_the_candidate(tree: Path, run_dir: Path) -> None:
    record = run(sh("kill -KILL $$"), tree, run_dir)
    assert record.outcome is CheckOutcome.FAILED
    assert record.exit_status == -9
    assert record.detail == f"{record.check_id} was stopped by signal 9"
    assert record.output_sha256 is not None


def test_run_checks_continues_past_failure_in_order(tree: Path, run_dir: Path) -> None:
    checks = [
        sh("exit 1", id="first"),
        sh("true", id="second"),
        definition("relay-no-such-program", id="third"),
    ]
    records = run_checks(checks, tree, COMMIT, run_dir, EVIDENCE)
    assert [r.check_id for r in records] == ["first", "second", "third"]
    assert [r.outcome for r in records] == [
        CheckOutcome.FAILED,
        CheckOutcome.PASSED,
        CheckOutcome.ENVIRONMENT_ERROR,
    ]
    assert records[1].output == f"{EVIDENCE}/second.log"


def test_a_symlinked_directory_does_not_satisfy_a_required_output(
    tree: Path, run_dir: Path, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "a.txt").write_text("x")
    record = run(
        sh(f"ln -s {elsewhere} out", required_outputs=("out/a.txt",)),
        tree,
        run_dir,
    )
    assert record.outcome is CheckOutcome.FAILED
    assert "out/a.txt" in record.detail


def test_a_target_behind_a_symlinked_directory_fails_without_running(
    tree: Path, run_dir: Path, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "spec.txt").write_bytes(b"spec")
    (tree / "dir").symlink_to(elsewhere)
    record = run(
        target_check(tree, hashlib.sha256(b"spec").hexdigest(), "dir/spec.txt"), tree, run_dir
    )
    assert record.outcome is CheckOutcome.FAILED
    assert not (tree.parent / "ran").exists()


def test_the_group_is_killed_when_the_wait_is_interrupted(
    tree: Path, run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(process: object, timeout: float) -> bool:
        for _ in range(600):
            if (tree.parent / "child.pid").exists():
                break
            time.sleep(0.05)
        raise KeyboardInterrupt

    monkeypatch.setattr(checks, "_exited", interrupted)
    with pytest.raises(KeyboardInterrupt):
        run(sh(f"sleep 30 & echo $! > {tree.parent}/child.pid; sleep 30"), tree, run_dir)
    pid = int((tree.parent / "child.pid").read_text())
    wait_until_gone(pid)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_a_child_already_reaped_by_the_host_still_counts_as_exited(
    tree: Path, run_dir: Path
) -> None:
    previous = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    try:
        record = run(sh(f"sleep 30 & echo $! > {tree.parent}/child.pid; exit 0"), tree, run_dir)
    finally:
        signal.signal(signal.SIGCHLD, previous)
    assert record.outcome is CheckOutcome.PASSED
    pid = int((tree.parent / "child.pid").read_text())
    wait_until_gone(pid)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
