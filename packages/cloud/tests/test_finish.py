"""`relay-cloud finish` on the stand-in, after the block `module` printed was really applied
with OpenTofu in a stack of its own: what it does, and how it is cut and run again."""

import dataclasses
import json
import os
import re
from pathlib import Path

import pytest
from app_github import FakeGitHub
from app_steps import make_new_app
from browser_stand_in import Browser
from finish_world import (
    EMAIL,
    FINISH,
    Applied,
    dashboard_files,
    env_files,
    finish,
    finish_args,
    make_applied,
    plan_code,
    run_with_input,
    undo,
    user_exists,
)
from health_stand_in import Health
from module_caller import environment, execute
from module_run import BUCKET, record_of
from plan_base import unpack

from aws_sandbox import REGION, Sandbox
from relay_cloud import github_params
from relay_cloud.checkout import find
from relay_cloud.standin import StandIn
from stand_in_world import (
    Moto,
    Terminal,
    run_with_yes,
    run_without_terminal,
)

pytestmark = pytest.mark.tofu


@pytest.fixture(scope="module")
def applied(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Applied:
    return make_applied(stand_in_server, tmp_path_factory)


@pytest.fixture
def finished(applied: Applied) -> Applied:
    """For a case about an install `finish` has already finished."""
    finish(applied)
    return applied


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
    assert (
        done.output.replace("\r\n", "\n")
        .rstrip()
        .endswith(
            "First, sign in at the dashboard and set your password.\n"
            "Then run `uv run relay login` in this folder so this computer can submit work. "
            "It opens your browser.\n"
            "Then run /handoff in a project."
        )
    )
    assert plan_code(applied.stack, applied.moto, applied.sandbox, applied.data) == (
        applied.plan_code
    )


def test_a_second_run_with_nothing_to_do_says_so_asks_nothing_and_asks_the_api_s_health(
    finished: Applied,
) -> None:
    applied = finished
    health = Health()
    try:
        env = {**applied.sandbox.env, "RELAY_TEST_HEALTH": health.url}
        box = dataclasses.replace(applied.sandbox, env=env)
        done = run_without_terminal(box, finish_args(applied.outputs), command="finish")
        assert health.asked >= 1
    finally:
        health.stop()
    assert done.code == 0, done.output[-2000:]
    assert "Nothing to change: relay is already finished at" in done.output
    assert "Type yes" not in done.output
    assert done.output.rstrip().endswith(
        "Run `uv run relay login` in this folder so this computer can submit work. "
        "It opens your browser."
    )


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


def test_outputs_on_standard_input_work_when_nothing_has_to_be_asked(applied: Applied) -> None:
    undo(applied)
    assert run_with_yes(applied.sandbox, finish_args(applied.outputs), command="finish").code == 0
    done = run_with_input(applied, [*FINISH, "--outputs", "-"], applied.outputs.read_text())
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Nothing to change" in done.stdout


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
    released = unpack(find().root, tmp_path / "dirty", head)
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


def test_a_run_that_made_nothing_is_not_asked_for_and_checks_the_api_first(
    finished: Applied,
) -> None:
    applied = finished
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
        assert "GitHub App: stopped before it finished. Run `uv run relay cloud finish` again." in (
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
        # A key the stopped GitHub made would make every later `finish` ask to replace it.
        applied.moto.client("ssm").delete_parameters(
            Names=[github_params.ID_PARAMETER, github_params.KEY_PARAMETER]
        )


UPDATE = ["--profile", "stand-in", "--region", REGION]


def test_update_for_a_stack_s_install_says_how_to_get_the_outputs_and_stops(
    applied: Applied,
) -> None:
    done = run_without_terminal(applied.sandbox, UPDATE, command="update")
    text = " ".join(done.output.split())
    assert done.code == 1, done.output[-2000:]
    assert "looked after by your own stack" in text
    assert "output -json relay | uv run relay cloud update --outputs -" in text, text


def test_update_for_a_stack_s_install_is_content_when_the_digest_and_the_code_match(
    finished: Applied,
) -> None:
    applied = finished
    before = plan_code(applied.stack, applied.moto, applied.sandbox, applied.data)
    done = run_without_terminal(
        applied.sandbox, [*UPDATE, "--outputs", str(applied.outputs)], command="update"
    )
    assert done.code == 0, done.output[-3000:]
    assert "Nothing to change: every part is already at" in done.output
    assert "Type yes" not in done.output
    assert plan_code(applied.stack, applied.moto, applied.sandbox, applied.data) == before


def test_update_for_a_stack_s_install_refuses_infrastructure_that_is_not_the_checkout_s(
    applied: Applied, tmp_path: Path
) -> None:
    other = {**applied.values, "module_digest": "0" * 64}
    outputs = tmp_path / "outputs.json"
    outputs.write_text(json.dumps(other))
    args = [*UPDATE, "--outputs", str(outputs)]
    done = run_without_terminal(applied.sandbox, args, command="update")
    text = " ".join(done.output.split())
    assert done.code == 1, done.output[-2000:]
    assert re.search(r"Set the block's source to end in \?ref=[0-9a-f]{40}", text), text
    assert "I changed nothing." in text
