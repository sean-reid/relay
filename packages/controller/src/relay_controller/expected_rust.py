"""The tests `cargo test` runs from a crate's `tests` directory, read without running cargo."""

import posixpath
import tomllib
from collections.abc import Sequence
from typing import Any

from relay_controller.expected_files import ExpectedTest, Reader, Trust

TEST_ATTRIBUTES = frozenset(
    [
        "should_panic",
        "allow",
        "warn",
        "deny",
        "forbid",
        "expect",
        "doc",
        "inline",
        "cold",
        "track_caller",
        "must_use",
        "deprecated",
    ]
)
MODULE_ATTRIBUTES = frozenset(["allow", "warn", "deny", "forbid", "expect", "doc"])
NEUTRAL_FLAGS = frozenset(
    [
        "--release",
        "-r",
        "--no-fail-fast",
        "--locked",
        "--offline",
        "--frozen",
        "-q",
        "--quiet",
        "-v",
        "--verbose",
        "--all-features",
        "--no-default-features",
    ]
)
NEUTRAL_VALUES = frozenset(
    ["--color", "--features", "-F", "--jobs", "-j", "--profile", "--target-dir"]
)
NEUTRAL_HARNESS = frozenset(["--nocapture", "--show-output", "-q", "--quiet"])
HARNESS_VALUES = frozenset(["--test-threads", "--color", "--format"])
OTHER_TARGETS = frozenset(
    ["--lib", "--bins", "--bin", "--doc", "--example", "--examples", "--bench", "--benches"]
)
DECLARING_ATTRIBUTES = frozenset(["test", "rstest", "test_case"])
FUNCTION_PREFIXES = frozenset(["pub", "async", "unsafe", "const"])
MAX_ATTRIBUTE_TOKENS = 200

Token = tuple[str, str]


def _skip_block_comment(source: str, at: int) -> int:
    depth = 0
    size = len(source)
    while at < size:
        if source.startswith("/*", at):
            depth += 1
            at += 2
        elif source.startswith("*/", at):
            depth -= 1
            at += 2
            if depth == 0:
                return at
        else:
            at += 1
    return size


def _skip_quoted(source: str, at: int, quote: str) -> int:
    """The index past the literal that opens at `at`, `\\` escaping the next character."""
    end = at + 1
    size = len(source)
    while end < size and source[end] != quote:
        end += 2 if source[end] == "\\" else 1
    return min(end + 1, size)


def _raw_string(source: str, at: int) -> int | None:
    """The index past a raw string whose `#`s or quote start at `at`, or None if it is not one."""
    end = at
    while end < len(source) and source[end] == "#":
        end += 1
    if end >= len(source) or source[end] != '"':
        return None
    close = source.find('"' + "#" * (end - at), end + 1)
    return len(source) if close < 0 else close + 1 + (end - at)


def _word(source: str, at: int) -> tuple[Token, int]:
    end = at + 1
    while end < len(source) and (source[end] == "_" or source[end].isalnum()):
        end += 1
    text = source[at:end]
    following = source[end : end + 1]
    if text in ("r", "br", "cr") and following in ('"', "#"):
        past = _raw_string(source, end)
        if past is not None:
            return ("lit", ""), past
        if text == "r" and following == "#" and source[end + 1 : end + 2].isalpha():
            stop = end + 1
            while stop < len(source) and (source[stop] == "_" or source[stop].isalnum()):
                stop += 1
            return ("id", source[at:stop]), stop
    if text in ("b", "c") and following == '"':
        return ("lit", ""), _skip_quoted(source, end, '"')
    if text == "b" and following == "'":
        return ("lit", ""), _skip_quoted(source, end, "'")
    return ("id", text), end


def _lex(source: str) -> list[Token]:
    tokens: list[Token] = []
    at, size = 0, len(source)
    while at < size:
        char = source[at]
        if char in " \t\r\n\f\v":
            at += 1
        elif source.startswith("//", at):
            end = source.find("\n", at)
            at = size if end < 0 else end
        elif source.startswith("/*", at):
            at = _skip_block_comment(source, at)
        elif char == "_" or char.isalpha():
            token, at = _word(source, at)
            tokens.append(token)
        elif char == '"':
            tokens.append(("lit", ""))
            at = _skip_quoted(source, at, '"')
        elif char == "'":
            if source[at + 1 : at + 2] == "\\" or source[at + 2 : at + 3] == "'":
                tokens.append(("lit", ""))
                at = _skip_quoted(source, at, "'")
            else:
                tokens.append(("sym", "'"))
                at += 1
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


def _attribute(code: Sequence[Token], at: int) -> tuple[list[str], int]:
    """The tokens of the attribute whose `[` is at `at`, and the index past its `]`."""
    depth = 0
    words: list[str] = []
    while at < len(code):
        kind, text = code[at]
        if kind == "sym" and text == "[":
            depth += 1
        elif kind == "sym" and text == "]":
            depth -= 1
            if depth == 0:
                return words, at + 1
        elif len(words) < MAX_ATTRIBUTE_TOKENS:
            words.append(text if kind in ("id", "sym") else "")
        at += 1
    return words, at


def _eligible(attributes: Sequence[list[str]]) -> bool:
    heads = [words[0] if words else "" for words in attributes]
    if heads.count("test") != 1 or ["test"] not in attributes:
        return False
    return all(head == "test" or head in TEST_ATTRIBUTES for head in heads)


def _declares_test(attributes: Sequence[list[str]]) -> bool:
    """Whether an attribute is `test`, `rstest` or `test_case`, or a path that ends in one."""
    for words in attributes:
        path: list[str] = []
        for word in words:
            if word != ":" and not word.isidentifier():
                break
            path.append(word)
        if "".join(path).split("::")[-1] in DECLARING_ATTRIBUTES:
            return True
    return False


def _test_function(code: Sequence[Token], at: int, certain: bool = True) -> str | None:
    """The name of the function whose `fn` is at `at` when it takes nothing and has a body.
    Without `certain` it may take parameters."""
    if at + 3 >= len(code) or code[at + 1][0] != "id":
        return None
    if not certain:
        return code[at + 1][1] if code[at + 2] == ("sym", "(") else None
    if code[at + 2] != ("sym", "(") or code[at + 3] != ("sym", ")"):
        return None
    after = code[at + 4 : at + 5]
    if after == [("sym", "{")]:
        return code[at + 1][1]
    if after == [("sym", "-")]:
        for kind, text in code[at + 4 : at + 60]:
            if kind == "sym" and text == "{":
                return code[at + 1][1]
            if kind == "sym" and text == ";":
                return None
    return None


def names_in(source: str, certain: bool = True) -> list[str]:
    """The `#[test]` functions a Rust file declares at module level, as `module::name`.

    Left out: `#[ignore]`, anything behind `#[cfg]` or `#[cfg_attr]`, a test with an attribute
    macro of any other kind, `async` or `unsafe` functions, and anything a macro generates. Without
    `certain` a test attribute may be any path ending in `test`, `rstest` or `test_case`, the
    function may be `async`, `unsafe` or take parameters, and only macro output stays out."""
    code = _lex(source)
    found: list[str] = []
    blocks: list[tuple[str, bool] | None] = []
    attributes: list[list[str]] = []
    nesting = 0
    at = 0
    while at < len(code):
        kind, text = code[at]
        if kind == "sym" and text == "#" and code[at + 1 : at + 2] == [("sym", "[")]:
            words, at = _attribute(code, at + 1)
            attributes.append(words)
            continue
        if kind == "sym" and text == "#" and code[at + 1 : at + 3] == [("sym", "!"), ("sym", "[")]:
            words, at = _attribute(code, at + 2)
            if certain and words[:1] in (["cfg"], ["cfg_attr"]):
                return []
            continue
        if kind == "id" and text == "mod" and code[at + 2 : at + 3] == [("sym", "{")]:
            heads = [words[0] if words else "" for words in attributes]
            skipped = certain and any(head not in MODULE_ATTRIBUTES for head in heads)
            blocks.append((code[at + 1][1], skipped))
            attributes = []
            at += 3
            continue
        if kind == "id" and text == "fn" and not nesting and all(blocks):
            name = _test_function(code, at, certain)
            before = code[at - 1] if at else ("", "")
            prefixes = {"pub"} if certain else FUNCTION_PREFIXES
            plain = before[0] not in ("id", "lit") or before[1] in prefixes
            modules = [item for item in blocks if item is not None]
            listed = _eligible(attributes) if certain else _declares_test(attributes)
            if name and plain and listed and not any(m[1] for m in modules):
                found.append("::".join([*(m[0] for m in modules), name]))
        if kind == "sym":
            if text == "{":
                blocks.append(None)
            elif text == "}" and blocks:
                blocks.pop()
            elif text in "([":
                nesting += 1
            elif text in ")]":
                nesting = max(nesting - 1, 0)
            if text in "{};":
                attributes = []
        if kind == "id" and text == "fn":
            attributes = []
        at += 1
    return list(dict.fromkeys(found))


def _arguments(args: Sequence[str]) -> set[str] | None:
    """The integration test targets the arguments select: a set of names, or {"*"} for all.
    None when they narrow by anything cargo or the harness filters on."""
    names: set[str] = set()
    everything = other = False
    at = 0
    harness = False
    while at < len(args):
        word = args[at]
        at += 1
        flag, equals, value = word.partition("=")
        if word == "--":
            harness = True
        elif harness:
            if flag in HARNESS_VALUES:
                at += 0 if equals else 1
            elif word not in NEUTRAL_HARNESS:
                return None
        elif flag == "--test":
            names.add(value if equals else args[at] if at < len(args) else "")
            at += 0 if equals else 1
        elif word in ("--tests", "--all-targets"):
            everything = True
        elif flag in OTHER_TARGETS:
            other = True
            at += 1 if flag in ("--bin", "--example", "--bench") and not equals else 0
        elif flag in NEUTRAL_VALUES:
            at += 0 if equals else 1
        elif word not in NEUTRAL_FLAGS:
            return None
    if everything or not (names or other):
        return {"*"}
    return names


def _manifest(reader: Reader) -> dict[str, Any] | None:
    text = reader.read("Cargo.toml")
    if text is None:
        return None
    try:
        manifest = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, RecursionError, ValueError):
        return None
    package = manifest.get("package")
    if not isinstance(package, dict) or package.get("autotests") is False:
        return None
    workspace = manifest.get("workspace")
    if isinstance(workspace, dict) and "default-members" in workspace:
        return None
    return manifest


def _declared_targets(manifest: dict[str, Any]) -> tuple[set[str], set[str]] | None:
    """The target names and paths a `[[test]]` table sets up itself, whose names are left out."""
    declared = manifest.get("test", [])
    if not isinstance(declared, list):
        return None
    names: set[str] = set()
    paths: set[str] = set()
    for item in declared:
        if not isinstance(item, dict):
            return None
        names.add(str(item.get("name", "")))
        if "path" in item:
            paths.add(posixpath.normpath(str(item["path"]).replace("\\", "/")))
    return names, paths


def _targets(reader: Reader) -> dict[str, str]:
    """Each file of the `tests` directory that cargo builds as a test target, by target name."""
    found: dict[str, str] = {}
    for name, is_directory in reader.children("tests"):
        if not is_directory and name.endswith(".rs"):
            found[name[:-3]] = f"tests/{name}"
        elif is_directory and reader.exists(f"tests/{name}/main.rs"):
            found[name] = f"tests/{name}/main.rs"
    return found


def rust_tests(
    reader: Reader, trust: Trust, args: Sequence[str]
) -> tuple[ExpectedTest, ...] | None:
    """The `#[test]` functions of the trusted test targets the arguments select, or None when
    they filter by name or package, or the manifest is not one package whose targets are all
    found by name.

    Only `tests/*.rs` and `tests/*/main.rs` of the crate at the root are read. A `[[test]]`
    table that names a target or a path takes that target out."""
    chosen = _arguments(args)
    manifest = _manifest(reader)
    declared = None if manifest is None else _declared_targets(manifest)
    if chosen is None or declared is None:
        return None
    found: list[ExpectedTest] = []
    for target, path in _targets(reader).items():
        if target in declared[0] or path in declared[1] or not trust(path):
            continue
        if "*" not in chosen and target not in chosen:
            continue
        found += [ExpectedTest(path, name) for name in names_in(reader.read(path) or "")]
    return tuple(sorted(set(found)))
