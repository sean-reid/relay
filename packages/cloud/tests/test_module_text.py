"""How an answer is written into the block, and which answers the questions let through."""

import pytest

from relay_cloud import module_block, prompts
from relay_cloud.errors import CloudError

BACKSLASH = "\\"


@pytest.mark.parametrize(
    ("value", "written"),
    [
        ('say "hi"', '"say ' + BACKSLASH + '"hi' + BACKSLASH + '""'),
        ("back" + BACKSLASH + "slash", '"back' + BACKSLASH * 2 + 'slash"'),
        ("${x}", '"$${x}"'),
        ("%{x}", '"%%{x}"'),
        ("$${x}", '"$$${x}"'),
        ("a\nb\tc\rd", '"a' + BACKSLASH + "nb" + BACKSLASH + "tc" + BACKSLASH + 'rd"'),
        ("café", '"caf' + BACKSLASH + 'u00E9"'),
        ("\U0001f600", '"' + BACKSLASH + 'U0001F600"'),
        ("\x00\x7f", '"' + BACKSLASH + "u0000" + BACKSLASH + 'u007F"'),
        ("50% of $5", '"50% of $5"'),
    ],
)
def test_a_string_is_written_so_that_hcl_reads_back_what_it_was(value: str, written: str) -> None:
    assert module_block._text(value) == written


@pytest.mark.parametrize("address", ["a@b.co\n", "a b@c.de", "a@b", "@b.co", "a@@b.co"])
def test_an_address_that_cannot_be_one_is_refused_including_a_trailing_line_break(
    address: str,
) -> None:
    assert prompts.EMAIL.match(address) is None


def test_an_address_with_the_characters_hcl_reads_specially_is_still_an_address() -> None:
    odd = 'o"w${x}%{y}' + BACKSLASH + "né\U0001f600@example.com"
    assert prompts.EMAIL.match(odd)


def test_half_of_a_pair_cannot_be_written_or_typed_as_an_address() -> None:
    lone = "a" + chr(0xD800)
    with pytest.raises(CloudError, match="half of a pair"):
        module_block._text(lone)
    assert prompts.EMAIL.match(lone + "@example.com") is None
