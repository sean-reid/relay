"""Pins the cloud test times in packages/cloud/ci_times.json to what CI runs measured.

    python3 scripts/ci_cloud_times.py [--pinned LOG...] [--newer LOG...]

Each LOG is the text of a green cloud job, with lines like
`1234 ##[group]packages/cloud/tests/test_down.py (534 s, exit 0)`. The job's OpenTofu decides the
option: the logs of the pinned version go after --pinned and those of the newer version after
--newer, because the lines do not say which job wrote them. A file's seconds become the longest it
took in any log of its version. Files that share a process take the process's longest time less
what their partners are already pinned at. A test file with no pin yet gets one from its
measurement, and a pin for a file that is gone is dropped. Failed runs and files with no
measurement are left as they are, and the newer version only re-times the files it already has.

The pins are then recorded as measured with the runner's SIDE_BY_SIDE files at once, so the logs
must come from jobs run at that number. A job that ran fewer says so on each file's line, and
those seconds are scaled up by the runner's estimate of what another file at once costs.

With --raise-only a measurement below a file's pin leaves the pin as it is, for logs of one run.

The logs must come from runs of the current tree: a log from before a file was split would pin
the split file to its whole-file time.
"""

import argparse
import json
import re
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

import ci_cloud_tests as runner

LINE = re.compile(r"##\[group\]packages/cloud/tests/(\S+) \((\d+) s, exit 0(?:, (\d+) at once)?\)")


def longest(lines: Iterable[str]) -> dict[str, int]:
    """The longest seconds of each unit, a unit being its files joined by commas."""
    found: dict[str, int] = {}
    for line in lines:
        if match := LINE.search(line):
            unit = match[1].replace("packages/cloud/tests/", "")
            took = int(match[2])
            if match[3]:
                took = round(took * runner.cost(runner.SIDE_BY_SIDE) / runner.cost(int(match[3])))
            found[unit] = max(found.get(unit, 0), took)
    return found


def pin(
    seconds: dict[str, int],
    joined: Sequence[Sequence[str]],
    measured: dict[str, int],
    files: set[str],
    raise_only: bool = False,
) -> dict[str, int]:
    pinned = {name: took for name, took in seconds.items() if name in files}
    partners = {name: names for names in joined for name in names}
    for unit, took in measured.items():
        names = unit.split(",")
        if names[0] not in files:
            continue
        rest = sum(pinned.get(name, 0) for name in partners.get(names[0], names)[1:])
        found = max(took - rest, 1)
        pinned[names[0]] = max(found, pinned.get(names[0], 0)) if raise_only else found
    return pinned


def read(paths: Iterable[str]) -> dict[str, int]:
    return longest(line for path in paths for line in Path(path).read_text("utf-8").splitlines())


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--pinned", nargs="+", default=[], metavar="LOG")
    parser.add_argument("--newer", nargs="+", default=[], metavar="LOG")
    parser.add_argument(
        "--raise-only", action="store_true", help="never lower a pin, for a log of few runs"
    )
    arguments = parser.parse_args(argv)
    if not arguments.pinned and not arguments.newer:
        parser.error("name the logs of at least one OpenTofu version")
    data = json.loads(runner.TIMES.read_text("utf-8"))
    if arguments.pinned:
        data["pinned"]["lanes"] = runner.SIDE_BY_SIDE
        data["pinned"]["seconds"] = pin(
            data["pinned"]["seconds"],
            data["joined"],
            read(arguments.pinned),
            runner.marked_files(),
            arguments.raise_only,
        )
    if arguments.newer:
        newer = data["newer"]["seconds"]
        data["newer"]["seconds"] = pin(
            newer, data["joined"], read(arguments.newer), set(newer), arguments.raise_only
        )
    runner.TIMES.write_text(json.dumps(data, indent=1) + "\n", "utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
