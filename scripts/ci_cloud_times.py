"""Pins the cloud test times in packages/cloud/ci_times.json to what CI runs measured.

    python3 scripts/ci_cloud_times.py LOG...

Each LOG is the text of a green cloud job, with lines like
`1234 ##[group]packages/cloud/tests/test_down.py (534 s, exit 0)`. A file's pinned seconds become
the longest it took in any log. Files that share a process take the process's longest time less
what their partners are already pinned at. A test file with no pin yet gets one from its
measurement, and a pin for a file that is gone is dropped. Failed runs, files with no
measurement, and the newer OpenTofu's times are left as they are.
"""

import json
import re
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

import ci_cloud_tests as runner

LINE = re.compile(r"##\[group\]packages/cloud/tests/(\S+) \((\d+) s, exit 0\)")


def longest(lines: Iterable[str]) -> dict[str, int]:
    """The longest seconds of each unit, a unit being its files joined by commas."""
    found: dict[str, int] = {}
    for line in lines:
        if match := LINE.search(line):
            unit = match[1].replace("packages/cloud/tests/", "")
            found[unit] = max(found.get(unit, 0), int(match[2]))
    return found


def pin(
    seconds: dict[str, int],
    joined: Sequence[Sequence[str]],
    measured: dict[str, int],
    files: set[str],
) -> dict[str, int]:
    pinned = {name: took for name, took in seconds.items() if name in files}
    partners = {name: names for names in joined for name in names}
    for unit, took in measured.items():
        names = unit.split(",")
        if names[0] not in files:
            continue
        rest = sum(pinned.get(name, 0) for name in partners.get(names[0], names)[1:])
        pinned[names[0]] = max(took - rest, 1)
    return pinned


def main(argv: Sequence[str]) -> int:
    if not argv:
        print("name the logs to read", file=sys.stderr)
        return 2
    measured = longest(line for path in argv for line in Path(path).read_text("utf-8").splitlines())
    data = json.loads(runner.TIMES.read_text("utf-8"))
    data["pinned"]["seconds"] = pin(
        data["pinned"]["seconds"], data["joined"], measured, runner.marked_files()
    )
    runner.TIMES.write_text(json.dumps(data, indent=1) + "\n", "utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
