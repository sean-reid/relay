"""A prepared handoff directory, read without writing to it."""

import hashlib
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import yaml

from relay_controller.held_out import HeldOutFiles, collect
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.authoring import AUTHORING_STATE_FILE
from relay_domain.bundle import INDEX_FILE, SOURCE_BUNDLE_FILE, BundleIndex, content_hash
from relay_domain.commandline import relay_command
from relay_domain.loading import explain, load_json
from relay_domain.manifest import RunManifest
from relay_domain.proof import SCOPING_FILE, held_out_digests, scoping_problems
from relay_store.verify import input_problems

REPORT_FILES = ("preflight.md", "preflight.json", AUTHORING_STATE_FILE)
OS_NOISE = frozenset({".DS_Store", "Thumbs.db"})
_AGAIN = f"run {relay_command('prepare')} {{}} --repo REPO"


class NotReadyError(Exception):
    pass


@dataclass(frozen=True)
class Handoff:
    directory: Path
    manifest: RunManifest
    acceptance: AcceptanceManifest
    held_out: HeldOutFiles
    acceptance_sha256: str
    manifest_sha256: str
    held_out_sha256: dict[str, str]

    @property
    def commit(self) -> str:
        return self.manifest.source.commit

    @property
    def bundle(self) -> Path:
        return self.directory / SOURCE_BUNDLE_FILE


def _plain_file(directory: Path, relative: str) -> Path:
    """The file at `relative` inside `directory`, reached through no symlink."""
    path = PurePosixPath(relative)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise NotReadyError(f"{relative} is not a path inside the handoff")
    found = directory
    for part in path.parts:
        found = found / part
        try:
            mode = found.lstat().st_mode
        except OSError as error:
            raise NotReadyError(f"{relative} is missing") from error
        if stat.S_ISLNK(mode):
            raise NotReadyError(f"{relative} goes through a symlink")
    if not stat.S_ISREG(mode):
        raise NotReadyError(f"{relative} is not a regular file")
    return found


def _read(directory: Path, relative: str) -> bytes:
    try:
        return _plain_file(directory, relative).read_bytes()
    except OSError as error:
        raise NotReadyError(f"{relative}: {error.strerror or error}") from error


def _sha256(directory: Path, relative: str) -> str:
    digest = hashlib.sha256()
    try:
        with _plain_file(directory, relative).open("rb") as handle:
            while chunk := handle.read(1 << 20):
                digest.update(chunk)
    except OSError as error:
        raise NotReadyError(f"{relative}: {error.strerror or error}") from error
    return digest.hexdigest()


def _listed_only(directory: Path, listed: set[str], also: tuple[str, ...] = ()) -> None:
    """Every entry in the directory is a listed file, a report, or noise; none is a symlink."""
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory).as_posix()
        if path.is_symlink():
            raise NotReadyError(f"{relative} is a symlink")
        if path.is_dir() or path.name in OS_NOISE:
            continue
        if relative not in listed and relative not in (INDEX_FILE, *REPORT_FILES, *also):
            raise NotReadyError(f"{relative} is not in {INDEX_FILE}; {_AGAIN.format(directory)}")


def load_handoff(directory: Path, unlisted: tuple[str, ...] = ()) -> Handoff:
    """The handoff in `directory`, if `prepare` made it ready and nothing changed since.

    Every listed file is checked against its hash before any is read for its content, and
    then the store's own pre-queue checks run over them. A file named in `unlisted` may sit in
    the directory without being listed.
    """
    directory = directory.resolve()
    if not directory.is_dir():
        raise NotReadyError(f"{directory} is not a directory")
    try:
        index = BundleIndex.model_validate(load_json(_read(directory, INDEX_FILE).decode()))
    except (ValueError, yaml.YAMLError) as error:
        raise NotReadyError(f"{INDEX_FILE}: {explain(error)}") from error
    if content_hash(index.files) != index.content_sha256:
        raise NotReadyError(
            f"{INDEX_FILE} does not match its own file list; {_AGAIN.format(directory)}"
        )
    for entry in index.files:
        if _sha256(directory, entry.path) != entry.sha256:
            raise NotReadyError(f"{entry.path} changed since prepare")
    _listed_only(directory, {entry.path for entry in index.files}, unlisted)
    manifest, problems = input_problems(index, lambda name: _read(directory, name))
    if manifest is None or problems:
        raise NotReadyError("; ".join(problems))
    try:
        acceptance = AcceptanceManifest.model_validate(
            load_json(_read(directory, manifest.acceptance.checks_manifest).decode())
        )
    except ValueError as error:
        raise NotReadyError(f"acceptance: {explain(error)}") from error
    held = collect(acceptance, index, lambda path: directory / path)
    listed = {entry.path: entry.sha256 for entry in index.files}
    if SCOPING_FILE in listed:
        faults = scoping_problems(
            _read(directory, SCOPING_FILE), manifest, listed[manifest.acceptance.checks_manifest]
        )
        if faults:
            raise NotReadyError("; ".join(faults))
    return Handoff(
        directory,
        manifest,
        acceptance,
        held,
        listed[manifest.acceptance.checks_manifest],
        index.manifest_sha256,
        held_out_digests(acceptance, index.files),
    )
