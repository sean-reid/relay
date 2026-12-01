import pytest
from idp_fixture import FakeIdp
from local_api import counting

from api_server import make_app, queue_upload, serve
from bundle_fixture import Bundle
from relay_store.backend import Backend

pytestmark = pytest.mark.docker


def test_a_run_queued_from_an_upload_nudges_once(
    cloud: Backend, idp: FakeIdp, bundle: Bundle
) -> None:
    nudge, calls = counting()
    with serve(make_app(cloud, idp, nudge=nudge)) as api:
        first = queue_upload(api, idp, "k", bundle)
        assert (first.status_code, first.json()["created"]) == (201, True)
        assert calls == [1]
