"""GET /history/spend over the file store, through the real app and its guard."""

from collections.abc import Iterator
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from idp_fixture import FakeIdp
from local_api import local_api, local_app
from spend_history_fixture import finish

from api_server import call, serve
from bundle_fixture import Bundle
from relay_domain.estimate import SpentHistory
from relay_domain.states import TaskState
from relay_store.errors import StoreUnavailableError
from relay_store.evidence import FileEvidence, Found
from relay_store.scratch import Scratch


def queue(api: str, idp: FakeIdp, sha: str, number: int) -> str:
    response = call(
        api,
        idp,
        "POST",
        "/runs",
        json={"content_sha256": sha},
        headers={"Idempotency-Key": f"k{number}"},
    )
    assert response.status_code == 201, response.text
    return str(response.json()["run"]["run_id"])


def test_the_route_returns_finished_tasks_by_policy_and_kind_with_attempts_and_tiers_summed(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle
) -> None:
    with local_api(tmp_path / "store", idp) as (api, backend, store):
        sha = bundle.store_in(store)
        first, second, third = (queue(api, idp, sha, number) for number in range(3))
        finish(backend, first, "rust-implementation", ["0.10", "0.15"])
        finish(backend, second, "rust-implementation", ["0.40"])
        finish(backend, second, "lean-proof", ["1.00", "1.00"], escalated_after=1)
        finish(backend, third, "rust-implementation", ["9.00"], TaskState.RUNNING)
        found = call(api, idp, "GET", "/history/spend")
    assert found.status_code == 200, found.text
    history = SpentHistory.model_validate(found.json())
    assert history.runs_read == 3
    rows = sorted(
        (row.task_id, row.kind.value, row.route_policy, row.spent_usd) for row in history.items
    )
    assert rows == [
        ("lean-proof", "lean_proof", "standard-code@1", Decimal("2")),
        ("rust-implementation", "code", "standard-code@1", Decimal("0.25")),
        ("rust-implementation", "code", "standard-code@1", Decimal("0.40")),
    ]


def test_the_route_needs_a_login_and_a_run_count_in_range(tmp_path: Path, idp: FakeIdp) -> None:
    with local_api(tmp_path / "store", idp) as (api, _, _):
        assert call(api, idp, "GET", "/history/spend", token="not-a-token").status_code == 401
        assert call(api, idp, "GET", "/history/spend", params={"runs": 0}).status_code == 400
        empty = call(api, idp, "GET", "/history/spend")
    assert empty.json() == {"runs_read": 0, "items": []}


class Unreadable(FileEvidence):
    """Evidence that cannot be read for one run."""

    def __init__(self, scratch: Scratch, run_id: str) -> None:
        super().__init__(scratch)
        self.run_id = run_id

    def read_all(self, run_id: str) -> Iterator[Found]:
        if run_id == self.run_id:
            raise StoreUnavailableError(
                "some of the records of what was done in this run could not be read"
            )
        return super().read_all(run_id)


def test_a_run_whose_evidence_cannot_be_read_is_left_out_and_the_rest_come_back(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle
) -> None:
    root = tmp_path / "store"
    with local_api(root, idp) as (api, backend, store):
        sha = bundle.store_in(store)
        first, second = (queue(api, idp, sha, number) for number in range(2))
        finish(backend, first, "rust-implementation", ["0.10"])
        finish(backend, second, "rust-implementation", ["0.30"])
    damaged = replace(backend, evidence=Unreadable(backend.scratch, first))
    with serve(local_app(damaged, store, idp)) as url:
        found = call(url, idp, "GET", "/history/spend")
    assert found.status_code == 200, found.text
    history = SpentHistory.model_validate(found.json())
    assert history.runs_read == 1
    assert [(row.run_id, row.spent_usd) for row in history.items] == [(second, Decimal("0.30"))]
