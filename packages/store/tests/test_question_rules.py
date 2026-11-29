import pytest
from pydantic import TypeAdapter, ValidationError

from relay_domain.questions import QuestionId, question_id
from relay_store.question_rules import QUESTION_ID

DOMAIN = TypeAdapter(QuestionId)


@pytest.mark.parametrize(
    "minted",
    [
        question_id("api", 1, 1),
        question_id("a", 12, 99),
        question_id("x" * 60, 123456789, 99),
        question_id("0-task", 1, 1),
    ],
)
def test_every_id_the_domain_mints_is_one_the_store_accepts(minted: str) -> None:
    DOMAIN.validate_python(minted)
    assert QUESTION_ID.fullmatch(minted)


@pytest.mark.parametrize(
    "refused",
    ["", "-a", "A-1", "a b", "a/b", "a\x00b", "a\n", "x" * 81, "é", "a_b", "../x"],
)
def test_an_id_the_domain_refuses_is_one_the_store_refuses(refused: str) -> None:
    with pytest.raises(ValidationError):
        DOMAIN.validate_python(refused)
    assert QUESTION_ID.fullmatch(refused) is None


def test_the_longest_id_is_80_characters_in_both() -> None:
    longest = "a" * 80
    DOMAIN.validate_python(longest)
    assert QUESTION_ID.fullmatch(longest)
