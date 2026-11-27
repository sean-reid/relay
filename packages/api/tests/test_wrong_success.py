import threading

import httpx2
import pytest
from idp_fixture import FakeIdp

from api_server import call, queue, queue_upload, upload
from bundle_fixture import Bundle
from relay_store.backend import Backend

pytestmark = pytest.mark.docker


def other_bundle() -> Bundle:
    other = Bundle()
    other.files["brief.md"] = b"# Goal\n\nA different bundle.\n"
    return other


def code(response: httpx2.Response) -> str:
    return str(response.json()["error"]["code"])


def test_a_stale_upload_id_with_another_bundle_under_a_used_key_is_409(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    assert queue_upload(api, idp, "K", bundle).status_code == 201
    other = other_bundle()
    stale = queue(api, idp, "K", upload_id="0" * 32, content_sha256=other.index().content_sha256)
    assert stale.status_code == 409
    assert code(stale) == "idempotency_conflict"


def declared_only(api: str, idp: FakeIdp, bundle: Bundle) -> str:
    """An upload that was declared and never filled, so finalize refuses it."""
    index = bundle.index().model_dump(mode="json")
    return str(call(api, idp, "POST", "/uploads", json={"index": index}).json()["upload_id"])


def test_a_refused_upload_whose_content_the_key_already_queued_answers_200(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    first = queue_upload(api, idp, "K", bundle)
    assert first.status_code == 201
    sha = bundle.index().content_sha256
    again = queue(api, idp, "K", upload_id=declared_only(api, idp, bundle), content_sha256=sha)
    assert again.status_code == 200
    assert again.json() == {"run": first.json()["run"], "created": False}


def test_a_refused_upload_of_other_content_under_a_used_key_is_409_not_a_200(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    assert queue_upload(api, idp, "K", bundle).status_code == 201
    other = other_bundle()
    sha = other.index().content_sha256
    upload_id = declared_only(api, idp, other)
    refused = queue(api, idp, "K", upload_id=upload_id, content_sha256=sha)
    assert refused.status_code == 409
    retried = queue(api, idp, "K", upload_id=upload_id, content_sha256=sha)
    assert retried.status_code == 409
    assert retried.json().get("run") is None


def test_a_refused_upload_under_an_unused_key_is_422_and_queues_nothing(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    sha = bundle.index().content_sha256
    refused = queue(api, idp, "free", upload_id=declared_only(api, idp, bundle), content_sha256=sha)
    assert refused.status_code == 422
    assert cloud.records.runs().runs == ()


def test_a_rejected_upload_retried_under_an_unused_key_stays_a_404(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    sha = bundle.index().content_sha256
    opened = call(
        api, idp, "POST", "/uploads", json={"index": bundle.index().model_dump(mode="json")}
    ).json()
    assert (
        queue(api, idp, "free", upload_id=opened["upload_id"], content_sha256=sha).status_code
        == 422
    )
    retried = queue(api, idp, "free", upload_id=opened["upload_id"], content_sha256=sha)
    assert retried.status_code == 404


def test_a_deleted_upload_posted_with_another_bundles_hash_is_409(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    assert queue_upload(api, idp, "K", bundle).status_code == 201
    other = other_bundle()
    upload_id = upload(api, idp, other)
    assert call(api, idp, "DELETE", f"/uploads/{upload_id}").status_code == 204
    response = queue(
        api, idp, "K", upload_id=upload_id, content_sha256=other.index().content_sha256
    )
    assert response.status_code == 409


def test_the_correct_repeat_still_answers_200_with_the_first_run(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    sha = bundle.index().content_sha256
    upload_id = upload(api, idp, bundle)
    first = queue(api, idp, "K", upload_id=upload_id, content_sha256=sha)
    again = queue(api, idp, "K", upload_id=upload_id, content_sha256=sha)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["run"] == first.json()["run"]


def test_an_upload_holding_other_contents_than_the_hash_sent_is_400(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    upload_id = upload(api, idp, bundle)
    response = queue(
        api, idp, "K", upload_id=upload_id, content_sha256=other_bundle().index().content_sha256
    )
    assert response.status_code == 400
    assert code(response) == "malformed_request"


def test_an_upload_id_without_a_content_hash_is_400(api: str, idp: FakeIdp, bundle: Bundle) -> None:
    response = queue(api, idp, "K", upload_id=upload(api, idp, bundle))
    assert response.status_code == 400
    assert code(response) == "malformed_request"


@pytest.mark.parametrize("round_", range(3))
def test_two_requests_for_one_upload_at_once_queue_one_run_and_neither_fails(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend, round_: int
) -> None:
    sha = bundle.index().content_sha256
    upload_id = upload(api, idp, bundle)
    key = f"race-{round_}"
    answers: list[httpx2.Response] = []
    start = threading.Barrier(2)

    def post() -> None:
        start.wait()
        answers.append(queue(api, idp, key, upload_id=upload_id, content_sha256=sha))

    threads = [threading.Thread(target=post) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(item.status_code for item in answers) == [200, 201]
    assert len({item.json()["run"]["run_id"] for item in answers}) == 1
    assert len(cloud.records.runs().runs) == 1
