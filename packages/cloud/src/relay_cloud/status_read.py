"""The reads behind `status`. Each returns what it found, `Unread` with the reason when it could
not look, or `SignedOut` when only the owner's sign-in could have told it. Nothing here writes,
and no secret parameter is read: the two App parameters are found by name only."""

import json
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cli import config as cli_config
from relay_cli.auth import (
    STOPS,
    AuthConfig,
    AuthError,
    ConfigError,
    LoginRequiredError,
    access_token,
    login_state,
)
from relay_cli.remote import ApiClient, RemoteError
from relay_cli.tokenstore import FileStore, default_directory
from relay_cloud import beat, release
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory
from relay_cloud.standin import StandIn

APP_PARAMETERS = ("/relay/secrets/github-app-id", "/relay/secrets/github-app-key")
PENDING = "PendingConfirmation"
RELEASE_PARAMETER = "/relay/host/release"
REPOSITORIES_PARAMETER = "/relay/config/broker_repositories"
API_SECONDS = 20


@dataclass(frozen=True)
class Unread:
    why: str


@dataclass(frozen=True)
class SignedOut:
    reason: str


@dataclass(frozen=True)
class Machine:
    state: str
    last: datetime | None


@dataclass(frozen=True)
class Api:
    base: str
    client: ApiClient


@dataclass(frozen=True)
class Notice:
    topic: str
    email: str | None
    state: str | Unread


def _why(error: Exception) -> str:
    if isinstance(error, ClientError):
        return str(error.response.get("Error", {}).get("Code") or "an AWS error")
    return type(error).__name__


def machine(connection: Connection, inventory: Inventory) -> Machine | Unread | None:
    """None when the install has no worker machine."""
    instance, table = inventory.output("worker_instance_id"), inventory.output("table_name")
    if not instance:
        return None
    try:
        seen = beat.look(connection, str(table), str(instance))
    except CloudError as error:
        return Unread(str(error))
    return Machine(seen.state, max((t for t in (seen.beat, seen.slept) if t), default=None))


def api_base(inventory: Inventory, stand_in: StandIn | None) -> str | None:
    base = stand_in.api_url if stand_in and stand_in.api_url else inventory.output("api_url")
    return str(base) if base else None


def sign_in(
    inventory: Inventory, environ: Mapping[str, str], stand_in: StandIn | None
) -> Api | SignedOut | Unread:
    """The CLI's own client, for this install's API and this install's sign-in settings, so a
    login for another deployment is never used."""
    base = api_base(inventory, stand_in)
    text = inventory.output("cli_env")
    if not base or not isinstance(text, str):
        return Unread("the platform state doesn't record the API's address")
    try:
        found = cli_config.CliConfig.from_values(cli_config.parse(text, Path("cli_env")))
        auth = AuthConfig.create(found.auth_url, found.client_id, found.scopes, found.issuer)
    except (cli_config.EnvFileError, ConfigError) as error:
        return Unread(f"the sign-in settings in the state are unusable: {error}")
    directory = environ.get("RELAY_AUTH_DIR")
    store = FileStore(Path(directory) if directory else default_directory())
    try:
        state, reason = login_state(auth, store, datetime.now(UTC))
    except OSError as error:
        return Unread(f"I couldn't read the stored sign-in: {error}")
    if state == STOPS:
        return SignedOut(reason or "no sign-in is stored")
    return Api(
        str(base),
        ApiClient(str(base), lambda: access_token(auth, store, datetime.now(UTC))),
    )


def ask(api: Api | SignedOut | Unread, path: str) -> Any | SignedOut | Unread:
    if not isinstance(api, Api):
        return api
    try:
        return api.client.json("GET", path, tries=2, timeout=API_SECONDS)
    except (LoginRequiredError, AuthError) as error:
        return SignedOut(str(error))
    except RemoteError as error:
        if error.status == 401:
            return SignedOut("the API did not accept the stored sign-in")
        return Unread(str(error))
    except OSError as error:
        return Unread(f"I couldn't use the stored sign-in: {error}")


def health(base: str | None) -> str | Unread:
    """The API's version from GET /health, which needs no sign-in."""
    if not base:
        return Unread("the platform state doesn't record the API's address")
    try:
        with urllib.request.urlopen(f"{base.rstrip('/')}/health", timeout=10) as reply:
            return str(json.load(reply)["version"])
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as error:
        return Unread(f"{type(error).__name__} from {base.rstrip('/')}/health")


def newest(stand_in: StandIn | None) -> str | Unread:
    try:
        return release.newest_tag(stand_in.github if stand_in and stand_in.github else release.API)
    except (urllib.error.URLError, OSError, ValueError) as error:
        return Unread(type(error).__name__)


def behind(sha: str, stand_in: StandIn | None) -> tuple[str, int] | Unread | None:
    """None when GitHub has no such commit."""
    try:
        api = stand_in.github if stand_in and stand_in.github else release.API
        return release.behind_main(sha, api)
    except (urllib.error.URLError, OSError, ValueError) as error:
        return Unread(type(error).__name__)


def plain(ssm: Any, name: str) -> str | Unread | None:
    """A parameter that is not a secret, by its exact name. None when it is not there."""
    if name.startswith("/relay/secrets/"):
        raise AssertionError(f"{name} is a secret, and status never reads one")
    try:
        return str(ssm.get_parameter(Name=name)["Parameter"]["Value"])
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ParameterNotFound":
            return None
        return Unread(_why(error))
    except BotoCoreError as error:
        return Unread(_why(error))


def app_parameters(ssm: Any) -> tuple[bool, bool] | Unread:
    """Whether the App's id and key are stored, found by name without reading either value."""
    try:
        found = ssm.describe_parameters(
            ParameterFilters=[{"Key": "Name", "Option": "Equals", "Values": list(APP_PARAMETERS)}]
        )["Parameters"]
    except (ClientError, BotoCoreError) as error:
        return Unread(_why(error))
    names = {str(p["Name"]) for p in found}
    return APP_PARAMETERS[0] in names, APP_PARAMETERS[1] in names


def notices(sns: Any, inventory: Inventory) -> list[Notice]:
    """The email subscriptions on the owner's notice topic and on the alarm topic."""
    topics = (
        ("notice", inventory.output("topic_arn")),
        ("alarm", inventory.attribute("aws_sns_topic", "notify_alarms", "arn")),
    )
    found = []
    for name, arn in topics:
        if not arn:
            continue
        try:
            subscriptions = [
                s
                for page in sns.get_paginator("list_subscriptions_by_topic").paginate(TopicArn=arn)
                for s in page["Subscriptions"]
                if s.get("Protocol") == "email"
            ]
        except (ClientError, BotoCoreError) as error:
            found.append(Notice(name, None, Unread(_why(error))))
            continue
        if not subscriptions:
            found.append(Notice(name, None, "none"))
            continue
        pending = any(s.get("SubscriptionArn") == PENDING for s in subscriptions)
        found.append(
            Notice(
                name, str(subscriptions[0].get("Endpoint")), "pending" if pending else "confirmed"
            )
        )
    return found
