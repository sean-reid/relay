import dataclasses
import re
from typing import Any

import pytest

from relay_cloud import module_block
from relay_cloud.checkout import find
from relay_cloud.errors import CloudError
from relay_cloud.module_record import Record, parse

SHA = "0123456789abcdef0123456789abcdef01234567"
BUCKET = "relay-tfstate-abc"
TARGET = ("123456789012", "us-west-2", "relay")


def record(email: str = "owner@example.com") -> Record:
    return Record(
        account="123456789012",
        region="us-west-2",
        name_prefix="relay",
        owner_email=email,
        month_limit_usd="5",
        controller_principal_arn="arn:aws:iam::123456789012:user/owner",
        state_bucket=BUCKET,
        release=SHA,
        zone="us-west-2a",
        instance_type="t4g.large",
        data_volume_gb=64,
        budget_usd=20,
        lifecycle_schedule_enabled=True,
        api_artifact={"s3_bucket": BUCKET, "s3_key": "artifacts/a.zip", "s3_object_version": "v1"},
        broker_artifact={
            "s3_bucket": BUCKET,
            "s3_key": "artifacts/b.zip",
            "s3_object_version": "v2",
        },
    )


def document() -> dict[str, Any]:
    return dataclasses.asdict(record())


def test_the_block_is_the_same_each_time_and_pins_the_source_to_the_release() -> None:
    first = module_block.render(record())
    assert module_block.render(record()) == first
    assert f'?ref={SHA}"' in first
    assert 's3_object_version = "v1"' in first
    assert "expected_account_id" in first
    assert re.search(r'expected_region\s+= "us-west-2"', first)


def test_the_block_comes_from_the_record_alone_so_a_later_default_does_not_change_it() -> None:
    other = dataclasses.replace(
        record(), instance_type="t4g.xlarge", data_volume_gb=100, budget_usd=0
    )
    block = module_block.render(other)
    assert 'worker_instance_type       = "t4g.xlarge"' in block
    assert "worker_data_volume_gb      = 100" in block
    assert "budget_usd                 = 0" in block


def test_the_providers_are_comments_and_the_block_says_whose_names_the_map_takes() -> None:
    block = module_block.render(record())
    assert not re.search(r'^provider "aws"', block, re.MULTILINE)
    assert (
        "Use these two providers only if your stack has none for us-west-2 and none for us-east-1."
        in block
    )
    assert "These are your stack's own provider names." in block
    assert "init -upgrade" in block


def test_a_value_that_looks_like_an_interpolation_is_written_as_text() -> None:
    block = module_block.render(record("${var.x}@example.com"))
    assert "$${var.x}@example.com" in block
    assert "${var.x}" not in block.replace("$${var.x}", "")


def test_every_output_finish_reads_is_one_the_module_has() -> None:
    declared = {
        name
        for path in (find() / "infra" / "relay").glob("*.tf")
        for name in re.findall(r'^output "(\w+)"', path.read_text(), re.MULTILINE)
    }
    assert set(module_block.FINISH_OUTPUTS) <= declared
    assert len(set(module_block.FINISH_OUTPUTS)) == len(module_block.FINISH_OUTPUTS)


def test_a_record_that_is_exactly_what_was_written_for_this_target_is_read() -> None:
    assert parse(document(), BUCKET, TARGET) == record()


@pytest.mark.parametrize(
    "damage",
    [
        {"data_volume_gb": "64"},
        {"lifecycle_schedule_enabled": 1},
        {"budget_usd": True},
        {"release": "main"},
        {"created_by": "someone else"},
        {"format": 2},
        {"account": "999999999999"},
        {"region": "eu-west-1"},
        {"name_prefix": "other"},
        {"state_bucket": "relay-tfstate-other"},
        {"api_artifact": {"s3_bucket": "elsewhere", "s3_key": "k", "s3_object_version": "v"}},
        {"broker_artifact": {"s3_bucket": BUCKET, "s3_key": "k"}},
        {"api_artifact": "artifacts/a.zip"},
        {"owner_email": None},
    ],
    ids=lambda d: next(iter(d)),
)
def test_a_record_that_is_not_exactly_this_ones_is_refused(damage: dict[str, Any]) -> None:
    with pytest.raises(CloudError, match="not something I wrote"):
        parse({**document(), **damage}, BUCKET, TARGET)


@pytest.mark.parametrize("found", [None, [], "text", 3])
def test_a_document_that_is_not_an_object_is_refused(found: Any) -> None:
    with pytest.raises(CloudError, match="not something I wrote"):
        parse(found, BUCKET, TARGET)


def test_a_missing_or_an_extra_field_is_refused() -> None:
    short = document()
    del short["zone"]
    with pytest.raises(CloudError, match="not something I wrote"):
        parse(short, BUCKET, TARGET)
    with pytest.raises(CloudError, match="not something I wrote"):
        parse({**document(), "extra": 1}, BUCKET, TARGET)
