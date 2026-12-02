"""A prepared handoff directory, read without writing to it."""

import hashlib
from dataclasses import dataclass
from pathlib import Path

import yaml

from relay_controller.held_out import HeldOutFiles, collect
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.bundle import (
    INDEX_FILE,
    RUN_FILE,
    SOURCE_BUNDLE_FILE,
    SOURCE_FILE,
    BundleIndex,
    SourceRecord,
    content_hash,
)
from relay_domain.loading import explain, load_json, load_yaml
from relay_domain.manifest import RunManifest


class NotReadyError(Exception):
    pass


@dataclass(frozen=True)
class Handoff:
    directory: Path
    manifest: RunManifest
    acceptance: AcceptanceManifest
    held_out: HeldOutFiles

    @property
    def commit(self) -> str:
        return self.manifest.source.commit

    @property
    def bundle(self) -> Path:
        return self.directory / SOURCE_BUNDLE_FILE


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise NotReadyError(f"{path.name}: {error.strerror or error}") from error


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _unchanged(directory: Path, path: str, sha256: str) -> bool:
    full = directory / path
    try:
        return full.is_file() and not full.is_symlink() and _sha256(full) == sha256
    except OSError:
        return False


def load_handoff(directory: Path) -> Handoff:
    """The handoff in `directory`, if `prepare` has made it ready and nothing changed since."""
    if not directory.is_dir():
        raise NotReadyError(f"{directory} is not a directory")
    try:
        manifest = RunManifest.model_validate(load_yaml(_text(directory / RUN_FILE)))
        index = BundleIndex.model_validate(load_json(_text(directory / INDEX_FILE)))
        source = SourceRecord.model_validate(load_json(_text(directory / SOURCE_FILE)))
        acceptance = AcceptanceManifest.model_validate(
            load_json(_text(directory / manifest.acceptance.checks_manifest))
        )
    except (ValueError, yaml.YAMLError) as error:
        raise NotReadyError(explain(error)) from error
    if source.commit != manifest.source.commit:
        raise NotReadyError(f"{SOURCE_FILE} pins a different commit than {RUN_FILE}; run prepare")
    if content_hash(index.files) != index.content_sha256:
        raise NotReadyError(f"{INDEX_FILE} does not match its own file list; run prepare")
    for entry in index.files:
        if not _unchanged(directory, entry.path, entry.sha256):
            raise NotReadyError(f"{entry.path} is missing or changed since prepare")
    if SOURCE_BUNDLE_FILE not in {entry.path for entry in index.files}:
        raise NotReadyError(f"{INDEX_FILE} does not list {SOURCE_BUNDLE_FILE}; run prepare")
    held = collect(acceptance, index, lambda path: directory / path)
    return Handoff(directory, manifest, acceptance, held)
