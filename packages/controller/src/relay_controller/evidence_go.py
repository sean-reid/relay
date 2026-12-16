"""The report `go test` writes: every package that reports ok has its test binary's PASS."""

import re
from collections.abc import Callable, Collection, Iterable, Sequence

from relay_domain.identifiers import glob_covers

BOOLEANS = frozenset({"v", "short", "failfast", "cover", "benchmem", "trimpath"})
VALUED = frozenset(
    {
        "count",
        "run",
        "skip",
        "timeout",
        "shuffle",
        "parallel",
        "p",
        "cpu",
        "vet",
        "tags",
        "mod",
        "covermode",
        "coverpkg",
        "bench",
        "benchtime",
    }
)
OK_LINE = re.compile(r"^ok  \t(\S+)\t(?:\(cached\)|\d+(?:\.\d+)?s)", re.MULTILINE)
PASS_LINE = re.compile(r"PASS$", re.MULTILINE)


TEST_PROBES = tuple(
    f"{directory}{name}_test.go"
    for directory in ("", "a/", "a/b/c/d/")
    for name in ("a", "m", "z", "A", "Z", "0", "9", "ab", "a_b", "ab.cd", "x" * 60)
)


def tests_protected(patterns: Iterable[str]) -> bool:
    """Whether the protected patterns cover a `_test.go` file of any name at any depth, so the
    task can add none."""
    return any(all(glob_covers(pattern, probe) for probe in TEST_PROBES) for pattern in patterns)


def verbose(args: Sequence[str]) -> bool | None:
    """Whether a plain -v is among `args`, or None when an argument could change what the run
    prints: only options whose effect on the output is known are read."""
    found = False
    at = 0
    while at < len(args):
        word = args[at]
        at += 1
        if word in ("-args", "--args"):
            if any(rest.lstrip("-").startswith("test.") for rest in args[at:]):
                return None
            break
        if not word.startswith("-"):
            continue
        if word.startswith("---") or word in ("-", "--"):
            return None
        name, equals, _ = word.lstrip("-").partition("=")
        if name == "v" and not equals:
            found = True
        elif name in VALUED:
            at += 0 if equals else 1
        elif name not in BOOLEANS or name == "v":
            return None
    return found


def with_verbose(argv: Sequence[str]) -> tuple[str, ...]:
    """`argv` of a `go test` command with -v after the subcommand."""
    return (*argv[:2], "-v", *argv[2:])


Skipped = tuple[Collection[str], Collection[str]]
Skipping = Skipped | Callable[[], Skipped]


def _in_module(package: str, module: str | None) -> bool:
    return module is None or package == module or package.startswith(f"{module}/")


def packages(text: str, module: str | None = None) -> list[tuple[str, bool]]:
    """The packages that report ok, in order, each with whether a PASS line stands between the
    ok line before it and its own. go prints a package's output in front of its ok line, so a
    test may print before PASS or after it and stay inside the package's own stretch. An ok line
    for a package outside the module is output of a test and ends nothing."""
    found: list[tuple[str, bool]] = []
    passed = False
    for line in text.replace("\r", "").splitlines():
        ok = OK_LINE.match(line)
        if ok is not None:
            if _in_module(ok.group(1), module):
                found.append((ok.group(1), passed))
                passed = False
        elif PASS_LINE.search(line):
            passed = True
    return found


def incomplete(
    text: str,
    module: str | None = None,
    skipping: Skipping = ((), ()),
) -> tuple[str, bool] | None:
    """What the report lacks when a package reports ok without a PASS of its own, else None, with
    whether a package without a PASS has a TestMain in a file the task may write.
    `skipping` is the packages whose TestMain may leave before the tests run, those in trusted
    files and those the task may write, or a function that gives them, called only when some
    package shows no PASS. A trusted one is not counted, and the note says when a package without
    a PASS is of the second kind."""
    found = packages(text, module)
    silent = [package for package, passed in found if not passed]
    if not silent:
        return None
    trusted, writable = skipping() if callable(skipping) else skipping
    counted = [(package, passed) for package, passed in found if passed or package not in trusted]
    reported = len(counted)
    passes = sum(1 for _, passed in counted if passed)
    if reported <= passes:
        return None
    many = reported != 1
    note = (
        f"go test reported ok for {reported} package{'s' if many else ''} and its output shows "
        f"PASS {passes} time{'' if passes == 1 else 's'}"
    )
    maybe = [package for package, passed in counted if not passed and package in writable]
    if maybe:
        note += (
            f"; {', '.join(maybe)} has a TestMain in a file the task may write, "
            "which can leave early"
        )
    return note, bool(maybe)
