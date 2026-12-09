"""A uv.lock, read for what relay accepts: PyPI wheels for Python 3.12, in a well-formed file."""

import re
import tomllib
from typing import Any

from relay_controller.deps_python_list import canonical
from relay_controller.deps_types import DependencyError

PYTHON_VERSION = (3, 12)
INDEX = "https://pypi.org/simple"
FILES_HOST = "files.pythonhosted.org"
CLAUSE = re.compile(r"\s*(>=|<=|==|!=|~=|>|<)\s*(\d{1,6}(?:\.\d{1,6}){0,5})(\.\*)?\s*")


def _bad(what: str) -> DependencyError:
    return DependencyError(f"uv.lock is not well formed: {what}")


def _allows(spec: str, version: tuple[int, ...]) -> bool:
    for clause in spec.split(","):
        found = CLAUSE.fullmatch(clause)
        if found is None:
            return True
        op, number, star = found.groups()
        want = tuple(int(part) for part in number.split("."))
        have = version[: len(want)]
        ok = {
            ">=": version >= want,
            "<=": have <= want,
            ">": version > want and have != want,
            "<": have < want,
            "==": have == want if star or len(want) < 3 else version == want,
            "!=": have != want if star or len(want) < 3 else version != want,
            "~=": version >= want
            and have[: max(len(want) - 1, 1)] == want[: max(len(want) - 1, 1)],
        }[op]
        if not ok:
            return False
    return True


def _packages(data: dict[str, Any]) -> list[dict[str, Any]]:
    found = data.get("package", [])
    if not isinstance(found, list) or not all(isinstance(item, dict) for item in found):
        raise _bad("package is not a list of tables")
    return found


def _check(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    spec = data.get("requires-python")
    if spec is not None and not isinstance(spec, str):
        raise _bad("requires-python is not text")
    if isinstance(spec, str) and not _allows(spec, (*PYTHON_VERSION, 99)):
        wanted = f"{PYTHON_VERSION[0]}.{PYTHON_VERSION[1]}"
        raise DependencyError(f"the lock needs Python {spec}, and the sandbox has {wanted}")
    packages: dict[str, dict[str, Any]] = {}
    for package in _packages(data):
        name, source = package.get("name"), package.get("source", {})
        if not isinstance(name, str) or not name:
            raise _bad("a package has no name")
        if not isinstance(source, dict):
            raise _bad(f"the source of {name} is not a table")
        if source and set(source) <= {"virtual", "editable"}:
            continue
        version = package.get("version")
        if not isinstance(version, str):
            raise _bad(f"{name} has no version")
        if source.get("registry") != INDEX:
            kind = next(iter(source), "an unknown source")
            where = source.get("registry") or source.get(kind)
            raise DependencyError(
                f"{name} comes from {kind} {where}, not from {INDEX}: only PyPI is allowed"
            )
        wheels = package.get("wheels", [])
        if not isinstance(wheels, list) or not all(isinstance(item, dict) for item in wheels):
            raise _bad(f"the wheels of {name} are not a list of tables")
        for item in wheels:
            url = item.get("url")
            if not isinstance(url, str):
                raise _bad(f"a wheel of {name} has no url")
            host = url.split("/")[2:3]
            if host != [FILES_HOST]:
                raise DependencyError(f"{name} has a wheel on {host[0] if host else '?'}")
        packages[f"{canonical(name)}=={version}"] = package
    return packages


def read(raw: bytes) -> dict[str, dict[str, Any]]:
    """The registry packages of a uv.lock by `name==version`. Anything wrong with the file, from a
    wrong type to nesting too deep to parse, is a DependencyError."""
    try:
        return _check(tomllib.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, RecursionError, ValueError) as error:
        raise DependencyError(f"uv.lock cannot be read: {type(error).__name__}") from error
