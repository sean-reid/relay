"""What differs between an installed wheel and a checkout."""

from importlib.metadata import PackageNotFoundError, version
from importlib.util import find_spec
from pathlib import Path

# The release wheel carries every member under this one name.
WHEEL = "relay-app"


def version_of(member: str) -> str:
    try:
        return version(member)
    except PackageNotFoundError:
        return version(WHEEL)


def packed(package: str, *parts: str) -> Path | None:
    """A data folder the wheel carries inside PACKAGE; None in a checkout, which keeps it elsewhere."""
    spec = find_spec(package)
    if spec is None or spec.origin is None:
        return None
    folder = Path(spec.origin).parent.joinpath(*parts)
    return folder if folder.is_dir() else None


def from_wheel() -> bool:
    return packed("relay_controller", "_images") is not None
