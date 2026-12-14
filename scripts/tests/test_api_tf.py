import re
from pathlib import Path

RELAY = Path(__file__).resolve().parents[2] / "infra" / "relay"
ANSWER_ROUTES = ["GET /a/{token}", "POST /a/{token}/choose"]


def sources() -> list[str]:
    return [path.read_text("utf-8") for path in sorted(RELAY.glob("*.tf"))]


def route_blocks() -> list[str]:
    return [
        block
        for t in sources()
        for block in t.split("\nresource ")
        if block.startswith('"aws_apigatewayv2_route"')
    ]


def test_only_health_and_the_two_answer_link_routes_skip_the_authorizer() -> None:
    assert sum(len(re.findall(r'authorization_type\s*=\s*"NONE"', t)) for t in sources()) == 2
    open_routes = [b for b in route_blocks() if re.search(r'authorization_type\s*=\s*"NONE"', b)]
    assert len(open_routes) == 2
    health = [b for b in open_routes if re.search(r'route_key\s*=\s*"GET /health"', b)]
    assert len(health) == 1
    (links,) = [b for b in open_routes if b not in health]
    assert links.startswith('"aws_apigatewayv2_route" "answer_link"')
    assert "for_each = toset(local.answer_link_routes)" in links
    assert 'authorization_type   = "JWT"' in "".join(route_blocks())


def test_the_answer_link_routes_are_the_get_of_one_token_and_the_post_that_chooses() -> None:
    text = "\n".join(sources())
    listed = re.search(r"answer_link_routes\s*=\s*\[(.*?)\]", text, re.S)
    assert listed
    assert re.findall(r'"([^"]+)"', listed.group(1)) == ANSWER_ROUTES


def test_every_answer_link_route_has_its_own_throttle_below_the_stage_default() -> None:
    text = "\n".join(sources())
    stage = text[text.index('resource "aws_apigatewayv2_stage" "default"') :].split("\n}\n")[0]
    assert re.search(
        r'dynamic "route_settings"\s*{\s*for_each = aws_apigatewayv2_route.answer_link', stage
    )
    assert "route_key              = route_settings.value.route_key" in stage
    assert "throttling_rate_limit  = var.answer_link_throttle_rate" in stage
    assert "throttling_burst_limit = var.answer_link_throttle_burst" in stage
    variables = (RELAY / "variables.tf").read_text("utf-8")
    for name, default in (("answer_link_throttle_rate", 2), ("answer_link_throttle_burst", 5)):
        found = variables[variables.index(f'variable "{name}"') :].split("\n}\n")[0]
        assert re.search(rf"default\s*=\s*{default}\b", found)
        assert f"var.{name} >= 1" in found


def test_the_signing_key_is_generated_and_read_by_the_api_and_the_host_only() -> None:
    text = (RELAY / "answer_link.tf").read_text("utf-8")
    assert 'resource "random_id" "answer_link_key"' in text
    assert re.search(
        r'resource "aws_ssm_parameter" "answer_link_key" {[^}]*type\s*=\s*"SecureString"', text
    )
    assert "value = sensitive(random_id.answer_link_key.b64_url)" in text
    assert 'answer_link_key_parameter = "/relay/secrets/answer-link-key"' in text
    policy = text[text.index('data "aws_iam_policy_document" "answer_link"') :].split("\n}\n")[0]
    assert re.findall(r"actions\s*=\s*(\[.*?\])", policy) == [
        '["ssm:GetParameter"]',
        '["kms:Decrypt"]',
    ]
    assert "resources = [local.answer_link_key_arn]" in policy
    assert "*" not in policy
    attached = re.findall(r'resource "aws_iam_role_policy" "(\w+)"', text)
    assert attached == ["api_answer_link", "worker_answer_link"]
    holders = [
        p.name for p in sorted(RELAY.glob("*.tf")) if "answer_link_key" in p.read_text("utf-8")
    ]
    assert holders == ["answer_link.tf", "api.tf"]
    api = (RELAY / "api.tf").read_text("utf-8")
    assert "RELAY_ANSWER_KEY_PARAMETER  = local.answer_link_key_parameter" in api
