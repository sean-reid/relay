"""What each part of an install really runs, read from AWS and set against this checkout's build."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from relay_cloud import build, dashboard, lambdas, republish, worker_release
from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory
from relay_cloud.parts import FUNCTIONS, Part
from relay_cloud.run import Run


@dataclass(frozen=True)
class Function:
    part: Part
    name: str
    served: lambdas.Served
    current: bool
    settings_pending: bool
    problem: str | None = None

    @property
    def behind(self) -> bool:
        return not self.current or self.settings_pending or self.problem is not None


@dataclass(frozen=True)
class Site:
    puts: int
    deleted: int
    invalidate: bool

    @property
    def behind(self) -> bool:
        return bool(self.puts or self.deleted or self.invalidate)


@dataclass(frozen=True)
class Machine:
    """`next_start` is the release the worker installs when it next starts, `ran` the one its
    loop last ran, `recorded` the one the settings file says."""

    next_start: str | None
    ran: str | None
    recorded: str
    unread: bool = False


@dataclass(frozen=True)
class Survey:
    functions: tuple[Function, ...]
    site: Site
    machine: Machine
    api_version: str | None = None


def function_names(inventory: Inventory) -> dict[str, str]:
    """The function name of each part, from the state. A part the state lacks is left out."""
    found = {}
    for part in FUNCTIONS:
        name = inventory.attribute("aws_lambda_function", part.resource, "function_name")
        if name:
            found[part.resource] = name
    return found


def health_url(run: Run, outputs: Mapping[str, Any]) -> str | None:
    """The API's /health. A stand-in has no API behind its address, so it has the one a test
    names, or none."""
    if run.stand_in is not None:
        return run.stand_in.health_url
    return f"{outputs['api_url']['value'].rstrip('/')}/health"


def _problem(run: Run, part: Part, name: str, api_url: str | None) -> str | None:
    lam = run.connection.client("lambda")
    if part.resource == "broker":
        return lambdas.token_answers(lam, name)
    if part.resource == "api":
        if api_url is None or lambdas.served_version(api_url):
            return None
        return "/health did not answer 200 with a version"
    return lambdas.settled(lam, name)


def _function(
    run: Run, part: Part, name: str, package: Path, api_url: str | None, *, check: bool
) -> Function:
    served = lambdas.served(run.connection.client("lambda"), name)
    current = served.sha == lambdas.package_sha(package)
    pending = republish.pending(run.connection, name)
    problem = _problem(run, part, name, api_url) if check else None
    return Function(part, name, served, current, pending, problem)


def _site(run: Run, outputs: Mapping[str, Any], dist: Path) -> Site:
    listing = run.write_json("outputs.json", dict(outputs))
    env = run.connection.dashboard_env(run.environ)
    puts, _, deleted = build.deploy_dashboard(run.root, env, listing, dist, dry_run=True)
    stale = False
    if run.stand_in is None:
        stale = dashboard.invalidation_pending(
            run.connection.client("cloudfront"),
            run.connection.client("s3"),
            outputs["dashboard_bucket"]["value"],
            outputs["dashboard_distribution_id"]["value"],
            run.account,
        )
    return Site(puts, deleted, stale)


def read(
    run: Run,
    outputs: Mapping[str, Any],
    names: Mapping[str, str],
    packages: Mapping[str, Path],
    dist: Path,
    recorded: str,
    *,
    check: bool,
) -> Survey:
    """`check` also asks each function whether it works. The questions read and write nothing."""
    api_url = health_url(run, outputs)
    functions = tuple(
        _function(run, part, names[part.resource], packages[part.package], api_url, check=check)
        for part in FUNCTIONS
    )
    ran, unread = None, False
    try:
        ran = worker_release.last_ran(run.connection, outputs["table_name"]["value"])
    except CloudError:
        unread = True
    parameter = worker_release.read(run.connection.client("ssm"))
    version = lambdas.served_version(api_url) if check and api_url else None
    return Survey(
        functions,
        _site(run, outputs, dist),
        Machine(parameter, ran, recorded, unread),
        version,
    )
