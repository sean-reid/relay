import pytest

from relay_domain.stacking import MilestoneRecord, MilestoneState

STORED = {
    "pending": (
        '{"schema_version":"1.0","run_id":"run-0001","milestone_id":"core","state":"pending",'
        '"version":0,"updated_at":"2026-11-25T12:00:00Z","head":null,"base":null,'
        '"merged_head":null,"checks":[],"branch":null,"pull_request":null,"merged_at":null,'
        '"problem":null}'
    ),
    "built": (
        '{"schema_version":"1.0","run_id":"run-0001","milestone_id":"core","state":"built",'
        '"version":0,"updated_at":"2026-11-25T12:00:00Z",'
        '"head":"1111111111111111111111111111111111111111",'
        '"base":"2222222222222222222222222222222222222222",'
        '"merged_head":"3333333333333333333333333333333333333333","checks":[],'
        '"branch":null,"pull_request":null,"merged_at":null,"problem":null}'
    ),
    "checked": (
        '{"schema_version":"1.0","run_id":"run-0001","milestone_id":"core","state":"checked",'
        '"version":0,"updated_at":"2026-11-25T12:00:00Z",'
        '"head":"1111111111111111111111111111111111111111",'
        '"base":"2222222222222222222222222222222222222222",'
        '"merged_head":"3333333333333333333333333333333333333333",'
        '"checks":[{"check_id":"tests","version":1,"adapter":"command","outcome":"passed",'
        '"commit":"3333333333333333333333333333333333333333","argv":[],"exit_status":null,'
        '"detail":"","output":null,"output_sha256":null,"held_out":false}],'
        '"branch":null,"pull_request":null,"merged_at":null,"problem":null}'
    ),
    "published": (
        '{"schema_version":"1.0","run_id":"run-0001","milestone_id":"core","state":"published",'
        '"version":0,"updated_at":"2026-11-25T12:00:00Z",'
        '"head":"1111111111111111111111111111111111111111",'
        '"base":"2222222222222222222222222222222222222222",'
        '"merged_head":"3333333333333333333333333333333333333333",'
        '"checks":[{"check_id":"tests","version":1,"adapter":"command","outcome":"passed",'
        '"commit":"3333333333333333333333333333333333333333","argv":[],"exit_status":null,'
        '"detail":"","output":null,"output_sha256":null,"held_out":false}],'
        '"branch":"relay/core","pull_request":{"number":7,'
        '"url":"https://github.com/OWNER/REPO/pull/7"},"merged_at":null,"problem":null}'
    ),
    "merged": (
        '{"schema_version":"1.0","run_id":"run-0001","milestone_id":"core","state":"merged",'
        '"version":0,"updated_at":"2026-11-25T12:00:00Z",'
        '"head":"1111111111111111111111111111111111111111",'
        '"base":"2222222222222222222222222222222222222222",'
        '"merged_head":"3333333333333333333333333333333333333333",'
        '"checks":[{"check_id":"tests","version":1,"adapter":"command","outcome":"passed",'
        '"commit":"3333333333333333333333333333333333333333","argv":[],"exit_status":null,'
        '"detail":"","output":null,"output_sha256":null,"held_out":false}],'
        '"branch":"relay/core","pull_request":{"number":7,'
        '"url":"https://github.com/OWNER/REPO/pull/7"},'
        '"merged_at":"2026-11-25T12:00:00Z","problem":null}'
    ),
    "failed": (
        '{"schema_version":"1.0","run_id":"run-0001","milestone_id":"core","state":"failed",'
        '"version":0,"updated_at":"2026-11-25T12:00:00Z",'
        '"head":"1111111111111111111111111111111111111111",'
        '"base":"2222222222222222222222222222222222222222",'
        '"merged_head":"3333333333333333333333333333333333333333",'
        '"checks":[{"check_id":"tests","version":1,"adapter":"command","outcome":"failed",'
        '"commit":"3333333333333333333333333333333333333333","argv":[],"exit_status":null,'
        '"detail":"","output":null,"output_sha256":null,"held_out":false}],'
        '"branch":null,"pull_request":null,"merged_at":null,"problem":"the tests failed"}'
    ),
}


def test_a_stored_record_for_every_state_covers_the_whole_table() -> None:
    assert set(STORED) == {state.value for state in MilestoneState}


@pytest.mark.parametrize("state", sorted(STORED))
def test_a_record_written_under_the_old_rules_still_loads(state: str) -> None:
    record = MilestoneRecord.model_validate_json(STORED[state])
    assert record.state.value == state
    assert MilestoneRecord.model_validate_json(record.model_dump_json()) == record
