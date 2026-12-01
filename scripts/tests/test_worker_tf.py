import re
from pathlib import Path

PLATFORM = Path(__file__).resolve().parents[2] / "infra" / "platform"
TEXT = "\n".join(path.read_text("utf-8") for path in sorted(PLATFORM.glob("worker*.tf")))
ALL = "\n".join(path.read_text("utf-8") for path in sorted(PLATFORM.glob("*.tf")))
POLICY = "aws_iam_policy_document"


def block(kind: str, type_: str, name: str, source: str = TEXT) -> str:
    start = source.index(f'{kind} "{type_}" "{name}"')
    return source[start:].split("\n}\n")[0]


def blocks(kind: str) -> list[str]:
    return [b.split("\n}\n")[0] for b in TEXT.split(f"\n{kind} ")[1:]]


def actions(body: str) -> set[str]:
    found: set[str] = set()
    for match in re.finditer(r"actions\s*=\s*\[(.*?)\]", body, re.S):
        found.update(re.findall(r'"([^"]+)"', match.group(1)))
    return found


def statements(body: str) -> list[str]:
    return body.split("\n  statement {")[1:]


def statement_with(body: str, action: str) -> str:
    return next(s for s in statements(body) if f'"{action}"' in s)


def test_every_resource_is_behind_the_flag() -> None:
    found = blocks("resource") + blocks("data")
    assert found
    for body in found:
        if body.startswith(f'"{POLICY}" "ec2_assume"'):
            continue
        assert "count" in body or "for_each" in body, body.splitlines()[0]
    flag = re.search(r'variable "worker_enabled".*?default\s*=\s*(\w+)', ALL, re.S)
    assert flag
    assert flag.group(1) == "false"


def test_the_security_group_has_no_inbound_rule_and_nothing_costs_by_the_hour() -> None:
    assert "ingress" not in TEXT
    assert "aws_eip" not in TEXT
    assert "aws_nat_gateway" not in TEXT
    assert 'resource "aws_security_group" "worker"' in TEXT


def test_the_instance_has_no_key_requires_tokens_and_stops_on_shutdown() -> None:
    instance = block("resource", "aws_instance", "worker")
    assert "key_name" not in instance
    assert re.search(r'http_tokens\s*=\s*"required"', instance)
    assert re.search(r"http_put_response_hop_limit\s*=\s*1\b", instance)
    assert re.search(r'instance_initiated_shutdown_behavior\s*=\s*"stop"', instance)
    assert "ignore_changes = [ami, user_data]" in instance
    assert re.search(r"root_block_device\s*{[^}]*encrypted\s*=\s*true", instance)
    assert re.search(r"root_block_device\s*{[^}]*volume_size\s*=\s*8\b", instance)


def test_the_first_boot_installs_the_pinned_release_only() -> None:
    instance = block("resource", "aws_instance", "worker")
    assert "--depth 1 ${var.worker_repo_url} ${var.worker_release}" in instance
    assert "checkout --quiet FETCH_HEAD" in instance
    assert "--branch" not in instance
    assert "main" not in instance


def test_the_data_volume_survives_destroy_and_is_encrypted() -> None:
    volume = block("resource", "aws_ebs_volume", "worker_data")
    assert "prevent_destroy = true" in volume
    assert re.search(r"encrypted\s*=\s*true", volume)
    assert re.search(r"size\s*=\s*64\b", volume)


def test_the_lifecycle_role_can_only_start_and_describe_instances() -> None:
    policy = block("data", POLICY, "lifecycle_worker")
    found = actions(policy)
    assert {a for a in found if a.startswith("ec2:")} == {
        "ec2:StartInstances",
        "ec2:DescribeInstances",
    }
    assert not any(a.endswith("*") for a in found)
    assert "aws_instance.worker[0].arn" in statement_with(policy, "ec2:StartInstances")
    assert "evidence" not in policy
    assert "secrets" not in policy


def test_the_lifecycle_role_writes_only_the_store_partition() -> None:
    write = statement_with(block("data", POLICY, "lifecycle_worker"), "dynamodb:PutItem")
    assert 'variable = "dynamodb:LeadingKeys"' in write
    assert 'values   = ["STORE"]' in write
    assert "/index/" not in write
    assert "DeleteItem" not in write


def test_the_instance_role_has_no_ec2_iam_or_sns_and_the_guardrails() -> None:
    policy = block("data", POLICY, "worker")
    controller = block("data", POLICY, "controller", ALL)
    granted = actions(policy) | actions(controller)
    assert granted
    assert {a.split(":")[0] for a in granted}.isdisjoint({"ec2", "iam", "sns", "lambda"})
    assert not any(a.endswith(":*") or a == "*" for a in granted)
    assert "source_policy_documents = [data.aws_iam_policy_document.controller.json]" in policy
    guardrails = block("resource", "aws_iam_role_policy", "worker_guardrails")
    assert "data.aws_iam_policy_document.guardrails.json" in guardrails


def test_the_instance_reads_parameters_only_under_the_relay_prefixes() -> None:
    policy = block("data", POLICY, "worker")
    assert "local.worker_parameter_arns" in statement_with(policy, "ssm:GetParameter")
    assert 'for prefix in ["secrets", "config", "host", "lifecycle"]' in TEXT
    assert 'variable = "kms:ViaService"' in statement_with(policy, "kms:Decrypt")


def test_nothing_under_the_secrets_prefix_is_created() -> None:
    for body in blocks("resource"):
        if body.startswith('"aws_ssm_parameter"'):
            assert "/relay/secrets" not in body
    assert "aws_secretsmanager" not in TEXT
    names = re.findall(r'"/relay/secrets/[a-z-]+"', TEXT)
    assert len(names) == 5
    assert TEXT.count("/relay/secrets") == 5


def test_the_parameters_the_owner_edits_ignore_value_changes() -> None:
    hand = block("resource", "aws_ssm_parameter", "worker_hand_edited")
    assert "ignore_changes = [value]" in hand
    keys = re.findall(r'"(/relay/[a-z_/]+)"\s*=', TEXT)
    assert set(keys) == {
        "/relay/config/month_limit_usd",
        "/relay/host/release",
        "/relay/host/os_release",
        "/relay/lifecycle/keep_awake",
    }
    assert "ignore_changes" not in block("resource", "aws_ssm_parameter", "worker_config")


def test_the_function_deploys_like_the_api_and_runs_on_a_schedule() -> None:
    function = block("resource", "aws_lambda_function", "lifecycle")
    ignored = "ignore_changes = [filename, source_code_hash, s3_bucket, s3_key, s3_object_version]"
    assert ignored in function
    assert 'architectures = ["arm64"]' in function
    assert "aws_iam_role.lifecycle.arn" in function
    assert 'schedule_expression = "rate(5 minutes)"' in TEXT


def test_the_api_may_only_invoke_the_lifecycle_function() -> None:
    nudge = block("data", POLICY, "api_nudge")
    assert actions(nudge) == {"lambda:InvokeFunction"}
    assert "aws_lambda_function.lifecycle[0].arn" in nudge
    api = (PLATFORM / "api.tf").read_text("utf-8")
    assert "var.worker_enabled ? { RELAY_LIFECYCLE_FUNCTION" in api
