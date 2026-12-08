import subprocess
import sys
import time
from pathlib import Path

import ci_cloud_tests as runner
import pytest

T = "packages/cloud/tests/"


def fake(script: str, record: list[tuple[str, dict[str, str]]]) -> runner.Starter:
    """Starts a small Python program in place of pytest and notes what it was started with."""

    def start(unit: str, env: dict[str, str], output: Path) -> "subprocess.Popen[bytes]":
        record.append((unit, env))
        code = script.replace("UNIT", repr(unit)).replace(
            "FLAG", repr(env.get("RELAY_TEST_BUILT_FLAG"))
        )
        with output.open("wb") as handle:
            return subprocess.Popen([sys.executable, "-c", code], stdout=handle, stderr=handle)

    return start


def test_the_longest_unit_starts_first_and_a_comma_joins_files_into_one_process() -> None:
    units = [
        T + "test_up_whole.py",
        T + "test_up_recovery.py",
        f"{T}test_up_worker.py,{T}test_up_install.py",
    ]
    assert runner.longest_first(units)[0] == units[2]
    assert runner.pytest_command(units[2])[-2:] == [
        T + "test_up_worker.py",
        T + "test_up_install.py",
    ]


def test_every_unit_gets_a_plugin_cache_of_its_own_and_the_packages_are_built_once() -> None:
    record: list[tuple[str, dict[str, str]]] = []
    built: list[int] = []
    units = [T + "test_up_upgrade.py", T + "test_up_signals.py", T + "test_platform_plan.py"]
    code = runner.run(units, 2, fake("print(1)", record), lambda: built.append(1), poll=0.01)
    assert code == 0
    assert built == [1]
    caches = [env["RELAY_TEST_PLUGINS"] for _, env in record]
    assert len(set(caches)) == 3
    assert all(env["RELAY_TEST_SHARED_BUILD"] == "1" for _, env in record)


def test_a_failed_unit_fails_the_run_and_its_output_is_printed_whole(
    capsys: pytest.CaptureFixture[str],
) -> None:
    script = (
        "import sys; print('boom from', UNIT); sys.exit(UNIT.endswith('signals.py') and 1 or 0)"
    )
    units = [T + "test_up_signals.py", T + "test_up_upgrade.py"]
    code = runner.run(units, 2, fake(script, []), lambda: None, poll=0.01)
    out = capsys.readouterr().out
    assert code == 1
    assert "boom from packages/cloud/tests/test_up_signals.py" in out
    assert "boom from packages/cloud/tests/test_up_upgrade.py" in out


def test_the_unit_that_builds_starts_alone_and_the_rest_wait_for_its_flag() -> None:
    record: list[tuple[str, dict[str, str]]] = []
    started: dict[str, float] = {}

    def start(unit: str, env: dict[str, str], output: Path) -> "subprocess.Popen[bytes]":
        started[unit] = time.monotonic()
        return fake(
            "import os, time, pathlib\n"
            "time.sleep(1.0)\n"
            "flag = FLAG\n"
            "pathlib.Path(flag).touch() if flag else None\n"
            "time.sleep(0.3)\n",
            record,
        )(unit, env, output)

    owner = T + "test_up_install.py"
    other = T + "test_up_signals.py"
    built: list[int] = []
    assert runner.run([other, owner], 3, start, lambda: built.append(1), poll=0.02) == 0
    assert built == []
    assert record[0][0] == owner
    assert "RELAY_TEST_BUILT_FLAG" in record[0][1]
    assert "RELAY_TEST_BUILT_FLAG" not in record[1][1]
    assert started[other] - started[owner] >= 0.9


def test_without_the_unit_that_builds_the_packages_are_built_before_anything_starts() -> None:
    order: list[str] = []
    record: list[tuple[str, dict[str, str]]] = []

    def start(unit: str, env: dict[str, str], output: Path) -> "subprocess.Popen[bytes]":
        order.append("start")
        return fake("print(1)", record)(unit, env, output)

    runner.run([T + "test_up_signals.py"], 3, start, lambda: order.append("build"), poll=0.01)
    assert order == ["build", "start"]
