import re
from pathlib import Path

PLATFORM = Path(__file__).resolve().parents[2] / "infra" / "platform"
TEXT = (PLATFORM / "deploy.tf").read_text("utf-8")
ASSUME = TEXT[TEXT.index('data "aws_iam_policy_document" "ci_deploy_assume"') :].split(
    "\nresource"
)[0]


def test_the_trust_policy_uses_only_exact_matches() -> None:
    assert "StringLike" not in TEXT
    assert "ForAnyValue" not in TEXT
    assert "*" not in ASSUME
    assert set(re.findall(r'test\s*=\s*"(\w+)"', ASSUME)) == {"StringEquals"}


def test_the_trust_policy_pins_audience_subject_workflow_and_repository_id() -> None:
    variables = re.findall(r'variable\s*=\s*"\$\{local\.ci_oidc_url\}:(\w+)"', ASSUME)
    assert variables == ["aud", "sub", "job_workflow_ref", "repository_id"]
    assert '"repo:${var.ci_deploy_repository}:environment:production"' in ASSUME
    assert '"${var.ci_deploy_repository}/.github/workflows/deploy.yml@refs/heads/main"' in ASSUME
    assert "[var.ci_deploy_repository_id]" in ASSUME
    assert 'actions = ["sts:AssumeRoleWithWebIdentity"]' in ASSUME


def test_the_session_lasts_at_most_an_hour() -> None:
    assert "max_session_duration = 3600" in TEXT


def test_the_role_cannot_delete_from_the_bucket_or_read_the_function_body() -> None:
    assert "s3:Delete" not in TEXT
    assert 'lambda:GetFunction"' not in TEXT
    assert "iam:" not in TEXT.replace("aws_iam_", "")
    resources = re.findall(r"resources\s*=\s*(.*)", TEXT)
    assert resources
    assert not any('"*"' in line for line in resources)


def test_the_guardrail_policy_is_attached() -> None:
    assert "data.aws_iam_policy_document.guardrails.json" in TEXT
