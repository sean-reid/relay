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
    assert '"${local.ci_subject_prefix}:environment:production"' in ASSUME
    assert '"${var.ci_deploy_repository}/.github/workflows/deploy.yml@refs/heads/main"' in ASSUME
    assert "[var.ci_deploy_repository_id]" in ASSUME
    assert 'actions = ["sts:AssumeRoleWithWebIdentity"]' in ASSUME


def test_the_subject_prefix_is_the_repository_or_an_exact_override_with_no_wildcard() -> None:
    variables = (PLATFORM / "variables.tf").read_text("utf-8")
    block = variables[variables.index('variable "ci_deploy_subject_prefix"') :].split("\nvariable")[
        0
    ]
    pattern = re.search(r'regex\("([^"]+)"', block)
    assert pattern is not None
    accepted = re.compile(pattern.group(1))
    assert accepted.fullmatch("repo:owner/name")
    assert accepted.fullmatch("repo:owner@123/name@456")
    for refused in ("repo:owner/*", "repo:*", "owner/name", "repo:owner/name:ref:refs/heads/main"):
        assert accepted.fullmatch(refused) is None
    assert '"repo:${var.ci_deploy_repository}"' in TEXT


def test_exactly_one_route_skips_the_authorizer_and_it_is_health() -> None:
    texts = [path.read_text("utf-8") for path in sorted(PLATFORM.glob("*.tf"))]
    assert sum(len(re.findall(r'authorization_type\s*=\s*"NONE"', t)) for t in texts) == 1
    blocks = [
        block
        for t in texts
        for block in t.split("\nresource ")
        if block.startswith('"aws_apigatewayv2_route"')
    ]
    open_routes = [b for b in blocks if re.search(r'authorization_type\s*=\s*"NONE"', b)]
    assert len(open_routes) == 1
    assert re.search(r'route_key\s*=\s*"GET /health"', open_routes[0])
    assert 'authorization_type   = "JWT"' in "".join(blocks)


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
