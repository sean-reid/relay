"""Collect a selection with and without each shard, and say which tests the shards drop or double."""

import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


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


IDS = re.compile(r"^[\w/.\-]+\.py::\S.*$")


def collect_real(args: list[str], specs: list[str]) -> dict[str, list[str]]:
    """The ids pytest collects for `args`, as "all", and with `--shard SPEC` added for each spec,
    each through the root conftest the way CI runs it."""
    report: dict[str, list[str]] = {}
    for name, extra in [("all", []), *((spec, ["--shard", spec]) for spec in specs)]:
        done = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", *args, *extra],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
        report[name] = [line for line in done.stdout.splitlines() if IDS.match(line)]
    return report
