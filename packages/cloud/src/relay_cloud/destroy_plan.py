"""The check on the destroy plan before it is applied: only deletions, only the types the platform
makes, and only the ids the state records."""

from typing import Any

from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory

ALLOWED = frozenset(
    {
        "aws_acm_certificate",
        "aws_acm_certificate_validation",
        "aws_apigatewayv2_api",
        "aws_apigatewayv2_authorizer",
        "aws_apigatewayv2_integration",
        "aws_apigatewayv2_route",
        "aws_apigatewayv2_stage",
        "aws_budgets_budget",
        "aws_cloudfront_distribution",
        "aws_cloudfront_function",
        "aws_cloudfront_origin_access_control",
        "aws_cloudfront_response_headers_policy",
        "aws_cloudwatch_event_rule",
        "aws_cloudwatch_event_target",
        "aws_cloudwatch_log_group",
        "aws_cloudwatch_log_metric_filter",
        "aws_cloudwatch_metric_alarm",
        "aws_codebuild_project",
        "aws_cognito_resource_server",
        "aws_cognito_user_pool",
        "aws_cognito_user_pool_client",
        "aws_cognito_user_pool_domain",
        "aws_default_security_group",
        "aws_dynamodb_table",
        "aws_ecr_lifecycle_policy",
        "aws_ecr_repository",
        "aws_ebs_volume",
        "aws_iam_instance_profile",
        "aws_iam_role",
        "aws_iam_role_policy",
        "aws_instance",
        "aws_internet_gateway",
        "aws_lambda_alias",
        "aws_lambda_function",
        "aws_lambda_function_event_invoke_config",
        "aws_lambda_permission",
        "aws_route_table",
        "aws_route_table_association",
        "aws_s3_bucket",
        "aws_s3_bucket_lifecycle_configuration",
        "aws_s3_bucket_policy",
        "aws_s3_bucket_public_access_block",
        "aws_s3_bucket_server_side_encryption_configuration",
        "aws_s3_bucket_versioning",
        "aws_security_group",
        "aws_sns_topic",
        "aws_sns_topic_subscription",
        "aws_ssm_parameter",
        "aws_subnet",
        "aws_volume_attachment",
        "aws_vpc",
        "aws_vpc_endpoint",
        "random_id",
    }
)
SHARED = "aws_iam_openid_connect_provider"


def _refuse(problems: list[str]) -> CloudError:
    shown = "\n  ".join(problems[:8]) + ("\n  ..." if len(problems) > 8 else "")
    return CloudError(
        "The plan that removes the install is not one I will apply, so I stopped before "
        f"applying it:\n  {shown}\nI changed nothing in this step. Look at the plan with tofu by "
        "hand before going on."
    )


def require_only_recorded_deletions(shown: dict[str, Any], inventory: Inventory) -> int:
    """The number of resources the plan deletes, once every one is a plain deletion of a type the
    platform makes, at an address and id the state records. Anything else raises."""
    recorded = {r.address: r for r in inventory.resources}
    problems: list[str] = []
    deletions = 0
    for item in shown.get("resource_changes", []):
        address = str(item.get("address", ""))
        change = item.get("change") or {}
        actions = list(change.get("actions") or [])
        if item.get("mode", "managed") != "managed" or actions in (["no-op"], ["read"]):
            continue
        kind = str(item.get("type", ""))
        found = recorded.get(address)
        if kind == SHARED:
            problems.append(f"{address} is an account-wide OIDC provider, which others may use")
        elif change.get("importing") or item.get("previous_address"):
            problems.append(f"{address} is imported or moved")
        elif actions != ["delete"]:
            problems.append(f"{address} would {'+'.join(actions) or 'do nothing recorded'}")
        elif kind not in ALLOWED:
            problems.append(f"{address} is a {kind}, which the platform does not make")
        elif found is None or found.type != kind:
            problems.append(f"{address} is not in the state")
        elif str((change.get("before") or {}).get("id") or "") != found.id:
            problems.append(f"{address} has an id the state does not record")
        else:
            deletions += 1
    if problems:
        raise _refuse(problems)
    return deletions
