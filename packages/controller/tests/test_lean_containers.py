"""LeanContainers and the checks around them, against a scripted sandbox and no Docker."""

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from lean_support import lean

from relay_controller.container import DockerSandbox, RefusedError, SandboxError
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.environments import Sandboxes
from relay_controller.lean_checks import run_all_checks
from relay_controller.lean_container import LeanContainers
from relay_controller.lean_steps import Ended, Plan, shared_steps
from relay_controller.verify import Verdict
from relay_domain.acceptance import CheckDefinition, CheckOutcome

GOOD = "export=ok\nkind=ok\nstatement=ok\ndeclarations=ok\naxioms=ok\nkernel=ok\n"
PASSED_ALL = [CheckOutcome.PASSED] * 4


@dataclass
class Script:
    """What one container does: its exit, what it leaves in /relay/out, or what it raises."""

    status: int | None = 0
    oom: bool = False
    writes: dict[str, bytes] = field(default_factory=dict)
    raises: Exception | None = None
    phase: bool = False


class FakeSandbox:
    """Stands in for the sandbox of the Lean environment; each call takes the next script."""

    def __init__(self, build: Script, verify: Script | None = None) -> None:
        self.scripts = {
            "build": build,
            "verify": verify or Script(writes={"verdict.txt": GOOD.encode()}),
        }
        self.calls: list[dict[str, Any]] = []

    def run_finished(
        self,
        argv: list[str],
        tree: Path,
        *,
        env: dict[str, str],
        files: dict[str, Path],
        out: Path,
        gateway_port: int | None,
        timeout_seconds: float,
        log: Path,
    ) -> Finished:
        step = argv[3]
        self.calls.append(
            {"step": step, "argv": argv, "files": files, "out": out, "tree": tree, "env": env}
        )
        script = self.scripts[step]
        if script.raises is not None:
            raise script.raises
        for name, data in script.writes.items():
            (out / name).write_bytes(data)
        marker = "relay-phase candidate\n" if script.phase else ""
        log.write_bytes(f"{marker}relay-time {step} 1.0s\nsome {step} output\n".encode())
        return Finished(script.status, script.oom)


EXPORT = {"proof.export": b'{"meta":{}}\n'}


def built(**changes: Any) -> Script:
    return Script(**({"writes": dict(EXPORT)} | changes))


@pytest.fixture
def plan() -> Plan:
    found = shared_steps(
        [
            lean("lean_build", 600),
            lean("lean_challenge", 700),
            lean("lean_axioms", 800, allowed_axioms=["propext"]),
            lean("lean_recheck", 900),
        ]
    )
    assert found is not None
    return found


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    (root / "Proofs").mkdir(parents=True)
    (root / "Proofs/A.lean").write_text("theorem t : True := trivial\n")
    return root


@pytest.fixture
def trusted(tmp_path: Path) -> Path:
    path = tmp_path / "Trusted.lean"
    path.write_text("theorem t : True := by\n  sorry\n")
    return path


def containers(sandbox: FakeSandbox) -> LeanContainers:
    return LeanContainers(sandbox)  # type: ignore[arg-type]


def build_step(sandbox: FakeSandbox, plan: Plan, tree: Path, trusted: Path, root: Path) -> Any:
    root.mkdir(exist_ok=True)
    return containers(sandbox).build(plan, tree, trusted, root, root / "build.log")


@pytest.mark.parametrize(
    ("script", "ended", "status"),
    [
        (built(), Ended.PASSED, 0),
        (Script(status=20), Ended.FAILED, 20),
        (Script(status=3), Ended.BROKEN, 3),
        (Script(status=2), Ended.BROKEN, 2),
        (Script(status=126), Ended.BROKEN, 126),
        (Script(status=127), Ended.BROKEN, 127),
        (Script(status=1), Ended.BROKEN, 1),
        (Script(status=137), Ended.BROKEN, 137),
        (Script(status=143), Ended.BROKEN, 143),
        (Script(status=137, oom=True), Ended.OUT_OF_MEMORY, 137),
        (Script(status=None), Ended.TIMED_OUT, None),
        (Script(status=4), Ended.TIMED_OUT, 4),
        (Script(status=5), Ended.PASSED, 5),
    ],
)
def test_the_build_exit_status_decides_whose_fault_it_was(
    plan: Plan,
    tree: Path,
    trusted: Path,
    tmp_path: Path,
    script: Script,
    ended: Ended,
    status: int | None,
) -> None:
    export, step = build_step(FakeSandbox(script), plan, tree, trusted, tmp_path)
    assert (step.ended, step.status) == (ended, status)
    assert (export is not None) == (script.status == 0)


@pytest.mark.parametrize("status", [1, 2, 126, 127, 137, 143])
def test_a_build_that_ends_abnormally_after_the_candidates_code_began_is_the_candidates(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path, status: int
) -> None:
    export, step = build_step(
        FakeSandbox(Script(status=status, phase=True)), plan, tree, trusted, tmp_path
    )
    assert export is None
    assert (step.ended, step.status) == (Ended.FAILED, status)
    assert step.detail == f"the build stopped with status {status} while it compiled the proof"


def test_a_driver_that_died_before_any_candidate_code_ran_is_still_the_images_fault(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    _, step = build_step(FakeSandbox(Script(status=137)), plan, tree, trusted, tmp_path)
    assert step.ended is Ended.BROKEN


def test_the_marker_is_found_whatever_the_candidate_printed_after_it(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    class Flooding(FakeSandbox):
        def run_finished(self, *args: Any, **kwargs: Any) -> Finished:
            kwargs["log"].write_bytes(b"relay-phase candidate\n" + b"x" * (3 << 20))
            return Finished(137)

    _, step = build_step(Flooding(Script()), plan, tree, trusted, tmp_path)
    assert step.ended is Ended.FAILED


def test_a_build_that_timed_out_says_which_step_and_its_limit(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    _, step = build_step(FakeSandbox(Script(status=None)), plan, tree, trusted, tmp_path)
    assert step.detail == "the build timed out after 600 seconds"


def test_a_build_that_exits_cleanly_without_an_export_is_a_failed_export(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    export, step = build_step(FakeSandbox(Script()), plan, tree, trusted, tmp_path)
    assert export is None
    assert (step.ended, step.status) == (Ended.PASSED, 5)


def test_a_build_that_leaves_a_link_in_place_of_the_export_has_no_export(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    class Linking(FakeSandbox):
        def run_finished(self, *args: Any, **kwargs: Any) -> Finished:
            (kwargs["out"] / "proof.export").symlink_to("/etc/hostname")
            return Finished(0)

    export, step = build_step(Linking(Script()), plan, tree, trusted, tmp_path)
    assert export is None
    assert step.status == 5


def test_a_sandbox_that_fails_during_the_build_is_broken_and_a_refused_output_is_failed(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    broken = FakeSandbox(Script(raises=SandboxError("docker died")))
    _, step = build_step(broken, plan, tree, trusted, tmp_path / "one")
    assert (step.ended, step.detail) == (Ended.BROKEN, "the sandbox failed: docker died")
    refused = FakeSandbox(Script(raises=RefusedError("a link")))
    _, step = build_step(refused, plan, tree, trusted, tmp_path / "two")
    assert step.ended is Ended.FAILED


def test_a_proof_file_that_is_a_link_or_missing_or_huge_is_failed_without_a_container(
    plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    sandbox = FakeSandbox(built())
    (tree / "Proofs/A.lean").unlink()
    assert (
        build_step(sandbox, plan, tree, trusted, tmp_path)[1].detail == "the proof file is missing"
    )
    (tree / "Proofs/A.lean").symlink_to(trusted)
    assert (
        build_step(sandbox, plan, tree, trusted, tmp_path)[1].detail == "the proof file is missing"
    )
    (tree / "Proofs/A.lean").unlink()
    (tree / "Proofs/A.lean").write_bytes(b"x" * ((1 << 20) + 1))
    assert (
        build_step(sandbox, plan, tree, trusted, tmp_path)[1].detail
        == "the proof file is too large"
    )
    assert sandbox.calls == []


def verify_with(script: Script, plan: Plan, trusted: Path, tmp_path: Path) -> Any:
    export = tmp_path / "proof.export"
    export.write_bytes(b"{}\n")
    sandbox = FakeSandbox(built(), script)
    return containers(sandbox).verify(plan, export, trusted, tmp_path, tmp_path / "v.log"), sandbox


@pytest.mark.parametrize(
    ("script", "ended", "status"),
    [
        (Script(writes={"verdict.txt": GOOD.encode()}), Ended.PASSED, 0),
        (Script(status=None), Ended.TIMED_OUT, None),
        (Script(status=4), Ended.TIMED_OUT, 4),
        (Script(status=3), Ended.BROKEN, 3),
        (Script(status=2), Ended.BROKEN, 2),
        (Script(status=126), Ended.BROKEN, 126),
        (Script(status=127), Ended.BROKEN, 127),
        (Script(status=1), Ended.BROKEN, 1),
        (Script(status=143), Ended.BROKEN, 143),
        (Script(status=137, oom=True), Ended.OUT_OF_MEMORY, 137),
    ],
)
def test_the_verify_exit_status_decides_whose_fault_it_was(
    plan: Plan, trusted: Path, tmp_path: Path, script: Script, ended: Ended, status: int | None
) -> None:
    (step, verdict), _ = verify_with(script, plan, trusted, tmp_path)
    assert (step.ended, step.status) == (ended, status)
    assert (verdict is not None) == (ended is Ended.PASSED)


def test_a_verify_timeout_names_the_step_and_its_limit(
    plan: Plan, trusted: Path, tmp_path: Path
) -> None:
    (step, _), _ = verify_with(Script(status=None), plan, trusted, tmp_path)
    assert step.detail == "the verification timed out after 900 seconds"


@pytest.mark.parametrize("error", [SandboxError("docker died"), RefusedError("a link")])
def test_a_sandbox_or_output_fault_in_the_verify_step_is_never_the_candidates(
    plan: Plan, trusted: Path, tmp_path: Path, error: Exception
) -> None:
    (step, verdict), _ = verify_with(Script(raises=error), plan, trusted, tmp_path)
    assert (step.ended, verdict) == (Ended.BROKEN, None)


@pytest.mark.parametrize(
    "text",
    [b"", b"nonsense\n", GOOD.encode() + b"extra=1\n", b"\xff\xfe", b"x" * 5000],
)
def test_a_verdict_that_cannot_be_read_gives_no_verdict(
    plan: Plan, trusted: Path, tmp_path: Path, text: bytes
) -> None:
    (step, verdict), _ = verify_with(Script(writes={"verdict.txt": text}), plan, trusted, tmp_path)
    assert (step.ended, verdict) == (Ended.PASSED, None)


def test_the_verify_step_is_given_its_time_and_the_allowed_axioms(
    plan: Plan, trusted: Path, tmp_path: Path
) -> None:
    _, sandbox = verify_with(Script(writes={"verdict.txt": GOOD.encode()}), plan, trusted, tmp_path)
    assert sandbox.calls[0]["argv"][3:] == ["verify", "900", "propext"]


def runner_for(sandbox: FakeSandbox) -> ContainerRunner:
    boxes = Sandboxes()
    boxes._built["lean@4.36.0"] = sandbox
    return ContainerRunner(boxes)


def proof_checks(
    tmp_path: Path, name: str, proof_file: str, text: str = "theorem t : True := by\n  sorry\n"
) -> tuple[list[CheckDefinition], dict[str, dict[str, Path]]]:
    source = tmp_path / f"{name}.lean"
    source.write_text(text)
    digest = hashlib.sha256(text.encode()).hexdigest()
    base = {"proof_file": proof_file}
    checks = [
        lean("lean_build", 600, id=f"{name}-build", **base),
        lean(
            "lean_challenge",
            700,
            id=f"{name}-challenge",
            target=f"t/{name}.lean",
            target_sha256=digest,
            **base,
        ),
        lean("lean_axioms", 800, id=f"{name}-axioms", allowed_axioms=["propext"], **base),
        lean("lean_recheck", 900, id=f"{name}-recheck", **base),
    ]
    return checks, {f"{name}-challenge": {f"t/{name}.lean": source}}


def check(tmp_path: Path, tree: Path, sandbox: FakeSandbox) -> list[Any]:
    checks, files = proof_checks(tmp_path, "a", "Proofs/A.lean")
    return list(
        run_all_checks(
            checks, tree, "c" * 40, tmp_path / "run", "evidence", runner_for(sandbox), files
        )
    )


def test_a_build_timeout_is_a_semantic_rejection_and_not_an_infrastructure_retry(
    tmp_path: Path, tree: Path
) -> None:
    records = check(tmp_path, tree, FakeSandbox(Script(status=None)))
    assert [r.outcome for r in records] == [CheckOutcome.FAILED] + [CheckOutcome.NOT_RUN] * 3
    verdict = Verdict(checks=tuple(records))
    assert verdict.refuted
    assert not verdict.transient
    assert not verdict.passed
    assert "the build timed out after 600 seconds" in verdict.summary


def test_a_verify_timeout_is_a_semantic_rejection_and_not_an_infrastructure_retry(
    tmp_path: Path, tree: Path
) -> None:
    records = check(tmp_path, tree, FakeSandbox(built(), Script(status=None)))
    assert [r.outcome for r in records] == [CheckOutcome.PASSED] + [CheckOutcome.FAILED] * 3
    verdict = Verdict(checks=tuple(records))
    assert verdict.refuted
    assert not verdict.transient
    assert "the verification timed out after 900 seconds" in verdict.summary


@pytest.mark.parametrize("status", [1, 2, 126, 127, 137, 143])
def test_an_image_fault_burns_no_attempt(tmp_path: Path, tree: Path, status: int) -> None:
    records = check(tmp_path, tree, FakeSandbox(Script(status=status)))
    assert records[0].outcome is CheckOutcome.ENVIRONMENT_ERROR
    verdict = Verdict(checks=tuple(records))
    assert not verdict.refuted
    assert not verdict.transient


def test_a_build_that_compiled_but_could_not_export_records_its_real_status(
    tmp_path: Path, tree: Path
) -> None:
    records = check(tmp_path, tree, FakeSandbox(Script(status=5)))
    assert (records[0].outcome, records[0].exit_status) == (CheckOutcome.PASSED, 5)
    assert records[1].outcome is CheckOutcome.FAILED


def test_the_workers_feedback_leaves_out_the_drivers_timing_lines_but_the_log_keeps_them(
    tmp_path: Path, tree: Path
) -> None:
    records = check(tmp_path, tree, FakeSandbox(Script(status=20)))
    assert "relay-time" not in records[0].detail
    assert "some build output" in records[0].detail
    assert "relay-time build" in (tmp_path / "run" / records[0].output).read_text()


@pytest.mark.parametrize("error", [ValueError("bad"), OSError("disk")])
def test_the_runner_turns_an_exception_from_the_containers_into_an_environment_error_for_every_check(
    tmp_path: Path, tree: Path, error: Exception
) -> None:
    class Raising:
        def run_finished(self, *args: Any, **kwargs: Any) -> Finished:
            raise error

    records = check(tmp_path, tree, Raising())  # type: ignore[arg-type]
    assert [r.outcome for r in records] == [CheckOutcome.ENVIRONMENT_ERROR] * 4
    assert all(r.detail.startswith("the sandbox failed") for r in records)


def test_two_proofs_are_each_built_and_verified_and_the_second_is_not_given_the_firsts_outcome(
    tmp_path: Path, tree: Path
) -> None:
    (tree / "Proofs/B.lean").write_text("theorem u : True := trivial\n")
    first, files_a = proof_checks(tmp_path, "a", "Proofs/A.lean")
    second, files_b = proof_checks(
        tmp_path, "b", "Proofs/B.lean", "theorem u : True := by\n  sorry\n"
    )
    seen: list[str] = []

    class Judging(FakeSandbox):
        last_ok = False

        def run_finished(self, argv: list[str], tree: Path, **kwargs: Any) -> Finished:
            if argv[3] == "build":
                seen.append(kwargs["files"]["Proof.lean"].read_text())
                self.last_ok = "theorem t" in seen[-1]
            verdict = GOOD if self.last_ok else GOOD.replace("statement=ok", "statement=changed")
            payload = (
                {"proof.export": b"{}\n"}
                if argv[3] == "build"
                else {"verdict.txt": verdict.encode()}
            )
            for name, data in payload.items():
                (kwargs["out"] / name).write_bytes(data)
            kwargs["log"].write_bytes(b"")
            return Finished(0)

    sandbox = Judging(Script())
    runner = runner_for(sandbox)
    records = run_all_checks(
        [*first, *second], tree, "c" * 40, tmp_path / "run", "evidence", runner, files_a | files_b
    )
    by_id = {r.check_id: r.outcome for r in records}
    assert seen == ["theorem t : True := trivial\n", "theorem u : True := trivial\n"]
    assert [by_id[f"a-{k}"] for k in ("build", "challenge", "axioms", "recheck")] == PASSED_ALL
    assert by_id["b-build"] is CheckOutcome.PASSED
    assert by_id["b-challenge"] is CheckOutcome.FAILED
    assert by_id["b-axioms"] is CheckOutcome.PASSED


def inspect_docker(
    monkeypatch: pytest.MonkeyPatch, plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    def launch(
        self: DockerSandbox,
        argv: list[str],
        mounts: list[Any],
        env: dict[str, str],
        network: str,
        timeout_seconds: float,
        log: Path,
    ) -> Finished:
        record = {
            "argv": list(argv),
            "network": network,
            "env": dict(env),
            "mounts": {
                m.target: (m.source.resolve(), m.writable, m.source.is_file()) for m in mounts
            },
            "content": {m.target: m.source.read_bytes() for m in mounts if m.source.is_file()},
        }
        seen.append(record)
        out = next(m.source for m in mounts if m.target == "/relay/out")
        step = argv[3]
        if step == "build":
            (out / "proof.export").write_bytes(b"EXPORT-FROM-BUILD\n")
            (out / "other.txt").write_bytes(b"left behind\n")
        else:
            (out / "verdict.txt").write_bytes(GOOD.encode())
        log.write_bytes(b"")
        return Finished(0)

    monkeypatch.setattr(DockerSandbox, "_launch", launch)
    containers_ = LeanContainers(DockerSandbox("relay-lean:test"))
    root = tmp_path / "scratch"
    root.mkdir()
    export, step = containers_.build(plan, tree, trusted, root, root / "b.log")
    assert export is not None, step
    containers_.verify(plan, export, trusted, root, root / "v.log")
    return seen


def test_the_two_containers_have_no_network_read_only_inputs_and_nothing_shared_but_the_export(
    monkeypatch: pytest.MonkeyPatch, plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    build, verify = inspect_docker(monkeypatch, plan, tree, trusted, tmp_path)
    assert build["network"] == verify["network"] == "none"
    assert set(build["mounts"]) == {
        "/relay/out",
        "/relay/in/Proof.lean",
        "/relay/in/Trusted.lean",
        "/work",
    }
    assert set(verify["mounts"]) == {
        "/relay/out",
        "/relay/in/proof.export",
        "/relay/in/Trusted.lean",
        "/work",
    }
    for record in (build, verify):
        for target, (_, writable, _) in record["mounts"].items():
            assert writable == (target in ("/relay/out", "/work"))
    assert build["mounts"]["/relay/out"][0] != verify["mounts"]["/relay/out"][0]
    assert build["mounts"]["/work"][0] != verify["mounts"]["/work"][0]
    assert verify["content"]["/relay/in/proof.export"] == b"EXPORT-FROM-BUILD\n"
    assert (
        verify["mounts"]["/relay/in/proof.export"][0]
        != build["mounts"]["/relay/out"][0] / "proof.export"
    )
    assert build["env"].keys() >= {"RELAY_IN", "RELAY_OUT"}
    assert not any("GATEWAY" in key or "TOKEN" in key for key in build["env"] | verify["env"])
    assert verify["argv"][3:5] == ["verify", "900"]


def test_nothing_but_the_export_is_taken_from_the_build_output(
    monkeypatch: pytest.MonkeyPatch, plan: Plan, tree: Path, trusted: Path, tmp_path: Path
) -> None:
    _, verify = inspect_docker(monkeypatch, plan, tree, trusted, tmp_path)
    assert not any(b"left behind" in data for data in verify["content"].values())


def test_an_image_that_cannot_be_built_is_an_environment_error_for_every_check(
    tmp_path: Path, tree: Path
) -> None:
    def refuse(dockerfile: Path, name: str, seconds: float) -> str:
        raise SandboxError("docker build failed")

    checks, files = proof_checks(tmp_path, "a", "Proofs/A.lean")
    records = run_all_checks(
        checks,
        tree,
        "c" * 40,
        tmp_path / "run",
        "evidence",
        ContainerRunner(Sandboxes(build=refuse)),
        files,
    )
    assert [r.outcome for r in records] == [CheckOutcome.ENVIRONMENT_ERROR] * 4
    assert records[0].detail == "the sandbox failed: docker build failed"
