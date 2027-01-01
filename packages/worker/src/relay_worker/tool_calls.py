"""The agent's last tool calls as short lines that are safe to store and show."""

import re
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
_SECRET = r"(?:key|token|secret|passw(?:or)?d|credential|cookie|auth)"
_QUOTED = r""""[^"]*"?|'[^']*'?"""
_VALUE = rf"""(?:\$\([^)]*\)?|{_QUOTED}|[^\s;&|'"]+)+"""
# The text an echo or a here-string puts in a file is file content.
_WRITTEN = re.compile(r"\b(echo|printf)\b[^;|&>]*?(?=\s*(?:>|\|\s*tee\b))")
_HERE_STRING = re.compile(rf"(<<<\s*){_VALUE}")
_HEADER = re.compile(rf"""(?i)(?<![\w-])([\w-]*{_SECRET}[\w-]*\s*:(?!:)\s*)[^\s'"][^'"]*""")
_FIELD = re.compile(rf"""(?i)(["'][\w-]*{_SECRET}[\w-]*["']\s*:\s*)(?:{_QUOTED}|[^\s,}}]+)""")
_FLAG = re.compile(rf"(?i)(?<![\w-])(--?[\w-]*{_SECRET}[\w-]*(?:\s+|=)){_VALUE}")
_ASSIGNMENT = re.compile(rf"\b([A-Z_][A-Z0-9_]*|(?i:\w*{_SECRET}\w*))=(?!=){_VALUE}")
_USER = re.compile(
    r"""(?<!\S)((?:-u|--user)(?:\s+|=)?)"""
    r"""(?:"[^":]*:[^"]*"?|'[^':]*:[^']*'?|[^\s'":]+:[^\s'"]+)"""
)
_ATTACHED_PASSWORD = re.compile(rf"\b((?:mysql\w*|sshpass)\b[^;&|]*?\s-p\s*){_VALUE}")
_URL_PASSWORD = re.compile(r"""(?<=://)[^\s'"/:@]*:[^\s'"]*@""")
_PREFIXED = re.compile(r"\b(?:glpat-|xox[abposr]-|npm_)[\w-]{8,}")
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


def redact(text: str, hidden: Sequence[str] = ()) -> str:
    """`text` on one line with every credential, assigned value and `hidden` string removed."""
    text = "".join(" " if unicodedata.category(c).startswith("C") else c for c in text)
    for secret in hidden:
        if secret:
            text = text.replace(secret, REDACTED)
    text = _WRITTEN.sub(r"\1 …", text)
    for pattern in (_HERE_STRING, _FIELD, _HEADER, _FLAG, _USER, _ATTACHED_PASSWORD):
        text = pattern.sub(rf"\1{REDACTED}", text)
    text = _ASSIGNMENT.sub(rf"\1={REDACTED}", text)
    text = _PREFIXED.sub(REDACTED, _URL_PASSWORD.sub(f"{REDACTED}@", text))
    text = QUERY.sub(rf"\1{REDACTED}", TOKEN.sub(REDACTED, USERINFO.sub("", text)))
    return " ".join(text.split())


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
    said = argument if tool in _WORDS else tool
    return ToolCall(kind=kind, text=clip(f"{verb} {redact(said, hidden)}".strip()))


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
