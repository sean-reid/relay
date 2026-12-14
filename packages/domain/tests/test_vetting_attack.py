"""What the two proof attempts at a statement add up to, and what the record says of them."""

from decimal import Decimal

import pytest
from pydantic import ValidationError

from relay_domain.vetting import (
    ProofAttempt,
    StatementAttack,
    VettedStatement,
    attack_flags,
)


def attempt(outcome: str, turns: int = 0, lines: int = 0, cost: str = "0") -> ProofAttempt:
    return ProofAttempt.model_validate(
        {"outcome": outcome, "turns": turns, "proof_lines": lines, "spent_usd": cost}
    )


def statement(proof: ProofAttempt, negation: ProofAttempt) -> VettedStatement:
    return VettedStatement(
        task="t", evaluated=False, attack=StatementAttack(proof=proof, negation=negation)
    )


def test_a_proved_negation_outranks_a_proved_statement() -> None:
    both = StatementAttack(proof=attempt("proved", 2, 1), negation=attempt("proved", 5, 3))
    assert both.reading == "negation_proved"


@pytest.mark.parametrize(
    ("proof", "negation", "reading"),
    [
        ("proved", "not_proved", "proved"),
        ("proved", "not_stated", "proved"),
        ("not_proved", "not_proved", "neither"),
        ("not_proved", "not_stated", "neither"),
        ("not_tried", "not_tried", "not_tried"),
    ],
)
def test_the_reading_follows_the_outcomes(proof: str, negation: str, reading: str) -> None:
    found = StatementAttack(proof=attempt(proof), negation=attempt(negation))
    assert found.reading == reading


def test_spend_adds_both_attempts() -> None:
    found = StatementAttack(
        proof=attempt("not_proved", 3, 0, "0.04"), negation=attempt("proved", 4, 2, "0.03")
    )
    assert found.spent_usd == Decimal("0.07")


def test_only_a_proved_attempt_has_a_proof_length() -> None:
    with pytest.raises(ValidationError, match="only a proved attempt"):
        attempt("not_proved", 3, 2)


def test_an_attempt_that_never_ran_cost_nothing() -> None:
    with pytest.raises(ValidationError, match="took no turns"):
        attempt("not_stated", 2)


def test_the_flags_name_what_was_found() -> None:
    false = attack_flags(statement(attempt("not_proved"), attempt("proved", 5, 3)))
    assert false == [
        "task t: a cheap model proved the negation in 5 turns, so the statement is false as written"
    ]
    trivial = attack_flags(statement(attempt("proved", 2, 1), attempt("not_proved")))
    assert trivial == [
        "task t: a cheap model proved the statement in 2 turns, so it may be trivial or vacuous"
    ]
    unstated = attack_flags(statement(attempt("not_proved"), attempt("not_stated")))
    assert unstated == ["task t: could not state the negation, so it was not tried"]
    assert attack_flags(statement(attempt("not_proved"), attempt("not_proved"))) == []
