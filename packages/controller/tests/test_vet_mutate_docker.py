"""`vet --mutate-reference` over real task images: a Python task and a Rust task, each checked in
the sandbox of its environment with no network. The model is a script that answers with fixed
edits; the containers, the toolchains and the checks are real."""

import os
import shutil
import signal
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from box_support import run, sandbox_for
from handoff_support import handoff_of, write_spec
from mutate_support import (
    HANGS,
    LOWER,
    NO_BUILD,
    SPACING,
    UPPER,
    Proposing,
    build,
    edit,
    proposing,
)
from rust_handoff import ASSERTION_STUB, LIB, SPEC, rust_repo
from rust_support import HELD_OUT, RUST, TOY
from sandbox_fixtures import leftovers, named_leftovers

from relay_controller.dockerio import available, docker
from relay_controller.main import main as controller
from relay_controller.sandbox_labels import INSTANCE, THIS_PROCESS, label_options
from relay_controller.vet_runner import remove_ours
from relay_domain.vetting import VETTING_FILE, VettingRecord
from relay_domain.vetting_mutate import MutatedTask
from repo_fixture import Repo

pytestmark = pytest.mark.docker

os.environ.setdefault("DOCKER_CONFIG", str(Path.home() / ".docker"))
RUST_BRIEF = """# Goal

Make total and shout behave as their tests say.

total adds every number in the slice, including negative ones.
shout writes the text in upper case and appends an exclamation mark.
"""
TOTAL = "    xs.iter().sum()\n"
ADDS = "total adds every number in the slice, including negative ones."
SHOUTS = "shout writes the text in upper case and appends an exclamation mark."


@pytest.fixture(autouse=True)
def daemon() -> None:
    if not available():
        pytest.skip("Docker is not available")


def recorded(out: Path) -> MutatedTask:
    (found,) = VettingRecord.model_validate_json((out / VETTING_FILE).read_text()).mutated
    return found


def by_label(found: MutatedTask) -> dict[str, tuple[str, str | None]]:
    return {item.label: (item.outcome, item.rejected_by) for item in found.mutations}


def test_a_python_task_is_mutated_in_its_image_and_leaves_nothing_behind(
    repo: Repo, tmp_path: Path, net_mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic",), python="python3", formatted=True)
    with proposing(monkeypatch, [UPPER, LOWER, NO_BUILD, HANGS, SPACING], local=False):
        argv = ["vet", str(out), "--mutate-reference", str(root), "--mutate-seconds", "40"]
        assert controller(argv) == 0
    found = recorded(out)
    assert by_label(found) == {
        "mutation-1": ("survived", None),
        "mutation-2": ("rejected", "basic"),
        "mutation-3": ("did_not_build", None),
        "mutation-4": ("timed_out", None),
        "mutation-5": ("survived", None),
    }
    assert (found.counted, found.ignored) == (("basic",), ("fmt",))
    assert leftovers() == []
    assert named_leftovers() == []


def rust_checks(directory: Path) -> Path:
    spec = {
        **SPEC,
        "checks": [
            *SPEC["checks"],
            {"id": "fmt", "argv": ["cargo", "fmt", "--check"], "timeout_seconds": 300},
        ],
    }
    spec["tasks"][0]["checks"] = ["unit", "held", "fmt"]
    path = write_spec(directory, spec, HELD_OUT)
    (directory / "brief.md").write_text(RUST_BRIEF)
    return path


def test_a_rust_task_tells_a_failed_test_from_a_failed_build_and_ignores_format(
    repo: Repo, tmp_path: Path, net_mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rust_repo(repo, ASSERTION_STUB)
    out, _ = handoff_of(tmp_path, repo, rust_checks(tmp_path / "spec"))
    reference = tmp_path / "reference" / "src"
    reference.mkdir(parents=True)
    (reference / "lib.rs").write_text(LIB)
    spaced = edit(TOTAL, "    xs . iter() . sum()\n", ADDS, "src/lib.rs")
    edits = [
        edit(TOTAL, "    xs.iter().map(|x| x.abs()).sum()\n", ADDS, "src/lib.rs"),
        edit(TOTAL, "    xs.iter().sumz()\n", ADDS, "src/lib.rs"),
        edit("s.to_uppercase()", "s.to_lowercase()", SHOUTS, "src/lib.rs"),
        edit("s.to_uppercase()", "s.to_ascii_uppercase()", SHOUTS, "src/lib.rs"),
        edit(TOTAL, "    loop {}\n", ADDS, "src/lib.rs"),
        spaced,
    ]
    with proposing(monkeypatch, edits, local=False):
        argv = [
            "vet",
            str(out),
            "--mutate-reference",
            str(tmp_path / "reference"),
            "--mutate-seconds",
            "180",
            "--mutate-task-seconds",
            "1500",
            "--mutate-jobs",
            "2",
        ]
        assert controller(argv) == 0
    found = recorded(out)
    assert by_label(found) == {
        "mutation-1": ("rejected", "held"),
        "mutation-2": ("did_not_build", None),
        "mutation-3": ("rejected", "unit"),
        "mutation-4": ("survived", None),
        "mutation-5": ("timed_out", None),
        "mutation-6": ("survived", None),
    }
    assert (found.counted, found.ignored) == (("unit", "held"), ("fmt",))

    tree = tmp_path / "formatted"
    shutil.copytree(TOY / "tree", tree)
    (tree / "src/lib.rs").write_text(LIB.replace(TOTAL, spaced["new"]))
    status, log = run(sandbox_for(RUST), tree, "cargo fmt --check", tmp_path / "fmt", seconds=300)
    assert status == 1, log
    assert leftovers() == []
    assert named_leftovers() == []


def test_cleanup_removes_this_processs_containers_and_no_others() -> None:
    image = sandbox_for(RUST)._image
    ours = {INSTANCE: THIS_PROCESS}
    theirs = {INSTANCE: "another-process"}
    made = {
        name: docker("create", *label_options(labels), image, "true").strip()
        for name, labels in (("ours", ours), ("theirs", theirs))
    }
    try:
        remove_ours()
        left = docker("ps", "--all", "--quiet", "--no-trunc").split()
        assert made["ours"] not in left
        assert made["theirs"] in left
    finally:
        docker("rm", "--force", "--volumes", made["theirs"], check=False)
        docker("rm", "--force", "--volumes", made["ours"], check=False)


def test_an_interrupt_removes_the_running_containers_without_waiting_for_the_check(
    repo: Repo, tmp_path: Path, net_mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic",), python="python3")
    asking = Proposing.__call__

    def interrupting(self: Proposing, *args: Any, **kwargs: Any) -> Any:
        threading.Timer(20, os.kill, [os.getpid(), signal.SIGINT]).start()
        return asking(self, *args, **kwargs)

    monkeypatch.setattr(Proposing, "__call__", interrupting)
    started = time.monotonic()
    with proposing(monkeypatch, [HANGS], local=False), pytest.raises(KeyboardInterrupt):
        controller(["vet", str(out), "--mutate-reference", str(root), "--mutate-seconds", "300"])
    assert time.monotonic() - started < 20 + 60
    found = recorded(out)
    assert (found.cut, found.mutations) == ("interrupted", ())
    assert leftovers() == []
    assert named_leftovers() == []
