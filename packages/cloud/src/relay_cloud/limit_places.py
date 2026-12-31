"""The places the month's limit on model spend is kept, each read and written through the code
that owns it.

The worker's loop takes the parameter at each machine boot and the lifecycle function reads it on every
run. The API, and with it the dashboard and `status`, reports the variable its live alias serves.
`up` and `update` plan from the stored answers, so a figure missing from them would be put back.
"""

from dataclasses import dataclass, replace
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import module_record, republish, settings
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.module_record import Record
from relay_cloud.settings import Settings
from relay_domain.commandline import from_checkout

PARAMETER = "/relay/config/month_limit_usd"
VARIABLE = "RELAY_MONTH_LIMIT_USD"
WORKER, API, STORED = "worker", "api", "stored"


@dataclass(frozen=True)
class Unreadable:
    why: str


Value = str | None | Unreadable


DENIED = ("AccessDenied", "AccessDeniedException")
BUSY = ("ResourceConflictException", "PreconditionFailedException")


def _variables(config: dict[str, Any]) -> dict[str, str] | str:
    """A function's variables, or why Lambda did not give them. It leaves them out when it can't
    decrypt them, and writing back from that would drop every one."""
    environment = config.get("Environment", {})
    if error := environment.get("Error"):
        return str(error.get("ErrorCode") or "an environment error")
    found = environment.get("Variables")
    return "no variables in the answer" if found is None else dict(found)


def _why(error: Exception) -> str:
    if isinstance(error, ClientError):
        return str(error.response.get("Error", {}).get("Code") or "an AWS error")
    return type(error).__name__


def read_worker(connection: Connection) -> Value:
    try:
        found = connection.client("ssm").get_parameter(Name=PARAMETER)
        return str(found["Parameter"]["Value"])
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ParameterNotFound":
            return None
        return Unreadable(_why(error))
    except (BotoCoreError, KeyError) as error:
        return Unreadable(_why(error))


@dataclass(frozen=True)
class Places:
    connection: Connection
    function: str
    bucket: str
    answers: Settings | Record

    @property
    def stack(self) -> bool:
        return isinstance(self.answers, Record)

    def label(self, place: str) -> str:
        if place == WORKER:
            return f"The worker ({PARAMETER})"
        if place == API:
            return f"The API and dashboard ({self.function})"
        key = module_record.KEY if self.stack else settings.KEY
        return f"The stored answers ({key})"

    def worker(self) -> Value:
        return read_worker(self.connection)

    def api(self) -> Value:
        """What the live alias serves, which is not the function's latest setting until that is
        published."""
        try:
            found = self.connection.client("lambda").get_function_configuration(
                FunctionName=self.function, Qualifier=republish.ALIAS
            )
        except (ClientError, BotoCoreError) as error:
            return Unreadable(_why(error))
        variables = _variables(found)
        if isinstance(variables, str):
            return Unreadable(variables)
        value = variables.get(VARIABLE)
        return None if value is None else str(value)

    def stored(self) -> Value:
        s3 = self.connection.client("s3")
        account = self.answers.account
        try:
            if isinstance(self.answers, Record):
                target = (account, self.answers.region, self.answers.name_prefix)
                record = module_record.read(s3, self.bucket, target)
                return None if record is None else record.month_limit_usd
            found = settings.read(s3, self.bucket, account)
            return None if found is None else found.month_limit_usd
        except CloudError as error:
            return Unreadable(str(error))

    def write_worker(self, figure: str) -> None:
        try:
            self.connection.client("ssm").put_parameter(
                Name=PARAMETER, Value=figure, Type="String", Overwrite=True
            )
        except (ClientError, BotoCoreError) as error:
            hint = " The profile needs ssm:PutParameter on it." if _why(error) in DENIED else ""
            raise CloudError(f"I couldn't write {PARAMETER} ({_why(error)}).{hint}") from None

    def write_stored(self, figure: str) -> None:
        """Changes the one figure in the answers as they are now, not as they were read before
        the owner answered."""
        s3 = self.connection.client("s3")
        if isinstance(self.answers, Record):
            target = (self.answers.account, self.answers.region, self.answers.name_prefix)
            record = module_record.read(s3, self.bucket, target)
            if record is None:
                raise CloudError(f"{module_record.KEY} is gone from {self.bucket}.")
            module_record.overwrite(s3, replace(record, month_limit_usd=figure))
            return
        found = settings.read(s3, self.bucket, self.answers.account)
        if found is None:
            raise CloudError(f"{settings.KEY} is gone from {self.bucket}.")
        settings.write(s3, self.bucket, replace(found, month_limit_usd=figure))

    def api_settings(self) -> tuple[dict[str, str], str | None]:
        """The function's latest variables, which a write has to carry over, and its revision."""
        cannot = f"I couldn't read the settings of {self.function}"
        try:
            found = self.connection.client("lambda").get_function_configuration(
                FunctionName=self.function
            )
        except (ClientError, BotoCoreError) as error:
            code = _why(error)
            hint = (
                " The profile needs lambda:GetFunctionConfiguration on it."
                if code in DENIED
                else ""
            )
            raise CloudError(f"{cannot} ({code}).{hint}") from None
        variables = _variables(found)
        if isinstance(variables, str):
            todo = (
                "Open the function in the Lambda console, fix what it reports for its "
                "environment variables, and run me again."
                if found.get("Environment", {}).get("Error")
                else f"Run `{from_checkout('cloud up')}` to set them again, then run me again."
            )
            raise CloudError(
                f"{cannot}: Lambda did not give the variables it has ({variables}), and writing "
                f"without them would drop them. {todo}"
            )
        return variables, found.get("RevisionId")

    def write_api(self, figure: str) -> None:
        """The function's setting. It reaches the API when the live alias moves to it."""
        variables, revision = self.api_settings()
        if variables.get(VARIABLE) == figure:
            return
        lam: Any = self.connection.client("lambda")
        cannot = f"I couldn't change the settings of {self.function}"
        try:
            lam.update_function_configuration(
                FunctionName=self.function,
                Environment={"Variables": {**variables, VARIABLE: figure}},
                **({"RevisionId": revision} if revision else {}),
            )
        except (ClientError, BotoCoreError) as error:
            code = _why(error)
            if code in BUSY:
                raise CloudError(
                    f"{cannot}: a deploy or another change of it is in progress ({code})."
                ) from None
            hint = (
                " The profile needs lambda:UpdateFunctionConfiguration on it."
                if code in DENIED
                else ""
            )
            raise CloudError(f"{cannot} ({code}).{hint}") from None
