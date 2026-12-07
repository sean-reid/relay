"""Plans made before the owner says yes. They only read: the state bucket is not written to."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from relay_cloud import build, dashboard, login, plans, tofu
from relay_cloud.bucket import BucketState
from relay_cloud.plans import Plan
from relay_cloud.run import Run
from relay_cloud.tofu import Tofu

BACKEND_FILE = "backend.hcl"


def bootstrap_needed(run: Run, state: BucketState) -> bool:
    """A missing bucket, or one this command's own bootstrap state says it is still building."""
    return not state.exists or (run.layout.root / "bootstrap" / "terraform.tfstate").exists()


def plan_bootstrap(run: Run) -> tuple[Plan, Path]:
    tofu.keep_bootstrap(
        run.root, "infra/bootstrap", run.layout.directory("bootstrap"), run.account, run.stand_in
    )
    runner = run.tofu("bootstrap")
    runner.init()
    variables = run.write_json("bootstrap.tfvars.json", run.bootstrap_variables())
    out = run.layout.root / "bootstrap.tfplan"
    shown = runner.plan(variables, out, lock=True, what="planning the state bucket")
    return plans.summarize(shown), out


def apply_bootstrap(run: Run, saved: Path) -> None:
    run.tofu("bootstrap").apply(saved, what="creating the state bucket")


def backend_file(run: Run, directory: Path) -> Path:
    path = directory / BACKEND_FILE
    path.write_text(tofu.backend_config(run.bucket, run.region, run.account, run.stand_in))
    path.chmod(0o600)
    return path


def prepare_platform(run: Run, *, real: bool) -> Tofu:
    """The private copy of infra/platform: on the state bucket when real, on empty local state
    when not."""
    kind = "platform" if real else "preview"
    directory = run.layout.directory(kind)
    tofu.prepare(run.root, "infra/platform", directory, run.account, run.stand_in)
    runner = run.tofu(kind)
    if real:
        runner.init(backend_file(run, directory))
    else:
        tofu.local_backend(directory)
        runner.init()
    return runner


def plan_platform(run: Run, package: Path, *, has_state: bool) -> Plan:
    runner = prepare_platform(run, real=has_state)
    variables = run.write_json(
        "preview.tfvars.json", run.platform_variables({"filename": str(package)})
    )
    shown = runner.plan(
        variables,
        run.layout.root / "preview.tfplan",
        lock=not has_state,
        what="planning what is there against what you asked for",
    )
    return plans.summarize(shown)


@dataclass(frozen=True)
class Existing:
    """What a deployment this command already made lacks beyond the platform plan."""

    outputs: dict[str, Any]
    user_missing: bool
    dashboard_puts: int
    invalidate: bool


def inspect_existing(run: Run, dist: Path) -> Existing | None:
    """Reads the finished deployment's outputs, if the state has any, to see what is not done."""
    runner = run.tofu("platform")
    outputs = runner.outputs()
    needed = ("user_pool_id", "api_url", "auth_url", "dashboard_bucket", "cli_env")
    if not all(name in outputs for name in needed):
        return None
    listing = run.write_json("outputs.json", outputs)
    pool = outputs["user_pool_id"]["value"]
    missing = not login.user_exists(run.connection.client("cognito-idp"), pool, run.email)
    puts, _, _ = build.deploy_dashboard(
        run.root,
        run.connection.dashboard_env(run.environ),
        listing,
        dist,
        dry_run=True,
    )
    pending = False
    if run.stand_in is None:
        pending = dashboard.invalidation_pending(
            run.connection.client("cloudfront"),
            run.connection.client("s3"),
            outputs["dashboard_bucket"]["value"],
            outputs["dashboard_distribution_id"]["value"],
            run.account,
        )
    return Existing(outputs, missing, puts, pending)
