import re

from relay_cloud import module_block
from relay_cloud.checkout import find
from relay_cloud.module_record import Record

SHA = "0123456789abcdef0123456789abcdef01234567"


def record(email: str = "owner@example.com") -> Record:
    return Record(
        account="123456789012",
        region="us-west-2",
        name_prefix="relay",
        owner_email=email,
        month_limit_usd="5",
        controller_principal_arn="arn:aws:iam::123456789012:user/owner",
        state_bucket="relay-tfstate-abc",
        release=SHA,
        zone="us-west-2a",
        api_artifact={"s3_bucket": "b", "s3_key": "artifacts/a.zip", "s3_object_version": "v1"},
        broker_artifact={"s3_bucket": "b", "s3_key": "artifacts/b.zip", "s3_object_version": "v2"},
    )


def test_the_block_is_the_same_each_time_and_pins_the_source_to_the_release() -> None:
    first = module_block.render(record())
    assert module_block.render(record()) == first
    assert f'?ref={SHA}"' in first
    assert 's3_object_version = "v1"' in first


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
