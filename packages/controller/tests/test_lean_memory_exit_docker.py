"""The real driver's steps in a memory-limited container, with stand-ins for lean and the exporter."""

from pathlib import Path

import pytest

from relay_controller.container import DockerSandbox, Finished
from relay_controller.lean_container import ended
from relay_controller.lean_steps import (
    EXIT_COMPILE_FAILED,
    EXIT_COMPILE_KILLED,
    EXIT_EXPORT_FAILED,
    EXIT_TRUSTED_UNUSABLE,
    Ended,
)
from relay_controller.sandbox_memory import MEMORY_KILLED

pytestmark = pytest.mark.docker

IMAGE_DIR = Path(__file__).parents[3] / "images" / "lean" / "relay-lean"
MODULES = ("driver.py", "exportcompare.py", "exportmodel.py", "exportreader.py")
RUN = (
    "import sys; sys.path.insert(0, '/relay/in'); import driver; "
    "driver.LEAN = '/relay/in/lean'; driver.EXPORTER = '/relay/in/export'; "
    "sys.exit(driver.main(sys.argv[1:]))"
)
ALLOCATE = "exec python -c 'x = b\"x\" * (400 << 20)'"
KILL_SELF = "kill -KILL $$"
TIMEOUT = 5


def on_read(body: str) -> str:
    return f'if [ "$1" = --run ]; then {body}; fi'


def stand_in(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


def run(
    docker_image: str,
    tmp_path: Path,
    argv: list[str],
    compiler: str = "exit 0",
    exporter: str = "exit 0",
    seconds: int = 60,
    proof_export: Path | None = None,
    upstream: str | None = None,
) -> Finished:
    files = {name: IMAGE_DIR / name for name in MODULES}
    files |= {"lean": stand_in(tmp_path / "lean", compiler)}
    files |= {"export": stand_in(tmp_path / "export", exporter)}
    for name, text in {"Proof.lean": "", "Trusted.lean": "", "Targets.json": '[["t"]]'}.items():
        (tmp_path / name).write_text(text)
        files[name] = tmp_path / name
    if upstream is not None:
        (tmp_path / "Upstream.json").write_text(upstream)
        files["Upstream.json"] = tmp_path / "Upstream.json"
    if proof_export is not None:
        files["proof.export"] = proof_export
        (tmp_path / "Targets.json").write_text('[["Nat", "add_comm"]]')
    (tmp_path / "trusted-oleans").mkdir()
    files["trusted-oleans"] = tmp_path / "trusted-oleans"
    out = tmp_path / "out"
    out.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    finished = DockerSandbox(docker_image, memory="64m").run_finished(
        ["python", "-c", RUN, *argv],
        work,
        env={},
        files=files,
        out=out,
        gateway_port=None,
        timeout_seconds=seconds,
        log=tmp_path / "log",
    )
    if finished.status == 1:
        pytest.fail(f"the driver crashed:\n{(tmp_path / 'log').read_text(errors='replace')}")
    return finished


def build(docker_image: str, tmp_path: Path, compiler: str, seconds: int = 60) -> Finished:
    return run(docker_image, tmp_path, ["build"], compiler=compiler, seconds=seconds)


def memory_step(finished: Finished, what: str) -> tuple[Ended, str]:
    step = ended(finished, 60, what)
    return step.ended, step.detail


def test_a_build_whose_compiler_the_limit_kills_is_out_of_memory_whatever_docker_flags(
    docker_image: str, tmp_path: Path
) -> None:
    finished = build(docker_image, tmp_path, ALLOCATE)
    assert finished.status == EXIT_COMPILE_KILLED
    step = ended(finished, 60, "build")
    assert (step.ended, step.detail) == (Ended.OUT_OF_MEMORY, MEMORY_KILLED)


def test_a_build_whose_compiler_kills_itself_without_the_limit_is_a_compile_failure(
    docker_image: str, tmp_path: Path
) -> None:
    finished = build(docker_image, tmp_path, "kill -KILL $$")
    assert finished.status == EXIT_COMPILE_FAILED
    assert ended(finished, 60, "build").ended is Ended.FAILED


def test_a_build_whose_compiler_exits_nonzero_is_still_a_compile_failure(
    docker_image: str, tmp_path: Path
) -> None:
    finished = build(docker_image, tmp_path, "exit 1")
    assert finished.status == EXIT_COMPILE_FAILED
    assert ended(finished, 60, "build").ended is Ended.FAILED


def test_a_build_that_runs_out_of_time_is_a_timeout_and_not_out_of_memory(
    docker_image: str, tmp_path: Path
) -> None:
    finished = build(docker_image, tmp_path, "sleep 60", TIMEOUT)
    assert finished.status is None
    assert ended(finished, TIMEOUT, "build").ended is Ended.TIMED_OUT


def test_a_target_read_whose_lean_the_limit_kills_is_out_of_memory(
    docker_image: str, tmp_path: Path
) -> None:
    finished = run(docker_image, tmp_path, ["trust", "60"], compiler=on_read(ALLOCATE))
    assert finished.status == EXIT_COMPILE_KILLED
    assert memory_step(finished, "trust") == (Ended.OUT_OF_MEMORY, MEMORY_KILLED)


def test_a_target_read_whose_lean_kills_itself_is_an_unusable_trusted_file(
    docker_image: str, tmp_path: Path
) -> None:
    finished = run(docker_image, tmp_path, ["trust", "60"], compiler=on_read(KILL_SELF))
    assert finished.status == EXIT_TRUSTED_UNUSABLE
    assert ended(finished, 60, "trust").ended is Ended.BROKEN


def test_an_export_the_limit_kills_is_out_of_memory(docker_image: str, tmp_path: Path) -> None:
    finished = run(docker_image, tmp_path, ["build"], exporter=ALLOCATE)
    assert finished.status == EXIT_COMPILE_KILLED
    assert memory_step(finished, "build") == (Ended.OUT_OF_MEMORY, MEMORY_KILLED)


def test_an_export_that_kills_itself_is_a_failed_export(docker_image: str, tmp_path: Path) -> None:
    finished = run(docker_image, tmp_path, ["build"], exporter=KILL_SELF)
    assert finished.status == EXIT_EXPORT_FAILED
    assert ended(finished, 60, "build").ended is Ended.FAILED


def test_a_trusted_export_the_limit_kills_is_out_of_memory(
    docker_image: str, tmp_path: Path
) -> None:
    finished = run(docker_image, tmp_path, ["verify", "60"], exporter=ALLOCATE)
    assert finished.status == EXIT_COMPILE_KILLED
    assert memory_step(finished, "verify") == (Ended.OUT_OF_MEMORY, MEMORY_KILLED)


def test_a_trusted_export_that_kills_itself_is_an_unusable_trusted_side(
    docker_image: str, tmp_path: Path
) -> None:
    finished = run(docker_image, tmp_path, ["verify", "60"], exporter=KILL_SELF)
    assert finished.status == EXIT_TRUSTED_UNUSABLE
    assert ended(finished, 60, "verify").ended is Ended.BROKEN


CLOSURE = "if [ -e /relay/out/first ]; then {second}; fi; touch /relay/out/first; cat /relay/in/proof.export"
REAL = Path(__file__).parent / "lean_exports" / "add_comm.ndjson"


def test_a_closure_export_the_limit_kills_is_out_of_memory(
    docker_image: str, tmp_path: Path
) -> None:
    exporter = CLOSURE.format(second=ALLOCATE)
    finished = run(docker_image, tmp_path, ["verify", "60"], exporter=exporter, proof_export=REAL)
    assert finished.status == EXIT_COMPILE_KILLED
    assert memory_step(finished, "verify") == (Ended.OUT_OF_MEMORY, MEMORY_KILLED)


def test_a_closure_export_that_kills_itself_is_an_unusable_trusted_side(
    docker_image: str, tmp_path: Path
) -> None:
    exporter = CLOSURE.format(second=KILL_SELF)
    finished = run(docker_image, tmp_path, ["verify", "60"], exporter=exporter, proof_export=REAL)
    assert finished.status == EXIT_TRUSTED_UNUSABLE
    assert ended(finished, 60, "verify").ended is Ended.BROKEN


def test_an_evaluation_whose_lean_the_limit_kills_is_out_of_memory(
    docker_image: str, tmp_path: Path
) -> None:
    finished = run(docker_image, tmp_path, ["eval", "60"], compiler=ALLOCATE)
    assert finished.status == EXIT_COMPILE_KILLED
    assert memory_step(finished, "evaluation") == (Ended.OUT_OF_MEMORY, MEMORY_KILLED)


def test_an_evaluation_that_runs_out_of_time_is_a_timeout(
    docker_image: str, tmp_path: Path
) -> None:
    finished = run(
        docker_image, tmp_path, ["eval", str(TIMEOUT)], compiler="sleep 60", seconds=TIMEOUT
    )
    assert ended(finished, TIMEOUT, "evaluation").ended is Ended.TIMED_OUT


def test_an_evaluation_with_an_unusable_module_list_is_an_unusable_trusted_file(
    docker_image: str, tmp_path: Path
) -> None:
    finished = run(docker_image, tmp_path, ["eval", "60"], upstream='{"not": "a list"}')
    assert finished.status == EXIT_TRUSTED_UNUSABLE
    assert ended(finished, 60, "evaluation").ended is Ended.BROKEN


def test_an_evaluation_whose_lean_exits_nonzero_still_leaves_its_messages(
    docker_image: str, tmp_path: Path
) -> None:
    finished = run(docker_image, tmp_path, ["eval", "60"], compiler="echo oops; exit 1")
    assert finished.status == 0
    assert "oops" in (tmp_path / "out" / "eval.txt").read_text()
