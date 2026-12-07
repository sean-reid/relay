"""What the install costs, said from the resources in the plan. It states no prices."""

from relay_cloud.plans import Plan

BILLED_WHILE_IDLE = {
    "aws_instance": "an EC2 machine",
    "aws_ebs_volume": "a disk",
    "aws_nat_gateway": "a NAT gateway",
    "aws_lb": "a load balancer",
    "aws_vpc_endpoint": "a VPC endpoint",
    "aws_eip": "an Elastic IP",
}
PER_USE = {
    "aws_lambda_function": "Lambda, per request and second of run time",
    "aws_apigatewayv2_api": "API Gateway, per request",
    "aws_dynamodb_table": "DynamoDB, per read and write and per GB stored",
    "aws_s3_bucket": "S3, per GB stored and per request",
    "aws_cloudfront_distribution": "CloudFront, per request and GB served",
    "aws_cognito_user_pool": "Cognito, per monthly active user past the free tier",
    "aws_cloudwatch_log_group": "CloudWatch Logs, per GB ingested and stored",
}


def cost_lines(plans: list[Plan]) -> list[str]:
    types = {t for plan in plans for t in plan.types.values()}
    idle = sorted(BILLED_WHILE_IDLE[t] for t in types if t in BILLED_WHILE_IDLE)
    lines = [
        "While idle: " + ", ".join(idle) + " bill by the hour or the month."
        if idle
        else "While idle: nothing in this plan bills by the hour or the month. The worker is off."
    ]
    usage = [PER_USE[t] for t in sorted(types) if t in PER_USE]
    if usage:
        lines.append("Charged only for use: " + "; ".join(usage) + ".")
    return lines
