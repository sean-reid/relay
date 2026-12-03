"""A manifest is believed only when the bundle index its revision was kept with says it is."""

import json
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from botocore.exceptions import ClientError

from bundle_fixture import Bundle
from records_fixture import OWNER, T0
from relay_domain.loading import load_yaml
from relay_domain.work import MONTH_ACTOR
from relay_lifecycle.connection import (
    INDEX_BYTES,
    MANIFEST_BYTES,
    ManifestInputs,
    ManifestRefusedError,
    ManifestUnverifiedError,
)
from relay_lifecycle.decide import REFUSED, run_tag
from relay_store.errors import UnknownInputsError
from relay_store.s3 import S3Inputs
from rig_fixture import Rig

LAUNCHED = T0 + timedelta(hours=1)


def inputs_over(kept: S3Inputs, tmp_path: Path) -> ManifestInputs:
    return ManifestInputs(kept.bucket, kept.client, tmp_path / "cache", 5.0)


def key(revision: str, name: str) -> str:
    return f"inputs/{revision}/{name}"


def read(kept: S3Inputs, revision: str, name: str) -> bytes:
    found = kept.client.get_object(Bucket=kept.bucket, Key=key(revision, name))
    return bytes(found["Body"].read())


def write(kept: S3Inputs, revision: str, name: str, data: bytes) -> None:
    kept.client.put_object(Bucket=kept.bucket, Key=key(revision, name), Body=data)


def other_hours(data: bytes) -> bytes:
    manifest = json.loads(data)
    manifest["execution"]["deadline_hours"] += 1
    return json.dumps(manifest).encode()


def kept_bundle(kept: S3Inputs, tweak: Callable[[dict[str, Any]], None] | None = None) -> str:
    bundle = Bundle()
    if tweak is not None:
        manifest = load_yaml(bundle.files["run.yaml"].decode())
        tweak(manifest)
        bundle.files["run.yaml"] = yaml.safe_dump(manifest).encode()
    return bundle.store_in(kept)


def test_a_manifest_that_matches_its_index_is_read(s3: S3Inputs, tmp_path: Path) -> None:
    revision = kept_bundle(s3)
    checked = inputs_over(s3, tmp_path)
    assert checked.manifest(revision) == s3.manifest(revision)
    assert checked.refused == set()


@pytest.mark.parametrize(
    "damage",
    [
        lambda s3, revision: write(
            s3, revision, "manifest.json", other_hours(read(s3, revision, "manifest.json"))
        ),
        lambda s3, revision: write(s3, revision, "manifest.json", b"{not json"),
        lambda s3, revision: s3.client.delete_object(
            Bucket=s3.bucket, Key=key(revision, "manifest.json")
        ),
        lambda s3, revision: write(s3, revision, "bundle.json", b"{not json"),
        lambda s3, revision: write(
            s3,
            revision,
            "bundle.json",
            read(
                s3,
                kept_bundle(s3, lambda m: m["execution"].update(deadline_hours=3)),
                "bundle.json",
            ),
        ),
    ],
    ids=["other manifest", "garbled manifest", "no manifest", "garbled index", "another's index"],
)
def test_a_manifest_that_does_not_match_its_index_is_refused(
    s3: S3Inputs, tmp_path: Path, damage: Callable[[S3Inputs, str], None]
) -> None:
    revision = kept_bundle(s3)
    damage(s3, revision)
    checked = inputs_over(s3, tmp_path)
    with pytest.raises(ManifestRefusedError):
        checked.manifest(revision)
    assert checked.refused == {revision}


def test_a_missing_index_is_unknown_inputs_and_not_a_refusal(s3: S3Inputs, tmp_path: Path) -> None:
    revision = kept_bundle(s3)
    s3.client.delete_object(Bucket=s3.bucket, Key=key(revision, "bundle.json"))
    checked = inputs_over(s3, tmp_path)
    with pytest.raises(UnknownInputsError):
        checked.manifest(revision)
    assert checked.refused == set()


def two_hours(manifest: dict[str, Any]) -> None:
    manifest["execution"]["deadline_hours"] = 2


def month_held(rig: Rig, hours: int = 3) -> tuple[str, str]:
    """A queued run with a two hour deadline and a month hold that began `hours` after it was
    submitted. Past the deadline the run owes its stop; before it, the run waits. Either way its
    manifest is read."""
    bundle = Bundle()
    manifest = load_yaml(bundle.files["run.yaml"].decode())
    two_hours(manifest)
    bundle.files["run.yaml"] = yaml.safe_dump(manifest).encode()
    revision = bundle.store_in(rig.store.inputs)
    run = rig.store.records.submit(
        rig.store.inputs.index(revision),
        rig.store.inputs.manifest(revision),
        "key-1",
        OWNER,
        T0,
    ).run
    rig.store.control.set_store(True, MONTH_ACTOR, T0 + timedelta(hours=hours))
    return run.run_id, revision


def stopped_tick(rig: Rig, minutes: int = 0, accepted: bool = False) -> dict[str, Any]:
    rig.parameters()
    rig.instance("stopped", LAUNCHED)
    if accepted:
        rig.start_accepted()
    return rig.tick(rig.now + timedelta(minutes=minutes))


def test_a_run_that_owes_its_stop_starts_the_machine(rig: Rig) -> None:
    month_held(rig)
    found = stopped_tick(rig, accepted=True)
    assert (found["start"], found["started"], found["refused"]) == (True, True, [])


def test_a_run_whose_manifest_fails_the_check_starts_nothing_and_alerts_once(rig: Rig) -> None:
    run_id, revision = month_held(rig)
    write(
        rig.store.inputs,
        revision,
        "manifest.json",
        other_hours(read(rig.store.inputs, revision, "manifest.json")),
    )
    rig.message()
    found = stopped_tick(rig)
    assert (found["start"], found["refused"], found["damaged"]) == (False, [run_id], 0)
    assert found["notice"] == "raise start_failed"
    assert "StartInstances" not in rig.operations
    (message,) = rig.messages()
    assert run_id in message
    alert = rig.alert()
    assert alert is not None
    assert alert.key == REFUSED + run_tag(run_id)
    again = stopped_tick(rig, minutes=5)
    assert (again["start"], again["notice"]) == (False, None)
    assert rig.messages() == []


def test_a_run_whose_index_is_gone_is_damaged_and_still_starts_the_machine(rig: Rig) -> None:
    run_id, revision = month_held(rig)
    rig.store.inputs.client.delete_object(
        Bucket=rig.store.inputs.bucket, Key=key(revision, "bundle.json")
    )
    found = stopped_tick(rig, accepted=True)
    assert (found["start"], found["refused"], found["damaged"]) == (True, [], 1)
    assert run_id


def test_a_repaired_manifest_is_believed_again_and_the_alert_is_cleared(rig: Rig) -> None:
    run_id, revision = month_held(rig)
    kept = read(rig.store.inputs, revision, "manifest.json")
    write(rig.store.inputs, revision, "manifest.json", other_hours(kept))
    rig.message()
    stopped_tick(rig)
    assert rig.alert() is not None
    write(rig.store.inputs, revision, "manifest.json", kept)
    found = stopped_tick(rig, minutes=5, accepted=True)
    assert (found["start"], found["refused"], found["notice"]) == (True, [], "clear")
    assert rig.alert() is None
    assert run_id


def deny_index(rig: Rig, status: int, code: str) -> None:
    def refuse(params: dict[str, Any], **_: object) -> None:
        if params["url_path"].endswith("/bundle.json"):
            body = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}
            raise ClientError(body, "GetObject")  # type: ignore[arg-type]

    rig.store.inputs.client.meta.events.register("before-call.s3.GetObject", refuse)


@pytest.mark.parametrize(("status", "code"), [(403, "AccessDenied"), (500, "InternalError")])
def test_a_run_whose_index_cannot_be_read_starts_nothing_and_fails_the_tick(
    rig: Rig, status: int, code: str
) -> None:
    month_held(rig, hours=1)
    deny_index(rig, status, code)
    with pytest.raises(ManifestUnverifiedError):
        stopped_tick(rig, accepted=True)
    assert "StartInstances" not in rig.operations
    assert rig.messages() == []


def test_a_run_that_needs_no_manifest_is_unchanged_while_the_index_cannot_be_read(
    rig: Rig,
) -> None:
    rig.submit()
    deny_index(rig, 403, "AccessDenied")
    found = stopped_tick(rig, accepted=True)
    assert (found["start"], found["started"], found["damaged"]) == (True, True, 0)


@pytest.mark.parametrize("name", ["bundle.json", "manifest.json"])
def test_an_object_over_its_cap_is_refused_unread(s3: S3Inputs, tmp_path: Path, name: str) -> None:
    revision = kept_bundle(s3)
    cap = INDEX_BYTES if name == "bundle.json" else MANIFEST_BYTES
    write(s3, revision, name, b" " * (cap + 1))
    checked = inputs_over(s3, tmp_path)
    with pytest.raises(ManifestRefusedError, match="over"):
        checked.manifest(revision)
    assert checked.refused == {revision}
