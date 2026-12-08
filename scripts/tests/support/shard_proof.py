"""Collect a selection with and without each shard, and say which tests the shards drop or double."""

import atexit
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
_helper: list[subprocess.Popen[str]] = []


def problems(report: dict[str, list[str]]) -> dict[str, list[str]]:
    """What the shards fail to run, run twice, or run empty; all empty when they are the whole."""
    whole = Counter(report["all"])
    shards = [Counter(ids) for spec, ids in report.items() if spec != "all"]
    total = sum(shards, Counter())
    return {
        "dropped": sorted((whole - total).elements()),
        "doubled": sorted((total - whole).elements()),
        "empty": [spec for spec, ids in report.items() if spec != "all" and not ids],
    }


def helper() -> subprocess.Popen[str]:
    if not _helper or _helper[0].poll() is not None:
        _helper[:] = [
            subprocess.Popen(
                [sys.executable, str(Path(__file__).with_name("collect_ids.py"))],
                cwd=ROOT,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
        ]
        atexit.register(_helper[0].kill)
    return _helper[0]


def ids_for(args: list[str]) -> list[str]:
    """The ids pytest keeps for `args`, from one process that imports the tests once and runs
    pytest in it for each request, through the root conftest."""
    process = helper()
    assert process.stdin is not None
    assert process.stdout is not None
    process.stdin.write(json.dumps(args) + "\n")
    process.stdin.flush()
    line = process.stdout.readline()
    assert line, f"the collecting process ended with {process.wait()} for {args}"
    answer = json.loads(line)
    assert answer["code"] in (0, 5), f"pytest exited {answer['code']} for {args}"
    ids: list[str] = answer["ids"]
    return ids


def collect_real(args: list[str], specs: list[str]) -> dict[str, list[str]]:
    """The ids pytest keeps for `args`, as "all", and with `--shard SPEC` added for each spec."""
    report = {"all": ids_for(args)}
    for spec in specs:
        report[spec] = ids_for([*args, "--shard", spec])
    return report
