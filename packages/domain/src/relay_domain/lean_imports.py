"""The project files a Lean proof file imports, and the imports in the header of a Lean file."""

import re
from typing import Self

from pydantic import model_validator

from relay_domain.base import Contract
from relay_domain.identifiers import RelativePath, Sha256, Slug

LIBRARY_ROOTS = frozenset(
    {
        "Init",
        "Std",
        "Lean",
        "Lake",
        "Mathlib",
        "Batteries",
        "Qq",
        "Aesop",
        "ProofWidgets",
        "ImportGraph",
        "LeanSearchClient",
        "Plausible",
    }
)
RESERVED_ROOTS = frozenset({"Cand", "Trusted"})
MAX_UPSTREAM_FILES = 64
MAX_UPSTREAM_FILE_BYTES = 1 << 20
MAX_UPSTREAM_TOTAL_BYTES = 16 << 20
HELD_DIRECTORY = "trusted/upstream"

_MODULE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
_NAME = re.compile(r"[^\W\d][\w']*(?:\.[^\W\d][\w']*)*")
_IMPORT = re.compile(r"(?:(?:public|private|meta)[ \t\r\n]+)*import\b")
_WORD = re.compile(r"(?:module|prelude)\b")
_SPACE = re.compile(r"[ \t\r\n]*")


def module_path(module: str) -> str:
    """The file a module is compiled from, relative to the root of its project."""
    return module.replace(".", "/") + ".lean"


def held_landing(module: str) -> str:
    """Where the trusted copy of an upstream module lands in the held-out directory."""
    return f"{HELD_DIRECTORY}/{module_path(module)}"


def is_module(text: str) -> bool:
    """Whether `text` is a project module name the containers can lay out: plain ASCII parts, and
    a first part that is neither a library of the image nor a directory the build keeps."""
    root = text.split(".")[0]
    return _MODULE.fullmatch(text) is not None and root not in RESERVED_ROOTS | LIBRARY_ROOTS


class UpstreamFile(Contract):
    """A project file a proof file imports, directly or through another upstream file.

    `owner` is the task whose proof file it is, and `sha256` then pins that task's trusted
    statement file. Without an owner no task writes the file and `sha256` pins the file itself.
    `path` is where the file lives in the repository.
    """

    module: str
    path: RelativePath
    sha256: Sha256
    owner: Slug | None = None

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if not is_module(self.module):
            raise ValueError(
                f"upstream module {self.module} is not a module name the build can lay out"
            )
        if self.path != module_path(self.module) and not self.path.endswith(
            "/" + module_path(self.module)
        ):
            raise ValueError(f"upstream file {self.path} is not the file of module {self.module}")
        return self


def _skip(text: str, at: int) -> int:
    found = _SPACE.match(text, at)
    return found.end() if found else at


def _blank(source: str) -> str:
    kept: list[str] = []
    depth = 0
    index = 0
    while index < len(source):
        pair = source[index : index + 2]
        if depth:
            if pair == "/-":
                depth += 1
            elif pair == "-/":
                depth -= 1
            kept.append(" ")
            index += 2 if pair in ("/-", "-/") else 1
        elif pair == "/-":
            depth = 1
            kept.append(" ")
            index += 2
        elif pair == "--":
            end = source.find("\n", index)
            index = len(source) if end < 0 else end
        else:
            kept.append(source[index])
            index += 1
    return "".join(kept)


def header_imports(source: str) -> list[str]:
    """The modules the header of `source` imports, in order. Raises ValueError for an import
    that cannot be read, such as a quoted module name."""
    text = _blank(source)
    at = _skip(text, 0)
    found: list[str] = []
    while True:
        word = _WORD.match(text, at)
        if word is not None:
            at = _skip(text, word.end())
            continue
        keyword = _IMPORT.match(text, at)
        if keyword is None:
            return found
        at = _skip(text, keyword.end())
        if text.startswith("all", at) and text[at + 3 : at + 4].isspace():
            at = _skip(text, at + 3)
        name = _NAME.match(text, at)
        if name is None:
            raise ValueError("an import names a module that cannot be read")
        found.append(name.group())
        at = _skip(text, name.end())
