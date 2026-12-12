"""The tofu image built through the real build path, and its tools in the real sandbox."""

import time
from pathlib import Path

import pytest
from tofu_support import REAL, fake_mirror, fake_package, fake_tree, real_tree, run, toy_tree
from tofu_support import tofu_box as tofu_box

from relay_controller.container import PATH, DockerSandbox

pytestmark = pytest.mark.docker

INIT = "tofu init -backend=false -input=false"
TOOLS = f"""
set -e
for tool in tofu tflint trivy; do
    test "$(command -v $tool)" = /usr/local/bin/$tool
done
tofu version | head -1 | grep -q '^OpenTofu v1.13.11$'
tflint --version | head -1 | grep -q '^TFLint version 0.66.0$'
tflint --version | grep -q 'ruleset.aws (0.50.0)'
trivy --version | head -1 | grep -q '^Version: 0.77.0$'
! command -v curl && ! command -v wget
tofu fmt -check -recursive
{INIT}
tofu validate
tofu test
tflint
trivy config --quiet --exit-code 1 .
echo "$PATH"
"""
OPEN = (
    'resource "aws_security_group_rule" "ssh" {\n  type = "ingress"\n'
    '  cidr_blocks = ["0.0.0.0/0"]\n  from_port = 22\n  to_port = 22\n  protocol = "tcp"\n'
    '  security_group_id = "sg-1"\n}\n'
)


def test_each_tool_runs_offline_at_its_pinned_version_under_the_fixed_path(
    tofu_box: DockerSandbox, tmp_path: Path
) -> None:
    status, log = run(tofu_box, toy_tree(tmp_path), TOOLS, tmp_path, seconds=180)
    assert (status, log.splitlines()[-1]) == (0, PATH), log


def test_init_keeps_its_working_data_out_of_the_tree(
    tofu_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    before = sorted(p.name for p in tree.iterdir())
    status, log = run(tofu_box, tree, f"{INIT} && tofu test", tmp_path)
    assert status == 0, log
    assert sorted(p.name for p in tree.iterdir()) == before


def test_tofu_test_with_a_mock_provider_plans_nothing_real_and_needs_no_credentials(
    tofu_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    script = f"env | grep -E '^(AWS_|TF_VAR_|GOOGLE_|ARM_)' && exit 1; {INIT} && tofu test"
    status, log = run(tofu_box, tree, script, tmp_path)
    assert status == 0, log
    assert "1 passed, 0 failed" in log


def test_tofu_plan_for_a_real_resource_cannot_reach_a_cloud_account(
    tofu_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    (tree / "aws.tf").write_text(
        'provider "aws" {\n  region = "us-east-1"\n}\nresource "aws_sqs_queue" "q" {\n'
        '  name = "q"\n}\n'
    )
    status, log = run(tofu_box, tree, f"{INIT} && tofu plan", tmp_path)
    assert status != 0, log
    assert "hashicorp/aws" in log


def test_trivy_config_finds_a_policy_violation_offline_without_waiting_on_a_download(
    tofu_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    (tree / "open.tf").write_text(OPEN)
    started = time.monotonic()
    status, log = run(tofu_box, tree, "trivy config --exit-code 1 .", tmp_path)
    assert time.monotonic() - started < 60
    assert status == 1, log
    assert "AWS-0107" in log
    assert "Downloading the checks bundle" not in log
    assert "Falling back to embedded checks" in log


def test_trivy_without_the_skip_still_finds_the_violation_after_a_failed_download(
    tofu_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    (tree / "open.tf").write_text(OPEN)
    script = "env -u TRIVY_SKIP_CHECK_UPDATE trivy config --exit-code 1 ."
    status, log = run(tofu_box, tree, script, tmp_path)
    assert status == 1, log
    assert "Downloading the checks bundle" in log
    assert "Falling back to embedded checks" in log


def test_tflint_loads_the_aws_ruleset_from_the_image_and_has_no_other_plugin(
    tofu_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    (tree / ".tflint.hcl").write_text(
        (tree / ".tflint.hcl").read_text()
        + 'plugin "google" {\n  enabled = true\n  version = "0.30.0"\n'
        '  source  = "github.com/terraform-linters/tflint-ruleset-google"\n}\n'
    )
    status, log = run(tofu_box, tree, "tflint", tmp_path)
    assert status != 0, log
    assert 'Plugin "google" not found' in log


def test_a_committed_mirror_gives_init_its_provider_with_no_network(
    tofu_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = fake_tree(tmp_path)
    script = f"cp .terraform.lock.hcl /tmp/before; {INIT} && cmp .terraform.lock.hcl /tmp/before"
    status, log = run(
        tofu_box, tree, f"{script} && ls /tmp/tofu-data/providers/*/hashicorp", tmp_path
    )
    assert status == 0, log
    assert "null" in log


def test_a_mirror_package_that_is_not_the_one_the_lock_records_fails_init(
    tofu_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = fake_tree(tmp_path)
    other = fake_package({"terraform-provider-null_v3.3.2_x5": b"changed\n"})
    fake_mirror(tmp_path / "other", other)
    (tree / ".tofu-mirror").rename(tmp_path / "old")
    (tmp_path / "other").rename(tree / ".tofu-mirror")
    status, log = run(tofu_box, tree, INIT, tmp_path)
    assert status == 1, log
    assert "checksum" in log.lower() or "hash" in log.lower()


def test_a_provider_the_mirror_lacks_fails_init_and_never_goes_to_a_registry(
    tofu_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = fake_tree(tmp_path)
    (tree / "random.tf").write_text('resource "random_pet" "p" {}\n')
    started = time.monotonic()
    status, log = run(tofu_box, tree, INIT, tmp_path)
    assert time.monotonic() - started < 60
    assert status == 1, log
    assert "hashicorp/random" in log
    assert "mirror" in log.lower()


def test_without_a_mirror_a_provider_fails_init_instead_of_downloading(
    tofu_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = fake_tree(tmp_path)
    status, log = run(tofu_box, tree, f"rm -rf .tofu-mirror && {INIT}", tmp_path)
    assert status == 1, log
    assert "hashicorp/null" in log


@REAL
def test_a_real_provider_in_a_committed_mirror_validates_and_tests_with_a_mock(
    tofu_box: DockerSandbox, tmp_path: Path
) -> None:
    script = f"{INIT} && tofu validate && tofu test && ls /tmp/tofu-data/providers/*/hashicorp"
    status, log = run(tofu_box, real_tree(tmp_path), script, tmp_path, seconds=240)
    assert status == 0, log
    assert "2 passed, 0 failed" in log


def test_the_sandbox_has_no_network(tofu_box: DockerSandbox, tmp_path: Path) -> None:
    script = (
        "python -c \"import socket; socket.create_connection(('registry.opentofu.org', 443), 5)\""
    )
    status, log = run(tofu_box, toy_tree(tmp_path), script, tmp_path)
    assert status == 1, log
    assert "Name or service not known" in log or "unreachable" in log or "Errno" in log


def test_a_tool_in_the_tree_never_shadows_the_ones_in_the_image(
    tofu_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    for name in ("tofu", "tflint", "trivy"):
        fake = tree / name
        fake.write_text("#!/bin/sh\necho shadowed\n")
        fake.chmod(0o755)
    status, log = run(tofu_box, tree, "tofu version; tflint --version; trivy --version", tmp_path)
    assert status == 0, log
    assert "shadowed" not in log
