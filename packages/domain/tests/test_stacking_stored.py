import pytest

from relay_domain.stacking import MilestoneRecord, MilestoneState

COMMIT = "3" * 40
CHECK = (
    '{"check_id":"tests","version":1,"adapter":"command","outcome":"OUTCOME","commit":"'
    + COMMIT
    + '","argv":[],"exit_status":null,"detail":"","output":null,"output_sha256":null,'
    '"held_out":false}'
)
FACTS = f'"head":"{"1" * 40}","base":"{"2" * 40}","merged_head":"{COMMIT}"'
NO_FACTS = '"head":null,"base":null,"merged_head":null'
PULL = (
    '"branch":"relay/core","pull_request":{"number":7,"url":"https://github.com/OWNER/REPO/pull/7"}'
)
NO_PULL = '"branch":null,"pull_request":null'
AT = '"2026-11-25T12:00:00Z"'
RECORD = (
    '{"schema_version":"1.0","run_id":"run-0001","milestone_id":"core","state":"STATE",'
    '"version":0,"updated_at":"2026-11-25T12:00:00Z",FACTS,"checks":CHECKS,PULL,'
    '"merged_at":MERGED,"problem":PROBLEM}'
)


def stored(state: str, facts: str, checks: str, pull: str, merged: str, problem: str) -> str:
    text = RECORD.replace("STATE", state).replace("FACTS", facts).replace("CHECKS", checks)
    return text.replace("PULL", pull).replace("MERGED", merged).replace("PROBLEM", problem)


PASSED = "[" + CHECK.replace("OUTCOME", "passed") + "]"
FAILED = "[" + CHECK.replace("OUTCOME", "failed") + "]"

STORED = {
    "pending": stored("pending", NO_FACTS, "[]", NO_PULL, "null", "null"),
    "built": stored("built", FACTS, "[]", NO_PULL, "null", "null"),
    "checked": stored("checked", FACTS, PASSED, NO_PULL, "null", "null"),
    "published": stored("published", FACTS, PASSED, PULL, "null", "null"),
    "merged": stored("merged", FACTS, PASSED, PULL, AT, "null"),
    "failed": stored("failed", FACTS, FAILED, NO_PULL, "null", '"the tests failed"'),
}


def test_a_stored_record_for_every_state_covers_the_whole_table() -> None:
    assert set(STORED) == {state.value for state in MilestoneState}


@pytest.mark.parametrize("state", sorted(STORED))
def test_a_record_written_under_the_old_rules_still_loads(state: str) -> None:
    record = MilestoneRecord.model_validate_json(STORED[state])
    assert record.state.value == state
    assert MilestoneRecord.model_validate_json(record.model_dump_json()) == record
