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
            return subprocess.Popen(
                [sys.executable, "-c", code],
                stdout=handle,
                stderr=handle,
                start_new_session=True,
            )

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
    assert "::group::packages/cloud/tests/test_up_upgrade.py" in out
    assert "::group::packages/cloud/tests/test_up_signals.py" not in out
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


def test_when_the_unit_that_builds_ends_without_the_flag_nothing_more_starts_and_it_fails(
    capsys: pytest.CaptureFixture[str],
) -> None:
    record: list[tuple[str, dict[str, str]]] = []
    owner = T + "test_up_install.py"
    script = "import sys; sys.exit(1 if UNIT.endswith('install.py') else 0)"
    units = [T + "test_up_signals.py", T + "test_up_upgrade.py", owner]
    assert runner.run(units, 1, fake(script, record), lambda: None, poll=0.01) == 1
    assert [unit for unit, _ in record] == [owner]
    assert "ended without finishing the build" in capsys.readouterr().out


def test_a_process_still_running_at_the_deadline_is_ended_and_what_it_wrote_is_shown(
    capsys: pytest.CaptureFixture[str],
) -> None:
    script = "import time; print('so far', flush=True); time.sleep(60)"
    started = time.monotonic()
    code = runner.run(
        [T + "test_up_signals.py"], 1, fake(script, []), lambda: None, poll=0.05, deadline=1.0
    )
    out = capsys.readouterr().out
    assert code == 1
    assert time.monotonic() - started < 30
    assert "so far" in out
    assert "ended at the deadline" in out


def test_an_interrupt_ends_the_children_and_shows_what_each_has_written(
    tmp_path: Path,
) -> None:
    script = tmp_path / "interrupted.py"
    script.write_text(
        "import sys, subprocess, time, pathlib\n"
        "sys.path.insert(0, 'scripts')\n"
        "import ci_cloud_tests as r\n"
        "def start(unit, env, output):\n"
        "    with output.open('wb') as h:\n"
        "        return subprocess.Popen([sys.executable, '-c', 'import time; print(\"working\", flush=True); time.sleep(60)'], stdout=h, stderr=h, start_new_session=True)\n"
        "r.run(['packages/cloud/tests/test_up_signals.py'], 1, start, lambda: None, poll=0.05)\n"
    )
    root = Path(runner.__file__).resolve().parents[1]
    child = subprocess.Popen(
        [sys.executable, str(script)], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    time.sleep(2)
    child.terminate()
    out = child.communicate(timeout=30)[0].decode()
    assert child.returncode == 128 + 15
    assert "working" in out
    assert "ended with the run" in out


def test_parallel_below_one_is_refused() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        runner.run([T + "test_up_signals.py"], 0, fake("print(1)", []), lambda: None)
    with pytest.raises(SystemExit):
        runner.main(["--parallel", "0", T + "test_up_signals.py"])


def test_every_unit_but_the_registry_ones_installs_providers_from_the_mirror() -> None:
    record: list[tuple[str, dict[str, str]]] = []
    units = [T + "test_up_upgrade.py", T + "test_up_install.py", T + "test_up_signals.py"]
    made: list[Path] = []

    def mirror(folder: Path) -> Path:
        folder.mkdir()
        made.append(folder)
        return folder

    script = "flag = FLAG\nif flag:\n    open(flag, 'w').close()"
    code = runner.run(units, 3, fake(script, record), lambda: None, poll=0.01, mirror=mirror)
    assert code == 0
    by_unit = {unit: env.get("RELAY_TEST_PROVIDER_MIRROR") for unit, env in record}
    assert by_unit[T + "test_up_install.py"] is None
    assert by_unit[T + "test_up_upgrade.py"] == str(made[0])
    assert by_unit[T + "test_up_signals.py"] == str(made[0])
    assert not made[0].exists()


def test_without_a_mirror_the_run_adds_no_variable_for_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RELAY_TEST_PROVIDER_MIRROR", raising=False)
    record: list[tuple[str, dict[str, str]]] = []
    runner.run([T + "test_up_upgrade.py"], 1, fake("print(1)", record), lambda: None, poll=0.01)
    assert "RELAY_TEST_PROVIDER_MIRROR" not in record[0][1]


def test_a_mirror_that_cannot_be_made_fails_the_run_before_any_unit_starts(
    capsys: pytest.CaptureFixture[str],
) -> None:
    record: list[tuple[str, dict[str, str]]] = []

    def broken(folder: Path) -> Path:
        raise RuntimeError("could not download")

    code = runner.run(
        [T + "test_up_upgrade.py"], 1, fake("print(1)", record), lambda: None, mirror=broken
    )
    assert code == 1
    assert record == []
    assert "no provider mirror, so nothing runs: could not download" in capsys.readouterr().out


def test_the_registry_units_are_files_the_cloud_tests_have() -> None:
    assert runner.REGISTRY
    assert set(runner.SECONDS) >= runner.REGISTRY
    assert runner.OWNS_THE_BUILD in runner.REGISTRY


def test_every_run_ends_with_one_timing_line_a_file_longest_first_passing_or_not(
    capsys: pytest.CaptureFixture[str],
) -> None:
    script = (
        "import sys, time; time.sleep(0.4 if UNIT.endswith('a.py') else 0.1);"
        " sys.exit(UNIT.endswith('b.py') and 1 or 0)"
    )
    units = [T + "test_a.py", T + "test_b.py"]
    assert runner.run(units, 2, fake(script, []), lambda: None, poll=0.01) == 1
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("timing ")]
    assert [line.split()[4] for line in lines[:2]] == ["0", "1"]
    assert lines[0].endswith(T + "test_a.py")
    assert lines[1].endswith(T + "test_b.py")
    assert lines[2].endswith("s whole run")


def test_timings_lists_seconds_longest_first_then_the_whole_run() -> None:
    text = runner.timings([("x", 12.4, 0), ("y", 661.0, 0), ("z", 3.0, 1)], 700.2)
    assert text.splitlines() == [
        "timing 661 s exit 0 y",
        "timing 12 s exit 0 x",
        "timing 3 s exit 1 z",
        "timing 700 s whole run",
    ]
