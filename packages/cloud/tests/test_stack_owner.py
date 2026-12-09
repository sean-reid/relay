"""Who owns an install, against a real bucket on the stand-in."""

import json
from typing import Any

import pytest

from aws_sandbox import REGION, Sandbox
from relay_cloud import module_record, stack_owner
from relay_cloud.errors import CloudError
from stand_in_world import ACCOUNT, Moto

pytestmark = pytest.mark.tofu

BUCKET = "relay-tfstate-ownership-test"


@pytest.fixture
def s3(world: tuple[Moto, Sandbox]) -> Any:
    client = world[0].client("s3")
    client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
    return client


def put(s3: Any, key: str, body: dict[str, Any] | None = None) -> None:
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(body or {}).encode())


def claim(s3: Any, who: str, command: str) -> None:
    stack_owner.claim(s3, BUCKET, ACCOUNT, who, command)


def owner(s3: Any) -> str | None:
    return stack_owner.owner_of(s3, BUCKET, ACCOUNT)


def test_a_claim_made_twice_by_the_same_command_stands_once(s3: Any) -> None:
    claim(s3, stack_owner.MODULE, "module")
    claim(s3, stack_owner.MODULE, "module")
    assert owner(s3) == stack_owner.MODULE
    versions = s3.list_object_versions(Bucket=BUCKET, Prefix=stack_owner.KEY)["Versions"]
    assert len(versions) == 1


def test_a_claim_by_the_other_command_is_refused_and_leaves_the_first_standing(s3: Any) -> None:
    claim(s3, stack_owner.UP, "up")
    with pytest.raises(CloudError, match="`up` started on the state bucket"):
        claim(s3, stack_owner.MODULE, "module")
    assert owner(s3) == stack_owner.UP


def test_what_up_left_wins_over_a_claim_that_says_module(s3: Any) -> None:
    put(s3, stack_owner.KEY, {"owner": "module"})
    put(s3, stack_owner.UP_SETTINGS)
    assert owner(s3) == stack_owner.UP
    with pytest.raises(CloudError, match="belongs to an install `up` set up"):
        claim(s3, stack_owner.MODULE, "module")


def test_an_install_from_before_the_object_existed_is_up_s_and_module_cannot_take_it(
    s3: Any,
) -> None:
    put(s3, stack_owner.UP_SETTINGS)
    assert owner(s3) == stack_owner.UP
    with pytest.raises(CloudError, match="belongs to an install `up` set up"):
        claim(s3, stack_owner.MODULE, "module")
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET).get("Contents", [])]
    assert stack_owner.KEY not in keys
    claim(s3, stack_owner.UP, "up")
    assert owner(s3) == stack_owner.UP


def test_the_stack_s_record_without_a_claim_is_the_stack_s(s3: Any) -> None:
    put(s3, module_record.KEY)
    assert owner(s3) == stack_owner.MODULE
    with pytest.raises(CloudError, match="belongs to your own Terraform or OpenTofu stack"):
        stack_owner.refuse_if_a_stack_owns(s3, BUCKET, ACCOUNT, "up")


@pytest.mark.parametrize(("who", "other"), [("up", "module"), ("module", "up")])
def test_a_claim_with_nothing_behind_it_says_the_run_did_not_finish_and_how_to_go_on(
    s3: Any, who: str, other: str
) -> None:
    claim(s3, who, who)
    with pytest.raises(CloudError) as refused:
        claim(s3, other, other)
    text = " ".join(str(refused.value).split())
    assert f"`{who}` started on the state bucket {BUCKET} and did not finish" in text
    assert f"Run `{who}` again" in text
    assert f"delete s3://{BUCKET}/{stack_owner.KEY} and run `{other}` again" in text
    s3.delete_object(Bucket=BUCKET, Key=stack_owner.KEY)
    claim(s3, other, other)
    assert owner(s3) == other
