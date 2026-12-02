from relay_domain.conventional import ChangeType
from relay_publish import flagging, pulltext, stacktext
from relay_publish.flagging import Flag
from relay_publish.stacktext import MilestoneText

FLAGS = [Flag(f"Change number {n}", f"Reason {n}") for n in range(1, 9)]


def test_no_flags_make_no_note() -> None:
    assert flagging.note([]) == []


def test_at_most_five_flags_are_listed_and_the_rest_are_counted() -> None:
    lines = flagging.note(FLAGS)
    assert lines[0] == flagging.HEADING
    assert lines[1:-1] == [f"- Change number {n} (Reason {n})" for n in range(1, 6)]
    assert lines[-1] == "and 3 more"


def test_each_part_is_cut_to_about_three_hundred_characters() -> None:
    long = "word " * 200
    (_, line) = flagging.note([Flag(long, long)])
    assert len(line) < 2 * flagging.MAX_FLAG_CHARS + 20
    assert line.count("\\.\\.\\.") == 2


def test_a_part_that_is_refused_is_not_shown() -> None:
    (_, line) = flagging.note([Flag("Co-authored-by: someone", "Reason")])
    assert line.startswith("- not shown")


def test_the_note_follows_the_summary_in_a_pull_request_entry() -> None:
    attempt = {
        "result": {
            "summary": "Add the flag.",
            "flagged": [{"summary": "Widen scope", "rationale": "It reads better"}],
        }
    }
    entry = pulltext._entry(attempt)
    assert entry.splitlines() == [
        "Add the flag\\.",
        "",
        flagging.HEADING,
        "- Widen scope (It reads better)",
    ]


def test_a_milestone_body_carries_the_note() -> None:
    milestone = MilestoneText("m1", "Add m1", ChangeType.FEAT, tuple(FLAGS))
    text = stacktext.milestone_body("0123456789abcdef", milestone)
    assert flagging.HEADING in text
    assert "and 3 more" in text
    plain = stacktext.milestone_body("0123456789abcdef", MilestoneText("m1", "Add m1"))
    assert flagging.HEADING not in plain
