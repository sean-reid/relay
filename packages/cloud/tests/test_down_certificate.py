"""`down` for an install with the dashboard on its own host name: the certificate in us-east-1 is
not taken for a stray resource, is looked for after the removal, and the two DNS records are named."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from aws_sandbox import Sandbox
from relay_cloud import down_check, inventory, removal
from relay_cloud.aws import Connection
from relay_cloud.down_read import Count, History
from relay_cloud.down_rest import Target, finish
from relay_cloud.down_screen import Facts, render
from relay_cloud.removal import Marker
from relay_cloud.settings import KEY, STATE_KEY
from relay_cloud.standin import StandIn
from stand_in_world import Moto

ACCOUNT = "123456789012"
HOST = "relay.example.com"
AWS = 'module.relay.provider["registry.opentofu.org/hashicorp/aws"]'
SCREEN_COUNTS = {"aws_cloudfront_distribution": 1, "aws_acm_certificate": 1}


def link(moto: Moto) -> Connection:
    return Connection("stand-in", "us-west-2", StandIn(moto.endpoint))


def certificate(moto: Moto) -> str:
    acm = moto.client("acm", region_name="us-east-1")
    return str(acm.request_certificate(DomainName=HOST, ValidationMethod="DNS")["CertificateArn"])


def test_a_state_with_the_certificate_in_us_east_1_is_one_region_not_two() -> None:
    held = inventory.parse(
        json.dumps(
            {
                "resources": [
                    {
                        "module": "module.relay",
                        "mode": "managed",
                        "type": "aws_dynamodb_table",
                        "name": "main",
                        "provider": AWS,
                        "instances": [
                            {
                                "attributes": {
                                    "id": "relay-main",
                                    "arn": f"arn:aws:dynamodb:us-west-2:{ACCOUNT}:table/relay-main",
                                }
                            }
                        ],
                    },
                    {
                        "module": "module.relay",
                        "mode": "managed",
                        "type": "aws_acm_certificate",
                        "name": "dashboard",
                        "provider": f"{AWS}.us_east_1",
                        "instances": [
                            {
                                "attributes": {
                                    "id": f"arn:aws:acm:us-east-1:{ACCOUNT}:certificate/c",
                                    "arn": f"arn:aws:acm:us-east-1:{ACCOUNT}:certificate/c",
                                    "domain_name": HOST,
                                }
                            }
                        ],
                    },
                ]
            }
        )
    )
    assert held.regions() == {"us-west-2"}
    assert held.attribute("aws_acm_certificate", "dashboard", "domain_name") == HOST


def test_the_check_finds_a_certificate_that_is_left_and_not_one_that_is_gone(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    arn = certificate(moto)
    things = [["aws_acm_certificate", arn]]
    found = down_check.look(link(moto), ACCOUNT, "relay", things, False, sleep=lambda _: None)
    assert found.left == [f"the certificate {arn}"]
    assert found.kinds == 2
    moto.client("acm", region_name="us-east-1").delete_certificate(CertificateArn=arn)
    gone = down_check.look(link(moto), ACCOUNT, "relay", things, False)
    assert gone.clean
    assert gone.kinds == 2


def test_a_certificate_in_the_installs_region_is_not_the_one_looked_for(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    other = moto.client("acm", region_name="us-west-2")
    arn = other.request_certificate(DomainName=HOST, ValidationMethod="DNS")["CertificateArn"]
    found = down_check.look(
        link(moto), ACCOUNT, "relay", [["aws_acm_certificate", arn]], False, sleep=lambda _: None
    )
    assert found.clean


def facts(**changes: Any) -> Facts:
    found: dict[str, Any] = {
        "account": ACCOUNT,
        "region": "us-west-2",
        "profile": "personal",
        "from_environment": False,
        "prefix": "relay",
        "set_up": datetime(2026, 12, 7, tzinfo=UTC),
        "history": History(Count(1), Count(2), Count(3)),
        "has_history": False,
        "disk_gb": None,
        "users": 1,
        "counts": SCREEN_COUNTS,
        "worker": False,
        "awake": False,
        "resuming": None,
        "cancelled_on": None,
        "state_bucket": "relay-tfstate-ab12cd34ef56",
        "dashboard_domain": HOST,
    }
    return Facts(**{**found, **changes})


def test_the_screen_names_the_certificate_and_the_two_records_to_remove() -> None:
    text = render(facts())
    assert f"The dashboard and the certificate for {HOST}" in text
    not_removed = text.split("Not removed:")[1]
    assert f"The two DNS records you added for {HOST} at your DNS host" in not_removed
    assert "validation record and the CNAME to CloudFront" in not_removed


def test_an_install_without_a_host_name_says_nothing_of_dns() -> None:
    text = render(facts(counts={"aws_cloudfront_distribution": 1}, dashboard_domain=""))
    assert "DNS" not in text
    assert "certificate" not in text


def ended(moto: Moto, base: Path, things: list[list[str]]) -> tuple[Target, removal.Held]:
    s3 = moto.client("s3")
    s3.create_bucket(Bucket="state", CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
    s3.put_bucket_versioning(Bucket="state", VersioningConfiguration={"Status": "Enabled"})
    for key in (STATE_KEY, KEY):
        s3.put_object(Bucket="state", Key=key, Body=b'{"resources": []}')
    first = Marker(
        "2026-12-01T00:00:00+00:00", ACCOUNT, "us-west-2", "relay", things, step=1, token="t"
    )
    made = removal.create(s3, "state", ACCOUNT, first)
    assert made is not None
    held = removal.claim(s3, "state", ACCOUNT, made, "t", deleting=True)
    return Target(link(moto), ACCOUNT, "relay", "state", base), held


def test_the_closing_text_says_to_remove_the_two_records(
    world: tuple[Moto, Sandbox], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    moto, _ = world
    arn = f"arn:aws:acm:us-east-1:{ACCOUNT}:certificate/00000000-0000-0000-0000-000000000000"
    target, held = ended(moto, tmp_path, [["aws_acm_certificate", arn]])
    assert finish(target, held, lambda step: None) is True
    said = capsys.readouterr().out
    assert "found nothing left" in said
    assert "Remove the two DNS records you added for the dashboard's host name" in said
    assert "validation record and the CNAME to CloudFront" in said


def test_the_closing_text_has_no_dns_lines_without_a_certificate(
    world: tuple[Moto, Sandbox], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    moto, _ = world
    target, held = ended(moto, tmp_path, [])
    assert finish(target, held, lambda step: None) is True
    assert "DNS" not in capsys.readouterr().out
