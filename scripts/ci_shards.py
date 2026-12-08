"""Split the tests a CI job runs into shards of whole files, balanced by recorded seconds.

pytest takes `--shard NAME:K/N` and keeps the files that shard K of N is given. A file costs at
least MINIMUM seconds, what importing and collecting it takes, and one with no recorded time
costs the median of the recorded ones, so a stale table makes the shards uneven and
never drops a file. After a run, refresh the table from the files each shard wrote:

    pytest --shard tests:2/4 --shard-record shard-2.json ...
    python3 scripts/ci_shards.py merge tests shard-1.json shard-2.json ...
"""

import json
import statistics
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MINIMUM = 1.0
TABLE = ROOT / "scripts" / "ci_timings.json"


def parse(spec: str) -> tuple[str, int, int]:
    """`tests:2/4` as ("tests", 2, 4)."""
    name, _, fraction = spec.partition(":")
    index, _, count = fraction.partition("/")
    if not (name and index.isdigit() and count.isdigit() and 1 <= int(index) <= int(count)):
        raise ValueError(f"--shard wants NAME:K/N with 1 <= K <= N, not {spec!r}")
    return name, int(index), int(count)


def split(files: Iterable[str], seconds: Mapping[str, float], count: int) -> list[list[str]]:
    """Every file in exactly one of `count` lists, each file going to the lightest list so far,
    heaviest first. The same files and table give the same lists on every machine."""
    wanted = sorted(set(files))
    known = [seconds[path] for path in wanted if path in seconds]
    typical = statistics.median(known) if known else 1.0
    cost = {path: max(seconds.get(path, typical), MINIMUM) for path in wanted}
    loads = [0.0] * count
    shards: list[list[str]] = [[] for _ in range(count)]
    for path in sorted(wanted, key=lambda p: (-cost[p], p)):
        lightest = min(range(count), key=lambda i: (loads[i], i))
        loads[lightest] += cost[path]
        shards[lightest].append(path)
    return [sorted(shard) for shard in shards]


def load(name: str, table: Path = TABLE) -> dict[str, float]:
    if not table.exists():
        return {}
    found: dict[str, float] = json.loads(table.read_text("utf-8")).get(name, {})
    return found


def merge(name: str, records: Iterable[Mapping[str, float]], table: Path = TABLE) -> None:
    """Replace the seconds of every file the records name, drop files that are gone, and keep
    the table sorted."""
    everything: dict[str, dict[str, float]] = (
        json.loads(table.read_text("utf-8")) if table.exists() else {}
    )
    seconds = everything.setdefault(name, {})
    for record in records:
        seconds.update({path: round(value, 1) for path, value in record.items()})
    everything[name] = {path: s for path, s in sorted(seconds.items()) if (ROOT / path).exists()}
    table.write_text(json.dumps(dict(sorted(everything.items())), indent=1) + "\n", "utf-8")


def main(argv: list[str]) -> int:
    if len(argv) < 3 or argv[0] != "merge":
        print(__doc__, file=sys.stderr)
        return 2
    merge(argv[1], [json.loads(Path(path).read_text("utf-8")) for path in argv[2:]])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
