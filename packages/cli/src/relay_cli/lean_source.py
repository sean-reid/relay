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


def sorry_theorems(source: str) -> list[str]:
    """The names of the public theorems of `source` that use `sorry`."""
    found = []
    for chunk in BOUNDARY.split(strip_comments(source)):
        header = HEADER.match(chunk)
        if header and SORRY.search(chunk) and not _internal(header.group(1)):
            found.append(header.group(1))
    return found


def theorem_among(theorem: str, names: list[str]) -> bool:
    """Whether `theorem` names one of the theorems `names` lists. The driver matches it against
    full names, as whole or by its last parts. The text shows only what the source writes, a name
    relative to its namespace, so either name may be the longer one."""
    wanted = theorem.split(".")
    for name in names:
        have = name.split(".")
        if have[-len(wanted) :] == wanted or wanted[-len(have) :] == have:
            return True
    return False
