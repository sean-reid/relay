"""The token function's hourly limit: the flag's rule, what is stored, and what reaches tofu."""

import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from relay_cloud import hourly_limit, main, settings
from relay_cloud.errors import CloudError
from relay_cloud.prices import Worker
from relay_cloud.run import platform_values

INFRA = Path(__file__).parents[3] / "infra"
WORKER = Worker("a" * 40, "us-west-2a", "t4g.large", 64)
BASE: dict[str, Any] = {
    "region": "us-west-2",
    "prefix": "relay",
    "email": "o@example.com",
    "principal_arn": "arn",
    "month_limit": "5",
    "worker": WORKER,
    "artifact": {},
    "broker": None,
}
SAVED: dict[str, Any] = {
    "account": "1",
    "region": "r",
    "name_prefix": "p",
    "owner_email": "e",
    "month_limit_usd": "5",
}


@pytest.mark.parametrize("text", ["1", "10", "60", " 25 ", "007"])
def test_a_whole_number_from_one_to_sixty_is_taken(text: str) -> None:
    assert hourly_limit.parse(text) == int(text)


@pytest.mark.parametrize("text", ["0", "61", "-1", "5.5", "", " ", "ten", "1e1", "+12", "٣"])
def test_anything_else_is_refused_naming_the_range(text: str) -> None:
    with pytest.raises(CloudError, match=r"whole number from 1 to 60.*I changed nothing\."):
        hourly_limit.parse(text)


def test_no_flag_keeps_the_stored_figure_and_ten_goes_back() -> None:
    assert hourly_limit.settle(None, 25) == 25
    assert hourly_limit.settle("10", 25) == 10
    assert hourly_limit.settle("40", 25) == 40


def test_an_install_with_no_worker_has_no_token_function_to_limit() -> None:
    hourly_limit.require_token_function(WORKER, "20")
    hourly_limit.require_token_function(None, None)
    with pytest.raises(CloudError, match="no token function to limit"):
        hourly_limit.require_token_function(None, "20")


def test_the_limit_reaches_the_platform_variable_only_when_it_is_not_ten() -> None:
    assert "broker_hourly_limit" not in platform_values(**BASE)
    assert "broker_hourly_limit" not in platform_values(**BASE, hourly_limit=10)
    assert platform_values(**BASE, hourly_limit=25)["broker_hourly_limit"] == 25


def test_the_key_is_a_variable_of_the_platform_and_of_the_module() -> None:
    for folder in ("platform", "relay"):
        text = (INFRA / folder / "variables.tf").read_text()
        assert re.search(r'variable "broker_hourly_limit"', text), folder
    for path in (INFRA / "platform").glob("*.tf"):
        text = path.read_text()
        if 'module "relay"' in text:
            assert "broker_hourly_limit        = var.broker_hourly_limit" in text


def test_the_default_is_the_functions_default() -> None:
    text = (INFRA / "relay" / "variables.tf").read_text()
    block = text[text.index('variable "broker_hourly_limit"') :].split("\n}\n")[0]
    assert re.search(rf"default\s*=\s*{hourly_limit.DEFAULT}\n", block)
    assert f"from {hourly_limit.MIN} to {hourly_limit.MAX}" in block


def written(settings_in: settings.Settings) -> dict[str, Any]:
    s3 = MagicMock()
    settings.write(s3, "bucket", settings_in)
    return dict(json.loads(s3.put_object.call_args.kwargs["Body"]))


def test_a_settings_file_with_no_limit_reads_as_ten_and_ten_is_not_written() -> None:
    old = settings.Settings(**SAVED)
    assert old.broker_hourly_limit == 10
    assert "broker_hourly_limit" not in written(old)
    assert written(settings.Settings(**SAVED, broker_hourly_limit=25))["broker_hourly_limit"] == 25


def test_a_settings_file_with_a_limit_reads_back() -> None:
    s3 = MagicMock()
    body = json.dumps({**SAVED, "broker_hourly_limit": 25}).encode()
    s3.get_object.return_value = {"Body": MagicMock(read=lambda: body)}
    read = settings.read(s3, "bucket", "1")
    assert read is not None
    assert read.broker_hourly_limit == 25


@pytest.mark.parametrize("command", ["up", "update"])
def test_the_real_command_parses_the_flag(command: str, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    def take(options: Any) -> int:
        seen.append(options)
        return 0

    monkeypatch.setattr(main, "run_command", take)
    monkeypatch.setattr(main, "run_update", take)
    done = CliRunner().invoke(main.app, [command, "--github-hourly-limit", "25"])
    assert done.exit_code == 0, done.output
    (options,) = seen
    assert options.github_hourly_limit == "25"
