"""What `status` says for each answer its sources can give."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from relay_cloud import status_screen
from relay_cloud.status_read import ImageBuildFailed, Machine, Notice, Ran, SignedOut, Unread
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
        "worker_off": False,
        "worker": {"state": "asleep", "since": "2026-12-07T18:40:00Z", "reason": "idle"},
        "api_version": "0.14.2",
        "newest": "0.15.0",
        "release": SHA,
        "behind": ("behind", 12),
        "recorded": dict.fromkeys(("api", "broker", "lifecycle", "notify"), SHA),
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
            "Versions    API 0.14.2. The newest release is 0.15.0. Every function and the worker's release at "
            "1a2b3c4d5e6f, 12 commits behind main.",
            "Dashboard   https://d111111abcdef8.cloudfront.net/",
            "Notices     owner@example.com has confirmed the notice emails. "
            "owner@example.com has confirmed the alarm emails.",
            "GitHub App  An App is stored: its id and key are in Parameter Store. "
            "I didn't ask GitHub about it.",
            "            Allowed repositories: sean-reid/relay, sean-reid/site.",
            "Spend       $1.20 of $5.00 model spend this month ($0.40 held for work in progress).",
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
            True,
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
    text, needs = screen(
        worker=worker,
        machine=Machine(
            "running" if worker["state"] in ("working", "starting") else "stopped",
            NOW - timedelta(minutes=1),
        ),
    )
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
    assert (
        "Sign in to see the worker's state and the month's spend: `uv run agentctl login`" in text
    )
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
        "recorded": down,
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
    assert "$1.20 of $5.00 model spend this month. 2 records couldn't be read" in text
    assert needs


def test_a_distribution_the_account_lacks_is_not_called_a_dashboard() -> None:
    text, needs = screen(dashboard_present=False)
    assert "CloudFront has no distribution with the id the state records." in text
    assert needs


def test_a_machine_that_is_changing_state_is_not_a_disagreement() -> None:
    asleep = {"state": "asleep", "since": "2026-12-07T18:50:00Z", "reason": "idle"}
    working = {"state": "working", "since": "2026-12-07T18:00:00Z"}
    for state in ("stopping", "pending", "shutting-down"):
        text, _ = screen(worker=working, machine=Machine(state, None))
        assert "disagree" not in text
    text, _ = screen(worker=asleep, machine=Machine("running", None))
    assert "disagree" not in text
    old = {"state": "asleep", "since": "2026-12-07T16:00:00Z", "reason": "idle"}
    text, needs = screen(worker=old, machine=Machine("running", None))
    assert "The API says the worker is asleep, and EC2 says the machine is running." in text
    assert needs
    text, needs = screen(worker={"state": "none"}, machine=Machine("terminated", None))
    assert "The machine is terminated." in text
    assert needs


def test_a_machine_that_is_gone_is_said_without_a_promise_to_try_again() -> None:
    text, needs = screen(machine=Machine("gone", None))
    assert "The machine is gone: EC2 no longer knows it." in text
    assert "try again" not in text
    assert needs


def test_the_address_that_has_not_confirmed_is_the_one_named() -> None:
    from relay_cloud import status_read
    from relay_cloud.inventory import parse

    class Pages:
        def paginate(self, TopicArn: str) -> list[dict[str, Any]]:  # noqa: N803
            return [
                {
                    "Subscriptions": [
                        {
                            "Protocol": "email",
                            "Endpoint": "first@example.com",
                            "SubscriptionArn": "a",
                        },
                        {
                            "Protocol": "email",
                            "Endpoint": "second@example.com",
                            "SubscriptionArn": "PendingConfirmation",
                        },
                        {"Protocol": "lambda", "Endpoint": "arn:fn", "SubscriptionArn": "b"},
                    ]
                }
            ]

    class Sns:
        def get_paginator(self, name: str) -> Pages:
            return Pages()

    held = parse('{"resources": [], "outputs": {"topic_arn": {"value": "arn:topic"}}}')
    [found] = status_read.notices(Sns(), held)
    assert (found.email, found.state) == ("second@example.com", "pending")
    text, _ = screen(notices=[found])
    assert "The notice emails to second@example.com are NOT confirmed" in text


def test_answers_with_an_odd_shape_are_unread_lines() -> None:
    from relay_cloud import status_read

    odd = status_read.Unread
    shapes: list[Any] = [
        None,
        [],
        "text",
        {"state": "x"},
        {"state": "asleep"},
        {"state": "none", "alert": 3},
    ]
    for shape in shapes:
        assert isinstance(status_read.worker(shape), odd), shape
    assert status_read.worker({"state": "none"}) == {"state": "none"}
    bad: tuple[Any, ...] = (
        {},
        {"settled_usd": 3},
        {"settled_usd": "1e9"},
        {"settled_usd": "1", "held_usd": "x"},
        {"settled_usd": "1", "unusable": -1},
    )
    for answer in bad:
        assert isinstance(status_read.budget(answer), odd), answer
    assert not isinstance(status_read.budget({"settled_usd": "1.50", "limit_usd": None}), odd)
    assert isinstance(status_read.commit("not a commit"), odd)
    assert isinstance(status_read.repositories("a/b,c d"), odd)
    assert status_read.repositories(",") == ","


def test_a_read_that_runs_out_of_time_is_unread_and_asks_nothing() -> None:
    from relay_cloud import status_read

    spent = status_read.Budget(0)
    gone = status_read.Unread(status_read.OUT_OF_TIME)
    assert status_read.health("http://127.0.0.1:9", spent) == gone
    assert status_read.newest(None, spent) == gone
    assert status_read.behind("a" * 40, None, spent) == gone


def test_a_dropped_http_connection_is_an_unread_line(monkeypatch: pytest.MonkeyPatch) -> None:
    import http.client
    import urllib.request

    from relay_cloud import status_read

    def drop(*a: Any, **k: Any) -> Any:
        raise http.client.RemoteDisconnected("gone")

    monkeypatch.setattr(urllib.request, "urlopen", drop)
    spent = status_read.Budget()
    assert isinstance(status_read.health("http://127.0.0.1:9", spent), status_read.Unread)
    assert isinstance(status_read.newest(None, spent), status_read.Unread)
    assert isinstance(status_read.behind("a" * 40, None, spent), status_read.Unread)


def test_what_is_printed_has_no_control_characters(capsys: pytest.CaptureFixture[str]) -> None:
    from relay_cloud import prompts

    prompts.say("ok\x1b[31m red‮ evil\x07\tkept\nline")
    prompts.warn("err\x1b]0;title\x07")
    shown = capsys.readouterr()
    assert shown.out == "ok?[31m red? evil?\tkept\nline\n"
    assert shown.err == "err?]0;title?\n"


def test_an_install_with_no_worker_is_healthy_and_says_so_without_a_release() -> None:
    text, needs = screen(
        worker_off=True,
        machine=None,
        worker=None,
        release=None,
        behind=("identical", 0),
        recorded={"api": SHA},
        spend={"settled_usd": "0.00", "held_usd": "0.00", "limit_usd": "5", "unusable": 0},
    )
    assert "Worker      No worker was set up." in text
    assert "Worker is set to release" not in text
    assert "release is not set" not in text
    assert not needs


def test_the_app_line_says_what_relay_cannot_do_and_the_command_that_fixes_it() -> None:
    text, _ = screen(app=(False, False))
    assert (
        "No GitHub App is stored. Until one is, relay can't open pull requests by itself. "
        "Run `uv run relay-cloud up` to set one up."
    ) in text


OTHER = "0639bc59afee" + "0" * 28


def test_parts_at_one_commit_are_said_once_and_a_single_function_is_named() -> None:
    text, needs = screen(behind=("identical", 0))
    assert "Every function and the worker's release at 1a2b3c4d5e6f, level with main." in text
    assert not needs
    text, needs = screen(
        worker_off=True,
        machine=None,
        worker=None,
        release=None,
        recorded={"api": SHA},
        behind=("identical", 0),
    )
    assert "API at 1a2b3c4d5e6f, level with main." in text
    assert not needs


def test_parts_at_different_commits_are_listed_and_need_the_owner() -> None:
    recorded = {"api": OTHER, "broker": SHA, "lifecycle": SHA, "notify": SHA}
    text, needs = screen(recorded=recorded)
    assert (
        "Parts run different commits: API 0639bc59afee, token function 1a2b3c4d5e6f, "
        "lifecycle function 1a2b3c4d5e6f, notify function 1a2b3c4d5e6f, worker "
        "1a2b3c4d5e6f. Run `uv run relay-cloud update`."
    ) in text
    assert needs


def test_a_function_with_no_record_says_so_and_needs_the_owner() -> None:
    text, needs = screen(recorded={"api": None, "broker": SHA, "lifecycle": SHA, "notify": SHA})
    assert "The API's commit isn't recorded. Run `uv run relay-cloud update`." in text
    assert needs
    text, needs = screen(recorded={"api": None, "broker": None, "lifecycle": SHA, "notify": SHA})
    assert (
        "The commits of the API and the token function aren't recorded. "
        "Run `uv run relay-cloud update`."
    ) in text
    assert needs


OLD = "0639bc59afee" + "0" * 28
SET = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


def took(
    *,
    launched: datetime | None,
    slept: datetime,
    set_at: datetime | None = SET,
    state: str = "stopped",
) -> tuple[str, bool]:
    worker = {"state": "working", "since": "2026-12-07T18:40:00Z"}
    return screen(
        ran=Ran(OLD, slept, set_at),
        machine=Machine(state, None, launched=launched),
        **({"worker": worker} if state in ("running", "pending") else {}),
    )


def test_a_worker_that_ran_the_release_it_was_set_to_gets_no_extra_sentence() -> None:
    plain = screen()
    assert screen(ran=Ran(SHA, NOW, SET)) == plain
    assert screen(ran=None) == plain
    off = screen(worker_off=True, release=None, machine=None)
    assert screen(ran=Ran(OLD, NOW, SET), worker_off=True, release=None, machine=None) == off
    unset = screen(release=None)
    assert screen(ran=Ran(OLD, NOW, SET), release=None) == unset
    assert screen(ran=Unread("x"), release=None) == unset


def test_a_failed_read_of_the_workers_record_is_said_and_needs_the_owner() -> None:
    text, needs = screen(ran=Unread("the worker's record could not be read"))
    assert (
        f"Every function and the worker's release at {SHA[:12]}, 12 commits behind main. "
        "Couldn't read which release the worker last ran (the worker's record could not be read)."
    ) in text
    assert needs


def test_a_worker_not_started_since_the_release_was_set_takes_it_at_its_next_start() -> None:
    for launched, slept in (
        (SET - HOUR, SET - HOUR / 2),
        (SET - HOUR, SET + HOUR),
    ):
        text, needs = took(launched=launched, slept=slept)
        assert (
            f"Every function is at {SHA[:12]}, 12 commits behind main. "
            f"The worker last ran {OLD[:12]}. It takes {SHA[:12]} at its next start."
        ) in text
        assert not needs


def test_a_start_at_the_very_moment_of_the_set_counts_as_after_it() -> None:
    text, needs = took(launched=SET, slept=SET + HOUR)
    assert "so its update failed. It tries again at each start." in text
    assert needs


def test_a_worker_that_started_after_and_still_ran_the_old_release_failed_its_update() -> None:
    for slept in (SET + 2 * HOUR, SET + HOUR):
        text, needs = took(launched=SET + HOUR, slept=slept)
        assert (
            f"Every function is at {SHA[:12]}, 12 commits behind main. "
            f"The worker still ran {OLD[:12]} the last time it was on, so its update failed. "
            "It tries again at each start."
        ) in text
        assert needs


def test_a_running_machine_that_has_not_slept_since_its_start_is_not_judged_yet() -> None:
    for state in ("running", "pending"):
        text, needs = took(launched=SET + HOUR, slept=SET - HOUR, state=state)
        assert "has not gone to sleep since, so I can't yet tell whether it took it." in text
        assert f"It last ran {OLD[:12]}." in text
        assert "failed" not in text
        assert not needs


def test_a_machine_that_is_off_and_left_no_sleep_since_its_start_may_have_failed() -> None:
    for state in ("stopped", "stopping", "shutting-down", "terminated"):
        text, needs = took(launched=SET + HOUR, slept=SET - HOUR, state=state)
        assert (
            f"The worker started after {SHA[:12]} was set and turned off without recording "
            f"which release it ran, so its update may have failed. It last ran {OLD[:12]}."
        ) in text
        assert needs


def test_an_order_that_cannot_be_known_is_said_so_and_is_not_called_a_problem() -> None:
    for launched, set_at in ((None, SET), (SET, None)):
        text, needs = took(launched=launched, slept=NOW, set_at=set_at)
        assert (
            f"The worker last ran {OLD[:12]}, not {SHA[:12]}. I can't tell whether it has "
            f"started since {SHA[:12]} was set."
        ) in text
        assert not needs


def test_a_replaced_machine_has_no_launch_time_to_compare() -> None:
    text, needs = screen(ran=Ran(OLD, NOW, SET), machine=Machine("stopped", None))
    assert "I can't tell whether it has started" in text
    assert not needs


def test_a_machine_that_could_not_be_read_leaves_the_order_unknown() -> None:
    text, _ = screen(ran=Ran(OLD, NOW, SET), machine=Unread("AccessDenied"))
    assert "I can't tell whether it has started" in text


@pytest.mark.parametrize(
    ("spent", "shown"),
    [
        ("0.011299985", "$0.01"),
        ("0.01", "$0.01"),
        ("0.009999999", "less than $0.01"),
        ("0.000000001", "less than $0.01"),
        ("0", "$0.00"),
        ("0.00", "$0.00"),
        ("1.2", "$1.20"),
        ("12.345", "$12.35"),
    ],
)
def test_spend_is_in_cents_and_a_little_is_never_nothing(spent: str, shown: str) -> None:
    text, _ = screen(spend={"settled_usd": spent, "held_usd": "0.00", "limit_usd": "5"})
    assert f"Spend       {shown} of $5.00 model spend this month." in text


def test_money_held_is_shown_the_same_way() -> None:
    text, _ = screen(spend={"settled_usd": "1", "held_usd": "0.004", "limit_usd": "5"})
    assert "$1.00 of $5.00 model spend this month (less than $0.01 held" in text


def test_a_hand_edited_limit_is_printed_as_it_is() -> None:
    text, _ = screen(spend={"settled_usd": "1", "held_usd": "0.00", "limit_usd": "5 USD"})
    assert "Spend       $1.00 of $5 USD model spend this month." in text
    text, _ = screen(spend=None, month_limit="5 USD")
    assert "The limit is set to $5 USD." in text


def test_the_machine_s_type_and_data_volume_are_named() -> None:
    text, _ = screen(machine=Machine("stopped", NOW, kind="r7g.large", volume_gb=100))
    assert "It's an r7g.large (2 vCPU, 16 GB) with a 100 GB data volume." in text
    assert "data volume" not in screen()[0]
    only_type, _ = screen(machine=Machine("stopped", NOW, kind="t4g.large"))
    assert "It's a t4g.large (2 vCPU, 8 GB)." in only_type
    only_volume, _ = screen(machine=Machine("stopped", NOW, volume_gb=64))
    assert "It has a 64 GB data volume." in only_volume


def test_a_failed_image_build_is_one_line_and_a_good_one_adds_nothing() -> None:
    plain, _ = screen()
    assert screen(image_build=None)[0] == plain
    failed = ImageBuildFailed(
        "build relay-images:abc failed, see its log", NOW - timedelta(minutes=9)
    )
    text, attention = screen(image_build=failed)
    assert attention
    assert (
        text.splitlines().count(
            "Images      The last image build failed at 18:43 UTC today: build relay-images:abc "
            "failed, see its log. The worker gets no images until the next update."
        )
        == 1
    )
    assert len(text.splitlines()) == len(plain.splitlines()) + 1


def test_an_image_build_record_that_could_not_be_read_says_so() -> None:
    text, attention = screen(image_build=Unread("access denied"))
    assert attention
    assert "Couldn't read whether the last image build failed (access denied)." in text
