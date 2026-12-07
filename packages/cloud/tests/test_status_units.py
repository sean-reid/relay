"""What `status` says for each answer its sources can give."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from relay_cloud import status_screen
from relay_cloud.status_read import Machine, Notice, SignedOut, Unread
from relay_cloud.status_screen import Facts

ACCOUNT = "123456789012"
NOW = datetime(2026, 12, 7, 18, 52, tzinfo=UTC)
SHA = "1a2b3c4d5e6f" + "0" * 28


def facts(**changes: Any) -> Facts:
    base: dict[str, Any] = {
        "account": ACCOUNT,
        "region": "us-west-2",
        "prefix": "relay",
        "now": NOW,
        "owner_email": "owner@example.com",
        "month_limit": "5",
        "machine": Machine("stopped", NOW - timedelta(minutes=12)),
        "worker": {"state": "asleep", "since": "2026-12-07T18:40:00Z", "reason": "idle"},
        "api_version": "0.14.2",
        "newest": "0.15.0",
        "release": SHA,
        "behind": ("behind", 12),
        "dashboard": "https://d111111abcdef8.cloudfront.net/",
        "dashboard_present": True,
        "notices": [
            Notice("notice", "owner@example.com", "confirmed"),
            Notice("alarm", "owner@example.com", "confirmed"),
        ],
        "app": (True, True),
        "repositories": "sean-reid/relay,sean-reid/site",
        "spend": {"settled_usd": "1.20", "held_usd": "0.40", "limit_usd": "5", "unusable": 0},
    }
    return Facts(**{**base, **changes})


def screen(**changes: Any) -> tuple[str, bool]:
    return status_screen.render(facts(**changes))


def test_a_healthy_install_reads_as_one_screen() -> None:
    text, attention = screen()
    assert text == "\n".join(
        [
            f"relay in account {ACCOUNT}, us-west-2 (prefix relay)",
            "",
            "Worker      Asleep since 18:40 UTC today, because it had no work. It wakes when there is work.",
            "            The machine is stopped. Last heard from 18:40 UTC today.",
            "Versions    API 0.14.2. The newest release is 0.15.0. Worker is set to release "
            "1a2b3c4d5e6f, 12 commits behind main.",
            "Dashboard   https://d111111abcdef8.cloudfront.net/",
            "Notices     owner@example.com has confirmed the notice emails. "
            "owner@example.com has confirmed the alarm emails.",
            "GitHub App  An App is stored: its id and key are in Parameter Store. "
            "I didn't ask GitHub about it.",
            "            Allowed repositories: sean-reid/relay, sean-reid/site.",
            "Spend       $1.20 of $5 model spend this month ($0.40 held for work in progress).",
            "",
            "Checked at 18:52 UTC. Nothing in AWS was changed.",
        ]
    )
    assert not attention


@pytest.mark.parametrize(
    ("worker", "says", "attention"),
    [
        (
            {"state": "working", "since": "2026-12-07T18:20:00Z"},
            "Awake and working since 18:20 UTC today.",
            False,
        ),
        (
            {"state": "starting", "since": "2026-12-07T18:45:00Z", "late": False},
            "Starting since 18:45 UTC today.",
            False,
        ),
        (
            {"state": "starting", "since": "2026-12-07T18:45:00Z", "late": True},
            "Starting since 18:45 UTC today. It is late.",
            True,
        ),
        (
            {"state": "silent", "last_seen": "2026-12-06T10:05:00Z"},
            "Silent. Last heard from 10:05 UTC yesterday. "
            "If it should be awake, check the alarm email.",
            True,
        ),
        ({"state": "none"}, "Not started yet.", False),
        (
            {
                "state": "asleep",
                "since": "2026-12-07T18:40:00Z",
                "reason": "owner",
                "wake_at": "2026-12-08T09:00:00Z",
            },
            "Asleep since 18:40 UTC today, because it is waiting on you. "
            "It wakes at 09:00 UTC on 2026-12-08.",
            False,
        ),
        (
            {"state": "asleep", "since": "2026-12-07T18:40:00Z", "reason": "month"},
            "Asleep since 18:40 UTC today, because this month's spend limit is reached.",
            True,
        ),
        (
            {"state": "asleep", "since": "2026-12-07T18:40:00Z", "reason": "damaged"},
            "because the runs it holds are damaged",
            True,
        ),
    ],
)
def test_each_state_the_api_can_name_has_its_own_words(
    worker: dict[str, Any], says: str, attention: bool
) -> None:
    text, needs = screen(worker=worker)
    assert says in text
    assert needs is attention


def test_an_alert_is_shown_and_needs_the_owner() -> None:
    worker = {
        "state": "asleep",
        "since": "2026-12-07T18:40:00Z",
        "reason": "idle",
        "alert": {"kind": "update_failed", "at": "2026-12-07T17:00:00Z"},
    }
    text, needs = screen(worker=worker)
    assert "Alert: the worker's code update failed, since 17:00 UTC today." in text
    assert needs


def test_without_a_sign_in_the_worker_and_the_spend_say_they_could_not_be_read() -> None:
    gone = SignedOut("not logged in")
    text, needs = screen(worker=gone, spend=gone)
    assert "Couldn't ask the worker what it is doing: not logged in." in text
    assert "The machine is stopped. Last heard from 18:40 UTC today." in text
    assert "Couldn't read this month's spend: not logged in. The limit is set to $5." in text
    assert "Sign in to see the worker's state and the month's spend: uv run agentctl login" in text
    assert needs
    assert "relay login" not in text


def test_a_source_that_cannot_be_read_is_never_worded_as_fine() -> None:
    down = Unread("ConnectionError")
    unread = {
        "machine": down,
        "worker": down,
        "api_version": down,
        "newest": down,
        "release": down,
        "dashboard_present": down,
        "notices": [Notice("notice", None, down), Notice("alarm", None, down)],
        "app": down,
        "spend": down,
    }
    text, needs = screen(**unread)
    for line in status_screen.lines(facts(**unread)):
        assert any("Couldn't" in part for part in line.text), line.label
        assert line.problem, line.label
    assert "confirmed" not in text
    assert "Allowed repositories" not in text
    assert needs


def test_an_email_that_is_not_confirmed_says_what_to_click() -> None:
    text, needs = screen(
        notices=[
            Notice("notice", "owner@example.com", "confirmed"),
            Notice("alarm", "owner@example.com", "pending"),
        ]
    )
    assert (
        "The alarm emails to owner@example.com are NOT confirmed: open the message from AWS and "
        "click Confirm."
    ) in text
    assert needs


def test_an_app_is_stored_or_not_and_no_repository_is_allowed_means_none() -> None:
    assert "No GitHub App is stored." in screen(app=(False, False))[0]
    assert "Only half of an App is stored: its key is missing." in screen(app=(True, False))[0]
    text, needs = screen(repositories=",")
    assert "No repositories are allowed, so every token request is refused." in text
    assert needs


def test_a_commit_behind_main_and_one_that_main_lacks_are_said_apart() -> None:
    assert "level with main" in screen(behind=("identical", 0))[0]
    assert "1 commit behind main" in screen(behind=("behind", 1))[0]
    text, needs = screen(behind=None)
    assert "which GitHub's main doesn't have" in text
    assert needs
    text, needs = screen(behind=Unread("URLError"))
    assert "couldn't compare it with main (URLError)" in text
    assert needs


def test_spend_says_when_some_records_could_not_be_read() -> None:
    text, needs = screen(spend={"settled_usd": "1.20", "held_usd": "0.00", "unusable": 2})
    assert "$1.20 of $5 model spend this month. 2 records couldn't be read" in text
    assert needs


def test_a_distribution_the_account_lacks_is_not_called_a_dashboard() -> None:
    text, needs = screen(dashboard_present=False)
    assert "CloudFront has no distribution with the id the state records." in text
    assert needs
