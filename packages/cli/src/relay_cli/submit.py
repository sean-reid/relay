"""Hand a prepared bundle to the store and queue it as a run."""

from datetime import datetime
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from relay_cli.bundle_read import open_plain, removed
from relay_cli.gates import gate_problems
from relay_cli.prepare import added_files
from relay_domain.bundle import INDEX_FILE, BundleIndex
from relay_domain.events import Actor
from relay_domain.loading import explain
from relay_domain.runs import IdempotencyKey
from relay_store.carry import problems as carry_problems
from relay_store.errors import UploadError
from relay_store.inputs import Inputs
from relay_store.records import Records, Submission

_KEY = TypeAdapter(IdempotencyKey)


class SubmitError(Exception):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class GateError(SubmitError):
    """The handoff is refused until its owner approves what the problems name."""


def check_gates(
    directory: Path,
    index: BundleIndex,
    approve_ceiling: str | None,
    allow_unproven: bool,
    from_run: str | None = None,
) -> None:
    problems = gate_problems(directory, index, approve_ceiling, allow_unproven, from_run)
    if problems:
        raise GateError(problems)


def default_key(index: BundleIndex) -> str:
    """Without a key of the owner's choosing, the same bundle is the same submission."""
    return f"bundle-{index.content_sha256}"


def submit(
    directory: Path,
    records: Records,
    inputs: Inputs,
    actor: Actor,
    now: datetime,
    key: str | None = None,
    approve_ceiling: str | None = None,
    allow_unproven: bool = False,
    from_run: str | None = None,
) -> Submission:
    """Upload exactly the files `bundle.json` lists, have the store verify them, and queue."""
    index = read_index(directory)
    key = key or default_key(index)
    try:
        _KEY.validate_python(key)
    except ValidationError:
        raise SubmitError(
            ["the idempotency key is 1 to 255 printable characters with no spaces"]
        ) from None
    queued = records.existing(key, index.content_sha256)
    if queued is not None:
        return Submission(run=queued, created=False)
    check_gates(directory, index, approve_ceiling, allow_unproven, from_run)

    problems = added_files(directory, index)
    if problems:
        raise SubmitError(problems)
    upload_id = inputs.open_upload(index)
    try:
        for entry in index.files:
            try:
                with open_plain(directory, entry.path) as file:
                    inputs.put(upload_id, entry.path, file)
            except ValueError as error:
                problems.append(
                    f"{entry.path} was removed after the bundle was prepared"
                    if removed(error)
                    else f"{entry.path} is a symlink or goes through one"
                )
            except FileNotFoundError:
                problems.append(f"{entry.path} was removed after the bundle was prepared")
            except UploadError:
                problems.append(f"{entry.path} changed after the bundle was prepared")
        if problems:
            raise SubmitError(problems)
        inputs.finalize(upload_id)
    except UploadError as error:
        raise SubmitError(error.problems) from None
    finally:
        inputs.abandon(upload_id)
    manifest = inputs.manifest(index.content_sha256)
    faults = carry_problems(records, inputs, index, manifest)
    if faults:
        raise SubmitError(faults)
    return records.submit(index, manifest, key, actor, now)


def read_index(directory: Path) -> BundleIndex:
    try:
        return BundleIndex.model_validate_json((directory / INDEX_FILE).read_text("utf-8"))
    except FileNotFoundError:
        raise SubmitError([f"{directory} has no {INDEX_FILE}"]) from None
    except ValueError as error:
        raise SubmitError([f"{INDEX_FILE}: {explain(error)}"]) from None
