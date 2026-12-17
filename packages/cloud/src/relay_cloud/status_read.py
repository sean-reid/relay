"""The reads behind `status`. Each returns what it found, `Unread` with the reason when it could
not look, or `SignedOut` when only the owner's sign-in could have told it. Nothing here writes,
and no secret parameter is read: the two App parameters are found by name only.

Every answer from the API, GitHub or a parameter is checked for its shape before it is used, so
an odd one is an unread line and not a lost screen. The reads of the API, of /health and of
GitHub share one time limit."""

import http.client
import json
import re
import time
import urllib.error
import urllib.parse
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
from relay_cloud import beat, release, worker_release
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory
from relay_cloud.standin import StandIn

APP_PARAMETERS = ("/relay/secrets/github-app-id", "/relay/secrets/github-app-key")
PENDING = "PendingConfirmation"
RELEASE_PARAMETER = "/relay/host/release"
IMAGE_BUILD_PARAMETER = "/relay/images/build-failed"
REPOSITORIES_PARAMETER = "/relay/config/broker_repositories"
TOTAL_SECONDS = 45
API_SECONDS = 20
HEALTH_BYTES = 1 << 16
VERSION = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$")
MONEY = re.compile(r"^[0-9]{1,12}(\.[0-9]{1,9})?$")
REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
STATES = ("working", "starting", "asleep", "silent", "none")
REASONS = ("idle", "month", "owner", "damaged")
OUT_OF_TIME = f"the {TOTAL_SECONDS} seconds I allow for these reads ran out"
HOURLY = "GitHub's hourly limit for requests without a sign-in is used up"


@dataclass(frozen=True)
class Unread:
    why: str
    transport: bool = False


@dataclass(frozen=True)
class SignedOut:
    reason: str


@dataclass(frozen=True)
class Machine:
    state: str
    last: datetime | None
    unread: str | None = None
    launched: datetime | None = None
    kind: str | None = None
    volume_gb: int | None = None


@dataclass(frozen=True)
class Ran:
    """The release the worker's loop last ran and when it went to sleep, and when the release
    parameter was last written, None when that could not be read."""

    release: str
    slept_at: datetime
    set_at: datetime | None


@dataclass(frozen=True)
class ImageBuildFailed:
    """The record a failed image build left for the release that is set, and when it was written."""

    reason: str
    at: datetime | None


@dataclass(frozen=True)
class Api:
    base: str
    client: ApiClient


@dataclass(frozen=True)
class Notice:
    topic: str
    email: str | None
    state: str | Unread


class Budget:
    """The time the reads of the API, /health and GitHub may take in all."""

    def __init__(self, seconds: float = TOTAL_SECONDS) -> None:
        self._end = time.monotonic() + seconds

    def left(self) -> float:
        return max(self._end - time.monotonic(), 0.0)


def _why(error: Exception) -> str:
    if isinstance(error, ClientError):
        return str(error.response.get("Error", {}).get("Code") or "an AWS error")
    return type(error).__name__


def when(value: Any) -> datetime | None:
    """A time from an ISO string, as UTC; None for anything else."""
    if not isinstance(value, str):
        return None
    try:
        found = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return found if found.tzinfo else found.replace(tzinfo=UTC)


def machine(connection: Connection, inventory: Inventory) -> Machine | Unread | None:
    """None when the install has no worker machine. A machine EC2 does not know is `gone`."""
    instance = inventory.output("worker_instance_id")
    if not instance:
        return None
    table = inventory.output("table_name")
    if not table:
        return Unread("the platform state records no table name")
    try:
        found = connection.client("ec2").describe_instances(InstanceIds=[str(instance)])
        listed = found["Reservations"][0]["Instances"][0]
        state = str(listed["State"]["Name"])
        launched = listed.get("LaunchTime")
        kind = listed.get("InstanceType")
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "InvalidInstanceID.NotFound":
            return Machine("gone", None)
        return Unread(_why(error))
    except (BotoCoreError, IndexError, KeyError) as error:
        return Unread(_why(error))
    size = inventory.attribute("aws_ebs_volume", "worker_data", "size")
    volume = int(size) if size else None
    try:
        seen = beat.look(connection, str(table), str(instance))
    except CloudError as error:
        return Machine(
            state, None, unread=str(error), launched=launched, kind=kind, volume_gb=volume
        )
    return Machine(state, seen.last, launched=launched, kind=kind, volume_gb=volume)


def worker_ran(connection: Connection, inventory: Inventory, ssm: Any) -> Ran | Unread | None:
    """None when the loop never went to sleep or the install records no table."""
    table = inventory.output("table_name")
    if not table:
        return None
    try:
        sleep = worker_release.last_sleep(connection, str(table))
    except CloudError:
        return Unread("the worker's record could not be read")
    if sleep is None:
        return None
    return Ran(sleep.release, sleep.slept_at, _set_at(ssm))


def image_build(ssm: Any, release: str) -> ImageBuildFailed | Unread | None:
    """None when the last image build did not fail, or failed for a release that is no longer the
    one set."""
    try:
        found = ssm.get_parameter(Name=IMAGE_BUILD_PARAMETER)["Parameter"]
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ParameterNotFound":
            return None
        return Unread(_why(error))
    except (BotoCoreError, KeyError) as error:
        return Unread(_why(error))
    try:
        loaded = json.loads(str(found["Value"]))
    except ValueError:
        return None
    if not isinstance(loaded, dict) or loaded.get("release") != release or "failed" not in loaded:
        return None
    at = found.get("LastModifiedDate")
    return ImageBuildFailed(
        str(loaded["failed"]), at if isinstance(at, datetime) and at.tzinfo else None
    )


def _set_at(ssm: Any) -> datetime | None:
    try:
        found = ssm.get_parameter(Name=RELEASE_PARAMETER)["Parameter"].get("LastModifiedDate")
    except (ClientError, BotoCoreError, KeyError):
        return None
    return found if isinstance(found, datetime) and found.tzinfo else None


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


def ask(api: Api | SignedOut | Unread, path: str, budget: Budget) -> Any | SignedOut | Unread:
    if not isinstance(api, Api):
        return api
    left = budget.left()
    if left < 2:
        return Unread(OUT_OF_TIME)
    try:
        return api.client.json("GET", path, tries=2, timeout=min(API_SECONDS, left / 2))
    except (LoginRequiredError, AuthError) as error:
        return SignedOut(str(error))
    except RemoteError as error:
        if error.status == 401:
            return SignedOut("the API did not accept the stored sign-in")
        return Unread(str(error), transport=error.status == 0)
    except (OSError, ValueError, http.client.HTTPException) as error:
        return Unread(f"I couldn't use the API: {type(error).__name__}")


def worker(answer: Any) -> dict[str, Any] | SignedOut | Unread:
    """The worker's answer when it has the shape the API gives it, else an unread line."""
    if isinstance(answer, SignedOut | Unread):
        return answer
    odd = Unread("the API's answer about the worker has a shape I don't know")
    if not isinstance(answer, dict) or answer.get("state") not in STATES:
        return odd
    for key in ("since", "last_seen", "wake_at"):
        if answer.get(key) is not None and when(answer[key]) is None:
            return odd
    if answer.get("reason") is not None and answer["reason"] not in REASONS:
        return odd
    alert = answer.get("alert")
    if alert is not None and (
        not isinstance(alert, dict)
        or not isinstance(alert.get("kind"), str)
        or when(alert.get("at")) is None
    ):
        return odd
    needed = {"working": "since", "starting": "since", "asleep": "since", "silent": "last_seen"}
    if answer["state"] in needed and when(answer.get(needed[answer["state"]])) is None:
        return odd
    return answer


def budget(answer: Any) -> dict[str, Any] | SignedOut | Unread:
    if isinstance(answer, SignedOut | Unread):
        return answer
    odd = Unread("the API's answer about spend has a shape I don't know")
    if not isinstance(answer, dict) or not _money(answer.get("settled_usd")):
        return odd
    for key in ("held_usd", "limit_usd"):
        if answer.get(key) is not None and not _money(answer[key]):
            return odd
    unusable = answer.get("unusable", 0)
    if isinstance(unusable, bool) or not isinstance(unusable, int) or unusable < 0:
        return odd
    return answer


def _money(value: Any) -> bool:
    return isinstance(value, str) and MONEY.match(value) is not None


def health(base: str | None, spent: Budget) -> str | Unread:
    """The API's version from GET /health, which needs no sign-in."""
    if not base:
        return Unread("the platform state doesn't record the API's address")
    left = spent.left()
    if left < 1:
        return Unread(OUT_OF_TIME)
    try:
        with urllib.request.urlopen(f"{base.rstrip('/')}/health", timeout=min(10, left)) as reply:
            body = reply.read(HEALTH_BYTES + 1)
        found = json.loads(body[:HEALTH_BYTES]) if len(body) <= HEALTH_BYTES else None
        version = found.get("version") if isinstance(found, dict) else None
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as error:
        return Unread(f"{type(error).__name__} from the API's /health")
    if not isinstance(version, str) or not VERSION.match(version):
        return Unread("the API's /health did not give a version I can read")
    return version


def _github(stand_in: StandIn | None) -> str:
    return stand_in.github if stand_in and stand_in.github else release.API


def _github_why(error: Exception) -> str:
    if isinstance(error, urllib.error.HTTPError):
        return HOURLY if error.code in (403, 429) else f"GitHub answered {error.code}"
    return type(error).__name__


def newest(stand_in: StandIn | None, spent: Budget) -> str | Unread:
    left = spent.left()
    if left < 1:
        return Unread(OUT_OF_TIME)
    try:
        tag = release.newest_tag(_github(stand_in), min(10, left))
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as error:
        return Unread(_github_why(error))
    return tag if VERSION.match(tag) else Unread("GitHub's latest release has no tag I can read")


def behind(sha: str, stand_in: StandIn | None, spent: Budget) -> tuple[str, int] | Unread | None:
    """None when GitHub has no such commit."""
    left = spent.left()
    if left < 1:
        return Unread(OUT_OF_TIME)
    try:
        return release.behind_main(sha, _github(stand_in), min(10, left))
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as error:
        return Unread(_github_why(error))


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


def commit(value: str | Unread | None) -> str | Unread | None:
    if isinstance(value, str) and not release.SHA.match(value):
        return Unread("/relay/host/release does not hold a commit id")
    return value


def repositories(value: str | Unread | None) -> str | Unread | None:
    if isinstance(value, str):
        names = [part for part in value.split(",") if part.strip()]
        if not all(REPOSITORY.match(part.strip()) for part in names):
            return Unread("/relay/config/broker_repositories does not hold owner/name pairs")
    return value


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
    """The email subscriptions on the owner's notice topic and on the alarm topic. A topic with
    an address that has not confirmed names that address."""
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
        except (ClientError, BotoCoreError, KeyError) as error:
            found.append(Notice(name, None, Unread(_why(error))))
            continue
        if not subscriptions:
            found.append(Notice(name, None, "none"))
            continue
        pending = [s for s in subscriptions if s.get("SubscriptionArn") == PENDING]
        shown = (pending or subscriptions)[0]
        found.append(
            Notice(name, str(shown.get("Endpoint")), "pending" if pending else "confirmed")
        )
    return found
