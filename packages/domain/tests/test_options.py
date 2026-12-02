import json
from pathlib import Path
from typing import Any

import pytest

from relay_domain.options import lift_options, lifted
from relay_domain.questions import AskedQuestion, QuestionKind

CASES: list[dict[str, Any]] = json.loads(
    (Path(__file__).parents[3] / "fixtures" / "question-options.json").read_text()
)["cases"]


def asked(text: str, *choices: str) -> AskedQuestion:
    return AskedQuestion(kind=QuestionKind.CONFLICT, text=text, choices=choices)


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_each_shared_case_lifts_as_the_fixture_says(case: dict[str, Any]) -> None:
    assert lift_options(case["text"]) == (case["lifted"], tuple(case["choices"]))


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_lifting_twice_changes_nothing(case: dict[str, Any]) -> None:
    text, choices = lift_options(case["text"])
    assert lift_options(text) == (text, choices)


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_a_lift_loses_no_word_and_every_choice_fits_the_contract(case: dict[str, Any]) -> None:
    text, choices = lift_options(case["text"])
    assert text.split() == case["text"].split()
    assert len(choices) <= 6
    assert all(1 <= len(choice) <= 80 for choice in choices)
    assert all(choice == choice.strip() for choice in choices)
    assert len(text) <= 4000


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_each_option_line_starts_with_its_label_and_has_no_inner_runs_of_whitespace(
    case: dict[str, Any],
) -> None:
    text, choices = lift_options(case["text"])
    lines = text.split("\n")
    for choice in choices:
        stem = choice.removesuffix("\u2026")
        (line,) = [line for line in lines if line.startswith(stem)]
        assert "  " not in line
        assert "\t" not in line


def test_a_question_with_options_in_its_text_is_stored_with_choices() -> None:
    case = CASES[0]
    result = lifted(asked(case["text"]))
    assert result.text == case["lifted"]
    assert result.choices == tuple(case["choices"])
    assert result.kind is QuestionKind.CONFLICT


def test_choices_already_present_are_left_alone() -> None:
    question = asked("Pick: (a) Keep it (b) Drop it", "Keep", "Drop")
    assert lifted(question) == question


def test_a_question_without_a_list_is_returned_as_it_was() -> None:
    question = asked("The check wants A and the brief wants B.")
    assert lifted(question) is question
