"""The breaker's budget marker against a real bucket: a lost reply on its own put, and a second writer."""

from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ReadTimeoutError

from relay_controller.worker import AttemptHeldError
from relay_store.evidence_s3 import S3Evidence
from relay_worker import SdkWorker

pytestmark = pytest.mark.docker

RUN = "11111111-2222-4333-8444-555555555555"


def marker(token: str) -> bytes:
    return (
        f'{{"run_id": "{RUN}", "task_id": "breaker", "attempt_id": "breaker-1", '
        f'"marker": "{token}"}}'
    ).encode()


def worker_over(store: S3Evidence) -> Any:
    worker = SdkWorker.__new__(SdkWorker)
    worker._store = store
    return worker


ASSIGNMENT = SimpleNamespace(run_id=RUN, task=SimpleNamespace(id="breaker"), attempt_id="breaker-1")


def test_a_marker_whose_put_landed_and_whose_reply_was_lost_is_accepted_on_retry(
    evidence_s3: S3Evidence,
) -> None:
    lost: list[bool] = []

    def lose_the_reply(http_response: Any, **_: Any) -> None:
        if "/evidence/" in http_response.url and not lost:
            lost.append(True)
            raise ReadTimeoutError(endpoint_url=http_response.url)

    evidence_s3.client.meta.events.register("after-call.s3.PutObject", lose_the_reply)
    worker_over(evidence_s3)._mark(ASSIGNMENT, None, {}, marker("mine"), "mine")
    assert lost == [True]
    stored = evidence_s3.read_one(RUN, "breaker", "breaker-1")
    assert stored is not None
    assert stored.body == marker("mine")


def test_a_second_worker_whose_marker_has_the_same_content_but_another_token_is_refused(
    evidence_s3: S3Evidence,
) -> None:
    worker_over(evidence_s3)._mark(ASSIGNMENT, None, {}, marker("first"), "first")
    with pytest.raises(AttemptHeldError):
        worker_over(evidence_s3)._mark(ASSIGNMENT, None, {}, marker("second"), "second")
    stored = evidence_s3.read_one(RUN, "breaker", "breaker-1")
    assert stored is not None
    assert stored.body == marker("first")
