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
    assert doc("words", "d.md", "--min", "68", "--max", "68")[0] == 0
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
