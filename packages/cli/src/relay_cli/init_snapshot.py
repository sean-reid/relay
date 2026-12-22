"""What init does for a snapshot check: protects its expected diff and files, and reads the diff."""

from pathlib import Path

from relay_cli.init_files import literal_pattern, tracked_file
from relay_cli.init_spec import CheckSpec, HandoffSpec
from relay_domain.snapshot import STDOUT, SnapshotDiffError, parse


def snapshot_checks(spec: HandoffSpec) -> list[CheckSpec]:
    return [check for check in spec.checks if check.kind == "snapshot"]


def snapshot_protected(check: CheckSpec, left_out: list[str]) -> tuple[str, ...]:
    """The paths a snapshot check is judged against: its expected diff, unless held out, and its
    snapshot files. A name that cannot stand as a pattern is added to `left_out`."""
    named = [*([check.expected_diff] if check.held_out is None else []), *check.snapshot_files]
    found = [path for path in named if path is not None and literal_pattern(path)]
    left_out += [path for path in named if path is not None and path not in found]
    return tuple(found)


def snapshot_problems(spec: HandoffSpec, repo: Path, held: dict[str, bytes]) -> list[str]:
    """A problem for each snapshot check whose expected diff is missing, or not a unified diff over
    stdout and its snapshot files. `held` is the bundle's held-out files by bundle path."""
    problems: list[str] = []
    for check in snapshot_checks(spec):
        name = check.expected_diff or ""
        if STDOUT in check.snapshot_files or name in check.snapshot_files:
            problems.append(f"check {check.id}: snapshot_files lists stdout or the expected diff")
            continue
        if check.held_out is None:
            diff = tracked_file(repo, name)
            where = "is not tracked at HEAD"
        else:
            diff = held.get(f"heldout/{check.id}/{name}")
            where = "is not among the held-out files"
        if diff is None:
            problems.append(f"check {check.id}: expected_diff {name} {where}")
            continue
        try:
            parse(diff, (STDOUT, *check.snapshot_files))
        except SnapshotDiffError as error:
            problems.append(f"check {check.id}: {error}")
    return problems
