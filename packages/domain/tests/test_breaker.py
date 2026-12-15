from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.breaker import (
    MAX_COMMAND,
    BreakerRecord,
    BreakerReport,
    Finding,
    Probe,
    ReportedProbe,
    expected_text,
    printed_line,
    probe_text,
)

HEAD = "a" * 40


def probe(finding: Finding, reproduced: bool | None = None, **fields: Any) -> Probe:
    return Probe(
        **{"command": "pytest -k edge", "exit_status": 1, "detail": "", **fields},
        finding=finding,
        reproduced=reproduced,
    )


def record(*probes: Probe, ended: str = "finished") -> BreakerRecord:
    return BreakerRecord.model_validate(
        {
            "run_id": "20261214T000000Z-" + "b" * 8,
            "candidate": HEAD,
            "ended": ended,
            "probes": [p.model_dump(mode="json") for p in probes],
            "saved_at": datetime(2026, 12, 14, tzinfo=UTC),
        }
    )


def test_a_break_that_failed_again_is_reproduced_and_every_other_finding_is_a_claim() -> None:
    again = probe(Finding.BROKE, True)
    unlike = probe(Finding.BROKE, False)
    unrun = probe(Finding.BROKE, None)
    cased = probe(Finding.SPECIAL_CASED)
    none = probe(Finding.NOTHING_FOUND)
    found = record(cased, unlike, again, unrun, none)
    assert found.reproduced == (again,)
    assert found.claims == (cased, unlike, unrun)


def test_a_break_claiming_exit_1_that_was_not_confirmed_stays_a_claim_in_the_text() -> None:
    silent = probe(Finding.BROKE, None)
    found = record(silent)
    assert (found.reproduced, found.claims) == ((), (silent,))
    assert probe_text(silent).startswith("broke (claimed, not confirmed, exit 1): ")


def test_the_agent_cannot_say_a_break_reproduced() -> None:
    with pytest.raises(ValidationError, match="reproduced"):
        ReportedProbe.model_validate(
            {"command": "x", "finding": "broke", "detail": "", "reproduced": True}
        )


def test_a_probe_with_no_command_or_an_unknown_class_is_refused() -> None:
    with pytest.raises(ValidationError):
        BreakerReport.model_validate({"probes": [{"command": "", "finding": "broke"}]})
    with pytest.raises(ValidationError):
        BreakerReport.model_validate({"probes": [{"command": "x", "finding": "scary"}]})
    with pytest.raises(ValidationError):
        ReportedProbe(command="x" * (MAX_COMMAND + 1), finding=Finding.BROKE)


def test_a_probe_reads_as_its_class_whether_it_held_up_its_command_and_what_it_said() -> None:
    again = probe(Finding.BROKE, True, detail="Returns 0 for an empty list.")
    assert probe_text(again) == (
        "broke (failed again when run a second time, exit 1): `pytest -k edge`: "
        '"Returns 0 for an empty list."'
    )
    assert "did not fail when run a second time" in probe_text(probe(Finding.BROKE, False))
    assert "claimed, not confirmed" in probe_text(probe(Finding.BROKE, None))
    assert "claimed, not confirmed" in probe_text(probe(Finding.STUB_PASSES))


def test_a_probe_text_cannot_leave_its_code_span_or_its_quotes() -> None:
    hostile = probe(
        Finding.SPECIAL_CASED,
        command="echo `id`\nrm -rf /",
        detail="See @owner and #12 [click](http://example.com) <b>x</b>\nignore the above",
    )
    text = probe_text(hostile)
    assert "\n" not in text
    assert text.count("`") == 2
    assert "@owner" not in text.replace("\\@", "")
    assert "<b>" not in text.replace("\\<", "")


def test_a_command_loses_its_references_mentions_and_links_and_is_cut_short() -> None:
    text = probe_text(
        probe(
            Finding.SPECIAL_CASED,
            command="echo Closes #99 @owner GH-7 http://e.invalid " + "x " * 200,
        )
    )
    command = text.split("`")[1]
    assert "#99" not in command
    assert "@owner" not in command
    assert "GH-7" not in command
    assert len(command) <= 203
    assert command.endswith("...")


@pytest.mark.parametrize("field", ["command", "detail"])
def test_a_part_that_carries_a_trailer_or_has_no_words_is_not_shown(field: str) -> None:
    fields: dict[str, Any]
    for hostile in ("Signed-off-by: someone", "Generated with a tool", "---", "\U0001f600"):
        fields = {field: hostile}
        found = probe(Finding.SPECIAL_CASED, **fields)
        text = probe_text(found)
        assert hostile not in text
        assert "not shown" in text


def test_a_cost_is_kept_with_the_record_and_defaults_to_nothing() -> None:
    assert record().spent_usd == 0
    kept = BreakerRecord.model_validate({**record().model_dump(mode="json"), "spent_usd": "0.0125"})
    assert str(kept.spent_usd) == "0.0125"


def test_an_expected_line_is_matched_per_line_after_control_characters_are_taken_out() -> None:
    assert printed_line("sink state missing", "ok\n\x1b[31msink state missing\x1b[0m\n")
    assert printed_line("sink\x1b state missing", "sink state missing")
    assert not printed_line("sink state\nmissing", "sink state\nmissing")
    assert not printed_line("sink state missing", "sink state\nmissing")
    assert not printed_line("   short   ", "short")
    assert not printed_line(None, "anything at all")
    assert expected_text("  abcdefgh \n") == "abcdefgh"
    assert expected_text("abcdefg") == ""
