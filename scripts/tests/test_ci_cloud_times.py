import json
from pathlib import Path

import ci_cloud_tests as runner
import ci_cloud_times as times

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


def test_the_script_rewrites_the_pinned_seconds_and_leaves_the_rest(
    tmp_path: Path, monkeypatch: object
) -> None:
    before = json.loads(runner.TIMES.read_text("utf-8"))
    copy = tmp_path / "ci_times.json"
    copy.write_text(json.dumps(before))
    log = tmp_path / "log.txt"
    log.write_text(f"{G}test_down.py (999 s, exit 0)\n")
    monkeypatch.setattr(runner, "TIMES", copy)  # type: ignore[attr-defined]
    assert times.main([str(log)]) == 0
    after = json.loads(copy.read_text("utf-8"))
    assert after["pinned"]["seconds"]["test_down.py"] == 999
    assert after["newer"] == before["newer"]
    assert after["joined"] == before["joined"]
    assert (
        after["pinned"]["seconds"]["test_down_race.py"]
        == before["pinned"]["seconds"]["test_down_race.py"]
    )
