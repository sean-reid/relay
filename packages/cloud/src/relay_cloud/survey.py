"""What each part of an install really runs, read from AWS and set against this source's build."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from relay_cloud import build, commits, dashboard, lambdas, republish, worker_release
from relay_cloud.errors import CloudError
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
    record: str | None = None
    head: str = ""
    unasked: str | None = None
    # The latest code is not the live one, as a deploy that failed its check leaves it.
    rejected: bool = False

    @property
    def moves(self) -> bool:
        """Whether update has to publish it again."""
        return self.stale_code or self.settings_pending

    @property
    def stale_code(self) -> bool:
        """Whether update has to send the package again."""
        return not self.current or self.rejected

    @property
    def behind(self) -> bool:
        return self.moves

    @property
    def failing(self) -> bool:
        """It runs this commit and answered its check wrongly."""
        return self.problem is not None and not self.moves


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
    absent: bool = False


@dataclass(frozen=True)
class Survey:
    functions: tuple[Function, ...]
    site: Site
    machine: Machine


def health_url(run: Run, outputs: Mapping[str, Any]) -> str | None:
    """The API's /health. A stand-in has no API behind its address, so it has the one a test
    names, or none."""
    if run.stand_in is not None:
        return run.stand_in.health_url
    return f"{outputs['api_url']['value'].rstrip('/')}/health"


def _function(
    run: Run,
    part: Part,
    name: str,
    package: Path,
    api_url: str | None,
    record: str | None,
    head: str,
    *,
    check: bool,
) -> Function:
    served = lambdas.served(run.connection.client("lambda"), name)
    current = commits.is_current(served.sha, lambdas.package_sha(package), record, head)
    pending = republish.pending(run.connection, name)
    rejected = republish.rejected(run.connection, name)
    problem = unasked = None
    if check and current and not pending and not rejected:
        try:
            problem = lambdas.checked(run.connection.client("lambda"), part.resource, name, api_url)
        except lambdas.UnaskedError as error:
            unasked = str(error)
    return Function(
        part, name, served, current, pending, problem, record, head, unasked, rejected=rejected
    )


def _site(run: Run, outputs: Mapping[str, Any], dist: Path) -> Site:
    listing = run.write_json("outputs.json", dict(outputs))
    env = run.connection.dashboard_env(run.environ)
    puts, _, deleted = build.deploy_dashboard(run.source, env, listing, dist, dry_run=True)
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
    head: str,
    *,
    check: bool,
) -> Survey:
    """`check` also asks each function whether it works. The questions read and write nothing."""
    api_url = health_url(run, outputs)
    records = commits.recorded(run.connection, run.bucket, run.account, names)
    functions = tuple(
        _function(
            run,
            part,
            names[part.resource],
            packages[part.package],
            api_url,
            records[part.resource],
            head,
            check=check,
        )
        for part in FUNCTIONS
        if part.resource in names
    )
    return Survey(functions, _site(run, outputs, dist), _machine(run, outputs, recorded, head))


def _machine(run: Run, outputs: Mapping[str, Any], recorded: str, head: str) -> Machine:
    if run.worker is None:
        return Machine(head, None, head, absent=True)
    ran, unread = None, False
    try:
        ran = worker_release.last_ran(run.connection, outputs["table_name"]["value"])
    except CloudError:
        unread = True
    parameter = worker_release.read(run.connection.client("ssm"))
    return Machine(parameter, ran, recorded, unread)
