import json

import pytest

from relay_domain.credentials import credential_start
from relay_domain.ntfy import (
    MAX_MESSAGE_BYTES,
    MAX_TITLE_BYTES,
    MAX_URL,
    checked_token,
    checked_topic,
    checked_url,
    judge,
    publication,
)
from relay_domain.phone import MAX_REPLY, Notice, OptionLink, UndeliveredError

TOPIC = "octo-example-topic-0123"
OK = b'{"id":"abc123","event":"message"}'


def test_the_publication_names_the_topic_and_carries_the_link_as_click() -> None:
    notice = Notice("title", "body", link="https://dash.example/q")
    assert json.loads(publication(TOPIC, notice)) == {
        "topic": TOPIC,
        "title": "title",
        "message": "body",
        "priority": 3,
        "click": "https://dash.example/q",
    }


def test_an_urgent_notice_has_priority_four_and_one_without_a_link_no_click() -> None:
    fields = json.loads(publication(TOPIC, Notice("title", "body", urgent=True)))
    assert fields["priority"] == 4
    assert "click" not in fields


def test_option_labels_and_links_are_never_published() -> None:
    option = OptionLink("LABEL-secret", "https://dash.example/answer/OPTION")
    raw = publication(TOPIC, Notice("title", "body", options=(option,))).decode()
    assert "LABEL" not in raw
    assert "OPTION" not in raw


@pytest.mark.parametrize(
    "notice",
    [
        Notice("t", ""),
        Notice("é" * (MAX_TITLE_BYTES // 2 + 1), "b"),
        Notice("t", "é" * (MAX_MESSAGE_BYTES // 2 + 1)),
        Notice("t", "b", link="https://x.example/" + "a" * MAX_URL),
    ],
)
def test_a_notice_outside_the_limits_is_refused_for_good(notice: Notice) -> None:
    with pytest.raises(UndeliveredError) as refused:
        publication(TOPIC, notice)
    assert refused.value.permanent


def test_a_notice_at_the_limits_is_published() -> None:
    publication(TOPIC, Notice("t" * MAX_TITLE_BYTES, "b" * MAX_MESSAGE_BYTES))


def test_a_reply_with_a_message_id_is_an_acceptance() -> None:
    judge(200, OK)


@pytest.mark.parametrize(
    "body", [b"<html>", b"{}", b'{"id":""}', b'{"id":1}', OK + b" " * MAX_REPLY]
)
def test_a_200_that_is_not_an_acceptance_may_pass(body: bytes) -> None:
    with pytest.raises(UndeliveredError) as failed:
        judge(200, body)
    assert not failed.value.permanent


@pytest.mark.parametrize("status", [408, 429, 500, 503])
def test_a_busy_server_may_pass_and_names_its_wait(status: int) -> None:
    with pytest.raises(UndeliveredError) as failed:
        judge(status, b"", "30")
    assert (failed.value.permanent, failed.value.retry_after) == (False, 30.0)


@pytest.mark.parametrize("status", [302, 400, 401, 403, 404, 413])
def test_a_refusal_is_permanent(status: int) -> None:
    with pytest.raises(UndeliveredError) as failed:
        judge(status, b"")
    assert failed.value.permanent


@pytest.mark.parametrize("topic", ["short", "a" * 21, "a" * 65, "a" * 21 + "/", "a b" * 10])
def test_a_topic_that_is_short_or_not_url_safe_is_refused(topic: str) -> None:
    with pytest.raises(ValueError, match="generate one") as refused:
        checked_topic(topic)
    assert topic not in str(refused.value)


def test_a_topic_of_22_url_safe_characters_is_taken() -> None:
    assert checked_topic("A-z_0" + "a" * 17) == "A-z_0" + "a" * 17


@pytest.mark.parametrize(
    "url",
    [
        "http://ntfy.example",
        "http://10.0.0.1",
        "http://127.0.0.2",
        "ftp://ntfy.example",
        "ntfy.sh",
        "https://user:pw@ntfy.example",
        "https://ntfy.example/?a=1",
        "https://ntfy.example/#x",
        "https://ntfy.example:port",
    ],
)
def test_an_address_that_is_not_https_or_this_machine_is_refused(url: str) -> None:
    with pytest.raises(ValueError, match="RELAY_NTFY_URL"):
        checked_url(url)


@pytest.mark.parametrize(
    ("url", "root"),
    [
        ("https://ntfy.sh/", "https://ntfy.sh"),
        ("http://localhost:8080", "http://localhost:8080"),
        ("http://127.0.0.1:1", "http://127.0.0.1:1"),
    ],
)
def test_an_https_or_local_address_is_taken(url: str, root: str) -> None:
    assert checked_url(url) == root


def test_a_token_with_a_space_is_refused_without_being_shown() -> None:
    with pytest.raises(ValueError, match="RELAY_NTFY_TOKEN") as refused:
        checked_token("tk_secret value")
    assert "secret" not in str(refused.value)


def test_an_access_token_counts_as_a_credential() -> None:
    assert credential_start("use tk_" + "a" * 29) == "tk_a"
    assert credential_start("tk_short") is None
