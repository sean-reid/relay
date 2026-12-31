"""The parts of `limit` that need no install: which figures it takes, what it says of a Lambda
function it can't change, and how other screens name it."""

import argparse
import contextlib
from typing import Any

import pytest
from botocore.exceptions import ClientError

from aws_sandbox import REGION
from relay_cloud import worker_screen
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.limit import refuse_figure
from relay_cloud.limit_places import Places, Unreadable
from relay_cloud.plans import Plan
from relay_cloud.prompts import MONEY
from relay_worker.main import _options

FIGURES = [
    "0",
    "0.00",
    "000",
    "0.000000001",
    "1",
    "60",
    "12.50",
    "999999999",
    "1000000000",
    "-1",
    "1e3",
    "1,000",
    "nan",
    "",
]


def the_loop_takes(figure: str) -> bool:
    parser = argparse.ArgumentParser(exit_on_error=False)
    _options(parser)
    try:
        parser.parse_args([f"--month-limit-usd={figure}"])
    except argparse.ArgumentError:
        return False
    return True


def the_command_takes(figure: str) -> bool:
    with contextlib.suppress(CloudError):
        refuse_figure(figure)
        return True
    return False


@pytest.mark.parametrize("figure", FIGURES)
def test_the_command_takes_an_amount_only_when_the_loop_does(figure: str) -> None:
    assert the_command_takes(figure) == (bool(MONEY.match(figure)) and the_loop_takes(figure))


@pytest.mark.parametrize("figure", ["0", "0.00"])
def test_zero_says_how_to_stop_runs(figure: str) -> None:
    with pytest.raises(CloudError, match="uv run relay pause --all"):
        refuse_figure(figure)


class Lambda:
    def __init__(self, environment: dict[str, Any], refuses: str | None = None) -> None:
        self.environment = environment
        self.refuses = refuses
        self.written: list[dict[str, Any]] = []

    def get_function_configuration(self, **_: Any) -> dict[str, Any]:
        return {"Environment": self.environment, "RevisionId": "1"}

    def update_function_configuration(self, **asked: Any) -> None:
        if self.refuses:
            error: Any = {"Error": {"Code": self.refuses, "Message": ""}}
            raise ClientError(error, "UpdateFunctionConfiguration")
        self.written.append(asked)


def places(lam: Lambda) -> Places:
    class Only(Connection):
        def client(self, service: str, *, quick: bool = False, patient: bool = False) -> Any:
            assert service == "lambda"
            return lam

    return Places(Only(None, REGION), "relay-api", "bucket", None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "environment",
    [
        {"Error": {"ErrorCode": "KMSAccessDeniedException", "Message": "no"}},
        {},
    ],
)
def test_variables_lambda_did_not_give_are_never_written_over(
    environment: dict[str, Any],
) -> None:
    lam = Lambda(environment)
    with pytest.raises(CloudError, match="writing without them would drop them"):
        places(lam).write_api("60")
    assert lam.written == []
    assert isinstance(places(lam).api(), Unreadable)


def refusal(code: str) -> str:
    lam = Lambda({"Variables": {"OTHER": "kept"}}, refuses=code)
    with pytest.raises(CloudError) as raised:
        places(lam).write_api("60")
    return str(raised.value)


def test_a_missing_permission_is_named() -> None:
    assert "needs lambda:UpdateFunctionConfiguration" in refusal("AccessDeniedException")


@pytest.mark.parametrize("code", ["ResourceConflictException", "PreconditionFailedException"])
def test_a_deploy_in_progress_is_not_a_missing_permission(code: str) -> None:
    said = refusal(code)
    assert "a deploy or another change of it is in progress" in said
    assert "needs" not in said


def test_another_error_is_given_by_its_code_alone() -> None:
    said = refusal("ServiceException")
    assert said.endswith("(ServiceException).")


@pytest.mark.parametrize(
    ("prefix", "command"),
    [
        ("relay", "`uv run relay cloud limit --month-usd USD`"),
        ("mine", "`uv run relay cloud limit --month-usd USD --name-prefix mine`"),
    ],
)
def test_the_up_screen_names_the_install_it_means(prefix: str, command: str) -> None:
    lines = worker_screen.limits("owner@example.com", "5", Plan({}, {}), kept=True, prefix=prefix)
    assert command in lines[0]


@pytest.mark.parametrize(
    ("environment", "todo"),
    [
        ({"Error": {"ErrorCode": "KMSAccessDeniedException"}}, "Lambda console"),
        ({}, "uv run relay-cloud up"),
    ],
)
def test_unreadable_variables_say_what_to_do(environment: dict[str, Any], todo: str) -> None:
    with pytest.raises(CloudError, match=todo):
        places(Lambda(environment)).api_settings()


class Parameters:
    def __init__(self, code: str) -> None:
        self.code = code

    def put_parameter(self, **_: Any) -> None:
        error: Any = {"Error": {"Code": self.code, "Message": ""}}
        raise ClientError(error, "PutParameter")


def parameter_refusal(code: str) -> str:
    class Only(Connection):
        def client(self, service: str, *, quick: bool = False, patient: bool = False) -> Any:
            assert service == "ssm"
            return Parameters(code)

    with pytest.raises(CloudError) as raised:
        Places(Only(None, REGION), "relay-api", "bucket", None).write_worker("60")  # type: ignore[arg-type]
    return str(raised.value)


def test_a_parameter_the_profile_may_not_write_names_the_permission() -> None:
    assert "needs ssm:PutParameter" in parameter_refusal("AccessDeniedException")


def test_another_refusal_of_the_parameter_gives_no_permission_hint() -> None:
    said = parameter_refusal("ThrottlingException")
    assert said.endswith("(ThrottlingException).")


@pytest.mark.parametrize(
    ("code", "ending"),
    [
        ("AccessDeniedException", "needs lambda:GetFunctionConfiguration on it."),
        ("ServiceException", "(ServiceException)."),
    ],
)
def test_a_refused_read_names_the_permission_only_when_it_is_one(code: str, ending: str) -> None:
    class Refuses(Lambda):
        def get_function_configuration(self, **_: Any) -> dict[str, Any]:
            error: Any = {"Error": {"Code": code, "Message": ""}}
            raise ClientError(error, "GetFunctionConfiguration")

    with pytest.raises(CloudError) as raised:
        places(Refuses({})).api_settings()
    assert str(raised.value).endswith(ending)
