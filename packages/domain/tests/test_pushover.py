import pytest

from relay_domain.phone import MAX_REPLY, Notice, UndeliveredError, retry_after_seconds
from relay_domain.pushover import (
    MAX_BODY,
    MAX_TITLE,
    MAX_URL,
    PUSHOVER,
    form,
    judge,
    messages_url,
)

OK = b'{"status":1,"request":"abc"}'


def test_the_form_has_priority_one_for_urgent_and_zero_otherwise() -> None:
    assert form("t", "u", Notice("title", "body", urgent=True))["priority"] == "1"
    assert form("t", "u", Notice("title", "body"))["priority"] == "0"


def test_a_link_adds_the_url_and_its_title_and_nothing_else_does() -> None:
    assert form("t", "u", Notice("title", "body")) == {
        "token": "t",
        "user": "u",
        "title": "title",
        "message": "body",
        "priority": "0",
    }
    linked = form("t", "u", Notice("title", "body", link="https://x.example/a"))
    assert linked["url"] == "https://x.example/a"
    assert linked["url_title"] == "Open in relay"


@pytest.mark.parametrize(
    "notice",
    [
        Notice("title", ""),
        Notice("t" * (MAX_TITLE + 1), "body"),
        Notice("title", "b" * (MAX_BODY + 1)),
        Notice("title", "body", link="https://x.example/" + "a" * MAX_URL),
    ],
)
def test_a_notice_pushover_would_refuse_for_size_is_refused_before_any_post(notice: Notice) -> None:
    with pytest.raises(UndeliveredError) as raised:
        form("t", "u", notice)
    assert raised.value.permanent


def test_the_limits_themselves_are_allowed() -> None:
    form("t", "u", Notice("t" * MAX_TITLE, "b" * MAX_BODY, link="https://x.example/"))


def test_an_acceptance_returns() -> None:
    judge(200, OK)


@pytest.mark.parametrize("body", [b"", b"[]", b'{"status":"1"}', b'{"status":true}', b"{", b"{}"])
def test_a_200_that_is_not_an_acceptance_may_pass(body: bytes) -> None:
    with pytest.raises(UndeliveredError) as raised:
        judge(200, body)
    assert not raised.value.permanent


def test_a_reply_over_the_size_cap_is_not_an_acceptance() -> None:
    padded = OK[:-1] + b',"x":"' + b"a" * MAX_REPLY + b'"}'
    with pytest.raises(UndeliveredError):
        judge(200, padded)


@pytest.mark.parametrize("status", [429, 500, 503, 599])
def test_a_rate_limit_or_server_error_may_pass(status: int) -> None:
    with pytest.raises(UndeliveredError) as raised:
        judge(status, b"", "30")
    assert not raised.value.permanent
    assert raised.value.retry_after == 30.0


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422, 301, 302])
def test_a_refusal_or_redirect_will_not_pass(status: int) -> None:
    with pytest.raises(UndeliveredError) as raised:
        judge(status, b"token-in-the-reply")
    assert raised.value.permanent
    assert "token-in-the-reply" not in str(raised.value)


@pytest.mark.parametrize(
    ("raw", "seconds"),
    [("1", 1.0), (" 3600 ", 3600.0), ("0", None), ("3601", None), ("-5", None), ("x", None)],
)
def test_retry_after_is_a_whole_number_of_seconds_in_range(raw: str, seconds: float | None) -> None:
    assert retry_after_seconds(raw) == seconds
    assert retry_after_seconds(None) is None


def test_the_address_is_pushovers_or_a_loopback_one() -> None:
    assert messages_url() == f"{PUSHOVER}/1/messages.json"
    assert messages_url("http://127.0.0.1:9/") == "http://127.0.0.1:9/1/messages.json"
    for base in ("https://evil.example.com", "http://api.pushover.net", "http://10.0.0.1", ""):
        with pytest.raises(ValueError, match="fixed"):
            messages_url(base)
