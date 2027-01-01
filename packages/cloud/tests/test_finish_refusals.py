"""`relay-cloud finish` on outputs that are not this install's, damaged, missing or from a pipe
with no terminal, and what the stack's owner is told after the apply."""

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from finish_world import (
    EMAIL,
    FINISH,
    Applied,
    dashboard_files,
    env_files,
    finish_args,
    make_applied,
    run_with_input,
    undo,
    user_exists,
)
from module_run import BUCKET, record_of

from aws_sandbox import REGION
from stand_in_world import (
    Moto,
    run_without_terminal,
)

pytestmark = pytest.mark.tofu


@pytest.fixture(scope="module")
def applied(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Applied:
    return make_applied(stand_in_server, tmp_path_factory)


def damage(applied: Applied, **changes: Any) -> dict[str, Any]:
    return {**applied.values, **changes}


OTHER_INSTALL = {
    "a user pool that is not this install's": ("user_pool_id", f"{REGION}_Zzzzzzzzz"),
    "a distribution that is not this install's": ("dashboard_distribution_id", "EABCDEFGHIJKL"),
    "a function of another install": ("api_function_name", "other-api"),
    "an address in another region": (
        "api_url",
        "https://abcdefghij.execute-api.eu-west-1.amazonaws.com",
    ),
}


@pytest.mark.parametrize("case", list(OTHER_INSTALL))
def test_outputs_that_are_not_this_install_s_are_refused_before_anything_changes(
    applied: Applied, tmp_path: Path, case: str
) -> None:
    undo(applied)
    name, value = OTHER_INSTALL[case]
    file = tmp_path / "other.json"
    file.write_text(json.dumps(damage(applied, **{name: value})))
    done = run_without_terminal(applied.sandbox, finish_args(file), command="finish")
    assert done.code == 1, done.output[-2000:]
    assert "I changed nothing." in done.output
    assert "Type yes" not in done.output
    assert not user_exists(applied)
    assert dashboard_files(applied) == 0
    assert not env_files(applied)


def test_a_function_that_runs_other_code_than_was_uploaded_is_refused(applied: Applied) -> None:
    lam = applied.moto.client("lambda")
    name = applied.values["lifecycle_function_name"]
    recorded = record_of(applied.moto)["api_artifact"]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("handler.py", "# changed\n")
    lam.update_function_code(FunctionName=name, ZipFile=buffer.getvalue())
    try:
        done = run_without_terminal(applied.sandbox, finish_args(applied.outputs), command="finish")
    finally:
        lam.update_function_code(
            FunctionName=name,
            S3Bucket=recorded["s3_bucket"],
            S3Key=recorded["s3_key"],
            S3ObjectVersion=recorded["s3_object_version"],
        )
    assert done.code == 1, done.output[-2000:]
    assert "does not run a package `module` uploaded or code the commit file records" in " ".join(
        done.output.split()
    )


DAMAGED = {
    "an empty file": ("", "There is nothing in the outputs"),
    "text that is not JSON": ("terraform said no", "The outputs are not JSON"),
    "one output without the others": ('{"api_url": "https://x"}', "The outputs lack "),
    "the whole of terraform output": (None, "The outputs lack "),
    "an address with another scheme": (None, "not an address this install has"),
}


@pytest.mark.parametrize("case", list(DAMAGED))
def test_a_damaged_or_empty_file_is_refused_with_a_sentence(
    applied: Applied, tmp_path: Path, case: str
) -> None:
    text, sentence = DAMAGED[case]
    if case == "the whole of terraform output":
        text = json.dumps({"relay": {"value": applied.values, "type": "object"}})
    if case == "an output that is not text":
        text = json.dumps(damage(applied, table_name=7))
    if case == "an address with another scheme":
        text = json.dumps(
            damage(applied, api_url="http://abcdefghij.execute-api.us-west-2.amazonaws.com")
        )
    file = tmp_path / "damaged.json"
    file.write_text(text or "")
    done = run_without_terminal(applied.sandbox, finish_args(file), command="finish")
    assert done.code == 1, done.output
    assert sentence in " ".join(done.output.split())
    assert "I changed nothing." in done.output


def test_without_outputs_it_says_the_command_to_run_and_changes_nothing(applied: Applied) -> None:
    done = run_without_terminal(applied.sandbox, FINISH, command="finish")
    assert done.code == 1
    text = " ".join(done.output.split())
    assert (
        "terraform -chdir=PATH_TO_YOUR_STACK output -json relay | uv run relay cloud finish "
        "--outputs - --profile stand-in --region us-west-2"
    ) in text
    assert "never run Terraform or OpenTofu myself" in text
    assert "Run this from the relay checkout:" in text


def test_outputs_on_standard_input_with_a_question_to_ask_and_no_terminal_say_what_to_do(
    applied: Applied,
) -> None:
    undo(applied)
    done = run_with_input(applied, [*FINISH, "--outputs", "-"], applied.outputs.read_text())
    assert done.returncode == 1, done.stdout + done.stderr
    said = " ".join(done.stderr.split())
    assert "I read the outputs from standard input, so there is no terminal to answer on" in said
    assert "terraform output -json relay > outputs.json" in said
    assert not user_exists(applied)


def test_another_email_after_the_apply_is_answered_with_what_can_be_edited_and_nothing_is_deleted(
    applied: Applied,
) -> None:
    other = ["--profile", "stand-in", "--region", REGION, "--email", "other@example.com"]
    done = run_without_terminal(applied.sandbox, other, command="module")
    assert done.code == 1, done.output
    said = " ".join(done.output.split())
    assert "and your stack has applied it" in said
    assert "edit owner_email in your block and apply it" in said
    assert "delete" not in said.lower().replace("deleted", "")
    assert "/relay/secrets/provider-api-key" not in said
    keys = [o["Key"] for o in applied.moto.client("s3").list_objects_v2(Bucket=BUCKET)["Contents"]]
    assert "settings/module.json" in keys
    assert record_of(applied.moto)["owner_email"] == EMAIL


def test_status_of_an_applied_install_says_the_stack_looks_after_it_and_is_well(
    applied: Applied,
) -> None:
    done = run_without_terminal(
        applied.sandbox, ["--profile", "stand-in", "--region", REGION], command="status"
    )
    assert done.code == 0, done.output
    assert "Your own Terraform or OpenTofu stack looks after this install." in done.output
