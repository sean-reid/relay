"""The agent's last tool calls as short lines that are safe to store and show.

Of a command, only program names, a launched program, a listed program's subcommand and up to
three relative paths are shown. Of a file tool, the path. Everything else is dropped.
"""

import re
import unicodedata
from collections.abc import Sequence
from pathlib import Path

from relay_controller.scripted import WorkerCrashError
from relay_domain.credentials import TOKEN
from relay_domain.loading import load_json
from relay_domain.progress import MAX_CALLS, MAX_TEXT_BYTES, CallKind, ToolCall
from relay_worker.agent_files import read_untrusted
from relay_worker.sandbox import PROGRESS_FILE, RAW_ARGUMENT
from relay_worker.shell_line import Segment, Word, segments

# Six calls of 1,000 characters each, escaped.
MAX_PROGRESS_BYTES = 64 << 10
REDACTED = "[redacted]"
MORE = "…"
MAX_SEGMENTS = 3
MAX_PATHS_SHOWN = 3
_PREFIXED = re.compile(r"\b(?:glpat-|xox[abposr]-|npm_)[\w-]{8,}")
_ASSIGNED = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
_PROGRAM = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,39}")
_SUBCOMMAND = re.compile(r"[a-z][a-z-]{0,15}")
_PATH = re.compile(r"[A-Za-z0-9_./-]{1,80}")
_EXTENSION = re.compile(r"\.[A-Za-z]{1,5}$")
# The programs that run another one, and the flags of theirs that take no value.
_WRAPPERS = {
    "sudo": ("-S", "-E", "-H", "-n", "-i", "-k"),
    "env": ("-i",),
    "time": ("-p",),
    "nohup": (),
    "exec": (),
}
_LAUNCHERS = (
    ("uv", "run"),
    ("uvx",),
    ("npx",),
    ("npm", "exec"),
    ("pnpm", "exec"),
    ("yarn", "exec"),
    ("python", "-m"),
    ("python3", "-m"),
    ("poetry", "run"),
    ("bundle", "exec"),
)
_MULTI = frozenset(
    [
        "git",
        "docker",
        "npm",
        "pnpm",
        "yarn",
        "cargo",
        "go",
        "uv",
        "pip",
        "kubectl",
        "gh",
        "aws",
        "make",
        "tofu",
        "terraform",
        "brew",
        "apt",
        "apt-get",
        "systemctl",
    ]
)
_TEXT_WRITERS = ("echo", "printf", "cat")
_WORDS = {
    "Read": (CallKind.READ, "read"),
    "Write": (CallKind.EDIT, "wrote"),
    "Edit": (CallKind.EDIT, "edited"),
    "Glob": (CallKind.SEARCH, "searched"),
    "Grep": (CallKind.SEARCH, "searched"),
    "Bash": (CallKind.RUN, "ran"),
}
# The agent's answer, not something it did to the tree.
_ANSWER_TOOL = "StructuredOutput"


def _printable(text: str, keep: str = "") -> str:
    """`text` with every control and format character made a space."""
    return "".join(
        " " if c not in keep and unicodedata.category(c).startswith("C") else c for c in text
    )


def redact(text: str, hidden: Sequence[str] = ()) -> str:
    """`text` on one line without the `hidden` strings or anything shaped like a token."""
    text = _printable(text)
    for secret in hidden:
        if secret:
            text = text.replace(secret, REDACTED)
    return " ".join(_PREFIXED.sub(REDACTED, TOKEN.sub(REDACTED, text)).split())


def _path(word: str) -> bool:
    """Whether `word` reads as a relative path inside the work tree."""
    return (
        _PATH.fullmatch(word) is not None
        and not word.startswith(("/", "-"))
        and ".." not in word.split("/")
        and ("/" in word or _EXTENSION.search(word) is not None)
    )


def _typed_path(word: str) -> bool:
    """`_path` for a word of a command, which may be a secret as well: a part holding both a
    capital and a digit needs an extension."""
    return _path(word) and all(
        _EXTENSION.search(part) is not None
        or not (any(c.isupper() for c in part) and any(c.isdigit() for c in part))
        for part in word.split("/")
    )


def _name(word: Word) -> str:
    name = word.text.rsplit("/", 1)[-1]
    return name if word.whole and _PROGRAM.fullmatch(name) else ""


def _program(words: Sequence[Word]) -> tuple[str, int]:
    """The program `words` run and where its arguments start, or "" when that cannot be told."""
    allowed: tuple[str, ...] = ()
    for at, word in enumerate(words):
        if _ASSIGNED.match(word.text) or (word.whole and word.text in allowed):
            continue
        name = _name(word)
        if name not in _WRAPPERS:
            return name, at + 1
        allowed = _WRAPPERS[name]
    return "", len(words)


def _command(segment: Segment) -> str:
    """One command as its program, what it launched or its subcommand, and its paths."""
    program, at = _program(segment.words)
    if not program:
        return MORE
    shown = [program]
    rest = segment.words[at:]
    for launcher in _LAUNCHERS:
        flags = launcher[1:]
        if program != launcher[0] or [w.text for w in rest[: len(flags)] if w.whole] != [*flags]:
            continue
        launched = _name(rest[len(flags)]) if len(rest) > len(flags) else ""
        if launched:
            program = launched
            shown += [*flags, launched]
            rest = rest[len(flags) + 1 :]
        break
    dropped = segment.skipped or bool(segment.redirects)
    if program in _MULTI and rest and rest[0].whole and _SUBCOMMAND.fullmatch(rest[0].text):
        shown.append(rest[0].text)
        rest = rest[1:]
    paths: list[str] = []
    for word in rest:
        # What an echo prints is text, however much it looks like a path.
        text = program in ("echo", "printf")
        if not text and len(paths) < MAX_PATHS_SHOWN and word.whole and _typed_path(word.text):
            paths.append(word.text)
        else:
            dropped = True
    return " ".join([*shown, *paths, *([MORE] if dropped else [])])


def _written(found: Sequence[Segment]) -> str | None:
    """The file a command that puts literal text in one names, as it may be shown."""
    programs = [_program(segment.words)[0] for segment in found]
    heredoc = any(op in ("<<", "<<-") for segment in found for op, _ in segment.redirects)
    if not heredoc and not any(program in _TEXT_WRITERS for program in programs):
        return None
    for segment, program in zip(found, programs, strict=True):
        targets = [
            word
            for op, word in segment.redirects
            if ">" in op and word.text != "/dev/null" and not word.text.isdigit()
        ]
        if program == "tee":
            _, at = _program(segment.words)
            targets += [w for w in segment.words[at:] if not w.text.startswith("-")]
        if targets:
            return targets[0].text if targets[0].whole and _path(targets[0].text) else "a file"
    return None


def _ran(line: str) -> tuple[CallKind, str]:
    found = segments(line)
    if (target := _written(found)) is not None:
        return CallKind.EDIT, f"wrote {target}"
    said = ""
    for at, segment in enumerate(found[:MAX_SEGMENTS]):
        joint = "" if not at else "; " if segment.joined in ("", ";") else f" {segment.joined} "
        said += joint + _command(segment)
    if len(found) > MAX_SEGMENTS and not said.endswith(MORE):
        said += f" {MORE}"
    return CallKind.RUN, f"ran {said or MORE}"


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
    # The sandbox writes the file, so neither has any length it says.
    tool, argument = tool[:40], argument[:RAW_ARGUMENT]
    if len(argument) == RAW_ARGUMENT:
        argument = (argument.rsplit(None, 1)[:-1] or [""])[0]
    kind, verb = _WORDS.get(tool, (CallKind.OTHER, "used"))
    if tool == "Bash":
        kind, said = _ran(_printable(argument, keep="\n\t"))
    elif kind is CallKind.SEARCH:
        said = f"{verb} {argument}" if _path(argument) else verb
    elif tool in _WORDS:
        said = f"{verb} {argument if _path(argument) else 'a file'}"
    else:
        said = f"{verb} {tool if _PROGRAM.fullmatch(tool) else 'a tool'}"
    return ToolCall(kind=kind, text=clip(redact(said, hidden)))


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
