"""Write `attachments/carry.json`: which tasks of an earlier run this handoff takes over."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from relay_cli.remote import ApiClient, RemoteError, carry_basis
from relay_cli.remote import resolve as resolve_remote
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.bundle import SOURCE_BUNDLE_FILE, BundleFile
from relay_domain.carry import (
    CARRY_FILE,
    CARRY_MAX_BYTES,
    CarryRecord,
    EarlierRun,
    carry_problems,
)
from relay_domain.handoff_notes import AttachedNotes, narrow_digest
from relay_domain.loading import load_json
from relay_domain.manifest import RunManifest
from relay_store.attachment import write_attachment
from relay_store.backend import Backend
from relay_store.bundles import Bundles
from relay_store.carry import Handoff, Source, read_earlier, resolve
from relay_store.errors import StoreError
from relay_store.records import resolve as resolve_run


@dataclass(frozen=True)
class CarryFrom:
    """The run to carry from, read from the file store `backend` or through the API `client`."""

    run: str
    backend: Backend | None = None
    client: ApiClient | None = None


def _acceptance_sha(manifest: RunManifest, files: Sequence[BundleFile]) -> str:
    wanted = manifest.acceptance.checks_manifest
    return next(entry.sha256 for entry in files if entry.path == wanted)


def _earlier(source: CarryFrom) -> tuple[EarlierRun, Bundles | None]:
    """The earlier run and, for a file store, the bundles to try its commits against; a run read
    through the API has none, and the controller merges its commits when the run starts."""
    if source.client is not None:
        return carry_basis(source.client, resolve_remote(source.client, source.run)), None
    assert source.backend is not None
    backend = source.backend
    run_id = resolve_run(backend.records, source.run)
    return read_earlier(backend.records, backend.inputs, backend.evidence, run_id), backend.bundles


def write_carry(
    directory: Path,
    source: CarryFrom,
    manifest: RunManifest,
    acceptance: AcceptanceManifest,
    commit: str,
    files: Sequence[BundleFile],
    attached: AttachedNotes | None = None,
) -> tuple[CarryRecord | None, list[str]]:
    """Resolve the carry set against the earlier run and write it. Returns the record, or the
    problems that stopped it."""
    try:
        earlier, bundles = _earlier(source)
        record = resolve(
            earlier,
            Source(
                Handoff(manifest, acceptance, tuple(files)),
                commit,
                directory / SOURCE_BUNDLE_FILE,
                _acceptance_sha(manifest, files),
            ),
            bundles,
        )
    except RemoteError as error:
        if error.status != 404:
            raise
        return None, [f"--from-run {source.run}: {error}"]
    except (StoreError, ValueError, KeyError, OSError) as error:
        return None, [f"--from-run {source.run}: {error}"]
    record = record.model_copy(update={"protected_sha256": narrow_digest(attached)})
    data = (record.model_dump_json(indent=2) + "\n").encode()
    if len(data) > CARRY_MAX_BYTES:
        return None, [f"the carry record is {len(data)} bytes, over {CARRY_MAX_BYTES}"]
    write_attachment(directory, CARRY_FILE, data)
    return record, []


def kept_carry(
    directory: Path,
    manifest: RunManifest,
    files: Sequence[BundleFile],
    attached: AttachedNotes | None = None,
) -> tuple[CarryRecord | None, list[str]]:
    """The carry record already in the directory, or why it does not describe this handoff."""
    path = directory / CARRY_FILE
    if not path.is_file() or path.is_symlink():
        return None, []
    data = path.read_bytes()
    faults = carry_problems(
        data, manifest, _acceptance_sha(manifest, files), narrow_digest(attached)
    )
    if faults:
        return None, faults
    return CarryRecord.model_validate(load_json(data.decode("utf-8"))), []
