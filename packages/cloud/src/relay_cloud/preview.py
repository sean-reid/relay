"""Plans made before the owner says yes. They only read: the state bucket is not written to."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from relay_cloud import build, dashboard, login, plans, republish, states, tofu
from relay_cloud.bucket import BucketState
from relay_cloud.plans import Plan
from relay_cloud.run import Run
from relay_cloud.tofu import Tofu

BACKEND_FILE = "backend.hcl"


def bootstrap_needed(run: Run, state: BucketState) -> bool:
    """A missing bucket, or one this command's own bootstrap state says it is still building."""
    return not state.exists or (run.layout.root / "bootstrap" / "terraform.tfstate").exists()


def _write_state(directory: Path, text: str) -> None:
    path = directory / "terraform.tfstate"
    path.write_text(states.untainted(text))
    path.chmod(0o600)


def _remove_state(directory: Path) -> None:
    """The copy made for planning is not kept once its plan is made."""
    for name in ("terraform.tfstate", "terraform.tfstate.backup"):
        (directory / name).unlink(missing_ok=True)


def plan_bootstrap(run: Run) -> tuple[Plan, Path | None, list[str]]:
    """The bucket's plan, the saved file to apply, and the resources an earlier run left half
    made. With any of those the plan is made on a copy of the state with the mark removed, and
    there is no file to apply until they are finished."""
    real = run.layout.directory("bootstrap")
    tofu.keep_bootstrap(run.root, "infra/bootstrap", real, run.account, run.stand_in)
    variables = run.write_json("bootstrap.tfvars.json", run.bootstrap_variables())
    out = run.layout.root / "bootstrap.tfplan"
    state_file = real / "terraform.tfstate"
    left = states.tainted(state_file.read_text()) if state_file.exists() else []
    if left:
        directory = run.layout.directory("bootstrap-preview")
        tofu.prepare(run.root, "infra/bootstrap", directory, run.account, run.stand_in)
        _write_state(directory, state_file.read_text())
        try:
            runner = run.tofu("bootstrap-preview")
            runner.init()
            shown = runner.plan(variables, out, lock=True, what="planning the state bucket")
        finally:
            _remove_state(directory)
        return plans.summarize(shown), None, left
    runner = run.tofu("bootstrap")
    runner.init()
    shown = runner.plan(variables, out, lock=True, what="planning the state bucket")
    return plans.summarize(shown), out, []


def apply_bootstrap(run: Run, saved: Path) -> None:
    run.tofu("bootstrap").apply(saved, what="creating the state bucket")


def finish_bootstrap(run: Run, previewed: Plan, left: list[str]) -> None:
    """Untaints exactly what the screen named, plans again, and applies only what was shown."""
    runner = run.tofu("bootstrap")
    runner.init()
    for address in left:
        runner.untaint(address)
    variables = run.write_json("bootstrap.tfvars.json", run.bootstrap_variables())
    out = run.layout.root / "bootstrap.tfplan"
    shown = runner.plan(variables, out, lock=True, what="planning the state bucket again")
    plans.require_same(previewed, plans.summarize(shown), cleared=left)
    runner.apply(out, what="finishing the state bucket")


def backend_file(run: Run, directory: Path) -> Path:
    path = directory / BACKEND_FILE
    path.write_text(tofu.backend_config(run.bucket, run.region, run.account, run.stand_in))
    path.chmod(0o600)
    return path


def prepare_platform(run: Run, *, real: bool, local_state: str | None = None) -> Tofu:
    """The private copy of infra/platform: on the state bucket when real, on empty local state
    (or the given state, with its tainted marks removed) when not."""
    kind = "platform" if real else "preview"
    directory = run.layout.directory(kind)
    tofu.prepare(run.root, "infra/platform", directory, run.account, run.stand_in, ("infra/relay",))
    runner = run.tofu(kind)
    if real:
        runner.init(backend_file(run, directory))
    else:
        tofu.local_backend(directory)
        if local_state is not None:
            _write_state(directory, local_state)
        runner.init()
    return runner


def plan_platform(
    run: Run, package: Path, broker: Path, *, state: str | None
) -> tuple[Plan, list[str]]:
    """The platform's plan against what is really there, and the resources an earlier run left
    half made, which the plan treats as whole."""
    left = states.tainted(state) if state is not None else []
    if left and state is not None:
        runner = prepare_platform(run, real=False, local_state=state)
    else:
        runner = prepare_platform(run, real=state is not None)
    variables = run.write_json(
        "preview.tfvars.json",
        run.platform_variables({"filename": str(package)}, {"filename": str(broker)}),
    )
    try:
        shown = runner.plan(
            variables,
            run.layout.root / "preview.tfplan",
            lock=state is None or bool(left),
            what="planning what is there against what you asked for",
        )
    finally:
        if left:
            _remove_state(run.layout.directory("preview"))
    return plans.summarize(shown), left


MOVES_SAID = (
    "relay's infra files have a new layout. Updating the addresses in the state; nothing in AWS "
    "changes. An older checkout of relay can't be used with this install after it."
)
MOVES_DONE = "The state is up to date."


def apply_moves(run: Run) -> None:
    """Applies the saved preview, which holds nothing but the move of each resource's address
    into the module, so the state follows the files. It changes nothing in AWS."""
    run.tofu("platform").apply(
        run.layout.root / "preview.tfplan", what="bringing the state up to date"
    )


@dataclass(frozen=True)
class Existing:
    """What a deployment this command already made lacks beyond the platform plan."""

    outputs: dict[str, Any]
    user_missing: bool
    dashboard_puts: int
    invalidate: bool
    api_stale: bool = False


def inspect_existing(run: Run, dist: Path) -> Existing | None:
    """Reads the finished deployment's outputs, if the state has any, to see what is not done."""
    outputs = run.tofu("platform").outputs()
    needed = ("user_pool_id", "api_url", "auth_url", "dashboard_bucket", "cli_env")
    if not all(name in outputs for name in needed):
        return None
    return read_outputs(run, outputs, dist)


def read_outputs(run: Run, outputs: dict[str, Any], dist: Path) -> Existing:
    """What a deployment with these outputs still lacks: the login, the dashboard files, the
    cache clearing and the API's live settings."""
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
    function = outputs["api_function_name"]["value"]
    return Existing(outputs, missing, puts, pending, republish.pending(run.connection, function))
