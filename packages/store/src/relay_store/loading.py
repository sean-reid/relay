"""Loading a stored record so that a bad one raises a store error that says it is damaged."""

from pathlib import Path

from pydantic import BaseModel, ValidationError

from relay_store.errors import DamagedRecordError

NEWER = frozenset({"extra_forbidden", "enum", "literal_error", "union_tag_invalid"})


def damage_of(what: str, error: ValueError, cls: type[DamagedRecordError]) -> DamagedRecordError:
    newer = isinstance(error, ValidationError) and any(e["type"] in NEWER for e in error.errors())
    return cls(f"{what} does not load", newer=newer)


def load_record[M: BaseModel](
    model: type[M],
    text: str | bytes,
    what: str = "a stored record",
    cls: type[DamagedRecordError] = DamagedRecordError,
) -> M:
    """`text` as a `model`; a value that does not parse or validate raises `cls`."""
    try:
        return model.model_validate_json(text)
    except ValueError as error:
        raise damage_of(what, error, cls) from error


def load_file[M: BaseModel](
    model: type[M],
    path: Path,
    what: str = "a stored record",
    cls: type[DamagedRecordError] = DamagedRecordError,
) -> M:
    """The file at `path` as a `model`; missing and unreadable files raise as `read_text` does."""
    try:
        text = path.read_text("utf-8")
    except UnicodeDecodeError as error:
        raise damage_of(what, error, cls) from error
    return load_record(model, text, what, cls)
