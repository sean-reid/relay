"""relay-worker images build says which image it is building and, on a terminal, that it is alive."""

import re
import threading
from collections.abc import Mapping
from pathlib import Path

import pytest

from relay_controller import dockerio
from relay_controller.dockerio import SandboxError
from relay_controller.environments import ENVIRONMENTS
from relay_worker import images_main
from relay_worker.images_main import build_images

LEAN_LINE = (
    "Building the Lean image. It includes all of Mathlib, so it can take 20 minutes or more."
)


class Run:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.out: list[str] = []
        self.err: list[str] = []
        self.tags: set[str] = set()
        monkeypatch.setattr(images_main, "available", lambda: True)
        monkeypatch.setattr(images_main, "make_room", lambda out, err: None)
        monkeypatch.setattr(images_main, "image_exists", lambda tag: tag in self.tags)

    def build(self, dockerfile: Path, name: str, seconds: float, args: Mapping[str, str]) -> str:
        tag = dockerio.image_tag(dockerfile, name, args)
        self.tags.add(tag)
        return tag

    def run(self, build=None, interactive: bool = False, interval: float = 0.01) -> int:  # type: ignore[no-untyped-def]
        return build_images(
            self.out.append, self.err.append, build or self.build, interactive, interval
        )


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> Run:
    return Run(monkeypatch)


def ticks(out: list[str]) -> list[str]:
    return [line for line in out if line.startswith("Still building")]


def test_each_build_is_announced_and_the_lean_image_warns_about_its_time(run: Run) -> None:
    assert run.run() == 0
    assert LEAN_LINE in run.out
    assert "Building the Python image." in run.out
    assert "Building the Ops image." in run.out
    assert "Building the Tofu image." in run.out
    assert "Building the Lean core image." in run.out
    assert sum(line.startswith("Building the ") for line in run.out) == len(ENVIRONMENTS)
    assert len([line for line in run.out if re.search(r" built in \d+ s$", line)]) == len(
        ENVIRONMENTS
    )
    assert ticks(run.out) == []


def test_a_present_image_is_not_announced_and_keeps_its_line(run: Run) -> None:
    run.run()
    run.out.clear()
    assert run.run() == 0
    assert len(run.out) == len(ENVIRONMENTS)
    assert all(line.endswith(" present") for line in run.out)


def test_a_terminal_gets_a_line_while_a_build_runs(run: Run) -> None:
    lean_ticks = 0
    twice = threading.Event()

    def out(line: str) -> None:
        nonlocal lean_ticks
        run.out.append(line)
        if line.startswith("Still building the Lean image"):
            lean_ticks += 1
            if lean_ticks == 2:
                twice.set()

    def slow(dockerfile: Path, name: str, seconds: float, args: Mapping[str, str]) -> str:
        if name == ENVIRONMENTS["lean@4.36.0"].image_name:
            assert twice.wait(10)
        return run.build(dockerfile, name, seconds, args)

    assert build_images(out, run.err.append, slow, True, 0.01) == 0
    lines = ticks(run.out)
    lean = [x for x in lines if "the Lean image" in x]
    assert len(lean) >= 2, lines
    assert all(re.fullmatch(r"Still building the Lean image, \d+ s so far\.", x) for x in lean), (
        lean
    )
    assert all(
        re.fullmatch(r"Still building the [\w ]+ image, \d+ s so far\.", x) for x in lines
    ), lines


def test_no_line_is_periodic_without_a_terminal(run: Run) -> None:
    def slow(dockerfile: Path, name: str, seconds: float, args: Mapping[str, str]) -> str:
        threading.Event().wait(0.1)
        return run.build(dockerfile, name, seconds, args)

    assert run.run(slow, interactive=False) == 0
    assert ticks(run.out) == []


def test_the_timer_stops_after_a_success_and_after_a_failure(run: Run) -> None:
    def fail(dockerfile: Path, name: str, seconds: float, args: Mapping[str, str]) -> str:
        threading.Event().wait(0.05)
        raise SandboxError("docker build failed: step 3 returned 1")

    before = threading.active_count()
    assert run.run(fail, interactive=True) == 1
    assert threading.active_count() == before
    assert len(run.err) == len(ENVIRONMENTS)
    assert all("failed: docker build failed: step 3 returned 1" in line for line in run.err)
    count = len(run.out)
    threading.Event().wait(0.05)
    assert len(run.out) == count
    assert not any(" built in " in line for line in run.out)


def test_ctrl_c_stops_the_build_with_no_traceback_and_no_thread_left(run: Run) -> None:
    before = threading.active_count()

    def interrupted(dockerfile: Path, name: str, seconds: float, args: Mapping[str, str]) -> str:
        while not ticks(run.out):
            threading.Event().wait(0.005)
        raise KeyboardInterrupt

    assert run.run(interrupted, interactive=True) == 130
    assert run.err == ["interrupted"]
    assert threading.active_count() == before
    assert not any(" built in " in line for line in run.out)


def test_a_closed_stdout_does_not_stop_the_builds(run: Run) -> None:
    def closed(line: str) -> None:
        if line.startswith(("Building", "Still")):
            raise BrokenPipeError
        run.out.append(line)

    def slow(dockerfile: Path, name: str, seconds: float, args: Mapping[str, str]) -> str:
        threading.Event().wait(0.03)
        return run.build(dockerfile, name, seconds, args)

    assert build_images(closed, run.err.append, slow, True, 0.01) == 0
    assert run.err == []
    assert len(run.out) == len(ENVIRONMENTS)
