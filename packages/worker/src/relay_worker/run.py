"""Carry a run with agent sessions in containers behind the metering gateway."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

from relay_controller.container import DockerSandbox, available, bind_address, build_image
from relay_controller.container_checks import ContainerRunner
from relay_controller.local import CARRIED, carry
from relay_domain.runs import RunRecord
from relay_gateway.proxy_config import PROVIDER_KEY_ENV
from relay_gateway.serve import serving
from relay_store.local import LocalStore
from relay_worker.models import Route
from relay_worker.sdk_worker import DEFAULT_ROUTES, SdkWorker


class RefusedError(Exception):
    """The run was not started, and nothing about it changed."""


@dataclass(frozen=True)
class Overrides:
    """Fields that replace those of every route in a run. None keeps the route's own."""

    model: str | None = None
    effort: str | None = None
    max_turns: int | None = None
    max_output_tokens: int | None = None

    def apply(self, routes: Mapping[str, Route] = DEFAULT_ROUTES) -> dict[str, Route]:
        changes = {name: value for name, value in vars(self).items() if value is not None}
        return {policy: route.model_copy(update=changes) for policy, route in routes.items()}


def refuse_unless_ready(store: LocalStore, reference: str) -> RunRecord:
    """The run, once Docker, the provider key, and the run's state are all in order."""
    if not available():
        raise RefusedError("Docker is not available")
    if not os.environ.get(PROVIDER_KEY_ENV):
        raise RefusedError(f"{PROVIDER_KEY_ENV} is not set")
    record = store.run(reference)
    if record.state not in CARRIED:
        wanted = ", ".join(state.value for state in CARRIED)
        raise RefusedError(
            f"run {record.run_id} is {record.state.value}; only {wanted} can be worked"
        )
    return record


def work_run(
    store: LocalStore,
    reference: str,
    *,
    month_limit_usd: Decimal,
    routes: Mapping[str, Route] = DEFAULT_ROUTES,
    api_base: str | None = None,
) -> RunRecord:
    """Work the run to a stop with every attempt and every check in a container.

    `api_base` points the gateway at another provider endpoint; None means the real one.
    The containers, the network, and the gateway are gone when this returns or raises.
    """
    record = refuse_unless_ready(store, reference)
    manifest = store.manifest(record.input_revision)
    evidence = store.run_directory(record.run_id) / "evidence"
    sandbox = DockerSandbox(build_image())
    with serving(host=bind_address(), api_base=api_base) as gateway:
        return carry(
            store,
            record.run_id,
            lambda workspace: SdkWorker(
                sandbox,
                gateway,
                workspace.commit_all,
                budget=manifest.budget,
                execution=manifest.execution,
                month_limit_usd=month_limit_usd,
                evidence_dir=evidence,
                routes=routes,
            ),
            runner=ContainerRunner(sandbox),
        )
