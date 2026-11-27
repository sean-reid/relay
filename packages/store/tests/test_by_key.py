from bundle_fixture import Bundle
from records_fixture import submit_run
from relay_store.records import Records


def test_by_key_returns_the_run_the_key_queued(records: Records, bundle: Bundle) -> None:
    run_id = submit_run(records, bundle, key="named")
    found = records.by_key("named")
    assert found is not None
    assert found.run_id == run_id


def test_by_key_is_none_for_a_key_that_queued_nothing(records: Records) -> None:
    assert records.by_key("never-used") is None
