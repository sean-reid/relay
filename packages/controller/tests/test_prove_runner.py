"""The runner `prove` picks, how a container runner's outcomes are sorted, and what the report says."""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from lean_support import PROOF_FILE, TRUSTED
from prove_support import command, prepared

from relay_controller import prove_runner
from relay_controller.check_result import MEMORY_KILLED
from relay_controller.container import SandboxError, SetupError, SetupOutageError
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.environments import Sandboxes, container_sandboxes
from relay_controller.main import main
from relay_controller.prove import prove
from relay_controller.prove_classify import Kind
from relay_controller.prove_handoff import load_handoff
from relay_controller.prove_report import LOCAL_NOTE, CheckLine, Report
from relay_controller.sandbox_labels import STORE, sandbox_labels
from relay_controller.sandbox_memory import GIB, limit_for
from repo_fixture import Repo


class Box:
    """A sandbox that ends each check the way the test says. Nothing here is a verdict."""

    def __init__(
        self,
        finished: Finished | None = None,
        *,
        set_up: Exception | None = None,
        run: Exception | None = None,
        found: bool = True,
    ) -> None:
        self._finished = finished
        self._set_up = set_up
        self._run = run
        self._found = found
        self.runs = 0

    def set_up(self, tree: Path) -> None:
        if self._set_up is not None:
            raise self._set_up

    def runnable(self, program: str, tree: Path) -> bool:
        return self._found

    def run_in_place(
        self, argv: Any, tree: Path, *, env: Any, timeout_seconds: float, log: Path
    ) -> Finished:
        self.runs += 1
        if self._run is not None:
            raise self._run
        log.write_text("the output\n", encoding="utf-8")
        assert self._finished is not None
        return self._finished


def lines_of(repo: Repo, box: Box, tmp_path: Path) -> list[dict[str, Any]]:
    handoff = load_handoff(prepared(repo))
    report = prove(handoff, tmp_path / "scratch", ContainerRunner(Sandboxes(box)))
    return [
        {
            "check": line.check,
            "kind": line.classification.value,
            "reason": line.reason,
            "ok": line.ok,
        }
        for line in report.lines
    ]


FAILS = Finished(1)
OUTCOMES = [
    pytest.param(Box(FAILS), "fails", id="a check that fails"),
    pytest.param(Box(Finished(0)), "passes", id="a check that passes"),
    pytest.param(Box(Finished(2)), "fails", id="a check that exits 2"),
    pytest.param(Box(Finished(137, oom_killed=True)), "wrong_reason", id="a memory kill"),
    pytest.param(Box(Finished(137)), "wrong_reason", id="a kill by signal"),
    pytest.param(Box(Finished(127)), "wrong_reason", id="a program the shell cannot find"),
    pytest.param(Box(Finished(None)), "wrong_reason", id="a timeout"),
    pytest.param(Box(found=False), "wrong_reason", id="a program missing from the image"),
    pytest.param(Box(run=SandboxError("docker start failed")), "wrong_reason", id="a dead daemon"),
    pytest.param(Box(set_up=SandboxError("docker create failed")), "wrong_reason", id="no image"),
    pytest.param(Box(set_up=SetupError("setup failed")), "wrong_reason", id="a failed setup"),
    pytest.param(Box(set_up=SetupOutageError("out of room")), "wrong_reason", id="a setup outage"),
    pytest.param(Box(run=OSError("log")), "wrong_reason", id="a log that cannot be written"),
]


@pytest.mark.parametrize(("box", "kind"), OUTCOMES)
def test_only_a_check_that_fails_as_a_check_counts_as_failing(
    repo: Repo, tmp_path: Path, box: Box, kind: str
) -> None:
    found = lines_of(repo, box, tmp_path)
    assert {line["kind"] for line in found} == {kind}
    assert {line["ok"] for line in found} == {kind == "fails"}


def test_a_memory_kill_says_so(repo: Repo, tmp_path: Path) -> None:
    found = lines_of(repo, Box(Finished(137, oom_killed=True)), tmp_path)
    assert {line["reason"] for line in found} == {MEMORY_KILLED}


def test_a_memory_kill_by_a_lowered_limit_keeps_what_it_says(repo: Repo, tmp_path: Path) -> None:
    limit = limit_for("10g", 8 * GIB)
    found = lines_of(repo, Box(Finished(137, oom_killed=True, limit=limit)), tmp_path)
    assert {line["kind"] for line in found} == {"wrong_reason"}
    assert {line["reason"] for line in found} == {f"{MEMORY_KILLED}: {limit.line()}"}


def test_a_build_that_fails_stops_prove_before_any_check(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*args: object) -> str:
        raise SandboxError("docker build failed: no space left on device")

    monkeypatch.setattr(prove_runner, "available", lambda: True)
    monkeypatch.setattr(
        prove_runner, "container_sandboxes", lambda labels: container_sandboxes(labels, broken)
    )
    code = main(["prove", str(prepared(repo)), "--json"])
    out = capsys.readouterr()
    assert code == 3
    assert out.out == ""
    assert "docker build failed: no space left on device" in out.err


def test_without_a_daemon_container_stops_and_says_what_to_do(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path}/no-such-docker.sock")
    directory = prepared(repo)
    for flags in ([], ["--runner", "container"]):
        code = main(["prove", str(directory), *flags])
        out = capsys.readouterr()
        assert code == 4
        assert out.out == ""
        assert "start Docker, or pass --runner local" in out.err


def test_local_runs_without_a_daemon_and_says_where_the_checks_ran(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path}/no-such-docker.sock")
    directory = prepared(repo)
    assert main(["prove", str(directory), "--runner", "local"]) == 0
    out = capsys.readouterr()
    assert LOCAL_NOTE in out.out
    assert LOCAL_NOTE in out.err
    assert main(["prove", str(directory), "--runner", "local", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["runner"] == "local"


def test_a_runner_that_is_not_offered_is_refused(repo: Repo) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["prove", str(prepared(repo)), "--runner", "remote"])
    assert stopped.value.code == 2


@pytest.mark.parametrize("flags", [[], ["--runner", "container"], ["--runner", "local"]])
def test_a_lean_only_handoff_needs_no_docker_and_records_no_runner(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
) -> None:
    monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path}/no-such-docker.sock")
    proof = {PROOF_FILE: TRUSTED.read_text(encoding="utf-8")}
    directory = prepared(repo, "lean-proof", files=proof)
    assert main(["prove", str(directory), *flags]) == 0
    out = capsys.readouterr()
    assert "runner:" not in out.out + out.err
    assert main(["prove", str(directory), "--json", *flags]) == 0
    assert "runner" not in json.loads(capsys.readouterr().out)


def test_the_labels_of_a_prove_are_not_those_of_a_worker_store(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    worker = sandbox_labels(store)
    proving = sandbox_labels(tmp_path / "relay-prove-x")
    assert proving[STORE] != worker[STORE]


def test_the_container_runner_is_recorded(repo: Repo, tmp_path: Path) -> None:
    handoff = load_handoff(prepared(repo))
    assert prove(handoff, tmp_path / "one", ContainerRunner(Sandboxes(Box(FAILS)))).runner == (
        "container"
    )
    assert prove(handoff, tmp_path / "two").runner == "local"


def test_no_image_is_wanted_for_a_handoff_with_only_lean_checks(repo: Repo) -> None:
    proof = {PROOF_FILE: TRUSTED.read_text(encoding="utf-8")}
    handoff = load_handoff(prepared(repo, "lean-proof", files=proof))
    assert prove_runner.command_environments(handoff) == []


def test_the_lean_image_is_named_for_the_lean_checks(repo: Repo) -> None:
    proof = {PROOF_FILE: TRUSTED.read_text(encoding="utf-8")}
    handoff = load_handoff(prepared(repo, "lean-proof", files=proof))
    assert prove_runner.lean_environments(handoff) == ["lean@4.36.0"]


def test_a_lean_image_that_cannot_be_built_leaves_the_structure_reading(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    builds: list[object] = []

    def broken(*args: object) -> str:
        builds.append(args)
        raise SandboxError("docker build failed: no space left on device")

    monkeypatch.setattr(prove_runner, "available", lambda: True)
    monkeypatch.setattr(
        prove_runner, "container_sandboxes", lambda labels: container_sandboxes(labels, broken)
    )
    proof = {PROOF_FILE: TRUSTED.read_text(encoding="utf-8")}
    directory = prepared(repo, "lean-proof", files=proof)
    assert main(["prove", str(directory), "--json"]) == 0
    out = capsys.readouterr()
    found = json.loads(out.out)
    assert "runner" not in found
    checks = found["tasks"][0]["checks"]
    assert {check["classification"] for check in checks} == {"not_executed"}
    assert {check["structure"] for check in checks} == {"ok"}
    assert all("no space left on device" in check["reason"] for check in checks)
    assert "the lean@4.36.0 image is not available" in out.err
    assert len(builds) == 1


def report_of(*kinds: Kind) -> Report:
    report = Report("c" * 40, "a", "m", {})
    report.lines.extend(
        CheckLine("t", f"c{at}", "command", kind, None, "", 0.0) for at, kind in enumerate(kinds)
    )
    return report


def test_the_container_is_recorded_when_a_command_ran_or_a_proof_ran(repo: Repo) -> None:
    lean = load_handoff(prepared(repo, "lean-proof", files={PROOF_FILE: TRUSTED.read_text()}))
    fell_back = report_of(Kind.NOT_EXECUTED, Kind.NOT_EXECUTED)
    ran = report_of(Kind.PASSES, Kind.FAILS)
    assert prove_runner.recorded_runner(lean, "container", fell_back) is None
    assert prove_runner.recorded_runner(lean, "container", ran) == "container"
    assert prove_runner.recorded_runner(lean, None, ran) is None
    assert prove_runner.recorded_runner(lean, "local", fell_back) == "local"


def test_the_container_is_recorded_for_command_and_lean_checks_whose_lean_fell_back(
    repo: Repo,
) -> None:
    def add(checks: dict[str, Any]) -> None:
        checks["checks"].append(command("has-reach", "sh", "-c", "exit 1"))

    def both(directory: Path) -> None:
        run = yaml.safe_load((directory / "run.yaml").read_text())
        run["tasks"][0]["acceptance_checks"].append("has-reach")
        (directory / "run.yaml").write_text(yaml.safe_dump(run, sort_keys=False))

    handoff = load_handoff(
        prepared(repo, "lean-proof", add, {PROOF_FILE: TRUSTED.read_text()}, both)
    )
    fell_back = report_of(Kind.FAILS, Kind.NOT_EXECUTED)
    assert prove_runner.recorded_runner(handoff, "container", fell_back) == "container"


def test_a_command_check_runs_through_a_runner_whose_lean_image_did_not_build(
    repo: Repo, tmp_path: Path
) -> None:
    def add(checks: dict[str, Any]) -> None:
        checks["checks"].append(command("has-reach", "sh", "-c", "exit 1"))

    def both(directory: Path) -> None:
        run = yaml.safe_load((directory / "run.yaml").read_text())
        run["tasks"][0]["acceptance_checks"].append("has-reach")
        (directory / "run.yaml").write_text(yaml.safe_dump(run, sort_keys=False))

    handoff = load_handoff(
        prepared(repo, "lean-proof", add, {PROOF_FILE: TRUSTED.read_text()}, both)
    )
    box = Box(FAILS)
    runner = prove_runner.UnbuiltLean(Sandboxes(box), "no space left on device")
    report = prove(handoff, tmp_path / "scratch", runner)
    kinds = {line.check: line.classification for line in report.lines}
    assert kinds.pop("has-reach") is Kind.FAILS
    assert set(kinds.values()) == {Kind.NOT_EXECUTED}
    assert box.runs == 1
    lean = [line for line in report.lines if line.check != "has-reach"]
    assert all(line.reason.endswith("no space left on device") for line in lean)
    assert prove_runner.recorded_runner(handoff, "container", report) == "container"


def test_the_environments_are_those_of_the_command_checks(repo: Repo) -> None:
    handoff = load_handoff(prepared(repo))
    assert prove_runner.command_environments(handoff) == ["shell@project"]
