import json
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
