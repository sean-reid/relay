"""The App's flags are checked before `up` does anything, the screen's App paragraph, and how the
step ends."""

import dataclasses
import types
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from relay_cloud import github_step, steps, tools, worker_step
from relay_cloud.aws import Connection
from relay_cloud.errors import Terminated
from relay_cloud.github_app import Outcome
from relay_cloud.github_step import AppOptions, Step, check, closing, run_step, screen_lines
from relay_cloud.main import run_command
from relay_cloud.standin import StandIn
from relay_cloud.steps import Options

KEY_FILE_MODE = 0o644

BAD = [
    (AppOptions(github_app="maybe"), "--github-app 'maybe' is not valid"),
    (AppOptions(github_app="existing", github_app_id="12ab"), "--github-app-id '12ab'"),
    (AppOptions(github_app="new", github_organization="bad name"), "--github-organization"),
    (AppOptions(github_app="new", github_app_name="x" * 40), "--github-app-name"),
    (
        AppOptions(github_app="new", github_organization="acme", github_personal=True),
        "not both",
    ),
    (AppOptions(github_organization="acme"), "--github-organization goes with --github-app new"),
    (AppOptions(github_personal=True), "--github-personal goes with --github-app new"),
    (AppOptions(github_app="skip", github_app_name="x"), "--github-app-name goes with"),
    (AppOptions(github_app_id="5"), "--github-app-id goes with --github-app existing"),
    (
        AppOptions(github_app="new", github_app_key_file=Path("/x")),
        "--github-app-key-file goes with --github-app existing",
    ),
    (AppOptions(github_app="skip", github_allow="all"), "does nothing with --github-app skip"),
    (AppOptions(github_app="skip", replace_github_app=True), "does nothing with --github-app skip"),
    (AppOptions(github_app="new", github_allow="a b/c"), "--github-allow"),
    (AppOptions(github_app="new", github_allow=""), "--github-allow"),
    (
        AppOptions(github_app="existing", github_app_id="5"),
        "needs --github-app-id and --github-app-key-file",
    ),
]


@pytest.mark.parametrize(("options", "message"), BAD)
def test_a_wrong_or_contradictory_flag_is_refused_before_anything_is_touched(
    options: AppOptions,
    message: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def touched(*_: Any, **__: Any) -> None:
        raise AssertionError("up went on after a wrong flag")

    monkeypatch.setattr(tools, "require", touched)
    monkeypatch.setattr(steps, "refuse_endpoint_variables", touched)
    monkeypatch.setattr(Connection, "client", touched)
    dead = StandIn("http://127.0.0.1:9")
    assert run_command(Options(app=options), dead) == 1
    assert message in capsys.readouterr().err


def test_a_key_file_that_cannot_be_used_is_refused_at_the_start(tmp_path: Path) -> None:
    path = tmp_path / "app.pem"
    path.write_text("not a key")
    path.chmod(0o600)
    with pytest.raises(Exception, match="can't use that key file"):
        check(
            AppOptions(github_app="existing", github_app_id="5", github_app_key_file=path),
            interactive=False,
        )
    path.chmod(KEY_FILE_MODE)
    with pytest.raises(Exception, match="chmod 600"):
        check(
            AppOptions(github_app="existing", github_app_id="5", github_app_key_file=path),
            interactive=True,
        )


def test_a_good_key_file_is_read_once_and_kept_in_the_options(tmp_path: Path) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    path = tmp_path / "app.pem"
    path.write_bytes(pem)
    path.chmod(0o600)
    options = AppOptions(github_app="existing", github_app_id="5", github_app_key_file=path)
    checked = check(options, interactive=False)
    assert checked.key_pem == pem
    assert "key_pem" not in repr(checked)
    path.unlink()
    assert github_step.request_from(checked).key_pem == pem


def test_the_flags_that_belong_together_pass() -> None:
    check(
        AppOptions(github_app="new", github_organization="acme", github_app_name="x"),
        interactive=False,
    )
    check(AppOptions(github_app="skip"), interactive=False)
    check(AppOptions(github_app="2", github_allow="a/b,c/d"), interactive=True)
    check(AppOptions(github_allow="all", replace_github_app=True), interactive=False)


class Ssm:
    def __init__(self, names: list[str] | None = None, denied: bool = False) -> None:
        self.names = names or []
        self.denied = denied
        self.asked = 0

    def describe_parameters(self, **_: Any) -> dict[str, Any]:
        self.asked += 1
        if self.denied:
            raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "DescribeParameters")
        return {"Parameters": [{"Name": name} for name in self.names]}


def test_skip_reads_nothing_and_says_so() -> None:
    ssm = Ssm()
    lines = screen_lines(ssm, AppOptions(github_app="skip"))
    assert ssm.asked == 0
    assert lines == [
        "  GitHub App: skipped, as you asked. Run `uv run relay-cloud up` again to set it up."
    ]


def test_a_denied_read_is_said_on_the_screen_and_does_not_stop_up() -> None:
    lines = screen_lines(Ssm(denied=True), AppOptions())
    assert len(lines) == 1
    assert "I couldn't look for its parameters, so I look after the install" in lines[0]


def test_replace_has_its_own_text() -> None:
    lines = screen_lines(Ssm(["/relay/secrets/github-app-id"]), AppOptions(replace_github_app=True))
    assert lines[0].startswith("  GitHub App: replace the stored one. After the install I check")
    assert "leave them alone" not in lines[0]


def test_an_explicit_new_does_not_offer_to_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("relay_cloud.prompts.interactive", lambda: True)
    asked = screen_lines(Ssm(), AppOptions())[0]
    chosen = screen_lines(Ssm(), AppOptions(github_app="new"))[0]
    assert asked.endswith("You can skip it.")
    assert "skip" not in chosen


@pytest.mark.parametrize(
    ("status", "failed"),
    [
        ("key_lost", True),
        ("key_rejected", True),
        ("skipped", False),
        ("not_installed", False),
        ("not_listed", False),
        ("unchecked", False),
        ("clock_skewed", False),
        ("ready", False),
        ("permissions_missing", False),
    ],
)
def test_only_a_lost_or_refused_key_ends_up_with_exit_1(status: str, failed: bool) -> None:
    step = Step(Outcome(status))  # type: ignore[arg-type]
    assert step.failed is failed
    assert closing(step)


def test_the_skipped_line_says_what_is_true() -> None:
    (line,) = closing(Step(Outcome("skipped")))
    assert line == (
        "GitHub App: not set up, so relay can't open pull requests by itself. "
        "Run `uv run relay-cloud up` again to set it up."
    )


def fake_run() -> Any:
    return types.SimpleNamespace(
        stand_in=None,
        environ={},
        connection=types.SimpleNamespace(client=lambda *a, **k: object()),
    )


def test_an_unexpected_error_becomes_the_steps_error_without_its_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_: Any, **__: Any) -> None:
        raise RuntimeError("secret-material-123")

    monkeypatch.setattr(github_step, "set_up", boom)
    step = run_step(fake_run(), AppOptions())
    assert step.failed
    assert step.error is not None
    assert "RuntimeError" in step.error
    assert "secret-material-123" not in step.error + capsys.readouterr().err


@pytest.mark.parametrize("stop", [KeyboardInterrupt(), Terminated(15), Terminated(1)])
def test_a_signal_in_the_step_is_returned_not_raised(
    monkeypatch: pytest.MonkeyPatch, stop: BaseException
) -> None:
    def interrupted(*_: Any, **__: Any) -> None:
        raise stop

    monkeypatch.setattr(github_step, "set_up", interrupted)
    step = run_step(fake_run(), AppOptions())
    assert step.stop is stop
    assert closing(step) == [
        "GitHub App: stopped before it finished. Run `uv run relay-cloud up` again."
    ]


def test_the_options_dataclass_is_frozen_and_hides_the_key() -> None:
    options = AppOptions(key_pem=b"-----BEGIN-----")
    with pytest.raises(dataclasses.FrozenInstanceError):
        options.github_app = "new"  # type: ignore[misc]
    assert "BEGIN" not in repr(options)


def test_the_stop_prints_the_closing_lines_then_raises_the_first_signal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    states: list[str] = []
    monkeypatch.setattr(worker_step, "say_state", lambda run, outputs: states.append("state"))
    first = Terminated(1)
    outputs = {"dashboard_url": {"value": "https://dash.example/"}}
    run = types.SimpleNamespace(email="owner@example.com")
    with pytest.raises(Terminated) as raised:
        steps._stopped(run, outputs, Step(stop=first))  # type: ignore[arg-type]
    assert raised.value is first
    said = capsys.readouterr().out
    assert "Dashboard: https://dash.example/" in said
    assert "Sign in as owner@example.com." in said
    assert "GitHub App: stopped before it finished." in said
    assert "I skipped the wait for the worker's first beat, because you stopped me." in said
    assert states == ["state"]


def test_a_second_ctrl_c_during_the_closing_lines_ends_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states: list[str] = []

    def again(*_: Any, **__: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(steps, "_finish", again)
    monkeypatch.setattr(worker_step, "say_state", lambda run, outputs: states.append("state"))
    with pytest.raises(KeyboardInterrupt) as raised:
        steps._stopped(types.SimpleNamespace(), {}, Step(stop=Terminated(15)))  # type: ignore[arg-type]
    assert not isinstance(raised.value, Terminated)
    assert states == []
