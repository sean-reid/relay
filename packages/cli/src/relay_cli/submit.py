"""Hand a prepared bundle to the store and queue it as a run."""

from datetime import datetime
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from relay_cli.prepare import OS_NOISE, REPORT_FILES
from relay_domain.bundle import INDEX_FILE, BundleIndex
from relay_domain.events import Actor
from relay_domain.loading import explain
from relay_domain.runs import IdempotencyKey
from relay_store.errors import UploadError
from relay_store.inputs import Inputs
from relay_store.records import Records, Submission

_KEY = TypeAdapter(IdempotencyKey)


class SubmitError(Exception):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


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

    problems = added_files(directory, index)
    if problems:
        raise SubmitError(problems)
    upload_id = inputs.open_upload(index)
    try:
        for entry in index.files:
            try:
                with (directory / entry.path).open("rb") as file:
                    inputs.put(upload_id, entry.path, file)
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
    return records.submit(index, inputs.manifest(index.content_sha256), key, actor, now)


def read_index(directory: Path) -> BundleIndex:
    try:
        return BundleIndex.model_validate_json((directory / INDEX_FILE).read_text("utf-8"))
    except FileNotFoundError:
        raise SubmitError([f"{directory} has no {INDEX_FILE}"]) from None
    except ValueError as error:
        raise SubmitError([f"{INDEX_FILE}: {explain(error)}"]) from None


def added_files(directory: Path, index: BundleIndex) -> list[str]:
    listed = {entry.path for entry in index.files}
    problems = []
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory).as_posix()
        if path.is_dir() and not path.is_symlink():
            continue
        if relative in (INDEX_FILE, *REPORT_FILES) or path.name in OS_NOISE or relative in listed:
            continue
        problems.append(f"{relative} was added after the bundle was prepared")
    return problems
