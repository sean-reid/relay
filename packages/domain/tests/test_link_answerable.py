from datetime import UTC, datetime

import pytest

from relay_domain.questions import (
    RUN_AS_WRITTEN,
    RUN_PLAN,
    STOP,
    TRY_AGAIN,
    AskedQuestion,
    Asker,
    Question,
    QuestionKind,
    raised,
)

WORKER, CONTROLLER = Asker.WORKER, Asker.CONTROLLER
K = QuestionKind


def make(kind: QuestionKind, choices: tuple[str, ...], by: Asker) -> Question:
    return raised(
        AskedQuestion(kind=kind, text="Which?", choices=choices[:6]),
        run_id="run-12345678",
        task_id="api",
        attempt_id="api-1",
        number=1,
        position=1,
        asked_by=by,
        at=datetime(2026, 12, 1, tzinfo=UTC),
    )


CASES = [
    ("worker conflict", K.CONFLICT, ("A", "B", STOP), WORKER, True),
    ("worker dependency", K.DEPENDENCY, ("A", "B"), WORKER, True),
    ("worker other", K.OTHER, ("A", STOP), WORKER, True),
    ("worker scope", K.SCOPE, ("A", "B"), WORKER, False),
    ("worker budget", K.BUDGET, ("A", "B"), WORKER, False),
    ("worker stuck", K.STUCK, ("A", "B"), WORKER, False),
    ("worker without choices", K.CONFLICT, (), WORKER, False),
    ("worker with only stop", K.CONFLICT, (STOP,), WORKER, False),
    ("worker offering the plan", K.OTHER, (RUN_PLAN, "B"), WORKER, False),
    ("worker offering as written", K.OTHER, (RUN_AS_WRITTEN, "B"), WORKER, False),
    (
        "worker fullwidth plan",
        K.OTHER,
        ("\uff32\uff55\uff4e\u3000\uff54\uff48\uff45\u3000\uff50\uff4c\uff41\uff4e", "B"),
        WORKER,
        False,
    ),
    ("worker plan with inner spaces", K.OTHER, ("Run  the\tplan", "B"), WORKER, False),
    ("worker try again", K.CONFLICT, (TRY_AGAIN, STOP), WORKER, True),
    ("worker plan with trailing space", K.OTHER, ("Run the plan ", "B"), WORKER, False),
    ("worker plan with zero-width space", K.OTHER, ("Run\u200b the plan", "B"), WORKER, False),
    ("worker plan in lower case", K.OTHER, ("run the plan", "B"), WORKER, False),
    ("stuck task", K.STUCK, (TRY_AGAIN, STOP), CONTROLLER, True),
    ("blocked task", K.OTHER, (TRY_AGAIN, STOP), CONTROLLER, True),
    ("kept candidate", K.OTHER, (TRY_AGAIN, STOP), CONTROLLER, True),
    ("split plan", K.OTHER, (RUN_PLAN, RUN_AS_WRITTEN, STOP), CONTROLLER, False),
    ("split as written only", K.OTHER, (RUN_AS_WRITTEN, STOP), CONTROLLER, False),
    ("controller scope approval", K.SCOPE, ("Approve", "Decline", STOP), CONTROLLER, False),
    ("controller budget approval", K.BUDGET, ("Approve", "Decline", STOP), CONTROLLER, False),
    ("controller summary", K.OTHER, (STOP,), CONTROLLER, False),
    (
        "controller try again with another",
        K.OTHER,
        (TRY_AGAIN, "Raise it", STOP),
        CONTROLLER,
        False,
    ),
]


@pytest.mark.parametrize(
    ("name", "kind", "choices", "by", "allowed"), CASES, ids=[c[0] for c in CASES]
)
def test_a_link_answers_only_what_may_spend_no_more_than_an_attempt(
    name: str, kind: QuestionKind, choices: tuple[str, ...], by: Asker, allowed: bool
) -> None:
    from relay_domain.questions import link_answerable

    assert link_answerable(make(kind, choices, by)) is allowed
