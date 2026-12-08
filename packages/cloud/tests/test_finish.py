"""`relay-cloud finish` on the stand-in, after the block `module` printed was really applied with
OpenTofu in a stack of its own."""

import dataclasses
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
from app_github import FakeGitHub
from app_steps import make_new_app
from browser_stand_in import Browser
from module_caller import environment, execute, require
from module_run import (
    ARGS,
    BUCKET,
    apply_block,
    block_of,
    record_of,
    sandbox_for,
)
from plan_base import unpack

from aws_sandbox import REGION, Sandbox
from relay_cloud.checkout import find
from relay_cloud.standin import StandIn
from stand_in_world import (
    ACCOUNT,
    MAIN,
    Moto,
    Terminal,
    require_programs,
    run_with_yes,
    run_without_terminal,
)

pytestmark = pytest.mark.tofu

EMAIL = "owner@example.com"
FINISH = ["--profile", "stand-in", "--region", REGION, "--github-app", "skip"]


@dataclasses.dataclass
class Applied:
    moto: Moto
    sandbox: Sandbox
    stack: Path
    outputs: Path
    values: dict[str, Any]
    plan_code: int
    data: Path


def plan_code(applied_stack: Path, moto: Moto, sandbox: Sandbox, data: Path) -> int:
    env = environment(sandbox, StandIn(moto.endpoint), data)
    done = execute(
        "tofu", applied_stack, env, "plan", "-detailed-exitcode", "-input=false", "-no-color"
    )
    assert done.returncode in (0, 2), done.stderr + done.stdout[-2000:]
    return done.returncode


@pytest.fixture(scope="module")
def applied(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Applied:
    require_programs()
    require("tofu")
    tmp = tmp_path_factory.mktemp("finish")
    sandbox = sandbox_for(stand_in_server, tmp / "home")
    first = run_with_yes(sandbox, ARGS, command="module")
    assert first.code == 0, first.output[-3000:]
    stack, text = apply_block(stand_in_server, sandbox, block_of(first), tmp)
    outputs = tmp / "outputs.json"
    outputs.write_text(text)
    code = plan_code(stack, stand_in_server, sandbox, tmp / "data")
    return Applied(stand_in_server, sandbox, stack, outputs, json.loads(text), code, tmp / "data")


def finish_args(file: Path | str) -> list[str]:
    return [*FINISH, "--outputs", str(file)]


def user_exists(applied: Applied) -> bool:
    pool = applied.values["user_pool_id"]
    found = applied.moto.client("cognito-idp").list_users(UserPoolId=pool)["Users"]
    return any(a["Value"] == EMAIL for u in found for a in u["Attributes"])


def dashboard_files(applied: Applied) -> int:
    listed = applied.moto.client("s3").list_objects_v2(Bucket=applied.values["dashboard_bucket"])
    return int(listed.get("KeyCount", 0))


def env_files(applied: Applied) -> list[Path]:
    return sorted((applied.sandbox.home / ".relay").glob("env*"))


def undo(applied: Applied) -> None:
    """What `finish` does, taken back, so the next case starts where the first one did."""
    moto, values = applied.moto, applied.values
    cognito = moto.client("cognito-idp")
    if user_exists(applied):
        cognito.admin_delete_user(UserPoolId=values["user_pool_id"], Username=EMAIL)
    s3, bucket = moto.client("s3"), values["dashboard_bucket"]
    for item in s3.list_objects_v2(Bucket=bucket).get("Contents", []):
        s3.delete_object(Bucket=bucket, Key=item["Key"])
    for path in env_files(applied):
        path.unlink()


def test_it_shows_one_screen_then_does_what_up_does_after_its_apply(applied: Applied) -> None:
    terminal = Terminal(applied.sandbox, finish_args(applied.outputs), command="finish")
    terminal.wait_for("Type yes to go ahead")
    screen = terminal.output.replace("\r\n", "\n").split("Type yes to go ahead")[0]
    assert "The outputs are this install's" in screen
    assert f"Login: create the user {EMAIL}." in screen
    assert "Dashboard: upload " in screen
    assert "Settings file: write " in screen
    assert "GitHub App: skipped, as you asked." in screen
    assert "Worker: then I look at it, and wait for its first beat" in screen
    assert "Cost: nothing this makes bills by the hour or the month." in screen
    assert "Nothing has been changed in AWS so far." in screen
    assert not user_exists(applied)
    terminal.send("yes")
    done = terminal.finish()
    assert done.code == 0, done.output[-3000:]
    assert user_exists(applied)
    assert dashboard_files(applied) > 3
    assert [p.name for p in env_files(applied)] == ["env"]
    assert "Sign in as" in done.output
    assert "Worker: the first beat came at" in done.output or "Worker: it last beat" in done.output
    assert plan_code(applied.stack, applied.moto, applied.sandbox, applied.data) == (
        applied.plan_code
    )


def test_a_second_run_with_nothing_to_do_says_so_and_asks_nothing(applied: Applied) -> None:
    done = run_without_terminal(applied.sandbox, finish_args(applied.outputs), command="finish")
    assert done.code == 0, done.output[-2000:]
    assert "Nothing to change: relay is already finished at" in done.output
    assert "Type yes" not in done.output


STEPS = ["published", "login", "dashboard", "env"]


@pytest.mark.parametrize("step", STEPS)
def test_a_run_stopped_after_each_step_is_finished_by_the_same_command_again(
    applied: Applied, step: str
) -> None:
    undo(applied)
    args = finish_args(applied.outputs)
    stopped = run_with_yes(applied.sandbox, args, stop_after=step, command="finish")
    assert stopped.code == 3, stopped.output[-2000:]
    done = run_with_yes(applied.sandbox, args, command="finish")
    assert done.code == 0, done.output[-3000:]
    assert user_exists(applied)
    assert dashboard_files(applied) > 3
    assert env_files(applied)
    quiet = run_without_terminal(applied.sandbox, args, command="finish")
    assert "Nothing to change" in quiet.output


def damage(applied: Applied, **changes: Any) -> dict[str, Any]:
    return {**applied.values, **changes}


OTHER_INSTALL = {
    "a user pool that is not this install's": ("user_pool_id", f"{REGION}_Zzzzzzzzz"),
    "a distribution that is not this install's": ("dashboard_distribution_id", "EABCDEFGHIJKL"),
    "a function of another install": ("api_function_name", "other-api"),
    "a table of another install": ("table_name", "other-main"),
    "a worker in another zone": ("worker_zone", "us-west-2d"),
    "a machine that is not in the account": ("worker_instance_id", "i-0123456789abcdef0"),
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
    assert "does not run the package `module` uploaded for it" in " ".join(done.output.split())


DAMAGED = {
    "an empty file": ("", "There is nothing in the outputs"),
    "text that is not JSON": ("terraform said no", "The outputs are not JSON"),
    "a list": ("[1, 2]", "The outputs are not an object"),
    "one output without the others": ('{"api_url": "https://x"}', "The outputs lack "),
    "the whole of terraform output": (None, "The outputs lack "),
    "an output that is not text": (None, "is missing, empty or not text"),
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
        "terraform -chdir=PATH_TO_YOUR_STACK output -json relay | uv run relay-cloud finish "
        "--outputs - --profile stand-in --region us-west-2"
    ) in text
    assert "never run Terraform or OpenTofu myself" in text
    assert "From the relay checkout, run:" in text


def run_with_input(
    applied: Applied, args: list[str], text: str
) -> subprocess.CompletedProcess[str]:
    """The command with the outputs on standard input and no terminal at all."""
    return subprocess.run(
        [sys.executable, str(MAIN), applied.moto.endpoint, "-", "finish", *args],
        input=text,
        capture_output=True,
        text=True,
        env=applied.sandbox.env,
        start_new_session=True,
        timeout=900,
        check=False,
    )


def test_outputs_on_standard_input_work_when_nothing_has_to_be_asked(applied: Applied) -> None:
    undo(applied)
    assert run_with_yes(applied.sandbox, finish_args(applied.outputs), command="finish").code == 0
    done = run_with_input(applied, [*FINISH, "--outputs", "-"], applied.outputs.read_text())
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Nothing to change" in done.stdout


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
    assert ACCOUNT


def test_a_checkout_that_is_not_at_the_commit_the_block_was_made_from_is_refused(
    applied: Applied,
) -> None:
    s3 = applied.moto.client("s3")
    good = record_of(applied.moto)
    s3.put_object(
        Bucket=BUCKET,
        Key="settings/module.json",
        Body=json.dumps({**good, "release": "0" * 40}).encode(),
    )
    try:
        done = run_without_terminal(applied.sandbox, finish_args(applied.outputs), command="finish")
    finally:
        s3.put_object(Bucket=BUCKET, Key="settings/module.json", Body=json.dumps(good).encode())
    assert done.code == 1, done.output
    assert "This checkout is at" in " ".join(done.output.split())
    assert "git checkout " + "0" * 40 in " ".join(done.output.split())


def test_a_checkout_with_uncommitted_changes_is_refused(applied: Applied, tmp_path: Path) -> None:
    head = record_of(applied.moto)["release"]
    released = unpack(find(), tmp_path / "dirty", head)
    (tmp_path / "dirty" / "README.md").write_text("changed\n")
    env = {**applied.sandbox.env, "RELAY_TEST_REQUIRE_CLEAN": "1"}
    box = dataclasses.replace(applied.sandbox, env=env)
    terminal = Terminal(box, finish_args(applied.outputs), released=released, command="finish")
    done = terminal.finish()
    assert done.code == 1, done.output[-2000:]
    assert "uncommitted changes to tracked files" in " ".join(done.output.split())


def test_outputs_from_a_pipe_and_the_answer_from_the_terminal_work_together(
    applied: Applied,
) -> None:
    undo(applied)
    text = applied.outputs.read_text()
    terminal = Terminal(
        applied.sandbox, [*FINISH, "--outputs", "-"], command="finish", stdin_text=text
    )
    terminal.wait_for("Type yes to go ahead")
    assert not user_exists(applied)
    terminal.send("yes")
    done = terminal.finish()
    assert done.code == 0, done.output[-3000:]
    assert user_exists(applied)
    assert env_files(applied)


def test_a_dashboard_that_is_already_there_still_says_where_it_is_and_how_to_sign_in(
    applied: Applied,
) -> None:
    undo(applied)
    s3, bucket = applied.moto.client("s3"), applied.values["dashboard_bucket"]
    assert user_exists(applied) is False
    assert dashboard_files(applied) == 0
    done = run_with_yes(applied.sandbox, finish_args(applied.outputs), command="finish")
    assert done.code == 0, done.output[-3000:]
    assert f"Dashboard: {applied.values['dashboard_url']}" in done.output
    assert "Sign in as" in done.output
    assert s3.list_objects_v2(Bucket=bucket)["KeyCount"] > 3


def test_a_run_that_made_nothing_is_not_asked_for_and_checks_the_api_first(
    applied: Applied,
) -> None:
    done = run_without_terminal(applied.sandbox, finish_args(applied.outputs), command="finish")
    assert done.code == 0, done.output[-2000:]
    assert "Type yes" not in done.output
    assert "Nothing to change: relay is already finished at" in done.output
    assert not [p for p in env_files(applied) if p.name != "env"]


def test_settings_still_to_publish_are_put_live_and_the_stack_s_plan_is_unchanged(
    applied: Applied,
) -> None:
    main = applied.stack / "main.tf"
    text = main.read_text()
    changed_text = re.sub(r'(\n  month_limit_usd\s*=\s*)"5"', r'\1"6"', text)
    assert changed_text != text
    main.write_text(changed_text)
    env = environment(applied.sandbox, StandIn(applied.moto.endpoint), applied.data)
    changed = execute(
        "tofu", applied.stack, env, "apply", "-auto-approve", "-input=false", "-no-color"
    )
    assert changed.returncode == 0, changed.stderr + changed.stdout[-2000:]
    before = plan_code(applied.stack, applied.moto, applied.sandbox, applied.data)
    terminal = Terminal(applied.sandbox, finish_args(applied.outputs), command="finish")
    terminal.wait_for("Type yes to go ahead")
    assert "API settings: the API's environment changed" in terminal.output
    terminal.send("yes")
    done = terminal.finish()
    assert done.code == 0, done.output[-3000:]
    assert "Putting the API's new settings live." in done.output
    assert plan_code(applied.stack, applied.moto, applied.sandbox, applied.data) == before


def owner_box(box: Sandbox, github: FakeGitHub) -> Sandbox:
    """The owner's environment with the fake GitHub, and no way to open a browser."""
    env = {k: v for k, v in box.env.items() if k != "RELAY_TEST_GITHUB_APP"}
    env["RELAY_TEST_APP_GITHUB"] = github.url
    env["SSH_CONNECTION"] = "10.0.0.1 22 10.0.0.2 22"
    return dataclasses.replace(box, env=env)


def test_a_stop_in_the_middle_of_the_app_step_is_finished_by_the_next_run(
    applied: Applied,
) -> None:
    undo(applied)
    github = FakeGitHub()
    try:
        box = owner_box(applied.sandbox, github)
        args = ["--profile", "stand-in", "--region", REGION, "--outputs", str(applied.outputs)]
        first = Terminal(box, args, command="finish")
        first.wait_for("Type yes to go ahead")
        assert "GitHub App: after the install, I open your browser" in first.output
        first.send("yes")
        first.wait_for("Which one [1]: ")
        first.send("")
        first.wait_for("belong to your own account")
        first.send("account")
        first.wait_for("Name for the App")
        first.send("relay-stopped")
        first.wait_for("on this computer.")
        os.write(first.master, b"\x03")
        stopped = first.finish()
        assert stopped.code == 130, stopped.output[-3000:]
        assert "GitHub App: stopped before it finished. Run `uv run relay-cloud finish` again." in (
            " ".join(stopped.output.split())
        )
        assert "Dashboard: https://" in stopped.output
        assert github.apps == {}

        browser = Browser(github.url)
        second = Terminal(box, args, command="finish")
        second.wait_for("Type yes to go ahead")
        second.send("yes")
        app = make_new_app(second, github, browser, ["owner/one"], "all")
        done = second.finish()
        browser.join()
        assert done.code == 0, done.output[-3000:]
        assert "GitHub App: 'relay-e2e' is set up." in done.output
        stored = applied.moto.client("ssm").get_parameter(
            Name="/relay/secrets/github-app-key", WithDecryption=True
        )
        assert stored["Parameter"]["Value"] == app.pem
    finally:
        github.stop()
