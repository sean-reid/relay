"""GET /history/spend over the file store, through the real app and its guard."""

from decimal import Decimal
from pathlib import Path

from idp_fixture import FakeIdp
from local_api import local_api
from spend_history_fixture import finish

from api_server import call
from bundle_fixture import Bundle
from relay_domain.estimate import SpentHistory
from relay_domain.routes import TOP_CODE
from relay_domain.states import TaskState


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


def test_the_route_returns_finished_tasks_by_policy_and_kind_with_attempts_summed(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle
) -> None:
    with local_api(tmp_path / "store", idp) as (api, backend, store):
        sha = bundle.store_in(store)
        first, second, third = (queue(api, idp, sha, number) for number in range(3))
        finish(backend, first, "rust-implementation", ["0.10", "0.15"])
        finish(backend, second, "rust-implementation", ["0.40"])
        finish(backend, second, "lean-proof", ["2.00"], route_policy=TOP_CODE)
        finish(backend, third, "rust-implementation", ["9.00"], TaskState.RUNNING)
        found = call(api, idp, "GET", "/history/spend")
    assert found.status_code == 200, found.text
    history = SpentHistory.model_validate(found.json())
    assert history.runs_read == 3
    rows = sorted(
        (row.task_id, row.kind.value, row.route_policy, row.spent_usd) for row in history.items
    )
    assert rows == [
        ("lean-proof", "lean_proof", TOP_CODE, Decimal("2")),
        ("rust-implementation", "code", "standard-code@1", Decimal("0.25")),
        ("rust-implementation", "code", "standard-code@1", Decimal("0.40")),
    ]


def test_the_route_needs_a_login_and_a_run_count_in_range(tmp_path: Path, idp: FakeIdp) -> None:
    with local_api(tmp_path / "store", idp) as (api, _, _):
        assert call(api, idp, "GET", "/history/spend", token="not-a-token").status_code == 401
        assert call(api, idp, "GET", "/history/spend", params={"runs": 0}).status_code == 400
        empty = call(api, idp, "GET", "/history/spend")
    assert empty.json() == {"runs_read": 0, "items": []}
