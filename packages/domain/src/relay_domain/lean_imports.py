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
        "LakeMain",
        "LeanChecker",
        "LeanExport",
        "LeanIR",
        "Leanc",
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

_PART = r"[A-Za-z_][A-Za-z0-9_]*"
MODULE_PATTERN = rf"{_PART}(?:\.{_PART})*"
_MODULE = re.compile(MODULE_PATTERN)
_NAME = re.compile(rf"(?:«{_PART}»|{_PART})(?:\.(?:«{_PART}»|{_PART}))*")
_LIBRARY_NAME = re.compile(r"[^\W\d][\w']*(?:\.[^\W\d][\w']*)*")
_ENDS = ("", " ", "\t", "\r", "\n")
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


class HeaderError(ValueError):
    """An import the reader cannot read, or a header Lean would refuse; `line` counts from 1."""

    def __init__(self, line: int, reason: str) -> None:
        super().__init__(f"line {line}: {reason}")
        self.line = line


def _blank(source: str) -> str:
    """`source` with each comment blanked, newlines kept, and a documentation comment marked
    by a NUL where it starts."""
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
            width = 2 if pair in ("/-", "-/") else 1
            kept.append(source[index : index + width] if source[index] == "\n" else " " * width)
            index += width
        elif pair == "/-":
            doc = source[index + 2 : index + 3] in ("!", "-")
            kept.append("\x00 " if doc else "  ")
            depth = 1
            index += 2
        elif pair == "--":
            end = source.find("\n", index)
            index = len(source) if end < 0 else end
        else:
            kept.append(source[index])
            index += 1
    return "".join(kept)


def header_imports(source: str) -> list[str]:
    """The modules the header of `source` imports, in order, up to its first command.

    A module name is read by the rule the containers lay modules out by: ASCII letters, digits
    and underscores, each part optionally written in guillemets, which are dropped. A module of
    a library of the image may use any identifier the library does.

    Raises HeaderError for what Lean would refuse or the reader cannot read: a byte-order mark,
    a documentation comment before an import, a module name that is not plain.
    """
    if source.startswith("\ufeff"):
        raise HeaderError(1, "the file starts with a byte-order mark")
    text = _blank(source)

    def line(at: int) -> int:
        return text.count("\n", 0, at) + 1

    at = _skip(text, 0)
    found: list[str] = []
    while True:
        word = _WORD.match(text, at)
        if word is not None:
            at = _skip(text, word.end())
            continue
        if text.startswith("\x00", at):
            ahead = _skip(text, at + 2)
            while text.startswith("\x00", ahead):
                ahead = _skip(text, ahead + 2)
            if _IMPORT.match(text, ahead) is not None:
                raise HeaderError(line(ahead), "an import follows a documentation comment")
            return found
        keyword = _IMPORT.match(text, at)
        if keyword is None:
            return found
        at = _skip(text, keyword.end())
        if text.startswith("all", at) and text[at + 3 : at + 4].isspace():
            at = _skip(text, at + 3)
        name = _NAME.match(text, at)
        if name is None or text[name.end() : name.end() + 1] not in _ENDS:
            name = _LIBRARY_NAME.match(text, at)
            library = name is not None and name.group().split(".")[0] in LIBRARY_ROOTS
            if name is None or not library or text[name.end() : name.end() + 1] not in _ENDS:
                raise HeaderError(line(at), "an import names a module that is not a plain name")
        found.append(name.group().replace("«", "").replace("»", ""))
        at = _skip(text, name.end())
