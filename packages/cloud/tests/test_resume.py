"""A resume with nothing left to plan still makes the files private and checks the bucket, and a
refusal after the half-made marks were cleared does not say nothing changed."""

import stat
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from relay_cloud import plans, preview, steps
from relay_cloud.errors import CloudError
from relay_cloud.layout import Layout
from relay_cloud.plans import Plan

ACCOUNT = "123456789012"


class Bucket:
    """An S3 client for a state bucket that is there, with each setting on or off."""

    def __init__(self, *, versioned: bool = True, exists: bool = True) -> None:
        self.versioned, self.exists = versioned, exists
        self.calls: list[str] = []

    def head_bucket(self, **_: Any) -> dict[str, Any]:
        self.calls.append("head")
        if not self.exists:
            raise ClientError({"Error": {"Code": "404"}}, "HeadBucket")
        return {}

    def get_bucket_versioning(self, **_: Any) -> dict[str, Any]:
        return {"Status": "Enabled"} if self.versioned else {}

    def get_bucket_encryption(self, **_: Any) -> dict[str, Any]:
        return {"ServerSideEncryptionConfiguration": {"Rules": [{}]}}

    def get_public_access_block(self, **_: Any) -> dict[str, Any]:
        keys = ("BlockPublicAcls", "BlockPublicPolicy", "IgnorePublicAcls", "RestrictPublicBuckets")
        return {"PublicAccessBlockConfiguration": dict.fromkeys(keys, True)}


class Connection:
    def __init__(self, s3: Bucket) -> None:
        self.s3 = s3

    def client(self, service: str) -> Bucket:
        assert service == "s3"
        return self.s3


class Run:
    def __init__(self, tmp_path: Path, s3: Bucket) -> None:
        self.layout = Layout.for_target(tmp_path, ACCOUNT, "us-west-2", "relay")
        self.layout.create()
        self.connection = Connection(s3)
        self.bucket = "relay-tfstate-x"
        self.account = ACCOUNT


EMPTY = Plan({}, {})


def test_with_an_empty_plan_nothing_is_applied_but_the_files_are_made_private_and_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s3 = Bucket()
    run: Any = Run(tmp_path, s3)
    loose = run.layout.directory("bootstrap") / "terraform.tfstate"
    loose.write_text("{}")
    loose.chmod(0o644)

    def refuse(*_: object) -> None:
        raise AssertionError("an empty plan was applied")

    monkeypatch.setattr(preview, "apply_bootstrap", refuse)
    steps._settle_bucket(run, tmp_path / "saved.tfplan", EMPTY, [])
    assert stat.S_IMODE(loose.stat().st_mode) == 0o600
    assert s3.calls == ["head"]


def test_with_an_empty_plan_a_bucket_that_is_not_safe_still_stops_the_run(tmp_path: Path) -> None:
    run: Any = Run(tmp_path, Bucket(versioned=False))
    with pytest.raises(CloudError, match="versioning is not enabled"):
        steps._settle_bucket(run, tmp_path / "saved.tfplan", EMPTY, [])


def test_with_an_empty_plan_a_bucket_that_is_gone_still_stops_the_run(tmp_path: Path) -> None:
    run: Any = Run(tmp_path, Bucket(exists=False))
    with pytest.raises(CloudError, match="is still not there"):
        steps._settle_bucket(run, tmp_path / "saved.tfplan", EMPTY, [])


def _change(address: str, action: str) -> dict[str, Any]:
    return {
        "address": address,
        "type": "aws_sns_topic",
        "mode": "managed",
        "change": {"actions": [action]},
    }


def test_a_refusal_after_the_marks_were_cleared_does_not_say_nothing_changed() -> None:
    previewed = plans.summarize({"resource_changes": []})
    replacing = plans.summarize({"resource_changes": [_change("aws_sns_topic.owner", "delete")]})
    with pytest.raises(CloudError) as plain:
        plans.require_same(previewed, replacing)
    assert "I changed nothing" in str(plain.value)
    with pytest.raises(CloudError) as cleared:
        plans.require_same(previewed, replacing, cleared=["aws_sns_topic.owner"])
    text = str(cleared.value)
    assert "I changed nothing" not in text
    assert "already cleared the half-made mark on aws_sns_topic.owner" in text
    assert "the next run plans it as a resource that is there" in text
