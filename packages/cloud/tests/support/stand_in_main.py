"""The relay-cloud command with a stand-in endpoint, for the tests. Nothing ships this file.

    python stand_in_main.py ENDPOINT STOP_AFTER|- up|module|finish|status|limit|down|update [--email ...] [--region ...]

It runs the same `run_command` as the installed script, with a StandIn that only accepts a
loopback address, and it works on the checkout it sits in, uncommitted changes allowed.
"""

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import typer

from relay_cloud.down import DownOptions
from relay_cloud.finish_step import FinishOptions
from relay_cloud.github_step import AppOptions
from relay_cloud.limit import LimitOptions
from relay_cloud.main import (
    run_command,
    run_down,
    run_finish,
    run_limit,
    run_module,
    run_status,
    run_update,
)
from relay_cloud.module_step import ModuleOptions
from relay_cloud.standin import StandIn, StoppedForTestError
from relay_cloud.status import StatusOptions
from relay_cloud.steps import Options
from relay_cloud.update import Options as UpdateOptions


def record_children() -> None:
    """With RELAY_TEST_CHILD_LOG set, writes a line for every process the command starts, saying
    whether the variable that holds the provider key, or its value, is in what it inherits."""
    log = os.environ.get("RELAY_TEST_CHILD_LOG")
    name = os.environ.get("RELAY_TEST_KEY_ENV")
    if not log or not name:
        return
    value = os.environ.get(name, "")
    started = subprocess.Popen.__init__

    def logged(self: Any, args: Any, *more: Any, **options: Any) -> None:
        env = os.environ if options.get("env") is None else options["env"]
        leaked = name in env or (bool(value) and value in env.values())
        with open(log, "a") as handle:
            handle.write(json.dumps({"command": str(args)[:100], "leaked": leaked}) + "\n")
        started(self, args, *more, **options)

    subprocess.Popen.__init__ = logged  # type: ignore[method-assign]


def main(argv: list[str]) -> int:
    record_children()
    endpoint, stop, command, *rest = argv
    app = typer.Typer()

    def stand_in() -> StandIn:
        return StandIn(
            endpoint,
            None if stop == "-" else stop,
            allow_dirty_checkout=not os.environ.get("RELAY_TEST_REQUIRE_CLEAN"),
            reuse_build=os.environ.get("RELAY_TEST_REUSE_BUILD") == "1",
            github=os.environ.get("RELAY_TEST_GITHUB"),
            app_github=os.environ.get("RELAY_TEST_APP_GITHUB"),
            health_url=os.environ.get("RELAY_TEST_HEALTH"),
            api_url=os.environ.get("RELAY_TEST_API"),
            beat_wait_seconds=float(os.environ.get("RELAY_TEST_BEAT_WAIT", "0")) or None,
            beat_poll_seconds=float(os.environ.get("RELAY_TEST_BEAT_POLL", "0")) or None,
            certificate_wait_seconds=float(os.environ.get("RELAY_TEST_CERT_WAIT", "0")) or None,
            certificate_poll_seconds=float(os.environ.get("RELAY_TEST_CERT_POLL", "0")) or None,
            drain_wait_seconds=float(os.environ.get("RELAY_TEST_DRAIN_WAIT", "0")) or None,
            drain_poll_seconds=float(os.environ.get("RELAY_TEST_DRAIN_POLL", "0")) or None,
        )

    def stopped(call: Callable[[], int]) -> None:
        try:
            code = call()
        except StoppedForTestError as reached:
            print(f"stopped after {reached}", file=sys.stderr)
            code = 3
        raise typer.Exit(code)

    @app.command()
    def up(
        profile: str | None = None,
        region: str | None = None,
        email: str | None = None,
        name_prefix: str = "relay",
        month_limit_usd: str | None = None,
        provider_key_env: str | None = None,
        replace_provider_key: bool = False,
        github_app: str | None = None,
        github_organization: str | None = None,
        github_personal: bool = False,
        github_app_name: str | None = None,
        github_app_id: str | None = None,
        github_app_key_file: str | None = None,
        github_allow: str | None = None,
        replace_github_app: bool = False,
        dashboard_domain: str | None = None,
        worker_instance_type: str | None = None,
        worker_volume_gb: str | None = None,
        advice_repository: list[str] | None = None,
        clear_advice_repositories: bool = False,
        github_hourly_limit: str | None = None,
        advice_all_repositories: bool | None = None,
        no_advice_repository: list[str] | None = None,
        clear_no_advice_repositories: bool = False,
        advice_daily_limit: str | None = None,
    ) -> None:
        # Without the flag, the host name is empty unless RELAY_TEST_DASHBOARD_DOMAIN is "ask".
        asked = os.environ.get("RELAY_TEST_DASHBOARD_DOMAIN", "")
        options = Options(
            profile,
            region,
            email,
            name_prefix,
            month_limit_usd,
            provider_key_env or os.environ.get("RELAY_TEST_KEY_ENV"),
            replace_provider_key,
            AppOptions(
                github_app or os.environ.get("RELAY_TEST_GITHUB_APP"),
                github_organization,
                github_personal,
                github_app_name,
                github_app_id,
                Path(github_app_key_file) if github_app_key_file else None,
                github_allow,
                replace_github_app,
            ),
            dashboard_domain if dashboard_domain is not None else None if asked == "ask" else asked,
            worker_instance_type,
            worker_volume_gb,
            tuple(advice_repository or ()),
            clear_advice_repositories,
            github_hourly_limit,
            advice_all_repositories,
            tuple(no_advice_repository or ()),
            clear_no_advice_repositories,
            advice_daily_limit,
        )
        stopped(lambda: run_command(options, stand_in()))

    @app.command()
    def module(
        profile: str | None = None,
        region: str | None = None,
        email: str | None = None,
        name_prefix: str = "relay",
        month_limit_usd: str | None = None,
        provider_key_env: str | None = None,
        replace_provider_key: bool = False,
        out: Path | None = None,
    ) -> None:
        options = ModuleOptions(
            profile=profile,
            region=region,
            email=email,
            name_prefix=name_prefix,
            month_limit_usd=month_limit_usd,
            provider_key_env=provider_key_env or os.environ.get("RELAY_TEST_KEY_ENV"),
            replace_provider_key=replace_provider_key,
            out=out,
        )
        stopped(lambda: run_module(options, stand_in()))

    @app.command()
    def finish(
        profile: str | None = None,
        region: str | None = None,
        name_prefix: str = "relay",
        outputs: str | None = None,
        github_app: str | None = None,
        github_allow: str | None = None,
    ) -> None:
        options = FinishOptions(
            profile=profile,
            region=region,
            name_prefix=name_prefix,
            outputs=outputs,
            app=AppOptions(
                github_app or os.environ.get("RELAY_TEST_GITHUB_APP"), github_allow=github_allow
            ),
        )
        stopped(lambda: run_finish(options, stand_in()))

    @app.command()
    def status(
        profile: str | None = None, region: str | None = None, name_prefix: str = "relay"
    ) -> None:
        options = StatusOptions(profile, region, name_prefix)
        stopped(lambda: run_status(options, stand_in()))

    @app.command()
    def limit(
        profile: str | None = None,
        region: str | None = None,
        name_prefix: str = "relay",
        month_usd: str | None = None,
        allow_below_spent: bool = False,
    ) -> None:
        options = LimitOptions(profile, region, name_prefix, month_usd, allow_below_spent)
        stopped(lambda: run_limit(options, stand_in()))

    @app.command()
    def down(
        profile: str | None = None,
        region: str | None = None,
        name_prefix: str = "relay",
        confirm_account: str | None = None,
        cancel: bool = False,
        keep_github_app: bool = False,
        outputs: str | None = None,
    ) -> None:
        options = DownOptions(
            profile, region, name_prefix, confirm_account, cancel, keep_github_app, outputs
        )
        stopped(lambda: run_down(options, stand_in()))

    @app.command()
    def update(
        profile: str | None = None,
        region: str | None = None,
        name_prefix: str = "relay",
        allow_older: bool = False,
        outputs: str | None = None,
        worker_instance_type: str | None = None,
        worker_volume_gb: str | None = None,
        advice_repository: list[str] | None = None,
        clear_advice_repositories: bool = False,
        github_hourly_limit: str | None = None,
        advice_all_repositories: bool | None = None,
        no_advice_repository: list[str] | None = None,
        clear_no_advice_repositories: bool = False,
        advice_daily_limit: str | None = None,
    ) -> None:
        options = UpdateOptions(
            profile,
            region,
            name_prefix,
            allow_older,
            outputs,
            worker_instance_type,
            worker_volume_gb,
            tuple(advice_repository or ()),
            clear_advice_repositories,
            github_hourly_limit,
            advice_all_repositories,
            tuple(no_advice_repository or ()),
            clear_no_advice_repositories,
            advice_daily_limit,
        )
        stopped(lambda: run_update(options, stand_in()))

    return int(app([command, *rest], standalone_mode=False) or 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
