import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import ci_shards

ROOT = Path(__file__).resolve().parents[2]


def test_a_spec_names_a_table_and_a_shard_of_a_count() -> None:
    assert ci_shards.parse("tests:2/4") == ("tests", 2, 4)
    for bad in ("2/4", "tests:0/4", "tests:5/4", "tests:a/b", "tests:2", ":1/2"):
        with pytest.raises(ValueError, match="--shard wants"):
            ci_shards.parse(bad)


def test_every_file_lands_in_exactly_one_shard() -> None:
    files = [f"t/test_{n}.py" for n in range(40)]
    seconds = {path: float(n % 7) for n, path in enumerate(files[:30])}
    shards = ci_shards.split(files, seconds, 4)
    assert sorted(path for shard in shards for path in shard) == sorted(files)
    assert ci_shards.split(files, seconds, 4) == shards
    assert ci_shards.split(reversed(files), seconds, 4) == shards


def test_a_heavy_file_gets_a_shard_to_itself() -> None:
    seconds = {"big.py": 100.0, "a.py": 10.0, "b.py": 10.0, "c.py": 10.0, "d.py": 10.0}
    shards = ci_shards.split(seconds, seconds, 2)
    assert ["big.py"] in shards


def test_a_file_without_a_timing_costs_the_median_and_is_not_dropped() -> None:
    seconds = {"a.py": 1.0, "b.py": 9.0, "c.py": 5.0}
    shards = ci_shards.split(["a.py", "b.py", "c.py", "new.py"], seconds, 2)
    assert sorted(path for shard in shards for path in shard) == ["a.py", "b.py", "c.py", "new.py"]
    assert ci_shards.split(["x.py", "y.py"], {}, 2) == [["x.py"], ["y.py"]]


def test_more_shards_than_files_leave_some_empty_and_drop_nothing() -> None:
    shards = ci_shards.split(["a.py", "b.py"], {}, 5)
    assert sorted(path for shard in shards for path in shard) == ["a.py", "b.py"]


def test_the_table_is_rewritten_sorted_without_files_that_are_gone(tmp_path: Path) -> None:
    table = tmp_path / "table.json"
    table.write_text(json.dumps({"tests": {"scripts/ci_shards.py": 9.0}, "other": {}}))
    ci_shards.merge("tests", [{"scripts/ci_shard_plugin.py": 1.234, "gone/test_x.py": 3.0}], table)
    assert ci_shards.load("tests", table) == {
        "scripts/ci_shard_plugin.py": 1.2,
        "scripts/ci_shards.py": 9.0,
    }
    assert list(json.loads(table.read_text())) == ["other", "tests"]
    assert ci_shards.load("missing", tmp_path / "none.json") == {}


def test_the_shipped_table_names_only_files_that_exist() -> None:
    tables = json.loads(ci_shards.TABLE.read_text("utf-8"))
    assert tables["tests"]
    for table in tables.values():
        assert [path for path in table if not (ROOT / path).exists()] == []


TREE = {
    f"test_{name}.py": f"def test_{name}_a(): ...\ndef test_{name}_b(): ...\n" for name in "abcde"
}


def run_shard(tree: Path, spec: str, *extra: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "scripts")])}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "conftest", "-q", "--shard", spec, *extra],
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_pytest_runs_the_files_of_its_shard_and_records_what_each_took(tmp_path: Path) -> None:
    for name, text in TREE.items():
        (tmp_path / name).write_text(text)
    seen: list[str] = []
    for k in (1, 2):
        record = tmp_path / f"record-{k}.json"
        done = run_shard(tmp_path, f"none:{k}/2", "--shard-record", str(record), "-rA")
        assert done.returncode == 0, done.stdout + done.stderr
        assert f"shard none:{k}/2:" in done.stdout
        assert "::warning::" in done.stdout
        files = sorted(json.loads(record.read_text()))
        seen += files
        assert done.stdout.count("PASSED") == 2 * len(files)
    assert sorted(seen) == sorted(TREE)


def test_pytest_refuses_a_shard_it_cannot_read(tmp_path: Path) -> None:
    (tmp_path / "test_a.py").write_text("def test_a(): ...\n")
    done = run_shard(tmp_path, "none:3/2")
    assert done.returncode != 0
    assert "--shard wants NAME:K/N" in done.stdout + done.stderr


def test_files_recorded_at_zero_seconds_still_spread_over_the_shards() -> None:
    files = [f"t/test_{n}.py" for n in range(8)]
    shards = ci_shards.split(files, dict.fromkeys(files, 0.0), 4)
    assert [len(shard) for shard in shards] == [2, 2, 2, 2]
