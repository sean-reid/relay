"""Text rules of relay-doc: which words of a Markdown document are prose, and where the sentences
of a quoted source end."""

import re
from array import array
from bisect import bisect_left, bisect_right
from collections import Counter
from pathlib import Path

MIN_REPEATS = 3
MAX_UNIT = 25
SHARED_WORDS = 6
LINE_SUFFIXES = frozenset(
    [
        ".py",
        ".pyi",
        ".rs",
        ".go",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".jsx",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".hpp",
        ".cs",
        ".java",
        ".kt",
        ".swift",
        ".rb",
        ".php",
        ".lua",
        ".pl",
        ".sh",
        ".bash",
        ".zsh",
        ".fish",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".lean",
        ".tf",
        ".sql",
        ".css",
        ".scss",
        ".proto",
        ".gradle",
        ".mk",
        ".cmake",
        ".ex",
        ".exs",
        ".erl",
        ".hs",
        ".ml",
        ".scala",
        ".clj",
        ".dart",
        ".r",
        ".jl",
    ]
)
ABBREVIATIONS = frozenset(
    [
        "mr",
        "mrs",
        "ms",
        "dr",
        "prof",
        "sr",
        "jr",
        "st",
        "vs",
        "cf",
        "fig",
        "figs",
        "eq",
        "eqs",
        "sec",
        "vol",
        "inc",
        "ltd",
        "co",
        "approx",
        "al",
        "ca",
    ]
)
OPENERS = "\"'([`" + chr(0x201C) + chr(0x2018)
FULL_STOPS = chr(0x3002) + chr(0xFF01) + chr(0xFF1F)
CLOSERS = "\"')]" + chr(0x201D) + chr(0x2019)

PLAIN = r"(?:[^\s()<>]|\([^\s()<>]{0,200}\)){0,2000}"
DESTINATION = re.compile(
    r"\]\([ \t\n]{0,10}(<[^<>\n]{0,2000}>|"
    + PLAIN
    + r")(?:[ \t\n]+[\"'][^\"']{0,500}[\"'])?[ \t\n]{0,10}\)"
)
IMAGE = re.compile(r"!\[[^\]\[]{0,500}" + DESTINATION.pattern)
REFERENCE_LABEL = re.compile(r"(?<=\])\[[^\]\[]{0,200}\]")
URL = re.compile(r"<(?:https?|mailto):[^<>\s]*>|\b(?:https?://|www\.)[^\s<>]+")
HTML_TAG = re.compile(r"</?[A-Za-z][^<>]{0,500}>")
ATX = re.compile(r"^ {0,3}#{1,6}(?=[ \t]|$)")
LIST_MARKER = re.compile(r"^[ \t]*(?:[-*+]|\d{1,9}[.)])(?:[ \t]+|$)")
QUOTE_PREFIX = re.compile(r"^(?:[ \t]{0,3}>[ \t]?)+")
TASK_BOX = re.compile(r"^\[[ xX]\][ \t]+")
FOOTNOTE = re.compile(r"^ {0,3}\[\^[^\]]{1,200}\]:[ \t]*")
DEFINITION = re.compile(
    r"^ {0,3}\[[^\]]{1,200}\]:[ \t]*(?:<[^<>]*>|(?=\S*[/.#:?])\S+)"
    r"(?:[ \t]+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?[ \t]*$"
)
TABLE_DELIMITER = re.compile(r"^ {0,3}\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$")
BREAK = re.compile(
    "(?<![.!?])[.!?]++[" + re.escape(CLOSERS) + "]*+\\s++(?=\\S)"
    "|(?<![" + FULL_STOPS + "])[" + FULL_STOPS + "]++[" + re.escape(CLOSERS) + "]*+\\s*+(?=\\S)"
)

NOT_COUNTED = {
    "blanked": "words in code blocks, comments, raw HTML and front matter",
    "tables": "table words",
    "headings": "heading words",
    "indented code": "indented code words",
    "link addresses": "link address words",
    "images": "image words",
    "HTML tags": "HTML tag words",
    "repeats": (
        f"repeated words ({MIN_REPEATS} or more repeats in a row of the same 1 to {MAX_UNIT} "
        "words count once)"
    ),
}


def tokens(text: str) -> list[str]:
    return [token for token in text.split() if any(c.isalnum() for c in token)]


def explain(skipped: Counter[str]) -> str:
    """What `prose_words` left out, in the order of NOT_COUNTED, or '' when it left nothing."""
    parts = [f"{skipped[name]} {text}" for name, text in NOT_COUNTED.items() if skipped[name]]
    return "; not counted as prose: " + ", ".join(parts) if parts else ""


def cell_of(line: str) -> tuple[str, bool]:
    """`line` without its block quote prefix, list marker and indent, and whether it had a
    list marker."""
    text = QUOTE_PREFIX.sub("", line.expandtabs(4))
    marker = LIST_MARKER.match(text)
    return text[marker.end() :].lstrip() if marker else text.lstrip(), bool(marker)


def table_rows(lines: list[str]) -> set[int]:
    """The indexes of the lines that form a table: a header row with a pipe, a delimiter row,
    and the lines after it up to a blank line or the start of another block. A table inside a
    block quote or a list item is found by reading each line without its prefix."""
    cells = [cell_of(line) for line in lines]
    rows: set[int] = set()
    for at in range(1, len(lines)):
        (cell, marked), (head, _) = cells[at], cells[at - 1]
        if marked or "|" not in cell or not TABLE_DELIMITER.match(cell) or at - 1 in rows:
            continue
        if "|" not in head or not head.strip():
            continue
        rows.update((at - 1, at))
        for after in range(at + 1, len(lines)):
            row, starts_item = cells[after]
            if starts_item or not row.strip() or ATX.match(row) or row[:1] == ">":
                break
            rows.add(after)
    return rows


def collapse(keys: list[str]) -> int:
    """How many words remain once each run of MIN_REPEATS or more repeats of the same 1 to
    MAX_UNIT words counts once."""
    total = len(keys)
    at = kept = 0
    while at < total:
        best = (0, 0)
        for size in range(1, min(MAX_UNIT, (total - at) // MIN_REPEATS) + 1):
            if keys[at] != keys[at + size] or keys[at] != keys[at + 2 * size]:
                continue
            unit = keys[at : at + size]
            reps = 1
            while keys[at + reps * size : at + (reps + 1) * size] == unit:
                reps += 1
            if reps >= MIN_REPEATS and size * reps > best[0] * best[1]:
                best = (size, reps)
        size, reps = best
        at, kept = (at + size * reps, kept + size) if reps else (at + 1, kept + 1)
    return kept


def prose_words(raw: list[str], masked: list[str]) -> tuple[int, Counter[str]]:
    """The prose word count of `masked`, a document read through mask_document, and how many
    words of it and of the blanked text of `raw` were left out, by reason. A word is a
    whitespace-separated token with a letter or digit in it. List items, block quotes, footnote
    text and the text of links count; table rows, headings, indented code, link destinations,
    reference definitions, bare URLs, images and HTML tags do not."""
    skipped: Counter[str] = Counter()
    for before, after in zip(raw, masked, strict=True):
        skipped["blanked"] += max(0, len(tokens(before)) - len(tokens(after)))
    lines = [line.rstrip("\r") for line in masked]
    tables = table_rows(lines)
    prose: list[str] = []
    item = 0
    in_code = False
    after_blank = True
    for at, line in enumerate(lines):
        if not line.strip():
            after_blank = True
            continue
        text = line.expandtabs(4)
        indent = len(text) - len(text.lstrip(" "))
        blank_before, after_blank = after_blank, False
        if at in tables:
            skipped["tables"] += len(tokens(line))
            in_code = False
        elif indent >= item + 4 and (in_code or blank_before):
            skipped["indented code"] += len(tokens(line))
            in_code = True
        else:
            in_code = False
            body = QUOTE_PREFIX.sub("", text)
            marker = LIST_MARKER.match(body)
            if marker:
                width = len(marker.group().strip())
                lead = len(text) - len(body) + len(body) - len(body.lstrip(" "))
                item = lead + min(
                    len(marker.group()) - (len(body) - len(body.lstrip(" "))), width + 1
                )
            elif FOOTNOTE.match(body):
                item = indent + 4
            elif item and blank_before and indent < item:
                item = 0
            text = body
            if ATX.match(text):
                skipped["headings"] += len(tokens(text))
            elif DEFINITION.match(text) and not FOOTNOTE.match(text):
                skipped["link addresses"] += len(tokens(text))
            else:
                text = FOOTNOTE.sub("", text)
                for _ in range(3):
                    text = LIST_MARKER.sub("", text, count=1)
                prose.append(TASK_BOX.sub("", text))
    joined = "\n".join(prose)

    def remove(pattern: re.Pattern[str], text: str, reason: str, keep: str) -> str:
        def swap(found: re.Match[str]) -> str:
            skipped[reason] += len(tokens(found.group(0)))
            return keep

        return pattern.sub(swap, text)

    joined = remove(IMAGE, joined, "images", " ")
    joined = remove(DESTINATION, joined, "link addresses", "]")
    joined = remove(REFERENCE_LABEL, joined, "link addresses", "")
    joined = remove(URL, joined, "link addresses", " ")
    joined = remove(HTML_TAG, joined, "HTML tags", " ")
    found = tokens(joined)
    kept = collapse([re.sub(r"^[\W_]+|[\W_]+$", "", token).lower() for token in found])
    skipped["repeats"] += len(found) - kept
    return kept, skipped


def visible_words(lines: list[str]) -> int:
    """Every word of `lines` a renderer shows, tables, headings, code and repeats included:
    whitespace-separated tokens with a letter or digit, less the destination and title of an inline link."""
    return len(tokens(DESTINATION.sub("]", "\n".join(lines))))


def is_code(path: Path) -> bool:
    return path.suffix.lower() in LINE_SUFFIXES


def abbreviated(text: str, dot: int, after: str) -> bool:
    """Whether the period at `dot`, followed by `after`, ends an abbreviation or an initial
    rather than a sentence."""
    word = text[text.rfind(" ", 0, dot) + 1 : dot].lstrip(OPENERS)
    if word.lower() in ABBREVIATIONS or re.fullmatch(r"(?:[A-Za-z]\.)+[A-Za-z]", word):
        return True
    if word.lower() == "no" and after.isdigit():
        return True
    return len(word) == 1 and word.isupper() and word != "I"


def sentence_starts(text: str) -> list[int]:
    """Where each sentence of the folded `text` starts. A sentence ends at a period, question
    mark or exclamation mark, and any closing quote or bracket, followed by a space and then a
    capital letter, a digit or an opening quote or bracket; an ideographic full stop, question
    mark or exclamation mark ends one wherever it stands. A period ending an abbreviation
    (Dr., e.g., vs., No. before a digit), a dotted abbreviation (U.S.) or a capital initial
    does not end one."""
    starts = []
    for found in BREAK.finditer(text):
        after = text[found.end()]
        if found.group(0)[0] not in FULL_STOPS:
            if not (after.isupper() or after.isdigit() or after in OPENERS):
                continue
            if found.group(0).rstrip() == "." and abbreviated(text, found.start(), after):
                continue
        starts.append(found.end())
    return starts


class Source:
    """A quoted file read as paragraphs: whitespace folded, paragraphs joined by a newline in one
    string so a quote is found with a single search and can never cross a paragraph break."""

    def __init__(self, text: str, line_mode: bool, name: str) -> None:
        self.line_mode = line_mode
        self.name = name
        self.starts = array("l")
        self.forced = array("l")
        parts: list[str] = []
        size = 0
        lines: list[str] = []
        for line in [*text.split("\n"), ""]:
            if line.strip():
                lines.append(line)
                continue
            if not lines:
                continue
            size += 1 if parts else 0
            self.starts.append(size)
            folded, offset, heading = [], 0, False
            for number, row in enumerate(lines):
                piece = " ".join(row.split())
                if number:
                    offset += 1
                    block = ATX.match(row) or LIST_MARKER.match(row) or piece.startswith("|")
                    if line_mode or heading or block:
                        self.forced.append(size + offset)
                folded.append(piece)
                offset += len(piece)
                heading = not line_mode and bool(ATX.match(row))
            parts.append(" ".join(folded))
            size += offset
            lines = []
        self.text = "\n".join(parts)
        self.sentences: dict[int, tuple[str, list[int]]] = {}
        self.flat = ""

    def crosses(self, quote: str) -> bool:
        """Whether `quote` is in the source only when paragraph breaks fold to a space."""
        self.flat = self.flat or self.text.replace("\n", " ")
        return quote in self.flat

    def paragraph(self, index: int) -> tuple[str, list[int]]:
        """The text of paragraph `index` and where each of its sentences starts."""
        if index not in self.sentences:
            begin = self.starts[index]
            end = self.starts[index + 1] - 1 if index + 1 < len(self.starts) else len(self.text)
            text = self.text[begin:end]
            found = {0}
            low, high = bisect_left(self.forced, begin), bisect_left(self.forced, end)
            found.update(at - begin for at in self.forced[low:high])
            if not self.line_mode:
                found.update(sentence_starts(text))
            self.sentences[index] = (text, sorted(found))
        return self.sentences[index]


def locate(source: Source, quote: str) -> frozenset[str] | None:
    """The sentences the first occurrence of `quote` touches within one paragraph, or None when
    no paragraph holds it. A sentence of SHARED_WORDS words or more is named by its folded text,
    so a copy in another file is the same sentence; a shorter one by its file and place."""
    at = source.text.find(quote)
    if at < 0:
        return None
    index = bisect_right(source.starts, at) - 1
    text, starts = source.paragraph(index)
    at -= source.starts[index]
    first = bisect_right(starts, at) - 1
    last = bisect_right(starts, at + len(quote) - 1) - 1
    ends = [*starts[1:], len(text)]
    return frozenset(
        sentence if len(sentence.split()) >= SHARED_WORDS else f"{source.name}#{index}#{n}"
        for n in range(first, last + 1)
        for sentence in [text[starts[n] : ends[n]].strip()]
    )
