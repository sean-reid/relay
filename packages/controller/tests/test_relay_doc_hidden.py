import json
import os
from pathlib import Path

import pytest
import relay_doc
from doc_support import Run, claim_map, write
from doc_support import doc as doc
from doc_support import doc_tree as doc_tree

HIDDEN = {
    "comment": "# Guide\n\n<!--\n# Install\n-->\n\ntext\n",
    "html-block": "# Guide\n\n<div>\n# Install\n</div>\n\ntext\n",
    "yaml": "---\ntitle: x\n# Install\n---\n\n# Guide\n\ntext\n",
}


@pytest.mark.parametrize("name", list(HIDDEN))
def test_a_heading_a_renderer_does_not_show_is_not_a_section(
    doc: Run, doc_tree: Path, name: str
) -> None:
    write(doc_tree, "d.md", HIDDEN[name])
    status, out = doc("sections", "d.md", "--require", "Install")
    assert (status, "missing heading 'Install'" in out) == (1, True)
    status, out = doc("words", "d.md", "--section", "Install", "--min", "1")
    assert (status, "no section titled 'Install'" in out) == (1, True)


@pytest.mark.parametrize("name", list(HIDDEN))
def test_a_hidden_heading_is_not_an_anchor(doc: Run, doc_tree: Path, name: str) -> None:
    write(doc_tree, "d.md", HIDDEN[name])
    write(doc_tree, "a.md", "[x](d.md#install)\n")
    status, out = doc("links", "a.md")
    assert (status, "has no heading or anchor 'install'" in out) == (1, True)


def test_a_hidden_heading_does_not_end_a_section(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "d.md", "# Guide\n\none two\n\n<!--\n# Next\n-->\n\nthree four\n")
    assert doc("words", "d.md", "--section", "Guide", "--min", "4", "--max", "4")[0] == 0


def test_a_heading_after_the_end_of_an_html_block_is_one(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "d.md", "<div>\nhidden\n</div>\n\n# Install\n\n<!-- c --> # Not\n")
    assert doc("sections", "d.md", "--require", "Install")[0] == 0


def test_the_help_says_raw_html_is_not_parsed_for_headings() -> None:
    assert "raw HTML is not parsed" in " ".join(relay_doc.HELP.split())


def fails(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("FAIL")]


@pytest.mark.parametrize(
    "text",
    [
        "\\`[x](missing.md)\\`\n",
        "[x](\nmissing.md)\n",
        "[foo]\n\n[foo]: missing.md\n",
        "[foo]: missing.md\n",
        "<a href=missing.md>x</a>\n",
        "<img src=missing.png>\n",
    ],
)
def test_a_broken_link_in_each_hidden_form_is_found(doc: Run, doc_tree: Path, text: str) -> None:
    write(doc_tree, "a.md", text)
    status, out = doc("links", "a.md")
    assert (status, len(fails(out))) == (1, 1), out


def test_a_real_code_span_still_hides_a_link(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "a.md", "`[x](missing.md)` and ``[y](missing.md)``\n")
    assert doc("links", "a.md")[0] == 0
    write(doc_tree, "a.md", "\\\\`[z](missing.md)`\n")
    assert doc("links", "a.md")[0] == 0


def test_an_anchor_inside_a_comment_or_a_code_span_is_not_one(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "d.md", '<!-- <a id="x"></a> -->\n\n`<a id="y"></a>`\n\n<a id="z"></a>\n')
    for anchor, code in (("x", 1), ("y", 1), ("z", 0)):
        write(doc_tree, "a.md", f"[l](d.md#{anchor})\n")
        assert doc("links", "a.md")[0] == code, anchor


PASSAGE_TEXT = "The queue holds at most sixty-four entries and drops the oldest one first."
SOURCE_TEXT = PASSAGE_TEXT + "\n"


def windows(text: str, size: int) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text) - size, 5)]


def test_sliding_windows_over_one_sentence_and_one_line_count_as_one_claim(
    doc: Run, doc_tree: Path
) -> None:
    write(doc_tree, "src.txt", SOURCE_TEXT)
    write(doc_tree, "d.md", f"# D\n\n{PASSAGE_TEXT}\n")
    claims = [
        {"passage": p, "quote": q, "source": "src.txt"}
        for p, q in zip(windows(PASSAGE_TEXT, 25), windows(SOURCE_TEXT, 25), strict=False)
    ]
    assert len(claims) >= 5
    write(doc_tree, "c.json", json.dumps({"claims": claims}))
    base = ["claims", "c.json", "--document", "d.md"]
    assert doc(*base, "--min-claims", "1")[0] == 0
    status, out = doc(*base, "--min-claims", "2")
    assert (status, "has 1 supported claims, under the minimum 2" in out) == (1, True)


def test_two_separate_passages_and_quotes_count_as_two(doc: Run, doc_tree: Path) -> None:
    first, second = "Alpha beta gamma delta epsilon.", "Zeta eta theta iota kappa."
    write(doc_tree, "src.txt", f"{first}\n{second}\n")
    write(doc_tree, "d.md", f"# D\n\n{first}\n\n{second}\n")
    claims = [{"passage": t, "quote": t, "source": "src.txt"} for t in (first, second)]
    write(doc_tree, "c.json", json.dumps({"claims": claims}))
    assert doc("claims", "c.json", "--document", "d.md", "--min-claims", "2")[0] == 0


def test_a_passage_in_a_comment_a_fence_or_front_matter_fails(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "src.txt", SOURCE_TEXT)
    write(doc_tree, "c.json", claim_map(PASSAGE_TEXT, PASSAGE_TEXT, "src.txt"))
    for text in (
        f"# D\n\n<!-- {PASSAGE_TEXT} -->\n",
        f"# D\n\n```\n{PASSAGE_TEXT}\n```\n",
        f"---\nnote: {PASSAGE_TEXT}\n---\n\n# D\n",
    ):
        write(doc_tree, "d.md", text)
        status, out = doc("claims", "c.json", "--document", "d.md")
        assert (status, "is not in d.md" in out) == (1, True), text


def test_the_claims_help_states_the_overlap_rule(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        relay_doc.main(["claims", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "overlap" in text
    assert "cannot show that the source supports the claim's meaning" in text


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_an_unreadable_directory_is_a_failed_criterion_naming_the_path(
    doc: Run, doc_tree: Path
) -> None:
    write(doc_tree, "locked/d.md", "# Guide\n")
    write(doc_tree, "a.md", "[x](locked/d.md#guide)\n")
    (doc_tree / "locked").chmod(0)
    try:
        for args in (
            ["sections", "locked/d.md", "--require", "Guide"],
            ["words", "locked/d.md", "--min", "1"],
            ["links", "a.md"],
            ["links", "locked/d.md"],
            ["build", "locked/d.md", "--to", "html"],
            ["claims", "locked/c.json", "--document", "a.md"],
        ):
            status, out = doc(*args)
            assert status == 1, (args, out)
            assert "locked" in out, (args, out)
    finally:
        (doc_tree / "locked").chmod(0o755)
