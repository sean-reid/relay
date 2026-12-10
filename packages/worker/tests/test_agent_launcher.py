"""The launcher agent_main hands the SDK in place of the CLI: what it refuses and what it passes on."""

import importlib
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from relay_worker.sdk_worker import AGENT_MAIN

try:
    importlib.import_module("claude_agent_sdk")
except ModuleNotFoundError as missing:
    if os.environ.get("RELAY_REQUIRE_AGENT") == "1" or missing.name != "claude_agent_sdk":
        raise
    pytest.skip("claude_agent_sdk is not installed", allow_module_level=True)

KEY = "relay-" + "k" * 43
ENV = shutil.which("env") or "/usr/bin/env"


def agent_main() -> Any:
    spec = importlib.util.spec_from_file_location("agent_main_for_launcher", AGENT_MAIN)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def program(tmp_path: Path, mode: int) -> str:
    """A program that prints its environment, with the given permissions."""
    path = tmp_path / "prog"
    shutil.copy(ENV, path)
    path.chmod(mode)
    return str(path)


def dumpable(tmp_path: Path, value: str) -> str:
    path = tmp_path / "suid_dumpable"
    path.write_text(f"{value}\n")
    return str(path)


def start(
    tmp_path: Path, cli: str, suid: str, *, key: bool = True, enforce: bool = True
) -> subprocess.CompletedProcess[str]:
    launcher = agent_main().launcher(str(tmp_path), cli, suid, enforce)
    env = {"RELAY_ATTEMPT_KEY": KEY} if key else {}
    return subprocess.run([launcher], env=env, capture_output=True, text=True, timeout=30)


def test_the_launcher_runs_isolated() -> None:
    assert agent_main().LAUNCHER.splitlines()[0].endswith(" -I")


@pytest.mark.skipif(sys.platform != "linux", reason="macOS kills a copied system binary")
def test_the_launcher_starts_an_unreadable_cli_with_the_key_in_a_pipe_only(tmp_path: Path) -> None:
    done = start(tmp_path, program(tmp_path, 0o111), dumpable(tmp_path, "0"))
    assert done.returncode == 0, done.stderr
    assert "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR=" in done.stdout
    assert "RELAY_ATTEMPT_KEY" not in done.stdout
    assert KEY not in done.stdout


def test_the_launcher_refuses_a_cli_it_can_read(tmp_path: Path) -> None:
    done = start(tmp_path, program(tmp_path, 0o755), dumpable(tmp_path, "0"))
    assert done.returncode != 0
    assert "is readable" in done.stderr
    assert KEY not in done.stdout + done.stderr


def test_the_launcher_refuses_a_host_where_suid_dumpable_is_1(tmp_path: Path) -> None:
    done = start(tmp_path, program(tmp_path, 0o111), dumpable(tmp_path, "1"))
    assert done.returncode != 0
    assert "fs.suid_dumpable is 1" in done.stderr


def test_the_launcher_refuses_to_run_without_a_key(tmp_path: Path) -> None:
    done = start(tmp_path, program(tmp_path, 0o111), dumpable(tmp_path, "0"), key=False)
    assert done.returncode != 0
    assert "no key reached the launcher" in done.stderr


def test_a_local_run_may_start_a_readable_cli(tmp_path: Path) -> None:
    cli = tmp_path / "prog"
    cli.write_text("#!/bin/sh\nexit 0\n")
    cli.chmod(0o755)
    done = start(tmp_path, str(cli), dumpable(tmp_path, "1"), enforce=False)
    assert done.returncode == 0, done.stderr
