"""The dashboard's own host name: the rule, the answers, the settings, the variables and the wait."""

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError
from help_plain import help_of
from moto import mock_aws
from moto import settings as moto_settings

from relay_cloud import domain_step, prompts, settings
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.identity import Identity
from relay_cloud.layout import Layout
from relay_cloud.run import Run, platform_values
from relay_cloud.settings import Settings

ROOT = Path(__file__).resolve().parents[3]
VARIABLES = (ROOT / "infra" / "relay" / "variables.tf").read_text("utf-8")
PLATFORM_VARIABLES = (ROOT / "infra" / "platform" / "variables.tf").read_text("utf-8")
OUTPUTS = (ROOT / "infra" / "relay" / "outputs.tf").read_text("utf-8")
ACCOUNT = "123456789012"
HOST = "relay.example.com"
OTHER = "dashboard.example.org"
BUCKET = "state-bucket"
STORED = Settings(ACCOUNT, "us-west-2", "relay", "owner@example.com", "5")


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """botocore's own handlers with moto's ACM and S3 behind them, with no endpoint."""
    monkeypatch.delenv("AWS_ENDPOINT_URL")
    with mock_aws():
        yield


def module_rule() -> Any:
    """The rule in infra/relay/variables.tf, as a function of the host name."""
    condition = re.search(r"condition\s*=\s*var\.dashboard_domain == \"\" \|\| (.*)", VARIABLES)
    assert condition
    patterns = re.findall(r'regex\("([^"]+)", var\.dashboard_domain\)', condition[1])
    length = int(re.search(r"length\(var\.dashboard_domain\) <= (\d+)", condition[1])[1])  # type: ignore[index]
    assert len(patterns) == 2
    hostname, numeric = (re.compile(p.replace("$", r"\Z")) for p in patterns)
    return lambda name: (
        name == ""
        or (len(name) <= length and bool(hostname.match(name)) and not numeric.match(name))
    )


CORPUS = [
    "",
    HOST,
    OTHER,
    "a.b",
    "relay",
    "Relay.example.com",
    "relay.example.com.",
    ".example.com",
    "-a.example.com",
    "a-.example.com",
    "a..b",
    "1.2.3.4",
    "123.456",
    "relay.example.com/",
    "https://relay.example.com",
    "relay.example.com:8080",
    "x" * 59 + ".com",
    "x" * 60 + ".com",
    "x" * 61 + ".com",
    "xn--bcher-kva.example",
    "re_lay.example.com",
    "relay.example.com\n",
    " relay.example.com",
    "my-host.sub.example.co.uk",
]


@pytest.mark.parametrize("name", CORPUS)
def test_the_host_name_rule_is_the_modules(name: str) -> None:
    assert bool(prompts.DOMAIN.match(name)) == module_rule()(name)


def test_both_halves_of_the_rule_are_exercised() -> None:
    results = {bool(prompts.DOMAIN.match(name)) for name in CORPUS}
    assert results == {True, False}
    assert len({name for name in CORPUS if prompts.DOMAIN.match(name)}) >= 6


def never(_: str) -> str:
    raise AssertionError("asked a question that has an answer")


def at_a_terminal(monkeypatch: pytest.MonkeyPatch, on: bool = True) -> None:
    monkeypatch.setattr(prompts, "interactive", lambda: on)


def test_the_flag_sets_the_host_name_without_a_question(monkeypatch: pytest.MonkeyPatch) -> None:
    at_a_terminal(monkeypatch)
    assert domain_step.settle(HOST, None, never) == (HOST, False)


def test_an_empty_flag_keeps_the_cloudfront_address(monkeypatch: pytest.MonkeyPatch) -> None:
    at_a_terminal(monkeypatch)
    assert domain_step.settle("", None, never) == ("", False)


def test_a_first_install_at_a_terminal_is_asked_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    at_a_terminal(monkeypatch)
    answers = iter(["Not A Host", HOST])
    seen: list[str] = []

    def read(question: str) -> str:
        seen.append(question)
        return next(answers)

    assert domain_step.settle(None, None, read) == (HOST, False)
    assert len(seen) == 2
    assert "empty keeps the CloudFront address" in seen[0]
    assert "That is not valid" in capsys.readouterr().out


def test_an_empty_answer_keeps_the_cloudfront_address(monkeypatch: pytest.MonkeyPatch) -> None:
    at_a_terminal(monkeypatch)
    assert domain_step.settle(None, None, lambda _: "") == ("", False)


def test_a_first_install_with_no_terminal_and_no_flag_keeps_the_cloudfront_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at_a_terminal(monkeypatch, on=False)
    assert domain_step.settle(None, None, never) == ("", False)


def test_an_install_without_a_host_name_is_not_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    at_a_terminal(monkeypatch)
    assert domain_step.settle(None, STORED, never) == ("", False)


def test_a_bad_flag_is_refused_in_one_line() -> None:
    with pytest.raises(CloudError) as refused:
        domain_step.settle("Relay.Example.com", None, never)
    text = str(refused.value)
    assert text.startswith("--dashboard-domain 'Relay.Example.com' is not valid")
    assert "\n" not in text
    assert "no scheme" in text


def test_an_install_with_a_host_name_keeps_it_with_no_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at_a_terminal(monkeypatch)
    waiting = Settings(**{**STORED.__dict__, "dashboard_domain": HOST})
    live = Settings(**{**waiting.__dict__, "dashboard_domain_live": True})
    assert domain_step.settle(None, waiting, never) == (HOST, False)
    assert domain_step.settle(HOST, waiting, never) == (HOST, False)
    assert domain_step.settle(None, live, never) == (HOST, True)
    assert domain_step.settle(HOST, live, never) == (HOST, True)


@pytest.mark.parametrize("flag", ["", OTHER])
@pytest.mark.parametrize("live", [False, True])
def test_changing_or_removing_the_host_name_is_refused(flag: str, live: bool) -> None:
    stored = Settings(
        **{**STORED.__dict__, "dashboard_domain": HOST, "dashboard_domain_live": live}
    )
    with pytest.raises(CloudError) as refused:
        domain_step.settle(flag, stored, never)
    assert "isn't supported yet" in str(refused.value)
    assert HOST in str(refused.value)


def test_a_host_name_can_be_added_to_an_install_that_has_none() -> None:
    assert domain_step.settle(HOST, STORED, never) == (HOST, False)


OLD_DOCUMENT = {
    "account": ACCOUNT,
    "created_by": "relay-cloud",
    "format": 1,
    "month_limit_usd": "5",
    "name_prefix": "relay",
    "owner_email": "owner@example.com",
    "region": "us-west-2",
    "worker_enabled": True,
    "worker_release": "a" * 40,
    "worker_zone": "us-west-2a",
}


def bucket(s3: Any) -> None:
    s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "us-west-2"})


def test_a_document_from_before_the_fields_reads_with_both_at_their_defaults(aws: None) -> None:
    s3 = boto3.client("s3", region_name="us-west-2")
    bucket(s3)
    settings.put_json(s3, BUCKET, settings.KEY, ACCOUNT, OLD_DOCUMENT)
    found = settings.read(s3, BUCKET, ACCOUNT)
    assert found is not None
    assert (found.dashboard_domain, found.dashboard_domain_live) == ("", False)
    assert found.worker_zone == "us-west-2a"
    assert found.format == 1


def test_the_host_name_and_its_state_survive_a_write_and_a_read(aws: None) -> None:
    s3 = boto3.client("s3", region_name="us-west-2")
    bucket(s3)
    for live in (False, True):
        stored = Settings(
            **{**STORED.__dict__, "dashboard_domain": HOST, "dashboard_domain_live": live}
        )
        settings.write(s3, BUCKET, stored)
        assert settings.read(s3, BUCKET, ACCOUNT) == stored
    body = s3.get_object(Bucket=BUCKET, Key=settings.KEY)["Body"].read()
    document = json.loads(body)
    assert document["dashboard_domain"] == HOST
    assert document["dashboard_domain_live"] is True
    assert document["format"] == 1


def declared(source: str) -> set[str]:
    return set(re.findall(r'^variable "(\w+)"', source, re.M))


def values(**changes: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "region": "us-west-2",
        "prefix": "relay",
        "email": "owner@example.com",
        "principal_arn": f"arn:aws:iam::{ACCOUNT}:user/owner",
        "month_limit": "5",
        "worker": None,
        "artifact": {"filename": "api.zip"},
        "broker": {"filename": "broker.zip"},
    }
    return platform_values(**{**base, **changes})


def test_no_host_name_leaves_both_variables_out() -> None:
    found = values()
    assert "dashboard_domain" not in found
    assert "dashboard_domain_live" not in found


def test_the_first_apply_passes_the_host_name_not_live() -> None:
    found = values(dashboard_domain=HOST)
    assert found["dashboard_domain"] == HOST
    assert found["dashboard_domain_live"] is False


def test_the_second_apply_passes_it_live() -> None:
    found = values(dashboard_domain=HOST, dashboard_domain_live=True)
    assert (found["dashboard_domain"], found["dashboard_domain_live"]) == (HOST, True)


def test_every_variable_it_passes_is_one_the_platform_declares() -> None:
    found = values(dashboard_domain=HOST, dashboard_domain_live=True)
    assert set(found) <= declared(PLATFORM_VARIABLES)
    assert {"dashboard_domain", "dashboard_domain_live"} <= declared(VARIABLES)


def a_run(tmp_path: Path, domain: str, live: bool) -> Run:
    return Run(
        tmp_path,
        tmp_path,
        Connection("stand-in", "us-west-2"),
        Identity(ACCOUNT, "caller", f"arn:aws:iam::{ACCOUNT}:user/owner"),
        Layout.for_target(tmp_path, ACCOUNT, "us-west-2", "relay"),
        {},
        "relay",
        "owner@example.com",
        "5",
        BUCKET,
        None,
        domain,
        live,
    )


def test_a_run_hands_its_host_name_to_the_platform(tmp_path: Path) -> None:
    waiting = a_run(tmp_path, HOST, False).platform_variables({"filename": "a"})
    assert (waiting["dashboard_domain"], waiting["dashboard_domain_live"]) == (HOST, False)
    live = a_run(tmp_path, HOST, True).platform_variables({"filename": "a"})
    assert live["dashboard_domain_live"] is True
    assert "dashboard_domain" not in a_run(tmp_path, "", False).platform_variables(
        {"filename": "a"}
    )


def test_the_validation_output_has_the_keys_the_module_prints() -> None:
    printed = re.search(r"tomap\(\{(.*?)\}\)", OUTPUTS, re.S)
    assert printed
    assert tuple(re.findall(r"^\s+(\w+)\s+=", printed[1], re.M)) == domain_step.RECORD_KEYS


def outputs(**changes: Any) -> dict[str, Any]:
    """`tofu output -json` for a platform with a host name, as it prints a map and strings."""
    record = {"name": "_a.relay.example.com.", "type": "CNAME", "value": "_b.acm-validations.aws."}
    found: dict[str, Any] = {
        "dashboard_certificate_validation": {
            "value": record,
            "type": ["map", "string"],
            "sensitive": False,
        },
        "dashboard_certificate_arn": {
            "value": "arn:aws:acm:us-east-1:1:certificate/x",
            "type": "string",
        },
        "dashboard_cname_target": {"value": "d111111abcdef8.cloudfront.net", "type": "string"},
    }
    return {**found, **changes}


def test_the_validation_record_is_read_from_the_output() -> None:
    assert domain_step.validation_record(outputs()) == {
        "name": "_a.relay.example.com.",
        "type": "CNAME",
        "value": "_b.acm-validations.aws.",
    }


@pytest.mark.parametrize(
    "value", [{}, {"name": "x"}, "", None, {"name": "x", "type": "", "value": "y"}]
)
def test_an_output_without_a_whole_record_is_refused(value: Any) -> None:
    with pytest.raises(CloudError, match="no validation record"):
        domain_step.validation_record(outputs(dashboard_certificate_validation={"value": value}))


def test_the_records_are_printed_for_the_owner(capsys: pytest.CaptureFixture[str]) -> None:
    domain_step.say_validation(HOST, outputs())
    first = capsys.readouterr().out
    assert HOST in first
    assert "Name   _a.relay.example.com." in first
    assert "Type   CNAME" in first
    assert "Value  _b.acm-validations.aws." in first
    domain_step.say_cname(HOST, outputs())
    second = capsys.readouterr().out
    assert f"Name   {HOST}" in second
    assert "Value  d111111abcdef8.cloudfront.net" in second


class Time:
    """A clock that only the waits move, and what happened during them."""

    def __init__(self, on_sleep: Any = None) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []
        self.on_sleep = on_sleep

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep:
            self.on_sleep(self)


def certificate() -> str:
    acm = boto3.client("acm", region_name="us-east-1")
    return str(acm.request_certificate(DomainName=HOST, ValidationMethod="DNS")["CertificateArn"])


def wait(arn: str, time: Time, **options: Any) -> None:
    domain_step.wait_for_certificate(
        Connection("stand-in", "us-west-2"),
        arn,
        HOST,
        sleep=time.sleep,
        clock=time.clock,
        **options,
    )


def test_a_certificate_that_is_issued_ends_the_wait_at_once(
    aws: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(moto_settings, "ACM_VALIDATION_WAIT", 0)
    time = Time()
    wait(certificate(), time)
    assert time.sleeps == []
    assert "is issued" in capsys.readouterr().out


def test_the_wait_polls_every_15_seconds_until_acm_issues_it(
    aws: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(moto_settings, "ACM_VALIDATION_WAIT", 3600)

    def record_lands(time: Time) -> None:
        if time.now >= 200:
            monkeypatch.setattr(moto_settings, "ACM_VALIDATION_WAIT", 0)

    time = Time(record_lands)
    wait(certificate(), time)
    assert set(time.sleeps) == {15}
    assert 200 <= time.now < 230
    said = capsys.readouterr().out
    assert said.count("waiting for the certificate") == 3
    assert "is issued" in said


def test_thirty_minutes_without_the_record_end_in_an_error_that_says_run_me_again(
    aws: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(moto_settings, "ACM_VALIDATION_WAIT", 3600)
    time = Time()
    with pytest.raises(CloudError) as ended:
        wait(certificate(), time)
    text = str(ended.value)
    assert "don't see the validation record" in text
    assert "30 minutes" in text
    assert "run me again and I'll pick up where I stopped" in text
    assert time.now == 30 * 60
    assert "is issued" not in capsys.readouterr().out


def test_ctrl_c_during_the_wait_reaches_the_caller_untouched(
    aws: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(moto_settings, "ACM_VALIDATION_WAIT", 3600)

    def interrupt(_: Time) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        wait(certificate(), Time(interrupt))


def test_the_wait_reads_acm_in_us_east_1_whatever_the_installs_region(
    aws: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(moto_settings, "ACM_VALIDATION_WAIT", 0)
    arn = certificate()
    wait(arn, Time())
    other = boto3.client("acm", region_name="us-west-2")
    with pytest.raises(ClientError):
        other.describe_certificate(CertificateArn=arn)


@pytest.mark.parametrize("status", ["FAILED", "VALIDATION_TIMED_OUT", "REVOKED"])
def test_a_certificate_that_will_never_issue_ends_the_wait(aws: None, status: str) -> None:
    from moto.acm.models import acm_backends

    arn = certificate()
    acm_backends[ACCOUNT]["us-east-1"]._certificates[arn].status = status
    with pytest.raises(CloudError, match=status):
        wait(arn, Time())


class Failing:
    def __init__(self, code: str, times: int) -> None:
        self.code, self.times, self.calls = code, times, 0

    def describe_certificate(self, **_: Any) -> dict[str, Any]:
        self.calls += 1
        if self.calls <= self.times:
            raise ClientError({"Error": {"Code": self.code}}, "DescribeCertificate")
        return {"Certificate": {"Status": "ISSUED"}}


def failing_wait(monkeypatch: pytest.MonkeyPatch, error: Failing, time: Time) -> None:
    class Client:
        def client(self, _: str) -> Failing:
            return error

    monkeypatch.setattr(domain_step, "replace", lambda *_, **__: Client())
    domain_step.wait_for_certificate(
        Connection("stand-in", "us-west-2"), "arn", HOST, sleep=time.sleep, clock=time.clock
    )


def test_a_read_that_fails_for_a_while_is_tried_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error, time = Failing("ThrottlingException", 3), Time()
    failing_wait(monkeypatch, error, time)
    assert error.calls == 4
    assert time.sleeps == [5, 5, 5]


def test_a_read_that_keeps_failing_ends_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(CloudError, match="kept failing for 5 minutes"):
        failing_wait(monkeypatch, Failing("ThrottlingException", 10**6), Time())


def test_an_expired_sign_in_ends_the_wait_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    error = Failing("ExpiredToken", 10)
    with pytest.raises(CloudError, match="sign-in has expired"):
        failing_wait(monkeypatch, error, Time())
    assert error.calls == 1


def test_up_help_names_the_flag_and_what_the_owner_does() -> None:
    text = help_of("up")
    assert "--dashboard-domain TEXT" in text
    assert "Serve the dashboard on your own host name" in text
    assert "two DNS records that you add" in text
    assert "can't be changed or removed yet" in text
    assert "waits up to 30 minutes" in text
    assert domain_step.WAIT_SECONDS == 30 * 60
    assert domain_step.POLL_SECONDS == 15


def test_down_help_says_the_dns_records_stay() -> None:
    assert "DNS records you added" in help_of("down")
