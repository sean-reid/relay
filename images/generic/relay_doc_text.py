"""Text rules of relay-doc: which words of a Markdown document are prose, and where the sentences
of a quoted source end."""

import re
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

MIN_REPEATS = 3
MAX_UNIT = 25
PROSE_SUFFIXES = frozenset([".md", ".markdown", ".txt", ".rst", ".adoc", ".org", ".tex"])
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
    r"^ {0,3}\[[^\]]{1,200}\]:[ \t]*(?:<[^<>]*>|\S+)"
    r"(?:[ \t]+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?[ \t]*$"
)
TABLE_DELIMITER = re.compile(r"^ {0,3}\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$")
BREAK = re.compile("[.!?]+[" + re.escape(CLOSERS) + "]*\\s+(?=\\S)")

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


def table_rows(lines: list[str]) -> set[int]:
    """The indexes of the lines that form a table: a header row with a pipe, a delimiter row,
    and the lines after it up to a blank line or the start of another block."""
    rows: set[int] = set()
    for at in range(1, len(lines)):
        line = lines[at]
        if "|" not in line or not TABLE_DELIMITER.match(line):
            continue
        if "|" not in lines[at - 1] or not lines[at - 1].strip() or at - 1 in rows:
            continue
        rows.update((at - 1, at))
        for after in range(at + 1, len(lines)):
            row = lines[after].expandtabs(4)
            if not row.strip() or ATX.match(row) or LIST_MARKER.match(row) or row[:1] == ">":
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
    in_list = in_code = False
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
        elif indent >= 4 and (in_code or (blank_before and not in_list)):
            skipped["indented code"] += len(tokens(line))
            in_code = True
        else:
            in_code = False
            in_list = bool(LIST_MARKER.match(text)) or (
                in_list and not (blank_before and indent < 2)
            )
            text = QUOTE_PREFIX.sub("", text)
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
    kept = collapse([re.sub(r"^\W+|\W+$", "", token).lower() for token in found])
    skipped["repeats"] += len(found) - kept
    return kept, skipped


@dataclass(frozen=True)
class Paragraph:
    """One paragraph of a source with whitespace folded, and where each sentence starts."""

    text: str
    starts: list[int]


def is_prose(path: Path) -> bool:
    return path.suffix.lower() in PROSE_SUFFIXES


def abbreviated(text: str, dot: int) -> bool:
    """Whether the period at `dot` ends an abbreviation or an initial rather than a sentence."""
    word = text[text.rfind(" ", 0, dot) + 1 : dot].lstrip(OPENERS)
    if word.lower() in ABBREVIATIONS or re.fullmatch(r"(?:[A-Za-z]\.)+[A-Za-z]", word):
        return True
    return len(word) == 1 and word.isupper() and word != "I"


def sentence_starts(text: str) -> list[int]:
    """Where each sentence of the folded `text` starts. A sentence ends at a period, question
    mark or exclamation mark, and any closing quote or bracket, followed by a space and then a
    capital letter, a digit or an opening quote or bracket. A period ending an abbreviation
    (Dr., e.g., vs.), a dotted abbreviation (U.S.) or a capital initial does not end one."""
    starts = []
    for found in BREAK.finditer(text):
        after = text[found.end()]
        if not (after.isupper() or after.isdigit() or after in OPENERS):
            continue
        if found.group(0).rstrip() == "." and abbreviated(text, found.start()):
            continue
        starts.append(found.end())
    return starts


def paragraph_of(lines: list[str], prose: bool) -> Paragraph:
    """The folded paragraph made of `lines`. In prose a heading, a list item and a table row
    start a sentence of their own; in anything else every line does."""
    text = ""
    starts = [0]
    after_heading = False
    for line in lines:
        piece = " ".join(line.split())
        if text:
            text += " "
            block = ATX.match(line) or LIST_MARKER.match(line) or piece.startswith("|")
            if not prose or after_heading or block:
                starts.append(len(text))
        text += piece
        after_heading = bool(prose and ATX.match(line))
    if prose:
        starts += sentence_starts(text)
    return Paragraph(text, sorted(set(starts)))


def paragraphs_of(text: str, prose: bool) -> list[Paragraph]:
    """The paragraphs of `text`, each folded, split at blank lines."""
    found: list[Paragraph] = []
    lines: list[str] = []
    for line in [*text.split("\n"), ""]:
        if line.strip():
            lines.append(line)
        elif lines:
            found.append(paragraph_of(lines, prose))
            lines = []
    return found


def locate(paragraphs: list[Paragraph], quote: str) -> frozenset[tuple[int, int]] | None:
    """The (paragraph, sentence) units the first occurrence of `quote` touches within one
    paragraph, or None when no paragraph holds it."""
    for index, paragraph in enumerate(paragraphs):
        at = paragraph.text.find(quote)
        if at >= 0:
            first = bisect_right(paragraph.starts, at) - 1
            last = bisect_right(paragraph.starts, at + len(quote) - 1) - 1
            return frozenset((index, number) for number in range(first, last + 1))
    return None
