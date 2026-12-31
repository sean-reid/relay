"""`limit` against an install that the real `up` made in the stand-in, with the real command. What
it writes is read back the way the lifecycle function, the worker's boot script and the API
read it."""

import io
import json
import subprocess
import sys
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from an_install import READ_ARGS, STATE_BUCKET, Installed
from api_stand_in import Api
from domain_world import clean
from finish_world import Applied
from module_run import record_of
from stack_down import fresh
from stand_in_state import Standard
from update_support import API, LIFECYCLE, current_of, update
from update_support import Installed as Updated

from relay_api.config import month_limit
from relay_lifecycle.aws import Aws
from relay_lifecycle.decide import parse_limit
from relay_lifecycle.handler import LIMIT_PARAMETER
from stand_in_world import Moto, Result, Terminal, run_with_yes, run_without_terminal

pytestmark = pytest.mark.tofu

ROOT = Path(__file__).resolve().parents[3]
FLAG = "--month-usd"


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    found = Api()
    yield found
    found.stop()


@pytest.fixture
def installed(restored: Standard, api: Api) -> Installed:
    current_of(restored)
    api.reset()
    sandbox = restored.sandbox
    env = {**sandbox.env, "RELAY_TEST_API": api.url, "RELAY_TEST_HEALTH": f"{api.url}/health"}
    found = Installed(
        restored.moto, type(sandbox)(sandbox.home, sandbox.endpoint, env), restored.first
    )
    found.sign_in()
    found.moto.forget_calls()
    return found


def limit(i: Installed, *flags: str, answer: str = "yes") -> Result:
    done = run_with_yes(i.sandbox, [*READ_ARGS, *flags], answer=answer, command="limit")
    assert "Traceback" not in done.output, done.output[-4000:]
    return done


def parameter(i: Installed) -> str:
    found = i.moto.client("ssm").get_parameter(Name="/relay/config/month_limit_usd")
    return str(found["Parameter"]["Value"])


def environment(i: Installed, function: str) -> dict[str, str]:
    config = i.moto.client("lambda").get_function_configuration(
        FunctionName=function, Qualifier="live"
    )
    return dict(config["Environment"]["Variables"])


def stored(i: Installed) -> str:
    body = i.moto.client("s3").get_object(Bucket=STATE_BUCKET, Key="settings/platform.json")
    return str(json.loads(body["Body"].read())["month_limit_usd"])


def held_at(i: Installed) -> tuple[str, str, str]:
    return parameter(i), environment(i, API)["RELAY_MONTH_LIMIT_USD"], stored(i)


def as_the_lifecycle_reads_it(i: Installed) -> object:
    name = environment(i, LIFECYCLE)[LIMIT_PARAMETER]
    aws = Aws(i.moto.client("ec2"), i.moto.client("ssm"), i.moto.client("sns"))
    return parse_limit(aws.parameter(name))


def as_the_worker_boots_with_it(i: Installed, tmp_path: Path) -> str:
    """The worker's own boot script reads the parameter, with its call to SSM answered from the
    stand-in, and says what it would put in the loop's environment."""
    reader = tmp_path / "reader.py"
    reader.write_text(
        "import sys, boto3\n"
        "session = boto3.session.Session(aws_access_key_id='testing', "
        "aws_secret_access_key='testing', region_name='us-west-2')\n"
        "ssm = session.client('ssm', endpoint_url=sys.argv[1])\n"
        "print(ssm.get_parameter(Name=sys.argv[2])['Parameter']['Value'])\n"
    )
    script = (
        f'RELAY_LIB="{ROOT}/infra/worker"\n'
        'RELAY_RUN_DIR="$1"\n'
        'RELAY_DATA="$1"\n'
        '. "$RELAY_LIB/relay-fetch-secrets"\n'
        f'ssm_get() {{ "{sys.executable}" "{reader}" "{i.moto.endpoint}" "$1"; }}\n'
        "value=\n"
        'read_parameter "$CONFIG/$MONTH_LIMIT_USD" required\n'
        'add_env RELAY_MONTH_LIMIT_USD "$value"\n'
        'printf %s "$env_body"\n'
    )
    done = subprocess.run(
        ["bash", "-c", script, "bash", str(tmp_path)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
        env={"PATH": i.sandbox.env["PATH"], "HOME": str(tmp_path)},
    )
    return done.stdout.strip()


def as_update_sees_it(i: Installed) -> Updated:
    return Updated(i.moto, i.sandbox, None, ROOT, "", "", {}, {})


def test_without_a_figure_it_shows_each_place_and_the_spend_and_writes_nothing(
    installed: Installed,
) -> None:
    done = run_without_terminal(installed.sandbox, READ_ARGS, command="limit")
    assert done.code == 0, done.output
    out = done.output
    assert "The worker (/relay/config/month_limit_usd): $5" in out
    assert "The API and dashboard (relay-api): $5" in out
    assert "The stored answers (settings/platform.json): $5" in out
    assert "Spent in 2026-12: $1.20, and $0.40 is held for work in progress." in out
    assert "These differ" not in out
    assert installed.moto.writes() == []


def test_a_new_figure_reaches_every_place_and_every_reader_and_update_keeps_it(
    installed: Installed, tmp_path: Path
) -> None:
    before = environment(installed, API)
    done = limit(installed, FLAG, "60")
    out = clean(done.output)
    assert done.code == 0, out[-4000:]
    assert environment(installed, API) == before | {"RELAY_MONTH_LIMIT_USD": "60"}
    screen, after = out.split("Type yes")
    assert "New limit: $60 a month" in screen
    assert "keeps the old limit until it boots again" in screen
    assert "The API and dashboard (relay-api): $60" in after.split("Read back")[1]
    assert held_at(installed) == ("60", "60", "60")
    assert as_the_lifecycle_reads_it(installed) == 60
    assert as_the_worker_boots_with_it(installed, tmp_path) == 'RELAY_MONTH_LIMIT_USD="60"'
    assert month_limit(environment(installed, API)) == "60.00"

    again = limit(installed, FLAG, "60")
    assert "Nothing to change" in again.output

    updated = update(as_update_sees_it(installed))
    assert updated.code == 0, clean(updated.output)[-4000:]
    assert held_at(installed) == ("60", "60", "60")


def test_no_yes_means_no_write(installed: Installed) -> None:
    done = limit(installed, FLAG, "60", answer="no")
    assert done.code == 1
    assert "You didn't type yes, so I changed nothing." in done.output
    assert installed.moto.writes() == []

    piped = run_without_terminal(installed.sandbox, [*READ_ARGS, FLAG, "60"], command="limit")
    assert piped.code == 1
    assert "no terminal to type yes in" in piped.output
    assert installed.moto.writes() == []
    assert held_at(installed) == ("5", "5", "5")


def test_a_figure_below_the_spend_needs_the_flag(installed: Installed) -> None:
    refused = limit(installed, FLAG, "1")
    assert refused.code == 1
    assert "$1 is below the $1.20 already spent in 2026-12" in refused.output
    assert "--allow-below-spent" in refused.output
    assert "Type yes" not in refused.output
    assert installed.moto.writes() == []

    done = limit(installed, FLAG, "1", "--allow-below-spent")
    assert done.code == 0, clean(done.output)[-4000:]
    assert "holds every run until next month" in done.output
    assert held_at(installed) == ("1", "1", "1")


def test_signed_out_it_raises_the_limit_and_will_not_lower_it_blind(installed: Installed) -> None:
    installed.sign_out()
    lowered = limit(installed, FLAG, "2")
    assert lowered.code == 1
    assert "I couldn't read this month's spend" in lowered.output
    assert "uv run relay login" in lowered.output
    assert installed.moto.writes() == []

    raised = limit(installed, FLAG, "60")
    assert raised.code == 0, clean(raised.output)[-4000:]
    assert held_at(installed) == ("60", "60", "60")


@pytest.mark.parametrize("figure", ["-1", "1,000", "sixty", "", "0", "0.00"])
def test_a_bad_figure_is_refused(installed: Installed, figure: str) -> None:
    done = run_without_terminal(
        installed.sandbox, [*READ_ARGS, f"{FLAG}={figure}"], command="limit"
    )
    assert done.code == 1
    assert "is not valid" in done.output or "is not above zero" in done.output
    assert installed.moto.writes() == []


def store_as_an_older_up_could(i: Installed, figure: str) -> None:
    s3 = i.moto.client("s3")
    at = {"Bucket": STATE_BUCKET, "Key": "settings/platform.json"}
    found = json.loads(s3.get_object(**at)["Body"].read())
    s3.put_object(**at, Body=json.dumps({**found, "month_limit_usd": figure}).encode())
    i.moto.client("ssm").put_parameter(
        Name="/relay/config/month_limit_usd", Value=figure, Type="String", Overwrite=True
    )


@pytest.mark.parametrize("command", ["up", "update"])
def test_a_stored_zero_stops_the_run_and_limit_sets_it_right(
    installed: Installed, command: str
) -> None:
    store_as_an_older_up_could(installed, "0")
    installed.moto.forget_calls()
    refused = run_without_terminal(installed.sandbox, READ_ARGS, command=command)
    said = " ".join(clean(refused.output).split())
    assert refused.code == 1, said[-4000:]
    assert "The month limit stored in the state bucket is '0'" in said
    assert "uv run relay cloud limit --month-usd USD" in said
    assert installed.moto.writes() == []

    if command == "up":
        flagged = run_without_terminal(
            installed.sandbox, [*READ_ARGS, "--month-limit-usd", "7"], command=command
        )
        said = " ".join(clean(flagged.output).split())
        assert flagged.code == 1, said[-4000:]
        assert "The worker's limit in /relay/config/month_limit_usd is '0'" in said
        assert installed.moto.writes() == []

    done = limit(installed, FLAG, "60")
    assert done.code == 0, clean(done.output)[-4000:]
    assert held_at(installed) == ("60", "60", "60")


def test_down_still_runs_on_an_install_with_a_stored_zero(installed: Installed) -> None:
    store_as_an_older_up_could(installed, "0")
    done = run_without_terminal(installed.sandbox, READ_ARGS, command="down")
    said = " ".join(clean(done.output).split())
    assert "month limit" not in said.lower(), said[-4000:]
    assert "There is no terminal to answer in. Pass --confirm-account" in said, said[-4000:]


def test_a_worker_parameter_the_profile_cannot_write_leaves_everything_alone(
    installed: Installed,
) -> None:
    installed.moto.deny("ssm:PutParameter")
    done = limit(installed, FLAG, "60")
    installed.moto.allow("ssm:PutParameter")
    out = clean(done.output)
    assert done.code == 1, out[-4000:]
    assert "I couldn't write /relay/config/month_limit_usd" in out
    assert "The API and dashboard (relay-api) is still $5" in out
    assert held_at(installed) == ("5", "5", "5")


def test_a_partial_failure_names_what_has_the_old_figure_and_a_rerun_finishes(
    installed: Installed,
) -> None:
    installed.moto.deny("lambda:UpdateFunctionConfiguration")
    done = limit(installed, FLAG, "60")
    installed.moto.allow("lambda:UpdateFunctionConfiguration")
    out = clean(done.output)
    assert done.code == 1, out[-4000:]
    assert "lambda:UpdateFunctionConfiguration" in out
    assert "The API and dashboard (relay-api) is still $5." in out
    assert "The worker (/relay/config/month_limit_usd) is still" not in out
    again_line = "uv run relay cloud limit --month-usd 60 --profile stand-in --region us-west-2"
    assert f"Run `{again_line}` again." in out
    assert held_at(installed) == ("60", "5", "60")

    again = limit(installed, FLAG, "60")
    out = clean(again.output)
    assert "These differ" in out
    assert again.code == 0, out[-4000:]
    assert held_at(installed) == ("60", "60", "60")


def test_a_publish_that_fails_is_said_and_a_rerun_publishes(
    installed: Installed,
) -> None:
    installed.moto.deny("lambda:PublishVersion")
    done = limit(installed, FLAG, "60")
    installed.moto.allow("lambda:PublishVersion")
    assert done.code == 1, clean(done.output)[-4000:]
    assert "The API and dashboard (relay-api) is still $5." in clean(done.output)

    again = limit(installed, FLAG, "60")
    assert again.code == 0, clean(again.output)[-4000:]
    assert held_at(installed) == ("60", "60", "60")


def answered_after(i: Installed, change: Callable[[], None]) -> Result:
    """Runs a raise to 60 and makes `change` while the command waits for the yes."""
    terminal = Terminal(i.sandbox, [*READ_ARGS, FLAG, "60"], command="limit")
    terminal.wait_for("Type yes to go ahead")
    change()
    terminal.send("yes")
    return terminal.finish()


def settings_document(i: Installed) -> dict[str, object]:
    body = i.moto.client("s3").get_object(Bucket=STATE_BUCKET, Key="settings/platform.json")
    return dict(json.loads(body["Body"].read()))


def put(i: Installed, key: str, document: dict[str, object]) -> None:
    i.moto.client("s3").put_object(Bucket=STATE_BUCKET, Key=key, Body=json.dumps(document))


def test_a_bad_figure_is_refused_before_aws_is_asked_anything(installed: Installed) -> None:
    args = ["--profile", "no-such-profile", "--region", "us-west-2", f"{FLAG}=0"]
    done = run_without_terminal(installed.sandbox, args, command="limit")
    assert done.code == 1
    assert "is not above zero" in done.output, done.output[-4000:]


def test_variables_lambda_cannot_give_stop_it_before_any_write(installed: Installed) -> None:
    control = installed.moto.control / "environment-error"
    control.touch()
    try:
        done = limit(installed, FLAG, "60")
    finally:
        control.unlink()
    said = " ".join(clean(done.output).split())
    assert done.code == 1, said[-4000:]
    assert "KMSAccessDeniedException" in said
    assert "Open the function in the Lambda console" in said
    assert "I changed nothing." in said
    assert "Type yes" not in said
    assert installed.moto.writes() == []
    assert held_at(installed) == ("5", "5", "5")


def test_an_answer_stored_while_it_waited_is_kept(installed: Installed) -> None:
    def change() -> None:
        put(
            installed,
            "settings/platform.json",
            settings_document(installed) | {"worker_release": "a" * 40},
        )

    done = answered_after(installed, change)
    assert done.code == 0, clean(done.output)[-4000:]
    found = settings_document(installed)
    assert (found["worker_release"], found["month_limit_usd"]) == ("a" * 40, "60")


def test_a_removal_that_began_while_it_waited_stops_it(installed: Installed) -> None:
    done = answered_after(installed, lambda: put(installed, "settings/removing.json", {}))
    assert done.code == 1, clean(done.output)[-4000:]
    assert "A removal of this install began while you answered." in clean(done.output)
    assert held_at(installed) == ("5", "5", "5")


def test_a_code_deploy_while_it_waited_is_not_published_and_says_what_stands(
    installed: Installed,
) -> None:
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("relay_api/handler.py", "def handle(event, context): ...")
    lam = installed.moto.client("lambda")
    done = answered_after(
        installed,
        lambda: lam.update_function_code(FunctionName=API, ZipFile=package.getvalue()),
    )
    out = clean(done.output).split("Type yes")[1]
    assert done.code == 1, out[-4000:]
    assert "The new setting is on the function and is not published." in out
    assert "I changed nothing" not in out
    assert "The API and dashboard (relay-api) is still $5." in out
    assert held_at(installed) == ("60", "5", "60")


def test_stored_answers_it_cannot_write_are_named(installed: Installed) -> None:
    installed.moto.deny_settings_write()
    done = limit(installed, FLAG, "60")
    installed.moto.allow_settings_write()
    out = clean(done.output)
    assert done.code == 1, out[-4000:]
    assert "The stored answers (settings/platform.json) is still $5" in out
    assert "The API and dashboard (relay-api) is still $5" in out
    assert held_at(installed) == ("60", "5", "5")


def test_parameters_of_another_install_are_left_alone(installed: Installed) -> None:
    ssm = installed.moto.client("ssm")
    ssm.put_parameter(
        Name="/relay/config/table_name", Value="other-main", Type="String", Overwrite=True
    )
    installed.moto.forget_calls()
    done = run_without_terminal(installed.sandbox, [*READ_ARGS, FLAG, "60"], command="limit")
    assert done.code == 1
    assert "/relay/config/table_name says other-main" in done.output
    assert installed.moto.writes() == []


@pytest.fixture(scope="module")
def stack(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Applied:
    return fresh(stand_in_server, tmp_path_factory, finished=True)


def test_in_your_own_stack_it_sets_the_worker_and_the_record_and_names_the_block(
    stack: Applied, api: Api
) -> None:
    moto = stack.moto
    env = {**stack.sandbox.env, "RELAY_TEST_API": api.url}
    sandbox = type(stack.sandbox)(stack.sandbox.home, stack.sandbox.endpoint, env)
    ssm = moto.client("ssm")
    served = moto.client("lambda").get_function_configuration(FunctionName=API, Qualifier="live")

    unreadable = moto.control / "environment-error"
    unreadable.touch()
    try:
        done = run_with_yes(sandbox, [*READ_ARGS, FLAG, "60"], command="limit")
    finally:
        unreadable.unlink()
    out = clean(done.output)
    assert done.code == 0, out[-4000:]
    assert 'Set month_limit_usd = "60" in your block and apply it.' in out.split("Type yes")[0]
    assert ssm.get_parameter(Name="/relay/config/month_limit_usd")["Parameter"]["Value"] == "60"
    assert record_of(moto)["month_limit_usd"] == "60"
    now = moto.client("lambda").get_function_configuration(FunctionName=API, Qualifier="live")
    assert now["Environment"] == served["Environment"]

    again = run_without_terminal(sandbox, [*READ_ARGS, FLAG, "60"], command="limit")
    assert again.code == 0, again.output
    assert "Nothing to change: the limit is $60." in again.output
    assert 'until your block says month_limit_usd = "60" and you apply it' in again.output
