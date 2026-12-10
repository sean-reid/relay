"""What `up`, `update` and `status` say about the dashboard's own host name."""

from datetime import UTC, datetime
from typing import Any

from relay_cloud import screen, status_screen, update_screen
from relay_cloud.plans import Plan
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


def test_status_names_the_cname_record_a_live_host_name_needs() -> None:
    line = status_screen.dashboard_line(
        status_facts(
            domain=HOST,
            domain_live=True,
            dashboard=f"https://{HOST}/",
            cname_target="d111111abcdef8.cloudfront.net",
        )
    )
    assert line.text == [
        f"https://{HOST}/",
        f"Needs a DNS record: CNAME {HOST} -> d111111abcdef8.cloudfront.net",
    ]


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
