from relay_domain.conventional import ChangeType
from relay_publish import flagging, stacktext
from relay_publish.flagging import Flag
from relay_publish.stacktext import MilestoneText

FLAGS = [Flag(f"Change number {n}", f"Reason {n}", "parser") for n in range(1, 31)]


def test_no_flags_make_no_sentences() -> None:
    assert flagging.sentences([]) == []


def test_each_flag_is_one_sentence_naming_its_task() -> None:
    assert flagging.sentences(FLAGS[:2]) == [
        "On task parser, the worker flagged a decision: Change number 1. Its reason: Reason 1.",
        "On task parser, the worker flagged a decision: Change number 2. Its reason: Reason 2.",
    ]


def test_a_flag_with_no_task_does_not_name_one() -> None:
    (line,) = flagging.sentences([Flag("Widen the scope.", "It reads better")])
    assert line == "The worker flagged a decision: Widen the scope. Its reason: It reads better."


def test_at_most_twenty_are_written_and_the_rest_are_counted() -> None:
    lines = flagging.sentences(FLAGS)
    assert len(lines) == flagging.MAX_LISTED + 1
    assert lines[-1] == "10 more flagged decisions are in the full record."


def test_each_part_is_cut_to_about_three_hundred_characters() -> None:
    long = "word " * 200
    (line,) = flagging.sentences([Flag(long, long)])
    assert len(line) < 2 * flagging.MAX_FLAG_CHARS + 80
    assert line.count("...") == 2


def test_a_part_that_is_refused_is_not_shown() -> None:
    (line,) = flagging.sentences([Flag("Co-authored-by: someone", "Reason")])
    assert "decision: not shown. Its reason: Reason." in line


def test_text_is_escaped_only_where_markdown_acts_on_it() -> None:
    (line,) = flagging.sentences([Flag("Keep `a_b` in SpareColour.lean, see #12", "@owner agreed")])
    assert "Keep \\`a_b\\` in SpareColour.lean, see 12." in line
    assert "owner agreed." in line
    assert "@" not in line


def test_a_milestone_body_carries_the_sentences() -> None:
    milestone = MilestoneText("m1", "Add m1", ChangeType.FEAT, tuple(FLAGS))
    text = stacktext.milestone_body("0123456789abcdef", milestone)
    assert text.count("flagged a decision") == flagging.MAX_LISTED
    assert "10 more flagged decisions" in text
    plain = stacktext.milestone_body("0123456789abcdef", MilestoneText("m1", "Add m1"))
    assert "flagged" not in plain
