"""Everything one run of `up` has settled on before it plans anything."""

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from relay_cloud.advice import DEFAULT_DAILY_LIMIT, UNSET, Scope
from relay_cloud.aws import Connection
from relay_cloud.identity import Identity
from relay_cloud.layout import Layout
from relay_cloud.prices import BUDGET_USD, Worker
from relay_cloud.prompts import say
from relay_cloud.settings import DEFAULT_HOURLY_LIMIT
from relay_cloud.source import Source
from relay_cloud.standin import StandIn
from relay_cloud.tofu import Tofu


def platform_values(
    *,
    region: str,
    prefix: str,
    email: str,
    principal_arn: str,
    month_limit: str,
    worker: Worker | None,
    artifact: dict[str, str],
    broker: dict[str, str] | None,
    budget_usd: int = BUDGET_USD,
    lifecycle_schedule_enabled: bool = True,
    dashboard_domain: str = "",
    dashboard_domain_live: bool = False,
    advice_repositories: tuple[str, ...] = (),
    hourly_limit: int = DEFAULT_HOURLY_LIMIT,
    advice_scope: Scope = UNSET,
) -> dict[str, Any]:
    """The inputs of the platform, which `up` hands to infra/platform and `module` prints."""
    values: dict[str, Any] = {
        "region": region,
        "name_prefix": prefix,
        "owner_email": email,
        "controller_principal_arn": principal_arn,
        "month_limit_usd": month_limit,
        "worker_month_limit_usd": month_limit,
        "worker_enabled": worker is not None,
        "api_artifact": artifact,
    }
    if broker is not None:
        values["broker_artifact"] = broker
    if dashboard_domain:
        values |= {
            "dashboard_domain": dashboard_domain,
            "dashboard_domain_live": dashboard_domain_live,
        }
    if advice_repositories:
        values["routing_repositories"] = list(advice_repositories)
    if advice_scope.all_repositories:
        values["routing_all_repositories"] = True
    if advice_scope.excluded:
        values["routing_excluded_repositories"] = list(advice_scope.excluded)
    if advice_scope.daily_limit != DEFAULT_DAILY_LIMIT:
        values["routing_daily_limit"] = advice_scope.daily_limit
    if worker is not None:
        if hourly_limit != DEFAULT_HOURLY_LIMIT:
            values["broker_hourly_limit"] = hourly_limit
        values |= {
            "worker_release": worker.release,
            "worker_availability_zone": worker.zone,
            "worker_instance_type": worker.instance_type,
            "worker_data_volume_gb": worker.data_volume_gb,
            "lifecycle_schedule_enabled": lifecycle_schedule_enabled,
            "budget_usd": budget_usd,
        }
    return values


@dataclass(frozen=True)
class Run:
    source: Source
    base: Path
    connection: Connection
    identity: Identity
    layout: Layout
    environ: Mapping[str, str]
    prefix: str
    email: str
    month_limit: str
    bucket: str
    worker: Worker | None = None
    dashboard_domain: str = ""
    dashboard_domain_live: bool = False
    advice_repositories: tuple[str, ...] = ()
    hourly_limit: int = DEFAULT_HOURLY_LIMIT
    advice_scope: Scope = UNSET

    @property
    def env_tag(self) -> str:
        return f"{self.account}-{self.region}-{self.prefix}"

    @property
    def stand_in(self) -> StandIn | None:
        return self.connection.stand_in

    @property
    def region(self) -> str:
        return self.connection.region

    @property
    def account(self) -> str:
        return self.identity.account

    def tofu(self, kind: str) -> Tofu:
        env = self.connection.tofu_env(self.environ)
        env.setdefault("TF_PLUGIN_CACHE_DIR", str(self.layout.plugins))
        return Tofu(
            workdir=self.layout.directory(kind),
            data_dir=self.layout.directory(f"data-{kind}"),
            env=env,
            say=lambda line: say(f"  {line}"),
        )

    def platform_variables(
        self, artifact: dict[str, str], broker: dict[str, str] | None = None
    ) -> dict[str, Any]:
        return platform_values(
            region=self.region,
            prefix=self.prefix,
            email=self.email,
            principal_arn=self.identity.principal_arn,
            month_limit=self.month_limit,
            worker=self.worker,
            artifact=artifact,
            broker=broker,
            dashboard_domain=self.dashboard_domain,
            dashboard_domain_live=self.dashboard_domain_live,
            advice_repositories=self.advice_repositories,
            hourly_limit=self.hourly_limit,
            advice_scope=self.advice_scope,
        )

    def bootstrap_variables(self) -> dict[str, Any]:
        return {"region": self.region, "state_bucket_name": self.bucket}

    def write_json(self, name: str, values: Mapping[str, Any]) -> Path:
        path = self.layout.root / name
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            json.dump(values, handle, indent=2)
        return path
