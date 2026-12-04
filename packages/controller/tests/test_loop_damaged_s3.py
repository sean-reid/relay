"""The loop over the S3 inputs store: a manifest it cannot use parks its run as damaged."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from slice_support import submit_slice_to

from records_fixture import damage_run
from relay_controller.backfill import backfill
from relay_controller.damage import Damage, Kind
from relay_controller.loop import run_loop
from relay_controller.notices import Notice
from relay_domain.events import Actor, ActorKind
from relay_publish.requested import publish_requested
from relay_store.backend import Backend
from repo_fixture import Repo

pytestmark = pytest.mark.docker

START = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


class Heard:
    def __init__(self) -> None:
        self.notices: list[Notice] = []

    def notify(self, notice: Notice) -> None:
        self.notices.append(notice)


def cycle(backend: Backend, at: datetime) -> None:
    run_loop(
        backend,
        lambda workspace: None,  # type: ignore[arg-type, return-value]
        publisher=object(),  # type: ignore[arg-type]
        clock=lambda: at,
        sleep=lambda seconds: None,
        notifier=Heard(),
        stop=lambda: False,
        once=True,
        scripted=True,
        say=lambda line: None,
    )


def overwrite(backend: Backend, run_id: str, change: dict[str, Any]) -> None:
    inputs: Any = backend.inputs
    revision = backend.records.run(run_id).input_revision
    key = f"inputs/{revision}/manifest.json"
    body = inputs.client.get_object(Bucket=inputs.bucket, Key=key)["Body"].read()
    inputs.client.put_object(
        Bucket=inputs.bucket, Key=key, Body=json.dumps({**json.loads(body), **change})
    )


@pytest.mark.parametrize(
    ("change", "kind"),
    [
        ({"from_a_newer_release": True}, Kind.NEWER),
        ({"project_id": "another-project"}, Kind.UNREADABLE),
    ],
    ids=["a field this release lacks", "a hash that does not match"],
)
def test_a_manifest_the_s3_store_refuses_parks_its_run_as_damaged(
    cloud: Backend, repo: Repo, change: dict[str, Any], kind: Kind
) -> None:
    run_id = submit_slice_to(repo, cloud.records, cloud.inputs)
    overwrite(cloud, run_id, change)
    version = cloud.records.run(run_id).version
    cycle(cloud, START)
    root = cloud.scratch.root
    assert Damage.open(root, print).parked(run_id, version) is None
    assert Damage.open(root, print).waiting(START)
    cycle(cloud, START + timedelta(minutes=31))
    held = Damage.open(root, print).parked(run_id, version)
    assert held is not None
    assert held.kind is kind


def test_the_backfill_says_which_run_it_could_not_read(cloud: Backend, repo: Repo) -> None:
    run_id = submit_slice_to(repo, cloud.records, cloud.inputs)
    damage_run(cloud.records, run_id)
    said: list[str] = []
    assert backfill(cloud, False, said.append) == 1
    assert said == [f"run {run_id}  not summarised (its record cannot be read)"]


def test_the_publish_scan_says_which_run_it_skipped(cloud: Backend, repo: Repo) -> None:
    run_id = submit_slice_to(repo, cloud.records, cloud.inputs)
    damage_run(cloud.records, run_id)
    warned: list[str] = []
    actor = Actor(kind=ActorKind.CONTROLLER, id="test")
    assert publish_requested(cloud, actor, say=print, warn=warned.append) is False
    assert warned == [f"run {run_id} is not published: its record cannot be read"]
