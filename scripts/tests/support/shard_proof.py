"""Collect a test selection once and say which tests the shards of it drop or double."""

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SUPPORT = Path(__file__).resolve().parent


def collect(args: list[str], specs: list[str], report: Path) -> dict[str, list[str]]:
    """The ids pytest collects for `args`, as "all", and the ids each `--shard` spec keeps."""
    path = os.pathsep.join(filter(None, [str(SUPPORT), os.environ.get("PYTHONPATH", "")]))
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "shard_report", *args],
        cwd=ROOT,
        env={
            **os.environ,
            "PYTHONPATH": path,
            "SHARD_REPORT": str(report),
            "SHARD_SPECS": " ".join(specs),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    found: dict[str, list[str]] = json.loads(report.read_text("utf-8"))
    return found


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
