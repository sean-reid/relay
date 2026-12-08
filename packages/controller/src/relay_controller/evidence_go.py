"""The report `go test` writes: every package that reports ok has its test binary's PASS."""

import re
from collections.abc import Collection, Sequence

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


def _in_module(package: str, module: str | None) -> bool:
    return module is None or package == module or package.startswith(f"{module}/")


def incomplete(text: str, module: str | None = None, exempt: Collection[str] = ()) -> str | None:
    """What the report lacks when more packages report ok than show a PASS, else None. The
    count, not the order, is read: a test may print in front of PASS or after it. With the
    module path known, an ok line for a package outside it is output of a test, not go's. A
    package in `exempt` may report ok without a PASS and is not counted."""
    reported = sum(
        1
        for package in OK_LINE.findall(text)
        if _in_module(package, module) and package not in exempt
    )
    passed = len(PASS_LINE.findall(text.replace("\r", "")))
    if reported <= passed:
        return None
    many = reported != 1
    return (
        f"go test reported ok for {reported} package{'s' if many else ''} and its output shows "
        f"PASS {passed} time{'' if passed == 1 else 's'}"
    )
