"""What `up`, `update` and `status` say about the dashboard's own host name."""

import socket
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from relay_cloud import dns_check, screen, status, status_screen, update_screen
from relay_cloud.plans import Plan
from relay_cloud.settings import Settings
from relay_cloud.standin import StandIn
from relay_cloud.status_read import Unread
from relay_cloud.survey import Machine, Site, Survey

HOST = "relay.example.com"
CLOUDFRONT = "https://d111111abcdef8.cloudfront.net/"
HEAD = "a" * 40


def facts_for(**changes: Any) -> update_screen.Facts:
    survey = Survey((), Site(0, 0, False), Machine(HEAD, None, HEAD))
    return update_screen.Facts(
        "123456789012",
        "us-west-2",
        "work",
        "arn:aws:iam::123456789012:user/owner",
        HEAD,
        changes.pop("plan", Plan({}, {})),
        survey,
        **changes,
    )


def status_facts(**changes: Any) -> status_screen.Facts:
    found: dict[str, Any] = {
        "account": "123456789012",
        "region": "us-west-2",
        "prefix": "relay",
        "now": datetime(2026, 12, 7, 18, 52, tzinfo=UTC),
        "owner_email": "owner@example.com",
        "month_limit": "5",
        "machine": None,
        "worker_off": True,
        "worker": None,
        "api_version": "0.14.2",
        "newest": "0.15.0",
        "release": None,
        "behind": None,
        "recorded": dict.fromkeys(("api", "broker", "lifecycle", "notify"), HEAD),
        "dashboard": CLOUDFRONT,
        "dashboard_present": True,
        "notices": [],
        "app": (True, True),
        "repositories": "a/b",
        "spend": {"settled_usd": "0", "held_usd": "0", "limit_usd": "5", "unusable": 0},
    }
    return status_screen.Facts(**{**found, **changes})


def plan_screen(**changes: Any) -> str:
    return screen.render(
        screen.Facts(
            account="123456789012",
            region="us-west-2",
            profile="work",
            caller="arn:aws:iam::123456789012:user/me",
            prefix="relay",
            email="owner@example.com",
            month_limit="5",
            state_bucket="relay-tfstate-x",
            bucket_plan=None,
            plan=Plan(
                {"aws_acm_certificate.dashboard": ("create",)},
                {"aws_acm_certificate.dashboard": "aws_acm_certificate"},
            ),
            dashboard_files=0,
            user_missing=False,
            **changes,
        )
    )


def test_the_plan_screen_names_the_certificate_and_the_host_name_and_the_two_records() -> None:
    text = plan_screen(dashboard_domain=HOST)
    line = next(row for row in text.splitlines() if "Dashboard host name" in row)
    assert HOST in line
    assert "certificate" in line
    assert "us-east-1" in line
    assert "only after you add two DNS records" in line
    assert "Until then it stays on its CloudFront address" in line
    assert text.index(line) < text.index("Cost:")
    assert "Dashboard: a CloudFront site and the bucket behind it (1 resource)" in text


def test_the_plan_screen_has_no_host_name_line_without_one_or_once_it_is_live() -> None:
    assert "Dashboard host name" not in plan_screen()
    assert "Dashboard host name" not in plan_screen(
        dashboard_domain=HOST, dashboard_domain_live=True
    )


def test_update_says_the_dashboard_is_served_on_the_host_name_when_it_is_live() -> None:
    text = update_screen.render(
        facts_for(dashboard_domain=HOST, dashboard_domain_live=True, plan=Plan({}, {}))
    )
    assert f"The dashboard is served on your own host name, https://{HOST}/." in text


def test_update_says_the_host_name_waits_for_its_certificate_when_it_is_not_live() -> None:
    text = update_screen.render(facts_for(dashboard_domain=HOST))
    assert f"The dashboard's host name {HOST} is waiting for its certificate" in text
    assert "https://" not in text.split("waiting")[0].split("The dashboard's")[-1]
    assert "Run `uv run relay-cloud up`" in text


def test_update_says_nothing_of_a_host_name_when_there_is_none() -> None:
    assert "host name" not in update_screen.render(facts_for())


def test_status_shows_the_custom_address_when_it_is_live() -> None:
    line = status_screen.dashboard_line(
        status_facts(domain=HOST, domain_live=True, dashboard=f"https://{HOST}/")
    )
    assert (line.label, line.text, line.problem) == ("Dashboard", [f"https://{HOST}/"], False)


TARGET = "d111111abcdef8.cloudfront.net"
RECORD = f"CNAME {HOST} -> {TARGET}"


def record_text(found: Any) -> list[str]:
    return status_screen.dashboard_line(
        status_facts(
            domain=HOST,
            domain_live=True,
            dashboard=f"https://{HOST}/",
            cname_target=TARGET,
            cname_found=found,
        )
    ).text


def test_status_says_the_record_is_in_place_when_the_lookup_finds_it() -> None:
    assert record_text("D111111ABCDEF8.cloudfront.net.") == [
        f"https://{HOST}/",
        f"The DNS record is in place: {RECORD}",
    ]


@pytest.mark.parametrize(
    ("found", "says"),
    [
        ("d222222abcdef8.cloudfront.net", "it points at d222222abcdef8.cloudfront.net"),
        (HOST, f"{HOST} has no CNAME"),
        ("", f"{HOST} doesn't resolve"),
        (None, ""),
    ],
)
def test_status_shows_the_record_to_check_when_the_lookup_finds_another(
    found: Any, says: str
) -> None:
    text = record_text(found)
    assert text[0] == f"https://{HOST}/"
    assert text[1].startswith(f"Check the DNS record: it should be {RECORD}")
    assert says in text[1]
    assert "in place" not in text[1]


def test_status_says_the_record_could_not_be_checked_and_shows_it() -> None:
    assert record_text(Unread("the lookup took longer than 4 seconds"))[1] == (
        f"Couldn't check the DNS record (the lookup took longer than 4 seconds). It should be {RECORD}"
    )


def test_the_lookup_reads_the_name_the_resolver_ends_at() -> None:
    seen: list[str] = []

    def resolver(host: str) -> tuple[str, list[str], list[str]]:
        seen.append(host)
        return (TARGET + ".", [], ["192.0.2.1"])

    assert dns_check.cname_of(HOST, resolve=resolver) == TARGET
    assert seen == [HOST]


def addresses(table: dict[str, list[str]]) -> Any:
    def resolver(host: str) -> tuple[str, list[str], list[str]]:
        return (host, [], table[host])

    return resolver


def test_an_alias_record_to_the_distribution_reads_as_pointing_at_it() -> None:
    same = addresses({HOST: ["192.0.2.1", "192.0.2.2"], TARGET: ["192.0.2.2", "192.0.2.3"]})
    found = dns_check.cname_of(HOST, TARGET, resolve=same)
    assert dns_check.points_at(found, TARGET)
    assert "in place" in record_text(found)[1]


def test_an_address_record_elsewhere_is_still_checked() -> None:
    other = addresses({HOST: ["198.51.100.1"], TARGET: ["192.0.2.2"]})
    found = dns_check.cname_of(HOST, TARGET, resolve=other)
    assert found == HOST
    assert f"{HOST} has no CNAME" in record_text(found)[1]


def test_the_target_is_only_resolved_for_a_name_with_no_cname() -> None:
    seen: list[str] = []

    def resolver(host: str) -> tuple[str, list[str], list[str]]:
        seen.append(host)
        return (TARGET, [], ["192.0.2.1"])

    assert dns_check.cname_of(HOST, TARGET, resolve=resolver) == TARGET
    assert seen == [HOST]


def test_a_name_the_resolver_does_not_know_is_empty() -> None:
    def resolver(host: str) -> tuple[str, list[str], list[str]]:
        raise socket.gaierror(socket.EAI_NONAME, "not known")

    assert dns_check.cname_of(HOST, resolve=resolver) == ""


def test_a_resolver_that_fails_or_hangs_is_unread() -> None:
    def broken(host: str) -> tuple[str, list[str], list[str]]:
        raise socket.gaierror(socket.EAI_AGAIN, "try again")

    def slow(host: str) -> tuple[str, list[str], list[str]]:
        threading.Event().wait(5)
        return (TARGET, [], [])

    assert isinstance(dns_check.cname_of(HOST, resolve=broken), Unread)
    hung = dns_check.cname_of(HOST, resolve=slow, seconds=0.05)
    assert isinstance(hung, Unread)
    assert "longer than 0.05 seconds" in hung.why


def test_status_says_it_is_waiting_for_the_certificate_when_it_is_not_live() -> None:
    line = status_screen.dashboard_line(status_facts(domain=HOST))
    assert line.text == [
        CLOUDFRONT,
        f"Waiting for the certificate for {HOST}. Run `uv run relay-cloud up` to carry on.",
    ]
    assert line.problem


def test_status_prints_the_waiting_line_on_its_screen() -> None:
    text, attention = status_screen.render(status_facts(domain=HOST))
    assert f"Waiting for the certificate for {HOST}" in text
    assert attention


def test_status_is_unchanged_without_a_host_name() -> None:
    line = status_screen.dashboard_line(status_facts())
    assert (line.text, line.problem) == ([CLOUDFRONT], False)


def stored_with(live: bool) -> Settings:
    return Settings(
        "123456789012",
        "us-west-2",
        "relay",
        "o@example.com",
        "5",
        dashboard_domain=HOST,
        dashboard_domain_live=live,
    )


def test_status_asks_dns_only_for_a_live_host_name_with_a_record_to_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []

    def ask(host: str, target: str) -> str:
        assert target == TARGET
        asked.append(host)
        return TARGET

    monkeypatch.setattr(dns_check, "cname_of", ask)
    found: Any = SimpleNamespace(state=None)
    assert status._cname_found(stored_with(True), found, TARGET, None) == TARGET
    assert status._cname_found(stored_with(False), found, TARGET, None) is None
    assert status._cname_found(stored_with(True), found, "", None) is None
    assert asked == [HOST]
    under = status._cname_found(stored_with(True), found, TARGET, StandIn("http://127.0.0.1:1"))
    assert isinstance(under, Unread)
    assert asked == [HOST]
