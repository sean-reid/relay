"""The scripts that make the questions scenarios: each ends a step blocked, or fails the same way twice."""

from slice_support import GOOD

from relay_controller.scripted import Script, Step
from relay_domain.questions import AskedQuestion, QuestionKind
from relay_domain.results import ResultStatus

WORKER_ASKS = Step(
    status=ResultStatus.BLOCKED,
    summary="the brief and the protected tests disagree",
    questions=(
        AskedQuestion(
            kind=QuestionKind.CONFLICT,
            text=(
                "The brief says a duration may mix weeks with other units, but two protected "
                "tests reject P1W2D. Which should hold?"
            ),
            choices=("Follow the tests", "Follow the brief", "Cancel this task"),
        ),
    ),
)
WORKER_ASKS_PLAIN = Step(
    status=ResultStatus.BLOCKED,
    summary="the spec does not say",
    questions=(
        AskedQuestion(
            kind=QuestionKind.SCOPE,
            text="Should the parser accept lower-case unit letters, such as p1w?",
        ),
    ),
)
LONG_PARAGRAPH = (
    "The configuration loader reads three files in turn and the second one overrides the first "
    f"where they disagree, but the brief says the first wins. {'A' * 120} Which order should "
    "hold when the files disagree on a value that has no default? "
)
LONG_TEXT = (LONG_PARAGRAPH * 10)[:3000]
WORKER_ASKS_LONG = Step(
    status=ResultStatus.BLOCKED,
    summary="the order of the files is unclear",
    questions=(AskedQuestion(kind=QuestionKind.OTHER, text=LONG_TEXT, choices=("First wins",)),),
)
WRONG = Step(write={"src/api.txt": "nothing useful\n"}, summary="plain wording")
STUCK: Script = Script(tasks={**GOOD.tasks, "api": (WRONG, WRONG, *GOOD.tasks["api"])})
MANY: Script = Script(
    tasks={
        **GOOD.tasks,
        "api": (
            Step(
                status=ResultStatus.BLOCKED,
                summary="ten things are unclear",
                questions=tuple(
                    AskedQuestion(kind=QuestionKind.OTHER, text=f"Question number {number}?")
                    for number in range(1, 11)
                ),
            ),
        ),
    }
)
