import time
from pathlib import Path

import pytest
from doc_support import Run, write
from doc_support import doc as doc
from doc_support import doc_tree as doc_tree


def fails(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("FAIL")]


def test_relative_links_images_and_anchors_that_resolve_pass(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "docs/other.md", "# Other\n\n## What's new? (v2)\n")
    write(doc_tree, "docs/pic.png", b"\x89PNG")
    write(
        doc_tree,
        "README.md",
        "# Top\n\nSee [other](docs/other.md#whats-new-v2) and ![pic](docs/pic.png)\n"
        "and [up](#top) and [dir](docs/) and [encoded](docs/other%2Emd).\n",
    )
    status, out = doc("links", "README.md")
    assert (status, fails(out)) == (0, [])
    assert out.splitlines()[-1].startswith("OK links 5 links checked")


def test_a_missing_file_and_a_missing_anchor_each_fail_with_their_line(
    doc: Run, doc_tree: Path
) -> None:
    write(doc_tree, "other.md", "# Other\n")
    write(doc_tree, "a.md", "ok\n\n[gone](missing.md)\n[bad](other.md#nowhere)\n[self](#nope)\n")
    status, out = doc("links", "a.md")
    assert status == 1
    assert [line.split(": ")[0] for line in fails(out)] == [
        "FAIL links a.md:3",
        "FAIL links a.md:4",
        "FAIL links a.md:5",
    ]
    assert "has no such file" in out
    assert "has no heading or anchor 'nowhere'" in out


def test_duplicate_headings_get_numbered_anchors(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "d.md", "# Dup\n\n# Dup\n\n[a](#dup) [b](#dup-1) [c](#dup-2)\n")
    status, out = doc("links", "d.md")
    assert (status, len(fails(out))) == (1, 1)
    assert "'dup-2'" in out


def test_explicit_html_anchors_count(doc: Run, doc_tree: Path) -> None:
    write(
        doc_tree, "d.md", '<a name="here"></a>\n\n<a id="there">x</a>\n\n[a](#here) [b](#there)\n'
    )
    assert doc("links", "d.md")[0] == 0


def test_a_heading_inside_a_fence_is_not_an_anchor_and_a_link_inside_one_is_ignored(
    doc: Run, doc_tree: Path
) -> None:
    write(
        doc_tree, "d.md", "```\n# Hidden\n[x](missing.md)\n```\n\n[a](#hidden)\n`[y](missing.md)`\n"
    )
    status, out = doc("links", "d.md")
    assert status == 1
    assert [line.split(": ")[0] for line in fails(out)] == ["FAIL links d.md:6"]


def test_a_link_that_leaves_the_tree_fails(doc: Run, doc_tree: Path, tmp_path: Path) -> None:
    (tmp_path / "outside.md").write_text("# Out\n")
    (doc_tree / "sneak.md").symlink_to(tmp_path / "outside.md")
    write(
        doc_tree,
        "a.md",
        "[1](../outside.md) [2](sneak.md) [3](docs/../../outside.md) [4](/etc/passwd)\n",
    )
    status, out = doc("links", "a.md")
    assert status == 1
    assert len(fails(out)) == 4
    assert out.count("is outside the tree") == 3


def test_an_anchor_into_a_symlink_that_leaves_the_tree_is_not_read(
    doc: Run, doc_tree: Path, tmp_path: Path
) -> None:
    (tmp_path / "outside.md").write_text("# Out\n")
    (doc_tree / "sneak.md").symlink_to(tmp_path / "outside.md")
    write(doc_tree, "a.md", "[x](sneak.md#out)\n")
    status, out = doc("links", "a.md")
    assert (status, "is outside the tree" in out) == (1, True)


def test_external_links_are_listed_and_never_fail(doc: Run, doc_tree: Path) -> None:
    write(
        doc_tree,
        "a.md",
        "[w](https://example.invalid/x) <https://example.invalid/y> [m](mailto:a@b.c) [p](//cdn.invalid/z)\n"
        "[ref]: https://example.invalid/ref\n\n[r][ref]\n",
    )
    status, out = doc("links", "a.md")
    assert status == 0
    unchecked = [line for line in out.splitlines() if line.startswith("UNCHECKED")]
    assert len(unchecked) == 5
    assert "UNCHECKED links a.md:1: https://example.invalid/x" in unchecked


@pytest.mark.parametrize(
    "scheme", ["file:///etc/passwd", "javascript:alert(1)", "data:text/plain,hi"]
)
def test_other_schemes_fail(doc: Run, doc_tree: Path, scheme: str) -> None:
    write(doc_tree, "a.md", f"[x]({scheme})\n")
    status, out = doc("links", "a.md")
    assert (status, "unsupported link scheme" in out) == (1, True)


def test_reference_links_must_be_defined_and_their_targets_resolve(
    doc: Run, doc_tree: Path
) -> None:
    write(doc_tree, "other.md", "# Other\n")
    text = "[a][one] [Two Words][] [c][nope]\n\n[one]: other.md\n[two  words]: missing.md#x\n"
    write(doc_tree, "a.md", text)
    status, out = doc("links", "a.md")
    assert status == 1
    assert "reference [nope] is not defined" in out
    assert "link 'missing.md#x' has no such file" in out
    assert len(fails(out)) == 2


def test_an_empty_destination_fails(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "a.md", "[x]()\n[y](<>)\n")
    status, out = doc("links", "a.md")
    assert (status, out.count("empty link destination")) == (1, 2)


def test_several_files_and_a_missing_one(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "a.md", "[b](b.md)\n")
    write(doc_tree, "b.md", "[a](a.md)\n")
    assert doc("links", "a.md", "b.md")[0] == 0
    status, out = doc("links", "a.md", "c.md")
    assert (status, fails(out)) == (1, ["FAIL links c.md: does not exist"])


def test_an_anchor_in_a_non_markdown_target_fails_and_a_binary_one_is_refused(
    doc: Run, doc_tree: Path
) -> None:
    write(doc_tree, "code.py", "# a comment\n")
    write(doc_tree, "blob.md", b"\x00\x00")
    write(doc_tree, "a.md", "[x](code.py#L1) [y](blob.md#a)\n")
    status, out = doc("links", "a.md")
    assert (status, len(fails(out))) == (1, 2)
    assert "is not a text file" in out


def test_a_very_long_hostile_line_does_not_hang(doc: Run, doc_tree: Path) -> None:
    for name, line in {
        "brackets.md": "[" * 90_000,
        "parens.md": "](" * 45_000,
        "ticks.md": "`" * 90_000,
        "mixed.md": "[a][" * 20_000,
        "anchors.md": "<a " * 30_000,
    }.items():
        write(doc_tree, name, line + "\n")
        started = time.monotonic()
        status, out = doc("links", name)
        assert time.monotonic() - started < 10, name
        assert status in (0, 1), out


def test_a_tree_of_many_linked_files_stops_at_the_cap(doc: Run, doc_tree: Path) -> None:
    for n in range(260):
        write(doc_tree, f"f{n}.md", f"# F{n}\n")
    write(doc_tree, "a.md", "".join(f"[x](f{n}.md#f{n})\n" for n in range(260)))
    status, out = doc("links", "a.md")
    assert status == 1
    assert "more than 200 files to read" in out


def test_failures_past_the_cap_are_summarised(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "a.md", "".join(f"[x](m{n}.md)\n" for n in range(80)))
    status, out = doc("links", "a.md")
    lines = out.splitlines()
    assert (status, len(lines)) == (1, 51)
    assert lines[-1] == "FAIL links -: 30 more failures not shown"


def test_a_destination_with_balanced_parentheses_is_checked(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "a_(b).md", "# B\n")
    write(doc_tree, "a.md", "[ok](a_(b).md) [gone](c_(d).md)\n")
    status, out = doc("links", "a.md")
    assert status == 1
    assert fails(out) == ["FAIL links a.md:1: link 'c_(d).md' has no such file"]
