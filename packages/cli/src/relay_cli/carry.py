"""Write `attachments/carry.json`: which tasks of an earlier run this handoff takes over."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from relay_domain.acceptance import AcceptanceManifest
from relay_domain.bundle import SOURCE_BUNDLE_FILE, BundleFile
from relay_domain.carry import CARRY_FILE, CARRY_MAX_BYTES, CarryRecord, carry_problems
from relay_domain.loading import load_json
from relay_domain.manifest import RunManifest
from relay_store.attachment import write_attachment
from relay_store.backend import Backend
from relay_store.carry import Handoff, Source, resolve
from relay_store.errors import StoreError
from relay_store.records import resolve as resolve_run


@dataclass(frozen=True)
class CarryFrom:
    """The run to carry from, in the store it is read from."""

    run: str
    backend: Backend


def _acceptance_sha(manifest: RunManifest, files: Sequence[BundleFile]) -> str:
    wanted = manifest.acceptance.checks_manifest
    return next(entry.sha256 for entry in files if entry.path == wanted)


def write_carry(
    directory: Path,
    source: CarryFrom,
    manifest: RunManifest,
    acceptance: AcceptanceManifest,
    commit: str,
    files: Sequence[BundleFile],
) -> tuple[CarryRecord | None, list[str]]:
    """Resolve the carry set against the earlier run and write it. Returns the record, or the
    problems that stopped it."""
    backend = source.backend
    try:
        run_id = resolve_run(backend.records, source.run)
        record = resolve(
            backend.records,
            backend.inputs,
            backend.bundles,
            backend.evidence,
            run_id,
            Source(
                Handoff(manifest, acceptance, tuple(files)),
                commit,
                directory / SOURCE_BUNDLE_FILE,
                _acceptance_sha(manifest, files),
            ),
        )
    except (StoreError, ValueError, KeyError, OSError) as error:
        return None, [f"--from-run {source.run}: {error}"]
    data = (record.model_dump_json(indent=2) + "\n").encode()
    if len(data) > CARRY_MAX_BYTES:
        return None, [f"the carry record is {len(data)} bytes, over {CARRY_MAX_BYTES}"]
    write_attachment(directory, CARRY_FILE, data)
    return record, []


def kept_carry(
    directory: Path, manifest: RunManifest, files: Sequence[BundleFile]
) -> tuple[CarryRecord | None, list[str]]:
    """The carry record already in the directory, or why it does not describe this handoff."""
    path = directory / CARRY_FILE
    if not path.is_file() or path.is_symlink():
        return None, []
    data = path.read_bytes()
    faults = carry_problems(data, manifest, _acceptance_sha(manifest, files))
    if faults:
        return None, faults
    return CarryRecord.model_validate(load_json(data.decode("utf-8"))), []
