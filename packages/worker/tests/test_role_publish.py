"""The worker role's sns:Publish statement against a notice the real SnsChannel sends."""

from iam_text import WORKER_IAM, allows, statements, unused
from role_sns import published_checks


def test_the_role_may_publish_the_notice_the_channel_sends_and_grants_nothing_more() -> None:
    checks = published_checks()
    assert [c.action for c in checks] == ["sns:Publish"]
    found = [s for s in statements() if s.sid == "PublishOwnerNotices"]
    assert len(found) == 1
    assert all(allows(found, check) for check in checks)
    assert unused(found, checks) == []


def test_a_role_that_names_another_topic_would_refuse_the_notice() -> None:
    text = WORKER_IAM.read_text("utf-8")
    assert text.count("resources = [aws_sns_topic.owner.arn]") == 1
    other = text.replace(
        "resources = [aws_sns_topic.owner.arn]", "resources = [aws_dynamodb_table.main.arn]"
    )
    found = [s for s in statements(other) if s.sid == "PublishOwnerNotices"]
    assert not any(allows(found, check) for check in published_checks())
