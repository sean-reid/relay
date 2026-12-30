"""Keep what a handoff's checks cost to write: `attachments/authoring.json` and `authoring-state.json`."""

import hashlib
import posixpath
import re
import shlex
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from relay_cli.bundle_read import open_plain
from relay_cli.init_files import LOCK_PATTERNS, MANIFEST_PATTERNS
from relay_cli.init_spec import HandoffSpec
from relay_domain.authoring import (
    AUTHORING_FILE,
    AUTHORING_STATE_FILE,
    AuthoringRecord,
    AuthoringState,
    read_state,
)
from relay_domain.bundle import ATTACHMENTS_DIR
from relay_domain.identifiers import glob_matches
from relay_store.attachment import write_attachment
from relay_store.gitio import GitError, git

UNCOUNTED = (
    *LOCK_PATTERNS,
    *MANIFEST_PATTERNS,
    "**/pyproject.toml",
    "**/vendor/**",
    "**/node_modules/**",
)
MAX_COUNTED_FILES = 2000


def _lines(data: bytes) -> int:
    return data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)


def read_plain(directory: Path, relative: str) -> bytes | None:
    """The file in the handoff directory, or None when it is missing or reached through a symlink."""
    try:
        with open_plain(directory, relative) as file:
            return file.read(2 << 20)
    except (OSError, ValueError):
        return None


def _blobs(repo: Path, commit: str) -> list[str]:
    """The paths of the files committed at `commit`; submodules and symlinks are not files to read."""
    out = git(repo, "ls-tree", "-r", "-z", commit).stdout
    found = []
    for entry in out.split(b"\0"):
        info, _, name = entry.partition(b"\t")
        parts = info.split(b" ")
        if name and len(parts) == 3 and parts[1] == b"blob" and parts[0] in (b"100644", b"100755"):
            found.append(name.decode(errors="surrogateescape"))
    return found


SHELLS = frozenset({"sh", "bash", "dash", "zsh"})
COMMAND_OPTION = re.compile(r"-[a-zA-Z]*c[a-zA-Z]*")
FILE_BYTES = 1 << 20
TOTAL_BYTES = 8 << 20


def _split(script: str) -> list[str]:
    """The words of a shell script, with `&&`, `;`, `|` and redirections as words of their own."""
    lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return script.split()


def _words(argv: tuple[str, ...]) -> list[str]:
    """The words of a check's command that can name a file: every argument, the words of a
    `sh -c` string, and the value of an `--option=path`."""
    words = list(argv)
    if PurePosixPath(argv[0]).name in SHELLS:
        for place, word in enumerate(argv[1:], 1):
            if COMMAND_OPTION.fullmatch(word):
                words += [part for script in argv[place + 1 :][:1] for part in _split(script)]
                break
    return [word.partition("=")[2] if word.startswith("-") else word for word in words]


def _operand(word: str) -> str | None:
    """The repository path a word names: a pytest node id loses its `::` part and a leading `./`
    goes. None for a word that cannot be a path inside the repository."""
    name = posixpath.normpath(word.split("::", 1)[0]) if word else ""
    if name in ("", ".", "..") or name.startswith(("/", "../")):
        return None
    return name


def _run_by(spec: HandoffSpec, tracked: list[str]) -> set[str]:
    """The tracked files the authored visible checks run: a word of the command that is a file, or
    a directory with every file under it. Lock files, manifests and vendored sources are left out."""
    wanted: set[str] = set()
    for check in spec.checks:
        if check.held_out is not None or check.regression_guard:
            continue
        for word in _words(check.argv):
            name = _operand(word)
            if name is not None:
                wanted.update(
                    path for path in tracked if path == name or path.startswith(f"{name}/")
                )
    return {path for path in wanted if not any(glob_matches(item, path) for item in UNCOUNTED)}


def _request(commit: str, paths: list[str]) -> bytes:
    return "".join(f"{commit}:{path}\n" for path in paths).encode(errors="surrogateescape")


def _within_budget(repo: Path, commit: str, paths: list[str]) -> list[str]:
    """The paths of blobs of at most `FILE_BYTES`, in order, until `TOTAL_BYTES` is used."""
    out = git(repo, "cat-file", "--batch-check", stdin=_request(commit, paths)).stdout
    kept: list[str] = []
    used = 0
    for path, row in zip(paths, out.split(b"\n"), strict=False):
        if row.endswith(b" missing"):
            raise GitError(f"git cannot read {path} at {commit}")
        head = row.split(b" ")
        if len(head) != 3 or head[1] != b"blob" or not head[2].isdigit():
            continue
        size = int(head[2])
        if size <= FILE_BYTES and used + size <= TOTAL_BYTES:
            kept.append(path)
            used += size
    return kept


def _blob_lines(repo: Path, commit: str, paths: list[str]) -> int:
    """The lines of `paths` at `commit`: files over `FILE_BYTES` are skipped, the rest are read in
    one `git cat-file --batch` until `TOTAL_BYTES`. An object git does not have is a `GitError`."""
    paths = [path for path in paths if "\n" not in path]
    paths = _within_budget(repo, commit, paths) if paths else []
    if not paths:
        return 0
    out = git(repo, "cat-file", "--batch", stdin=_request(commit, paths)).stdout
    total = 0
    place = 0
    while place < len(out):
        end = out.find(b"\n", place)
        if end < 0:
            break
        head = out[place:end].split(b" ")
        place = end + 1
        if len(head) != 3 or not head[2].isdigit():
            continue
        size = int(head[2])
        if head[1] == b"blob":
            total += _lines(out[place : place + size])
        place += size + 1
    return total


def _visible_lines(spec: HandoffSpec, repo: Path, commit: str) -> int | None:
    """The count, or None when git or the filesystem cannot read the tree."""
    try:
        wanted = sorted(_run_by(spec, _blobs(repo, commit)))[:MAX_COUNTED_FILES]
        return _blob_lines(repo, commit, wanted) if wanted else 0
    except (GitError, OSError):
        return None


def _state(directory: Path) -> AuthoringState | None:
    data = read_plain(directory, AUTHORING_STATE_FILE)
    return None if data is None else read_state(data)


def _dump(model: AuthoringRecord | AuthoringState) -> bytes:
    return (model.model_dump_json(indent=2) + "\n").encode()


def record_init(
    directory: Path,
    spec: HandoffSpec,
    held: dict[str, bytes],
    repo: Path,
    commit: str,
    now: datetime | None = None,
) -> None:
    """Write the counts for the handoff init just wrote, and the state. A re-init into the same
    directory keeps the first init time and the proofs already scoped, and counts one more init.
    `held` is the files init found for the held-out checks, by bundle path."""
    # A record left by an earlier init must not outlive a failure to write this one.
    if not (directory / ATTACHMENTS_DIR).is_symlink():
        (directory / AUTHORING_FILE).unlink(missing_ok=True)
    guards = sum(1 for check in spec.checks if check.regression_guard)
    held_checks = [check for check in spec.checks if check.held_out is not None]
    prefixes = tuple(f"heldout/{check.id}/" for check in held_checks)
    write_attachment(
        directory,
        AUTHORING_FILE,
        _dump(
            AuthoringRecord(
                schema_version="1.0",
                checks=len(spec.checks) - guards,
                guards=guards,
                held_out_checks=len(held_checks),
                check_lines=_visible_lines(spec, repo, commit),
                held_out_lines=sum(
                    _lines(data) for name, data in held.items() if name.startswith(prefixes)
                ),
            )
        ),
    )
    before = _state(directory)
    write_attachment(
        directory,
        AUTHORING_STATE_FILE,
        _dump(
            AuthoringState(
                schema_version="1.0",
                first_init_at=before.first_init_at if before else now or datetime.now(UTC),
                inits=before.inits + 1 if before else 1,
                scoped_proofs=before.scoped_proofs if before else 0,
                last_proof_sha256=before.last_proof_sha256 if before else None,
            )
        ),
    )


def record_proof(directory: Path, proof: bytes) -> None:
    """Count one scoped proof when `proof` differs from the last one scope recorded. A handoff
    that has no state, because it was made before the record existed, is left alone."""
    before = _state(directory)
    if before is None:
        return
    digest = hashlib.sha256(proof).hexdigest()
    if digest == before.last_proof_sha256:
        return
    write_attachment(
        directory,
        AUTHORING_STATE_FILE,
        _dump(
            before.model_copy(
                update={"scoped_proofs": before.scoped_proofs + 1, "last_proof_sha256": digest}
            )
        ),
    )
