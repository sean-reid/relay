import fnmatch
import re

from tf_text import ALL, PLATFORM, POLICY, ROOT, TEXT, block, grants, resources, statements

BROKER = (PLATFORM / "worker_broker.tf").read_text("utf-8")
WORKER_IAM = (PLATFORM / "worker_iam.tf").read_text("utf-8")
GITHUB_PARAMETERS = ("/relay/secrets/github-app-id", "/relay/secrets/github-app-key")


def test_the_worker_role_reads_no_github_parameter_and_names_its_one_secret() -> None:
    assert "github" not in WORKER_IAM.replace("InvokeGitHubTokenFunction", "")
    assert "secrets/github" not in WORKER_IAM
    assert "/relay/secrets/*" not in ALL
    assert "secrets/*" not in WORKER_IAM
    arns = WORKER_IAM[WORKER_IAM.index("worker_parameter_arns = concat(") :].split("\n  )\n")[0]
    assert "secrets" not in re.findall(r"for prefix in \[([^\]]*)\]", arns)[0]
    named = re.findall(r'^\s*"\$\{local\.worker_parameters\}/secrets/([\w-]+)",$', arns, re.M)
    assert named == ["provider-api-key"]
    read = statements(block("data", POLICY, "worker"))["ReadRelayParameters"]
    assert "resources = local.worker_parameter_arns" in read
    assert "ssm:GetParameter" in read


def test_the_worker_role_may_invoke_the_live_alias_and_nothing_more_of_it() -> None:
    invoke = statements(block("data", POLICY, "worker"))["InvokeGitHubTokenFunction"]
    assert grants(block("data", POLICY, "worker"))["InvokeGitHubTokenFunction"] == {
        "lambda:InvokeFunction"
    }
    assert resources(invoke) == "[aws_lambda_alias.broker_live[0].arn]"
    assert "aws_lambda_function.broker" not in invoke


def test_the_broker_role_has_exactly_these_grants() -> None:
    policy = block("data", POLICY, "broker")
    assert grants(policy) == {
        "WriteOwnLogs": {"logs:CreateLogStream", "logs:PutLogEvents"},
        "ReadItsThreeParameters": {"ssm:GetParameter"},
        "DecryptParametersWithTheDefaultKey": {"kms:Decrypt"},
        "ReadRecords": {"dynamodb:GetItem"},
        "WriteRateLimits": {"dynamodb:PutItem"},
        "ReadInputManifests": {"s3:GetObject"},
    }


def test_the_broker_role_reads_exactly_its_two_secrets_and_the_list() -> None:
    parts = statements(block("data", POLICY, "broker"))
    read = parts["ReadItsThreeParameters"]
    assert "concat(local.broker_parameter_arns," in read
    assert 'aws_ssm_parameter.worker_hand_edited["/relay/config/broker_repositories"].arn' in read
    assert "*" not in read
    names = re.search(r"broker_parameter_names = \[(.*?)\]", BROKER, re.S)
    assert names
    assert tuple(re.findall(r'"([^"]+)"', names.group(1))) == GITHUB_PARAMETERS
    assert "*" not in names.group(1)
    arns = re.search(r"broker_parameter_arns = \[(.*?)\n  \]", BROKER, re.S)
    assert arns
    assert "for name in local.broker_parameter_names" in arns.group(1)
    assert "*" not in arns.group(1)
    kms = parts["DecryptParametersWithTheDefaultKey"]
    assert resources(kms) == "[data.aws_kms_alias.worker_ssm[0].target_key_arn]"
    assert 'variable = "kms:ViaService"' in kms
    assert 'values   = ["ssm.${local.region}.amazonaws.com"]' in kms


def test_the_broker_role_writes_only_under_the_broker_partition_and_reads_only_manifests() -> None:
    parts = statements(block("data", POLICY, "broker"))
    write = parts["WriteRateLimits"]
    assert resources(write) == "[aws_dynamodb_table.main.arn]"
    assert 'test     = "ForAllValues:StringEquals"' in write
    assert 'variable = "dynamodb:LeadingKeys"' in write
    assert 'values   = ["BROKER"]' in write
    assert 'test     = "Null"' in write
    assert 'values   = ["false"]' in write
    manifests = parts["ReadInputManifests"]
    assert resources(manifests) == '["${aws_s3_bucket.data["inputs"].arn}/inputs/*/manifest.json"]'
    policy = block("data", POLICY, "broker")
    for banned in ("s3:Put", "s3:List", "sns:", "ec2:", "lambda:", "secretsmanager", "evidence"):
        assert banned not in policy


def test_the_broker_role_carries_the_guardrails() -> None:
    attachment = block("resource", "aws_iam_role_policy", "broker_guardrails")
    assert "role   = aws_iam_role.broker[0].id" in attachment
    assert "policy = data.aws_iam_policy_document.guardrails.json" in attachment


def test_the_function_holds_no_key_in_its_environment_and_has_the_settings_asked_for() -> None:
    function = block("resource", "aws_lambda_function", "broker")
    environment = function[function.index("variables = {") :].split("}")[0]
    assert set(re.findall(r"^\s*(RELAY_[A-Z_]+)\s*=", environment, re.M)) == {
        "RELAY_TABLE_NAME",
        "RELAY_INPUTS_BUCKET",
        "RELAY_BROKER_REPOSITORIES_PARAMETER",
        "RELAY_GITHUB_APP_ID_PARAMETER",
        "RELAY_GITHUB_APP_KEY_PARAMETER",
        "RELAY_BROKER_HOURLY_LIMIT",
    }
    assert "local.broker_parameter_names[1]" in environment
    assert re.search(r'architectures\s*=\s*\["arm64"\]', function)
    assert re.search(r"timeout\s*=\s*15\b", function)
    assert "reserved_concurrent_executions" not in function
    assert "aws_iam_role.broker[0].arn" in function
    assert "aws_cloudwatch_log_group.broker[0].name" in function
    ignored = "ignore_changes = [filename, source_code_hash, s3_bucket, s3_key, s3_object_version]"
    assert ignored in function


def test_the_alias_is_live_and_async_invokes_are_not_retried() -> None:
    assert 'name             = "live"' in block("resource", "aws_lambda_alias", "broker_live")
    for name in ("broker_latest", "broker_live"):
        config = block("resource", "aws_lambda_function_event_invoke_config", name)
        assert "maximum_retry_attempts = 0" in config


def test_errors_suspect_refusals_and_a_busy_hour_alarm_the_owner() -> None:
    errors = block("resource", "aws_cloudwatch_metric_alarm", "broker_errors")
    assert 'metric_name         = "Errors"' in errors
    refusals = block("resource", "aws_cloudwatch_metric_alarm", "broker_refusals")
    assert 'metric_name         = "SuspectRefusals"' in refusals
    issued = block("resource", "aws_cloudwatch_metric_alarm", "broker_issued")
    assert 'metric_name         = "Issued"' in issued
    assert "period              = 3600" in issued
    assert "threshold           = 6" in issued
    assert 'comparison_operator = "GreaterThanThreshold"' in issued
    for alarm in (errors, refusals, issued):
        assert "alarm_actions       = [local.alarm_topic_arn]" in alarm
    suspect = block("resource", "aws_cloudwatch_log_metric_filter", "broker_refusals")
    reasons = set(re.findall(r'\$\.reason = \\"(\w+)\\"', suspect))
    assert reasons == {
        "manifest_hash",
        "manifest_repository",
        "repository_not_listed",
        "repositories_unreadable",
        "key_unreadable",
        "counter_unreadable",
        "bad_request",
    }
    assert 'refused\\"' in suspect
    assert "key_unreadable" in suspect
    for ordinary in (
        "run_limit",
        "hourly_limit",
        "stale_request",
        "no_request",
        "wrong_state",
        "no_app",
    ):
        assert ordinary not in suspect
    allowed = block("resource", "aws_cloudwatch_log_metric_filter", "broker_issued")
    assert r'pattern        = "{ $.decision = \"allowed\" }"' in allowed


def test_every_worker_table_statement_is_bound_to_partitions_and_none_reach_the_broker() -> None:
    worker = block("data", POLICY, "worker")
    table = {
        sid: part
        for sid, part in statements(worker).items()
        if "aws_dynamodb_table.main.arn" in part and "dynamodb:" in part
    }
    assert table
    for sid, part in table.items():
        if sid == "QueryRunIndex":
            assert resources(part) == '["${aws_dynamodb_table.main.arn}/index/gsi1"]'
            continue
        assert 'variable = "dynamodb:LeadingKeys"' in part, sid
        assert 'test     = "Null"' in part, sid
        values = re.search(r'LeadingKeys"\s*values\s*=\s*(\[[^\]]*\]|local\.\w+)', part)
        assert values, sid
        listed = values.group(1)
        if listed.startswith("local."):
            listed = TEXT[TEXT.index(f"{listed.removeprefix('local.')} = ") :].split("\n")[0]
        patterns = re.findall(r'"([^"]+)"', listed)
        assert patterns, sid
        assert not any(fnmatch.fnmatchcase("BROKER", pattern) for pattern in patterns), sid


def test_the_machine_learns_the_function_from_a_parameter_tofu_owns() -> None:
    parameter = block("resource", "aws_ssm_parameter", "worker_github_token_function")
    assert 'name  = "/relay/config/github_token_function"' in parameter
    assert 'type  = "String"' in parameter
    assert "aws_lambda_function.broker[0].function_name" in parameter
    assert "ignore_changes" not in parameter


def test_the_variables_start_closed() -> None:
    allowed = re.search(r'variable "broker_repositories".*?default\s*=\s*(\[\])', ALL, re.S)
    assert allowed
    assert re.search(
        r'variable "broker_handler".*?default\s*=\s*"relay_broker.handler.handle"', ALL, re.S
    )


def test_the_github_parameters_are_read_by_the_broker_alone_in_the_platform() -> None:
    holders = [
        path.name
        for path in sorted(PLATFORM.glob("*.tf"))
        if any(name in path.read_text("utf-8") for name in GITHUB_PARAMETERS)
    ]
    assert holders == ["worker.tf", "worker_broker.tf"]
    host = (ROOT / "infra" / "worker" / "relay-fetch-secrets").read_text("utf-8")
    for name in ("github-app-id", "github-app-key", "RELAY_GITHUB_APP"):
        assert name not in host
    assert TEXT.count("lambda:InvokeFunction") >= 2


def test_the_list_is_a_parameter_the_owner_edits_and_the_worker_cannot_write() -> None:
    hand = block("resource", "aws_ssm_parameter", "worker_hand_edited")
    assert "ignore_changes = [value]" in hand
    assert re.search(
        r'"/relay/config/broker_repositories"\s*=\s*length\(var.broker_repositories\) == 0 \? "," : '
        r'join\(",", var.broker_repositories\)',
        TEXT,
    )
    function = block("resource", "aws_lambda_function", "broker")
    assert (
        'aws_ssm_parameter.worker_hand_edited["/relay/config/broker_repositories"].name' in function
    )
    worker = block("data", POLICY, "worker")
    for action in re.findall(r'"(ssm:[A-Za-z*]+)"', worker):
        assert action in {"ssm:GetParameter", "ssm:UpdateInstanceInformation"}, action
    assert "ssm:*" not in worker
    assert "ssm:GetParameter" in grants(worker)["ReadRelayParameters"]


def test_the_hourly_limit_is_ten_until_the_owner_sets_it_and_is_bounded_in_both_modules() -> None:
    for root in ("platform", "relay"):
        text = "".join(path.read_text("utf-8") for path in (ROOT / "infra" / root).glob("*.tf"))
        variable = text[text.index('variable "broker_hourly_limit"') :].split("\n}\n")[0]
        assert "type        = number" in variable
        assert re.search(r"default\s*=\s*10\n", variable)
        assert "var.broker_hourly_limit >= 1 && var.broker_hourly_limit <= 60" in variable
        assert "floor(var.broker_hourly_limit) == var.broker_hourly_limit" in variable
        assert "whole number from 1 to 60" in variable
    passed = (ROOT / "infra" / "platform" / "main.tf").read_text("utf-8")
    assert "broker_hourly_limit        = var.broker_hourly_limit" in passed


def test_the_function_gets_the_hourly_limit_as_text_in_its_environment() -> None:
    function = block("resource", "aws_lambda_function", "broker")
    assert "RELAY_BROKER_HOURLY_LIMIT           = tostring(var.broker_hourly_limit)" in function


def test_each_failure_alarm_says_in_words_what_to_check() -> None:
    for name in ("broker_errors", "broker_refusals"):
        alarm = block("resource", "aws_cloudwatch_metric_alarm", name)
        found = re.search(r'alarm_description\s*=\s*"([^"]*)"', alarm)
        assert found, name
        text = found[1].replace("${local.broker_name}", "x" * 64)
        assert len(text) <= 1024
        assert "run page names the run" in text.lower()
    refusals = block("resource", "aws_cloudwatch_metric_alarm", "broker_refusals")
    assert "--github-allow" in refusals
    assert "haven't allowed yet" in refusals


def test_the_api_reads_the_list_and_no_other_parameter_through_this_grant() -> None:
    policy = block("data", POLICY, "api", ALL)
    grant = policy[policy.index('dynamic "statement"') :]
    assert 'actions   = ["ssm:GetParameter"]' in grant
    assert "resources = [statement.value]" in grant
    assert (
        'var.worker_enabled ? [aws_ssm_parameter.worker_hand_edited["/relay/config/broker_repositories"].arn] : []'
        in grant
    )
    assert "*" not in grant
    assert policy.count("ssm:") == 1
    api = block("resource", "aws_lambda_function", "api", ALL)
    assert (
        'RELAY_BROKER_REPOSITORIES_PARAMETER = aws_ssm_parameter.worker_hand_edited["/relay/config/broker_repositories"].name'
        in api
    )
