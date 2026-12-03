import json
import os
import stat
from pathlib import Path

import pytest
from doc_support import Run, claim_map, write
from doc_support import doc as doc
from doc_support import doc_tree as doc_tree

SOURCE = "The queue holds at most\n  sixty-four   entries and\ndrops the oldest one first.\n"
PASSAGE = "The queue keeps sixty-four entries."
QUOTE = "holds at most sixty-four entries"


def setup(root: Path, passage: str = PASSAGE, quote: str = QUOTE, **extra: str) -> None:
    write(root, "src/queue.txt", SOURCE)
    write(root, "doc.md", f"# Queue\n\n{passage}\n")
    write(root, "claims.json", claim_map(passage, quote, "src/queue.txt", **extra))


def test_a_quote_in_its_source_and_a_passage_in_the_document_pass(doc: Run, doc_tree: Path) -> None:
    setup(doc_tree)
    status, out = doc("claims", "claims.json", "--document", "doc.md")
    assert (status, out.startswith("OK claims")) == (0, True)


def test_a_quote_spanning_lines_matches_after_whitespace_folding(doc: Run, doc_tree: Path) -> None:
    setup(doc_tree, quote="at most sixty-four entries and drops the oldest")
    assert doc("claims", "claims.json", "--document", "doc.md")[0] == 0


def test_the_document_may_be_named_in_the_map(doc: Run, doc_tree: Path) -> None:
    setup(doc_tree, document="doc.md")
    assert doc("claims", "claims.json")[0] == 0
    status, out = doc("claims", "claims.json", "--document", "other.md")
    assert (status, "names the document 'doc.md'" in out) == (1, True)


def test_a_map_that_names_no_document_and_no_flag_fails(doc: Run, doc_tree: Path) -> None:
    setup(doc_tree)
    status, out = doc("claims", "claims.json")
    assert (status, "names no document" in out) == (1, True)


def test_a_quote_that_is_not_in_the_source_fails(doc: Run, doc_tree: Path) -> None:
    setup(doc_tree, quote="holds at most a hundred entries")
    status, out = doc("claims", "claims.json", "--document", "doc.md")
    assert status == 1
    assert out.splitlines()[0].startswith("FAIL claims claims.json[1]: quote ")


def test_the_quote_is_case_and_punctuation_exact(doc: Run, doc_tree: Path) -> None:
    setup(doc_tree, quote="Holds at most sixty-four entries")
    assert doc("claims", "claims.json", "--document", "doc.md")[0] == 1


def test_a_passage_missing_from_the_document_fails(doc: Run, doc_tree: Path) -> None:
    setup(doc_tree)
    write(doc_tree, "doc.md", "# Queue\n\nNothing about the queue size.\n")
    status, out = doc("claims", "claims.json", "--document", "doc.md")
    assert (status, "is not in doc.md" in out) == (1, True)


def test_a_source_outside_the_tree_is_refused(doc: Run, doc_tree: Path, tmp_path: Path) -> None:
    (tmp_path / "outside.txt").write_text(SOURCE)
    (doc_tree / "link.txt").symlink_to(tmp_path / "outside.txt")
    for source in ("../outside.txt", "link.txt", str(tmp_path / "outside.txt")):
        setup(doc_tree)
        write(doc_tree, "claims.json", claim_map(PASSAGE, QUOTE, source))
        status, out = doc("claims", "claims.json", "--document", "doc.md")
        assert (status, "is outside the tree" in out) == (1, True), source


def test_the_document_and_the_map_are_not_sources(doc: Run, doc_tree: Path) -> None:
    setup(doc_tree)
    for source in ("doc.md", "claims.json"):
        write(doc_tree, "claims.json", claim_map(PASSAGE, PASSAGE + "      ", source))
        status, out = doc("claims", "claims.json", "--document", "doc.md")
        assert (status, "is the map or the document itself" in out) == (1, True), source


def test_a_missing_source_fails(doc: Run, doc_tree: Path) -> None:
    setup(doc_tree)
    write(doc_tree, "claims.json", claim_map(PASSAGE, QUOTE, "src/gone.txt"))
    status, out = doc("claims", "claims.json", "--document", "doc.md")
    assert (status, "does not exist" in out) == (1, True)


def test_short_quotes_and_passages_prove_nothing_and_fail(doc: Run, doc_tree: Path) -> None:
    setup(doc_tree)
    write(doc_tree, "claims.json", claim_map(PASSAGE, "the", "src/queue.txt"))
    assert "quote 20" in doc("claims", "claims.json", "--document", "doc.md")[1]
    write(doc_tree, "claims.json", claim_map("a", QUOTE, "src/queue.txt"))
    assert doc("claims", "claims.json", "--document", "doc.md")[0] == 1


def test_the_minimum_counts_distinct_supported_claims(doc: Run, doc_tree: Path) -> None:
    setup(doc_tree)
    assert doc("claims", "claims.json", "--document", "doc.md", "--min-claims", "1")[0] == 0
    status, out = doc("claims", "claims.json", "--document", "doc.md", "--min-claims", "2")
    assert (status, "has 1 supported claims, under the minimum 2" in out) == (1, True)
    twice = {"claims": [json.loads(claim_map(PASSAGE, QUOTE, "src/queue.txt"))["claims"][0]] * 5}
    write(doc_tree, "claims.json", json.dumps(twice))
    assert doc("claims", "claims.json", "--document", "doc.md", "--min-claims", "2")[0] == 1


def test_a_second_passage_with_the_same_quote_is_not_a_second_claim(
    doc: Run, doc_tree: Path
) -> None:
    setup(doc_tree)
    write(doc_tree, "doc.md", f"# Queue\n\n{PASSAGE}\n\nThe queue is bounded by design.\n")
    claims = [
        {"passage": PASSAGE, "quote": QUOTE, "source": "src/queue.txt"},
        {"passage": "The queue is bounded by design.", "quote": QUOTE, "source": "src/queue.txt"},
    ]
    write(doc_tree, "claims.json", json.dumps({"claims": claims}))
    assert doc("claims", "claims.json", "--document", "doc.md", "--min-claims", "2")[0] == 1


def test_a_map_that_is_not_json_or_the_wrong_shape_fails(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "doc.md", "# D\n")
    for text, why in (
        ("{nope", "is not valid JSON"),
        ("[1, 2]", 'is not an object with a "claims" list'),
        ('{"claims": 3}', 'is not an object with a "claims" list'),
        ('{"claims": [1]}', "needs the strings passage, quote and source"),
        ('{"claims": [{"passage": 1, "quote": "x", "source": "y"}]}', "needs the strings"),
        ("[" * 100_000, "is not valid JSON"),
    ):
        write(doc_tree, "claims.json", text)
        status, out = doc("claims", "claims.json", "--document", "doc.md")
        assert (status, why in out) == (1, True), text[:20]


def test_a_map_over_the_claim_cap_is_cut_and_reported(doc: Run, doc_tree: Path) -> None:
    setup(doc_tree)
    item = json.loads(claim_map(PASSAGE, QUOTE, "src/queue.txt"))["claims"][0]
    write(doc_tree, "claims.json", json.dumps({"claims": [item] * 501}))
    status, out = doc("claims", "claims.json", "--document", "doc.md")
    assert (status, "holds 501 claims, over the 500 read" in out) == (1, True)


def test_a_huge_or_binary_source_is_refused(doc: Run, doc_tree: Path) -> None:
    setup(doc_tree)
    write(doc_tree, "src/big.txt", "x" * ((4 << 20) + 1))
    write(doc_tree, "src/bin.dat", b"\x00" + QUOTE.encode())
    for source, why in (("src/big.txt", "is larger than"), ("src/bin.dat", "is not a text file")):
        write(doc_tree, "claims.json", claim_map(PASSAGE, QUOTE, source))
        status, out = doc("claims", "claims.json", "--document", "doc.md")
        assert (status, why in out) == (1, True), source


def test_a_fifo_source_does_not_hang(doc: Run, doc_tree: Path) -> None:
    setup(doc_tree)
    os.mkfifo(doc_tree / "src" / "pipe")
    assert stat.S_ISFIFO((doc_tree / "src" / "pipe").stat().st_mode)
    write(doc_tree, "claims.json", claim_map(PASSAGE, QUOTE, "src/pipe"))
    status, out = doc("claims", "claims.json", "--document", "doc.md")
    assert (status, "is not a regular file" in out) == (1, True)


def test_a_map_that_does_not_exist_fails_with_one_line(doc: Run) -> None:
    assert doc("claims", "claims.json", "--document", "doc.md") == (
        1,
        "FAIL claims claims.json: does not exist\n",
    )


@pytest.mark.parametrize("flag", [["--min-claims", "-1"]])
def test_a_negative_minimum_is_a_usage_error(doc: Run, flag: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        doc("claims", "claims.json", *flag)
    assert stopped.value.code == 2


def test_source_paths_limit_where_a_quote_may_come_from(doc: Run, doc_tree: Path) -> None:
    setup(doc_tree)
    write(doc_tree, "docs/note.md", SOURCE)
    base = ["claims", "claims.json", "--document", "doc.md"]
    assert doc(*base, "--source", "src")[0] == 0
    assert doc(*base, "--source", "src/queue.txt", "--source", "lib")[0] == 0
    write(doc_tree, "claims.json", claim_map(PASSAGE, QUOTE, "docs/note.md"))
    status, out = doc(*base, "--source", "src")
    assert (status, "is not under a --source path" in out) == (1, True)
    assert doc(*base)[0] == 0
    status, out = doc(*base, "--source", "sr")
    assert (status, "is not under a --source path" in out) == (1, True)


def test_the_help_says_what_the_check_cannot_show(capsys: pytest.CaptureFixture[str]) -> None:
    import relay_doc

    with pytest.raises(SystemExit) as stopped:
        relay_doc.main(["claims", "--help"])
    assert stopped.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    assert "cannot show that the source supports the claim's meaning" in text
