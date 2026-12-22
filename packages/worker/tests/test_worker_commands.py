"""relay-worker lifecycle beat and relay-worker images build, through main."""

import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from relay_controller import dockerio
from relay_controller.dockerio import SandboxError
from relay_controller.environments import ENVIRONMENTS
from relay_controller.heartbeat import Beacon
from relay_store.backend import file_backend
from relay_store.local_lifecycle import FILE
from relay_worker.main import main


def write_heartbeat(root: Path, pid: int, stopped: bool = False) -> None:
    beacon = Beacon(root, lambda: datetime.now(UTC), print, pid, started_at=datetime.now(UTC))
    beacon.between(5, "carry run-1")
    if stopped:
        beacon.stopped(5, "carry run-1", idle=True)


def beat_command(root: Path) -> int:
    return main(["lifecycle", "beat", "--store", str(root)])


def test_a_live_loops_beat_reaches_the_store(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "store"
    backend = file_backend(root)
    write_heartbeat(backend.scratch.root, os.getpid())
    assert beat_command(root) == 0
    record = backend.lifecycle.read()
    assert record is not None
    assert record.beat is not None
    assert (record.beat.cycle, record.beat.step) == (5, None)
    assert capsys.readouterr().err == ""


def test_no_loop_is_exit_0_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "store"
    assert beat_command(root) == 0
    assert "no live loop" in capsys.readouterr().err
    assert file_backend(root).lifecycle.read() is None


def test_a_loop_whose_process_is_gone_is_not_alive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "store"
    backend = file_backend(root)
    finished = subprocess.Popen([sys.executable, "-c", "pass"])
    finished.wait()
    write_heartbeat(backend.scratch.root, finished.pid)
    assert beat_command(root) == 0
    assert "its process is gone" in capsys.readouterr().err
    assert backend.lifecycle.read() is None


def test_a_loop_that_stopped_idle_is_not_alive(tmp_path: Path) -> None:
    root = tmp_path / "store"
    backend = file_backend(root)
    write_heartbeat(backend.scratch.root, os.getpid(), stopped=True)
    assert beat_command(root) == 0
    assert backend.lifecycle.read() is None


def test_a_damaged_lifecycle_record_makes_the_beat_exit_nonzero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "store"
    backend = file_backend(root)
    write_heartbeat(backend.scratch.root, os.getpid())
    (root / FILE).write_text("{not json")
    assert beat_command(root) == 1
    assert "the store refused the beat (DamagedLifecycleError)" in capsys.readouterr().err


class Docker:
    """The docker command line as the images command sees it: which tags exist, which builds fail."""

    def __init__(self) -> None:
        self.tags: set[str] = set()
        self.built: list[str] = []
        self.failing: set[str] = set()
        self.down = False

    def __call__(self, *args: str, check: bool = True, timeout: float | None = 120) -> str:
        if self.down:
            raise SandboxError(f"docker {args[0]} failed: the daemon is not running")
        if args[:2] == ("image", "inspect"):
            return "sha256:1234\n" if args[-1] in self.tags else ""
        if args[0] == "build":
            tag = args[args.index("--tag") + 1]
            if tag.split(":")[0] in self.failing:
                raise SandboxError("docker build failed: step 3 returned 1")
            self.tags.add(tag)
            self.built.append(tag)
        return ""


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch) -> Docker:
    fake = Docker()
    monkeypatch.setattr(dockerio, "docker", fake)
    return fake


def lines(capsys: pytest.CaptureFixture[str]) -> tuple[list[str], list[str]]:
    captured = capsys.readouterr()
    return captured.out.splitlines(), captured.err.splitlines()


def built_lines(out: list[str]) -> list[str]:
    return [line.split(" built in ")[0] for line in out if " built in " in line]


def tags_of(*names: str) -> list[str]:
    return sorted(spec.tag for key, spec in ENVIRONMENTS.items() if key in names or not names)


def test_every_missing_image_is_built_and_a_second_run_finds_them_present(
    docker: Docker, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["images", "build"]) == 0
    out, err = lines(capsys)
    assert sorted(built_lines(out)) == tags_of()
    assert err == []
    assert sorted(docker.built) == tags_of()
    assert main(["images", "build"]) == 0
    out, _ = lines(capsys)
    assert sorted(out) == sorted(f"{tag} present" for tag in tags_of())
    assert len(docker.built) == len(tags_of())


def test_a_failed_build_is_a_nonzero_exit_and_the_others_are_still_built(
    docker: Docker, capsys: pytest.CaptureFixture[str]
) -> None:
    docker.failing = {"relay-lean-sandbox"}
    assert main(["images", "build"]) == 1
    out, err = lines(capsys)
    built = tags_of(
        "shell@project",
        "generic@1",
        "go@1.27",
        "rust@1.100",
        "node@26",
        "node@26-browser",
        "ops@1",
        "tofu@1",
        "lean@4.37.0",
    )
    (lean,) = tags_of("lean@4.36.0")
    assert sorted(built_lines(out)) == sorted(built)
    assert err == [f"{lean} failed: docker build failed: step 3 returned 1"]


def test_an_image_whose_base_fails_to_build_fails_with_it_and_the_others_still_build(
    docker: Docker, capsys: pytest.CaptureFixture[str]
) -> None:
    docker.failing = {"relay-node"}
    assert main(["images", "build"]) == 1
    out, err = lines(capsys)
    built = tags_of(*(name for name in ENVIRONMENTS if name not in ("node@26", "node@26-browser")))
    assert sorted(built_lines(out)) == sorted(built)
    (node,) = tags_of("node@26")
    (browser,) = tags_of("node@26-browser")
    assert err == [
        f"{node} failed: docker build failed: step 3 returned 1",
        f"{browser} failed: docker build failed: step 3 returned 1",
    ]
    assert not [call for call in docker.built if "relay-node-browser" in " ".join(call)]


def test_without_docker_nothing_is_built_and_the_exit_is_nonzero(
    docker: Docker, capsys: pytest.CaptureFixture[str]
) -> None:
    docker.down = True
    assert main(["images", "build"]) == 1
    out, err = lines(capsys)
    assert out == []
    assert err == ["Docker is not answering, so no image was built"]
    assert docker.built == []


def test_it_needs_no_store_and_no_provider_key(
    docker: Docker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in ("RELAY_PROVIDER_API_KEY", "RELAY_STORE", "RELAY_TABLE_NAME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert main(["images", "build"]) == 0
    assert not (tmp_path / "home").exists()


def test_the_loop_help_lists_the_idle_options_and_status_10(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        main(["loop", "--help"])
    help_text = " ".join(capsys.readouterr().out.split())
    assert "--exit-when-idle SECONDS" in help_text
    assert "--min-uptime SECONDS" in help_text
    assert "10 when it stopped for want of work" in help_text
    assert "and 1 when it stopped for want of work but could not record" in help_text


def test_a_nonpositive_idle_time_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as refused:
        main(["loop", "--month-limit-usd", "5", "--exit-when-idle", "0"])
    assert refused.value.code == 2
    assert "must be more than zero seconds" in capsys.readouterr().err


def test_an_image_that_fails_with_any_error_is_reported_and_the_others_still_build(
    docker: Docker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real = docker.__call__

    def timing_out(*args: str, check: bool = True, timeout: float | None = 120) -> str:
        if args[0] == "build" and "relay-lean-sandbox" in args[args.index("--tag") + 1]:
            raise subprocess.TimeoutExpired("docker", 1)
        return real(*args, check=check, timeout=timeout)

    monkeypatch.setattr(dockerio, "docker", timing_out)
    assert main(["images", "build"]) == 1
    out, err = lines(capsys)
    built = tags_of(
        "shell@project",
        "generic@1",
        "go@1.27",
        "rust@1.100",
        "node@26",
        "node@26-browser",
        "ops@1",
        "tofu@1",
        "lean@4.37.0",
    )
    assert sorted(built_lines(out)) == sorted(built)
    assert len(err) == 1
    assert err[0].startswith(f"{tags_of('lean@4.36.0')[0]} failed:")


def test_a_bad_store_configuration_is_exit_1_for_the_beat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RELAY_STORE", str(tmp_path / "store"))
    monkeypatch.setenv("RELAY_TABLE_NAME", "table")
    assert main(["lifecycle", "beat"]) == 1
    assert "the store could not be opened" in capsys.readouterr().err
