"""The version of an installed workspace member."""

from importlib.metadata import PackageNotFoundError, version

# The release wheel carries every member under this one name.
WHEEL = "relay-app"


def version_of(member: str) -> str:
    try:
        return version(member)
    except PackageNotFoundError:
        return version(WHEEL)
