"""One suite over both backends: the file store, and DynamoDB Local with S3 on RustFS."""

from datetime import datetime, timedelta
from typing import NamedTuple
from uuid import UUID, uuid4

import pytest

from bundle_fixture import Bundle
from records_fixture import OWNER, T0
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_store import dynamo, local
from relay_store.errors import IdempotencyConflictError, InvalidCursorError, UnknownRunError
from relay_store.inputs import Inputs
from relay_store.records import (
    LIST_LIMIT_MAX,
    Records,
    Submission,
    encode_cursor,
    every_run,
    resolve,
    sort_key,
)


class Stores(NamedTuple):
    records: Records
    inputs: Inputs


@pytest.fixture(params=["file", "cloud"])
def stores(request: pytest.FixtureRequest) -> Stores:
    if request.param == "file":
        files: local.LocalStore = request.getfixturevalue("store")
        return Stores(files, files)
    return Stores(request.getfixturevalue("dynamo"), request.getfixturevalue("s3"))


def submit(stores: Stores, bundle: Bundle, key: str = "key-1", at: datetime = T0) -> Submission:
    content = bundle.store_in(stores.inputs)
    index, manifest = stores.inputs.index(content), stores.inputs.manifest(content)
    return stores.records.submit(index, manifest, key, OWNER, at)


def many(stores: Stores, bundle: Bundle, count: int) -> list[RunRecord]:
    """Runs submitted in a shuffled time order, two of them at the same instant."""
    minutes = [3, 1, 4, 1, 5, 9, 2][:count]
    return [
        submit(stores, bundle, f"key-{number}", T0 + timedelta(minutes=minute)).run
        for number, minute in enumerate(minutes)
    ]


def test_a_submission_queues_a_run_that_is_read_back(stores: Stores, bundle: Bundle) -> None:
    submission = submit(stores, bundle)
    assert submission.created
    assert stores.records.run(submission.run.run_id) == submission.run
    assert stores.records.existing("key-1", submission.run.input_revision) == submission.run


def test_the_same_key_and_content_return_the_first_run_without_creating(
    stores: Stores, bundle: Bundle
) -> None:
    first = submit(stores, bundle)
    again = submit(stores, bundle, at=T0 + timedelta(hours=1))
    assert not again.created
    assert again.run == first.run
    assert [run.run_id for run in every_run(stores.records)] == [first.run.run_id]


def test_the_same_key_with_other_content_is_a_conflict(stores: Stores, bundle: Bundle) -> None:
    first = submit(stores, bundle)
    bundle.files["brief.md"] += b"\nOne more requirement.\n"
    with pytest.raises(IdempotencyConflictError, match=first.run.run_id):
        submit(stores, bundle)
    changed = bundle.store_in(stores.inputs)
    with pytest.raises(IdempotencyConflictError):
        stores.records.existing("key-1", changed)


def test_run_takes_a_full_id_and_refuses_a_prefix(stores: Stores, bundle: Bundle) -> None:
    run = submit(stores, bundle).run
    with pytest.raises(UnknownRunError):
        stores.records.run(run.run_id[:8])
    with pytest.raises(UnknownRunError):
        stores.records.run("../runs")


def test_runs_come_newest_first_across_pages(stores: Stores, bundle: Bundle) -> None:
    made = many(stores, bundle, 7)
    expected = [run.run_id for run in sorted(made, key=sort_key, reverse=True)]

    seen: list[str] = []
    before = None
    pages = 0
    while True:
        page = stores.records.runs(3, before)
        pages += 1
        assert len(page.runs) <= 3
        seen += [run.run_id for run in page.runs]
        if page.next is None:
            break
        assert len(page.runs) == 3
        before = page.next
    assert (seen, pages) == (expected, 3)


def test_a_page_that_ends_exactly_at_the_last_run_has_no_next(
    stores: Stores, bundle: Bundle
) -> None:
    many(stores, bundle, 4)
    page = stores.records.runs(4)
    assert (len(page.runs), page.next) == (4, None)
    assert stores.records.runs(LIST_LIMIT_MAX).next is None


def test_no_runs_is_an_empty_last_page(stores: Stores) -> None:
    page = stores.records.runs()
    assert (page.runs, page.next) == ((), None)


@pytest.mark.parametrize("limit", [0, -1, LIST_LIMIT_MAX + 1])
def test_a_limit_outside_the_allowed_range_is_refused(stores: Stores, limit: int) -> None:
    with pytest.raises(ValueError, match="limit is 1 to"):
        stores.records.runs(limit)


@pytest.mark.parametrize(
    "cursor", ["", "not base64!", encode_cursor({"zz": "x"}), encode_cursor({})]
)
def test_a_cursor_the_store_did_not_give_out_is_refused(stores: Stores, cursor: str) -> None:
    with pytest.raises(InvalidCursorError):
        stores.records.runs(2, cursor)


def _forged_positions(stores: Stores, run_id: str) -> list[str]:
    other = "11111111-2222-4333-8444-555555555555"
    stamp = "2026-11-25T12:00:00.000000Z"
    if isinstance(stores.records, local.LocalStore):
        return [
            encode_cursor({"k": "../../etc/passwd"}),
            encode_cursor({"k": f"{stamp}#../x"}),
            encode_cursor({"k": "x"}),
        ]
    good = {"pk": f"RUN#{run_id}", "sk": "RUN", "gsi1pk": "RUNS", "gsi1sk": f"{stamp}#{run_id}"}
    return [
        encode_cursor({**good, "gsi1pk": "OTHER"}),
        encode_cursor({**good, "pk": f"KEY#{run_id}"}),
        encode_cursor({**good, "sk": "EVENT#0000000000"}),
        encode_cursor({**good, "gsi1sk": f"{stamp}#{other}"}),
        encode_cursor({**good, "gsi1sk": "not a position"}),
    ]


def test_a_well_formed_cursor_with_a_forged_position_is_refused(
    stores: Stores, bundle: Bundle
) -> None:
    run = submit(stores, bundle).run
    for cursor in _forged_positions(stores, run.run_id):
        with pytest.raises(InvalidCursorError):
            stores.records.runs(2, cursor)


def test_a_moved_run_keeps_its_place_in_the_listing(stores: Stores, bundle: Bundle) -> None:
    made = many(stores, bundle, 3)
    oldest = min(made, key=sort_key)
    moved = stores.records.advance(
        oldest,
        RunState.RUNNING,
        actor=OWNER,
        at=T0 + timedelta(days=1),
        rationale="capacity is free",
    )
    listed = stores.records.runs(10).runs
    assert [run.run_id for run in listed] == [
        run.run_id for run in sorted(made, key=sort_key, reverse=True)
    ]
    assert moved in listed


class TestResolve:
    def test_an_exact_id_wins(self, stores: Stores, bundle: Bundle) -> None:
        run = submit(stores, bundle).run
        assert resolve(stores.records, run.run_id) == run.run_id

    def test_a_unique_prefix_of_eight_characters_resolves(
        self, stores: Stores, bundle: Bundle
    ) -> None:
        made = many(stores, bundle, 3)
        for run in made:
            assert resolve(stores.records, run.run_id[:8]) == run.run_id
            assert resolve(stores.records, run.run_id[:13]) == run.run_id

    def test_a_prefix_shorter_than_eight_is_not_looked_up(
        self, stores: Stores, bundle: Bundle
    ) -> None:
        run = submit(stores, bundle).run
        with pytest.raises(UnknownRunError, match="first 8 or more"):
            resolve(stores.records, run.run_id[:7])

    def test_a_prefix_two_runs_share_names_both(
        self, stores: Stores, bundle: Bundle, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def shared() -> UUID:
            return UUID("abcdef01" + uuid4().hex[8:])

        monkeypatch.setattr(local, "uuid4", shared)
        monkeypatch.setattr(dynamo, "uuid4", shared)
        runs = [submit(stores, bundle, f"key-{number}").run for number in (1, 2)]
        with pytest.raises(UnknownRunError, match="matches 2 runs") as raised:
            resolve(stores.records, "abcdef01")
        assert all(run.run_id in str(raised.value) for run in runs)
        longer = runs[0].run_id[:12]
        if runs[1].run_id.startswith(longer):
            pytest.skip("the two ids happen to share 12 characters")
        assert resolve(stores.records, longer) == runs[0].run_id

    def test_a_prefix_outside_hex_is_looked_up_like_any_other(
        self, stores: Stores, bundle: Bundle
    ) -> None:
        submit(stores, bundle)
        with pytest.raises(UnknownRunError) as raised:
            resolve(stores.records, "Zebra-Run-9")
        assert "give a full run id" not in str(raised.value)

    @pytest.mark.parametrize("reference", ["deadbeef", "0" * 8, "has space", ".."])
    def test_a_reference_that_names_nothing_is_unknown(
        self, stores: Stores, bundle: Bundle, reference: str
    ) -> None:
        submit(stores, bundle)
        with pytest.raises(UnknownRunError):
            resolve(stores.records, reference)

    def test_a_run_submitted_a_moment_ago_resolves_by_its_full_id(
        self, stores: Stores, bundle: Bundle
    ) -> None:
        run = submit(stores, bundle).run
        assert resolve(stores.records, run.run_id) == run.run_id
