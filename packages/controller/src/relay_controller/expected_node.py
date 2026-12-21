"""The tests `node --test` and vitest run, read from `it` and `test` calls in trusted files."""

import posixpath
from collections.abc import Sequence

from relay_controller.expected_files import ExpectedTest, Reader, Trust
from relay_domain.identifiers import glob_matches

MODULES = frozenset({"vitest", "node:test", "@playwright/test"})
CALLS = {"it": "test", "test": "test", "describe": "describe", "suite": "describe"}
REGEX_AFTER_WORDS = frozenset(
    [
        "return",
        "typeof",
        "case",
        "delete",
        "void",
        "throw",
        "in",
        "of",
        "instanceof",
        "new",
        "do",
        "else",
        "yield",
        "await",
    ]
)
REGEX_AFTER_SYMBOLS = frozenset("({[,;:=!&|?+-*%<>~^}")
EXTENSIONS = frozenset(["js", "mjs", "cjs", "ts", "mts", "cts", "jsx", "tsx"])
SKIPPED_DIRECTORIES = frozenset(
    ["node_modules", "dist", "cypress", ".git", ".idea", ".cache", ".output", ".temp", "coverage"]
)
CONFIG_EXTENSIONS = ("ts", "mts", "cts", "js", "mjs", "cjs")
DENIED_CONFIG = frozenset(
    [
        "exclude",
        "globals",
        "projects",
        "workspace",
        "typecheck",
        "root",
        "dir",
        "includeSource",
        "browser",
        "testNamePattern",
        "name",
        "setupFiles",
        "globalSetup",
        "mergeConfig",
        "defineWorkspace",
        "defineProject",
    ]
)
DENIED_FLAGS = frozenset(
    [
        "-t",
        "--testNamePattern",
        "--changed",
        "--shard",
        "--project",
        "--dir",
        "--root",
        "-r",
        "--config",
        "-c",
        "--workspace",
        "--typecheck",
        "--exclude",
        "--related",
        "--browser",
        "--mode",
        "--globals",
    ]
)
DENIED_NODE_FLAGS = (
    "--test-name-pattern",
    "--test-skip-pattern",
    "--test-only",
    "--test-shard",
    "--watch",
    "--run",
)
DEFAULT_EXTENSIONS = frozenset(["js", "mjs", "cjs"])
LISTED_MEMBERS = frozenset(["skip", "only", "todo", "concurrent", "sequential", "fails"])
GLOBAL_CALLS = {"it": "test", "test": "test", "describe": "describe", "suite": "describe"}
NAME_SEPARATOR = " > "
MAX_NESTING = 16
MAX_NAMES = 10_000

Token = tuple[str, str]


def _skip_quoted(source: str, at: int) -> int:
    quote = source[at]
    end = at + 1
    size = len(source)
    while end < size and source[end] not in (quote, "\n"):
        end += 2 if source[end] == "\\" else 1
    return min(end + 1, size)


def _skip_comment(source: str, at: int) -> int:
    if source.startswith("//", at):
        end = source.find("\n", at)
        return len(source) if end < 0 else end
    end = source.find("*/", at + 2)
    return len(source) if end < 0 else end + 2


def _skip_template(source: str, at: int) -> int:
    """The index past the template literal that opens at `at`, `${ }` expressions included."""
    depths = [-1]
    end = at + 1
    size = len(source)
    while end < size and depths:
        char = source[end]
        if depths[-1] == -1:
            if char == "\\":
                end += 2
                continue
            if char == "`":
                depths.pop()
            elif char == "$" and source[end + 1 : end + 2] == "{":
                depths.append(0)
                end += 1
            end += 1
        elif char == "`":
            depths.append(-1)
            end += 1
        elif char in "\"'":
            end = _skip_quoted(source, end)
        elif source.startswith(("//", "/*"), end):
            end = _skip_comment(source, end)
        else:
            if char == "{":
                depths[-1] += 1
            elif char == "}":
                if depths[-1] == 0:
                    depths.pop()
                else:
                    depths[-1] -= 1
            end += 1
    return min(end, size)


def _skip_regex(source: str, at: int, budget: list[int]) -> int | None:
    """The index past the regular expression literal at `at`, or None. The scanning of all
    literals in a file shares `budget`, so a file of slashes costs time in proportion to its size."""
    end = at + 1
    inside = False
    size = len(source)
    while end < size and source[end] != "\n" and budget[0] > 0:
        budget[0] -= 1
        char = source[end]
        if char == "\\":
            end += 1
        elif char == "[":
            inside = True
        elif char == "]":
            inside = False
        elif char == "/" and not inside:
            end += 1
            while end < size and (source[end].isalpha()):
                end += 1
            return end
        end += 1
    return None


def _regex_allowed(previous: Token | None) -> bool:
    if previous is None:
        return True
    kind, text = previous
    if kind == "id":
        return text in REGEX_AFTER_WORDS
    return kind == "sym" and text in REGEX_AFTER_SYMBOLS


def lex(source: str) -> list[Token]:
    """Identifiers, plain string literals ("str", the text between the quotes), other literals,
    numbers and one-character symbols. Comments, templates and regular expressions are dropped
    or become opaque literals."""
    tokens: list[Token] = []
    at, size = 0, len(source)
    budget = [4 * size + 1024]
    while at < size:
        char = source[at]
        if char in " \t\r\n\f\v":
            at += 1
        elif source.startswith(("//", "/*"), at):
            at = _skip_comment(source, at)
        elif char in "\"'":
            end = _skip_quoted(source, at)
            body = source[at + 1 : end - 1]
            plain = end - at >= 2 and source[end - 1 : end] == char and "\\" not in body
            tokens.append(("str", body) if plain else ("lit", ""))
            at = end
        elif char == "`":
            tokens.append(("lit", ""))
            at = _skip_template(source, at)
        elif char == "/":
            after_tag = source[at + 1 : at + 2] == ">" or tokens[-1:] == [("sym", "<")]
            allowed = not after_tag and _regex_allowed(tokens[-1] if tokens else None)
            closed = _skip_regex(source, at, budget) if allowed else None
            tokens.append(("lit", "") if closed else ("sym", "/"))
            at = closed or at + 1
        elif char in "_$" or char.isalpha():
            end = at + 1
            while end < size and (source[end] in "_$" or source[end].isalnum()):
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


def _markup(tokens: Sequence[Token]) -> bool:
    """Whether the file closes a JSX tag, which a lexer without a grammar cannot tell from a
    regular expression."""
    return any(
        pair in ([("sym", "<"), ("sym", "/")], [("sym", "/"), ("sym", ">")])
        for pair in (list(tokens[at : at + 2]) for at in range(len(tokens)))
    )


def _bindings(tokens: Sequence[Token]) -> dict[str, str]:
    """Local names bound to `it`, `test`, `describe` or `suite` from vitest or node:test."""
    bound: dict[str, str] = {}
    for at, (kind, text) in enumerate(tokens):
        if kind != "str" or text not in MODULES:
            continue
        if tokens[at - 1 : at] == [("id", "from")]:
            _destructured(tokens, at - 1, bound, default=text != "vitest")
        elif tokens[at - 2 : at] == [("id", "require"), ("sym", "(")] and tokens[
            at - 3 : at - 2
        ] == [("sym", "=")]:
            _destructured(tokens, at - 3, bound, default=True)
    return bound


def _destructured(tokens: Sequence[Token], end: int, bound: dict[str, str], default: bool) -> None:
    """Bind what precedes `end`: a `{ a, b as c }` list, or a default import named for `test`."""
    if tokens[end - 1 : end] == [("sym", "}")]:
        start = end - 1
        while start > max(end - 200, 0) and tokens[start] != ("sym", "{"):
            start -= 1
        if tokens[start] == ("sym", "{"):
            _bind(tokens[start + 1 : end - 1], bound)
    elif default and end >= 1 and tokens[end - 1][0] == "id" and tokens[end - 1][1] != "from":
        bound[tokens[end - 1][1]] = "test"


def _bind(names: Sequence[Token], bound: dict[str, str]) -> None:
    """Add the `{ a, b as c }` names of an import or a destructuring."""
    words = [text for kind, text in names if kind == "id" or text in ",:"]
    for item in " ".join(words).replace(":", " as ").split(","):
        parts = item.split()
        wanted = parts[0] if parts else ""
        local = parts[-1] if len(parts) == 3 and parts[1] == "as" else wanted
        if wanted in CALLS and len(parts) in (1, 3):
            bound[local] = CALLS[wanted]


def _pairs(tokens: Sequence[Token]) -> dict[int, int]:
    """For each `(` that is closed, the index of its `)`. One pass, so a file of unclosed `(` is
    no slower to read than any other."""
    pairs: dict[int, int] = {}
    stack: list[int] = []
    for index, token in enumerate(tokens):
        if token == ("sym", "("):
            stack.append(index)
        elif token == ("sym", ")") and stack:
            pairs[stack.pop()] = index
    return pairs


def _callback_brace(
    tokens: Sequence[Token], closes: dict[int, int], at: int, params: bool = False
) -> int | None:
    """The index of the `{` that opens a describe callback whose `(` is at `at + 1`, for a
    callback with no parameters, or with any when `params`, or None."""
    start = at + 4
    if tokens[start : start + 1] == [("id", "async")]:
        start += 1
    function = tokens[start : start + 1] == [("id", "function")]
    if function:
        start += 1
        if tokens[start : start + 1] and tokens[start][0] == "id":
            start += 1
    if tokens[start : start + 1] != [("sym", "(")]:
        return None
    close = closes.get(start)
    if close is None or (not params and close != start + 1):
        return None
    if function:
        return close + 1 if tokens[close + 1 : close + 2] == [("sym", "{")] else None
    arrow = tokens[close + 1 : close + 4]
    return close + 3 if arrow == [("sym", "="), ("sym", ">"), ("sym", "{")] else None


def _member_width(tokens: Sequence[Token], closes: dict[int, int], at: int) -> int | None:
    """The tokens a `.skip`-style member adds to the call at `at`, or None when it is no call."""
    if tokens[at + 1 : at + 2] == [("sym", "(")]:
        return 0
    member = tokens[at + 2 : at + 3]
    if tokens[at + 1 : at + 3] == [("sym", "."), ("id", "each")]:
        start = at + 3
        if tokens[start : start + 1] == [("sym", "(")]:
            close = closes.get(start)
            start = start if close is None else close + 1
        elif tokens[start : start + 1] and tokens[start][0] == "lit":
            start += 1
        return start - at - 1 if tokens[start : start + 1] == [("sym", "(")] else None
    if (
        tokens[at + 1 : at + 2] == [("sym", ".")]
        and member
        and tokens[at + 3 : at + 4] == [("sym", "(")]
    ):
        return 2 if member[0] in [("id", name) for name in LISTED_MEMBERS] else None
    return None


CONTROL_WORDS = frozenset(["if", "for", "while", "switch", "catch", "with"])
EXITS = frozenset(["exit", "reallyExit", "abort", "kill"])


MAX_ANNOTATION = 80


def _parameters_end(tokens: Sequence[Token], at: int, budget: list[int]) -> int | None:
    """The index of the `)` that ends the parameters of a function whose body opens at `at`, with
    or without a return type such as `: number`, `: Promise<T[]>` or `: () => void`, else None.
    The reading of all the braces of a file shares `budget`, so it costs time in proportion to the
    file's size."""
    if tokens[at - 1 : at] == [("sym", ")")]:
        return at - 1
    depth = 0
    index = at - 1
    while index > 0 and at - index <= MAX_ANNOTATION and budget[0] > 0:
        budget[0] -= 1
        kind, text = tokens[index]
        if kind == "sym":
            if text == ">" and tokens[index - 1] == ("sym", "="):
                index -= 2
                continue
            if text in ">)]}":
                depth += 1
            elif text in "<([{":
                if not depth:
                    return None
                depth -= 1
            elif not depth and text == ":":
                return index - 1 if tokens[index - 1] == ("sym", ")") else None
            elif not depth and text in ";=,":
                return None
        index -= 1
    return None


def _function_brace(
    tokens: Sequence[Token], opens: dict[int, int], at: int, budget: list[int]
) -> bool:
    """Whether the `{` at `at` opens a function body: after `=>`, or after the parameters, and a
    return type if there is one, of anything but `if`, `for`, `for await`, `while`, `switch`,
    `catch` or `with`. Names, generics, `async`, `get` and `*` before the parameters do not matter."""
    if tokens[at - 2 : at] == [("sym", "="), ("sym", ">")]:
        return True
    close = _parameters_end(tokens, at, budget)
    if close is None or close not in opens:
        return False
    word = tokens[opens[close] - 1][1] if opens[close] else ""
    return word not in CONTROL_WORDS and word != "await"


def _exits_early(tokens: Sequence[Token], closes: dict[int, int]) -> bool:
    """Whether the file has a `return`, or a `process.exit` and its kin, outside every function,
    at any depth of braces. Such a file may end before it registers a test."""
    opens = {close: start for start, close in closes.items()}
    kinds: list[bool] = []
    functions = 0
    budget = [8 * len(tokens) + 1024]
    for at, (kind, text) in enumerate(tokens):
        if (kind, text) == ("sym", "{"):
            kinds.append(_function_brace(tokens, opens, at, budget))
            functions += kinds[-1]
        elif (kind, text) == ("sym", "}") and kinds:
            functions -= kinds.pop()
        elif functions:
            continue
        elif (kind, text) == ("id", "return") or (
            kind == "id"
            and text in EXITS
            and tokens[at - 2 : at] == [("id", "process"), ("sym", ".")]
            and tokens[at - 4 : at - 2] != [("sym", "="), ("sym", ">")]
        ):
            return True
    return False


def _scan(source: str, nested: bool, certain: bool) -> list[tuple[str, bool]]:
    """Each test of one file, and whether its title is a table's, written for `each` rows."""
    tokens = lex(source)
    bound = _bindings(tokens)
    closes = _pairs(tokens)
    if not certain:
        bound = {**GLOBAL_CALLS, **bound}
    elif (
        not bound
        or _markup(tokens)
        or _exits_early(tokens, closes)
        or any(
            tokens[at : at + 3] == [("sym", "."), ("id", "only"), ("sym", "(")]
            for at in range(len(tokens))
        )
    ):
        return []
    frames: list[str] = []
    titles: list[tuple[str, bool]] = []
    blocked = 0
    openers: dict[int, tuple[str, str, bool]] = {}
    found: list[tuple[str, bool]] = []
    for at, (kind, text) in enumerate(tokens):
        if kind == "sym" and text in "({[":
            frame, name, table = openers.get(at, ("other", "", False))
            frames.append(frame)
            if frame == "describe":
                titles.append((name, table))
            elif frame == "other":
                blocked += 1
        elif kind == "sym" and text in ")}]":
            if frames:
                frame = frames.pop()
                if frame == "describe":
                    titles.pop()
                elif frame == "other":
                    blocked -= 1
        elif (
            not certain
            and not nested
            and (kind, text) == ("id", "test")
            and tokens[at - 1 : at] == [("sym", ".")]
            and tokens[at + 1 : at + 2] == [("sym", "(")]
            and tokens[at + 2 : at + 3]
            and tokens[at + 2][0] == "str"
            and tokens[at + 3 : at + 4] == [("sym", ",")]
        ):
            found.append((tokens[at + 2][1], False))
        elif (
            kind == "id"
            and bound.get(text)
            and (not blocked or not certain)
            and _statement(tokens, at)
        ):
            role = bound[text]
            width = _member_width(tokens, closes, at)
            table = tokens[at + 1 : at + 3] == [("sym", "."), ("id", "each")]
            if role == "test" and tokens[at + 1 : at + 4] == _TEST_DESCRIBE:
                role, width = "describe", 2
            elif width is None or (width and certain):
                continue
            title, comma = (
                tokens[at + width + 2 : at + width + 3],
                tokens[at + width + 3 : at + width + 4],
            )
            if not title or title[0][0] != "str" or comma != [("sym", ",")]:
                continue
            if role == "test" and certain and not title[0][1].strip():
                continue
            options = tokens[at + width + 4 : at + width + 5] == [("sym", "{")]
            if role == "test" and (not certain or not options):
                if len(titles) <= MAX_NESTING and len(found) < MAX_NAMES:
                    chain = (
                        [*(name for name, _ in titles), title[0][1]] if nested else [title[0][1]]
                    )
                    if not certain or nested or not titles:
                        tabled = table or (nested and any(flag for _, flag in titles))
                        found.append((NAME_SEPARATOR.join(chain), tabled))
            elif role == "describe":
                brace = _callback_brace(tokens, closes, at + width, params=not certain)
                if brace is not None:
                    openers[at + width + 1] = ("call", "", False)
                    openers[brace] = ("describe", title[0][1], table)
    unique: dict[str, bool] = {}
    for name, tabled in found:
        unique[name] = unique.get(name, False) or tabled
    return list(unique.items())


def names_in(source: str, nested: bool = True, certain: bool = True) -> list[str]:
    """The tests of one file: calls `it("name", fn)` and `test("name", fn)` at the top level or
    in the body of a `describe("name", () => {...})`, named `describe > ... > name`.

    Left out: a call whose name is not a plain string literal, `skip`, `todo`, `each`, `only` and
    any other member form, a call with an options object, a call in any other function, loop or
    condition, and the whole file when it uses `.only`, does not import the functions, closes a
    JSX tag or has a `return` or a `process.exit` outside any function, and a test whose title is
    empty or only spaces. With `nested` false a test inside `describe` is left out too, because
    `node --test` prints only its own title.

    Without `certain` every call with a plain string name is a name, in any function or
    condition, with or without an import:
    - the members `skip`, `only`, `todo`, `concurrent`, `sequential` and `fails`;
    - `each` tables, named by their titles as written;
    - calls with an options object;
    - with `nested` false, a call `t.test("name", ...)`.
    With `nested` false a name is its own title alone."""
    return [name for name, _ in _scan(source, nested, certain)]


def declared_names_in(source: str, nested: bool = True) -> list[tuple[str, bool]]:
    """The names `names_in` gives without `certain`, each with whether its title is a table's,
    so its `%s` and `$name` stand for values."""
    return _scan(source, nested, False)


_TEST_DESCRIBE = [("sym", "."), ("id", "describe"), ("sym", "(")]


def _statement(tokens: Sequence[Token], at: int) -> bool:
    return at == 0 or tokens[at - 1] in (("sym", ";"), ("sym", "{"), ("sym", "}"))


def _matches_default(path: str) -> bool:
    parts = posixpath.basename(path).split(".")
    return len(parts) >= 3 and parts[-1] in EXTENSIONS and parts[-2] in ("test", "spec")


def _config(reader: Reader) -> list[str] | None:
    """The `test.include` patterns of the vitest config, [] for the defaults, None when the config
    is anything the lister cannot read."""
    for name in ("vitest.workspace", "vitest.projects"):
        if any(reader.exists(f"{name}.{ext}") for ext in (*CONFIG_EXTENSIONS, "json")):
            return None
    for base in ("vitest.config", "vite.config"):
        for ext in CONFIG_EXTENSIONS:
            if reader.exists(f"{base}.{ext}"):
                return _include(reader.read(f"{base}.{ext}"))
    return []


def _borrows(tokens: Sequence[Token]) -> bool:
    """Whether the config pulls in a relative module or spreads another object into itself."""
    for at, (kind, text) in enumerate(tokens):
        if kind == "str" and text.startswith("."):
            before = tokens[at - 1 : at]
            if before in ([("id", "from")], [("id", "import")]) or (
                before == [("sym", "(")]
                and tokens[at - 2 : at - 1] in ([("id", "require")], [("id", "import")])
            ):
                return True
        if tokens[at : at + 3] == [("sym", "."), ("sym", "."), ("sym", ".")]:
            return True
    return False


def _include(text: str | None) -> list[str] | None:
    if text is None:
        return None
    tokens = lex(text)
    if _markup(tokens) or _borrows(tokens):
        return None
    if any(kind == "id" and word in DENIED_CONFIG for kind, word in tokens):
        return None
    keys: list[str] = []
    found: list[int] = []
    for at, (kind, word) in enumerate(tokens):
        if (kind, word) == ("sym", "{"):
            named = tokens[at - 2][1] if tokens[at - 1 : at] == [("sym", ":")] else ""
            keys.append(named)
        elif (kind, word) == ("sym", "}") and keys:
            keys.pop()
        elif (kind, word) == ("id", "include") and keys[-1:] == ["test"]:
            found.append(at)
    if not found:
        return []
    if len(found) > 1 or tokens[found[0] + 1 : found[0] + 3] != [("sym", ":"), ("sym", "[")]:
        return None
    patterns: list[str] = []
    for kind, word in tokens[found[0] + 3 :]:
        if (kind, word) == ("sym", "]"):
            break
        if kind == "str" and not any(char in word for char in "{}[]()!"):
            patterns.append(word)
        elif (kind, word) != ("sym", ","):
            return None
    return patterns or None


def vitest_tests(
    reader: Reader, trust: Trust, args: Sequence[str]
) -> tuple[ExpectedTest, ...] | None:
    """The tests of the trusted files vitest selects, or None when its arguments or config
    select by anything but the file include patterns and path filters."""
    filters = [arg for arg in args if not arg.startswith("-")]
    if any(arg.split("=")[0] in DENIED_FLAGS for arg in args if arg.startswith("-")):
        return None
    include = _config(reader)
    if include is None:
        return None
    found: list[ExpectedTest] = []
    for path in reader.walk(lambda name: name in SKIPPED_DIRECTORIES):
        listed = (
            any(glob_matches(pattern, path) for pattern in include)
            if include
            else _matches_default(path)
        )
        if not listed or not trust(path):
            continue
        if filters and not any(item.removeprefix("./") in path for item in filters):
            continue
        found += [ExpectedTest(path, name) for name in names_in(reader.read(path) or "")]
    return tuple(sorted(set(found)))


def _unsearched(directory: str) -> bool:
    return directory.startswith(".") or directory == "node_modules"


def _searched(path: str) -> bool:
    """Whether a bare `node --test` runs the file: JavaScript named like a test, or under a
    `test` directory, outside dot directories and node_modules."""
    parts = path.split("/")
    name = parts[-1]
    stem, _, extension = name.rpartition(".")
    if extension not in DEFAULT_EXTENSIONS or not stem or name.startswith("."):
        return False
    if any(_unsearched(part) for part in parts[:-1]):
        return False
    return (
        stem.endswith((".test", "-test", "_test"))
        or stem.startswith("test-")
        or stem == "test"
        or "test" in parts[:-1]
    )


def default_files(reader: Reader) -> list[str]:
    """The files a bare `node --test` searches out, which are the ones of Node's default
    patterns present in every version that has them. TypeScript is left out."""
    found = reader.walk(_unsearched)
    return [
        path
        for path in [*found, *(p for p in reader.landed_paths() if p not in found)]
        if _searched(path)
    ]


def node_test_tests(
    reader: Reader, trust: Trust, args: Sequence[str]
) -> tuple[ExpectedTest, ...] | None:
    """The tests of the trusted files `node --test` is given by name, or found by its default
    search when it is given none. None for a pattern, a directory or any flag that selects tests."""
    files = [arg for arg in args if not arg.startswith("-")]
    if any(arg.startswith(DENIED_NODE_FLAGS) for arg in args):
        return None
    if not files:
        files = default_files(reader)
    found: list[ExpectedTest] = []
    for item in files:
        path = posixpath.normpath(item)
        if path.startswith(("/", "..")) or not reader.exists(path):
            return None
        if trust(path):
            found += [
                ExpectedTest(path, name) for name in names_in(reader.read(path) or "", nested=False)
            ]
    return tuple(sorted(set(found)))
