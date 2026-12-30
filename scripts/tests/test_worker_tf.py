import re
import subprocess
from pathlib import Path

import pytest
import yaml

from relay_controller.environments import ENVIRONMENTS
from relay_notify import delivery, handler
from tf_text import (
    ALL,
    FLAG,
    PLATFORM,
    POLICY,
    ROOT,
    TEXT,
    block,
    blocks,
    grants,
    resources,
    statements,
)

TABLE_ACTIONS = {
    "dynamodb:GetItem",
    "dynamodb:BatchGetItem",
    "dynamodb:Query",
    "dynamodb:PutItem",
    "dynamodb:UpdateItem",
    "dynamodb:DeleteItem",
    "dynamodb:BatchWriteItem",
    "dynamodb:ConditionCheckItem",
}


def test_every_resource_and_data_source_is_behind_the_flag() -> None:
    found = blocks("resource") + blocks("data")
    assert found
    for body in found:
        if body.startswith(f'"{POLICY}" "ec2_assume"'):
            continue
        assert FLAG.search(body), body.splitlines()[0]
    assert re.search(r"worker_count\s*=\s*var\.worker_enabled \? 1 : 0", TEXT)
    flag = re.search(r'variable "worker_enabled".*?default\s*=\s*(\w+)', ALL, re.S)
    assert flag
    assert flag.group(1) == "false"
    assert "prevent_destroy stops the plan" in ALL


def test_the_network_has_no_inbound_ipv6_acl_or_hourly_charges() -> None:
    assert "ingress" not in TEXT
    assert "ipv6" not in TEXT.lower()
    for banned in ("aws_eip", "aws_nat_gateway", "aws_network_acl", "aws_vpc_endpoint"):
        assert banned not in TEXT
    group = block("resource", "aws_security_group", "worker")
    assert group.count("egress {") == 1
    assert re.search(r'protocol\s*=\s*"-1"', group)
    assert re.search(r'cidr_blocks\s*=\s*\["0.0.0.0/0"\]', group)
    assert "aws_default_security_group" in TEXT


def test_the_instance_has_no_key_requires_tokens_and_stops_on_shutdown() -> None:
    instance = block("resource", "aws_instance", "worker")
    assert "key_name" not in instance
    assert re.search(r"associate_public_ip_address\s*=\s*true", instance)
    assert re.search(r'http_tokens\s*=\s*"required"', instance)
    assert re.search(r"http_put_response_hop_limit\s*=\s*1\b", instance)
    assert re.search(r'instance_initiated_shutdown_behavior\s*=\s*"stop"', instance)
    assert "ignore_changes = [ami, user_data, associate_public_ip_address]" in instance
    assert re.search(r"root_block_device\s*{[^}]*encrypted\s*=\s*true", instance)
    assert re.search(r"root_block_device\s*{[^}]*volume_size\s*=\s*8\b", instance)


PLATFORM_DIR = ROOT / "infra" / "relay"
FIRST_BOOT = (PLATFORM_DIR / "first-boot.sh").read_text("utf-8")
UNIT = (PLATFORM_DIR / "first-boot.service").read_text("utf-8")
TEMPLATE = (PLATFORM_DIR / "user-data.sh.tftpl").read_text("utf-8")
USER_DATA_LIMIT = 16384
RELEASE = "0123456789abcdef0123456789abcdef01234567"
VOLUME = "vol-0abc123"


def rendered() -> str:
    return (
        TEMPLATE.replace("${unit}", UNIT.rstrip("\n"))
        .replace("${script}", FIRST_BOOT.rstrip("\n"))
        .replace("${release}", RELEASE)
        .replace("${volume}", VOLUME)
    )


def moved(text: str, root: Path) -> str:
    for path in (
        "/etc/systemd/system",
        "/usr/local/sbin",
        "/var/lib/relay",
        "/etc/relay-first-boot.env",
    ):
        text = text.replace(path, f"{root}{path}")
    return text


def run_user_data(
    tmp_path: Path, failing: str = ""
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """The real user_data, with the machine's paths moved under tmp_path and its commands recorded."""
    bin_dir, log = tmp_path / "bin", tmp_path / "calls.log"
    bin_dir.mkdir()
    log.touch()
    for name in ("shutdown", "systemctl"):
        fake = bin_dir / name
        fake.write_text(
            "#!/bin/bash\n"
            f'echo "{name} $* [unit:$(test -e {tmp_path}/etc/systemd/system/relay-first-boot.service && echo yes || echo no)'
            f' script:$(test -e {tmp_path}/usr/local/sbin/relay-first-boot && echo yes || echo no)]" >>{log}\n'
            f'[[ " $* " != *" {failing} "* ]] || exit 1\n'
        )
        fake.chmod(0o755)
    text = rendered()
    for path in (
        "/etc/systemd/system",
        "/usr/local/sbin",
        "/var/lib/relay",
        "/etc/relay-first-boot.env",
    ):
        text = text.replace(path, f"{tmp_path}{path}")
    (tmp_path / "etc" / "systemd" / "system").mkdir(parents=True)
    done = subprocess.run(
        ["bash", "-c", text],
        capture_output=True,
        text=True,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        check=False,
    )
    return done, log.read_text().splitlines()


def test_user_data_arms_a_power_off_first_and_installs_the_retry_unit_before_anything_slow(
    tmp_path: Path,
) -> None:
    done, calls = run_user_data(tmp_path)
    assert done.returncode == 0, done.stderr
    assert rendered().startswith("#!/bin/bash\nshutdown -P +45\n")
    assert calls[0].startswith("shutdown -P +45")
    enable = next(c for c in calls if c.startswith("systemctl enable"))
    assert "[unit:yes script:no]" in enable
    assert calls[-1].startswith("systemctl start --no-block relay-first-boot.service")
    assert "[unit:yes script:yes]" in calls[-1]
    assert (
        tmp_path / "etc" / "systemd" / "system" / "relay-first-boot.service"
    ).read_text() == moved(UNIT, tmp_path).rstrip("\n") + "\n"
    env = (tmp_path / "etc" / "relay-first-boot.env").read_text()
    assert env == f"RELAY_RELEASE={RELEASE}\nRELAY_DATA_VOLUME_ID={VOLUME}\n"
    assert (tmp_path / "usr" / "local" / "sbin" / "relay-first-boot").read_text().rstrip() == (
        moved(FIRST_BOOT, tmp_path).rstrip()
    )
    assert "shutdown -c" not in TEMPLATE
    assert "set -e" not in TEMPLATE


@pytest.mark.parametrize("failing", ["enable", "daemon-reload", "start"])
def test_a_user_data_step_that_fails_is_not_reported_as_success(
    tmp_path: Path, failing: str
) -> None:
    done, calls = run_user_data(tmp_path, failing)
    assert done.returncode == 1
    assert "powers itself off in 45 minutes" in done.stderr
    assert calls[0].startswith("shutdown -P +45")
    assert not any(c.startswith("shutdown -c") for c in calls)


def test_the_unit_arms_its_own_power_off_and_never_runs_once_the_setup_is_done() -> None:
    lines = UNIT.splitlines()
    assert "ExecStartPre=-/usr/sbin/shutdown -P +45" in lines
    assert lines.index("ExecStartPre=-/usr/sbin/shutdown -P +45") < lines.index(
        "ExecStart=/usr/local/sbin/relay-first-boot"
    )
    assert "ConditionPathExists=!/var/lib/relay/first-boot-done" in lines
    assert "WantedBy=multi-user.target" in lines
    assert "first-boot-done" in FIRST_BOOT
    assert "StandardOutput=journal+console" in lines


def test_the_instance_builds_user_data_from_the_template_and_the_two_files() -> None:
    instance = block("resource", "aws_instance", "worker")
    assert 'templatefile("${path.module}/user-data.sh.tftpl"' in instance
    assert 'file("${path.module}/first-boot.service")' in instance
    assert 'file("${path.module}/first-boot.sh")' in instance
    assert "var.worker_release" in instance


def test_user_data_fits_the_limit_with_the_script_in_it() -> None:
    assert len(rendered().encode()) < USER_DATA_LIMIT // 2


def test_the_script_arms_first_cancels_last_and_marks_itself_done() -> None:
    main = FIRST_BOOT[FIRST_BOOT.index("main() {") :]
    assert main.index('shutdown -P "+$MINUTES"') < main.index("setup")
    assert main.index("shutdown -c") > main.index("setup")
    assert main.index("touch") > main.index("shutdown -c")
    assert "MINUTES=${RELAY_FIRST_BOOT_MINUTES:-45}" in FIRST_BOOT
    assert "set -e" not in FIRST_BOOT


def test_the_first_boot_installs_only_the_verified_commit() -> None:
    assert "--depth 1" in FIRST_BOOT
    assert "checkout --quiet FETCH_HEAD" in FIRST_BOOT
    assert FIRST_BOOT.index("checkout --quiet") < FIRST_BOOT.index("rev-parse HEAD")
    assert FIRST_BOOT.index("rev-parse HEAD") < FIRST_BOOT.index("bootstrap.sh")
    assert "--branch" not in FIRST_BOOT
    assert "RELAY_RELEASE:-} =~ ^[0-9a-f]{40}$" in FIRST_BOOT
    assert "var.worker_release" in block("resource", "aws_instance", "worker")
    assert re.search(r'regex\("\^\[0-9a-f\]\{40\}\$", var\.worker_release\)', ALL)


def test_the_first_boot_url_is_the_one_the_updates_use() -> None:
    update = (ROOT / "infra" / "worker" / "relay-update-code").read_text("utf-8")
    url = re.search(r"REPO_URL=\$\{RELAY_REPO_URL:-(\S+)\}", update)
    assert url
    assert url.group(1) in FIRST_BOOT
    assert "worker_repo_url" not in ALL


def test_the_image_build_installs_the_uv_the_worker_pins() -> None:
    pinned = re.search(
        r"^UV_VERSION=(\S+)$", (ROOT / "infra/worker/bootstrap.sh").read_text(), re.M
    )
    assert pinned
    buildspec = (ROOT / "infra/relay/image-buildspec.yml").read_text("utf-8")
    assert f"pip install --quiet uv=={pinned.group(1)}\n" in buildspec


def _finally_script(tmp_path: Path, succeeding: str, current: str, started: str | None) -> str:
    spec = yaml.safe_load((ROOT / "infra/relay/image-buildspec.yml").read_text("utf-8"))
    script = spec["phases"]["build"]["finally"][0].replace(
        "/tmp/relay-release", f"{tmp_path}/started"
    )
    if started is not None:
        (tmp_path / "started").write_text(started + "\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "aws"
    fake.write_text(
        '#!/bin/bash\n[ "$2" = get-parameter ] && { echo "$CURRENT"; exit 0; }\n'
        'printf "%s\\n" "$@" >"$WRITTEN"\n'
    )
    fake.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "CODEBUILD_BUILD_SUCCEEDING": succeeding,
        "CODEBUILD_BUILD_ID": "relay-images:abc",
        "CURRENT": current,
        "WRITTEN": str(tmp_path / "written"),
    }
    subprocess.run(["bash", "-c", script], env=env, check=True)
    written = tmp_path / "written"
    return written.read_text() if written.exists() else ""


def test_a_failed_image_build_records_a_failure_the_worker_reads(tmp_path: Path) -> None:
    from relay_worker.images_registry import Failure, parse

    wrote = _finally_script(tmp_path, "0", "a" * 40, "a" * 40)
    args = wrote.split("\n")
    assert args[:6] == [
        "ssm",
        "put-parameter",
        "--name",
        "/relay/images/build-failed",
        "--type",
        "String",
    ]
    failure = parse(args[args.index("--value") + 1])
    assert failure == Failure("", "build relay-images:abc failed, see its log", "a" * 40)


@pytest.mark.parametrize(
    ("succeeding", "current", "started"),
    [("1", "a" * 40, "a" * 40), ("0", "b" * 40, "a" * 40), ("0", "a" * 40, None)],
)
def test_the_failure_is_not_recorded_for_a_success_a_moved_release_or_no_release(
    tmp_path: Path, succeeding: str, current: str, started: str | None
) -> None:
    assert _finally_script(tmp_path, succeeding, current, started) == ""


def test_the_build_names_its_release_and_clears_an_old_failure_before_anything_can_fail() -> None:
    spec = yaml.safe_load((ROOT / "infra/relay/image-buildspec.yml").read_text("utf-8"))
    lines = [line.strip() for line in spec["phases"]["build"]["commands"][0].splitlines()]
    lines = [line for line in lines if line and not line.startswith("#")]
    assert lines[0] == "set -euo pipefail"
    assert lines[1].startswith("release=$(aws ssm get-parameter --name /relay/host/release ")
    assert lines[2] == 'echo "$release" >/tmp/relay-release'
    assert lines[3].startswith("aws ssm put-parameter --name /relay/images/build-failed ")
    assert "--value unpublished " in lines[3]
    assert set(spec["phases"]) == {"build"}


PINNED_BASE = re.compile(r"\$\{RELAY_BASE_REGISTRY\}/python:3\.12-slim@sha256:[0-9a-f]{64}")


def external_bases(file: Path, text: str) -> set[str]:
    stages = set(re.findall(r"^FROM \S+ AS (\S+)$", text, re.M)) | {"${LIBS}"}
    return set(re.findall(r"^FROM (\S+)", text, re.M)) - stages


def ends_in_the_pinned_base(file: Path, seen: tuple[Path, ...] = ()) -> bool:
    """Whether the image of `file` starts from the one pinned base, from a registry the build
    chooses, directly or through another image of this repository whose own Dockerfile does."""
    assert file not in seen, f"{file} starts from itself"
    text = file.read_text("utf-8")
    bases = external_bases(file, text)
    if bases == {"${BASE_IMAGE}"}:
        assert text.startswith("ARG BASE_IMAGE\nFROM ${BASE_IMAGE}\n"), file
        assert len(re.findall(r"^FROM ", text, re.M)) == 1, file
        parents = {
            ENVIRONMENTS[spec.base].image_dir / "Dockerfile"
            for spec in ENVIRONMENTS.values()
            if spec.image_dir / "Dockerfile" == file and spec.base
        }
        assert len(parents) == 1, f"{file} names no base environment"
        (parent,) = parents
        return ends_in_the_pinned_base(parent, (*seen, file))
    assert "\nARG RELAY_BASE_REGISTRY=public.ecr.aws/docker/library\n" in "\n" + text, file
    assert text.index("ARG RELAY_BASE_REGISTRY") < text.index("FROM "), file
    assert len(bases) == 1, file
    (base,) = bases
    return bool(PINNED_BASE.fullmatch(base))


def test_every_image_takes_one_pinned_base_from_a_registry_the_build_can_choose() -> None:
    files = sorted((ROOT / "images").glob("*/Dockerfile"))
    assert files
    assert all(ends_in_the_pinned_base(file) for file in files)
    pinned = {
        base
        for file in files
        for base in external_bases(file, file.read_text("utf-8"))
        if base != "${BASE_IMAGE}"
    }
    assert len(pinned) == 1


def test_an_image_that_starts_from_another_must_name_one_in_this_repository(
    tmp_path: Path,
) -> None:
    lone = tmp_path / "Dockerfile"
    lone.write_text("ARG BASE_IMAGE\nFROM ${BASE_IMAGE}\n")
    with pytest.raises(AssertionError, match="names no base environment"):
        ends_in_the_pinned_base(lone)
    extra = tmp_path / "images" / "extra" / "Dockerfile"
    extra.parent.mkdir(parents=True)
    extra.write_text("ARG BASE_IMAGE\nFROM ${BASE_IMAGE}\nFROM python:3.12\n")
    with pytest.raises(AssertionError):
        ends_in_the_pinned_base(extra)


def test_ci_takes_the_base_from_docker_hub_and_the_aws_build_does_not() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text("utf-8"))
    assert workflow["env"]["RELAY_BASE_REGISTRY"] == "docker.io/library"
    builds = re.findall(r"docker build .*", (ROOT / ".github/workflows/ci.yml").read_text("utf-8"))
    assert builds
    assert all("--build-arg RELAY_BASE_REGISTRY " in line for line in builds), builds
    for path in (ROOT / "infra").rglob("*"):
        if path.is_file() and path.suffix in {".tf", ".yml", ".sh", ""}:
            assert "RELAY_BASE_REGISTRY" not in path.read_text("utf-8", "replace"), path


def test_the_data_volume_survives_destroy_and_is_encrypted() -> None:
    volume = block("resource", "aws_ebs_volume", "worker_data")
    assert "prevent_destroy = true" in volume
    assert re.search(r"encrypted\s*=\s*true", volume)
    assert re.search(r"size\s*=\s*var\.worker_data_volume_gb\b", volume)


def test_the_data_volume_size_is_a_bounded_variable_that_grows_in_place() -> None:
    variable = ALL[ALL.index('variable "worker_data_volume_gb"') :].split("\n}\n")[0]
    assert re.search(r"type\s*=\s*number", variable)
    assert re.search(r"default\s*=\s*64\b", variable)
    condition = re.search(r"condition\s*=\s*(.*)", variable)
    assert condition
    assert "== floor(var.worker_data_volume_gb)" in condition.group(1)
    assert re.search(r">=\s*64\b", condition.group(1))
    assert re.search(r"<=\s*500\b", condition.group(1))
    volume = block("resource", "aws_ebs_volume", "worker_data")
    assert volume.count("lifecycle {") == 1
    assert "replace_triggered_by" not in volume
    assert "create_before_destroy" not in volume
    attachment = block("resource", "aws_volume_attachment", "worker_data")
    assert "size" not in attachment
    instance = block("resource", "aws_instance", "worker")
    assert "ebs_block_device" not in instance
    assert "worker_data_volume_gb" not in instance


def test_the_zone_needs_no_opt_in_and_is_an_output() -> None:
    zones = block("data", "aws_availability_zones", "worker")
    assert 'values = ["opt-in-not-required"]' in zones
    outputs = (PLATFORM / "outputs.tf").read_text("utf-8")
    assert "value       = var.worker_enabled ? local.worker_zone : null" in outputs


def test_the_lifecycle_role_has_exactly_these_grants() -> None:
    policy = block("data", POLICY, "lifecycle_worker")
    assert grants(policy) == {
        "StartTheWorker": {"ec2:StartInstances"},
        "StopTheWorker": {"ec2:StopInstances"},
        "DescribeInstances": {"ec2:DescribeInstances"},
        "ReadTable": {"dynamodb:GetItem", "dynamodb:BatchGetItem", "dynamodb:Query"},
        "WriteLifecycleRecord": {"dynamodb:PutItem"},
        "ReadInputManifests": {"s3:GetObject"},
        "ListInputManifests": {"s3:ListBucket"},
        "ReadItsTwoParameters": {"ssm:GetParameter"},
        "SeeSystemsManagerContact": {"ssm:DescribeInstanceInformation"},
        "PublishOwnerNotices": {"sns:Publish"},
    }
    parts = statements(policy)
    assert resources(parts["StartTheWorker"]) == "[aws_instance.worker[0].arn]"
    assert resources(parts["StopTheWorker"]) == "[aws_instance.worker[0].arn]"
    assert resources(parts["DescribeInstances"]) == '["*"]'
    assert resources(parts["SeeSystemsManagerContact"]) == '["*"]'
    assert resources(parts["ReadItsTwoParameters"]) == (
        '[ aws_ssm_parameter.worker_hand_edited["/relay/config/month_limit_usd"].arn,'
        " aws_ssm_parameter.worker_instance_id[0].arn, ]"
    )
    assert resources(parts["ReadInputManifests"]) == (
        '[ "${aws_s3_bucket.data["inputs"].arn}/inputs/*/manifest.json",'
        ' "${aws_s3_bucket.data["inputs"].arn}/inputs/*/bundle.json", ]'
    )
    assert resources(parts["WriteLifecycleRecord"]) == "[aws_dynamodb_table.main.arn]"
    assert resources(parts["PublishOwnerNotices"]) == "[aws_sns_topic.owner.arn]"
    assert 'test     = "ForAllValues:StringEquals"' in parts["WriteLifecycleRecord"]
    assert 'variable = "dynamodb:LeadingKeys"' in parts["WriteLifecycleRecord"]
    assert 'values   = ["LIFECYCLE"]' in parts["WriteLifecycleRecord"]
    assert "evidence" not in policy
    assert "secrets" not in policy


SESSION_MANAGER = {
    "ssm:UpdateInstanceInformation",
    "ssmmessages:CreateControlChannel",
    "ssmmessages:CreateDataChannel",
    "ssmmessages:OpenControlChannel",
    "ssmmessages:OpenDataChannel",
    "ec2messages:AcknowledgeMessage",
    "ec2messages:DeleteMessage",
    "ec2messages:FailMessage",
    "ec2messages:GetEndpoint",
    "ec2messages:GetMessages",
    "ec2messages:SendReply",
}
LEADING = 'variable = "dynamodb:LeadingKeys"'
NOT_NULL = 'test     = "Null"'
SECRETS_READ_BY_THE_HOST = ["provider-api-key"]
SECRETS_THE_OWNER_CREATES = [
    "provider-api-key",
    "github-app-id",
    "github-app-key",
    "pushover-api-token",
    "pushover-user-key",
]


def test_the_instance_role_has_exactly_these_grants() -> None:
    policy = block("data", POLICY, "worker")
    assert "source_policy_documents" not in policy
    assert "controller" not in policy
    assert grants(policy) == {
        "ReadItems": {"dynamodb:GetItem"},
        "QueryRuns": {"dynamodb:Query"},
        "QueryRunIndex": {"dynamodb:Query"},
        "ReadInBatches": {"dynamodb:BatchGetItem"},
        "WriteItems": {"dynamodb:PutItem"},
        "ChangeRunItems": {"dynamodb:UpdateItem", "dynamodb:ConditionCheckItem"},
        "ReleaseLoopLock": {"dynamodb:DeleteItem"},
        "ListInputsAndEvidence": {"s3:ListBucket"},
        "ReadInputs": {"s3:GetObject"},
        "ReadWriteRunEvidence": {"s3:GetObject", "s3:PutObject"},
        "WriteRunBundles": {"s3:PutObject"},
        "ReadRunBundles": {"s3:GetObject"},
        "ProbeConditionalWrites": {"s3:PutObject", "s3:DeleteObject"},
        "SessionManagerAgent": SESSION_MANAGER,
        "InvokeGitHubTokenFunction": {"lambda:InvokeFunction"},
        "ReadRelayParameters": {"ssm:GetParameter"},
        "LogInToEcr": {"ecr:GetAuthorizationToken"},
        "PullTheImageRepositories": {
            "ecr:BatchCheckLayerAvailability",
            "ecr:BatchGetImage",
            "ecr:GetDownloadUrlForLayer",
        },
        "PublishOwnerNotices": {"sns:Publish"},
        "PublishHostMetrics": {"cloudwatch:PutMetricData"},
        "DecryptParametersWithTheDefaultKey": {"kms:Decrypt"},
    }
    controller = block("data", POLICY, "controller", ALL)
    assert grants(controller) == {
        "UseTable": TABLE_ACTIONS,
        "ListInputsAndEvidence": {"s3:ListBucket"},
        "ReadInputs": {"s3:GetObject"},
        "ReadWriteRunEvidence": {"s3:GetObject", "s3:PutObject"},
        "WriteRunBundles": {"s3:PutObject"},
        "ReadRunBundles": {"s3:GetObject"},
        "ProbeConditionalWrites": {"s3:PutObject", "s3:DeleteObject"},
    }
    parts = statements(policy)
    kms = parts["DecryptParametersWithTheDefaultKey"]
    assert resources(kms) == "[data.aws_kms_alias.worker_ssm[0].target_key_arn]"
    assert 'test     = "StringEquals"' in kms
    assert 'variable = "kms:ViaService"' in kms
    assert 'values   = ["ssm.${local.region}.amazonaws.com"]' in kms
    assert 'name  = "alias/aws/ssm"' in block("data", "aws_kms_alias", "worker_ssm")
    guardrails = block("resource", "aws_iam_role_policy", "worker_guardrails")
    assert "role   = aws_iam_role.worker[0].id" in guardrails
    assert "policy = data.aws_iam_policy_document.guardrails.json" in guardrails


def test_every_table_statement_lists_its_leading_keys_and_the_index_query_deliberately_has_none() -> (
    None
):
    parts = statements(block("data", POLICY, "worker"))
    table = {sid: part for sid, part in parts.items() if "dynamodb:" in part}
    index = table.pop("QueryRunIndex")
    assert resources(index) == '["${aws_dynamodb_table.main.arn}/index/gsi1"]'
    assert "condition" not in index
    assert grants(block("data", POLICY, "worker"))["QueryRunIndex"] == {"dynamodb:Query"}
    for sid, part in table.items():
        assert resources(part) == "[aws_dynamodb_table.main.arn]", sid
        assert part.count(LEADING) == 2, sid
        assert NOT_NULL in part, sid
        assert re.search(r'test\s*=\s*"ForAllValues:String(Like|Equals)"', part), sid
    assert "values   = local.worker_table_partitions" in table["ReadItems"]
    assert "values   = local.worker_table_partitions" in table["WriteItems"]
    assert 'worker_table_partitions = ["RUN#*", "STORE", "OUTBOX", "LIFECYCLE"]' in TEXT
    assert 'values   = ["RUN#*", "OUTBOX"]' in table["ReadInBatches"]
    assert 'values   = ["RUN#*"]' in table["QueryRuns"]
    assert 'values   = ["RUN#*"]' in table["ChangeRunItems"]
    assert 'test     = "ForAllValues:StringEquals"' in table["ReleaseLoopLock"]
    assert 'values   = ["STORE"]' in table["ReleaseLoopLock"]
    for banned in ("dynamodb:Scan", "dynamodb:BatchWriteItem", "dynamodb:*"):
        assert banned not in TEXT


def test_both_buckets_are_listable_without_a_condition_so_a_missing_key_answers_404_not_403() -> (
    None
):
    parts = statements(block("data", POLICY, "worker"))
    listing = parts["ListInputsAndEvidence"]
    assert resources(listing) == (
        '[aws_s3_bucket.data["inputs"].arn, aws_s3_bucket.data["evidence"].arn]'
    )
    assert "condition" not in listing
    assert "s3:prefix" not in block("data", POLICY, "worker")
    assert resources(parts["ReadInputs"]) == '["${aws_s3_bucket.data["inputs"].arn}/inputs/*"]'
    assert resources(parts["ReadWriteRunEvidence"]) == (
        '["${aws_s3_bucket.data["evidence"].arn}/runs/*/evidence/*"]'
    )
    assert resources(parts["WriteRunBundles"]) == (
        '["${aws_s3_bucket.data["evidence"].arn}/bundles/*"]'
    )
    assert resources(parts["ReadRunBundles"]) == (
        '["${aws_s3_bucket.data["evidence"].arn}/bundles/*"]'
    )
    assert resources(parts["ProbeConditionalWrites"]) == (
        '["${aws_s3_bucket.data["evidence"].arn}/probe/*"]'
    )


def test_commit_bundles_expire_sixty_days_after_they_are_written() -> None:
    rule = block("resource", "aws_s3_bucket_lifecycle_configuration", "evidence", ALL)
    rule = rule[rule.index('id     = "expire-commit-bundles"') :].split("  rule {")[0]
    assert 'status = "Enabled"' in rule
    assert re.search(r'filter \{\s+prefix = "bundles/"\s+\}', rule)
    assert re.search(r"expiration \{\s+days = 60\s+\}", rule)


def test_the_controller_role_writes_and_reads_bundles_and_nothing_else_under_them() -> None:
    parts = statements(block("data", POLICY, "controller", ALL))
    found = grants(block("data", POLICY, "controller", ALL))
    assert found["WriteRunBundles"] == {"s3:PutObject"}
    assert found["ReadRunBundles"] == {"s3:GetObject"}
    for sid in ("WriteRunBundles", "ReadRunBundles"):
        assert resources(parts[sid]) == '["${aws_s3_bucket.data["evidence"].arn}/bundles/*"]'
    assert not any(
        "bundles" in resources(part) and sid not in ("WriteRunBundles", "ReadRunBundles")
        for sid, part in parts.items()
    )


def test_the_instance_role_reads_one_secret_by_name_and_no_wildcard_over_it() -> None:
    parts = statements(block("data", POLICY, "worker"))
    assert "resources = local.worker_parameter_arns" in parts["ReadRelayParameters"]
    arns = TEXT[TEXT.index("worker_parameter_arns = concat(") :].split("\n  )\n")[0]
    lines = re.findall(r'^\s*"\$\{local\.worker_parameters\}/secrets/([\w-]+)",$', arns, re.M)
    assert lines == SECRETS_READ_BY_THE_HOST
    assert "secrets/*" not in TEXT
    assert 'for prefix in ["config", "host", "images", "lifecycle"]' in arns
    fetch = (ROOT / "infra" / "worker" / "relay-fetch-secrets").read_text("utf-8")
    read = re.findall(r'^\s*read_parameter "\$SECRETS/\$(\w+)" required$', fetch, re.M)
    names = dict(re.findall(r"^(\w+)=([\w-]+)$", fetch, re.M))
    assert [names[variable] for variable in read] == SECRETS_READ_BY_THE_HOST
    assert sorted(names[variable] for variable in read) == sorted(SECRETS_READ_BY_THE_HOST)
    worker = (PLATFORM / "worker.tf").read_text("utf-8")
    assert re.findall(r'"/relay/secrets/([\w-]+)"', worker) == SECRETS_THE_OWNER_CREATES


def test_nothing_under_the_secrets_prefix_is_a_parameter() -> None:
    parameters = [
        b
        for kind in ("resource", "data")
        for b in blocks(kind)
        if b.startswith('"aws_ssm_parameter"')
    ]
    assert len(parameters) == 6
    for body in parameters:
        assert "/relay/secrets" not in body
        assert "secret" not in body.lower()
    locals_text = TEXT[TEXT.index("worker_config = {") :].split("\n}\n")[0]
    assert "secret" not in locals_text.lower()
    assert "aws_secretsmanager" not in TEXT
    assert (PLATFORM / "worker.tf").read_text("utf-8").count("/relay/secrets") == 5
    assert TEXT.count("worker_secret_names") == 1
    assert "var.worker_enabled ? local.worker_secret_names : []" in ALL


def test_the_parameters_the_owner_edits_ignore_value_changes() -> None:
    hand = block("resource", "aws_ssm_parameter", "worker_hand_edited")
    assert "ignore_changes = [value]" in hand
    keys = re.findall(r'"(/relay/[a-z_/]+)"\s*=', TEXT)
    assert set(keys) == {
        "/relay/config/month_limit_usd",
        "/relay/config/broker_repositories",
        "/relay/host/release",
        "/relay/host/os_release",
        "/relay/lifecycle/keep_awake",
    }
    assert "ignore_changes" not in block("resource", "aws_ssm_parameter", "worker_config")
    instance_id = block("resource", "aws_ssm_parameter", "worker_instance_id")
    assert 'name  = "/relay/config/instance_id"' in instance_id
    assert "ignore_changes" not in instance_id


def test_the_function_reads_the_instance_at_run_time_and_deploys_like_the_api() -> None:
    function = block("resource", "aws_lambda_function", "lifecycle")
    assert "aws_instance" not in function
    assert "RELAY_INSTANCE_ID_PARAMETER" in function
    assert "RELAY_MONTH_LIMIT_PARAMETER" in function
    assert "RELAY_INSTANCE_ID " not in function
    ignored = "ignore_changes = [filename, source_code_hash, s3_bucket, s3_key, s3_object_version]"
    assert ignored in function
    assert 'architectures = ["arm64"]' in function
    assert "aws_iam_role.lifecycle.arn" in function


def test_the_schedule_is_off_until_asked_for_and_errors_are_noticed() -> None:
    rule = block("resource", "aws_cloudwatch_event_rule", "lifecycle")
    assert 'schedule_expression = "rate(5 minutes)"' in rule
    assert 'state               = var.lifecycle_schedule_enabled ? "ENABLED" : "DISABLED"' in rule
    default = re.search(r'variable "lifecycle_schedule_enabled".*?default\s*=\s*(\w+)', ALL, re.S)
    assert default
    assert default.group(1) == "false"
    for name in ("lifecycle_latest", "lifecycle_live"):
        assert "maximum_retry_attempts = 0" in block(
            "resource", "aws_lambda_function_event_invoke_config", name
        )
    alarm = block("resource", "aws_cloudwatch_metric_alarm", "lifecycle_errors")
    assert 'metric_name         = "Errors"' in alarm
    assert "alarm_actions       = [local.alarm_topic_arn]" in alarm


def test_the_worker_publishes_metrics_to_its_own_namespace_only_and_two_alarms_watch_them() -> None:
    parts = statements(block("data", POLICY, "worker"))
    metrics = parts["PublishHostMetrics"]
    assert 'variable = "cloudwatch:namespace"' in metrics
    assert "values   = [local.worker_metrics_namespace]" in metrics
    assert 'worker_metrics_namespace = "relay/Worker"' in TEXT
    for name, metric, threshold, operator in (
        ("worker_memory_low", "MemAvailableBytes", "536870912", "LessThanThreshold"),
        ("worker_data_full", "DataUsedPercent", "80", "GreaterThanThreshold"),
    ):
        alarm = block("resource", "aws_cloudwatch_metric_alarm", name)
        assert f'metric_name         = "{metric}"' in alarm
        assert "namespace           = local.worker_metrics_namespace" in alarm
        assert f"threshold           = {threshold}" in alarm
        assert f'comparison_operator = "{operator}"' in alarm
        assert 'treat_missing_data  = "notBreaching"' in alarm
        assert "alarm_actions       = [local.alarm_topic_arn]" in alarm


def test_the_api_may_only_invoke_the_lifecycle_function() -> None:
    nudge = block("data", POLICY, "api_nudge")
    assert grants(nudge) == {"NudgeLifecycle": {"lambda:InvokeFunction"}}
    assert (
        resources(nudge)
        == "[aws_lambda_function.lifecycle[0].arn, aws_lambda_alias.lifecycle_live[0].arn]"
    )
    api = (PLATFORM / "api.tf").read_text("utf-8")
    assert "var.worker_enabled ? { RELAY_LIFECYCLE_FUNCTION = local.lifecycle_name } : {}" in api


PUSHOVER_PARAMETERS = {"/relay/secrets/pushover-api-token", "/relay/secrets/pushover-user-key"}


NTFY_PARAMETERS = {f"/relay/secrets/ntfy-{part}" for part in ("topic", "url", "token")}


def test_the_worker_role_cannot_read_the_pushover_values_and_publishes_only_to_the_owner_topic() -> (
    None
):
    policy = block("data", POLICY, "worker")
    parts = statements(policy)
    assert "pushover" not in policy.lower()
    assert "ntfy" not in policy.lower()
    assert "secrets/*" not in policy
    assert set(re.findall(r"/relay/secrets/pushover-[a-z-]+", TEXT)) == PUSHOVER_PARAMETERS
    assert resources(parts["PublishOwnerNotices"]) == "[aws_sns_topic.owner.arn]"
    published = [
        sid for sid, found in grants(policy).items() if any(a.startswith("sns:") for a in found)
    ]
    assert published == ["PublishOwnerNotices"]
    controller = block("data", POLICY, "controller", ALL)
    assert "sns:" not in controller


def test_the_notify_role_reads_two_parameters_and_counts_in_its_own_partition_only() -> None:
    policy = block("data", POLICY, "notify")
    parts = statements(policy)
    assert grants(policy) == {
        "WriteOwnLogs": {"logs:CreateLogStream", "logs:PutLogEvents"},
        "ReadTheTwoPushoverParameters": {"ssm:GetParameter"},
        "ReadTheNtfyParameters": {"ssm:GetParameter"},
        "CountForwardedNotices": {"dynamodb:GetItem", "dynamodb:PutItem"},
        "DecryptParametersWithTheDefaultKey": {"kms:Decrypt"},
    }
    count = parts["CountForwardedNotices"]
    assert resources(count) == "[aws_dynamodb_table.main.arn]"
    assert 'test     = "ForAllValues:StringEquals"' in count
    assert 'variable = "dynamodb:LeadingKeys"' in count
    assert 'values   = ["NOTIFY"]' in count
    assert 'test     = "Null"' in count
    assert 'values   = ["false"]' in count
    assert "BROKER" not in count
    assert "resources = local.pushover_parameter_arns" in parts["ReadTheTwoPushoverParameters"]
    assert "resources = local.ntfy_parameter_arns" in parts["ReadTheNtfyParameters"]
    assert set(re.findall(r"/relay/secrets/ntfy-[a-z]+", TEXT)) == NTFY_PARAMETERS
    assert (
        resources(parts["WriteOwnLogs"])
        == '["${aws_cloudwatch_log_group.notify[0].arn}:log-stream:*"]'
    )
    kms = parts["DecryptParametersWithTheDefaultKey"]
    assert 'variable = "kms:ViaService"' in kms
    assert 'values   = ["ssm.${local.region}.amazonaws.com"]' in kms
    for banned in ("s3:", "ec2:", "sns:", "lambda:", "*"):
        assert banned not in policy.replace("log-stream:*", "")
    attached = [
        b
        for b in blocks("resource")
        if b.startswith('"aws_iam_role_policy"') and "aws_iam_role.notify[0]" in b
    ]
    assert len(attached) == 2
    assert "resources = [for" not in policy


def test_the_notify_function_holds_parameter_names_not_values_and_only_the_dashboard_link_prefix() -> (
    None
):
    function = block("resource", "aws_lambda_function", "notify")
    assert 'handler       = "relay_notify.handler.handle"' in function
    assert "reserved_concurrent_executions" not in function
    # Six parameter reads, four calls to count, and two posts: a function that runs out of time
    # after one service took a notice would be retried and send it there again.
    read = handler.ATTEMPTS * (handler.CONNECT_SECONDS + handler.READ_SECONDS)
    post = delivery.TIMEOUT_SECONDS + 1
    (allowed,) = re.findall(r"timeout += ([0-9]+)", function)
    assert 10 * read + 2 * post < int(allowed)
    assert 'RELAY_LINK_PREFIX              = "${local.dashboard_origin}/"' in function
    assert "RELAY_PUSHOVER_TOKEN_PARAMETER = local.pushover_token_parameter" in function
    assert "RELAY_PUSHOVER_USER_PARAMETER  = local.pushover_user_parameter" in function
    assert function.count(" = local.pushover_") == 2
    for part in ("topic", "url", "token"):
        assert re.search(
            rf"RELAY_NTFY_{part.upper()}_PARAMETER += local\.ntfy_{part}_parameter\n", function
        )
    assert "RELAY_TABLE_NAME               = aws_dynamodb_table.main.name" in function
    assert "data.aws_ssm_parameter" not in function
    ignored = "ignore_changes = [filename, source_code_hash, s3_bucket, s3_key, s3_object_version]"
    assert ignored in function
    assert "aws_iam_role.notify[0].arn" in function


def test_the_owner_topic_feeds_the_function_and_the_function_s_alarms_reach_email_only() -> None:
    sub = block("resource", "aws_sns_topic_subscription", "notify")
    assert 'protocol  = "lambda"' in sub
    assert "topic_arn = aws_sns_topic.owner.arn" in sub
    assert "aws_lambda_alias.notify_live[0].arn" in sub
    permission = block("resource", "aws_lambda_permission", "notify_owner_topic")
    assert 'principal     = "sns.amazonaws.com"' in permission
    assert "source_arn    = aws_sns_topic.owner.arn" in permission
    for name in ("notify_errors", "notify_dropped"):
        alarm = block("resource", "aws_cloudwatch_metric_alarm", name)
        assert "alarm_actions       = [local.notify_alarm_topic_arn]" in alarm
        assert "aws_sns_topic.owner" not in alarm
    assert (
        "notify_alarm_topic_arn = var.alarm_topic != null ? var.alarm_topic.arn : one(aws_sns_topic.notify_alarms[*].arn)"
        in ALL
    )
    email = block("resource", "aws_sns_topic_subscription", "notify_alarms_email")
    assert 'protocol  = "email"' in email
    assert "topic_arn = aws_sns_topic.notify_alarms[0].arn" in email
    subscriptions = [b for b in blocks("resource") if b.startswith('"aws_sns_topic_subscription"')]
    assert len([b for b in subscriptions if "notify_alarms[0]" in b]) == 1
    assert len((PLATFORM / "notify.tf").read_text("utf-8").split("aws_sns_topic_subscription")) == 2


def test_a_failed_delivery_trips_the_errors_alarm_and_the_dropped_alarm_counts_only_drops() -> None:
    errors = block("resource", "aws_cloudwatch_metric_alarm", "notify_errors")
    assert 'namespace           = "AWS/Lambda"' in errors
    assert 'metric_name         = "Errors"' in errors
    filtered = block("resource", "aws_cloudwatch_log_metric_filter", "notify_dropped")
    assert (
        'pattern        = "{ $.level = \\"ERROR\\" && $.message = \\"a notice was dropped*\\" }"'
        in filtered
    )
    dropped = block("resource", "aws_cloudwatch_metric_alarm", "notify_dropped")
    assert 'metric_name         = "NoticesDropped"' in dropped
    assert 'namespace           = "relay/notify"' in dropped
    assert "threshold           = 0" in dropped
    service = (ROOT / "packages" / "notify" / "src" / "relay_notify" / "service.py").read_text(
        "utf-8"
    )
    assert 'DROPPED = "a notice was dropped"' in service
    assert "a notice was dropped" in filtered


def test_the_machine_learns_the_topic_from_a_parameter_it_can_read_without_the_secrets() -> None:
    parameter = block("resource", "aws_ssm_parameter", "worker_notice_topic")
    assert 'name  = "/relay/config/notice_topic_arn"' in parameter
    assert "value = aws_sns_topic.owner.arn" in parameter
    fetch = (ROOT / "infra" / "worker" / "relay-fetch-secrets").read_text("utf-8")
    assert "NOTICE_TOPIC_ARN=notice_topic_arn" in fetch
    assert "pushover" not in fetch.lower()
