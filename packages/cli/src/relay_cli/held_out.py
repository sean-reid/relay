"""What prepare refuses about held-out check files: anything that would hand them to a worker."""

from pathlib import Path

from relay_cli.source import Capture
from relay_domain.acceptance import AcceptanceManifest, CheckAdapter, CheckDefinition
from relay_domain.bundle import BundleFile
from relay_domain.held_out import held_out_problems as bundle_held_out_problems
from relay_domain.held_out import landings
from relay_domain.identifiers import fold
from relay_domain.lean_source import qualified_sorry_theorems, sorry_theorems, theorem_matches
from relay_domain.manifest import RunManifest
from relay_store.gitio import GitError, git, text


def held_out_problems(
    directory: Path,
    repo: Path,
    captured: Capture,
    manifest: RunManifest,
    acceptance: AcceptanceManifest,
    files: tuple[BundleFile, ...],
    location: Path | None = None,
) -> list[str]:
    problems = bundle_held_out_problems(manifest, acceptance, files)
    held = [check for check in acceptance.checks if check.held_out]
    if not held:
        return problems
    problems += _trusted_problems(directory, held, files)
    try:
        problems += _source_problems(location or directory, repo, captured, held, files)
    except (GitError, OSError) as error:
        problems.append(f"could not compare the held-out files with the source: {error}")
    return problems


def _trusted_problems(
    directory: Path, held: list[CheckDefinition], files: tuple[BundleFile, ...]
) -> list[str]:
    """A trusted Lean file must state a public theorem and leave it to `sorry`; a file that
    does not is a fault of the handoff, found here and not blamed on a worker later."""
    problems: list[str] = []
    for check in held:
        if check.adapter is not CheckAdapter.LEAN_CHALLENGE:
            continue
        for landing, entry in landings(check, files).items():
            if landing != check.target:
                continue
            try:
                source = (directory / entry.path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            names = sorry_theorems(source)
            if not names:
                problems.append(
                    f"the trusted file {entry.path} of check {check.id} has no public theorem "
                    "proved by sorry"
                )
            full = qualified_sorry_theorems(source)
            found = [] if check.theorem is None else theorem_matches(check.theorem, full)
            if check.theorem is not None and full and not found:
                problems.append(
                    f"check {check.id} names the theorem {check.theorem}, which the trusted file "
                    f"{entry.path} does not leave to sorry; its public theorems proved by sorry "
                    f"are {', '.join(full)}"
                )
            elif check.theorem is not None and check.theorem not in found:
                problems.append(
                    f"check {check.id} names the theorem {check.theorem}, which the trusted file "
                    f"{entry.path} states as {', '.join(found)}; name it in full"
                )
            if any("«" in name or "»" in name for name in names):
                problems.append(
                    f"the trusted file {entry.path} of check {check.id} names a theorem with "
                    "a quoted name, which cannot be told from a dotted one"
                )
    return problems


def _source_problems(
    directory: Path,
    repo: Path,
    captured: Capture,
    held: list[CheckDefinition],
    files: tuple[BundleFile, ...],
) -> list[str]:
    root = Path(text(repo, "rev-parse", "--show-toplevel")).resolve()
    inside = directory.resolve()
    prefix = inside.relative_to(root).as_posix() if inside.is_relative_to(root) else None
    entries = git(root, "ls-tree", "-r", "-t", "-z", "--full-tree", captured.commit).stdout
    kinds: dict[str, str] = {}
    for item in entries.split(b"\0"):
        if item:
            head, _, path = item.partition(b"\t")
            kinds[fold(path.decode(errors="surrogateescape"))] = head.split(b" ")[1].decode()
    taken = {fold(path) for path in captured.captured}
    problems: list[str] = []
    for check in held:
        for landing, entry in landings(check, files).items():
            if prefix is not None:
                source = f"{prefix}/{entry.path}" if prefix != "." else entry.path
                if fold(source) in kinds:
                    problems.append(f"{entry.path} is tracked in the source commit")
                if fold(source) in taken:
                    problems.append(f"{entry.path} would be captured into the source bundle")
            problems += _landing_problems(check.id, landing, kinds)
    return problems


def _landing_problems(check_id: str, landing: str, kinds: dict[str, str]) -> list[str]:
    parts = landing.split("/")
    for count in range(1, len(parts) + 1):
        kind = kinds.get(fold("/".join(parts[:count])))
        if kind is None:
            continue
        if count == len(parts):
            return [f"check {check_id} lands a file at {landing}, which is in the source commit"]
        if kind != "tree":
            where = "/".join(parts[:count])
            return [f"check {check_id} lands {landing} under {where}, a file in the source commit"]
    return []
