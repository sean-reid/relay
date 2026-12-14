import re

from tf_text import ALL, PLATFORM, POLICY, ROOT, TEXT, block, grants, resources, statements

PARAMETER = "/relay/secrets/typesafe-api-key"


def test_the_api_role_reads_exactly_the_one_parameter_and_decrypts_through_ssm() -> None:
    policy = block("data", POLICY, "api_routing", ALL)
    parts = statements(policy)
    assert grants(policy) == {
        "ReadTheRoutingKey": {"ssm:GetParameter"},
        "DecryptParametersWithTheDefaultKey": {"kms:Decrypt"},
    }
    assert resources(parts["ReadTheRoutingKey"]) == (
        '["arn:${data.aws_partition.routing.partition}:ssm:${local.region}:'
        '${data.aws_caller_identity.routing.account_id}:parameter${local.routing_key_parameter}"]'
    )
    assert f'routing_key_parameter = "{PARAMETER}"' in ALL
    kms = parts["DecryptParametersWithTheDefaultKey"]
    assert resources(kms) == "[data.aws_kms_alias.routing_ssm.target_key_arn]"
    assert 'variable = "kms:ViaService"' in kms
    assert 'values   = ["ssm.${local.region}.amazonaws.com"]' in kms
    assert "*" not in policy


def test_the_policy_is_attached_to_the_api_role_and_to_no_other() -> None:
    attached = block("resource", "aws_iam_role_policy", "api_routing", ALL)
    assert "role   = aws_iam_role.api.id" in attached
    assert "policy = data.aws_iam_policy_document.api_routing.json" in attached
    holders = [
        path.name
        for path in sorted(PLATFORM.glob("*.tf"))
        if "api_routing" in path.read_text("utf-8")
    ]
    assert holders == ["routing.tf"]


def test_the_worker_role_and_every_other_role_cannot_read_the_parameter() -> None:
    holders = [
        path.name
        for path in sorted(PLATFORM.glob("*.tf"))
        if "typesafe" in path.read_text("utf-8") or "routing_key" in path.read_text("utf-8")
    ]
    assert holders == ["api.tf", "routing.tf"]
    worker = block("data", POLICY, "worker")
    assert "typesafe" not in worker
    assert "routing" not in TEXT
    arns = TEXT[TEXT.index("worker_parameter_arns = concat(") :].split("\n  )\n")[0]
    assert "typesafe" not in arns
    assert re.findall(r'secrets/([\w-]+)",$', arns, re.M) == ["provider-api-key"]
    assert "typesafe" not in (PLATFORM / "worker.tf").read_text("utf-8")
    fetch = (ROOT / "infra" / "worker" / "relay-fetch-secrets").read_text("utf-8")
    assert "typesafe" not in fetch
    assert "secrets/*" not in ALL


def test_the_api_function_holds_the_parameter_name_and_the_list_not_the_key() -> None:
    function = block("resource", "aws_lambda_function", "api", ALL)
    assert "RELAY_ROUTING_KEY_PARAMETER = local.routing_key_parameter" in function
    assert 'RELAY_ROUTING_REPOSITORIES  = join(",", var.routing_repositories)' in function
    assert "data.aws_ssm_parameter" not in ALL.replace("data.aws_ssm_parameter.worker_ami", "")
    assert 'resource "aws_ssm_parameter"' not in (PLATFORM / "routing.tf").read_text("utf-8")


def test_no_repository_is_listed_until_the_owner_lists_one() -> None:
    variable = ALL[ALL.index('variable "routing_repositories"') :].split("\n}\n")[0]
    assert re.search(r"default\s*=\s*\[\]", variable)
    assert 'regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", name)' in variable
    assert "list(string)" in variable


def test_the_pass_chance_route_is_off_until_the_owner_turns_it_on_and_needs_no_new_grant() -> None:
    variable = ALL[ALL.index('variable "pass_chance_enabled"') :].split("\n}\n")[0]
    assert "type        = bool" in variable
    assert re.search(r"default\s*=\s*false", variable)
    function = block("resource", "aws_lambda_function", "api", ALL)
    assert (
        'var.pass_chance_enabled ? { RELAY_PASS_CHANCE = "1", RELAY_PASS_CHANCE_DAILY_LIMIT '
        "= tostring(var.pass_chance_daily_limit) } : {}"
    ) in function
    limit = ALL[ALL.index('variable "pass_chance_daily_limit"') :].split("\n}\n")[0]
    assert re.search(r"default\s*=\s*50", limit)
    assert "type        = number" in limit
    platform = (ROOT / "infra" / "platform").glob("*.tf")
    text = "".join(path.read_text("utf-8") for path in platform)
    assert "pass_chance_enabled        = var.pass_chance_enabled" in text
    assert re.search(r'variable "pass_chance_enabled"[^}]*default\s*=\s*false', text, re.S)
    assert grants(block("data", POLICY, "api_routing", ALL)) == {
        "ReadTheRoutingKey": {"ssm:GetParameter"},
        "DecryptParametersWithTheDefaultKey": {"kms:Decrypt"},
    }
