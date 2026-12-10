import re

from tf_text import PLATFORM, ROOT, block

AUTH = (PLATFORM / "auth.tf").read_text("utf-8")
API = (PLATFORM / "api.tf").read_text("utf-8")
DASHBOARD = (PLATFORM / "dashboard.tf").read_text("utf-8")
DOMAIN = (PLATFORM / "dashboard_domain.tf").read_text("utf-8")
OUTPUTS = (PLATFORM / "outputs.tf").read_text("utf-8")
ROOT_MAIN = (ROOT / "infra" / "platform" / "main.tf").read_text("utf-8")
ROOT_OUTPUTS = (ROOT / "infra" / "platform" / "outputs.tf").read_text("utf-8")


def output(source: str, name: str) -> str:
    found = re.search(rf'output "{name}" \{{(.*?)\n\}}', source, re.S)
    assert found, name
    return found.group(1)


def test_the_origin_is_the_host_name_only_once_the_domain_is_live() -> None:
    origin = re.search(r"dashboard_origin\s*=\s*(.*)", AUTH)
    assert origin
    assert "local.dashboard_live ? one(aws_cloudfront_distribution.dashboard.aliases)" in origin[1]
    assert ": aws_cloudfront_distribution.dashboard.domain_name" in origin[1]
    assert re.search(
        r"dashboard_live\s*=\s*local.dashboard_custom && var.dashboard_domain_live", DOMAIN
    )


def test_the_login_and_the_cors_origin_follow_the_origin() -> None:
    client = block("resource", "aws_cognito_user_pool_client", "dashboard", AUTH)
    assert re.search(r'callback_urls\s*=\s*\["\$\{local.dashboard_origin\}/"\]', client)
    assert re.search(r'logout_urls\s*=\s*\["\$\{local.dashboard_origin\}/"\]', client)
    assert "allow_origins  = [local.dashboard_origin]" in API


def test_the_alias_and_the_certificate_switch_together() -> None:
    distribution = block("resource", "aws_cloudfront_distribution", "dashboard", DASHBOARD)
    assert (
        "aliases             = local.dashboard_live ? [var.dashboard_domain] : []" in distribution
    )
    assert distribution.count("for_each = local.dashboard_live") == 2
    assert "aws_acm_certificate_validation.dashboard[0].certificate_arn" in distribution


def test_the_certificate_is_made_in_us_east_1_before_the_domain_is_live() -> None:
    certificate = block("resource", "aws_acm_certificate", "dashboard", DOMAIN)
    assert "count    = local.dashboard_custom ? 1 : 0" in certificate
    assert "provider = aws.us_east_1" in certificate
    validation = block("resource", "aws_acm_certificate_validation", "dashboard", DOMAIN)
    assert "count    = local.dashboard_live ? 1 : 0" in validation


def test_the_certificate_arn_is_an_output_that_is_empty_without_a_domain() -> None:
    body = output(OUTPUTS, "dashboard_certificate_arn")
    assert (
        'value       = local.dashboard_custom ? aws_acm_certificate.dashboard[0].arn : ""' in body
    )


def test_the_platform_passes_both_variables_and_the_outputs_through() -> None:
    assert re.search(r"dashboard_domain\s*=\s*var.dashboard_domain\b", ROOT_MAIN)
    assert re.search(r"dashboard_domain_live\s*=\s*var.dashboard_domain_live\b", ROOT_MAIN)
    for name in ("dashboard_certificate_arn", "dashboard_certificate_validation"):
        assert f"module.relay.{name}" in output(ROOT_OUTPUTS, name)
