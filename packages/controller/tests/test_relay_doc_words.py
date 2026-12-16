from pathlib import Path

import pytest
from doc_support import Run, write
from doc_support import doc as doc
from doc_support import doc_tree as doc_tree

HONEST = """---
title: Queue guide
---

# Queue guide

The queue holds at most 64 entries. When it is full the oldest entry goes first, so a
slow reader sees a gap, not a stall. That is very very rare in practice.

## Install

1. Install the package with `pip install queue-lib`.
2. Import it and call `Queue()`.
- [x] Read the [changelog](https://example.com/changes "Changes") first.

| Setting | Default |
|---------|---------|
| size    | 64      |
| policy  | oldest  |

```python
q = Queue(size=8)
```

> Note: sizes above 1024 are rejected.[^1]

[^1]: See the limits page for the reason.

<!-- reviewed -->

See <https://example.com/limits> and the [guide][g] for more.

[g]: https://example.com/guide
"""
PADDING = 200


def count_of(doc: Run, name: str = "d.md") -> int:
    status, out = doc("words", name, "--min", "100000")
    assert status == 1
    return int(out.split(" has ")[1].split(" prose words")[0])


def padded(doc: Run, doc_tree: Path, block: str, base: str = "# Doc\n\none two three\n\n") -> int:
    write(doc_tree, "d.md", base + block)
    return count_of(doc)


def test_an_honest_document_counts_its_prose_and_says_what_it_left_out(
    doc: Run, doc_tree: Path
) -> None:
    write(doc_tree, "d.md", HONEST)
    assert doc("words", "d.md", "--min", "68", "--max", "85")[0] == 0
    status, out = doc("words", "d.md", "--min", "69")
    assert (status, out) == (
        1,
        "FAIL words d.md: d.md has 68 prose words, under the minimum 69"
        "; not counted as prose: 7 words in code blocks, comments, raw HTML and front matter,"
        " 6 table words, 3 heading words, 6 link address words\n",
    )


def test_a_message_with_nothing_left_out_stays_short(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "d.md", "one two three\n")
    assert doc("words", "d.md", "--min", "4")[1] == (
        "FAIL words d.md: d.md has 3 prose words, under the minimum 4\n"
    )


def test_table_cells_do_not_count(doc: Run, doc_tree: Path) -> None:
    rows = "".join(f"| alpha{n} | beta{n} |\n" for n in range(PADDING))
    assert padded(doc, doc_tree, "| a | b |\n|---|---|\n" + rows) == 3
    out = doc("words", "d.md", "--min", "4")[1]
    assert f"{2 * PADDING + 2} table words" in out


def test_a_row_without_pipes_after_a_table_is_still_the_table(doc: Run, doc_tree: Path) -> None:
    assert padded(doc, doc_tree, "| a | b |\n|---|---|\nloose cell words here\n\nfour five\n") == 5


def test_a_pipe_in_a_paragraph_is_not_a_table(doc: Run, doc_tree: Path) -> None:
    assert padded(doc, doc_tree, "one | two\n---\nthree four\n") == 7


def test_one_word_repeated_back_to_back_counts_once(doc: Run, doc_tree: Path) -> None:
    assert padded(doc, doc_tree, "word " * PADDING) == 4


def test_a_phrase_repeated_back_to_back_counts_once(doc: Run, doc_tree: Path) -> None:
    assert padded(doc, doc_tree, "buy it now, friend. " * PADDING) == 7


def test_a_repeat_in_the_next_line_or_paragraph_still_counts_once(doc: Run, doc_tree: Path) -> None:
    assert padded(doc, doc_tree, "go go\n\ngo go\n- go\n\nGo, go!\n") == 4


def test_the_repeat_note_says_how_many_words_it_removed(doc: Run, doc_tree: Path) -> None:
    padded(doc, doc_tree, "word " * 10)
    out = doc("words", "d.md", "--min", "50")[1]
    assert "9 repeated words (3 or more repeats in a row of the same 1 to 25 words" in out


@pytest.mark.parametrize("text", ["very very good", "had had no effect", "a b a b c d", "no no"])
def test_ordinary_repetition_is_counted(doc: Run, doc_tree: Path, text: str) -> None:
    assert padded(doc, doc_tree, text + "\n") == 3 + len(text.split())


def test_common_words_far_apart_are_counted(doc: Run, doc_tree: Path) -> None:
    text = "the cat and the dog and the bird and the fish and the ant\n"
    assert padded(doc, doc_tree, text) == 3 + len(text.split())


def test_headings_do_not_count(doc: Run, doc_tree: Path) -> None:
    assert padded(doc, doc_tree, "".join(f"## Heading {n}\n\n" for n in range(PADDING))) == 3


def test_indented_code_does_not_count(doc: Run, doc_tree: Path) -> None:
    block = "".join(f"    line{n} of code\n" for n in range(PADDING))
    assert padded(doc, doc_tree, block + "\nfour five\n") == 5


def test_a_continuation_paragraph_in_a_list_is_prose(doc: Run, doc_tree: Path) -> None:
    assert padded(doc, doc_tree, "- item one\n\n    more words of the item\n") == 3 + 2 + 5


def test_list_markers_and_checkboxes_do_not_count_but_the_items_do(
    doc: Run, doc_tree: Path
) -> None:
    assert padded(doc, doc_tree, "1. first\n2) second\n- [ ] third\n  - nested fourth\n") == 8


def test_link_addresses_images_and_tags_do_not_count(doc: Run, doc_tree: Path) -> None:
    urls = " ".join(f"https://example.com/a{n}" for n in range(PADDING))
    block = f'[text](https://example.com/b "title") ![alt words](pic.png) <br> <span class="x">y</span>\n{urls}\n[ref][r] <https://example.com/c>\n\n[r]: https://example.com/d\n'
    assert padded(doc, doc_tree, block) == 3 + 3


def test_each_subcommand_help_says_what_counts(capsys: pytest.CaptureFixture[str]) -> None:
    import relay_doc

    with pytest.raises(SystemExit):
        relay_doc.main(["words", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "Not counted: table rows, headings, indented code blocks" in text
    assert "list items (without their markers)" in text


def over_max(doc: Run, doc_tree: Path, block: str, limit: int = 100) -> tuple[int, str]:
    write(doc_tree, "d.md", "# Doc\n\none two three\n\n" + block)
    return doc("words", "d.md", "--max", str(limit))


@pytest.mark.parametrize(
    "block",
    [
        "| a | b |\n|---|---|\n" + "".join(f"| x{n} | y{n} |\n" for n in range(PADDING)),
        "".join(f"## Heading {n}\n\n" for n in range(PADDING)),
        "".join(f"    line{n} of code\n" for n in range(PADDING)),
        "word " * (2 * PADDING),
    ],
    ids=["table", "headings", "indented code", "repeats"],
)
def test_the_maximum_counts_every_visible_word(doc: Run, doc_tree: Path, block: str) -> None:
    status, out = over_max(doc, doc_tree, block)
    assert status == 1
    assert "words counting every visible word (tables, headings, code and repeats included)" in out
    assert "over the maximum 100" in out


def test_the_maximum_does_not_count_what_a_renderer_hides(doc: Run, doc_tree: Path) -> None:
    block = "<!-- " + "hidden " * 300 + "-->\n\n```\n" + "code " * 300 + "```\n"
    assert over_max(doc, doc_tree, block)[0] == 0


def test_indented_code_after_a_list_item_is_code(doc: Run, doc_tree: Path) -> None:
    assert padded(doc, doc_tree, "- item\n\n      code one\n      code two\n") == 4
    assert padded(doc, doc_tree, "1. item\n\n       code one\n\n       code two\n\n") == 4


def test_a_list_item_continuation_is_prose_and_nested_items_are_items(
    doc: Run, doc_tree: Path
) -> None:
    assert (
        padded(doc, doc_tree, "- item\n\n  second paragraph here\n\n    - nested\n")
        == 3 + 1 + 3 + 1
    )


def test_a_footnote_with_a_second_paragraph_is_prose(doc: Run, doc_tree: Path) -> None:
    text = "word[^1]\n\n[^1]: first note\n\n    second paragraph words\n"
    assert padded(doc, doc_tree, text) == 3 + 1 + 2 + 3


@pytest.mark.parametrize(
    "block",
    [
        "> | a | b |\n> |---|---|\n> | c1 | d1 |\n",
        "- | a | b |\n  |---|---|\n  | c1 | d1 |\n",
        "1. | a | b |\n   |---|---|\n   | c1 | d1 |\n",
    ],
    ids=["quote", "bullet", "number"],
)
def test_a_table_in_a_quote_or_a_list_item_does_not_count(
    doc: Run, doc_tree: Path, block: str
) -> None:
    assert padded(doc, doc_tree, block) == 3


def test_an_underscore_or_star_does_not_make_a_different_word(doc: Run, doc_tree: Path) -> None:
    assert padded(doc, doc_tree, "_word_ word *word* word **word**\n") == 4


def test_a_bracketed_label_with_prose_after_it_is_not_a_definition(
    doc: Run, doc_tree: Path
) -> None:
    assert padded(doc, doc_tree, "[Note]: careful\n\n[x]: https://example.com/x\n") == 5


def test_crlf_line_endings_count_the_same(doc: Run, doc_tree: Path) -> None:
    (doc_tree / "d.md").write_bytes(HONEST.replace("\n", "\r\n").encode())
    assert count_of(doc) == 68
    assert doc("words", "d.md", "--max", "85")[0] == 0


def test_the_maximum_is_never_under_the_minimum_count(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "d.md", "one two three\n\nw1<br>w2<br>w3\n")
    assert doc("words", "d.md", "--min", "6")[0] == 0
    status, out = doc("words", "d.md", "--max", "5")
    assert (status, "has 6 words counting every visible word" in out) == (1, True)
    write(doc_tree, "d.md", "one two three\n\nx![a](b)y\n")
    assert doc("words", "d.md", "--min", "5")[0] == 0
    assert doc("words", "d.md", "--max", "4")[0] == 1


def test_a_link_title_is_not_a_visible_word(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "d.md", 'one [a](<dest> "some title words") two\n')
    assert doc("words", "d.md", "--max", "3")[0] == 0
