"""What the text of a Lean file says about the theorems it leaves to `sorry`.

The container's driver asks Lean which public theorems of the trusted file use `sorry`; this
reads the text for the same answer so that prepare can refuse a handoff the driver would refuse.
A theorem counts when any `sorry` stands in its text, comments and strings left out, which is
how the driver counts it too. A private theorem, and a name with a part that starts with an
underscore, are not public and do not count. What the text cannot show, such as `sorry` made by a
macro, is left to the driver, which stops before any candidate code runs.
"""

import re

COMMANDS = (
    "theorem|lemma|def|abbrev|instance|example|structure|inductive|class|axiom|opaque|namespace|"
    "section|end|open|variable|universe|mutual|macro|macro_rules|syntax|notation|infix|infixl|"
    "infixr|prefix|postfix|attribute|set_option|elab|declare_syntax_cat|initialize|export|"
    "private|protected|noncomputable|partial|unsafe|nonrec"
)
BOUNDARY = re.compile(rf"(?m)^(?=[ \t]*(?:@\[|#\w+|(?:{COMMANDS})\b))")
HEADER = re.compile(
    r"\A[ \t]*(?:@\[[^\]]*\][ \t\n]*)*(?:(?:protected|nonrec|noncomputable)[ \t]+)*"
    r"(?:theorem|lemma)[ \t]+([^\s(\[{:]+)"
)
SORRY = re.compile(r"\bsorry\b")
WORD = re.compile(r"[A-Za-z0-9_'!?]")
CHAR = re.compile(r"'(?:\\(?:x[0-9a-fA-F]{2}|u\{?[0-9a-fA-F]+\}?|.)|[^\\'])'")
RAW = re.compile(r'r(#*)"')


def _blank(text: str) -> str:
    return "".join("\n" if char == "\n" else " " for char in text)


def _skip_string(source: str, index: int) -> int:
    """The index just past the string literal whose opening quote is at `index`."""
    index += 1
    while index < len(source):
        if source[index] == "\\":
            index += 2
        elif source[index] == '"':
            return index + 1
        else:
            index += 1
    return len(source)


def strip_comments(source: str) -> str:
    """`source` with every comment, string literal and character literal blanked, newlines kept."""
    kept: list[str] = []
    depth = 0
    index = 0
    while index < len(source):
        pair = source[index : index + 2]
        before = source[index - 1] if index else " "
        if depth:
            end = index + 2 if pair in ("/-", "-/") else index + 1
            depth += {"/-": 1, "-/": -1}.get(pair, 0)
            kept.append(_blank(source[index:end]))
            index = end
        elif pair == "/-":
            depth = 1
            kept.append("  ")
            index += 2
        elif pair == "--":
            end = source.find("\n", index)
            end = len(source) if end < 0 else end
            kept.append(_blank(source[index:end]))
            index = end
        elif source[index] == '"':
            end = _skip_string(source, index)
            kept.append(_blank(source[index:end]))
            index = end
        elif (raw := RAW.match(source, index)) and not WORD.match(before):
            closing = '"' + raw.group(1)
            end = source.find(closing, raw.end())
            end = len(source) if end < 0 else end + len(closing)
            kept.append(_blank(source[index:end]))
            index = end
        elif (
            source[index] == "'" and not WORD.match(before) and (char := CHAR.match(source, index))
        ):
            kept.append(_blank(char.group(0)))
            index = char.end()
        else:
            kept.append(source[index])
            index += 1
    return "".join(kept)


def _internal(name: str) -> bool:
    return any(part.startswith("_") for part in name.split("."))


SCOPE = re.compile(
    r"\A[ \t]*(?:(?:public|private|noncomputable|protected|meta)[ \t]+)*"
    r"(namespace|section|end|mutual)\b[ \t]*(\S*)"
)


def _headers(source: str) -> list[tuple[str, str]]:
    """Each public theorem of `source` that uses `sorry`, as the name its header writes and the
    full name it has, which adds the namespaces it stands in."""
    found: list[tuple[str, str]] = []
    scopes: list[list[str]] = []
    for chunk in BOUNDARY.split(strip_comments(source)):
        scope = SCOPE.match(chunk)
        if scope is not None:
            kind, name = scope.groups()
            if kind == "end":
                if scopes:
                    scopes.pop()
            else:
                scopes.append(name.split(".") if kind == "namespace" and name else [])
            continue
        header = HEADER.match(chunk)
        if header and SORRY.search(chunk) and not _internal(header.group(1)):
            written = header.group(1)
            enclosing = [part for names in scopes for part in names]
            found.append((written, ".".join([*enclosing, written])))
    return found


def sorry_theorems(source: str) -> list[str]:
    """The names of the public theorems of `source` that use `sorry`, as their headers write
    them."""
    return [written for written, _ in _headers(source)]


def qualified_sorry_theorems(source: str) -> list[str]:
    """The full names, namespaces included, of the public theorems of `source` that use `sorry`."""
    return [full for _, full in _headers(source)]


def theorem_matches(theorem: str, names: list[str]) -> list[str]:
    """The full names among `names` that `theorem` names, by the driver's rule: its parts are the
    last parts of the name."""
    wanted = theorem.split(".")
    return [name for name in names if name.split(".")[-len(wanted) :] == wanted]
