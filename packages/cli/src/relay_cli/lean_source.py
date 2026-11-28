"""What the text of a Lean file says about the theorems it leaves to `sorry`."""

import re

HEADER = re.compile(
    r"\A(?:@\[[^\]]*\][ \t\n]*)*(?:(?:protected|nonrec|noncomputable)[ \t]+)*"
    r"(?:theorem|lemma)[ \t]+([^\s(\[{:]+)"
)
BODY = re.compile(r"\s*(?:by\s+)?sorry\s*\Z")
OPEN, CLOSE = "([{⟨", ")]}⟩"


def strip_comments(source: str) -> str:
    """`source` with every comment and string literal blanked, newlines kept."""
    kept: list[str] = []
    depth = 0
    in_string = False
    index = 0
    while index < len(source):
        pair = source[index : index + 2]
        char = source[index]
        if depth:
            if pair == "/-":
                depth += 1
                index += 2
            elif pair == "-/":
                depth -= 1
                index += 2
            else:
                kept.append("\n" if char == "\n" else " ")
                index += 1
        elif in_string:
            if char == "\\":
                index += 2
                kept.append("  ")
                continue
            in_string = char != '"'
            kept.append("\n" if char == "\n" else " ")
            index += 1
        elif pair == "/-":
            depth = 1
            index += 2
        elif pair == "--":
            end = source.find("\n", index)
            index = len(source) if end < 0 else end
        elif char == '"':
            in_string = True
            kept.append(" ")
            index += 1
        else:
            kept.append(char)
            index += 1
    return "".join(kept)


def _body(chunk: str) -> str | None:
    """The text after the first `:=` that is outside every bracket, if there is one."""
    depth = 0
    for index, char in enumerate(chunk):
        if char in OPEN:
            depth += 1
        elif char in CLOSE:
            depth -= 1
        elif chunk[index : index + 2] == ":=" and depth == 0:
            return chunk[index + 2 :]
    return None


def sorry_theorems(source: str) -> list[str]:
    """The names of the public theorems of `source` whose whole proof is `sorry`."""
    found = []
    for chunk in re.split(r"(?m)^(?=\S)", strip_comments(source)):
        header = HEADER.match(chunk)
        body = _body(chunk) if header else None
        if header and body is not None and BODY.match(body):
            found.append(header.group(1))
    return found
