"""What the install costs, said from the resources in the plan. It states no prices."""

from relay_cloud.plans import Plan

BILLED_WHILE_IDLE = {
    "aws_instance": "an EC2 machine",
    "aws_ebs_volume": "a disk",
    "aws_cloudwatch_metric_alarm": "a CloudWatch alarm",
    "aws_lb": "a load balancer",
    "aws_nat_gateway": "a NAT gateway",
    "aws_eip": "an Elastic IP",
}
PER_USE = {
    "aws_lambda_function": "Lambda, per request and second of run time",
    "aws_apigatewayv2_api": "API Gateway, per request",
    "aws_dynamodb_table": "DynamoDB, per read and write and per GB stored",
    "aws_s3_bucket": "S3, per GB stored and per request",
    "aws_codebuild_project": "CodeBuild, per build minute",
    "aws_ecr_repository": "ECR, per GB stored",
    "aws_cloudfront_distribution": "CloudFront, per request and GB served",
    "aws_cloudfront_function": "CloudFront Functions, per invocation",
    "aws_cognito_user_pool": "Cognito, per monthly active user past the free tier",
    "aws_cloudwatch_log_group": "CloudWatch Logs, per GB ingested and stored",
    "aws_sns_topic": "SNS, per message past the free tier",
}
FREE = frozenset(
    {
        "aws_acm_certificate",
        "aws_acm_certificate_validation",
        "aws_apigatewayv2_authorizer",
        "aws_apigatewayv2_integration",
        "aws_apigatewayv2_route",
        "aws_apigatewayv2_stage",
        "aws_budgets_budget",
        "aws_cloudfront_origin_access_control",
        "aws_cloudfront_response_headers_policy",
        "aws_cloudwatch_event_rule",
        "aws_cloudwatch_event_target",
        "aws_cloudwatch_log_metric_filter",
        "aws_cognito_resource_server",
        "aws_cognito_user_pool_client",
        "aws_cognito_user_pool_domain",
        "aws_default_security_group",
        "aws_ecr_lifecycle_policy",
        "aws_iam_instance_profile",
        "aws_iam_openid_connect_provider",
        "aws_iam_role",
        "aws_iam_role_policy",
        "aws_internet_gateway",
        "aws_lambda_alias",
        "aws_lambda_function_event_invoke_config",
        "aws_lambda_permission",
        "aws_route_table",
        "aws_route_table_association",
        "aws_s3_bucket_lifecycle_configuration",
        "aws_s3_bucket_policy",
        "aws_s3_bucket_public_access_block",
        "aws_s3_bucket_server_side_encryption_configuration",
        "aws_s3_bucket_versioning",
        "aws_security_group",
        "aws_sns_topic_subscription",
        "aws_ssm_parameter",
        "aws_subnet",
        "aws_volume_attachment",
        "aws_vpc",
        "aws_vpc_endpoint",
        "random_id",
    }
)
KNOWN = frozenset(BILLED_WHILE_IDLE) | frozenset(PER_USE) | FREE


def cost_lines(plans: list[Plan], priced: frozenset[str] = frozenset()) -> list[str]:
    """`priced` holds the types whose price the caller states itself."""
    types = {t for plan in plans for t in plan.types.values()}
    idle = sorted(BILLED_WHILE_IDLE[t] for t in types - priced if t in BILLED_WHILE_IDLE)
    lines = [
        f"While idle: {', '.join(idle)} {'bills' if len(idle) == 1 else 'bill'} by the hour or "
        "the month."
        if idle
        else "While idle: nothing else in this plan bills by the hour or the month."
    ]
    usage = [PER_USE[t] for t in sorted(types) if t in PER_USE]
    if usage:
        lines.append("Charged only for use: " + "; ".join(usage) + ".")
    unknown = sorted(types - KNOWN)
    if unknown:
        lines.append("Cost not known for: " + ", ".join(unknown) + ".")
    return lines
