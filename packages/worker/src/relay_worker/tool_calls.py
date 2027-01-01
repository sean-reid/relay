"""The agent's last tool calls as short lines that are safe to store and show.

A command that puts literal text in a file is kept as the file it wrote. In every other line a
URL loses its userinfo, and these are replaced by `[redacted]`: a known token shape, a value
assigned or passed to a credential's name or to `-p`, `-a` or `-P` of a program not known to
take those as anything else, and, in what was typed at a
shell or searched for, any run of 20 or more characters holding letters and digits that is
neither a path nor a 40-digit commit id.
"""

import re
import shlex
import unicodedata
from collections.abc import Sequence
from pathlib import Path

from relay_controller.scripted import WorkerCrashError
from relay_domain.credentials import QUERY, TOKEN, USERINFO
from relay_domain.loading import load_json
from relay_domain.progress import MAX_CALLS, MAX_TEXT_BYTES, CallKind, ToolCall
from relay_worker.agent_files import read_untrusted
from relay_worker.sandbox import PROGRESS_FILE, RAW_ARGUMENT

# Six calls of 1,000 characters each, escaped.
MAX_PROGRESS_BYTES = 64 << 10
REDACTED = "[redacted]"
_SECRET = r"(?:key|token|secret|pass|pwd|cred|cookie|auth)"
_QUOTED = r""""[^"]*"?|'[^']*'?"""
_VALUE = rf"""(?:\$\([^)]*\)?|{_QUOTED}|[^\s;&|'"]+)+"""
_HEADER = re.compile(rf"""(?i)(?<![\w-])([\w-]*{_SECRET}[\w-]*\s*:(?!:)\s*)[^\s'"][^'"]*""")
_FIELD = re.compile(rf"""(?i)(["'][\w-]*{_SECRET}[\w-]*["']\s*:\s*)(?:{_QUOTED}|[^\s,}}]+)""")
_LONG_FLAG = re.compile(rf"(?i)(?<![\w-])(--?[\w-]*{_SECRET}[\w-]*(?:\s*=\s*|\s+)){_VALUE}")
# The value is attached, or is the next word when that is not a flag of its own.
_SHORT_FLAG = re.compile(rf"(?<![\w-])(-[paP](?:=|\s+(?!-))?){_VALUE}")
_EXTRA_HEADER = re.compile(rf"(?i)(extraheader(?:=|\s+)){_VALUE}")
# An agent runs these all day, and their -p, -a and -P are switches or name files, not passwords.
_NO_PASSWORD = frozenset(
    [
        "mkdir",
        "ls",
        "cp",
        "mv",
        "rm",
        "ps",
        "tar",
        "rsync",
        "grep",
        "rg",
        "du",
        "df",
        "touch",
        "install",
        "ln",
        "cat",
        "head",
        "tail",
        "wc",
        "find",
        "tree",
        "stat",
        "chmod",
        "chown",
        "pytest",
        "python",
        "python3",
        "node",
        "npm",
        "pnpm",
        "yarn",
        "uv",
        "pip",
        "cargo",
        "go",
        "make",
        "git",
    ]
)
# The words after which one of those programs hands the rest of the line to another.
_HANDS_ON = {
    "uv": ("run",),
    "npm": ("exec",),
    "pnpm": ("exec", "dlx"),
    "yarn": ("exec", "dlx"),
    "go": ("run",),
    "python": ("-m",),
    "python3": ("-m",),
    "find": ("-exec", "-execdir"),
}
_ASSIGNMENT = re.compile(rf"\b([A-Z_][A-Z0-9_]*|(?i:\w*{_SECRET}\w*))=(?!=){_VALUE}")
_USER = re.compile(
    r"""(?<!\S)((?:-u|--user)(?:\s+|=)?)"""
    r"""(?:"[^":]*:[^"]*"?|'[^':]*:[^']*'?|[^\s'":]+:[^\s'"]+)"""
)
# A password may hold an at sign or a slash, so the last at sign ends it.
_URL_PASSWORD = re.compile(r"""(?<=://)[^\s'"/:@]*:[^\s'"]*@""")
_URL_USER = re.compile(r"""(?<=://)[^\s'"/]*@""")
_PREFIXED = re.compile(r"\b(?:glpat-|xox[abposr]-|npm_)[\w-]{8,}")
_LONG = re.compile(r"""[^\s'"=,;:&|()<>{}\[\]]{20,}""")
_EXTENSION = re.compile(r"\.[a-z][a-z0-9]{0,5}$")
_JOINED_WORDS = re.compile(r"[a-z0-9]{1,19}(?:[_.@-][a-z0-9]{1,19})+")
_COMMIT = re.compile(r"[0-9a-f]{40}")

_OPERATOR = set("();<>|&")
_ECHOES = ("echo", "printf")
_WORDS = {
    "Read": (CallKind.READ, "read"),
    "Write": (CallKind.EDIT, "wrote"),
    "Edit": (CallKind.EDIT, "edited"),
    "Glob": (CallKind.SEARCH, "searched for"),
    "Grep": (CallKind.SEARCH, "searched for"),
    "Bash": (CallKind.RUN, "ran"),
}
# The agent's answer, not something it did to the tree.
_ANSWER_TOOL = "StructuredOutput"


def _reader(line: str, at: int) -> str:
    """The program that reads the flag at `at`, or "" when that cannot be told."""
    before = line[:at]
    if "\\" in before:
        return ""
    bare = re.sub(_QUOTED, lambda found: "q" * len(found[0]), before)
    names = [_program(w) for w in re.split(r"[;&|()]", bare)[-1].split() if "=" not in w]
    if names[:1] in (["sudo"], ["time"], ["nohup"], ["env"]):
        names = names[1:]
    while names and (marks := _HANDS_ON.get(names[0])):
        handed = next((i for i, word in enumerate(names) if word in marks), None)
        if handed is None:
            break
        names = names[handed + 1 :]
    # What follows `--` belongs to whatever the program starts.
    return names[0] if names and "--" not in names else ""


def _short_flag(found: re.Match[str]) -> str:
    kept = _reader(found.string, found.start()) in _NO_PASSWORD
    return found[0] if kept else f"{found[1]}{REDACTED}"


def redact(text: str, hidden: Sequence[str] = ()) -> str:
    """`text` on one line with every credential, assigned value and `hidden` string removed."""
    text = "".join(" " if unicodedata.category(c).startswith("C") else c for c in text)
    for secret in hidden:
        if secret:
            text = text.replace(secret, REDACTED)
    text = _URL_USER.sub("", _URL_PASSWORD.sub("", text))
    for pattern in (_FIELD, _HEADER, _EXTRA_HEADER, _USER, _LONG_FLAG):
        text = pattern.sub(rf"\1{REDACTED}", text)
    text = _SHORT_FLAG.sub(_short_flag, text)
    text = _ASSIGNMENT.sub(rf"\1={REDACTED}", text)
    text = _PREFIXED.sub(REDACTED, text)
    text = QUERY.sub(rf"\1{REDACTED}", TOKEN.sub(REDACTED, USERINFO.sub("", text)))
    return " ".join(text.split())


def redact_typed(text: str, hidden: Sequence[str] = ()) -> str:
    """`redact`, and every long run of letters and digits that could be a secret of its own."""
    return _LONG.sub(
        lambda found: REDACTED if _opaque(found[0]) else found[0], redact(text, hidden)
    )


def _random(part: str) -> bool:
    """Whether one part of a path reads as a generated string and not as a name."""
    if _EXTENSION.search(part) or not any(c.isdigit() for c in part):
        return False
    if any(c.isupper() for c in part):
        return True
    long = len(part) >= 20 and any(c.isalpha() for c in part)
    return long and not _JOINED_WORDS.fullmatch(part)


def _opaque(word: str) -> bool:
    if not (any(c.isdigit() for c in word) and any(c.isalpha() for c in word)):
        return False
    if all(_COMMIT.fullmatch(part) for part in word.split("..") if part):
        return False
    path = "/" in word or _EXTENSION.search(word) is not None
    return not path or any(_random(part) for part in word.split("/"))


def _tokens(command: str) -> list[str] | None:
    """The words and operators of one line, or None when a quote or an escape is left open."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return None


def _operator(token: str) -> bool:
    return bool(token) and set(token) <= _OPERATOR


def _program(token: str) -> str:
    return token.rsplit("/", 1)[-1]


def _written(tokens: Sequence[str]) -> str | None:
    """The first file a redirect or a `tee` names."""
    for at, token in enumerate(tokens):
        after = tokens[at + 1 :]
        if _operator(token) and ">" in token:
            target = after[0] if after else ""
            if not (target.isdigit() or target == "/dev/null" or _operator(target)):
                return target
        if _program(token) == "tee":
            named = next((word for word in after if not word.startswith("-")), "")
            if named and not _operator(named):
                return named
    return None


def _puts_text(command: str, depth: int = 0) -> tuple[str, str] | None:
    """What to say, as a verb and its object, of a command that puts literal text somewhere a
    reader of the line could see it: a heredoc, an echo or a printf into a file, or a line that
    ends inside a quote."""
    tokens = _tokens(command)
    if tokens is None:
        words = [word for word in command.split() if "=" not in word]
        echo = next((p for word in words if (p := _program(word)) in _ECHOES), None)
        return "ran", echo or (_program(words[0]).strip("\"'") if words else "")
    programs = [_program(token) for token in tokens]
    first = next((p for p, t in zip(programs, tokens, strict=True) if "=" not in t), "")
    heredoc = any(_operator(token) and "<<" in token for token in tokens)
    echoes = any(program in _ECHOES for program in programs)
    target = _written(tokens)
    if target is not None and (heredoc or echoes or "cat" in programs):
        return "wrote", target
    if heredoc:
        return "ran", first
    # `sh -c '...'` carries a command of its own.
    if depth < 2 and any(" " in t and _puts_text(t, depth + 1) for t in tokens):
        return "ran", first
    return None


def clip(text: str, keep_end: bool = False) -> str:
    """`text` cut to `MAX_TEXT_BYTES`, keeping its start, or its end for a path."""
    data = text.encode(errors="replace")
    if len(data) <= MAX_TEXT_BYTES:
        return data.decode()
    mark = "…"
    room = MAX_TEXT_BYTES - len(mark.encode())
    if keep_end:
        return mark + data[-room:].decode(errors="ignore")
    return data[:room].decode(errors="ignore") + mark


def _described(entry: object, hidden: Sequence[str]) -> ToolCall | None:
    if not isinstance(entry, dict):
        return None
    tool, argument = entry.get("tool"), entry.get("argument")
    if not isinstance(tool, str) or not isinstance(argument, str) or tool == _ANSWER_TOOL:
        return None
    # The sandbox writes the file, and the patterns take quadratic time in the length.
    tool, argument = tool[:40], argument[:RAW_ARGUMENT]
    if len(argument) == RAW_ARGUMENT:
        argument = " ".join(argument.split()[:-1])
    kind, verb = _WORDS.get(tool, (CallKind.OTHER, "used"))
    if tool not in _WORDS:
        said = redact(tool, hidden)
    elif kind in (CallKind.READ, CallKind.EDIT):
        said = redact(argument, hidden)
    elif tool == "Bash" and (put := _puts_text(argument)) is not None:
        verb, said = put[0], redact_typed(put[1], hidden)
        kind = CallKind.EDIT if verb == "wrote" else kind
    else:
        said = redact_typed(argument, hidden)
    return ToolCall(kind=kind, text=clip(f"{verb} {said}".strip()))


def recent_calls(out: Path, hidden: Sequence[str] = ()) -> tuple[ToolCall, ...] | None:
    """The calls `out/progress.json` names, newest first, or None when it holds nothing that
    can be read. The sandbox writes the file, so nothing in it is trusted."""
    try:
        data = load_json(read_untrusted(out / PROGRESS_FILE, MAX_PROGRESS_BYTES).decode("utf-8"))
    except (WorkerCrashError, OSError, ValueError, RecursionError):
        return None
    calls = data.get("calls") if isinstance(data, dict) else None
    if not isinstance(calls, list):
        return None
    found = [_described(entry, hidden) for entry in calls[-MAX_CALLS:]]
    return tuple(call for call in reversed(found) if call is not None)
