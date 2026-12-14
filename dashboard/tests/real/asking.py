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
            choices=("Follow the tests", "Follow the brief", "Accept both forms"),
        ),
    ),
)
WORKER_ASKS_DEFAULT = Step(
    status=ResultStatus.BLOCKED,
    summary="the brief and the protected tests disagree",
    questions=(
        AskedQuestion(
            kind=QuestionKind.CONFLICT,
            text="The brief allows P1W2D and two protected tests reject it. Which should hold?",
            choices=("Follow the tests", "Follow the brief"),
            default_choice="Follow the tests",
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
INLINE_TEXT = (
    "I compiled the file and lean reports that the theorem as stated cannot be proved: the "
    "hypothesis h0 is satisfied by the zero function, and for it the conclusion fails at n = 2, "
    "so no proof of this statement exists. The brief says to leave the statement exactly as "
    "written, and the check requires a proof with no sorry, so the two cannot both hold. I tried "
    "induction on n, a case split on h0, and the simplifier with every lemma the file imports, "
    "and each attempt ends at the same goal, which is false for the zero function. I also "
    "searched the library for a lemma that would let me weaken h0 without touching the "
    "statement, and the closest one needs a hypothesis the file does not have. The build log "
    "and the failing goal are in the attempt's evidence. "
    "Options: (a) Confirm the statement should stay as written. I would keep looking for a "
    "proof and report back if I find none within the budget. (b) Supply a different or weaker "
    "statement. I would prove that one instead, and the file's statement would change. "
    "(c) Point me to a known formal proof of the original. I would adapt it and compile it here."
)
WORKER_ASKS_INLINE = Step(
    status=ResultStatus.BLOCKED,
    summary="the statement cannot be proved as written",
    questions=(AskedQuestion(kind=QuestionKind.CONFLICT, text=INLINE_TEXT),),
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
                    AskedQuestion(
                        kind=QuestionKind.OTHER,
                        text=f"Question number {number}?",
                        choices=("Yes", "No"),
                    )
                    for number in range(1, 11)
                ),
            ),
        ),
    }
)
