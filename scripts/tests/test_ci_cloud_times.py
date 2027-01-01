import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import ci_cloud_tests as runner
import ci_cloud_times as times
import pytest

G = "1 ##[group]packages/cloud/tests/"


def test_the_longest_passing_run_of_each_unit_is_kept() -> None:
    lines = [
        f"{G}test_a.py (100 s, exit 0)",
        f"{G}test_a.py (140 s, exit 0)",
        f"{G}test_a.py (900 s, exit 1)",
        f"{G}test_b.py,packages/cloud/tests/test_c.py (50 s, exit 0)",
        "not a group line",
    ]
    assert times.longest(lines) == {"test_a.py": 140, "test_b.py,test_c.py": 50}


def test_seconds_from_a_job_that_ran_fewer_files_are_scaled_to_the_pinned_number(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def start(unit: str, env: dict[str, str], output: Path) -> "subprocess.Popen[bytes]":
        with output.open("wb") as handle:
            return subprocess.Popen(
                [sys.executable, "-c", "pass"], stdout=handle, start_new_session=True
            )

    units = [f"packages/cloud/tests/test_{name}.py" for name in "abc"]
    for parallel in (2, 3):
        assert runner.run(units, parallel, start, lambda: None, poll=0.01) == 0
        # The Actions log shows a ::group:: command as ##[group].
        printed = capsys.readouterr().out.replace("::group::", "##[group]")
        assert ("exit 0, 2 at once)" in printed) == (parallel == 2)
        assert set(times.longest(printed.splitlines())) == {f"test_{n}.py" for n in "abc"}
    line = f"{G}test_a.py (169 s, exit 0, 2 at once)"
    assert times.longest([line]) == {"test_a.py": 200}


def test_a_joined_unit_pins_its_first_file_to_the_rest_of_the_unit_time() -> None:
    seconds = {"test_b.py": 30, "test_c.py": 10, "test_d.py": 5, "test_e.py": 7}
    joined = [["test_b.py", "test_c.py"]]
    files = set(seconds)
    pinned = times.pin(
        seconds, joined, {"test_b.py,test_c.py": 60, "test_d.py": 9, "test_gone.py": 400}, files
    )
    assert pinned == {"test_b.py": 50, "test_c.py": 10, "test_d.py": 9, "test_e.py": 7}


def test_a_new_file_is_pinned_and_a_file_that_is_gone_is_dropped() -> None:
    pinned = times.pin(
        {"test_old.py": 90}, [], {"test_new.py": 120, "test_old.py": 80}, {"test_new.py"}
    )
    assert pinned == {"test_new.py": 120}


def run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *arguments: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    before = json.loads(runner.TIMES.read_text("utf-8"))
    copy = tmp_path / "ci_times.json"
    copy.write_text(json.dumps(before))
    monkeypatch.setattr(runner, "TIMES", copy)
    assert times.main(list(arguments)) == 0
    return before, json.loads(copy.read_text("utf-8"))


def test_pinned_logs_rewrite_the_pinned_seconds_and_leave_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "log.txt"
    log.write_text(f"{G}test_down.py (999 s, exit 0)\n")
    before, after = run(tmp_path, monkeypatch, "--pinned", str(log))
    assert after["pinned"]["seconds"]["test_down.py"] == 999
    assert after["newer"] == before["newer"]
    assert after["joined"] == before["joined"]
    other = "test_down_race.py"
    assert after["pinned"]["seconds"][other] == before["pinned"]["seconds"][other]


def test_a_newer_job_line_leaves_the_pin_alone_and_only_re_times_the_newer_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "newer.txt"
    log.write_text(f"{G}test_up_apply_failures.py (111 s, exit 0)\n{G}test_down.py (5 s, exit 0)\n")
    before, after = run(tmp_path, monkeypatch, "--newer", str(log))
    assert after["pinned"] == before["pinned"]
    assert after["newer"]["seconds"]["test_up_apply_failures.py"] == 111
    assert "test_down.py" not in after["newer"]["seconds"]
    assert after["newer"]["tofu"] == before["newer"]["tofu"]


def test_raise_only_keeps_the_higher_of_the_pin_and_the_measurement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "log.txt"
    log.write_text(f"{G}test_down.py (100 s, exit 0)\n{G}test_down_race.py (900 s, exit 0)\n")
    before, after = run(tmp_path, monkeypatch, "--raise-only", "--pinned", str(log))
    assert after["pinned"]["seconds"]["test_down.py"] == before["pinned"]["seconds"]["test_down.py"]
    assert after["pinned"]["seconds"]["test_down_race.py"] == 900


def test_the_help_says_the_logs_must_come_from_the_current_tree(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        times.main(["--help"])
    assert "current tree" in capsys.readouterr().out


def test_a_pinned_rewrite_records_the_lanes_the_runner_runs_and_the_runner_reads_them_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = tmp_path / "ci_times.json"
    data: dict[str, Any] = json.loads(runner.TIMES.read_text("utf-8"))
    data["pinned"]["lanes"] = 9
    copy.write_text(json.dumps(data))
    log = tmp_path / "log.txt"
    log.write_text(f"{G}test_down.py (500 s, exit 0)\n")
    monkeypatch.setattr(runner, "TIMES", copy)
    monkeypatch.setattr(runner, "SIDE_BY_SIDE", 3)
    assert times.main(["--pinned", str(log)]) == 0
    assert json.loads(copy.read_text("utf-8"))["pinned"]["lanes"] == 3
    assert (
        json.loads(
            Path(__file__).parents[2].joinpath("packages/cloud/ci_times.json").read_text("utf-8")
        )["pinned"]["lanes"]
        == runner.PINNED_SIDE_BY_SIDE
    )
