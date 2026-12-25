"""What a check's argv makes pytest read: the directories it names, collects, and walks for config."""

import posixpath
import re
import shlex

VALUE_OPTIONS = frozenset(
    {
        "-c", "--config-file", "--rootdir", "--ignore", "--ignore-glob", "--junitxml",
        "--junit-xml", "--basetemp", "--cov", "--cov-report", "--cov-config", "--cov-fail-under",
        "-k", "-m", "-p", "-o", "--override-ini", "--deselect", "--confcutdir", "--import-mode",
        "--tb", "-W", "--durations", "--durations-min", "-n", "--numprocesses", "--maxfail",
        "--log-level", "--log-file", "--log-cli-level", "--log-format", "--capture", "--color",
        "-r", "--doctest-glob", "--timeout", "--reruns", "--dist", "--html", "--assert",
        "--show-capture", "--code-highlight", "--max-worker-restart", "--randomly-seed",
        "--cache-dir", "--log-date-format", "--log-file-level", "--report-log", "--pastebin",
    }
)  # fmt: skip
FLAGS = frozenset(
    {
        "-q", "-qq", "-v", "-vv", "-vvv", "-x", "-s", "-l", "-h", "-V", "-ra", "-rA", "-rf", "-rs",
        "-rx", "-rX", "-rp", "-rP", "-rE", "-rw", "-rfE", "-rsx", "--verbose", "--quiet",
        "--exitfirst", "--collect-only", "--co", "--lf", "--last-failed", "--ff", "--failed-first",
        "--nf", "--new-first", "--sw", "--stepwise", "--pyargs", "--no-header", "--no-summary",
        "--strict-markers", "--strict-config", "--strict", "--disable-warnings",
        "--disable-pytest-warnings", "--showlocals", "--setup-show", "--fixtures", "--markers",
        "--trace", "--pdb", "--doctest-modules", "--doctest-continue-on-failure", "--full-trace",
        "--runxfail", "--no-cov", "--cov-append", "--keep-duplicates", "--version", "--debug",
        "--continue-on-collection-errors", "--setup-only", "--setup-plan", "--noconftest",
        "--fixtures-per-test", "--sw-skip", "--stepwise-skip", "--trace-config",
        "--no-fixture-setup",
    }
)  # fmt: skip
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
JOINERS = frozenset({"&&", "||", ";", "|", "&"})
CHANGES_DIRECTORY = frozenset({"cd", "pushd", "-C", "--directory", "--project", "--chdir"})
CHANGES_DIRECTORY_WITH = ("--directory=", "--project=", "--chdir=")
DISCOVERY_SETTINGS = ("python_files", "python_classes", "python_functions", "testpaths", "addopts")
SHELL_C = re.compile(r"^-[A-Za-z]*c$")
REDIRECT = re.compile(r"^\d*(>>?|<)&?$")
REDIRECT_WITH_TARGET = re.compile(r"^\d*(>>?|<)&?\S+$")
ENV_PREFIX = re.compile(r"^[A-Za-z_]\w*=")


def _segments(argv: tuple[str, ...]) -> tuple[list[list[str]], bool]:
    """The commands of `argv`, with the string the first shell in it is given by a `-c` flag split
    into its own, and whether that string could not be read. What comes before the shell is a
    command of its own."""
    for index, token in enumerate(argv):
        if posixpath.basename(token) not in SHELLS:
            continue
        for flag in range(index + 1, len(argv) - 1):
            if SHELL_C.match(argv[flag]):
                found, unreadable = _split(argv[flag + 1])
                return [list(argv[:index]), *found], unreadable
    return [list(argv)], False


def _split(text: str) -> tuple[list[list[str]], bool]:
    try:
        lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return [[]], True
    found: list[list[str]] = [[]]
    for token in tokens:
        if token in JOINERS:
            found.append([])
        else:
            found[-1].append(token)
    return found, False


def _unsettled(segment: list[str]) -> bool:
    """Whether the segment changes directory, expands a variable or a command, or sets a
    PYTEST variable, so that no argument of it can be placed."""
    for token in segment:
        if any(c.isspace() for c in token) and "pytest" in token.lower():
            return True
        if token in CHANGES_DIRECTORY or token.startswith(CHANGES_DIRECTORY_WITH):
            return True
        if "$" in token or "`" in token or token in ("(", ")"):
            return True
        if ENV_PREFIX.match(token) and "PYTEST" in token.upper():
            return True
    return False


class PytestReach:
    """Where a check's pytest looks. `named` are the directories its argv names, `collected` the
    ones it collects test files from, `files` the test files it names, `config_files` the files
    `-c` names. `unknown` is set when the argv cannot be placed: pytest then reads from the root
    and any directory may hold its config. `real` says the argv holds a pytest invocation; when
    it does not, the root reading is a fallback. `doctest` is set when pytest imports modules
    for doctests. `hides` is set when the argv sets a PYTEST variable, which can replace the options
    the controller reads pytest's configuration with."""

    def __init__(self, paths: frozenset[str], argv: tuple[str, ...], root: str = "") -> None:
        self.named: list[str] = []
        self.collected: list[str] = []
        self.files: list[str] = []
        self.config_files: list[str] = []
        self.unknown = False
        self.real = False
        self.doctest = False
        self.hides = False
        self._directories = {d for p in paths for d in _ancestors(p)}
        self._paths = paths
        self._root = root.rstrip("/")
        segments, unreadable = _segments(argv)
        self.unknown = unreadable
        for segment in segments:
            self.unknown |= _unsettled(segment)
            self.hides |= any(ENV_PREFIX.match(t) and "PYTEST" in t.upper() for t in segment)
            if any(any(c.isspace() for c in t) and "pytest" in t.lower() for t in segment):
                self.real = True
            for index, token in enumerate(segment):
                if posixpath.basename(token) in ("pytest", "py.test"):
                    self.real = True
                    self.unknown |= self._invocation(segment[index + 1 :])
        if self.unknown or not self.named:
            self.named.append("")
            self.collected.append("")

    def _relative(self, token: str) -> str | None:
        """`token` as a path under the checkout, or None when it is outside it or unclear."""
        target = token
        if posixpath.isabs(target):
            if not self._root or not (target == self._root or target.startswith(f"{self._root}/")):
                return None
            target = target[len(self._root) :].lstrip("/")
        target = posixpath.normpath(target or ".")
        if target == ".." or target.startswith("../"):
            return None
        return "" if target == "." else target

    def _invocation(self, args: list[str]) -> bool:
        """Read the arguments of one pytest; whether something in them could not be placed."""
        unknown = False
        skip = False
        after_dashes = False
        index = 0
        while index < len(args):
            arg = args[index]
            index += 1
            if skip:
                skip = False
                if args[index - 2] in ("-c", "--config-file"):
                    unknown |= self._config(arg)
                else:
                    unknown |= _discovery(args[index - 2], arg)
                continue
            if REDIRECT.match(arg):
                index += 1
            elif REDIRECT_WITH_TARGET.match(arg) or (
                arg.isdigit() and index < len(args) and REDIRECT.match(args[index])
            ):
                continue
            elif not after_dashes and arg == "--":
                after_dashes = True
            elif not after_dashes and arg.startswith("-") and arg != "-":
                name, equals, value = arg.partition("=")
                self.doctest |= name == "--doctest-modules"
                unknown |= name in ("-p", "--pyargs") or _discovery(name, value)
                unknown |= name[:2] == "-p" and len(name) > 2 and name[2] != "-"
                if name in ("-c", "--config-file") and equals:
                    unknown |= self._config(value)
                elif name in VALUE_OPTIONS and not equals:
                    skip = True
                elif not (equals or name in FLAGS or name in VALUE_OPTIONS or _attached(name)):
                    unknown |= index < len(args) and not args[index].startswith("-")
                if name[:2] == "-o" and len(name) > 2 and name[2] != "-":
                    unknown |= _discovery("-o", arg[2:])
            else:
                unknown |= self._path(arg)
        return unknown

    def _config(self, value: str) -> bool:
        target = self._relative(value)
        if target is None or not target:
            return True
        self.config_files.append(target)
        return False

    def _path(self, token: str) -> bool:
        node, marker, _ = token.partition("::")
        target = self._relative(node)
        if target is None:
            return True
        if marker or target.endswith(".py") or target in self._paths:
            self.files.append(target)
            self.named.append(target.rpartition("/")[0])
        elif target == "" or target in self._directories:
            self.named.append(target)
            self.collected.append(target)
        else:
            return True
        return False

    @property
    def config(self) -> list[str]:
        """Every directory below the root that pytest walks for rootdir and inifile discovery."""
        found: list[str] = []
        for directory in self.named:
            parts = directory.split("/") if directory else []
            for depth in range(len(parts), 0, -1):
                found.append("/".join(parts[:depth]))
        return list(dict.fromkeys(found))


def _discovery(option: str, value: str) -> bool:
    """Whether an -o setting changes which files pytest collects."""
    return option in ("-o", "--override-ini") and value.split("=", 1)[0] in DISCOVERY_SETTINGS


def _attached(name: str) -> bool:
    """Whether a short option carries its value in the same token, as `-kexpr` does."""
    return len(name) > 2 and name[0] == "-" and name[1] in "kmpocnWr"


def _ancestors(path: str) -> list[str]:
    parts = path.split("/")[:-1]
    return ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]
