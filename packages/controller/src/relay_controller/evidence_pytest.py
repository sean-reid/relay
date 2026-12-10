"""The report pytest writes: a junit file at the end of every session, which a second run reads.

The closing line is text any program can print, so it settles nothing. A run that exits 0 from
`os._exit` writes no junit file, whatever the terminal prints. The second run goes through a shell
that prints the file's opening `testsuite` tag after the run, behind a nonce the controller chose
for that run; the counts in the tag must add up.
"""

import os
import re
import secrets
from collections.abc import Sequence

MARKER = "relay-junit"
SCRIPT = r"""
n=$1; shift
f=$(mktemp) || exit $?
"$@" --junitxml="$f"; code=$?
tag=
if [ -s "$f" ]; then
  if command -v dd >/dev/null 2>&1; then part=$(dd if="$f" bs=65536 count=1 2>/dev/null)
  elif command -v head >/dev/null 2>&1; then part=$(head -c 65536 "$f")
  else IFS= read -r part < "$f"; fi
  case $part in
    *"<testsuite "*)
      rest=${part#*"<testsuite "}
      case $rest in
        *">"*)
          tag="<testsuite ${rest%%>*}>"
          nl=$(printf '\nx'); nl=${nl%x}; cr=$(printf '\rx'); cr=${cr%x}
          case $tag in *"$nl"*|*"$cr"*) tag= ;; esac ;;
      esac ;;
  esac
fi
printf '\n'
[ -n "$tag" ] && printf '%s %s %s\n' "@MARKER@" "$n" "$tag"
rm -f "$f"; exit $code
""".replace("@MARKER@", MARKER)
PROGRAMS = ("pytest", "py.test")
PYTHONS = re.compile(r"python[0-9.]*")
UV_FLAGS = frozenset(
    {"--frozen", "--locked", "--no-sync", "--offline", "--isolated", "--no-project", "--no-dev"}
)
UV_VALUED = frozenset({"--with", "--extra", "--group", "--package", "--python", "-p"})
ANSI = re.compile(r"\x1b\[[0-9;]*m")
NO_SESSION = ("--version", "--help", "--markers")


def _after_module(argv: Sequence[str]) -> tuple[str, ...] | None:
    if len(argv) >= 3 and PYTHONS.fullmatch(os.path.basename(argv[0])):
        return tuple(argv[3:]) if argv[1] == "-m" and argv[2] in PROGRAMS else None
    return None


def arguments(argv: Sequence[str]) -> tuple[str, ...] | None:
    """What follows pytest when pytest itself is the program: argv[0], or `python -m pytest`,
    either one directly or after `uv run` and options whose effect is known; else None."""
    if not argv:
        return None
    first = os.path.basename(argv[0])
    if first in PROGRAMS:
        return tuple(argv[1:])
    if (found := _after_module(argv)) is not None:
        return found
    if first != "uv" or argv[1:2] != ("run",):
        return None
    at = 2
    while at < len(argv):
        word = argv[at]
        if word in UV_VALUED:
            at += 2
        elif word in UV_FLAGS:
            at += 1
        else:
            break
    rest = argv[at:]
    if rest[:1] and os.path.basename(rest[0]) in PROGRAMS:
        return tuple(rest[1:])
    return _after_module(rest)


def known(args: Sequence[str]) -> bool:
    """Whether a session is expected: not after `--`, where a flag would be a path, and not
    when an option only prints information, in which case no junit file is written."""
    for word in args:
        if word == "--":
            return False
        if not word.startswith("-"):
            continue
        if word.startswith("--"):
            if word.partition("=")[0] in NO_SESSION:
                return False
        elif "h" in word or "V" in word:
            return False
    return True


def nonce() -> str:
    return secrets.token_hex(16)


def with_junit(argv: Sequence[str], token: str) -> tuple[str, ...]:
    """`argv` run under a shell that prints the junit file's testsuite tag behind `token`."""
    return ("sh", "-c", SCRIPT, "sh", token, *argv)


def _counts(attributes: str) -> dict[str, int]:
    return {name: int(value) for name, value in re.findall(r'\b(\w+)="(\d+)"', attributes)}


def written(text: str, token: str) -> bool:
    """Whether the run printed a testsuite tag behind `token` whose counts add up."""
    for found in re.finditer(
        rf"^{MARKER} {re.escape(token)} <testsuite ([^>]*)>$", text, re.MULTILINE
    ):
        counts = _counts(found.group(1))
        if {"tests", "failures", "errors", "skipped"} <= counts.keys() and (
            counts["failures"] + counts["errors"] + counts["skipped"] <= counts["tests"]
        ):
            return True
    return False


def incomplete(text: str, token: str) -> str | None:
    """What the second run lacks when it passed and pytest did not write its junit file."""
    if written(text, token):
        return None
    return "pytest passed without writing a junit report that accounts for its tests"
