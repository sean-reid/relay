"""`relay-controller prove` over real images: the toy handoffs fail in their containers, a check
sees the image's tools, and an interrupted prove leaves no container behind."""

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from go_handoff import ASSERTION_STUB as GO_STUB
from go_handoff import go_handoff, go_repo
from node_handoff import ASSERTION_STUB as NODE_STUB
from node_handoff import node_handoff, node_repo
from prove_support import command, prepared, replace
from rust_handoff import ASSERTION_STUB as RUST_STUB
from rust_handoff import rust_handoff, rust_repo

from relay_controller.dockerio import available, docker
from relay_controller.main import main
from repo_fixture import Repo

pytestmark = pytest.mark.docker

SLEEP = "sleep 4242"
DRIVER = (
    "import signal, sys\n"
    "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
    "from relay_controller.main import main\n"
    "sys.exit(main(sys.argv[1:]))\n"
)


os.environ.setdefault("DOCKER_CONFIG", str(Path.home() / ".docker"))


@pytest.fixture(autouse=True)
def daemon() -> None:
    if not available():
        if os.environ.get("RELAY_REQUIRE_DOCKER") == "1":
            pytest.fail("Docker is not available")
        pytest.skip("Docker is not available")


def proved(directory: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    code = main(["prove", str(directory), "--json"])
    return code, json.loads(capsys.readouterr().out)


def made_go(repo: Repo, tmp_path: Path) -> Path:
    return go_handoff(tmp_path, go_repo(repo, GO_STUB))[0]


def made_rust(repo: Repo, tmp_path: Path) -> Path:
    return rust_handoff(tmp_path, rust_repo(repo, RUST_STUB))[0]


def made_node(repo: Repo, tmp_path: Path) -> Path:
    return node_handoff(tmp_path, node_repo(repo, NODE_STUB, fetched=True))[0]


@pytest.mark.parametrize("make", [made_go, made_rust, made_node], ids=["go", "rust", "typescript"])
def test_each_toy_handoff_fails_in_its_container(
    make: Callable[[Repo, Path], Path],
    repo: Repo,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, document = proved(make(repo, tmp_path), capsys)
    found = [check for task in document["tasks"] for check in task["checks"]]
    assert document["runner"] == "container"
    assert {check["classification"] for check in found} == {"fails"}, found
    assert {check["id"] for check in found} == {"unit", "held"}
    assert code == 0


def test_a_check_sees_the_tools_of_its_image_and_not_this_machines(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    linux_go = "go version | grep -q ' linux/' && exit 1; exit 2"

    def edit(checks: dict[str, Any]) -> None:
        replace(checks, "cli-present", environment="go@1.27", argv=["sh", "-c", linux_go])

    directory = prepared(repo, acceptance=edit)
    code, document = proved(directory, capsys)
    found = {check["id"]: check for task in document["tasks"] for check in task["checks"]}
    assert (found["cli-present"]["classification"], found["cli-present"]["exit_status"]) == (
        "fails",
        1,
    )
    assert code == 0


def test_a_container_check_reads_normalize_and_known_diffs_from_its_environment(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    script = (
        """test "$RELAY_NORMALIZE" = '["\\\\d\\\\d:\\\\d\\\\d"]' """
        """&& test "$RELAY_KNOWN_DIFFS" = '["^pid: "]'"""
    )

    def edit(checks: dict[str, Any]) -> None:
        checks["schema_version"] = "1.1"
        replace(
            checks,
            "report-replay",
            argv=["sh", "-c", script],
            normalize=[r"\d\d:\d\d"],
        )

    directory = prepared(repo, "refactor", acceptance=edit)
    code, document = proved(directory, capsys)
    task = document["tasks"][0]
    assert document["runner"] == "container"
    assert task["checks"][0]["classification"] == "passes"
    assert task["strength"] == "guard"
    assert code == 0


def live(marker: str) -> list[str]:
    """The ids of the containers, in any state, whose command holds `marker`."""
    listing = docker("ps", "--all", "--no-trunc", "--format", "{{.ID}}\t{{.Command}}")
    return [line.split("\t")[0] for line in listing.splitlines() if marker in line]


def until(found: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if found():
            return True
        time.sleep(0.5)
    return found()


@pytest.mark.parametrize("stop", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_an_interrupted_prove_leaves_no_container(repo: Repo, stop: signal.Signals) -> None:
    def add(checks: dict[str, Any]) -> None:
        checks["checks"].append(command("sleeps", "sh", "-c", SLEEP, timeout_seconds=600))

    def attach(directory: Path) -> None:
        path = directory / "run.yaml"
        path.write_text(
            path.read_text().replace("acceptance_checks: [", "acceptance_checks: [sleeps, ")
        )

    directory = prepared(repo, acceptance=add, touch=attach)
    child = subprocess.Popen(
        [sys.executable, "-c", DRIVER, "prove", str(directory)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        assert until(lambda: bool(live(SLEEP)), 180), "the check never started"
        child.send_signal(stop)
        child.wait(timeout=120)
        assert child.returncode != 0
        assert until(lambda: not live(SLEEP), 30), live(SLEEP)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        for leftover in live(SLEEP):
            docker("rm", "--force", "--volumes", leftover, check=False)
