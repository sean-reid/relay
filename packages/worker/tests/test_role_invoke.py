"""The worker role's invoke statement against the token request the real invoker makes."""

from iam_text import WORKER_IAM, allows, statements, unused
from role_lambda import invoked_checks


def test_the_role_may_invoke_the_alias_the_publish_path_calls_and_grants_nothing_more() -> None:
    checks = invoked_checks()
    assert [c.action for c in checks] == ["lambda:InvokeFunction"]
    assert [c.name for c in checks] == ["live"]
    found = [s for s in statements() if s.sid == "InvokeGitHubTokenFunction"]
    assert len(found) == 1
    assert all(allows(found, check) for check in checks)
    assert unused(found, checks) == []


def test_a_role_that_names_the_function_and_not_its_alias_would_refuse_the_request() -> None:
    text = WORKER_IAM.read_text("utf-8")
    assert text.count("resources = [aws_lambda_alias.broker_live[0].arn]") == 1
    other = text.replace(
        "resources = [aws_lambda_alias.broker_live[0].arn]",
        "resources = [aws_lambda_function.broker[0].arn]",
    )
    found = [s for s in statements(other) if s.sid == "InvokeGitHubTokenFunction"]
    assert not any(allows(found, check) for check in invoked_checks())


def test_a_role_that_grants_both_would_grant_the_unqualified_function_unused() -> None:
    text = WORKER_IAM.read_text("utf-8")
    both = text.replace(
        "resources = [aws_lambda_alias.broker_live[0].arn]",
        "resources = [aws_lambda_alias.broker_live[0].arn, aws_lambda_function.broker[0].arn]",
    )
    found = [s for s in statements(both) if s.sid == "InvokeGitHubTokenFunction"]
    assert unused(found, invoked_checks()) == ["InvokeGitHubTokenFunction: resource function"]
