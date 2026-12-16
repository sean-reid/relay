#!/usr/bin/env python3
"""Checks on a Markdown document: headings, length, links, quoted sources, and a pandoc build."""

import argparse
import bisect
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote

from relay_doc_text import (
    DESTINATION,
    MAX_UNIT,
    MIN_REPEATS,
    Source,
    explain,
    is_code,
    locate,
    prose_words,
    visible_words,
)

MAX_DOC_BYTES = 2 << 20
MAX_MAP_BYTES = 1 << 20
MAX_SOURCE_BYTES = 4 << 20
MAX_LINE_CHARS = 100_000
MAX_FILES = 200
MAX_CLAIMS = 500
MAX_REQUIRED = 200
MAX_REPORTED = 50
MAX_MESSAGE = 200
MIN_QUOTE = 20
MIN_PASSAGE = 10
SECONDS = 60
PANDOC_SECONDS = 30
EXTERNAL = {"http", "https", "mailto", "tel"}

FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
OPENER = re.compile(r"^ {0,3}(#{1,6})(?=[ \t]|$)")
SPAN = re.compile(r"`+")
LINK_TEXT = re.compile(r"\[([^\]\[]{0,500})\]\([^()]{0,2000}\)")
BLOCK_TAGS = frozenset(
    [
        "address",
        "article",
        "aside",
        "base",
        "basefont",
        "blockquote",
        "body",
        "caption",
        "center",
        "col",
        "colgroup",
        "dd",
        "details",
        "dialog",
        "dir",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "frame",
        "frameset",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "head",
        "header",
        "hr",
        "html",
        "iframe",
        "legend",
        "li",
        "link",
        "main",
        "menu",
        "menuitem",
        "nav",
        "noframes",
        "ol",
        "optgroup",
        "option",
        "p",
        "param",
        "search",
        "section",
        "summary",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "title",
        "tr",
        "track",
        "ul",
    ]
)
RAW_TAGS = ("pre", "script", "style", "textarea")
BLOCK_OPEN = re.compile(r"^ {0,3}</?([A-Za-z][A-Za-z0-9-]*)(?=[ \t]|/?>|$)")
SINGLE_TAG = re.compile(
    r"^ {0,3}(?:<[A-Za-z][A-Za-z0-9-]*(?:[ \t]+[^<>]{0,500})?/?>|</[A-Za-z][A-Za-z0-9-]*[ \t]*>)[ \t]*$"
)
REFERENCE = re.compile(r"\[([^\]\[]{0,500})\]\[([^\]\[]{0,200})\]")
DEFINITION = re.compile(
    r"^ {0,3}\[([^\]\[]{1,200})\]:[ \t]*(<[^<>\n]{0,2000}>|\S{1,2000})", re.MULTILINE
)
AUTOLINK = re.compile(r"<((?:https?|mailto):[^<>\s]{1,2000})>")
HTML_TARGET = re.compile(
    r"\b(?:href|src)\s*=\s*(?:\"([^\"<>\n]{1,2000})\"|'([^'<>\n]{1,2000})'|([^\s\"'<>=`]{1,2000}))"
)
HTML_ANCHOR = re.compile(r"<a\s[^>]{0,200}?\b(?:id|name)\s*=\s*[\"']([^\"']{1,200})[\"']")
SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*):")

HELP = f"""\
Checks on a Markdown document. Each failure is one line on stdout:

  FAIL <check> <file>[:<line>]: <message>

A pass prints one line starting with OK. Exit status: 0 the document passes, 1 it fails a
criterion (a missing or unreadable file counts), 2 a usage error or a broken environment.

Every path is read inside the directory the program runs in; a path that leaves it through
.. or a symlink is refused. Files over {MAX_DOC_BYTES} bytes ({MAX_SOURCE_BYTES} for a quoted
source), lines over {MAX_LINE_CHARS} characters and binary files are refused, and the program
stops after {SECONDS} seconds. Only `build` runs another program, and that is pandoc.

Headings are Markdown ATX headings (# Title). Every subcommand reads the document with the same
ranges blanked: a leading YAML block, <!-- comments -->, fenced code and raw HTML blocks (a line
that opens a block-level tag such as <div> runs to the next blank line). A heading there is not
a heading; raw HTML is not parsed for headings, though link targets and ids in raw HTML blocks
are read.

claims cannot show that a source supports the meaning of a claim; see claims --help.
words counts prose only; see words --help.
"""

WORDS_HELP = f"""\
words counts the words of the document, or of one section, that a reader reads as prose. A word
is a run of non-space characters with a letter or digit in it. Counted: paragraphs, list items
(without their markers), block quotes, footnote text, link text and inline code. Not counted:
table rows, headings, indented code blocks, link destinations and reference definitions, bare
URLs, images, HTML tags, and what every subcommand blanks (YAML front matter, comments, fenced
code, raw HTML blocks). A run of {MIN_REPEATS} or more repeats in a row of the same 1 to
{MAX_UNIT} words counts once, ignoring case and punctuation, so "very very good" counts three
words and "go go go go go" counts one. A section includes its subsections; its own heading
line is not counted. --min uses this prose count, and a failure lists what was left out and how
many words it held. --max uses the count of every visible word, which includes all of the above,
so padding that --min ignores cannot get under it, and it is never below the prose count before
repeats are collapsed; only what a renderer hides is left out, and a link's destination and title.
"""

CLAIMS_HELP = f"""\
claims reads a JSON map in the tree:

  {{"document": "docs/guide.md",
   "claims": [{{"passage": "text of the document",
               "quote": "text of the source",
               "source": "src/lib.rs"}}]}}

"document" may be omitted when --document is given; both must then agree. A claim passes
when its passage (at least {MIN_PASSAGE} characters) occurs in the document, its quote (at least
{MIN_QUOTE} characters) occurs in the source, and the source is a file in the tree other than the
document and the map. With --source, a source must also be one of those paths or under one.
Text is compared with runs of whitespace folded to one space; nothing else
is folded, so copy the text as written. A quote must lie inside one paragraph of its source, a
paragraph ending at a blank line; the document's passage is not held to that. At most
{MAX_CLAIMS} claims are read.

--min-claims counts passing claims after merging any whose passages overlap in the document or
whose quotes touch the same sentence of one source. In a Markdown, text, reStructuredText,
AsciiDoc, Org or TeX source a sentence ends at . ! or ? and any closing quote or bracket, then a
space, then a capital letter, a digit or an opening quote or bracket; Dr., e.g., vs. and
similar abbreviations, dotted ones such as U.S., and a capital initial do not end one, and a
heading, a list item or a table row is a sentence of its own. In any other source each line is
one sentence. A sentence that begins with a lowercase letter is not split off.

This cannot show that the source supports the claim's meaning. It shows only that the quote is
really in the source and the passage is really in the document.
"""


class RefusedError(Exception):
    pass


class OutOfTimeError(Exception):
    pass


class Report:
    def __init__(self, check: str) -> None:
        self.check = check
        self.failures: list[str] = []
        self.notes: list[str] = []

    def fail(self, where: str, message: str, appended: str = "") -> None:
        """A failure line; `appended` is program-written text, kept whole after the clipped message."""
        self.failures.append(f"FAIL {self.check} {clean(where)}: {clean(message)}{appended}")

    def note(self, where: str, text: str) -> None:
        self.notes.append(f"UNCHECKED {self.check} {clean(where)}: {clean(text)}")

    def finish(self, summary: str) -> int:
        for lines, noun in ((self.notes, "unchecked links"), (self.failures, "failures")):
            for line in lines[:MAX_REPORTED]:
                print(line)
            if len(lines) > MAX_REPORTED:
                prefix = "FAIL" if noun == "failures" else "UNCHECKED"
                print(f"{prefix} {self.check} -: {len(lines) - MAX_REPORTED} more {noun} not shown")
        if self.failures:
            return 1
        print(f"OK {self.check} {clean(summary)}")
        return 0


def clean(text: str) -> str:
    return "".join(c if c.isprintable() else "?" for c in text)[:MAX_MESSAGE]


def inside(root: Path, name: str, base: Path | None = None) -> Path:
    """`name` resolved from `base` (the root by default), refused unless it lies in `root`."""
    try:
        resolved = ((base or root) / name).resolve()
    except (OSError, RuntimeError, ValueError):
        raise RefusedError("cannot be resolved") from None
    if resolved != root and root not in resolved.parents:
        raise RefusedError("is outside the tree")
    return resolved


def kind(path: Path) -> str:
    """'file', 'dir', 'other', 'missing' or 'denied' for `path`, without raising."""
    try:
        mode = os.stat(path).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except OSError:
        return "denied"
    return "file" if stat.S_ISREG(mode) else "dir" if stat.S_ISDIR(mode) else "other"


def check_file(path: Path) -> None:
    found = kind(path)
    if found == "missing":
        raise RefusedError("does not exist")
    if found == "denied":
        raise RefusedError("cannot be read: permission denied")
    if found != "file":
        raise RefusedError("is not a regular file")


def read(path: Path, limit: int) -> str:
    check_file(path)
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except OSError:
        raise RefusedError("cannot be read") from None
    if len(data) > limit:
        raise RefusedError(f"is larger than {limit} bytes")
    if b"\0" in data:
        raise RefusedError("is not a text file")
    text = data.decode("utf-8", errors="replace")
    if any(len(line) > MAX_LINE_CHARS for line in text.split("\n")):
        raise RefusedError(f"has a line over {MAX_LINE_CHARS} characters")
    return text


def shown(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix() if path != root else "."


def load(
    report: Report, root: Path, name: str, limit: int = MAX_DOC_BYTES
) -> tuple[Path, str] | None:
    try:
        path = inside(root, name)
        return path, read(path, limit)
    except RefusedError as error:
        report.fail(name, str(error))
        return None


def mask_code_spans(text: str) -> str:
    """`text` with inline code spans blanked. A backslash before a backtick makes it a literal
    that cannot open a span; a span does not cross a blank line."""
    chars = list(text)
    start = 0
    for boundary in [*re.finditer(r"\n[ \t]*\n", text), None]:
        end = len(text) if boundary is None else boundary.start()
        runs: list[tuple[int, int, int, int]] = []
        for run in SPAN.finditer(text, start, end):
            slashes = 0
            while run.start() - slashes > start and text[run.start() - slashes - 1] == "\\":
                slashes += 1
            size = run.end() - run.start()
            escaped = slashes % 2
            runs.append((run.start() + escaped, run.end(), size - escaped, size))
        index = 0
        while index < len(runs):
            begin, _, opening, _ = runs[index]
            close = next(
                (n for n in range(index + 1, len(runs)) if opening > 0 and runs[n][3] == opening),
                None,
            )
            if close is None:
                index += 1
                continue
            for at in range(begin, runs[close][1]):
                if chars[at] != "\n":
                    chars[at] = " "
            index = close + 1
        start = end
    return "".join(chars)


def blank_comments(line: str, inside_comment: bool) -> tuple[str, bool]:
    """`line` with comment text blanked, and whether a comment is still open at its end."""
    spans = mask_code_spans(line)
    out: list[str] = []
    pos = 0
    while pos < len(line):
        if inside_comment:
            end = line.find("-->", pos)
            if end < 0:
                out.append(" " * (len(line) - pos))
                return "".join(out), True
            out.append(" " * (end + 3 - pos))
            pos, inside_comment = end + 3, False
        else:
            begin = spans.find("<!--", pos)
            if begin < 0:
                break
            out.append(line[pos:begin] + "    ")
            pos, inside_comment = begin + 4, True
    out.append(line[pos:])
    return "".join(out), inside_comment


def front_matter_lines(lines: list[str]) -> int:
    """How many leading lines form a YAML block."""
    if lines and lines[0].rstrip() == "---":
        for number in range(1, len(lines)):
            if lines[number].rstrip() in ("---", "..."):
                return number + 1
    return 0


def mask_document(text: str, keep_html: bool = False) -> str:
    """`text` with what a renderer does not show as document text blanked, line numbers kept:
    a leading YAML block, comments, fenced code, and raw HTML blocks. Every subcommand reads a
    document through this and nothing else; `keep_html` leaves the raw HTML blocks readable, for
    the targets and anchors they hold."""
    lines = text.split("\n")
    out = list(lines)
    first = front_matter_lines(lines)
    for number in range(first):
        out[number] = ""
    fence = ""
    block = ""
    commented = False
    after_blank = True
    for number in range(first, len(lines)):
        line = lines[number].rstrip("\r")
        found = FENCE.match(line)
        if fence:
            out[number] = ""
            if (
                found
                and found.group(1)[0] == fence[0]
                and len(found.group(1)) >= len(fence)
                and not found.group(2).strip()
            ):
                fence = ""
            continue
        if block:
            out[number] = line if keep_html else ""
            if (block == "blank" and not line.strip()) or (
                block != "blank" and f"</{block}" in line.lower()
            ):
                block = ""
            after_blank = not line.strip()
            continue
        line, commented = blank_comments(line, commented)
        found = FENCE.match(line)
        opening = BLOCK_OPEN.match(line)
        name = opening.group(1).lower() if opening else ""
        if found and not (found.group(1)[0] == "`" and "`" in found.group(2)):
            fence = found.group(1)
            line = ""
        elif name in RAW_TAGS and line.lstrip().startswith("<" + name):
            block = "" if f"</{name}" in line.lower() else name
            line = line if keep_html else ""
        elif name in BLOCK_TAGS or (after_blank and SINGLE_TAG.match(line)):
            block = "blank"
            line = line if keep_html else ""
        out[number] = line
        after_blank = not line.strip()
    return "\n".join(out)


def body_of(text: str) -> list[tuple[int, str]]:
    return list(enumerate(mask_document(text).split("\n"), 1))


def heading(line: str) -> tuple[int, str] | None:
    found = OPENER.match(line)
    if not found:
        return None
    rest = line[found.end() :].strip(" \t")
    bare = rest.rstrip("#")
    if not bare:
        rest = ""
    elif bare[-1] in " \t":
        rest = bare.rstrip(" \t")
    return len(found.group(1)), rest


def headings(body: list[tuple[int, str]]) -> list[tuple[int, int, str]]:
    """(index into body, level, title) of each ATX heading."""
    found = []
    for index, (_, line) in enumerate(body):
        parsed = heading(line)
        if parsed:
            found.append((index, *parsed))
    return found


def slug(title: str) -> str:
    plain = LINK_TEXT.sub(r"\1", title).lower()
    return re.sub(r"[^\w\- ]", "", plain).replace(" ", "-")


def anchors_of(text: str) -> set[str]:
    masked = mask_document(text)
    seen: Counter[str] = Counter()
    found: set[str] = set()
    for _, _, title in headings(list(enumerate(masked.split("\n"), 1))):
        name = slug(title)
        found.add(name if seen[name] == 0 else f"{name}-{seen[name]}")
        seen[name] += 1
    shown_html = mask_code_spans(mask_document(text, keep_html=True))
    found.update(match.group(1) for match in HTML_ANCHOR.finditer(shown_html))
    return found


def sections(args: argparse.Namespace, root: Path) -> int:
    report = Report("sections")
    loaded = load(report, root, args.file)
    if loaded:
        titles = [title for _, _, title in headings(body_of(loaded[1]))]
        at = 0
        for need in args.require:
            if need not in titles:
                report.fail(args.file, f"missing heading {need!r}")
            elif args.order:
                if need in titles[at:]:
                    at = titles.index(need, at) + 1
                else:
                    report.fail(args.file, f"heading {need!r} is out of order")
    return report.finish(f"{args.file} has {len(args.require)} required headings")


def section_lines(body: list[tuple[int, str]], title: str) -> range | str:
    """The indexes of the lines under the one heading titled `title`, or why there is no such
    section."""
    found = headings(body)
    named = [item for item in found if item[2] == title]
    if not named:
        return f"no section titled {title!r}"
    if len(named) > 1:
        return f"{len(named)} headings are titled {title!r}, so the section is ambiguous"
    index, level, _ = named[0]
    end = next((i for i, lvl, _ in found if i > index and lvl <= level), len(body))
    return range(index + 1, end)


def words(args: argparse.Namespace, root: Path) -> int:
    report = Report("words")
    loaded = load(report, root, args.file)
    if loaded:
        body = body_of(loaded[1])
        span: range | str = range(len(body))
        if args.section is not None:
            span = section_lines(body, args.section)
        if isinstance(span, str):
            report.fail(args.file, span)
        else:
            raw = loaded[1].split("\n")
            count, skipped = prose_words(
                [raw[number] for number in span], [body[number][1] for number in span]
            )
            what = args.file if args.section is None else f"{args.file} section {args.section!r}"
            if args.min is not None and count < args.min:
                report.fail(
                    args.file,
                    f"{what} has {count} prose words, under the minimum {args.min}",
                    explain(skipped),
                )
            every = max(
                visible_words([body[number][1] for number in span]), count + skipped["repeats"]
            )
            if args.max is not None and every > args.max:
                report.fail(
                    args.file,
                    f"{what} has {every} words counting every visible word (tables, headings, "
                    f"code and repeats included), over the maximum {args.max}",
                )
    return report.finish(f"{args.file} is within bounds")


class Links:
    def __init__(self, report: Report, root: Path) -> None:
        self.report = report
        self.root = root
        self.texts: dict[Path, str | None] = {}
        self.anchors: dict[Path, set[str] | None] = {}
        self.checked = 0

    def text(self, path: Path, where: str) -> str | None:
        if path not in self.texts:
            if len(self.texts) >= MAX_FILES:
                self.report.fail(where, f"more than {MAX_FILES} files to read")
                return None
            try:
                self.texts[path] = read(path, MAX_DOC_BYTES)
            except RefusedError as error:
                self.report.fail(where, f"{shown(self.root, path)} {error}")
                self.texts[path] = None
        return self.texts[path]

    def anchor_set(self, path: Path, where: str) -> set[str] | None:
        if path not in self.anchors:
            text = self.text(path, where)
            self.anchors[path] = None if text is None else anchors_of(text)
        return self.anchors[path]

    def check(self, source: Path, where: str, destination: str) -> None:
        self.checked += 1
        dest = destination[1:-1] if destination.startswith("<") else destination
        if not dest:
            self.report.fail(where, "empty link destination")
            return
        scheme = SCHEME.match(dest)
        if scheme or dest.startswith("//"):
            if scheme and scheme.group(1).lower() not in EXTERNAL:
                self.report.fail(where, f"unsupported link scheme {scheme.group(1)!r}")
            else:
                self.report.note(where, dest)
            return
        path, _, fragment = dest.partition("#")
        path = unquote(path.partition("?")[0])
        fragment = unquote(fragment)
        base = self.root if path.startswith("/") else source.parent
        try:
            target = inside(self.root, path.lstrip("/"), base) if path else source
        except RefusedError as error:
            self.report.fail(where, f"link {dest!r} {error}")
            return
        state = kind(target)
        if state == "denied":
            self.report.fail(where, f"link {dest!r} cannot be read: permission denied")
        elif state == "missing":
            self.report.fail(where, f"link {dest!r} has no such file")
        elif fragment:
            if state != "file":
                self.report.fail(where, f"link {dest!r} points into a directory")
                return
            found = self.anchor_set(target, where)
            if found is not None and fragment not in found and fragment.lower() not in found:
                self.report.fail(where, f"link {dest!r} has no heading or anchor {fragment!r}")

    def scan(self, name: str) -> None:
        loaded = load(self.report, self.root, name)
        if not loaded:
            return
        path, text = loaded
        self.texts[path] = text
        masked = mask_code_spans(mask_document(text, keep_html=True))
        starts = [0] + [m.end() for m in re.finditer("\n", masked)]

        def where(offset: int) -> str:
            return f"{name}:{bisect.bisect_right(starts, offset)}"

        definitions: dict[str, str] = {}
        for match in DEFINITION.finditer(masked):
            definitions.setdefault(fold(match.group(1)), match.group(2))
            self.check(path, where(match.start()), match.group(2))
        for match in DESTINATION.finditer(masked):
            self.check(path, where(match.start()), match.group(1))
        for match in HTML_TARGET.finditer(masked):
            self.check(path, where(match.start()), next(g for g in match.groups() if g))
        for match in AUTOLINK.finditer(masked):
            self.checked += 1
            self.report.note(where(match.start()), match.group(1))
        for match in REFERENCE.finditer(masked):
            label = fold(match.group(2) or match.group(1))
            if label not in definitions:
                self.report.fail(where(match.start()), f"reference [{label}] is not defined")


def fold(label: str) -> str:
    return " ".join(label.split()).casefold()


def links(args: argparse.Namespace, root: Path) -> int:
    report = Report("links")
    walker = Links(report, root)
    for name in args.files:
        walker.scan(name)
    external = len(report.notes)
    return report.finish(f"{walker.checked} links checked, {external} external left unchecked")


def claims(args: argparse.Namespace, root: Path) -> int:
    report = Report("claims")
    loaded = load(report, root, args.map, MAX_MAP_BYTES)
    if loaded:
        verify_claims(args, root, report, *loaded)
    return report.finish(f"{args.map} holds at least {args.min_claims} supported claims")


def verify_claims(
    args: argparse.Namespace, root: Path, report: Report, path: Path, raw: str
) -> None:
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        report.fail(args.map, "is not valid JSON")
        return
    listed = data.get("claims") if isinstance(data, dict) else None
    if not isinstance(listed, list):
        report.fail(args.map, 'is not an object with a "claims" list')
        return
    named = data.get("document")
    if named is not None and not isinstance(named, str):
        report.fail(args.map, '"document" is not a string')
        return
    if args.document and named and args.document != named:
        report.fail(args.map, f"names the document {named!r}, not {args.document!r}")
        return
    name: str = args.document or named or ""
    if not name:
        report.fail(args.map, 'names no document: give "document" or --document')
        return
    document = load(report, root, name)
    if not document:
        return
    if len(listed) > MAX_CLAIMS:
        report.fail(args.map, f"holds {len(listed)} claims, over the {MAX_CLAIMS} read")
        listed = listed[:MAX_CLAIMS]
    text = fold_space(mask_document(document[1]))
    bases = [found for item in args.source if (found := document_path(root, item))]
    sources: dict[Path, Source] = {}
    spans: list[Span] = []
    for index, item in enumerate(listed, 1):
        where = f"{args.map}[{index}]"
        keys = ("passage", "quote", "source")
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in keys):
            report.fail(where, "needs the strings passage, quote and source")
            continue
        passage, quote = fold_space(item["passage"]), fold_space(item["quote"])
        if len(passage) < MIN_PASSAGE or len(quote) < MIN_QUOTE:
            report.fail(where, f"passage needs {MIN_PASSAGE} characters and quote {MIN_QUOTE}")
            continue
        ok = passage in text
        if not ok:
            report.fail(where, f"passage {passage[:60]!r} is not in {name}")
        try:
            source = inside(root, item["source"])
            if source in (path, document_path(root, name)):
                raise RefusedError("is the map or the document itself")
            if args.source and not any(base == source or base in source.parents for base in bases):
                raise RefusedError("is not under a --source path")
            if source not in sources:
                if len(sources) >= MAX_FILES:
                    raise RefusedError(f"is one of more than {MAX_FILES} sources")
                sources[source] = Source(
                    read(source, MAX_SOURCE_BYTES), is_code(source), str(source)
                )
        except RefusedError as error:
            report.fail(where, f"source {item['source']!r} {error}")
            continue
        units = locate(sources[source], quote)
        if units is None:
            crossed = sources[source].crosses(quote)
            why = "crosses a paragraph break in" if crossed else "is not in"
            report.fail(where, f"quote {quote[:60]!r} {why} {item['source']}")
            ok = False
        if ok and units is not None:
            at = text.find(passage)
            spans.append(Span((at, at + len(passage)), units))
    counted = merged(spans)
    if counted < args.min_claims:
        merged_away = (
            f"; {len(spans)} passing claims count as {counted}, because quotes in one source "
            "sentence count once and so do passages that overlap in the document"
            if len(spans) > counted
            else ""
        )
        report.fail(
            args.map,
            f"has {counted} supported claims, under the minimum {args.min_claims}",
            merged_away,
        )


class Span(NamedTuple):
    passage: tuple[int, int]
    units: frozenset[str]


def merged(spans: list[Span]) -> int:
    """How many groups remain once claims whose passages overlap in the document, or whose quotes
    touch one sentence, by its folded text, are merged: a copy of a source adds nothing."""
    parent = list(range(len(spans)))

    def root(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for one in range(len(spans)):
        for two in range(one):
            (a, b), (c, d) = spans[one].passage, spans[two].passage
            if (a < d and c < b) or spans[one].units & spans[two].units:
                parent[root(one)] = root(two)
    return len({root(index) for index in range(len(spans))})


def document_path(root: Path, name: str | None) -> Path | None:
    try:
        return inside(root, name) if name else None
    except RefusedError:
        return None


def fold_space(text: str) -> str:
    return " ".join(text.split())


def build(args: argparse.Namespace, root: Path) -> int:
    report = Report("build")
    try:
        path = inside(root, args.file)
        check_file(path)
        if path.stat().st_size > MAX_DOC_BYTES:
            raise RefusedError(f"is larger than {MAX_DOC_BYTES} bytes")
    except (RefusedError, OSError) as error:
        report.fail(args.file, str(error) if isinstance(error, RefusedError) else "cannot be read")
        return report.finish("")
    pandoc = shutil.which("pandoc")
    if pandoc is None:
        print("relay-doc: pandoc is not installed", file=sys.stderr)
        return 2
    # pandoc --sandbox stays off: Debian's pandoc 3.1.11 reads its translations from data files
    command = [pandoc, "--fail-if-warnings", "--from", args.source_format]
    command += ["--to", args.to, "--output", os.devnull, str(path)]
    with tempfile.TemporaryDirectory() as home, tempfile.TemporaryFile() as errors:
        env = {"PATH": os.environ.get("PATH", ""), "HOME": home, "LANG": "C.UTF-8"}
        try:
            done = subprocess.run(
                command,
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=errors,
                timeout=PANDOC_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            report.fail(args.file, f"pandoc ran over {PANDOC_SECONDS} seconds")
            return report.finish("")
        except OSError as error:
            print(f"relay-doc: cannot run pandoc: {error}", file=sys.stderr)
            return 2
        errors.seek(0)
        said = errors.read(65536).decode("utf-8", errors="replace").strip().splitlines()
    if done.returncode != 0:
        report.fail(
            args.file, f"pandoc exited {done.returncode}: {said[0] if said else 'no message'}"
        )
    return report.finish(f"{args.file} converts to {args.to} without warnings")


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(
        prog="relay-doc",
        description=HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = top.add_subparsers(dest="command", required=True)

    def add(
        name: str, run: Callable[..., int], text: str, epilog: str = ""
    ) -> argparse.ArgumentParser:
        item = sub.add_parser(
            name,
            help=text,
            description=text,
            epilog=epilog,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        item.set_defaults(run=run)
        return item

    one = add("sections", sections, "every required heading is present, optionally in order")
    one.add_argument("file")
    one.add_argument(
        "--require",
        action="append",
        required=True,
        metavar="TITLE",
        help="exact heading text after trimming; repeat for each",
    )
    one.add_argument(
        "--order", action="store_true", help="the headings must appear in the order given"
    )
    two = add(
        "words",
        words,
        "the prose word count of the file or of one section is within bounds",
        WORDS_HELP,
    )
    two.add_argument("file")
    two.add_argument("--min", type=int, metavar="N")
    two.add_argument("--max", type=int, metavar="N")
    two.add_argument(
        "--section",
        metavar="TITLE",
        help="count only under this heading, to the next heading of the same or a higher level",
    )
    three = add(
        "links",
        links,
        "relative links resolve inside the tree; external links are listed, not fetched",
    )
    three.add_argument("files", nargs="+", metavar="file")
    four = add(
        "claims",
        claims,
        "every quoted claim is in its source file and its passage in the document",
        CLAIMS_HELP,
    )
    four.add_argument("map")
    four.add_argument("--min-claims", type=int, default=1, metavar="N")
    four.add_argument("--document", metavar="FILE", help="the document the passages are in")
    four.add_argument(
        "--source",
        action="append",
        default=[],
        metavar="PATH",
        help="a file, or a directory with the files under it, a source may be; repeat for each",
    )
    five = add("build", build, "pandoc converts the file without error or warning")
    five.add_argument("file")
    five.add_argument("--to", choices=("html", "latex"), required=True)
    five.add_argument(
        "--from", dest="source_format", choices=("gfm", "markdown", "commonmark"), default="gfm"
    )
    return top


def validated(args: argparse.Namespace, top: argparse.ArgumentParser) -> None:
    if args.command == "sections" and (
        len(args.require) > MAX_REQUIRED or any(not title.strip() for title in args.require)
    ):
        top.error(f"give between 1 and {MAX_REQUIRED} non-empty --require titles")
    if args.command == "words":
        if args.min is None and args.max is None:
            top.error("give --min, --max or both")
        if None not in (args.min, args.max) and args.min > args.max:
            top.error("--min is over --max")
    if args.command == "claims" and args.min_claims < 0:
        top.error("--min-claims is negative")


def main(argv: list[str] | None = None) -> int:
    top = parser()
    args = top.parse_args(argv)
    validated(args, top)

    def expired(signum: int, frame: object) -> None:
        raise OutOfTimeError

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(SECONDS)
    try:
        return int(args.run(args, Path.cwd().resolve()))
    except OutOfTimeError:
        print(f"FAIL {args.command} -: relay-doc ran over {SECONDS} seconds")
        return 1
    except Exception as error:
        print(f"relay-doc: internal error: {type(error).__name__}", file=sys.stderr)
        return 2
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


if __name__ == "__main__":
    sys.exit(main())
