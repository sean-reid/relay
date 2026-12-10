"""The tests `go test` runs, read from trusted `_test.go` files without running Go."""

import os
import posixpath
from collections.abc import Collection, Sequence

from relay_controller.expected_files import MAX_DEPTH, MAX_ENTRIES, ExpectedTest, Reader, Trust

KNOWN_OS = frozenset(
    [
        "aix",
        "android",
        "darwin",
        "dragonfly",
        "freebsd",
        "hurd",
        "illumos",
        "ios",
        "js",
        "linux",
        "nacl",
        "netbsd",
        "openbsd",
        "plan9",
        "solaris",
        "wasip1",
        "windows",
        "zos",
    ]
)
KNOWN_ARCH = frozenset(
    [
        "386",
        "amd64",
        "amd64p32",
        "arm",
        "armbe",
        "arm64",
        "arm64be",
        "loong64",
        "mips",
        "mipsle",
        "mips64",
        "mips64le",
        "mips64p32",
        "mips64p32le",
        "ppc",
        "ppc64",
        "ppc64le",
        "riscv",
        "riscv64",
        "s390",
        "s390x",
        "sparc",
        "sparc64",
        "wasm",
    ]
)
BOOL_FLAGS = frozenset(
    ["v", "short", "race", "failfast", "cover", "msan", "asan", "trimpath", "a", "buildvcs"]
)
VALUE_FLAGS = frozenset(
    [
        "count",
        "p",
        "parallel",
        "timeout",
        "tags",
        "mod",
        "covermode",
        "coverprofile",
        "coverpkg",
        "cpu",
        "shuffle",
        "vet",
        "ldflags",
        "gcflags",
    ]
)
SKIPPED_DIRECTORIES = ("vendor", "testdata", "node_modules")
MAX_PARAMETER_TOKENS = 8

Token = tuple[str, str]


def _lex(source: str) -> list[Token]:
    """Identifiers ("id"), plain strings ("str", the text between the quotes), other strings
    and runes ("lit"), numbers ("num"), symbols ("sym") and comments ("comment")."""
    tokens: list[Token] = []
    at, size = 0, len(source)
    while at < size:
        char = source[at]
        if char in " \t\r\n\f\v":
            at += 1
        elif source.startswith("//", at):
            end = source.find("\n", at)
            end = size if end < 0 else end
            tokens.append(("comment", source[at:end]))
            at = end
        elif source.startswith("/*", at):
            end = source.find("*/", at + 2)
            end = size if end < 0 else end + 2
            tokens.append(("comment", source[at:end]))
            at = end
        elif char == "`":
            end = source.find("`", at + 1)
            end = size if end < 0 else end + 1
            tokens.append(("lit", ""))
            at = end
        elif char in "\"'":
            end = at + 1
            while end < size and source[end] not in (char, "\n"):
                end += 2 if source[end] == "\\" else 1
            body = source[at + 1 : end]
            plain = char == '"' and "\\" not in body and end < size and source[end] == char
            tokens.append(("str", body) if plain else ("lit", ""))
            at = end + 1
        elif char == "_" or char.isalpha():
            end = at + 1
            while end < size and (source[end] == "_" or source[end].isalnum()):
                end += 1
            tokens.append(("id", source[at:end]))
            at = end
        elif char.isdigit():
            end = at + 1
            while end < size and (source[end].isalnum() or source[end] in "._"):
                end += 1
            tokens.append(("num", source[at:end]))
            at = end
        else:
            tokens.append(("sym", char))
            at += 1
    return tokens


def constrained_name(name: str) -> bool:
    """Whether a file name carries a GOOS or GOARCH suffix."""
    stem = name.removesuffix(".go").removesuffix("_test")
    underscore = stem.find("_")
    if underscore < 0:
        return False
    parts = stem[underscore:].split("_")
    if len(parts) >= 3 and parts[-2] in KNOWN_OS and parts[-1] in KNOWN_ARCH:
        return True
    return parts[-1] in KNOWN_OS or parts[-1] in KNOWN_ARCH


def _constrained_source(tokens: Sequence[Token]) -> bool:
    for kind, text in tokens:
        if kind != "comment":
            if text == "package":
                return False
            continue
        body = text[2:].lstrip() if text.startswith("//") else ""
        if text.startswith("//go:build") or body.startswith("+build"):
            return True
    return False


def _testing_alias(tokens: Sequence[Token]) -> str | None:
    """The name `testing` is imported under, or None when it is not imported or not usable."""
    grouped = False
    single = -1
    for at, token in enumerate(tokens):
        if token == ("id", "import"):
            grouped = tokens[at + 1 : at + 2] == [("sym", "(")]
            single = -1 if grouped else at + 3
        elif grouped and token == ("sym", ")"):
            grouped = False
        elif token == ("str", "testing") and (grouped or at < single):
            before = tokens[at - 1]
            named = before[0] == "id" and before[1] != "import"
            alias = before[1] if named or before == ("sym", ".") else "testing"
            return None if alias in ("_", ".") else alias
    return None


def _is_runner(name: str, prefix: str) -> bool:
    if not name.startswith(prefix) or name == "TestMain":
        return False
    rest = name[len(prefix) :]
    return rest == "" or not rest[0].islower()


def names_in(source: str, certain: bool = True) -> list[str]:
    """The `Test*` and `Fuzz*` functions a Go test file declares at its top level. With `certain`
    a file with a build constraint declares none, since it may not be built. Without it the file's
    `Example*` functions are names too."""
    tokens = _lex(source)
    if certain and _constrained_source(tokens):
        return []
    alias = _testing_alias(tokens)
    if alias is None:
        if certain:
            return []
        alias = ""
    code = [token for token in tokens if token[0] != "comment"]
    found: list[str] = []
    depth = 0
    at = 0
    while at < len(code):
        kind, text = code[at]
        if kind == "sym" and text in "({[":
            depth += 1
        elif kind == "sym" and text in ")}]":
            depth -= 1
        elif depth == 0 and kind == "id" and text == "func":
            name = _declared(code, at + 1, alias, certain)
            if name is not None:
                found.append(name)
        at += 1
    return list(dict.fromkeys(found))


def _declared(code: Sequence[Token], at: int, alias: str, certain: bool = True) -> str | None:
    """The name of the function declared at `at` when it has the signature of a test or a fuzz
    target, or without `certain` of an example, else None."""
    if at + 1 >= len(code) or code[at][0] != "id" or code[at + 1] != ("sym", "("):
        return None
    name = code[at][1]
    if not certain and code[at + 2 : at + 4] == [("sym", ")"), ("sym", "{")]:
        return name if _is_runner(name, "Example") else None
    close = at + 2
    while close < len(code) and code[close] != ("sym", ")"):
        if close - at > MAX_PARAMETER_TOKENS:
            return None
        close += 1
    parameter = [text for _, text in code[at + 2 : close]]
    if close + 1 >= len(code) or code[close + 1] != ("sym", "{"):
        return None
    if len(parameter) == 5 and code[at + 2][0] == "id":
        parameter = parameter[1:]
    if len(parameter) != 4 or parameter[:3] != ["*", alias, "."]:
        return None
    wanted = {"T": "Test", "F": "Fuzz"}.get(parameter[3])
    return name if wanted and _is_runner(name, wanted) else None


def declares_test_main(source: str) -> bool:
    """Whether a Go test file declares `TestMain` at its top level, constraints aside."""
    code = [token for token in _lex(source) if token[0] != "comment"]
    depth = 0
    for at, (kind, text) in enumerate(code):
        if kind == "sym" and text in "({[":
            depth += 1
        elif kind == "sym" and text in ")}]":
            depth -= 1
        elif (
            depth == 0
            and (kind, text) == ("id", "func")
            and code[at + 1 : at + 3]
            == [
                ("id", "TestMain"),
                ("sym", "("),
            ]
        ):
            return True
    return False


def module_path(reader: Reader) -> str | None:
    """The module path of the tree's go.mod, or None with no go.mod, a go.work or no module line."""
    if reader.exists("go.work"):
        return None
    text = reader.read("go.mod")
    if text is None:
        return None
    for line in text.splitlines():
        words = line.split()
        if len(words) == 2 and words[0] == "module":
            return words[1].strip('"`')
    return None


def _test_main_body(code: list[Token]) -> list[Token] | None:
    depth = 0
    for at, (kind, text) in enumerate(code):
        if kind == "sym" and text in "({[":
            depth += 1
        elif kind == "sym" and text in ")}]":
            depth -= 1
        elif (
            depth == 0
            and (kind, text) == ("id", "func")
            and code[at + 1 : at + 3]
            == [
                ("id", "TestMain"),
                ("sym", "("),
            ]
        ):
            parens, end = 0, at + 2
            while end < len(code):
                if code[end] == ("sym", "("):
                    parens += 1
                elif code[end] == ("sym", ")"):
                    parens -= 1
                    if parens == 0:
                        break
                end += 1
            while end < len(code) and code[end] != ("sym", "{"):
                end += 1
            braces, stop = 0, end
            while stop < len(code):
                braces += (code[stop] == ("sym", "{")) - (code[stop] == ("sym", "}"))
                if braces == 0:
                    break
                stop += 1
            return code[end + 1 : stop]
    return None


def test_main_can_leave_early(source: str) -> bool:
    """Whether the `TestMain` of a Go test file can end the process or return before `m.Run()` has
    run on every path: a leave in front of the first unconditional `m.Run()`, a `m.Run()` only in
    a branch, or none. A file without a readable `TestMain` is not."""
    code = [token for token in _lex(source) if token[0] != "comment"]
    body = _test_main_body(code)
    if body is None:
        return False
    depth = 0
    for at, (kind, text) in enumerate(body):
        previous = body[at - 1] if at else ("", "")
        if (kind, text) == ("sym", "{"):
            depth += 1
        elif (kind, text) == ("sym", "}"):
            depth -= 1
        elif kind == "id" and text == "Run" and previous == ("sym", "."):
            return depth > 0
        elif kind == "id" and (
            text in ("return", "panic")
            or (
                text in ("Exit", "Fatal", "Fatalf")
                and previous == ("sym", ".")
                and body[at + 4 : at + 5] != [("id", "Run")]
            )
        ):
            return True
    return True


def early_exit_packages(
    reader: Reader, trust: Trust, module: str, landed: Collection[str] = ()
) -> tuple[frozenset[str], frozenset[str]]:
    """The import paths of the packages whose `TestMain` can leave before the tests run, as one
    that skips a package without its database does: those whose file is trusted, and those whose
    file the task may write. A package of the first kind reports ok without a PASS on an honest
    run; one of the second may. `landed` is the paths a held-out overlay put there."""
    trusted: set[str] = set()
    writable: set[str] = set()
    seen = reader.walk(_skipped)
    for path in [*seen, *(path for path in landed if path not in seen)]:
        directory, _, name = path.rpartition("/")
        if not name.endswith("_test.go") or name[0] in "._":
            continue
        source = reader.read(path)
        if source is not None and test_main_can_leave_early(source):
            package = f"{module}/{directory}" if directory else module
            (trusted if trust(path) else writable).add(package)
    return frozenset(trusted), frozenset(writable)


def _unseen_tests(root: str) -> bool:
    """Whether a `_test.go` entry of the tree is one the reader cannot see: a link, or one past
    the caps of the walk."""
    entries = 0
    for here, directories, names in os.walk(root):
        directories[:] = [name for name in directories if not _skipped(name)]
        entries += len(directories) + len(names)
        depth = here[len(root) :].count(os.sep)
        if entries > MAX_ENTRIES or depth > MAX_DEPTH:
            return True
        for name in names:
            linked = os.path.islink(os.path.join(here, name))
            if linked and name.endswith("_test.go") and name[0] not in "._":
                return True
    return False


def unreadable_tests(reader: Reader, landed: Collection[str] = ()) -> bool:
    """Whether a `_test.go` file the go tool would read cannot be read here, so a `TestMain`
    in it would go unseen: one that is a link, past the caps of the walk, too big or not UTF-8."""
    if _unseen_tests(str(reader.root)):
        return True
    seen = reader.walk(_skipped)
    for path in [*seen, *(path for path in landed if path not in seen)]:
        name = path.rpartition("/")[2]
        if name.endswith("_test.go") and name[0] not in "._" and reader.read(path) is None:
            return True
    return False


def _selection(args: Sequence[str], module: str) -> list[tuple[str, bool]] | None:
    """The (directory, whole subtree) pairs the arguments select, or None when they select
    tests some other way than by package."""
    patterns: list[str] = []
    at = 0
    while at < len(args):
        word = args[at]
        at += 1
        if not word.startswith("-"):
            patterns.append(word)
            continue
        name, equals, _ = word.lstrip("-").partition("=")
        if name in VALUE_FLAGS:
            at += 0 if equals else 1
        elif name not in BOOL_FLAGS:
            return None
    chosen: list[tuple[str, bool]] = []
    for pattern in patterns or ["."]:
        found = _package_directory(pattern, module)
        if found is None:
            return None
        chosen.append(found)
    return chosen


def _package_directory(pattern: str, module: str) -> tuple[str, bool] | None:
    if pattern == module or pattern.startswith(f"{module}/"):
        pattern = "." + pattern[len(module) :]
    if pattern != "." and not pattern.startswith("./"):
        return None
    whole = pattern.endswith("/...")
    if whole:
        pattern = pattern[:-4] or "."
    if "..." in pattern or "\\" in pattern:
        return None
    clean = posixpath.normpath(pattern)
    if clean == ".." or clean.startswith(("../", "/")):
        return None
    if clean.split("/")[0] in SKIPPED_DIRECTORIES:
        return None
    return clean, whole


def _skipped(name: str) -> bool:
    return name in SKIPPED_DIRECTORIES or name[0] in "._"


def go_tests(reader: Reader, trust: Trust, args: Sequence[str]) -> tuple[ExpectedTest, ...] | None:
    """The top-level `Test*` and `Fuzz*` functions of the trusted `_test.go` files in the
    packages the arguments name, or None when they select by anything but package.

    Left out: files with a build constraint or a GOOS or GOARCH name suffix, every package with a
    `TestMain` in any of its test files, or a test file that cannot be read, and
    packages in nested modules, vendor and testdata directories."""
    module = module_path(reader)
    if module is None:
        return None
    selected = _selection(args, module)
    if selected is None:
        return None
    files = reader.walk(_skipped)
    nested = {posixpath.dirname(path) for path in files if path.endswith("/go.mod")}
    candidates: dict[str, list[str]] = {}
    for path in files:
        directory, _, name = path.rpartition("/")
        if not name.endswith("_test.go") or name[0] in "._":
            continue
        if any(directory == inner or directory.startswith(f"{inner}/") for inner in nested):
            continue
        if _within(directory or ".", selected):
            candidates.setdefault(directory, []).append(path)
    found: list[ExpectedTest] = []
    for directory, paths in candidates.items():
        read = {path: reader.read(path) for path in paths}
        if None in read.values() or any(declares_test_main(text or "") for text in read.values()):
            continue
        sources = {path: text or "" for path, text in read.items()}
        group = f"{module}/{directory}" if directory else module
        for path, source in sources.items():
            name = path.rpartition("/")[2]
            if trust(path) and not constrained_name(name):
                found += [ExpectedTest(group, test) for test in names_in(source)]
    return tuple(sorted(set(found)))


def _within(directory: str, selected: Sequence[tuple[str, bool]]) -> bool:
    return any(
        directory == target or (whole and (target == "." or directory.startswith(f"{target}/")))
        for target, whole in selected
    )
