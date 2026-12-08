"""Everything one run of `up` has settled on before it plans anything."""

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from relay_cloud.aws import Connection
from relay_cloud.identity import Identity
from relay_cloud.layout import Layout
from relay_cloud.prices import BUDGET_USD, Worker
from relay_cloud.prompts import say
from relay_cloud.standin import StandIn
from relay_cloud.tofu import Tofu


@dataclass(frozen=True)
class Run:
    root: Path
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
        values: dict[str, Any] = {
            "region": self.region,
            "name_prefix": self.prefix,
            "owner_email": self.email,
            "controller_principal_arn": self.identity.principal_arn,
            "month_limit_usd": self.month_limit,
            "worker_month_limit_usd": self.month_limit,
            "worker_enabled": self.worker is not None,
            "api_artifact": artifact,
        }
        if broker is not None:
            values["broker_artifact"] = broker
        if self.worker is not None:
            values |= {
                "worker_release": self.worker.release,
                "worker_availability_zone": self.worker.zone,
                "worker_instance_type": self.worker.instance_type,
                "worker_data_volume_gb": self.worker.data_volume_gb,
                "lifecycle_schedule_enabled": True,
                "budget_usd": BUDGET_USD,
            }
        return values

    def bootstrap_variables(self) -> dict[str, Any]:
        return {"region": self.region, "state_bucket_name": self.bucket}

    def write_json(self, name: str, values: Mapping[str, Any]) -> Path:
        path = self.layout.root / name
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            json.dump(values, handle, indent=2)
        return path
