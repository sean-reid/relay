import time
from datetime import timedelta

import pytest
from idp_fixture import FakeIdp
from spend_fixture import evidence, keep, queued

from api_server import call
from bundle_fixture import Bundle
from records_fixture import OWNER, T0, make_attempt, make_task
from relay_api.guard import REQUEST_SECONDS
from relay_domain.states import AttemptState
from relay_store.backend import Backend

pytestmark = pytest.mark.docker

RUNS = 50
TASKS = ("rust-implementation", "lean-proof", "documentation")
ATTEMPTS = 2


def crowd(api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend) -> list[str]:
    """`RUNS` runs of the stored bundle, each with every task attempted `ATTEMPTS` times and
    evidence for every attempt."""
    first = queued(api, idp, bundle, "crowd-0")
    sha = bundle.index().content_sha256
    index, manifest = cloud.inputs.index(sha), cloud.inputs.manifest(sha)
    runs = [first]
    for number in range(1, RUNS):
        at = T0 + timedelta(minutes=number)
        runs.append(cloud.records.submit(index, manifest, f"crowd-{number}", OWNER, at).run.run_id)
    for run_id in runs:
        for name in TASKS:
            task = make_task(cloud.records, run_id, name)
            for number in range(1, ATTEMPTS + 1):
                attempt = make_attempt(cloud.records, task, number)
                assert attempt.state is AttemptState.CLAIMED
                keep(cloud, evidence(run_id, name, number, settled="0.01"))
    return runs


def test_a_page_of_50_runs_with_many_attempts_stays_inside_the_request_budget(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    crowd(api, idp, bundle, cloud)

    started = time.monotonic()
    decisions = call(api, idp, "GET", "/decisions", params={"limit": 50})
    decided = time.monotonic() - started
    assert decisions.status_code == 200
    assert len(decisions.json()["items"]) == RUNS * len(TASKS) * ATTEMPTS

    started = time.monotonic()
    budget = call(api, idp, "GET", "/budget")
    summed = time.monotonic() - started
    body = budget.json()
    assert (budget.status_code, body["attempts"], body["settled_usd"]) == (200, 300, "3.00")
    assert len(body["by_run"]) == RUNS

    print(
        f"GET /decisions over {RUNS} runs: {decided:.2f} s; GET /budget over 300 records: {summed:.2f} s"
    )
    assert decided < REQUEST_SECONDS / 2
    assert summed < REQUEST_SECONDS / 2
