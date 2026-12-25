"""Keep `attachments/authoring.json`: what a handoff's checks cost to write, as init and scope see it."""

import hashlib
from datetime import UTC, datetime
from pathlib import Path

from relay_cli.init_spec import HandoffSpec
from relay_domain.authoring import (
    AUTHORING_FILE,
    AuthoringRecord,
    read_authoring,
)
from relay_domain.identifiers import glob_matches
from relay_store.attachment import write_attachment
from relay_store.gitio import GitError, git, nul_separated

MAX_COUNTED_FILES = 2000


def _lines(data: bytes) -> int:
    return data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)


def _visible_lines(
    spec: HandoffSpec, protection: dict[str, tuple[str, ...]], repo: Path, commit: str
) -> int:
    """Lines of the committed files the visible checks protect: the files the checks live in."""
    patterns = {
        pattern
        for check in spec.checks
        if check.held_out is None
        for pattern in protection.get(check.id, ())
    }
    if not patterns:
        return 0
    try:
        paths = nul_separated(repo, "ls-tree", "-r", "-z", "--name-only", commit)
        wanted = [path for path in paths if any(glob_matches(item, path) for item in patterns)]
        return sum(
            _lines(git(repo, "show", f"{commit}:{path}").stdout)
            for path in wanted[:MAX_COUNTED_FILES]
        )
    except GitError:
        return 0


def _previous(directory: Path) -> AuthoringRecord | None:
    try:
        return read_authoring((directory / AUTHORING_FILE).read_bytes())
    except OSError:
        return None


def _write(directory: Path, record: AuthoringRecord) -> None:
    write_attachment(directory, AUTHORING_FILE, (record.model_dump_json(indent=2) + "\n").encode())


def record_init(
    directory: Path,
    spec: HandoffSpec,
    protection: dict[str, tuple[str, ...]],
    held: dict[str, bytes],
    repo: Path,
    commit: str,
    now: datetime | None = None,
) -> None:
    """Write the record for the handoff init just wrote. A re-init into the same directory keeps the
    first init time and the prove rounds already recorded and counts one more init."""
    before = _previous(directory)
    check_dirs = tuple(f"heldout/{check.id}/" for check in spec.checks if check.held_out)
    held_lines = sum(_lines(data) for name, data in held.items() if name.startswith(check_dirs))
    _write(
        directory,
        AuthoringRecord(
            schema_version="1.0",
            first_init_at=before.first_init_at if before else now or datetime.now(UTC),
            inits=before.inits + 1 if before else 1,
            checks=len(spec.checks),
            held_out_checks=len(check_dirs),
            check_lines=_visible_lines(spec, protection, repo, commit),
            held_out_lines=held_lines,
            prove_rounds=before.prove_rounds if before else 0,
            last_proof_sha256=before.last_proof_sha256 if before else None,
            drafting_usd=before.drafting_usd if before else None,
        ),
    )


def record_proof(directory: Path, proof: bytes) -> None:
    """Count one prove round when `proof` differs from the last one scope recorded."""
    before = _previous(directory)
    if before is None:
        return
    digest = hashlib.sha256(proof).hexdigest()
    if digest == before.last_proof_sha256:
        return
    _write(
        directory,
        before.model_copy(
            update={"prove_rounds": before.prove_rounds + 1, "last_proof_sha256": digest}
        ),
    )
