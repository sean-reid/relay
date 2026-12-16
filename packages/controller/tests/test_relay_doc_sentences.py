import json
import time
from pathlib import Path

import pytest
from doc_support import Run, write
from doc_support import doc as doc
from doc_support import doc_tree as doc_tree

SOURCE = (
    "The queue holds at most sixty-four entries, and when it is full it drops the oldest "
    "entry first.\n"
)
DOCUMENT = (
    "# Queue\n\nThe queue is bounded.\n\nIt drops old entries.\n\nReaders see a gap.\n\n"
    "Writers never block.\n"
)
PASSAGES = [
    "The queue is bounded.",
    "It drops old entries.",
    "Readers see a gap.",
    "Writers never block.",
]


def run_claims(
    doc: Run, doc_tree: Path, source: str, quotes: list[str], name: str = "src.txt"
) -> tuple[int, str]:
    write(doc_tree, name, source)
    write(doc_tree, "doc.md", DOCUMENT)
    claims = [
        {"passage": passage, "quote": quote, "source": name}
        for passage, quote in zip(PASSAGES, quotes, strict=False)
    ]
    write(doc_tree, "claims.json", json.dumps({"claims": claims}))
    return doc("claims", "claims.json", "--document", "doc.md", "--min-claims", str(len(quotes)))


def test_slices_of_one_sentence_are_one_claim(doc: Run, doc_tree: Path) -> None:
    quotes = [
        "The queue holds at most sixty-four entries",
        "and when it is full it drops",
        "the oldest entry first.",
    ]
    status, out = run_claims(doc, doc_tree, SOURCE, quotes)
    assert status == 1
    assert out == (
        "FAIL claims claims.json: has 1 supported claims, under the minimum 3"
        "; 3 passing claims count as 1, because quotes in one source sentence count once"
        " and so do passages that overlap in the document\n"
    )


def test_a_quote_over_two_sentences_is_one_claim_and_shares_both(doc: Run, doc_tree: Path) -> None:
    source = "Entries expire after ten minutes. The sweeper runs every minute. Writers never wait for readers.\n"
    one = ["after ten minutes. The sweeper runs", "The sweeper runs every minute."]
    assert run_claims(doc, doc_tree, source, one[:1])[0] == 0
    assert run_claims(doc, doc_tree, source, one)[0] == 1
    three = [one[0], "Writers never wait for readers."]
    assert run_claims(doc, doc_tree, source, three)[0] == 0


def test_each_sentence_of_a_paragraph_is_its_own_claim(doc: Run, doc_tree: Path) -> None:
    source = (
        "Dr. Lee measured 3.14 units, e.g. the width of the slot. The reference is at "
        "https://example.com/spec.html for U.S. readers. Version 1.2 ships Monday. "
        "The sweeper stops when J. Smith says so.\n"
    )
    quotes = [
        "measured 3.14 units, e.g. the width",
        "The reference is at https://example.com/spec.html",
        "Version 1.2 ships Monday.",
        "stops when J. Smith says so",
    ]
    assert run_claims(doc, doc_tree, source, quotes)[0] == 0


def test_a_wrapped_sentence_still_folds_and_is_one_sentence(doc: Run, doc_tree: Path) -> None:
    source = "The queue holds at most\nsixty-four entries. It drops\nthe oldest one first.\n"
    quotes = ["holds at most sixty-four entries", "It drops the oldest one first."]
    assert run_claims(doc, doc_tree, source, quotes)[0] == 0
    assert run_claims(doc, doc_tree, source, ["queue holds at most", "sixty-four entries."])[0] == 1


def test_a_quote_may_not_cross_a_paragraph_break(doc: Run, doc_tree: Path) -> None:
    source = "The queue holds at most sixty-four\n\nentries and drops the oldest.\n"
    status, out = run_claims(doc, doc_tree, source, ["holds at most sixty-four entries and"])
    assert status == 1
    assert "FAIL claims claims.json[1]: quote 'holds at most sixty-four entries and' crosses" in out
    assert "a paragraph break in src.txt" in out
    assert run_claims(doc, doc_tree, source, ["The queue holds at most sixty-four"])[0] == 0


def test_a_quote_in_a_later_paragraph_is_found(doc: Run, doc_tree: Path) -> None:
    source = "First paragraph here.\n\nSecond paragraph holds the quote text.\n"
    assert run_claims(doc, doc_tree, source, ["holds the quote text"])[0] == 0


def test_a_heading_and_list_items_are_sentences_of_their_own(doc: Run, doc_tree: Path) -> None:
    source = "# Limits\n- at most sixty-four entries\n- oldest dropped first\nOtherwise nothing.\n"
    quotes = ["at most sixty-four entries", "oldest dropped first"]
    assert run_claims(doc, doc_tree, source, quotes)[0] == 0
    spanning = ["Limits - at most sixty-four", quotes[1]]
    assert run_claims(doc, doc_tree, source, spanning)[0] == 0
    assert run_claims(doc, doc_tree, source, ["Limits - at most", quotes[0]])[0] == 1


def test_each_line_of_a_code_source_is_a_sentence(doc: Run, doc_tree: Path) -> None:
    source = "pub const MAX_ENTRIES: usize = 64;\npub const DROP_OLDEST: bool = true;\n"
    quotes = ["pub const MAX_ENTRIES: usize = 64;", "pub const DROP_OLDEST: bool = true;"]
    assert run_claims(doc, doc_tree, source, quotes, "src/lib.rs")[0] == 0
    cut = ["pub const MAX_ENTRIES", "usize = 64;"]
    assert run_claims(doc, doc_tree, source, cut, "src/lib.rs")[0] == 1


def test_the_help_states_the_sentence_rule(capsys: pytest.CaptureFixture[str]) -> None:
    import relay_doc

    with pytest.raises(SystemExit):
        relay_doc.main(["claims", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "touch the same sentence of one source" in text
    assert "must lie inside one paragraph of its source" in text


WRAPPED = "The queue holds at most sixty-four\nentries and when it is full it drops\nthe oldest entry first.\n"
WRAPPED_QUOTES = [
    "The queue holds at most sixty-four",
    "entries and when it is full it drops",
    "the oldest entry first.",
]


@pytest.mark.parametrize("name", ["notes", "page.html", "run.log", "n.text", "NOTES.TXT"])
def test_a_wrapped_sentence_in_any_prose_file_is_one_claim(
    doc: Run, doc_tree: Path, name: str
) -> None:
    assert run_claims(doc, doc_tree, WRAPPED, WRAPPED_QUOTES, name)[0] == 1


def test_a_copy_of_a_source_does_not_add_claims(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "a.txt", SOURCE)
    write(doc_tree, "b.txt", SOURCE)
    write(doc_tree, "doc.md", DOCUMENT)
    quotes = ["The queue holds at most sixty-four entries", "it drops the oldest entry first"]
    claims = [
        {"passage": PASSAGES[0], "quote": quotes[0], "source": "a.txt"},
        {"passage": PASSAGES[1], "quote": quotes[1], "source": "b.txt"},
    ]
    write(doc_tree, "claims.json", json.dumps({"claims": claims}))
    status, out = doc("claims", "claims.json", "--document", "doc.md", "--min-claims", "2")
    assert (status, "2 passing claims count as 1" in out) == (1, True)


def test_ideographic_full_stops_end_a_sentence_without_a_space(doc: Run, doc_tree: Path) -> None:
    first = "第一句话是这样的内容很长很长很长很长很长很长很长"
    second = "第二句话是另外的内容也很长很长很长很长很长很长很长"
    assert run_claims(doc, doc_tree, f"{first}。{second}。\n", [first, second])[0] == 0


def test_a_numbered_abbreviation_does_not_end_a_sentence(doc: Run, doc_tree: Path) -> None:
    source = (
        "Entries are listed in No. 5 of the sixty-four entry limits table. "
        "The sweeper drops the oldest entry first.\n"
    )
    quotes = ["Entries are listed in No.", "5 of the sixty-four entry limits"]
    assert run_claims(doc, doc_tree, source, quotes)[0] == 1


def test_crlf_sources_and_documents_match_like_lf(doc: Run, doc_tree: Path) -> None:
    source = (
        "The queue holds at most\r\nsixty-four entries.\r\n\r\nIt drops the oldest one first.\r\n"
    )
    quotes = ["holds at most sixty-four entries", "It drops the oldest one first."]
    write(doc_tree, "src.txt", source.encode())
    write(doc_tree, "doc.md", DOCUMENT.replace("\n", "\r\n").encode())
    claims = [
        {"passage": passage, "quote": quote, "source": "src.txt"}
        for passage, quote in zip(PASSAGES, quotes, strict=False)
    ]
    write(doc_tree, "claims.json", json.dumps({"claims": claims}))
    assert doc("claims", "claims.json", "--document", "doc.md", "--min-claims", "2")[0] == 0
    crossing = [
        {"passage": PASSAGES[0], "quote": "sixty-four entries. It drops", "source": "src.txt"}
    ]
    write(doc_tree, "claims.json", json.dumps({"claims": crossing}))
    assert "crosses a paragraph break" in doc("claims", "claims.json", "--document", "doc.md")[1]


def test_a_long_run_of_dots_is_not_quadratic(doc: Run, doc_tree: Path) -> None:
    source = "A" + "." * 99_000 + "x " + "word " * 10 + "\n"
    started = time.monotonic()
    status, _ = run_claims(doc, doc_tree, source, ["word word word word word"])
    assert (status, time.monotonic() - started < 10) == (0, True)


def test_a_million_tiny_paragraphs_and_hundreds_of_claims_finish(doc: Run, doc_tree: Path) -> None:
    source = "a\n\n" * 600_000 + "The queue holds at most sixty-four entries.\n"
    write(doc_tree, "src.txt", source)
    write(doc_tree, "doc.md", DOCUMENT)
    claim = {"passage": PASSAGES[0], "quote": "The queue holds at most sixty", "source": "src.txt"}
    write(doc_tree, "claims.json", json.dumps({"claims": [claim] * 400}))
    started = time.monotonic()
    status, _ = doc("claims", "claims.json", "--document", "doc.md")
    assert (status, time.monotonic() - started < 5) == (0, True)


def two_sources(doc: Run, doc_tree: Path, files: dict[str, str], quote: str) -> tuple[int, str]:
    write(doc_tree, "doc.md", DOCUMENT)
    for name, text in files.items():
        write(doc_tree, name, text)
    claims = [
        {"passage": passage, "quote": quote, "source": name}
        for passage, name in zip(PASSAGES, files, strict=False)
    ]
    write(doc_tree, "claims.json", json.dumps({"claims": claims}))
    return doc("claims", "claims.json", "--document", "doc.md", "--min-claims", str(len(files)))


def test_a_short_common_line_in_two_code_files_is_two_claims(doc: Run, doc_tree: Path) -> None:
    line = "supercalifragilistic_identifier_one;"
    files = {"a.rs": f"fn a() {{}}\n{line}\n", "b.rs": f"fn b() {{}}\n{line}\n"}
    assert two_sources(doc, doc_tree, files, line)[0] == 0


def test_a_short_sentence_in_two_prose_files_is_two_claims(doc: Run, doc_tree: Path) -> None:
    word = "Internationalization."
    files = {"a.txt": f"First thing here. {word} Last.\n", "b.txt": f"Other thing. {word} End.\n"}
    assert two_sources(doc, doc_tree, files, word)[0] == 0


def test_a_copied_full_sentence_still_merges_across_files(doc: Run, doc_tree: Path) -> None:
    files = {"a.txt": SOURCE, "b.txt": SOURCE}
    status, out = two_sources(doc, doc_tree, files, "The queue holds at most sixty-four entries")
    assert (status, "2 passing claims count as 1" in out) == (1, True)
