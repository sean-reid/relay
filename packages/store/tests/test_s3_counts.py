import pytest

from relay_store.calls import counting, watch
from relay_store.s3 import S3Inputs

pytestmark = pytest.mark.docker

KEYS = [f"scratch/{number}" for number in range(24)]


def test_requests_made_on_pool_threads_are_counted_with_the_callers(s3: S3Inputs) -> None:
    watch(s3.client, "s3")
    for key in KEYS:
        s3._objects.put(key, b"x")
    with counting() as calls:
        s3._objects.parallel(s3._objects.get, KEYS)
    assert calls.count["s3"] == len(KEYS)
    assert calls.seconds["s3"] > 0
