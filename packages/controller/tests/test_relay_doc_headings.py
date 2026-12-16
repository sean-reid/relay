from pathlib import Path

import pytest
from doc_support import Run, write
from doc_support import doc as doc
from doc_support import doc_tree as doc_tree

GUIDE = """# Guide

Intro words here.

## Install

Run the thing.

```sh
# Not A Heading
```

## Usage ##

Use it well.

### Details

Fine print.

## Install
"""


def test_every_required_heading_present_passes(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "guide.md", GUIDE)
    status, out = doc("sections", "guide.md", "--require", "Guide", "--require", "Usage")
    assert (status, out.startswith("OK sections")) == (0, True)


def test_a_missing_heading_is_one_failure_line(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "guide.md", GUIDE)
    status, out = doc("sections", "guide.md", "--require", "Guide", "--require", "License")
    assert status == 1
    assert out.splitlines() == ["FAIL sections guide.md: missing heading 'License'"]


def test_a_heading_inside_a_code_fence_does_not_count(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "guide.md", GUIDE)
    status, out = doc("sections", "guide.md", "--require", "Not A Heading")
    assert status == 1
    assert "missing heading 'Not A Heading'" in out


def test_matching_is_exact_after_trimming(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "guide.md", "#   Padded Title   \n\n## Mixed Case\n")
    assert doc("sections", "guide.md", "--require", "Padded Title")[0] == 0
    assert doc("sections", "guide.md", "--require", "mixed case")[0] == 1
    assert doc("sections", "guide.md", "--require", "Mixed")[0] == 1


@pytest.mark.parametrize("text", ["#NoSpace\n", "    # indented four\n", "Title\n=====\n"])
def test_only_atx_headings_count(doc: Run, doc_tree: Path, text: str) -> None:
    write(doc_tree, "d.md", text)
    title = text.splitlines()[0].lstrip("# ").strip()
    assert doc("sections", "d.md", "--require", title)[0] == 1


def test_closing_hashes_are_not_part_of_the_title(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "d.md", "## Usage ##\n\n# C#\n")
    assert doc("sections", "d.md", "--require", "Usage", "--require", "C#")[0] == 0


def test_order_is_checked_only_when_asked(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "guide.md", GUIDE)
    assert (
        doc("sections", "guide.md", "--require", "Usage", "--require", "Install", "--order")[0] == 0
    )
    status, out = doc(
        "sections", "guide.md", "--require", "Details", "--require", "Guide", "--order"
    )
    assert status == 1
    assert out.splitlines() == ["FAIL sections guide.md: heading 'Guide' is out of order"]
    assert doc("sections", "guide.md", "--require", "Details", "--require", "Guide")[0] == 0


def test_a_duplicate_heading_satisfies_a_later_position(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "guide.md", GUIDE)
    status, _ = doc(
        "sections",
        "guide.md",
        *("--require", "Install", "--require", "Usage", "--require", "Install", "--order"),
    )
    assert status == 0


def test_a_missing_file_is_a_failure_not_a_usage_error(doc: Run) -> None:
    status, out = doc("sections", "nope.md", "--require", "Guide")
    assert (status, out) == (1, "FAIL sections nope.md: does not exist\n")


def test_binary_and_huge_files_are_refused(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "bin.md", b"# Guide\n\x00\x01\x02")
    status, out = doc("sections", "bin.md", "--require", "Guide")
    assert (status, "is not a text file" in out) == (1, True)
    write(doc_tree, "big.md", "# Guide\n" + "word " * (2 << 20))
    status, out = doc("sections", "big.md", "--require", "Guide")
    assert (status, "is larger than" in out) == (1, True)
    write(doc_tree, "long.md", "# Guide\n" + "x" * 200_000 + "\n")
    status, out = doc("sections", "long.md", "--require", "Guide")
    assert (status, "has a line over" in out) == (1, True)


def test_invalid_utf8_does_not_crash(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "d.md", b"# Guide \xff\xfe\n\n## Next\n")
    assert doc("sections", "d.md", "--require", "Next")[0] == 0


def test_a_path_outside_the_tree_is_refused(doc: Run, doc_tree: Path, tmp_path: Path) -> None:
    (tmp_path / "secret.md").write_text("# Guide\n")
    (doc_tree / "link.md").symlink_to(tmp_path / "secret.md")
    for name in ("../secret.md", str(tmp_path / "secret.md"), "link.md"):
        status, out = doc("sections", name, "--require", "Guide")
        assert (status, "is outside the tree" in out) == (1, True), name


def test_a_symlink_inside_the_tree_is_followed(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "real.md", "# Guide\n")
    (doc_tree / "alias.md").symlink_to("real.md")
    assert doc("sections", "alias.md", "--require", "Guide")[0] == 0


def test_hostile_titles_are_printed_on_one_clean_line(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "d.md", "# Guide\n")
    status, out = doc("sections", "d.md", "--require", "bad\nFAIL forged\x1b[31m" + "x" * 500)
    assert status == 1
    assert len(out.splitlines()) == 1
    assert out.startswith("FAIL sections d.md: ")
    assert "\x1b" not in out
    assert len(out) < 400


def test_a_usage_error_exits_two(doc: Run, capsys: pytest.CaptureFixture[str]) -> None:
    for args in (["sections", "d.md"], ["sections", "d.md", "--require", " "], ["nope"], []):
        with pytest.raises(SystemExit) as stopped:
            doc(*args)
        assert stopped.value.code == 2
    capsys.readouterr()


WORDS = "# Title\n\none two three\n\n## Part\n\nfour five six seven\n\n```\ncode words galore here\n```\n\n## Other\n\neight\n"


def test_the_whole_file_counts_prose_words_without_headings_or_fenced_code(
    doc: Run, doc_tree: Path
) -> None:
    write(doc_tree, "d.md", WORDS)
    assert doc("words", "d.md", "--min", "8", "--max", "11")[0] == 0
    status, out = doc("words", "d.md", "--min", "9")
    assert out == (
        "FAIL words d.md: d.md has 8 prose words, under the minimum 9"
        "; not counted as prose: 4 words in code blocks, comments, raw HTML and front matter,"
        " 3 heading words\n"
    )
    status, out = doc("words", "d.md", "--max", "10")
    assert (status, "has 11 words counting every visible word" in out) == (1, True)


def test_a_section_runs_to_the_next_heading_of_its_level_or_higher(
    doc: Run, doc_tree: Path
) -> None:
    write(doc_tree, "d.md", WORDS + "\n### Deep\n\nnine ten\n")
    assert doc("words", "d.md", "--section", "Part", "--min", "4", "--max", "4")[0] == 0
    assert doc("words", "d.md", "--section", "Other", "--min", "3", "--max", "4")[0] == 0
    assert doc("words", "d.md", "--section", "Title", "--min", "10", "--max", "13")[0] == 0


def test_a_missing_or_ambiguous_section_fails(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "d.md", "# A\n\none\n\n# A\n\ntwo\n")
    assert "no section titled 'B'" in doc("words", "d.md", "--section", "B", "--min", "1")[1]
    status, out = doc("words", "d.md", "--section", "A", "--min", "1")
    assert (status, "ambiguous" in out) == (1, True)


def test_markup_comments_and_link_targets_do_not_pad_the_count(doc: Run, doc_tree: Path) -> None:
    padding = " ".join(["hidden"] * 50)
    text = f"one <!-- {padding} --> two [three](https://example.com/{padding.replace(' ', '/')})\n"
    write(doc_tree, "d.md", text + "---\n- | ***\n<!-- unclosed " + padding)
    status, out = doc("words", "d.md", "--min", "3", "--max", "3")
    assert (status, out.startswith("OK")) == (0, True)


def test_words_needs_a_bound_and_min_not_over_max(doc: Run) -> None:
    for args in (["words", "d.md"], ["words", "d.md", "--min", "5", "--max", "2"]):
        with pytest.raises(SystemExit) as stopped:
            doc(*args)
        assert stopped.value.code == 2
