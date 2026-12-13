"""The API refuses a bundle whose carry record the store's runs do not back, and cleans up."""

import hashlib
import json

import pytest
from idp_fixture import FakeIdp

from api_server import call, queue, upload
from bundle_fixture import COMMIT, Bundle
from relay_domain.carry import CARRY_FILE, CarryRecord, OpenTask
from relay_domain.hashing import manifest_hash
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest

pytestmark = pytest.mark.docker

UNKNOWN_RUN = "00000000-aaaa-4bbb-8ccc-eeeeeeeeeeee"


def carrying(bundle: Bundle) -> Bundle:
    """The reference bundle, taking nothing over from a run no store holds."""
    manifest = RunManifest.model_validate(load_yaml(bundle.files["run.yaml"].decode()))
    record = CarryRecord(
        schema_version="1.0",
        from_run=UNKNOWN_RUN,
        commit=COMMIT,
        acceptance_sha256=hashlib.sha256(bundle.files["acceptance.json"]).hexdigest(),
        manifest_sha256=manifest_hash(manifest),
        carried=(),
        open=tuple(OpenTask(id=task.id, reason="it is new") for task in manifest.tasks),
    )
    bundle.files[CARRY_FILE] = record.model_dump_json().encode()
    return bundle


def test_an_upload_whose_carry_record_names_no_run_is_refused_with_why_and_dropped(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    carrying(bundle)
    upload_id = upload(api, idp, bundle)
    sha = bundle.index().content_sha256

    refused = queue(api, idp, "carry", upload_id=upload_id, content_sha256=sha)

    assert refused.status_code == 422
    body = refused.json()
    assert body["error"]["code"] == "upload_rejected"
    assert any(
        UNKNOWN_RUN in problem or "no run" in problem for problem in body["error"]["problems"]
    )
    assert call(api, idp, "GET", f"/runs/lookup?key=carry&content_sha256={sha}").status_code == 404
    gone = queue(api, idp, "carry-again", upload_id=upload_id, content_sha256=sha)
    assert gone.status_code == 404

    kept = queue(api, idp, "carry-kept", content_sha256=sha)
    assert kept.status_code == 422
    assert json.dumps(kept.json()).count(CARRY_FILE) >= 1
