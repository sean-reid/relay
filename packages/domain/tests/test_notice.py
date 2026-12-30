import json

import pytest

from relay_domain import notice
from relay_domain.phone import Notice, UndeliveredError
from relay_domain.pushover import MAX_BODY, MAX_TITLE


def attrs(**values: str) -> dict[str, dict[str, str]]:
    return {
        name.replace("_", "."): {"Type": "String", "Value": value} for name, value in values.items()
    }


def test_a_notice_is_read_back_as_it_was_published() -> None:
    sent = Notice("A run needs an answer", "Run abc is waiting.", True, "https://x.example/q")
    published = notice.attributes(sent)
    delivered = {
        name: {"Type": a["DataType"], "Value": a["StringValue"]} for name, a in published.items()
    }
    assert notice.read(sent.title, sent.body, delivered) == sent


def test_the_published_attributes_are_the_three_names_of_the_convention() -> None:
    plain = notice.attributes(Notice("t", "b"))
    assert plain == {
        "relay.kind": {"DataType": "String", "StringValue": "notice"},
        "relay.urgent": {"DataType": "String", "StringValue": "false"},
    }
    linked = notice.attributes(Notice("t", "b", True, "https://x.example/"))
    assert linked["relay.urgent"]["StringValue"] == "true"
    assert linked["relay.link"]["StringValue"] == "https://x.example/"


@pytest.mark.parametrize("value", ["TRUE", "1", "yes", ""])
def test_only_the_word_true_is_urgent(value: str) -> None:
    assert not notice.read("t", "b", attrs(relay_kind="notice", relay_urgent=value)).urgent


@pytest.mark.parametrize(
    "link", ["javascript:alert(1)", "ftp://x.example/", "https://x y", "//x", ""]
)
def test_a_link_that_is_not_http_or_https_is_left_off(link: str) -> None:
    assert notice.read("t", "b", attrs(relay_kind="notice", relay_link=link)).link is None


def test_a_message_without_a_kind_goes_with_its_subject_as_the_title() -> None:
    assert notice.read("A subject", "A body", {}) == Notice("A subject", "A body")
    other = attrs(relay_kind="something-else", relay_urgent="true")
    assert notice.read("A subject", "A body", other) == Notice("A subject", "A body")


def test_a_message_without_a_subject_is_titled_relay_and_one_without_text_says_its_title() -> None:
    assert notice.read(None, "body", {}).title == "relay"
    assert notice.read("only a subject", "", {}).body == "only a subject"


def test_a_plain_message_over_the_limits_is_cut_to_them() -> None:
    found = notice.read("t" * 400, "b" * 5000, {})
    assert (len(found.title), len(found.body)) == (MAX_TITLE, MAX_BODY)


def test_a_cloudwatch_alarm_reads_as_its_name_and_reason() -> None:
    alarm = json.dumps(
        {"AlarmName": "relay-lifecycle-errors", "NewStateReason": "1 datapoint", "x": 1}
    )
    found = notice.read('ALARM: "relay-lifecycle-errors" in EU (London)', alarm, {})
    assert found.body == "relay-lifecycle-errors: 1 datapoint"
    assert found.title.startswith("ALARM")
    assert not found.urgent


def test_a_json_message_that_is_not_an_alarm_is_forwarded_as_text() -> None:
    assert notice.read("s", '{"a": 1}', {}).body == '{"a": 1}'
    assert notice.read("s", "[1]", {}).body == "[1]"


def test_a_notice_is_published_only_when_the_phone_and_the_subject_take_it() -> None:
    notice.check_publishable(Notice("A title", "body"))
    for bad in (
        Notice("", "b"),
        Notice("x" * 101, "b"),
        Notice("café", "b"),
        Notice(" x", "b"),
        Notice("a\nb", "b"),
        Notice("t", ""),
    ):
        with pytest.raises(UndeliveredError) as raised:
            notice.check_publishable(bad)
        assert raised.value.permanent


@pytest.mark.parametrize(
    ("kind", "own"), [("notice", True), ("alert", True), ("other", False), (None, False)]
)
def test_only_a_marked_message_is_relay_s_own(kind: str | None, own: bool) -> None:
    assert notice.from_relay({} if kind is None else attrs(relay_kind=kind)) is own


def test_an_alert_is_read_like_any_other_message() -> None:
    delivered = {
        name: {"Type": a["DataType"], "Value": a["StringValue"]}
        for name, a in notice.alert_attributes().items()
    }
    assert notice.from_relay(delivered)
    assert notice.read(None, "t" * 2000, delivered) == notice.read(None, "t" * 2000, {})
