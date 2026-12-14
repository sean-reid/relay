from pydantic import BaseModel, ConfigDict


class Contract(BaseModel):
    """Base for every published contract: unknown keys are errors and values do not change."""

    model_config = ConfigDict(extra="forbid", frozen=True)


def known_version(value: object, known: tuple[str, ...]) -> object:
    """`value` when it is a version this code reads; a version after the last one it knows is
    said to be newer, not corrupt."""
    if value in known:
        return value
    try:
        wanted = tuple(int(part) for part in str(value).split("."))
        latest = tuple(int(part) for part in known[-1].split("."))
    except ValueError:
        return value
    if wanted > latest:
        raise ValueError(
            f"schema_version {value} is a newer format than this version of relay reads; "
            "update relay and run it again"
        )
    return value
