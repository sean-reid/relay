"""One profile and region for every AWS call and every child process the command makes."""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import Any

import boto3
from botocore.config import Config

from relay_cloud.errors import CloudError
from relay_cloud.standin import StandIn
from relay_store.backend import S3_ENDPOINT

CREDENTIAL_VARIABLES = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_SECURITY_TOKEN",
    "AWS_CREDENTIAL_EXPIRATION",
)
CERTIFICATE_REGION = "us-east-1"
ENDPOINT_PREFIXES = ("AWS_ENDPOINT_URL", "RELAY_AWS_ENDPOINT")
STRIPPED_PREFIXES = (*ENDPOINT_PREFIXES, "TF_VAR_", "TF_CLI_ARGS", "TF_LOG")
STRIPPED = (
    "TF_WORKSPACE",
    "TF_DATA_DIR",
    "TF_REATTACH_PROVIDERS",
    "TF_CLI_CONFIG_FILE",
    "TF_ENCRYPTION",
    "AWS_S3_ENDPOINT",
    "AWS_STS_ENDPOINT",
    "AWS_IAM_ENDPOINT",
    "AWS_DYNAMODB_ENDPOINT",
)


def refuse_endpoint_variables(environ: Mapping[str, str]) -> None:
    for name in sorted(environ):
        if name.startswith(ENDPOINT_PREFIXES):
            raise CloudError(
                f"{name} is set, so AWS calls could go somewhere other than AWS. "
                "Unset it and run the command again."
            )


def without_aws(environ: Mapping[str, str]) -> dict[str, str]:
    """For npm, git and the package script, which have no business with AWS."""
    return {
        name: value for name, value in environ.items() if not name.startswith(("AWS_", "RELAY_AWS"))
    }


@dataclass(frozen=True)
class Connection:
    """With `one_session`, every client is made from one boto3 session, so the run keeps the
    credentials it started with, and `fresh` is how it asks who the profile answers as now."""

    profile: str | None
    region: str
    stand_in: StandIn | None = None
    one_session: bool = False

    @cached_property
    def _session(self) -> Any:
        return boto3.session.Session(profile_name=self.profile, region_name=self.region)

    def client(self, service: str, *, quick: bool = False, patient: bool = False) -> Any:
        """`quick` bounds each call to a few seconds, for writes a signal waits on. `patient` is
        for an upload over a slow line: more attempts and a long wait for each answer."""
        session = self._session if self.one_session else self._new()
        return self._make(service, session, quick, patient)

    def fresh(self, service: str) -> Any:
        """A client from a session of its own, which reads the profile's credentials again."""
        return self._make(service, self._new(), False, False)

    def _new(self) -> Any:
        return boto3.session.Session(profile_name=self.profile, region_name=self.region)

    def _make(self, service: str, session: Any, quick: bool, patient: bool) -> Any:
        options: dict[str, Any] = {"ignore_configured_endpoint_urls": True}
        if self.stand_in is not None:
            options["s3"] = {"addressing_style": "path"}
        attempts = (
            2 if quick else 3 if patient and self.stand_in is not None else 10 if patient else 3
        )
        config = Config(
            connect_timeout=3 if quick else 20 if patient else 5,
            read_timeout=8 if quick else 60 if patient else 30,
            retries={"max_attempts": attempts, "mode": "standard"},
            **options,
        )
        endpoint = self.stand_in.endpoint if self.stand_in else None
        return session.client(service, config=config, endpoint_url=endpoint)

    def _pinned(self, environ: Mapping[str, str]) -> dict[str, str]:
        env = {
            name: value
            for name, value in environ.items()
            if not name.startswith(STRIPPED_PREFIXES) and name not in STRIPPED
        }
        if self.profile:
            for name in CREDENTIAL_VARIABLES:
                env.pop(name, None)
            env["AWS_PROFILE"] = self.profile
        env["AWS_REGION"] = self.region
        env["AWS_DEFAULT_REGION"] = self.region
        return env

    def tofu_env(self, environ: Mapping[str, str]) -> dict[str, str]:
        env = self._pinned(environ)
        if self.stand_in is None:
            env["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"] = "true"
        else:
            env.update(self.stand_in.tofu_env())
        return env

    def dashboard_env(self, environ: Mapping[str, str]) -> dict[str, str]:
        """The upload script refuses AWS_ENDPOINT_URL; only its own S3 variable reaches a stand-in."""
        env = self._pinned(environ)
        if self.stand_in is not None:
            env[S3_ENDPOINT] = self.stand_in.endpoint
        return env
